"""总线车道实测余量：出料堵住的产能才算余量；测不了的车道按账面；规划时取 min(账面, 实测)。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from server.geometry.bus_layout import BusManager, BusState, FeedRec, Lane, ModuleRec
from server.rules.gamedata import bundled
from server.perception.lane_audit import average, feed_boxes, lane_notes, lane_real
from server.planning import PlanContext, make_plan
from server.rules.tech import TechState
from tests.test_commander import make

D = bundled()


def _mod(mid: str, x: int) -> ModuleRec:
    return ModuleRec(id=mid, name=mid, kind="smelting", x=x, y=10, width=8, height=20, entities=[], ports=[])


def _state() -> BusState:
    st = BusState(x0=0, B=0, end_x=200)
    st.lanes = [
        Lane(index=0, item="copper-plate", fc=0, supply=4.0, demand=3.0),           # 两个模块汇入
        Lane(index=1, item="iron-plate", fc=0, from_west=True, supply=5.0, demand=1.0),   # 西端外部来料
        Lane(index=2, item="electronic-circuit", fc=0, supply=2.0, demand=0.5),     # 模块里没找到机器
        Lane(index=3, item="copper-cable", fc=0, supply=3.0, demand=3.0, key="p1/x"),     # 专用车道
        Lane(index=4, item="steel-plate", fc=0, supply=1.0, demand=0.2),            # 一个模块汇进两条车道
        Lane(index=5, item="steel-plate", fc=0, supply=1.0, demand=0.2),
    ]
    st.modules = [_mod("cu-1", 10), _mod("cu-2", 30), _mod("ec-1", 50), _mod("cc-1", 70), _mod("st-1", 90)]
    st.feeds = [FeedRec(lane=0, c=10, module="cu-1", port="out", rate=1.0),
                FeedRec(lane=0, c=30, module="cu-2", port="out", rate=3.0),
                FeedRec(lane=2, c=50, module="ec-1", port="out", rate=2.0),
                FeedRec(lane=3, c=70, module="cc-1", port="out", rate=3.0),
                FeedRec(lane=4, c=90, module="st-1", port="out", rate=1.0),
                FeedRec(lane=5, c=92, module="st-1", port="out2", rate=1.0)]
    return st


def _flow(cu1_b: float, cu2_b: float) -> dict[str, dict[str, dict[str, float]]]:
    return {"cu-1": {"copper-plate": {"cap": 1.25, "w": 1.25 - cu1_b, "b": cu1_b, "s": 0.0, "o": 0.0}},
            "cu-2": {"copper-plate": {"cap": 3.75, "w": 3.75 - cu2_b, "b": cu2_b, "s": 0.0, "o": 0.0}},
            "ec-1": {"copper-cable": {"cap": 6.0, "w": 6.0, "b": 0.0, "s": 0.0, "o": 0.0}},
            "st-1": {"steel-plate": {"cap": 2.0, "w": 0.0, "b": 1.0, "s": 1.0, "o": 0.0}}}


def test_spare_is_blocked_capacity() -> None:
    """供料机器一直满速干活：账面余量 1/s，实测 0；出料堵 0.5/s：实测 0.5。"""
    st = _state()
    r = lane_real(st, _flow(0.0, 0.0))
    assert r[0].book == 1.0 and r[0].spare == 0.0 and r[0].used == 0.0
    assert abs(r[0].cap - 5.0) < 1e-9 and r[0].share["w"] == 1.0
    r = lane_real(st, _flow(0.25, 0.25))
    assert abs(r[0].spare - 0.5) < 1e-9 and abs(r[0].used - 0.5) < 1e-9
    # 堵得比账面余量还多（机器整台建、产能比计划大）：规划仍按账面
    r = lane_real(st, _flow(1.25, 3.0))
    assert r[0].spare > r[0].book and r[0].used == r[0].book


def test_unmeasurable_lanes_keep_book() -> None:
    st = _state()
    r = lane_real(st, _flow(0.0, 0.0))
    assert r[1].spare is None and "外部来料" in r[1].why and r[1].used == 4.0
    # 账本里有产线、游戏里找不到出料机器：供给按 0（实机 2026-11-28 主总线冶炼炉从没开过工，按账面规划绿瓶区没料）
    assert r[2].spare == 0.0 and "ec-1" in r[2].why and "按 0" in r[2].why and r[2].used == 0.0
    assert 3 not in r                          # 专用车道规划器本来就不拿
    # 一个模块汇进两条同物品车道：按汇入速率对半分
    assert r[4].cap == 1.0 and r[4].spare == 0.5 and r[5].spare == 0.5


def test_boxes_and_average() -> None:
    st = _state()
    boxes = feed_boxes(st)
    assert set(boxes) == {"cu-1", "cu-2", "ec-1", "st-1"}       # 专用车道的供料模块不采样
    assert boxes["cu-1"] == (10.0, 10.0, 18.0, 30.0)
    a = average([{"cu-1": {"copper-plate": {"cap": 1.0, "w": 1.0}}},
                 {"cu-1": {"copper-plate": {"cap": 1.0, "b": 1.0}}}, {}])
    v = a["cu-1"]["copper-plate"]
    assert abs(v["cap"] - 2 / 3) < 1e-9 and abs(v["w"] - 1 / 3) < 1e-9 and abs(v["b"] - 1 / 3) < 1e-9


def test_notes_only_when_measured_below_book() -> None:
    st = _state()
    notes = lane_notes(lane_real(st, _flow(0.0, 0.0)))
    assert len(notes) == 4                      # 铜板 1 → 0；电路板找不到机器 1.5 → 0；钢板两条各 0.8 → 0.5
    assert "车道 0（copper-plate）账面余量 1/s，实测 0/s" in notes[0] and "满速干活 100%" in notes[0]
    assert "车道 2（electronic-circuit）账面余量 1.5/s，实测 0/s" in notes[1] and "没找到" in notes[1]
    assert lane_notes(lane_real(st, _flow(0.5, 0.5))) == [n for n in notes if "steel" in n or "electronic" in n]


def test_planner_builds_own_supply_when_lane_is_eaten() -> None:
    """总线上铜板/铁板账面余量足，但实测为 0：绿色电路计划自己建冶炼；没实测时直接从总线拿。"""
    bm = BusManager.create(0, 0, ["iron-plate", "copper-plate"], supply={"iron-plate": 15, "copper-plate": 15}, data=D)
    book = make_plan(PlanContext(data=D, tech=TechState.everything(), bus=bm.state, mine=False),
                     "electronic-circuit", 2.0)
    assert not any(s.kind == "smelting" for s in book.steps)
    real = make_plan(PlanContext(data=D, tech=TechState.everything(), bus=bm.state, mine=False,
                                 lane_spare={0: 0.0, 1: 0.0}), "electronic-circuit", 2.0)
    smelt = {s.item for s in real.steps if s.kind == "smelting"}
    assert smelt == {"iron-plate", "copper-plate"}
    # 只剩一部分：拿走余量、缺口由新产线并进同一条车道补
    part = make_plan(PlanContext(data=D, tech=TechState.everything(), bus=bm.state, mine=False,
                                 lane_spare={0: 1.0}), "electronic-circuit", 2.0)
    assert {s.item for s in part.steps if s.kind == "smelting"} == {"iron-plate"}


def test_commander_measures_before_planning(tmp_path: Path) -> None:
    """指挥官规划前采样 machine_flow；铁板车道实测吃光，计划里多出铁板冶炼，提醒里写明。"""
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, initial_lanes=["iron-plate", "copper-plate"], supply={"iron-plate": 15, "copper-plate": 15})
    st = c.bm.state                              # type: ignore[union-attr]
    st.modules.append(_mod("fe-1", 10))         # 铁板改成由总线上的产线模块供给（铜板仍是外部来料，测不了）
    st.feeds.append(FeedRec(lane=0, c=10, module="fe-1", port="out", rate=15.0))
    c.s.lane_sample_interval_s = 0.0
    seen: list[dict[str, Any]] = []
    orig = g.call

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "machine_flow":
            seen.append(args or {})
            return {"boxes": [{"iron-plate": {"cap": 16.0, "w": 16.0, "b": 0.0, "s": 0.0, "o": 0.0, "n": 50}}]}
        return orig(cmd, args)

    g.call = call                                # type: ignore[method-assign]
    brief = c.plan_production("electronic-circuit", 1.0, reuse=False, mine=False)
    assert len(seen) == c.s.lane_samples and seen[0]["boxes"] == [[10.0, 10.0, 18.0, 30.0]]
    smelt = {s.item for s in c.plans[brief["id"]].steps if s.kind == "smelting"}
    assert smelt == {"iron-plate"}
    assert any("iron-plate" in w and "按实测配料" in w for w in brief["warnings"])
    # measure=False：只按账面
    seen.clear()
    brief = c.plan_production("electronic-circuit", 1.0, reuse=False, mine=False, measure=False)
    assert not seen and not any(s.kind == "smelting" for s in c.plans[brief["id"]].steps)
    # 第一次采样什么都没找到就不再等
    def empty(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "machine_flow":
            seen.append(args or {})
            return {"boxes": [{}]}
        return orig(cmd, args)

    g.call = empty                               # type: ignore[method-assign]
    r = c.measure_lanes()
    assert len(seen) == 1 and r[0].spare == 0.0 and "没找到" in r[0].why


def test_external_lane_with_empty_belt_counts_as_zero_supply(tmp_path: Path) -> None:
    """外部来料的车道测不了产线，但带子上一件货都没有：账面供给是假的，按 0 规划
    （实机 2026-11-28：主总线铁板车道账面 7.19/s，带子是空的，绿瓶只规划了 0.94/s 铁冶炼，只出到 0.2/s）。"""
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, initial_lanes=["iron-plate", "copper-plate"], supply={"iron-plate": 15, "copper-plate": 15})
    c.s.lane_sample_interval_s = 0.0
    orig = g.call
    belt_items = {"0": {"iron-plate": 40}, "1": {}}
    asked: list[Any] = []

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "belt_saturation":
            asked.append(args)
            return [{"id": ln["id"], "sampled": len(ln["positions"]), "items": belt_items[ln["id"]]}
                    for ln in (args or {})["lanes"]]
        return orig(cmd, args)

    g.call = call                                # type: ignore[method-assign]
    brief = c.plan_production("electronic-circuit", 1.0, reuse=False, mine=False)
    smelt = {s.item for s in c.plans[brief["id"]].steps if s.kind == "smelting"}
    assert smelt == {"copper-plate"}                                   # 铁板车道带子上有货：照账面拿
    assert any("copper-plate" in w and "没有货" in w for w in brief["warnings"])
    xs = [p["x"] for p in asked[0]["lanes"][0]["positions"]]
    assert xs[0] == c.bm.state.lanes[0].fc + 0.5 and len(xs) <= 10      # 从车道起点往东采样
