"""Space Age 紧致单机/小规模产线模板回归与面积密度测试（server/templates/sa_machines.py）。"""

from __future__ import annotations

import pytest

from server.geometry.bus_layout import BusManager
from server.rules.gamedata import GameData
from server.geometry.templates.base import Layout, check_power, simulate_flow, underground_pairs
from server.geometry.templates.sa_machines import (
    BiochamberSpec,
    ChemFluidSpec,
    CryoSpec,
    EmpSpec,
    FoundrySpec,
    build_biochamber_row,
    build_chem_fluid_row,
    build_cryogenic_row,
    build_emp_row,
    build_foundry_row,
    check_sa_fluids,
)

SA_DATA = GameData.load_space_age()
SA_MACHINE_NAMES = {"foundry", "electromagnetic-plant", "biochamber", "cryogenic-plant", "chemical-plant"}


def _assert_clean(lay: Layout, *, check_flow: bool = False, check_heat: bool = False) -> tuple[int, int, int, float]:
    assert not lay.collisions(), lay.collisions()
    pw = check_power(lay, SA_DATA)
    assert pw.ok, f"power failed: unpowered={pw.unpowered}, components={pw.components}"
    fl = check_sa_fluids(lay.entities, SA_DATA)
    assert fl.ok, [i.detail for i in fl.issues]
    _, ug_issues = underground_pairs(lay, SA_DATA)
    assert not ug_issues, [i.detail for i in ug_issues]
    occ = set(lay.occupancy())
    blocked_ports = [p.name for p in lay.ports if p.outside() in occ]
    assert not blocked_ports, f"port outside blocked: {blocked_ports}"
    if check_flow:
        fr = simulate_flow(lay, SA_DATA)
        assert fr.ok, [i.detail for i in fr.issues]
    if check_heat:
        assert lay.info.get("unheated") == 0, lay.info
        assert lay.info.get("heat_components") == 1, lay.info
    w, h = lay.size()
    area = w * h
    m_tiles = sum(e.w * e.h for e in lay.entities if e.name in SA_MACHINE_NAMES)
    return w, h, area, m_tiles / max(1, area)


