"""Stage 3A 离线物理与数值测试：
1. `server/templates/pro_beacons.py`：
   - 4~8 座高密度插件塔双排夹心阵（`belt` 与 `bot` 供料）；
   - 覆盖 5 大后期主力机器（`assembling-machine-3` / `electric-furnace` / `foundry` /
     `electromagnetic-plant` / `cryogenic-plant`）；
   - 按真实 3×3 插件塔 9×9 覆盖盒校验每台机器精确塔数 n 与 Factorio 2.1 `1.5/sqrt(n)` 递减公式、
     真实速度/产能/吞吐/总 kW 功耗；
   - 0 碰撞、单连通变电站网、地下带/流体/物料流全通、极长管网自动加泵分段、Aquilo 单热网与旋转平移不变性。
2. `server/templates/molten_bus.py`：
   - `build_molten_smelter`：母星矿石+方解石 与 Vulcanus 岩浆+方解石熔炼为 `molten-iron`/`molten-copper`，
     高压输出总管 + 按流量自动扩编并联泵组 + Vulcanus 石头副产输出；
   - `build_local_casting_block`：直连液态金属管道就地铸造 `iron-plate`/`copper-plate`/`steel-plate`/
     `iron-gear-wheel`/`copper-cable`/`low-density-structure`（及伴随固体辅料与可选 4~8 塔夹心阵）；
   - 0 碰撞、单电网、0 串液全连通流体网、固体物料流全通、液态金属消耗与端到端质量守恒核验。
"""

from __future__ import annotations

import math

import pytest

from server.rules.gamedata import (
    BEACON,
    BEACON_DIST_EFF,
    BEACON_KW,
    GameData,
    bundled,
    bundled_space_age,
)
from server.geometry.templates.base import (
    BELTS,
    OPPOSITE,
    UNDERGROUNDS,
    N,
    add,
    check_power,
    make,
    simulate_flow,
    underground_pairs,
)
from server.geometry.templates.beacon import entity_effect
from server.geometry.templates.fluids import PUMP
from server.geometry.templates.molten_bus import (
    CASTING_RECIPES,
    PUMP_FLOW_PER_S,
    LocalCastingSpec,
    MoltenBusError,
    MoltenSmelterSpec,
    build_local_casting_block,
    build_molten_smelter,
    resolve_casting_recipe,
    resolve_smelter_recipe,
)
from server.geometry.templates.pro_beacons import (
    SUPPORTED_MACHINES,
    HighBeaconError,
    HighBeaconSpec,
    build_high_beacon_block,
    verify_beacon_coverage,
)
from server.geometry.templates.sa_machines import check_sa_fluids

VAN = bundled()
SA = bundled_space_age()
P3 = "productivity-module-3"
S3 = "speed-module-3"
E3 = "efficiency-module-3"


def _assert_no_sideload_deadlock(lay) -> None:
    """校验不存在直冲带尾+侧挤同格合流（防止实机上游满带时侧挤原料饿死）。"""
    belt_at = {e.tile: e for e in lay.entities if e.name in BELTS or (e.name in UNDERGROUNDS and e.ug == "output")}
    for t, e in belt_at.items():
        if e.name not in BELTS:
            continue
        back_t = add(t, OPPOSITE[e.d])
        back_e = belt_at.get(back_t)
        has_back = back_e is not None and back_e.d == e.d
        sides = [
            add(t, ds)
            for ds in ((e.d + 4) % 16, (e.d + 12) % 16)
            if (se := belt_at.get(add(t, ds))) is not None and se.d == OPPOSITE[ds]
        ]
        assert not (has_back and sides), f"{lay.name} 存在满带饿死合流格 {t} (back={back_t}, side={sides})"


def _assert_all_invariants(
    lay,
    data: GameData,
    *,
    expected_beacons: int | None = None,
    check_heat: bool = False,
) -> None:
    assert lay.collisions() == [], f"{lay.name} collisions: {lay.collisions()[:5]}"
    _, ug_issues = underground_pairs(lay, data)
    assert ug_issues == [], f"{lay.name} underground issues: {ug_issues[:5]}"
    pw = check_power(lay, data)
    assert pw.ok, f"{lay.name} power invalid: unpowered={pw.unpowered[:5]} components={pw.components}"
    fl = check_sa_fluids(lay.entities, data, fed=True)
    assert fl.ok, f"{lay.name} fluid issues: {[i.detail for i in fl.issues[:5]]}"
    sim = simulate_flow(lay, data)
    assert sim.ok, f"{lay.name} flow issues: {[i.detail for i in sim.issues[:5]]}"
    _assert_no_sideload_deadlock(lay)
    occ = lay.occupancy()
    for p in lay.ports:
        assert p.outside() not in occ, f"{lay.name} port {p.name} outside {p.outside()} blocked by {lay.entities[occ[p.outside()]].name}"
    if expected_beacons is not None and expected_beacons > 0:
        cov = verify_beacon_coverage(lay, data, expected_beacons=expected_beacons)
        assert cov.ok, f"{lay.name} beacon coverage issues: {[i.detail for i in cov.issues[:5]]}"
        assert cov.uniform and cov.min_beacons == expected_beacons and cov.max_beacons == expected_beacons
    if check_heat:
        assert lay.info.get("unheated", 0) == 0, f"{lay.name} unheated: {lay.info}"
        assert lay.info.get("heat_components", 0) <= 1, f"{lay.name} split heat network: {lay.info}"


