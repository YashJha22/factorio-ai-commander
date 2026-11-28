"""太空平台（E2）：平台布局、补给站模板、补给站规划上总线、指令平台连到发射井。"""

from __future__ import annotations

from server.geometry.bus_layout import BusManager
from server.planning import BUS_KINDS, PlanContext, Planner, module_layout
from server.geometry.routers.robonet_geom import covers, linked, roboport_chain
from server.geometry.templates.base import N, check_power, make
from server.geometry.templates.platform import (FOUNDATION, PROVIDER, ROBOPORT, ROBOT, STARTER_PACK, DepotSpec, basic_platform,
                                       build_depot, check_platform, depot_bars, rockets_for)
from tests.test_space_age import D, _tech


def test_basic_platform_layout() -> None:
    """基础平台离线检查全过；清单：新铺 51 格地基（起步包自带的 100 格不算，收集器朝外一排悬空不铺）、
    4 收集器、4 机械臂、3 太阳能板、4 电线杆。"""
    lay = basic_platform(D)
    assert check_platform(lay, D) == []
    assert lay.bill(D) == {FOUNDATION: 51, "asteroid-collector": 4, "inserter": 4, "medium-electric-pole": 4,
                           "solar-panel": 3}
    # 机械臂从收集器拿、放进枢纽（枢纽占 [-4, 4)）
    for e in lay.entities:
        if e.name == "inserter":
            dx = {4: 1, 12: -1}[e.d]
            pick, drop = (e.x + dx, e.y), (e.x - dx, e.y)
            assert -4 <= drop[0] < 4 and -4 <= drop[1] < 4
            assert any(c.name == "asteroid-collector" and pick in set(c.tiles()) for c in lay.entities)
    spec = lay.ghost_spec()
    assert len(spec["tiles"]) == 151 and len(spec["entities"]) == 15   # type: ignore[arg-type]
    bill = {**lay.bill(D), STARTER_PACK: 1}
    assert rockets_for(bill) == 3
    assert depot_bars(bill)[FOUNDATION] == 1 and depot_bars(bill)[STARTER_PACK] == 1


def test_check_platform_catches_errors() -> None:
    lay = basic_platform(D)
    bad = lay.model_copy(update={"entities": lay.entities + [make(D, "solar-panel", -2, -2, N)]})
    assert any("枢纽" in e for e in check_platform(bad, D))
    lay2 = basic_platform(D)
    lay2.entities = [e for e in lay2.entities if not (e.name == "medium-electric-pole" and e.x == 4 and e.y == 4)]
    assert any("没电" in e for e in check_platform(lay2, D))
    lay3 = basic_platform(D)
    lay3.tiles = lay3.tiles + [(7, 0)]          # 收集器朝外那一排铺了地基
    assert any("悬空" in e for e in check_platform(lay3, D))


def test_depot_template() -> None:
    """补给站：每种物品一个口、一个机械臂、一个限格的被动供货箱；机器人口的机械臂读指令平台的机器人总数；供电全覆盖。"""
    spec = DepotSpec(items=["a", "b", "c"], bars={"a": 2}, robots=10)
    lay = build_depot(spec, D)
    assert [p.name for p in lay.ports] == ["a", "b", "c", ROBOT]
    chests = [e for e in lay.entities if e.name == PROVIDER]
    assert len(chests) == 3 and chests[0].bar == 2 and chests[1].bar is None
    rp = next(e for e in lay.entities if e.name == ROBOPORT)
    arm = next(e for e in lay.entities if e.gate is not None)
    gx, gy, sig, n = arm.gate  # type: ignore[misc]
    assert sig == "signal-Y" and n == 10 and (gx, gy) in set(rp.tiles())
    assert arm.to_spec()["g"] == [gx + 0.5, gy + 0.5, "signal-Y", 10]
    assert chests[0].to_spec()["bar"] == 2
    seen: set[tuple[int, int]] = set()
    for e in lay.entities:
        for t in e.tiles():
            assert t not in seen
            seen.add(t)
    assert check_power(lay, D).ok
    assert lay.info["width"] == max(e.x + e.w for e in lay.entities)


def test_plan_depot_on_bus() -> None:
    """补给站规划：平台物料都做出来、走专用车道进补给站；整份计划摆上总线校验通过；补给站不装出口限速器。"""
    lay = basic_platform(D)
    bill = {**lay.bill(D), STARTER_PACK: 1}
    cargo = {k: max(v / 3600, 1e-4) for k, v in bill.items()}
    p = Planner(PlanContext(data=D, tech=_tech(True), mine=False, belt="express-transport-belt")).plan_depot(
        cargo, 10, depot_bars(bill), "p1")
    dep = [s for s in p.steps if s.kind == "depot"]
    assert len(dep) == 1 and set(dep[0].inputs) == set(bill) | {ROBOT}
    made = {s.item for s in p.steps}
    assert set(bill) | {ROBOT} <= made
    bm = BusManager.create(0, 0, [], belt="express-transport-belt", data=D)
    from server.execution.runtime import FactoryRuntime as Commander
    for st in p.steps:
        if st.kind in BUS_KINDS and st.kind != "refinery":
            ml = module_layout(st.kind, st.params, D)
            Commander._resolve_lane_refs(ml, p)
            st.module_id = f"p1-{st.id}"
            bm.add_module(ml, st.module_id, st.kind)
    rep = bm.validate()
    assert rep.ok, (rep.collisions[:3], rep.power.unpowered[:3])
    m = next(x for x in bm.state.modules if x.kind == "depot")
    assert not any(e.role == "meter" for e in m.entities)
    assert sum(e.name == ROBOPORT for e in m.entities) == 1
    # 每个口都接上了车道（汇入口登记在总线状态里）
    taps = [t for t in bm.state.taps if t.module == m.id]
    assert {t.port for t in taps} == set(bill) | {ROBOT}