# 优化前实测基准面积（w * h）与目标面积上限（至少压降 25%–55%）
@pytest.mark.parametrize(
    "label,builder,before_area,min_saving_pct,check_flow,check_heat",
    [
        (
            "biochamber:bioflux n=1",
            lambda: build_biochamber_row(BiochamberSpec(recipe="bioflux", machines=1), SA_DATA),
            143, 0.40, True, False,
        ),
        (
            "biochamber:yumako-processing n=1",
            lambda: build_biochamber_row(BiochamberSpec(recipe="yumako-processing", machines=1, target="yumako-mash"), SA_DATA),
            143, 0.50, True, False,
        ),
        (
            "biochamber:pentapod-egg n=1+burner",
            lambda: build_biochamber_row(BiochamberSpec(recipe="pentapod-egg", machines=1, egg_burner=True), SA_DATA),
            255, 0.40, False, False,
        ),
        (
            "biochamber:rocket-fuel-from-jelly n=2",
            lambda: build_biochamber_row(BiochamberSpec(recipe="rocket-fuel-from-jelly", machines=2), SA_DATA),
            315, 0.25, True, False,
        ),
        (
            "foundry:casting-iron n=1",
            lambda: build_foundry_row(FoundrySpec(recipe="casting-iron", machines=1), SA_DATA),
            160, 0.45, False, False,
        ),
        (
            "foundry:casting-iron n=4",
            lambda: build_foundry_row(FoundrySpec(recipe="casting-iron", machines=4), SA_DATA),
            496, 0.45, False, False,
        ),
        (
            "foundry:tungsten-plate n=1",
            lambda: build_foundry_row(FoundrySpec(recipe="tungsten-plate", machines=1), SA_DATA),
            160, 0.45, True, False,
        ),
        (
            "foundry:metallurgic-science-pack n=2",
            lambda: build_foundry_row(FoundrySpec(recipe="metallurgic-science-pack", machines=2), SA_DATA),
            272, 0.35, True, False,
        ),
        (
            "foundry:molten-iron-from-lava n=1",
            lambda: build_foundry_row(FoundrySpec(recipe="molten-iron-from-lava", machines=1), SA_DATA),
            216, 0.25, False, False,
        ),
        (
            "emp:electronic-circuit n=1",
            lambda: build_emp_row(EmpSpec(recipe="electronic-circuit", machines=1), SA_DATA),
            77, 0.25, True, False,
        ),
        (
            "emp:electronic-circuit n=4",
            lambda: build_emp_row(EmpSpec(recipe="electronic-circuit", machines=4), SA_DATA),
            308, 0.40, True, False,
        ),
        (
            "emp:electromagnetic-science-pack n=2",
            lambda: build_emp_row(EmpSpec(recipe="electromagnetic-science-pack", machines=2), SA_DATA),
            323, 0.25, True, False,
        ),
        (
            "emp:processing-unit n=2",
            lambda: build_emp_row(EmpSpec(recipe="processing-unit", machines=2), SA_DATA),
            255, 0.40, True, False,
        ),
        (
            "emp:superconductor n=2",
            lambda: build_emp_row(EmpSpec(recipe="superconductor", machines=2), SA_DATA),
            320, 0.40, True, False,
        ),
        (
            "cryo:fluoroketone n=1+heat",
            lambda: build_cryogenic_row(CryoSpec(recipe="fluoroketone", machines=1, aquilo_heat=True), SA_DATA),
            400, 0.20, False, True,
        ),
        (
            "cryo:fluoroketone-cooling n=1+heat",
            lambda: build_cryogenic_row(CryoSpec(recipe="fluoroketone-cooling", machines=1, aquilo_heat=True), SA_DATA),
            247, 0.35, False, True,
        ),
        (
            "cryo:lithium n=2+heat",
            lambda: build_cryogenic_row(CryoSpec(recipe="lithium", machines=2, aquilo_heat=True), SA_DATA),
            506, 0.15, True, True,
        ),
        (
            "chem_fluid:ice-melting n=1+heat",
            lambda: build_chem_fluid_row(ChemFluidSpec(recipe="ice-melting", machines=1, aquilo_heat=True), SA_DATA),
            105, 0.40, False, True,
        ),
        (
            "chem_fluid:holmium-solution n=2",
            lambda: build_chem_fluid_row(ChemFluidSpec(recipe="holmium-solution", machines=2), SA_DATA),
            182, 0.20, False, False,
        ),
    ],
)
def test_compact_sa_area_reduction_and_invariants(
    label: str,
    builder: object,
    before_area: int,
    min_saving_pct: float,
    check_flow: bool,
    check_heat: bool,
) -> None:
    lay = builder()  # type: ignore[operator]
    w, h, area, density = _assert_clean(lay, check_flow=check_flow, check_heat=check_heat)
    saving = (before_area - area) / before_area
    assert saving >= min_saving_pct, f"{label}: {w}x{h}={area} vs before={before_area} (saving={saving:.1%} < {min_saving_pct:.0%})"
    assert density > 0.05, f"{label}: unexpected low machine density {density:.1%}"


def test_biochamber_single_machine_direct_purge_and_medium_row() -> None:
    """单台生物室腐败清理臂直接排入紧邻钢箱/加热塔（免水平腐败带），多台保持汇流并完整保留端口契约。"""
    lay1 = build_biochamber_row(BiochamberSpec(recipe="bioflux", machines=1), SA_DATA)
    _assert_clean(lay1, check_flow=True)
    assert sum(1 for e in lay1.entities if e.spoil_priority == "spoiled-first") == 1
    assert sum(1 for e in lay1.entities if e.name == "steel-chest") == 1
    assert not any(e.role == "spoilage" and "belt" in e.name for e in lay1.entities)
    assert {p.name for p in lay1.ports} == {"out", "in_a", "in_b", "in_nutrients"}

    lay4 = build_biochamber_row(BiochamberSpec(recipe="bioflux", machines=4), SA_DATA)
    w4, h4, area4, _ = _assert_clean(lay4, check_flow=True)
    assert area4 < 341 and w4 <= 25 and h4 <= 11
    assert sum(1 for e in lay4.entities if e.spoil_priority == "spoiled-first") == 4


