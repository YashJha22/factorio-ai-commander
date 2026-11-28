"""Space Age 全行星生产模板、电力扩容、求解器、规划器与补给器综合测试（Track B）。

使用 `GameData.load_space_age()`（真实 Factorio 2.1.24 Space Age 原型导出）离线验证：
1. `server/upgrade.py`：Vulcanus 硫酸中和发电不截断、行星日照系数、加热塔、聚变、Fulgora 雷电储能；
2. 六大 Space Age 生产/能源/农业/回收/生物实验室模板：零碰撞、单连通供电网、精确 2.1.24 流体网络、物料流与 Aquilo 防冻热管；
3. `server/solver.py`：全 5 颗行星 + 太空平台配方过滤、跨星进口、营养物/生物流质燃料核算与全 280+ 可合成物品求解；
4. `server/planner.py`：全 5 种 SA 科技瓶（各自母星）、全 13 种 SA 流体、12 瓶生物实验室研究、行星自动能源与全部 288 种可合成物品规划；
5. `server/supply.py` 与 `server/fluid_supply.py`：硬矿大型采矿机升级、多行星近海流体与气泉/卤水喷口识别。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import json

import pytest

from server.logistics.fluid import FluidSupplier
from server.rules.gamedata import GameData
from server.planning import PlanContext, Planner, module_layout
from server.geometry.solver import SolveRequest, SolverError, solve
from server.logistics.mining import Supplier
from server.rules.tech import TechState
from server.geometry.templates.base import check_power, simulate_flow
from server.geometry.templates.mining import MineSpec
from server.geometry.templates.sa_agriculture import AgFarmSpec, build_ag_farm
from server.geometry.templates.sa_biolab import BiolabSpec, CaptiveSpawnerSpec, build_biolab_array, build_captive_spawner
from server.geometry.templates.sa_machines import (
    BiochamberSpec,
    ChemFluidSpec,
    CryoSpec,
    EmpSpec,
    FoundrySpec,
    add_heat_pipes,
    build_biochamber_row,
    build_chem_fluid_row,
    build_cryogenic_row,
    build_emp_row,
    build_foundry_row,
    check_sa_fluids,
)
from server.geometry.templates.sa_mining import BIG_DRILL, BigMineSpec, build_big_mine
from server.geometry.templates.sa_power import (
    build_fulgora_lightning_power,
    build_fusion_power,
    build_heating_tower_power,
    build_vulcanus_acid_power,
)
from server.geometry.templates.sa_recycler import SCRAP_OUTPUTS, ScrapSortSpec, build_scrap_recycler
from server.geometry.upgrade_math import power_capacity_w

SA_DATA = GameData.load_space_age()
ALL_PACKS = [
    "automation-science-pack",
    "logistic-science-pack",
    "military-science-pack",
    "chemical-science-pack",
    "production-science-pack",
    "utility-science-pack",
    "space-science-pack",
    "metallurgic-science-pack",
    "electromagnetic-science-pack",
    "agricultural-science-pack",
    "cryogenic-science-pack",
    "promethium-science-pack",
]
SA_FLUIDS = [
    "lava",
    "molten-iron",
    "molten-copper",
    "holmium-solution",
    "electrolyte",
    "ammoniacal-solution",
    "ammonia",
    "fluorine",
    "lithium-brine",
    "fluoroketone-cold",
    "fluoroketone-hot",
    "thruster-fuel",
    "thruster-oxidizer",
]
RAW_NON_CRAFT = {
    "crude-oil",
    "copper-ore",
    "carbonic-asteroid-chunk",
    "metallic-asteroid-chunk",
    "oxide-asteroid-chunk",
    "coal",
}


_SA_EXPORT = json.loads((Path(__file__).parent / "data" / "sa_2_1_proto.json").read_text(encoding="utf-8"))


def _all_tech() -> TechState:
    t = TechState.from_export(_SA_EXPORT["technologies"], _SA_EXPORT["recipes"])
    for tech in t.techs.values():
        tech.researched = True
        t.enabled |= set(tech.unlocks)
    t.enabled |= set(SA_DATA.recipes.keys())
    t.known |= set(SA_DATA.recipes.keys())
    return t


def _assert_layout_clean(lay, *, check_flow: bool = False, check_heat: bool = False) -> None:
    assert lay.collisions() == [], f"{lay.name} collisions: {lay.collisions()[:5]}"
    pw = check_power(lay, SA_DATA)
    assert pw.unpowered == [], f"{lay.name} unpowered: {pw.unpowered[:5]}"
    assert pw.components <= 1, f"{lay.name} disconnected power: {pw.components}"
    fl = check_sa_fluids(lay.entities, SA_DATA)
    assert fl.ok, f"{lay.name} fluid issues: {[i.detail for i in fl.issues[:5]]}"
    if check_flow:
        frep = simulate_flow(lay, SA_DATA)
        assert frep.ok, f"{lay.name} flow issues: {[i.detail for i in frep.issues[:5]]}"
    if check_heat:
        assert lay.info.get("unheated", 0) == 0, f"{lay.name} unheated entities: {lay.info}"
        assert lay.info.get("heat_components", 0) <= 1, f"{lay.name} split heat network: {lay.info}"


# ---------------------------------------------------------------------------
# 1. server/upgrade.py 行星发电容量估算
# ---------------------------------------------------------------------------


def test_upgrade_vulcanus_acid_power_not_clamped() -> None:
    # 0 热交换器 + 1 硫酸中和化工厂 + 30 汽轮机 → 应按 30 × 5.82 MW 算，不被 heat_exchangers 截成 0！
    turb_w = 30 * 5_820_000.0
    budget = {"generators": {"steam-turbine": {"n": 30, "w": turb_w}}, "heat_exchangers": 0, "acid_steam_plants": 1}
    cap_mw = power_capacity_w(budget, SA_DATA, surface="vulcanus") / 1e6
    assert cap_mw > 170.0
    # 母星无硫酸中和且无热交换器时仍截为 0（保持原版口径）
    assert power_capacity_w({"generators": {"steam-turbine": {"n": 30, "w": turb_w}}, "heat_exchangers": 0}, SA_DATA, surface="nauvis") == 0.0


def test_upgrade_solar_heating_fusion_lightning() -> None:
    sol = {"generators": {"solar-panel": {"n": 100, "w": 0.0}}}
    base_solar = power_capacity_w(sol, SA_DATA, surface="nauvis")
    vulc_solar = power_capacity_w(sol, SA_DATA, surface="vulcanus")
    gleba_solar = power_capacity_w(sol, SA_DATA, surface="gleba")
    fulg_solar = power_capacity_w(sol, SA_DATA, surface="fulgora")
    aq_solar = power_capacity_w(sol, SA_DATA, surface="aquilo")
    assert base_solar > 0
    assert vulc_solar == pytest.approx(base_solar * 4.0)
    assert gleba_solar == pytest.approx(base_solar * 0.5)
    assert fulg_solar == pytest.approx(base_solar * 0.2)
    assert aq_solar == pytest.approx(base_solar * 0.01)

    # 加热塔热功率封顶（2 塔 = 80 MW，即使挂 12 台热交换器与 24 台汽轮机也封顶在 80 MW）
    ht_budget = {
        "generators": {"steam-turbine": {"n": 24, "w": 24 * 5_820_000.0}},
        "heating_towers": 2,
        "heat_exchangers": 12,
        "reactors": 0,
    }
    ht_mw = power_capacity_w(ht_budget, SA_DATA, surface="gleba") / 1e6
    assert ht_mw == pytest.approx(80.0)

    # 聚变发电（1 堆最多带 100 MW）
    fus_budget = {"generators": {"fusion-generator": {"n": 4, "w": 200_000_000.0}}, "fusion_reactors": 1}
    fus_mw = power_capacity_w(fus_budget, SA_DATA, surface="aquilo") / 1e6
    assert fus_mw == pytest.approx(100.0)

    # Fulgora 避雷收集器 + 蓄电池
    lig_mw = power_capacity_w({"lightning_collectors": 4, "accumulators": 200}, SA_DATA, surface="fulgora") / 1e6
    assert 10.0 <= lig_mw <= 12.1


# ---------------------------------------------------------------------------
# 2. 六大 Space Age 生产 / 能源 / 农业 / 回收 / 生物实验室模板
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "recipe,beacons,check_flow",
    [
        ("casting-iron", False, False),
        ("molten-iron-from-lava", False, False),
        ("casting-low-density-structure", False, True),
        ("big-mining-drill", False, True),
        ("metallurgic-science-pack", True, True),
    ],
)
def test_foundry_templates(recipe: str, beacons: bool, check_flow: bool) -> None:
    lay = build_foundry_row(
        FoundrySpec(
            recipe=recipe,
            machines=2,
            rate=1.0,
            beacons=beacons,
            beacon_modules=["speed-module-2", "speed-module-2"] if beacons else [],
            modules=["productivity-module-2"] * 4 if recipe == "metallurgic-science-pack" else [],
        ),
        SA_DATA,
    )
    _assert_layout_clean(lay, check_flow=check_flow)


@pytest.mark.parametrize(
    "recipe,check_flow",
    [
        ("electrolyte", False),
        ("electromagnetic-science-pack", True),
        ("supercapacitor", True),
        ("quantum-processor", True),
    ],
)
def test_emp_templates(recipe: str, check_flow: bool) -> None:
    lay = build_emp_row(EmpSpec(recipe=recipe, machines=2, rate=0.5), SA_DATA)
    _assert_layout_clean(lay, check_flow=check_flow)
    if recipe == "quantum-processor":
        solid_ports = [p for p in lay.ports if p.kind == "in" and not p.external]
        assert len(solid_ports) == 5


@pytest.mark.parametrize(
    "recipe,target,egg_burner,check_flow",
    [
        ("bioflux", None, False, True),
        ("agricultural-science-pack", None, True, True),
        ("pentapod-egg", None, True, False),
        ("yumako-processing", "yumako-mash", False, True),
        ("biolubricant", None, False, True),
    ],
)
def test_biochamber_templates(recipe: str, target: str | None, egg_burner: bool, check_flow: bool) -> None:
    lay = build_biochamber_row(
        BiochamberSpec(recipe=recipe, machines=2, rate=1.0, target=target, egg_burner=egg_burner), SA_DATA
    )
    _assert_layout_clean(lay, check_flow=check_flow)
    purge_ins = [e for e in lay.entities if e.spoil_priority == "spoiled-first"]
    assert len(purge_ins) == 2
    assert any(p.name == "in_nutrients" and p.items == ["nutrients"] for p in lay.ports)


@pytest.mark.parametrize(
    "recipe,check_flow",
    [
        ("cryogenic-science-pack", True),
        ("fluoroketone", False),
        ("fluoroketone-cooling", False),
        ("railgun-turret", True),
        ("ammoniacal-solution-separation", False),
    ],
)
def test_cryo_templates_with_aquilo_heat(recipe: str, check_flow: bool) -> None:
    lay = build_cryogenic_row(CryoSpec(recipe=recipe, machines=2, rate=0.5, aquilo_heat=True), SA_DATA)
    _assert_layout_clean(lay, check_flow=check_flow, check_heat=True)
    assert lay.info["heat_pipes"] > 0


def test_chem_fluid_ice_melting() -> None:
    lay = build_chem_fluid_row(ChemFluidSpec(recipe="ice-melting", machines=2, rate=20.0, aquilo_heat=True), SA_DATA)
    _assert_layout_clean(lay, check_heat=True)
    assert any(p.kind == "out" and p.items == ["water"] for p in lay.ports)


def test_big_mine_recycler_ag_biolab_captive_and_power_templates() -> None:
    # Big mining drill (hard-solid tungsten + fluid uranium + aquilo heat)
    for res in ("tungsten-ore", "scrap", "uranium-ore"):
        mlay = build_big_mine(BigMineSpec(resource=res, drills=3, aquilo_heat=(res == "tungsten-ore")), SA_DATA)
        _assert_layout_clean(mlay, check_heat=(res == "tungsten-ore"))
        assert mlay.info["resource_drain"] == 0.5

    # Fulgora scrap recycler with all 12 outputs + void loop
    rlay = build_scrap_recycler(ScrapSortSpec(recyclers=4, outputs=list(SCRAP_OUTPUTS)), SA_DATA)
    _assert_layout_clean(rlay)
    assert len([p for p in rlay.ports if p.kind == "out"]) == 12
    assert sum(1 for e in rlay.entities if e.role == "void-recycler") == 2

    # Gleba agriculture farm
    for crop in ("yumako", "jellynut", "wood"):
        alay = build_ag_farm(AgFarmSpec(crop=crop, towers=3), SA_DATA)
        _assert_layout_clean(alay)
        assert any(e.spoil_priority == "spoiled-first" for e in alay.entities)

    # 4 planet power templates
    vlay = build_vulcanus_acid_power(100.0, SA_DATA)
    _assert_layout_clean(vlay)
    assert any(e.recipe == "acid-neutralisation" for e in vlay.entities)

    hlay = build_heating_tower_power(80.0, SA_DATA, aquilo_heat=True)
    _assert_layout_clean(hlay, check_heat=True)

    flay = build_fulgora_lightning_power(20.0, SA_DATA, use_collector=True)
    _assert_layout_clean(flay)

    fuslay = build_fusion_power(200.0, SA_DATA, aquilo_heat=True)
    _assert_layout_clean(fuslay, check_heat=True)
    assert fuslay.info["fusion_reactors"] == 2 and fuslay.info["fusion_generators"] == 4

    # Biolab with all 12 science packs
    blay = build_biolab_array(BiolabSpec(labs=4, packs=ALL_PACKS), SA_DATA)
    _assert_layout_clean(blay, check_flow=True)
    assert len([p for p in blay.ports if p.kind == "in"]) == 12

    # Captive biter spawner with 4 laser guard turrets + egg burner
    clay = build_captive_spawner(CaptiveSpawnerSpec(count=2, turrets_per_spawner=4, egg_burner=True), SA_DATA)
    _assert_layout_clean(clay)
    assert clay.info["turrets"] == 8

    # Standalone add_heat_pipes with tower attachment preserves port exits
    hl = add_heat_pipes(build_foundry_row(FoundrySpec(recipe="casting-iron", machines=2, rate=5.0), SA_DATA), SA_DATA, attach_tower=True)
    _assert_layout_clean(hl, check_heat=True)
    assert any(e.name == "heating-tower" for e in hl.entities)


# ---------------------------------------------------------------------------
# 3. Solver 全行星与 Space Age 全物品验证
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pack,surface,expected_machine",
    [
        ("metallurgic-science-pack", "vulcanus", "foundry"),
        ("electromagnetic-science-pack", "fulgora", "electromagnetic-plant"),
        ("agricultural-science-pack", "gleba", "biochamber"),
        ("cryogenic-science-pack", "aquilo", "cryogenic-plant"),
        ("promethium-science-pack", "space-platform", "cryogenic-plant"),
    ],
)
def test_solver_five_sa_science_packs(pack: str, surface: str, expected_machine: str) -> None:
    res = solve(SolveRequest(product=pack, rate=0.1, surface=surface), SA_DATA)
    assert expected_machine in res.total_machines
    assert res.step(pack).outputs[pack] == pytest.approx(0.1, rel=1e-4)
    if surface == "gleba":
        assert res.fuel.get("nutrients", 0.0) > 0.0


def test_solver_surface_conditions_and_interplanetary_imports() -> None:
    # 表面条件拦截：不能在母星做冶金瓶，不能在火山星做低温瓶
    with pytest.raises(SolverError, match="不能在 nauvis 上生产"):
        solve(SolveRequest(product="metallurgic-science-pack", rate=0.1, surface="nauvis"), SA_DATA)
    with pytest.raises(SolverError, match="不能在 vulcanus 上生产"):
        solve(SolveRequest(product="cryogenic-science-pack", rate=0.1, surface="vulcanus"), SA_DATA)

    # Aquilo 量子处理器自动识别跨星进口（碳化钨受 Vulcanus 气压限制必为星际进口，钬矿/尤马科无本地矿源也由星际运入）
    qp = solve(SolveRequest(product="quantum-processor", rate=0.1, surface="aquilo"), SA_DATA)
    assert "electromagnetic-plant" in qp.total_machines
    assert any("星际进口" in w for w in qp.warnings)
    assert {"tungsten-carbide", "holmium-ore", "yumako"} <= set(qp.raw_inputs)

    # 氟酮装桶也可解
    for barrel in ("fluoroketone-cold-barrel", "fluoroketone-hot-barrel"):
        br = solve(SolveRequest(product=barrel, rate=0.1), SA_DATA)
        assert br.steps


# ---------------------------------------------------------------------------
# 4. Planner 全 5 瓶 / 全 13 流体 / 行星电站 / 12 瓶生物实验室 / 全 288 物品覆盖
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pack,surface,expected_kind",
    [
        ("metallurgic-science-pack", "vulcanus", "sa_foundry"),
        ("electromagnetic-science-pack", "fulgora", "sa_emp"),
        ("agricultural-science-pack", "gleba", "sa_biochamber"),
        ("cryogenic-science-pack", "aquilo", "sa_cryo"),
        ("promethium-science-pack", "space-platform", "sa_cryo"),
    ],
)
def test_planner_five_sa_science_packs_on_planets(pack: str, surface: str, expected_kind: str) -> None:
    tech = _all_tech()
    plan = Planner(PlanContext(data=SA_DATA, tech=tech, mine=True, surface=surface, belt="express-transport-belt")).plan(
        pack, 0.1, plan_id=f"p-{surface}"
    )
    assert any(s.kind == expected_kind for s in plan.steps)
    if surface == "vulcanus":
        # 钨矿自动使用大型采矿机，硫酸走间歇泉而非本地化工厂
        tungsten_mines = [s for s in plan.steps if s.kind == "mining" and "tungsten-ore" in s.params.get("what", "")]
        assert tungsten_mines and all(s.params["drill"] == BIG_DRILL for s in tungsten_mines)
        assert not any(s.item == "sulfuric-acid" and s.kind == "fluidmod" for s in plan.steps)
    if surface == "aquilo":
        cryo_steps = [s for s in plan.steps if s.kind == "sa_cryo"]
        assert cryo_steps and all(s.params.get("aquilo_heat") is True for s in cryo_steps)
    # 校验计划内每一座 SA 模板均可离线重建且零碰撞/供电连通/流体无错
    for st in plan.steps:
        if st.kind.startswith("sa_"):
            lay = module_layout(st.kind, st.params, SA_DATA)
            _assert_layout_clean(lay, check_heat=(surface == "aquilo"))


@pytest.mark.parametrize("fluid", SA_FLUIDS)
def test_planner_all_13_sa_fluids(fluid: str) -> None:
    tech = _all_tech()
    plan = Planner(PlanContext(data=SA_DATA, tech=tech, mine=True, surface="nauvis")).plan(fluid, 10.0)
    assert plan.steps and plan.steps[0].kind == "fluid_tank"


def test_planner_planet_auto_power_and_12_pack_biolab() -> None:
    tech = _all_tech()
    expected = {
        "vulcanus": "vulcanus_acid_power",
        "fulgora": "fulgora_lightning_power",
        "gleba": "heating_tower_power",
        "aquilo": "heating_tower_power",
    }
    for surf, kind in expected.items():
        plan = Planner(
            PlanContext(data=SA_DATA, tech=tech, mine=False, power_ok=False, power_source="auto", surface=surf)
        ).plan("iron-gear-wheel", 0.5)
        assert any(s.kind == kind for s in plan.steps), (surf, [s.kind for s in plan.steps])
        pstep = next(s for s in plan.steps if s.kind == kind)
        _assert_layout_clean(module_layout(pstep.kind, pstep.params, SA_DATA), check_heat=(surf == "aquilo"))

    # 聚变能源专项开关
    fplan = Planner(
        PlanContext(data=SA_DATA, tech=tech, mine=False, power_ok=False, power_source="fusion", surface="aquilo")
    ).plan("iron-gear-wheel", 0.5)
    fstep = next(s for s in fplan.steps if s.kind == "fusion_power")
    _assert_layout_clean(module_layout(fstep.kind, fstep.params, SA_DATA), check_heat=True)

    # 12 种科技包研究自动选用 5×5 生物实验室（sa_biolab，母星着陆台供给白瓶 + 其余 11 瓶复用总线）
    from server.geometry.bus_layout import BusManager

    bm = BusManager.create(0, 0, ["space-science-pack"], belt="express-transport-belt", data=SA_DATA)
    bm.state.lanes[0].supply = 0.2
    rates = {pk: 0.05 for pk in ALL_PACKS}
    rplan = Planner(
        PlanContext(
            data=SA_DATA,
            tech=tech,
            bus=bm.state,
            mine=False,
            reuse={pk: 0.1 for pk in ALL_PACKS if pk != "space-science-pack"},
            surface="nauvis",
        )
    ).plan_research(rates, labs=4)
    bstep = next(s for s in rplan.steps if s.kind == "sa_biolab")
    _assert_layout_clean(module_layout(bstep.kind, bstep.params, SA_DATA), check_flow=True)


def test_all_craftable_space_age_products_solvable_and_plannable() -> None:
    """全量回归门槛：Space Age 全部 285+ 可合成产品均通过 Solver 与 Planner 离线规划（零异常）。"""
    tech = _all_tech()
    all_prods = sorted(
        {
            p.name
            for r in SA_DATA.recipes.values()
            for p in r.products
            if not any(c in ("recycling", "parameters") for c in r.categories)
        }
    )
    craftable = [p for p in all_prods if p not in RAW_NON_CRAFT]
    assert len(craftable) >= 280

    solver_fails: list[tuple[str, str]] = []
    planner_fails: list[tuple[str, str]] = []
    for prod in craftable:
        surf = "space-platform" if prod == "space-science-pack" else None
        is_heavy = prod in ("battery-mk3-equipment", "mech-armor", "spidertron", "fusion-reactor", "fusion-reactor-equipment", "atomic-bomb")
        rate = 0.001 if is_heavy else 0.005
        try:
            solve(SolveRequest(product=prod, rate=rate, surface=surf), SA_DATA)
        except Exception as ex:  # noqa: BLE001
            solver_fails.append((prod, str(ex)))
        try:
            ctx = PlanContext(
                data=SA_DATA,
                tech=tech,
                mine=False,
                blocks=not is_heavy,
                surface=surf or "nauvis",
                belt="express-transport-belt",
            )
            plan = Planner(ctx).plan(prod, rate, plan_id="p-all")
            assert plan.steps
        except Exception as ex:  # noqa: BLE001
            planner_fails.append((prod, str(ex)))

    assert solver_fails == [], f"Solver failed on {len(solver_fails)}/{len(craftable)}: {solver_fails[:10]}"
    assert planner_fails == [], f"Planner failed on {len(planner_fails)}/{len(craftable)}: {planner_fails[:10]}"


# ---------------------------------------------------------------------------
# 5. Supply & FluidSupply 行星资源适配测试
# ---------------------------------------------------------------------------


def test_supply_big_drill_and_fluid_supply_planet_sources(tmp_path) -> None:
    state_file = tmp_path / "state.json"

    def _dummy_cmd(surface: str):
        return SimpleNamespace(
            data=SA_DATA,
            s=SimpleNamespace(state_file=state_file, surface=surface),
            bm=None,
            rail=None,
        )

    sup = Supplier(_dummy_cmd("vulcanus"))
    assert sup._drill_for("tungsten-ore", "electric-mining-drill") == BIG_DRILL
    assert sup._drill_for("iron-ore", "electric-mining-drill") == "electric-mining-drill"
    bmine = sup._build_mine(MineSpec(resource="tungsten-ore", drills=2, drill=BIG_DRILL, belt="express-transport-belt", pole="medium-electric-pole"))
    _assert_layout_clean(bmine)
    drills = [e for e in bmine.entities if e.role == "drill"]
    assert len(sup._mining_area(drills[0])) == 169  # 13×13 覆盖

    # 行星近海流体与喷口判定
    fs_nauvis = FluidSupplier(_dummy_cmd("nauvis"), sup)
    fs_vulc = FluidSupplier(_dummy_cmd("vulcanus"), sup)
    fs_fulg = FluidSupplier(_dummy_cmd("fulgora"), sup)
    fs_aq = FluidSupplier(_dummy_cmd("aquilo"), sup)

    assert fs_nauvis._is_offshore_fluid("water") is True
    assert fs_nauvis._is_offshore_fluid("heavy-oil") is False
    assert fs_nauvis._vent_resource("sulfuric-acid") is None

    assert fs_vulc._is_offshore_fluid("lava") is True
    assert fs_vulc._vent_resource("sulfuric-acid") == "sulfuric-acid-geyser"

    assert fs_fulg._is_offshore_fluid("heavy-oil") is True

    assert fs_aq._is_offshore_fluid("ammoniacal-solution") is True
    assert fs_aq._vent_resource("lithium-brine") == "lithium-brine"
    assert fs_aq._vent_resource("fluorine") == "fluorine-vent"


# ---------------------------------------------------------------------------
# 6. 全 5 行星 + 太空平台 30 项旗舰产线端到端矩阵校验（Solver → Planner → Layout）
# ---------------------------------------------------------------------------

FLAGSHIP_5_PLANET_MATRIX: list[tuple[str, str, float]] = [
    # Vulcanus
    ("vulcanus", "metallurgic-science-pack", 0.5),
    ("vulcanus", "foundry", 0.1),
    ("vulcanus", "big-mining-drill", 0.1),
    ("vulcanus", "tungsten-carbide", 1.0),
    ("vulcanus", "turbo-transport-belt", 0.5),
    # Fulgora
    ("fulgora", "electromagnetic-science-pack", 0.5),
    ("fulgora", "supercapacitor", 0.5),
    ("fulgora", "superconductor", 1.0),
    ("fulgora", "holmium-plate", 1.0),
    ("fulgora", "electromagnetic-plant", 0.1),
    ("fulgora", "tesla-turret", 0.1),
    ("fulgora", "recycler", 0.1),
    # Gleba
    ("gleba", "agricultural-science-pack", 0.5),
    ("gleba", "bioflux", 1.0),
    ("gleba", "carbon-fiber", 0.5),
    ("gleba", "stack-inserter", 0.1),
    ("gleba", "rocket-turret", 0.1),
    ("gleba", "captive-biter-spawner", 0.05),
    # Aquilo
    ("aquilo", "cryogenic-science-pack", 0.5),
    ("aquilo", "fusion-power-cell", 0.1),
    ("aquilo", "fusion-reactor", 0.01),
    ("aquilo", "fusion-generator", 0.02),
    ("aquilo", "railgun-turret", 0.02),
    ("aquilo", "quantum-processor", 0.2),
    ("aquilo", "foundation", 0.5),
    # Space Platform / Nauvis
    ("platform-1", "promethium-science-pack", 0.2),
    ("nauvis", "biolab", 0.05),
    ("nauvis", "biter-egg", 0.5),
    ("nauvis", "space-platform-foundation", 0.5),
    ("nauvis", "thruster", 0.05),
]


def test_five_planet_flagship_production_chains_end_to_end() -> None:
    """端到端 5 行星 + 太空平台 30 项旗舰产线矩阵：
    solver.solve → Planner.plan → 全部步骤 module_layout 重建 → 零重叠 / 单连通电网 / SA 流体零错 / Aquilo 单连通防冻热网。"""
    tech = _all_tech()
    skip_kinds = {
        "research", "mining", "fluid", "belt_link", "terrain",
        "defense", "upgrade", "modules", "beacons", "external_lane",
    }
    for surf, prod, rate in FLAGSHIP_5_PLANET_MATRIX:
        sol = solve(SolveRequest(product=prod, rate=rate, surface=surf, belt_tier=60.0), SA_DATA)
        assert sol.steps, f"solver 产线为空：{surf}:{prod}"
        plan = Planner(
            PlanContext(
                data=SA_DATA,
                tech=tech,
                mine=False,
                surface=surf,
                belt="turbo-transport-belt",
                power_source="auto",
            )
        ).plan(prod, rate)
        assert plan.steps, f"planner 步骤为空：{surf}:{prod}"

        for st in plan.steps:
            if st.kind in skip_kinds:
                continue
            lay = module_layout(st.kind, st.params, SA_DATA)
            _assert_layout_clean(lay, check_heat=(surf == "aquilo" and bool(st.params.get("aquilo_heat"))))


# ---------------------------------------------------------------------------
# 7. Fulgora 统一废料分拣枢纽 + 重油海直接裂解 + 共享基础中间品去重回归
# ---------------------------------------------------------------------------


def test_fulgora_native_scrap_hub_oil_cracking_and_footprint() -> None:
    """Fulgora 电磁科学包 1.0/s 及全 7 项旗舰产线：
    - 零假矿（绝不排 iron-ore / copper-ore / coal / stone 采矿）；
    - 零原油炼油块（轻油/石油气/润滑油走重油海近海泵 + 重油裂解/轻油裂解 + 冰融水）；
    - 单一统一多输出废料分拣枢纽，总线长度较重构前 759 格压缩至 ≤ 240 格、占地较 10,196 压缩 > 60%。"""
    from server.planning import BUS_KINDS

    tech = _all_tech()
    plan = Planner(
        PlanContext(data=SA_DATA, tech=tech, surface="fulgora", belt="turbo-transport-belt", mine=True)
    ).plan("electromagnetic-science-pack", 1.0)

    # 1) 零假矿、零原油炼油块
    fake_ores = {"iron-ore", "copper-ore", "coal", "stone"}
    mines = [s.params.get("what", "") for s in plan.steps if s.kind == "mining"]
    assert mines and all(m == "scrap" for m in mines), f"Fulgora 出现非废料采矿：{mines}"
    assert not any(any(ore in m for ore in fake_ores) for m in mines), mines
    assert not any(s.kind == "refinery" for s in plan.steps), "Fulgora 绝不应生成原油炼油块"
    assert any(s.kind == "fluidmod" and s.params.get("recipe") == "heavy-oil-cracking" for s in plan.steps)

    # 2) 单一统一多输出废料分拣枢纽（无重复废料枢纽）
    scrap_hubs = [
        s for s in plan.steps
        if s.kind == "sa_scrap_recycler" and s.params.get("input_item", "scrap") == "scrap"
    ]
    assert len(scrap_hubs) == 1
    assert len(scrap_hubs[0].params.get("outputs") or []) >= 6

    # 3) 紧凑占地门槛（重构前：31 bus_mods, bus_len≈759, area=10,196）
    bus_steps = [s for s in plan.steps if s.kind in BUS_KINDS]
    bus_len = 0
    total_area = 0
    for s in bus_steps:
        lay = module_layout(s.kind, s.params, SA_DATA)
        _assert_layout_clean(lay)
        w, h = lay.size()
        bus_len += w + 2
        total_area += w * h
    assert len(bus_steps) <= 18, f"bus_mods 过多：{len(bus_steps)}"
    assert bus_len <= 240, f"Fulgora EM 1.0/s 总线长度 {bus_len} 超过 240 格目标"
    assert total_area <= int(10196 * 0.40), f"Fulgora EM 1.0/s 占地 {total_area} 未达到 >60% 缩减目标"

    # 4) Fulgora 全 7 项旗舰产线全部零假矿、零原油炼油块
    fulgora_flagships = [
        ("electromagnetic-science-pack", 0.5),
        ("supercapacitor", 0.5),
        ("superconductor", 1.0),
        ("holmium-plate", 1.0),
        ("electromagnetic-plant", 0.1),
        ("tesla-turret", 0.1),
        ("recycler", 0.1),
    ]
    for prod, rate in fulgora_flagships:
        pl = Planner(
            PlanContext(data=SA_DATA, tech=tech, surface="fulgora", belt="turbo-transport-belt", mine=True)
        ).plan(prod, rate)
        ms = [s.params.get("what", "") for s in pl.steps if s.kind == "mining"]
        assert not any(any(ore in m for ore in fake_ores) for m in ms), (prod, ms)
        assert not any(s.kind == "refinery" for s in pl.steps), (prod, "unexpected refinery")

    # 5) Fulgora 直接请求石油气/润滑油也走重油海裂解链，零炼油块
    gas_plan = Planner(
        PlanContext(data=SA_DATA, tech=tech, surface="fulgora", belt="turbo-transport-belt", mine=True)
    ).plan("petroleum-gas", 20.0)
    assert not any(s.kind == "refinery" for s in gas_plan.steps)
    gas_recs = {s.params.get("recipe") for s in gas_plan.steps if s.kind in ("fluidmod", "sa_chem_fluid")}
    assert {"light-oil-cracking", "heavy-oil-cracking", "ice-melting"} <= gas_recs


def test_shared_base_intermediates_deduplicated_in_blocks_mode() -> None:
    """自给块模式（blocks=True）下共享基础大宗产物（铁板/铜板/钢板/电路/塑料/电池）在单计划内去重合并，
    而单消费者专用下游中间品仍保持独立 _lane_key。"""
    from collections import Counter
    from server.planning import BUS_KINDS

    tech = _all_tech()
    shared_core = {
        "iron-plate", "copper-plate", "steel-plate", "stone-brick",
        "plastic-bar", "sulfur", "battery", "electronic-circuit",
        "advanced-circuit", "processing-unit",
    }
    for prod in ("utility-science-pack", "production-science-pack"):
        plan = Planner(
            PlanContext(
                data=SA_DATA, tech=tech, surface="nauvis",
                belt="turbo-transport-belt", mine=False, blocks=True,
            )
        ).plan(prod, 1.0)
        counts = Counter(s.item for s in plan.steps if s.kind in BUS_KINDS and s.item in shared_core)
        dups = {k: v for k, v in counts.items() if v > 1}
        assert dups == {}, f"{prod} 共享基础中间品未去重：{dups}"
        if prod == "utility-science-pack":
            keyed = {s.item for s in plan.steps if s.params.get("_lane_key")}
            assert {"engine-unit", "electric-engine-unit", "flying-robot-frame", "low-density-structure"} <= keyed
