"""Factorio 2.1 铁轨寻路器（阶段 F + Track C 高架铁路全地形适配）：在 2×2 铁轨网格上用 A* 连接车站。

- 地面模式（allow_elevated=False，默认）：状态 (cx, cy, d)，零额外开销，100% 兼容原有母星地面寻路；
- 高架 3D 模式（allow_elevated=True）：状态 (cx, cy, d, elev, since_sup)，支持：
  1. 地面直行 / 90° 弯道；
  2. `rail-ramp`（2×16，中心位移 9、出口位移 18）上坡至高架 / 下坡回地面；
  3. 高架直行（`elevated-straight-rail`）与高架 90° 弯道（`elevated-curved-rail-a/b`），飞越水、浅/深油海、熔岩与悬崖；
  4. `rail-support` 桥墩自动落在地面与可立墩水域（福尔戈拉 `oil-ocean-shallow`、母星水、阿奎罗氨海），
     单跨净飞越最长 20 格不可立墩深油海/熔岩；启用 `foundation_ok` 时也可在深油海/熔岩打 4×4 `foundation` 墩基；
  5. 输出实体严格按 `[地面轨, 坡道, 桥墩, 高架轨]` 排序，保证游戏内同批施工先立墩后铺高架轨。
"""

from __future__ import annotations

import heapq
import math
from enum import IntEnum
from typing import Callable

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData
from server.geometry.templates.base import DIRV, E, Entity, N, S, Tile, W, make
from server.geometry.templates.rail import (
    ELEVATED_STRAIGHT,
    RAIL_SIGNAL,
    RAMP_DELTA,
    STRAIGHT_RAIL,
    SUPPORT_MAX_SPAN,
    SUPPORT_MIN_STEP,
    TURN_90,
    TURN_ARC_SPAN,
    build_ramp,
    build_support,
    build_turn,
    rail_entity,
    ramp_footprint,
    support_footprint,
    turn_footprint,
)

TURN_COST = 36              # 地面弯道代价（比 28 格曼哈顿略高，尽量走长直线、少拐弯）
RAIL_BUDGET = 250000        # A* 最大展开状态数

# 高架 3D A* 整数代价（×10 精度：1 格地面 = 10）
_GROUND_STEP_C = 20
_ELEV_STEP_C = 21
_GROUND_TURN_C = 360
_ELEV_TURN_C = 380
_RAMP_C = RAMP_DELTA * 10 + 120
_SUPPORT_C = 40
_FOUNDATION_SUPPORT_C = 360
_ELEV_H_WEIGHT = 1.25


class TileTerrain(IntEnum):
    """高架寻路 4 级地形分类（与 Track A 解耦的通用接口）。"""

    GROUND = 0          # 可铺地面轨、坡道、桥墩与高架轨
    SUPPORT_ONLY = 1    # 不可铺地面轨，但可直接立桥墩（福尔戈拉浅油海、母星水、格莱巴湿地、阿奎罗氨海）
    SPAN_ONLY = 2       # 仅允许高架轨飞越（深油海、熔岩、悬崖、已有建筑/传送带）；开 foundation_ok 时可垫基立墩
    FORBIDDEN = 3       # 越界、未生成区块、[NO_AI]、人类建筑保护区


class RailRouteError(RuntimeError):
    pass


class RailPath(BaseModel):
    rails: list[Entity]
    centers: list[tuple[int, int]]     # 路径关键中心点序列（供沿轨布电杆）
    length_tiles: int
    turns: int
    elevated_pieces: int = 0
    ramps: int = 0
    supports: int = 0
    foundation_tiles: list[Tile] = Field(default_factory=list)


def _left_right(d: int) -> tuple[int, int]:
    return {N: (W, E), E: (N, S), S: (E, W), W: (S, N)}[d]