def test_roboport_chain() -> None:
    """补给站离发射井 170 格：每座指令平台和上一座相接（中心 ≤ 48 格），最后一座盖住发射井，每座都通电。"""
    poles = [make(D, "small-electric-pole", x, 0, N) for x in range(0, 200, 6)]
    start = (180.0, 10.0)
    goal = (10.0, 10.0, 19.0, 19.0)
    chain = roboport_chain(D, set(), poles, start, goal, "small-electric-pole")
    assert chain
    rps = [e for e in chain if e.name == ROBOPORT]
    assert 2 <= len(rps) <= 4
    prev = start
    for r in rps:
        assert linked(prev, r.center())
        prev = r.center()
    assert covers(prev, goal)
    allp = poles + [e for e in chain if e.name in D.poles]
    for r in rps:
        assert any(r.x < p.center()[0] + 2.5 and r.x + 4 > p.center()[0] - 2.5 and
                   r.y < p.center()[1] + 2.5 and r.y + 4 > p.center()[1] - 2.5 for p in allp)
    assert roboport_chain(D, set(), poles, (30.0, 10.0), goal, "small-electric-pole") == []
    wall = {(x, y) for x in range(60, 140) for y in range(-60, 80)}
    assert roboport_chain(D, wall, poles, start, goal, "small-electric-pole") is None
    # 中途已有连到发射井的指令平台（别的补给站的链）：接上就停，不并排另串一条
    far_start = (400.0, 10.0)
    poles2 = [make(D, "small-electric-pole", x, 0, N) for x in range(0, 420, 6)]
    full = roboport_chain(D, set(), poles2, far_start, goal, "small-electric-pole")
    short = roboport_chain(D, set(), poles2, far_start, goal, "small-electric-pole", joins=[(250.0, 12.0)])
    assert full and short
    n_full = sum(e.name == ROBOPORT for e in full)
    n_short = sum(e.name == ROBOPORT for e in short)
    assert n_short < n_full
    last = [e for e in short if e.name == ROBOPORT][-1]
    assert linked(last.center(), (250.0, 12.0)) and not covers(last.center(), goal)
    # 附近没有电线杆、补一根也接不上现有电网：连不过去
    lone = [make(D, "small-electric-pole", 100, 40, N)]
    assert roboport_chain(D, set(), lone, (100.0, 10.0), (40.0, 10.0, 49.0, 19.0), "small-electric-pole") is None


def test_science_platform_layout() -> None:
    """白瓶平台离线检查全过：机械臂两头都有东西、带尾的机械臂往太空扔（放料格没有地基）、
    粉碎机/组装机配方、返还碎块的机械臂按碎块过滤、只有白瓶进枢纽；清单和耗电。"""
    from server.geometry.templates.platform import (HUB_HALF, INSERTERS, SCIENCE_RATE, inserter_ends, platform_power,
                                           science_platform)
    lay = science_platform(D)
    assert check_platform(lay, D) == []
    bill = lay.bill(D)
    assert {k: v for k, v in bill.items() if k != FOUNDATION} == {
        "asteroid-collector": 4, "crusher": 3, "electric-furnace": 1, "assembling-machine-3": 1, "inserter": 16,
        "transport-belt": 15, "medium-electric-pole": 10, "solar-panel": 8}
    assert bill[FOUNDATION] == 179                    # 含补上的 11 格空洞（粉碎机之间、电炉和组装机之间）
    assert lay.exports == {"space-science-pack": SCIENCE_RATE}
    tiles = set(lay.tiles)
    dumps = [e for e in lay.entities if e.role == "dump"]
    assert len(dumps) == 1 and inserter_ends(dumps[0])[1] not in tiles
    recipes = sorted(e.recipe for e in lay.entities if e.recipe)
    assert recipes == ["carbonic-asteroid-crushing", "metallic-asteroid-crushing", "oxide-asteroid-crushing",
                       "space-science-pack"]
    # 往枢纽里放东西的只有组装机出口那一个
    hub = {(x, y) for x in range(-HUB_HALF, HUB_HALF) for y in range(-HUB_HALF, HUB_HALF)}
    into_hub = [e for e in lay.entities if e.name in INSERTERS and inserter_ends(e)[1] in hub]
    assert len(into_hub) == 1
    at = {t: e for e in lay.entities for t in e.tiles()}
    assert at[inserter_ends(into_hub[0])[0]].recipe == "space-science-pack"
    # 返还碎块的机械臂：从粉碎机拿、只拿自己那种碎块、放回带上
    back = [e for e in lay.entities if e.filter]
    assert len(back) == 3
    for e in back:
        pick, drop = inserter_ends(e)
        assert at[pick].name == "crusher" and at[pick].recipe.startswith(e.filter.split("-")[0])   # type: ignore[union-attr]
        assert at[drop].name == "transport-belt"
    use, gen = platform_power(lay)
    assert gen == 8 * 180 and 2500 < use < 2900
    spec = lay.ghost_spec()
    ents = spec["entities"]
    assert any(x.get("r") == "space-science-pack" for x in ents)   # type: ignore[union-attr]
    assert sum(1 for x in ents if x.get("f")) == 3                  # type: ignore[union-attr]
    assert rockets_for({**bill, STARTER_PACK: 1}) == 7


