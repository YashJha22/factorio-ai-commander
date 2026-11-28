"""太空时代灾害专防：火山星毁灭者火力阵、福尔戈拉全站避雷网、太空平台小行星防线。"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from server.operations.base import ensure_operations_context
from server.operations.defense.perimeter import _keepout, _railgun_lane_clear, _site_poles, _wire_defense_power
from server.operations.defense.specs import (
    AMMO_FILL,
    ARTILLERY,
    ARTILLERY_AMMO_FILL,
    ELECTRIC_TURRETS,
    LIGHTNING_COLLECTOR,
    LIGHTNING_COLLECTOR_RANGE,
    LIGHTNING_ROD,
    LIGHTNING_ROD_RANGE,
    OK_TILES,
    RAILGUN,
    RAILGUN_AMMO_FILL,
    RAILGUN_BUDGET_KW,
    ROCKET,
    SITE_GAP,
    TESLA,
    TESLA_BUDGET_KW,
    TURRET,
    _attach_research_and_bom,
    _make_def,
    _size_of,
    ammo_for_turret,
    ammo_item,
    demolisher_territories,
    existing_turrets,
    sites,
)
from server.rules.gamedata import lua_list
from server.geometry.templates.base import DIRV, E, Entity, N, S, Tile, W

if TYPE_CHECKING:  # pragma: no cover
    from server.operations.base import OperationsContext as Commander
    from server.planning import Plan


# ------------------------------------------------------------------ 火山星：毁灭者火力阵

def plan_demolisher_killbox(
    c: Commander,
    pid: str,
    target_pos: tuple[float, float],
    tier: str = "auto",
    count: int | None = None,
    facing: int | None = None,
    ammo_fill: int | None = None,
) -> Plan:
    """在火山星毁灭者领地外缘构筑集中火力杀伤阵（railgun 电磁炮一字排阵 / tesla 特斯拉群 / artillery 重炮阵 / 高密机枪阵）。"""
    from server.planning import Plan, PlanStep

    c = ensure_operations_context(c)
    if tier not in ("auto", "railgun", "tesla", "artillery", "gun"):
        raise ValueError(f"killbox tier 只能是 auto / railgun / tesla / artillery / gun，不能是 {tier!r}")
    use_tier = tier
    if use_tier == "auto":
        if c.tech.recipe_enabled(RAILGUN) and RAILGUN in c.data.recipes:
            use_tier = "railgun"
        elif c.tech.recipe_enabled(TESLA) and TESLA in c.data.recipes:
            use_tier = "tesla"
        else:
            use_tier = "gun"

    tx, ty = float(target_pos[0]), float(target_pos[1])
    anchor_x, anchor_y = tx, ty
    dir_to_target = facing
    terr_note = ""

    # 若目标点位于毁灭者领地内，自动外推至最近安全边界外侧（重炮额外留足 36 格 > min_range=32）并朝向领地中心
    info = demolisher_territories(c, center=(tx, ty), radius=320.0)
    matched = None
    for terr in info["territories"]:
        bb = lua_list(terr.get("bbox"))
        if len(bb) == 4 and float(bb[0]) <= tx <= float(bb[2]) and float(bb[1]) <= ty <= float(bb[3]):
            matched = terr
            break
    edge_off = 36.0 if use_tier == "artillery" else 8.0
    if matched is not None:
        x0, y0, x1, y1 = [float(v) for v in lua_list(matched["bbox"])]
        edges = [
            (abs(ty - y0), tx, y0 - edge_off, S),   # 北边外 → 朝南打
            (abs(y1 - ty), tx, y1 + edge_off, N),   # 南边外 → 朝北打
            (abs(tx - x0), x0 - edge_off, ty, E),   # 西边外 → 朝东打
            (abs(x1 - tx), x1 + edge_off, ty, W),   # 东边外 → 朝西打
        ]
        _, anchor_x, anchor_y, edge_dir = min(edges, key=lambda e: e[0])
        if dir_to_target is None:
            dir_to_target = edge_dir
        terr_note = f"目标在毁灭者领地 {matched.get('id')} 内，火力阵已自动退至边界外 ({int(anchor_x)},{int(anchor_y)})"
    if dir_to_target is None:
        dir_to_target = N

    default_n = {"railgun": 6, "tesla": 8, "artillery": 4, "gun": 24}[use_tier]
    want_n = int(count) if count is not None else default_n
    want_n = max(2, min(60, want_n))
    ctx = ensure_operations_context(c)
    ax, ay = int(round(anchor_x)), int(round(anchor_y))
    span_pad = 36
    grid = ctx.scan_grid(ax - span_pad, ay - span_pad, ax + span_pad + 1, ay + span_pad + 1)
    keep = _keepout(ctx)
    h_margin = ctx.s_margin()
    occupied: set[Tile] = set()

    def tile_ok(t: Tile) -> bool:
        return (grid.at(t) in OK_TILES and t not in occupied
                and not any(a <= t[0] < cc and b <= t[1] < d for a, b, cc, d in keep)
                and all(
                    grid.at((t[0] + ex, t[1] + ey)) != "H"
                    for ex in range(-h_margin, h_margin + 1)
                    for ey in range(-h_margin, h_margin + 1)
                ))

    def rect_ok(rx: int, ry: int, rw: int, rh: int) -> bool:
        return all(tile_ok((rx + dx, ry + dy)) for dx in range(rw) for dy in range(rh))

    turrets: list[Entity] = []
    bom: dict[str, int] = {}
    power_kw = 0.0

    if use_tier == "railgun":
        rw, rh = _size_of(c, RAILGUN, dir_to_target)
        fill = int(ammo_fill if ammo_fill is not None else RAILGUN_AMMO_FILL)
        ammo_t = ("railgun-ammo", fill)
        # 垂直于射向排成一字单排，保证互不遮挡射界
        perp_x, perp_y = (1, 0) if dir_to_target in (N, S) else (0, 1)
        stride = (rw + 1) if perp_x else (rh + 1)
        start_off = -((want_n - 1) * stride) // 2
        for i in range(want_n):
            cx = ax + perp_x * (start_off + i * stride)
            cy = ay + perp_y * (start_off + i * stride)
            spot = next(
                ((cx + dx, cy + dy) for dx in (0, -1, 1, -2, 2) for dy in (0, -1, 1, -2, 2)
                 if rect_ok(cx + dx, cy + dy, rw, rh)
                 and _railgun_lane_clear(grid, occupied, cx + dx, cy + dy, rw, rh, dir_to_target, depth=10)),
                None,
            )
            if spot is None:
                continue
            re = _make_def(c, RAILGUN, spot[0], spot[1], dir_to_target, ammo=ammo_t, role="defense-killbox")
            turrets.append(re)
            occupied.update(re.tiles())
            bom[RAILGUN] = bom.get(RAILGUN, 0) + 1
            bom[ammo_t[0]] = bom.get(ammo_t[0], 0) + fill
        power_kw = len(turrets) * RAILGUN_BUDGET_KW
    elif use_tier == "tesla":
        tw_t, th_t = _size_of(c, TESLA, N)
        cols = max(2, math.ceil(want_n / 2))
        rows = math.ceil(want_n / cols)
        dx_f, dy_f = DIRV[dir_to_target]
        perp_x, perp_y = (1, 0) if dir_to_target in (N, S) else (0, 1)
        stride_p = (tw_t + 2) if perp_x else (th_t + 2)
        stride_r = (th_t + 2) if dy_f else (tw_t + 2)
        for r_i in range(rows):
            for c_i in range(cols):
                if len(turrets) >= want_n:
                    break
                px = ax + perp_x * (c_i - cols // 2) * stride_p - dx_f * r_i * stride_r
                py = ay + perp_y * (c_i - cols // 2) * stride_p - dy_f * r_i * stride_r
                spot = next(
                    ((px + dx, py + dy) for dx in (0, -1, 1, -2, 2) for dy in (0, -1, 1, -2, 2)
                     if rect_ok(px + dx, py + dy, tw_t, th_t)),
                    None,
                )
                if spot is None:
                    continue
                te = _make_def(c, TESLA, spot[0], spot[1], N, role="defense-killbox")
                turrets.append(te)
                occupied.update(te.tiles())
                bom[TESLA] = bom.get(TESLA, 0) + 1
        power_kw = len(turrets) * TESLA_BUDGET_KW
    elif use_tier == "artillery":
        aw, ah = _size_of(c, ARTILLERY, N)
        fill = int(ammo_fill if ammo_fill is not None else ARTILLERY_AMMO_FILL)
        ammo_t = ("artillery-shell", fill)
        perp_x, perp_y = (1, 0) if dir_to_target in (N, S) else (0, 1)
        stride = (aw + 2) if perp_x else (ah + 2)
        start_off = -((want_n - 1) * stride) // 2
        for i in range(want_n):
            cx = ax + perp_x * (start_off + i * stride)
            cy = ay + perp_y * (start_off + i * stride)
            spot = next(
                ((cx + dx, cy + dy) for dx in (0, -1, 1, -2, 2) for dy in (0, -1, 1, -2, 2)
                 if rect_ok(cx + dx, cy + dy, aw, ah)),
                None,
            )
            if spot is None:
                continue
            ae = _make_def(c, ARTILLERY, spot[0], spot[1], N, ammo=ammo_t, role="defense-killbox")
            turrets.append(ae)
            occupied.update(ae.tiles())
            bom[ARTILLERY] = bom.get(ARTILLERY, 0) + 1
            bom[ammo_t[0]] = bom.get(ammo_t[0], 0) + fill
    else:
        item = ammo_item(c)
        fill = int(ammo_fill if ammo_fill is not None else AMMO_FILL)
        ammo_t = (item, fill)
        # 高密 3 排紧贴机枪阵（2 格步距，零空隙集中火力压制毁灭者回血）
        cols = max(4, math.ceil(want_n / 3))
        rows = math.ceil(want_n / cols)
        dx_f, dy_f = DIRV[dir_to_target]
        # 行沿反射向向后排布，列沿垂直射向排布
        perp_x, perp_y = (1, 0) if dir_to_target in (N, S) else (0, 1)
        for r_i in range(rows):
            for c_i in range(cols):
                if len(turrets) >= want_n:
                    break
                px = ax + perp_x * (c_i - cols // 2) * 2 - dx_f * r_i * 2
                py = ay + perp_y * (c_i - cols // 2) * 2 - dy_f * r_i * 2
                if not rect_ok(px, py, 2, 2):
                    continue
                ge = _make_def(c, TURRET, px, py, N, ammo=ammo_t, role="defense-killbox")
                turrets.append(ge)
                occupied.update(ge.tiles())
                bom[TURRET] = bom.get(TURRET, 0) + 1
                bom[item] = bom.get(item, 0) + fill

    box_kb = (anchor_x - 16, anchor_y - 16, anchor_x + 16, anchor_y + 16)
    poles, pwarns = _wire_defense_power(
        c, [e for e in turrets if e.name in ELECTRIC_TURRETS], _site_poles(c, box_kb), grid, occupied, keep,
    )
    for p in poles:
        bom[p.name] = bom.get(p.name, 0) + 1
    ents = turrets + poles

    plan = Plan(id=pid, product="defense", rate=0.0, tiers={"turret": use_tier, "surface": "vulcanus", "mode": "demolisher"})
    if terr_note:
        plan.warnings.append(terr_note)
    if use_tier == "gun":
        plan.warnings.append("火山星毁灭者免疫火焰且激光抗性高，机枪杀伤阵推荐装穿甲/铀弹匣并把毁灭者引诱入射程")
    elif use_tier == "tesla":
        plan.warnings.append("毁灭者电抗仅 20% 且多体节吃链状电弧，特斯拉阵需备足瞬时供电（单塔 1 MW 待机 + 12 MJ 脉冲）")
    elif use_tier == "artillery":
        plan.warnings.append("重炮阵射程 224（盲区 32），建议配重炮瞄准遥控器集火同一毁灭者秒杀")
    tier_label = {"railgun": "电磁炮", "tesla": "特斯拉炮塔", "artillery": "重炮炮塔", "gun": "机枪炮塔"}[use_tier]
    tier_proto = {"railgun": RAILGUN, "tesla": TESLA, "artillery": ARTILLERY, "gun": TURRET}[use_tier]
    if ents:
        step = PlanStep(
            id="d1-killbox",
            kind="defense",
            title=f"火山星毁灭者火力阵 ({ax},{ay})：{len(turrets)} 座{tier_label}",
            params={
                "subtype": "demolisher_killbox",
                "site": list(box_kb),
                "turret_mode": use_tier,
                "turrets": [[e.x, e.y] for e in turrets],
                "walls": [],
                "ammo": list(turrets[0].ammo) if turrets and turrets[0].ammo else [ammo_item(c), AMMO_FILL],
                "entities": [e.model_dump() for e in ents],
            },
            bom=dict(sorted(bom.items())),
            power_kw=round(power_kw, 1),
            entities=len(ents),
        )
        step.warnings.extend(pwarns)
        plan.steps.append(step)
    else:
        plan.warnings.append(f"({ax},{ay}) 附近找不到可放置毁灭者火力阵的空地")
    plan.power_kw = round(power_kw, 1)
    return _attach_research_and_bom(c, plan, {tier_proto})


# ------------------------------------------------------------------ 福尔戈拉：避雷防护网

def _plan_fulgora_lightning(c: Commander, pid: str, dedupe: bool = True) -> Plan:
    """福尔戈拉全站避雷网：贪心集合覆盖铺设 lightning-collector / lightning-rod 并接入电网。"""
    from server.planning import Plan, PlanStep

    c = ensure_operations_context(c)
    has_coll = c.tech.recipe_enabled(LIGHTNING_COLLECTOR) and LIGHTNING_COLLECTOR in c.data.recipes
    attractor = LIGHTNING_COLLECTOR if has_coll else LIGHTNING_ROD
    base_range = LIGHTNING_COLLECTOR_RANGE if attractor == LIGHTNING_COLLECTOR else LIGHTNING_ROD_RANGE
    aw, ah = _size_of(c, attractor, N)

    cov_info: dict[str, Any] = {}
    try:
        cov_info = c.bridge.call("lightning_coverage", {"surface": c.s.surface}) or {}
    except Exception:  # noqa: BLE001
        cov_info = {}

    exist_attractors: list[tuple[float, float, float]] = []
    if dedupe:
        for a in lua_list(cov_info.get("attractors")):
            ax, ay = float(a["x"]), float(a["y"])
            ar = float(a.get("range") or (LIGHTNING_COLLECTOR_RANGE if a.get("name") == LIGHTNING_COLLECTOR else LIGHTNING_ROD_RANGE))
            exist_attractors.append((ax, ay, ar))
            if a.get("name") == attractor and ar > 0:
                base_range = ar
    eff_r = max(4.0, base_range - 1.0)

    def is_protected(pt: tuple[float, float], attrs: list[tuple[float, float, float]]) -> bool:
        return any(math.hypot(pt[0] - ax, pt[1] - ay) <= ar - 0.5 for ax, ay, ar in attrs)

    # 收集全部需避雷覆盖目标点（未覆盖实体 + 全站点包围盒采样 + AI 铁路车站）
    targets: list[tuple[float, float]] = []
    for u in lua_list(cov_info.get("uncovered")):
        if "x" in u and "y" in u:
            targets.append((float(u["x"]), float(u["y"])))

    all_sites = sites(c, scope="all")
    sample_step = max(6, int(eff_r * 0.6))
    for x0, y0, x1, y1, _ in all_sites:
        xs = list(range(int(math.floor(x0)), int(math.ceil(x1)) + 1, sample_step))
        if not xs or xs[-1] < math.ceil(x1):
            xs.append(int(math.ceil(x1)))
        ys = list(range(int(math.floor(y0)), int(math.ceil(y1)) + 1, sample_step))
        if not ys or ys[-1] < math.ceil(y1):
            ys.append(int(math.ceil(y1)))
        for sx in xs:
            for sy in ys:
                targets.append((float(sx), float(sy)))

    ctx = ensure_operations_context(c)
    for e in ctx.rail.built_entities():
        if e.name == "train-stop":
            targets.append(e.center())

    # 去除已受现有避雷设施保护的目标
    uncovered = [pt for pt in targets if not is_protected(pt, exist_attractors)]
    plan = Plan(id=pid, product="defense", rate=0.0, tiers={"attractor": attractor, "surface": "fulgora", "mode": "lightning"})
    if not targets:
        plan.warnings.append("福尔戈拉上未找到需要避雷保护的 AI 设施")
        return plan
    if not uncovered:
        plan.warnings.append(f"全部 AI 设施已被现有 {len(exist_attractors)} 座避雷装置 100% 覆盖，无需增设")
        return plan

    # 按空间聚类成片规划
    clusters: list[list[tuple[float, float]]] = []
    for pt in sorted(uncovered):
        for cl in clusters:
            if any(math.hypot(pt[0] - q[0], pt[1] - q[1]) <= SITE_GAP for q in cl):
                cl.append(pt)
                break
        else:
            clusters.append([pt])

    keep = _keepout(c)
    placed_attrs = list(exist_attractors)
    for ci, cl in enumerate(clusters):
        x0 = min(p[0] for p in cl)
        y0 = min(p[1] for p in cl)
        x1 = max(p[0] for p in cl)
        y1 = max(p[1] for p in cl)
        pad = int(math.ceil(eff_r)) + 6
        grid = c.scan_grid(int(math.floor(x0)) - pad, int(math.floor(y0)) - pad,
                           int(math.ceil(x1)) + pad + 1, int(math.ceil(y1)) + pad + 1)
        occupied: set[Tile] = set()
        anchors = _site_poles(c, (x0, y0, x1, y1))

        h_margin = ctx.s_margin()

        def bad(t: Tile) -> bool:
            return any(a <= t[0] < cc and b <= t[1] < d for a, b, cc, d in keep)

        def fits(px: int, py: int) -> bool:
            for dx in range(aw):
                for dy in range(ah):
                    t = (px + dx, py + dy)
                    if grid.at(t) not in OK_TILES or t in occupied or bad(t):
                        return False
                    if any(
                        grid.at((t[0] + ex, t[1] + ey)) == "H"
                        for ex in range(-h_margin, h_margin + 1)
                        for ey in range(-h_margin, h_margin + 1)
                    ):
                        return False
            return True

        rem = [p for p in cl if not is_protected(p, placed_attrs)]
        new_attrs: list[Entity] = []
        miss = 0
        # 贪心集合覆盖：每次找覆盖最多未保护点、且距锚点最近的空位
        cand_stride = max(2, int(eff_r // 5))
        while rem:
            p0 = rem[0]
            bx0, by0 = int(math.floor(p0[0] - eff_r)), int(math.floor(p0[1] - eff_r))
            bx1, by1 = int(math.ceil(p0[0] + eff_r)), int(math.ceil(p0[1] + eff_r))
            best: tuple[int, float, int, int] | None = None
            # 先粗采样再补 p0 附近精细点
            probe_pts = [(px, py) for py in range(by0, by1 + 1, cand_stride) for px in range(bx0, bx1 + 1, cand_stride)]
            p0x, p0y = int(round(p0[0])), int(round(p0[1]))
            for dy in range(-3, 4):
                for dx in range(-3, 4):
                    probe_pts.append((p0x + dx, p0y + dy))
            seen_probe: set[Tile] = set()
            for px, py in probe_pts:
                if (px, py) in seen_probe:
                    continue
                seen_probe.add((px, py))
                cx, cy = px + aw / 2.0, py + ah / 2.0
                if math.hypot(p0[0] - cx, p0[1] - cy) > eff_r:
                    continue
                if not fits(px, py):
                    continue
                cov = sum(1 for q in rem if math.hypot(q[0] - cx, q[1] - cy) <= eff_r)
                d_near = min((math.dist((cx, cy), q) for q in anchors), default=math.hypot(cx - p0[0], cy - p0[1]))
                sc = (-cov, d_near, px, py)
                if best is None or sc < best:
                    best = sc
            if best is None:
                miss += 1
                rem.pop(0)
                continue
            _, _, px, py = best
            ae = _make_def(c, attractor, px, py, N, role="defense-lightning")
            new_attrs.append(ae)
            occupied.update(ae.tiles())
            cx, cy = ae.center()
            placed_attrs.append((cx, cy, base_range))
            rem = [q for q in rem if math.hypot(q[0] - cx, q[1] - cy) > eff_r]

        if not new_attrs:
            continue
        poles, pwarns = _wire_defense_power(c, new_attrs, anchors, grid, occupied, keep)
        ents = new_attrs + poles
        bom: dict[str, int] = {}
        for e in ents:
            bom[e.name] = bom.get(e.name, 0) + 1
        step = PlanStep(
            id=f"d{ci + 1}-lightning",
            kind="defense",
            title=f"福尔戈拉避雷网 ({int(x0)},{int(y0)})–({int(x1)},{int(y1)})：{len(new_attrs)} 座 {attractor}"
                  + (f"、{len(poles)} 根电杆" if poles else ""),
            params={
                "subtype": "lightning",
                "site": [x0, y0, x1, y1],
                "attractor": attractor,
                "turrets": [],
                "walls": [],
                "entities": [e.model_dump() for e in ents],
            },
            bom=dict(sorted(bom.items())),
            power_kw=0.0,
            entities=len(ents),
        )
        if miss:
            step.warnings.append(f"{miss} 个未覆盖点附近找不到可放 {attractor} 的空地")
        step.warnings.extend(pwarns)
        plan.steps.append(step)

    if plan.steps:
        plan.warnings.append(
            f"福尔戈拉避雷网使用 {attractor}（保护半径 {base_range:.0f} 格）并接入电网发电，请确保本地配有充足蓄电池吸收雷电脉冲"
        )
    return _attach_research_and_bom(c, plan, {attractor})


# ------------------------------------------------------------------ 太空平台：小行星防线审计与布防

def _plan_platform_defense(c: Commander, pid: str, turret: str = "auto", dedupe: bool = True,
                           allow_explosive: bool = False) -> Plan:
    """太空平台小行星防线规划：在平台前端/侧翼空闲地基上布设对应航线档位的防小行星炮塔。"""
    from server.planning import Plan, PlanStep

    c = ensure_operations_context(c)
    if turret in ("auto", "gleba"):
        if c.tech.recipe_enabled(RAILGUN) and RAILGUN in c.data.recipes:
            tier_turrets = [RAILGUN, ROCKET, TURRET]
        elif c.tech.recipe_enabled(ROCKET) and ROCKET in c.data.recipes:
            tier_turrets = [ROCKET, TURRET]
        else:
            tier_turrets = [TURRET]
    elif turret == "railgun":
        tier_turrets = [RAILGUN]
    elif turret == "rocket":
        tier_turrets = [ROCKET]
    else:
        tier_turrets = [TURRET]

    exist = existing_turrets(c) if dedupe else []
    grid = c.scan_grid(-24, -28, 25, 21)
    occupied: set[Tile] = set()
    placed: list[Entity] = []
    bom: dict[str, int] = {}

    def fits_plat(px: int, py: int, w: int, h: int) -> bool:
        for dx in range(w):
            for dy in range(h):
                t = (px + dx, py + dy)
                if grid.at(t) != "." or t in occupied:
                    return False
        return True

    # 在北缘（平台航行前方 y=-22..-10）均匀尝试布设小行星防御炮塔
    slots_x = (-10, -5, 0, 5, 9)
    for idx, sx in enumerate(slots_x):
        tname = tier_turrets[idx % len(tier_turrets)]
        tw, th = _size_of(c, tname, N)
        spot = None
        for sy in range(-22, -8):
            if exist and any(math.hypot(sx + tw / 2 - ex, sy + th / 2 - ey) <= 8.0 for ex, ey in exist):
                break
            if fits_plat(sx, sy, tw, th):
                if tname == RAILGUN and not _railgun_lane_clear(grid, occupied, sx, sy, tw, th, N, depth=6):
                    continue
                spot = (sx, sy)
                break
        if spot is None:
            continue
        am = ammo_for_turret(c, tname, allow_explosive=allow_explosive)
        te = _make_def(c, tname, spot[0], spot[1], N, ammo=am, role="defense-platform")
        placed.append(te)
        occupied.update(te.tiles())
        bom[tname] = bom.get(tname, 0) + 1
        if am:
            bom[am[0]] = bom.get(am[0], 0) + am[1]

    plan = Plan(id=pid, product="defense", rate=0.0, tiers={"turret": "+".join(tier_turrets), "surface": "platform", "mode": "platform"})
    if placed:
        step = PlanStep(
            id="d1-platform",
            kind="defense",
            title=f"太空平台小行星防线：{len(placed)} 座炮塔（{' / '.join(tier_turrets)}）",
            params={
                "subtype": "platform",
                "site": [-24, -28, 25, 21],
                "turret_mode": "+".join(tier_turrets),
                "turrets": [[e.x, e.y] for e in placed],
                "walls": [],
                "entities": [e.model_dump() for e in placed],
            },
            bom=dict(sorted(bom.items())),
            power_kw=round(sum(RAILGUN_BUDGET_KW for e in placed if e.name == RAILGUN), 1),
            entities=len(placed),
        )
        plan.steps.append(step)
        plan.power_kw = step.power_kw
    else:
        plan.warnings.append("太空平台前端已有炮塔覆盖或暂无可用空闲地基（建议通过 plan_platform 使用带武装航行模板）")
    return _attach_research_and_bom(c, plan, set(tier_turrets))
