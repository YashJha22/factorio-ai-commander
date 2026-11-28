"""阿奎罗防冻供热网：加热塔四边正中热口、燃料机械臂/箱，以及多源 BFS 热管树覆盖。"""

from __future__ import annotations

import math
from collections import deque
from typing import TYPE_CHECKING, Any

from server.operations.base import ensure_operations_context
from server.operations.defense.perimeter import _keepout
from server.operations.defense.specs import (
    HEAT_PIPE,
    HEAT_PIPE_MAX_DIST,
    HEATING_TOWER,
    OK_TILES,
    SITE_GAP,
    _attach_research_and_bom,
    _make_def,
    _size_of,
    sites,
)
from server.rules.gamedata import lua_list
from server.geometry.templates.base import E, Entity, N, S, Tile, W

if TYPE_CHECKING:  # pragma: no cover
    from server.operations.base import OperationsContext as Commander
    from server.planning import Plan


def _plan_aquilo_thermal(c: Commander, pid: str, dedupe: bool = True) -> Plan:
    """阿奎罗防冻供热网：布置 heating-tower + 燃料箱/机械臂，并用 BFS 热管树触达所有冻住/未加热 AI 建筑。"""
    from server.planning import Plan, PlanStep

    c = ensure_operations_context(c)

    th_info: dict[str, Any] = {}
    try:
        th_info = c.bridge.call("thermal_status", {"surface": c.s.surface, "include_pipes": True}) or {}
    except Exception:  # noqa: BLE001
        th_info = {}

    exist_sources: list[tuple[float, float, str]] = [
        (float(hs["x"]), float(hs["y"]), str(hs.get("name") or HEATING_TOWER))
        for hs in lua_list(th_info.get("heat_sources")) if "x" in hs and "y" in hs
    ]
    exist_hot_pipes: set[Tile] = {
        (int(p[0]), int(p[1])) for p in lua_list(th_info.get("hot_pipes")) if isinstance(p, (list, tuple)) and len(p) >= 2
    }

    def _source_heat_ports(name: str, hx: float, hy: float) -> list[Tile]:
        """2.1.24 实测热源真实热口（严禁使用 round() 防 .5 银行家舍入偏移 +1）：
        - heating-tower（3×3，中心 (tx+1.5, ty+1.5)）：仅四边正中 4 个热口，四角不导热；
        - nuclear-reactor（5×5，中心 (tx+2.5, ty+2.5)）：四边各 3 个对称热口（共 12 个）。
        """
        cxi, cyi = int(math.floor(hx)), int(math.floor(hy))
        if name == "nuclear-reactor":
            return (
                [(cxi + d, cyi - 3) for d in (-2, 0, 2)]
                + [(cxi + d, cyi + 3) for d in (-2, 0, 2)]
                + [(cxi - 3, cyi + d) for d in (-2, 0, 2)]
                + [(cxi + 3, cyi + d) for d in (-2, 0, 2)]
            )
        return [
            (cxi, cyi - 2), (cxi, cyi + 2),
            (cxi - 2, cyi), (cxi + 2, cyi),
        ]

    # 目标集合：所有冻住的 AI 建筑完整整数占地框 (tx0, ty0, tx1, ty1)（修复 5×5 低温厂中心被自身遮挡无法铺热管的问题）；
    # 若尚无冻住记录，检查全场地中远离现有热源的站点
    TargetBox = tuple[int, int, int, int]
    targets: list[TargetBox] = []
    for f in lua_list(th_info.get("frozen")):
        if not isinstance(f, dict):
            continue
        bb = lua_list(f.get("box"))
        if len(bb) == 4:
            bx0, by0, bx1, by1 = int(bb[0]), int(bb[1]), int(bb[2]), int(bb[3])
            if bx1 > bx0 and by1 > by0:
                targets.append((bx0, by0, bx1, by1))
                continue
        if "x" in f and "y" in f:
            fx, fy = float(f["x"]), float(f["y"])
            fname = str(f.get("name") or "")
            try:
                fw, fh = _size_of(c, fname, N) if fname else (1, 1)
            except KeyError:
                fw, fh = (1, 1)
            tx0 = int(math.floor(fx - fw / 2.0 + 0.01))
            ty0 = int(math.floor(fy - fh / 2.0 + 0.01))
            targets.append((tx0, ty0, tx0 + fw, ty0 + fh))
    if not targets:
        for x0, y0, x1, y1, _ in sites(c, scope="all"):
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            if dedupe and any(math.hypot(cx - hx, cy - hy) <= HEAT_PIPE_MAX_DIST for hx, hy, _ in exist_sources):
                continue
            for sx in range(int(math.floor(x0)), int(math.ceil(x1)) + 1, 6):
                for sy in range(int(math.floor(y0)), int(math.ceil(y1)) + 1, 6):
                    targets.append((sx, sy, sx + 1, sy + 1))

    plan = Plan(id=pid, product="defense", rate=0.0, tiers={"heat": HEATING_TOWER, "surface": "aquilo", "mode": "thermal"})
    if not targets:
        plan.warnings.append("阿奎罗上未发现冻住或缺少热源的 AI 设施")
        return plan

    def box_center(b: TargetBox) -> tuple[float, float]:
        return ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)

    # 空间聚类
    clusters: list[list[TargetBox]] = []
    for tb in sorted(set(targets)):
        tc = box_center(tb)
        for cl in clusters:
            if any(math.hypot(tc[0] - box_center(q)[0], tc[1] - box_center(q)[1]) <= SITE_GAP for q in cl):
                cl.append(tb)
                break
        else:
            clusters.append([tb])

    keep = _keepout(c)
    tw, th = _size_of(c, HEATING_TOWER, N)

    for ci, cl in enumerate(clusters):
        x0 = min(b[0] for b in cl)
        y0 = min(b[1] for b in cl)
        x1 = max(b[2] for b in cl)
        y1 = max(b[3] for b in cl)
        pad = 18
        gx0, gy0, gx1, gy1 = x0 - pad, y0 - pad, x1 + pad + 1, y1 + pad + 1
        ctx = ensure_operations_context(c)
        h_margin = ctx.s_margin()
        grid = ctx.scan_grid(gx0, gy0, gx1, gy1)
        occupied: set[Tile] = set()
        new_ents: list[Entity] = []
        warns: list[str] = []

        def bad(t: Tile) -> bool:
            return any(a <= t[0] < cc and b <= t[1] < d for a, b, cc, d in keep)

        def tile_free(t: Tile) -> bool:
            return (gx0 <= t[0] < gx1 and gy0 <= t[1] < gy1
                    and grid.at(t) in OK_TILES and t not in occupied and not bad(t)
                    and all(
                        grid.at((t[0] + ex, t[1] + ey)) != "H"
                        for ex in range(-h_margin, h_margin + 1)
                        for ey in range(-h_margin, h_margin + 1)
                    ))

        def place_tower_near(cx: int, cy: int) -> tuple[list[Tile], bool]:
            """在 (cx, cy) 附近放一座 3×3 加热塔 + 紧贴的燃料箱与机械臂，返回四边正中真实热口列表。"""
            offs = sorted(((dx, dy) for dx in range(-16, 17) for dy in range(-16, 17)),
                          key=lambda o: (abs(o[0]) + abs(o[1]), o))
            for dx, dy in offs:
                tx, ty = cx + dx, cy + dy
                if not all(tile_free((tx + ix, ty + iy)) for ix in range(tw) for iy in range(th)):
                    continue
                # 3×3 heating-tower 只有 4 个边正中格导热（四角不导热）
                mid_ports = [
                    (tx + 1, ty - 1), (tx + 1, ty + th),
                    (tx - 1, ty + 1), (tx + tw, ty + 1),
                ]
                free_ports = [p for p in mid_ports if tile_free(p)]
                if not free_ports:
                    continue
                te = _make_def(c, HEATING_TOWER, tx, ty, N, role="defense-heat")
                new_ents.append(te)
                occupied.update(te.tiles())
                ins_name = "burner-inserter" if "burner-inserter" in c.data.inserters else "inserter"
                # 燃料机械臂优先占非热口的边角位（保留全部 4 个正中热口），其次仅在仍有其它空闲正中热口时占正中位
                fuel_slots = [
                    (tx - 1, ty, W, tx - 2, ty),
                    (tx + tw, ty, E, tx + tw + 1, ty),
                    (tx, ty - 1, N, tx, ty - 2),
                    (tx, ty + th, S, tx, ty + th + 1),
                    (tx - 1, ty + 1, W, tx - 2, ty + 1),
                    (tx + tw, ty + 1, E, tx + tw + 1, ty + 1),
                    (tx + 1, ty - 1, N, tx + 1, ty - 2),
                    (tx + 1, ty + th, S, tx + 1, ty + th + 1),
                ]
                for ix, iy, idir, bx, by in fuel_slots:
                    if not (tile_free((ix, iy)) and tile_free((bx, by))):
                        continue
                    rem_ports = [p for p in mid_ports if p != (ix, iy) and p != (bx, by) and tile_free(p)]
                    if not rem_ports:
                        continue
                    ie = _make_def(c, ins_name, ix, iy, idir, role="defense-heat-fuel")
                    ce = _make_def(c, "steel-chest", bx, by, N, bar=2, role="defense-heat-fuel")
                    new_ents.extend([ie, ce])
                    occupied.update(ie.tiles())
                    occupied.update(ce.tiles())
                    break
                return [p for p in mid_ports if tile_free(p)], True
            return [], False

        heat_dist: dict[Tile, int] = {}
        virtual_ports: set[Tile] = set()  # 尚未落管的真实热源接口（首次路由经过时必须在此处落一根热管）
        for hp in exist_hot_pipes:
            if gx0 <= hp[0] < gx1 and gy0 <= hp[1] < gy1:
                heat_dist[hp] = 0
        for hx, hy, hname in exist_sources:
            cxi, cyi = int(math.floor(hx)), int(math.floor(hy))
            if gx0 - 4 <= cxi < gx1 + 4 and gy0 - 4 <= cyi < gy1 + 4:
                for p in _source_heat_ports(hname, hx, hy):
                    if p in heat_dist:
                        continue
                    if tile_free(p):
                        heat_dist[p] = 0
                        virtual_ports.add(p)

        if not heat_dist:
            rcx, rcy = (x0 + x1) // 2, (y0 + y1) // 2
            seeds, ok_t = place_tower_near(rcx, rcy)
            if not ok_t:
                warns.append(f"阿奎罗场地 ({x0},{y0})–({x1},{y1}) 附近找不到 3×3 空地放置加热塔")
                continue
            for s in seeds:
                heat_dist[s] = 0
                virtual_ports.add(s)

        def outer_ring(tb: TargetBox) -> set[Tile]:
            """建筑占地框外围 1 格（切比雪夫距离 1）的全部格子：任意一格放热管即可解冻整座建筑。"""
            bx0, by0, bx1, by1 = tb
            ring: set[Tile] = set()
            for rx in range(bx0 - 1, bx1 + 1):
                ring.add((rx, by0 - 1))
                ring.add((rx, by1))
            for ry in range(by0, by1):
                ring.add((bx0 - 1, ry))
                ring.add((bx1, ry))
            return ring

        def is_heated(tb: TargetBox) -> bool:
            return any(p in heat_dist and p not in virtual_ports for p in outer_ring(tb))

        def route_heat_to(tb: TargetBox) -> list[Tile] | None:
            """多源 BFS 从现有热管树与真实热源正中热口出发，找最短可铺路径到达与建筑外围紧邻（1 格内）的空闲格子。"""
            goals = {p for p in outer_ring(tb) if tile_free(p)}
            if not goals:
                return None
            q: deque[tuple[Tile, int]] = deque()
            parent: dict[Tile, Tile | None] = {}
            best_d: dict[Tile, int] = {}
            for node, d0 in heat_dist.items():
                if d0 < HEAT_PIPE_MAX_DIST:
                    q.append((node, d0))
                    parent[node] = None
                    best_d[node] = d0
            hit: Tile | None = None
            while q:
                cur, dist = q.popleft()
                if cur in goals:
                    hit = cur
                    break
                if dist >= HEAT_PIPE_MAX_DIST:
                    continue
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nb = (cur[0] + dx, cur[1] + dy)
                    nd = dist + 1
                    if nb in best_d and best_d[nb] <= nd:
                        continue
                    if nb not in heat_dist and not tile_free(nb):
                        continue
                    best_d[nb] = nd
                    parent[nb] = cur
                    q.append((nb, nd))
            if hit is None:
                return None
            path: list[Tile] = []
            cur_p: Tile | None = hit
            while cur_p is not None:
                if cur_p not in heat_dist or cur_p in virtual_ports:
                    path.append(cur_p)
                if cur_p in heat_dist:
                    break
                cur_p = parent[cur_p]
            path.reverse()
            return path

        miss = 0
        for tb in cl:
            if is_heated(tb):
                continue
            path = route_heat_to(tb)
            if path is None:
                tcx, tcy = int(round((tb[0] + tb[2]) / 2.0)), int(round((tb[1] + tb[3]) / 2.0))
                seeds, ok_t = place_tower_near(tcx, tcy)
                if ok_t and seeds:
                    for s in seeds:
                        heat_dist[s] = 0
                        virtual_ports.add(s)
                    path = route_heat_to(tb)
            if path is None:
                miss += 1
                continue
            base_d = 0
            if path:
                first_nbs = [heat_dist[(path[0][0] + dx, path[0][1] + dy)]
                             for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))
                             if (path[0][0] + dx, path[0][1] + dy) in heat_dist
                             and (path[0][0] + dx, path[0][1] + dy) not in virtual_ports]
                base_d = 0 if path[0] in virtual_ports else min(first_nbs, default=0)
            for idx_p, pt in enumerate(path, start=1):
                new_ents.append(_make_def(c, HEAT_PIPE, pt[0], pt[1], N, role="defense-heat-pipe"))
                occupied.add(pt)
                virtual_ports.discard(pt)
                heat_dist[pt] = (0 if (idx_p == 1 and base_d == 0) else base_d + idx_p)

        if not new_ents:
            continue
        bom: dict[str, int] = {}
        n_towers = n_pipes = 0
        for e in new_ents:
            bom[e.name] = bom.get(e.name, 0) + 1
            if e.name == HEATING_TOWER:
                n_towers += 1
            elif e.name == HEAT_PIPE:
                n_pipes += 1
        step = PlanStep(
            id=f"d{ci + 1}-thermal",
            kind="defense",
            title=f"阿奎罗防冻供热 ({x0},{y0})–({x1},{y1})：{n_towers} 座加热塔、{n_pipes} 格热管",
            params={
                "subtype": "thermal",
                "site": [x0, y0, x1, y1],
                "heat_towers": n_towers,
                "heat_pipes": n_pipes,
                "turrets": [],
                "walls": [],
                "entities": [e.model_dump() for e in new_ents],
            },
            bom=dict(sorted(bom.items())),
            power_kw=0.0,
            entities=len(new_ents),
        )
        if miss:
            step.warnings.append(f"{miss} 处冻住设施周边无法铺设热管（请先铺冰平台/混凝土或留出热管走廊）")
        step.warnings.extend(warns)
        plan.steps.append(step)

    if plan.steps:
        plan.warnings.append("阿奎罗加热塔需持续供给化学燃料（如固体燃料/火箭燃料），热管保持 ≥30℃ 即可防止邻格建筑结冰")
    return _attach_research_and_bom(c, plan, {HEATING_TOWER, HEAT_PIPE})
