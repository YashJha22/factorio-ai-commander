"""自给块：只给一个消费者用的中间品走专用车道（铺到消费者取料口为止、别的产线不取），同一块的产线排在一起，
目标产线按满速配料；执行时总线照规划器记的车道接，不另挑。"""

from __future__ import annotations

from server.geometry.bus_layout import BusManager
from server.execution.runtime import FactoryRuntime as Commander
from server.rules.gamedata import bundled
from server.planning import BUS_KINDS, PlanContext, Planner, module_layout
from server.geometry.solver import SolveRequest, solve
from server.rules.tech import TechState
from server.geometry.templates.assembler_array import _side_ratios, chain_capacity, plan_chain
from server.geometry.templates.base import BELTS

D = bundled()
BELT = "transport-belt"


def _plan(product: str, rate: float, bus: BusManager | None = None, blocks: bool = True, pid: str = "p1"):
    ctx = PlanContext(data=D, tech=TechState.everything(), bus=bus.state if bus else None, belt=BELT, mine=False,
                      blocks=blocks)
    p = Planner(ctx)
    return p, p.plan(product, rate, plan_id=pid)


def _build(plan, bm: BusManager) -> list[str]:
    """按计划顺序上总线；产线编号和执行时一样另起（计划编号-步骤编号），车道引用照 commander 换算。"""
    warns: list[str] = []
    for s in plan.steps:
        if s.kind in BUS_KINDS and s.kind != "refinery":
            lay = module_layout(s.kind, s.params, D)
            Commander._resolve_lane_refs(lay, plan)
            s.module_id = f"{plan.id}-{s.id}"
            r = bm.add_module(lay, s.module_id, s.kind)
            warns += r.warnings
    return warns


def test_yellow_block_dedicated_lanes() -> None:
    """黄瓶：发动机、电动机、机器人框架、低密度结构走专用车道，各只有一个取料口，车道铺到取料口为止；
    公用车道每个取料口余量都够（建造顺序变了也照规划接）。"""
    _, plan = _plan("utility-science-pack", 0.1)
    keyed = {s.item: s.params["_lane_key"] for s in plan.steps if s.params.get("_lane_key")}
    assert set(keyed) == {"engine-unit", "electric-engine-unit", "flying-robot-frame", "low-density-structure"}
    bm = BusManager.create(0, 0, [], belt=BELT, data=D)
    warns = _build(plan, bm)
    assert not [w for w in warns if "不够" in w], warns
    st = bm.state
    assert bm.validate().ok
    lay = bm.full_layout()
    for ln in st.lanes:
        taps = [t for t in st.taps if t.lane == ln.index]
        assert sum(t.rate for t in taps) <= ln.supply + 1e-6, ln
        if not ln.key:
            continue
        assert len(taps) == 1, (ln.item, taps)
        # 专用车道在取料口（最后一个窗口出口）以东没有传送带
        y = st.geom.lane_row(ln.index)
        xs = [e.x for e in lay.entities if e.y == y and e.role == "bus-lane"]
        assert max(xs) <= st.key_end(ln) + 4 and max(xs) < st.end_x - 1, (ln.item, max(xs), st.key_end(ln))
    # 同一块的产线挨着：专用车道从汇入到取料口不超过 60 列
    for ln in st.lanes:
        if ln.key:
            assert st.key_end(ln) - ln.fc <= 60, (ln.item, ln.fc, st.key_end(ln))


