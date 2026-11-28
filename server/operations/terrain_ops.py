"""L7 地形运维服务（TerrainService / terrain_ops）：巡勘填海、悬崖爆破、阿奎罗两阶段铺地与计划地形步骤。"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from server.core.utils import CommandError, lua_list
from server.geometry.terrain_math import (
    BLOCK_CHARS,
    BOOM_ITEM,
    CONCRETE_ITEM,
    FILL_ITEM,
    FILL_MAX,
    FOUNDATION_ITEM,
    ICE_PLATFORM_ITEM,
    LIQUID_CHARS,
    LOOK_MAX,
    MARGIN,
    MELTABLE_CHARS,
    MERGE,
    RAIL_SUPPORT_LIQUID_CHARS,
    REFINED_CONCRETE_ITEM,
    SLOT_ROWS,
    SPACE_FOUNDATION_ITEM,
    SPAN_MAX,
    _TILE_LABELS,
    Span,
    Survey,
    agriculture_soil_for,
    cover_for_char,
    planet_terrain_plan,
)
from server.operations.base import OperationsContext, ensure_operations_context
from server.planning.models import BUS_KINDS, LANE_KINDS, module_layout
from server.rules.surface_ctx import canonical_planet, planet_profile
from server.world.plans import Plan, PlanStep


def gap_span(c: Any) -> int:
    """地下穿越段能跨的最大宽度：min(地下带跨度, 走廊电线杆导线 − 1.5)。"""
    ctx = ensure_operations_context(c)
    st = ctx.bus_state()
    if st is None:
        raise CommandError("还没建总线，先调用 init_main_bus")
    ug = ctx.data.underground_for(st.geom.belt)
    return min(ctx.data.undergrounds[ug].max_distance - 1, int(ctx.data.poles[st.pole].wire_distance - 1.5))


def _analyze(c: Any, grid: Any, a: int, b: int, y0: int, y1: int) -> Span:
    """障碍段 [a, b] 在车道带 + 走廊 [y0, y1) 里要填的液/冰格、要炸的悬崖，以及填不了、炸不掉的东西。"""
    ctx = ensure_operations_context(c)
    surface = ctx.surface
    prof = planet_profile(surface)
    sp = Span(a=a, b=b, tile_item=prof.fill_tile or FILL_ITEM, overlay_item=prof.overlay_tile)
    for yy in range(y0, y1):
        for xx in range(a, b + 1):
            ch = grid.at((xx, yy))
            if ch in LIQUID_CHARS:
                fill, ov = cover_for_char(ch, surface)
                sp.water.append((xx, yy))
                if fill:
                    sp.tile_item = fill
                    sp.fill_by_item.setdefault(fill, []).append((xx, yy))
                if ov:
                    sp.overlay_item = ov
            elif ch in MELTABLE_CHARS:
                sp.meltable.append((xx, yy))
                sp.overlay_item = sp.overlay_item or CONCRETE_ITEM
            elif ch == "H":
                sp.human = True
            elif ch == "X":
                sp.other.append((xx, yy))
    det = ctx.bridge.call("terrain_detail", {"area": [[a - 4, y0 - 4], [b + 5, y1 + 4]], "water": False,
                                             "surface": surface}) or {}
    boxes = []
    for cl in lua_list(det.get("cliffs")):
        bx0, by0, bx1, by1 = [float(v) for v in lua_list(cl["box"])]
        # 只炸压在车道带 / 走廊上的悬崖（框和 [a-1, b+1] × [y0, y1) 相交）
        tx0, tx1 = math.floor(bx0 + 0.01), math.ceil(bx1 - 0.01) - 1
        ty0, ty1 = math.floor(by0 + 0.01), math.ceil(by1 - 0.01) - 1
        if tx1 >= a - 1 and tx0 <= b + 1 and ty1 >= y0 and ty0 <= y1 - 1:
            sp.cliffs.append((float(cl["x"]), float(cl["y"])))
            boxes.append((bx0, by0, bx1, by1))

    def covered(xx: int, yy: int) -> bool:
        return any(math.floor(bx0 + 0.01) <= xx <= math.ceil(bx1 - 0.01) - 1
                   and math.floor(by0 + 0.01) <= yy <= math.ceil(by1 - 0.01) - 1 for bx0, by0, bx1, by1 in boxes)

    sp.other = [(xx, yy) for xx, yy in sp.other if not covered(xx, yy)]
    return sp


def survey(c: Any, extra_lanes: int, ext: int) -> Survey:
    """从总线末端往东预估要占的 ext 列，找宽度超过地下穿越跨度的障碍段。"""
    ctx = ensure_operations_context(c)
    st = ctx.bus_state()
    if st is None:
        raise CommandError("还没建总线，先调用 init_main_bus")
    g = st.geom
    span = gap_span(ctx)
    y0 = g.north_edge(len(st.lanes) + extra_lanes + 1) - 1
    y1 = g.slot_y
    xs = max(st.x0 + 2, st.end_x - 2 - span - MERGE)
    prof = planet_profile(ctx.surface)
    sv = Survey(rows=(y0, y1), x0=xs, x1=xs, span_max=span, surface=ctx.surface,
                tile_item=prof.fill_tile or FILL_ITEM, overlay_item=prof.overlay_tile)
    if ext <= 0:
        return sv
    need = ext + MARGIN + max(0, st.end_x - xs)
    x_lim = xs + LOOK_MAX
    grid = ctx.scan_grid(xs, y0, x_lim, y1 + SLOT_ROWS)
    blocked: list[int] = []
    usable = 0
    x = xs
    while x < x_lim:
        col = [grid.at((x, y)) for y in range(y0, y1)]
        if any(ch in BLOCK_CHARS for ch in col):
            blocked.append(x)
        elif not any(grid.at((x, y)) in BLOCK_CHARS for y in range(y1, y1 + SLOT_ROWS)):
            usable += 1
            if usable >= need:
                break
        x += 1
    sv.x1 = x
    spans: list[list[int]] = []
    for bx in blocked:
        if spans and bx <= spans[-1][1] + MERGE:
            spans[-1][1] = bx
        else:
            spans.append([bx, bx])
    have = {tuple(t) for t in st.gaps}
    for a, b in spans:
        if b - a + 1 <= span or (a, b) in have:
            continue
        sv.wide.append(_analyze(ctx, grid, a, b, y0, y1))
    return sv


def fill_now(
    c: Any,
    a: int,
    b: int,
    y0: int,
    y1: int,
    mode: str,
    *,
    running_plan: Plan | None = None,
    terrain_log: list[dict[str, Any]] | None = None,
) -> tuple[bool, str]:
    """放模块时总线东延撞上计划没预估到的宽段：材料科技研究了就当场改地形（支持全星球填海/地基/冰台+混凝土）。"""
    ctx = ensure_operations_context(c)
    grid = ctx.scan_grid(a, y0, a + SPAN_MAX + MERGE + 2, y1)
    land = 0
    for x in range(a, a + SPAN_MAX + MERGE + 2):
        if any(grid.at((x, y)) in BLOCK_CHARS for y in range(y0, y1)):
            b, land = x, 0
        else:
            land += 1
            if land > MERGE:
                break
    sp = _analyze(ctx, grid, a, b, y0, y1)
    prof = planet_profile(ctx.surface)
    sv = Survey(rows=(y0, y1), x0=a, x1=b + 1, span_max=gap_span(ctx), wide=[sp],
                surface=ctx.surface, tile_item=sp.tile_item or prof.fill_tile or FILL_ITEM,
                overlay_item=sp.overlay_item or prof.overlay_tile)
    why = sv.problem()
    if why:
        return False, why
    bom = sv.bom()
    items = sorted(bom)
    locked = [i for i in items if not ctx.tech.recipe_enabled(i)]
    path = ctx.tech.path_for_recipes(items)
    if locked:
        techs = path.techs or locked
        return False, (f"要{sv.text()}，{'、'.join(locked)} 还没解锁，先研究 "
                       f"{techs if len(techs) <= 4 else techs[:2] + ['…'] + techs[-2:]}（共 {len(techs)} 项）"
                       + (f"（前置有触发式科技 {path.triggers}，母星上研究不了）" if path.triggers else ""))
    if len(sp.fill_by_item) > 1:
        # 混合地形段（例：同段含 landfill + foundation）：按材料分批下发，避免覆盖第一种材料
        done_tiles = 0
        first = True
        for item_k, pts in sorted(sp.fill_by_item.items()):
            payload: dict[str, Any] = {
                "tiles": [list(t) for t in pts],
                "cliffs": [list(cl) for cl in sp.cliffs] if first else [],
                "mode": mode,
                "agent": ctx.s.agent_id,
                "surface": ctx.surface,
            }
            if item_k != FILL_ITEM:
                payload["tile_item"] = item_k
            if item_k == ICE_PLATFORM_ITEM and sp.overlay_item:
                payload["overlay_item"] = sp.overlay_item
            if first and sp.meltable:
                payload["overlay_item"] = sp.overlay_item or CONCRETE_ITEM
                payload["overlay_tiles"] = [list(t) for t in sp.meltable]
            out_i = ctx.bridge.call("terraform", payload) or {}
            done_tiles += int(out_i.get("tiles") or 0)
            first = False
        out: dict[str, Any] = {"tiles": done_tiles}
    else:
        payload = {
            "tiles": [list(t) for t in sp.water],
            "cliffs": [list(t) for t in sp.cliffs],
            "mode": mode,
            "agent": ctx.s.agent_id,
            "surface": ctx.surface,
        }
        if sp.tile_item != FILL_ITEM:
            payload["tile_item"] = sp.tile_item
        if sp.overlay_item:
            payload["overlay_item"] = sp.overlay_item
        if sp.meltable:
            payload["overlay_tiles"] = [list(t) for t in sp.meltable]
        out = ctx.bridge.call("terraform", payload) or {}
    if terrain_log is not None:
        terrain_log.append({
            "a": a, "b": b, "rows": [y0, y1], "water": len(sp.water), "meltable": len(sp.meltable),
            "cliffs": len(sp.cliffs), "tile_item": sp.tile_item, "overlay_item": sp.overlay_item,
            "mode": mode, "done": out.get("tiles"), "where": "place_module",
        })
    rec = f"x {a}..{b} {sv.text()}（{mode}）"
    if running_plan is not None:
        st = next((x for x in running_plan.steps if x.kind == "terrain"), None)
        if st is not None:
            st.note = (st.note + "；" if st.note else "") + "当场改 " + rec
        else:
            running_plan.warnings.append("放模块时当场改地形：" + rec)
    cap = ctx.capability_profile(build_mode=mode)
    if not cap.can_spawn_rolling_stock_directly:
        return False, f"x {a}..{b}：已下单改地形（{mode}，{sv.text()}），填完再执行计划"
    return True, ""


def pave_meltable_area(
    c: Any,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    mode: str | None = None,
    concrete_item: str = CONCRETE_ITEM,
) -> dict[str, Any]:
    """Aquilo 建地预处理：把框内的氨海/碎冰(`I`)铺 `ice-platform` + `concrete`，把可融化冰面(`M`)直接盖 `concrete`。"""
    if concrete_item == "stone-brick":
        raise ValueError("Aquilo 可融化冰面只能铺 concrete / refined-concrete，不能使用 stone-brick")
    ctx = ensure_operations_context(c)
    eff_mode = ctx.capability_profile(build_mode=mode).build_mode
    ctx.ensure_chunks(x0, y0, x1, y1)
    tiles: dict[tuple[int, int], str] = {}
    if (x1 - x0) * (y1 - y0) <= 65536:
        raw = ctx.bridge.call("scan_area", {"area": [[x0, y0], [x1, y1]], "surface": ctx.surface, "extended": True}) or {}
        rows = lua_list(raw.get("rows"))
        gx0 = int(raw.get("x0", x0))
        gy0 = int(raw.get("y0", y0))
        for dy, row in enumerate(rows):
            for dx, ch in enumerate(str(row)):
                if ch in LIQUID_CHARS or ch in MELTABLE_CHARS:
                    tiles[(gx0 + dx, gy0 + dy)] = ch
    else:
        # 超过 Mod scan_area 单次 65536 格上限时自动按 192×192 分块扫描拼装
        step = 192
        for ty in range(y0, y1, step):
            ey = min(y1, ty + step)
            for tx in range(x0, x1, step):
                ex = min(x1, tx + step)
                raw = ctx.bridge.call("scan_area", {"area": [[tx, ty], [ex, ey]], "surface": ctx.surface, "extended": True}) or {}
                gx0 = int(raw.get("x0", tx))
                gy0 = int(raw.get("y0", ty))
                for dy, row in enumerate(lua_list(raw.get("rows"))):
                    for dx, ch in enumerate(str(row)):
                        if ch in LIQUID_CHARS or ch in MELTABLE_CHARS:
                            tiles[(gx0 + dx, gy0 + dy)] = ch
    plan = planet_terrain_plan(ctx.surface, tiles, concrete_item=concrete_item)
    results = []
    for st in plan["stages"]:
        payload = {**st, "mode": eff_mode, "agent": ctx.s.agent_id, "surface": ctx.surface}
        results.append(ctx.bridge.call("terraform", payload) or {})
    return {"ok": True, "surface": ctx.surface, "bom": plan["bom"], "stages": len(plan["stages"]), "results": results}


def _plan_ext(ctx: OperationsContext, plan: Plan) -> tuple[int, int]:
    """这份计划的总线模块一共要占多宽、会加几条车道。"""
    st = ctx.bus_state()
    slot_gap = st.slot_gap if st is not None else 2
    ext = lanes = 0
    for s in plan.steps:
        if s.kind in BUS_KINDS and s.kind not in ctx.detached_kinds:
            try:
                w = module_layout(s.kind, s.params, ctx.data).size()[0]
            except Exception:  # noqa: BLE001 - 估不出来按常见宽度
                w = 12
            ext += w + slot_gap
        if s.kind in LANE_KINDS:
            lanes += 1
    return ext, lanes


def add_terrain_step(c: Any, plan: Plan) -> None:
    """规划完成后：沿总线东延的方向预估，有跨不过去的湖 / 岩浆 / 油海 / 冰面 / 悬崖带就在第一个总线模块前加一步改地形。"""
    ctx = ensure_operations_context(c)
    if ctx.bus_state() is None:
        return
    ext, lanes = _plan_ext(ctx, plan)
    if ext <= 0:
        return
    sv = survey(ctx, lanes, ext)
    if not sv.wide:
        return
    bom = sv.bom()
    step = PlanStep(
        id="terrain", kind="terrain", title=f"改地形：{sv.text()}", bom=bom,
        params={
            "rows": list(sv.rows),
            "spans": [[s.a, s.b] for s in sv.wide],
            "surface": sv.surface,
            "tile_item": sv.tile_item,
            **({"overlay_item": sv.overlay_item} if sv.overlay_item else {}),
        },
    )
    n = 1
    while any(s.id == step.id for s in plan.steps):
        n += 1
        step.id = f"terrain-{n}"
    why = sv.problem()
    if why:
        step.params["_problem"] = why
        plan.warnings.insert(0, f"总线往东跨不过去：{why}")
    else:
        mats = []
        for it, cnt in bom.items():
            if it == FILL_ITEM:
                mats.append(f"{cnt} 个填海材料（{cnt * 50} 石头）")
            elif it == BOOM_ITEM:
                mats.append(f"{cnt} 个悬崖炸药")
            else:
                mats.append(f"{cnt} 个 {_TILE_LABELS.get(it, it)}")
        hint = "（可以先 plan_production('landfill', …) 做填海材料）" if FILL_ITEM in bom else ""
        plan.warnings.insert(0, f"总线往东要过 {sv.text()}：计划先改地形，只填车道带和走廊（y {sv.rows[0]}..{sv.rows[1] - 1}），"
                                f"要 {'、'.join(mats)}；instant 直接改，虚影模式要把材料放进物流网，角色模式放进材料箱" + hint)
    path = ctx.tech.path_for_recipes(sorted(bom))
    stuck = [it for it in sorted(bom) if ctx.tech.path_for_recipes([it]).triggers]
    if stuck:
        trig = sorted({t for it in stuck for t in ctx.tech.path_for_recipes([it]).triggers})
        plan.warnings.insert(0, f"{'、'.join(stuck)} 的科技前置有触发式科技 {trig[:4]}{'…' if len(trig) > 4 else ''}"
                                "（要在别的星球上完成，母星上研究不了）：改地形这一步一直等研究，后面的总线模块也等着；"
                                "换总线原点，或者先手动开路")
        path = ctx.tech.path_for_recipes([it for it in sorted(bom) if it not in stuck])
        step.research = sorted(set(step.research) | set(stuck))
        step.status = "waiting_research"
    if path.techs:
        step.research = sorted(set(step.research) | set(path.techs))
        step.status = "waiting_research"
        rs = next((s for s in plan.steps if s.kind == "research"), None)
        if rs is None:
            plan.steps.insert(0, PlanStep(id="research-terrain", kind="research", title=f"研究 {' → '.join(path.techs)}",
                                          params={"techs": list(path.techs)}))
        else:
            have = list(rs.params.get("techs", []))
            rs.params["techs"] = have + [t for t in path.techs if t not in have]
            rs.title = f"研究 {' → '.join(rs.params['techs'])}"
        plan.research.techs += [t for t in path.techs if t not in plan.research.techs]
    if path.unknown:
        plan.warnings.insert(0, f"这些配方没有科技能解锁：{path.unknown}")
    idx = next((i for i, s in enumerate(plan.steps) if s.kind in BUS_KINDS and s.kind not in ctx.detached_kinds
                and s.status not in ("done", "submitted", "skipped")), len(plan.steps))
    plan.steps.insert(idx, step)
    for s in plan.steps[idx + 1:]:
        if s.kind in BUS_KINDS and s.kind not in ctx.detached_kinds and step.id not in s.needs:
            s.needs.append(step.id)
    for k, v in bom.items():
        plan.bom[k] = plan.bom.get(k, 0) + v
    plan.bom = dict(sorted(plan.bom.items()))


def exec_terrain(c: Any, step: PlanStep, build_mode: str | None) -> dict[str, Any]:
    """改地形步骤本身不动地形：走到这一步说明材料科技已经研究好，真正的改地形在放模块撞上宽段时按需做（fill_now）。"""
    ctx = ensure_operations_context(c)
    locked = [it for it in step.bom if not ctx.tech.recipe_enabled(it)]
    if locked:
        return {"ok": False, "reason": f"{'、'.join(locked)} 还没解锁"}
    step.status = "done"
    est = "、".join(f"{k} {v}" for k, v in step.bom.items())
    step.note = f"按需改地形：总线东延真撞上宽段时当场填 / 炸，只改那一段车道带和走廊（规划预估 {est}）"
    if step.params.get("_problem"):
        step.note += f"；规划时预估跨不过去：{step.params['_problem']}"
    return {"ok": True, "reason": step.note, "dirty": True}
