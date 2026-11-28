"""送料带钻过总线：在产线之间的空隙开穿越口（竖向地下带逐组跳过车道、一跳越过走廊、组间空行一串电线杆）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.execution.runtime import FactoryRuntime as Commander
from server.geometry.templates.base import BELTS, UNDERGROUNDS, Layout, S, check_power, underground_pairs
from server.geometry.templates.bus_tap import GROUP
from tests.test_commander import FakeGame, make


def _bus_with_modules(tmp_path: Path, belt: str | None = None) -> tuple[Commander, FakeGame]:
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [], belt=belt)
    for prod, rate in [("automation-science-pack", 0.5), ("electronic-circuit", 0.5)]:
        brief = c.plan_production(prod, rate, reuse=True)
        assert not c.execute_plan(brief["id"], build_mode="instant")["left"]
    return c, g


def test_crossing_structure_pairs_and_power(tmp_path: Path) -> None:
    c, _ = _bus_with_modules(tmp_path)
    bm = c._need_bus()
    cands = bm.cross_candidates()
    assert cands and all(not any(m.x <= x < m.x + m.width for m in bm.state.modules) for x in cands)
    rec = next(r for r in (bm.plan_crossing(x, "t") for x in cands) if r is not None)
    st = bm.state.model_copy(deep=True)
    st.crossings.append(rec)
    lay = bm.full_layout(st)
    assert not lay.collisions()
    assert not underground_pairs(lay, c.data)[1]
    groups = (len(st.lanes) - 1) // GROUP + 1
    ugs = [e for e in rec.entities if e.name in UNDERGROUNDS]
    assert len(ugs) == 2 * groups + 2 and all(e.d == S and e.x == rec.col for e in ugs)
    # 北端直带、南端出口都在总线禁区外；北端电线杆经组间空行的杆子接到走廊主干上
    assert rec.top[1] < st.geom.north_edge(len(st.lanes)) - 2 and rec.exit[1] > st.geom.slot_y
    assert check_power(lay, c.data).ok
    assert bm.validate(st).ok
    # 只是试排，状态不变
    assert bm.state.crossings == []


def test_new_lane_group_opens_window_at_crossing(tmp_path: Path) -> None:
    c, _ = _bus_with_modules(tmp_path)
    bm = c._need_bus()
    rec = next(r for r in (bm.plan_crossing(x, "t") for x in bm.cross_candidates()) if r is not None)
    bm.commit_crossing(rec)
    n0 = len(bm.state.lanes)
    k = 0
    while len(bm.state.lanes) // GROUP <= rec.groups:          # 加满到出现新的一组
        bm.add_lane(f"test-item-{k}", 1.0)
        k += 1
    assert len(bm.state.lanes) > n0 and bm.validate().ok
    g = bm.state.geom
    new = [ln for ln in bm.state.lanes if ln.index // GROUP >= rec.groups]
    # 新总线的公用车道截短（没取料口时只有起点一格）；以后延过穿越列时按铺到尽头的几何走，查的是那份
    assert bm.state.trim_shared
    ents = bm.bus_entities(full=True)
    for ln in new:
        y = g.lane_row(ln.index)
        at = {e.x: e for e in ents if e.y == y and e.role == "bus-lane"}
        assert rec.col not in at
        assert at[rec.col - 1].ug == "input" and at[rec.col + 1].ug == "output"
    # 穿越口的北端直带正好从新车道的窗口里过
    stub = {e.tile for e in rec.entities if e.name in BELTS}
    assert {(rec.col, g.lane_row(ln.index)) for ln in new} <= stub


@pytest.mark.parametrize("belt", [None, "transport-belt"])
def test_mine_north_of_bus_crosses_it(tmp_path: Path, belt: str | None) -> None:
    """公理设计固定边界：矿只在总线北侧、口在南侧时，L6 严禁向总线内部开穿越孔，
    改为沿固定边界领地外缘走廊绕行送达并登记 CorridorLease 与 AssetLedger。"""
    c, g = _bus_with_modules(tmp_path, belt)
    bm = c._need_bus()
    st = bm.state
    north = st.geom.north_edge(len(st.lanes))
    mods = sorted(st.modules, key=lambda m: m.x)
    a, b = mods[len(mods) // 2 - 1], mods[len(mods) // 2]
    col = a.x + a.width + 1
    g.ores["iron-ore"] = (col - 20, north - 70, col + 20, north - 40)
    g.extra_ores = []
    target = (col, st.geom.slot_y + 3)
    res = c.build_mining(["iron-ore"], 0.5, target[0], target[1], "S", build_mode="instant")
    assert res["ok"], res
    leg = res["mines"][0]
    assert "cross" not in leg, leg
    assert bm.state.crossings == []
    assert bm.validate().ok
    # 施工的实体互不重叠，和总线也不重叠
    tiles = [t for lb, e in g.built for t in g.footprint(e)]
    assert len(tiles) == len(set(tiles))
    rec = c.supplier.recs[next(iter(k for k in c.supplier.recs if k.startswith("manual:")))]
    lay = Layout(entities=bm.full_layout().entities + list(rec.entities))
    assert not lay.collisions() and not underground_pairs(lay, c.data)[1]
    # 采矿机接上电：北侧那一串杆子连到总线主干
    assert check_power(lay, c.data).ok
    # WorldStore 记录外部走廊租约与 AI 资产归属
    snap = c.store.snapshot("nauvis")
    assert any(cor.kind == "belt_trunk" for cor in snap.spatial.corridors.values())
    assert snap.assets.assets
    # 之后再加产线：零碰撞且总线校验通过
    brief = c.plan_production("iron-gear-wheel", 0.5, reuse=True)
    assert not c.execute_plan(brief["id"], build_mode="instant")["left"]
    assert bm.validate().ok


def test_estimator_sees_crossing_gap(tmp_path: Path) -> None:
    """固定边界领地禁止外部带穿越内部：估带长正确计入绕行固定领地外缘的真实距离。"""
    c, _ = _bus_with_modules(tmp_path)
    bm = c._need_bus()
    st = bm.state
    north = st.geom.north_edge(len(st.lanes))
    col = bm.cross_candidates()[len(bm.cross_candidates()) // 2]
    goal = (col, st.geom.slot_y + 3)
    est = c.supplier._belt_estimator(goal, [(col - 10, north - 40, col + 10, north - 30)])
    direct = abs(goal[1] - (north - 30))
    assert est((col, north - 30)) > direct + 20


def test_military_with_stone_north_of_bus(tmp_path: Path) -> None:
    """军事瓶从零：石头只在总线北侧时，石砖冶炼的石头腿沿固定领地外缘送达且绝不向总线打洞，整套零碰撞建得出来。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    g.ores["stone"] = (140, -90, 200, -50)
    brief = c.plan_production("military-science-pack", 0.1, reuse=False)
    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], [r for r in res["results"] if not r.get("ok", True)]
    bm = c._need_bus()
    assert bm.state.crossings == [] and bm.validate().ok
    stone = [m for r in c.supplier.recs.values() for m in r.mines if m.get("item") == "stone"]
    assert stone and all("cross" not in m for m in stone), stone
    tiles = [t for lb, e in g.built for t in g.footprint(e)]
    assert len(tiles) == len(set(tiles))
    snap = c.store.snapshot("nauvis")
    assert any(cor.kind == "belt_trunk" for cor in snap.spatial.corridors.values())