def test_aquilo_heat_hard_cases_single_connected_network() -> None:
    """Aquilo 严苛多输入/多流体/多机器场景全部满足 unheated==0 且 heat_components==1。"""
    hard_cases = [
        (build_emp_row(EmpSpec(recipe="quantum-processor", machines=2, aquilo_heat=True), SA_DATA), True),
        (build_emp_row(EmpSpec(recipe="quantum-processor", machines=4, aquilo_heat=True), SA_DATA), True),
        (build_cryogenic_row(CryoSpec(recipe="cryogenic-science-pack", machines=4, aquilo_heat=True), SA_DATA), True),
        (build_cryogenic_row(CryoSpec(recipe="fluoroketone", machines=2, aquilo_heat=True), SA_DATA), False),
        (build_cryogenic_row(CryoSpec(recipe="lithium", machines=4, aquilo_heat=True), SA_DATA), True),
        (build_cryogenic_row(CryoSpec(recipe="railgun-turret", machines=2, aquilo_heat=True), SA_DATA), True),
        (build_emp_row(EmpSpec(recipe="quantum-processor", machines=1, aquilo_heat=True), SA_DATA), True),
        (build_foundry_row(FoundrySpec(recipe="molten-iron-from-lava", machines=2, aquilo_heat=True), SA_DATA), False),
        (build_foundry_row(FoundrySpec(recipe="big-mining-drill", machines=2, aquilo_heat=True), SA_DATA), True),
        (build_biochamber_row(BiochamberSpec(recipe="biolubricant", machines=2, aquilo_heat=True), SA_DATA), False),
        (build_chem_fluid_row(ChemFluidSpec(recipe="holmium-solution", machines=2, aquilo_heat=True), SA_DATA), False),
        (build_chem_fluid_row(ChemFluidSpec(recipe="acid-neutralisation", machines=2, aquilo_heat=True), SA_DATA), False),
        (build_cryogenic_row(CryoSpec(recipe="sulfur", machines=2, beacons=True, beacon_modules=["speed-module-2", "speed-module-2"], aquilo_heat=True), SA_DATA), False),
        (build_cryogenic_row(CryoSpec(recipe="lithium", machines=2, beacons=True, beacon_modules=["speed-module-2", "speed-module-2"], aquilo_heat=True), SA_DATA), True),
        (build_cryogenic_row(CryoSpec(recipe="fluoroketone", machines=2, beacons=True, beacon_modules=["speed-module-2", "speed-module-2"], aquilo_heat=True), SA_DATA), False),
    ]
    for lay, do_flow in hard_cases:
        _assert_clean(lay, check_flow=do_flow, check_heat=True)


def test_compact_modules_mount_cleanly_on_bus_manager() -> None:
    """紧致单机 SA 模块接入主总线（small-electric-pole 供电）零碰撞、单电网、物料流全通。"""
    bm = BusManager.create(
        0, 0,
        ["yumako-mash", "jelly", "nutrients", "iron-plate", "copper-cable"],
        belt="fast-transport-belt",
        data=SA_DATA,
    )
    for mid, lay in [
        ("m-bio-1", build_biochamber_row(BiochamberSpec(recipe="bioflux", machines=1), SA_DATA)),
        ("m-bio-2", build_biochamber_row(BiochamberSpec(recipe="yumako-processing", machines=1, target="yumako-mash"), SA_DATA)),
        ("m-emp-1", build_emp_row(EmpSpec(recipe="electronic-circuit", machines=1), SA_DATA)),
        ("m-fnd-1", build_foundry_row(FoundrySpec(recipe="casting-iron", machines=1), SA_DATA)),
    ]:
        res = bm.add_module(lay, mid, "sa")
        assert res.report.ok, f"{mid}: {res.report}"


