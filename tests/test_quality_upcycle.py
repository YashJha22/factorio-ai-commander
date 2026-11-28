"""独立品质循环洗炼块（quality_upcycle）离线物理与马尔可夫概率单测。"""

from __future__ import annotations

import math

import pytest

from server.rules.gamedata import bundled_space_age
from server.geometry.templates.base import check_power, simulate_flow
from server.geometry.templates.quality_upcycle import (
    QUALITY_TIERS,
    QualityUpcycleError,
    QualityUpcycleSpec,
    build_quality_upcycle_block,
    estimate_upcycle_ratio,
    quality_module_chance,
    quality_step_probs,
)


def test_quality_step_probs_sum_to_one_and_cap_correctly() -> None:
    for q in (0.0, 0.05, 0.10, 0.248, 0.5, 1.0):
        for src in range(5):
            for cap in range(src, 5):
                dist = quality_step_probs(src, cap, q)
                assert math.isclose(sum(dist.values()), 1.0, rel_tol=1e-9, abs_tol=1e-12)
                assert all(src <= k <= cap for k in dist)
                assert all(v >= -1e-12 for v in dist.values())
    # 实测 2.1 单步分布：10% 品质从 normal 到 legendary 封顶
    d = quality_step_probs(0, 4, 0.10)
    assert math.isclose(d[0], 0.90, abs_tol=1e-9)
    assert math.isclose(d[1], 0.09, abs_tol=1e-9)
    assert math.isclose(d[2], 0.009, abs_tol=1e-9)
    assert math.isclose(d[3], 0.0009, abs_tol=1e-9)
    assert math.isclose(d[4], 0.0001, abs_tol=1e-9)


def test_estimate_upcycle_ratio_monotonic_and_analytic_uncommon() -> None:
    # 解析验算 uncommon（T=1, p=0.10, prod=0）
    # c0 = 1 / (1 - 0.9*0.25*0.9) = 1 / 0.7975 = 1.2539185
    # Y = c0 * (0.10 + 0.9*0.25*0.10) = c0 * 0.1225 = 0.1536050
    est_u = estimate_upcycle_ratio("uncommon", 0.10, recycle_bonus=0.10, craft_productivity=0.0, target_productivity=0.0)
    assert math.isclose(est_u.raw_input_multiplier, 1.0 / (0.1225 / 0.7975), rel_tol=1e-3)

    # 越高的目标品质，原料放大倍数严格递增
    mults = [
        estimate_upcycle_ratio(q, 0.10, recycle_bonus=0.10).raw_input_multiplier
        for q in ("uncommon", "rare", "epic", "legendary")
    ]
    assert mults[0] < mults[1] < mults[2] < mults[3]

    # 更高的品质插件概率（例如传说级 QM3 vs 普通级 QM3）或内置产能加成显著降低原料放大倍数
    leg_q = quality_module_chance("quality-module-3", 4, "legendary")
    norm_q = quality_module_chance("quality-module-3", 4, "normal")
    assert leg_q > norm_q * 2.0
    est_norm = estimate_upcycle_ratio("legendary", norm_q, recycle_bonus=norm_q)
    est_leg = estimate_upcycle_ratio("legendary", leg_q, recycle_bonus=leg_q)
    est_emp = estimate_upcycle_ratio("legendary", norm_q, recycle_bonus=norm_q, craft_productivity=0.5, target_productivity=0.9)
    assert est_leg.raw_input_multiplier < est_norm.raw_input_multiplier * 0.25
    assert est_emp.raw_input_multiplier < est_norm.raw_input_multiplier * 0.5


def test_estimate_rejects_invalid_inputs() -> None:
    with pytest.raises(QualityUpcycleError):
        estimate_upcycle_ratio("normal", 0.10)  # type: ignore[arg-type]
    with pytest.raises(QualityUpcycleError):
        estimate_upcycle_ratio("legendary", 0.0, recycle_bonus=0.0)


