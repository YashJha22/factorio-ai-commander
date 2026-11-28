"""总线对付宽湖、宽悬崖带（server/terrain.py）：规划时沿总线东延预估，计划里加改地形步骤（填海、炸悬崖），
只改车道带和走廊那几格；没研究先排科技；太宽 / 太贵报原因；虚影、角色模式等扫干净再建后面的模块。"""

from __future__ import annotations

from pathlib import Path

from server.rules.tech import Tech, TechState
from server.operations.terrain_ops import FILL_ITEM, BOOM_ITEM, SPAN_MAX
from tests.test_commander import D, make


def _bus(tmp_path: Path, tech: TechState | None = None):  # type: ignore[no-untyped-def]
    c, g = make(tmp_path, tech)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    return c, g


def _river(c, width: int) -> tuple[int, int]:  # type: ignore[no-untyped-def]
    a = c.bm.state.end_x + 8
    return a, a + width


def _plan(c):  # type: ignore[no-untyped-def]
    return c.plan_production("iron-gear-wheel", 1.0, reuse=True, mine=False, measure=False)


def test_wide_river_gets_landfill_step_and_bus_crosses(tmp_path: Path) -> None:
    c, g = _bus(tmp_path)
    a, b = _river(c, 20)
    g.river = [(a, b)]
    brief = _plan(c)
    kinds = [s["kind"] for s in brief["steps"]]
    assert "terrain" in kinds
    t = kinds.index("terrain")
    assert all(k != "module" for k in kinds[:t]), kinds          # 排在第一个总线模块前
    plan = c.plans[brief["id"]]
    step = plan.step("terrain")
    y0, y1 = step.params["rows"]
    assert step.bom[FILL_ITEM] == 20 * (y1 - y0)                # 只填车道带 + 走廊：宽 × 行数
    assert plan.bom[FILL_ITEM] == step.bom[FILL_ITEM]
    assert y1 == c.bm.state.geom.slot_y                          # 不填槽位行（产线跳过湖上的槽位）
    assert any("填海材料" in w for w in brief["warnings"])
    for s in plan.steps:
        if s.kind == "module":
            assert "terrain" in s.needs
    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], res
    assert step.status == "done"
    filled = g.filled
    assert len(filled) == 20 * (y1 - y0)
    assert all(a <= x < b and y0 <= y < y1 for x, y in filled)
    st = c.bm.state
    assert not st.gaps                                           # 填平了就不用钻地下
    m = st.modules[-1]
    assert m.x > b
    assert c.bm.validate().ok


def test_narrow_river_still_tunnels(tmp_path: Path) -> None:
    c, g = _bus(tmp_path)
    a, b = _river(c, 3)
    g.river = [(a, b)]
    brief = _plan(c)
    assert "terrain" not in [s["kind"] for s in brief["steps"]]


def test_wide_cliff_band_gets_explosives(tmp_path: Path) -> None:
    c, g = _bus(tmp_path)
    st = c.bm.state
    a = st.end_x + 8
    yb = st.geom.B
    # 东西向的悬崖带压在车道行上：每 4 格一段，共 5 段（20 格宽）
    g.cliffs = [(a + 4 * i, yb - 3, a + 4 * i + 4, yb - 1) for i in range(5)]
    brief = _plan(c)
    plan = c.plans[brief["id"]]
    step = plan.step("terrain")
    assert step.bom == {BOOM_ITEM: 5}
    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], res
    assert not g.cliffs
    assert c.bm.validate().ok


def test_cliff_south_of_band_is_left_alone(tmp_path: Path) -> None:
    """只炸压在车道带 / 走廊上的悬崖；槽位行以南的不动（产线会跳过那些槽位）。"""
    c, g = _bus(tmp_path)
    st = c.bm.state
    a = st.end_x + 8
    y = st.geom.slot_y + 3
    g.cliffs = [(a + 4 * i, y, a + 4 * i + 4, y + 2) for i in range(5)]
    brief = _plan(c)
    assert "terrain" not in [s["kind"] for s in brief["steps"]]


def test_too_wide_reports_reason(tmp_path: Path) -> None:
    c, g = _bus(tmp_path)
    a, b = _river(c, SPAN_MAX + 20)
    g.river = [(a, b)]
    brief = _plan(c)
    assert any(f"超过 {SPAN_MAX} 格" in w for w in brief["warnings"]), brief["warnings"]
    res = c.execute_plan(brief["id"], build_mode="instant")
    fail = [r for r in res["results"] if r.get("ok") is False]
    assert fail and "换总线原点" in fail[0]["reason"], res["results"]
    assert not g.filled


