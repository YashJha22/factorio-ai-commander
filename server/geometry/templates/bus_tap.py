"""主总线几何：车道、优先分流取料口（tap）、汇入口（feed）。

坐标（世界格子，y 向南增大）：
- 总线南沿是第 B 行。车道按创建顺序编号 k，组 g = k // 4，组内序号 j = k % 4（j=0 最靠南）。
  车道 k 在第 lane_row(k) = B-1-(6g+j) 行，物流向东。每组 4 行车道，组与组之间空 2 行
  （第 B-6g-5、B-6g-6 行），给分流支路和汇入支路走地下带用。
- 第 B 行留给总线结构（支路末端、汇入起点）；B+1..B+C-1 行是走廊，由自动布线使用；
  产线槽位从第 B+C 行开始。北侧不放任何东西。

取料口（车道 k 在第 X 列）：
    (X, y) 放朝东的分流器，占 (X,y) 与 (X,y+1)，输出优先 "right"（南侧），优先喂支路；
    支路从 (X+1, y+1) 向南：先穿过本组更低车道（这些车道在 [X, X+1] 开“窗口”，
    在 X-1 入地、X+2 出地），再用竖向地下带逐组钻过更南的组（入口在下沿空行 B-6g-5，出口在 B-6g），
    最终在第 B 行向南流入走廊格 (X+1, B+1)。
    分流器朝东输出到朝南的支路首格，这一格只有侧面来料，会自动变成弯道，两条车道都保留。
汇入口（车道 k 在第 c 列）：
    走廊把物品送到 (c, B+1) 向北流入 (c, B)；竖向地下带逐组钻过更南的组（入口 B-6g、出口 B-6g-5），
    再穿过本组更低车道的窗口 [c, c]，最后流进车道首格 (c, y)。
    车道首格只有南侧来料，是弯道，两条车道都保留；如果车道早已从更西边开始，就变成侧面挤入（只占南侧车道）。
"""

from __future__ import annotations

from pydantic import BaseModel

from server.rules.gamedata import GameData
from server.geometry.templates.base import E, N, S, Entity, Tile, make

GROUP = 4
GROUP_PITCH = 6


class BusGeometryError(ValueError):
    """总线结构在这个位置放不下（窗口太长、和车道起点冲突等）。"""


class BusGeom(BaseModel):
    x0: int
    B: int
    corridor: int = 6
    belt: str = "transport-belt"

    def lane_row(self, k: int) -> int:
        g, j = divmod(k, GROUP)
        return self.B - 1 - (GROUP_PITCH * g + j)

    def corridor_rows(self) -> tuple[int, int]:
        """走廊可用行（含两端）。"""
        return (self.B + 1, self.B + self.corridor - 1)

    @property
    def slot_y(self) -> int:
        return self.B + self.corridor

    def north_edge(self, lanes: int) -> int:
        """最北一条车道所在行。"""
        return self.lane_row(lanes - 1) if lanes else self.B


class Window(BaseModel):
    """车道 lane 在 [a, b] 列让出地面（a-1 入地、b+1 出地）。"""

    lane: int
    a: int
    b: int


class Structure(BaseModel):
    """一个取料口或汇入口的全部实体，以及它要求更低车道开的窗口。"""

    kind: str
    lane: int
    col: int
    entities: list[Entity]
    windows: list[Window]
    corridor_tile: Tile          # 取料口：支路流入的走廊格；汇入口：走廊要送达的格子
    corridor_dir: int            # 取料口：S（向南流进走廊）；汇入口：N（向北流出走廊）
    splitter_col: int | None = None


