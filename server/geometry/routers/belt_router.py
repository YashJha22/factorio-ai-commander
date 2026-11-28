"""自动布线（Auto-Router）：曼哈顿网格上的 A*，遇到障碍优先用地下带钻过去而不是绕路。

搜索状态是 (格子, 进入方向)。每一步二选一：
- 放一节传送带，朝向 d_out（不能掉头），走到相邻格；代价 1，转弯再加 0.5；
- 在本格放地下带入口（只能直行进入），往前第 k 格放出口，走到出口前方一格；
  代价 (k+1) + 0.5，即比铺同样长的直传送带贵 0.5。直线可走时用传送带；
  遇到障碍时绕路至少多 2 格再加两次转弯，所以总是优先钻地下带。

不能落脚的格子：
- 已被实体占用的格子，调用方额外封锁的格子；
- 已有传送带/地下带/分流器/机械臂往里送料的格子（会把别人的物品并进来或侧挤，起点格除外）；
- 机械臂的取料格和放料格（放上传送带会被机械臂乱取乱放）；
- 旧厂（棕地）模式下离玩家建筑不足 2 格的格子：由调用方放进 blocked。
地下带额外规则（与游戏的配对规则一致）：新地下带的两端之间不能有同名同轴的地下带，
新两端也不能落在已有同名同轴地下带对的区间里，否则游戏里会配错对。

路线本身只往“下一格”送料，所以新放的传送带不会侧挤到旧传送带上；
拐弯处只有一个来料方向，游戏会把它画成弯道，两条车道都保留。
"""

from __future__ import annotations

import heapq
from collections.abc import Callable, Iterable

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData
from server.geometry.templates.base import (BELTS, INSERTERS, OPPOSITE, SPLITTERS, UNDERGROUNDS, E, Entity, Layout, N, S, Tile, W,
                                   _axis, add, inserter_tiles, make, underground_pairs)

DIRS = (N, E, S, W)
TURN_COST = 0.5
UG_EXTRA = 0.5


class RouteError(RuntimeError):
    """找不到路线。"""


class SelfCrossError(RouteError):
    """路线在某格自交（极少见），调用方把该格封掉重找。"""

    def __init__(self, tile: Tile) -> None:
        super().__init__(f"路线在 {tile} 自交")
        self.tile = tile


class RouteResult(BaseModel):
    entities: list[Entity] = Field(default_factory=list)
    cost: float = 0.0
    belts: int = 0
    undergrounds: int = 0      # 地下带对数


class _Span(BaseModel):
    name: str
    axis: int
    line: int
    lo: int
    hi: int


def _line_pos(t: Tile, axis: int) -> tuple[int, int]:
    """(所在直线, 沿线位置)。axis 0 为东西向（直线是 y），1 为南北向（直线是 x）。"""
    return (t[1], t[0]) if axis == 0 else (t[0], t[1])


