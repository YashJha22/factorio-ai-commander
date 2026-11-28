"""管道寻路：普通管道 + 地下管道（一对两端坐标最多差 10）的 A*。

和传送带寻路不同的地方：
- 管道没有方向，但会和四邻里任何流体建筑相连。新管线的每一格（含地下管道两端）都不许贴着别的流体网
  （其他流体的管子、机器、不认识的 AI 建筑），同一种流体的网可以贴；
- 地下段可以钻过任何东西（建筑、水、别的管子），但地下段里不能有同轴的地下管道，两端也不能落在
  已有同轴地下段的中间（否则配对会被抢）；
- 代价按实体数算，地下管道一对 11 格只要 2 个实体，所以长距离基本是地下管道串；
  只试最远的一跳，落点被占才往回缩，分支数有限；
- 起点格放一节普通管道；终点是一组格子，到达其中任意一格（放普通管道）即可，用于接到已有同流体管网上。
"""

from __future__ import annotations

import collections
import heapq
import itertools

from server.rules.gamedata import GameData
from server.geometry.templates.base import DIRV, E, N, OPPOSITE, S, W, Entity, Tile, add, make
from server.geometry.templates.fluids import PIPE, PTG, PTG_REACH, PUMP, fluid_role

PIPE_COST = 1.0
PTG_COST = 2.6
STEP_COST = 0.02          # 每格附加一点，等价路线里取短的
WEIGHT = 1.4              # 加权 A*：快，路线略长一点无所谓
CELL = 8                  # 粗格启发式的格子边长
UNREACHED = 100000        # 粗格 BFS 走不到的格子：启发式加一大截，先搜别处
PER_TILE = (2 * PTG_COST + PIPE_COST) / (2 * PTG_REACH + 2)   # 启发式：地下管道串每格的最低代价（偏乐观）


class PipeRouteError(RuntimeError):
    pass


