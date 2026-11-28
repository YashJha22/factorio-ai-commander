"""采矿送料：矿场模板、朝向变换、选址避开别的矿、混合口 T 形侧插、从零开局按计划建出电站煤矿和冶炼矿场。"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from server.rules.gamedata import bundled
from server.logistics.mining import GATE_MIN, GATE_REACH, LOW_LIFE_H, MINE_LIFE_H, SupplyError
from server.geometry.templates.base import BELTS, E, N, S, W, add, inserter_tiles
from server.geometry.templates.base import make as mk
from server.geometry.templates.mining import (ORIENTATIONS, MineSpec, build_mine, drill_rate, drills_for, left_of, mining_area,
                                     orient, right_of)
from tests.test_commander import FakeGame, make

D = bundled()


def test_mine_template_shape_and_power() -> None:
    lay = build_mine(MineSpec(resource="iron-ore", drills=5), D)
    drills = [e for e in lay.entities if e.role == "drill"]
    poles = [e for e in lay.entities if e.name == "small-electric-pole"]
    belts = [e for e in lay.entities if e.name in BELTS]
    assert len(drills) == 5 and not lay.collisions()
    assert all(e.d == S for e in drills)
    # 每台采矿机的出矿格都在收集带上
    belt_tiles = {e.tile for e in belts}
    for e in drills:
        assert (e.x + 1, e.y + 3) in belt_tiles
    # 每台都在某根杆子的供电范围内，杆距不超过导线长度
    sup = D.poles["small-electric-pole"].supply_distance
    wire = D.poles["small-electric-pole"].wire_distance
    for e in drills:
        cx, cy = e.center()
        assert any(abs(cx - (p.x + 0.5)) < sup + 1.5 and abs(cy - (p.y + 0.5)) < sup + 1.5 for p in poles)
    xs = sorted(p.x for p in poles)
    assert all(b - a <= wire for a, b in zip(xs, xs[1:], strict=False))
    port = lay.ports[0]
    assert port.d == W and port.outside() == (-1, 3)
    assert abs(lay.info["rate"] - 5 * drill_rate("iron-ore", data=D)) < 1e-9


def test_orient_keeps_flow() -> None:
    base = build_mine(MineSpec(resource="coal", drills=3), D)
    for k, f in ORIENTATIONS:
        lay = orient(base, k, f)
        assert not lay.collisions()
        assert Counter(e.name for e in lay.entities) == Counter(e.name for e in base.entities)
        belts = {e.tile: e.d for e in lay.entities if e.name in BELTS}
        # 每节收集带都流向下一节或出口
        port = lay.ports[0]
        assert belts[port.tile] == port.d
        for e in lay.entities:
            if e.role == "drill":
                cx, cy = e.center()
                out = (int(cx - 0.5 + {N: 0, E: 2, S: 0, W: -2}[e.d]), int(cy - 0.5 + {N: -2, E: 0, S: 2, W: 0}[e.d]))
                assert out in belts, (k, f, e)


def test_mining_area_is_5x5() -> None:
    lay = build_mine(MineSpec(resource="iron-ore", drills=1), D)
    d = next(e for e in lay.entities if e.role == "drill")
    area = mining_area(d, D)
    assert len(area) == 25 and (d.x - 1, d.y - 1) in area and (d.x + 3, d.y + 3) in area


def test_drills_for() -> None:
    assert drills_for("iron-ore", 0.67, data=D) == 2
    assert drills_for("coal", 0.01, data=D) == 1
    assert left_of(N) == W and right_of(N) == E


def _supply_entities(g: FakeGame) -> list[tuple[str, dict]]:
    return [(lb, e) for lb, e in g.built if lb.startswith("supply:")]


def test_scratch_plan_builds_mines_and_feeds(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False)
    kinds = [s["kind"] for s in brief["steps"]]
    assert kinds[:2] == ["power", "mining"], kinds
    # 每个冶炼步骤后面紧跟它的采矿步骤
    for i, k in enumerate(kinds):
        if k == "smelting":
            assert kinds[i + 1] == "mining"
    assert brief["bom"]["electric-mining-drill"] >= 4
    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], res
    plan = c.plans[brief["id"]]
    for s in plan.steps:
        if s.kind == "mining":
            assert s.bom.get("electric-mining-drill", 0) > 0 and sum(v for k, v in s.bom.items() if k in BELTS) > 0, s.bom
    assert any("寻路" in w for w in brief["warnings"])
    kick = next(r for r in res["results"] if r.get("kick"))
    assert kick["kick"]["fueled"] > 0
    assert any(k == "kickstart_fuel" for k, _ in g.calls)

    sup = _supply_entities(g)
    assert sup
    # 供给实体彼此不重叠，也不压别的建筑
    owner: dict[tuple[int, int], str] = {}
    for lb, e in g.built:
        for t in g.footprint(e):
            if lb.startswith("supply:"):
                assert t not in owner or not owner[t].startswith("supply:"), (t, lb, owner.get(t))
            owner.setdefault(t, lb)
    tiles_sup = [t for _, e in sup for t in g.footprint(e)]
    assert len(tiles_sup) == len(set(tiles_sup))
    others = {t for lb, e in g.built if not lb.startswith("supply:") for t in g.footprint(e)}
    assert not set(tiles_sup) & others

    # 采矿机都压在对应矿上，采矿范围里没有别的矿
    from server.geometry.templates.base import Entity
    for lb, e in sup:
        if e["n"] != "electric-mining-drill":
            continue
        fp = g.footprint(e)
        x0, y0 = min(t[0] for t in fp), min(t[1] for t in fp)
        ent = Entity(name=e["n"], x=x0, y=y0, w=3, h=3, d=int(e["d"]))
        kinds_here = {g.ore_at(x, y) for x, y in mining_area(ent, D)} - {None}
        assert len(kinds_here) == 1, (lb, e, kinds_here)

    # 冶炼口：口外一格是朝北的直带，左右两侧各有一节朝它的带子（T 形侧插）
    plan = c.plans[brief["id"]]
    belts = {(int(float(e["x"]) - 0.5), int(float(e["y"]) - 0.5)): int(e["d"]) for _, e in sup if e["n"] in BELTS}
    smelt = [s for s in plan.steps if s.kind == "smelting"]
    for s in smelt:
        for p in s.params["_ports"]:
            x, y = p["at"]
            assert belts.get((x, y)) == N, (s.id, p)
            assert belts.get((x - 1, y)) == E and belts.get((x + 1, y)) == W, (s.id, p)
    # 电站煤口：最后一节朝西送进电站
    power = next(s for s in plan.steps if s.kind == "power")
    fx, fy = power.params["_ports"][0]["at"]
    assert belts.get((fx, fy)) == W
    # 送料带不落在任何机械臂的取放格上（避免被乱取乱放）
    assert c.supplier.recs and all(r.entities for r in c.supplier.recs.values())
    for m in c.bm.state.modules:
        for e in m.entities:
            if e.name in D.inserters:
                pick, drop = inserter_tiles(e, D)
                assert pick not in set(tiles_sup) and drop not in set(tiles_sup), (m.id, e)


def test_second_execute_does_not_rebuild(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("iron-gear-wheel", 0.5, reuse=False)
    c.execute_plan(brief["id"], build_mode="instant")
    n = len(_supply_entities(g))
    plan = c.plans[brief["id"]]
    mining = next(s for s in plan.steps if s.kind == "mining" and s.params["for"] != plan.steps[0].id)
    mining.status = "pending"           # 假装中途失败要重跑
    c.execute_plan(brief["id"], build_mode="instant")
    assert len(_supply_entities(g)) == n


def test_mine_false_and_ghost_mode_note(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("iron-gear-wheel", 0.5, reuse=False, mine=False)
    assert "mining" not in [s["kind"] for s in brief["steps"]]
    brief = c.plan_production("iron-gear-wheel", 0.5, reuse=False)
    res = c.execute_plan(brief["id"], build_mode="ghost")
    kick = next(r for r in res["results"] if r.get("kick"))
    assert not kick["kick"]["ok"] and "放几块煤" in kick["kick"]["note"]
    assert not any(k == "kickstart_fuel" for k, _ in g.calls)


def test_mixed_patch_is_avoided(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    # 铁矿中间一条石矿带：采矿机 5x5 范围都不能碰到它
    g.ores = {"stone": (18, 120, 22, 160), "iron-ore": (0, 120, 40, 160)}
    c.init_main_bus(0, 0, [])
    spec = MineSpec(resource="iron-ore", drills=4)
    mine = c.supplier.find_mine(spec, (20, 60), set())
    for e in mine.entities:
        if e.role == "drill":
            assert all(g.ore_at(x, y) != "stone" for x, y in mining_area(e, D))
            assert all(g.ore_at(x, y) == "iron-ore" for x, y in e.tiles())


def test_missing_ore_warned(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.power_nets = []
    del g.ores["copper-ore"]
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False)
    assert any("copper-ore" in w and "没有" in w for w in brief["warnings"]), brief["warnings"]


def test_build_mining_manual_port(tmp_path: Path) -> None:
    """单独给一个口送料：口外那格是朝指定方向的带子，记录用 manual: 开头；同一个口再叫一次不重建。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    res = c.build_mining(["iron-ore", "coal"], 0.6, 30, 100, "E", build_mode="instant")
    assert res["ok"] and res["id"].startswith("manual:")
    rec = c.supplier.recs[res["id"]]
    merge = [e for e in rec.entities if e.role == "merge"]
    assert len(merge) == 1 and merge[0].tile == (30, 100) and merge[0].d == E
    assert {m["item"] for m in res["mines"]} == {"iron-ore", "coal"}
    n = len(_supply_entities(g))
    again = c.build_mining(["iron-ore", "coal"], 0.6, 30, 100, "E", build_mode="instant")
    assert again.get("skipped") and len(_supply_entities(g)) == n