class Router:
    """在给定障碍物上找传送带路线。

    obstacles：已存在的实体（布局或实体列表），可以是 AI 自建的，也可以是 scan_area 读到的玩家建筑；
    bounds：(x0, y0, x1, y1) 闭区间，路线只能落在这个矩形里；
    blocked：额外禁止落脚的格子（如离玩家建筑 2 格内、预留给其他连线的端点）。
    """

    def __init__(self, data: GameData, belt: str, obstacles: Layout | Iterable[Entity],
                 bounds: tuple[int, int, int, int], blocked: Iterable[Tile] = (),
                 allow_underground: bool = True) -> None:
        self.data = data
        self.belt = belt
        self.ug = data.underground_for(belt)
        self.allow_underground = allow_underground
        self.max_dist = data.undergrounds[self.ug].max_distance if allow_underground else 1
        lay = obstacles if isinstance(obstacles, Layout) else Layout(entities=list(obstacles))
        self.bounds = bounds
        self.occ: set[Tile] = set()
        for e in lay.entities:
            self.occ.update(e.tiles())
        self.blocked: set[Tile] = set(blocked)
        self.inflow: set[Tile] = set()
        self.ug_tiles: dict[tuple[str, int, int], set[int]] = {}
        self.spans: list[_Span] = []
        self.span_idx: dict[tuple[str, int, int], list[tuple[int, int]]] = {}   # (名, 轴, 直线) → [(lo, hi)]
        pairs, _ = underground_pairs(lay, data)
        for e in lay.entities:
            if e.name in BELTS:
                self.inflow.add(add(e.tile, e.d))
            elif e.name in UNDERGROUNDS:
                if e.ug == "output":
                    self.inflow.add(add(e.tile, e.d))
                ax = _axis(e.d)
                line, pos = _line_pos(e.tile, ax)
                self.ug_tiles.setdefault((e.name, ax, line), set()).add(pos)
            elif e.name in SPLITTERS:
                for t in e.tiles():
                    self.inflow.add(add(t, e.d))
            elif e.name in INSERTERS and data.inserter_of(e.name) is not None:
                pick, drop = inserter_tiles(e, data)
                self.blocked.add(pick)
                self.blocked.add(drop)
        for i, j in pairs.items():
            a, b = lay.entities[i], lay.entities[j]
            ax = _axis(a.d)
            la, pa = _line_pos(a.tile, ax)
            _, pb = _line_pos(b.tile, ax)
            self.spans.append(_Span(name=a.name, axis=ax, line=la, lo=min(pa, pb), hi=max(pa, pb)))
            self.span_idx.setdefault((a.name, ax, la), []).append((min(pa, pb), max(pa, pb)))

    # ---- 可行性 ----

    def _inside(self, t: Tile) -> bool:
        x0, y0, x1, y1 = self.bounds
        return x0 <= t[0] <= x1 and y0 <= t[1] <= y1

    def _free(self, t: Tile, start: Tile) -> bool:
        if not self._inside(t) or t in self.occ or t in self.blocked:
            return False
        return t == start or t not in self.inflow

    def _ug_ok(self, a: Tile, b: Tile, d: int) -> bool:
        ax = _axis(d)
        line, pa = _line_pos(a, ax)
        _, pb = _line_pos(b, ax)
        lo, hi = min(pa, pb), max(pa, pb)
        for p in self.ug_tiles.get((self.ug, ax, line), ()):
            if lo < p < hi:
                return False
        for slo, shi in self.span_idx.get((self.ug, ax, line), ()):
            if slo < pa < shi or slo < pb < shi:
                return False
        return True

    def connected(self, start: Tile, goal: Tile) -> bool:
        """宽松连通：只看能不能落脚，走相邻格或沿直线跳 2..max_dist 格（地下带），不管方向、配对规则。
        真实路线一定满足这个条件，所以这里不连通就一定找不到路线。两头交替泛洪，一头被围住时很快结束。"""
        if start == goal:
            return True
        seen = ({start}, {goal})
        todo: tuple[list[Tile], list[Tile]] = ([start], [goal])
        span = range(1, self.max_dist + 1)
        while todo[0] and todo[1]:
            side = 0 if len(todo[0]) <= len(todo[1]) else 1
            nxt: list[Tile] = []
            mine, other = seen[side], seen[1 - side]
            for t in todo[side]:
                for d in DIRS:
                    for k in span:
                        nt = add(t, d, k)
                        if nt in mine or not self._free(nt, start):
                            if not self._inside(nt):
                                break
                            continue
                        if nt in other:
                            return True
                        mine.add(nt)
                        nxt.append(nt)
            todo[side][:] = nxt
        return False

    # ---- 搜索 ----

    def route(self, start: Tile, d_in: int, goal: Tile, goal_dir: int, max_expand: int = 200000) -> RouteResult:
        """从 start（物品沿 d_in 方向流进这一格）铺到 goal，goal 上的传送带朝 goal_dir 把物品送出去。"""
        if not self._free(start, start):
            raise RouteError(f"起点 {start} 不能放传送带")
        if not self._free(goal, start):
            raise RouteError(f"终点 {goal} 不能放传送带")
        if not self.connected(start, goal):
            raise RouteError(f"{start} -> {goal} 在范围 {self.bounds} 内不连通（宽松检查，未展开）")
        if start == goal:
            if d_in == OPPOSITE[goal_dir]:
                raise RouteError("起点即终点但方向相反")
            return RouteResult(entities=[make(self.data, self.belt, goal[0], goal[1], goal_dir, role="route")],
                               cost=1, belts=1)

        def h(t: Tile) -> float:
            return abs(t[0] - goal[0]) + abs(t[1] - goal[1])

        # came[state] = (前一状态, 动作)；动作 ("b", 格子, 朝向) 或 ("u", 入口, 出口, 朝向)
        Action = tuple[str, Tile, int] | tuple[str, Tile, Tile, int]
        State = tuple[Tile, int]
        start_state: State = (start, d_in)
        best: dict[State, float] = {start_state: 0.0}
        came: dict[State, tuple[State, Action] | None] = {start_state: None}
        heap: list[tuple[float, int, float, State]] = [(h(start), 0, 0.0, start_state)]
        tie = 0
        expanded = 0
        final: tuple[State, Action, float] | None = None
        while heap:
            f, _, g, st = heapq.heappop(heap)
            if g > best.get(st, float("inf")) + 1e-12:
                continue
            if final is not None and f >= final[2] - 1e-12:
                break
            expanded += 1
            if expanded > max_expand:
                break
            t, din = st
            if t == goal:
                if din != OPPOSITE[goal_dir]:
                    cost = g + 1 + (TURN_COST if goal_dir != din else 0)
                    if final is None or cost < final[2]:
                        final = (st, ("b", t, goal_dir), cost)
                continue
            for dout in DIRS:
                if dout == OPPOSITE[din]:
                    continue
                nt = add(t, dout)
                if not self._free(nt, start):
                    continue
                ns: State = (nt, dout)
                ng = g + 1 + (TURN_COST if dout != din else 0)
                if ng < best.get(ns, float("inf")) - 1e-12:
                    best[ns] = ng
                    came[ns] = (st, ("b", t, dout))
                    tie += 1
                    heapq.heappush(heap, (ng + h(nt), tie, ng, ns))
            for k in range(2, self.max_dist + 1):
                ex = add(t, din, k)
                if not self._inside(ex):
                    break
                if not self._free(ex, start) or not self._ug_ok(t, ex, din):
                    continue
                cost_ug = g + k + 1 + UG_EXTRA
                if ex == goal and din == goal_dir:
                    if final is None or cost_ug < final[2]:
                        final = (st, ("u", t, ex, din), cost_ug)
                    continue
                nt = add(ex, din)
                if not self._free(nt, start):
                    continue
                ns = (nt, din)
                ng = cost_ug
                if ng < best.get(ns, float("inf")) - 1e-12:
                    best[ns] = ng
                    came[ns] = (st, ("u", t, ex, din))
                    tie += 1
                    heapq.heappush(heap, (ng + h(nt), tie, ng, ns))
        if final is None:
            raise RouteError(f"{start} -> {goal} 在范围 {self.bounds} 内找不到路线（展开 {expanded} 个状态）")
        actions: list[Action] = [final[1]]
        cur = came[final[0]]
        while cur is not None:
            prev, act = cur
            actions.append(act)
            cur = came[prev]
        actions.reverse()
        res = RouteResult(cost=final[2])
        used: set[Tile] = set()
        for act in actions:
            if act[0] == "b":
                _, t, d = act  # type: ignore[misc]
                res.entities.append(make(self.data, self.belt, t[0], t[1], d, role="route"))
                res.belts += 1
                tiles = [t]
            else:
                _, a, b, d = act  # type: ignore[misc]
                res.entities.append(make(self.data, self.ug, a[0], a[1], d, ug="input", role="route"))
                res.entities.append(make(self.data, self.ug, b[0], b[1], d, ug="output", role="route"))
                res.undergrounds += 1
                tiles = [a, b]
            for t in tiles:
                if t in used:
                    raise SelfCrossError(t)
                used.add(t)
        self._check_self_ug(res)
        return res

    def _check_self_ug(self, res: RouteResult) -> None:
        """路线自己的地下带之间也要满足配对规则。"""
        lay = Layout(entities=res.entities)
        _, issues = underground_pairs(lay, self.data)
        if issues:
            raise RouteError(f"路线自身地下带冲突：{issues[0].detail}")


def route_with_retry(data: GameData, belt: str, obstacles: Layout, bounds: tuple[int, int, int, int],
                     start: Tile, d_in: int, goal: Tile, goal_dir: int, blocked: Iterable[Tile] = (),
                     validate: Callable[[RouteResult], list[Tile]] | None = None, attempts: int = 8,
                     allow_underground: bool = True) -> RouteResult:
    """找路线；路线自交或全局校验发现冲突时，把出问题的格子封掉再找。

    validate(结果) 返回冲突格子列表，空列表表示通过。
    """
    extra: set[Tile] = set(blocked)
    reason = ""
    for _ in range(attempts):
        try:
            res = Router(data, belt, obstacles, bounds, extra,
                         allow_underground=allow_underground).route(start, d_in, goal, goal_dir)
        except SelfCrossError as ex:
            extra.add(ex.tile)
            reason = str(ex)
            continue
        bad = validate(res) if validate else []
        if not bad:
            return res
        bad = [t for t in bad if t not in (start, goal)]
        if not bad:
            raise RouteError("路线与已有结构冲突，且冲突就在起点/终点上")
        extra.update(bad)
        reason = f"冲突格子 {bad}"
    raise RouteError(f"重试 {attempts} 次仍找不到合规路线：{reason}")
