"""Factorio 2.1 双轨右行（RHD）多车铁路网标准积木与同名供需站模板（Stage 4A）。

所有轨道几何严格遵循 Factorio 2.1.24 2×2 偶数轨格（中心为奇数坐标 2k+1, 2m+1）与 TURN_90 弯轨表：
- 双轨右行（RHD）中心距 DUAL_TRACK_SPACING = 6 格（中间净空 4 格，居中走 2×2 大型电线杆脊，两侧各留 1 格余量）；
  - 水平 E-W 双轨：北轨 cy=3 向西（W）、南轨 cy=9 向东（E），信号灯贴外侧（北 y=1 朝 W，南 y=10 朝 E）；
  - 竖直 N-S 双轨：西轨 cx=3 向南（S）、东轨 cx=9 向北（N），信号灯贴外侧（西 x=1 朝 S，东 x=10 朝 N）；
- T 字三向岔口：入口全用 rail-chain-signal、出口全用 rail-signal，加内部链式信号隔离不冲突直行/右转闭塞区，杜绝路口锁死；
- 同名供需站（[L] <item> / [U] <item> / [Refuel]），支持 1-2 与 1-4 单向快车（单机车 + N 货厢）：
  - 装货站 [L] <item>：全部缓冲箱红线汇入算术组合器（item / train_capacity → signal-L）接 train-stop 动态 trains_limit；
    货不满 1 车时 L=0 不招车，满 2 车时 L=2 招 2 车；
  - 卸货站 [U] <item>：缓冲箱红线入组合器 #1（total_capacity - item → signal-S）再入组合器 #2（signal-S / train_capacity → signal-L）
    接 train-stop 动态 trains_limit；满仓时 L=0，空出 2 车空间时 L=2；
  - 加油站 [Refuel]：配请求箱/缓冲箱（或钢箱）与机车燃料机械臂，供 Factorio 2.1 自动加油中断使用。
"""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData
from server.geometry.templates.base import (
    DIRV,
    E,
    Entity,
    Layout,
    LOGISTIC_CHESTS,
    N,
    OPPOSITE,
    Port,
    S,
    Tile,
    W,
    make,
)
from server.geometry.templates.rail import (
    CARGO_WAGON,
    CURVED_A,
    CURVED_B,
    LOCOMOTIVE,
    RAIL_CHAIN_SIGNAL,
    RAIL_SIGNAL,
    STRAIGHT_RAIL,
    TRAIN_STOP,
    TURN_90,
    build_turn,
    rail_entity,
)

DUAL_TRACK_SPACING = 6
CARGO_WAGON_SLOTS = 40
STEEL_CHEST_SLOTS = 48
CHEST_SLOTS: dict[str, int] = {
    "wooden-chest": 16,
    "iron-chest": 32,
    "steel-chest": 48,
    "passive-provider-chest": 48,
    "active-provider-chest": 48,
    "storage-chest": 48,
    "requester-chest": 48,
    "buffer-chest": 48,
}
ARITHMETIC_COMBINATOR = "arithmetic-combinator"
CONSTANT_COMBINATOR = "constant-combinator"
BIG_ELECTRIC_POLE = "big-electric-pole"
REFUEL_STATION_NAME = "[Refuel]"
CIRCUIT_WIRE_MAX_DIST = 9.0
TRACK_ONLY_ENTITIES = frozenset({STRAIGHT_RAIL, CURVED_A, CURVED_B})

# 从 Factorio 2.1.24 半径 R=13 圆弧与 TURN_90 精确预构建每种 (弯轨实体名, 16方向) 相对中心 (cx, cy) 的旋转不变真实占用格集
def _build_curve_rel_tiles(half_w: float = 1.1) -> dict[tuple[str, int], frozenset[Tile]]:
    rel_map: dict[tuple[str, int], frozenset[Tile]] = {}
    for (di, do), ((edx, edy), pieces) in TURN_90.items():
        p0 = (DIRV[di][0], DIRV[di][1])
        p1 = (edx - DIRV[do][0], edy - DIRV[do][1])
        cx = p0[0] + 13.0 * DIRV[do][0]
        cy = p0[1] + 13.0 * DIRV[do][1]
        v0 = (p0[0] - cx, p0[1] - cy)
        v1 = (p1[0] - cx, p1[1] - cy)
        for idx, (name, dx, dy, d, _) in enumerate(pieces):
            t0 = (math.pi / 2) * (idx / 4.0)
            t1 = (math.pi / 2) * ((idx + 1) / 4.0)
            pts = [
                (
                    cx + v0[0] * math.cos(t0 + (t1 - t0) * k / 16.0) + v1[0] * math.sin(t0 + (t1 - t0) * k / 16.0),
                    cy + v0[1] * math.cos(t0 + (t1 - t0) * k / 16.0) + v1[1] * math.sin(t0 + (t1 - t0) * k / 16.0),
                )
                for k in range(17)
            ]
            tiles: set[Tile] = set()
            for y in range(dy - 5, dy + 5):
                for x in range(dx - 5, dx + 5):
                    for ax, ay in pts:
                        nx = max(float(x), min(float(x + 1), ax))
                        ny = max(float(y), min(float(y + 1), ay))
                        if math.hypot(ax - nx, ay - ny) < half_w:
                            tiles.add((x - dx, y - dy))
                            break
            rel_map[(name, d)] = frozenset(tiles)
    return rel_map


_CURVE_REL_TILES_BY_ND: dict[tuple[str, int], frozenset[Tile]] = _build_curve_rel_tiles()

# 内置常见大宗物品堆叠数回退表（当离线 GameData.items 未包含该物品原型时使用）
DEFAULT_STACK_SIZES: dict[str, int] = {
    "iron-ore": 50,
    "copper-ore": 50,
    "coal": 50,
    "stone": 50,
    "uranium-ore": 50,
    "tungsten-ore": 50,
    "calcite": 50,
    "scrap": 50,
    "holmium-ore": 50,
    "iron-plate": 100,
    "copper-plate": 100,
    "steel-plate": 100,
    "stone-brick": 100,
    "plastic-bar": 100,
    "sulfur": 50,
    "iron-gear-wheel": 100,
    "copper-cable": 200,
    "electronic-circuit": 200,
    "advanced-circuit": 200,
    "processing-unit": 100,
    "battery": 200,
    "low-density-structure": 10,
    "solid-fuel": 50,
    "rocket-fuel": 10,
    "nuclear-fuel": 1,
    "wood": 100,
}

_DIR_STR_MAP: dict[str, int] = {
    "n": N, "north": N,
    "e": E, "east": E,
    "s": S, "south": S,
    "w": W, "west": W,
}


def _norm_dir(direction: int | str) -> int:
    if isinstance(direction, str):
        d = _DIR_STR_MAP.get(direction.strip().lower())
        if d is None:
            raise ValueError(f"不支持的方向名：{direction!r}（仅支持 N/E/S/W）")
        return d
    if direction not in (N, E, S, W):
        raise ValueError(f"不支持的方向枚举：{direction!r}（仅支持 N=0, E=4, S=8, W=12）")
    return direction


def load_station_name(item: str) -> str:
    """标准共享装货站名：`[L] <item>`。"""
    clean = item.strip()
    if not clean:
        raise ValueError("物品名不能为空")
    return f"[L] {clean}"


def unload_station_name(item: str) -> str:
    """标准共享卸货站名：`[U] <item>`。"""
    clean = item.strip()
    if not clean:
        raise ValueError("物品名不能为空")
    return f"[U] {clean}"


def item_stack_size(item: str, data: GameData, override: int | None = None) -> int:
    """查询物品单组堆叠数：优先 override → GameData.items → 常见大宗物品默认表 → 50。"""
    if override is not None:
        if override < 1:
            raise ValueError(f"stack_size 必须 ≥ 1，收到 {override}")
        return int(override)
    proto = data.items.get(item)
    if proto is not None and proto.stack_size > 0:
        return int(proto.stack_size)
    return int(DEFAULT_STACK_SIZES.get(item, 50))


def train_cargo_capacity(item: str, wagons: int, data: GameData, *, stack_size: int | None = None) -> int:
    """1-N 货运列车的单趟满载件数 = wagons × 40 格 × stack_size。"""
    if wagons < 1:
        raise ValueError(f"wagons 必须 ≥ 1，收到 {wagons}")
    return int(wagons) * CARGO_WAGON_SLOTS * item_stack_size(item, data, override=stack_size)