def test_aquilo_heat_preserves_north_y0_yellow_ug_and_mounts_on_bus() -> None:
    """Aquilo 防冻模板在 y>=0 内完成单连通供热（绝不把北口挤离 y=0）、兼容黄带地下距，且全部可接上 BusManager。"""
    from server.geometry.templates.sa_machines import SAMachineError

    # 不兼容机器类别（quantum-processor 仅 electromagnetics，不能塞进低温厂）直接报 SAMachineError
    with pytest.raises(SAMachineError, match="不支持配方"):
        build_cryogenic_row(CryoSpec(recipe="quantum-processor", machines=1, aquilo_heat=True), SA_DATA)

    cases = [
        ("aq-emp-q", build_emp_row(EmpSpec(recipe="quantum-processor", machines=2, belt="transport-belt", aquilo_heat=True), SA_DATA)),
        ("aq-cryo-rail", build_cryogenic_row(CryoSpec(recipe="railgun-turret", machines=2, belt="transport-belt", aquilo_heat=True), SA_DATA)),
        ("aq-cryo-sci", build_cryogenic_row(CryoSpec(recipe="cryogenic-science-pack", machines=2, belt="transport-belt", aquilo_heat=True), SA_DATA)),
        ("aq-cryo-li", build_cryogenic_row(CryoSpec(recipe="lithium", machines=2, belt="transport-belt", aquilo_heat=True), SA_DATA)),
        ("aq-cryo-sep", build_cryogenic_row(CryoSpec(recipe="ammoniacal-solution-separation", machines=2, belt="transport-belt", aquilo_heat=True), SA_DATA)),
        ("aq-fnd-drill", build_foundry_row(FoundrySpec(recipe="big-mining-drill", machines=1, belt="transport-belt", aquilo_heat=True), SA_DATA)),
        ("aq-emp-cap", build_emp_row(EmpSpec(recipe="supercapacitor", machines=1, belt="transport-belt", aquilo_heat=True), SA_DATA)),
        ("aq-bio-flux", build_biochamber_row(BiochamberSpec(recipe="bioflux", machines=1, belt="transport-belt", aquilo_heat=True), SA_DATA)),
        ("aq-chem-ice", build_chem_fluid_row(ChemFluidSpec(recipe="ice-melting", machines=1, belt="transport-belt", aquilo_heat=True), SA_DATA)),
    ]
    for mid, lay in cases:
        _assert_clean(lay, check_heat=True)
        _, y0, _, _ = lay.bbox()
        if any(not p.external and p.y == 0 for p in lay.ports):
            assert y0 >= 0, f"{mid}: heat pipe placed at y={y0} < 0 shifts north bus ports"
        # info["rate"] 保持与主输出口 Port.rate 一致（无截断误差）
        out_p = next((p for p in lay.ports if p.kind == "out"), None)
        if out_p is not None:
            assert float(lay.info["rate"]) == pytest.approx(out_p.rate, rel=1e-9)
        in_items = list(dict.fromkeys(it for p in lay.ports if p.kind == "in" and not p.external for it in p.items))
        bm = BusManager.create(0, 0, in_items, belt="transport-belt", pole="medium-electric-pole", data=SA_DATA)
        res = bm.add_module(lay, mid, str(lay.info.get("kind", "sa")))
        assert res.report.ok, f"{mid}: {res.report}"


def test_biochamber_output_inserter_always_filtered_against_spoilage() -> None:
    """生物室单固体产物配方（bioflux/pentapod-egg/agricultural-science-pack）出料臂必须无条件过滤主产物，防腐败物混上主总线。"""
    for recipe, expected in (
        ("bioflux", "bioflux"),
        ("pentapod-egg", "pentapod-egg"),
        ("agricultural-science-pack", "agricultural-science-pack"),
    ):
        lay = build_biochamber_row(BiochamberSpec(recipe=recipe, machines=2), SA_DATA)
        out_ins = [e for e in lay.entities if e.role == "out" and "inserter" in e.name]
        assert len(out_ins) == 2
        assert all(e.filter == expected for e in out_ins), [(e.tile, e.filter) for e in out_ins]