def test_check_platform_inserter_ends() -> None:
    from server.geometry.templates.platform import science_platform
    lay = science_platform(D)
    lay.entities = [e for e in lay.entities if not (e.name == "electric-furnace")]
    errs = check_platform(lay, D)
    assert any("放料那格" in e for e in errs) and any("取料那格" in e for e in errs)
    lay2 = science_platform(D)
    lay2.tiles = lay2.tiles + [(8, -14)]
    assert any("往太空扔" in e for e in check_platform(lay2, D))
    # 粉碎机之间那一列不补地基：围出空洞（E3 实机：会围出洞的地基虚影游戏永远不建）
    lay3 = science_platform(D)
    lay3.tiles = [t for t in lay3.tiles if t != (-3, -11)]
    assert any("空洞" in e for e in check_platform(lay3, D))


def test_landing_template() -> None:
    """着陆台模块：8x8 着陆台、只拿白瓶的机械臂、向北的带子、输出口在顶上、机械臂有电。"""
    from server.geometry.templates.base import check_power
    from server.geometry.templates.landing import PAD, LandingSpec, build_landing
    lay = build_landing(LandingSpec(item="space-science-pack", rate=0.1), D)
    pad = next(e for e in lay.entities if e.name == PAD)
    assert (pad.w, pad.h) == (8, 8)
    ins = next(e for e in lay.entities if e.name == "inserter")
    assert ins.filter == "space-science-pack" and (ins.x + 1, ins.y) in set(pad.tiles())
    assert [(p.kind, p.x, p.y) for p in lay.ports] == [("out", 0, 0)]
    assert check_power(lay, D).ok


def test_plan_depot_with_landing_on_bus() -> None:
    """白瓶平台的补给站计划：多一个着陆台步骤，白瓶上总线成一条车道；整份计划摆上总线校验通过。"""
    from server.geometry.templates.platform import science_platform
    lay = science_platform(D)
    bill = {**lay.bill(D), STARTER_PACK: 1}
    cargo = {k: max(v / 3600, 1e-4) for k, v in bill.items()}
    p = Planner(PlanContext(data=D, tech=_tech(True), mine=False, belt="express-transport-belt")).plan_depot(
        cargo, 10, depot_bars(bill), "p1", landing=dict(lay.exports))
    land = [s for s in p.steps if s.kind == "landing"]
    assert len(land) == 1 and land[0].item == "space-science-pack"
    bm = BusManager.create(0, 0, [], belt="express-transport-belt", data=D)
    from server.execution.runtime import FactoryRuntime as Commander
    for st in p.steps:
        if st.kind in BUS_KINDS and st.kind != "refinery":
            ml = module_layout(st.kind, st.params, D)
            Commander._resolve_lane_refs(ml, p)
            st.module_id = f"p1-{st.id}"
            bm.add_module(ml, st.module_id, st.kind)
    rep = bm.validate()
    assert rep.ok, (rep.collisions[:3], rep.power.unpowered[:3])
    m = next(x for x in bm.state.modules if x.kind == "landing")
    fr = [f for f in bm.state.feeds if f.module == m.id]
    assert len(fr) == 1 and bm.state.lanes[fr[0].lane].item == "space-science-pack"