def _route_ground(
    start: tuple[int, int], start_d: int, goal: tuple[int, int], goal_d: int,
    is_blocked: Callable[[Tile], bool], box: tuple[int, int, int, int], budget: int,
) -> RailPath:
    sx, sy = start
    gx, gy = goal
    x0, y0, x1, y1 = box
    blk_cache: dict[Tile, bool] = {}

    def blocked(t: Tile) -> bool:
        v = blk_cache.get(t)
        if v is None:
            v = not (x0 <= t[0] < x1 and y0 <= t[1] < y1) or is_blocked(t)
            blk_cache[t] = v
        return v

    def rail_clear(cx: int, cy: int) -> bool:
        return not (blocked((cx - 1, cy - 1)) or blocked((cx, cy - 1))
                    or blocked((cx - 1, cy)) or blocked((cx, cy)))

    def turn_clear(cx: int, cy: int, d_in: int, d_out: int) -> bool:
        for t in turn_footprint(cx, cy, d_in, d_out):
            if t[0] in (gx - 1, gx) and t[1] in (gy - 1, gy):
                continue
            if blocked(t):
                return False
        return True

    def h(cx: int, cy: int, d: int) -> int:
        dist = abs(cx - gx) + abs(cy - gy)
        if d != goal_d:
            dist += 8
        return dist

    start_state = (sx, sy, start_d)
    goal_state = (gx, gy, goal_d)
    best: dict[tuple[int, int, int], int] = {start_state: 0}
    parent: dict[tuple[int, int, int], tuple[tuple[int, int, int], str]] = {}
    h0 = h(sx, sy, start_d)
    heap: list[tuple[int, int, int, tuple[int, int, int]]] = [(int(h0 * 1.05), h0, 0, start_state)]
    expanded = 0

    while heap and expanded < budget:
        _, _, g, cur = heapq.heappop(heap)
        if g > best.get(cur, 1 << 30):
            continue
        if cur == goal_state:
            break
        expanded += 1
        cx, cy, d = cur
        dx, dy = DIRV[d]

        nx, ny = cx + 2 * dx, cy + 2 * dy
        nxt = (nx, ny, d)
        ng = g + 2
        if ng < best.get(nxt, 1 << 30) and ((nx, ny) == (gx, gy) or rail_clear(nx, ny)):
            best[nxt] = ng
            parent[nxt] = (cur, "S")
            hv = h(nx, ny, d)
            heapq.heappush(heap, (ng + int(hv * 1.05), hv, ng, nxt))

        if cur != start_state:
            for d2 in _left_right(d):
                (edx, edy), _ = TURN_90[(d, d2)]
                tx, ty = cx + edx, cy + edy
                tnxt = (tx, ty, d2)
                tng = g + TURN_COST
                if tng < best.get(tnxt, 1 << 30) and turn_clear(cx, cy, d, d2):
                    best[tnxt] = tng
                    parent[tnxt] = (cur, f"T:{d2}")
                    hv = h(tx, ty, d2)
                    heapq.heappush(heap, (tng + int(hv * 1.05), hv, tng, tnxt))
    else:
        if goal_state not in parent and start_state != goal_state:
            raise RailRouteError(f"铁轨从 {start}(d={start_d}) 找不到到 {goal}(d={goal_d}) 的路径（已展开 {expanded} 状态）")

    chain: list[tuple[tuple[int, int, int], str]] = []
    cur = goal_state
    while cur != start_state:
        prev, act = parent[cur]
        chain.append((prev, act))
        cur = prev
    chain.reverse()

    rails: list[Entity] = []
    centers: list[tuple[int, int]] = [(sx, sy)]
    turns = 0
    for idx, ((cx, cy, d), act) in enumerate(chain):
        is_last = idx == len(chain) - 1
        if act == "S":
            dx, dy = DIRV[d]
            nx, ny = cx + 2 * dx, cy + 2 * dy
            if not is_last:
                rails.append(rail_entity(STRAIGHT_RAIL, nx, ny, d))
            centers.append((nx, ny))
        else:
            d2 = int(act.split(":")[1])
            turns += 1
            ents, (ex, ey) = build_turn(cx, cy, d, d2)
            if is_last:
                ents = ents[:-1]
            rails.extend(ents)
            centers.append((ex, ey))

    length_tiles = sum(abs(b[0] - a[0]) + abs(b[1] - a[1]) for a, b in zip(centers, centers[1:]))
    return RailPath(rails=rails, centers=centers, length_tiles=length_tiles, turns=turns)