def test_landfill_research_goes_first(tmp_path: Path) -> None:
    tech = TechState(known=set(D.recipes), enabled=set(D.recipes) - {"landfill", "cliff-explosives"})
    tech.techs["landfill"] = Tech(name="landfill", researched=False, prereqs=[], unlocks=["landfill"], count=50,
                                  ingredients={"automation-science-pack": 1, "logistic-science-pack": 1}, seconds=30)
    c, g = _bus(tmp_path, tech)
    a, b = _river(c, 20)
    g.river = [(a, b)]
    brief = _plan(c)
    assert brief["steps"][0]["kind"] == "research"
    assert "landfill" in c.plans[brief["id"]].steps[0].params["techs"]
    plan = c.plans[brief["id"]]
    assert plan.step("terrain").status == "waiting_research"
    res = c.execute_plan(brief["id"], build_mode="instant")
    assert "landfill" in g.research
    assert not g.filled
    assert any(r["step"] == "terrain" and r.get("status") == "waiting_research" for r in res["results"])
    # 模块等改地形，不会先撞到湖上
    assert not any(s.kind == "module" and s.status == "submitted" for s in plan.steps)


def test_cliff_explosives_behind_trigger_tech_warns(tmp_path: Path) -> None:
    """太空时代：悬崖炸药科技前置有冶金科技包（触发式，火山星）——计划里说清楚母星上研究不了。"""
    tech = TechState(known=set(D.recipes), enabled=set(D.recipes) - {"cliff-explosives"})
    tech.techs["metallurgic-science-pack"] = Tech(name="metallurgic-science-pack", researched=False, trigger="craft-item",
                                                  unlocks=[])
    tech.techs["cliff-explosives"] = Tech(name="cliff-explosives", researched=False, prereqs=["metallurgic-science-pack"],
                                          unlocks=["cliff-explosives"], count=500,
                                          ingredients={"automation-science-pack": 1}, seconds=30)
    c, g = _bus(tmp_path, tech)
    st = c.bm.state
    a = st.end_x + 8
    g.cliffs = [(a + 4 * i, st.geom.B - 3, a + 4 * i + 4, st.geom.B - 1) for i in range(5)]
    brief = _plan(c)
    assert any("触发式科技" in w and "metallurgic-science-pack" in w for w in brief["warnings"]), brief["warnings"]
    # 研究不完的不排进研究队列；改地形一直等研究，后面的模块也等
    plan = c.plans[brief["id"]]
    assert not any("cliff-explosives" in s.params.get("techs", []) for s in plan.steps if s.kind == "research")
    assert plan.step("terrain").status == "waiting_research"
    c.execute_plan(brief["id"], build_mode="instant")
    assert "cliff-explosives" not in g.research
    assert not any(s.kind == "module" and s.status == "submitted" for s in plan.steps)


def test_ghost_mode_waits_until_filled(tmp_path: Path) -> None:
    c, g = _bus(tmp_path)
    a, b = _river(c, 20)
    g.river = [(a, b)]
    brief = _plan(c)
    plan = c.plans[brief["id"]]
    res = c.execute_plan(brief["id"], build_mode="ghost")
    assert g.terraform_calls and g.terraform_calls[-1]["mode"] == "ghost"
    fail = [r for r in res["results"] if r.get("ok") is False]
    assert fail and "已下单改地形" in fail[0]["reason"], res["results"]
    assert not any(s.kind == "module" and s.status == "submitted" for s in plan.steps)
    # 机器人填完：再执行一次，扫干净 → 完成，后面的模块接着建
    for x, y in g.terraform_calls[-1]["tiles"]:
        g.filled.add((int(x), int(y)))
    res = c.execute_plan(brief["id"], build_mode="ghost")
    assert plan.step("terrain").status == "done"
    assert not res["left"], res


def test_unplanned_wide_river_filled_on_the_fly(tmp_path: Path) -> None:
    """计划没预估到（单独建产线、或产线跳过的槽位比预估多）：总线东延撞上宽河时，材料科技研究了就当场填，记日志。"""
    c, g = _bus(tmp_path)
    c.build_smelting_line("iron-ore", 0.5)
    a, b = c.bm.next_slot_x() + 6, c.bm.next_slot_x() + 26
    g.river = [(a, b)]
    out = c.build_production_module("iron-gear-wheel", 0.5, build_mode="instant")
    assert out["ok"], out.get("reason")
    assert c.terrain_log and c.terrain_log[-1]["water"] > 0
    assert not c.bm.state.gaps
    assert c.bm.validate().ok