def test_net_component_joins_depots(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """第二个补给站的指令平台挨着第一个补给站（或它的链）时，算同一张网。"""
    from server.geometry.bus_layout import ModuleRec
    from tests.test_commander import make as make_cmd
    c, _ = make_cmd(tmp_path)
    c.init_main_bus(0, 0, ["iron-ore"])
    st = c.bm.state                                     # type: ignore[union-attr]
    old = [make(D, ROBOPORT, x, 10, N) for x in (100, 140, 180)]
    new = make(D, ROBOPORT, 220, 12, N)
    far = make(D, ROBOPORT, 400, 12, N)
    st.modules.append(ModuleRec(id="d1", name="depot", kind="depot", x=100, y=10, width=4, height=4, entities=old, ports=[]))
    st.modules.append(ModuleRec(id="d2", name="depot", kind="depot", x=220, y=12, width=4, height=4, entities=[new],
                                ports=[]))
    st.modules.append(ModuleRec(id="d3", name="depot", kind="depot", x=400, y=12, width=4, height=4, entities=[far],
                                ports=[]))
    got = c._net_component([new])
    assert {(e.x, e.y) for e in got} == {(220, 12), (180, 10), (140, 10), (100, 10)}


def test_robonet_chain_not_in_bus_power_check() -> None:
    """补给站连发射井的指令平台链挂在补给站模块里，由总线外的电线杆供电：总线校验不能因此报“未供电”
    （E3 实机：E2 的链让之后每加一个模块都校验不过）。"""
    lay = basic_platform(D)
    bill = {**lay.bill(D), STARTER_PACK: 1}
    cargo = {k: max(v / 3600, 1e-4) for k, v in bill.items()}
    p = Planner(PlanContext(data=D, tech=_tech(True), mine=False, belt="express-transport-belt")).plan_depot(
        cargo, 10, depot_bars(bill), "p1")
    bm = BusManager.create(0, 0, [], belt="express-transport-belt", data=D)
    from server.execution.runtime import FactoryRuntime as Commander
    for st in p.steps:
        if st.kind in BUS_KINDS and st.kind != "refinery":
            ml = module_layout(st.kind, st.params, D)
            Commander._resolve_lane_refs(ml, p)
            st.module_id = f"p1-{st.id}"
            bm.add_module(ml, st.module_id, st.kind)
    dep = next(m for m in bm.state.modules if m.kind == "depot")
    dep.entities.append(make(D, ROBOPORT, dep.x + 10, dep.y + 60, N, role="robonet"))
    dep.entities.append(make(D, "small-electric-pole", dep.x + 14, dep.y + 60, N, role="robonet"))
    assert bm.validate().ok


def _sa_platform_fluid_networks(lay, sa_d, *, primary_only: bool = False):  # type: ignore[no-untyped-def]
    """按 Factorio 2.1.24 实机原型坐标（sa_audit_report.json）展开太空平台全部流体盒、连接类别与连通分量。"""
    import math
    from collections import defaultdict
    from server.geometry.templates.base import DIRV, E, OPPOSITE, S, W, add
    from server.geometry.templates.fluids import (BOILER_STEAM, BOILER_WATER, ENGINE_STEAM, PIPE, PTG, PTG_REACH,
                                         _float_points)

    # 2.1.24 原型 pipe_connections（index 0=N, 1=E, 2=S, 3=W；方向按 +e.d mod 16 旋转）
    CHEM_FBS = [
        (1, "input",  N, [(-1, -1), (1, -1), (1, 1), (-1, 1)]),
        (2, "input",  N, [(1, -1), (1, 1), (-1, 1), (-1, -1)]),
        (3, "output", S, [(-1, 1), (-1, -1), (1, -1), (1, 1)]),
        (4, "output", S, [(1, 1), (-1, 1), (-1, -1), (1, -1)]),
    ]
    CRYO_FBS = [
        (1, "input",  S, [(-2, 2), (-2, -2), (2, -2), (2, 2)]),
        (2, "input",  S, [(0, 2), (-2, 0), (0, -2), (2, 0)]),
        (3, "input",  S, [(2, 2), (-2, 2), (-2, -2), (2, -2)]),
        (4, "output", N, [(-2, -2), (2, -2), (2, 2), (-2, 2)]),
        (5, "output", N, [(0, -2), (2, 0), (0, 2), (-2, 0)]),
        (6, "output", N, [(2, -2), (2, 2), (-2, 2), (-2, -2)]),
    ]
    THRUSTER_FBS = [
        ("thruster-fuel", [
            (W, [(-1.5, -2.0), (2.0, -1.5), (1.5, 2.0), (-2.0, 1.5)], {"default"}),
            (E, [(1.5, 0.0), (0.0, 1.5), (-1.5, 0.0), (0.0, -1.5)], {"default"}),
        ]),
        ("thruster-oxidizer", [
            (E, [(1.5, -2.0), (2.0, 1.5), (-1.5, 2.0), (-2.0, -1.5)], {"default"}),
            (W, [(-1.5, 0.0), (0.0, -1.5), (1.5, 0.0), (0.0, 1.5)], {"default"}),
        ]),
    ]
    FUSION_REACTOR_FBS = [
        ("fluoroketone-cold", [
            (W, [(-2.5, -1.5), (1.5, -2.5), (2.5, 1.5), (-1.5, 2.5)], {"default"}),
            (W, [(-2.5, 1.5), (-1.5, -2.5), (2.5, -1.5), (1.5, 2.5)], {"default"}),
            (E, [(2.5, -1.5), (1.5, 2.5), (-2.5, 1.5), (-1.5, -2.5)], {"default"}),
            (E, [(2.5, 1.5), (-1.5, 2.5), (-2.5, -1.5), (1.5, -2.5)], {"default"}),
        ]),
        ("fusion-plasma", [
            (S, [(-1.5, 2.5), (-2.5, -1.5), (1.5, -2.5), (2.5, 1.5)], {"fusion-reactor"}),
            (S, [(1.5, 2.5), (-2.5, 1.5), (-1.5, -2.5), (2.5, -1.5)], {"fusion-reactor"}),
            (N, [(-1.5, -2.5), (2.5, -1.5), (1.5, 2.5), (-2.5, 1.5)], {"fusion-reactor"}),
            (N, [(1.5, -2.5), (2.5, 1.5), (-1.5, 2.5), (-2.5, -1.5)], {"fusion-reactor"}),
        ]),
    ]
    FUSION_GEN_FBS = [
        ("fusion-plasma", [
            (S, [(-1.0, 2.0), (-2.0, -1.0), (1.0, -2.0), (2.0, 1.0)], {"fusion-generator", "fusion-reactor"}),
            (S, [(1.0, 2.0), (-2.0, 1.0), (-1.0, -2.0), (2.0, -1.0)], {"fusion-generator", "fusion-reactor"}),
            (N, [(0.0, -2.0), (2.0, 0.0), (0.0, 2.0), (-2.0, 0.0)], {"fusion-generator"}),
            (W, [(-1.0, 0.0), (0.0, -1.0), (1.0, 0.0), (0.0, 1.0)], {"fusion-generator"}),
            (E, [(1.0, 0.0), (0.0, 1.0), (-1.0, 0.0), (0.0, -1.0)], {"fusion-generator"}),
            (W, [(-1.0, -1.0), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0)], {"fusion-generator"}),
            (E, [(1.0, -1.0), (1.0, 1.0), (-1.0, 1.0), (-1.0, -1.0)], {"fusion-generator"}),
        ]),
        ("fluoroketone-hot", [
            (N, [(-1.0, -2.0), (2.0, -1.0), (1.0, 2.0), (-2.0, 1.0)], {"default"}),
            (N, [(1.0, -2.0), (2.0, 1.0), (-1.0, 2.0), (-2.0, -1.0)], {"default"}),
        ]),
    ]
    idx_map = {N: 0, E: 1, S: 2, W: 3}
    boxes: list[dict[str, object]] = []

    def _dir_of(own: tuple[int, int], ext: tuple[int, int]) -> int:
        return next(d for d in (N, E, S, W) if add(own, d) == ext)

    for e in lay.entities:
        if e.name == PIPE:
            f = e.role[6:] if e.role.startswith("fluid:") else None
            boxes.append({
                "id": f"pipe@{e.tile}", "ent": e, "fluid": f, "kind": "pipe",
                "conns": [(e.tile, add(e.tile, d), d, {"default"}) for d in (N, E, S, W)],
            })
        elif e.name == PTG:
            f = e.role[6:] if e.role.startswith("fluid:") else None
            boxes.append({
                "id": f"ptg@{e.tile}", "ent": e, "fluid": f, "kind": "ptg",
                "conns": [(e.tile, add(e.tile, e.d), e.d, {"default"})],
            })
        elif e.name == "heat-exchanger":
            boxes.append({
                "id": f"hx:water@{e.tile}", "ent": e, "fluid": "water", "kind": "hx_in",
                "conns": [(own, ext, _dir_of(own, ext), {"default"}) for own, ext in _float_points(e, BOILER_WATER)],
            })
            boxes.append({
                "id": f"hx:steam@{e.tile}", "ent": e, "fluid": "steam", "kind": "hx_out",
                "conns": [(own, ext, _dir_of(own, ext), {"default"}) for own, ext in _float_points(e, BOILER_STEAM)],
            })
        elif e.name == "steam-turbine":
            boxes.append({
                "id": f"turbine:steam@{e.tile}", "ent": e, "fluid": "steam", "kind": "turbine",
                "conns": [(own, ext, _dir_of(own, ext), {"default"}) for own, ext in _float_points(e, ENGINE_STEAM)],
            })
        elif e.name in ("chemical-plant", "cryogenic-plant") and e.recipe:
            rec = sa_d.recipes[e.recipe]
            in_f = [a.name for a in rec.ingredients if a.type == "fluid"]
            out_f = [a.name for a in rec.products if a.type == "fluid"]
            cx, cy = e.x + e.w / 2, e.y + e.h / 2
            idx = idx_map[e.d]
            spec = CHEM_FBS if e.name == "chemical-plant" else CRYO_FBS
            in_ids = (1,) if primary_only else ((1, 2) if e.name == "chemical-plant" else (1, 2, 3))
            out_ids = ((3,) if e.name == "chemical-plant" else (4,)) if primary_only else (
                (3, 4) if e.name == "chemical-plant" else (4, 5, 6)
            )
            tag = "chem" if e.name == "chemical-plant" else "cryo"
            for kind, flist, fb_ids in (("input", in_f, in_ids), ("output", out_f, out_ids)):
                if len(flist) == 1:
                    conns = []
                    for fbid, _, base_d, positions in spec:
                        if fbid in fb_ids:
                            px, py = positions[idx]
                            own = (math.floor(cx + px), math.floor(cy + py))
                            d = (base_d + e.d) % 16
                            conns.append((own, add(own, d), d, {"default"}))
                    boxes.append({
                        "id": f"{tag}:{e.recipe}:{kind}@{e.tile}", "ent": e,
                        "fluid": flist[0], "kind": kind, "conns": conns,
                    })
        elif e.name in ("thruster", "fusion-reactor", "fusion-generator"):
            cx, cy = e.x + e.w / 2, e.y + e.h / 2
            idx = idx_map[e.d]
            spec = {"thruster": THRUSTER_FBS, "fusion-reactor": FUSION_REACTOR_FBS,
                    "fusion-generator": FUSION_GEN_FBS}[e.name]
            for flt, pcs in spec:
                conns = []
                for base_d, positions, cats in pcs:
                    px, py = positions[idx]
                    own = (math.floor(cx + px), math.floor(cy + py))
                    d = (base_d + e.d) % 16
                    conns.append((own, add(own, d), d, cats))
                boxes.append({
                    "id": f"{e.name}:{flt}@{e.tile}", "ent": e,
                    "fluid": flt, "kind": e.name, "conns": conns,
                })

    adj: dict[int, set[int]] = defaultdict(set)
    by_pair: dict[tuple[tuple[int, int], tuple[int, int]], list[tuple[int, int, set[str]]]] = defaultdict(list)
    for bi, b in enumerate(boxes):
        for own, ext, d, cats in b["conns"]:  # type: ignore[union-attr]
            by_pair[(own, ext)].append((bi, d, cats))
    for (own, ext), lst in list(by_pair.items()):
        for bi, d, cats in lst:
            for bj, dj, catsj in by_pair.get((ext, own), []):
                if bi != bj and d == OPPOSITE[dj] and (cats & catsj):
                    adj[bi].add(bj)
                    adj[bj].add(bi)

    ptgs = [(bi, b["ent"]) for bi, b in enumerate(boxes) if b["kind"] == "ptg"]
    for bi, ea in ptgs:
        udir = OPPOSITE[ea.d]  # type: ignore[union-attr]
        dx, dy = DIRV[udir]
        best = None
        for bj, eb in ptgs:
            if bi == bj:
                continue
            ddx, ddy = eb.x - ea.x, eb.y - ea.y  # type: ignore[union-attr]
            if dx != 0 and ddy == 0 and ddx * dx > 0 and abs(ddx) <= PTG_REACH:
                dist = abs(ddx)
            elif dy != 0 and ddx == 0 and ddy * dy > 0 and abs(ddy) <= PTG_REACH:
                dist = abs(ddy)
            else:
                continue
            if best is None or dist < best[0]:
                best = (dist, bj, eb)
        if best and best[2].d == udir:  # type: ignore[union-attr]
            adj[bi].add(best[1])
            adj[best[1]].add(bi)

    nets = []
    seen: set[int] = set()
    for bi in range(len(boxes)):
        if bi in seen:
            continue
        comp, q = [], [bi]
        seen.add(bi)
        while q:
            u = q.pop()
            comp.append(u)
            for v in adj[u]:
                if v not in seen:
                    seen.add(v)
                    q.append(v)
        fluids = {boxes[u]["fluid"] for u in comp if boxes[u]["fluid"]}
        machines = {boxes[u]["id"] for u in comp if boxes[u]["kind"] not in ("pipe", "ptg")}
        nets.append((fluids, machines))
    return nets


