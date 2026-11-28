"""规划器：科技没解锁时先排研究、档位按已研究科技升级、复用玩家产线、计划可序列化。"""

from __future__ import annotations

from server.geometry.bus_layout import BusManager
from server.rules.gamedata import bundled
from server.planning import METER_PARTS, QUOTA_PARTS, Plan, PlanContext, make_plan, module_layout
from server.rules.tech import Tech, TechState

D = bundled()

BASIC = {
    "iron-plate", "copper-plate", "stone-brick", "iron-gear-wheel", "copper-cable", "electronic-circuit",
    "transport-belt", "burner-inserter", "inserter", "stone-furnace", "small-electric-pole", "pipe",
    "offshore-pump", "boiler", "steam-engine", "automation-science-pack", "lab", "wooden-chest", "iron-chest",
    "electric-mining-drill", "burner-mining-drill", "pipe-to-ground", "repair-pack", "radar",
}

TECHS = [
    Tech(name="automation", unlocks=["assembling-machine-1", "long-handed-inserter"], count=10,
         ingredients={"automation-science-pack": 1}, seconds=10),
    Tech(name="logistics", unlocks=["underground-belt", "splitter"], count=50,
         ingredients={"automation-science-pack": 1}, seconds=15),
    Tech(name="logistic-science-pack", unlocks=["logistic-science-pack"], count=75,
         ingredients={"automation-science-pack": 1}, seconds=5),
    Tech(name="fast-inserter", prereqs=["automation"], unlocks=["fast-inserter"], count=30,
         ingredients={"automation-science-pack": 1}, seconds=15),
    Tech(name="steel-processing", unlocks=["steel-plate", "steel-chest"], count=50,
         ingredients={"automation-science-pack": 1}, seconds=5),
    Tech(name="automation-2", prereqs=["automation", "logistic-science-pack", "steel-processing"],
         unlocks=["assembling-machine-2"], count=40,
         ingredients={"automation-science-pack": 1, "logistic-science-pack": 1}, seconds=15),
    Tech(name="logistics-2", prereqs=["logistics", "logistic-science-pack"],
         unlocks=["fast-transport-belt", "fast-underground-belt", "fast-splitter"], count=200,
         ingredients={"automation-science-pack": 1, "logistic-science-pack": 1}, seconds=30),
    Tech(name="advanced-material-processing", prereqs=["steel-processing", "logistic-science-pack"],
         unlocks=["steel-furnace"], count=75,
         ingredients={"automation-science-pack": 1, "logistic-science-pack": 1}, seconds=30),
    Tech(name="electronics", prereqs=["automation"], unlocks=[], trigger="craft-item"),
]


def tech_state(researched: set[str] = frozenset()) -> TechState:  # type: ignore[assignment]
    st = TechState(known=set(D.recipes))
    for t in TECHS:
        t2 = t.model_copy(update={"researched": t.name in researched})
        st.techs[t.name] = t2
    st.enabled = set(BASIC)
    for name in researched:
        st.enabled |= set(st.techs[name].unlocks)
    return st


def test_locked_plan_starts_with_research() -> None:
    plan = make_plan(PlanContext(data=D, tech=tech_state(), power_ok=False), "automation-science-pack", 0.5)
    assert plan.steps[0].kind == "research"
    techs = plan.steps[0].params["techs"]
    # 组装机和总线需要的地下带/分流器都得先研究
    assert "automation" in techs and "logistics" in techs
    assert plan.tiers["assembler"] == "assembling-machine-1"
    assert plan.tiers["inserter"] == "inserter"
    kinds = [s.kind for s in plan.steps]
    assert "power" in kinds and "smelting" in kinds
    # 产线用到了未解锁的东西，标成等研究
    mods = [s for s in plan.steps if s.kind == "module"]
    assert mods and all(s.status == "waiting_research" for s in mods)
    assert plan.research.packs.get("automation-science-pack", 0) >= 60
    # 上游（冶炼）排在使用者之前
    order = [s.id for s in plan.steps]
    for s in plan.steps:
        for d in s.needs:
            assert order.index(d) < order.index(s.id)


def test_researched_tech_upgrades_tiers() -> None:
    st = tech_state({"automation", "logistics", "logistic-science-pack", "steel-processing", "automation-2",
                     "fast-inserter"})
    plan = make_plan(PlanContext(data=D, tech=st), "automation-science-pack", 0.5)
    assert plan.tiers["assembler"] == "assembling-machine-2"
    assert plan.tiers["inserter"] == "fast-inserter"
    assert plan.steps[0].kind != "research"
    assert all(s.status == "pending" for s in plan.steps)
    # 模板里真的用了 2 型组装机和快速机械臂
    bom = plan.bom
    assert bom.get("assembling-machine-2", 0) > 0 and bom.get("fast-inserter", 0) > 0
    assert "assembling-machine-1" not in bom
    # 下一档建议：快速传送带 / 钢炉
    nxt = {u["next"] for u in plan.upgrades}
    assert "fast-transport-belt" in nxt and "steel-furnace" in nxt


