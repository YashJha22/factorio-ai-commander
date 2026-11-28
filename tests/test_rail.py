"""阶段 F（火车物流）单元测试：2.1 弯轨几何、1-2-1 车站模板、A* 铁轨寻路、假游戏建站跑车与远矿自动回退。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.rules.gamedata import bundled
from server.geometry.routers.rail_router import RailRouteError, place_track_signals, poles_along_rail, route_rail
from server.geometry.templates.base import E, N, OPPOSITE, S, W, check_power
from server.geometry.templates.fluids import check_fluids
from server.geometry.templates.rail import (
    CARGO_WAGON,
    CURVED_A,
    CURVED_B,
    FLUID_WAGON,
    LOCOMOTIVE,
    PUMP,
    RAIL_SIGNAL,
    STORAGE_TANK,
    STRAIGHT_RAIL,
    TRAIN_STOP,
    TURN_90,
    FluidStationSpec,
    StationSpec,
    build_fluid_station,
    build_train_station,
    build_turn,
    rolling_stock_entities,
)
from tests.test_commander import make as _make

D = bundled()


def test_turn_90_all_8_symmetric_and_reversible() -> None:
    """Factorio 2.1.24 全部 8 组 90° 弯道严格满足 ±14 位移且正反向是完全同一组 4 节弯轨。"""
    assert len(TURN_90) == 8
    ox, oy = 101, 201
    for (d_in, d_out), ((edx, edy), pieces) in TURN_90.items():
        assert abs(edx) == 14 and abs(edy) == 14 and len(pieces) == 4
        ents, (ex, ey) = build_turn(ox, oy, d_in, d_out)
        assert (ex, ey) == (ox + edx, oy + edy)
        assert ex % 2 == 1 and ey % 2 == 1
        # 4 节弯轨 + 1 节终点直轨
        assert [e.name for e in ents] == [CURVED_A, CURVED_B, CURVED_B, CURVED_A, STRAIGHT_RAIL]
        # 反向转向必须精确复用同一批 4 节弯轨（完全相同的中心坐标与方向）
        rev_ents, (rx, ry) = build_turn(ex, ey, OPPOSITE[d_out], OPPOSITE[d_in])
        assert (rx, ry) == (ox, oy)
        fwd_set = {(e.name, e.center(), e.d) for e in ents[:-1]}
        rev_set = {(e.name, e.center(), e.d) for e in rev_ents[:-1]}
        assert fwd_set == rev_set


@pytest.mark.parametrize("mode", ["load", "unload"])
@pytest.mark.parametrize("facing", [W, E])
@pytest.mark.parametrize("pole", ["small-electric-pole", "medium-electric-pole"])
def test_station_layout_valid_power_and_alignment(mode: str, facing: int, pole: str) -> None:
    """1-2-1 装/卸车站在 W/E 两种朝向与小/中电杆下：0 碰撞、偶数格对齐、单电网 100% 供电、车厢对齐货厢机械臂。"""
    spec = StationSpec(mode=mode, item="iron-ore", station="TEST-ST", wagons=2, facing=facing, pole=pole)
    lay = build_train_station(spec, D)
    assert not lay.collisions(), lay.collisions()
    pw = check_power(lay, D)
    assert pw.ok, f"unpowered={pw.unpowered}, components={pw.components}"
    # 所有直轨和车站严格落在偶数格
    for e in lay.entities:
        if e.name in (STRAIGHT_RAIL, TRAIN_STOP):
            assert e.x % 2 == 0 and e.y % 2 == 0
    # 车站带 station 名与 trains_limit=1
    stop = next(e for e in lay.entities if e.name == TRAIN_STOP)
    assert stop.station == "TEST-ST" and stop.trains_limit == 1
    assert stop.to_spec()["st"] == "TEST-ST" and stop.to_spec()["tl"] == 1
    # 列车车厢（Phase 2）在偶数世界原点 (100, 200) 下中心精确对齐铁轨行、节距严格 7 格
    stock = rolling_stock_entities(lay.info, 100, 200)
    assert [e.name for e in stock] == [LOCOMOTIVE, CARGO_WAGON, CARGO_WAGON, LOCOMOTIVE]
    cxs = [e.center()[0] for e in stock]
    cys = {e.center()[1] for e in stock}
    assert len(cys) == 1
    assert all(abs(cxs[i + 1] - cxs[i]) == 7.0 for i in range(3))


def test_rail_router_straight_turns_and_obstacle_detour() -> None:
    """A* 铁轨寻路器：直线、双弯 S 形偏移、绕湖障碍，以及沿轨电线杆连通。"""
    # 1) 纯直线
    p1 = route_rail((101, 101), E, (161, 101), E, lambda t: False, (80, 80, 180, 120))
    assert p1.turns == 0 and p1.length_tiles == 60
    assert all(e.name == STRAIGHT_RAIL for e in p1.rails)

    # 2) 纵向偏移 40 格（双 90° 弯 S 曲线）
    p2 = route_rail((101, 101), E, (181, 141), E, lambda t: False, (80, 60, 220, 200))
    assert p2.turns == 2
    assert sum(1 for e in p2.rails if e.name in (CURVED_A, CURVED_B)) == 8

    # 3) 中间拦一块 30×30 的湖：自动绕行
    def lake(t: tuple[int, int]) -> bool:
        return 130 <= t[0] <= 160 and 85 <= t[1] <= 115

    p3 = route_rail((101, 101), E, (201, 101), E, lake, (80, 40, 240, 180))
    assert p3.turns >= 2
    for e in p3.rails:
        assert not any(lake(t) for t in e.tiles())

    # 4) 沿轨拉电杆连通起点与终点
    rail_tiles = {t for e in p2.rails for t in e.tiles()}
    poles = poles_along_rail(p2.centers, [(101, 103)], [(181, 143)], "medium-electric-pole", D, lambda t: t in rail_tiles)
    assert len(poles) >= 6
    assert all(e.tile not in rail_tiles for e in poles)


def test_commander_build_rail_supply_and_far_ore_fallback(tmp_path: Path) -> None:
    """假游戏下端到端：build_rail_supply 从 700 格外远矿铺轨+跑车，以及 _exec_mining >512 格自动回退火车。"""
    c, g = _make(tmp_path)
    # 远矿放在 680 格外（超过传送带 512 格上限）
    g.ores = {"iron-ore": (680, 180, 740, 240), "copper-ore": (40, 120, 90, 170), "coal": (-80, 120, -30, 170)}

    # 给假游戏补上 setup_train 和 trains_status 模拟
    trains_db: list[dict[str, Any]] = []
    orig_call = g.call

    def rail_call(cmd: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = args or {}
        if cmd == "scan_resources":
            out = orig_call(cmd, args)
            rad = float(args.get("radius") or 512)
            out["clusters"] = [cl for cl in out.get("clusters", []) if float(cl.get("dist", 0)) <= rad]
            return out
        if cmd == "setup_train":
            rec = {"id": len(trains_db) + 1, "pos": args["pos"], "records": args["records"],
                   "fueled": int(args.get("fuel_count", 0)) * 2 if args.get("insert_fuel") else 0,
                   "auto": args.get("auto", True)}
            trains_db.append(rec)
            return {"ok": True, "train_id": rec["id"], "carriages": 4, "cargo_wagons": 2,
                    "fueled": rec["fueled"], "manual_mode": not rec["auto"], "state": "on_the_path", "has_path": True}
        if cmd == "trains_status":
            return {"trains": trains_db, "stops": []}
        return orig_call(cmd, args)

    g.call = rail_call  # type: ignore[method-assign]

    c.init_main_bus(0, 0, [])
    c.build_smelting_line("copper-ore", 0.5)

    # 1) 直接调用 build_rail_supply 从 680 格外拉铁矿上总线
    res = c.build_rail_supply("iron-ore", rate=15.0, max_radius=1200, wagons=2, build_mode="instant")
    assert res["ok"], res
    rail = res["rail"]
    assert rail["transport"] == "rail"
    assert rail["rail_length"] > 400
    assert rail["train"]["ok"] and rail["train"]["carriages"] == 4
    assert len(trains_db) == 1
    assert c.bm.validate().ok
    st = c.trains_status()
    assert len(st["ai_lines"]) == 1 and len(st["trains"]) == 1

    # 2) 验证 _exec_mining：512 格内没有石矿，自动回退火车拉 700 格外的石矿（原矿上总线）
    g.ores["stone"] = (720, 260, 770, 310)
    plan = c.plan_production("rail", 0.2, reuse=False, mine=True, measure=False)
    # 只验证包含 raw_lane(stone) + mining(stone) 并能执行成功
    stone_steps = [s["id"] for s in plan["steps"] if "stone" in s["id"]]
    assert stone_steps
    res2 = c.execute_plan(plan["id"], build_mode="instant", max_steps=30)
    assert not res2["left"], res2
    assert any(r.item == "stone" for r in c.rail.recs.values())


@pytest.mark.parametrize("mode", ["load", "unload"])
@pytest.mark.parametrize("facing", [W, E])
@pytest.mark.parametrize("wagons", [1, 2])
@pytest.mark.parametrize("pole", ["small-electric-pole", "medium-electric-pole"])
def test_fluid_station_layout_valid_power_fluids_and_alignment(
    mode: str, facing: int, wagons: int, pole: str,
) -> None:
    """1-N-1 液罐装/卸车站在 W/E 朝向、1/2 车厢与小/中电杆下：0 碰撞、偶数格对齐、单电网满供电、流体连通且车厢紧贴泵口。"""
    from server.geometry.templates.sa_machines import check_sa_fluids

    spec = FluidStationSpec(
        mode=mode, fluid="crude-oil", station="TEST-FLUID", wagons=wagons, facing=facing, pole=pole,
    )
    lay = build_fluid_station(spec, D)
    assert not lay.collisions(), lay.collisions()
    pw = check_power(lay, D)
    assert pw.ok, f"unpowered={pw.unpowered}, components={pw.components}"

    for e in lay.entities:
        if e.name in (STRAIGHT_RAIL, TRAIN_STOP):
            assert e.x % 2 == 0 and e.y % 2 == 0

    pumps = [e for e in lay.entities if e.name == PUMP]
    tanks = [e for e in lay.entities if e.name == STORAGE_TANK]
    assert len(pumps) == 2 * wagons
    assert len(tanks) == 2 * wagons

    # 流体网络校验：load 端 fed=True 全通过；unload 端泵吸口对接 Phase 2 液罐车厢，fed=False 下全部储液罐/管道/泵在一张单流体网内
    if mode == "load":
        fr = check_fluids(lay.entities, D, fed=True)
        assert fr.ok, fr.issues
        assert check_sa_fluids(lay.entities, D, fed=True).ok
    else:
        fr = check_fluids(lay.entities, D, fed=False)
        assert fr.ok, fr.issues
        assert check_sa_fluids(lay.entities, D, fed=False).ok
        # 仅允许泵吸口（面向车厢）在 fed=True 下为独立未接输入
        fr_fed = check_fluids(lay.entities, D, fed=True)
        assert all(i.kind == "fluid_unfed" and "pump" in i.detail for i in fr_fed.issues)
        assert len(fr_fed.issues) == 2 * wagons
    tank_nets = [n for n in fr.networks if n["machines"].get(STORAGE_TANK, 0) > 0]
    assert len(tank_nets) == 1
    assert tank_nets[0]["fluids"] == ["crude-oil"]
    assert tank_nets[0]["machines"][STORAGE_TANK] == 2 * wagons
    assert tank_nets[0]["machines"][PUMP] == 2 * wagons

    # 外部流体端口检查
    assert len(lay.ports) == 1
    pt = lay.ports[0]
    assert pt.external is True and pt.items == ["crude-oil"]
    assert pt.kind == ("in" if mode == "load" else "out")
    assert pt.outside() not in {t for e in lay.entities for t in e.tiles()}

    # Phase 2 液罐车厢几何对齐：全部泵紧贴液罐车厢侧边且方向正确
    stock = rolling_stock_entities(lay.info, 100, 200)
    assert [e.name for e in stock] == [LOCOMOTIVE, *([FLUID_WAGON] * wagons), LOCOMOTIVE]
    cxs = [e.center()[0] for e in stock]
    assert len({e.center()[1] for e in stock}) == 1
    assert all(abs(cxs[i + 1] - cxs[i]) == 7.0 for i in range(len(stock) - 1))

    moved_pumps = [p.moved(100, 200) for p in pumps]
    wagon_tiles = {t for s in stock if s.name == FLUID_WAGON for t in s.tiles()}
    for pm in moved_pumps:
        # load 泵朝向指向车厢侧，unload 泵背向指向车厢侧
        if facing == W:
            assert pm.d == (N if mode == "load" else S)
            assert (pm.x, pm.y - 1) in wagon_tiles
        else:
            assert pm.d == (S if mode == "load" else N)
            assert (pm.x, pm.y + pm.h) in wagon_tiles


def test_place_track_signals_paired_directions_and_block_safety() -> None:
    """place_track_signals：水平/竖直直轨成对精确布设（严格 2.1 方向）、0 碰撞、任一侧被挡绝不放单边信号。"""
    # 1) 水平直轨 120 格
    p_h = route_rail((101, 101), E, (221, 101), E, lambda t: False, (80, 80, 240, 120))
    sigs_h = place_track_signals(p_h, D, set(), spacing=32)
    assert len(sigs_h) >= 4 and len(sigs_h) % 2 == 0
    rail_tiles = {t for e in p_h.rails for t in e.tiles()}
    for i in range(0, len(sigs_h), 2):
        s_south, s_north = sigs_h[i], sigs_h[i + 1]
        assert s_south.name == RAIL_SIGNAL and s_north.name == RAIL_SIGNAL
        assert s_south.d == E and s_north.d == W
        assert s_south.x == s_north.x
        assert s_south.y == 102 and s_north.y == 99
        assert s_south.tile not in rail_tiles and s_north.tile not in rail_tiles

    # 2) 单侧整排被阻挡：绝不放置单边信号（避免双向单线变单向）
    north_wall = {(x, 99) for x in range(80, 240)}
    assert place_track_signals(p_h, D, north_wall, spacing=32) == []

    # 3) 仅单点被阻挡：跳过该格并在下一节直轨成功成对放置
    first_x = sigs_h[0].x
    sigs_skip = place_track_signals(p_h, D, {(first_x, 99)}, spacing=32)
    assert len(sigs_skip) >= 4 and len(sigs_skip) % 2 == 0
    assert all(s.tile != (first_x, 99) and s.tile != (first_x, 102) for s in sigs_skip)

    # 4) 含 90° 弯道（水平 + 竖直段）：两段均按各自精确方向成对布设
    p_l = route_rail((101, 101), E, (195, 195), S, lambda t: False, (80, 80, 240, 240))
    sigs_l = place_track_signals(p_l, D, set(), spacing=24)
    assert len(sigs_l) >= 4 and len(sigs_l) % 2 == 0
    dirs_seen = {s.d for s in sigs_l}
    assert {E, W, N, S} <= dirs_seen
    l_rail_tiles = {t for e in p_l.rails for t in e.tiles()}
    assert all(s.tile not in l_rail_tiles for s in sigs_l)
    for i in range(0, len(sigs_l), 2):
        a, b = sigs_l[i], sigs_l[i + 1]
        if a.d == N:
            assert b.d == S and a.y == b.y and a.x - b.x == 3
        else:
            assert a.d == E and b.d == W and a.x == b.x and a.y - b.y == 3


def test_fluid_rail_supply_crude_oil_and_signals_end_to_end(tmp_path: Path) -> None:
    """假游戏端到端：build_rail_supply('crude-oil', signals=True) 自动建总线外流体接收罐 + 液罐装卸站 + 抽油机 + 双向信号灯。"""
    c, g = _make(tmp_path)
    g.ores = {
        "iron-ore": (20, 120, 60, 160),
        "crude-oil": (680, 180, 692, 192),
    }
    g.ore_amount = 300_000

    trains_db: list[dict[str, Any]] = []
    orig_call = g.call

    def fluid_rail_call(cmd: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = args or {}
        if cmd == "scan_resources":
            out = orig_call(cmd, args)
            rad = float(args.get("radius") or 512)
            out["clusters"] = [cl for cl in out.get("clusters", []) if float(cl.get("dist", 0)) <= rad]
            return out
        if cmd == "setup_train":
            rec = {
                "id": len(trains_db) + 1, "pos": args["pos"], "records": args["records"],
                "fluid_wagons": 2, "cargo_wagons": 0, "fluids": {"crude-oil": 80000},
                "fueled": int(args.get("fuel_count", 0)) * 2 if args.get("insert_fuel") else 0,
                "auto": args.get("auto", True),
            }
            trains_db.append(rec)
            return {
                "ok": True, "train_id": rec["id"], "carriages": 4, "cargo_wagons": 0, "fluid_wagons": 2,
                "fueled": rec["fueled"], "manual_mode": not rec["auto"], "state": "on_the_path", "has_path": True,
            }
        if cmd == "trains_status":
            return {"trains": trains_db, "stops": []}
        return orig_call(cmd, args)

    g.call = fluid_rail_call  # type: ignore[method-assign]
    c.init_main_bus(0, 0, [])
    c.build_smelting_line("iron-ore", 0.5)

    res = c.build_rail_supply("crude-oil", rate=30.0, max_radius=1200, wagons=2, build_mode="instant", signals=True)
    assert res["ok"], res
    rail = res["rail"]
    assert rail["is_fluid"] is True
    assert rail["unload_pipes"] > 0 and rail["unload_belts"] == 0
    assert rail["signals"] >= 2 and rail["signals"] % 2 == 0
    assert rail["train"]["ok"] and rail["train"]["fluid_wagons"] == 2
    assert any(m.kind == "fluid_tank" for m in c.bm.state.detached)  # type: ignore[union-attr]
    built_names = {e["n"] for _, e in g.built}
    assert {FLUID_WAGON, PUMP, STORAGE_TANK, "pumpjack", RAIL_SIGNAL} <= built_names
    assert c.bm.validate().ok  # type: ignore[union-attr]

    st = c.trains_status()
    assert st["pending_activation"] == []
    assert st["ai_lines"][0]["is_fluid"] is True and st["ai_lines"][0]["signals"] == rail["signals"]
    assert st["trains"][0]["fluid_wagons"] == 2 and st["trains"][0]["fluids"] == {"crude-oil": 80000}


def test_deferred_train_activation_ghost_and_character_modes(tmp_path: Path) -> None:
    """ghost / character 延迟激活闭环：建站时车厢未建成自动持久化挂起，建成后 activate_trains 补发燃料请求或派角色加油并切自动。"""
    from server.execution.runtime import FactoryRuntime as Commander
    from server.core.config import Settings

    c, g = _make(tmp_path)
    g.ores = {
        "iron-ore": (560, 180, 610, 230),
        "copper-ore": (40, 120, 90, 170),
        "coal": (-80, 120, -30, 170),
    }

    locos_built = {"ready": False}
    setup_calls: list[dict[str, Any]] = []
    agent_calls: list[tuple[str, dict[str, Any]]] = []
    orig_call = g.call

    def deferred_call(cmd: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = args or {}
        if cmd == "scan_resources":
            out = orig_call(cmd, args)
            rad = float(args.get("radius") or 512)
            out["clusters"] = [cl for cl in out.get("clusters", []) if float(cl.get("dist", 0)) <= rad]
            return out
        if cmd == "setup_train":
            setup_calls.append(dict(args))
            if not locos_built["ready"]:
                return {"ok": False, "reason": "未找到机车（尚为虚影）"}
            return {
                "ok": True, "train_id": len(setup_calls), "carriages": 4, "cargo_wagons": 2, "fluid_wagons": 0,
                "fueled": 0, "fuel_requested": 300 if args.get("request_fuel") else 0,
                "manual_mode": False, "state": "on_the_path", "has_path": True,
            }
        if cmd == "control_agent":
            agent_calls.append((str(args.get("action")), dict(args.get("params") or {})))
            return {"ok": True}
        if cmd == "trains_status":
            return {"trains": [], "stops": []}
        return orig_call(cmd, args)

    g.call = deferred_call  # type: ignore[method-assign]
    c.init_main_bus(0, 0, [])
    c.build_smelting_line("copper-ore", 0.5)

    # 1) ghost 模式：机车尚为虚影 → 挂起并持久化，trains_status 显示待激活
    res_g = c.build_rail_supply("iron-ore", rate=15.0, max_radius=1200, wagons=2, build_mode="ghost")
    assert res_g["ok"]
    assert res_g["rail"]["train"]["activated"] is False
    assert res_g["rail"]["train"]["pending_mode"] == "ghost"
    assert "activate_trains" in res_g["rail"]["train"]["hint"]
    assert len(c.trains_status()["pending_activation"]) == 1

    # 尚未建成时调用 activate_trains → 保持挂起
    act0 = c.activate_trains()
    assert act0["activated_count"] == 0 and act0["pending_count"] == 1

    # 模拟服务重启后重新加载 rail_supply.json，且机器人已建完机车
    c_reloaded = Commander(Settings(state_file=c.s.state_file), g, data=D)
    c_reloaded.live = True
    locos_built["ready"] = True
    act1 = c_reloaded.activate_trains()
    assert act1["activated_count"] == 1 and act1["pending_count"] == 0
    assert setup_calls[-1]["insert_fuel"] is False
    assert setup_calls[-1]["request_fuel"] is True
    assert setup_calls[-1]["auto"] is True
    assert c_reloaded.trains_status()["pending_activation"] == []
    # 幂等重调
    assert c_reloaded.activate_trains()["activated_count"] == 0

    # 2) character 模式：激活时 insert_fuel=False, request_fuel=False 并派零作弊角色加油（即使未 spawn 也不崩）
    locos_built["ready"] = False
    g.ores["stone"] = (620, 260, 670, 310)
    res_c = c_reloaded.build_rail_supply("stone", rate=15.0, max_radius=1200, wagons=2, build_mode="character")
    assert res_c["ok"] and res_c["rail"]["train"]["activated"] is False
    assert res_c["rail"]["train"]["pending_mode"] == "character"

    locos_built["ready"] = True
    agent_calls.clear()
    act2 = c_reloaded.activate_trains()
    assert act2["activated_count"] == 1 and act2["pending_count"] == 0
    assert setup_calls[-1]["insert_fuel"] is False
    assert setup_calls[-1]["request_fuel"] is False
    assert any(a == "refuel" and p.get("entity_names") == [LOCOMOTIVE] for a, p in agent_calls)