def test_inner_freighter_propellant_piping_no_mixing() -> None:
    """内行星货运舰（Track H）：具备 ice-melting + 三张完全隔离的推进剂管网（water / thruster-fuel / thruster-oxidizer）
    联通全部 2 座推进器，零串液、零尾焰遮挡、且三条固体供料机械臂正确连接粉碎机与化工厂。"""
    from server.rules.gamedata import GameData
    from server.geometry.templates.platform import inner_freighter_platform, inserter_ends

    sa_d = GameData.load_space_age()
    lay = inner_freighter_platform(sa_d)
    assert check_platform(lay, sa_d) == []

    # 1) 三联化工厂 + 双推进器齐全
    chems = {e.recipe: e for e in lay.entities if e.name == "chemical-plant"}
    assert {"ice-melting", "thruster-fuel", "thruster-oxidizer"} <= set(chems)
    thrusters = [e for e in lay.entities if e.name == "thruster"]
    assert len(thrusters) == 2

    # 2) 固体料链路：oxide→ice→ice-melting, carbonic→carbon→thruster-fuel, metallic→iron-ore→thruster-oxidizer
    at = {t: e for e in lay.entities for t in e.tiles()}
    for item_filter, src_recipe, dst_recipe in (
        ("ice", "oxide-asteroid-crushing", "ice-melting"),
        ("carbon", "carbonic-asteroid-crushing", "thruster-fuel"),
        ("iron-ore", "metallic-asteroid-crushing", "thruster-oxidizer"),
    ):
        feeds = [
            e for e in lay.entities
            if e.name == "inserter" and e.filter == item_filter
            and at.get(inserter_ends(e)[0]) is not None
            and at[inserter_ends(e)[0]].recipe == src_recipe
            and at.get(inserter_ends(e)[1]) is not None
            and at[inserter_ends(e)[1]].recipe == dst_recipe
        ]
        assert len(feeds) == 1, f"缺少 {src_recipe} --({item_filter})--> {dst_recipe} 供料机械臂"

    # 3) 无论化工厂按主口（fb1/fb3）还是全口（fb1..4）建模，三张管网均严格分离且零串液
    for primary_only in (False, True):
        nets = _sa_platform_fluid_networks(lay, sa_d, primary_only=primary_only)
        assert len(nets) == 3, f"应恰好 3 张独立流体网，实际 {nets}"
        by_fluid: dict[str, set[str]] = {}
        for fluids, machines in nets:
            assert len(fluids) == 1, f"发生串液：{fluids} ({machines})"
            fl = next(iter(fluids))
            by_fluid[str(fl)] = machines  # type: ignore[assignment]

        assert set(by_fluid) == {"water", "thruster-fuel", "thruster-oxidizer"}
        assert by_fluid["water"] == {
            f"chem:ice-melting:output@{chems['ice-melting'].tile}",
            f"chem:thruster-fuel:input@{chems['thruster-fuel'].tile}",
            f"chem:thruster-oxidizer:input@{chems['thruster-oxidizer'].tile}",
        }
        assert by_fluid["thruster-fuel"] == {
            f"chem:thruster-fuel:output@{chems['thruster-fuel'].tile}",
            *(f"thruster:thruster-fuel@{t.tile}" for t in thrusters),
        }
        assert by_fluid["thruster-oxidizer"] == {
            f"chem:thruster-oxidizer:output@{chems['thruster-oxidizer'].tile}",
            *(f"thruster:thruster-oxidizer@{t.tile}" for t in thrusters),
        }

    # 4) 推进器南侧尾焰区 100% 净空
    tiles = set(lay.tiles)
    for t in thrusters:
        for tx in range(t.x, t.x + t.w):
            for ty in range(t.y + t.h, t.y + t.h + 10):
                assert (tx, ty) not in tiles, f"尾焰区 ({tx},{ty}) 被地基遮挡"