# ---------------------------------------------------------------------------
# 1. Factorio 2.1 `1.5/sqrt(n)` 递减公式与 `verify_beacon_coverage` 精确校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n_beacons", [4, 5, 6, 7, 8])
def test_beacon_2_1_diminishing_returns_exact_math(n_beacons: int) -> None:
    """4~8 座插件塔的传递系数严格匹配 2.1 `1.5 * profile[n] ≈ 1.5 / sqrt(n)` 与 `entity_effect`。"""
    spec = HighBeaconSpec(
        recipe="electronic-circuit",
        machine="assembling-machine-3",
        machines=4,
        beacons_per_machine=n_beacons,
        modules=[P3] * 4,
        beacon_modules=[S3, S3],
    )
    lay = build_high_beacon_block(spec, SA)
    _assert_all_invariants(lay, SA, expected_beacons=n_beacons)

    cov = verify_beacon_coverage(lay, SA, expected_beacons=n_beacons)
    assert cov.machine_count == 4
    expected_trans = BEACON_DIST_EFF * SA.beacon_profile(n_beacons)
    expected_theo = 1.5 / math.sqrt(n_beacons)
    assert abs(expected_trans - expected_theo) < 2e-4

    # 与 data.effect / entity_effect 逐台零误差一致
    ref_ef = SA.effect([P3] * 4, "assembling-machine-3", "electronic-circuit", beacon_modules=[S3, S3], beacons=n_beacons)
    beacons = [e for e in lay.entities if e.name == BEACON]
    machs = [e for e in lay.entities if e.name == "assembling-machine-3"]
    for m_ent, m_info in zip(machs, cov.machines):
        ef_direct = entity_effect(m_ent, beacons, SA)
        assert ef_direct.speed_mult == pytest.approx(ref_ef.speed_mult)
        assert ef_direct.out_mult == pytest.approx(ref_ef.out_mult)
        assert ef_direct.power_mult == pytest.approx(ref_ef.power_mult)
        assert m_info.beacons == n_beacons
        assert m_info.transmission_factor == pytest.approx(expected_trans, abs=1e-6)
        assert m_info.theoretical_factor == pytest.approx(expected_theo, abs=1e-6)
        assert m_info.total_transmission == pytest.approx(n_beacons * expected_trans, abs=1e-5)
        assert m_info.speed_mult == pytest.approx(ref_ef.speed_mult, abs=1e-6)
        assert m_info.productivity_mult == pytest.approx(1.4, abs=1e-6)

    # 校验总功耗分解：机器 + 插件塔（480 kW/座）+ 机械臂辅助电
    assert cov.beacons_power_kw == pytest.approx(cov.beacon_count * BEACON_KW)
    assert cov.machines_power_kw == pytest.approx(4 * 375.0 * ref_ef.power_mult, abs=0.1)
    assert cov.total_power_kw == pytest.approx(cov.machines_power_kw + cov.beacons_power_kw + cov.aux_power_kw, abs=0.05)


def test_8_beacon_vs_4_beacon_sqrt2_scaling() -> None:
    """8 塔相对 4 塔的插件塔总传递倍率应为 √2（4.242 / 3.0 ≈ 1.414），绝非 1.1 的线性 2 倍。"""
    lay4 = build_high_beacon_block(
        HighBeaconSpec(recipe="iron-gear-wheel", machine="assembling-machine-3", machines=4, beacons_per_machine=4),
        SA,
    )
    lay8 = build_high_beacon_block(
        HighBeaconSpec(recipe="iron-gear-wheel", machine="assembling-machine-3", machines=4, beacons_per_machine=8),
        SA,
    )
    t4 = float(lay4.info["total_transmission"])
    t8 = float(lay8.info["total_transmission"])
    assert t4 == pytest.approx(3.0, abs=1e-5)
    assert t8 == pytest.approx(4.242, abs=1e-5)
    assert t8 / t4 == pytest.approx(math.sqrt(2), rel=5e-4)
    assert float(lay8.info["rate"]) > float(lay4.info["rate"])
    assert float(lay8.info["rate"]) < float(lay4.info["rate"]) * 1.6