@pytest.mark.parametrize(
    ("recipe", "target_q", "expected_machine"),
    [
        ("quality-module-3", "legendary", "electromagnetic-plant"),
        ("electronic-circuit", "rare", "electromagnetic-plant"),
        ("beacon", "epic", "electromagnetic-plant"),
        ("assembling-machine-3", "uncommon", "assembling-machine-3"),
    ],
)
def test_build_quality_upcycle_block_physics_isolation_and_flow(
    recipe: str,
    target_q: str,
    expected_machine: str,
) -> None:
    data = bundled_space_age()
    spec = QualityUpcycleSpec(
        recipe=recipe,
        target_quality=target_q,  # type: ignore[arg-type]
        target_rate=0.02,
        output_cap=40,
    )
    lay = build_quality_upcycle_block(spec, data)

    # 1. 严格零碰撞、单电网全覆盖、完整物料流（含所有制造机与回收机）
    assert lay.collisions() == []
    pwr = check_power(lay, data)
    assert pwr.ok, f"供电异常: unpowered={pwr.unpowered}, components={pwr.components}"
    flow = simulate_flow(lay, data)
    assert flow.ok, f"物料流异常: {flow.issues}"
    assert flow.machines_total > 0 and flow.machines_ok == flow.machines_total

    # 2. 严格品质隔离：无主总线传送带接口，目标产物红箱与无线 lcond 完整
    assert lay.ports == []
    assert lay.info["isolated"] is True
    assert lay.info["quality_isolated"] is True
    assert lay.info["machine"] == expected_machine

    # 3. 核对目标档位不进回收机，且目标输出红箱只收 target_quality、带无线限产
    t_idx = QUALITY_TIERS.index(target_q)
    recyclers = [e for e in lay.entities if e.name == "recycler"]
    assert len(recyclers) >= t_idx
    assert all(e.role != f"recycler_{target_q}" for e in recyclers)
    assert all(e.modules == ["quality-module-3"] * 4 for e in recyclers)

    target_chests = [e for e in lay.entities if e.role == "target_output"]
    assert len(target_chests) >= t_idx + 1
    assert all(e.name == "passive-provider-chest" and e.quality == target_q for e in target_chests)

    keeper_ins = [e for e in lay.entities if e.role == "target_keeper_inserter"]
    assert len(keeper_ins) == len(target_chests)
    assert all(e.lcond is not None and e.lcond[1] == "<" and e.lcond[2] == 40 for e in keeper_ins)
    assert all(e.quality == target_q for e in keeper_ins)

    # 4. 核对蓝箱请求与垃圾清理标记、to_spec 序列化完整
    req_chests = [e for e in lay.entities if e.name == "requester-chest"]
    assert len(req_chests) >= 2 * t_idx + 1
    assert all(e.req and e.trash_unreq and e.quality is not None for e in req_chests)
    specs = lay.specs()
    assert any("rq" in s and s.get("tu") is True and "q" in s for s in specs)
    assert any("lc" in s for s in specs)


def test_quality_upcycle_target_tier_uses_productivity_when_allowed() -> None:
    data = bundled_space_age()
    # electronic-circuit 允许产能插件 → 最高档位制造机应装满 productivity-module-3
    lay_ec = build_quality_upcycle_block(
        QualityUpcycleSpec(recipe="electronic-circuit", target_quality="legendary"),
        data,
    )
    top_ec = [e for e in lay_ec.entities if e.role == "crafter_legendary"]
    assert top_ec and all(e.modules and all(m == "productivity-module-3" for m in e.modules) for e in top_ec)

    # quality-module-3 本身不允许产能插件 → 最高档位制造机自动退回 speed-module-3
    lay_qm = build_quality_upcycle_block(
        QualityUpcycleSpec(recipe="quality-module-3", target_quality="epic"),
        data,
    )
    top_qm = [e for e in lay_qm.entities if e.role == "crafter_epic"]
    assert top_qm and all(e.modules and all(m == "speed-module-3" for m in e.modules) for e in top_qm)


def test_quality_upcycle_fluid_recipe_warns_clearly() -> None:
    data = bundled_space_age()
    lay = build_quality_upcycle_block(
        QualityUpcycleSpec(recipe="processing-unit", target_quality="rare"),
        data,
    )
    assert lay.collisions() == []
    assert check_power(lay, data).ok
    assert any("流体" in w for w in lay.warnings)


def test_quality_upcycle_aquilo_heat_and_no_roboport() -> None:
    data = bundled_space_age()
    lay = build_quality_upcycle_block(
        QualityUpcycleSpec(
            recipe="electronic-circuit",
            target_quality="rare",
            target_rate=0.01,
            include_roboport=False,
            aquilo_heat=True,
        ),
        data,
    )
    assert lay.collisions() == []
    assert check_power(lay, data).ok
    assert simulate_flow(lay, data).ok
    assert not any(e.name == "roboport" for e in lay.entities)
    assert lay.info["heat_pipes"] > 0
    assert lay.info["unheated"] == 0
    assert lay.info["heat_components"] == 1
