"""火焰喷射炮塔排布、后排串联管道与施工期油网接入。"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from server.operations.base import ensure_operations_context
from server.operations.defense.specs import FLAMER, FLAMER_FLUIDS, FLAMER_SPACING, MARGIN, OK_TILES
from server.geometry.templates.base import E, Entity, N, S, Tile, W, make
from server.geometry.templates.fluids import PIPE, PTG, PTG_REACH, fluid_role

if TYPE_CHECKING:  # pragma: no cover
    from server.operations.base import OperationsContext as Commander


def _place_flamers(
    c: Any,
    box: tuple[float, float, float, float],
    nest_pos: tuple[float, float],
    grid: Any,
    taken: set[Tile],
    occupied: set[Tile],
    keep: list[tuple[int, int, int, int]],
    wall_dist_out: int,
    exist_flamers: list[tuple[float, float]] | None = None,
) -> tuple[list[Entity], list[Entity], dict[str, Any] | None]:
    """在最朝向虫巢的一侧布设火焰喷射炮塔（2×3 或 3×2，朝外）及后排串联管线，返回 (炮塔, 管道, 外部进油口)。"""
    ctx = ensure_operations_context(c)
    h_margin = ctx.s_margin()
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    vx, vy = nest_pos[0] - cx, nest_pos[1] - cy
    x0, y0 = int(math.floor(box[0])) - MARGIN, int(math.floor(box[1])) - MARGIN
    x1, y1 = int(math.ceil(box[2])) + MARGIN, int(math.ceil(box[3])) + MARGIN
    eflam = list(exist_flamers or [])
    flam_dedupe_r = FLAMER_SPACING * 0.7

    if abs(vy) >= abs(vx):
        facing = N if vy < 0 else S
    else:
        facing = E if vx > 0 else W

    def bad(t: Tile) -> bool:
        return any(a <= t[0] < cc and b <= t[1] < d for a, b, cc, d in keep)

    def near_human(t: Tile) -> bool:
        return any(
            grid.at((t[0] + ex, t[1] + ey)) == "H"
            for ex in range(-h_margin, h_margin + 1)
            for ey in range(-h_margin, h_margin + 1)
        )

    def tile_ok(t: Tile) -> bool:
        return (grid.at(t) in OK_TILES and t not in taken and t not in occupied and not bad(t) and not near_human(t)
                and all(grid.at((t[0] + ex, t[1] + ey)) not in ("A", "H") for ex in (-1, 0, 1) for ey in (-1, 0, 1)))

    def tile_ok_pipe(t: Tile) -> bool:
        return grid.at(t) in OK_TILES and t not in occupied and not bad(t) and not near_human(t)

    def rect_ok(rx: int, ry: int, rw: int, rh: int) -> bool:
        for dx in range(rw):
            for dy in range(rh):
                if not tile_ok((rx + dx, ry + dy)):
                    return False
        return True

    def flamer_covered(fx: float, fy: float) -> bool:
        return any(math.hypot(fx - ex, fy - ey) <= flam_dedupe_r for ex, ey in eflam)

    def connect_span(axis: str, fixed: int, p0: int, p1: int) -> None:
        if p0 > p1:
            return
        pt = (lambda k: (k, fixed)) if axis == "h" else (lambda k: (fixed, k))
        d_start, d_end = (W, E) if axis == "h" else (N, S)
        cur = p0
        seg_ents: list[Entity] = []
        while cur <= p1:
            rem = p1 - cur
            if rem >= 2:
                hop = None
                for nxt in range(min(p1, cur + PTG_REACH), cur + 1, -1):
                    if tile_ok_pipe(pt(cur)) and tile_ok_pipe(pt(nxt)):
                        hop = nxt
                        break
                if hop is not None:
                    a_pt, b_pt = pt(cur), pt(hop)
                    seg_ents.append(make(c.data, PTG, a_pt[0], a_pt[1], d_start, role="defense-pipe"))
                    seg_ents.append(make(c.data, PTG, b_pt[0], b_pt[1], d_end, role="defense-pipe"))
                    cur = hop + 1
                    continue
            if not tile_ok_pipe(pt(cur)):
                return
            t_pt = pt(cur)
            seg_ents.append(make(c.data, PIPE, t_pt[0], t_pt[1], N, role="defense-pipe"))
            cur += 1
        pipes.extend(seg_ents)
        for pe in seg_ents:
            occupied.update(pe.tiles())
            taken.update(pe.tiles())

    flamers: list[Entity] = []
    pipes: list[Entity] = []

    if facing in (N, S):
        row_y = (y0 - 3) if facing == N else (y1 + 2)
        pipe_y = (row_y + 2) if facing == N else row_y
        span_len = max(1, x1 - x0)
        count = max(1, min(4, round(span_len / FLAMER_SPACING) + 1))
        xs_cand = [round(x0 + (x1 - x0) * (i + 0.5) / count) for i in range(count)]
        placed_xs: list[int] = []
        for tx in xs_cand:
            if flamer_covered(tx + 1.0, row_y + 1.5):
                continue
            spot = next((tx + d for d in (0, -1, 1, -2, 2, -3, 3) if rect_ok(tx + d, row_y, 2, 3)), None)
            if spot is None or any(abs(spot - ox) < 4 for ox in placed_xs):
                continue
            fe = make(c.data, FLAMER, spot, row_y, facing, role="defense-flamer")
            flamers.append(fe)
            placed_xs.append(spot)
            for t in fe.tiles():
                taken.add(t)
                occupied.add(t)
        if not flamers:
            return [], [], None
        placed_xs.sort()
        for a, b in zip(placed_xs, placed_xs[1:]):
            connect_span("h", pipe_y, a + 2, b - 1)
        ports: list[list[int]] = []
        west_in = (placed_xs[0] - 1, pipe_y)
        if tile_ok_pipe(west_in):
            pipes.append(make(c.data, PIPE, west_in[0], west_in[1], N, role="defense-pipe"))
            taken.add(west_in)
            occupied.add(west_in)
            ports.append([west_in[0] - 1, west_in[1]])
        east_in = (placed_xs[-1] + 2, pipe_y)
        if tile_ok_pipe(east_in):
            pipes.append(make(c.data, PIPE, east_in[0], east_in[1], N, role="defense-pipe"))
            taken.add(east_in)
            occupied.add(east_in)
            ports.append([east_in[0] + 1, east_in[1]])
        if not ports:
            ports.append([placed_xs[-1] + 2, pipe_y])
        port_info = {"at": ports[0], "alts": ports[1:], "rate": round(len(flamers) * 3.0, 2)}
        return flamers, pipes, port_info

    col_x = (x1 + 2) if facing == E else (x0 - 3)
    pipe_x = col_x if facing == E else (col_x + 2)
    span_len = max(1, y1 - y0)
    count = max(1, min(4, round(span_len / FLAMER_SPACING) + 1))
    ys_cand = [round(y0 + (y1 - y0) * (i + 0.5) / count) for i in range(count)]
    placed_ys: list[int] = []
    for ty in ys_cand:
        if flamer_covered(col_x + 1.5, ty + 1.0):
            continue
        spot = next((ty + d for d in (0, -1, 1, -2, 2, -3, 3) if rect_ok(col_x, ty + d, 3, 2)), None)
        if spot is None or any(abs(spot - oy) < 4 for oy in placed_ys):
            continue
        fe = make(c.data, FLAMER, col_x, spot, facing, role="defense-flamer")
        flamers.append(fe)
        placed_ys.append(spot)
        for t in fe.tiles():
            taken.add(t)
            occupied.add(t)
    if not flamers:
        return [], [], None
    placed_ys.sort()
    for a, b in zip(placed_ys, placed_ys[1:]):
        connect_span("v", pipe_x, a + 2, b - 1)
    ports = []
    north_in = (pipe_x, placed_ys[0] - 1)
    if tile_ok_pipe(north_in):
        pipes.append(make(c.data, PIPE, north_in[0], north_in[1], N, role="defense-pipe"))
        taken.add(north_in)
        occupied.add(north_in)
        ports.append([north_in[0], north_in[1] - 1])
    south_in = (pipe_x, placed_ys[-1] + 2)
    if tile_ok_pipe(south_in):
        pipes.append(make(c.data, PIPE, south_in[0], south_in[1], N, role="defense-pipe"))
        taken.add(south_in)
        occupied.add(south_in)
        ports.append([south_in[0], south_in[1] + 1])
    if not ports:
        ports.append([pipe_x, placed_ys[-1] + 2])
    port_info = {"at": ports[0], "alts": ports[1:], "rate": round(len(flamers) * 3.0, 2)}
    return flamers, pipes, port_info


def _connect_flamer_oil(
    c: Any,
    step: Any,
    ents: list[Entity],
    anchors: list[Tile],
    mode: str,
    last_job: Any,
) -> tuple[str, Any]:
    """施工完火焰炮塔后自动尝试将后排进油口接入轻油/重油/原油管网。"""
    ctx = ensure_operations_context(c)
    fport = step.params.get("flamer_port")
    if not (isinstance(fport, dict) and fport.get("at")):
        return "", last_job
    cand_ports = [(int(p[0]), int(p[1])) for p in [fport["at"], *(fport.get("alts") or [])]]
    rate = float(fport.get("rate") or 3.0)
    pole = ctx.tech.best("pole", ctx.data)
    cap = ctx.capability_profile(build_mode=mode)
    fed = False
    flamer_note = ""
    for fl in FLAMER_FLUIDS:
        if fl != "crude-oil" and not ctx.fluids.nets(fl):
            continue
        extra_world = [
            e.model_copy(update={"role": fluid_role(fl)}) if e.role == "defense-pipe" else e
            for e in ents
        ]
        for pi, at in enumerate(cand_ports):
            base_sid = f"defense:{step.id}:{fl}" if pi == 0 else f"defense:{step.id}:{fl}:alt{pi}"
            ex = ctx.supplier.recs.get(base_sid)
            # 若旧防御计划曾用相同 step.id（如 d2-site）在另一处坐标建过油管，附加物理坐标避免误判“已建过”跳过接管
            sid = f"defense:{step.id}:{at[0]}_{at[1]}:{fl}" if (ex is not None and tuple(ex.target) != at) else base_sid
            # 火焰炮塔仅交火瞬间耗油（内置 200 油箱够连喷 66 秒）：allow_expand=False 直接分接已有油网，绝不在围墙外新开抽油机
            r = ctx.fluids.supply(sid, fl, at, rate, anchors, mode, pole, extra_world=extra_world, allow_expand=False)
            if r.get("ok"):
                flamer_note = f"；火焰炮塔已接入 {fl} 管网"
                if cap.requires_walkable_corridor and r.get("job") is not None:
                    last_job = r["job"]
                fed = True
                break
        if fed:
            break
    if not fed:
        flamer_note = "；火焰炮塔未找到可接入的油网（需手动接轻油/重油/原油）"
        step.warnings.append(flamer_note.lstrip("；"))
    return flamer_note, last_job