def tap_structure(geom: BusGeom, data: GameData, k: int, X: int) -> Structure:
    g, j = divmod(k, GROUP)
    y = geom.lane_row(k)
    B = geom.B
    ug = data.underground_for(geom.belt)
    ents = [make(data, data.splitter_for(geom.belt), X, y, E, out_prio="right", role="bus-tap")]
    col = X + 1
    bottom = B if g == 0 else B - GROUP_PITCH * g
    for yy in range(y + 1, bottom + 1):
        ents.append(make(data, geom.belt, col, yy, S, role="bus-tap"))
    for gg in range(g - 1, -1, -1):
        ents.append(make(data, ug, col, B - GROUP_PITCH * gg - 5, S, ug="input", role="bus-tap"))
        ents.append(make(data, ug, col, B - GROUP_PITCH * gg, S, ug="output", role="bus-tap"))
    windows = [Window(lane=g * GROUP + jj, a=X, b=X + 1) for jj in range(j)]
    return Structure(kind="tap", lane=k, col=X, entities=ents, windows=windows,
                     corridor_tile=(col, B + 1), corridor_dir=S, splitter_col=X)


def feed_structure(geom: BusGeom, data: GameData, k: int, c: int) -> Structure:
    g, j = divmod(k, GROUP)
    y = geom.lane_row(k)
    B = geom.B
    ug = data.underground_for(geom.belt)
    ents: list[Entity] = []
    for gg in range(g):
        ents.append(make(data, ug, c, B - GROUP_PITCH * gg, N, ug="input", role="bus-feed"))
        ents.append(make(data, ug, c, B - GROUP_PITCH * gg - 5, N, ug="output", role="bus-feed"))
    top = B if g == 0 else B - GROUP_PITCH * g
    for yy in range(top, y, -1):
        ents.append(make(data, geom.belt, c, yy, N, role="bus-feed"))
    windows = [Window(lane=g * GROUP + jj, a=c, b=c) for jj in range(j)]
    return Structure(kind="feed", lane=k, col=c, entities=ents, windows=windows,
                     corridor_tile=(c, B + 1), corridor_dir=N)


def merge_windows(windows: list[tuple[int, int]], max_between: int) -> list[tuple[int, int]]:
    """合并同一条车道上的窗口：两个窗口之间放不下“出口 + 入口”（间隔 < 2 格）就并成一个。"""
    out: list[tuple[int, int]] = []
    for a, b in sorted(windows):
        if out and a < out[-1][1] + 3:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    for a, b in out:
        if b - a + 1 > max_between:
            raise BusGeometryError(f"车道窗口 [{a},{b}] 长 {b - a + 1} 格，超过地下带最大间隔 {max_between}")
    return out


def lane_entities(geom: BusGeom, data: GameData, k: int, fc: int, end: int, windows: list[tuple[int, int]],
                  splitter_cols: list[int], from_west: bool) -> list[Entity]:
    """车道 k 从第 fc 列到第 end 列（含）的地面实体；分流器本身属于取料口，这里只留空位。"""
    y = geom.lane_row(k)
    ug = data.underground_for(geom.belt)
    max_between = data.undergrounds[ug].max_distance - 1
    live = [(a, b) for a, b in windows if b + 1 >= fc]
    merged = merge_windows(live, max_between)
    for a, b in merged:
        lo = fc if from_west else fc + 1
        if a - 1 < lo:
            raise BusGeometryError(f"车道 {k} 的窗口 [{a},{b}] 压到了车道起点 {fc}")
        if b + 1 > end:
            raise BusGeometryError(f"车道 {k} 的窗口 [{a},{b}] 超出总线末端 {end}")
    for X in splitter_cols:
        if X - 1 < fc:
            raise BusGeometryError(f"车道 {k} 的分流器在第 {X} 列，车道从第 {fc} 列才开始")
        for a, b in merged:
            if a - 1 <= X <= b + 1:
                raise BusGeometryError(f"车道 {k} 的分流器第 {X} 列落在窗口 [{a},{b}] 里")
    skip = set(splitter_cols)
    ent_in = {a - 1 for a, _ in merged}
    ent_out = {b + 1 for _, b in merged}
    hole = {x for a, b in merged for x in range(a, b + 1)}
    out: list[Entity] = []
    for x in range(fc, end + 1):
        if x in skip or x in hole:
            continue
        if x in ent_in:
            out.append(make(data, ug, x, y, E, ug="input", role="bus-lane"))
        elif x in ent_out:
            out.append(make(data, ug, x, y, E, ug="output", role="bus-lane"))
        else:
            out.append(make(data, geom.belt, x, y, E, role="bus-lane"))
    return out