def test_verify_beacon_coverage_detects_mutations() -> None:
    """负向测试：缺塔、塔内非法插件、空塔、悬空无覆盖塔必须被 `verify_beacon_coverage` 精准拦截。"""
    lay = build_high_beacon_block(
        HighBeaconSpec(recipe="electronic-circuit", machine="assembling-machine-3", machines=4, beacons_per_machine=8),
        SA,
    )
    assert verify_beacon_coverage(lay, SA, expected_beacons=8).ok

    # 1) 删除一座插件塔 -> 覆盖数不足 8 且不均匀
    missing = lay.model_copy(deep=True)
    b_idx = next(i for i, e in enumerate(missing.entities) if e.name == BEACON)
    missing.entities.pop(b_idx)
    rep_miss = verify_beacon_coverage(missing, SA, expected_beacons=8)
    assert not rep_miss.ok
    assert any(i.kind == "beacon_count_mismatch" for i in rep_miss.issues)
    assert rep_miss.min_beacons == 7

    # 2) 插件塔放入产能插件 -> 返回 ok=False 并上报 beacon_invalid_module
    bad_mod = lay.model_copy(deep=True)
    b_ent = next(e for e in bad_mod.entities if e.name == BEACON)
    b_ent.modules = [P3, S3]
    rep_bad = verify_beacon_coverage(bad_mod, SA, expected_beacons=8)
    assert not rep_bad.ok
    assert any(i.kind == "beacon_invalid_module" for i in rep_bad.issues)

    # 3) 空插槽插件塔 -> beacon_empty + 有效覆盖数不足
    empty_b = lay.model_copy(deep=True)
    next(e for e in empty_b.entities if e.name == BEACON).modules = []
    rep_empty = verify_beacon_coverage(empty_b, SA, expected_beacons=8)
    assert not rep_empty.ok
    assert any(i.kind == "beacon_empty" for i in rep_empty.issues)

    # 4) 远处放一座覆盖 0 台机器的孤立塔 -> beacon_unused
    extra_b = lay.model_copy(deep=True)
    extra_b.add(make(SA, BEACON, 200, 200, N, modules=[S3, S3], role="beacon"))
    rep_unused = verify_beacon_coverage(extra_b, SA, expected_beacons=8)
    assert not rep_unused.ok
    assert any(i.kind == "beacon_unused" for i in rep_unused.issues)


# ---------------------------------------------------------------------------
# 2. 五大后期机器 × 4~8 插件塔夹心阵（belt / bot / 多流体 / 多固体编织）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "machine,recipe,beacons,feeding,machines",
    [
        ("assembling-machine-3", "electronic-circuit", 4, "belt", 4),
        ("assembling-machine-3", "electronic-circuit", 8, "belt", 8),
        ("assembling-machine-3", "electronic-circuit", 8, "bot", 5),
        ("assembling-machine-3", "low-density-structure", 8, "belt", 5),
        ("assembling-machine-3", "processing-unit", 8, "belt", 4),
        ("assembling-machine-3", "processing-unit", 4, "bot", 3),
        ("electric-furnace", "iron-plate", 8, "belt", 6),
        ("electric-furnace", "steel-plate", 4, "belt", 4),
        ("electric-furnace", "copper-plate", 8, "bot", 3),
        ("foundry", "casting-iron", 8, "belt", 4),
        ("foundry", "casting-low-density-structure", 8, "belt", 3),
        ("foundry", "casting-low-density-structure", 4, "bot", 2),
        ("electromagnetic-plant", "electronic-circuit", 8, "belt", 4),
        ("electromagnetic-plant", "electromagnetic-science-pack", 8, "belt", 3),
        ("electromagnetic-plant", "electromagnetic-science-pack", 4, "bot", 2),
        ("electromagnetic-plant", "quantum-processor", 8, "belt", 2),
        ("cryogenic-plant", "plastic-bar", 8, "belt", 3),
        ("cryogenic-plant", "cryogenic-science-pack", 8, "belt", 2),
        ("cryogenic-plant", "cryogenic-science-pack", 6, "bot", 2),
        ("cryogenic-plant", "fluoroketone-cooling", 8, "belt", 3),
    ],
)
def test_high_beacon_all_5_machines_matrix(
    machine: str,
    recipe: str,
    beacons: int,
    feeding: str,
    machines: int,
) -> None:
    """全面验证 5 种主力机器在 4~8 塔、belt/bot、多固体编织与多流体工况下的全部物理不变量。"""
    spec = HighBeaconSpec(
        recipe=recipe,
        machine=machine,
        machines=machines,
        beacons_per_machine=beacons,
        feeding=feeding,  # type: ignore[arg-type]
    )
    lay = build_high_beacon_block(spec, SA)
    _assert_all_invariants(lay, SA, expected_beacons=beacons)
    assert lay.info["machine"] == machine
    assert lay.info["machines"] == machines
    assert lay.info["beacons_per_machine"] == beacons
    assert lay.info["rate"] > 0
    # 默认全部使用变电站单电网
    poles = [e for e in lay.entities if e.name in SA.poles]
    assert poles and all(p.name == "substation" for p in poles)


def test_high_beacon_electric_furnace_uses_smelts_not_recipe() -> None:
    """电炉原型为 furnace，导出给 Mod 时不能发 `r` 字段（仅离线写 `smelts`）。"""
    lay = build_high_beacon_block(
        HighBeaconSpec(recipe="iron-plate", machine="electric-furnace", machines=4, beacons_per_machine=8),
        VAN,
    )
    _assert_all_invariants(lay, VAN, expected_beacons=8)
    furnaces = [e for e in lay.entities if e.name == "electric-furnace"]
    assert len(furnaces) == 4
    assert all(f.smelts == "iron-plate" and f.recipe is None for f in furnaces)
    assert all("r" not in f.to_spec() for f in furnaces)