def test_aquilo_cruiser_nuclear_and_propellant_piping_no_mixing() -> None:
    """阿奎罗外行星巡洋舰（Track H2）：完整融冰供水 + 核电热管/蒸汽直连 + 双推进剂独立管网，零串液、零尾焰遮挡。"""
    from server.rules.gamedata import GameData
    from server.geometry.templates.base import E, S, W, add
    from server.geometry.templates.platform import aquilo_cruiser_platform, inserter_ends

    sa_d = GameData.load_space_age()
    lay = aquilo_cruiser_platform(sa_d)
    assert check_platform(lay, sa_d) == []

    chems = {e.recipe: e for e in lay.entities if e.name == "chemical-plant"}
    assert {"ice-melting", "thruster-fuel", "thruster-oxidizer"} <= set(chems)
    hxs = [e for e in lay.entities if e.name == "heat-exchanger"]
    turbs = [e for e in lay.entities if e.name == "steam-turbine"]
    thrusters = [e for e in lay.entities if e.name == "thruster"]
    reactor = next(e for e in lay.entities if e.name == "nuclear-reactor")
    heat_pipes = {e.tile for e in lay.entities if e.name == "heat-pipe"}
    assert len(hxs) == 2 and len(turbs) == 2 and len(thrusters) == 2

    # 1) 核反应堆（5×5 每边 3 热口）经热管连通两座热交换器的背面中心热口
    rcx, rcy = reactor.x + 2, reactor.y + 2
    reactor_heat_ext = {
        (rcx - 3, rcy - 2), (rcx - 3, rcy), (rcx - 3, rcy + 2),
        (rcx + 3, rcy - 2), (rcx + 3, rcy), (rcx + 3, rcy + 2),
        (rcx - 2, rcy - 3), (rcx, rcy - 3), (rcx + 2, rcy - 3),
        (rcx - 2, rcy + 3), (rcx, rcy + 3), (rcx + 2, rcy + 3),
    }
    for hx in hxs:
        # 2.1.24 热交换器背面中心热口：朝 W → 东中 (x+1,y+1)→(x+2,y+1)；朝 E → 西中 (x,y+1)→(x-1,y+1)
        back_ext = {
            N: (hx.x + 1, hx.y + 2),
            S: (hx.x + 1, hx.y - 1),
            W: (hx.x + 2, hx.y + 1),
            E: (hx.x - 1, hx.y + 1),
        }[hx.d]
        assert back_ext in heat_pipes, f"heat-exchanger {hx.tile} d={hx.d} 背面热口 {back_ext} 未接热管"
        assert back_ext in reactor_heat_ext, f"热管 {back_ext} 未触及核反应堆有效热口"

    # 2) 固体供料机械臂：三条粉碎→化工厂 + 枢纽铀燃料棒→反应堆
    at = {t: e for e in lay.entities for t in e.tiles()}
    for item_filter, src_recipe, dst_recipe in (
        ("ice", "oxide-asteroid-crushing", "ice-melting"),
        ("carbon", "carbonic-asteroid-crushing", "thruster-fuel"),
        ("iron-ore", "metallic-asteroid-crushing", "thruster-oxidizer"),
    ):
        assert any(
            e.name == "inserter" and e.filter == item_filter
            and at.get(inserter_ends(e)[0]) is not None and at[inserter_ends(e)[0]].recipe == src_recipe
            and at.get(inserter_ends(e)[1]) is not None and at[inserter_ends(e)[1]].recipe == dst_recipe
            for e in lay.entities
        ), f"缺少 {src_recipe} --({item_filter})--> {dst_recipe}"

    # 3) 全部 5 张流体网（1 水 + 2 蒸汽 + 1 燃料 + 1 氧化剂）零串液且全部机器连通
    for primary_only in (False, True):
        nets = _sa_platform_fluid_networks(lay, sa_d, primary_only=primary_only)
        assert len(nets) == 5, f"应恰好 5 张独立流体网，实际 {nets}"
        for fluids, machines in nets:
            assert len(fluids) == 1, f"发生串液：{fluids} ({machines})"

        water_net = next(m for f, m in nets if f == {"water"})
        assert water_net == {
            f"chem:ice-melting:output@{chems['ice-melting'].tile}",
            f"chem:thruster-fuel:input@{chems['thruster-fuel'].tile}",
            f"chem:thruster-oxidizer:input@{chems['thruster-oxidizer'].tile}",
            *(f"hx:water@{hx.tile}" for hx in hxs),
        }
        steam_nets = [m for f, m in nets if f == {"steam"}]
        assert len(steam_nets) == 2
        assert set().union(*steam_nets) == {
            *(f"hx:steam@{hx.tile}" for hx in hxs),
            *(f"turbine:steam@{tb.tile}" for tb in turbs),
        }
        assert all(len(m) == 2 for m in steam_nets)
        fuel_net = next(m for f, m in nets if f == {"thruster-fuel"})
        assert fuel_net == {
            f"chem:thruster-fuel:output@{chems['thruster-fuel'].tile}",
            *(f"thruster:thruster-fuel@{t.tile}" for t in thrusters),
        }
        ox_net = next(m for f, m in nets if f == {"thruster-oxidizer"})
        assert ox_net == {
            f"chem:thruster-oxidizer:output@{chems['thruster-oxidizer'].tile}",
            *(f"thruster:thruster-oxidizer@{t.tile}" for t in thrusters),
        }

    # 4) 推进器尾焰 100% 净空
    tiles = set(lay.tiles)
    for t in thrusters:
        for tx in range(t.x, t.x + t.w):
            for ty in range(t.y + t.h, t.y + t.h + 10):
                assert (tx, ty) not in tiles, f"尾焰区 ({tx},{ty}) 被遮挡"


