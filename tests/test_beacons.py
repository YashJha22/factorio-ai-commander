"""阶段 D3 插件塔（Beacon）：
- 2.1.24 效果公式（1.5 × profile[n] 递减、0.01% 截断、无插件槽机器不受加成、插件塔禁产能插件）；
- 求解器计入插件塔速度/耗电与塔数；
- 组装机阵列（21 列外侧插件塔）与流体模块（组间共用插件塔）：每台机器恰好受 1 座塔影响、零碰撞、通电、物料流与管网全通；
- 自动规划 beacons=True（含未研究时排入前置研究、整份计划上主总线校验）；
- 已建产线就地补摆插件塔（plan_beacons / add_beacons）：留出穿越口列、避开禁区、电力超限时先补电站、升级旧塔低档插件。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.geometry.bus_layout import BusManager
from server.rules.gamedata import BEACON, BEACON_KW
from server.planning import PlanContext, lay_capacity, make_plan, module_layout
from server.geometry.solver import SolveRequest, solve
from server.rules.tech import Tech, TechState
from server.geometry.templates.assembler_array import ChainSpec, Stage, build_chain, plan_chain
from server.geometry.templates.base import check_power, simulate_flow, underground_pairs
from server.geometry.templates.beacon import beacon_covers, beacons_covering
from server.geometry.templates.fluidmod import FluidModSpec, build_fluidmod, fluidmod_sizes
from server.geometry.templates.fluids import FLUID_ENTITIES, check_fluids
from server.geometry.templates.meter import place_meter
from tests.test_commander import D, make

P3, S3, S1, E3 = "productivity-module-3", "speed-module-3", "speed-module", "efficiency-module-3"


def test_beacon_effect_matches_2_1_probe() -> None:
    """数值全部来自 Windows 2.1.24 测试服实机探针（assembling-machine-3 + 4×prod3 + 1/2 座 2×speed3 插件塔）。"""
    # 1 座 2×S3：速度 -0.6 + 1.5 = +0.9（crafting_speed 1.25×1.9 = 2.375），产能 +0.4，耗电 3.2 + 2.1 = +5.3
    ef1 = D.effect([P3] * 4, "assembling-machine-3", "processing-unit", beacon_modules=[S3, S3], beacons=1)
    assert ef1.speed == pytest.approx(0.9)
    assert ef1.productivity == pytest.approx(0.4)
    assert ef1.consumption == pytest.approx(5.3)
    assert 1.25 * ef1.speed_mult == pytest.approx(2.375)

    # 2 座 2×S3：profile[2]=0.7071 → 速度 -0.6 + 2.1213 = 1.5213，耗电 3.2 + 2.9698 = 6.1698（按 1e-4 截断）
    ef2 = D.effect([P3] * 4, "assembling-machine-3", "processing-unit", beacon_modules=[S3, S3], beacons=2)
    assert ef2.speed == pytest.approx(1.5213)
    assert ef2.consumption == pytest.approx(6.1698)
    assert 1.25 * ef2.speed_mult == pytest.approx(3.151625)

    # 没有插件槽的机器（1 型组装机、石炉、钢炉）2.1.24 实测不吃插件塔
    for m in ("assembling-machine-1", "stone-furnace", "steel-furnace"):
        assert not D.can_beacon(m)
        ef0 = D.effect([], m, None, beacon_modules=[S3, S3], beacons=2)
        assert ef0.speed == 0.0 and ef0.consumption == 0.0

    # 插件塔不许放产能插件
    assert D.beacon_module_fits(S3) and D.beacon_module_fits(E3)
    assert not D.beacon_module_fits(P3)
    with pytest.raises(ValueError):
        D.effect([], "assembling-machine-3", "iron-gear-wheel", beacon_modules=[P3, P3], beacons=1)


def test_solver_with_beacons_and_prod() -> None:
    bus = ["electronic-circuit", "advanced-circuit", "sulfuric-acid"]
    plain = solve(SolveRequest(product="processing-unit", rate=1.0, assembler="assembling-machine-3",
                               inputs=bus, modules="prod", module_items=[P3, S3]), D)
    beac = solve(SolveRequest(product="processing-unit", rate=1.0, assembler="assembling-machine-3",
                              inputs=bus, modules="prod", module_items=[P3, S3], beacons=1), D)
    sp, sb = plain.step("processing-unit"), beac.step("processing-unit")
    # 产能不变（原料都省 1/1.4），速度从 0.4× 升到 1.9×（4.75 倍），精确台数降为 1/4.75
    assert beac.raw_inputs["electronic-circuit"] == pytest.approx(plain.raw_inputs["electronic-circuit"])
    assert sb.machines_exact == pytest.approx(sp.machines_exact * (0.4 / 1.9))
    assert sb.machines < sp.machines
    assert sb.beacons == 1 and sb.beacon_modules == [S3, S3]
    assert beac.total_machines[BEACON] >= 1
    assert beac.power_kw >= sb.power_kw + BEACON_KW


@pytest.mark.parametrize("rate", [0.2, 0.8, 2.0])
def test_beaconed_assembler_chain_geometry_power_and_flow(rate: float) -> None:
    bus = ["steel-plate", "copper-plate", "plastic-bar"]
    spec, res = plan_chain("low-density-structure", rate, bus, "assembling-machine-3", "express-transport-belt",
                           "fast-inserter", inserter_stack=2, data=D, modules="prod", module_items=[P3, S3],
                           beacons=True)
    assert spec.beacons and spec.beacon_modules == [S3, S3]
    lay = build_chain(spec, D)
    assert lay.info["width"] == 21
    assert not lay.collisions()
    _, u_issues = underground_pairs(lay, D)
    assert not u_issues
    pw = check_power(lay, D)
    assert pw.ok, pw
    fl = simulate_flow(lay, D)
    assert fl.ok, fl.issues

    beacons = [e for e in lay.entities if e.name == BEACON]
    asms = [e for e in lay.entities if e.name == "assembling-machine-3"]
    assert beacons and asms
    # 每一台组装机都恰好被 1 座插件塔覆盖（不会首尾漏掉，也不会中间叠成 2 座导致配比失准）
    for a in asms:
        cov = beacons_covering(a, beacons, D)
        assert len(cov) == 1 and cov[0] == [S3, S3], (a.tile, cov)

    # 出口限速器和定额计数器在 21 列插件塔阵列顶部 1..3 列空区都能摆下（含接上总线）
    occ = set(lay.occupancy())
    poles = [e for e in lay.entities if e.name in D.poles]
    x0, y0, x1, y1 = lay.bbox()
    assert place_meter(D, occ, poles, (0, -1), "low-density-structure", rate, (x0, y0, x1, y1), "small-electric-pole")
    bm_q = BusManager.create(0, 0, items=bus, belt="express-transport-belt", data=D, trim_shared=True)
    lay_q = lay.model_copy(deep=True)
    lay_q.info["quota"] = 50
    res_q = bm_q.add_module(lay_q, "lds-q", "module")
    assert res_q.report.ok and res_q.module.info.get("quota")


@pytest.mark.parametrize("recipe,rate,dry", [
    ("processing-unit", 1.5, False),
    ("plastic-bar", 4.0, False),
    ("sulfuric-acid", 50.0, False),
    ("refined-concrete", 2.0, False),
    ("oil-refinery", 0.2, True),
])
def test_beaconed_fluidmod_variants(recipe: str, rate: float, dry: bool) -> None:
    machine = "chemical-plant" if recipe in ("plastic-bar", "sulfuric-acid") else "assembling-machine-3"
    mods = D.pick_modules(machine, recipe, "prod", [P3, S3])
    n0, _ = fluidmod_sizes(recipe, rate, machine, D, "fast-inserter", "long-handed-inserter", stack=2, dry=dry,
                           modules=mods, beacons=False)
    n1, long_in = fluidmod_sizes(recipe, rate, machine, D, "fast-inserter", "long-handed-inserter", stack=2, dry=dry,
                                 modules=mods, beacons=True, beacon_modules=[S3, S3])
    assert n1 <= n0
    spec = FluidModSpec(recipe=recipe, machine=machine, machines=max(n1, 3), rate=rate, long_in=long_in,
                        belt="express-transport-belt", inserter="fast-inserter", pole="small-electric-pole",
                        inserter_stack=2, dry=dry, modules=mods, beacons=True, beacon_modules=[S3, S3])
    lay = build_fluidmod(spec, D)
    assert not lay.collisions(), lay.collisions()
    _, u_issues = underground_pairs(lay, D)
    assert not u_issues, u_issues
    pw = check_power(lay, D)
    assert pw.ok, pw
    if not dry:
        frep = check_fluids([e for e in lay.entities if e.name in FLUID_ENTITIES], D, fed=False)
        assert not frep.issues, frep.issues
    if recipe != "sulfuric-acid":
        fl = simulate_flow(lay, D)
        assert fl.ok, fl.issues
    beacons = [e for e in lay.entities if e.name == BEACON]
    machs = [e for e in lay.entities if e.name == machine]
    assert len(beacons) == (len(machs) + 1) // 2
    for m in machs:
        assert len(beacons_covering(m, beacons, D)) == 1


def test_beaconed_multistage_four_machines_single_power_grid() -> None:
    """4 台机器 + 多段串联（首段末组插件塔把段底顺延 3 行）：段间电线杆不断网，整块只有 1 个电网分量。"""
    multi4 = ChainSpec(
        product="engine-unit", rate=1.0, assembler="assembling-machine-3",
        stages=[Stage(west="iron-gear-wheel", east="pipe", n_west=2, n_east=4),
                Stage(west="engine-unit", n_west=4, n_east=4)],
        x_items=["iron-plate"], x_rates={"iron-plate": 4.0},
        y_items=["steel-plate"], y_rates={"steel-plate": 1.0},
        beacons=True, beacon_modules=[S3, S3],
    )
    lay_m4 = build_chain(multi4, D)
    assert not lay_m4.collisions()
    pw_m4 = check_power(lay_m4, D)
    assert not pw_m4.unpowered and pw_m4.components == 1


def test_planner_beacons_queues_research_and_validates_on_bus() -> None:

    # 未解锁插件塔和速度插件时：规划照出，前置研究排在第一步，用插件塔的步骤标为 waiting_research
    tech = TechState(known=set(D.recipes), enabled=set(D.recipes) - {BEACON, S1, "speed-module-2", S3})
    tech.techs["effect-transmission"] = Tech(name="effect-transmission", researched=False, prereqs=["speed-module"],
                                             unlocks=[BEACON], count=75, ingredients={"automation-science-pack": 1},
                                             seconds=30)
    tech.techs["speed-module"] = Tech(name="speed-module", researched=False, prereqs=[], unlocks=[S1], count=50,
                                      ingredients={"automation-science-pack": 1}, seconds=30)
    p_wait = make_plan(PlanContext(data=D, tech=tech, mine=False, beacons=True), "engine-unit", 0.5, "p1")
    assert p_wait.steps[0].kind == "research"
    assert "speed-module" in p_wait.research.techs and "effect-transmission" in p_wait.research.techs
    eng = next(s for s in p_wait.steps if s.item == "engine-unit")
    assert eng.status == "waiting_research" and BEACON in eng.bom

    # 全科技下整份计划（含组装机阵列和流体模块）摆上主总线零碰撞、全供电，且产能计算计入插件塔
    full = make_plan(PlanContext(data=D, tech=TechState.everything(), mine=False, modules="prod", beacons=True),
                     "utility-science-pack", 0.5, "p2")
    bm = BusManager.create(0, 0, belt="express-transport-belt", pole="small-electric-pole", data=D, trim_shared=True)
    for s in full.steps:
        if s.kind in ("research", "power", "mining", "fluid", "terrain", "refinery"):
            continue
        lay = module_layout(s.kind, s.params, D)
        bm.add_module(lay, s.id, s.kind)
    rep = bm.validate()
    assert rep.ok, (rep.collisions[:3], rep.issues[:3], rep.power)
    ys = next(s for s in full.steps if s.item == "utility-science-pack")
    lay_y = module_layout(ys.kind, ys.params, D)
    assert any(e.name == BEACON for e in lay_y.entities)
    assert lay_capacity(lay_y, "utility-science-pack", D) > ys.rate * 0.99


def test_retrofit_add_beacons_and_upgrade_existing(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.power_nets = [{"id": 1, "production_w": 2_000_000, "consumption_w": 500_000}]
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate", "steel-plate"])
    assert c.build_production_module("iron-gear-wheel", 2.0, machine_tier="assembling-machine-3",
                                     build_mode="instant")["ok"]
    assert c.build_production_module("engine-unit", 0.5, machine_tier="assembling-machine-3",
                                     build_mode="instant")["ok"]
    # 槽位间隙最西一列要留给采矿穿越口
    cross_before = set(c.bm.cross_candidates())
    assert cross_before

    out = c.add_beacons(build_mode="instant", max_beacons=8)
    assert out["plan"]["beacons_added"] >= 2
    assert not out["run"]["left"], out
    assert c.bm.validate().ok
    # 槽位间隙里仍然留有可开穿越口的列
    assert set(c.bm.cross_candidates())
    built_beacons = [e for _, e in g.built if e["n"] == BEACON]
    assert len(built_beacons) == out["plan"]["beacons_added"]
    assert all(e["mo"] == [S3, S3] for e in built_beacons)

    # 若已有插件塔装的是 1 档速度插件，再跑一次会生成 fill 升级到 3 档
    for mr in c.bm.state.modules:
        for e in mr.entities:
            if e.name == BEACON:
                e.modules = [S1, S1]
    out2 = c.plan_beacons(max_beacons=0)
    assert out2["beacons_upgraded"] == len(built_beacons)
    assert out2["bom"][S3] == 2 * len(built_beacons)


def test_retrofit_skips_gas_sink_and_quota_by_default_and_supports_solar(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.power_nets = [{"id": 1, "production_w": 500_000, "consumption_w": 500_000}]
    c.init_main_bus(0, 0, ["iron-plate"])
    assert c.build_production_module("iron-gear-wheel", 2.0, machine_tier="assembling-machine-3",
                                     build_mode="instant")["ok"]
    # 标成定额产线后默认扫描跳过；显式指定 recipes 才给它加装
    c.bm.state.modules[0].info["quota"] = {"item": "iron-gear-wheel", "grant": 10}
    assert c.plan_beacons(max_beacons=4)["nothing"]
    pb = c.plan_beacons(recipes=["iron-gear-wheel"], max_beacons=2, power="solar")
    assert pb["beacons_added"] >= 1
    # 电网不足时 power="solar" 前置配太阳能场而不是蒸汽电站
    if any(s["kind"] in ("power", "solar") for s in pb["steps"]):
        assert pb["steps"][0]["kind"] == "solar"


def test_retrofit_beacons_never_cover_external_port_outside_tiles(tmp_path: Path) -> None:
    """折行电炉冶炼/炼钢的南侧外部进料口 outside() 格严禁被补摆插件塔压占。"""
    from server.geometry.templates.direct_insertion import SteelSpec, build_steel
    from server.geometry.templates.smelting import SmeltingSpec, build_smelting

    c, g = make(tmp_path)
    g.power_nets = [{"id": 1, "production_w": 5_000_000, "consumption_w": 500_000}]
    c.init_main_bus(0, 0, [], belt="express-transport-belt")
    bm = c._need_bus()
    bm.add_module(
        build_smelting(SmeltingSpec(product="iron-plate", furnaces=48, furnace="electric-furnace",
                                    belt="express-transport-belt", inserter="fast-inserter"), D),
        "smelt-fold", "smelting",
    )
    bm.add_module(
        build_steel(SteelSpec(pairs=24, furnace="electric-furnace",
                              belt="express-transport-belt", inserter="fast-inserter"), D),
        "steel-fold", "steel",
    )
    port_keep = {t for m in bm.state.modules for p in m.ports for t in (p.tile, p.outside())}
    plan = c.plan_beacons(max_beacons=20)
    assert plan["beacons_added"] >= 1
    from server.operations.evolution import plan_retrofit_beacons
    raw = plan_retrofit_beacons(c, max_beacons=20)
    for _, b_ent, p_ent in raw["placements"]:
        assert not (set(b_ent.tiles()) & port_keep), f"beacon at {b_ent.tile} covers port tile"
        if p_ent is not None:
            assert not (set(p_ent.tiles()) & port_keep), f"pole at {p_ent.tile} covers port tile"


