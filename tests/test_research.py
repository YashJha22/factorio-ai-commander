"""研究中心链（templates/lab_chain.py）和研究规划：多种科技包各一条带喂第一台，后面靠机械臂递包；
总线上有的包直接拿、缺的建产线；白瓶只能从着陆台的车道拿。"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.geometry.bus_layout import BusManager
from server.planning import BUS_KINDS, PlanContext, PlanError, Planner, module_layout
from server.geometry.templates.base import check_power
from server.geometry.templates.lab_chain import LAB, LabChainSpec, build_lab_chain
from server.geometry.templates.platform import inserter_ends
from tests.test_space_age import D, _tech

SPACE6 = ["automation-science-pack", "logistic-science-pack", "military-science-pack", "chemical-science-pack",
          "utility-science-pack", "space-science-pack"]


@pytest.mark.parametrize("n_packs,labs", [(6, 6), (2, 1), (4, 10)])
def test_lab_chain_template(n_packs: int, labs: int) -> None:
    lay = build_lab_chain(LabChainSpec(labs=labs, packs=SPACE6[:n_packs]), D)
    assert not lay.collisions()
    assert check_power(lay, D).ok
    ports = lay.ports
    assert len(ports) == n_packs and all(p.y == 0 and p.kind == "in" for p in ports)
    assert len({p.x for p in ports}) == n_packs
    at = {t: e for e in lay.entities for t in e.tiles()}
    labs_ = sorted((e for e in lay.entities if e.name == LAB), key=lambda e: e.x)
    assert len(labs_) == labs
    first = set(labs_[0].tiles())
    # 每个输入口的带子一路走到一个机械臂，机械臂放进第一台研究中心
    feeders = [e for e in lay.entities if e.name == "inserter" and inserter_ends(e)[1] in first]
    assert len(feeders) == n_packs
    for e in feeders:
        assert at[inserter_ends(e)[0]].name == "transport-belt"
    # 链：相邻两台之间一个机械臂，从前一台拿、放进后一台
    for a, b in zip(labs_, labs_[1:]):
        link = [e for e in lay.entities if e.name == "fast-inserter" and inserter_ends(e)[0] in set(a.tiles())]
        assert len(link) == 1 and inserter_ends(link[0])[1] in set(b.tiles())


def _bus_with_packs() -> BusManager:
    return BusManager.create(0, 0, ["automation-science-pack", "chemical-science-pack", "space-science-pack"],
                             supply={"automation-science-pack": 0.5, "chemical-science-pack": 0.5,
                                     "space-science-pack": 0.1}, data=D, belt="express-transport-belt")


def test_plan_research_takes_bus_packs_and_builds_rest() -> None:
    """总线上有红、蓝、白：直接拿；绿、军事、黄建产线；研究中心链整份摆上总线校验通过。"""
    bm = _bus_with_packs()
    rates = {p: 6 / 60 for p in SPACE6}
    p = Planner(PlanContext(data=D, tech=_tech(True), bus=bm.state, mine=False, belt="express-transport-belt")
                ).plan_research(rates, 6, "laser-weapons-damage-7", "p1")
    assert p.steps[0].kind == "research" and p.steps[0].params["techs"] == ["laser-weapons-damage-7"]
    made = {s.item for s in p.steps if s.item}
    assert {"logistic-science-pack", "military-science-pack", "utility-science-pack"} <= made
    assert not ({"automation-science-pack", "chemical-science-pack", "space-science-pack"} & made)
    labs = [s for s in p.steps if s.kind == "lab_chain"]
    assert len(labs) == 1 and set(labs[0].inputs) == set(SPACE6)
    from server.execution.runtime import FactoryRuntime as Commander
    for st in p.steps:
        if st.kind in BUS_KINDS and st.kind != "refinery":
            ml = module_layout(st.kind, st.params, D)
            Commander._resolve_lane_refs(ml, p)
            st.module_id = f"p1-{st.id}"
            bm.add_module(ml, st.module_id, st.kind)
    rep = bm.validate()
    assert rep.ok, (rep.collisions[:3], rep.power.unpowered[:3])
    m = next(x for x in bm.state.modules if x.kind == "lab_chain")
    taps = {t.port for t in bm.state.taps if t.module == m.id}
    assert taps == set(SPACE6)


def test_space_pack_never_built_on_ground() -> None:
    """白瓶不够：报错让先建白瓶平台或少放研究中心，不在地面建一条做不出来的产线。"""
    bm = _bus_with_packs()
    with pytest.raises(PlanError, match="太空平台"):
        Planner(PlanContext(data=D, tech=_tech(True), bus=bm.state, mine=False, belt="express-transport-belt")
                ).plan_research({p: 10 / 60 for p in SPACE6}, 10, None, "p1")
    with pytest.raises(PlanError, match="太空平台"):
        Planner(PlanContext(data=D, tech=_tech(True), mine=False)).plan_research({"space-science-pack": 0.1}, 6)


def test_commander_plan_research_checks(tmp_path: Path) -> None:
    from server.core.utils import CommandError
    from server.rules.tech import Tech
    from tests.test_commander import make
    c, _ = make(tmp_path)
    c.data = D
    c.init_main_bus(0, 0, ["iron-ore"])
    c.tech.techs["done-tech"] = Tech(name="done-tech", researched=True, count=10, ingredients={"automation-science-pack": 1},
                                     seconds=10)
    c.tech.techs["many"] = Tech(name="many", count=10, seconds=60,
                                ingredients={p: 1 for p in D.lab_inputs[:7]})
    with pytest.raises(CommandError, match="研究完"):
        c.plan_research("done-tech")
    with pytest.raises(CommandError, match="最多接 6"):
        c.plan_research("many")
    with pytest.raises(CommandError, match="没有科技"):
        c.plan_research("nope")
