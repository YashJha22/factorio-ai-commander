"""多输入产线：一个组装机模块吃三四种总线物品（X、Y 各两条车道），原矿/煤作为总线车道。"""

from __future__ import annotations

from pathlib import Path

from server.geometry.bus_layout import BusManager
from server.rules.gamedata import bundled
from server.geometry.templates.assembler_array import ChainSpec, Stage, build_chain, plan_chain
from server.geometry.templates.base import underground_pairs
from server.geometry.templates.direct_insertion import SteelSpec, build_steel
from server.geometry.templates.raw_lane import RawLaneSpec, build_raw_lane
from tests.test_commander import make

D = bundled()
PLATES = ["iron-plate", "copper-plate", "steel-plate", "stone-brick"]


def test_two_input_chains_unchanged() -> None:
    """原来就能排的（第 1 段最多两种总线物品）分带方式一点不变。"""
    want = {
        "automation-science-pack": (["iron-plate"], ["copper-plate"]),
        "inserter": (["copper-plate"], ["iron-plate"]),
        "transport-belt": (["iron-plate"], ["iron-plate"]),
        "engine-unit": (["iron-plate"], ["steel-plate"]),
        "logistic-science-pack": (["copper-plate"], ["iron-plate"]),
    }
    for prod, (x, y) in want.items():
        spec, _ = plan_chain(prod, 0.5, PLATES, "assembling-machine-2", data=D)
        assert (spec.x_items, spec.y_items) == (x, y), prod


def test_first_stage_three_bus_items() -> None:
    """总线上已有齿轮、绿板时，绿瓶的“机械臂 + 传送带”段要三种（以前报“X 带最多两种”）。"""
    spec, _ = plan_chain("logistic-science-pack", 0.5, PLATES + ["iron-gear-wheel", "electronic-circuit"],
                         "assembling-machine-2", data=D)
    assert spec.x_items == ["electronic-circuit", "iron-plate"] and spec.y_items == ["iron-gear-wheel"]
    lay = build_chain(spec, D)
    assert not lay.collisions() and not underground_pairs(lay, D)[1]
    # 第 1 段每台机器都拿得到自己配方的全部原料（_machine 缺料会直接抛错），两排机器都有取 X、取 Y 的臂
    st0 = {e.recipe for e in lay.entities if e.recipe}
    assert {"inserter", "transport-belt"} <= st0


def test_military_pack_alone_item_gets_whole_belt() -> None:
    """单段三种：用量最大的（石墙每次 2 个）独占 Y 整条带，另两种分 X 两侧车道。"""
    spec, _ = plan_chain("military-science-pack", 0.5,
                         PLATES + ["grenade", "piercing-rounds-magazine", "stone-wall"], "assembling-machine-2", data=D)
    assert spec.x_items == ["grenade", "piercing-rounds-magazine"] and spec.y_items == ["stone-wall"]


def test_four_port_header_taps_from_bus() -> None:
    """X 两种 + Y 两种的入口区：四个口挤在第 6、7、9、10 列，都能从总线取料。"""
    lanes = ["iron-plate", "copper-plate", "steel-plate", "iron-gear-wheel"]
    spec = ChainSpec(product="t", rate=0.5, stages=[Stage(west="iron-gear-wheel", n_west=2, n_east=2)],
                     x_items=lanes[:2], y_items=lanes[2:], x_rates={i: 1.0 for i in lanes[:2]},
                     y_rates={i: 1.0 for i in lanes[2:]})
    lay = build_chain(spec, D)
    assert not lay.collisions() and not underground_pairs(lay, D)[1]
    bm = BusManager.create(0, 0, lanes, supply={i: 15.0 for i in lanes}, data=D)
    r = bm.add_module(lay, "m1", "module")
    assert r.module.external == [] and sorted(t.port for t in r.taps) == ["x_east", "x_west", "y_east", "y_west"]


def test_external_ports_never_tap_bus() -> None:
    """总线上已有煤、石头车道：原矿车道的底口、炼钢的燃料口仍由采矿送料，不从总线取。"""
    bm = BusManager.create(0, 0, ["coal", "stone"], supply={"coal": 8.0, "stone": 15.0}, data=D)
    a = bm.add_module(build_raw_lane(RawLaneSpec(item="coal", rate=2.0), D), "coal-1", "raw_lane")
    b = bm.add_module(build_raw_lane(RawLaneSpec(item="coal", rate=1.0), D), "coal-2", "raw_lane")
    s = bm.add_module(build_steel(SteelSpec(pairs=1), D), "steel-1", "steel")
    assert a.module.external == ["in"] and b.module.external == ["in"]
    assert sorted(s.module.external) == ["fuel", "ore"]
    # 原矿车道的出口汇入已有同名车道（并完不超过一条带、南侧不超过半条带），不另开一条
    assert [ln.item for ln in bm.state.lanes].count("coal") == 1


def test_military_plan_builds_with_raw_coal_lane(tmp_path: Path) -> None:
    """军事瓶从零：手雷的煤走原矿车道上总线（底口采矿送料），手雷模块从总线取煤；整套建得出来。"""
    c, g = make(tmp_path)
    g.power_nets = []
    g.ores["stone"] = (-120, 120, -80, 160)
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("military-science-pack", 0.5, reuse=False)
    plan = c.plans[brief["id"]]
    raw = [s for s in plan.steps if s.kind == "raw_lane"]
    assert [s.item for s in raw] == ["coal"] and raw[0].external and raw[0].external[0]["port"] == "in"
    assert any(s.kind == "mining" and s.params["for"] == raw[0].id for s in plan.steps)
    grenade = next(s for s in plan.steps if s.item == "grenade")
    assert grenade.external == [] and "coal" in grenade.inputs
    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], [r for r in res["results"] if not r.get("ok", True)]
    bm = c._need_bus()
    ext = {m.kind: m.external for m in bm.state.modules}
    assert ext["raw_lane"] == ["in"] and ext["module"] == []
    lane = bm.state.lane_of("coal")
    assert lane is not None and lane.supply >= lane.demand - 1e-9
    assert f"{brief['id']}:{raw[0].id}:in" in c.supplier.recs


def test_second_plan_reuses_coal_lane(tmp_path: Path) -> None:
    """第二个要煤的计划：旧煤车道没余量就再建一条原矿车道汇进同一条车道，底口仍走采矿送料。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    a = c.plan_production("grenade", 0.1, reuse=False)
    assert not c.execute_plan(a["id"], build_mode="instant")["left"]
    b = c.plan_production("grenade", 0.1, reuse=True)
    raw_b = [s for s in c.plans[b["id"]].steps if s.kind == "raw_lane"]
    assert raw_b and raw_b[0].external
    assert not c.execute_plan(b["id"], build_mode="instant")["left"]
    bm = c._need_bus()
    assert [ln.item for ln in bm.state.lanes].count("coal") == 1
    assert all(m.external == ["in"] for m in bm.state.modules if m.kind == "raw_lane")