def test_pole_hops_detours_around_crowded_anchor() -> None:
    """最近的锚点被一圈占满：要绕到另一根锚点上，杆子数最少。"""
    from server.logistics.mining import Supplier
    wire = D.poles["small-electric-pole"].wire_distance
    a1, a2 = (20, 0), (0, 20)
    bad = {(a1[0] + dx, a1[1] + dy) for dx in range(-9, 10) for dy in range(-9, 10)} - {a1}
    hops = Supplier._pole_hops((0, 0), [a1, a2], bad, wire, (-30, -30, 50, 50))
    assert hops is not None and not set(hops) & bad
    chain = [(0, 0)] + hops
    assert all(((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5 <= wire for (x0, y0), (x1, y1) in zip(chain, chain[1:]))
    assert any(((hops[-1][0] - a[0]) ** 2 + (hops[-1][1] - a[1]) ** 2) ** 0.5 <= wire for a in (a2,))
    assert len(hops) <= 2


def _taps(c) -> list[tuple[str, object]]:
    return [(rid, e) for rid, r in c.supplier.recs.items() for e in r.entities if e.role == "tap"]


def test_scratch_plan_shares_coal(tmp_path: Path) -> None:
    """从零开局：煤矿只开电站一座 + 冶炼一座，其余混合口从煤线分接；电站煤线不给分接；容量不超。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False)
    titles = [s["title"] for s in brief["steps"] if s["kind"] == "mining"]
    assert sum("含全计划燃料矿" in t for t in titles) == 1 and any("分接" in t for t in titles), titles
    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], res
    recs = c.supplier.recs
    coal_mines = [m for r in recs.values() for m in r.mines if m["item"] == "coal" and "tap" not in m]
    tapped = [m for r in recs.values() for m in r.mines if "tap" in m]
    assert len(coal_mines) == 2, coal_mines            # 电站一座 + 冶炼共用一座
    mixed = [r for r in recs.values() if len(r.items) == 2]
    assert len(mixed) >= 2 and len(tapped) == len(mixed) - 1, tapped     # 只有第一个混合口开煤矿
    power_rec = next(r for k, r in recs.items() if ":s" in k and r.items == ["coal"])
    assert not power_rec.feeds["coal"].tappable
    assert all(m["tap"] != power_rec.id for m in tapped)
    # 每台分接机械臂：取料格在上游煤线上，放料格是支线第一节，且有杆子供电
    sd = int(D.poles["small-electric-pole"].supply_distance)
    poles = [e.tile for e in c.supplier.built_entities() if e.name in D.poles]
    poles += [e.tile for e in c.bm.full_layout().entities if e.name in D.poles]
    for rid, ins in _taps(c):
        pick, drop = inserter_tiles(ins, D)
        rec = recs[rid]
        src = next(m["tap"] for m in rec.mines if "tap" in m)
        assert pick in {tuple(t) for t in recs[src].feeds["coal"].tiles}, (rid, pick)
        belts = {e.tile: e for e in rec.entities if e.name in BELTS or e.name in D.undergrounds}
        assert drop in belts, (rid, drop)
        assert any(abs(ins.x - p[0]) <= sd and abs(ins.y - p[1]) <= sd for p in poles), rid
        # 电路条件：看源煤线上取料格下游、电线够得着的一格普通传送带（主人吃饱才分接）
        gx, gy, item, n = ins.gate
        assert item == "coal" and n == GATE_MIN, ins.gate
        assert ins.to_spec()["g"] == [gx + 0.5, gy + 0.5, "coal", GATE_MIN]
        src_belts = {e.tile: e for e in recs[src].entities if e.name in BELTS}
        assert (gx, gy) in src_belts, (rid, ins.gate)
        assert ((gx - ins.x) ** 2 + (gy - ins.y) ** 2) ** 0.5 <= GATE_REACH
        walk, cur = [pick], pick
        while cur in src_belts and len(walk) < 40:
            cur = add(cur, src_belts[cur].d)
            walk.append(cur)
        assert (gx, gy) in walk, (rid, pick, ins.gate, walk[:12])
    # 容量记账：每条煤线 load ≤ cap
    for r in recs.values():
        for f in r.feeds.values():
            assert f.load <= f.cap + 1e-9, (r.id, f)
    # 供给实体彼此不重叠
    tiles = [t for e in c.supplier.built_entities() for t in e.tiles()]
    assert len(tiles) == len(set(tiles))


def test_tap_capacity_exhausted_opens_new_mine(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    a = c.build_mining(["iron-ore", "coal"], 0.6, 30, 100, "E", build_mode="instant")
    assert "tap" not in next(m for m in a["mines"] if m["item"] == "coal")
    b = c.build_mining(["coal"], 0.3, 50, 90, "N", build_mode="instant")
    assert b["ok"] and b["mines"][0].get("tap") == a["id"], b
    # 第一座煤矿 1 台 0.5/s，已用 0.06+0.3；分接机械臂也已占 0.3：再要 0.3 只能新开矿
    d3 = c.build_mining(["coal"], 0.3, -10, 100, "S", build_mode="instant")
    assert d3["ok"] and "tap" not in d3["mines"][0], d3
    fa = c.supplier.recs[a["id"]].feeds["coal"]
    assert abs(fa.load - (0.06 + 0.3)) < 1e-6 and fa.load <= fa.cap


def test_old_supply_json_without_feeds_loads(tmp_path: Path) -> None:
    from server.logistics.mining import SupplyRec
    rec = SupplyRec.model_validate({"id": "x", "items": ["coal"], "target": [0, 0], "d": 0})
    assert rec.feeds == {}


def test_route_widens_box_around_keepout(tmp_path: Path) -> None:
    """起终点被一道禁区隔开、只能绕禁区一头过去，且那一头落在默认外扩范围外：要自动扩大范围找到路。"""
    c, g = make(tmp_path)
    c.supplier.keepout = lambda: [(-50, 0, 200, 10)]  # type: ignore[method-assign]
    path = c.supplier.route("transport-belt", (100, -30), S, (100, 40), S, [], set())
    tiles = [e.tile for e in path]
    assert tiles[-1] == (100, 40)
    assert not any(-50 <= x < 200 and 0 <= y < 10 for x, y in tiles)
    assert any(x < -50 or x >= 200 for x, _ in tiles)
    # 分接带不用宽范围：同样的局面直接找不到
    with pytest.raises(SupplyError):
        c.supplier.route("transport-belt", (100, -30), S, (100, 40), S, [], set(), wide=False)


def test_tap_never_routes_wide(tmp_path: Path) -> None:
    """分接带不能借宽范围绕总线一头（实机绕出过 317 节、饿死下游炉子）：_plan_tap 调 route 都带 wide=False。"""
    import inspect
    c, g = make(tmp_path)
    calls: list[tuple[str, bool]] = []
    orig = c.supplier.route

    def spy(*a, **kw):  # type: ignore[no-untyped-def]
        calls.append((inspect.stack()[1].function, kw.get("wide", True)))
        return orig(*a, **kw)
    c.supplier.route = spy  # type: ignore[method-assign]
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False)
    assert not c.execute_plan(brief["id"], build_mode="instant")["left"]
    assert any(f == "_plan_tap" for f, _ in calls), calls
    assert all(not w for f, w in calls if f == "_plan_tap")


def test_mine_exit_must_lead_out() -> None:
    """出口格在 3x3 的口袋里（9 格 < EXIT_MIN）：出不去；口袋开个缺口、或在开阔地：出得去。"""
    from server.logistics.mining import EXIT_MIN, Supplier
    ring = {(x, y) for x in range(-2, 3) for y in range(-2, 3)} - {(x, y) for x in range(-1, 2) for y in range(-1, 2)}
    box = (-50, -50, 50, 50)
    assert EXIT_MIN > 9
    assert not Supplier._has_exit((0, 0), set(), lambda t: t not in ring, box)
    # 矿场自己的格子不算出路
    assert not Supplier._has_exit((0, 0), {(2, 0), (3, 0)}, lambda t: t not in ring or t == (2, 0), box)
    assert Supplier._has_exit((0, 0), set(), lambda t: t not in ring or t == (2, 0), box)
    assert Supplier._has_exit((0, 0), set(), lambda t: True, box)


def _iron_spec() -> MineSpec:
    return MineSpec(resource="iron-ore", drills=2, drill="electric-mining-drill", belt="transport-belt",
                    pole="small-electric-pole")


def test_mine_site_sees_bus_wall(tmp_path: Path) -> None:
    """直线最近的矿簇隔着总线（禁区墙），带子要绕墙一头几百格：选墙这一侧直线远些的矿簇。"""
    c, g = make(tmp_path)
    g.ores["iron-ore"] = (0, 10, 40, 40)                 # 墙北，离口直线约 30
    g.extra_ores = [("iron-ore", (-160, 80, -120, 110))]  # 墙南，离口直线约 150
    goal = (20, 70)
    mine = c.supplier.find_mine(_iron_spec(), goal, set())
    # 没有墙：照旧选直线近的
    assert all(0 <= x < 40 and 10 <= y < 40 for e in mine.entities if e.role == "drill" for x, y in e.tiles())
    c.supplier.keepout = lambda: [(-100, 50, 300, 60)]  # type: ignore[method-assign]
    mine = c.supplier.find_mine(_iron_spec(), goal, set())
    drills = [t for e in mine.entities if e.role == "drill" for t in e.tiles()]
    assert drills and all(-160 <= x < -120 and 80 <= y < 110 for x, y in drills), drills[:4]
    # 估带长：墙北那处要绕到 x<-100 再回来，墙南那处基本是直线
    est = c.supplier._belt_estimator(goal, [(0, 10, 40, 40), (-160, 80, -120, 110)])
    assert est((20, 40)) > 200 and est((-120, 90)) < 170


def test_belt_estimator_without_walls_is_manhattan(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    est = c.supplier._belt_estimator((5, 7), [(0, 0, 10, 10)])
    assert est((25, -3)) == 30


def test_several_plans_all_supplied(tmp_path: Path) -> None:
    """同一张图上连着建几个计划：后面计划的矿场出口不能被前面的矿场围死，送料带都能接上。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    for prod, rate in [("automation-science-pack", 0.5), ("electronic-circuit", 0.5), ("iron-gear-wheel", 0.5),
                       ("electronic-circuit", 1.0)]:
        brief = c.plan_production(prod, rate, reuse=True)
        res = c.execute_plan(brief["id"], build_mode="instant")
        assert not res["left"], (prod, [r for r in res["results"] if not r.get("ok", True)])
    tiles = [t for lb, e in g.built if lb.startswith("supply:") for t in g.footprint(e)]
    assert len(tiles) == len(set(tiles))


def test_keepout_reserves_lanes_of_running_plan(tmp_path: Path) -> None:
    """公理设计固定边界契约：L6 Supplier.keepout() 直接由 L3 SpatialRegistry 固定领地北界预留未来车道，
    绝不向上窥探 L8 c._running / lane_reserve（$U_{6,8} = 0$）。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False)
    plan = c.plans[brief["id"]]
    lease = c.store.snapshot("nauvis").spatial.districts["bus-main"]
    k0 = c.supplier.keepout()
    assert k0[0][1] == k0[2][1] == lease.bounds.y0
    assert k0[0][1] < c.bm.state.geom.north_edge(len(c.bm.state.lanes)) - 12
    c._running = plan
    k1 = c.supplier.keepout()
    assert k1 == k0, "L6 keepout 绝不可随 L8 _running 瞬态计划漂移"
    assert not hasattr(c.supplier.c, "_running")
    for s in plan.steps:
        s.status = "done"
    assert c.supplier.keepout() == k0
    c._running = None


def test_keepout_reserves_east_for_running_plan(tmp_path: Path) -> None:
    """公理设计固定边界契约：L6 Supplier.keepout() 东侧禁区严格等于 L3 SpatialRegistry 固定领地东界（bounds.x1），
    独立于 L8 slot_reserve 与瞬态计划，杜绝前置送煤带侵占固定领地内后续产线槽位。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False)
    plan = c.plans[brief["id"]]
    lease = c.store.snapshot("nauvis").spatial.districts["bus-main"]
    end = c.bm.next_slot_x()
    k0 = c.supplier.keepout()
    assert k0[0][0] == end
    assert k0[0][2] == lease.bounds.x1
    c._running = plan
    assert c.supplier.keepout() == k0, "L6 东侧禁区由 L3 固定边界唯一决定，不耦合 L8 slot_reserve"
    assert not hasattr(c.supplier.c, "slot_reserve")
    for s in plan.steps:
        s.status = "done"
    assert c.supplier.keepout() == k0
    c._running = None


def test_gate_tile_follows_belt_through_underground(tmp_path: Path) -> None:
    """分接看的格子：顺着带子（含地下带）往下游，电线够得着的最远一格普通传送带。"""
    c, g = make(tmp_path)
    ents = [mk(D, "transport-belt", x, 0, E) for x in range(0, 3)]
    ents += [mk(D, "underground-belt", 3, 0, E, ug="input"), mk(D, "underground-belt", 6, 0, E, ug="output")]
    ents += [mk(D, "transport-belt", x, 0, E) for x in range(7, 20)]
    ents += [mk(D, "transport-belt", 0, 5, N)]        # 不相连的带子不算
    ins = (1, 1)
    gt = c.supplier._gate_tile((1, 0), ins, ents)
    assert gt == max(((x, 0) for x in range(7, 20) if ((x - 1) ** 2 + 1) ** 0.5 <= GATE_REACH))
    # 下游没有够得着的普通带：看取料格自己
    assert c.supplier._gate_tile((0, 5), (1, 5), ents) == (0, 5)


def test_depleted_mine_gets_new_field_joined_into_old_leg(tmp_path: Path) -> None:
    """铁矿挖空：check_mines 报出来；repair 就近新开铁矿，带子侧插/接进旧送料腿，旧实体和口外那节都不动。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    a = c.build_mining(["iron-ore", "coal"], 0.6, 30, 100, "E", build_mode="instant")
    assert a["ok"], a
    rec = c.supplier.recs[a["id"]]
    before = list(rec.entities)
    assert c.check_mines()["depleted"] == []
    # 原铁矿挖空，往东另有一块铁矿
    g.ores["iron-ore"] = (130, 120, 170, 160)
    rep = c.check_mines()
    assert [(d["id"], d["item"]) for d in rep["depleted"]] == [(a["id"], "iron-ore")]
    out = c.check_mines(repair=True, build_mode="instant")
    fix = out["repaired"][0]
    assert fix["ok"], fix
    assert rec.entities[:len(before)] == before
    new = rec.entities[len(before):]
    drills = [e for e in new if e.role == "drill"]
    assert drills and all(130 <= e.x and e.x + e.w <= 170 for e in drills)
    # 新带最后一节朝向旧送料腿上的一节直带（或集料带最前面那节）
    jx, jy = fix["joins"]
    last = next(e for e in new if e.tile == (jx, jy) and (e.name in BELTS or e.ug == "output"))
    old_belts = {e.tile: e for e in before if e.name in BELTS}
    tgt = add((jx, jy), last.d)
    assert tgt in old_belts and tgt in set(rec.feeds["iron-ore"].tiles)
    # 新实体不和任何已建实体重叠；修好后不再报挖空
    tiles = [t for e in c.supplier.built_entities() for t in e.tiles()]
    assert len(tiles) == len(set(tiles))
    assert c.check_mines()["depleted"] == []
    assert any(lb.startswith("resupply:") for lb, _ in g.built)


def _coal_drills(c, sid: str) -> list:
    return [e for e in c.supplier.recs[sid].entities if e.role == "drill"]


def test_mine_site_skips_thin_edge(tmp_path: Path) -> None:
    """离口最近那处的矿只有薄薄一层（实机：煤链的根只有一台采矿机，压在矿簇边上，几小时挖空，整条分接煤链断）：
    储量不够满速挖 MINE_LIFE_H 小时就换一处，换到的那处储量够。"""
    c, g = make(tmp_path / "a")
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    a = c.build_mining(["coal"], 0.4, 30, 100, "E", build_mode="instant")
    assert a["ok"], a
    first = _coal_drills(c, a["id"])
    area = {t for e in first for t in mining_area(e, D)}
    box = (min(t[0] for t in area) - 2, min(t[1] for t in area) - 2, max(t[0] for t in area) + 3, max(t[1] for t in area) + 3)

    (tmp_path / "b").mkdir()
    c2, g2 = make(tmp_path / "b")
    g2.power_nets = []
    g2.thin = [(box, 20)]
    c2.init_main_bus(0, 0, [])
    b = c2.build_mining(["coal"], 0.4, 30, 100, "E", build_mode="instant")
    assert b["ok"], b
    drills = _coal_drills(c2, b["id"])
    need = len(drills) * drill_rate("coal", data=D) * MINE_LIFE_H * 3600
    assert c2.supplier.ore_amount(drills, "coal") >= need
    assert {e.tile for e in drills} != {e.tile for e in first}
    assert c.supplier.ore_amount(first, "coal") >= need     # 不薄的时候第一处就够，说明换处是储量引起的


def test_mine_site_falls_back_to_richest_when_all_thin(tmp_path: Path) -> None:
    """整片矿都薄：照样建（储量最多的那处），不因为储量不够就建不了。"""
    c, g = make(tmp_path)
    g.power_nets = []
    g.thin = [((-60, 120, -20, 160), 20)]
    c.init_main_bus(0, 0, [])
    a = c.build_mining(["coal"], 0.4, 30, 100, "E", build_mode="instant")
    assert a["ok"], a


def test_check_mines_tops_up_running_low_root(tmp_path: Path) -> None:
    """煤矿快挖空（还没空）：check_mines 报 low，repair 就近另开一处并进同一条送料腿，旧矿场不拆；补完不再报。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    a = c.build_mining(["coal"], 0.4, 30, 100, "E", build_mode="instant")
    assert a["ok"], a
    rep = c.check_mines()
    assert rep["depleted"] == [] and rep["low"] == []
    before = list(c.supplier.recs[a["id"]].entities)
    # 原矿簇挖得只剩一点，往东另有一块煤
    g.thin = [((-60, 120, -20, 160), 10)]
    g.extra_ores = [("coal", (-140, 120, -100, 160))]
    rep = c.check_mines()
    assert rep["depleted"] == []
    low = rep["low"]
    assert [(d["id"], d["item"]) for d in low] == [(a["id"], "coal")] and low[0]["hours"] < LOW_LIFE_H
    out = c.check_mines(repair=True, build_mode="instant")
    fix = out["repaired"][0]
    assert fix["ok"], fix
    rec = c.supplier.recs[a["id"]]
    assert rec.entities[:len(before)] == before
    new = [e for e in rec.entities[len(before):] if e.role == "drill"]
    assert new and all(-140 <= e.x and e.x + e.w <= -100 for e in new)
    assert c.check_mines()["low"] == []


def test_short_patch_splits_into_joined_fields(tmp_path: Path) -> None:
    """矿簇太短放不下一整排采矿机（20×20 的铁矿要 8 台）：先建放得下的台数，差额另开矿场并进同一条送料腿，
    送料线产能加起来够；新旧实体不重叠。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    g.ores["iron-ore"] = (0, 120, 20, 140)
    g.extra_ores = [("iron-ore", (130, 120, 150, 140))]
    need = 8 * drill_rate("iron-ore", data=D)
    a = c.build_mining(["iron-ore"], need, 30, 100, "E", build_mode="instant")
    assert a["ok"], a
    assert not a.get("warnings"), a
    rec = c.supplier.recs[a["id"]]
    assert len(rec.mines) >= 2 and rec.mines[0]["drills"] < 8
    assert all(m.get("extends") for m in rec.mines[1:])
    assert sum(m["drills"] for m in rec.mines) >= 8
    assert rec.feeds["iron-ore"].cap >= need - 1e-6
    drills = [e for e in rec.entities if e.role == "drill"]
    assert len(drills) == sum(m["drills"] for m in rec.mines)
    tiles = [t for e in c.supplier.built_entities() for t in e.tiles()]
    assert len(tiles) == len(set(tiles))
    assert any(lb.startswith("resupply:") for lb, _ in g.built)
    # 还没挖空，不报
    assert c.check_mines()["depleted"] == []


def test_split_prefers_near_short_patch_over_far_bigger_one(tmp_path: Path) -> None:
    """哪处都放不下全部 8 台：远处矿簇能放 5 台、近处只能放 3 台。按带长 ÷ 台数比，先在近处放，差额再补，
    不因为远处台数多就整块跑过去。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    g.ores["iron-ore"] = (4, 120, 18, 134)
    g.extra_ores = [("iron-ore", (330, 120, 356, 146))]
    need = 8 * drill_rate("iron-ore", data=D)
    a = c.build_mining(["iron-ore"], need, 30, 100, "E", build_mode="instant")
    assert a["ok"], a
    rec = c.supplier.recs[a["id"]]
    first = [e for e in rec.entities if e.role == "drill"][:rec.mines[0]["drills"]]
    assert rec.mines[0]["drills"] < 5 and all(e.x < 20 for e in first)
    assert rec.feeds["iron-ore"].cap >= need - 1e-6 or a.get("warnings")


def test_disconnected_mine_moves_to_another_field(tmp_path: Path) -> None:
    """离口最近那片煤矿的带子“不连通”（实机：隔着大湖）：下一处不在同一片矿的旁边，而是 TRIED_PAD 格以外的别的矿区。"""
    from server.logistics.mining import TRIED_PAD, SupplyError
    c, g = make(tmp_path)
    g.power_nets = []
    g.extra_ores = [("coal", (200, 120, 240, 160))]
    c.init_main_bus(0, 0, [])
    orig = c.supplier._mine_leg
    starts: list[tuple[int, int]] = []

    def leg(belt, start, d_in, goal, goal_dir, *a, **k):  # type: ignore[no-untyped-def]
        starts.append(start)
        if start[0] < 100:
            raise SupplyError(f"送料带 {start} → {goal} 找不到路线：在范围内不连通（宽松检查，未展开）")
        return orig(belt, start, d_in, goal, goal_dir, *a, **k)

    c.supplier._mine_leg = leg                 # type: ignore[method-assign]
    r = c.build_mining(["coal"], 0.4, 30, 100, "E", build_mode="instant")
    assert r["ok"], r
    assert starts[0][0] < 100 and starts[-1][0] >= 200 - 5
    assert len(starts) == 2                    # 第二次就去了另一片矿，没在同一片矿上再试
    assert abs(starts[-1][0] - starts[0][0]) > TRIED_PAD


def test_mine_avoids_nests(tmp_path: Path) -> None:
    """离口最近的铁矿旁边就是虫巢：选址跳过它，挑离虫巢 ≥ nest_clear 的另一片（带子长一些也认）；矿场记下离虫巢多远。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    g.extra_ores = [("iron-ore", (200, 120, 240, 160))]
    g.enemies = [{"x": 20, "y": 172, "spawners": 5, "worms": 2}]
    a = c.build_mining(["iron-ore"], 1.0, 30, 100, "E", build_mode="instant")
    assert a["ok"], a
    assert not a.get("warnings"), a
    rec = c.supplier.recs[a["id"]]
    assert rec.mines[0]["nest"] is not None and rec.mines[0]["nest"] >= c.s.nest_clear
    drills = [e for e in rec.entities if e.role == "drill"]
    assert all(e.x >= 195 for e in drills)
    # 关掉约束（nest_clear=0）就回到最近那片
    c2, g2 = make(tmp_path / "b")
    c2.s.nest_clear = 0
    g2.power_nets = []
    c2.init_main_bus(0, 0, [])
    g2.extra_ores = list(g.extra_ores)
    g2.enemies = list(g.enemies)
    b = c2.build_mining(["iron-ore"], 1.0, 30, 100, "E", build_mode="instant")
    assert all(e.x < 60 for e in c2.supplier.recs[b["id"]].entities if e.role == "drill")


def test_all_mines_near_nests_picks_farthest_and_says_so(tmp_path: Path) -> None:
    """附近的铁矿全挨着虫巢：退而选离虫巢最远的那处，并在结果里明确提醒（不静默）。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    g.extra_ores = [("iron-ore", (200, 120, 240, 160))]
    g.enemies = [{"x": 20, "y": 165, "spawners": 5, "worms": 0}, {"x": 220, "y": 200, "spawners": 5, "worms": 0}]
    a = c.build_mining(["iron-ore"], 1.0, 30, 100, "E", build_mode="instant")
    assert a["ok"], a
    w = " ".join(a.get("warnings") or [])
    assert "离虫巢都不到" in w and "plan_defense" in w, a
    rec = c.supplier.recs[a["id"]]
    nd = rec.mines[0]["nest"]
    assert nd is not None and nd < c.s.nest_clear
    # 东边那片的虫巢离矿簇南沿 40 格，西边那片只有 5 格：挑东边
    assert all(e.x >= 195 for e in rec.entities if e.role == "drill")


def test_nest_warning_not_duplicated_on_preflight_retry(tmp_path: Path) -> None:
    """预检冲突重试一次后再建成：同一处退而求其次的矿场只记一条虫巢告警。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    g.enemies = [{"x": 20, "y": 165, "spawners": 5, "worms": 0}]
    orig = g.call
    first = True

    def call(cmd: str, args: dict[str, object] | None = None) -> object:
        nonlocal first
        if cmd == "check_placement" and first:
            first = False
            ents = list((args or {}).get("entities") or [])  # type: ignore[arg-type]
            if ents:
                e0 = ents[0]
                return {"conflicts": [{"name": e0["n"], "x": e0["x"], "y": e0["y"], "reason": "tree"}],
                        "preflight": {"conflict": 1}}
        return orig(cmd, args)

    c.bridge.call = call  # type: ignore[method-assign]
    a = c.build_mining(["iron-ore"], 1.0, 30, 100, "E", build_mode="instant")
    assert a["ok"], a
    nest_warns = [w for w in (a.get("warnings") or []) if "离虫巢都不到" in w]
    assert len(nest_warns) == 1, nest_warns


def test_poles_along_bfs_fallback_around_blocked_corridor(tmp_path: Path) -> None:
    """沿送料带放杆遇到大片禁区（人类建筑安全边/密集带）时，回退 BFS 绕障接通电网而不报放不下电线杆。"""
    import math
    from server.geometry.templates.base import E, make as mk_ent

    c, _ = make(tmp_path)
    c.init_main_bus(0, 0, [])
    path = [mk_ent(c.data, "fast-transport-belt", x, 20, E) for x in range(0, 26)]
    # 在 x=8..18, y=14..26 封死带子两侧与前方贪心区域，只留 y=12..13 与 y=27..28 可绕行
    blocked = {(x, y) for x in range(8, 19) for y in range(14, 27)} | {e.tile for e in path}
    poles = c.supplier.poles_along(path, [(0, 19)], [(28, 20)], "small-electric-pole", blocked)
    assert poles, "应通过 BFS 绕障接通锚点"
    wire = c.data.poles["small-electric-pole"].wire_distance
    chain = [(0, 19)] + [p.tile for p in poles] + [(28, 20)]
    for a, b in zip(chain, chain[1:]):
        assert math.dist(a, b) <= wire, f"断线: {a} -> {b} ({math.dist(a, b):.2f} > {wire})"
    assert all(p.tile not in blocked for p in poles)


def test_supply_plan_ports_feeds_unmined_plan_without_new_plan(tmp_path: Path) -> None:
    """规划时没带采矿（mine=False）的红瓶计划建好后，冶炼口从没进过料：supply_ports 按施工记录的口子坐标
    补采矿送料步骤并施工，不另开新计划（2026-11-27 实机第 5 局 p6）。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False, mine=False)
    assert not any(s["kind"] == "mining" for s in brief["steps"])
    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], res
    plan = c.plans[brief["id"]]
    smelt = [s for s in plan.steps if s.kind == "smelting"]
    assert smelt and all(s.params.get("_ports") for s in smelt)
    n_plans = len(c.plans)

    dry = c.supply_plan_ports(brief["id"], run=False)
    assert dry["added"] and not dry["retried"]
    for sid in dry["added"]:
        ms = plan.step(sid)
        assert ms.kind == "mining" and ms.status == "pending" and plan.step(str(ms.params["for"])).kind in ("smelting", "power")

    out = c.supply_plan_ports(brief["id"], build_mode="instant")
    assert not out["added"] and sorted(out["pending"]) == sorted(dry["added"])  # 第一次补过步骤，这次直接施工
    assert len(c.plans) == n_plans
    for s in smelt:
        for p in s.params["_ports"]:
            if all(i in D.resources for i in p["items"]):
                assert f"{plan.id}:{s.id}:{p['port']}" in c.supplier.recs
    assert _supply_entities(g)
    # 全部接上以后再调用：没有可补的口
    again = c.supply_plan_ports(brief["id"], build_mode="instant")
    assert not again["added"] and not again["retried"] and again["already_supplied"]