def _route_elevated(
    start: tuple[int, int], start_d: int, goal: tuple[int, int], goal_d: int,
    tile_terrain: Callable[[Tile], TileTerrain],
    box: tuple[int, int, int, int],
    budget: int,
    foundation_ok: Callable[[Tile], bool] | None,
) -> RailPath:
    """3D 高架 A*：自动在地面轨与高架轨之间用 rail-ramp 过渡，按跨距落 rail-support（含可选 foundation 垫基）。"""
    sx, sy = start
    gx, gy = goal
    x0, y0, x1, y1 = box
    t_cache: dict[Tile, TileTerrain] = {}
    f_cache: dict[Tile, bool] = {}

    def terr(t: Tile) -> TileTerrain:
        v = t_cache.get(t)
        if v is None:
            if not (x0 <= t[0] < x1 and y0 <= t[1] < y1):
                v = TileTerrain.FORBIDDEN
            else:
                v = tile_terrain(t)
            t_cache[t] = v
        return v

    def can_found(t: Tile) -> bool:
        if foundation_ok is None:
            return False
        v = f_cache.get(t)
        if v is None:
            v = foundation_ok(t)
            f_cache[t] = v
        return v

    def is_goal_rail(t: Tile) -> bool:
        return t[0] in (gx - 1, gx) and t[1] in (gy - 1, gy)

    def ground_rail_ok(cx: int, cy: int) -> bool:
        return all(is_goal_rail(t) or terr(t) == TileTerrain.GROUND
                   for t in ((cx - 1, cy - 1), (cx, cy - 1), (cx - 1, cy), (cx, cy)))

    def elev_rail_ok(cx: int, cy: int) -> bool:
        return all(terr(t) != TileTerrain.FORBIDDEN
                   for t in ((cx - 1, cy - 1), (cx, cy - 1), (cx - 1, cy), (cx, cy)))

    def turn_ok(cx: int, cy: int, d_in: int, d_out: int, elev: int) -> bool:
        for t in turn_footprint(cx, cy, d_in, d_out):
            if elev == 0 and is_goal_rail(t):
                continue
            tv = terr(t)
            if elev == 0 and tv != TileTerrain.GROUND:
                return False
            if elev == 1 and tv == TileTerrain.FORBIDDEN:
                return False
        return True

    sk_cache: dict[tuple[int, int], int] = {}

    def support_kind(cx: int, cy: int) -> int:
        """0=不可立墩；1=自然可立墩（GROUND/SUPPORT_ONLY）；2=需打 foundation 垫基（带缓存）。"""
        key = (cx, cy)
        hit = sk_cache.get(key)
        if hit is not None:
            return hit
        need_found = False
        for t in support_footprint(cx, cy):
            tv = terr(t)
            if tv == TileTerrain.FORBIDDEN:
                sk_cache[key] = 0
                return 0
            if tv == TileTerrain.SPAN_ONLY:
                if not can_found(t):
                    sk_cache[key] = 0
                    return 0
                need_found = True
        res = 2 if need_found else 1
        sk_cache[key] = res
        return res

    def ramp_ok(cx: int, cy: int, d: int, up: bool) -> bool:
        body, exit_rail = ramp_footprint(cx, cy, d, up=up)
        if any(terr(t) != TileTerrain.GROUND for t in body):
            return False
        if up:
            return all(terr(t) != TileTerrain.FORBIDDEN for t in exit_rail)
        return all(is_goal_rail(t) or terr(t) == TileTerrain.GROUND for t in exit_rail)

    def h(cx: int, cy: int, d: int, elev: int) -> int:
        dist = (abs(cx - gx) + abs(cy - gy)) * 10
        if d != goal_d:
            dist += 80
        if elev == 1:
            dist += 180
        return dist

    State = tuple[int, int, int, int, int]    # (cx, cy, d, elev, since_sup)
    start_state: State = (sx, sy, start_d, 0, 0)
    goal_state: State = (gx, gy, goal_d, 0, 0)
    best: dict[State, int] = {start_state: 0}
    # 帕累托剪枝：同一 (cx, cy, d, 1) 下只保留 (cost, since_sup) 非支配前沿
    pareto: dict[tuple[int, int, int], list[tuple[int, int]]] = {}
    parent: dict[State, tuple[State, str]] = {}
    h0 = h(sx, sy, start_d, 0)
    heap: list[tuple[int, int, int, State]] = [(int(h0 * _ELEV_H_WEIGHT), h0, 0, start_state)]
    expanded = 0

    def push(nxt: State, ng: int, cur: State, act: str) -> None:
        if ng >= best.get(nxt, 1 << 30):
            return
        if nxt[3] == 1:
            key = (nxt[0], nxt[1], nxt[2])
            front = pareto.get(key)
            if front is not None:
                for g0, s0 in front:
                    if g0 <= ng and s0 <= nxt[4]:
                        return
                front[:] = [(g0, s0) for g0, s0 in front if not (ng <= g0 and nxt[4] <= s0)]
                front.append((ng, nxt[4]))
            else:
                pareto[key] = [(ng, nxt[4])]
        best[nxt] = ng
        parent[nxt] = (cur, act)
        hv = h(nxt[0], nxt[1], nxt[2], nxt[3])
        heapq.heappush(heap, (ng + int(hv * _ELEV_H_WEIGHT), hv, ng, nxt))

    while heap and expanded < budget:
        _, _, g, cur = heapq.heappop(heap)
        if g > best.get(cur, 1 << 30):
            continue
        if cur == goal_state:
            break
        expanded += 1
        cx, cy, d, elev, since_sup = cur
        dx, dy = DIRV[d]

        if elev == 0:
            # 1) 地面直行
            nx, ny = cx + 2 * dx, cy + 2 * dy
            if (nx, ny) == (gx, gy) or ground_rail_ok(nx, ny):
                push((nx, ny, d, 0, 0), g + _GROUND_STEP_C, cur, "S0")
            if cur != start_state:
                # 2) 地面 90° 弯道
                for d2 in _left_right(d):
                    (edx, edy), _ = TURN_90[(d, d2)]
                    if turn_ok(cx, cy, d, d2, 0):
                        push((cx + edx, cy + edy, d2, 0, 0), g + _GROUND_TURN_C, cur, f"T0:{d2}")
                # 3) 上坡进高架（rail-ramp）
                if ramp_ok(cx, cy, d, up=True):
                    push((cx + RAMP_DELTA * dx, cy + RAMP_DELTA * dy, d, 1, 0), g + _RAMP_C, cur, "RU")
        else:
            # 高架状态
            nx, ny = cx + 2 * dx, cy + 2 * dy
            ns = since_sup + 2
            if elev_rail_ok(nx, ny):
                # 1) 高架直行（不立墩）
                if ns <= SUPPORT_MAX_SPAN:
                    push((nx, ny, d, 1, ns), g + _ELEV_STEP_C, cur, "S1")
                # 2) 高架直行并在 (nx, ny) 立桥墩（靠近最大跨距、或前方岸边即将进入不可立墩段、或准备转弯时）
                if ns <= SUPPORT_MAX_SPAN and since_sup >= 2:
                    sk = support_kind(nx, ny)
                    if sk > 0:
                        ahead_sk = support_kind(nx + 2 * dx, ny + 2 * dy)
                        near_limit = ns >= SUPPORT_MAX_SPAN - 4
                        at_bank = (sk == 1 and ahead_sk != 1) or (sk == 2 and ahead_sk == 0)
                        allow_turn_prep = since_sup >= SUPPORT_MIN_STEP
                        if near_limit or at_bank or allow_turn_prep:
                            sc = _SUPPORT_C if sk == 1 else _FOUNDATION_SUPPORT_C
                            push((nx, ny, d, 1, 0), g + _ELEV_STEP_C + sc, cur, "S1P" if sk == 1 else "S1F")
            # 3) 高架 90° 弯道
            if since_sup + TURN_ARC_SPAN <= SUPPORT_MAX_SPAN:
                for d2 in _left_right(d):
                    (edx, edy), _ = TURN_90[(d, d2)]
                    if turn_ok(cx, cy, d, d2, 1):
                        push((cx + edx, cy + edy, d2, 1, since_sup + TURN_ARC_SPAN), g + _ELEV_TURN_C, cur, f"T1:{d2}")
            # 4) 下坡回地面（rail-ramp）
            if since_sup <= SUPPORT_MAX_SPAN and ramp_ok(cx, cy, d, up=False):
                push((cx + RAMP_DELTA * dx, cy + RAMP_DELTA * dy, d, 0, 0), g + _RAMP_C, cur, "RD")
    else:
        if goal_state not in parent and start_state != goal_state:
            raise RailRouteError(
                f"高架/地面铁轨从 {start}(d={start_d}) 找不到到 {goal}(d={goal_d}) 的路径（已展开 {expanded} 状态）"
            )

    chain: list[tuple[State, str]] = []
    cur = goal_state
    while cur != start_state:
        prev, act = parent[cur]
        chain.append((prev, act))
        cur = prev
    chain.reverse()

    ground_rails: list[Entity] = []
    ramps_list: list[Entity] = []
    supports_list: list[Entity] = []
    elevated_rails: list[Entity] = []
    foundation_set: set[Tile] = set()
    centers: list[tuple[int, int]] = [(sx, sy)]
    turns = 0

    for idx, ((cx, cy, d, _, _), act) in enumerate(chain):
        is_last = idx == len(chain) - 1
        dx, dy = DIRV[d]
        if act == "S0":
            nx, ny = cx + 2 * dx, cy + 2 * dy
            if not is_last:
                ground_rails.append(rail_entity(STRAIGHT_RAIL, nx, ny, d))
            centers.append((nx, ny))
        elif act.startswith("T0:"):
            d2 = int(act.split(":")[1])
            turns += 1
            ents, (ex, ey) = build_turn(cx, cy, d, d2, elevated=False)
            if is_last:
                ents = ents[:-1]
            ground_rails.extend(ents)
            centers.append((ex, ey))
        elif act == "RU":
            ramp_e, (ex, ey) = build_ramp(cx, cy, d, up=True)
            ramps_list.append(ramp_e)
            elevated_rails.append(rail_entity(ELEVATED_STRAIGHT, ex, ey, d))
            centers.append((ex, ey))
        elif act == "RD":
            ramp_e, (ex, ey) = build_ramp(cx, cy, d, up=False)
            ramps_list.append(ramp_e)
            if not is_last:
                ground_rails.append(rail_entity(STRAIGHT_RAIL, ex, ey, d))
            centers.append((ex, ey))
        elif act in ("S1", "S1P", "S1F"):
            nx, ny = cx + 2 * dx, cy + 2 * dy
            elevated_rails.append(rail_entity(ELEVATED_STRAIGHT, nx, ny, d))
            if act in ("S1P", "S1F"):
                supports_list.append(build_support(nx, ny, d))
                if act == "S1F":
                    for t in support_footprint(nx, ny):
                        if terr(t) == TileTerrain.SPAN_ONLY:
                            foundation_set.add(t)
            centers.append((nx, ny))
        elif act.startswith("T1:"):
            d2 = int(act.split(":")[1])
            turns += 1
            ents, (ex, ey) = build_turn(cx, cy, d, d2, elevated=True)
            elevated_rails.extend(ents)
            centers.append((ex, ey))

    # 施工顺序保证：地面轨 → 坡道 → 桥墩 → 高架轨（同批建造不因缺支撑报错）
    rails = ground_rails + ramps_list + supports_list + elevated_rails
    length_tiles = sum(abs(b[0] - a[0]) + abs(b[1] - a[1]) for a, b in zip(centers, centers[1:]))
    return RailPath(
        rails=rails,
        centers=centers,
        length_tiles=length_tiles,
        turns=turns,
        elevated_pieces=len(elevated_rails),
        ramps=len(ramps_list),
        supports=len(supports_list),
        foundation_tiles=sorted(foundation_set),
    )