def test_crossing_stub_reaches_past_lane_reserve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """L6 固定边界与 L4 穿越几何解耦：
    1) L6 build_mining 的禁区北沿锁定为 L3 固定边界 bounds.y0，不受 L8 lane_reserve 扰动，不向总线打洞；
    2) L4 BusManager 自身对旧存档预留长 stub 的穿越口几何与后续 12 条新车道扩容仍保持零碰撞兼容。"""
    c, g = _bus_with_modules(tmp_path)
    bm = c._need_bus()
    st = bm.state
    lease = c.store.snapshot("nauvis").spatial.districts["bus-main"]
    monkeypatch.setattr(Commander, "lane_reserve", property(lambda self: 12))
    north_res = c.supplier.keepout()[2][1]
    assert north_res == lease.bounds.y0
    mods = sorted(st.modules, key=lambda m: m.x)
    a = mods[len(mods) // 2 - 1]
    col = a.x + a.width + 1
    g.ores["iron-ore"] = (col - 20, north_res - 60, col + 20, north_res - 30)
    g.extra_ores = []
    res = c.build_mining(["iron-ore"], 0.5, col, st.geom.slot_y + 3, "S", build_mode="instant")
    assert res["ok"], res
    assert "cross" not in res["mines"][0], res
    assert bm.state.crossings == []
    # L4 离线几何：旧存档长 stub 穿越口与后续 12 条新车道无碰撞
    rec = bm.plan_crossing(col, "legacy-stub", stub=GROUP * 6)
    assert rec is not None
    bm.commit_crossing(rec)
    for k in range(12):
        bm.add_lane(f"test-item-{k}", 1.0)
    assert bm.validate().ok
    lay = bm.full_layout()
    assert not lay.collisions()
    gm = bm.state.geom
    tiles = {(rec.col, gm.lane_row(ln.index)) for ln in bm.state.lanes if ln.index // GROUP >= rec.groups}
    assert tiles <= {(e.x, e.y) for e in rec.entities if e.name in BELTS}


def test_cross_skips_columns_with_taken_top(tmp_path: Path) -> None:
    """公理设计解耦守卫：L6 Supplier 不再暴露 route_cross / commit_crossing 穿孔入口，
    面对北侧受阻格时通过 route_smart 沿固定边界外缘绕行且不修改 bm.state.crossings。"""
    c, g = _bus_with_modules(tmp_path, None)
    assert not hasattr(c.supplier, "route_cross")
    assert not hasattr(c.supplier, "needs_cross")
    bm = c._need_bus()
    st = bm.state
    lease = c.store.snapshot("nauvis").spatial.districts["bus-main"]
    mods = sorted(st.modules, key=lambda m: m.x)
    a = mods[len(mods) // 2 - 1]
    col = a.x + a.width + 1
    start, goal = (col, lease.bounds.y0 - 8), (col, st.geom.slot_y + 3)
    blocked_top = {(col, lease.bounds.y0 - 1), (col + 1, lease.bounds.y0 - 1), (col - 1, lease.bounds.y0 - 1)}
    path, cross = c.supplier.route_smart(st.belt, start, S, goal, S, [], blocked_top, cid="t1")
    assert cross is None
    assert path and not (blocked_top & {e.tile for e in path})
    assert bm.state.crossings == []