def test_tap_skips_source_leg_still_under_construction(tmp_path: Path) -> None:
    """分接源头的送料腿还没建完（带上没有料）就不接，自己开煤矿（第 5 局：从卡在 376/691 的腿上分接煤，93 座炉断燃料）。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    a = c.build_mining(["iron-ore", "coal"], 0.6, 30, 100, "E", build_mode="instant")
    c.supplier.recs[a["id"]].job = 77
    orig = g.call
    state = {"s": "running"}

    def call(cmd: str, args: dict | None = None):  # type: ignore[no-untyped-def]
        if cmd == "job_status" and (args or {}).get("id") == 77:
            return {"state": state["s"], "id": 77}
        return orig(cmd, args)

    g.call = call  # type: ignore[method-assign]
    b = c.build_mining(["coal"], 0.3, 50, 90, "N", build_mode="instant")
    assert b["ok"] and "tap" not in b["mines"][0], b   # 源头还在施工：新开煤矿
    state["s"] = "done"
    d = c.build_mining(["coal"], 0.1, -10, 100, "S", build_mode="instant")
    assert d["ok"] and d["mines"][0].get("tap") in (a["id"], b["id"]), d   # 完工后可以分接


def test_supply_ports_runs_in_plan_district_after_active_district_moved(tmp_path: Path) -> None:
    """计划记下所属领地；激活领地被切到新领地后，再给老计划补送料要回到计划的领地看送料记录，不重复补，
    结束后切回原激活领地（第 5 局：active=bus-2 时给 bus-main 的 p6 补送料，重复补了两遍）。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False, mine=False)
    plan = c.plans[brief["id"]]
    assert plan.district_id == "bus-main"
    assert not c.execute_plan(brief["id"], build_mode="instant")["left"]
    first = c.supply_plan_ports(brief["id"], build_mode="instant")
    assert first["added"]
    c.create_bus("east", 600, 0)
    c.switch_district("bus-east")
    assert c.active_district_id == "bus-east"
    again = c.supply_plan_ports(brief["id"], build_mode="instant")
    assert not again["added"] and again["already_supplied"], again
    assert c.active_district_id == "bus-east"