def route_rail(
    start: tuple[int, int], start_d: int, goal: tuple[int, int], goal_d: int,
    is_blocked: Callable[[Tile], bool], box: tuple[int, int, int, int],
    budget: int = RAIL_BUDGET,
    *,
    allow_elevated: bool = False,
    tile_terrain: Callable[[Tile], TileTerrain] | None = None,
    foundation_ok: Callable[[Tile], bool] | None = None,
) -> RailPath:
    """在 box=(x0, y0, x1, y1) 内从 start(d=start_d) 寻路到 goal(d=goal_d)。

    start 和 goal 均为直轨中心（奇数坐标 2k+1, 2m+1）：
    - allow_elevated=False（默认）：纯地面 2D A*；
    - allow_elevated=True：地面 + 高架 3D A*（跨水/油海/熔岩/悬崖）。
    """
    sx, sy = start
    gx, gy = goal
    if sx % 2 == 0 or sy % 2 == 0 or gx % 2 == 0 or gy % 2 == 0:
        raise RailRouteError(f"铁轨起终点中心必须为奇数坐标：start={start}, goal={goal}")
    if not allow_elevated:
        return _route_ground(start, start_d, goal, goal_d, is_blocked, box, budget)

    def default_terrain(t: Tile) -> TileTerrain:
        return TileTerrain.SPAN_ONLY if is_blocked(t) else TileTerrain.GROUND

    return _route_elevated(
        start, start_d, goal, goal_d,
        tile_terrain if tile_terrain is not None else default_terrain,
        box, budget, foundation_ok,
    )


