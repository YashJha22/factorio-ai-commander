"""原版 2.1 全对齐测试：原版卫星发射白瓶闭环、乏燃料棒后处理防堵回环、煤炭液化炼油块、
7 种纯流体直拉、倒桶模板、固体燃料轻/重油选项、以及绿板直插与炼油厂新建插件。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.geometry.bus_layout import BusManager, BusState
from server.rules.gamedata import GameData, bundled, overlay_live
from server.planning import BUS_KINDS, PlanContext, Planner, make_plan, module_layout, recipe_for
from server.rules.tech import TechState
from server.geometry.templates.base import check_power, simulate_flow, underground_pairs
from server.geometry.templates.direct_insertion import GreenCircuitSpec, build_green_circuit
from server.geometry.templates.fluidmod import FluidModSpec, build_fluidmod
from server.geometry.templates.fluids import check_fluids
from server.geometry.templates.nuclear import NuclearSpec, build_nuclear
from server.geometry.templates.refinery import (
    COAL_LIQ,
    GAS,
    HEAVY,
    LIGHT,
    LUBE,
    build_refinery,
    refinery_sizes,
)
from server.geometry.templates.utilities import FluidTankSpec, SiloSpec, build_fluid_tank, build_rocket_silo

D = bundled()


# ------------------------------------------------------------------ 1. 原版卫星发射白瓶闭环


def test_vanilla_space_science_detection_base_vs_sa() -> None:
    assert D.vanilla_space_science() == ("satellite", 1000, 100)
    sa_path = Path(__file__).parent / "data" / "sa_2_1_proto.json"
    raw = json.loads(sa_path.read_text(encoding="utf-8"))
    sa = overlay_live(D, recipes=raw["recipes"], machines=raw["machines"],
                      logistics=raw["logistics"], modules=raw["modules"])
    # 太空时代中不存在 satellite 配方、存在太空平台地基 → 不走原版卫星发射
    sa.recipes.pop("satellite", None)
    assert sa.vanilla_space_science() is None


def test_rocket_silo_four_input_auto_launch_layout_and_flow() -> None:
    spec = SiloSpec(
        items=["low-density-structure", "processing-unit", "rocket-fuel", "satellite"],
        rates={"low-density-structure": 0.5, "processing-unit": 0.5, "rocket-fuel": 0.5, "satellite": 0.0005},
        belt="express-transport-belt", inserter="fast-inserter", pole="small-electric-pole",
        auto_launch=True, modules=["productivity-module-3"] * 4,
    )
    lay = build_rocket_silo(spec, D)
    assert not lay.collisions(), lay.collisions()
    pw = check_power(lay, D)
    assert pw.ok and pw.components == 1, pw
    sim = simulate_flow(lay, D)
    assert sim.ok and sim.machines_ok == 1, sim.issues
    silo_ent = next(e for e in lay.entities if e.name == "rocket-silo")
    assert silo_ent.auto_launch is True
    assert silo_ent.to_spec().get("al") is True
    assert silo_ent.modules == ["productivity-module-3"] * 4
    # 上主总线校验通过
    bm = BusManager.create(0, 0, items=spec.items, belt="express-transport-belt", data=D)
    res = bm.add_module(lay, "silo-white", "silo")
    assert res.report.ok, res.report


def test_vanilla_space_science_pack_full_plan_and_bus() -> None:
    ctx = PlanContext(data=D, tech=TechState.everything(), power_ok=True, mine=True, modules="prod")
    p = make_plan(ctx, "space-science-pack", 0.5)
    silos = [s for s in p.steps if s.kind == "silo"]
    pads = [s for s in p.steps if s.kind == "landing"]
    assert len(silos) == 1
    assert silos[0].params.get("auto_launch") is True
    assert "satellite" in silos[0].inputs
    assert len(pads) == 1 and pads[0].item == "space-science-pack"
    # 全部总线模块上总线 0 碰撞校验通过，且 cargo-landing-pad 强制 2×2 偶格对齐（防止 2.1 静默偏移脱离机械臂）
    bm = BusManager(BusState(x0=0, B=0, end_x=10), D)
    for s in p.steps:
        if s.kind in BUS_KINDS and s.kind != "refinery":
            res = bm.add_module(module_layout(s.kind, s.params, D), s.id, s.kind)
            assert res.report.ok, (s.id, res.report)
    assert bm.validate().ok
    pad_m = next(m for m in bm.state.modules if m.kind == "landing")
    pad_e = next(e for e in pad_m.entities if e.name == "cargo-landing-pad")
    ins_e = next(e for e in pad_m.entities if e.name in D.inserters)
    assert pad_e.x % 2 == 0 and pad_e.y % 2 == 0
    assert (ins_e.x + 1, ins_e.y) in set(pad_e.tiles())


def test_vanilla_plan_research_with_white_science_auto_builds_silo() -> None:
    ctx = PlanContext(data=D, tech=TechState.everything(), power_ok=True, mine=True)
    rates = {
        "automation-science-pack": 0.1, "logistic-science-pack": 0.1,
        "chemical-science-pack": 0.1, "production-science-pack": 0.1,
        "utility-science-pack": 0.1, "space-science-pack": 0.1,
    }
    p = Planner(ctx).plan_research(rates, labs=6, tech="mining-productivity-4")
    assert any(s.kind == "silo" and s.params.get("auto_launch") for s in p.steps)
    assert any(s.kind == "landing" and s.item == "space-science-pack" for s in p.steps)
    assert any(s.kind == "lab_chain" for s in p.steps)


# ------------------------------------------------------------------ 2. 乏燃料棒后处理闭环


@pytest.mark.parametrize("reactors", [1, 2])
def test_nuclear_reprocessing_template_flow_fluids_and_power(reactors: int) -> None:
    lay = build_nuclear(NuclearSpec(reactors=reactors, reprocess=True), D)
    assert not lay.collisions(), lay.collisions()
    _, ug_issues = underground_pairs(lay, D)
    assert not ug_issues, ug_issues
    pw = check_power(lay, D)
    assert pw.ok and pw.components == 1, pw
    fl = check_fluids(lay.entities, D)
    assert fl.ok, fl.issues
    sim = simulate_flow(lay, D)
    assert sim.ok, sim.issues
    assert sim.port_items == {"out_u238": ["uranium-238"]}
    assert any(e.name == "centrifuge" and e.recipe == "nuclear-fuel-reprocessing" for e in lay.entities)
    assert sum(e.name == "steel-chest" for e in lay.entities) == 2  # 防堵溢流箱


def test_plan_nuclear_reprocess_builds_u238_return_link() -> None:
    ctx = PlanContext(data=D, tech=TechState.everything(), power_ok=True, mine=True)
    p = Planner(ctx).plan_nuclear(160.0, reprocess=True)
    nuc = next(s for s in p.steps if s.kind == "nuclear")
    assert nuc.params.get("reprocess") is True
    assert any(s.kind == "raw_lane" and s.item == "uranium-238" for s in p.steps)
    ret_links = [s for s in p.steps if s.kind == "belt_link" and s.params.get("from_port") == "out_u238"]
    assert len(ret_links) == 1 and ret_links[0].params.get("item") == "uranium-238"


# ------------------------------------------------------------------ 3. 煤炭液化炼油块


@pytest.mark.parametrize("dem,sink", [
    ({GAS: 20.0}, False),
    ({GAS: 20.0, LUBE: 10.0}, True),
    ({HEAVY: 20.0}, True),
    ({LIGHT: 20.0}, True),
    ({GAS: 40.0, LUBE: 10.0, HEAVY: 10.0, LIGHT: 10.0}, True),
])
def test_coal_liquefaction_refinery_layout_fluids_power_and_flow(dem: dict[str, float], sink: bool) -> None:
    spec, warns = refinery_sizes(dem, D, advanced=True, sink=sink, coal=True, modules=["productivity-module-3"] * 3)
    assert spec.recipe == COAL_LIQ and spec.steam_boilers >= 1
    assert any("25" in w for w in warns)
    lay = build_refinery(spec, D)
    assert not lay.collisions(), lay.collisions()
    pw = check_power(lay, D)
    assert pw.ok and pw.components == 1, pw
    fl = check_fluids(lay.entities, D)
    assert fl.ok, fl.issues
    sim = simulate_flow(lay, D)
    assert sim.ok, sim.issues
    in_names = {p.name for p in lay.ports if p.kind == "in"}
    assert in_names == {"coal", "water"}  # 无原油口


def test_plan_production_with_coal_liquefaction_mines_coal_not_crude() -> None:
    ctx = PlanContext(data=D, tech=TechState.everything(), power_ok=True, mine=True, oil_source="coal")
    p = make_plan(ctx, "plastic-bar", 0.5)
    ref = next(s for s in p.steps if s.kind == "refinery")
    assert ref.params["recipe"] == COAL_LIQ
    # 有给煤液化炼油块配的采煤步骤，且全计划无抽油机原油管线
    assert any(s.kind == "mining" and s.params.get("for") == ref.id for s in p.steps)
    assert not any("crude-oil" in e["items"] for s in p.steps for e in s.external)
    assert any(s.kind == "fluid" and s.params.get("for") == ref.id and "water" in s.title for s in p.steps)


# ------------------------------------------------------------------ 4. 7 种纯流体直拉 + 193/193 全覆盖


@pytest.mark.parametrize("fluid", ["water", "crude-oil", "petroleum-gas", "light-oil", "heavy-oil", "lubricant", "sulfuric-acid"])
def test_plan_production_pure_fluids_directly(fluid: str) -> None:
    ctx = PlanContext(data=D, tech=TechState.everything(), power_ok=True, mine=True)
    p = make_plan(ctx, fluid, 10.0)
    tank = next(s for s in p.steps if s.kind == "fluid_tank")
    lay = build_fluid_tank(FluidTankSpec(**{k: v for k, v in tank.params.items() if not k.startswith("_")}), D)
    assert not lay.collisions()
    assert check_fluids(lay.entities, D).ok
    assert any(s.kind == "fluid" and s.params.get("for") == tank.id for s in p.steps)
    if fluid not in ("water", "crude-oil"):
        assert any(s.kind == "refinery" for s in p.steps)


def test_vanilla_193_of_193_all_products_cover_solids_fluids_and_white_science() -> None:
    """原版 2.1 全部 185 固体 + 7 纯流体 + 白瓶 = 193 种产物 100% 可直接 make_plan。"""
    solids = sorted({p.name for r in D.recipes.values() for p in r.products if p.type == "item"})
    fluids = ["water", "crude-oil", "petroleum-gas", "light-oil", "heavy-oil", "lubricant", "sulfuric-acid"]
    targets = solids + fluids + ["space-science-pack"]
    ctx = PlanContext(data=D, tech=TechState.everything(), power_ok=True, mine=True)
    failed = []
    for t in targets:
        try:
            make_plan(ctx, t, 1.0 if D.is_fluid(t) else 0.01)
        except Exception as ex:  # noqa: BLE001
            failed.append((t, str(ex)))
    assert len(targets) == 193
    assert not failed, failed[:5]


# ------------------------------------------------------------------ 5. 倒桶 + 固体燃料选项 + 绿板/炼油新建插件


@pytest.mark.parametrize("recipe,fluid", [
    ("empty-water-barrel", "water"),
    ("empty-crude-oil-barrel", "crude-oil"),
    ("empty-heavy-oil-barrel", "heavy-oil"),
    ("empty-light-oil-barrel", "light-oil"),
    ("empty-petroleum-gas-barrel", "petroleum-gas"),
    ("empty-lubricant-barrel", "lubricant"),
    ("empty-sulfuric-acid-barrel", "sulfuric-acid"),
])
def test_empty_barrel_fluidmod_all_seven_fluids(recipe: str, fluid: str) -> None:
    spec = FluidModSpec(recipe=recipe, machine="assembling-machine-3", machines=2, rate=2.0,
                        belt="express-transport-belt", inserter="fast-inserter",
                        long_inserter="long-handed-inserter", pole="small-electric-pole")
    lay = build_fluidmod(spec, D)
    assert not lay.collisions(), lay.collisions()
    pw = check_power(lay, D)
    assert pw.ok and pw.components == 1, pw
    fl = check_fluids(lay.entities, D)
    assert fl.ok, fl.issues
    sim = simulate_flow(lay, D)
    assert sim.ok and sim.machines_ok == 2, sim.issues
    assert sim.port_items == {"out": ["barrel"]}
    assert any(p.kind == "out" and p.external and p.items == [fluid] for p in lay.ports)


@pytest.mark.parametrize("sf_opt,expected_recipe", [
    ("gas", "solid-fuel-from-petroleum-gas"),
    ("light", "solid-fuel-from-light-oil"),
    ("heavy", "solid-fuel-from-heavy-oil"),
])
def test_solid_fuel_recipe_option(sf_opt: str, expected_recipe: str) -> None:
    ctx = PlanContext(data=D, tech=TechState.everything(), power_ok=True, mine=True, solid_fuel=sf_opt)
    p = make_plan(ctx, "solid-fuel", 0.5)
    sf = next(s for s in p.steps if s.item == "solid-fuel")
    assert sf.params["recipe"] == expected_recipe


def test_green_circuit_and_refinery_accept_new_build_modules() -> None:
    bare = build_green_circuit(GreenCircuitSpec(circuit_machines=2, assembler="assembling-machine-3",
                                                inserter="fast-inserter"), D)
    modded = build_green_circuit(GreenCircuitSpec(circuit_machines=2, assembler="assembling-machine-3",
                                                  inserter="fast-inserter", modules=["productivity-module-3"] * 4), D)
    assert all(e.modules == ["productivity-module-3"] * 4 for e in modded.entities if e.name == "assembling-machine-3")
    # 产能插件下单位产出的铜板需求显著低于裸配（双重产能节省）
    cu_per_bare = next(p.rate for p in bare.ports if p.name == "copper") / next(p.rate for p in bare.ports if p.name == "out")
    cu_per_mod = next(p.rate for p in modded.ports if p.name == "copper") / next(p.rate for p in modded.ports if p.name == "out")
    assert cu_per_mod < cu_per_bare * 0.65

    ctx = PlanContext(data=D, tech=TechState.everything(), power_ok=True, mine=True, modules="prod")
    p_ec = make_plan(ctx, "electronic-circuit", 1.0)
    ec = next(s for s in p_ec.steps if s.kind == "circuit")
    assert ec.params.get("modules") == ["productivity-module-3"] * 4
    p_pl = make_plan(ctx, "plastic-bar", 1.0)
    ref = next(s for s in p_pl.steps if s.kind == "refinery")
    assert ref.params.get("modules") == ["productivity-module-3"] * 3
    rlay = module_layout("refinery", ref.params, D)
    assert all(e.modules == ["productivity-module-3"] * 3 for e in rlay.entities if e.name == "oil-refinery")
