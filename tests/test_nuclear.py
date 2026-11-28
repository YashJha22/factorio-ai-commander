"""核电完整链（阶段 D4）：铀矿硫酸采矿、离心机铀浓缩（U-235/U-238 分拣 + 防堵溢出箱）、
1×1（40 MW）/ 2×1（160 MW）核电站模板、汽轮机发电预算上限、完整核电规划与指挥官端到端执行。"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.geometry.bus_layout import BusManager, BusState, normalize
from server.rules.gamedata import overlay_live
from server.planning import BUS_KINDS, PlanContext, Planner, make_plan, module_layout
from server.rules.tech import Tech, TechState
from server.geometry.templates.base import check_power, make as mk_ent, simulate_flow
from server.geometry.templates.centrifuge import (CENTRIFUGE, U235, U238, URANIUM_ORE, URANIUM_RECIPE, UraniumSpec,
                                         build_uranium_processing, centrifuges_for, uranium_rates)
from server.geometry.templates.fluids import check_fluids
from server.geometry.templates.mining import ORIENTATIONS, MineSpec, build_mine, orient
from server.geometry.templates.nuclear import (DEPLETED_CELL, FUEL_CELL, HEAT_PIPE, HX, REACTOR, SMART_FUEL_SIGNAL,
                                      SMART_FUEL_TEMP, TURBINE, NuclearSpec, build_nuclear, nuclear_metrics,
                                      nuclear_spec_for_mw)
from server.geometry.templates.raw_lane import BusExportSpec, build_bus_export
from server.geometry.upgrade_math import power_capacity_w
from tests.test_commander import D
from tests.test_fluids import _make_fluid


def test_uranium_processing_probabilities_and_old_mod_guard() -> None:
    """内置 2.1.24 数据的 uranium-processing 概率为 0.7% U-235 + 99.3% U-238；兼容老 Mod 导出 1.0/1.0。"""
    r = D.recipes[URANIUM_RECIPE]
    pmap = {p.name: p.amount for p in r.products}
    assert abs(pmap[U235] - 0.007) < 1e-9
    assert abs(pmap[U238] - 0.993) < 1e-9
    # 模拟 0.1.17 老 Mod 导出（未读 shared_probability，两个产物都给了 1）
    old = overlay_live(D, recipes={
        URANIUM_RECIPE: {"t": 12, "i": [["item", URANIUM_ORE, 10]],
                         "p": [["item", U235, 1], ["item", U238, 1]], "c": ["centrifuging"], "e": True}
    })
    op = {p.name: p.amount for p in old.recipes[URANIUM_RECIPE].products}
    assert abs(op[U235] - 0.007) < 1e-9 and abs(op[U238] - 0.993) < 1e-9


@pytest.mark.parametrize("drills", [1, 2, 5, 8])
def test_uranium_mine_sulfuric_acid_all_orientations(drills: int) -> None:
    """铀矿采矿场 8 个朝向全部无碰撞、单张电网、全部采矿机在同一张硫酸管网里，且入口在短管外侧。"""
    base = build_mine(MineSpec(resource=URANIUM_ORE, drills=drills), D)
    assert base.info["fluid"] == "sulfuric-acid"
    assert abs(float(base.info["fluid_rate"]) - float(base.info["rate"])) < 1e-9
    for k, flip in ORIENTATIONS:
        o = orient(base, k, flip)
        assert not o.collisions()
        pw = check_power(o, D)
        assert pw.ok and pw.components == 1
        fl = check_fluids(o.entities, D, fed=False)
        assert fl.ok and len(fl.networks) == 1
        assert fl.networks[0]["fluids"] == ["sulfuric-acid"]
        fport = next(p for p in o.ports if p.kind == "in" and p.external)
        assert fport.items == ["sulfuric-acid"]
        assert fport.outside() not in {t for e in o.entities for t in e.tiles()}


@pytest.mark.parametrize("n", [1, 2, 4, 8])
def test_centrifuge_uranium_processing_layout(n: int) -> None:
    """离心机模块：无碰撞、单张电网、U-235/U-238 精准分拣不互串、带 4 只防堵缓冲钢箱。"""
    lay = build_uranium_processing(UraniumSpec(centrifuges=n), D)
    assert not lay.collisions()
    pw = check_power(lay, D)
    assert pw.ok and pw.components == 1
    sim = simulate_flow(lay, D)
    assert not sim.issues, sim.issues
    assert sim.port_items == {"out_u235": [U235], "out_u238": [U238]}
    assert sum(e.name == CENTRIFUGE for e in lay.entities) == n
    assert sum(e.name == "steel-chest" for e in lay.entities) == 4
    # 160 MW 核电站耗 0.001 U-235/s → 仅需 2 台离心机
    assert centrifuges_for(U235, 0.001, D) == 2
    assert uranium_rates(2, D)["u235"] >= 0.001


@pytest.mark.parametrize("reactors,want_mw,want_hx,want_turb", [(1, 40.0, 4, 8), (2, 160.0, 16, 32), (4, 480.0, 48, 96)])
def test_nuclear_plant_layouts(reactors: int, want_mw: float, want_hx: int, want_turb: int) -> None:
    """1×1（40 MW）、2×1（160 MW）和 2×2（480 MW）核电站：实体数、无碰撞、小电线杆单网供电、水蒸气全连通、热网连通、燃料与枯竭棒流向正确。"""
    m = nuclear_metrics(reactors)
    assert m["max_mw"] == want_mw and m["heat_exchangers"] == want_hx and m["turbines"] == want_turb
    lay = build_nuclear(NuclearSpec(reactors=reactors), D)
    assert not lay.collisions()
    assert sum(e.name == REACTOR for e in lay.entities) == reactors
    assert sum(e.name == HX for e in lay.entities) == want_hx
    assert sum(e.name == TURBINE for e in lay.entities) == want_turb
    assert sum(e.name == HEAT_PIPE for e in lay.entities) >= want_hx
    pw = check_power(lay, D)
    assert pw.ok and pw.components == 1, (pw.unpowered[:3], pw.components)
    fl = check_fluids(lay.entities, D, fed=True)
    assert fl.ok, fl.issues
    assert sum(1 for net in fl.networks if net["fluids"] == ["water"]) == 1
    assert sum(1 for net in fl.networks if net["fluids"] == ["steam"]) == want_hx
    sim = simulate_flow(lay, D)
    assert not sim.issues, sim.issues
    # 每个反应堆都有枯竭燃料棒过滤机械臂与钢箱
    dep_ins = [e for e in lay.entities if e.filter == DEPLETED_CELL]
    assert len(dep_ins) == reactors
    assert len([e for e in lay.entities if e.role == "link"]) == 1
    # 所有反应堆、热管与热交换器构成单一连通热网
    heat_tiles = {t for e in lay.entities if e.name in (REACTOR, HEAT_PIPE, HX) for t in e.tiles()}
    start = next(iter(heat_tiles))
    seen_heat = {start}
    stack = [start]
    while stack:
        cx, cy = stack.pop()
        for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
            if (nx, ny) in heat_tiles and (nx, ny) not in seen_heat:
                seen_heat.add((nx, ny))
                stack.append((nx, ny))
    assert seen_heat == heat_tiles
    assert nuclear_spec_for_mw(30.0).reactors == 1
    assert nuclear_spec_for_mw(120.0).reactors == 2
    assert nuclear_spec_for_mw(160.0).reactors == 2
    assert nuclear_spec_for_mw(200.0).reactors == 4
    assert nuclear_spec_for_mw(480.0).reactors == 4


@pytest.mark.parametrize("reactors", [1, 2, 4])
def test_nuclear_reprocess_and_smart_fuel_layouts(reactors: int) -> None:
    """1×1 / 2×1 / 2×2 在 reprocess=True + smart_fuel=True 下均零碰撞、单网供电、水蒸气全连通、物料流含 U-238 回收，
    且每座反应堆的燃料机械臂都带指向对应反应堆中心格的 signal-T < 600 电路门控（平移与旋转均保持对齐）。"""
    lay = build_nuclear(NuclearSpec(reactors=reactors, reprocess=True, smart_fuel=True), D)
    assert not lay.collisions(), lay.collisions()[:5]
    pw = check_power(lay, D)
    assert pw.ok and pw.components == 1, (pw.unpowered[:3], pw.components)
    fl = check_fluids(lay.entities, D, fed=True)
    assert fl.ok, fl.issues
    assert sum(1 for net in fl.networks if net["fluids"] == ["water"]) == 1
    assert sum(1 for net in fl.networks if net["fluids"] == ["steam"]) == nuclear_metrics(reactors)["heat_exchangers"]
    sim = simulate_flow(lay, D)
    assert not sim.issues, sim.issues
    assert sim.port_items.get("out_u238") == [U238]
    assert lay.info["smart_fuel"] is True and lay.info["reprocess"] is True

    # smart_fuel 门控指向每座 5×5 反应堆中心格，to_spec 导出实体中心坐标 [cx, cy, 'signal-T', 600]
    reactor_centers = {(e.x + 2, e.y + 2) for e in lay.entities if e.name == REACTOR}
    gated_ins = [e for e in lay.entities if e.role == "fuel" and e.gate is not None]
    assert len(gated_ins) == reactors
    assert {(e.gate[0], e.gate[1]) for e in gated_ins if e.gate} == reactor_centers
    for ins in gated_ins:
        assert ins.gate is not None
        assert ins.gate[2] == SMART_FUEL_SIGNAL and ins.gate[3] == SMART_FUEL_TEMP
        spec = ins.to_spec()
        assert spec["g"] == [ins.gate[0] + 0.5, ins.gate[1] + 0.5, SMART_FUEL_SIGNAL, SMART_FUEL_TEMP]
        # 红线距反应堆中心 < 9 格（Factorio 2.1 电路红线最大直连距离）
        icx, icy = ins.center()
        assert ((icx - (ins.gate[0] + 0.5)) ** 2 + (icy - (ins.gate[1] + 0.5)) ** 2) ** 0.5 < 9.0

    # 平移与旋转后门控格仍严格落在对应反应堆中心格
    moved = lay.moved(100, -50)
    assert {(e.gate[0], e.gate[1]) for e in moved.entities if e.gate} == {
        (e.x + 2, e.y + 2) for e in moved.entities if e.name == REACTOR
    }
    rot = lay.rotated(1)
    assert {(e.gate[0], e.gate[1]) for e in rot.entities if e.gate} == {
        (e.x + 2, e.y + 2) for e in rot.entities if e.name == REACTOR
    }

    # 非法反应堆数量被拒绝
    with pytest.raises(ValueError):
        NuclearSpec(reactors=3)
    with pytest.raises(ValueError):
        nuclear_metrics(3)


def test_power_capacity_caps_nuclear_turbines_by_heat_exchangers() -> None:
    """汽轮机 2:1 直连热交换器（32×5.82=186.24 MW）受 16 台热交换器（160 MW）上限约束，不虚高，也不误算成燃煤锅炉。"""
    budget = {
        "generators": {
            "steam-engine": {"n": 40, "w": 40 * 900_000.0},
            "steam-turbine": {"n": 32, "w": 32 * 5_820_000.0},
        },
        "boilers": 20,
        "heat_exchangers": 16,
    }
    cap = power_capacity_w(budget, D)
    assert abs(cap - (36_000_000.0 + 160_000_000.0)) < 1.0


def test_planner_nuclear_full_chain_validates_on_bus() -> None:
    """plan_nuclear(160) 排出完整链（铀矿+硫酸分接、离心机、燃料棒、导出、核电站、水管、燃料带），全部模块上总线校验通过。"""
    bm = BusManager(BusState(x0=0, B=0, end_x=10), D)
    ctx = PlanContext(data=D, tech=TechState.everything(), bus=bm.state, power_ok=True, mine=True)
    plan = Planner(ctx).plan_nuclear(160.0, "p1")
    kinds = {s.kind for s in plan.steps}
    assert {"smelting", "raw_lane", "mining", "uranium", "module", "bus_export", "nuclear",
            "belt_link", "fluidmod", "refinery", "fluid"} <= kinds
    # 铀矿采矿步有硫酸外部口且依赖 uranium-mining 科技
    u_mine = next(s for s in plan.steps if s.kind == "mining" and URANIUM_ORE in s.title)
    assert any(e["items"] == ["sulfuric-acid"] for e in u_mine.external)
    assert "uranium-mining" in (u_mine.params.get("_techs") or [])
    assert any(s.kind == "fluid" and s.params.get("for") == u_mine.id for s in plan.steps)
    # 所有总线模块 + 核电站本体接入 BusManager 校验通过
    for s in plan.steps:
        if s.kind in BUS_KINDS and s.kind not in ("refinery", "nuclear"):
            res = bm.add_module(module_layout(s.kind, s.params, D), s.id, s.kind)
            assert res.report.ok, (s.id, res.report)
    nuc = next(s for s in plan.steps if s.kind == "nuclear")
    nlay = normalize(module_layout("nuclear", nuc.params, D))
    link = next(e for e in nlay.entities if e.role == "link")
    x_det = bm.next_slot_x() + 2
    px = x_det + link.x
    sp = max(bm.state.poles, key=lambda p: p.x)
    poles = [mk_ent(D, "small-electric-pole", x, sp.y, role="power") for x in range(sp.x + 7, px + 1, 7)]
    if not poles or poles[-1].x != px:
        poles.append(mk_ent(D, "small-electric-pole", px, sp.y, role="power"))
    poles += [mk_ent(D, "small-electric-pole", px, y, role="power") for y in range(sp.y + 7, 56 + link.y, 7)]
    res = bm.add_detached(module_layout("nuclear", nuc.params, D), nuc.id, "nuclear", x_det, 56, poles)
    assert res.report.ok and res.report.power.components == 1
    assert bm.validate().ok


def test_planner_nuclear_research_gating() -> None:
    """未研究铀矿开采/铀浓缩/核电时，plan_nuclear 自动把 uranium-mining（无解锁配方）一并排进前置研究。"""
    techs = {
        "uranium-mining": Tech(name="uranium-mining", researched=False, prereqs=[], unlocks=[]),
        "uranium-processing": Tech(name="uranium-processing", researched=False, prereqs=["uranium-mining"],
                                   unlocks=[CENTRIFUGE, URANIUM_RECIPE]),
        "nuclear-power": Tech(name="nuclear-power", researched=False, prereqs=["uranium-processing"],
                              unlocks=[REACTOR, HEAT_PIPE, HX, TURBINE, FUEL_CELL]),
    }
    enabled = set(D.recipes) - {CENTRIFUGE, URANIUM_RECIPE, REACTOR, HEAT_PIPE, HX, TURBINE, FUEL_CELL}
    st = TechState(techs=techs, enabled=enabled, known=set(D.recipes))
    ctx = PlanContext(data=D, tech=st, power_ok=True, mine=True)
    plan = Planner(ctx).plan_nuclear(40.0, "p1")
    assert "uranium-mining" in plan.research.techs
    assert "uranium-processing" in plan.research.techs
    assert "nuclear-power" in plan.research.techs
    assert plan.steps[0].kind == "research"
    u_mine = next(s for s in plan.steps if s.kind == "mining" and URANIUM_ORE in s.title)
    assert u_mine.status == "waiting_research" and "uranium-mining" in u_mine.research


def test_planner_power_source_nuclear_and_uranium_ammo() -> None:
    """plan_production(power=nuclear) 缺电时自动拉核电链；铀弹配方也能自动走离心机。"""
    p = make_plan(PlanContext(data=D, tech=TechState.everything(), power_ok=False, mine=True, power_source="nuclear"),
                  "electronic-circuit", 2.0, "p1")
    assert any(s.kind == "nuclear" for s in p.steps)
    assert any(s.kind == "uranium" for s in p.steps)
    assert any(s.kind == "belt_link" for s in p.steps)
    assert not any(s.kind == "power" for s in p.steps)

    p_ammo = make_plan(PlanContext(data=D, tech=TechState.everything(), power_ok=True, mine=True),
                       "uranium-rounds-magazine", 0.5, "p2")
    assert any(s.kind == "uranium" for s in p_ammo.steps)


def test_commander_build_nuclear_and_execute_plan_nuclear(tmp_path: Path) -> None:
    """假游戏下端到端执行：build_power_block(kind=nuclear) 与 plan_nuclear(160) + execute_plan 全部完成。"""
    c, g = _make_fluid(tmp_path)
    g.ores["uranium-ore"] = (120, 120, 160, 160)
    c.init_main_bus(0, 0, [])
    # 先建一条小冶炼让总线有电线杆
    c.build_smelting_line("iron-ore", 0.5)

    # 1) 独立建一座 40 MW（1×1）核电站（自动接水口）
    blk = c.build_power_block(40.0, build_mode="instant", kind="nuclear")
    assert blk["ok"], blk
    assert blk["reactors"] == 1 and blk["max_mw"] == 40.0 and blk["water"]["ok"]
    assert blk["fuel_port"]["items"] == [FUEL_CELL]

    # 2) plan_nuclear(160) 完整规划并执行全部步骤
    brief = c.plan_nuclear(160.0, reuse=False, mine=True, measure=False)
    res = c.execute_plan(brief["id"], build_mode="instant", max_steps=60)
    assert not res["left"], res
    assert c.bm.validate().ok
    # 核电站（1×1 + 2×1）、离心机、总线导出、燃料带均已建好
    assert sum(m.kind == "nuclear" for m in c.bm.state.detached) == 2
    assert any(m.kind == "uranium" for m in c.bm.state.modules)
    assert any(m.kind == "bus_export" for m in c.bm.state.modules)
    assert any(s.kind == "belt_link" and s.status == "submitted" for s in c.plans[brief["id"]].steps)
    # 铀矿采矿机的硫酸管线已登记
    assert any(r.fluid and r.fluid.fluid == "sulfuric-acid" and r.fluid.root != r.id for r in c.supplier.recs.values())


def test_split_uranium_mine_pipes_both_rows(tmp_path: Path) -> None:
    """铀矿斑块单排装不下全部采矿机时，主矿场与 extend() 补充矿场各自的硫酸口都要登记并分别接通硫酸管线。"""
    c, g = _make_fluid(tmp_path)
    # 18x18 铀矿斑块：7 台采矿机单排宽 24 格放不下，会拆成主矿场 + extend() 补充矿场
    g.ores["uranium-ore"] = (120, 120, 138, 138)
    c.init_main_bus(0, 0, [])
    c.build_smelting_line("iron-ore", 0.5)
    brief = c.plan_nuclear(160.0, reuse=False, mine=True, measure=False)
    res = c.execute_plan(brief["id"], build_mode="instant", max_steps=60)
    assert not res["left"], res
    u_rec = next(r for r in c.supplier.recs.values() if "uranium-ore" in r.items and r.mines)
    assert len(u_rec.mines) >= 2
    assert all(isinstance(m.get("fluid_port"), dict) for m in u_rec.mines)
    acid_tees = [r for r in c.supplier.recs.values() if r.fluid and r.fluid.fluid == "sulfuric-acid" and r.fluid.root != r.id]
    assert len(acid_tees) >= len(u_rec.mines)


def test_commander_nuclear_480mw_and_smart_fuel(tmp_path: Path) -> None:
    """2×2（480 MW）核电站：独立 build_power_block(480) 与 plan_nuclear(480, smart_fuel=True) 规划并端到端执行。"""
    c, g = _make_fluid(tmp_path)
    g.ores["uranium-ore"] = (120, 120, 170, 170)
    c.init_main_bus(0, 0, [])
    c.build_smelting_line("iron-ore", 0.5)

    # 1) 独立建一座 480 MW（2×2）核电站并自动接单水口
    blk = c.build_power_block(480.0, build_mode="instant", kind="nuclear")
    assert blk["ok"], blk
    assert blk["reactors"] == 4 and blk["max_mw"] == 480.0
    assert blk["heat_exchangers"] == 48 and blk["turbines"] == 96
    assert blk["water"]["ok"]

    # 2) plan_nuclear(480, reprocess=True, smart_fuel=True) 完整规划并执行
    brief = c.plan_nuclear(480.0, reuse=False, mine=True, measure=False, reprocess=True, smart_fuel=True)
    plan = c.plans[brief["id"]]
    assert plan.product == "nuclear:480mw" and plan.rate == 480.0
    nuc_step = next(s for s in plan.steps if s.kind == "nuclear")
    assert nuc_step.params["reactors"] == 4 and nuc_step.params["smart_fuel"] is True
    assert "温控省燃料" in nuc_step.title
    res = c.execute_plan(brief["id"], build_mode="instant", max_steps=80)
    assert not res["left"], res
    assert c.bm.validate().ok
    # 已提交的核电站实体规格中包含 4 个带 signal-T 门控的燃料机械臂
    built_gated = [
        e for _, e in g.built
        if isinstance(e.get("g"), list) and len(e["g"]) >= 4 and e["g"][2] == SMART_FUEL_SIGNAL and e["g"][3] == SMART_FUEL_TEMP
    ]
    assert len(built_gated) == 4


def test_builder_lua_reactor_gate_and_forbidden_checks() -> None:
    """builder.lua 的 GATE_SOURCES / apply_gate 正确支持 reactor 读温度门控，且无禁用 Lua 2.x 写法。"""
    from tools.check_lua_api import FORBIDDEN, strip_lua

    src = (Path(__file__).resolve().parents[1] / "mod" / "factorio_ai_bridge" / "modules" / "builder.lua").read_text(encoding="utf-8")
    assert '["reactor"] = true' in src
    assert '["nuclear-reactor"] = true' in src
    assert "rcb.read_temperature = true" in src
    assert "rcb.temperature_signal" in src
    assert 'comparator = cmp or "<"' in src
    assert 'comparator = cmp or ">"' in src
    stripped = strip_lua(src)
    for rx, why in FORBIDDEN:
        assert not rx.search(stripped), f"builder.lua 触发禁用规则: {why}"
