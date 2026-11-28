"""统一防御规划与施工分发入口（plan_defense / exec_defense）。"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from server.operations.base import ensure_operations_context
from server.operations.defense.flamethrower import _connect_flamer_oil
from server.operations.defense.hazards import _plan_fulgora_lightning, _plan_platform_defense, plan_demolisher_killbox
from server.operations.defense.perimeter import _site_poles, build_site_defense
from server.operations.defense.specs import (
    ALL_TURRETS,
    AMMO_FILL,
    ARTILLERY,
    FLAMER,
    GATE,
    HEAT_PIPE,
    HEATING_TOWER,
    LASER,
    LASER_BUDGET_KW,
    LIGHTNING_COLLECTOR,
    LIGHTNING_ROD,
    RADAR,
    RADAR_KW,
    RAILGUN,
    RAILGUN_BUDGET_KW,
    ROCKET,
    TESLA,
    TESLA_BUDGET_KW,
    THREAT_R,
    TURRET,
    WALL,
    _attach_research_and_bom,
    _default_spacing,
    ammo_item,
    check_demolisher_overlap,
    existing_artillery,
    existing_flamers,
    existing_turrets,
    nearest_nest,
    resolve_turret_mode,
    sites,
    step_entities,
    surface_kind,
)
from server.operations.defense.thermal import _plan_aquilo_thermal
from server.rules.gamedata import lua_list
from server.geometry.templates.base import Entity

if TYPE_CHECKING:  # pragma: no cover
    from server.operations.base import OperationsContext as Commander
    from server.planning import Plan


def plan_defense(
    c: Commander,
    pid: str,
    threat_r: float = THREAT_R,
    spacing: int | None = None,
    ammo_fill: int = AMMO_FILL,
    walls: bool = False,
    turret: str | None = None,
    wall_layers: int = 1,
    gates: bool = True,
    radar: bool | None = None,
    flamethrower: bool = False,
    dedupe: bool = True,
    *,
    artillery: bool = False,
    mode: str | None = None,
    allow_explosive: bool = False,
) -> Plan:
    """规划全行星防御（surface 自动分发）：
    - fulgora / mode='lightning'：全站避雷网；
    - aquilo / mode='thermal'：全站加热塔 + 热管防冻网；
    - platform / mode='platform'：太空平台小行星防线；
    - vulcanus / mode='demolisher'：毁灭者领地告警与杀伤阵提示；
    - gleba：孢子云场地，默认禁石墙（防踩踏者踩碎）、默认雷达、优先特斯拉 + 火箭；
    - nauvis：机枪/激光/混合/特斯拉/火焰/重炮 + 连续石墙与闸门 + 雷达。
    """
    from server.planning import Plan, PlanStep

    c = ensure_operations_context(c)
    sk = surface_kind(c)
    eff_mode = mode
    if eff_mode is None:
        if sk == "fulgora":
            eff_mode = "lightning"
        elif sk == "aquilo":
            eff_mode = "thermal"
        elif sk == "platform":
            eff_mode = "platform"

    if eff_mode == "lightning":
        return _plan_fulgora_lightning(c, pid, dedupe=dedupe)
    if eff_mode == "thermal":
        return _plan_aquilo_thermal(c, pid, dedupe=dedupe)
    if eff_mode == "platform":
        return _plan_platform_defense(c, pid, turret=(turret or "auto"), dedupe=dedupe, allow_explosive=allow_explosive)

    # 确定炮塔模式与地表默认参数（母星完全保持默认 gun + radar=False，向后兼容全部历史测试）
    if turret is None:
        raw_turret = "gleba" if sk == "gleba" else ("auto" if sk == "vulcanus" else "gun")
    else:
        raw_turret = turret
    tmode = resolve_turret_mode(c, raw_turret, surface=sk)
    is_gleba = (sk == "gleba" or tmode == "gleba")
    use_radar = (True if is_gleba else False) if radar is None else bool(radar)
    use_walls = bool(walls)

    step_spacing = int(spacing if spacing is not None else _default_spacing(tmode))
    item = ammo_item(c)
    plan = Plan(id=pid, product="defense", rate=0.0, tiers={"turret": tmode, **({"surface": sk} if sk != "nauvis" else {})})

    if is_gleba and use_walls:
        use_walls = False
        plan.warnings.append("格莱巴踩踏者（Stomper）可直接跨过并踩碎石墙，已自动禁用石墙（改用特斯拉+火箭炮塔拦截）")
    if is_gleba and tmode == "gleba":
        has_tesla = c.tech.recipe_enabled(TESLA) and TESLA in c.data.recipes
        has_rocket = c.tech.recipe_enabled(ROCKET) and ROCKET in c.data.recipes
        if not has_tesla and not has_rocket:
            plan.warnings.append("格莱巴尚未解锁 tesla-turret / rocket-turret，暂以常规炮塔兜底，建议尽快研究特斯拉与火箭炮塔")

    found = sites(c)
    if not found:
        plan.warnings.append("没有找到 AI 建的产线（采矿机、锅炉、熔炉、组装机、农业塔）")

    # 火山星：检测 AI 场地是否落入活跃毁灭者领地（不依赖虫巢）
    if sk == "vulcanus" or eff_mode == "demolisher":
        vulc_hits: list[tuple[tuple[float, float, float, float], list[dict[str, Any]]]] = []
        for x0, y0, x1, y1, _ in found:
            hits = check_demolisher_overlap(c, (x0, y0, x1, y1))
            if hits:
                vulc_hits.append(((x0, y0, x1, y1), hits))
                names = sorted({d.get("name", "demolisher") for t in hits for d in lua_list(t.get("demolishers"))})
                plan.warnings.append(
                    f"警告：火山星场地 ({int(x0)},{int(y0)})–({int(x1)},{int(y1)}) 落入毁灭者领地（{', '.join(names) or 'demolisher'}）！"
                    "切勿在领地内继续扩建，请调用 plan_demolisher_killbox 在边界外建电磁炮/高密机枪阵清除"
                )
        if eff_mode == "demolisher" and vulc_hits:
            (x0, y0, x1, y1), _ = vulc_hits[0]
            return plan_demolisher_killbox(c, pid, ((x0 + x1) / 2, (y0 + y1) / 2), tier=("railgun" if tmode == "railgun" else "auto"))
        if sk == "vulcanus" and not vulc_hits:
            plan.warnings.append("火山星所有 AI 场地均在安全区内，未侵入活跃毁灭者领地；火山星无虫巢无需常规围墙防线")
            return plan

    exist = existing_turrets(c) if dedupe else []
    exist_flam = existing_flamers(c) if dedupe else []
    exist_art = existing_artillery(c) if (dedupe and artillery) else []
    skipped = 0
    total_covered = 0
    total_power_kw = 0.0
    need_recipes: set[str] = set()

    for i, box in enumerate(found):
        x0, y0, x1, y1, n = box
        nest = nearest_nest(c, (x0, y0, x1, y1), threat_r)
        if nest is None:
            skipped += 1
            continue
        clear = float(getattr(c.s, "nest_clear", 0) or 0)
        if nest[0] < clear:
            tier, facing, fill = "整圈", None, ammo_fill
        else:
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            vx, vy = nest[2][0] - cx, nest[2][1] - cy
            norm = math.hypot(vx, vy) or 1.0
            tier, facing, fill = "朝虫巢一侧", (vx / norm, vy / norm), max(10, ammo_fill // 2)

        built = build_site_defense(
            c, (x0, y0, x1, y1), spacing=step_spacing, walls=use_walls, facing=facing,
            turret_mode=tmode, wall_layers=wall_layers, gates=gates, radar=use_radar,
            flamethrower=flamethrower, artillery=artillery, nest_pos=nest[2],
            existing=exist, exist_flamers=exist_flam, exist_artillery=exist_art,
            ammo=(item, fill), allow_explosive=allow_explosive,
        )
        ents: list[Entity] = built["entities"]
        total_covered += int(built["covered"])
        if not ents and built["covered"] > 0:
            continue

        bom: dict[str, int] = {}
        counts: dict[str, int] = {k: 0 for k in ALL_TURRETS}
        for e in ents:
            bom[e.name] = bom.get(e.name, 0) + 1
            if e.name in counts:
                counts[e.name] += 1
            if e.ammo:
                bom[e.ammo[0]] = bom.get(e.ammo[0], 0) + int(e.ammo[1])

        step_kw = (
            counts[LASER] * LASER_BUDGET_KW
            + counts[TESLA] * TESLA_BUDGET_KW
            + counts[RAILGUN] * RAILGUN_BUDGET_KW
            + len(built["radars"]) * RADAR_KW
        )
        total_power_kw += step_kw

        parts = []
        if counts[TURRET]:
            parts.append(f"{counts[TURRET]} 座机枪炮塔(各 {fill} {item})")
        if counts[LASER]:
            parts.append(f"{counts[LASER]} 座激光炮塔")
        if counts[TESLA]:
            parts.append(f"{counts[TESLA]} 座特斯拉炮塔")
        if counts[ROCKET]:
            r_ammo = "explosive-rocket" if allow_explosive else "rocket"
            parts.append(f"{counts[ROCKET]} 座火箭炮塔({r_ammo})")
        if counts[RAILGUN]:
            parts.append(f"{counts[RAILGUN]} 座电磁炮塔")
        if counts[FLAMER]:
            parts.append(f"{counts[FLAMER]} 座火焰炮塔")
        if counts[ARTILLERY]:
            parts.append(f"{counts[ARTILLERY]} 座远程重炮")
        if built["walls"]:
            parts.append(f"{len(built['walls'])} 格石墙")
        if built["gates"]:
            parts.append(f"{len(built['gates'])} 格闸门")
        if built["radars"]:
            parts.append(f"{len(built['radars'])} 座雷达")
        if built["poles"]:
            parts.append(f"{len(built['poles'])} 根电杆")

        tur_coords = [[e.x, e.y] for e in built["turrets"]]
        wall_coords = [[e.x, e.y] for e in built["walls"]]
        step = PlanStep(
            id=f"d{i + 1}-site",
            kind="defense",
            title=f"场地 ({int(x0)},{int(y0)})–({int(x1)},{int(y1)}) {n} 座建筑，最近虫巢 {nest[0]:.0f} 格，"
                  f"{tier}：{'、'.join(parts) or '已覆盖'}",
            params={
                "site": [x0, y0, x1, y1],
                "turrets": tur_coords,
                "walls": wall_coords,
                "ammo": [item, fill],
                "nest": round(nest[0]),
                "tier": tier,
                "turret_mode": tmode,
                "entities": [e.model_dump() for e in ents],
                **({"flamer_port": built["flamer_port"]} if built["flamer_port"] else {}),
            },
            bom=dict(sorted(bom.items())),
            power_kw=round(step_kw, 1),
            entities=len(ents),
        )
        if built["miss"]:
            step.warnings.append(f"周长上 {built['miss']} 个点附近找不到空位（贴着建筑、总线预留区或水），那一段没有炮塔")
        step.warnings.extend(built["warnings"])
        plan.steps.append(step)
        for e in built["turrets"]:
            exist.append(e.center())
        for e in built["flamers"]:
            exist_flam.append(e.center())
        for e in built["artillery"]:
            exist_art.append(e.center())

    if skipped:
        plan.warnings.append(f"{skipped} 片场地 {threat_r:.0f} 格内没有虫巢，没设防（虫子扩张过来后再规划一次）")
    if total_covered and not plan.steps:
        plan.warnings.append(f"全部受威胁场地均已被现有 {len(exist)} 座 AI 炮塔覆盖（跳过 {total_covered} 处重复点），无需重复设防")

    if tmode in ("gun", "mixed"):
        need_recipes.add(TURRET)
    if tmode in ("laser", "mixed"):
        need_recipes.add(LASER)
    if tmode == "tesla":
        need_recipes.add(TESLA)
    if tmode == "rocket":
        need_recipes.add(ROCKET)
    if tmode == "railgun":
        need_recipes.add(RAILGUN)
    if flamethrower:
        need_recipes.add(FLAMER)
    if artillery:
        need_recipes.add(ARTILLERY)
    if use_walls:
        need_recipes.add(WALL)
    if use_radar:
        need_recipes.add(RADAR)

    plan.power_kw = round(total_power_kw, 1)
    _attach_research_and_bom(c, plan, need_recipes)

    if plan.steps:
        msg = []
        if plan.bom.get(TURRET):
            msg.append(f"机枪炮塔各装 {ammo_fill} 个 {item}，少于 10 个会推 turret_low_ammo 事件")
        if plan.bom.get(LASER):
            msg.append(f"激光炮塔 {plan.bom[LASER]} 座（待机 + 实战预算约 {total_power_kw / 1000:.2f} MW）")
        if plan.bom.get(TESLA):
            msg.append(f"特斯拉炮塔 {plan.bom[TESLA]} 座（高脉冲用电，预算约 {plan.bom[TESLA] * TESLA_BUDGET_KW / 1000:.1f} MW）")
        if plan.bom.get(ROCKET):
            msg.append(f"火箭炮塔 {plan.bom[ROCKET]} 座（默认装普通 rocket 防友伤）")
        if plan.bom.get(RAILGUN):
            msg.append(f"电磁炮塔 {plan.bom[RAILGUN]} 座（需通电并装填 railgun-ammo）")
        if plan.bom.get(ARTILLERY):
            msg.append(f"远程重炮 {plan.bom[ARTILLERY]} 座（开火会激怒周边虫巢，请确保周边防线齐备）")
        if plan.bom.get(FLAMER):
            msg.append(f"火焰炮塔 {plan.bom[FLAMER]} 座，施工时自动尝试接入轻油/重油/原油管网")
        if msg:
            plan.warnings.append("；".join(msg) + "；用 maintain_defense / resupply_turrets 补弹、升级弹匣、维修与补建")
    return plan


def exec_defense(c: Any, step: Any, build_mode: str | None) -> dict[str, Any]:
    ctx = ensure_operations_context(c)
    cap = ctx.capability_profile(build_mode=build_mode)
    mode = cap.build_mode
    ents = step_entities(ctx, step)
    if not ents:
        step.status = "done"
        step.note = "没有放得下的位置"
        return {"ok": True, "reason": step.note}
    sub = ctx.bridge.call("build", {"entities": ctx.to_specs(ents), "mode": mode, "label": step.id, "atomic": False,
                                    "surface": ctx.surface}) or {}
    if not sub.get("accepted"):
        return {"ok": False, "reason": f"游戏拒绝施工：{sub.get('reason')}"}
    if not cap.requires_walkable_corridor and sub.get("job") is not None:
        ctx.wait_job(int(sub["job"]))
    pre = sub.get("preflight") or {}
    conflict_n = int(pre.get("conflict", 0))
    # 将成功落地的防御实体原子写入 L3 AssetLedger（若有局部冲突则剔除冲突格实体再登记）
    conflict_tiles = {
        (math.floor(float(cf["x"])), math.floor(float(cf["y"])))
        for cf in lua_list(sub.get("conflicts"))
        if isinstance(cf, dict) and "x" in cf and "y" in cf
    }
    placed_ents = [e for e in ents if not (set(e.tiles()) & conflict_tiles)] if conflict_tiles else list(ents)
    if placed_ents and (conflict_n == 0 or conflict_tiles):
        ctx.commit_assets(placed_ents, description=f"defense:{step.id}", module_id=step.id)
    flamer_note = ""
    last_job = sub.get("job")
    fport = step.params.get("flamer_port")
    if isinstance(fport, dict) and fport.get("at"):
        anchors = [(e.x, e.y) for e in ents if e.name in ctx.data.poles] or _site_poles(ctx, tuple(step.params["site"]))
        flamer_note, last_job = _connect_flamer_oil(ctx, step, ents, anchors, mode, last_job)

    step.status = "submitted"
    step.job = last_job
    subtype = step.params.get("subtype")
    if subtype == "lightning":
        n_attr = sum(1 for e in ents if e.name in (LIGHTNING_ROD, LIGHTNING_COLLECTOR))
        n_pole = sum(1 for e in ents if e.name in ctx.data.poles)
        step.note = f"避雷装置 {n_attr} 座、电杆 {n_pole} 根；冲突跳过 {conflict_n} 个"
    elif subtype == "thermal":
        n_ht = sum(1 for e in ents if e.name == HEATING_TOWER)
        n_hp = sum(1 for e in ents if e.name == HEAT_PIPE)
        step.note = f"加热塔 {n_ht} 座、热管 {n_hp} 格；冲突跳过 {conflict_n} 个"
    elif subtype == "demolisher_killbox":
        n_tur = sum(1 for e in ents if e.name in ALL_TURRETS)
        step.note = f"毁灭者火力阵：炮塔 {n_tur} 座；冲突跳过 {conflict_n} 个"
    else:
        n_tur = sum(1 for e in ents if e.name in ALL_TURRETS)
        n_wall = sum(1 for e in ents if e.name in (WALL, GATE))
        step.note = f"炮塔 {n_tur} 座、墙/闸门 {n_wall} 格；冲突跳过 {conflict_n} 个{flamer_note}"
    return {"ok": True, "job": step.job, "reason": step.note, "missing": sub.get("missing") or None}
