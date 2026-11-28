"""原版 2.1 全配方覆盖（185/185）、8 原料多带干式组装（蜘蛛机甲）、重油外导炼油块与科瓦雷克斯浓缩。"""

from __future__ import annotations

import pytest

from server.geometry.bus_layout import BusManager, BusState
from server.rules.gamedata import bundled
from server.planning import BUS_KINDS, PlanContext, make_plan, module_layout, recipe_for
from server.rules.tech import TechState
from server.geometry.templates.base import check_power, simulate_flow, underground_pairs
from server.geometry.templates.centrifuge import CENTRIFUGE, KOVAREX_RECIPE, U235, U238, KovarexSpec, build_kovarex, kovarex_for
from server.geometry.templates.fluidmod import FluidModSpec, build_fluidmod
from server.geometry.templates.fluids import check_fluids
from server.geometry.templates.refinery import HEAVY, build_refinery, refinery_sizes

D = bundled()


def test_cliff_explosives_uses_empty_barrel_not_filtered_out() -> None:
    """悬崖炸药依赖空桶 barrel（不以 -barrel 结尾），求解器与规划器均可正常规划并上总线。"""
    p = make_plan(PlanContext(data=D, tech=TechState.everything(), power_ok=True, mine=True),
                  "cliff-explosives", 0.05)
    assert any(s.item == "cliff-explosives" for s in p.steps)
    bm = BusManager(BusState(x0=0, B=0, end_x=10), D)
    for s in p.steps:
        if s.kind in BUS_KINDS and s.kind != "refinery":
            res = bm.add_module(module_layout(s.kind, s.params, D), s.id, s.kind)
            assert res.report.ok, (s.id, res.report)
    assert bm.validate().ok


@pytest.mark.parametrize("dem,sink", [
    ({HEAVY: 25.0}, False),
    ({HEAVY: 5.0}, True),
    ({HEAVY: 10.0, "lubricant": 5.0}, True),
    ({HEAVY: 10.0, "light-oil": 10.0, "petroleum-gas": 10.0}, False),
])
def test_refinery_heavy_oil_export_with_and_without_sink(dem: dict[str, float], sink: bool) -> None:
    """重油外导炼油块（含带余气发电槽跨越水/石油气总管的地下管）零碰撞、单电网、管网无串液。"""
    spec, _ = refinery_sizes(dem, D, advanced=True, sink=sink)
    assert HEAVY in spec.exports
    lay = build_refinery(spec, D)
    assert not lay.collisions(), lay.collisions()
    pw = check_power(lay, D)
    assert pw.ok and pw.components == 1, pw
    fl = check_fluids(lay.entities, D)
    assert fl.ok, fl.issues


def test_heavy_oil_barrel_plan_validates() -> None:
    p = make_plan(PlanContext(data=D, tech=TechState.everything(), power_ok=True, mine=True),
                  "heavy-oil-barrel", 0.1)
    refs = [s for s in p.steps if s.kind == "refinery"]
    assert refs and HEAVY in refs[0].outputs
    for s in refs:
        lay = module_layout(s.kind, s.params, D)
        assert not lay.collisions()
        assert check_fluids(lay.entities, D).ok


@pytest.mark.parametrize("n", [1, 2, 3])
def test_fluidmod_eight_input_dry_spidertron(n: int) -> None:
    """8 种固体原料的蜘蛛机甲干式多带模块：无碰撞、单电网、8 种原料全部到达且输出口不混料。"""
    spec = FluidModSpec(recipe="spidertron", machine="assembling-machine-3", machines=n, rate=0.05 * n,
                        dry=True, belt="express-transport-belt", inserter="fast-inserter",
                        long_inserter="long-handed-inserter", pole="small-electric-pole")
    lay = build_fluidmod(spec, D)
    assert not lay.collisions(), lay.collisions()
    _, u_issues = underground_pairs(lay, D)
    assert not u_issues, u_issues
    pw = check_power(lay, D)
    assert pw.ok and pw.components == 1, pw
    sim = simulate_flow(lay, D)
    assert sim.ok and sim.machines_ok == n, sim.issues
    assert sim.port_items == {"out": ["spidertron"]}
    # 上主总线校验通过
    bm = BusManager.create(0, 0, items=sorted(p.items[0] for p in lay.ports if p.kind == "in" and not p.external),
                           belt="express-transport-belt", data=D)
    res = bm.add_module(lay, "spider", "fluidmod")
    assert res.report.ok, res.report


@pytest.mark.parametrize("n", [1, 2, 4])
def test_kovarex_closed_loop_layout_and_bus(n: int) -> None:
    """科瓦雷克斯闭环浓缩模块：零碰撞、单电网、催化 U-235 优先回环且只从顶部溢出导出净产出。"""
    spec = KovarexSpec(centrifuges=n, belt="express-transport-belt", inserter="fast-inserter",
                       long_inserter="long-handed-inserter", pole="small-electric-pole")
    lay = build_kovarex(spec, D)
    assert not lay.collisions(), lay.collisions()
    pw = check_power(lay, D)
    assert pw.ok and pw.components == 1, pw
    sim = simulate_flow(lay, D)
    assert sim.ok and sim.machines_ok == n, sim.issues
    assert sim.port_items == {"out_u235": [U235]}
    assert sum(e.name == CENTRIFUGE for e in lay.entities) == n
    assert kovarex_for(0.03, D) == 2
    # 接入主总线校验通过
    bm = BusManager.create(0, 0, items=[U235, U238], belt="express-transport-belt", data=D)
    res = bm.add_module(lay, "kov", "kovarex")
    assert res.report.ok, res.report


def test_atomic_bomb_and_high_u235_plans_use_kovarex() -> None:
    """高 U-235 需求自动挂接科瓦雷克斯浓缩，且上游自动补基础铀处理供给 U-238 与启动种子。"""
    p = make_plan(PlanContext(data=D, tech=TechState.everything(), power_ok=True, mine=True),
                  "atomic-bomb", 0.01)
    assert any(s.kind == "kovarex" for s in p.steps)
    assert any(s.kind == "uranium" for s in p.steps)
    assert KOVAREX_RECIPE in p.steps[next(i for i, s in enumerate(p.steps) if s.kind == "kovarex")].params["_recipes"]


def test_base_2_1_full_solid_recipe_coverage() -> None:
    """Factorio 2.1 原版全部 185 种可制造固体物品（不含太空独占白瓶）在 0.01/s 下 100% 规划成功。"""
    items = sorted({
        p.name
        for rn, r in D.recipes.items()
        if not (set(r.categories) & {"recycling", "parameters"})
        and not rn.startswith("empty-")
        for p in r.products
        if p.type == "item" and not D.is_fluid(p.name)
        and p.name not in {"space-science-pack"}
    })
    failed: list[tuple[str, str]] = []
    tested = 0
    for it in items:
        if recipe_for(it, D) is None:
            continue
        tested += 1
        try:
            make_plan(PlanContext(data=D, tech=TechState.everything(), power_ok=True, mine=True), it, 0.01)
        except Exception as ex:  # noqa: BLE001
            failed.append((it, str(ex)))
    assert tested >= 185
    assert not failed, f"规划失败 {len(failed)} 项: {failed[:5]}"