def test_blue_does_not_take_yellow_engines() -> None:
    """总线上已有黄瓶块的发动机专用车道：再规划蓝瓶，蓝瓶自己建发动机，不从黄瓶的专用车道拿。"""
    bm = BusManager.create(0, 0, [], belt=BELT, data=D)
    _, yellow = _plan("utility-science-pack", 0.1, bm, pid="p1")
    _build(yellow, bm)
    p, blue = _plan("chemical-science-pack", 0.1, bm, pid="p2")
    assert all(not ln.key for lanes in p.lanes.values() for ln in lanes if ln.index is not None)
    eng = [s for s in blue.steps if s.item == "engine-unit"]
    assert len(eng) == 1 and eng[0].params["_lane_key"].startswith("p2/")
    _build(blue, bm)
    st = bm.state
    for ln in st.lanes_of("engine-unit", eng[0].params["_lane_key"]):
        mods = {t.module for t in st.taps if t.lane == ln.index}
        assert mods == {next(s.module_id for s in blue.steps if s.item == "chemical-science-pack")}
    yellow_eng = [ln for ln in st.lanes if ln.key and ln.key.startswith("p1/") and ln.item == "engine-unit"]
    assert yellow_eng and all({t.module for t in st.taps if t.lane == ln.index} ==
                              {next(s.module_id for s in yellow.steps if s.item == "electric-engine-unit")}
                              for ln in yellow_eng)
    assert bm.validate().ok


def test_final_planned_at_full_speed() -> None:
    """目标产线按满速配料：一台 3 型组装机做黄瓶满速约 0.179/s，计划 0.1/s 时原料按 0.179/s 配。"""
    _, plan = _plan("utility-science-pack", 0.1)
    final = next(s for s in plan.steps if s.item == "utility-science-pack")
    assert final.rate > 0.17
    assert any("满速" in w for w in plan.warnings)
    lds = sum(s.rate for s in plan.steps if s.item == "low-density-structure")
    assert lds >= final.rate - 1e-6


def test_blocks_off_is_shared() -> None:
    """关掉自给块：没有专用车道、不放大、不记车道引用（和以前一样）。"""
    _, plan = _plan("utility-science-pack", 0.1, blocks=False)
    assert not any(k in s.params for s in plan.steps for k in ("_lane_key", "_tap_keys", "_tap_from", "_feed_to"))
    final = next(s for s in plan.steps if s.item == "utility-science-pack")
    assert abs(final.rate - 0.1) < 1e-6


