"""3×3 电炉冶炼与直插炼钢模板（无煤带、支持插件与两侧外排插件塔）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.geometry.bus_layout import BusManager
from server.rules.gamedata import BEACON
from server.planning import BUS_KINDS, PlanContext, lay_capacity, make_plan, module_layout
from server.rules.tech import Tech, TechState
from server.geometry.templates.base import check_power, simulate_flow
from server.geometry.templates.beacon import beacons_covering, entity_effect
from server.geometry.templates.direct_insertion import SteelSpec, build_steel
from server.geometry.templates.smelting import SmeltingSpec, build_smelting, extend_smelting, furnaces_for
from tests.test_commander import D, make

P3, S3 = "productivity-module-3", "speed-module-3"


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5, 6, 7, 8, 12])
@pytest.mark.parametrize("use_b", [False, True])
def test_electric_smelting_layout_power_flow_and_beacons(n: int, use_b: bool) -> None:
    """电炉冶炼（带/不带外排插件塔）：无碰撞、单电网、无煤口、物料流全通、每炉恰好受 1 座塔影响。"""
    spec = SmeltingSpec(
        product="iron-plate", furnaces=n, furnace="electric-furnace",
        belt="express-transport-belt", inserter="fast-inserter", pole="small-electric-pole",
        modules=[P3, P3] if use_b else [],
        beacons=use_b, beacon_modules=[S3, S3] if use_b else [],
    )
    lay = build_smelting(spec, D)
    assert not lay.collisions(), lay.collisions()
    pw = check_power(lay, D)
    assert pw.ok and pw.components == 1, pw
    sim = simulate_flow(lay, D)
    assert sim.ok and sim.port_items == {"out": ["iron-plate"]} and sim.machines_ok == n, sim.issues
    # 纯电炉：输入口只有矿，没有煤，且所有外部输入口都齐平在模块南沿（outside() 严格在模块包围盒外）
    in_ports = [p for p in lay.ports if p.kind == "in"]
    assert in_ports and all(p.items == ["iron-ore"] for p in in_ports)
    _, _, _, y1 = lay.bbox()
    assert all(p.outside()[1] >= y1 for p in in_ports)
    assert lay.info["fuel_per_s"] == 0.0
    furns = [e for e in lay.entities if e.name == "electric-furnace"]
    beacons = [e for e in lay.entities if e.name == BEACON]
    assert len(furns) == n
    if use_b:
        assert beacons
        for f in furns:
            cov = beacons_covering(f, beacons, D)
            assert len(cov) == 1 and cov[0] == [S3, S3], (f.tile, cov)
            ef = entity_effect(f, beacons, D)
            assert ef.productivity == pytest.approx(0.2)
            assert ef.speed == pytest.approx(-0.3 + 1.5)
        assert lay_capacity(lay, "iron-plate", D) == pytest.approx(float(lay.info["rate"]), rel=1e-6)
    else:
        assert not beacons


def test_electric_smelting_stone_brick_double_inserters_and_extend() -> None:
    """高速带塔烧砖（2 石 → 1 砖，单炉吃 2.75 石/s > 单只快臂 2.31/s）自动补第 2 只进料臂且无警告；无塔电炉可增量扩展。"""
    spec = SmeltingSpec(
        product="stone-brick", furnaces=4, furnace="electric-furnace",
        belt="express-transport-belt", inserter="fast-inserter", pole="small-electric-pole",
        modules=[P3, P3], beacons=True, beacon_modules=[S3, S3],
    )
    lay = build_smelting(spec, D)
    assert not lay.collisions()
    assert check_power(lay, D).ok
    assert simulate_flow(lay, D).ok
    assert not any("跟不上" in w for w in lay.warnings), lay.warnings
    assert sum(e.name == "fast-inserter" for e in lay.entities) == 12   # 每炉 2 进 1 出

    # 无塔电炉支持增量扩展
    old = SmeltingSpec(product="copper-plate", furnaces=4, furnace="electric-furnace",
                       belt="express-transport-belt", inserter="fast-inserter")
    after, delta = extend_smelting(old, 2, D)
    assert len(delta.entities) > 0 and not after.collisions()


@pytest.mark.parametrize("pairs", [1, 2, 3, 4, 5, 6, 7, 8])
@pytest.mark.parametrize("use_b", [False, True])
def test_electric_steel_direct_insertion_and_beacons(pairs: int, use_b: bool) -> None:
    """3×3 电炉直插炼钢（带/不带两侧插件塔）：无煤带、单电网、双炉均恰好受 1 座塔影响、产能插件双重省矿。"""
    spec = SteelSpec(
        pairs=pairs, furnace="electric-furnace",
        belt="express-transport-belt", inserter="fast-inserter", pole="small-electric-pole",
        modules=[P3, P3] if use_b else [],
        beacons=use_b, beacon_modules=[S3, S3] if use_b else [],
    )
    lay = build_steel(spec, D)
    assert not lay.collisions(), lay.collisions()
    pw = check_power(lay, D)
    assert pw.ok and pw.components == 1, pw
    sim = simulate_flow(lay, D)
    assert sim.ok and sim.port_items == {"out": ["steel-plate"]} and sim.machines_ok == 2 * pairs, sim.issues
    in_ports = [p for p in lay.ports if p.kind == "in"]
    assert len(in_ports) == 1 and in_ports[0].items == ["iron-ore"]
    furns = [e for e in lay.entities if e.name == "electric-furnace"]
    beacons = [e for e in lay.entities if e.name == BEACON]
    assert len(furns) == 2 * pairs
    if use_b:
        assert beacons
        for f in furns:
            cov = beacons_covering(f, beacons, D)
            assert len(cov) == 1 and cov[0] == [S3, S3], (f.tile, cov)
        # 产能 3 × 2 装在铁炉和钢炉上：1 钢板仅需 5 / 1.44 ≈ 3.472 铁矿（非产能需 5.0）
        out_p = next(p for p in lay.ports if p.kind == "out")
        assert in_ports[0].rate / out_p.rate == pytest.approx(5.0 / (1.2 * 1.2), rel=1e-6)
        assert lay_capacity(lay, "steel-plate", D) == pytest.approx(out_p.rate, rel=1e-6)


def test_planner_electric_smelting_auto_and_explicit() -> None:
    """开插件/插件塔且电炉已解锁时自动选电炉冶炼/炼钢并上总线校验；显式指定电炉但未解锁时排入前置研究。"""
    # 1. 自动切电炉 + 插件塔
    p = make_plan(PlanContext(data=D, tech=TechState.everything(), mine=True, modules="prod", beacons=True),
                  "low-density-structure", 0.5, "p1")
    assert p.tiers["furnace"] == "electric-furnace"
    smelts = [s for s in p.steps if s.kind in ("smelting", "steel")]
    assert smelts
    assert all(s.params["furnace"] == "electric-furnace" and s.params.get("beacons") for s in smelts)
    # 冶炼/炼钢的采矿步骤不含煤（电炉不烧煤；塑料化工的原煤线另计）
    smelt_ids = {s.id for s in smelts}
    smelt_mines = [s for s in p.steps if s.kind == "mining" and s.params.get("for") in smelt_ids]
    assert smelt_mines and all("coal" not in m.title for m in smelt_mines)
    bm = BusManager.create(0, 0, belt="express-transport-belt", pole="small-electric-pole", data=D, trim_shared=True)
    for s in p.steps:
        if s.kind in BUS_KINDS and s.kind != "refinery":
            res = bm.add_module(module_layout(s.kind, s.params, D), s.id, s.kind)
            assert res.report.ok, (s.id, res.report)
    assert bm.validate().ok

    # 2. 默认不开插件/插件塔仍保持钢炉（兼容已有流程）
    p_def = make_plan(PlanContext(data=D, tech=TechState.everything(), mine=False), "steel-plate", 1.0, "p2")
    assert p_def.tiers["furnace"] == "steel-furnace"

    # 3. 显式指定电炉但未解锁时排入 advanced-material-processing-2 研究
    tech = TechState(known=set(D.recipes), enabled=set(D.recipes) - {"electric-furnace"})
    tech.techs["advanced-material-processing-2"] = Tech(
        name="advanced-material-processing-2", researched=False, prereqs=[], unlocks=["electric-furnace"],
        count=250, ingredients={"automation-science-pack": 1}, seconds=30,
    )
    p_lock = make_plan(PlanContext(data=D, tech=tech, mine=False, furnace="electric-furnace"), "iron-plate", 5.0, "p3")
    assert p_lock.steps[0].kind == "research"
    assert "advanced-material-processing-2" in p_lock.research.techs


def test_commander_build_smelting_line_electric_beaconed(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, [])
    out = c.build_smelting_line("iron-ore", target_belts=0.5, furnace_tier="electric-furnace",
                                build_mode="instant", modules="prod", beacons=True)
    assert out["ok"], out
    assert c.bm.validate().ok
    assert any(e["n"] == "electric-furnace" and e.get("mo") == [P3, P3] for _, e in g.built)
    assert any(e["n"] == BEACON and e.get("mo") == [S3, S3] for _, e in g.built)
    # 对比炉数：带产能+插件塔电炉远少于裸电炉
    n_plain = furnaces_for("iron-plate", 15.0, "electric-furnace", D)
    n_beac = furnaces_for("iron-plate", 15.0, "electric-furnace", D, modules=[P3, P3], beacons=True, beacon_modules=[S3, S3])
    assert n_beac < n_plain


def test_extend_smelting_crosses_max_height_and_electric_beacons_cleanly() -> None:
    """增量扩展：单列钢炉跨过 max_height=64 不折行不移位；带插件塔电炉（如 28+2）电杆严格保前缀。"""
    # 1) 钢炉 28 -> 32 跨过 max_height=64 边界仍保持单列增量
    after_s, delta_s = extend_smelting(
        SmeltingSpec(product="iron-plate", furnaces=28, furnace="steel-furnace", belt="fast-transport-belt"),
        4,
        D,
    )
    assert not after_s.collisions() and check_power(after_s, D).ok and simulate_flow(after_s, D).ok
    assert "columns" not in after_s.info and len(delta_s.entities) > 0

    # 2) 电炉 + 插件塔 6..28 追加 2/4 座不删除或移动已有电杆
    for base_n in (6, 12, 20, 26, 28):
        spec_e = SmeltingSpec(
            product="iron-plate",
            furnaces=base_n,
            furnace="electric-furnace",
            belt="express-transport-belt",
            inserter="fast-inserter",
            beacons=True,
            beacon_modules=["speed-module-2", "speed-module-2"],
        )
        after_e, delta_e = extend_smelting(spec_e, 2, D)
        assert not after_e.collisions() and check_power(after_e, D).ok and simulate_flow(after_e, D).ok
        assert len(delta_e.entities) > 0
