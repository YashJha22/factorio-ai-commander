"""周长防线几何、禁区、防线供电布杆、电磁炮友伤射界校验，以及单片场地完整防线构造。"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from server.operations.base import ensure_operations_context
from server.operations.defense.flamethrower import _place_flamers
from server.operations.defense.specs import (
    AMMO_TURRETS,
    ARTILLERY,
    ARTILLERY_AMMO_FILL,
    ARTILLERY_DEDUPE_R,
    ELECTRIC_TURRETS,
    GATE,
    GATE_STRIDE,
    LASER,
    MARGIN,
    OK_TILES,
    RADAR,
    RAILGUN,
    ROCKET,
    SEARCH,
    SPACING,
    TESLA,
    TURRET,
    WALL,
    _dir_from_normal,
    _make_def,
    _size_of,
    ammo_for_turret,
)
from server.rules.gamedata import lua_list
from server.geometry.templates.base import E, Entity, N, S, Tile, make

if TYPE_CHECKING:  # pragma: no cover
    from server.operations.base import OperationsContext as Commander


def _perimeter(box: tuple[float, float, float, float], m: int, step: int) -> list[tuple[int, int, int, int]]:
    """外框外扩 m 格的矩形周长上每 step 格一个点：(x, y, 朝外 dx, dy)。四个角都有。"""
    x0, y0 = int(math.floor(box[0])) - m, int(math.floor(box[1])) - m
    x1, y1 = int(math.ceil(box[2])) + m, int(math.ceil(box[3])) + m
    pts: list[tuple[int, int, int, int]] = []

    def side(ax: int, ay: int, bx: int, by: int, nx: int, ny: int) -> None:
        length = max(abs(bx - ax), abs(by - ay))
        k = max(1, round(length / step))
        for i in range(k):
            t = i / k
            pts.append((round(ax + (bx - ax) * t), round(ay + (by - ay) * t), nx, ny))
    side(x0, y0, x1, y0, 0, -1)     # 北
    side(x1, y0, x1, y1, 1, 0)      # 东
    side(x1, y1, x0, y1, 0, 1)      # 南
    side(x0, y1, x0, y0, -1, 0)     # 西
    return pts


def _keepout(c: Any) -> list[tuple[int, int, int, int]]:
    """炮塔不放的地方：只读 L3 SpatialRegistry 固定边界领地禁区与 [NO_AI] 区（零 L8 slot_reserve 耦合）。"""
    ctx = ensure_operations_context(c)
    out = ctx.district_keepout_boxes()
    _, no_ai = ctx.zones()
    out += [(int(math.floor(a)), int(math.floor(b)), int(math.ceil(cc)), int(math.ceil(d))) for a, b, cc, d in no_ai]
    return out


def _site_poles(c: Any, box: tuple[float, float, float, float]) -> list[Tile]:
    """寻找场地附近（外扩 96 格）已有的 AI 电线杆作为防线供电锚点。"""
    ctx = ensure_operations_context(c)
    anchors: list[Tile] = []
    seen: set[Tile] = set()
    x0, y0, x1, y1 = box[0] - 96, box[1] - 96, box[2] + 96, box[3] + 96
    sources: list[Entity] = []
    sources.extend(ctx.bus_entities())
    sources.extend(ctx.supplier.built_entities())
    sources.extend(ctx.rail.built_entities())
    for e in sources:
        if e.name in ctx.data.poles and x0 <= e.x <= x1 and y0 <= e.y <= y1:
            t = (e.x, e.y)
            if t not in seen:
                seen.add(t)
                anchors.append(t)
    # 兜底 1：若场地内有独立电站/跨星球直接施工的电杆（无主总线），从 ai_sites 读取实时地表电杆
    if not anchors:
        try:
            site_res = ctx.bridge.call("ai_sites", {"cell": 32, "surface": ctx.surface}) or {}
            for p in lua_list(site_res.get("poles")):
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    px, py = int(p[0]), int(p[1])
                    if x0 <= px <= x1 and y0 <= py <= y1 and (px, py) not in seen:
                        seen.add((px, py))
                        anchors.append((px, py))
        except Exception:  # noqa: BLE001
            pass
    # 兜底 2：仍未找到时取最近的总线电杆
    if not anchors:
        bpoles = ctx.bus_poles()
        if bpoles:
            cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            best = min(bpoles, key=lambda p: abs(p[0] - cx) + abs(p[1] - cy))
            anchors.append(best)
    return anchors


def _covers(pole_tile: Tile, pole_spec: Any, ent: Entity) -> bool:
    """电线杆 pole_tile 能否给 ent 供电（Factorio 规则：实体包围盒与杆中心 ±supply_distance 相交）。"""
    sd = float(pole_spec.supply_distance)
    pw, ph = pole_spec.size
    pcx, pcy = pole_tile[0] + pw / 2.0, pole_tile[1] + ph / 2.0
    return (ent.x < pcx + sd and ent.x + ent.w > pcx - sd
            and ent.y < pcy + sd and ent.y + ent.h > pcy - sd)


def _wire_defense_power(
    c: Any,
    consumers: list[Entity],
    anchors: list[Tile],
    grid: Any,
    taken: set[Tile],
    keep: list[tuple[int, int, int, int]],
) -> tuple[list[Entity], list[str]]:
    """为防线上的用电设施（激光/特斯拉/电磁炮/雷达/避雷针/机械臂）配电线杆，并串回最近已有电网。"""
    if not consumers:
        return [], []
    ctx = ensure_operations_context(c)
    pole_name = ctx.tech.best("pole", ctx.data)
    pspec = ctx.data.poles[pole_name]
    pw, ph = pspec.size
    sd = int(math.floor(pspec.supply_distance))
    wire = float(pspec.wire_distance)
    h_margin = ctx.s_margin()

    def bad(t: Tile) -> bool:
        return any(a <= t[0] < cc and b <= t[1] < d for a, b, cc, d in keep)

    def pole_fits(px: int, py: int) -> bool:
        for dx in range(pw):
            for dy in range(ph):
                t = (px + dx, py + dy)
                if grid.at(t) not in OK_TILES or t in taken or bad(t):
                    return False
                if any(
                    grid.at((t[0] + ex, t[1] + ey)) == "H"
                    for ex in range(-h_margin, h_margin + 1)
                    for ey in range(-h_margin, h_margin + 1)
                ):
                    return False
        return True

    placed_poles: list[Entity] = []
    pole_tiles: list[Tile] = list(anchors)
    uncovered = [e for e in consumers if not any(_covers(p, pspec, e) for p in pole_tiles)]
    warns: list[str] = []

    while uncovered:
        e0 = uncovered[0]
        cx, cy = int(round(e0.x + e0.w / 2)), int(round(e0.y + e0.h / 2))
        best: tuple[int, float, int, int] | None = None
        for dy in range(-sd, sd + 1):
            for dx in range(-sd, sd + 1):
                px, py = cx + dx, cy + dy
                if not pole_fits(px, py):
                    continue
                if not _covers((px, py), pspec, e0):
                    continue
                cov = sum(1 for u in uncovered if _covers((px, py), pspec, u))
                d_near = min((math.dist((px, py), q) for q in pole_tiles), default=0.0)
                score = (-cov, d_near, px, py)
                if best is None or score < best:
                    best = score
        if best is None:
            warns.append(f"防线用电建筑 {e0.name} ({e0.x},{e0.y}) 附近找不到可放 {pole_name} 的空位")
            uncovered.pop(0)
            continue
        _, _, px, py = best
        pe = make(ctx.data, pole_name, px, py, N, role="defense-power")
        placed_poles.append(pe)
        for t in pe.tiles():
            taken.add(t)
        pole_tiles.append((px, py))
        uncovered = [u for u in uncovered if not _covers((px, py), pspec, u)]

    if not placed_poles:
        return [], warns

    connected: list[Tile] = list(anchors) if anchors else [(placed_poles[0].x, placed_poles[0].y)]
    remaining: list[Tile] = [(p.x, p.y) for p in placed_poles if (p.x, p.y) not in set(connected)]
    bridge_poles: list[Entity] = []

    def absorb_within_wire() -> None:
        changed = True
        while changed:
            changed = False
            for r in list(remaining):
                if any(math.dist(r, q) <= wire - 0.5 for q in connected):
                    connected.append(r)
                    remaining.remove(r)
                    changed = True

    absorb_within_wire()
    while remaining:
        r = min(remaining, key=lambda r0: min(math.dist(r0, q0) for q0 in connected))
        cand_qs = sorted(connected, key=lambda q0: math.dist(r, q0))
        line: list[Entity] | None = None
        last_err = ""
        failed_qs: list[Tile] = []
        tries = 0
        for q in cand_qs:
            if tries >= 6:
                break
            if any(math.dist(q, fq) < 12.0 for fq in failed_qs):
                continue
            tries += 1
            try:
                line = ctx.pole_line(r, q, pole_name, avoid=set(taken), margin=20 if tries == 1 else 32)
                break
            except Exception as ex:  # noqa: BLE001
                last_err = f"{q}：{str(ex)[:80]}"
                failed_qs.append(q)
        if line is None:
            warns.append(f"防线电杆 {r} 无法连通到电网 {last_err}")
            connected.append(r)
            remaining.remove(r)
            absorb_within_wire()
            continue
        for bp in line:
            bp_ent = bp.model_copy(update={"role": "defense-power"})
            bridge_poles.append(bp_ent)
            for t in bp_ent.tiles():
                taken.add(t)
            connected.append((bp_ent.x, bp_ent.y))
        connected.append(r)
        remaining.remove(r)
        absorb_within_wire()

    if not anchors:
        warns.append("场地附近 96 格内未找到已有 AI 电线杆，防线电杆需与主电网连接后用电防御才通电")
    return placed_poles + bridge_poles, warns


def _pick_turret_for_slot(c: Commander, turret_mode: str, idx: int) -> str:
    """为周长第 idx 个点挑选炮塔原型名。"""
    if turret_mode == "laser":
        return LASER
    if turret_mode == "mixed":
        return TURRET if idx % 2 == 0 else LASER
    if turret_mode == "tesla":
        return TESLA
    if turret_mode == "rocket":
        return ROCKET
    if turret_mode == "railgun":
        return RAILGUN
    if turret_mode == "gleba":
        has_tesla = c.tech.recipe_enabled(TESLA) and TESLA in c.data.recipes
        has_rocket = c.tech.recipe_enabled(ROCKET) and ROCKET in c.data.recipes
        has_laser = c.tech.recipe_enabled(LASER) and LASER in c.data.recipes
        if has_tesla and has_rocket:
            return TESLA if idx % 2 == 0 else ROCKET
        if has_rocket:
            close = LASER if has_laser else TURRET
            return ROCKET if idx % 2 == 0 else close
        if has_tesla:
            return TESLA
        if has_laser:
            return TURRET if idx % 2 == 0 else LASER
        return TURRET
    return TURRET


def _railgun_lane_clear(grid: Any, occupied: set[Tile], tx: int, ty: int, tw: int, th: int, d: int, depth: int = 10) -> bool:
    """检验电磁炮塔正前方 72° 扇区（turn_range=0.2，穿透友军）内没有友军建筑。"""
    for step in range(1, depth + 1):
        # 72° 半角 tan(36°) ≈ 0.727，保守向外扩 spread = step // 2 格避开近距友伤扇区
        spread = step // 2
        if d == N:
            cells = [(tx + i, ty - step) for i in range(-spread, tw + spread)]
        elif d == S:
            cells = [(tx + i, ty + th - 1 + step) for i in range(-spread, tw + spread)]
        elif d == E:
            cells = [(tx + tw - 1 + step, ty + j) for j in range(-spread, th + spread)]
        else:
            cells = [(tx - step, ty + j) for j in range(-spread, th + spread)]
        for cell in cells:
            if cell in occupied or grid.at(cell) in ("A", "H"):
                return False
    return True


def place_turrets(
    c: Commander,
    box: tuple[float, float, float, float],
    spacing: int = SPACING,
    walls: bool = False,
    facing: tuple[float, float] | None = None,
    *,
    turret_mode: str = "gun",
    wall_layers: int = 1,
    gates: bool = True,
    radar: bool = False,
    flamethrower: bool = False,
    nest_pos: tuple[float, float] | None = None,
    existing: list[tuple[float, float]] | None = None,
    ammo: tuple[str, int] | None = None,
) -> tuple[list[tuple[int, int]], list[tuple[int, int]], int]:
    """向后兼容接口：返回 (炮塔左上角列表, 石墙格子列表, 找不到空位的点数)。"""
    res = build_site_defense(
        c, box, spacing=spacing, walls=walls, facing=facing, turret_mode=turret_mode,
        wall_layers=wall_layers, gates=gates, radar=radar, flamethrower=flamethrower,
        nest_pos=nest_pos, existing=existing, ammo=ammo,
    )
    tur = [(e.x, e.y) for e in res["turrets"]]
    wal = [(e.x, e.y) for e in res["walls"]]
    return tur, wal, int(res["miss"])


def build_site_defense(
    c: Commander,
    box: tuple[float, float, float, float],
    spacing: int = SPACING,
    walls: bool = False,
    facing: tuple[float, float] | None = None,
    *,
    turret_mode: str = "gun",
    wall_layers: int = 1,
    gates: bool = True,
    radar: bool = False,
    flamethrower: bool = False,
    artillery: bool = False,
    nest_pos: tuple[float, float] | None = None,
    existing: list[tuple[float, float]] | None = None,
    exist_flamers: list[tuple[float, float]] | None = None,
    exist_artillery: list[tuple[float, float]] | None = None,
    ammo: tuple[str, int] | None = None,
    allow_explosive: bool = False,
) -> dict[str, Any]:
    """为单片场地构筑完整防线：各档炮塔、火焰炮塔、远程重炮、连续石墙+闸门、预警雷达与配套电线杆。"""
    ctx = ensure_operations_context(c)
    m = MARGIN
    wall_out = (5 if flamethrower else 3) + max(0, wall_layers - 1)
    pad = m + SEARCH + wall_out + 10
    gx0, gy0 = int(math.floor(box[0])) - pad, int(math.floor(box[1])) - pad
    gx1, gy1 = int(math.ceil(box[2])) + pad + 1, int(math.ceil(box[3])) + pad + 1
    grid = ctx.scan_grid(gx0, gy0, gx1, gy1)
    keep = _keepout(ctx)
    h_margin = ctx.s_margin()
    taken: set[Tile] = set()          # 炮塔/墙/雷达的 1 格缓冲占用（避免炮塔贴炮塔、墙贴炮塔）
    occupied: set[Tile] = set()       # 实体真实占地（电线杆允许紧贴用电炮塔与雷达，只避开真实占地）
    exist_pts = existing or []
    dedupe_r = spacing * 0.7
    half_fill = facing is not None

    def bad(t: Tile) -> bool:
        return any(a <= t[0] < cc and b <= t[1] < d for a, b, cc, d in keep)

    def near_human(t: Tile) -> bool:
        return any(
            grid.at((t[0] + ex, t[1] + ey)) == "H"
            for ex in range(-h_margin, h_margin + 1)
            for ey in range(-h_margin, h_margin + 1)
        )

    def fits_box(tx: int, ty: int, w: int, h: int) -> bool:
        for x in range(tx - 1, tx + w + 1):
            for y in range(ty - 1, ty + h + 1):
                ch = grid.at((x, y))
                inner = tx <= x < tx + w and ty <= y < ty + h
                if inner and (ch not in OK_TILES or (x, y) in taken or bad((x, y)) or near_human((x, y))):
                    return False
                if not inner and ch in ("A", "H"):
                    return False
        return True

    def tile_clear_wall(t: Tile) -> bool:
        return (grid.at(t) in OK_TILES and t not in taken and not bad(t) and not near_human(t)
                and all(grid.at((t[0] + ex, t[1] + ey)) not in ("A", "H") for ex in (-1, 0, 1) for ey in (-1, 0, 1)))

    offs = sorted(((dx, dy) for dx in range(-SEARCH, SEARCH + 1) for dy in range(-SEARCH, SEARCH + 1)),
                  key=lambda o: (abs(o[0]) + abs(o[1]), o))

    turret_ents: list[Entity] = []
    extra_warns: list[str] = []
    miss = 0
    covered = 0
    perim = _perimeter(box, m, spacing)
    for px, py, nx, ny in perim:
        if facing is not None and nx * facing[0] + ny * facing[1] <= 0:
            continue                    # 侧防：只放朝虫巢那一侧
        if exist_pts and any(math.hypot(px + 1 - ex, py + 1 - ey) <= dedupe_r for ex, ey in exist_pts):
            covered += 1
            continue
        idx = len(turret_ents)
        tname = _pick_turret_for_slot(c, turret_mode, idx)
        td = _dir_from_normal(nx, ny) if tname == RAILGUN else N
        tw, th = _size_of(c, tname, td)
        spot = None
        for dx, dy in offs:
            cand_x, cand_y = px + dx, py + dy
            if not fits_box(cand_x, cand_y, tw, th):
                continue
            if tname == RAILGUN and not _railgun_lane_clear(grid, occupied, cand_x, cand_y, tw, th, td):
                continue
            spot = (cand_x, cand_y)
            break
        if spot is None:
            miss += 1
            continue
        tx, ty = spot
        t_ammo: tuple[str, int] | None = None
        if tname == TURRET:
            t_ammo = ammo
        elif tname in AMMO_TURRETS:
            base_am = ammo_for_turret(c, tname, allow_explosive=allow_explosive)
            if base_am is not None:
                t_ammo = (base_am[0], max(5, base_am[1] // 2) if half_fill else base_am[1])
        ent = _make_def(c, tname, tx, ty, td, ammo=t_ammo, role="defense")
        turret_ents.append(ent)
        occupied.update(ent.tiles())
        for x in range(tx - 1, tx + tw + 1):
            for y in range(ty - 1, ty + th + 1):
                taken.add((x, y))

    if turret_mode == "rocket" and turret_ents:
        extra_warns.append("纯火箭炮塔存在 15 格最小射程盲区，建议搭配特斯拉/激光/机枪炮塔覆盖近程")

    # 可选火焰喷射炮塔（单边朝向最近虫巢 + 后排贯通管道）
    flamer_ents: list[Entity] = []
    pipe_ents: list[Entity] = []
    flamer_port: dict[str, Any] | None = None
    if flamethrower and nest_pos is not None:
        flamer_ents, pipe_ents, flamer_port = _place_flamers(
            c, box, nest_pos, grid, taken, occupied, keep, wall_out, exist_flamers=exist_flamers,
        )
        for e in flamer_ents + pipe_ents:
            occupied.update(e.tiles())
        if flamer_port and flamer_port.get("at"):
            for raw_pt in [flamer_port["at"], *(flamer_port.get("alts") or [])]:
                fp_tile = (int(raw_pt[0]), int(raw_pt[1]))
                occupied.add(fp_tile)
                taken.add(fp_tile)

    # 连续石墙与自动友好闸门（walls=True）
    wall_ents: list[Entity] = []
    gate_ents: list[Entity] = []
    use_gates = bool(gates and c.tech.recipe_enabled(GATE) and GATE in c.data.recipes)
    layers = max(1, min(2, int(wall_layers)))
    if walls and (turret_ents or flamer_ents or covered == 0):
        x0_p, y0_p = int(math.floor(box[0])) - m, int(math.floor(box[1])) - m
        x1_p, y1_p = int(math.ceil(box[2])) + m, int(math.ceil(box[3])) + m
        max_tur = max((max(e.w, e.h) for e in turret_ents), default=2)
        base_out = 5 if flamer_ents else max(3, max_tur + 1)
        sides = [
            ("h", x0_p - base_out, x1_p + base_out + 1, 0, -1, y0_p - base_out),      # 北
            ("h", x0_p - base_out, x1_p + base_out + 1, 0, 1, y1_p + base_out + 1),   # 南
            ("v", y0_p - base_out, y1_p + base_out + 1, -1, 0, x0_p - base_out),      # 西
            ("v", y0_p - base_out, y1_p + base_out + 1, 1, 0, x1_p + base_out + 1),   # 东
        ]
        for orient, s0, s1, nx, ny, base_c in sides:
            if facing is not None and nx * facing[0] + ny * facing[1] <= 0:
                continue
            length = s1 - s0 + 1
            gate_coords: set[int] = set()
            if use_gates and length >= 10:
                n_gates = max(1, length // GATE_STRIDE)
                for gi in range(n_gates):
                    gc = round(s0 + (gi + 0.5) * length / n_gates)
                    if s0 + 3 <= gc <= s1 - 4:
                        ok_g = True
                        for ly in range(layers):
                            c_line = base_c + (ny if orient == "h" else nx) * ly
                            for d2 in (0, 1):
                                pt = (gc + d2, c_line) if orient == "h" else (c_line, gc + d2)
                                if not tile_clear_wall(pt):
                                    ok_g = False
                        if ok_g:
                            gate_coords.update((gc, gc + 1))
            for ly in range(layers):
                c_line = base_c + (ny if orient == "h" else nx) * ly
                for pos in range(s0, s1 + 1):
                    pt = (pos, c_line) if orient == "h" else (c_line, pos)
                    if not tile_clear_wall(pt):
                        continue
                    if pos in gate_coords:
                        gd = E if orient == "h" else N
                        gate_ents.append(make(c.data, GATE, pt[0], pt[1], gd, role="defense-gate"))
                    else:
                        wall_ents.append(make(c.data, WALL, pt[0], pt[1], N, role="defense-wall"))
                    taken.add(pt)
                    occupied.add(pt)

    # 预警雷达（每片设防场地 1 座 3×3）
    radar_ents: list[Entity] = []
    if radar and (turret_ents or flamer_ents or covered == 0):
        rcx, rcy = int(round((box[0] + box[2]) / 2)), int(round((box[1] + box[3]) / 2))
        rx0, ry0 = int(math.floor(box[0])) - m, int(math.floor(box[1])) - m
        rx1, ry1 = int(math.ceil(box[2])) + m, int(math.ceil(box[3])) + m
        cands = [
            (rcx, ry1 + 2), (rcx, ry0 - 4), (rx0 - 4, rcy), (rx1 + 2, rcy),
            (rx0, ry1 + 2), (rx1, ry1 + 2), (rx0, ry0 - 4), (rx1, ry0 - 4),
        ]
        placed_r = False
        for px, py in cands:
            for dx, dy in offs:
                if fits_box(px + dx, py + dy, 3, 3):
                    re = make(c.data, RADAR, px + dx, py + dy, N, role="defense-radar")
                    radar_ents.append(re)
                    occupied.update(re.tiles())
                    for x in range(re.x - 1, re.x + 4):
                        for y in range(re.y - 1, re.y + 4):
                            taken.add((x, y))
                    placed_r = True
                    break
            if placed_r:
                break

    # 可选远程重炮（每片场地内侧 1 座 3×3，按 180 格大范围去重）
    artillery_ents: list[Entity] = []
    if artillery:
        cx_s, cy_s = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        e_art = exist_artillery or []
        if not any(math.hypot(cx_s - ax, cy_s - ay) <= ARTILLERY_DEDUPE_R for ax, ay in e_art):
            aw, ah = _size_of(c, ARTILLERY, N)
            rx0, ry0 = int(math.floor(box[0])) - m, int(math.floor(box[1])) - m
            rx1, ry1 = int(math.ceil(box[2])) + m, int(math.ceil(box[3])) + m
            acands = [
                (int(round(cx_s)), ry0 - ah - 1), (int(round(cx_s)), ry1 + 1),
                (rx0 - aw - 1, int(round(cy_s))), (rx1 + 1, int(round(cy_s))),
                (rx0, ry0 - ah - 1), (rx1, ry1 + 1),
            ]
            placed_a = False
            for px, py in acands:
                for dx, dy in offs:
                    if fits_box(px + dx, py + dy, aw, ah):
                        ae = _make_def(
                            c, ARTILLERY, px + dx, py + dy, N,
                            ammo=("artillery-shell", ARTILLERY_AMMO_FILL), role="defense-artillery",
                        )
                        artillery_ents.append(ae)
                        occupied.update(ae.tiles())
                        for x in range(ae.x - 1, ae.x + aw + 1):
                            for y in range(ae.y - 1, ae.y + ah + 1):
                                taken.add((x, y))
                        placed_a = True
                        break
                if placed_a:
                    break
            if not placed_a:
                extra_warns.append("场地内侧找不到 3×3 空位放置远程重炮（artillery-turret）")

    # 为用电炮塔（激光/特斯拉/电磁炮）与雷达配电线杆并接回场地电网
    consumers = [e for e in turret_ents if e.name in ELECTRIC_TURRETS] + radar_ents
    pole_ents, power_warns = _wire_defense_power(c, consumers, _site_poles(c, box), grid, occupied, keep)

    all_ents = turret_ents + flamer_ents + artillery_ents + pipe_ents + pole_ents + radar_ents + wall_ents + gate_ents
    return {
        "entities": all_ents,
        "turrets": turret_ents,
        "flamers": flamer_ents,
        "artillery": artillery_ents,
        "pipes": pipe_ents,
        "poles": pole_ents,
        "radars": radar_ents,
        "walls": wall_ents,
        "gates": gate_ents,
        "flamer_port": flamer_port,
        "miss": miss,
        "covered": covered,
        "warnings": extra_warns + power_warns,
    }
