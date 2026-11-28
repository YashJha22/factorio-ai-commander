"""机器人指令网规划：点对点指令平台链、凸形蜂窝指令网（防跨海飞死）与集群自动补机馈送器。

设计原则（Factorio 2.1 + Space Age）：
1. `roboport_chain`：沿直线每隔 ≤ 48 格铺设互联指令平台，连接地面补给站与火箭发射井（保持完全向后兼容）；
2. `build_robonet_grid`：为工业区 / 孤岛生成凸形蜂窝指令平台网（间距 ≤ 48 格，中心多塔充电集群 + 黄箱缓冲 + 单电网），
   并严格扫描水域 / 油海 / 熔岩 / 氨海占比与内凹海湾宽度，拒绝生成跨海凹形单网（拆分独立凸包子网并建议跨海段走高架铁路）；
3. `build_swarm_feeder`：2 座蓝箱 + 2 条红线电路门控机械臂读取指令平台机器人统计信号（X/Y/Z/T），实现物流与建设机器人集群按目标规模或空闲率自动补机。
"""

from __future__ import annotations

import math
from collections import defaultdict, deque
from collections.abc import Iterable

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData
from server.rules.surface_ctx import canonical_planet, planet_profile
from server.geometry.templates.base import N, S, Entity, Layout, Tile, check_power, make
from server.geometry.templates.platform import ROBOPORT, ROBOPORT_LINK, ROBOPORT_RANGE
from server.geometry.templates.sa_machines import add_heat_pipes, ensure_connected_power
from server.geometry.terrain_math import LIQUID_CHARS

Box = tuple[float, float, float, float]      # (x0, y0, x1, y1) -> [x0, x1) × [y0, y1)

REQUESTER = "requester-chest"
STORAGE = "storage-chest"
LOGISTIC_ROBOT = "logistic-robot"
CONSTRUCTION_ROBOT = "construction-robot"


def covers(c: tuple[float, float], box: Box, rng: float = ROBOPORT_RANGE) -> bool:
    """中心在 c 的指令平台物流范围（边长 2·rng 的正方形）和 box 有重叠。"""
    return box[0] < c[0] + rng and box[2] > c[0] - rng and box[1] < c[1] + rng and box[3] > c[1] - rng


def linked(a: tuple[float, float], b: tuple[float, float], link: float = ROBOPORT_LINK) -> bool:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1])) <= link


def _supplies(p: Entity, box: Box, data: GameData) -> bool:
    sd = data.poles[p.name].supply_distance
    cx, cy = p.center()
    return box[0] < cx + sd and box[2] > cx - sd and box[1] < cy + sd and box[3] > cy - sd


def _power(data: GameData, box: Box, blocked: set[Tile], poles: list[Entity], pole: str) -> list[Entity] | None:
    """box 里的建筑怎么通电：现有电线杆够得着返回 []，补一根返回 [杆]，补不了返回 None。"""
    near = [p for p in poles if abs(p.center()[0] - (box[0] + box[2]) / 2) < 20
            and abs(p.center()[1] - (box[1] + box[3]) / 2) < 20]
    if any(_supplies(p, box, data) for p in near):
        return []
    spec = data.poles[pole]
    x0, y0, x1, y1 = int(box[0]), int(box[1]), int(box[2]), int(box[3])
    cand = [(x, y) for x in range(x0 - 2, x1 + 2) for y in range(y0 - 2, y1 + 2)
            if not (x0 <= x < x1 and y0 <= y < y1) and (x, y) not in blocked]
    cand.sort(key=lambda t: (abs(t[0] + 0.5 - (x0 + x1) / 2) + abs(t[1] + 0.5 - (y0 + y1) / 2), t))
    for t in cand:
        p = make(data, pole, t[0], t[1], N, role="robonet")
        if not _supplies(p, box, data):
            continue
        if any(math.dist(p.center(), q.center()) <= min(spec.wire_distance, data.poles[q.name].wire_distance) + 1e-9
               for q in near):
            return [p]
    return None


def roboport_chain(data: GameData, blocked: set[Tile], poles: list[Entity], start: tuple[float, float], goal: Box,
                   pole: str, search: int = 12, max_hops: int = 40,
                   joins: list[tuple[float, float]] | None = None) -> list[Entity] | None:
    """从中心在 start 的指令平台连到盖住 goal（发射井外框）为止，返回新放的指令平台和补的电线杆；
    已经盖住返回 []，连不过去返回 None。blocked 是不能落脚的格（地图、已有建筑），poles 是现有电线杆。
    joins：已经连到发射井的指令平台中心；接上其中任何一座（≤ 48 格）也算连通，就地停下（不再并排另串一条）。"""
    out: list[Entity] = []
    blocked = set(blocked)
    poles = list(poles)
    cur = start
    joins = list(joins or [])
    gc = ((goal[0] + goal[2]) / 2, (goal[1] + goal[3]) / 2)
    if joins:
        # 朝最近的接入点走（比发射井近时）
        near = min(joins, key=lambda j: math.dist(j, start))
        if math.dist(near, start) < math.dist(gc, start):
            gc = near
    w, h = data.size_of(ROBOPORT)
    for _ in range(max_hops):
        if covers(cur, goal) or any(linked(cur, j) for j in joins):
            return out
        d = max(abs(gc[0] - cur[0]), abs(gc[1] - cur[1]))
        k = min(1.0, (ROBOPORT_LINK - 4) / d) if d > 0 else 0.0
        tx, ty = cur[0] + (gc[0] - cur[0]) * k, cur[1] + (gc[1] - cur[1]) * k
        best: tuple[float, list[Entity]] | None = None
        local = [p for p in poles if max(abs(p.center()[0] - tx), abs(p.center()[1] - ty)) < search + 30]
        for x in range(int(tx - w / 2) - search, int(tx - w / 2) + search + 1):
            for y in range(int(ty - h / 2) - search, int(ty - h / 2) + search + 1):
                c = (x + w / 2, y + h / 2)
                if not linked(c, cur):
                    continue
                tiles = [(x + i, y + j) for i in range(w) for j in range(h)]
                if any(t in blocked for t in tiles):
                    continue
                score = max(abs(gc[0] - c[0]), abs(gc[1] - c[1])) + 0.01 * math.dist(c, (tx, ty))
                if best is not None and score >= best[0]:
                    continue
                pw = _power(data, (x, y, x + w, y + h), blocked, local, pole)
                if pw is None:
                    continue
                best = (score, [make(data, ROBOPORT, x, y, N, role="robonet")] + pw)
        if best is None:
            return None
        ents = best[1]
        for e in ents:
            blocked |= set(e.tiles())
            if e.name in data.poles:
                poles.append(e)
        out += ents
        cur = ents[0].center()
    return out if covers(cur, goal) or any(linked(cur, j) for j in joins) else None