def test_chain_capacity_counts_both_rows() -> None:
    """齿轮 4/s：两排的机械臂限制不一样（近端臂、长臂取的带不同）；补台时两排分开算，满速产能按两排实际出力算。"""
    spec, res = plan_chain("iron-gear-wheel", 4.0, ["iron-plate"], "assembling-machine-3", BELT, "inserter", 1, D)
    n = spec.stages[0].n_west + spec.stages[0].n_east
    f = chain_capacity(spec, res, D)
    assert f >= 1.0 - 1e-9
    # 少一台就做不到 4/s
    exact = solve(SolveRequest(product="iron-gear-wheel", rate=4.0, assembler="assembling-machine-3",
                               inputs=["iron-plate"], belt=D.belts[BELT].items_per_s), D).steps[0].machines_exact
    assert f * exact <= n + 1e-9
    rat = _side_ratios(spec, 0, "iron-gear-wheel", D)
    m = n - 1
    assert -(-m // 2) * rat["west"] + (m // 2) * rat["east"] < exact
    assert abs(rat["west"] - rat["east"]) > 1e-6   # 两排机械臂限制不同


def test_lane_entities_belts_only() -> None:
    """专用车道没有取料口时只在起点留一格（产线做出来就堵住、自然停）。"""
    bm = BusManager.create(0, 0, [], belt=BELT, data=D)
    _, plan = _plan("utility-science-pack", 0.1)
    for s in plan.steps:
        if s.kind in BUS_KINDS and s.kind != "refinery":
            bm.add_module(module_layout(s.kind, s.params, D), s.id, s.kind)
            if s.item == "engine-unit":
                break
    ln = next(ln for ln in bm.state.lanes if ln.key)
    y = bm.state.geom.lane_row(ln.index)
    belts = [e for e in bm.full_layout().entities if e.y == y and e.name in BELTS and e.role == "bus-lane"]
    assert [e.x for e in belts] == [ln.fc]


def _lane_xs(bm: BusManager, ln) -> list[int]:
    y = bm.state.geom.lane_row(ln.index)
    return sorted(e.x for e in bm.full_layout().entities if e.y == y and e.role == "bus-lane")


def test_shared_lanes_trimmed_on_new_bus() -> None:
    """新总线（trim_shared）：公用车道（高级电路、电池、塑料、板材……）也铺到最东的取料口/汇入口为止，
    消费者都满了上游就停；最终产物黄瓶的车道仍铺到总线尽头。老总线（不开）公用车道照旧铺到尽头。"""
    _, plan = _plan("utility-science-pack", 0.1)
    assert [s.id for s in plan.steps if s.params.get("_to_end")] == \
        [s.id for s in plan.steps if s.item == "utility-science-pack" and s.kind in BUS_KINDS]
    for trim in (True, False):
        bm = BusManager.create(0, 0, [], belt=BELT, data=D, trim_shared=trim)
        warns = _build(plan, bm)
        assert not [w for w in warns if "不够" in w], warns
        st = bm.state
        assert bm.validate().ok
        for ln in st.lanes:
            xs = _lane_xs(bm, ln)
            if ln.item == "utility-science-pack":
                assert ln.to_end and max(xs) >= st.end_x - 2, (max(xs), st.end_x)
            elif ln.key or trim:
                assert max(xs) <= st.key_end(ln) + 4, (ln.item, max(xs), st.key_end(ln), st.end_x)
            else:
                assert max(xs) >= st.end_x - 2, (ln.item, max(xs), st.end_x)
        if trim:
            # 高级电路、电池的消费者在总线中段：车道在那里就结束，离总线尽头还远
            for item in ("advanced-circuit", "battery"):
                lanes = st.lanes_of(item)
                assert lanes and all(st.trimmed(ln) and max(_lane_xs(bm, ln)) <= st.end_x - 40 for ln in lanes), item


def test_trimmed_lane_extends_for_later_tap() -> None:
    """截短的公用车道：后一个计划在更东边取料时车道往东延到新取料口，只加带子不拆；校验通过。"""
    bm = BusManager.create(0, 0, ["iron-plate"], belt=BELT, data=D, supply={"iron-plate": 15.0}, trim_shared=True)
    _, gears = _plan("iron-gear-wheel", 1.0, bm, blocks=False, pid="p1")
    _build(gears, bm)
    iron = bm.state.lanes_of("iron-plate")[0]
    end0 = max(_lane_xs(bm, iron))
    gear = bm.state.lanes_of("iron-gear-wheel")[0]
    assert gear.to_end and not iron.to_end
    _, pipes = _plan("pipe", 1.0, bm, blocks=False, pid="p2")
    mods = [s for s in pipes.steps if s.kind == "module"]
    assert len(mods) == 1 and not any(s.kind == "smelting" for s in pipes.steps)
    y = bm.state.geom.lane_row(iron.index)
    r = bm.add_module(module_layout("module", mods[0].params, D), "p2-pipe", "module")
    assert bm.validate().ok
    assert r.taps and r.taps[0].lane == iron.index and r.taps[0].x > end0
    assert max(_lane_xs(bm, iron)) > end0
    assert not [e for e in r.diff.remove if e.y == y]
    assert [e for e in r.diff.add if e.y == y and end0 < e.x]
    # 黄瓶这种最终产物车道（齿轮是 p1 的最终产物）跟着总线一起往东延
    assert max(_lane_xs(bm, gear)) >= bm.state.end_x - 2


def test_old_state_keeps_full_lanes() -> None:
    """老存档的总线状态没有 trim_shared：加载后公用车道照旧铺到尽头，布局和截短前一样。"""
    bm = BusManager.create(0, 0, [], belt=BELT, data=D)
    _build(_plan("utility-science-pack", 0.1)[1], bm)
    raw = bm.state.model_dump()
    raw.pop("trim_shared")
    for ln in raw["lanes"]:
        ln.pop("to_end")
    from server.geometry.bus_layout import BusState
    old = BusManager(BusState.model_validate(raw), D)
    assert not old.state.trim_shared
    key = lambda e: (e.name, e.x, e.y, e.d)  # noqa: E731
    assert sorted(map(key, old.full_layout().entities)) == sorted(map(key, bm.full_layout().entities))