def poles_along_rail_checked(
    centers: list[tuple[int, int]], start_poles: list[Tile], end_poles: list[Tile],
    pole: str, data: GameData, is_blocked: Callable[[Tile], bool],
) -> tuple[list[Entity], bool]:
    """沿铁轨路径外侧布一串电线杆连通两端车站，返回 (电杆列表, 是否完全连通)。

    支持使用大型电线杆（wire_distance=32）直接跨窄水域/油海；若跨海宽度超过拉线距离则安全返回 connected=False。
    """
    pspec = data.poles[pole]
    wire = float(pspec.wire_distance)
    pw, ph = pspec.size
    step = max(2.0, wire - 1.2)
    reach = wire - 0.5
    if not start_poles or not end_poles:
        return [], False
    pts: list[Tile] = []
    for a, b in zip(centers, centers[1:]):
        dist = max(abs(b[0] - a[0]), abs(b[1] - a[1]))
        n = max(1, dist // 2)
        for i in range(n + 1):
            pts.append((round(a[0] + (b[0] - a[0]) * i / n), round(a[1] + (b[1] - a[1]) * i / n)))

    placed: list[Tile] = []
    cur = min(start_poles, key=lambda p: math.dist(p, pts[0]))
    end_set = list(end_poles)
    if any(math.dist(cur, ep) <= reach for ep in end_set):
        return [], True

    def pole_clear(t: Tile) -> bool:
        return not any(is_blocked((t[0] + dx, t[1] + dy)) for dx in range(pw) for dy in range(ph))

    def best_spot(near_pt: Tile, prev: Tile) -> Tile | None:
        cands: list[tuple[float, Tile]] = []
        for r in (2, 3, 4, 5, 6):
            for dx in range(-r, r + 1):
                for dy in (-r, r):
                    t = (near_pt[0] + dx, near_pt[1] + dy)
                    if math.dist(prev, t) <= reach and pole_clear(t):
                        cands.append((abs(math.dist(prev, t) - step), t))
                for dy in range(-r + 1, r):
                    for dx2 in (-r, r):
                        t = (near_pt[0] + dx2, near_pt[1] + dy)
                        if math.dist(prev, t) <= reach and pole_clear(t):
                            cands.append((abs(math.dist(prev, t) - step), t))
        if not cands:
            return None
        cands.sort()
        return cands[0][1]

    for pt in pts:
        if any(math.dist(cur, ep) <= reach for ep in end_set):
            return [make(data, pole, x, y, N, role="power") for x, y in placed], True
        if math.dist(cur, pt) < step - 1.5:
            continue
        spot = best_spot(pt, cur)
        if spot is not None and spot != cur:
            placed.append(spot)
            cur = spot

    target = min(end_set, key=lambda ep: math.dist(cur, ep))
    for _ in range(20):
        if math.dist(cur, target) <= reach:
            break
        dx, dy = target[0] - cur[0], target[1] - cur[1]
        d = math.hypot(dx, dy)
        nx, ny = round(cur[0] + dx / d * min(step, d)), round(cur[1] + dy / d * min(step, d))
        spot = best_spot((nx, ny), cur)
        if spot is None or math.dist(spot, target) >= math.dist(cur, target) - 0.5:
            break
        placed.append(spot)
        cur = spot

    connected = any(math.dist(cur, ep) <= reach for ep in end_set)
    return [make(data, pole, x, y, N, role="power") for x, y in placed], connected


def poles_along_rail(centers: list[tuple[int, int]], start_poles: list[Tile], end_poles: list[Tile],
                     pole: str, data: GameData, is_blocked: Callable[[Tile], bool]) -> list[Entity]:
    """向后兼容沿轨布电杆接口：返回电杆实体列表。"""
    ents, _ = poles_along_rail_checked(centers, start_poles, end_poles, pole, data, is_blocked)
    return ents


def place_track_signals(
    rpath: RailPath,
    data: GameData,
    blocked: set[Tile],
    spacing: int = 32,
) -> list[Entity]:
    """沿地面直轨段成对放置双向轨道信号灯（rail-signal），避免单侧信号导致双向单线变单向。

    Factorio 2.1 信号灯精确位置与朝向（直轨中心 (cx, cy)，占 [cx-1..cx]×[cy-1..cy]）：
    - 水平直轨（E/W）：南侧 (cx, cy+1) 朝 E（东行列车右侧）配北侧 (cx, cy-2) 朝 W（西行列车右侧）；
    - 竖直直轨（N/S）：东侧 (cx+1, cy) 朝 N（北行列车右侧）配西侧 (cx-2, cy) 朝 S（南行列车右侧）。
    任一侧被阻挡则整对跳过；自动避开车站端头与弯道/坡道接口，保证 0 碰撞。
    """
    if not rpath.rails:
        return []
    straight_rails = [e for e in rpath.rails if e.name == STRAIGHT_RAIL]
    if len(straight_rails) < 3:
        return []
    straight_map: dict[tuple[int, int], Entity] = {(e.x + 1, e.y + 1): e for e in straight_rails}
    used: set[Tile] = set(blocked) | {t for e in rpath.rails for t in e.tiles()}
    sx, sy = rpath.centers[0] if rpath.centers else (straight_rails[0].x + 1, straight_rails[0].y + 1)
    gx, gy = rpath.centers[-1] if rpath.centers else (straight_rails[-1].x + 1, straight_rails[-1].y + 1)

    step_spacing = max(4, int(spacing))
    end_clear = 6
    out: list[Entity] = []
    prev_c = (sx, sy)
    dist_acc = 0

    for e in straight_rails:
        cx, cy = e.x + 1, e.y + 1
        dist_acc += abs(cx - prev_c[0]) + abs(cy - prev_c[1])
        prev_c = (cx, cy)
        if dist_acc < step_spacing:
            continue
        if abs(cx - sx) + abs(cy - sy) < end_clear or abs(cx - gx) + abs(cy - gy) < end_clear:
            continue
        if e.d in (E, W):
            a = straight_map.get((cx - 2, cy))
            b = straight_map.get((cx + 2, cy))
            if a is None or b is None or a.d not in (E, W) or b.d not in (E, W):
                continue
            t1, d1 = (cx, cy + 1), E
            t2, d2 = (cx, cy - 2), W
        else:
            a = straight_map.get((cx, cy - 2))
            b = straight_map.get((cx, cy + 2))
            if a is None or b is None or a.d not in (N, S) or b.d not in (N, S):
                continue
            t1, d1 = (cx + 1, cy), N
            t2, d2 = (cx - 2, cy), S
        if t1 in used or t2 in used:
            continue
        out.append(make(data, RAIL_SIGNAL, t1[0], t1[1], d1, role="signal"))
        out.append(make(data, RAIL_SIGNAL, t2[0], t2[1], d2, role="signal"))
        used.add(t1)
        used.add(t2)
        dist_acc = 0

    return out