# ---------------------------------------------------------------------------
# 凸形蜂窝指令平台网格（防跨海/跨湖/跨油海/跨岩浆/跨氨海飞死）
# ---------------------------------------------------------------------------


class RobonetSubZone(BaseModel):
    """单个独立凸形指令网子区。"""

    zone_id: int
    bbox: tuple[int, int, int, int]
    land_tiles: int
    liquid_fraction: float
    roboports: int = 0
    layout: Layout = Field(default_factory=Layout)


class RobonetGridResult(BaseModel):
    """凸形蜂窝指令网规划结果。

    - `ok=True, convex=True`：目标区域为安全凸区，已生成单张互联蜂窝指令网（`layout`）；
    - `ok=False, convex=False`：检测到多岛分离或大面积水域/油海/熔岩/氨海凹形缺口，拒绝连成单网，
      在 `sub_zones` 返回相互隔离的独立凸包子网，并在 `recommendation` 给出高架铁路跨海建议。
    """

    ok: bool
    convex: bool
    surface: str = "nauvis"
    liquid_fraction: float = 0.0
    max_internal_gap: int = 0
    disconnected_islands: int = 1
    layout: Layout = Field(default_factory=Layout)
    sub_zones: list[RobonetSubZone] = Field(default_factory=list)
    recommendation: str = ""
    warnings: list[str] = Field(default_factory=list)
    bom: dict[str, int] = Field(default_factory=dict)


def _extract_liquid_set(
    liquid_tiles: set[Tile] | Iterable[Tile] | dict[Tile, str] | None,
) -> set[Tile]:
    if liquid_tiles is None:
        return set()
    if isinstance(liquid_tiles, dict):
        return {
            (int(t[0]), int(t[1]))
            for t, ch in liquid_tiles.items()
            if ch in LIQUID_CHARS or str(ch).lower() in ("void", "empty-space", "water", "lava", "oil", "ammonia")
        }
    return {(int(t[0]), int(t[1])) for t in liquid_tiles}