CROSS_STUB_GROUPS = 3
STUB = GROUP_PITCH * CROSS_STUB_GROUPS  # 穿越口北端默认预留 3 组车道（12 条车道 = 18 格）直带北扩空间


def cross_entities(geom: BusGeom, data: GameData, c: int, groups: int,
                   stub: int = STUB) -> tuple[list[Entity], Tile, Tile]:
    """送料带在第 c 列从北向南钻过总线（不含电线杆）。

    groups 是当前车道组数。每组用一对竖向地下带跳过（入口在组北侧空行 B-6g-5、出口在 B-6g），
    第 B+1 行入地、第 slot_y 行出地跳过走廊；北端在顶组入口之上铺 stub 节向南的直带
    （以后加的车道组在穿越列开窗口让它从地面过；正在执行的计划还要加好几组时调用方把 stub 加长到预留区外）。
    返回 (实体, 北侧送料带最后一节的格子, 南侧送料带第一节的格子)，两头都朝南。
    """
    B = geom.B
    ug = data.underground_for(geom.belt)
    reach = data.undergrounds[ug].max_distance
    if geom.corridor - 1 > reach:      # 第 B+1 行入地、第 B+corridor 行出地
        raise BusGeometryError(f"走廊 {geom.corridor} 行，{ug} 一跳最远 {reach} 格，跳不过去")
    if groups < 1:
        raise BusGeometryError("总线还没有车道，不用穿越")
    top = B - GROUP_PITCH * (groups - 1) - 5
    ents = [make(data, geom.belt, c, y, S, role="bus-cross") for y in range(top - stub, top)]
    for g in range(groups - 1, -1, -1):
        ents.append(make(data, ug, c, B - GROUP_PITCH * g - 5, S, ug="input", role="bus-cross"))
        ents.append(make(data, ug, c, B - GROUP_PITCH * g, S, ug="output", role="bus-cross"))
    ents.append(make(data, ug, c, B + 1, S, ug="input", role="bus-cross"))
    ents.append(make(data, ug, c, geom.slot_y, S, ug="output", role="bus-cross"))
    return ents, (c, top - stub - 1), (c, geom.slot_y + 1)


def pipe_cross_entities(geom: BusGeom, data: GameData, c: int, groups: int, fluid: str,
                        stub: int = STUB) -> tuple[list[Entity], Tile, Tile]:
    """流体管线在第 c 列用地下管道从北向南钻过总线（不含电线杆）。

    每组 4 条车道用一对竖向地下管道跳过（北端 B-6g-5 朝北、南端 B-6g 朝南，跨度 5 ≤ 10），
    相邻两组的南端 B-6g 与北端 B-6g+1 紧挨直连；走廊用 (B+1 朝北, slot_y 朝南) 跳过；
    北端在顶组之上铺 stub 节普通管道（以后新加的车道组在穿越列开窗口用地下带越过它）。
    返回 (实体, 北侧连接格, 南侧连接格)。
    """
    from server.geometry.templates.fluids import PIPE, PTG, PTG_REACH, fluid_role
    B = geom.B
    if geom.corridor - 1 > PTG_REACH:
        raise BusGeometryError(f"走廊 {geom.corridor} 行，地下管道一跳最远 {PTG_REACH} 格，跳不过去")
    if groups < 1:
        raise BusGeometryError("总线还没有车道，不用管线穿越")
    top = B - GROUP_PITCH * (groups - 1) - 5
    role = fluid_role(fluid)
    ents = [make(data, PIPE, c, y, role=role) for y in range(top - stub, top)]
    for g in range(groups - 1, -1, -1):
        ents.append(make(data, PTG, c, B - GROUP_PITCH * g - 5, N, role=role))
        ents.append(make(data, PTG, c, B - GROUP_PITCH * g, S, role=role))
    ents.append(make(data, PTG, c, B + 1, N, role=role))
    ents.append(make(data, PTG, c, geom.slot_y, S, role=role))
    return ents, (c, top - stub - 1), (c, geom.slot_y + 1)