def test_plan_lookup_and_new_ids_span_all_districts(tmp_path: Path) -> None:
    """self.plans 只装当前领地的计划：按计划号查询要从账本补查别的领地，新计划号不能和别的领地重号
    （对比实验 2026-11-27：ghost_status(plan_id=p11) 报“没有计划 p11”；新领地里从 p2 重新编号会覆盖主总线的 p2）。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    p_main = c.plan_production("automation-science-pack", 0.5, reuse=False, mine=False)["id"]
    c.create_bus("east", 600, 0)
    c.switch_district("bus-east")
    assert p_main not in c.plans                       # 当前领地看不到主总线的计划
    p_east = c.plan_production("iron-gear-wheel", 1.0, reuse=False, mine=False)["id"]
    assert p_east != p_main                            # 不重号
    assert c.find_plan(p_main) is not None and c.find_plan(p_main).district_id == "bus-main"
    assert isinstance(c.ghost_status(p_main), dict)     # 不再报“没有计划”
    c.switch_district("bus-main")
    assert p_east not in c.plans and c.find_plan(p_east).district_id == "bus-east"
    shown = [row[0] for row in c.get_factory_dashboard().get("plans") or []]
    assert p_main in shown and p_east in shown          # 仪表盘列出全部领地没建完的计划
    assert c.find_plan("p999") is None
    with pytest.raises(Exception, match="没有计划 p999"):
        c.ghost_status("p999")


def test_smelting_for_starved_west_lane_is_built_off_bus_and_linked_to_lane_head(tmp_path: Path) -> None:
    """总线车道往东流：西端外部来料的铁板车道上已有齿轮产线在取料、却没人送料时，补冶炼不能排在东头槽位
    （板子顺着车道往东流走，喂不到上游的取料口；对比实验 2026-11-27 绿瓶 0 产出），要建在总线西端外接到车道头。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate"])
    gear = c.build_production_module("iron-gear-wheel", 1.0, build_mode="instant")
    assert gear["ok"], gear
    st = c.bm.state
    goal = (st.x0 - 1, st.geom.lane_row(0))
    tgt = c.head_feed_target("iron-plate")
    assert tgt is not None and tgt["lane"] == 0 and tgt["goal"] == goal and tgt["taps"] >= 1

    out = c.build_smelting_line("iron-ore", 0.25, build_mode="instant")
    assert out["ok"], out
    hf = out["head_feed"]
    assert hf["connected"] and hf["lane"] == 0 and hf["west_port"] == list(goal), hf
    st = c.bm.state
    assert [m.kind for m in st.detached] == ["smelting"]
    assert not any(m.kind == "smelting" for m in st.modules)          # 没占东头槽位
    rec = next(r for k, r in c.supplier.recs.items() if k.startswith("head:"))
    end = next(e for e in rec.entities if e.tile == goal)
    assert end.d == E                                                 # 最后一节朝东接进车道
    assert any(x <= st.x0 - 1 for x, _ in (e.tile for e in st.detached[0].entities))   # 建在总线西端外
    assert c.head_feed_target("iron-plate") is None                   # 西端口已记为接通
    assert any(f"{hf['lane']}" in w and "车道头" in w for w in out["warnings"])

    again = c.build_smelting_line("iron-ore", 0.25, build_mode="instant")   # 车道头已有人送：照旧放东头槽位
    assert again["ok"] and "head_feed" not in again
    assert any(m.kind == "smelting" for m in c.bm.state.modules)