def _analyze_convexity(
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    liq_in_box: set[Tile],
    *,
    cell_size: int = 4,
) -> tuple[list[list[tuple[int, int]]], int, tuple[int, int], float]:
    """在 4×4 粗网格上做陆地连通分量分解与内凹海湾弦宽检测。

    返回 `(islands, max_internal_gap_tiles, (cut_axis, cut_coord), liquid_fraction)`。
    `cut_axis`: 0 表示沿 x=cut_coord 竖切（东西分隔），1 表示沿 y=cut_coord 横切（南北分隔）。
    """
    area = max(1, (x1 - x0) * (y1 - y0))
    liq_frac = len(liq_in_box) / area
    nx = max(1, (x1 - x0 + cell_size - 1) // cell_size)
    ny = max(1, (y1 - y0 + cell_size - 1) // cell_size)

    liq_counts: dict[tuple[int, int], int] = defaultdict(int)
    for tx, ty in liq_in_box:
        liq_counts[((tx - x0) // cell_size, (ty - y0) // cell_size)] += 1

    land: set[tuple[int, int]] = set()
    for cy in range(ny):
        ty0 = y0 + cy * cell_size
        ch = min(cell_size, y1 - ty0)
        for cx in range(nx):
            tx0 = x0 + cx * cell_size
            cw = min(cell_size, x1 - tx0)
            ctot = max(1, cw * ch)
            if liq_counts.get((cx, cy), 0) * 2 < ctot:
                land.add((cx, cy))

    # 4-邻接洪泛找分离岛屿
    visited: set[tuple[int, int]] = set()
    islands: list[list[tuple[int, int]]] = []
    for cell in sorted(land):
        if cell in visited:
            continue
        comp: list[tuple[int, int]] = []
        q: deque[tuple[int, int]] = deque([cell])
        visited.add(cell)
        while q:
            u = q.popleft()
            comp.append(u)
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nb = (u[0] + dx, u[1] + dy)
                if nb in land and nb not in visited:
                    visited.add(nb)
                    q.append(nb)
        islands.append(comp)
    islands.sort(key=len, reverse=True)

    # 弦宽检测：沿水平 / 竖直 / 两条 45° 对角线找出陆地两端之间最宽的连续液体间隙（抓出 C 形 / U 形 / L 形 / 斜向海湾）
    by_row: dict[int, list[int]] = defaultdict(list)
    by_col: dict[int, list[int]] = defaultdict(list)
    by_diag1: dict[int, list[int]] = defaultdict(list)  # cx - cy = const
    by_diag2: dict[int, list[int]] = defaultdict(list)  # cx + cy = const
    for cx, cy in land:
        by_row[cy].append(cx)
        by_col[cx].append(cy)
        by_diag1[cx - cy].append(cx)
        by_diag2[cx + cy].append(cx)

    best_h_gap = 0
    best_h_mid = (x0 + x1) // 2
    for cy, xs in by_row.items():
        if len(xs) < 2:
            continue
        xs_s = sorted(xs)
        for a, b in zip(xs_s, xs_s[1:]):
            gap_cells = b - a - 1
            if gap_cells > best_h_gap:
                best_h_gap = gap_cells
                best_h_mid = x0 + ((a + b + 1) * cell_size) // 2

    best_v_gap = 0
    best_v_mid = (y0 + y1) // 2
    for cx, ys in by_col.items():
        if len(ys) < 2:
            continue
        ys_s = sorted(ys)
        for a, b in zip(ys_s, ys_s[1:]):
            gap_cells = b - a - 1
            if gap_cells > best_v_gap:
                best_v_gap = gap_cells
                best_v_mid = y0 + ((a + b + 1) * cell_size) // 2

    best_d_gap_tiles = 0
    best_d_cut: tuple[int, int] = (0, (x0 + x1) // 2)
    sqrt2 = math.sqrt(2.0)
    mid_x = (x0 + x1) / 2.0

    def _pick_diag_cut_x(a_cell: int, b_cell: int) -> int:
        left_x = x0 + (a_cell + 1) * cell_size
        right_x = x0 + b_cell * cell_size
        margin = max(cell_size * 2, (x1 - x0) // 5)
        if left_x >= x0 + margin and right_x <= x1 - margin:
            return (left_x + right_x) // 2
        return left_x if abs(left_x - mid_x) <= abs(right_x - mid_x) else right_x

    for d1, xs in by_diag1.items():
        if len(xs) < 2:
            continue
        xs_s = sorted(xs)
        for a, b in zip(xs_s, xs_s[1:]):
            gap_cells = b - a - 1
            if gap_cells <= 0:
                continue
            gap_tiles = int(round(gap_cells * cell_size * sqrt2))
            if gap_tiles > best_d_gap_tiles:
                best_d_gap_tiles = gap_tiles
                best_d_cut = (0, _pick_diag_cut_x(a, b))
    for d2, xs in by_diag2.items():
        if len(xs) < 2:
            continue
        xs_s = sorted(xs)
        for a, b in zip(xs_s, xs_s[1:]):
            gap_cells = b - a - 1
            if gap_cells <= 0:
                continue
            gap_tiles = int(round(gap_cells * cell_size * sqrt2))
            if gap_tiles > best_d_gap_tiles:
                best_d_gap_tiles = gap_tiles
                best_d_cut = (0, _pick_diag_cut_x(a, b))

    h_tiles = best_h_gap * cell_size
    v_tiles = best_v_gap * cell_size
    if h_tiles >= v_tiles and h_tiles >= best_d_gap_tiles:
        max_gap = h_tiles
        cut = (0, best_h_mid)
    elif v_tiles >= best_d_gap_tiles:
        max_gap = v_tiles
        cut = (1, best_v_mid)
    else:
        max_gap = best_d_gap_tiles
        cut = best_d_cut
    return islands, max_gap, cut, liq_frac


def _find_free_slot(
    tx: int,
    ty: int,
    w: int,
    h: int,
    occ: set[Tile],
    bounds: tuple[int, int, int, int],
    *,
    radius: int = 12,
    must_link_to: list[tuple[float, float]] | None = None,
    avoid_link_to: list[tuple[float, float]] | None = None,
) -> tuple[int, int] | None:
    """在 (tx, ty) 附近螺旋搜索一个不碰撞的 w×h 空位，并满足互联/隔离约束。"""
    bx0, by0, bx1, by1 = bounds
    cands: list[tuple[float, int, int]] = []
    for dy in range(-radius, radius + 1):
        py = ty + dy
        if py < by0 or py + h > by1:
            continue
        for dx in range(-radius, radius + 1):
            px = tx + dx
            if px < bx0 or px + w > bx1:
                continue
            cands.append((dx * dx + dy * dy, px, py))
    cands.sort()
    for _, px, py in cands:
        if any((px + i, py + j) in occ for i in range(w) for j in range(h)):
            continue
        ctr = (px + w / 2.0, py + h / 2.0)
        if must_link_to and not any(linked(ctr, other) for other in must_link_to):
            continue
        if avoid_link_to and any(linked(ctr, other) for other in avoid_link_to):
            continue
        return (px, py)
    return None


def _power_zone_layout(
    lay: Layout,
    data: GameData,
    occ_base: set[Tile],
    existing_poles: list[Entity],
    pole: str,
    *,
    bounds: tuple[int, int, int, int] | None = None,
    isolated_zone: bool = False,
) -> None:
    """为稀疏分布的蜂窝指令平台网补齐电杆并桥接为单张连通电网（避开 occ_base 与已有实体）。"""
    pspec = data.poles[pole]
    pw, ph = pspec.size
    sd = pspec.supply_distance
    wire = pspec.wire_distance

    def current_occ() -> set[Tile]:
        return occ_base | set(lay.occupancy().keys())

    def can_put(px: int, py: int, occ: set[Tile]) -> bool:
        return all((px + dx, py + dy) not in occ for dx in range(pw) for dy in range(ph))

    def in_bounds(px: int, py: int) -> bool:
        if bounds is None:
            return True
        return bounds[0] <= px and px + pw <= bounds[2] and bounds[1] <= py and py + ph <= bounds[3]

    def covers_ent(px: int, py: int, e: Entity) -> bool:
        cx, cy = px + pw / 2.0, py + ph / 2.0
        return max(e.x, cx - sd) < min(e.x + e.w, cx + sd) and max(e.y, cy - sd) < min(e.y + e.h, cy + sd)

    # 独立孤岛子区仅接入落在本岛范围内的既有电杆，严禁跨海强连邻岛电杆
    if isolated_zone and bounds is not None:
        ext_pool = [
            p for p in existing_poles
            if bounds[0] - 2 <= p.center()[0] <= bounds[2] + 2 and bounds[1] - 2 <= p.center()[1] <= bounds[3] + 2
        ]
    else:
        ext_pool = list(existing_poles)

    # 1) 给每座未通电的指令平台贴边放一根电杆（优先落在 bounds 内且避开 occ_base / 水域）
    occ = current_occ()
    for e in list(lay.entities):
        if not data.is_electric(e.name):
            continue
        poles_now = [p for p in lay.entities if p.name in data.poles] + ext_pool
        if any(_supplies(p, (e.x, e.y, e.x + e.w, e.y + e.h), data) for p in poles_now):
            continue
        r_s = int(math.ceil(sd)) + 1
        best: tuple[int, float, int, int] | None = None
        ec = e.center()
        for dy in range(-r_s, e.h + r_s + 1):
            for dx in range(-r_s, e.w + r_s + 1):
                px, py = e.x + dx, e.y + dy
                if not can_put(px, py, occ) or not covers_ent(px, py, e):
                    continue
                pc = (px + pw / 2.0, py + ph / 2.0)
                d_e = math.dist(pc, ec)
                oob = 0 if in_bounds(px, py) else 1
                if best is None or (oob, d_e, px, py) < best:
                    best = (oob, d_e, px, py)
        if best is not None:
            _, _, px, py = best
            p_ent = lay.place(data, pole, px, py, N, role="robonet")
            occ |= set(p_ent.tiles())

    # 2) 用步进桥接将所有电杆分量连通为单张电网（支持 48 格以上长跨距；若附近有既有电网则一并接入）
    bx0, by0, bx1, by1 = lay.bbox()
    local_ext = [
        p for p in ext_pool
        if bx0 - 32 <= p.center()[0] <= bx1 + 32 and by0 - 32 <= p.center()[1] <= by1 + 32
    ]
    for _ in range(300):
        rep = check_power(lay, data, extra_poles=local_ext)
        if rep.components <= 1:
            break
        poles_l = [e for e in lay.entities if e.name in data.poles] + local_ext
        parent = list(range(len(poles_l)))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for i in range(len(poles_l)):
            ci = poles_l[i].center()
            for j in range(i + 1, len(poles_l)):
                cj = poles_l[j].center()
                r = min(data.poles[poles_l[i].name].wire_distance, data.poles[poles_l[j].name].wire_distance)
                if (ci[0] - cj[0]) ** 2 + (ci[1] - cj[1]) ** 2 <= r * r + 1e-9:
                    parent[find(i)] = find(j)
        groups: dict[int, list[int]] = defaultdict(list)
        for i in range(len(poles_l)):
            groups[find(i)].append(i)
        if len(groups) <= 1:
            break
        glist = list(groups.values())
        a_idx, b_idx = min(
            ((i, j) for gi in range(len(glist)) for gj in range(gi + 1, len(glist)) for i in glist[gi] for j in glist[gj]),
            key=lambda ij: math.dist(poles_l[ij[0]].center(), poles_l[ij[1]].center()),
        )
        ca, cb = poles_l[a_idx].center(), poles_l[b_idx].center()
        dist = math.dist(ca, cb)
        max_r = min(wire, data.poles[poles_l[a_idx].name].wire_distance)
        step_r = max(1.0, max_r - 0.5)
        frac = min(1.0, step_r / max(dist, 1e-6))
        tx = int(round(ca[0] + (cb[0] - ca[0]) * frac - pw / 2.0))
        ty = int(round(ca[1] + (cb[1] - ca[1]) * frac - ph / 2.0))

        best_step: tuple[float, int, int] | None = None
        search_r = max(4, int(math.ceil(max_r)))
        for dy in range(-search_r, search_r + 1):
            for dx in range(-search_r, search_r + 1):
                px, py = tx + dx, ty + dy
                if not can_put(px, py, occ):
                    continue
                pc = (px + pw / 2.0, py + ph / 2.0)
                if math.dist(pc, ca) <= max_r - 1e-6 and math.dist(pc, cb) < dist - 0.5:
                    sc = (math.dist(pc, cb), px, py)
                    if best_step is None or sc < best_step:
                        best_step = sc
        if best_step is None:
            break
        _, px, py = best_step
        p_ent = lay.place(data, pole, px, py, N, role="robonet")
        occ |= set(p_ent.tiles())


def _honeycomb_targets(
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    spacing: int,
) -> list[tuple[int, int]]:
    """生成覆盖 [x0, x1) × [y0, y1) 的蜂窝交错指令平台坐标列表（按距中心由近到远排序）。"""
    step_x = max(8, min(int(spacing), ROBOPORT_LINK))
    step_y = min(step_x, 44)
    rw, rh = 4, 4
    w, h = x1 - x0, y1 - y0
    if w < rw or h < rh:
        return []

    def axis_points(lo: int, hi: int, step: int, span_ent: int) -> list[int]:
        if hi - lo <= 2 * ROBOPORT_RANGE:
            return [max(lo, min(hi - span_ent, (lo + hi - span_ent) // 2))]
        first = max(lo, min(hi - span_ent, lo + ROBOPORT_RANGE - span_ent // 2))
        last = max(lo, min(hi - span_ent, hi - ROBOPORT_RANGE - span_ent // 2))
        if last - first < span_ent + 2:
            mid = (lo + hi - span_ent) // 2
            a = max(lo, min(first, mid - (span_ent + 2) // 2))
            b = min(hi - span_ent, max(last, a + span_ent + 2))
            return [a] if a == b else [a, b]
        k = max(1, math.ceil((last - first) / float(step)))
        return [int(round(first + i * (last - first) / k)) for i in range(k + 1)]

    ys = axis_points(y0, y1, step_y, rh)
    even_xs = axis_points(x0, x1, step_x, rw)
    targets: list[tuple[int, int]] = []
    min_sep = rw + 2
    for r_idx, y in enumerate(ys):
        if r_idx % 2 == 0 or len(even_xs) <= 1 or (even_xs[-1] - even_xs[0]) < 2 * min_sep:
            row_xs = list(even_xs)
        else:
            # 奇数行交错半步，形成真正蜂窝（6 邻接、Chebyshev 距离 ≤ 44 ≤ 48），同时去重过近目标避免堆叠
            actual_step = max(min_sep, (even_xs[-1] - even_xs[0]) // max(1, len(even_xs) - 1))
            shift = actual_step // 2
            raw = [even_xs[0]] + [min(x1 - rw, x + shift) for x in even_xs]
            if raw[-1] < even_xs[-1]:
                raw.append(even_xs[-1])
            row_xs = []
            for rx in sorted(set(raw)):
                if not row_xs or rx - row_xs[-1] >= min_sep:
                    row_xs.append(rx)
        for x in row_xs:
            targets.append((x, y))

    cx_mid, cy_mid = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    targets.sort(key=lambda t: ((t[0] + 2 - cx_mid) ** 2 + (t[1] + 2 - cy_mid) ** 2, t[1], t[0]))
    return targets


def _build_single_convex_zone(
    zone_id: int,
    bounds: tuple[int, int, int, int],
    occ_base: set[Tile],
    existing_poles: list[Entity],
    data: GameData,
    *,
    pole: str,
    spacing: int,
    charging_cluster: int,
    storage_chests: int,
    aquilo_heat: bool,
    avoid_rp_centers: list[tuple[float, float]] | None = None,
) -> tuple[Layout, list[tuple[float, float]], list[str]]:
    x0, y0, x1, y1 = bounds
    lay = Layout(name=f"robonet_zone:{zone_id}")
    warnings: list[str] = []
    occ = set(occ_base)
    rw, rh = data.size_of(ROBOPORT)

    targets = _honeycomb_targets(x0, y0, x1, y1, spacing)
    placed_rps: list[Entity] = []
    placed_centers: list[tuple[float, float]] = []
    avoid = list(avoid_rp_centers or [])

    # 按中心向外依次落位，保证新放的每座指令平台都与已放主网互联（且不与隔离岛的指令平台误连）
    remaining = list(targets)
    progress = True
    while remaining and progress:
        progress = False
        nxt_rem: list[tuple[int, int]] = []
        for tx, ty in remaining:
            slot = _find_free_slot(
                tx,
                ty,
                rw,
                rh,
                occ,
                bounds,
                radius=12,
                must_link_to=placed_centers if placed_centers else None,
                avoid_link_to=avoid if avoid else None,
            )
            if slot is None:
                nxt_rem.append((tx, ty))
                continue
            rx, ry = slot
            is_center = len(placed_rps) == 0
            rp = lay.place(
                data,
                ROBOPORT,
                rx,
                ry,
                N,
                circuit=(
                    {
                        "read_robot_stats": True,
                        "available_logistic_output_signal": "signal-X",
                        "total_logistic_output_signal": "signal-Y",
                        "available_construction_output_signal": "signal-Z",
                        "total_construction_output_signal": "signal-T",
                    }
                    if is_center
                    else None
                ),
                role="robonet-center" if is_center else "robonet",
            )
            placed_rps.append(rp)
            placed_centers.append(rp.center())
            occ |= set(rp.tiles())
            progress = True
        remaining = nxt_rem

    if not placed_rps and targets:
        # 若严格防误连放不下（极窄海峡），至少在岛内最远点落一座并明确告警
        tx, ty = targets[0]
        slot = _find_free_slot(tx, ty, rw, rh, occ, bounds, radius=14)
        if slot is not None:
            rx, ry = slot
            rp = lay.place(
                data,
                ROBOPORT,
                rx,
                ry,
                N,
                circuit={
                    "read_robot_stats": True,
                    "available_logistic_output_signal": "signal-X",
                    "total_logistic_output_signal": "signal-Y",
                    "available_construction_output_signal": "signal-Z",
                    "total_construction_output_signal": "signal-T",
                },
                role="robonet-center",
            )
            placed_rps.append(rp)
            placed_centers.append(rp.center())
            occ |= set(rp.tiles())
            if avoid and any(linked(rp.center(), a) for a in avoid):
                warnings.append(
                    f"子区 {zone_id} 与相邻岛屿距离不足 {ROBOPORT_LINK} 格，请向岸线内缩放置指令平台防止合并成跨海单网"
                )

    # 中心充电集群：在主指令平台周围补放 charging_cluster 座充电指令平台（留 1 格间隙给电杆/热管）
    if placed_rps and charging_cluster > 0:
        c0 = placed_rps[0]
        cluster_offsets = [(5, 0), (-5, 0), (0, 5), (0, -5), (5, 5), (-5, 5), (5, -5), (-5, -5)]
        added_c = 0
        for dx, dy in cluster_offsets:
            if added_c >= charging_cluster:
                break
            cx, cy = c0.x + dx, c0.y + dy
            if cx < x0 or cx + rw > x1 or cy < y0 or cy + rh > y1:
                continue
            if any((cx + i, cy + j) in occ for i in range(rw) for j in range(rh)):
                continue
            ctr = (cx + rw / 2.0, cy + rh / 2.0)
            if avoid and any(linked(ctr, a) for a in avoid):
                continue
            rp_c = lay.place(data, ROBOPORT, cx, cy, N, role="robonet-charger")
            placed_rps.append(rp_c)
            placed_centers.append(ctr)
            occ |= set(rp_c.tiles())
            added_c += 1

    # 黄箱缓冲：紧邻中心指令平台南侧或东侧空位排列
    if placed_rps and storage_chests > 0:
        c0 = placed_rps[0]
        st_cands: list[Tile] = []
        for dy in (4, -2, 5, -3):
            for dx in range(-2, rw + 4):
                st_cands.append((c0.x + dx, c0.y + dy))
        for dx in (4, -2, 5, -3):
            for dy in range(0, rh + 2):
                st_cands.append((c0.x + dx, c0.y + dy))
        added_st = 0
        for sx, sy in st_cands:
            if added_st >= storage_chests:
                break
            if not (x0 <= sx < x1 and y0 <= sy < y1) or (sx, sy) in occ:
                continue
            lay.place(data, STORAGE, sx, sy, N, role="robonet-storage")
            occ.add((sx, sy))
            added_st += 1

    # 供电并连通成单张电网
    if placed_rps:
        _power_zone_layout(
            lay,
            data,
            occ_base,
            existing_poles,
            pole,
            bounds=bounds,
            isolated_zone=avoid_rp_centers is not None,
        )
        if aquilo_heat:
            lay = add_heat_pipes(lay, data)

    lay.info.update({
        "kind": "robonet_grid",
        "zone_id": zone_id,
        "bbox": list(bounds),
        "roboports": len(placed_rps),
        "storage_chests": sum(1 for e in lay.entities if e.name == STORAGE),
        "poles": sum(1 for e in lay.entities if e.name in data.poles),
    })
    return lay, placed_centers, warnings


def _elevated_rail_advice(surface: str, islands: int, liq_frac: float, max_gap: int) -> str:
    planet = canonical_planet(surface)
    liquid_label = {
        "vulcanus": "熔岩湖",
        "fulgora": "油海",
        "gleba": "湿地水域",
        "aquilo": "氨海",
    }.get(planet, "水域")
    if islands > 1:
        return (
            f"检测到 {islands} 个被{liquid_label}隔开的分离陆地岛屿（液体占比 {liq_frac:.0%}，最大跨距 {max_gap} 格）："
            "已拒绝铺设跨海凹形单网（机器人直线飞行会在海面耗尽电量死锁）。"
            "请为各岛分别部署独立凸形蜂窝子网（见 sub_zones），跨海物料运输请使用高架铁路"
            "（elevated-rail：rail-ramp + rail-support + elevated-straight-rail）。"
        )
    return (
        f"检测到内凹{liquid_label}海湾或高液体占比（液体占比 {liq_frac:.0%}，最大内部跨距 {max_gap} 格）："
        "已拒绝构建跨海凹形单网，已自动拆分为独立凸形子区（sub_zones）；"
        "跨区连接请使用高架铁路（elevated-rail）或先填海后再合并网络。"
    )


def build_robonet_grid(
    box: Box | tuple[int, int, int, int],
    blocked: set[Tile],
    poles: list[Entity],
    data: GameData,
    *,
    surface: str = "nauvis",
    liquid_tiles: set[Tile] | Iterable[Tile] | dict[Tile, str] | None = None,
    pole: str = "medium-electric-pole",
    spacing: int = ROBOPORT_LINK,
    charging_cluster: int = 2,
    storage_chests: int = 6,
    max_liquid_fraction: float = 0.15,
    min_gap_width: int = 16,
    aquilo_heat: bool | None = None,
) -> RobonetGridResult:
    """为指定矩形工业区 / 孤岛铺设凸形蜂窝指令平台网（间距 ≤ 48 格），严格拒绝跨海凹形单网。

    - 凸形安全区（单块陆地、液体占比 ≤ `max_liquid_fraction`、内部海湾宽 < `min_gap_width`）：
      返回 `ok=True, convex=True` 及完整蜂窝网 `layout`（含中心充电集群、黄箱缓冲、单电网）。
    - 分离岛屿或凹形海湾区域：
      返回 `ok=False, convex=False`，绝不跨海相连；在 `sub_zones` 返回相互隔离的独立凸形子网，
      并在 `recommendation` 给出高架铁路跨海建议。
    """
    x0, y0 = int(math.floor(box[0])), int(math.floor(box[1]))
    x1, y1 = int(math.ceil(box[2])), int(math.ceil(box[3]))
    if x1 <= x0 or y1 <= y0:
        raise ValueError(f"无效区域框 {box}")
    if pole not in data.poles:
        raise ValueError(f"未知电线杆 {pole}")

    use_heat = planet_profile(surface).requires_heat if aquilo_heat is None else bool(aquilo_heat)
    liq_all = _extract_liquid_set(liquid_tiles)
    liq_in_box = {t for t in liq_all if x0 <= t[0] < x1 and y0 <= t[1] < y1}
    # 全部已知水域/液体格一律加入禁放集，防止贴边电杆落入区外海面
    occ_base = set(blocked) | liq_all
    area = max(1, (x1 - x0) * (y1 - y0))

    cell_size = 4
    islands, max_gap, (cut_axis, cut_coord), liq_frac = _analyze_convexity(
        x0, y0, x1, y1, liq_in_box, cell_size=cell_size
    )

    # 没有任何可建陆地
    if not islands:
        return RobonetGridResult(
            ok=False,
            convex=False,
            surface=surface,
            liquid_fraction=round(liq_frac, 4),
            max_internal_gap=max_gap,
            disconnected_islands=0,
            recommendation="目标区域全部为水域/油海/熔岩/氨海或虚空，无法放置指令平台；请先选陆地主岛或铺设填海/地基。",
            warnings=["目标区域内无可用陆地"],
        )

    is_convex = (len(islands) == 1) and (liq_frac <= max_liquid_fraction) and (max_gap < min_gap_width)

    if is_convex:
        lay, _, warns = _build_single_convex_zone(
            0,
            (x0, y0, x1, y1),
            occ_base,
            list(poles),
            data,
            pole=pole,
            spacing=spacing,
            charging_cluster=charging_cluster,
            storage_chests=storage_chests,
            aquilo_heat=use_heat,
        )
        n_rp = sum(1 for e in lay.entities if e.name == ROBOPORT)
        bom = lay.count()
        sub = RobonetSubZone(
            zone_id=0,
            bbox=(x0, y0, x1, y1),
            land_tiles=max(0, area - len(liq_in_box)),
            liquid_fraction=round(liq_frac, 4),
            roboports=n_rp,
            layout=lay,
        )
        return RobonetGridResult(
            ok=n_rp > 0,
            convex=True,
            surface=surface,
            liquid_fraction=round(liq_frac, 4),
            max_internal_gap=max_gap,
            disconnected_islands=1,
            layout=lay,
            sub_zones=[sub],
            warnings=warns + ([] if n_rp > 0 else ["区域内全被障碍物占满，无法放置指令平台"]),
            bom=bom,
        )

    # 非凸或分离岛屿：严禁连成单网，拆分为独立凸包子区 + 高架铁路建议
    sub_boxes: list[tuple[int, int, int, int, int]] = []
    if len(islands) > 1:
        for isl in islands:
            ix0 = x0 + min(c[0] for c in isl) * cell_size
            iy0 = y0 + min(c[1] for c in isl) * cell_size
            ix1 = min(x1, x0 + (max(c[0] for c in isl) + 1) * cell_size)
            iy1 = min(y1, y0 + (max(c[1] for c in isl) + 1) * cell_size)
            if ix1 - ix0 >= 4 and iy1 - iy0 >= 4:
                sub_boxes.append((ix0, iy0, ix1, iy1, len(isl) * cell_size * cell_size))
    else:
        # 单岛但含宽海湾 / 高液体占比：沿最宽内凹海湾切为两块独立子区
        if cut_axis == 0 and x0 + 4 <= cut_coord <= x1 - 4:
            halves = [(x0, y0, cut_coord, y1), (cut_coord, y0, x1, y1)]
        elif y0 + 4 <= cut_coord <= y1 - 4:
            halves = [(x0, y0, x1, cut_coord), (x0, cut_coord, x1, y1)]
        else:
            mid_x = (x0 + x1) // 2
            halves = [(x0, y0, mid_x, y1), (mid_x, y0, x1, y1)]
        for hx0, hy0, hx1, hy1 in halves:
            # 将子区收缩到真实陆地范围，避免把 L 形缺口海湾整块留在子区边界里
            land_cells_h = [
                c for c in islands[0]
                if hx0 <= x0 + c[0] * cell_size < hx1 and hy0 <= y0 + c[1] * cell_size < hy1
            ]
            if land_cells_h:
                tx0 = max(hx0, x0 + min(c[0] for c in land_cells_h) * cell_size)
                ty0 = max(hy0, y0 + min(c[1] for c in land_cells_h) * cell_size)
                tx1 = min(hx1, x0 + (max(c[0] for c in land_cells_h) + 1) * cell_size)
                ty1 = min(hy1, y0 + (max(c[1] for c in land_cells_h) + 1) * cell_size)
            else:
                tx0, ty0, tx1, ty1 = hx0, hy0, hx1, hy1
            h_liq = sum(1 for t in liq_in_box if tx0 <= t[0] < tx1 and ty0 <= t[1] < ty1)
            h_area = max(1, (tx1 - tx0) * (ty1 - ty0))
            if tx1 - tx0 >= 4 and ty1 - ty0 >= 4 and h_area - h_liq >= 16:
                sub_boxes.append((tx0, ty0, tx1, ty1, h_area - h_liq))

    sub_zones: list[RobonetSubZone] = []
    all_warns: list[str] = []
    all_bom: dict[str, int] = {}
    prev_centers: list[tuple[float, float]] = []

    for zid, (sx0, sy0, sx1, sy1, est_land) in enumerate(sub_boxes):
        s_area = max(1, (sx1 - sx0) * (sy1 - sy0))
        s_liq = sum(1 for t in liq_in_box if sx0 <= t[0] < sx1 and sy0 <= t[1] < sy1)
        sub_lay, sub_ctrs, sub_warns = _build_single_convex_zone(
            zid,
            (sx0, sy0, sx1, sy1),
            occ_base,
            list(poles),
            data,
            pole=pole,
            spacing=spacing,
            charging_cluster=min(charging_cluster, 1),
            storage_chests=min(storage_chests, 4),
            aquilo_heat=use_heat,
            avoid_rp_centers=prev_centers,
        )
        prev_centers.extend(sub_ctrs)
        all_warns.extend(sub_warns)
        for k, v in sub_lay.count().items():
            all_bom[k] = all_bom.get(k, 0) + v
        sub_zones.append(
            RobonetSubZone(
                zone_id=zid,
                bbox=(sx0, sy0, sx1, sy1),
                land_tiles=max(0, min(est_land, s_area - s_liq)),
                liquid_fraction=round(s_liq / s_area, 4),
                roboports=sum(1 for e in sub_lay.entities if e.name == ROBOPORT),
                layout=sub_lay,
            )
        )

    advice = _elevated_rail_advice(surface, len(islands), liq_frac, max_gap)
    all_warns.insert(0, advice)
    return RobonetGridResult(
        ok=False,
        convex=False,
        surface=surface,
        liquid_fraction=round(liq_frac, 4),
        max_internal_gap=max_gap,
        disconnected_islands=len(islands),
        layout=Layout(name="robonet_refused_concave"),
        sub_zones=sub_zones,
        recommendation=advice,
        warnings=all_warns,
        bom=dict(sorted(all_bom.items())),
    )


# ---------------------------------------------------------------------------
# 机器人集群自扩编馈送器（2 蓝箱 + 电路门控机械臂读指令平台统计信号）
# ---------------------------------------------------------------------------


def build_swarm_feeder(
    roboport_pos: tuple[int, int] | tuple[float, float],
    data: GameData,
    *,
    logistic_target: int = 200,
    construction_target: int = 100,
    min_idle_logistic: int | None = None,
    min_idle_construction: int | None = None,
    inserter: str = "fast-inserter",
    pole: str = "medium-electric-pole",
    include_roboport: bool = True,
    aquilo_heat: bool = False,
) -> Layout:
    """构建机器人集群自动扩编馈送模块：2 座蓝箱（物流/建设机器人）+ 2 条电路门控机械臂接入指令平台。

    信号映射（Factorio 2.1 `LuaRoboportControlBehavior` 原生统计）：
    - 总量上限模式（默认）：物流臂监控 `signal-Y < logistic_target`，建设臂监控 `signal-T < construction_target`；
    - 空闲率自扩编模式（传 `min_idle_logistic` / `min_idle_construction`）：
      物流臂监控空闲物流机 `signal-X < min_idle_logistic`，建设臂监控空闲建设机 `signal-Z < min_idle_construction`。
    """
    rx, ry = int(roboport_pos[0]), int(roboport_pos[1])
    if logistic_target < 0 or construction_target < 0:
        raise ValueError("logistic_target 与 construction_target 不能为负数")
    if (min_idle_logistic is not None and min_idle_logistic < 0) or (
        min_idle_construction is not None and min_idle_construction < 0
    ):
        raise ValueError("min_idle_logistic 与 min_idle_construction 不能为负数")
    use_log = (min_idle_logistic > 0) if min_idle_logistic is not None else (logistic_target > 0)
    use_con = (min_idle_construction > 0) if min_idle_construction is not None else (construction_target > 0)
    if not use_log and not use_con:
        raise ValueError("logistic_target 与 construction_target 不能同时为 0")
    if pole not in data.poles:
        raise ValueError(f"未知电线杆 {pole}")
    ins_proto = data.inserter_of(inserter)
    if ins_proto is None:
        raise ValueError(f"未知机械臂 {inserter}")
    if ins_proto.reach != 1:
        raise ValueError(f"build_swarm_feeder 需要臂长为 1 的机械臂，{inserter} 臂长为 {ins_proto.reach}")

    lay = Layout(name="swarm_feeder")
    # 即使 include_roboport=False，也先放入临时占位指令平台以防变电站/热管侵占既有指令平台 4×4 范围，最后移除
    rp_role = "swarm-roboport" if include_roboport else "_temp_existing_roboport"
    lay.place(
        data,
        ROBOPORT,
        rx,
        ry,
        N,
        circuit={
            "read_robot_stats": True,
            "available_logistic_output_signal": "signal-X",
            "total_logistic_output_signal": "signal-Y",
            "available_construction_output_signal": "signal-Z",
            "total_construction_output_signal": "signal-T",
        },
        role=rp_role,
    )

    sig_log = "signal-X" if min_idle_logistic is not None else "signal-Y"
    val_log = int(min_idle_logistic) if min_idle_logistic is not None else int(logistic_target)
    stat_log = "available_logistic" if min_idle_logistic is not None else "total_logistic"

    sig_con = "signal-Z" if min_idle_construction is not None else "signal-T"
    val_con = int(min_idle_construction) if min_idle_construction is not None else int(construction_target)
    stat_con = "available_construction" if min_idle_construction is not None else "total_construction"

    if use_log:
        lay.place(
            data,
            inserter,
            rx,
            ry + 4,
            S,
            circuit_limit=(rx + 1, ry + 2, sig_log, val_log),
            circuit={
                "src": [rx + 1, ry + 2],
                "signal": sig_log,
                "comparator": "<",
                "constant": val_log,
                "stat": stat_log,
                "wire": "red",
                "stack_size": 1,
            },
            role="swarm-log-in",
        )
        lay.place(
            data,
            REQUESTER,
            rx,
            ry + 5,
            N,
            req={LOGISTIC_ROBOT: min(50, max(10, val_log))},
            role="swarm-log-req",
        )

    if use_con:
        lay.place(
            data,
            inserter,
            rx + 2,
            ry + 4,
            S,
            circuit_limit=(rx + 2, ry + 2, sig_con, val_con),
            circuit={
                "src": [rx + 2, ry + 2],
                "signal": sig_con,
                "comparator": "<",
                "constant": val_con,
                "stat": stat_con,
                "wire": "red",
                "stack_size": 1,
            },
            role="swarm-con-in",
        )
        lay.place(
            data,
            REQUESTER,
            rx + 2,
            ry + 5,
            N,
            req={CONSTRUCTION_ROBOT: min(50, max(10, val_con))},
            role="swarm-con-req",
        )

    pw, ph = data.size_of(pole)
    if pw == 1 and ph == 1:
        lay.place(data, pole, rx + 1, ry + 4, N, role="power")
    elif pw == 2 and ph == 2:
        # 2×2 变电站紧贴馈送器东侧放置，避免 ensure_connected_power 跑到西侧或北侧侵占邻近产线
        lay.place(data, pole, rx + 4, ry + 4, N, role="power")
    ensure_connected_power(lay, data, pole)

    if aquilo_heat:
        lay = add_heat_pipes(lay, data)

    if not include_roboport:
        lay.entities = [e for e in lay.entities if e.role != "_temp_existing_roboport"]

    w, h = lay.size()
    lay.info.update({
        "kind": "swarm_feeder",
        "roboport_pos": [rx, ry],
        "logistic_target": logistic_target,
        "construction_target": construction_target,
        "min_idle_logistic": min_idle_logistic,
        "min_idle_construction": min_idle_construction,
        "logistic_signal": sig_log if use_log else None,
        "construction_signal": sig_con if use_con else None,
        "include_roboport": include_roboport,
        "aquilo_heat": aquilo_heat,
        "width": w,
        "height": h,
    })
    return lay