def test_high_beacon_rate_sizing_vanilla_and_sa() -> None:
    """按目标速率 `rate` 自动反算台数，并验证非产能配方自动降级速度插件与原版数据包兼容。"""
    lay_van = build_high_beacon_block(
        HighBeaconSpec(
            recipe="electronic-circuit",
            machine="assembling-machine-3",
            rate=60.0,
            beacons_per_machine=8,
            belt="transport-belt",
        ),
        VAN,
    )
    _assert_all_invariants(lay_van, VAN, expected_beacons=8)
    assert float(lay_van.info["rate"]) >= 60.0 - 1e-6

    # 不允许产能插件的配方（如 speed-module-3 / casting-pipe）自动填速度插件
    lay_noprod = build_high_beacon_block(
        HighBeaconSpec(recipe="casting-pipe", machine="foundry", machines=2, beacons_per_machine=4),
        SA,
    )
    _assert_all_invariants(lay_noprod, SA, expected_beacons=4)
    assert lay_noprod.info["machine_modules"] == [S3] * 4
    # 铸造厂仍有 +50% 内置产能
    assert lay_noprod.info["productivity_mult"] == pytest.approx(1.5)


def test_high_beacon_extreme_64_machines_fluid_extent_and_aquilo_heat() -> None:
    """极端边界：
    1) 64 台 8 塔蓝板组装机（宽 >240 格、硫酸 <=1200/s）：自动插行内无损加压泵切分管网不超 300 格；
    2) 64 台 8 塔双流体低密铸造厂（宽 >480 格、液态铜 >19000/s >1200/s）：自动拆东西双高流量端口防单泵限流；
    3) Aquilo 单连通热网。
    """
    lay_pu64 = build_high_beacon_block(
        HighBeaconSpec(
            recipe="processing-unit",
            machine="assembling-machine-3",
            machines=64,
            beacons_per_machine=8,
        ),
        SA,
    )
    _assert_all_invariants(lay_pu64, SA, expected_beacons=8)
    assert lay_pu64.size()[0] > 240
    assert any(e.name == PUMP for e in lay_pu64.entities)

    lay64 = build_high_beacon_block(
        HighBeaconSpec(
            recipe="casting-low-density-structure",
            machine="foundry",
            machines=64,
            beacons_per_machine=8,
        ),
        SA,
    )
    _assert_all_invariants(lay64, SA, expected_beacons=8)
    assert lay64.size()[0] > 400
    assert not any(e.name == PUMP for e in lay64.entities)
    assert len([p for p in lay64.ports if "molten-copper" in p.items]) == 2
    assert len([p for p in lay64.ports if "molten-iron" in p.items]) == 2

    lay_aq = build_high_beacon_block(
        HighBeaconSpec(
            recipe="cryogenic-science-pack",
            machine="cryogenic-plant",
            machines=2,
            beacons_per_machine=4,
            feeding="bot",
            aquilo_heat=True,
        ),
        SA,
    )
    _assert_all_invariants(lay_aq, SA, expected_beacons=4, check_heat=True)


def test_high_beacon_validation_errors() -> None:
    """非法机器、配方不匹配、插件塔放产能插件、无塔/超限、无效目标都应明确报错。"""
    assert len(SUPPORTED_MACHINES) == 5
    with pytest.raises(HighBeaconError):
        build_high_beacon_block(HighBeaconSpec(recipe="electronic-circuit", machine="assembling-machine-1"), VAN)
    with pytest.raises(HighBeaconError):
        build_high_beacon_block(HighBeaconSpec(recipe="electronic-circuit", machine="electric-furnace"), VAN)
    with pytest.raises(HighBeaconError):
        build_high_beacon_block(HighBeaconSpec(recipe="casting-iron", machine="foundry"), VAN)
    with pytest.raises(HighBeaconError):
        build_high_beacon_block(
            HighBeaconSpec(recipe="electronic-circuit", machine="assembling-machine-3", beacon_modules=[P3, S3]),
            VAN,
        )
    with pytest.raises(HighBeaconError):
        build_high_beacon_block(
            HighBeaconSpec(recipe="electronic-circuit", machine="assembling-machine-3", target="iron-plate"),
            VAN,
        )
    with pytest.raises(ValueError):
        HighBeaconSpec(recipe="electronic-circuit", beacons_per_machine=3)
    with pytest.raises(ValueError):
        HighBeaconSpec(recipe="electronic-circuit", beacons_per_machine=9)

    # 节能插件塔 + 空机器插件也应合法通过
    lay_eff = build_high_beacon_block(
        HighBeaconSpec(
            recipe="electronic-circuit",
            machine="assembling-machine-3",
            machines=2,
            beacons_per_machine=4,
            modules=[],
            beacon_modules=[E3, E3],
        ),
        VAN,
    )
    _assert_all_invariants(lay_eff, VAN, expected_beacons=4)
    assert lay_eff.info["power_mult"] == pytest.approx(0.2)


