"""同一物品多条带（阶段 D1）：超过一条带的产线拆成几个模块，汇入口放不下就另开车道，取料口挑余量够的车道。"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.geometry.bus_layout import BusManager
from server.rules.gamedata import bundled
from server.planning import BUS_KINDS, PlanContext, Planner, make_plan, module_layout
from server.rules.tech import TechState
from server.geometry.templates.smelting import SmeltingSpec, build_smelting

D = bundled()
CAP = D.belts["transport-belt"].items_per_s
STATE = Path(__file__).parent / "data" / "bk_sink_state.json"


def _planner(product: str, rate: float, bus: BusManager | None = None) -> tuple[Planner, object]:
    ctx = PlanContext(data=D, tech=TechState.everything(), bus=bus.state if bus else None, belt="transport-belt",
                      mine=False)
    p = Planner(ctx)
    return p, p.plan(product, rate)


def _iron(n: int) -> object:
    return build_smelting(SmeltingSpec(product="iron-plate", furnaces=n), D)


def test_split_modules_fit_one_belt() -> None:
    """齿轮 10/s 要 20 铁/s：铁冶炼和齿轮产线都拆开，每个模块的传送带口都不超过一条带。"""
    p, plan = _planner("iron-gear-wheel", 10.0)
    smelt = [s for s in plan.steps if s.kind == "smelting" and s.item == "iron-plate"]
    gears = [s for s in plan.steps if s.kind == "module" and s.item == "iron-gear-wheel"]
    assert len(smelt) >= 2 and len(gears) >= 2
    assert sum(s.rate for s in smelt) >= 20.0 - 1e-6
    assert sum(s.rate for s in gears) >= 10.0 - 1e-6
    for s in plan.steps:
        if s.kind in BUS_KINDS:
            lay = module_layout(s.kind, s.params, D)
            assert p._chunks(lay, s.rate, s.rate) == 1, s.title
    assert any("拆成" in w for w in plan.warnings)
    # 计划里铁板有两条以上车道，每条不超过一条带
    iron = p.lanes["iron-plate"]
    assert len(iron) >= 2 and all(ln.supply <= CAP + 1e-6 for ln in iron)


def test_small_plan_unchanged() -> None:
    """一条带放得下的计划不拆。"""
    _, plan = _planner("iron-gear-wheel", 2.0)
    assert len([s for s in plan.steps if s.kind == "module"]) == 1
    assert len([s for s in plan.steps if s.kind == "smelting" and s.item == "iron-plate"]) == 1
    assert not any("拆成" in w for w in plan.warnings)


def test_planned_split_builds_on_bus() -> None:
    """按计划把拆开的模块依次放上总线：铁板两条车道，每条供给不超过一条带，每个取料口都有足够余量。"""
    bm = BusManager.create(0, 0, [], belt="transport-belt", data=D)
    _, plan = _planner("iron-gear-wheel", 10.0, bm)
    warns: list[str] = []
    for s in plan.steps:
        if s.kind in BUS_KINDS:
            r = bm.add_module(module_layout(s.kind, s.params, D), s.id, s.kind)
            warns += r.warnings
    iron = bm.state.lanes_of("iron-plate")
    assert len(iron) >= 2
    for ln in bm.state.lanes:
        assert ln.supply <= CAP + 1e-6, ln
        assert ln.demand <= ln.supply + 1e-6, ln
    assert not [w for w in warns if "不够" in w or "超过一条" in w], warns
    assert bm.validate().ok


def test_feed_opens_second_lane_when_full() -> None:
    """同一物品第二个冶炼模块并进去会超过一条带：另开车道；取料口挑余量够的那条。"""
    bm = BusManager.create(0, 0, [], belt="transport-belt", data=D)
    bm.add_module(_iron(32), "a", "smelting")            # 10/s
    bm.add_module(_iron(32), "b", "smelting")            # 10/s，并进去会到 20/s
    iron = bm.state.lanes_of("iron-plate")
    assert len(iron) == 2 and [round(ln.supply, 6) for ln in iron] == [10.0, 10.0]
    small = build_smelting(SmeltingSpec(product="iron-plate", furnaces=8), D)   # 2.5/s：放得下，并进第一条
    bm.add_module(small, "c", "smelting")
    assert len(bm.state.lanes_of("iron-plate")) == 2
    assert sorted(round(ln.supply, 6) for ln in bm.state.lanes_of("iron-plate")) == [10.0, 12.5]
    # 两个各吃 8 铁/s 的取料口分到两条车道上
    p, plan = _planner("iron-gear-wheel", 4.0, bm)
    gears = [s for s in plan.steps if s.kind == "module"]
    assert len(gears) == 1 and not any(s.kind == "smelting" for s in plan.steps)
    r1 = bm.add_module(module_layout("module", gears[0].params, D), "g1", "module")
    r2 = bm.add_module(module_layout("module", gears[0].params, D), "g2", "module")
    assert r1.taps[0].lane != r2.taps[0].lane
    assert not [w for w in r1.warnings + r2.warnings if "不够" in w]
    assert bm.validate().ok


def test_old_over_capacity_lane_loads_and_plans() -> None:
    """老存档里车道供给已超过一条带：只告警不报错；再加同物品产线另开车道。"""
    bm = BusManager.create(0, 0, ["iron-plate"], belt="transport-belt", supply={"iron-plate": 20.0}, data=D)
    rep = bm.validate()
    assert rep.ok and any("超过一条" in w for w in rep.warnings)
    bm.add_module(_iron(16), "a", "smelting")
    assert len(bm.state.lanes_of("iron-plate")) == 2
    _, plan = _planner("iron-gear-wheel", 2.0, bm)
    assert not any(s.kind == "smelting" for s in plan.steps)


@pytest.mark.skipif(not STATE.exists(), reason="没有黄瓶存档的总线状态")
def test_real_yellow_state_loads_and_plans() -> None:
    """黄瓶实机存档（快速带）的总线状态：加载、校验通过；在它上面规划 40 铁/s 的齿轮会拆开，小需求用现有余量。"""
    bm = BusManager.from_json(STATE.read_text(encoding="utf-8"), D)
    assert bm.state.belt_now == "fast-transport-belt"
    rep = bm.validate()
    assert rep.ok, (rep.collisions[:3], [i.detail for i in rep.issues[:3]])
    ctx = PlanContext(data=D, tech=TechState.everything(), bus=bm.state, mine=False)
    p = Planner(ctx)
    plan = p.plan("iron-gear-wheel", 20.0)
    cap = D.belts["fast-transport-belt"].items_per_s
    smelt = [s for s in plan.steps if s.kind == "smelting" and s.item == "iron-plate"]
    assert len(smelt) >= 2 and all(s.rate <= cap + 1e-6 for s in smelt)
    for s in plan.steps:
        if s.kind in BUS_KINDS:
            assert p._chunks(module_layout(s.kind, s.params, D), s.rate, s.rate) == 1, s.title
    # 绿板车道还剩约 2/s：0.5/s 机械臂要的绿板直接用现有车道
    small = make_plan(PlanContext(data=D, tech=TechState.everything(), bus=bm.state, mine=False), "inserter", 0.5)
    assert not any(s.kind == "circuit" for s in small.steps)


def test_build_production_module_builds_all_parts(tmp_path: Path) -> None:
    """单独建产线时规划器拆成了几个模块：都建，产物各自汇入车道。"""
    from tests.test_commander import make
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, ["iron-plate"])
    cap = c.bm.lane_cap()
    c.bm.state.lanes[0].supply = cap
    out = c.build_production_module("iron-gear-wheel", cap)
    assert out["ok"], out
    assert len(out["parts"]) >= 2 and all(p["ok"] for p in out["parts"])
    gears = c.bm.state.lanes_of("iron-gear-wheel")
    assert gears and all(ln.supply <= cap + 1e-6 for ln in gears)
    assert sum(ln.supply for ln in gears) >= cap - 1e-6


def test_side_load_south_half_belt() -> None:
    """侧挤只进南侧：起点 2/s 再侧挤两个 5/s，总量 12 < 15 但南侧 1+5+5=11 > 7.5，第二个要另开车道。"""
    bm = BusManager.create(0, 0, [], belt="transport-belt", data=D)
    small = build_smelting(SmeltingSpec(product="iron-plate", furnaces=6), D)      # 约 1.9/s，车道起点
    bm.add_module(small, "h", "smelting")
    head = bm.state.lanes_of("iron-plate")[0].supply
    bm.add_module(_iron(16), "a", "smelting")      # 5/s：南侧 head/2 + 5 <= 7.5，并进去
    assert len(bm.state.lanes_of("iron-plate")) == 1
    assert abs(bm.state.south_load(bm.state.lanes_of("iron-plate")[0]) - (head / 2 + 5.0)) < 1e-6
    bm.add_module(_iron(16), "b", "smelting")      # 再 5/s：南侧会超过半条带，另开车道
    lanes = bm.state.lanes_of("iron-plate")
    assert len(lanes) == 2 and all(bm.state.south_load(ln) <= CAP / 2 + 1e-6 for ln in lanes)
    assert not any("南侧" in w for w in bm.validate().warnings)
    # 规划器同一规则：同样的总线上再要 5/s 铁板会另开车道而不是并进第一条
    p, _ = _planner("iron-plate", 0.1, bm)
    first = p.lanes["iron-plate"][0]
    assert not p._fits(first, 5.0)