def test_shattered_dreadnought_fusion_plasma_port_alignment() -> None:
    """深空无畏舰（Track H + H2）：fusion-reactor 等离子口面对面直连双 fusion-generator，
    且氟酮冷却闭环（hot → cryogenic-plant → cold → reactor）与三推进器推进剂管网零串液、零尾焰遮挡、零电磁炮射界违例。"""
    import math
    from server.rules.gamedata import GameData
    from server.geometry.templates.base import E, OPPOSITE, S, W, add
    from server.geometry.templates.platform import shattered_dreadnought_platform

    sa_d = GameData.load_space_age()
    lay = shattered_dreadnought_platform(sa_d)
    assert check_platform(lay, sa_d) == []

    fr = next(e for e in lay.entities if e.name == "fusion-reactor")
    fgs = [e for e in lay.entities if e.name == "fusion-generator"]
    cryo = next(e for e in lay.entities if e.name == "cryogenic-plant")
    chems = {e.recipe: e for e in lay.entities if e.name == "chemical-plant"}
    thrusters = [e for e in lay.entities if e.name == "thruster"]
    assert len(fgs) == 2 and cryo.recipe == "fluoroketone-cooling" and len(thrusters) == 3
    assert {"ice-melting", "thruster-fuel", "thruster-oxidizer"} <= set(chems)

    # 1) 零重叠校验（fusion-reactor 与全部 fusion-generator）
    seen_tiles: set[tuple[int, int]] = set(fr.tiles())
    for fg in fgs:
        ft = set(fg.tiles())
        assert not (seen_tiles & ft), f"聚变堆与发电机重叠：{seen_tiles & ft}"
        seen_tiles |= ft

    # 2) 2.1.24 实机 fusion-plasma 口面对面直连
    idx_map = {N: 0, E: 1, S: 2, W: 3}
    REACTOR_PLASMA = [
        (S, [(-1.5, 2.5), (-2.5, -1.5), (1.5, -2.5), (2.5, 1.5)]),
        (S, [(1.5, 2.5), (-2.5, 1.5), (-1.5, -2.5), (2.5, -1.5)]),
        (N, [(-1.5, -2.5), (2.5, -1.5), (1.5, 2.5), (-2.5, 1.5)]),
        (N, [(1.5, -2.5), (2.5, 1.5), (-1.5, 2.5), (-2.5, -1.5)]),
    ]
    GEN_PLASMA_IN = [
        (S, [(-1.0, 2.0), (-2.0, -1.0), (1.0, -2.0), (2.0, 1.0)]),
        (S, [(1.0, 2.0), (-2.0, 1.0), (-1.0, -2.0), (2.0, -1.0)]),
    ]

    def _ports(ent, spec):  # type: ignore[no-untyped-def]
        cx, cy = ent.x + ent.w / 2, ent.y + ent.h / 2
        idx = idx_map[ent.d]
        out = []
        for base_d, positions in spec:
            px, py = positions[idx]
            own = (math.floor(cx + px), math.floor(cy + py))
            d = (base_d + ent.d) % 16
            out.append((own, add(own, d), d))
        return out

    r_ports = _ports(fr, REACTOR_PLASMA)
    for fg in fgs:
        g_ports = _ports(fg, GEN_PLASMA_IN)
        kisses = [
            (go, ge, gd) for go, ge, gd in g_ports
            if any(ro == ge and re == go and rd == OPPOSITE[gd] for ro, re, rd in r_ports)
        ]
        assert kisses, f"fusion-generator {fg.tile} d={fg.d} 未与 fusion-reactor 等离子口面对面直连 (g={g_ports}, r={r_ports})"

    # 3) 全部 6 张流体网（fusion-plasma + fluoroketone-hot + fluoroketone-cold + water + fuel + oxidizer）零串液
    for primary_only in (False, True):
        nets = _sa_platform_fluid_networks(lay, sa_d, primary_only=primary_only)
        assert len(nets) == 6, f"应恰好 6 张独立流体网，实际 {nets}"
        by_fluid: dict[str, set[str]] = {}
        for fluids, machines in nets:
            assert len(fluids) == 1, f"发生串液：{fluids} ({machines})"
            by_fluid[str(next(iter(fluids)))] = machines  # type: ignore[assignment]

        assert set(by_fluid) == {
            "fusion-plasma", "fluoroketone-hot", "fluoroketone-cold",
            "water", "thruster-fuel", "thruster-oxidizer",
        }
        assert by_fluid["fusion-plasma"] == {
            f"fusion-reactor:fusion-plasma@{fr.tile}",
            *(f"fusion-generator:fusion-plasma@{fg.tile}" for fg in fgs),
        }
        assert by_fluid["fluoroketone-hot"] == {
            f"cryo:fluoroketone-cooling:input@{cryo.tile}",
            *(f"fusion-generator:fluoroketone-hot@{fg.tile}" for fg in fgs),
        }
        assert by_fluid["fluoroketone-cold"] == {
            f"cryo:fluoroketone-cooling:output@{cryo.tile}",
            f"fusion-reactor:fluoroketone-cold@{fr.tile}",
        }
        assert by_fluid["water"] == {
            f"chem:ice-melting:output@{chems['ice-melting'].tile}",
            f"chem:thruster-fuel:input@{chems['thruster-fuel'].tile}",
            f"chem:thruster-oxidizer:input@{chems['thruster-oxidizer'].tile}",
        }
        assert by_fluid["thruster-fuel"] == {
            f"chem:thruster-fuel:output@{chems['thruster-fuel'].tile}",
            *(f"thruster:thruster-fuel@{t.tile}" for t in thrusters),
        }
        assert by_fluid["thruster-oxidizer"] == {
            f"chem:thruster-oxidizer:output@{chems['thruster-oxidizer'].tile}",
            *(f"thruster:thruster-oxidizer@{t.tile}" for t in thrusters),
        }

    # 4) 三座推进器南侧尾焰 100% 净空
    tiles = set(lay.tiles)
    for t in thrusters:
        for tx in range(t.x, t.x + t.w):
            for ty in range(t.y + t.h, t.y + t.h + 10):
                assert (tx, ty) not in tiles, f"尾焰区 ({tx},{ty}) 被遮挡"