def test_upgrade_suggestions_from_scratch() -> None:
    sug = tech_state().upgrade_suggestions(D)
    by_kind = {s["kind"]: s for s in sug}
    assert by_kind["assembler"]["next"] == "assembling-machine-2"
    # 不同档位共用前置科技（automation）时，各自的建议都要保留
    assert by_kind["inserter"]["next"] == "fast-inserter" and by_kind["inserter"]["tech"] == "fast-inserter"
    assert by_kind["assembler"]["tech"] == "automation-2"
    # 前置在前：automation 必须排在 automation-2 之前
    path = by_kind["assembler"]["path"]
    assert path.index("automation") < path.index("automation-2")


def test_reuse_existing_supply_skips_smelting() -> None:
    st = tech_state({"automation", "logistics"})
    ctx = PlanContext(data=D, tech=st, reuse={"iron-plate": 10.0, "copper-plate": 10.0})
    plan = make_plan(ctx, "automation-science-pack", 0.5)
    kinds = [s.kind for s in plan.steps]
    assert "external_lane" in kinds
    assert not any(s.kind == "smelting" and s.item in ("iron-plate", "copper-plate") for s in plan.steps)


def test_existing_bus_lanes_are_used() -> None:
    bm = BusManager.create(0, 0, ["iron-plate", "copper-plate"], supply={"iron-plate": 15, "copper-plate": 15}, data=D)
    plan = make_plan(PlanContext(data=D, tech=TechState.everything(), bus=bm.state), "electronic-circuit", 2.0)
    assert not any(s.kind == "smelting" for s in plan.steps)
    assert any(s.kind == "circuit" for s in plan.steps)


def test_plan_roundtrip_and_layout_rebuild() -> None:
    plan = make_plan(PlanContext(data=D, tech=TechState.everything()), "logistic-science-pack", 0.3)
    again = Plan.model_validate_json(plan.model_dump_json())
    for a, b in zip(plan.steps, again.steps):
        if a.kind in ("research", "external_lane", "mining"):
            continue
        la, lb = module_layout(a.kind, a.params, D), module_layout(b.kind, b.params, D)
        assert la.count() == lb.count()
        # 清单 = 模板实体 + 接总线时才加的出口限速器 / 定额放行组合器
        want = dict(la.count())
        parts = QUOTA_PARTS if a.params.get("_quota") else (
            METER_PARTS if a.params.get("_meter_rate") or (a.params.get("_to_end") and not a.params.get("_no_meter"))
            else ())
        for r in parts:
            want[r] = want.get(r, 0) + 1
        assert want == a.bom


def test_more_of_a_product_already_on_bus() -> None:
    """总线上已有红瓶车道，再规划红瓶：要新建一条产线，而不是把红瓶当原料。"""
    bm = BusManager.create(0, 0, ["iron-plate", "copper-plate", "automation-science-pack"],
                           supply={"iron-plate": 15, "copper-plate": 15, "automation-science-pack": 0.5}, data=D)
    plan = make_plan(PlanContext(data=D, tech=TechState.everything(), bus=bm.state), "automation-science-pack", 0.5)
    mods = [s for s in plan.steps if s.kind == "module" and s.item == "automation-science-pack"]
    assert len(mods) == 1 and mods[0].rate >= 0.5 - 1e-9


def test_locked_drill_waits_for_research() -> None:
    """采矿机科技没研究：采矿步骤标成等研究，研究步骤里带上采矿机科技。"""
    st = tech_state({"automation", "logistics"})
    st.techs["electric-mining-drill"] = Tech(name="electric-mining-drill", unlocks=["electric-mining-drill"], count=25,
                                             ingredients={"automation-science-pack": 1}, seconds=10)
    st.enabled.discard("electric-mining-drill")
    plan = make_plan(PlanContext(data=D, tech=st, power_ok=False), "automation-science-pack", 0.5)
    assert plan.steps[0].kind == "research" and "electric-mining-drill" in plan.steps[0].params["techs"]
    mining = [s for s in plan.steps if s.kind == "mining"]
    assert mining and all(s.status == "waiting_research" for s in mining)
    assert all(s.status == "pending" for s in plan.steps if s.kind == "smelting")
