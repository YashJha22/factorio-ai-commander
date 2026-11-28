"""Stage 4A（双轨右行 RHD 多车铁路网）单元测试：
- 标准 2.1 双轨右行直段 / 90° 弯道 / T 字三向岔口（0 碰撞、6 格轨距、成对正向/链式信号、单电网）；
- 共享同名站 [L] <item> / [U] <item> / [Refuel]（1-2 与 1-4 单向快车、算术组合器动态 signal-L 限车、物料流、物理对齐）；
- Factorio 2.1 自动加油中断（LuaSchedule interrupts）与 RailNetworkManager 跨地表持久化 / 三模式延迟激活；
- mod/factorio_ai_bridge/modules/train.lua 2.1 静态禁用写法守卫与导出校验。
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from server.execution.runtime import FactoryRuntime as Commander
from server.core.config import Settings
from server.rules.gamedata import bundled
from server.logistics.rail_network import (
    RailNetworkError,
    RailNetworkManager,
    build_network_schedule,
    build_refuel_interrupt,
    default_fuel_threshold,
    train_group_name,
)
from server.rules.tech import TechState
from server.geometry.templates.base import E, N, S, W, check_power, inserter_tiles, simulate_flow
from server.geometry.templates.rail import (
    CARGO_WAGON,
    CURVED_A,
    CURVED_B,
    LOCOMOTIVE,
    RAIL_CHAIN_SIGNAL,
    RAIL_SIGNAL,
    STRAIGHT_RAIL,
    TRAIN_STOP,
    build_turn,
)
from server.geometry.templates.rail_network import (
    ARITHMETIC_COMBINATOR,
    BIG_ELECTRIC_POLE,
    CONSTANT_COMBINATOR,
    DUAL_TRACK_SPACING,
    REFUEL_STATION_NAME,
    NetworkStationSpec,
    build_dual_curve_90,
    build_dual_straight,
    build_dual_t_junction,
    build_network_load_station,
    build_network_unload_station,
    build_refuel_station,
    check_rail_collisions,
    check_rhd_signals,
    check_station_circuit,
    eval_station_train_limit,
    load_station_name,
    train_cargo_capacity,
    unidirectional_stock_entities,
    unload_station_name,
)
from tests.test_commander import make as _make
from tools.check_lua_api import FORBIDDEN, strip_lua

D = bundled()
ALL_POLES = ("big-electric-pole", "substation", "medium-electric-pole", "small-electric-pole")


# ---------------------------------------------------------------------------
# 1. 标准 2.1 双轨右行（RHD）积木：直段 / 90° 弯道 / T 字岔口
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("direction", [N, E, S, W, "north", "east"])
@pytest.mark.parametrize("length", [4, 15, 32, 64])
@pytest.mark.parametrize("pole", ALL_POLES)
def test_dual_straight_rhd_spacing_signals_power(direction: int | str, length: int, pole: str) -> None:
    """双轨直段：6 格中心距、偶数轨格、成对正向 RHD 信号灯、0 碰撞、电杆脊单网连通。"""
    lay = build_dual_straight(length, direction, D, signal_spacing=32, pole=pole)
    assert not lay.collisions(), lay.collisions()
    assert not check_rail_collisions(lay)
    assert not check_rhd_signals(lay), check_rhd_signals(lay)
    pw = check_power(lay, D)
    assert pw.ok, pw

    assert lay.info["track_spacing"] == DUAL_TRACK_SPACING
    actual_len = int(lay.info["length"])
    assert actual_len >= length and actual_len % 2 == 0

    straights = [e for e in lay.entities if e.name == STRAIGHT_RAIL]
    for sr in straights:
        assert sr.x % 2 == 0 and sr.y % 2 == 0

    # 验证双轨精确 6 格中心距
    if direction in (E, W, "east"):
        cys = sorted({sr.y + 1 for sr in straights})
        assert len(cys) == 2 and cys[1] - cys[0] == 6
    else:
        cxs = sorted({sr.x + 1 for sr in straights})
        assert len(cxs) == 2 and cxs[1] - cxs[0] == 6

    # 信号灯成对出现（正反各一）
    sigs = [e for e in lay.entities if e.name == RAIL_SIGNAL]
    assert len(sigs) >= 2 and len(sigs) % 2 == 0
    dirs = {s.d for s in sigs}
    assert dirs == ({E, W} if direction in (E, W, "east") else {N, S})


def test_dual_straight_chaining_connects_power_seamlessly() -> None:
    """两段 32 格双轨直段首尾拼接：0 碰撞且大电杆脊自动连成一张网。"""
    seg1 = build_dual_straight(32, E, D)
    seg2 = build_dual_straight(32, E, D)
    seg1.merge(seg2, dx=32, dy=0)
    assert not seg1.collisions()
    assert not check_rhd_signals(seg1)
    pw = check_power(seg1, D)
    assert pw.ok and pw.components == 1


@pytest.mark.parametrize("direction", [N, E, S, W])
@pytest.mark.parametrize("turn", ["right", "left"])
@pytest.mark.parametrize("pole", ALL_POLES)
def test_dual_curve_90_zero_collisions_rhd_and_turn90_exact(direction: int, turn: str, pole: str) -> None:
    """双轨 90° 左右弯：0 碰撞、所有弯轨精确匹配 Factorio 2.1 TURN_90、正向 RHD 信号与单电网。"""
    lay = build_dual_curve_90(D, turn=turn, direction=direction, pole=pole)  # type: ignore[arg-type]
    assert not lay.collisions(), lay.collisions()
    assert not check_rail_collisions(lay)
    assert not check_rhd_signals(lay), check_rhd_signals(lay)
    pw = check_power(lay, D)
    assert pw.ok, pw

    for e in lay.entities:
        if e.name == STRAIGHT_RAIL:
            assert e.x % 2 == 0 and e.y % 2 == 0

    # 8 节弯轨（内弯 4 + 外弯 4）+ 4 座正向信号灯（每臂 1 对）
    curves = [e for e in lay.entities if e.name in (CURVED_A, CURVED_B)]
    assert len(curves) == 8
    sigs = [e for e in lay.entities if e.name == RAIL_SIGNAL]
    assert len(sigs) == 4


@pytest.mark.parametrize("direction", [N, E, S, W])
@pytest.mark.parametrize("pole", ALL_POLES)
def test_dual_t_junction_signals_no_deadlock_and_zero_non_rail_collisions(direction: int, pole: str) -> None:
    """双轨 T 字三向岔口：入口全链式信号、出口全普通信号、内部隔离链式信号、0 非轨碰撞与单电网。"""
    lay = build_dual_t_junction(D, direction=direction, pole=pole)
    assert not check_rail_collisions(lay), check_rail_collisions(lay)
    assert not check_rhd_signals(lay), check_rhd_signals(lay)
    pw = check_power(lay, D)
    assert pw.ok, pw

    for e in lay.entities:
        if e.name == STRAIGHT_RAIL:
            assert e.x % 2 == 0 and e.y % 2 == 0

    # 4 组转向共 16 节弯轨
    curves = [e for e in lay.entities if e.name in (CURVED_A, CURVED_B)]
    assert len(curves) == 16

    # 3 入口链式信号 + 3 出口普通信号 + 3 内部链式信号
    entry_chains = [e for e in lay.entities if e.role == "signal_entry"]
    exit_normals = [e for e in lay.entities if e.role == "signal_exit"]
    internal_chains = [e for e in lay.entities if e.role == "signal_internal"]
    assert len(entry_chains) == 3 and all(e.name == RAIL_CHAIN_SIGNAL for e in entry_chains)
    assert len(exit_normals) == 3 and all(e.name == RAIL_SIGNAL for e in exit_normals)
    assert len(internal_chains) == 3 and all(e.name == RAIL_CHAIN_SIGNAL for e in internal_chains)

    # 在基准朝向（direction=E）逐一核对 4 条弯道精确匹配 TURN_90
    if direction == E:
        curve_keys = {(e.name, e.center(), e.d) for e in curves}
        for (ox, oy), d_in, d_out in (
            ((5, 9), E, S),
            ((25, 23), N, E),
            ((33, 3), W, S),
            ((25, 17), N, W),
        ):
            te, _ = build_turn(ox, oy, d_in, d_out)
            assert {(x.name, x.center(), x.d) for x in te[:-1]} <= curve_keys


def test_track_template_invalid_inputs_raise() -> None:
    """非法长度、方向、转向、电杆均明确抛 ValueError。"""
    with pytest.raises(ValueError):
        build_dual_straight(0, E, D)
    with pytest.raises(ValueError):
        build_dual_straight(16, E, D, signal_spacing=2)
    with pytest.raises(ValueError):
        build_dual_straight(16, "northeast", D)
    with pytest.raises(ValueError):
        build_dual_curve_90(D, turn="uturn")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        build_dual_t_junction(D, pole="nonexistent-pole")


# ---------------------------------------------------------------------------
# 2. 同名供需站 [L] / [U] / [Refuel] 与动态 trains_limit 电路
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["load", "unload"])
@pytest.mark.parametrize("wagons", [2, 4])
@pytest.mark.parametrize("facing", [W, E])
@pytest.mark.parametrize("pole", ["small-electric-pole", "medium-electric-pole"])
def test_network_cargo_station_circuit_power_flow_and_alignment(
    mode: str, wagons: int, facing: int, pole: str
) -> None:
    """1-2 与 1-4 同名装/卸货站：0 碰撞、单电网、右行信号、车厢机械臂对齐、物料流连通、动态 L 算式精确。"""
    item = "iron-plate"
    lay = (
        build_network_load_station(item, D, wagons=wagons, facing=facing, pole=pole)  # type: ignore[arg-type]
        if mode == "load"
        else build_network_unload_station(item, D, wagons=wagons, facing=facing, pole=pole)  # type: ignore[arg-type]
    )
    assert not lay.collisions(), lay.collisions()
    assert not check_rail_collisions(lay)
    assert not check_rhd_signals(lay), check_rhd_signals(lay)
    pw = check_power(lay, D)
    assert pw.ok, f"unpowered={pw.unpowered}, components={pw.components}"

    for e in lay.entities:
        if e.name in (STRAIGHT_RAIL, TRAIN_STOP):
            assert e.x % 2 == 0 and e.y % 2 == 0

    # 共享站名与电路动态限车配置
    stop = next(e for e in lay.entities if e.name == TRAIN_STOP)
    expected_name = load_station_name(item) if mode == "load" else unload_station_name(item)
    assert stop.station == expected_name
    assert stop.circuit is not None and stop.circuit["set_trains_limit"] is True
    assert stop.circuit["trains_limit_signal"] == "signal-L"
    assert stop.circuit_limit is not None and stop.circuit_limit[2] == "signal-L"

    spec_dict = stop.to_spec()
    assert spec_dict["st"] == expected_name
    assert "cl" in spec_dict and "cc" in spec_dict
    assert spec_dict["cc"]["set_trains_limit"] is True  # type: ignore[index]

    # 组合器动态 signal-L 仿真校验
    tc = train_cargo_capacity(item, wagons, D)
    bc = int(lay.info["buffer_capacity"])
    assert lay.info["train_capacity"] == tc
    if mode == "load":
        assert eval_station_train_limit(lay, 0) == 0
        assert eval_station_train_limit(lay, tc - 1) == 0
        assert eval_station_train_limit(lay, tc) == 1
        assert eval_station_train_limit(lay, 2 * tc) == 2
        assert eval_station_train_limit(lay, -500) == 0
    else:
        assert eval_station_train_limit(lay, bc) == 0
        assert eval_station_train_limit(lay, bc + 5000) == 0
        assert eval_station_train_limit(lay, bc - tc) == 1
        assert eval_station_train_limit(lay, bc - 2 * tc) == 2
        assert eval_station_train_limit(lay, 0) == bc // tc

    # 平移到世界偶数坐标后：电路坐标、车厢对齐与导线跨距（≤ 9 格）依然严格成立
    moved = lay.moved(120, -80)
    assert eval_station_train_limit(moved, tc) == eval_station_train_limit(lay, tc)

    stock = unidirectional_stock_entities(lay.info, 120, -80)
    assert [e.name for e in stock] == [LOCOMOTIVE, *([CARGO_WAGON] * wagons)]
    assert all(e.d == facing for e in stock)
    cxs = [e.center()[0] for e in stock]
    assert len({e.center()[1] for e in stock}) == 1
    assert all(abs(cxs[i + 1] - cxs[i]) == 7.0 for i in range(len(stock) - 1))

    wagon_tiles = {t for s in stock if s.name == CARGO_WAGON for t in s.tiles()}
    chest_tiles = {e.tile for e in moved.entities if e.role == "buffer"}
    belt_tiles = {e.tile for e in moved.entities if e.role == "belt"}
    for e in moved.entities:
        if e.role == "wag_ins":
            pick, drop = inserter_tiles(e, D)
            if mode == "load":
                assert pick in chest_tiles and drop in wagon_tiles
            else:
                assert pick in wagon_tiles and drop in chest_tiles
        elif e.role == "belt_ins":
            pick, drop = inserter_tiles(e, D)
            if mode == "load":
                assert pick in belt_tiles and drop in chest_tiles
            else:
                assert pick in chest_tiles and drop in belt_tiles

    # 离线物料流验证：装货站口到全部缓冲箱、卸货站缓冲箱到全部出口（1-2 为 1 口，1-4 为 2 口）
    assert len(lay.ports) == (1 if wagons == 2 else 2)
    if mode == "load":
        rep = simulate_flow(lay, D)
        for ch in [e for e in lay.entities if e.role == "buffer"]:
            assert rep.belt_items.get(f"{ch.x},{ch.y}") == [item]
    else:
        ext = {f"{e.x},{e.y}": [item] for e in lay.entities if e.role == "buffer"}
        rep = simulate_flow(lay, D, external=ext)
        for p in lay.ports:
            assert rep.port_items.get(p.name) == [item]

    # 完整红线电路拓扑校验（全部导线 ≤ 9 格、所有缓冲箱菊花链同网、100% 匹配 builder.lua 端口与算式）
    assert not check_station_circuit(lay), check_station_circuit(lay)
    assert not check_station_circuit(moved), check_station_circuit(moved)
    if mode == "unload":
        consts = [e for e in moved.entities if e.name == CONSTANT_COMBINATOR]
        assert len(consts) == 1 and consts[0].circuit and consts[0].circuit["signals"] == {"signal-C": bc}
        m_calc = next(e for e in moved.entities if e.role == "limit_calc")
        assert m_calc.circuit and m_calc.circuit.get("src_end") == "in" and m_calc.circuit.get("dst_end") == "out"
    for e in moved.entities:
        if e.name == ARITHMETIC_COMBINATOR and e.circuit:
            assert "first_signal" in e.circuit and "first_constant" not in e.circuit


@pytest.mark.parametrize("wagons", [2, 4])
@pytest.mark.parametrize("facing", [W, E])
@pytest.mark.parametrize("chest", ["requester-chest", "buffer-chest", "steel-chest"])
@pytest.mark.parametrize("pole", ["small-electric-pole", "medium-electric-pole"])
def test_refuel_station_layout_power_alignment_and_fuel_flow(
    wagons: int, facing: int, chest: str, pole: str
) -> None:
    """共享加油站 [Refuel]：支持蓝箱/绿箱/钢箱、1-2/1-4、W/E 朝向，燃料机械臂精准对准机车。"""
    lay = build_refuel_station(
        D, fuel_item="rocket-fuel", wagons=wagons, facing=facing, chest=chest, pole=pole  # type: ignore[arg-type]
    )
    assert not lay.collisions(), lay.collisions()
    assert not check_rhd_signals(lay), check_rhd_signals(lay)
    pw = check_power(lay, D)
    assert pw.ok, pw

    stop = next(e for e in lay.entities if e.name == TRAIN_STOP)
    assert stop.station == REFUEL_STATION_NAME
    assert stop.trains_limit == 1

    fchests = [e for e in lay.entities if e.role == "fuel_chest"]
    fins = [e for e in lay.entities if e.role == "fuel_ins"]
    assert len(fchests) == 2 and len(fins) == 2
    if chest in ("requester-chest", "buffer-chest"):
        assert all(c.req == {"rocket-fuel": 20} for c in fchests)
        assert all(c.to_spec()["rq"] == {"rocket-fuel": 20} for c in fchests)
    else:
        assert len(lay.ports) == 1 and lay.ports[0].items == ["rocket-fuel"]
        rep = simulate_flow(lay, D)
        for c in fchests:
            assert rep.belt_items.get(f"{c.x},{c.y}") == ["rocket-fuel"]

    # 机车对齐燃料机械臂放料格
    moved = lay.moved(60, 40)
    stock = unidirectional_stock_entities(lay.info, 60, 40)
    loco_tiles = {t for s in stock if s.name == LOCOMOTIVE for t in s.tiles()}
    chest_tiles = {e.tile for e in moved.entities if e.role == "fuel_chest"}
    for e in moved.entities:
        if e.role == "fuel_ins":
            pick, drop = inserter_tiles(e, D)
            assert pick in chest_tiles and drop in loco_tiles


def test_station_accepts_spec_object_and_rejects_large_poles() -> None:
    """支持传入 NetworkStationSpec，并拒绝 2×2 电杆（big-electric-pole）防止与缓冲箱碰撞。"""
    sp = NetworkStationSpec(mode="load", item="copper-plate", wagons=4, facing=E, max_trains=3)
    lay = build_network_load_station(sp, D)
    assert lay.info["station"] == "[L] copper-plate" and lay.info["wagons"] == 4

    sp_ref = NetworkStationSpec(mode="refuel", fuel_item="solid-fuel", wagons=2)
    lay_ref = build_refuel_station(sp_ref, D)
    assert lay_ref.info["station"] == "[Refuel]" and lay_ref.info["fuel_item"] == "solid-fuel"

    with pytest.raises(ValueError):
        build_network_load_station("iron-plate", D, pole=BIG_ELECTRIC_POLE)
    with pytest.raises(ValueError):
        build_refuel_station(D, pole=BIG_ELECTRIC_POLE)


# ---------------------------------------------------------------------------
# 3. Factorio 2.1 中断规则与时刻表 Payload 构造器
# ---------------------------------------------------------------------------


def test_refuel_interrupt_and_schedule_builders() -> None:
    """验证 2.1 LuaSchedule 自动加油中断与共享同名站时刻表结构及边界校验。"""
    intr = build_refuel_interrupt("rocket-fuel", threshold=10, inactivity_ticks=120)
    assert intr["name"] == "Refuel"
    cond = intr["conditions"][0]
    assert cond["type"] == "fuel_item_count_all"
    assert cond["condition"] == {
        "first_signal": {"type": "item", "name": "rocket-fuel"},
        "comparator": "<",
        "constant": 10,
    }
    tgt = intr["targets"][0]
    assert tgt["station"] == "[Refuel]"
    assert tgt["wait_conditions"][0]["type"] == "fuel_full"
    assert tgt["wait_conditions"][1] == {"type": "inactivity", "compare_type": "or", "ticks": 120}

    # 任意燃料通配（Factorio 2.1 原生燃料参数虚拟信号 signal-fuel-parameter）
    intr_any = build_refuel_interrupt("any", threshold=25)
    assert intr_any["conditions"][0]["condition"]["first_signal"] == {
        "type": "virtual", "name": "signal-fuel-parameter",
    }
    assert len(intr_any["targets"][0]["wait_conditions"]) == 1

    # 按燃料堆叠数自适应默认低燃料阈值（避免核燃料/火箭燃料阈值过高陷入死循环）
    assert default_fuel_threshold("coal", D) == 20
    assert default_fuel_threshold("solid-fuel", D) == 20
    assert default_fuel_threshold("rocket-fuel", D) == 5
    assert default_fuel_threshold("nuclear-fuel", D) == 2
    assert build_refuel_interrupt("nuclear-fuel")["conditions"][0]["condition"]["constant"] == 2

    # 共享同名站时刻表
    sch = build_network_schedule("iron-plate", inactivity_ticks=0)
    assert [r["station"] for r in sch] == ["[L] iron-plate", "[U] iron-plate"]
    assert sch[0]["wait_conditions"] == [{"type": "full", "compare_type": "and"}]
    assert sch[1]["wait_conditions"] == [{"type": "empty", "compare_type": "and"}]
    assert train_group_name("iron-plate", 4) == "[Net] iron-plate (1-4)"

    with pytest.raises(ValueError):
        build_refuel_interrupt("coal", threshold=0)
    with pytest.raises(ValueError):
        build_refuel_interrupt("coal", refuel_station="   ")


# ---------------------------------------------------------------------------
# 4. RailNetworkManager 端到端测试（建站、多车投放、中断、三模式延迟激活、多星隔离）
# ---------------------------------------------------------------------------


def _attach_network_rpc(g: Any) -> dict[str, Any]:
    """为 FakeGame 挂接 setup_train / rail_network_summary / control_agent 模拟记录。"""
    state: dict[str, Any] = {
        "locos_ready": True,
        "setup_calls": [],
        "agent_calls": [],
        "summary_fail": False,
        "live_summary": None,
        "trains_db": [],
    }
    orig_call = g.call

    def wrapped_call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "setup_train":
            state["setup_calls"].append(dict(args))
            if not state["locos_ready"]:
                return {"ok": False, "reason": "未找到机车（尚为虚影）"}
            tid = len(state["trains_db"]) + 1
            rec = {
                "id": tid,
                "pos": args["pos"],
                "records": args.get("records", []),
                "interrupts": args.get("interrupts", []),
                "group": args.get("group"),
                "fueled": int(args.get("fuel_count", 0)) if args.get("insert_fuel") else 0,
                "fuel_requested": int(args.get("fuel_count", 0)) if args.get("request_fuel") else 0,
                "auto": args.get("auto", True),
            }
            state["trains_db"].append(rec)
            return {
                "ok": True,
                "train_id": tid,
                "carriages": 3,
                "cargo_wagons": 2,
                "fluid_wagons": 0,
                "fueled": rec["fueled"],
                "fuel_requested": rec["fuel_requested"],
                "manual_mode": not rec["auto"],
                "state": "on_the_path",
                "has_path": True,
                "group": rec["group"],
                "interrupts_set": len(rec["interrupts"]),
                "interrupts_ok": True if rec["interrupts"] else None,
            }
        if cmd == "rail_network_summary":
            if state["summary_fail"]:
                raise RuntimeError("未知命令 rail_network_summary")
            if state["live_summary"] is not None:
                return state["live_summary"]
            return {
                "surface": args.get("surface", "nauvis"),
                "station_groups": [
                    {
                        "name": "[L] iron-plate",
                        "kind": "load",
                        "station_count": 1,
                        "trains_limit": 2,
                        "trains_count": 1,
                        "stopped_trains": 0,
                        "incoming_trains": 1,
                    },
                    {
                        "name": "[U] iron-plate",
                        "kind": "unload",
                        "station_count": 1,
                        "trains_limit": 1,
                        "trains_count": 0,
                        "stopped_trains": 0,
                        "incoming_trains": 0,
                    },
                ],
                "stations_by_name": {},
                "train_groups": {"[Net] iron-plate (1-2)": len(state["trains_db"])},
                "low_fuel_alerts": [
                    {"train_id": 1, "fuel_min": 5, "threshold": args.get("low_fuel_threshold", 20)}
                ] if state["trains_db"] else [],
                "totals": {
                    "stops": 3,
                    "load_stops": 1,
                    "unload_stops": 1,
                    "refuel_stops": 1,
                    "trains": len(state["trains_db"]),
                    "low_fuel_trains": 1 if state["trains_db"] else 0,
                },
            }
        if cmd == "control_agent":
            state["agent_calls"].append((str(args.get("action")), dict(args.get("params") or {})))
            return {"ok": True}
        return orig_call(cmd, args)

    g.call = wrapped_call
    return state


def test_rail_network_manager_build_dispatch_persist_and_status(tmp_path: Path) -> None:
    """RailNetworkManager 完整闭环：建站、铺轨积木、投放多车带 2.1 中断、重启重载与实时汇总。"""
    c, g = _make(tmp_path)
    rpc = _attach_network_rpc(g)
    mgr = RailNetworkManager(c)

    # 1) 建装货站（故意传奇数坐标，验证自动对齐偶数格）、卸货站、加油站与双轨 T 字岔口
    res_l = mgr.build_station("load", "iron-plate", at=(11, 61), wagons=2, build_mode="instant")
    assert res_l["ok"] and res_l["station"] == "[L] iron-plate"
    assert res_l["at"] == [10, 60]
    assert res_l["train_capacity"] == 8000

    res_u = mgr.build_station("unload", "iron-plate", at=(100, 60), wagons=2, facing=E, build_mode="instant")
    assert res_u["ok"] and res_u["station"] == "[U] iron-plate"

    res_tj = mgr.build_track_block("t_junction", at=(50, 20), direction=E, build_mode="instant")
    assert res_tj["ok"] and res_tj["entities_count"] > 40

    # 尚未建 [Refuel] 时投放列车：成功但给出未建加油站提醒
    disp1 = mgr.dispatch_train("iron-plate", fuel_item="coal", fuel_threshold=15, build_mode="instant")
    assert disp1["ok"] and disp1["activated_count"] == 1 and disp1["pending_count"] == 0
    assert disp1.get("warnings") and "[Refuel]" in disp1["warnings"][0]

    call1 = rpc["setup_calls"][-1]
    assert call1["group"] == "[Net] iron-plate (1-2)"
    assert [r["station"] for r in call1["records"]] == ["[L] iron-plate", "[U] iron-plate"]
    assert len(call1["interrupts"]) == 1
    assert call1["interrupts"][0]["conditions"][0]["type"] == "fuel_item_count_all"
    assert call1["interrupts"][0]["conditions"][0]["condition"]["constant"] == 15
    assert call1["interrupts"][0]["targets"][0]["station"] == "[Refuel]"
    assert call1["insert_fuel"] is True and call1["request_fuel"] is False

    # 建 [Refuel] 后再投放第 2 列（无 warnings）
    res_r = mgr.build_station("refuel", at=(10, 100), wagons=2, fuel_item="rocket-fuel", build_mode="instant")
    assert res_r["ok"] and res_r["station"] == "[Refuel]"

    disp2 = mgr.dispatch_train(
        "iron-plate", station_id=res_u["id"], fuel_item="rocket-fuel", fuel_threshold=5, build_mode="instant"
    )
    assert disp2["ok"] and "warnings" not in disp2
    assert rpc["setup_calls"][-1]["interrupts"][0]["conditions"][0]["condition"]["first_signal"]["name"] == "rocket-fuel"

    # 验证持久化统一落盘到 WorldStore 单一事实源 <state_root>/worlds/nauvis.world.json（零散落 rail_network.json / rail_supply.json）
    world_file = tmp_path / "worlds" / "nauvis.world.json"
    assert world_file.exists()
    assert not (tmp_path / "rail_supply.json").exists()
    assert not (tmp_path / "rail_network.json").exists()

    # 重建 manager 模拟服务重启，状态完整恢复
    c2 = Commander(Settings(state_file=c.s.state_file), g, data=D)
    mgr2 = RailNetworkManager(c2)
    assert len(mgr2.state.stations) == 3
    assert len(mgr2.state.trains) == 2
    assert len(mgr2.state.segments) == 1

    # status() 合并本地状态 + live rail_network_summary RPC
    st = mgr2.status(low_fuel_threshold=20)
    assert st["ok"] and st["live_available"] is True
    assert st["local"]["has_refuel_station"] is True
    assert st["local"]["by_item"]["iron-plate"] == {
        "load_stations": 1,
        "unload_stations": 1,
        "trains": 2,
        "active_trains": 2,
        "pending_trains": 0,
    }
    assert len(st["live"]["station_groups"]) == 2
    assert st["live"]["low_fuel_alerts"][0]["fuel_min"] == 5

    # 当旧版 Mod 未注册 rail_network_summary 时 status() 优雅降级不崩溃
    rpc["summary_fail"] = True
    st_fallback = mgr2.status()
    assert st_fallback["ok"] and st_fallback["live_available"] is False
    assert "live_error" in st_fallback
    assert len(st_fallback["local"]["stations"]) == 3


def test_rail_network_manager_deferred_activation_ghost_and_character(tmp_path: Path) -> None:
    """ghost / character 延迟激活闭环：挂起持久化 → 重载 → 建成后自动补写 2.1 中断并激活。"""
    c, g = _make(tmp_path)
    rpc = _attach_network_rpc(g)
    mgr = RailNetworkManager(c)

    st_l = mgr.build_station("load", "copper-plate", at=(0, 80), wagons=4, build_mode="ghost")
    st_u = mgr.build_station("unload", "copper-plate", at=(80, 80), wagons=4, build_mode="ghost")
    mgr.build_station("refuel", at=(0, 120), wagons=4, build_mode="ghost")

    # 1) ghost 模式：机车尚未建成 → 挂起
    rpc["locos_ready"] = False
    d_g = mgr.dispatch_train("copper-plate", station_id=st_l["id"], build_mode="ghost")
    assert d_g["ok"] and d_g["activated_count"] == 0 and d_g["pending_count"] == 1
    assert d_g["trains"][0]["activated"] is False and d_g["trains"][0]["pending_mode"] == "ghost"

    # 同车位已有待激活列车时不能再重复投放
    with pytest.raises(RailNetworkError):
        mgr.dispatch_train("copper-plate", station_id=st_l["id"], build_mode="ghost")

    # 未建成时调用 activate_pending_trains 保持挂起
    act0 = mgr.activate_pending_trains()
    assert act0["activated_count"] == 0 and act0["pending_count"] == 1

    # 服务重启 + 机器人建完车厢 → 激活成功且带 request_fuel=True + interrupts + group
    c_reloaded = Commander(Settings(state_file=c.s.state_file), g, data=D)
    mgr_reloaded = RailNetworkManager(c_reloaded)
    rpc["locos_ready"] = True
    act1 = mgr_reloaded.activate_pending_trains()
    assert act1["activated_count"] == 1 and act1["pending_count"] == 0
    last_setup = rpc["setup_calls"][-1]
    assert last_setup["insert_fuel"] is False and last_setup["request_fuel"] is True
    assert last_setup["group"] == "[Net] copper-plate (1-4)"
    assert len(last_setup["interrupts"]) == 1
    # 幂等重调
    assert mgr_reloaded.activate_pending_trains()["activated_count"] == 0

    # 2) character 模式：零作弊延迟激活并派 AI 角色加油
    rpc["locos_ready"] = False
    d_c = mgr_reloaded.dispatch_train("copper-plate", station_id=st_u["id"], build_mode="character")
    assert d_c["ok"] and d_c["pending_count"] == 1

    rpc["locos_ready"] = True
    rpc["agent_calls"].clear()
    act2 = mgr_reloaded.activate_pending_trains()
    assert act2["activated_count"] == 1 and act2["pending_count"] == 0
    last_c = rpc["setup_calls"][-1]
    assert last_c["insert_fuel"] is False and last_c["request_fuel"] is False
    assert last_c["interrupts"][0]["targets"][0]["station"] == "[Refuel]"
    assert any(a == "refuel" and p.get("entity_names") == [LOCOMOTIVE] for a, p in rpc["agent_calls"])


def test_rail_network_manager_per_surface_isolation_and_edge_cases(tmp_path: Path) -> None:
    """多行星持久化目录隔离（nauvis vs vulcanus/fulgora）、缺科技拦截、缺站拦截与自动选址。"""
    c, g = _make(tmp_path)
    _attach_network_rpc(g)
    mgr = RailNetworkManager(c)

    # Nauvis 登记站台（自动选址 at=None），统一落盘至 worlds/nauvis.world.json
    r_nauvis = mgr.build_station("load", "iron-ore", at=None, wagons=2, build_mode="instant")
    assert r_nauvis["ok"] and r_nauvis["surface"] == "nauvis"
    assert (tmp_path / "worlds" / "nauvis.world.json").exists()

    # 切到 Fulgora：独立落盘至 worlds/fulgora.world.json，默认燃料自动切 rocket-fuel/solid-fuel
    c.s.surface = "fulgora"
    assert mgr.status()["local"]["stations"] == []
    r_fulg = mgr.build_station("refuel", at=(20, 20), wagons=2, build_mode="instant")
    assert r_fulg["ok"] and r_fulg["surface"] == "fulgora"
    assert r_fulg["fuel_item"] in ("rocket-fuel", "solid-fuel")
    assert (tmp_path / "worlds" / "fulgora.world.json").exists()

    # 切回 Nauvis：原有站台完好隔离
    c.s.surface = "nauvis"
    assert len(mgr.status()["local"]["stations"]) == 1

    # 边界错误：未登记物品直接派车
    with pytest.raises(RailNetworkError):
        mgr.dispatch_train("steel-plate", build_mode="instant")

    # 边界错误：单次投放超空闲站台数
    with pytest.raises(RailNetworkError):
        mgr.dispatch_train("iron-ore", count=3, build_mode="instant")

    # 边界错误：缺少铁路科技
    c.tech = TechState(researched_set=set())
    with pytest.raises(RailNetworkError, match="铁路科技"):
        mgr.build_station("load", "iron-plate", at=(0, 0), build_mode="instant")


def test_station_circuit_verifier_catches_wire_reach_and_builder_incompat() -> None:
    """回归：check_station_circuit 严查导线超 9 格、builder.lua 不支持的 first_constant 以及反接端口。"""
    # 1) 非钢箱（wooden-chest 16 格 / iron-chest 32 格）精确计算 buffer_capacity，不会虚高
    lay_wood = build_network_unload_station("iron-plate", D, wagons=2, chest="wooden-chest", bar=None)
    assert not check_station_circuit(lay_wood)
    assert lay_wood.info["buffer_capacity"] == 12 * 16 * 100
    assert eval_station_train_limit(lay_wood, 12 * 16 * 100) == 0
    assert eval_station_train_limit(lay_wood, 0) == (12 * 16 * 100) // (2 * 40 * 100)

    lay_iron = build_network_unload_station("iron-plate", D, wagons=2, chest="iron-chest", bar=48)
    assert lay_iron.info["buffer_capacity"] == 12 * 32 * 100

    # 2) 1-1 与 1-3 奇数车厢同样满足 0 碰撞、单电网与完整红线电路
    for wagons in (1, 3):
        for fn in (build_network_load_station, build_network_unload_station):
            lay = fn("iron-plate", D, wagons=wagons, facing=E)
            assert not lay.collisions()
            assert not check_rhd_signals(lay)
            assert not check_station_circuit(lay)
            assert check_power(lay, D).ok

    # 3) 人为制造超距导线（> 9 格）与反接组合器，必须被 check_station_circuit / eval_station_train_limit 捕获
    bad_reach = build_network_load_station("iron-plate", D, wagons=2)
    comb = next(e for e in bad_reach.entities if e.name == ARITHMETIC_COMBINATOR)
    far_chest = max((e for e in bad_reach.entities if e.role == "buffer"), key=lambda c: c.x)
    assert comb.circuit is not None
    comb.circuit["wires"] = [[far_chest.x, far_chest.y]]
    errs_reach = check_station_circuit(bad_reach)
    assert any("超距" in e for e in errs_reach), errs_reach
    with pytest.raises(ValueError, match="超距"):
        eval_station_train_limit(bad_reach, 8000)

    bad_unload = build_network_unload_station("iron-plate", D, wagons=2)
    calc = next(e for e in bad_unload.entities if e.role == "limit_calc")
    assert calc.circuit is not None
    calc.circuit.pop("src_end", None)
    calc.circuit.pop("dst_end", None)
    errs_rev = check_station_circuit(bad_unload)
    assert errs_rev, "反接组合器（out->in）必须被 check_station_circuit 拦截"

    bad_fc = build_network_unload_station("iron-plate", D, wagons=2)
    sub = next(e for e in bad_fc.entities if e.role == "limit_sub")
    assert sub.circuit is not None
    sub.circuit.pop("first_signal", None)
    sub.circuit["first_constant"] = 19200
    errs_fc = check_station_circuit(bad_fc)
    assert any("first_signal" in e for e in errs_fc), errs_fc


def test_rail_network_manager_with_initialized_bus_multibus_and_fuel_edge_cases(tmp_path: Path) -> None:
    """回归：已建主总线 + 多工业区（create_bus/switch_bus）下自动选址不崩、自定义站名与部分失败持久化、核燃料低阈值防死循环。"""
    c, g = _make(tmp_path)
    rpc = _attach_network_rpc(g)
    c.init_main_bus(origin_x=0, origin_y=0, initial_lanes=["iron-plate", "copper-plate"])
    assert c.bm is not None
    mgr = RailNetworkManager(c)

    # 1) 已初始化主总线时 at=None 自动选址（旧实现访问不存在的 bm.state.origin_x 会抛 AttributeError）
    r_auto = mgr.build_station("load", "iron-plate", at=None, wagons=2, build_mode="instant")
    assert r_auto["ok"] and r_auto["at"][0] % 2 == 0 and r_auto["at"][1] % 2 == 0

    # 2) Stage 1 多工业区切换：同星多领地共享单一事实源 worlds/nauvis.world.json
    c.create_bus("smelter", origin_x=0, origin_y=260, initial_lanes=["steel-plate"])
    assert mgr.status()["local"]["stations"][0]["id"] == r_auto["id"]
    r_auto2 = mgr.build_station("unload", "iron-plate", at=None, wagons=2, build_mode="instant")
    assert r_auto2["ok"] and r_auto2["at"] != r_auto["at"]
    assert (tmp_path / "worlds" / "nauvis.world.json").exists()
    assert not (tmp_path / "buses" / "smelter" / "rail_network.json").exists()

    # 3) 核燃料自动采用安全低阈值（2 < 3）防无限回站循环；显式传超高阈值给警告
    mgr.build_station("refuel", at=(160, 120), wagons=2, fuel_item="nuclear-fuel", build_mode="instant")
    d_nuc = mgr.dispatch_train("iron-plate", station_id=r_auto["id"], fuel_item="nuclear-fuel", build_mode="instant")
    assert d_nuc["ok"] and d_nuc["fuel_threshold"] == 2
    assert rpc["setup_calls"][-1]["interrupts"][0]["conditions"][0]["condition"]["constant"] == 2
    assert "warnings" not in d_nuc

    d_warn = mgr.dispatch_train(
        "iron-plate", station_id=r_auto2["id"], fuel_item="nuclear-fuel", fuel_threshold=20, build_mode="instant"
    )
    assert d_warn["ok"] and d_warn.get("warnings") and "循环" in d_warn["warnings"][0]

    # 4) 自定义站名自动解析
    mgr.build_station("load", "steel-plate", at=(160, 40), station_name="[L] steel-east", build_mode="instant")
    mgr.build_station("unload", "steel-plate", at=(220, 40), station_name="[U] steel-west", build_mode="instant")
    d_cust = mgr.dispatch_train("steel-plate", build_mode="instant")
    assert d_cust["ok"]
    assert [r["station"] for r in rpc["setup_calls"][-1]["records"]] == ["[L] steel-east", "[U] steel-west"]

    # 5) count=2 中第 2 列失败时，第 1 列仍被持久化到磁盘不丢账
    mgr.build_station("load", "coal", at=(160, 180), build_mode="instant")
    mgr.build_station("unload", "coal", at=(220, 180), build_mode="instant")
    orig_call = g.call
    setup_n = {"v": 0}

    def fail_second_setup(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "setup_train":
            setup_n["v"] += 1
            if setup_n["v"] == 2:
                return {"ok": False, "reason": "模拟第 2 列失败"}
        return orig_call(cmd, args)

    g.call = fail_second_setup
    try:
        with pytest.raises(RailNetworkError, match="第 2 列失败"):
            mgr.dispatch_train("coal", count=2, build_mode="instant")
    finally:
        g.call = orig_call
    mgr_check = RailNetworkManager(Commander(Settings(state_file=c._root_state_file), g, data=D))
    assert any(tr.item == "coal" for tr in mgr_check.state.trains.values())


# ---------------------------------------------------------------------------
# 5. Lua 2.1 静态安全守卫（mod/factorio_ai_bridge/modules/train.lua）
# ---------------------------------------------------------------------------


def test_train_lua_passes_factorio_2_1_forbidden_checks_and_exports() -> None:
    """train.lua 通过 tools/check_lua_api.py 全部 FORBIDDEN 检查，且完整导出 2.1 中断与汇总函数。"""
    lua_path = Path(__file__).resolve().parents[1] / "mod" / "factorio_ai_bridge" / "modules" / "train.lua"
    src = lua_path.read_text(encoding="utf-8")
    stripped = strip_lua(src)

    issues: list[str] = []
    for ln, line in enumerate(stripped.split("\n"), 1):
        for rx, why in FORBIDDEN:
            if rx.search(line):
                issues.append(f"train.lua:{ln}: {why}: {line.strip()}")
    assert not issues, "\n".join(issues)

    # 确认核心导出与 2.1 关键 API 调用存在且受 pcall 保护
    assert "function T.setup_train(args)" in src
    assert "function T.trains_status(args)" in src
    assert "function T.rail_network_summary(args)" in src
    assert "set_interrupts" in src
    assert "clear_interrupts" in src
    assert "get_interrupts" in src
    assert "set_trains_limit" in src
    assert "trains_limit_signal" in src
    assert "low_fuel_alerts" in src
    assert "destination_full_trains" in src
    assert "interrupts_error" in src
    assert "finite_trains_limit" in src