# ---------------------------------------------------------------------------
# 3. 液态金属熔炼阵列（`build_molten_smelter`）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("metal", ["iron", "copper"])
@pytest.mark.parametrize("source,surface", [("ore", "nauvis"), ("lava", "vulcanus"), ("auto", "nauvis"), ("auto", "vulcanus")])
@pytest.mark.parametrize("beacons", [0, 4, 8])
@pytest.mark.parametrize("feeding", ["belt", "bot"])
def test_molten_smelter_full_matrix(metal: str, source: str, surface: str, beacons: int, feeding: str) -> None:
    """全覆盖铁/铜 × 矿石(母星)/岩浆(Vulcanus) × 0/4/8 塔 × belt/bot 的熔炼总管与加压泵。"""
    spec = MoltenSmelterSpec(
        metal=metal,  # type: ignore[arg-type]
        source=source,  # type: ignore[arg-type]
        surface=surface,
        machines=2,
        beacons_per_machine=beacons,
        feeding=feeding,  # type: ignore[arg-type]
    )
    lay = build_molten_smelter(spec, SA)
    _assert_all_invariants(lay, SA, expected_beacons=beacons if beacons >= 4 else None)

    expected_fluid = f"molten-{metal}"
    expected_src = "lava" if (source == "lava" or (source == "auto" and surface == "vulcanus")) else "ore"
    assert lay.info["fluid"] == expected_fluid
    assert lay.info["source"] == expected_src
    assert lay.info["productivity_mult"] == pytest.approx(1.9)  # Foundry +50% + 4×prod3 +40%

    # 必须存在加压泵与外部液态金属输出口
    pumps = [e for e in lay.entities if e.name == PUMP]
    assert len(pumps) == lay.info["pumps"] >= 1
    assert lay.info["pumps"] * PUMP_FLOW_PER_S >= float(lay.info["molten_rate"]) - 1e-6
    fluid_out_ports = [p for p in lay.ports if p.kind == "out" and expected_fluid in p.items]
    assert len(fluid_out_ports) == 1 and fluid_out_ports[0].external

    if expected_src == "lava":
        # Vulcanus 熔岩模式必须有 lava 输入口与 stone 副产输出（belt 为出口，bot 为红箱）
        lava_ports = [p for p in lay.ports if p.kind == "in" and "lava" in p.items]
        assert len(lava_ports) == 1 and lava_ports[0].external
        assert "stone" in lay.info["byproducts"] and lay.info["byproducts"]["stone"] > 0
        if feeding == "belt":
            stone_ports = [p for p in lay.ports if p.kind == "out" and "stone" in p.items]
            assert len(stone_ports) == 1
        else:
            assert any(e.name == "passive-provider-chest" for e in lay.entities)
    else:
        assert lay.info["byproducts"] == {}
        assert f"{metal}-ore" in lay.info["inputs"] and "calcite" in lay.info["inputs"]


def test_molten_smelter_multi_pump_scaling_and_rotation() -> None:
    """高流量熔炼阵（>3000 molten/s）自动堆叠多台并联泵，且整体旋转平移后全校验不变量保持。"""
    lay = build_molten_smelter(
        MoltenSmelterSpec(metal="iron", source="lava", rate=3200.0, beacons_per_machine=8),
        SA,
    )
    _assert_all_invariants(lay, SA, expected_beacons=8)
    assert lay.info["molten_rate"] >= 3200.0 - 1e-6
    assert lay.info["pumps"] >= 3
    assert lay.info["mass_balance"]["pump_capacity_per_s"] == lay.info["pumps"] * PUMP_FLOW_PER_S

    # 刚体旋转 90°/180°/270° + 平移后物理检查仍 100% 通过
    for turn in (1, 2, 3):
        rot = lay.rotated(turn).moved(35, -20)
        _assert_all_invariants(rot, SA, expected_beacons=8)


def test_molten_smelter_recipe_name_fallback_compat() -> None:
    """若外部游戏数据使用旧名 `molten-iron` 而非 `iron-ore-melting`，仍可自动兼容解析。"""
    custom = SA.model_copy(deep=True)
    r_old = custom.recipes.pop("iron-ore-melting").model_copy(update={"name": "molten-iron"})
    custom.recipes["molten-iron"] = r_old
    rec, fl, src = resolve_smelter_recipe("iron", "ore", "nauvis", custom)
    assert (rec, fl, src) == ("molten-iron", "molten-iron", "ore")


# ---------------------------------------------------------------------------
# 4. 就地铸造块（`build_local_casting_block`）与端到端质量守恒
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "product",
    [
        "iron-plate",
        "copper-plate",
        "steel-plate",
        "iron-gear-wheel",
        "copper-cable",
        "low-density-structure",
        "iron-stick",
        "pipe",
        "pipe-to-ground",
        "concrete",
    ],
)
@pytest.mark.parametrize("beacons", [0, 4, 8])
@pytest.mark.parametrize("feeding", ["belt", "bot"])
def test_local_casting_all_products_matrix(product: str, beacons: int, feeding: str) -> None:
    """全覆盖 6 种核心 + 4 种扩展铸造产物 × 0/4/8 插件塔 × belt/bot 供料。"""
    spec = LocalCastingSpec(
        product=product,
        machines=2,
        beacons_per_machine=beacons,
        feeding=feeding,  # type: ignore[arg-type]
    )
    lay = build_local_casting_block(spec, SA)
    _assert_all_invariants(lay, SA, expected_beacons=beacons if beacons >= 4 else None)

    assert lay.info["kind"] == "local_casting"
    assert lay.info["product"] == product
    assert lay.info["recipe"] == CASTING_RECIPES[product]
    assert lay.info["molten_inputs"]  # 至少消耗一种液态金属
    assert lay.info["rate"] > 0

    # 验证质量守恒：inputs / crafts_s 与 recipe 原料配比 100% 吻合
    mb = lay.info["mass_balance"]
    crafts_s = float(mb["crafts_per_s"])
    r = SA.recipes[lay.info["recipe"]]
    for a in r.ingredients:
        assert lay.info["inputs"][a.name] == pytest.approx(a.amount * crafts_s, rel=1e-5)
    for fl, val in lay.info["molten_inputs"].items():
        assert mb["molten_per_product"][fl] == pytest.approx(val / float(lay.info["rate"]), rel=1e-5)

    # 所有流体输入口都必须登记为 external 入口
    for fl in lay.info["fluid_inputs"]:
        assert any(p.kind == "in" and p.external and fl in p.items for p in lay.ports)