def _rhd_signal_tile(cx: int, cy: int, travel_d: int) -> Tile:
    """在奇数中心 (cx, cy) 的直轨右侧放置右行信号灯的格子坐标。"""
    if travel_d == E:
        return (cx, cy + 1)
    if travel_d == W:
        return (cx, cy - 2)
    if travel_d == N:
        return (cx + 1, cy)
    if travel_d == S:
        return (cx - 2, cy)
    raise ValueError(f"无效行驶方向：{travel_d}")


def _normalize_even_origin(lay: Layout) -> Layout:
    """平移布局到靠近 (0, 0) 的非负坐标，同时严格保持所有直轨左上角落在偶数格 (2k, 2m)。"""
    if not lay.entities:
        return lay
    x0, y0, _, _ = lay.bbox()
    sr = next((e for e in lay.entities if e.name == STRAIGHT_RAIL), None)
    dx = -x0
    dy = -y0
    if sr is not None:
        if (sr.x + dx) % 2 != 0:
            dx += 1
        if (sr.y + dy) % 2 != 0:
            dy += 1
    else:
        dx = -((x0 // 2) * 2)
        dy = -((y0 // 2) * 2)
    moved = lay.moved(dx, dy)
    # 规范化直轨方向为 N（竖直）或 E（水平），与 rail.py 保持一致
    norm_ents: list[Entity] = []
    for e in moved.entities:
        if e.name == STRAIGHT_RAIL and e.d in (S, W):
            norm_ents.append(e.model_copy(update={"d": N if e.d == S else E}))
        else:
            norm_ents.append(e)
    moved.entities = norm_ents
    return moved


def _spine_pole_offsets(length: int, pole_w: int, wire_dist: float) -> list[int]:
    """沿双轨中央脊计算电线杆左上角偏移列表（确保相邻间距 ≤ wire_dist 且与相邻段无缝连通）。"""
    step = max(2, int((wire_dist - 2.0) // 2) * 2)
    if length <= pole_w:
        return [0]
    start = 2 if length >= pole_w + 4 else 0
    xs: list[int] = [start]
    cur = start
    max_x = length - pole_w
    while cur + step <= max_x:
        cur += step
        xs.append(cur)
    # 末尾若距离段尾超过半跨距，补一根末尾电杆确保相邻段无缝拉线
    tail = max(0, max_x - (2 if max_x >= 4 else 0))
    if tail > xs[-1] and (length - xs[-1]) > step // 2:
        xs.append(tail)
    return sorted(set(xs))


# ---------------------------------------------------------------------------
# 标准 2.1 双轨右行（RHD）轨道积木：直段 / 90° 弯道 / T 字三向岔口
# ---------------------------------------------------------------------------


def build_dual_straight(
    length: int,
    direction: int | str,
    data: GameData,
    *,
    signal_spacing: int = 32,
    pole: str = BIG_ELECTRIC_POLE,
) -> Layout:
    """生成标准 2.1 双轨右行（RHD）直段（中心距 6 格、成对正向 rail-signal、中央 big-electric-pole 脊）。

    参数：
    - length: 轨道长度（格，≥ 2；奇数自动向上对齐偶数轨格）；
    - direction: E/W 生成水平双轨（北轨 cy=3 向 W、南轨 cy=9 向 E），N/S 生成竖直双轨（西轨 cx=3 向 S、东轨 cx=9 向 N）；
    - signal_spacing: 同向闭塞信号灯间距（格，默认 32）；
    - pole: 中央电杆脊类型（默认 big-electric-pole，2×2 居中于 4 格净空，距两侧轨道各留 1 格）。
    """
    if length < 2:
        raise ValueError(f"双轨直段长度必须 ≥ 2 格，收到 {length}")
    if signal_spacing < 4:
        raise ValueError(f"信号灯间距必须 ≥ 4 格，收到 {signal_spacing}")
    if pole not in data.poles:
        raise ValueError(f"未知电线杆：{pole}")

    d = _norm_dir(direction)
    n_rails = max(1, math.ceil(length / 2))
    actual_len = 2 * n_rails
    pspec = data.poles[pole]
    pw, ph = pspec.size
    if max(pw, ph) > 2:
        raise ValueError(f"双轨中央净空为 4 格，电杆 {pole} 尺寸 {pspec.size} 过大")

    ents: list[Entity] = []
    horiz = d in (E, W)

    # 1. 双轨直轨（6 格中心距：3 与 9 均为奇数，左上角 2 与 8 均为偶数）
    for k in range(n_rails):
        c = 2 * k + 1
        if horiz:
            ents.append(rail_entity(STRAIGHT_RAIL, c, 3, E, role="rail_westbound"))
            ents.append(rail_entity(STRAIGHT_RAIL, c, 9, E, role="rail_eastbound"))
        else:
            ents.append(rail_entity(STRAIGHT_RAIL, 3, c, N, role="rail_southbound"))
            ents.append(rail_entity(STRAIGHT_RAIL, 9, c, N, role="rail_northbound"))

    # 2. 成对正向 RHD 轨道信号灯（每对落在同一截面，严格位于各自前进方向右侧）
    sig_step = max(4, (signal_spacing // 2) * 2)
    sig_centers: list[int] = []
    if actual_len < sig_step:
        sig_centers.append(2 * (n_rails // 2) + 1)
    else:
        first_c = 3 if actual_len >= 6 else 1
        c = first_c
        while c < actual_len:
            sig_centers.append(c)
            c += sig_step
    for sc in sig_centers:
        if horiz:
            sx_e, sy_e = _rhd_signal_tile(sc, 9, E)
            sx_w, sy_w = _rhd_signal_tile(sc, 3, W)
            ents.append(make(data, RAIL_SIGNAL, sx_e, sy_e, E, role="signal"))
            ents.append(make(data, RAIL_SIGNAL, sx_w, sy_w, W, role="signal"))
        else:
            sx_s, sy_s = _rhd_signal_tile(3, sc, S)
            sx_n, sy_n = _rhd_signal_tile(9, sc, N)
            ents.append(make(data, RAIL_SIGNAL, sx_s, sy_s, S, role="signal"))
            ents.append(make(data, RAIL_SIGNAL, sx_n, sy_n, N, role="signal"))

    # 3. 中央电杆脊（位于轨道净空 4..7 正中 5..6）
    pole_offs = _spine_pole_offsets(actual_len, pw if horiz else ph, pspec.wire_distance)
    for po in pole_offs:
        if horiz:
            ents.append(make(data, pole, po, 5, N, role="power"))
        else:
            ents.append(make(data, pole, 5, po, N, role="power"))

    for e in ents:
        if e.name == STRAIGHT_RAIL:
            assert e.x % 2 == 0 and e.y % 2 == 0, f"直轨未对齐偶数格: {e}"

    return Layout(
        name=f"dual-straight-{actual_len}-{'ew' if horiz else 'ns'}",
        entities=ents,
        info={
            "kind": "dual_straight",
            "length": actual_len,
            "direction": d,
            "track_spacing": DUAL_TRACK_SPACING,
            "signal_pairs": len(sig_centers),
            "poles": len(pole_offs),
            "tracks": (
                {
                    "westbound": {"cy": 3, "d": W, "x_range": [1, actual_len - 1]},
                    "eastbound": {"cy": 9, "d": E, "x_range": [1, actual_len - 1]},
                }
                if horiz
                else {
                    "southbound": {"cx": 3, "d": S, "y_range": [1, actual_len - 1]},
                    "northbound": {"cx": 9, "d": N, "y_range": [1, actual_len - 1]},
                }
            ),
        },
    )


def build_dual_curve_90(
    data: GameData,
    turn: Literal["right", "left"] = "right",
    *,
    direction: int | str = E,
    pole: str = BIG_ELECTRIC_POLE,
) -> Layout:
    """生成标准 2.1 双轨右行（RHD）90° 弯道（内弯 + 外弯严格 0 碰撞、两端中心距 6 格、带正向信号灯与电杆脊）。

    参数：
    - data: GameData；
    - turn: "right"（顺时针右转）或 "left"（逆时针左转）；
    - direction: 驶入方向（默认 E：从西侧向东驶入，turn="right" 向南转出、turn="left" 向北转出）；
    - pole: 电杆类型（默认 big-electric-pole）。
    """
    if turn not in ("right", "left"):
        raise ValueError(f"turn 只能是 'right' 或 'left'，收到 {turn!r}")
    if pole not in data.poles:
        raise ValueError(f"未知电线杆：{pole}")
    d = _norm_dir(direction)

    # 基准弯道（k=0）：西侧 E-W 双轨（cy_W=3, cy_E=9）右转接南侧 N-S 双轨（cx_S=19, cx_N=25）
    base = Layout(name="dual-curve-base")
    # 内弯：E -> S，从 (5, 9) 弯到 (19, 23)，南端延伸到 (19, 27)
    for cx in (1, 3, 5):
        base.add(rail_entity(STRAIGHT_RAIL, cx, 9, E, role="rail_inner"))
    inner_ents, _ = build_turn(5, 9, E, S, role="rail_inner")
    for e in inner_ents:
        base.add(e)
    for cy in (25, 27):
        base.add(rail_entity(STRAIGHT_RAIL, 19, cy, S, role="rail_inner"))

    # 外弯：N -> W，从 (25, 17) 弯到 (11, 3)，南端引入 (25, 27..19)、西端引出 (9..1, 3)
    for cy in (27, 25, 23, 21, 19, 17):
        base.add(rail_entity(STRAIGHT_RAIL, 25, cy, N, role="rail_outer"))
    outer_ents, _ = build_turn(25, 17, N, W, role="rail_outer")
    for e in outer_ents:
        base.add(e)
    for cx in (9, 7, 5, 3, 1):
        base.add(rail_entity(STRAIGHT_RAIL, cx, 3, W, role="rail_outer"))

    # 两臂各 1 对正向 RHD 轨道信号灯
    base.add(make(data, RAIL_SIGNAL, *_rhd_signal_tile(3, 9, E), E, role="signal"))
    base.add(make(data, RAIL_SIGNAL, *_rhd_signal_tile(3, 3, W), W, role="signal"))
    base.add(make(data, RAIL_SIGNAL, *_rhd_signal_tile(19, 25, S), S, role="signal"))
    base.add(make(data, RAIL_SIGNAL, *_rhd_signal_tile(25, 25, N), N, role="signal"))

    # 电杆脊：西脊 (1, 5) 与南脊 (21, 25) 距离 28.28 <= 32；短导线电杆自动沿弯心净空补桥接杆
    wire = data.poles[pole].wire_distance
    pw, ph = data.poles[pole].size
    base.add(make(data, pole, 1, 5, N, role="power"))
    if wire < 29.0:
        if max(pw, ph) <= 1:
            for px, py in ((7, 5), (12, 7), (16, 10), (20, 15), (21, 20)):
                base.add(make(data, pole, px, py, N, role="power"))
        else:
            # 2×2 变电站（wire=18）：弯心净空 (16, 9) 单跳连通两端（距离 15.52 / 16.76 <= 18）
            base.add(make(data, pole, 16, 9, N, role="power"))
    base.add(make(data, pole, 21, 25, N, role="power"))

    # 旋转索引：每个双轨 90° 弯道天然双向对称（正向右转 == 反向左转）
    # (E, right)/(N, left) -> k=0；(S, right)/(E, left) -> k=1；(W, right)/(S, left) -> k=2；(N, right)/(W, left) -> k=3
    rot_map: dict[tuple[int, str], int] = {
        (E, "right"): 0, (N, "left"): 0,
        (S, "right"): 1, (E, "left"): 1,
        (W, "right"): 2, (S, "left"): 2,
        (N, "right"): 3, (W, "left"): 3,
    }
    k = rot_map[(d, turn)]
    out = _normalize_even_origin(base.rotated(k))
    out.name = f"dual-curve-90-{turn}-d{d}"
    out.info = {
        "kind": "dual_curve_90",
        "turn": turn,
        "direction": d,
        "rotation_steps": k,
        "track_spacing": DUAL_TRACK_SPACING,
        "signal_count": sum(1 for e in out.entities if e.name == RAIL_SIGNAL),
    }
    return out


def build_dual_t_junction(
    data: GameData,
    *,
    direction: int | str = E,
    pole: str = BIG_ELECTRIC_POLE,
) -> Layout:
    """生成标准 2.1 双轨右行（RHD）T 字三向岔口（入口链式信号 + 出口普通信号 + 内部隔离链式信号，防锁死）。

    基准朝向（direction=E）：
    - 主干水平 E-W：北轨 cy=3（W）、南轨 cy=9（E），宽度 44 格（cx = 1..43）；
    - 支线朝南 N-S：西轨 cx=19（S）、东轨 cx=25（N），高度 28 格（cy = 17..27）；
    - 全部 6 个方向通路完备（W→E、E→W、W→S、S→E、E→S、S→W）；
    - 3 处入口均布 rail-chain-signal、3 处出口均布 rail-signal，加 3 座内部 rail-chain-signal 隔离平行动线；
    - 3 臂中央电杆脊（big-electric-pole）呈单连通网，所有信号灯与电杆 0 碰撞。
    """
    if pole not in data.poles:
        raise ValueError(f"未知电线杆：{pole}")
    d = _norm_dir(direction)

    cy_w, cy_e = 3, 9
    cx_s, cx_n = 19, 25

    base = Layout(name="dual-t-junction-base")
    seen_straight: set[tuple[int, int, int]] = set()

    def add_straight(cx: int, cy: int, sd: int, role: str) -> None:
        key = (cx, cy, N if sd in (N, S) else E)
        if key not in seen_straight:
            seen_straight.add(key)
            base.add(rail_entity(STRAIGHT_RAIL, cx, cy, sd, role=role))

    # 1. 主干水平双轨 + 支线竖直双轨
    for cx in range(1, 44, 2):
        add_straight(cx, cy_w, W, "rail_trunk_w")
        add_straight(cx, cy_e, E, "rail_trunk_e")
    for cy in range(17, 28, 2):
        add_straight(cx_s, cy, S, "rail_branch_s")
        add_straight(cx_n, cy, N, "rail_branch_n")

    # 2. 4 组 90° 转向弯轨（仅添加弯轨节，起终点直轨已在上面去重添加）
    turns = [
        ("turn_w_to_s", (cx_s - 14, cy_e), E, S),  # (5, 9)  -> (19, 23) 右转
        ("turn_n_to_e", (cx_n, cy_e + 14), N, E),  # (25, 23)-> (39, 9)  右转
        ("turn_e_to_s", (cx_s + 14, cy_w), W, S),  # (33, 3) -> (19, 17) 左转跨东行线
        ("turn_n_to_w", (cx_n, cy_w + 14), N, W),  # (25, 17)-> (11, 3)  左转跨东行线
    ]
    for role, (ox, oy), d_in, d_out in turns:
        t_ents, _ = build_turn(ox, oy, d_in, d_out, role=role)
        for e in t_ents[:-1]:
            base.add(e)

    # 3. 三臂入口链式信号（rail-chain-signal）+ 出口普通信号（rail-signal）
    # 西臂：东行入口链式、西行出口普通
    base.add(make(data, RAIL_CHAIN_SIGNAL, *_rhd_signal_tile(3, cy_e, E), E, role="signal_entry"))
    base.add(make(data, RAIL_SIGNAL, *_rhd_signal_tile(3, cy_w, W), W, role="signal_exit"))
    # 东臂：西行入口链式、东行出口普通
    base.add(make(data, RAIL_CHAIN_SIGNAL, *_rhd_signal_tile(41, cy_w, W), W, role="signal_entry"))
    base.add(make(data, RAIL_SIGNAL, *_rhd_signal_tile(41, cy_e, E), E, role="signal_exit"))
    # 南臂：北行入口链式、南行出口普通
    base.add(make(data, RAIL_CHAIN_SIGNAL, *_rhd_signal_tile(cx_n, 25, N), N, role="signal_entry"))
    base.add(make(data, RAIL_SIGNAL, *_rhd_signal_tile(cx_s, 25, S), S, role="signal_exit"))

    # 4. 内部链式信号：隔离主干双向与左右转交叉区，提高并行吞吐且绝不锁死
    base.add(make(data, RAIL_CHAIN_SIGNAL, *_rhd_signal_tile(21, cy_w, W), W, role="signal_internal"))
    base.add(make(data, RAIL_CHAIN_SIGNAL, *_rhd_signal_tile(17, cy_e, E), E, role="signal_internal"))
    base.add(make(data, RAIL_CHAIN_SIGNAL, *_rhd_signal_tile(27, cy_e, E), E, role="signal_internal"))

    # 5. 三臂中央电杆脊（big-electric-pole 间距 28.28 <= 32 单网直连；短导线电杆自动沿外侧/中央净空补中继）
    wire = data.poles[pole].wire_distance
    pw, ph = data.poles[pole].size
    base.add(make(data, pole, 1, 5, N, role="power"))
    base.add(make(data, pole, 41, 5, N, role="power"))
    base.add(make(data, pole, 21, 25, N, role="power"))
    if wire < 29.0:
        if max(pw, ph) <= 1:
            for px, py in (
                (7, 5), (7, 11), (11, 14), (15, 19), (21, 20),
                (28, 19), (33, 14), (37, 11), (37, 5),
            ):
                base.add(make(data, pole, px, py, N, role="power"))
        else:
            # 2×2 变电站（wire=18）：左右对称中继 (9, 13) 与 (33, 13)，严格避开全部 R=13 弯轨弧线
            base.add(make(data, pole, 9, 13, N, role="power"))
            base.add(make(data, pole, 33, 13, N, role="power"))

    k = {E: 0, S: 1, W: 2, N: 3}[d]
    out = _normalize_even_origin(base.rotated(k))
    out.name = f"dual-t-junction-d{d}"
    out.info = {
        "kind": "dual_t_junction",
        "direction": d,
        "rotation_steps": k,
        "track_spacing": DUAL_TRACK_SPACING,
        "entry_chain_signals": sum(1 for e in out.entities if e.role == "signal_entry"),
        "exit_rail_signals": sum(1 for e in out.entities if e.role == "signal_exit"),
        "internal_chain_signals": sum(1 for e in out.entities if e.role == "signal_internal"),
    }
    return out


# ---------------------------------------------------------------------------
# 同名供需站（[L] <item> / [U] <item> / [Refuel]）与动态 trains_limit 电路
# ---------------------------------------------------------------------------


class NetworkStationSpec(BaseModel):
    """多车双轨网同名站台规格（支持 1-2 与 1-4 单向快车 + 组合器动态信号 L 限车）。"""

    mode: Literal["load", "unload", "refuel"]
    item: str = "iron-plate"
    station: str | None = None
    wagons: int = Field(default=2, ge=1, le=4)
    facing: Literal[4, 12] = W
    belt: str = "fast-transport-belt"
    inserter: str = "fast-inserter"
    pole: str = "medium-electric-pole"
    chest: str = "steel-chest"
    bar: int | None = Field(default=16, ge=1, le=48)
    stack_size: int | None = Field(default=None, ge=1)
    max_trains: int = Field(default=2, ge=1, le=10)
    # 仅加油站 [Refuel] 使用
    fuel_item: str = "rocket-fuel"
    fuel_request_count: int | None = Field(default=None, ge=1)
    refuel_chest: str = "requester-chest"
    trains_limit: int = Field(default=1, ge=1, le=10)

    def resolved_station_name(self) -> str:
        if self.station and self.station.strip():
            return self.station.strip()
        if self.mode == "load":
            return load_station_name(self.item)
        if self.mode == "unload":
            return unload_station_name(self.item)
        return REFUEL_STATION_NAME


def _belt_chain(data: GameData, belt: str, pts: list[tuple[int, int, int]], role: str) -> list[Entity]:
    return [make(data, belt, x, y, d, role=role) for x, y, d in pts]


def _flip_station_180(
    lay: Layout,
    width: int,
    height: int,
    train_local: list[dict[str, Any]],
    rail_entry: dict[str, Any],
    rail_exit: dict[str, Any],
) -> tuple[Layout, list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """绕 (width, height) 中心旋转 180°（W → E），同步严格变换全部实体、端口、电路坐标与车厢位姿。"""
    rot_d = {N: S, S: N, E: W, W: E}
    flipped = lay.rotated(2).moved(width, height)
    # 直轨方向保持 E（水平）
    norm_ents: list[Entity] = []
    for e in flipped.entities:
        if e.name == STRAIGHT_RAIL:
            norm_ents.append(e.model_copy(update={"d": E}))
        else:
            norm_ents.append(e)
    flipped.entities = norm_ents
    new_train = [
        {
            "name": c["name"],
            "cx": width - int(c["cx"]),
            "cy": height - int(c["cy"]),
            "d": rot_d[int(c["d"])],
        }
        for c in train_local
    ]
    new_entry = {
        "cx": width - int(rail_entry["cx"]),
        "cy": height - int(rail_entry["cy"]),
        "d": rot_d[int(rail_entry["d"])],
    }
    new_exit = {
        "cx": width - int(rail_exit["cx"]),
        "cy": height - int(rail_exit["cy"]),
        "d": rot_d[int(rail_exit["d"])],
    }
    return flipped, new_train, new_entry, new_exit


def _build_cargo_network_station(spec: NetworkStationSpec, data: GameData) -> Layout:
    """构造单向 1-N（1-2 / 1-4）共享同名装/卸货站 + 动态 trains_limit 信号 L 算术组合器电路。"""
    if spec.mode not in ("load", "unload"):
        raise ValueError(f"货运站模式只能是 load 或 unload，收到 {spec.mode!r}")
    if spec.pole not in data.poles:
        raise ValueError(f"未知电线杆：{spec.pole}")
    if max(data.poles[spec.pole].size) > 1:
        raise ValueError(f"货运站台需使用 1×1 电线杆（small-electric-pole / medium-electric-pole），收到 {spec.pole}")
    if spec.belt not in data.belts:
        raise ValueError(f"未知传送带：{spec.belt}")

    n_wag = spec.wagons
    st_name = spec.resolved_station_name()
    splitter = data.splitter_for(spec.belt)
    small_pole = data.poles[spec.pole].supply_distance < 3.0
    st_x = 6
    wagon_xs = [st_x + 8 + 7 * i for i in range(n_wag)]  # 14, 21, 28, 35
    last_wagon_end = wagon_xs[-1] + 5                    # 26 (1-2) / 40 (1-4)
    # 轨道延伸到车尾后至少 5 格以放入口信号灯，总宽度保持偶数
    n_rails = (last_wagon_end + 6 + 1) // 2
    width = n_rails * 2                                  # 32 (1-2) / 46 (1-4)
    belt_rows = 2 * math.ceil(n_wag / 2)                 # 2 (1-2) / 4 (1-4)
    raw_height = 9 + belt_rows                           # 11 (1-2) / 13 (1-4)
    height = raw_height + (raw_height % 2)               # 12 (1-2) / 14 (1-4)，保证 180° 旋转偶对齐

    lay = Layout(name=f"net-{spec.mode}-{spec.item}-1x{n_wag}")

    # 1. 单向直轨（cy=5，占 y=4..5）
    for k in range(n_rails):
        lay.add(rail_entity(STRAIGHT_RAIL, 2 * k + 1, 5, E, role="rail"))

    # 2. 进出站单向 RHD 信号灯（西行右侧为 y=3）
    exit_sig_cx = 3
    entry_sig_cx = width - 3  # 29 (1-2) / 43 (1-4)，严格在车尾后 3 格
    lay.add(make(data, RAIL_SIGNAL, *_rhd_signal_tile(exit_sig_cx, 5, W), W, role="signal_exit"))
    lay.add(make(data, RAIL_SIGNAL, *_rhd_signal_tile(entry_sig_cx, 5, W), W, role="signal_entry"))

    # 3. 货厢机械臂、缓冲箱（相邻红线菊花链，单跳 ≤ 2 格）、带侧机械臂与供电电杆
    ins_dir = S if spec.mode == "load" else N
    chest_max_slots = CHEST_SLOTS.get(spec.chest, STEEL_CHEST_SLOTS)
    effective_bar = min(spec.bar, chest_max_slots) if spec.bar is not None else None
    buffer_chests: list[Entity] = []
    pole_xs: list[int] = []
    for wx0 in wagon_xs:
        skip_x = wx0 + 2 if small_pole else -1
        for x in range(wx0, wx0 + 6):
            if x == skip_x:
                pole_xs.append(x)
                continue
            lay.add(make(data, spec.inserter, x, 6, ins_dir, role="wag_ins"))
            ch_circuit: dict[str, object] = {"read_contents": True}
            if buffer_chests:
                prev_ch = buffer_chests[-1]
                ch_circuit["wires"] = [[prev_ch.x, prev_ch.y]]
            ch = lay.add(make(data, spec.chest, x, 7, N, bar=effective_bar, circuit=ch_circuit, role="buffer"))
            buffer_chests.append(ch)
            lay.add(make(data, spec.inserter, x, 8, ins_dir, role="belt_ins"))
        if not small_pole:
            pole_xs.append(wx0 - 1)
    pole_xs.append(wagon_xs[-1] + 6)
    if small_pole:
        for i in range(n_wag - 1):
            pole_xs.append(wagon_xs[i] + 6)
        pole_xs.append(wagon_xs[0] - 1)
    # 组合器区专用电杆（保证大小中电杆全覆盖且与站台电杆单网连通）
    pole_xs.extend([10, 8] if small_pole else [10])
    pole_xs = sorted(set(pole_xs))
    for px in pole_xs:
        if px == 8:
            # 避开 (7..9, 6..7) 的 1×2 算术组合器，小电杆落在 (8, 8)
            lay.add(make(data, spec.pole, 8, 8, N, role="power"))
        else:
            lay.add(make(data, spec.pole, px, 7, N, role="power"))

    # 4. 算术组合器动态 trains_limit 电路（100% 匹配 builder.lua B.apply_circuit / B.apply_circuit_limit，所有导线 ≤ 9 格）
    st_size = item_stack_size(spec.item, data, override=spec.stack_size)
    train_cap = train_cargo_capacity(spec.item, n_wag, data, stack_size=st_size)
    slots_per_chest = effective_bar if effective_bar is not None else chest_max_slots
    buffer_cap = len(buffer_chests) * slots_per_chest * st_size
    first_chest_pt = [buffer_chests[0].x, buffer_chests[0].y]

    if spec.mode == "load":
        # 装货站：缓冲箱红线链 → 算术组合器输入端（item / train_capacity -> signal-L）→ 站牌
        calc_comb = lay.add(
            make(
                data,
                ARITHMETIC_COMBINATOR,
                8,
                6,
                N,
                circuit={
                    "kind": "arithmetic",
                    "mode": "load_limit",
                    "first_signal": {"type": "item", "name": spec.item},
                    "operation": "/",
                    "second_constant": train_cap,
                    "output_signal": {"type": "virtual", "name": "signal-L"},
                    "wires": [first_chest_pt],
                    "src_end": "in",
                },
                role="limit_calc",
            )
        )
    else:
        # 卸货站：常量组合器给 signal-C = buffer_cap → 组合器 1 (signal-C - item -> signal-S)
        #        → 组合器 2 (signal-S / train_cap -> signal-L，显式 in←out 接线) → 站牌
        const_comb = lay.add(
            make(
                data,
                CONSTANT_COMBINATOR,
                9,
                8,
                N,
                circuit={
                    "kind": "constant",
                    "mode": "unload_capacity",
                    "signals": {"signal-C": buffer_cap},
                },
                role="limit_const",
            )
        )
        sub_comb = lay.add(
            make(
                data,
                ARITHMETIC_COMBINATOR,
                9,
                6,
                N,
                circuit={
                    "kind": "arithmetic",
                    "mode": "unload_space",
                    "first_signal": {"type": "virtual", "name": "signal-C"},
                    "operation": "-",
                    "second_signal": {"type": "item", "name": spec.item},
                    "output_signal": {"type": "virtual", "name": "signal-S"},
                    "wires": [first_chest_pt, [const_comb.x, const_comb.y]],
                    "src_end": "in",
                },
                role="limit_sub",
            )
        )
        calc_comb = lay.add(
            make(
                data,
                ARITHMETIC_COMBINATOR,
                7,
                6,
                N,
                circuit={
                    "kind": "arithmetic",
                    "mode": "unload_limit",
                    "first_signal": {"type": "virtual", "name": "signal-S"},
                    "operation": "/",
                    "second_constant": train_cap,
                    "output_signal": {"type": "virtual", "name": "signal-L"},
                    "src": [sub_comb.x, sub_comb.y],
                    "src_end": "in",
                    "dst_end": "out",
                },
                role="limit_calc",
            )
        )

    # 5. 同名火车站（set_trains_limit=True, trains_limit_signal="signal-L"）
    lay.add(
        Entity(
            name=TRAIN_STOP,
            x=st_x,
            y=2,
            w=2,
            h=2,
            d=W,
            station=st_name,
            trains_limit=0,
            circuit_limit=(calc_comb.x, calc_comb.y, "signal-L", spec.max_trains),
            circuit={
                "kind": "train_limit",
                "set_trains_limit": True,
                "trains_limit_signal": "signal-L",
                "max_trains": spec.max_trains,
                "src": [calc_comb.x, calc_comb.y],
                "dst_end": "out",
            },
            role="station",
        )
    )

    # 6. 传送带与均衡分流器（每 2 节货厢汇为 1 条全速均衡带：1-2 车 1 口、1-4 车 2 口）
    belt_rate = data.belts[spec.belt].items_per_s
    port_x = 10
    split_x = 12
    for pair_idx in range(0, n_wag, 2):
        y_top = 9 + pair_idx
        w_a = wagon_xs[pair_idx]
        has_pair = (pair_idx + 1) < n_wag
        p_name = f"{'in' if spec.mode == 'load' else 'out'}_{pair_idx // 2}"

        if not has_pair:
            # 奇数末节货厢：单带直连港口
            if spec.mode == "unload":
                pts: list[tuple[int, int, int]] = [(x, 9, W) for x in range(w_a + 5, w_a - 1, -1)]
                if y_top > 9:
                    pts += [(w_a - 1, y, S) for y in range(9, y_top)]
                    pts += [(x, y_top, W) for x in range(w_a - 1, port_x - 1, -1)]
                else:
                    pts += [(x, 9, W) for x in range(w_a - 1, port_x - 1, -1)]
                for e in _belt_chain(data, spec.belt, pts, "belt"):
                    lay.add(e)
                lay.ports.append(
                    Port(kind="out", name=p_name, items=[spec.item], x=port_x, y=y_top, d=W, rate=belt_rate, external=True)
                )
            else:
                pts = []
                if y_top > 9:
                    pts += [(x, y_top, E) for x in range(port_x, w_a - 1)]
                    pts += [(w_a - 1, y, N) for y in range(y_top, 9, -1)]
                    pts += [(x, 9, E) for x in range(w_a - 1, w_a + 6)]
                else:
                    pts += [(x, 9, E) for x in range(port_x, w_a + 6)]
                for e in _belt_chain(data, spec.belt, pts, "belt"):
                    lay.add(e)
                lay.ports.append(
                    Port(kind="in", name=p_name, items=[spec.item], x=port_x, y=y_top, d=E, rate=belt_rate, external=True)
                )
        else:
            w_b = wagon_xs[pair_idx + 1]
            y_bot = y_top + 1
            if spec.mode == "unload":
                # A 车厢 → y_top → 分流器北口；B 车厢 → y_bot → 分流器南口
                pts_a: list[tuple[int, int, int]] = [(x, 9, W) for x in range(w_a + 5, w_a - 1, -1)]
                if y_top > 9:
                    pts_a += [(w_a - 1, y, S) for y in range(9, y_top)]
                    pts_a += [(x, y_top, W) for x in range(w_a - 1, split_x, -1)]
                else:
                    pts_a += [(x, 9, W) for x in range(w_a - 1, split_x, -1)]
                pts_b: list[tuple[int, int, int]] = [(x, 9, W) for x in range(w_b + 5, w_b - 1, -1)]
                pts_b += [(w_b - 1, y, S) for y in range(9, y_bot)]
                pts_b += [(x, y_bot, W) for x in range(w_b - 1, split_x, -1)]
                for e in _belt_chain(data, spec.belt, pts_a + pts_b, "belt"):
                    lay.add(e)
                lay.add(make(data, splitter, split_x, y_top, W, role="balance"))
                lay.add(make(data, spec.belt, 11, y_top, W, role="belt"))
                lay.add(make(data, spec.belt, port_x, y_top, W, role="belt"))
                lay.ports.append(
                    Port(kind="out", name=p_name, items=[spec.item], x=port_x, y=y_top, d=W, rate=belt_rate, external=True)
                )
            else:
                lay.add(make(data, spec.belt, port_x, y_top, E, role="belt"))
                lay.add(make(data, spec.belt, 11, y_top, E, role="belt"))
                lay.add(make(data, splitter, split_x, y_top, E, role="balance"))
                pts_a = []
                if y_top > 9:
                    pts_a += [(x, y_top, E) for x in range(split_x + 1, w_a - 1)]
                    pts_a += [(w_a - 1, y, N) for y in range(y_top, 9, -1)]
                    pts_a += [(x, 9, E) for x in range(w_a - 1, w_a + 6)]
                else:
                    pts_a += [(x, 9, E) for x in range(split_x + 1, w_a + 6)]
                pts_b = [(x, y_bot, E) for x in range(split_x + 1, w_b - 1)]
                pts_b += [(w_b - 1, y, N) for y in range(y_bot, 9, -1)]
                pts_b += [(x, 9, E) for x in range(w_b - 1, w_b + 6)]
                for e in _belt_chain(data, spec.belt, pts_a + pts_b, "belt"):
                    lay.add(e)
                lay.ports.append(
                    Port(kind="in", name=p_name, items=[spec.item], x=port_x, y=y_top, d=E, rate=belt_rate, external=True)
                )

    # 7. 单向 1-N 列车车厢本地位姿（全朝车头方向）
    loco_cx = st_x + 4  # 10（停站车头对齐 train-stop 中心）
    train_local: list[dict[str, Any]] = [
        {"name": LOCOMOTIVE, "cx": loco_cx, "cy": 5, "d": W},
        *[{"name": CARGO_WAGON, "cx": wx0 + 3, "cy": 5, "d": W} for wx0 in wagon_xs],
    ]
    rail_entry = {"cx": width - 1, "cy": 5, "d": W}
    rail_exit = {"cx": 1, "cy": 5, "d": W}

    if spec.facing == E:
        lay, train_local, rail_entry, rail_exit = _flip_station_180(
            lay, width, height, train_local, rail_entry, rail_exit
        )

    for e in lay.entities:
        if e.name in (STRAIGHT_RAIL, TRAIN_STOP):
            assert e.x % 2 == 0 and e.y % 2 == 0, f"车站铁轨/站牌未对齐偶数格: {e}"

    lay.info = {
        "kind": f"network_{spec.mode}_station",
        "mode": spec.mode,
        "item": spec.item,
        "station": st_name,
        "wagons": n_wag,
        "train_config": f"1-{n_wag}",
        "facing": spec.facing,
        "stack_size": st_size,
        "train_capacity": train_cap,
        "buffer_capacity": buffer_cap,
        "buffer_chests": len(buffer_chests),
        "max_trains": spec.max_trains,
        "limit_signal": "signal-L",
        "width": width,
        "height": height,
        "rail_entry": rail_entry,
        "rail_exit": rail_exit,
        "train_local": train_local,
    }
    return lay


def build_network_load_station(
    item_or_spec: str | NetworkStationSpec,
    data: GameData,
    *,
    wagons: int = 2,
    facing: Literal[4, 12] = W,
    belt: str = "fast-transport-belt",
    inserter: str = "fast-inserter",
    pole: str = "medium-electric-pole",
    chest: str = "steel-chest",
    bar: int | None = 16,
    stack_size: int | None = None,
    max_trains: int = 2,
    station: str | None = None,
) -> Layout:
    """构造共享同名装货站 `[L] <item>`（支持 1-2 / 1-4 单向列车与动态 `signal-L` 限车电路）。"""
    if isinstance(item_or_spec, NetworkStationSpec):
        spec = item_or_spec.model_copy(update={"mode": "load"})
    else:
        spec = NetworkStationSpec(
            mode="load",
            item=item_or_spec,
            station=station,
            wagons=wagons,
            facing=facing,
            belt=belt,
            inserter=inserter,
            pole=pole,
            chest=chest,
            bar=bar,
            stack_size=stack_size,
            max_trains=max_trains,
        )
    return _build_cargo_network_station(spec, data)


def build_network_unload_station(
    item_or_spec: str | NetworkStationSpec,
    data: GameData,
    *,
    wagons: int = 2,
    facing: Literal[4, 12] = W,
    belt: str = "fast-transport-belt",
    inserter: str = "fast-inserter",
    pole: str = "medium-electric-pole",
    chest: str = "steel-chest",
    bar: int | None = 16,
    stack_size: int | None = None,
    max_trains: int = 2,
    station: str | None = None,
) -> Layout:
    """构造共享同名卸货站 `[U] <item>`（支持 1-2 / 1-4 单向列车与剩余空仓动态 `signal-L` 限车电路）。"""
    if isinstance(item_or_spec, NetworkStationSpec):
        spec = item_or_spec.model_copy(update={"mode": "unload"})
    else:
        spec = NetworkStationSpec(
            mode="unload",
            item=item_or_spec,
            station=station,
            wagons=wagons,
            facing=facing,
            belt=belt,
            inserter=inserter,
            pole=pole,
            chest=chest,
            bar=bar,
            stack_size=stack_size,
            max_trains=max_trains,
        )
    return _build_cargo_network_station(spec, data)


def build_refuel_station(
    data_or_spec: GameData | NetworkStationSpec,
    data: GameData | None = None,
    *,
    fuel_item: str = "rocket-fuel",
    wagons: int = 2,
    facing: Literal[4, 12] = W,
    inserter: str = "fast-inserter",
    pole: str = "medium-electric-pole",
    chest: str = "requester-chest",
    belt: str = "fast-transport-belt",
    fuel_request_count: int | None = None,
    trains_limit: int = 1,
    station: str = REFUEL_STATION_NAME,
) -> Layout:
    """构造共享加油站 `[Refuel]`（含请求箱/缓冲箱或带供钢箱 + 机车燃料机械臂 + 完整进出闭塞信号）。

    兼容两种调用方式：
    - `build_refuel_station(data, fuel_item="rocket-fuel", wagons=2, ...)`
    - `build_refuel_station(NetworkStationSpec(mode="refuel", ...), data)`
    """
    if isinstance(data_or_spec, NetworkStationSpec):
        if data is None:
            raise ValueError("传入 NetworkStationSpec 时必须同时提供 data: GameData")
        spec = data_or_spec.model_copy(update={"mode": "refuel"})
        gd = data
    else:
        gd = data_or_spec
        spec = NetworkStationSpec(
            mode="refuel",
            item=fuel_item,
            station=station,
            wagons=wagons,
            facing=facing,
            belt=belt,
            inserter=inserter,
            pole=pole,
            fuel_item=fuel_item,
            fuel_request_count=fuel_request_count,
            refuel_chest=chest,
            trains_limit=trains_limit,
        )

    if spec.pole not in gd.poles:
        raise ValueError(f"未知电线杆：{spec.pole}")
    if max(gd.poles[spec.pole].size) > 1:
        raise ValueError(f"加油站需使用 1×1 电线杆（small-electric-pole / medium-electric-pole），收到 {spec.pole}")

    n_wag = spec.wagons
    st_name = spec.resolved_station_name()
    st_x = 6
    loco_cx = st_x + 4  # 10（机车占 x=7..12, y=4..5）
    wagon_xs = [st_x + 8 + 7 * i for i in range(n_wag)]
    last_wagon_end = wagon_xs[-1] + 5
    n_rails = (last_wagon_end + 6 + 1) // 2
    width = n_rails * 2
    use_logistic = spec.refuel_chest in LOGISTIC_CHESTS
    height = 10 if use_logistic else 12  # 保持偶数便于 180° 旋转

    lay = Layout(name=f"net-refuel-{spec.fuel_item}-1x{n_wag}")

    # 1. 单向直轨
    for k in range(n_rails):
        lay.add(rail_entity(STRAIGHT_RAIL, 2 * k + 1, 5, E, role="rail"))

    # 2. 进出站单向 RHD 信号灯
    lay.add(make(gd, RAIL_SIGNAL, *_rhd_signal_tile(3, 5, W), W, role="signal_exit"))
    lay.add(make(gd, RAIL_SIGNAL, *_rhd_signal_tile(width - 3, 5, W), W, role="signal_entry"))

    # 3. [Refuel] 站牌（静态限车，默认 1 车位）
    lay.add(
        Entity(
            name=TRAIN_STOP,
            x=st_x,
            y=2,
            w=2,
            h=2,
            d=W,
            station=st_name,
            trains_limit=spec.trains_limit,
            role="station",
        )
    )

    # 4. 机车燃料箱 + 燃料机械臂（紧贴机车南侧 x=9 与 x=11，中央 x=10 放供电电杆）
    f_stack = item_stack_size(spec.fuel_item, gd)
    req_cnt = spec.fuel_request_count if spec.fuel_request_count is not None else max(20, 2 * f_stack)
    for fx in (9, 11):
        lay.add(make(gd, spec.inserter, fx, 6, S, role="fuel_ins"))
        if use_logistic:
            lay.add(
                make(
                    gd,
                    spec.refuel_chest,
                    fx,
                    7,
                    N,
                    req={spec.fuel_item: req_cnt},
                    role="fuel_chest",
                )
            )
        else:
            lay.add(make(gd, spec.refuel_chest, fx, 7, N, bar=4, role="fuel_chest"))
            lay.add(make(gd, spec.inserter, fx, 8, S, role="fuel_belt_ins"))
    lay.add(make(gd, spec.pole, 10, 7, N, role="power"))

    if not use_logistic:
        # 非物流箱时提供标准传送带入料口，方便无机器人基地皮带送煤/固体燃料
        for bx in (8, 9, 10, 11):
            lay.add(make(gd, spec.belt, bx, 9, E, role="fuel_belt"))
        lay.ports.append(
            Port(
                kind="in",
                name="fuel_in",
                items=[spec.fuel_item],
                x=8,
                y=9,
                d=E,
                rate=gd.belts[spec.belt].items_per_s,
                external=True,
            )
        )

    train_local: list[dict[str, Any]] = [
        {"name": LOCOMOTIVE, "cx": loco_cx, "cy": 5, "d": W},
        *[{"name": CARGO_WAGON, "cx": wx0 + 3, "cy": 5, "d": W} for wx0 in wagon_xs],
    ]
    rail_entry = {"cx": width - 1, "cy": 5, "d": W}
    rail_exit = {"cx": 1, "cy": 5, "d": W}

    if spec.facing == E:
        lay, train_local, rail_entry, rail_exit = _flip_station_180(
            lay, width, height, train_local, rail_entry, rail_exit
        )

    for e in lay.entities:
        if e.name in (STRAIGHT_RAIL, TRAIN_STOP):
            assert e.x % 2 == 0 and e.y % 2 == 0, f"加油站铁轨/站牌未对齐偶数格: {e}"

    lay.info = {
        "kind": "network_refuel_station",
        "mode": "refuel",
        "station": st_name,
        "fuel_item": spec.fuel_item,
        "fuel_request_count": req_cnt if use_logistic else None,
        "refuel_chest": spec.refuel_chest,
        "wagons": n_wag,
        "train_config": f"1-{n_wag}",
        "facing": spec.facing,
        "trains_limit": spec.trains_limit,
        "width": width,
        "height": height,
        "rail_entry": rail_entry,
        "rail_exit": rail_exit,
        "train_local": train_local,
    }
    return lay


# ---------------------------------------------------------------------------
# 车厢生成与离线校验辅助（碰撞、右行信号、组合器动态 L 仿真）
# ---------------------------------------------------------------------------


def unidirectional_stock_entities(station_info: dict[str, Any], ox: int, oy: int) -> list[Entity]:
    """按车站偶数世界左上角 (ox, oy) 生成单向 1-N 列车车厢实体（1 机车 + N 货厢）。"""
    out: list[Entity] = []
    for c in station_info["train_local"]:
        cx, cy = ox + int(c["cx"]), oy + int(c["cy"])
        d = int(c["d"])
        w, h = (6, 2) if d in (E, W) else (2, 6)
        out.append(Entity(name=str(c["name"]), x=cx - w // 2, y=cy - h // 2, w=w, h=h, d=d, role="train"))
    return out


def _real_rail_tiles(e: Entity) -> set[Tile]:
    """返回铁轨实体的真实 2.1.24 占用格集合（弯轨同时包含 4×4 包围盒与旋转不变的 R=13 圆弧精确占用格）。"""
    tiles = set(e.tiles())
    if e.name in (CURVED_A, CURVED_B):
        rel = _CURVE_REL_TILES_BY_ND.get((e.name, e.d))
        if rel is not None:
            cx, cy = int(round(e.center()[0])), int(round(e.center()[1]))
            for rx, ry in rel:
                tiles.add((cx + rx, cy + ry))
    return tiles


def check_rail_collisions(lay: Layout) -> list[tuple[Tile, int, int]]:
    """校验轨道布局实体碰撞：允许岔口内不同铁轨交叉/合流，严禁重复同位铁轨及任何非铁轨实体压入直/弯轨真实碰撞框。"""
    bad: list[tuple[Tile, int, int]] = []
    # 1. 禁止重复放置完全相同的铁轨
    seen_rails: dict[tuple[str, tuple[float, float], int], int] = {}
    rail_tile_owner: dict[Tile, int] = {}
    for i, e in enumerate(lay.entities):
        if e.name in TRACK_ONLY_ENTITIES:
            key = (e.name, e.center(), e.d)
            if key in seen_rails:
                bad.append((e.tile, seen_rails[key], i))
            else:
                seen_rails[key] = i
            for t in _real_rail_tiles(e):
                rail_tile_owner.setdefault(t, i)
    # 2. 禁止任意非轨道实体与轨道真实占用格（含 TURN_90 精确弯轨框）或另一非轨道实体重叠
    seen_bad: set[tuple[Tile, int, int]] = set(bad)
    for t, i, j in lay.collisions():
        a, b = lay.entities[i], lay.entities[j]
        if not (a.name in TRACK_ONLY_ENTITIES and b.name in TRACK_ONLY_ENTITIES):
            entry = (t, i, j)
            if entry not in seen_bad:
                seen_bad.add(entry)
                bad.append(entry)
    for i, e in enumerate(lay.entities):
        if e.name in TRACK_ONLY_ENTITIES:
            continue
        for t in e.tiles():
            owner = rail_tile_owner.get(t)
            if owner is not None:
                entry = (t, owner, i)
                if entry not in seen_bad and (t, i, owner) not in seen_bad:
                    seen_bad.add(entry)
                    bad.append(entry)
    return bad


def check_rhd_signals(lay: Layout) -> list[str]:
    """核对布局内全部轨道信号灯/链式信号灯均紧贴直轨前进方向右侧且不压直/弯轨真实碰撞框。"""
    rail_tiles = {t for e in lay.entities if e.name in TRACK_ONLY_ENTITIES for t in _real_rail_tiles(e)}
    straights: list[tuple[int, int, int]] = [
        (e.x + 1, e.y + 1, e.d) for e in lay.entities if e.name == STRAIGHT_RAIL
    ]
    errs: list[str] = []
    for e in lay.entities:
        if e.name not in (RAIL_SIGNAL, RAIL_CHAIN_SIGNAL):
            continue
        if e.tile in rail_tiles:
            errs.append(f"{e.name}@{e.tile} 与铁轨重叠")
            continue
        attached = False
        for cx, cy, rd in straights:
            if e.d == E and rd in (E, W) and e.y == cy + 1 and e.x in (cx - 1, cx):
                attached = True
                break
            if e.d == W and rd in (E, W) and e.y == cy - 2 and e.x in (cx - 1, cx):
                attached = True
                break
            if e.d == N and rd in (N, S) and e.x == cx + 1 and e.y in (cy - 1, cy):
                attached = True
                break
            if e.d == S and rd in (N, S) and e.x == cx - 2 and e.y in (cy - 1, cy):
                attached = True
                break
        if not attached:
            errs.append(f"{e.name}@{e.tile}(d={e.d}) 未紧贴合法右行直轨右侧")
    return errs


def _eval_arithmetic(op: str, a: int, b: int) -> int:
    """Factorio 算术组合器整数语义（除法向零截断，除零返回 0）。"""
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op == "*":
        return a * b
    if op == "/":
        return int(a / b) if b != 0 else 0
    raise ValueError(f"未支持的算术运算符：{op}")


_COMBINATOR_TYPES = frozenset({ARITHMETIC_COMBINATOR, "decider-combinator"})
_CIRCUIT_CONSUMERS = frozenset({TRAIN_STOP, "inserter", "pump", "transport-belt"})


def _circuit_signal_name(sig: object) -> str | None:
    if isinstance(sig, dict) and isinstance(sig.get("name"), str) and sig["name"]:
        return str(sig["name"])
    if isinstance(sig, str) and sig:
        return sig
    return None


def _build_circuit_graph(
    lay: Layout,
) -> tuple[dict[tuple[int, str], tuple[int, str]], list[str]]:
    """严格按 mod/factorio_ai_bridge/modules/builder.lua 的连线与端口语义构建红线网络图并校验全部连线约束。"""
    ents = lay.entities
    tile_to_idx: dict[Tile, int] = {}
    for idx, e in enumerate(ents):
        for t in e.tiles():
            tile_to_idx[t] = idx

    parent: dict[tuple[int, str], tuple[int, str]] = {}

    def find(node: tuple[int, str]) -> tuple[int, str]:
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(a_node: tuple[int, str], b_node: tuple[int, str]) -> None:
        ra, rb = find(a_node), find(b_node)
        if ra != rb:
            parent[ra] = rb

    errs: list[str] = []

    def connect(a_idx: int, b_pt: tuple[int, int], a_side: str | None, b_side: str | None) -> None:
        b_idx = tile_to_idx.get(b_pt)
        if b_idx is None:
            errs.append(f"{ents[a_idx].name}@{ents[a_idx].tile} 导线目标 {b_pt} 不存在实体")
            return
        if b_idx == a_idx:
            return
        a, b = ents[a_idx], ents[b_idx]
        dist = math.dist(a.center(), b.center())
        if dist > CIRCUIT_WIRE_MAX_DIST + 1e-9:
            errs.append(
                f"导线超距 {dist:.2f} > {CIRCUIT_WIRE_MAX_DIST}: {a.name}@{a.tile} -> {b.name}@{b.tile}"
            )
            return
        sa, sb = a_side, b_side
        if a.name in _COMBINATOR_TYPES and not sa:
            sa = "out" if (b.name in _CIRCUIT_CONSUMERS or b.name in _COMBINATOR_TYPES) else "in"
        if b.name in _COMBINATOR_TYPES and not sb:
            sb = "out" if a.name in _CIRCUIT_CONSUMERS else "in"
        a_port = sa if a.name in _COMBINATOR_TYPES else "main"
        b_port = sb if b.name in _COMBINATOR_TYPES else "main"
        union((a_idx, a_port or "in"), (b_idx, b_port or "in"))

    for i, e in enumerate(ents):
        if e.circuit_limit is not None and e.name == TRAIN_STOP:
            clx, cly, _, _ = e.circuit_limit
            connect(i, (int(clx), int(cly)), None, None)
        if e.circuit:
            cc = e.circuit
            if e.name == ARITHMETIC_COMBINATOR:
                if _circuit_signal_name(cc.get("first_signal")) is None:
                    errs.append(
                        f"{e.name}@{e.tile} 缺少 first_signal（builder.lua 不支持纯 first_constant）"
                    )
            src_pt = cc.get("src")
            src_end = str(cc["src_end"]) if isinstance(cc.get("src_end"), str) else None
            dst_end = str(cc["dst_end"]) if isinstance(cc.get("dst_end"), str) else None
            if isinstance(src_pt, (list, tuple)) and len(src_pt) == 2:
                connect(i, (int(src_pt[0]), int(src_pt[1])), src_end, dst_end)
            wires = cc.get("wires")
            if isinstance(wires, list):
                for pt in wires:
                    if isinstance(pt, (list, tuple)) and len(pt) == 2:
                        connect(i, (int(pt[0]), int(pt[1])), src_end, dst_end)

    nets = {node: find(node) for node in list(parent)}
    return nets, errs


def check_station_circuit(lay: Layout) -> list[str]:
    """校验动态限车站台的完整红线电路：全部导线 ≤ 9 格、全部缓冲箱连通、组合器参数兼容 builder.lua 且端口方向正确。"""
    nets, errs = _build_circuit_graph(lay)
    stop_idx = next((i for i, e in enumerate(lay.entities) if e.name == TRAIN_STOP), None)
    if stop_idx is None:
        return errs + ["布局内缺少 train-stop"]
    stop = lay.entities[stop_idx]
    if not stop.circuit or not stop.circuit.get("set_trains_limit"):
        return errs

    chest_idxs = [i for i, e in enumerate(lay.entities) if e.role == "buffer"]
    comb_idxs = [i for i, e in enumerate(lay.entities) if e.name == ARITHMETIC_COMBINATOR]
    if not comb_idxs:
        errs.append("启用动态限车的站牌缺少算术组合器")
        return errs

    if (stop_idx, "main") not in nets:
        errs.append(f"train-stop@{stop.tile} 未接入任何红线网络")
    else:
        stop_net = nets[(stop_idx, "main")]
        if not any(nets.get((ci, "out")) == stop_net for ci in comb_idxs):
            errs.append("没有任何算术组合器输出端连接到 train-stop")

    for ci in comb_idxs:
        in_net = nets.get((ci, "in"))
        out_net = nets.get((ci, "out"))
        ce = lay.entities[ci]
        if in_net is None:
            errs.append(f"算术组合器 {ce.role}@{ce.tile} 输入端未接线（悬空）")
        if out_net is None:
            errs.append(f"算术组合器 {ce.role}@{ce.tile} 输出端未接线（悬空）")
        if in_net is not None and out_net is not None and in_net == out_net:
            errs.append(f"算术组合器 {ce.role}@{ce.tile} 输入端与输出端短接")

    if chest_idxs:
        chest_nets = {nets.get((ci, "main")) for ci in chest_idxs}
        if None in chest_nets or len(chest_nets) != 1:
            errs.append(f"缓冲箱未全部连入同一红线网络（连通分量数={len(chest_nets)}）")
        else:
            cnet = next(iter(chest_nets))
            if not any(nets.get((ci, "in")) == cnet for ci in comb_idxs):
                errs.append("缓冲箱红线网络未接入任何算术组合器输入端")
            if (stop_idx, "main") in nets and nets[(stop_idx, "main")] == cnet:
                errs.append("train-stop 与缓冲箱直接短接，绕过了算术组合器")
    return errs


def eval_station_train_limit(lay: Layout, item_count: int) -> int:
    """离线按 builder.lua 真实红线网络拓扑与端口语义仿真动态 signal-L 限车值（下限截断为 0）。"""
    stop_idx = next((i for i, e in enumerate(lay.entities) if e.name == TRAIN_STOP), None)
    if stop_idx is None:
        raise ValueError("布局内缺少 train-stop")
    stop = lay.entities[stop_idx]
    if not stop.circuit or not stop.circuit.get("set_trains_limit"):
        return int(stop.trains_limit or 0)

    nets, errs = _build_circuit_graph(lay)
    if errs:
        raise ValueError(f"站台电路校验失败：{'; '.join(errs)}")

    # 1. 初始化基础网络信号：缓冲箱（故意把全部物品放在最远箱子，验证完整菊花链连通）与常量组合器
    base_net_signals: dict[tuple[int, str], dict[str, int]] = {}

    def add_sig(net_id: tuple[int, str] | None, name: str, val: int) -> None:
        if net_id is None or not name:
            return
        bucket = base_net_signals.setdefault(net_id, {})
        bucket[name] = bucket.get(name, 0) + int(val)

    item_name = str(lay.info.get("item") or "")
    chest_idxs = [i for i, e in enumerate(lay.entities) if e.role == "buffer"]
    if item_name and chest_idxs:
        # 校验全部缓冲箱同网，并把物品计入最远箱子所在网络
        chest_nets = {nets.get((ci, "main")) for ci in chest_idxs}
        if None in chest_nets or len(chest_nets) != 1:
            raise ValueError("缓冲箱未全部连通至同一红线网络")
        add_sig(nets.get((chest_idxs[-1], "main")), item_name, int(item_count))

    for i, e in enumerate(lay.entities):
        if e.name == CONSTANT_COMBINATOR and e.circuit:
            sigs = e.circuit.get("signals")
            if isinstance(sigs, dict):
                net_id = nets.get((i, "main"))
                for sname, sval in sigs.items():
                    add_sig(net_id, str(sname), int(sval))

    # 2. 按电路迭代传播算术组合器（仅从自身 in 网络读入，写入自身 out 网络）
    comb_idxs = [i for i, e in enumerate(lay.entities) if e.name == ARITHMETIC_COMBINATOR and e.circuit]
    if not comb_idxs:
        raise ValueError("启用动态限车的站牌缺少算术组合器")

    comb_out: dict[int, tuple[tuple[int, str] | None, str, int]] = {}
    for _ in range(len(comb_idxs) + 2):
        net_signals: dict[tuple[int, str], dict[str, int]] = {
            nid: dict(sm) for nid, sm in base_net_signals.items()
        }
        for out_net, out_name, out_val in comb_out.values():
            if out_net is not None and out_name:
                b = net_signals.setdefault(out_net, {})
                b[out_name] = b.get(out_name, 0) + out_val

        next_out: dict[int, tuple[tuple[int, str] | None, str, int]] = {}
        for ci in comb_idxs:
            cc = lay.entities[ci].circuit or {}
            in_net = nets.get((ci, "in"))
            out_net = nets.get((ci, "out"))
            in_sigs = net_signals.get(in_net, {}) if in_net is not None else {}
            fs_name = _circuit_signal_name(cc.get("first_signal"))
            ss_name = _circuit_signal_name(cc.get("second_signal"))
            a = in_sigs.get(fs_name, 0) if fs_name is not None else 0
            b = in_sigs.get(ss_name, 0) if ss_name is not None else int(cc.get("second_constant", 0))
            out_name = _circuit_signal_name(cc.get("output_signal")) or "signal-L"
            val = _eval_arithmetic(str(cc.get("operation", "/")), a, b)
            next_out[ci] = (out_net, out_name, val)

        if next_out == comb_out:
            break
        comb_out = next_out

    final_signals: dict[tuple[int, str], dict[str, int]] = {
        nid: dict(sm) for nid, sm in base_net_signals.items()
    }
    for out_net, out_name, out_val in comb_out.values():
        if out_net is not None and out_name:
            b = final_signals.setdefault(out_net, {})
            b[out_name] = b.get(out_name, 0) + out_val

    stop_net = nets.get((stop_idx, "main"))
    if stop_net is None:
        raise ValueError("train-stop 未连接到红线网络")
    sig_name = _circuit_signal_name(stop.circuit.get("trains_limit_signal")) or "signal-L"
    return max(0, int(final_signals.get(stop_net, {}).get(sig_name, 0)))