def test_sa_ag_farm_flow_and_bus_manager_mount() -> None:
    """Gleba 农业塔种植线：种子/腐败为外部口、simulate_flow 全通、接入 BusManager 校验通过。"""
    from server.geometry.templates.sa_agriculture import AgFarmSpec, build_ag_farm

    for crop in ("yumako", "jellynut", "wood"):
        lay = build_ag_farm(AgFarmSpec(crop=crop, towers=2), SA_DATA)
        _assert_clean(lay, check_flow=True)
        by_name = {p.name: p for p in lay.ports}
        assert by_name["in_seed"].external and by_name["out_spoilage"].external
        assert not by_name["out"].external and by_name["out"].y == 0
        bm = BusManager.create(0, 0, [], belt="fast-transport-belt", pole="medium-electric-pole", data=SA_DATA)
        res = bm.add_module(lay, f"ag-{crop}", "sa_ag_farm")
        assert res.report.ok, f"{crop}: {res.report}"


def test_sa_biolab_1_to_12_packs_mount_on_bus_manager() -> None:
    """生物实验室 7/10/12 种科技包北向 3 格步距排布，在黄带/红带 BusGeom(corridor=6) 上全部零拥堵接通。"""
    from server.geometry.templates.sa_biolab import BiolabSpec, build_biolab_array

    all_12 = [
        "automation-science-pack", "logistic-science-pack", "military-science-pack",
        "chemical-science-pack", "production-science-pack", "utility-science-pack",
        "space-science-pack", "metallurgic-science-pack", "electromagnetic-science-pack",
        "agricultural-science-pack", "cryogenic-science-pack", "promethium-science-pack",
    ]
    for n_packs in (7, 10, 12):
        for belt in ("transport-belt", "fast-transport-belt"):
            packs = all_12[:n_packs]
            lay = build_biolab_array(BiolabSpec(labs=4, packs=packs, belt=belt), SA_DATA)
            _assert_clean(lay, check_flow=True)
            bm = BusManager.create(0, 0, packs, belt=belt, pole="medium-electric-pole", data=SA_DATA)
            res = bm.add_module(lay, f"biolab-{n_packs}", "sa_biolab")
            assert res.report.ok, f"packs={n_packs} belt={belt}: {res.report}"


def test_sa_recycler_aquilo_heat_two_in_balance_and_pure_direct_guard() -> None:
    """回收分拣模板：Aquilo 单连通防冻且不破 y<0、双输入带均分速率、收集带超限提醒及纯直出防漏副产。"""
    from server.geometry.templates.sa_recycler import SCRAP_OUTPUTS, ScrapSortSpec, build_scrap_recycler

    for n_rec, n_out in ((1, 1), (4, 4), (16, 12), (38, 1), (38, 12)):
        lay = build_scrap_recycler(
            ScrapSortSpec(recyclers=n_rec, outputs=list(SCRAP_OUTPUTS[:n_out]), void_recyclers=2, aquilo_heat=True),
            SA_DATA,
        )
        _assert_clean(lay, check_heat=True)
        _, y0, _, _ = lay.bbox()
        assert y0 >= 0, f"recycler({n_rec},{n_out}): min_y={y0} < 0"

    # 双路输入速率均分 + 单条收集带超限提醒
    hub = build_scrap_recycler(ScrapSortSpec(recyclers=38, in_rate=89.6, belt="express-transport-belt"), SA_DATA)
    ins = [p for p in hub.ports if p.kind == "in"]
    assert len(ins) == 2
    assert ins[0].rate == pytest.approx(44.8) and ins[1].rate == pytest.approx(44.8)
    assert any("超过单条收集带" in w for w in hub.warnings)

    # 多副产二次回收（如 LDS）在 outputs=1 且 void=0 时不得走 pure_direct（否则塑料/钢混进铜板口）
    sec_lds = build_scrap_recycler(
        ScrapSortSpec(recyclers=2, input_item="low-density-structure", outputs=["copper-plate"], void_recyclers=0),
        SA_DATA,
    )
    assert any(e.role == "sort" and e.filter == "copper-plate" for e in sec_lds.entities)
    # 单产二次回收（齿轮 -> 铁板）仍保持最简 pure_direct 直出
    sec_gear = build_scrap_recycler(
        ScrapSortSpec(recyclers=2, input_item="iron-gear-wheel", outputs=["iron-plate"], void_recyclers=0),
        SA_DATA,
    )
    assert not any(e.filter == "iron-plate" for e in sec_gear.entities)