def test_local_casting_accepts_recipe_name_and_lds_dual_molten_zero_mixing() -> None:
    """`casting-low-density-structure` 同时接 molten-iron + molten-copper + plastic-bar，0 串液且支持传配方名。"""
    rec, prod = resolve_casting_recipe("casting-low-density-structure", SA)
    assert (rec, prod) == ("casting-low-density-structure", "low-density-structure")

    lay = build_local_casting_block(
        LocalCastingSpec(product="casting-low-density-structure", rate=5.0, beacons_per_machine=8),
        SA,
    )
    _assert_all_invariants(lay, SA, expected_beacons=8)
    assert float(lay.info["rate"]) >= 5.0 - 1e-6
    assert set(lay.info["molten_inputs"].keys()) == {"molten-iron", "molten-copper"}
    assert set(lay.info["solid_inputs"].keys()) == {"plastic-bar"}

    # 校验两条液态金属管网彻底独立（不存在同时含两种液体的管网）
    frep = check_sa_fluids(lay.entities, SA, fed=True)
    assert frep.ok
    fluid_sets = [set(net["fluids"]) for net in frep.networks if net["fluids"]]
    assert {"molten-iron"} in fluid_sets and {"molten-copper"} in fluid_sets
    assert all(len(fs) == 1 for fs in fluid_sets)


def test_end_to_end_molten_smelter_to_local_casting_mass_balance() -> None:
    """端到端熔炼→铸造质量守恒：50 铁矿→950 液态铁→180.5 铁板（铸造厂+4×prod3 两级复利 1.9×1.9 = 3.61 倍）。"""
    cast_lay = build_local_casting_block(
        LocalCastingSpec(product="iron-plate", rate=90.0, beacons_per_machine=8),
        SA,
    )
    _assert_all_invariants(cast_lay, SA, expected_beacons=8)
    molten_need = float(cast_lay.info["molten_inputs"]["molten-iron"])
    plate_rate = float(cast_lay.info["rate"])

    smelt_lay = build_molten_smelter(
        MoltenSmelterSpec(metal="iron", source="ore", rate=molten_need, beacons_per_machine=8),
        SA,
    )
    _assert_all_invariants(smelt_lay, SA, expected_beacons=8)
    molten_supply = float(smelt_lay.info["molten_rate"])
    assert molten_supply >= molten_need - 1e-6

    # 单单位铁矿经两级铸造厂（+90% 产能 × +90% 产能）折算出的铁板倍率 = (500/50 * 1.9) * (2/20 * 1.9) = 3.61
    molten_per_ore = molten_supply / float(smelt_lay.info["inputs"]["iron-ore"])
    plates_per_molten = plate_rate / molten_need
    assert molten_per_ore == pytest.approx(19.0, rel=1e-5)
    assert plates_per_molten == pytest.approx(0.19, rel=1e-5)
    assert molten_per_ore * plates_per_molten == pytest.approx(3.61, rel=1e-5)


def test_molten_bus_validation_errors_and_aquilo_casting() -> None:
    """非法参数、缺少 SA 原型报错清晰；Aquilo 防冻模式零结冰单热网。"""
    with pytest.raises(MoltenBusError):
        build_molten_smelter(MoltenSmelterSpec(metal="iron", beacons_per_machine=2), SA)
    with pytest.raises(MoltenBusError):
        build_local_casting_block(LocalCastingSpec(product="iron-plate", beacons_per_machine=3), SA)
    with pytest.raises(MoltenBusError):
        build_local_casting_block(LocalCastingSpec(product="electronic-circuit"), SA)
    with pytest.raises(MoltenBusError):
        build_molten_smelter(MoltenSmelterSpec(metal="iron"), VAN)
    with pytest.raises(MoltenBusError):
        build_local_casting_block(LocalCastingSpec(product="iron-plate"), VAN)

    lay_aq = build_local_casting_block(
        LocalCastingSpec(product="steel-plate", machines=2, beacons_per_machine=0, feeding="bot", aquilo_heat=True),
        SA,
    )
    _assert_all_invariants(lay_aq, SA, check_heat=True)


# ---------------------------------------------------------------------------
# 5. 专项回归：品质插件禁用、异常机器插件、速率超限、机械臂/电杆校验、Aquilo 全矩阵与吞吐告警
# ---------------------------------------------------------------------------