def test_smelting_without_waiting_consumers_still_uses_bus_slot(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate"])
    assert c.head_feed_target("iron-plate") is None    # 车道上还没有取料口
    out = c.build_smelting_line("iron-ore", 0.25, build_mode="instant")
    assert out["ok"] and "head_feed" not in out and not c.bm.state.detached


def test_second_head_feeder_avoids_first_one_not_yet_built(tmp_path: Path) -> None:
    """角色施工：第一座车道头冶炼只是提交了任务、地图上还没有，第二座选址也要避开它
    （实机 2026-11-27：铜冶炼 8 个候选位全压在刚规划的铁冶炼上，离线校验全部失败）。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate"])
    assert c.build_production_module("iron-gear-wheel", 1.0, build_mode="instant")["ok"]
    assert c.build_production_module("copper-cable", 1.0, build_mode="instant")["ok"]
    fe = c.build_smelting_line("iron-ore", 0.25, build_mode="character")
    assert fe["ok"] and fe["head_feed"]["connected"], fe
    cu = c.build_smelting_line("copper-ore", 0.1, build_mode="character")
    assert cu["ok"] and cu["head_feed"]["connected"], cu
    st = c.bm.state
    tiles = [{t for e in m.entities for t in e.tiles()} for m in st.detached]
    assert len(tiles) == 2 and not (tiles[0] & tiles[1])
    belts = [{t for e in r.entities for t in e.tiles()} for k, r in c.supplier.recs.items() if k.startswith("head:")]
    assert len(belts) == 2 and not (belts[0] & tiles[1]) and not (belts[1] & tiles[0])


def test_bus_mall_plans_stock_chests_and_reports_their_positions(tmp_path: Path) -> None:
    """总线建材街：建材产线成品进铁箱（不是机器人的被动供货箱），建好后能按物品查到成品箱坐标；不重复规划。"""
    from server.core.utils import CommandError

    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate"], supply={"iron-plate": 15.0, "copper-plate": 15.0})
    out = c.plan_bus_mall(items=["transport-belt", "inserter", "small-electric-pole"], measure=False)
    assert set(out["mall_items"]) == {"transport-belt", "inserter"}          # 小电线杆要木头，不进建材街
    assert any("小电线杆" in w or "small-electric-pole" in w for w in out["warnings"])
    pid = out["id"]
    dep = next(s for s in c.find_plan(pid).steps if s.kind == "depot")
    assert dep.params["chest"] == "iron-chest" and dep.params["mall"] is True
    with pytest.raises(CommandError, match="已经有建材街计划"):
        c.plan_bus_mall(measure=False)
    r = c.execute_plan(pid, build_mode="instant")
    assert not r["left"], r
    stock = c.mall_stock()
    assert set(stock) == {"transport-belt", "inserter"}
    c.switch_district(out["district"])                    # 整条建材街在单独开的领地里
    chests = {(e.x + 0.5, e.y + 0.5) for m in c.bm.state.modules if m.kind == "depot" for e in m.entities
              if e.name == "iron-chest"}
    assert {p for v in stock.values() for p in v} == chests


def _mark_west_fed(c: Any, district: str, item: str, lane: int) -> None:
    """测试里 init_main_bus 的车道是“西端外部来料”且西端口未接：记为已接（有人在送料），它才能当跨领地接带的料源。"""
    from server.world import WorldTransaction

    c.store.commit(WorldTransaction(description="test:fed",
                                    connect_ports={f"dist:{district}:west:in:{item}:{lane}": "test-feed"}),
                   surface="nauvis")


def test_starved_west_lane_in_new_district_is_linked_from_other_district_lane_end(tmp_path: Path) -> None:
    """溢出到新领地的板子车道没人送料：supply_ports 从别的领地同物品公用车道东端拉带接到车道头
    （以前只写了“待 L6 跨领地物流接入”，从没实现；对比实验 2026-11-27 绿瓶区因此 0 产出）。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    _mark_west_fed(c, "bus-main", "iron-plate", 0)
    main = c.bm.state
    main_row = main.geom.lane_row(0)
    c.create_bus("east", 260, 0, ["iron-plate"])
    c.switch_district("bus-east")
    c.bm.state.lanes[0].supply = 15.0     # 溢出时新领地车道按满载记账（add_lane(supply=cap)），规划器就不补冶炼
    c._save()
    brief = c.plan_production("iron-gear-wheel", 1.0, reuse=True, mine=False, measure=False)
    assert not c.execute_plan(brief["id"], build_mode="instant")["left"]
    east = c.bm.state
    goal = (east.x0 - 1, east.geom.lane_row(0))
    assert [t["lane"] for t in c.starved_lanes(district_id="bus-east")] == [0]
    src = c.lane_sources("iron-plate", exclude_district="bus-east")
    assert src and src[0]["district_id"] == "bus-main" and src[0]["start"][1] == main_row

    out = c.supply_plan_ports(brief["id"], build_mode="instant")
    link = out["lane_links"][0]
    assert link["connected"] and link["west_port"] == list(goal) and "bus-main" in link["from"], link
    rec = next(r for k, r in c.supplier.recs.items() if k.startswith("xlane:"))
    assert rec.entities[0].tile == src[0]["start"]                    # 从主总线车道末端东边一格起
    assert next(e for e in rec.entities if e.tile == goal).d == E      # 朝东接进新领地车道头
    assert c.starved_lanes(district_id="bus-east") == []              # 西端口记为已接
    assert c.active_district_id == "bus-east"


def test_seed_mall_first_then_full_mall_takes_its_belts_from_seed_chests(tmp_path: Path) -> None:
    """用户定 2026-11-28：先建小种子街（只造传送带和机械臂，普通机械臂），建好后再规划完整建材街；
    两期是两份计划，成品箱汇总在一起，完整建材街的施工就从种子街取传送带和机械臂。"""
    from server.core.utils import CommandError

    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate"], supply={"iron-plate": 15.0, "copper-plate": 15.0})
    seed = c.plan_bus_mall(seed=True, measure=False)
    assert set(seed["mall_items"]) == {"transport-belt", "inserter"}
    assert seed["mall_items"]["transport-belt"]["stacks"] >= 8                 # 种子街多存带
    sp = c.plans[seed["id"]]
    assert sp.product == "mall:bus:seed"
    used = {e for s in sp.steps for e in (s.bom or {})}
    assert "fast-inserter" not in used                                         # 用普通机械臂，手搓省料
    with pytest.raises(CommandError, match="已经有种子建材街计划"):
        c.plan_bus_mall(seed=True, measure=False)
    assert not c.execute_plan(seed["id"], build_mode="instant")["left"]
    assert set(c.mall_stock()) == {"transport-belt", "inserter"}

    items = ["transport-belt", "inserter", "underground-belt", "electric-mining-drill", "assembling-machine-1"]
    full = c.plan_bus_mall(items=items, mine=False, measure=False)          # 种子街在，不再提示先建种子街
    assert c.find_plan(full["id"]).product == "mall:bus"
    assert not any("tier='bus_seed'" in w for w in full["warnings"])
    assert not c.execute_plan(full["id"], build_mode="instant")["left"]
    stock = c.mall_stock()
    assert len(stock["transport-belt"]) == 2 and "electric-mining-drill" in stock   # 两期的成品箱汇总


def test_full_mall_without_any_mall_suggests_seed_first(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate"], supply={"iron-plate": 15.0, "copper-plate": 15.0})
    out = c.plan_bus_mall(measure=False)
    assert any("tier='bus_seed'" in w for w in out["warnings"])


def test_supply_ports_feeds_starved_lanes_in_other_district_than_plan_records(tmp_path: Path) -> None:
    """计划记的领地是主总线、施工时溢出到新领地：supply_ports 仍要接新领地的缺料车道，并切回原领地。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    _mark_west_fed(c, "bus-main", "iron-plate", 0)
    c.create_bus("east", 260, 0, ["iron-plate"])
    c.switch_district("bus-east")
    c.bm.state.lanes[0].supply = 15.0
    c._save()
    assert c.build_production_module("iron-gear-wheel", 1.0, build_mode="instant")["ok"]
    c.switch_district("bus-main")
    links = c.feed_starved_lanes(build_mode="instant")
    assert [(lk["district"], lk["connected"]) for lk in links] == [("bus-east", True)], links
    assert c.active_district_id == "bus-main" and c.starved_lanes() == []


def test_mall_and_production_duplicate_guards_see_plans_in_other_districts(tmp_path: Path) -> None:
    """已建完的种子街计划在别的领地：换领地后再规划种子街要被拦住（实机 2026-11-28 重复开了 p12）；
    同产物生产计划在别的领地也要被拦住。"""
    from server.core.utils import CommandError
    from server.interface.tools import DEFAULT_REGISTRY

    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate"], supply={"iron-plate": 15.0, "copper-plate": 15.0})
    seed = c.plan_bus_mall(seed=True, measure=False)
    assert not c.execute_plan(seed["id"], build_mode="instant")["left"]
    gear = c.plan_production("iron-gear-wheel", 1.0, mine=False, measure=False)
    c.create_bus("east", 260, 0, ["iron-plate"])
    c.switch_district("bus-east")
    assert seed["id"] not in c.plans and seed["id"] in c.all_plans()
    with pytest.raises(CommandError, match="已经有种子建材街计划"):
        c.plan_bus_mall(seed=True, measure=False)
    with pytest.raises(CommandError, match=f"已有同产物计划：{gear['id']}"):
        DEFAULT_REGISTRY.dispatch(c, "plan_factory", {"goal_type": "production",
                                                      "spec": {"product": "iron-gear-wheel", "rate": 1.0}})



def test_mall_stock_includes_seed_workshop_output_chests(tmp_path: Path) -> None:
    from server.execution.bootstrap import BOOTSTRAP_DATA_KEY
    from server.world import WorldTransaction

    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate"])
    c.store.commit(WorldTransaction(description="t", district_data_updates={
        BOOTSTRAP_DATA_KEY: {"mall_out_pos": {"transport-belt": [-30.5, 66.5], "inserter": [-26.5, 66.5]}}}),
        surface="nauvis")
    stock = c.mall_stock()
    assert stock["transport-belt"] == [(-30.5, 66.5)] and stock["inserter"] == [(-26.5, 66.5)]


def test_lane_link_source_is_chosen_by_measured_flow_not_book(tmp_path: Path) -> None:
    """实机 2026-11-28：bus-2 铁板车道账面 1.56/s、近，但一台出铁板的机器都没有；主总线车道远、实测堵着大量铁板。
    要按实测选源，实测为 0 的不接。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    c.create_bus("east", 260, 0, ["iron-plate"])
    c.switch_district("bus-east")
    c.bm.state.lanes[0].supply = 15.0
    c._save()
    assert c.build_production_module("iron-gear-wheel", 1.0, build_mode="instant")["ok"]
    near = {"district_id": "bus-near", "lane": 0, "spare": 1.56, "start": (250, -1), "bound_x1": None}
    far = {"district_id": "bus-main", "lane": 3, "spare": 14.0, "start": (100, -40), "bound_x1": None}
    c.engine.lane_sources = lambda item, exclude_district: [dict(near), dict(far)]  # type: ignore[method-assign]
    picked: list[tuple[int, int]] = []
    c.engine.link_to_lane_head = lambda lane, start, d, item, sid, mode=None, prefix=None: (  # type: ignore
        picked.append(start) or {"connected": True})
    c.engine._real_lane_spare = lambda dids: {("bus-near", 0): 0.0, ("bus-main", 3): 9.0}  # type: ignore
    links = c.feed_starved_lanes(build_mode="instant")
    assert picked == [(100, -40)] and "实测余量 9" in links[0]["from"], links
    picked.clear()
    c.engine._real_lane_spare = lambda dids: {}  # type: ignore   # 都测不了：按账面，近的够用就选近的
    c.engine.starved_lanes = lambda item=None, district_id=None: [  # type: ignore
        {"district_id": "bus-east", "lane": 0, "item": "iron-plate", "goal": (259, -1), "port_id": "x", "taps": 1,
         "demand": 1.0, "active": True}]
    c.feed_starved_lanes(build_mode="instant")
    assert picked == [(250, -1)]


def test_unfed_west_lane_of_another_new_district_is_not_a_source(tmp_path: Path) -> None:
    """两个新领地的西端车道都没人送料、账面都按满载记：不能互相当料源（会接成环，谁都没料）。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["copper-plate"])
    for name, x in (("east", 260), ("far", 520)):
        c.create_bus(name, x, 0, ["iron-plate"])
        c.switch_district(f"bus-{name}")
        c.bm.state.lanes[0].supply = 15.0
        c._save()
    c.switch_district("bus-east")
    assert c.build_production_module("iron-gear-wheel", 1.0, build_mode="instant")["ok"]
    assert c.lane_sources("iron-plate", exclude_district="bus-east") == []
    assert c.feed_starved_lanes(build_mode="instant")[0]["connected"] is False


def test_lane_source_skipped_when_straight_run_to_district_edge_is_occupied(tmp_path: Path, monkeypatch: Any) -> None:
    """截短车道末端以东那一行留给别的支路从地面穿过：直铺段要压到东西就跳过这个源，不要连试三次必然失败。"""
    from server.geometry import bus_layout
    from server.geometry.templates.base import make as mk_ent

    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    _mark_west_fed(c, "bus-main", "iron-plate", 0)
    src = c.lane_sources("iron-plate", exclude_district="bus-x")
    assert src, src
    sx, row = src[0]["start"]
    orig = bus_layout.BusManager.full_layout

    def blocked(self: Any, st: Any = None, full: bool = False) -> Any:
        lay = orig(self, st, full)
        lay.entities.append(mk_ent(c.data, "transport-belt", sx + 5, row, 8))   # 别的产线的南北向支路
        return lay

    monkeypatch.setattr(bus_layout.BusManager, "full_layout", blocked)
    assert c.lane_sources("iron-plate", exclude_district="bus-x") == []


def test_failed_head_feed_link_is_retried_not_duplicated(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate"])
    assert c.build_production_module("iron-gear-wheel", 1.0, build_mode="instant")["ok"]
    real_link = c.engine.link_to_lane_head
    c.engine.link_to_lane_head = lambda *a, **k: {"connected": False, "reason": "预检冲突 3 处"}  # type: ignore
    first = c.build_smelting_line("iron-ore", 0.25, build_mode="instant")
    assert first["ok"] and first["head_feed"]["connected"] is False
    c.engine.link_to_lane_head = real_link  # type: ignore[method-assign]
    again = c.build_smelting_line("iron-ore", 0.25, build_mode="instant")
    assert again.get("retried_head_feed") and again["head_feed"]["connected"], again
    assert [m.kind for m in c.bm.state.detached] == ["smelting"]          # 没有第二座
    assert c.head_feed_target("iron-plate") is None


def test_find_plan_defaults_old_plans_without_district_to_main_bus(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate"])
    pid = c.plan_production("iron-gear-wheel", 1.0, mine=False, measure=False)["id"]
    plan = c.plans.pop(pid)
    plan.district_id = ""
    c.store.save_plan(plan, surface="nauvis")
    c.create_bus("east", 260, 0, ["iron-plate"])
    c.switch_district("bus-east")
    assert c.find_plan(pid).district_id == "bus-main"


def test_manual_mining_runs_in_nearest_bus_district_and_switches_back(tmp_path: Path) -> None:
    """手动给某个口接采矿：在离口最近的总线领地里做（接电锚点用那条总线的杆子），做完切回原领地。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate"])
    c.create_bus("east", 260, 0, ["iron-plate"])
    c.switch_district("bus-main")
    seen: list[str] = []
    c.engine._build_mining_here = lambda items, rate, x, y, d, mode: (  # type: ignore[method-assign]
        seen.append(c.active_district_id) or {"ok": True})
    out = c.build_mining(["iron-ore"], 1.0, 300, 40, "N")
    assert seen == ["bus-east"] and out["district"] == "bus-east" and c.active_district_id == "bus-main"
    c.build_mining(["iron-ore"], 1.0, 10, 40, "N")
    assert seen[-1] == "bus-main"


def test_full_mall_is_planned_in_its_own_wide_district(tmp_path: Path) -> None:
    """完整建材街比默认领地宽，施工途中溢出会把成品箱和产线拆到两个领地（实机 2026-11-28 bus-4 / bus-5）：
    规划时单独开一个宽领地，整条街（含冶炼）在里面规划，计划记那个领地，规划完切回原领地。"""
    from server.execution.planning_coord import MALL_DISTRICT_WIDTH

    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate"], supply={"iron-plate": 15.0, "copper-plate": 15.0})
    out = c.plan_bus_mall(items=["transport-belt", "inserter"], mine=False, measure=False)
    did = out["district"]
    assert did != "bus-main" and c.active_district_id == "bus-main"
    plan = c.find_plan(out["id"])
    assert plan.district_id == did
    b = c.store.snapshot().spatial.districts[did].bounds
    assert b.x1 - b.x0 >= MALL_DISTRICT_WIDTH
    assert any("单独开的领地" in w for w in out["warnings"])


def test_mall_prefers_linking_main_grid_over_new_power_station(tmp_path: Path, monkeypatch: Any) -> None:
    """新领地没接电网，规划器会自建电站（锅炉/蒸汽机只能手搓，还要采煤线）；主电网余量够就换成末尾一步拉电线杆接过来。"""
    from server.execution import planning_coord as pc
    from server.planning import Plan, PlanStep

    c, g = make(tmp_path)
    plan = Plan(id="p9", product="mall:bus", rate=0.0, tiers={}, steps=[
        PlanStep(id="s1-power", kind="power", title="电站", params={"boilers": 2}),
        PlanStep(id="s2-mine-power", kind="mining", title="采煤", params={"for": "s1-power"}, needs=["s1-power"]),
        PlanStep(id="s3-gear", kind="module", title="齿轮", needs=["s1-power"]),
    ])
    monkeypatch.setattr(pc, "power_capacity_w", lambda budget, data: 20e6)
    c.planning_coord._power_budget = lambda: {"use_w": 5e6}  # type: ignore[method-assign]
    note = c.planning_coord._prefer_grid_link(plan)
    assert "不另建电站" in note
    assert [s.id for s in plan.steps] == ["s3-gear", "link-grid"] and plan.steps[0].needs == []
    assert plan.steps[-1].params["mode"] == "link"
    # 余量不够：照旧建电站
    plan2 = Plan(id="p10", product="mall:bus", rate=0.0, tiers={}, steps=[
        PlanStep(id="s1-power", kind="power", title="电站", params={"boilers": 5})])
    c.planning_coord._power_budget = lambda: {"use_w": 14e6}  # type: ignore[method-assign]
    assert c.planning_coord._prefer_grid_link(plan2) == "" and plan2.steps[0].kind == "power"

    calls: list[float] = []
    c.engine.rt.link_power_grids = lambda build_mode=None, max_gap=128.0: (  # type: ignore[attr-defined]
        calls.append(max_gap) or {"links": [{"from_net": 3, "to_net": 1, "poles": 9, "accepted": True}]})
    step = plan.steps[-1]
    out = c.engine._exec_step(step, "instant", plan)
    assert out["ok"] and step.status == "submitted" and calls == [400.0]


def test_mall_site_needing_cliff_explosives_is_skipped(tmp_path: Path, monkeypatch: Any) -> None:
    """新领地要先炸悬崖、炸药没研究：整条建材街卡在第一步（实机 2026-11-28）。换地方重开，最多试 MALL_SITE_TRIES 次。"""
    from server.execution import planning_coord as pc
    from server.planning import PlanStep

    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate"], supply={"iron-plate": 15.0, "copper-plate": 15.0})
    n = {"k": 0}

    def fake_terrain(ctx: Any, plan: Any) -> None:
        n["k"] += 1
        if n["k"] <= 2:
            plan.steps.insert(0, PlanStep(id="terrain", kind="terrain", title="炸悬崖", params={}))
            plan.steps[0].status = "waiting_research"

    monkeypatch.setattr(pc, "add_terrain_step", fake_terrain)
    out = c.plan_bus_mall(items=["transport-belt"], mine=False, measure=False)
    plan = c.find_plan(out["id"])
    assert n["k"] == 3 and not any(s.kind == "terrain" for s in plan.steps)
    assert any("弃用" in w for w in out["warnings"]) and c.active_district_id == "bus-main"
    assert plan.district_id == out["district"]


def test_mining_route_keeps_sibling_port_side_tiles_free(tmp_path: Path) -> None:
    """先接 in_a 的采矿带不能压 in_b 的侧插格（实机 2026-11-28 三次“终点 (x-1, y) 不能放传送带”）。"""
    from server.logistics.mining import SupplyError

    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate"])
    assert c.build_production_module("iron-gear-wheel", 1.0, build_mode="instant")["ok"]
    out = c.build_smelting_line("iron-ore", 0.25, build_mode="instant")       # 车道头冶炼：外放、两个混合进料口
    ports = {e["port"]: e for e in out["external"] if e["port"] in ("in_a", "in_b")}
    a, b = tuple(ports["in_a"]["at"]), tuple(ports["in_b"]["at"])
    keep = c.engine._port_keep_tiles(a)
    assert b in keep and (b[0] - 1, b[1]) in keep and (b[0] + 1, b[1]) in keep and a not in keep
    seen: list[set[Any]] = []

    def capture(belt: str, start: Any, d_in: int, goal: Any, goal_dir: int, planned: Any, avoid: set[Any],
                *args: Any, **kw: Any) -> Any:
        seen.append(set(avoid))
        raise SupplyError("停在这里")

    c.supplier.route = capture  # type: ignore[method-assign]
    try:
        c.engine._build_mining_here(["iron-ore", "coal"], 1.0, a[0], a[1], N, "instant")
    except Exception:  # noqa: BLE001 - 只看寻路时的避让集合
        pass
    assert seen and all({b, (b[0] - 1, b[1]), (b[0] + 1, b[1])} <= s for s in seen)


def test_remote_lane_supply_counts_measured_spare_of_other_districts_except_plates(tmp_path: Path) -> None:
    """别的领地公用车道上实测有余量的中间品/科技包进复用清单；板子不跨领地复用（本地冶炼更划算）。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    assert c.build_production_module("iron-gear-wheel", 1.0, build_mode="instant")["ok"]
    gear_lane = next(ln.index for ln in c.bm.state.lanes if ln.item == "iron-gear-wheel")
    c.create_bus("east", 260, 0, ["iron-plate"])
    c.switch_district("bus-east")
    c.engine._real_lane_spare = lambda dids: {("bus-main", gear_lane): 2.0, ("bus-main", 0): 9.0}  # type: ignore
    out, notes = c.planning_coord._remote_lane_supply()
    assert out == {"iron-gear-wheel": 2.0}
    assert any("bus-main" in n and "supply_ports" in n for n in notes)


def test_research_plan_takes_packs_from_reuse_as_external_lanes() -> None:
    """复用清单里有红瓶：研究中心链的红瓶走西端外部来料车道，不另建红瓶产线。"""
    from server.geometry.bus_layout import BusManager
    from server.planning import PlanContext, Planner
    from server.rules.tech import TechState

    bm = BusManager.create(0, 0, ["iron-plate", "copper-plate"], supply={"iron-plate": 15, "copper-plate": 15}, data=D)
    ctx = PlanContext(data=D, tech=TechState.everything(), bus=bm.state, mine=False,
                      reuse={"automation-science-pack": 1.0})
    plan = Planner(ctx).plan_research({"automation-science-pack": 0.1, "logistic-science-pack": 0.1}, 2)
    ext = [s.item for s in plan.steps if s.kind == "external_lane"]
    assert ext == ["automation-science-pack"]
    assert not any(s.item == "automation-science-pack" and s.kind == "module" for s in plan.steps)
    assert any(s.item == "logistic-science-pack" and s.kind != "external_lane" for s in plan.steps)