class PipeRouter:
    def __init__(self, data: GameData, fluid: str, bounds: tuple[int, int, int, int], blocked: set[Tile],
                 near_foreign: set[Tile], spans: list[tuple[int, int, int, int]], ptg_tiles: dict[Tile, int]) -> None:
        """bounds: (x0, y0, x1, y1) 含两端；blocked：地面不能放东西的格子；near_foreign：贴着别的流体网的格子；
        spans：已有地下段 (轴, 固定坐标, 起, 止)；ptg_tiles：已有地下管道格 -> 轴（0 横 1 竖）。"""
        self.data = data
        self.fluid = fluid
        self.bounds = bounds
        self.blocked = blocked
        self.near_foreign = near_foreign
        self.ptg_tiles = ptg_tiles
        self.spans: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for ax, fixed, lo, hi in spans:
            self.spans.setdefault((ax, fixed), []).append((lo, hi))

    def ok(self, t: Tile) -> bool:
        x0, y0, x1, y1 = self.bounds
        return x0 <= t[0] <= x1 and y0 <= t[1] <= y1 and t not in self.blocked and t not in self.near_foreign

    def _inside_span(self, t: Tile, ax: int) -> bool:
        fixed, v = (t[1], t[0]) if ax == 0 else (t[0], t[1])
        return any(lo < v < hi for lo, hi in self.spans.get((ax, fixed), []))

    def _span_ok(self, a: Tile, b: Tile, d: int) -> bool:
        ax = 0 if d in (E, W) else 1
        if self._inside_span(a, ax) or self._inside_span(b, ax):
            return False
        t = add(a, d)
        while t != b:
            if self.ptg_tiles.get(t) == ax:
                return False
            t = add(t, d)
        return True

    def route(self, start: Tile, goals: set[Tile], max_expand: int = 400000, start_d: int | None = None) -> list[Entity]:
        """start_d：起点背后是口时朝外的方向。起点四邻都走不了（口外第二格被占、两边是模块保留圈）时，
        起点直接放地下管道入口（地上一侧朝口）往 start_d 钻出去。"""
        if not goals:
            raise PipeRouteError("没有终点")
        if not self.ok(start):
            raise PipeRouteError(f"起点 {start} 被占或贴着别的流体")
        gx0, gy0 = min(g[0] for g in goals), min(g[1] for g in goals)
        gx1, gy1 = max(g[0] for g in goals), max(g[1] for g in goals)

        coarse = self._coarse_dist(goals)

        def h(t: Tile) -> float:
            dx = max(gx0 - t[0], 0, t[0] - gx1)
            dy = max(gy0 - t[1], 0, t[1] - gy1)
            cd = coarse.get(self._cell(t))
            far = (cd - 1) * CELL if cd is not None else (dx + dy) + UNREACHED
            return max(dx + dy, far) * PER_TILE

        # 状态：(格子, 强制方向)；-1 是普通管道（可往四边走），否则是地下管道出口（只能沿它的朝向继续）
        Key = tuple[Tile, int]
        tie = itertools.count()
        startk: Key = (start, -1)
        best: dict[Key, float] = {startk: 0.0}
        prev: dict[Key, tuple[Key | None, tuple[Tile, int] | None]] = {startk: (None, None)}
        heap: list[tuple[float, int, Key]] = [(h(start) * WEIGHT, next(tie), startk)]
        if start_d is not None and not any(self.ok(add(start, d)) for d in (N, E, S, W)):
            for k in range(PTG_REACH, 1, -1):
                b = add(start, start_d, k)
                if self.ok(b) and b not in goals and self._span_ok(start, b, start_d):
                    bk: Key = (b, start_d)
                    best[bk] = 2 * PTG_COST + STEP_COST * k
                    prev[bk] = (startk, (start, start_d))
                    heapq.heappush(heap, (best[bk] + h(b) * WEIGHT, next(tie), bk))   # 每个落点都试（最远的可能是死路）
        expanded = 0
        while heap:
            _, _, cur = heapq.heappop(heap)
            t, fd = cur
            gcur = best[cur]
            if fd == -1 and t in goals:
                return self._build(cur, prev)
            expanded += 1
            if expanded > max_expand:
                break
            pk = prev[cur][0]
            back = pk[0] if pk is not None else None
            for d in ([fd] if fd >= 0 else [N, E, S, W]):
                n = add(t, d)
                # 不许掉头：往回走一格再从那格钻地下，同一格会放两个实体
                if n == back or not self.ok(n):
                    continue
                cand: list[tuple[Key, float, tuple[Tile, int] | None]] = [((n, -1), PIPE_COST + STEP_COST, None)]
                # 终点格只能放普通管道：地下管道两端落在终点上，会走过头再绕回来，同一格放两个实体
                for k in (range(PTG_REACH, 1, -1) if n not in goals else ()):
                    b = add(n, d, k)
                    if self.ok(b) and b not in goals and self._span_ok(n, b, d):
                        cand.append(((b, d), 2 * PTG_COST + STEP_COST * (k + 1), (n, d)))
                        break
                for nk, c, hop in cand:
                    g2 = gcur + c
                    if g2 < best.get(nk, 1e18) - 1e-9:
                        best[nk] = g2
                        prev[nk] = (cur, hop)
                        heapq.heappush(heap, (g2 + h(nk[0]) * WEIGHT, next(tie), nk))
        raise PipeRouteError(f"管道 {start} → {len(goals)} 个终点格找不到路线（展开 {expanded}）")

    def with_pumps(self, path: list[Entity], first: int | None, span: int) -> list[Entity]:
        """长管线插泵：流体从 path[-1]（水源/已有管网）流向 path[0]（产线口），一段管网超过约 320 格机器就
        拿不到流体。从水源那头起第一段不超过 first 格、之后每段不超过 span 格放一台泵。

        泵的位置：两对地下管道首尾相接处（前一对出口 a 朝 d，后一对入口紧挨着）——把后一对入口往前挪
        两格，空出来的两格放泵；或者一串直的普通管道中间两节换成泵。"""
        if first is None:
            return path
        cum = _seg_len(path)
        total = cum[-1]
        if total <= first and total <= span:
            return path
        cands: list[tuple[int, str, int]] = []      # (离水源的格数, 种类, 下标)
        for i in range(len(path) - 1):
            a, b = path[i], path[i + 1]
            if (a.name == PTG and b.name == PTG and b.tile == add(a.tile, a.d) and b.d == OPPOSITE[a.d]
                    and i + 2 < len(path) and path[i + 2].name == PTG):
                c = path[i + 2]
                k = abs(c.x - b.x) + abs(c.y - b.y)
                t2, t3 = add(a.tile, a.d, 2), add(a.tile, a.d, 3)
                ax = 0 if a.d in (E, W) else 1
                if k >= 4 and self.ok(t2) and self.ok(t3) and not self._inside_span(t3, ax):
                    cands.append((total - cum[i + 1], "ptg", i))
            # 地下管道出口 a、一节普通管道、地下管道入口：入口往前挪一格，普通管道和原入口两格放泵
            if (a.name == PTG and b.name == PIPE and b.tile == add(a.tile, a.d) and i + 3 < len(path)
                    and path[i + 2].name == PTG and path[i + 2].tile == add(a.tile, a.d, 2)
                    and path[i + 2].d == OPPOSITE[a.d] and path[i + 3].name == PTG):
                c = path[i + 3]
                t3 = add(a.tile, a.d, 3)
                ax = 0 if a.d in (E, W) else 1
                if abs(c.x - t3[0]) + abs(c.y - t3[1]) >= 2 and self.ok(t3) and not self._inside_span(t3, ax):
                    cands.append((total - cum[i + 2], "ptg1", i))
            # 两节直的普通管道：前后是同一直线上的普通管道，或者朝着它们的地下管道（出口在前、入口在后）
            if 1 <= i and i + 2 < len(path) and a.name == PIPE and b.name == PIPE:
                d1 = (b.x - a.x, b.y - a.y)
                pa, pb = path[i - 1], path[i + 2]
                dk = next(k for k, v in DIRV.items() if v == d1)
                before = (pa.x + d1[0], pa.y + d1[1]) == a.tile and (pa.name == PIPE or (pa.name == PTG and pa.d == dk))
                after = (b.x + d1[0], b.y + d1[1]) == pb.tile and (pb.name == PIPE or (pb.name == PTG and pb.d == OPPOSITE[dk]))
                if before and after:
                    cands.append((total - cum[i + 1], "pipe", i))
        chosen: list[tuple[str, int]] = []
        last, limit = 0, first
        while total - last > (min(first, span) if not chosen else span):
            ok = [c for c in cands if last + 8 <= c[0] <= last + limit]
            if not ok:
                raise PipeRouteError(f"管线 {total} 格，离水源 {last}–{last + limit} 格之间找不到放泵的位置")
            best = max(ok, key=lambda c: c[0])
            chosen.append((best[1], best[2]))
            last, limit = best[0], span
        role = fluid_role(self.fluid)
        out = list(path)
        for kind, i in sorted(chosen, key=lambda c: -c[1]):
            a, b = out[i], out[i + 1]
            if kind == "ptg":
                d = a.d
                t1, t2, t3 = b.tile, add(a.tile, d, 2), add(a.tile, d, 3)
                pump = make(self.data, PUMP, min(t1[0], t2[0]), min(t1[1], t2[1]), OPPOSITE[d], role=role)
                out[i + 1:i + 2] = [pump, make(self.data, PTG, t3[0], t3[1], OPPOSITE[d], role=role)]
            elif kind == "ptg1":
                d = a.d
                t1, t2, t3 = b.tile, add(a.tile, d, 2), add(a.tile, d, 3)
                pump = make(self.data, PUMP, min(t1[0], t2[0]), min(t1[1], t2[1]), OPPOSITE[d], role=role)
                out[i + 1:i + 3] = [pump, make(self.data, PTG, t3[0], t3[1], OPPOSITE[d], role=role)]
            else:
                d = next(k for k, v in DIRV.items() if v == (b.x - a.x, b.y - a.y))
                pump = make(self.data, PUMP, min(a.x, b.x), min(a.y, b.y), OPPOSITE[d], role=role)
                out[i:i + 2] = [pump]
        return out

    def _cell(self, t: Tile) -> tuple[int, int]:
        return ((t[0] - self.bounds[0]) // CELL, (t[1] - self.bounds[1]) // CELL)

    def _coarse_dist(self, goals: set[Tile]) -> dict[tuple[int, int], int]:
        """粗格（CELL×CELL）BFS 到终点的格数，当启发式：直线距离看不见大湖，A* 会先把湖前的死角填满。
        粗格里有一格能放管子就算通；中间隔一个整块不通的粗格也能过（地下管道一跳 10 格）。"""
        x0, y0, x1, y1 = self.bounds
        nx, ny = (x1 - x0) // CELL + 1, (y1 - y0) // CELL + 1
        open_: set[tuple[int, int]] = set()
        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                c = ((x - x0) // CELL, (y - y0) // CELL)
                if c not in open_ and self.ok((x, y)):
                    open_.add(c)
        start = {self._cell(g) for g in goals}
        dist = {c: 1 for c in start}
        q = collections.deque(start)
        while q:
            c = q.popleft()
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                for k in (1, 2):
                    n = (c[0] + dx * k, c[1] + dy * k)
                    if not (0 <= n[0] < nx and 0 <= n[1] < ny):
                        break
                    if n in open_:
                        if n not in dist:
                            dist[n] = dist[c] + k
                            q.append(n)
                        break
        return dist

    def _build(self, key: tuple[Tile, int], prev: dict) -> list[Entity]:  # type: ignore[type-arg]
        role = fluid_role(self.fluid)
        out: list[Entity] = []
        cur = key
        skip: Tile | None = None
        while cur is not None:
            p, hop = prev[cur]
            t, fd = cur
            if hop is None:
                if t != skip:
                    out.append(make(self.data, PIPE, t[0], t[1], role=role))
            else:
                a, d = hop
                out.append(make(self.data, PTG, t[0], t[1], d, role=role))              # 出口朝前
                out.append(make(self.data, PTG, a[0], a[1], OPPOSITE[d], role=role))    # 入口朝后
                skip = a if p is not None and p[0] == a else None     # 起点直接钻地下：起点不再放普通管道
            cur = p
        out.reverse()
        return out


def _seg_len(path: list[Entity]) -> list[int]:
    """沿管线从 path[0] 起的累计格数（地下段按格算）。"""
    out = [0]
    for a, b in zip(path, path[1:]):
        out.append(out[-1] + abs(a.x - b.x) + abs(a.y - b.y))
    return out


def densify(path: list[Entity]) -> list[Entity]:
    """把地下段补成连续格子（只给沿线放电线杆用，不施工）。"""
    out: list[Entity] = []
    for i, e in enumerate(path):
        out.append(e)
        if e.name == PTG and i + 1 < len(path) and path[i + 1].name == PTG:
            a, b = e.tile, path[i + 1].tile
            if a[0] == b[0] or a[1] == b[1]:
                dx = (b[0] > a[0]) - (b[0] < a[0])
                dy = (b[1] > a[1]) - (b[1] < a[1])
                t = (a[0] + dx, a[1] + dy)
                while t != b:
                    out.append(e.model_copy(update={"x": t[0], "y": t[1], "name": PIPE}))
                    t = (t[0] + dx, t[1] + dy)
    return out
