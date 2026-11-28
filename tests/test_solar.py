"""太阳能场（D2，templates/solar.py）：母星昼夜出力曲线、过夜要的蓄电池、变电站格子布局、规划器按 power=solar 配电站、
发电统计按全天能恒定供的功率算、指挥官把太阳能场建在总线外。"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.planning import PlanContext, make_plan
from server.rules.tech import TechState
from server.geometry.templates.base import check_power
from server.geometry.templates.solar import (ACC, AVG, PANEL, SUBSTATION, SolarSpec, accs_for, build_solar, cells_for, light,
                                    panels_for_kw, solar_spec_for_kw, storage_per_panel_mj, sustain_kw)
from server.geometry.upgrade_math import power_capacity_w
from tests.test_commander import D, make


def test_day_curve_and_night_storage() -> None:
    """全天平均出力 70%；恒定 70% 负载时每块板夜里要 4.23 MJ（25200 tick 一天），约 0.847 个蓄电池。"""
    n = 25200
    assert abs(sum(light((i + 0.5) / n) for i in range(n)) / n - AVG) < 1e-6
    assert light(0.0) == 1.0 and light(0.5) == 0.0 and abs(light(0.35) - 0.5) < 1e-9
    assert abs(storage_per_panel_mj() - 4.2336) < 0.01
    assert accs_for(100) == 85
    assert storage_per_panel_mj(0.0) == 0.0


def test_sustain_limited_by_accumulators() -> None:
    """板够、蓄电池够：全天恒定供 42 kW/块；没有蓄电池：夜里出力为 0，恒定能供 0；蓄电池一半：介于两者之间。"""
    assert abs(sustain_kw(100, accs_for(100)) - 100 * 42) < 5
    assert sustain_kw(100, 0) < 1e-6
    half = sustain_kw(100, accs_for(100) // 2)
    assert 0 < half < 100 * 42
    assert sustain_kw(0, 10) == 0.0


@pytest.mark.parametrize("panels", [1, 31, 32, 100, 250])
def test_solar_layout(panels: int) -> None:
    """板、蓄电池数量正好；不重叠；每块板、每个蓄电池都在变电站供电范围里，变电站连成一张网。"""
    accs = accs_for(panels)
    lay = build_solar(SolarSpec(panels=panels, accumulators=accs), D)
    assert sum(e.name == PANEL for e in lay.entities) == panels
    assert sum(e.name == ACC for e in lay.entities) == accs
    assert not lay.collisions()
    rep = check_power(lay, D)
    assert rep.ok and rep.components == 1, (rep.unpowered[:3], rep.components)
    pc, ac = cells_for(panels, accs)
    assert sum(e.name == SUBSTATION for e in lay.entities) == pc + ac + 1      # + 北边的接线变电站
    link = [e for e in lay.entities if e.role == "link"]
    assert len(link) == 1 and link[0].y + link[0].h <= min(e.y for e in lay.entities if e.name == PANEL)
    assert abs(lay.info["avg_kw"] - sustain_kw(panels, accs)) < 0.1


def test_spec_for_target() -> None:
    spec = solar_spec_for_kw(10_000)
    assert spec.panels == panels_for_kw(10_000) == 239 and spec.accumulators == accs_for(239)
    assert sustain_kw(spec.panels, spec.accumulators) >= 10_000


def test_planner_solar_power_step() -> None:
    """power_source=solar：缺电时配太阳能场（全天恒定供缺口 ×1.2），不配蒸汽电站和电站煤矿。"""
    ctx = PlanContext(data=D, tech=TechState.everything(), power_ok=False, mine=True, power_source="solar")
    p = make_plan(ctx, "electronic-circuit", 2.0)
    kinds = [s.kind for s in p.steps]
    assert "solar" in kinds and "power" not in kinds
    assert not any(s.kind == "mining" and "power" in s.title for s in p.steps)
    sol = next(s for s in p.steps if s.kind == "solar")
    assert sol.bom.get(PANEL) == sol.params["panels"] and sol.bom.get(SUBSTATION)
    assert any("太阳能场排在最后" in w for w in p.warnings)      # 没有总线电线杆：排到最后
    steam = make_plan(PlanContext(data=D, tech=TechState.everything(), power_ok=False, mine=True), "electronic-circuit", 2.0)
    assert any(s.kind == "power" for s in steam.steps) and not any(s.kind == "solar" for s in steam.steps)


def test_power_capacity_counts_solar_sustained() -> None:
    """发电统计：太阳能不按峰值算，按全天能恒定供的功率（看蓄电池）；老 Mod 不报蓄电池数时按平均出力。"""
    gens = {"solar-panel": {"n": 100, "w": 100 * 60_000.0}}
    assert abs(power_capacity_w({"generators": gens, "accumulators": 85}, D) - 4_200_000) < 5_000
    assert power_capacity_w({"generators": gens, "accumulators": 0}, D) < 1.0
    assert abs(power_capacity_w({"generators": gens}, D) - 4_200_000) < 1.0
    # 实机 Mod 读到的太阳能板出力是 0：只看块数
    zero = {"solar-panel": {"n": 100, "w": 0.0}}
    assert abs(power_capacity_w({"generators": zero, "accumulators": 85}, D) - 4_200_000) < 5_000
    assert abs(power_capacity_w({"generators": zero}, D) - 4_200_000) < 1.0


def test_commander_builds_solar_detached(tmp_path: Path) -> None:
    """build_power_block(kind=solar)：太阳能场建在总线外空地上，电线杆接回总线电网；离线供电校验通过。"""
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, ["iron-ore"])
    c.build_smelting_line("iron-ore", 0.5)
    out = c.build_power_block(3.0, build_mode="instant", kind="solar")
    assert out["ok"], out.get("reason")
    assert out["panels"] == panels_for_kw(3000) and out["avg_kw"] >= 3000
    m = next(x for x in c.bm.state.detached if x.kind == "solar")
    assert sum(e.name == PANEL for e in m.entities) == out["panels"]
    built = [e for lb, e in g.built if e["n"] == PANEL]
    assert len(built) == out["panels"]
    with pytest.raises(Exception, match="kind 只能是"):
        c.build_power_block(3.0, kind="wind")


def test_execute_plan_with_solar(tmp_path: Path) -> None:
    """plan_production(power=solar) 执行：先建产线，总线有电线杆以后建太阳能场、接回总线电网，计划全部完成。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("iron-gear-wheel", 0.5, reuse=False, mine=False, power="solar")
    plan = c.plans[brief["id"]]
    assert any(s.kind == "solar" for s in plan.steps) and not any(s.kind == "power" for s in plan.steps)
    res = c.execute_plan(brief["id"], build_mode="instant", max_steps=60)
    assert not res["left"], res
    assert any(m.kind == "solar" for m in c.bm.state.detached)
    with pytest.raises(Exception, match="power 只能是"):
        c.plan_production("iron-gear-wheel", 0.5, power="wind")
