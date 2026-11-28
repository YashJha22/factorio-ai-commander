"""定额放行（templates/meter.py place_quota）：补给站按件数要货，为它新建的产线放够定额就停，进料出料机械臂一起停；
只给这些产线供料的上游不装中间产物限速器；定额车道不给按产率规划的产线拿。"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from server.geometry.bus_layout import BusManager
from server.planning import BUS_KINDS, PlanContext, Planner, make_plan, module_layout
from server.geometry.templates.meter import LANE_TILE_ITEMS, WIRE, belt_trap
from server.geometry.templates.platform import ROBOT, STARTER_PACK, basic_platform, depot_bars
from tests.test_space_age import D, _tech


def _bill() -> dict[str, int]:
    return {**basic_platform(D).bill(D), STARTER_PACK: 1}


def _plan(counts: bool = True, **kw: Any):  # type: ignore[no-untyped-def]
    bill = _bill()
    cargo = {k: max(v / 3600, 1e-4) for k, v in bill.items()}
    ctx = PlanContext(data=D, tech=_tech(True), mine=False, belt="express-transport-belt", **kw)
    return bill, Planner(ctx).plan_depot(cargo, 10, depot_bars(bill), "p1", counts=bill if counts else None)


def _build(p, bm: BusManager | None = None) -> BusManager:  # type: ignore[no-untyped-def]
    from server.execution.runtime import FactoryRuntime as Commander
    bm = bm or BusManager.create(0, 0, [], belt="express-transport-belt", data=D)
    for st in p.steps:
        if st.kind in BUS_KINDS and st.kind != "refinery":
            ml = module_layout(st.kind, st.params, D)
            Commander._resolve_lane_refs(ml, p)
            st.module_id = f"{p.id}-{st.id}"
            bm.add_module(ml, st.module_id, st.kind)
    return bm


def test_depot_products_get_quota() -> None:
    """平台物料送补给站的产线写定额 = 清单件数（机器人 = robots）；起步包自己的地基专用线定额 = 起步包配方要的件数；
    不给件数时照旧按产率限速。"""
    bill, p = _plan()
    dep = next(st for st in p.steps if st.kind == "depot")
    keys = dep.params["_tap_keys"]
    q: dict[str, int] = {}
    for st in p.steps:
        if st.params.get("_quota") and st.params.get("_lane_key") == keys.get(st.item):
            q[st.item] = q.get(st.item, 0) + int(st.params["_quota"])   # type: ignore[index]
    for it, n in {**bill, ROBOT: 10}.items():
        if it in keys:
            assert q.get(it) == n, (it, q.get(it), n)
    sp = next(st for st in p.steps if st.item == STARTER_PACK and st.kind != "depot")
    r = D.recipes[STARTER_PACK]
    for ing in r.ingredients:
        k = (sp.params.get("_tap_keys") or {}).get(ing.name)
        if k:
            own = next(st for st in p.steps if st.params.get("_lane_key") == k)
            trap = belt_trap(module_layout(sp.kind, sp.params, D), ing.name, D)
            assert own.params.get("_quota") == ing.amount + trap, (ing.name, own.params.get("_quota"), trap)
    assert dep.params["limits"]["space-platform-foundation"] == bill["space-platform-foundation"]
    _, old = _plan(counts=False)
    assert not any(st.params.get("_quota") for st in old.steps)


def test_upstream_of_quota_lines_unmetered() -> None:
    """只给定额产线供料的上游产线不装中间产物限速器（按名义产率限速时一小时才送够一份清单）。"""
    _, p = _plan()
    quota = {st.id for st in p.steps if st.params.get("_quota")}
    users: dict[str, list[str]] = {}
    for st in p.steps:
        for it in st.inputs:
            users.setdefault(it, []).append(st.id)
    for st in p.steps:
        if st.params.get("_meter_rate") and not st.params.get("_quota") and st.kind != "depot" \
                and "lane" not in (st.params.get("_feed_to") or {}):
            us = users.get(st.item or "", [])
            assert not (us and all(u in quota for u in us)), st.id
    # 2026-11-24 实机拖慢起步包的处理器：只给小行星收集器和起步包吃，不再限速
    assert not any(st.params.get("_meter_rate") for st in p.steps if st.item == "processing-unit")
    _, old = _plan(counts=False)
    assert any(st.params.get("_meter_rate") for st in old.steps if not st.params.get("_to_end"))


def test_quota_installed_and_wired() -> None:
    """整份计划摆上总线：定额产线装判断+常量组合器（没有令牌桶），模块里所有机械臂一张红线网（中心距 ≤ 9），
    出料机械臂读手上的产物；汇入口账面按计划产率记；Mod 规格带 qt。"""
    bill, p = _plan()
    bm = _build(p)
    rep = bm.validate()
    assert rep.ok, (rep.collisions[:3], rep.power.unpowered[:3])
    mods = [m for m in bm.state.modules if isinstance(m.info.get("quota"), dict)]
    assert mods
    for m in mods:
        item = m.info["quota"]["item"]
        d = next(e for e in m.entities if e.quota is not None)
        q = d.quota
        assert q is not None and q.item == item
        assert not any(e.meter is not None for e in m.entities)
        gates, reads = bm.quota_inserters(m, item)
        assert {g.center() for g in gates} == set(q.gates) and {r.center() for r in reads} == set(q.reads)
        assert reads and set(q.reads) <= set(q.gates)
        nodes = {d.center(), tuple(m.info["quota"]["const"])} | set(q.gates)
        assert len(q.wires) == len(nodes) - 1
        seen = {d.center()}
        for a, b in q.wires:
            assert math.dist(a, b) <= WIRE + 1e-9 and a in seen
            seen.add(b)
        assert seen == nodes
        spec = d.to_spec()["qt"]
        assert spec["i"] == item and spec["g"] == q.grant  # type: ignore[index]
        fr = next(f for f in bm.state.feeds if f.module == m.id)
        assert fr.rate <= float(m.info.get("meter_rate") or fr.rate) + 1e-9
    n = sum(int(m.info["quota"]["grant"]) for m in mods if m.info["quota"]["item"] == "electric-furnace")
    assert n in (0, bill.get("electric-furnace", 0))


def test_rate_plans_skip_quota_lanes() -> None:
    """总线上的定额车道：按产率规划的产线不拿它（另建）；补给站计划拿它并记下要加的定额。"""
    bm = BusManager.create(0, 0, ["inserter"], supply={"inserter": 5.0}, data=D, belt="express-transport-belt")
    ln = bm.state.lanes[0]
    ln.quota = True
    p = make_plan(PlanContext(data=D, tech=_tech(True), bus=bm.state, mine=False, belt="express-transport-belt",
                              blocks=False), "fast-inserter", 0.5)
    assert any(st.item == "inserter" for st in p.steps)
    ln.quota = False
    p = make_plan(PlanContext(data=D, tech=_tech(True), bus=bm.state, mine=False, belt="express-transport-belt",
                              blocks=False), "fast-inserter", 0.5)
    assert not any(st.item == "inserter" for st in p.steps)
    ln.quota = True
    ctx = PlanContext(data=D, tech=_tech(True), bus=bm.state, mine=False, belt="express-transport-belt", blocks=False)
    dp = Planner(ctx).plan_depot({"inserter": 16 / 3600}, 0, {"inserter": 1}, "p2", counts={"inserter": 16})
    dep = next(st for st in dp.steps if st.kind == "depot")
    assert dep.params["_grants"] == {"0": 16}
    assert not any(st.item == "inserter" for st in dp.steps if st.kind != "depot")


def test_bus_keeps_quota_lanes_apart() -> None:
    """普通产线的产物不并进定额车道，取料口也不接定额车道（有别的车道时）。"""
    bm = BusManager.create(0, 0, ["iron-gear-wheel", "iron-gear-wheel"], supply={"iron-gear-wheel": 1.0},
                           data=D, belt="express-transport-belt")
    q, other = bm.state.lanes[0], bm.state.lanes[1]
    q.quota = True
    q.supply, other.supply = 0.1, 0.1
    p = make_plan(PlanContext(data=D, tech=_tech(True), bus=bm.state, mine=False, belt="express-transport-belt",
                              blocks=False, meter_mid=False), "inserter", 0.2)
    st = next(s for s in p.steps if s.item == "inserter")
    ml = module_layout(st.kind, st.params, D)
    bm.add_module(ml, "ins-1", st.kind)
    taps = [t for t in bm.state.taps if t.module == "ins-1" and bm.state.lanes[t.lane].item == "iron-gear-wheel"]
    assert taps and all(t.lane != q.index for t in taps)
    gp = make_plan(PlanContext(data=D, tech=_tech(True), mine=False, belt="express-transport-belt", blocks=False,
                               meter_mid=False), "iron-gear-wheel", 0.05)
    gs = next(s for s in gp.steps if s.item == "iron-gear-wheel")
    gm = module_layout(gs.kind, {k: v for k, v in gs.params.items() if not k.startswith("_")}, D)
    bm.add_module(gm, "gear-1", gs.kind)
    fr = next(f for f in bm.state.feeds if f.module == "gear-1")
    assert fr.lane != q.index


def test_commander_quota_add(tmp_path: Path) -> None:
    from tests.test_commander import make
    c, g = make(tmp_path)
    c.data = D
    bill, p = _plan()
    c.bm = _build(p)
    m = next(x for x in c.bm.state.modules if isinstance(x.info.get("quota"), dict))
    calls: list[tuple[str, dict[str, Any]]] = []
    orig = g.call

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "quota_add":
            calls.append((cmd, args or {}))
            return {"ok": True, "g": 99, "passed": 3}
        if cmd == "quota_status":
            calls.append((cmd, args or {}))
            return {"list": [{"ok": True, "g": 5, "passed": 2} for _ in (args or {})["list"]]}
        return orig(cmd, args)

    g.call = call                                # type: ignore[method-assign]
    g0 = int(m.info["quota"]["grant"])
    r = c.quota_add(m.id, 4)
    assert r["grant"] == g0 + 4 and calls[0][1]["n"] == 4 and calls[0][1]["c"] == m.info["quota"]["const"]
    qs = c.quotas()
    assert any(x["module"] == m.id and x["grant"] == g0 + 4 and x["passed"] == 2 for x in qs)


def test_depot_counts_items_into_chest() -> None:
    """补给站 limits：机械臂读箱子，件数 < n 才动（gate 指向箱子格）；没给的照旧只限格。"""
    from server.geometry.templates.platform import PROVIDER, DepotSpec, build_depot
    lay = build_depot(DepotSpec(items=["a", "b"], bars={"a": 1, "b": 1}, limits={"a": 7}), D)
    chests = sorted((e for e in lay.entities if e.name == PROVIDER), key=lambda e: e.x)
    arms = sorted((e for e in lay.entities if e.name == "inserter"), key=lambda e: e.x)
    assert arms[0].gate == (chests[0].x, chests[0].y, "a", 7) and arms[1].gate is None
    assert arms[0].to_spec()["g"] == [chests[0].x + 0.5, chests[0].y + 0.5, "a", 7]


def test_count_plan_opens_own_lanes() -> None:
    """总线上的旧车道实测被吃光：按件数要货的计划不并进旧车道补缺口（补进去的会被西边的大户吃掉），
    新产线另开车道、都不限速（2026-11-24 实机 p13：塑料、红电路、蓝电路、电池都并进旧车道、按 0.006/s 限速）。"""
    items = ["electronic-circuit", "advanced-circuit", "processing-unit", "steel-plate", "copper-plate", "iron-plate",
             "plastic-bar", "coal", "battery"]
    bm = BusManager.create(0, 0, items, supply={i: 1.0 for i in items}, data=D, belt="express-transport-belt")
    zero = {ln.index: 0.0 for ln in bm.state.lanes}
    bill = _bill()
    cargo = {k: max(v / 3600, 1e-4) for k, v in bill.items()}

    def plan(counts: bool):  # type: ignore[no-untyped-def]
        ctx = PlanContext(data=D, tech=_tech(True), bus=bm.state, mine=False, belt="express-transport-belt",
                          lane_spare=dict(zero))
        return Planner(ctx).plan_depot(cargo, 10, depot_bars(bill), "p1", counts=bill if counts else None)

    old = plan(False)
    assert any("lane" in (st.params.get("_feed_to") or {}) for st in old.steps)
    new = plan(True)
    assert not any("lane" in (st.params.get("_feed_to") or {}) for st in new.steps)
    metered = [st.id for st in new.steps if st.params.get("_meter_rate") and not st.params.get("_quota")]
    assert not metered, metered
    froms = [r for st in new.steps for r in (st.params.get("_tap_from") or {}).values()]
    assert not any("lane" in r for r in froms)


def test_wait_job_gone_is_finished(tmp_path: Path) -> None:
    """Mod 已经清掉的老任务（重做某一步时等它）：当作已结束，不中断执行（2026-11-24 实机：重建电站送煤时
    点火环节等电站当初的任务 372，查询报“找不到任务”整步失败）。"""
    import pytest

    from server.core.rcon_client import BridgeError
    from tests.test_commander import make
    c, g = make(tmp_path)
    orig = g.call

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "job_status":
            raise BridgeError(cmd, "__factorio_ai_bridge__/modules/builder.lua:805: 找不到任务 372", 0)
        return orig(cmd, args)

    g.call = call                                # type: ignore[method-assign]
    assert c._wait_job(372, 1.0)["state"] == "gone"

    def broken(cmd: str, args: dict[str, Any] | None = None) -> Any:
        raise BridgeError(cmd, "别的错误", 0)

    g.call = broken                              # type: ignore[method-assign]
    with pytest.raises(BridgeError):
        c._wait_job(372, 1.0)


def test_belt_trap_counts_dead_end_after_last_pickup() -> None:
    """起步包模块的地基输入带：长臂机械臂取料格之后还有 1 格到头，那一格停的货够不着（2026-11-24 实机差 4 块）；
    补给站的输入带最后一格就是取料格，没有死角。"""
    _, p = _plan()
    sp = next(st for st in p.steps if st.item == STARTER_PACK and st.kind != "depot")
    lay = module_layout(sp.kind, sp.params, D)
    assert belt_trap(lay, "space-platform-foundation", D) == LANE_TILE_ITEMS
    dep = next(st for st in p.steps if st.kind == "depot")
    dl = module_layout(dep.kind, dep.params, D)
    assert all(belt_trap(dl, it, D) == 0 for it in dep.inputs)