def test_quality_module_rejected_in_beacons_and_coverage_verifier() -> None:
    """Factorio 2.1 插件塔严禁品质插件：构建器与 verify_beacon_coverage 均须显式拦截。"""
    with pytest.raises(HighBeaconError):
        build_high_beacon_block(
            HighBeaconSpec(
                recipe="electronic-circuit",
                machine="assembling-machine-3",
                beacon_modules=["quality-module-3", "quality-module-3"],
            ),
            SA,
        )
    with pytest.raises(MoltenBusError):
        build_molten_smelter(
            MoltenSmelterSpec(
                metal="iron",
                beacons_per_machine=4,
                beacon_modules=["quality-module-3", "speed-module-3"],
            ),
            SA,
        )
    with pytest.raises(MoltenBusError):
        build_local_casting_block(
            LocalCastingSpec(
                product="iron-plate",
                beacons_per_machine=4,
                beacon_modules=["quality-module-3", "speed-module-3"],
            ),
            SA,
        )

    lay = build_high_beacon_block(
        HighBeaconSpec(recipe="electronic-circuit", machine="assembling-machine-3", machines=2, beacons_per_machine=4),
        SA,
    )
    next(e for e in lay.entities if e.name == BEACON).modules = ["quality-module-3", S3]
    rep = verify_beacon_coverage(lay, SA, expected_beacons=4)
    assert not rep.ok
    assert any(i.kind == "beacon_invalid_module" for i in rep.issues)


def test_verify_beacon_coverage_handles_invalid_machine_modules_and_custom_target() -> None:
    """机器本身带非法插件/超槽位时 verify_beacon_coverage 返回结构化 issue 而非崩溃，并支持非首产物 target。"""
    lay_pipe = build_high_beacon_block(
        HighBeaconSpec(recipe="casting-pipe", machine="foundry", machines=2, beacons_per_machine=4),
        SA,
    )
    f_ent = next(e for e in lay_pipe.entities if e.name == "foundry")
    f_ent.modules = [P3] * 5  # casting-pipe 禁产能且超 4 槽
    rep = verify_beacon_coverage(lay_pipe, SA, expected_beacons=4)
    assert not rep.ok
    kinds = {i.kind for i in rep.issues}
    assert "machine_slots_exceeded" in kinds
    assert "machine_invalid_module" in kinds

    # molten-iron-from-lava 首产物是 stone，指定 target='molten-iron' 时 total_throughput 须与 lay.info['rate'] 一致
    lay_lava = build_high_beacon_block(
        HighBeaconSpec(
            recipe="molten-iron-from-lava",
            machine="foundry",
            machines=2,
            beacons_per_machine=4,
            target="molten-iron",
        ),
        SA,
    )
    cov_lava = verify_beacon_coverage(lay_lava, SA, expected_beacons=4)
    assert cov_lava.ok
    assert cov_lava.total_throughput == pytest.approx(float(lay_lava.info["rate"]), rel=1e-5)


def test_rate_cap_inserter_pole_and_warnings_validation() -> None:
    """rate 反算超单块上限抛领域异常而非 ValidationError；长臂/燃料臂/大电杆明确拒绝；满带与非火山岩浆写入 warnings。"""
    with pytest.raises(HighBeaconError):
        build_high_beacon_block(HighBeaconSpec(recipe="electronic-circuit", rate=50000.0, beacons_per_machine=8), SA)
    with pytest.raises(MoltenBusError):
        build_molten_smelter(MoltenSmelterSpec(metal="iron", rate=50000.0, beacons_per_machine=8), SA)
    with pytest.raises(MoltenBusError):
        build_local_casting_block(LocalCastingSpec(product="iron-plate", rate=5000.0, beacons_per_machine=8), SA)
    with pytest.raises(MoltenBusError):
        build_local_casting_block(LocalCastingSpec(product="iron-plate", rate=5000.0, beacons_per_machine=0), SA)

    for bad_ins in ("long-handed-inserter", "burner-inserter"):
        with pytest.raises(HighBeaconError):
            build_high_beacon_block(HighBeaconSpec(recipe="electronic-circuit", inserter=bad_ins), SA)
        with pytest.raises(MoltenBusError):
            build_molten_smelter(MoltenSmelterSpec(metal="iron", inserter=bad_ins), SA)
        with pytest.raises(MoltenBusError):
            build_local_casting_block(LocalCastingSpec(product="iron-plate", inserter=bad_ins), SA)

    with pytest.raises(HighBeaconError):
        build_high_beacon_block(HighBeaconSpec(recipe="electronic-circuit", pole="big-electric-pole"), SA)
    with pytest.raises(MoltenBusError):
        build_molten_smelter(MoltenSmelterSpec(metal="iron", pole="big-electric-pole"), SA)
    with pytest.raises(MoltenBusError):
        build_local_casting_block(LocalCastingSpec(product="iron-plate", pole="big-electric-pole"), SA)

    # 8 台 8 塔绿板必超 45/s 蓝带上限 -> 写入 lay.warnings
    lay_sat = build_high_beacon_block(
        HighBeaconSpec(recipe="electronic-circuit", machine="assembling-machine-3", machines=8, beacons_per_machine=8),
        SA,
    )
    _assert_all_invariants(lay_sat, SA, expected_beacons=8)
    assert any("超过" in w for w in lay_sat.warnings)

    # 非火山星强指定 source='lava' -> 写入 lay.warnings 提醒岩浆仅 Vulcanus 原生可得
    lay_nv_lava = build_molten_smelter(MoltenSmelterSpec(metal="iron", source="lava", surface="nauvis", machines=2), SA)
    _assert_all_invariants(lay_nv_lava, SA)
    assert any("Vulcanus" in w for w in lay_nv_lava.warnings)


@pytest.mark.parametrize(
    "machine,recipe,beacons,feeding,machines",
    [
        ("assembling-machine-3", "electronic-circuit", 8, "belt", 4),
        ("assembling-machine-3", "processing-unit", 8, "belt", 4),
        ("assembling-machine-3", "low-density-structure", 6, "belt", 4),
        ("assembling-machine-3", "low-density-structure", 8, "bot", 4),
        ("electric-furnace", "iron-plate", 8, "belt", 4),
        ("foundry", "casting-iron", 8, "belt", 4),
        ("foundry", "casting-low-density-structure", 8, "belt", 4),
        ("electromagnetic-plant", "electromagnetic-science-pack", 8, "belt", 4),
        ("electromagnetic-plant", "quantum-processor", 8, "bot", 4),
        ("cryogenic-plant", "cryogenic-science-pack", 4, "belt", 4),
        ("cryogenic-plant", "cryogenic-science-pack", 8, "belt", 4),
        ("cryogenic-plant", "fluoroketone-cooling", 8, "belt", 4),
    ],
)
def test_aquilo_heat_high_beacon_dense_matrix(
    machine: str,
    recipe: str,
    beacons: int,
    feeding: str,
    machines: int,
) -> None:
    """Aquilo 防冻模式在五大机器 × 4~8 塔 × belt/bot 下均达成 0 结冰单连通热网。"""
    lay = build_high_beacon_block(
        HighBeaconSpec(
            recipe=recipe,
            machine=machine,
            machines=machines,
            beacons_per_machine=beacons,
            feeding=feeding,  # type: ignore[arg-type]
            aquilo_heat=True,
        ),
        SA,
    )
    _assert_all_invariants(lay, SA, expected_beacons=beacons, check_heat=True)


def test_aquilo_heat_impossible_belt_cut_rejected_cleanly() -> None:
    """3×3/4×4 机器 8 塔无塔缝 + >=3 种固体双带或 5~6 种固体双面编织带在 Aquilo 明确拒绝并指引改用 bot。"""
    with pytest.raises(HighBeaconError, match="bot"):
        build_high_beacon_block(
            HighBeaconSpec(
                recipe="low-density-structure",
                machine="assembling-machine-3",
                machines=4,
                beacons_per_machine=8,
                feeding="belt",
                aquilo_heat=True,
            ),
            SA,
        )
    with pytest.raises(HighBeaconError, match="bot"):
        build_high_beacon_block(
            HighBeaconSpec(
                recipe="quantum-processor",
                machine="electromagnetic-plant",
                machines=2,
                beacons_per_machine=4,
                feeding="belt",
                aquilo_heat=True,
            ),
            SA,
        )


@pytest.mark.parametrize("source", ["ore", "lava"])
@pytest.mark.parametrize("beacons", [0, 4, 8])
@pytest.mark.parametrize("feeding", ["belt", "bot"])
def test_aquilo_heat_molten_smelter_including_multipump_bridge(source: str, beacons: int, feeding: str) -> None:
    """Aquilo 熔炼阵（含 12 台 8 塔多泵堆叠）通过地下管桥留热管穿口实现全泵防冻与单连通热网。"""
    n_m = 12 if beacons == 8 else 6
    lay = build_molten_smelter(
        MoltenSmelterSpec(
            metal="iron",
            source=source,  # type: ignore[arg-type]
            surface="vulcanus" if source == "lava" else "aquilo",
            machines=n_m,
            beacons_per_machine=beacons,
            feeding=feeding,  # type: ignore[arg-type]
            aquilo_heat=True,
        ),
        SA,
    )
    _assert_all_invariants(lay, SA, expected_beacons=beacons if beacons >= 4 else None, check_heat=True)
    actual_pumps = sum(1 for e in lay.entities if e.name == PUMP)
    assert actual_pumps == lay.info["pumps"]
    if beacons == 8:
        assert lay.info["pumps"] >= 5


@pytest.mark.parametrize("product", ["iron-plate", "steel-plate", "low-density-structure", "concrete"])
@pytest.mark.parametrize("beacons", [0, 8])
@pytest.mark.parametrize("feeding", ["belt", "bot"])
def test_aquilo_heat_local_casting_full_matrix(product: str, beacons: int, feeding: str) -> None:
    """Aquilo 就地铸造块（含 0/8 塔、单/双液态金属、belt/bot）全部 0 结冰单连通热网。"""
    lay = build_local_casting_block(
        LocalCastingSpec(
            product=product,
            machines=4,
            beacons_per_machine=beacons,
            feeding=feeding,  # type: ignore[arg-type]
            aquilo_heat=True,
        ),
        SA,
    )
    _assert_all_invariants(lay, SA, expected_beacons=beacons if beacons >= 4 else None, check_heat=True)
