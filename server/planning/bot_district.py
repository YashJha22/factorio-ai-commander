"""无人机集群生产规划器（Stage 2）：`auto|bus|bot` 物流模式决策、Bot 商业街规划与 Bot 单元生产规划。

核心职责：
1. `should_use_bot_cell(product, rate, ctx, data)` / `explain_logistics_choice(...)`：
   - 实现 `logistics="auto"|"bus"|"bot"` 决策规则；
   - 大宗基础件（矿/板/钢/砖/绿板/铜线/齿轮/塑料/硫磺）始终留给主总线或铁路；
   - 解锁 `logistic-system` 后，对高输入复杂度（≥4 固体原料）、低速后期终端品、Fulgora 废料高阶链、
     Gleba 易腐配方及商业街物资自动选用 `bot_cell`。
2. `plan_mall(ctx, data, tier="mid", ...)`：
   - 生成四档全自动 Bot 商业街可执行 `BotPlan`（缺科技检查、电力核对、凸形蜂窝网检查、BOM 与 `Layout`）。
3. `plan_bot_production(ctx, data, product, rate, ...)`：
   - 生成单项产物的 `bot_cell` 可执行 `BotPlan`（含科技、电力、现有/新建凸形指令网覆盖检查、BOM 与 `Layout`）。
"""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, Field

from server.rules.gamedata import BEACON, BEACON_SLOTS, GameData
from server.planning.models import PLATFORM_ONLY, PlanContext, PlanError, _bom, _power_kw, recipe_for
from server.geometry.routers.robonet_geom import (
    RobonetGridResult,
    build_robonet_grid,
    build_swarm_feeder,
    covers,
)
from server.rules.surface_ctx import canonical_planet, planet_profile
from server.rules.tech import ResearchPath
from server.core.utils import CommandError
from server.world import DistrictLease, ExternalPort, WorldStore, WorldTransaction
from server.geometry.templates.base import LOGISTIC_CHESTS, Entity, Layout, Tile
from server.geometry.templates.bot_cell import (
    ALL_MALL_ITEMS,
    KNOWN_PERISHABLES,
    MALL_TIERS,
    BotCellError,
    BotCellSpec,
    BotMallSpec,
    build_bot_cell,
    build_bot_mall,
    pick_bot_machine,
)
from server.geometry.templates.platform import ROBOPORT

# 大宗基础物料与高吞吐基础中间品：auto 模式下永远留给主总线或铁路
BULK_BUS_ITEMS: frozenset[str] = frozenset({
    "iron-ore",
    "copper-ore",
    "coal",
    "stone",
    "uranium-ore",
    "calcite",
    "tungsten-ore",
    "iron-plate",
    "copper-plate",
    "steel-plate",
    "stone-brick",
    "iron-gear-wheel",
    "copper-cable",
    "iron-stick",
    "electronic-circuit",
    "plastic-bar",
    "sulfur",
    "solid-fuel",
    "holmium-plate",
    "tungsten-plate",
    "lithium-plate",
})

# 低速后期终端品 / 高价值装备与特种建筑：auto 模式下优先走 bot_cell
ENDGAME_BOT_ITEMS: frozenset[str] = frozenset({
    "speed-module",
    "speed-module-2",
    "speed-module-3",
    "productivity-module",
    "productivity-module-2",
    "productivity-module-3",
    "efficiency-module",
    "efficiency-module-2",
    "efficiency-module-3",
    "quality-module",
    "quality-module-2",
    "quality-module-3",
    "beacon",
    "roboport",
    "logistic-robot",
    "construction-robot",
    "flying-robot-frame",
    "rocket-silo",
    "satellite",
    "nuclear-reactor",
    "heat-exchanger",
    "steam-turbine",
    "centrifuge",
    "spidertron",
    "space-platform-starter-pack",
    "space-platform-foundation",
    "cargo-landing-pad",
    "cargo-bay",
    "thruster",
    "asteroid-collector",
    "crusher",
    "electromagnetic-plant",
    "cryogenic-plant",
    "recycler",
    "biolab",
    "fusion-reactor",
    "fusion-generator",
    "heating-tower",
    "rocket-turret",
    "railgun-turret",
    "lightning-rod",
    "rail-ramp",
    "rail-support",
    "promethium-science-pack",
})


class BotPlan(BaseModel):
    """结构化可执行的 Bot 产线 / 商业街规划结果。"""

    kind: Literal["bot_mall", "bot_cell"]
    title: str
    surface: str = "nauvis"
    product: str = ""
    tier: str | None = None
    rate: float = 0.0
    ready: bool = True
    missing_techs: list[str] = Field(default_factory=list)
    research: ResearchPath = Field(default_factory=ResearchPath)
    power_kw: float = 0.0
    power_ok: bool = True
    power_shortfall_kw: float = 0.0
    robonet_covered: bool = False
    robonet_convex: bool = True
    robonet: RobonetGridResult | None = None
    layout: Layout = Field(default_factory=Layout)
    feeder_layout: Layout | None = None
    bom: dict[str, int] = Field(default_factory=dict)
    steps: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    reason: str = ""

    def brief(self) -> dict[str, Any]:
        """给大模型 / MCP 返回的精简摘要。"""
        return {
            "kind": self.kind,
            "title": self.title,
            "surface": self.surface,
            "product": self.product,
            "tier": self.tier,
            "rate": self.rate,
            "ready": self.ready,
            "missing_techs": self.missing_techs,
            "power_mw": round(self.power_kw / 1000.0, 2),
            "power_ok": self.power_ok,
            "power_shortfall_kw": round(self.power_shortfall_kw, 1),
            "robonet_covered": self.robonet_covered,
            "robonet_convex": self.robonet_convex,
            "entities": len(self.layout.entities),
            "size": list(self.layout.size()),
            "steps": [
                {"id": s["id"], "kind": s["kind"], "title": s["title"], "status": s.get("status", "pending")}
                for s in self.steps
            ],
            "bom": self.bom,
            "warnings": self.warnings[:8],
            "reason": self.reason,
        }


def _has_logistic_system(ctx: PlanContext) -> bool:
    return ctx.tech.researched("logistic-system") or ctx.tech.recipe_enabled("requester-chest")


def explain_logistics_choice(
    product: str,
    rate: float,
    ctx: PlanContext,
    data: GameData | None = None,
    *,
    logistics: str | None = None,
) -> tuple[bool, str]:
    """根据 `logistics="auto"|"bus"|"bot"` 决策是否使用 `bot_cell`，并返回原因说明。"""
    data = data or ctx.data
    raw_mode = logistics if logistics is not None else getattr(ctx, "logistics", "auto")
    mode = str(raw_mode or "auto").strip().lower()
    if mode not in ("auto", "bus", "bot"):
        raise ValueError(f"logistics 只能是 auto / bus / bot，不是 {mode!r}")
    if mode == "bus":
        return False, "logistics='bus' 强制走总线/铁路"
    if rate <= 0:
        return False, f"目标产率 {rate:g}/s 必须大于 0"

    planet = canonical_planet(ctx.surface)
    if product in PLATFORM_ONLY and planet != "space-platform":
        return False, f"{product} 仅能在太空平台零重力下制造，无法在 {ctx.surface} 使用 bot_cell"

    rname = recipe_for(product, data, surface=ctx.surface)
    r = data.recipes.get(rname) if rname else None
    if r is None:
        return False, f"{product} 没有可合成配方（原矿/流体走总线或管线）"

    has_fluid = any(a.type == "fluid" for a in (*r.ingredients, *r.products))
    so_in = [a for a in r.ingredients if a.type == "item"]
    so_out = [a for a in r.products if a.type == "item"]
    if has_fluid:
        return False, f"{product} 配方含流体，需走流体/SA 管道模板"
    if not (1 <= len(so_in) <= 8) or not so_out:
        return False, f"{product} 固体原料数 {len(so_in)} 不在 bot_cell 支持范围（1~8）"

    if mode == "bot":
        return True, "logistics='bot' 显式启用无人机模块化单元"

    # auto 模式
    if not _has_logistic_system(ctx):
        return False, "尚未解锁 logistic-system（蓝箱科技），自动回退总线"

    if product in BULK_BUS_ITEMS or "smelting" in r.categories:
        return False, f"{product} 属于大宗基础件/冶炼件，保持走主总线或铁路"

    is_perish = (
        ("organic" in r.categories)
        or any(
            (a.name in KNOWN_PERISHABLES)
            or ((it := data.items.get(a.name)) is not None and it.spoil_ticks > 0)
            for a in (*r.ingredients, *r.products)
            if a.type == "item"
        )
    )
    if is_perish or (planet == "gleba" and rate <= 10.0):
        return True, f"{product} 属于 Gleba/易腐配方，bot_cell 蓝箱请求+清腐臂可防传送带腐败堵塞"

    if planet == "fulgora":
        return True, f"Fulgora 孤岛废料链多副产且地块紧凑，{product} 自动选用 bot_cell"

    if rate >= 15.0:
        return False, f"{product} 产率 {rate:g}/s 属于大宗高吞吐，走总线/铁路更高效"

    if len(so_in) >= 4:
        return True, f"{product} 需要 {len(so_in)} 种固体原料（≥4），bot_cell 比多带编织更紧凑"

    if product in ALL_MALL_ITEMS and rate <= 5.0:
        return True, f"{product} 属于商业街基建物资（{rate:g}/s），自动选用 bot_cell 无线限产"

    if rate <= 1.0 and (product in ENDGAME_BOT_ITEMS or len(so_in) >= 3):
        return True, f"{product} 属于低速后期/多料终端品（{rate:g}/s，{len(so_in)} 种原料），自动选用 bot_cell"

    return False, f"{product}（{rate:g}/s，{len(so_in)} 种原料）保持走主总线产线"


def should_use_bot_cell(
    product: str,
    rate: float,
    ctx: PlanContext,
    data: GameData | None = None,
    *,
    logistics: str | None = None,
) -> bool:
    """判断给定产物/产率是否应走 `bot_cell`（支持 `logistics="auto"|"bus"|"bot"`）。"""
    use_bot, _ = explain_logistics_choice(product, rate, ctx, data, logistics=logistics)
    return use_bot


# ---------------------------------------------------------------------------
# 内部辅助：选杆/选机、科技检查、电力核对、凸形蜂窝网覆盖检查
# ---------------------------------------------------------------------------


def _best_bot_pole(ctx: PlanContext, data: GameData, preferred: str | None = None) -> str:
    if preferred is not None:
        return preferred
    for cand in ("substation", "medium-electric-pole", "small-electric-pole"):
        if cand in data.poles and ctx.tech.entity_enabled(cand, data):
            return cand
    return "medium-electric-pole" if "medium-electric-pole" in data.poles else ctx.tech.best("pole", data)


def _best_bot_inserter(ctx: PlanContext, data: GameData, preferred: str | None = None) -> str:
    if preferred is not None:
        return preferred
    for cand in ("bulk-inserter", "fast-inserter", "inserter"):
        if (data.inserter_of(cand) is not None) and ctx.tech.entity_enabled(cand, data):
            return cand
    return ctx.tech.best("inserter", data)


def _best_bot_machine(
    recipe: str,
    ctx: PlanContext,
    data: GameData,
    preferred: str | None = None,
    *,
    require_beacon: bool = False,
) -> str:
    if preferred is not None:
        return pick_bot_machine(recipe, data, preferred, require_beacon=require_beacon)
    r = data.recipes.get(recipe)
    if r is None:
        raise PlanError(f"没有配方 {recipe}")
    rcats = set(r.categories)

    # SA 专属配方或显式启用 SA 机器时优先挑兼容 SA 特种厂
    sa_order = ("electromagnetic-plant", "biochamber", "foundry", "cryogenic-plant")
    asm_order = ("assembling-machine-3", "assembling-machine-2", "assembling-machine-1")
    if ctx.use_sa_machines:
        cands = sa_order + asm_order
    else:
        cands = asm_order + sa_order

    for cand in cands:
        m = data.machine_of(cand)
        if m is None:
            continue
        if require_beacon and not data.can_beacon(cand):
            continue
        if rcats and m.categories and not (rcats & set(m.categories)):
            continue
        if ctx.tech.entity_enabled(cand, data):
            return cand

    # 无已解锁候选时挑最佳档位（缺科技会记进 missing_techs）
    return pick_bot_machine(recipe, data, None, require_beacon=require_beacon)


def _collect_research(
    ctx: PlanContext,
    data: GameData,
    layouts: list[Layout],
    extra_techs: list[str] | None = None,
) -> ResearchPath:
    need_recipes: set[str] = set()
    for lay in layouts:
        for e in lay.entities:
            if e.recipe:
                need_recipes.add(e.recipe)
            need_recipes.add(e.name)
            for m in e.modules or []:
                need_recipes.add(m)
            for it in (e.req or {}):
                if it in ("logistic-robot", "construction-robot"):
                    need_recipes.add(it)
    filtered = sorted(n for n in need_recipes if n in data.recipes or n in ctx.tech.known)
    path = ctx.tech.path_for_recipes(filtered)

    # 补充显式科技前置（如 logistic-system / logistic-robotics / effect-transmission）
    extras: list[str] = []
    for t in extra_techs or []:
        if not ctx.tech.researched(t):
            if t in ctx.tech.techs:
                extras.append(t)
            elif not ctx.tech.offline and t not in path.techs:
                # 极简离线 TechState 未登记该科技对象时直接标出缺失科技名
                path.techs.append(t)
    if extras:
        for t in ctx.tech._closure(extras):
            if t not in path.techs:
                path.techs.append(t)
                tobj = ctx.tech.techs.get(t)
                if tobj:
                    if tobj.trigger and t not in path.triggers:
                        path.triggers.append(t)
                    for pk, amt in tobj.packs().items():
                        path.packs[pk] = path.packs.get(pk, 0.0) + amt
                    path.seconds += tobj.count * tobj.seconds
    return path


def _check_power_budget(ctx: PlanContext, power_kw: float) -> tuple[bool, float, str | None]:
    if ctx.power_spare_w is not None:
        spare_kw = ctx.power_spare_w / 1000.0
        if not ctx.power_ok:
            spare_kw = min(spare_kw, 0.0)
        if power_kw > spare_kw + 1e-6:
            short = round(power_kw - spare_kw, 1)
            msg = (
                f"预计满载耗电 {power_kw / 1000:.2f} MW，超过现有电网余量 {spare_kw / 1000:.2f} MW"
                f"（缺口约 {short / 1000:.2f} MW），请先扩建电站"
            )
            return False, short, msg
        return True, 0.0, None
    if not ctx.power_ok:
        short = round(power_kw, 1)
        msg = f"现有电网未就绪或供电不足，本计划预计满载耗电 {power_kw / 1000:.2f} MW，请先补建电站"
        return False, short, msg
    return True, 0.0, None


def _all_chests_covered(
    lay: Layout,
    origin: Tile,
    roboport_centers: list[tuple[float, float]],
) -> bool:
    if not roboport_centers:
        return False
    ox, oy = origin
    chests = [e for e in lay.entities if e.name in LOGISTIC_CHESTS]
    if not chests:
        bx0, by0, bx1, by1 = lay.bbox()
        return any(covers(c, (ox + bx0, oy + by0, ox + bx1, oy + by1)) for c in roboport_centers)
    for ch in chests:
        cbox = (ox + ch.x, oy + ch.y, ox + ch.x + ch.w, oy + ch.y + ch.h)
        if not any(covers(c, cbox) for c in roboport_centers):
            return False
    return True


def _merge_boms(layouts: list[Layout]) -> dict[str, int]:
    out: dict[str, int] = {}
    for lay in layouts:
        for k, v in _bom(lay).items():
            out[k] = out.get(k, 0) + v
    return dict(sorted(out.items()))


# ---------------------------------------------------------------------------
# 商业街规划入口：plan_mall
# ---------------------------------------------------------------------------


def plan_mall(
    ctx: PlanContext,
    data: GameData | None = None,
    tier: Literal["early", "mid", "late", "space_age"] = "mid",
    *,
    items: list[str] | None = None,
    stock_limits: dict[str, int] | None = None,
    assembler: str | None = None,
    inserter: str | None = None,
    pole: str | None = None,
    storage_chests: int = 6,
    cols: int = 8,
    aquilo_heat: bool | None = None,
    include_feeder: bool = False,
    logistic_target: int = 200,
    construction_target: int = 100,
    origin: Tile = (0, 0),
    existing_roboports: list[tuple[float, float]] | None = None,
    liquid_tiles: set[Tile] | dict[Tile, str] | None = None,
    blocked: set[Tile] | None = None,
    poles: list[Entity] | None = None,
    quality: str | None = None,
) -> BotPlan:
    """规划全自动 Bot 商业街（4 档预置或自定义清单）：含科技检查、电力核对、凸形指令网校验、BOM 与 Layout。"""
    # 兼容调用形式 plan_mall(ctx, "late")
    if isinstance(data, str):
        tier = data  # type: ignore[assignment]
        data = None
    data = data or ctx.data
    if tier not in MALL_TIERS:
        raise PlanError(f"未知商业街档位 {tier!r}（可选：{sorted(MALL_TIERS)}）")

    use_heat = planet_profile(ctx.surface).requires_heat if aquilo_heat is None else bool(aquilo_heat)
    asm_name = assembler or ctx.tech.best("assembler", data)
    ins_name = _best_bot_inserter(ctx, data, inserter)
    pole_name = _best_bot_pole(ctx, data, pole)

    spec = BotMallSpec(
        tier=tier,
        items=items,
        stock_limits=dict(stock_limits or {}),
        assembler=asm_name,
        inserter=ins_name,
        pole=pole_name,
        storage_chests=storage_chests,
        cols=cols,
        aquilo_heat=use_heat,
        quality=quality,
    )
    try:
        lay = build_bot_mall(spec, data)
    except BotCellError as ex:
        raise PlanError(str(ex)) from ex

    bx0, by0, bx1, by1 = lay.bbox()
    feeder_lay: Layout | None = None
    if include_feeder:
        mall_rps = [e for e in lay.entities if e.name == ROBOPORT]
        anchor_y = max(mall_rps, key=lambda e: (e.x, -e.y)).y if mall_rps else by0
        feeder_lay = build_swarm_feeder(
            (bx1 + 2, anchor_y),
            data,
            logistic_target=logistic_target,
            construction_target=construction_target,
            inserter=ins_name,
            pole=pole_name,
            include_roboport=True,
            aquilo_heat=use_heat,
        )
        # 若变电站或 Aquilo 热管向西伸出，整体东移确保与商业街 0 重叠
        fx0, _, _, _ = feeder_lay.bbox()
        if fx0 < bx1 + 1:
            feeder_lay = feeder_lay.moved((bx1 + 2) - fx0, 0)

    all_lays = [lay] + ([feeder_lay] if feeder_lay is not None else [])
    warnings = list(lay.warnings)

    # 1) 缺失科技检查
    extra_techs = ["logistic-system", "logistic-robotics", "construction-robotics"]
    research = _collect_research(ctx, data, all_lays, extra_techs=extra_techs)
    missing_techs = list(research.techs)
    if missing_techs:
        warnings.append(f"缺少前置科技：{' → '.join(missing_techs)}")

    # 2) 凸形指令网与覆盖检查
    ox, oy = origin
    if feeder_lay is not None and feeder_lay.entities:
        fx0, fy0, fx1, fy1 = feeder_lay.bbox()
        tx0, ty0, tx1, ty1 = min(bx0, fx0), min(by0, fy0), max(bx1, fx1), max(by1, fy1)
    else:
        tx0, ty0, tx1, ty1 = bx0, by0, bx1, by1
    target_box = (ox + tx0, oy + ty0, ox + tx1, oy + ty1)
    rp_centers: list[tuple[float, float]] = list(existing_roboports or [])
    for e in lay.entities:
        if e.name == ROBOPORT:
            cx, cy = e.center()
            rp_centers.append((ox + cx, oy + cy))
    if feeder_lay is not None:
        for e in feeder_lay.entities:
            if e.name == ROBOPORT:
                cx, cy = e.center()
                rp_centers.append((ox + cx, oy + cy))
    robonet_covered = _all_chests_covered(lay, origin, rp_centers)

    robonet_res: RobonetGridResult | None = None
    robonet_convex = True
    if liquid_tiles is not None:
        robonet_res = build_robonet_grid(
            target_box,
            set(blocked or ()),
            list(poles or ()),
            data,
            surface=ctx.surface,
            liquid_tiles=liquid_tiles,
            pole=pole_name,
            charging_cluster=0,
            storage_chests=0,
            aquilo_heat=use_heat,
        )
        robonet_convex = robonet_res.convex
        if not robonet_convex:
            warnings.append(robonet_res.recommendation)

    # 3) 电力预算核对
    power_kw = sum(_power_kw(x, data) for x in all_lays)
    power_ok, power_shortfall_kw, pw_warn = _check_power_budget(ctx, power_kw)
    if pw_warn:
        warnings.append(pw_warn)

    # 4) 组装可执行步骤
    steps: list[dict[str, Any]] = []
    if missing_techs:
        steps.append({
            "id": "research",
            "kind": "research",
            "title": f"研究前置科技 {' → '.join(missing_techs)}",
            "techs": missing_techs,
            "status": "pending",
        })
    if not power_ok:
        steps.append({
            "id": "power",
            "kind": "power",
            "title": f"扩建电站补足约 {power_shortfall_kw / 1000:.2f} MW 电力缺口",
            "shortfall_kw": power_shortfall_kw,
            "status": "pending",
        })
    if not robonet_convex and robonet_res is not None:
        steps.append({
            "id": "robonet_split",
            "kind": "robonet",
            "title": f"目标区域非凸（{robonet_res.disconnected_islands} 块陆地），请先择凸形主岛或拆分独立子网",
            "sub_zones": len(robonet_res.sub_zones),
            "recommendation": robonet_res.recommendation,
            "status": "blocked",
        })
    steps.append({
        "id": f"mall-{tier}",
        "kind": "bot_mall",
        "title": f"建造 {tier} 档 Bot 商业街（{lay.info['machines']} 台制造机，{lay.info['roboports']} 座指令平台）",
        "tier": tier,
        "entities": len(lay.entities),
        "status": "waiting_research" if missing_techs else "pending",
    })
    if feeder_lay is not None:
        steps.append({
            "id": "swarm-feeder",
            "kind": "swarm_feeder",
            "title": f"建造机器人集群自动补机（物流 {logistic_target} / 建设 {construction_target}）",
            "entities": len(feeder_lay.entities),
            "status": "waiting_research" if missing_techs else "pending",
        })

    ready = (not missing_techs) and robonet_convex and robonet_covered
    return BotPlan(
        kind="bot_mall",
        title=f"全自动 Bot 商业街（{tier} 档，{lay.info['machines']} 种物资）",
        surface=ctx.surface,
        product=f"mall:{tier}",
        tier=tier,
        rate=0.0,
        ready=ready,
        missing_techs=missing_techs,
        research=research,
        power_kw=round(power_kw, 1),
        power_ok=power_ok,
        power_shortfall_kw=power_shortfall_kw,
        robonet_covered=robonet_covered,
        robonet_convex=robonet_convex,
        robonet=robonet_res,
        layout=lay,
        feeder_layout=feeder_lay,
        bom=_merge_boms(all_lays),
        steps=steps,
        warnings=warnings,
        reason=f"{tier} 档商业街内置中心指令平台与黄箱缓冲，蓝红箱无线限产自动补货",
    )


# ---------------------------------------------------------------------------
# 单项产物 Bot 单元规划入口：plan_bot_production
# ---------------------------------------------------------------------------


def plan_bot_production(
    ctx: PlanContext,
    data: GameData | str | None,
    product: str | float = "",
    rate: float = 0.5,
    *,
    machine: str | None = None,
    machines: int | None = None,
    inserter: str | None = None,
    pole: str | None = None,
    modules: list[str] | None = None,
    beacons: Literal[0, 1, 4] | None = None,
    beacon_modules: list[str] | None = None,
    stock_limit: int | None = None,
    aquilo_heat: bool | None = None,
    quality: str | None = None,
    origin: Tile = (0, 0),
    existing_roboports: list[tuple[float, float]] | None = None,
    liquid_tiles: set[Tile] | dict[Tile, str] | None = None,
    blocked: set[Tile] | None = None,
    poles: list[Entity] | None = None,
    build_robonet_if_missing: bool = True,
) -> BotPlan:
    """规划单项产物的 `bot_cell` 生产计划：含科技检查、电力核对、凸形指令网覆盖校验、BOM 与 Layout。"""
    # 兼容调用形式 plan_bot_production(ctx, "beacon", 0.5)
    if isinstance(data, str):
        rate = float(product) if isinstance(product, (int, float)) else 0.5
        product = data
        data = None
    data = data or ctx.data
    prod = str(product).strip()
    if not prod:
        raise PlanError("product 不能为空")
    if rate <= 0:
        raise PlanError("产率必须大于 0")
    if prod in PLATFORM_ONLY and canonical_planet(ctx.surface) != "space-platform":
        raise PlanError(f"{prod} 仅能在太空平台零重力下制造，无法在 {ctx.surface} 规划 bot_cell")

    rname = recipe_for(prod, data, surface=ctx.surface)
    if rname is None or rname not in data.recipes:
        raise PlanError(f"没有能生产 {prod} 的配方")

    use_heat = planet_profile(ctx.surface).requires_heat if aquilo_heat is None else bool(aquilo_heat)
    beacon_cnt: Literal[0, 1, 4] = beacons if beacons is not None else (4 if ctx.beacons else 0)
    m_name = _best_bot_machine(rname, ctx, data, machine, require_beacon=beacon_cnt > 0)
    ins_name = _best_bot_inserter(ctx, data, inserter)
    pole_name = _best_bot_pole(ctx, data, pole)

    # 插件策略
    avail_mods = sorted(m for m in data.modules if ctx.tech.recipe_enabled(m))
    picked_mods = (
        list(modules)
        if modules is not None
        else data.pick_modules(m_name, rname, ctx.modules, avail_mods)
    )
    picked_bmods: list[str] = []
    if beacon_cnt > 0:
        if beacon_modules is not None:
            picked_bmods = list(beacon_modules)
        else:
            bpol = "efficiency" if ctx.modules == "efficiency" else "speed"
            picked_bmods = data.pick_beacon_modules(avail_mods, bpol)
            if not picked_bmods:
                fb = "efficiency-module" if bpol == "efficiency" else "speed-module"
                if fb in data.modules:
                    picked_bmods = [fb] * BEACON_SLOTS

    spec = BotCellSpec(
        recipe=rname,
        product=prod,
        rate=rate,
        machines=machines,
        machine=m_name,
        inserter=ins_name,
        pole=pole_name,
        stock_limit=stock_limit,
        modules=picked_mods,
        beacons=beacon_cnt,
        beacon_modules=picked_bmods,
        aquilo_heat=use_heat,
        quality=quality,
    )
    try:
        lay = build_bot_cell(spec, data)
    except BotCellError as ex:
        raise PlanError(str(ex)) from ex

    warnings = list(lay.warnings)
    _, reason = explain_logistics_choice(prod, rate, ctx, data, logistics="auto")

    # 1) 凸形蜂窝指令网覆盖校验
    ox, oy = origin
    bx0, by0, bx1, by1 = lay.bbox()
    pad_box = (ox + bx0 - 8, oy + by0 - 8, ox + bx1 + 8, oy + by1 + 8)
    ext_rps = list(existing_roboports or [])
    robonet_covered = _all_chests_covered(lay, origin, ext_rps)
    robonet_res: RobonetGridResult | None = None
    robonet_convex = True

    if liquid_tiles is not None or (not robonet_covered and build_robonet_if_missing):
        # 构造不含本单元实体的避障集，规划覆盖该单元的凸形蜂窝指令网
        cell_occ = {(ox + t[0], oy + t[1]) for t in lay.occupancy()}
        robonet_res = build_robonet_grid(
            pad_box,
            set(blocked or ()) | cell_occ,
            list(poles or ()),
            data,
            surface=ctx.surface,
            liquid_tiles=liquid_tiles,
            pole=pole_name,
            charging_cluster=0,
            storage_chests=2,
            aquilo_heat=use_heat,
        )
        robonet_convex = robonet_res.convex
        if not robonet_convex:
            warnings.append(robonet_res.recommendation)
        elif not robonet_covered:
            if robonet_res.ok:
                warnings.append("目标位置不在现有物流网覆盖范围内，已在计划前自动附加凸形指令平台覆盖步骤")
            else:
                warnings.append("目标位置不在现有物流网覆盖范围内且周边障碍密集，无法自动补放指令平台")

    extra_lays: list[Layout] = []
    new_rp_centers: list[tuple[float, float]] = []
    if not robonet_covered and robonet_res is not None and robonet_res.ok and robonet_res.layout.entities:
        extra_lays.append(robonet_res.layout)
        new_rp_centers = [e.center() for e in robonet_res.layout.entities if e.name == ROBOPORT]
    all_lays = [lay] + extra_lays
    effective_covered = robonet_covered or _all_chests_covered(lay, origin, ext_rps + new_rp_centers)
    if extra_lays and not effective_covered:
        warnings.append("自动补放的指令平台因障碍阻挡未能覆盖本产线全部物流箱，请清理障碍或挪动落位")

    # 2) 缺失科技检查
    extra_techs = ["logistic-system"]
    if extra_lays:
        extra_techs.extend(["logistic-robotics", "construction-robotics"])
    if beacon_cnt > 0:
        extra_techs.append("effect-transmission")
    research = _collect_research(ctx, data, all_lays, extra_techs=extra_techs)
    missing_techs = list(research.techs)
    if missing_techs:
        warnings.append(f"缺少前置科技：{' → '.join(missing_techs)}")

    # 3) 电力预算核对
    power_kw = sum(_power_kw(x, data) for x in all_lays)
    power_ok, power_shortfall_kw, pw_warn = _check_power_budget(ctx, power_kw)
    if pw_warn:
        warnings.append(pw_warn)

    # 4) 组装可执行步骤
    steps: list[dict[str, Any]] = []
    if missing_techs:
        steps.append({
            "id": "research",
            "kind": "research",
            "title": f"研究前置科技 {' → '.join(missing_techs)}",
            "techs": missing_techs,
            "status": "pending",
        })
    if not power_ok:
        steps.append({
            "id": "power",
            "kind": "power",
            "title": f"扩建电站补足约 {power_shortfall_kw / 1000:.2f} MW 电力缺口",
            "shortfall_kw": power_shortfall_kw,
            "status": "pending",
        })
    if not robonet_convex and robonet_res is not None:
        steps.append({
            "id": "robonet_split",
            "kind": "robonet",
            "title": f"目标区域非凸（{robonet_res.disconnected_islands} 块陆地），禁止跨海建网",
            "sub_zones": len(robonet_res.sub_zones),
            "recommendation": robonet_res.recommendation,
            "status": "blocked",
        })
    elif extra_lays and robonet_res is not None:
        steps.append({
            "id": "robonet",
            "kind": "robonet",
            "title": f"铺设凸形指令平台覆盖区（{robonet_res.sub_zones[0].roboports} 座指令平台）",
            "entities": len(robonet_res.layout.entities),
            "status": "waiting_research" if missing_techs else "pending",
        })
    b_tag = f"，每机 {beacon_cnt} 插件塔" if beacon_cnt else ""
    steps.append({
        "id": f"bot-{prod}",
        "kind": "bot_cell",
        "title": f"建造 Bot 产线 {prod} {rate:g}/s（{lay.info['machines']}× {m_name}{b_tag}）",
        "recipe": rname,
        "machine": m_name,
        "machines": lay.info["machines"],
        "entities": len(lay.entities),
        "status": "waiting_research" if missing_techs else "pending",
    })

    # 只要现有物流网或自动补放的凸网确实覆盖全部物流箱，且不缺科技、未触发跨海拒绝即 ready
    ready = (not missing_techs) and robonet_convex and effective_covered
    return BotPlan(
        kind="bot_cell",
        title=f"Bot 产线规划：{prod} @ {rate:g}/s（{lay.info['machines']}× {m_name}）",
        surface=ctx.surface,
        product=prod,
        rate=rate,
        ready=ready,
        missing_techs=missing_techs,
        research=research,
        power_kw=round(power_kw, 1),
        power_ok=power_ok,
        power_shortfall_kw=power_shortfall_kw,
        robonet_covered=robonet_covered,
        robonet_convex=robonet_convex,
        robonet=robonet_res,
        layout=lay,
        bom=_merge_boms(all_lays),
        steps=steps,
        warnings=warnings,
        reason=reason,
    )


class BotMallCompiler:
    """L5 固定边界 Bot 商业街与 Bot 单元领地编译器（向 WorldStore 申请 kind='mall'|'bot_cell' 领地租约）。"""

    def __init__(self, store: WorldStore) -> None:
        self.store = store

    def compile_mall(
        self,
        ctx: PlanContext,
        *,
        tier: str = "mid",
        items: list[str] | None = None,
        anchor: tuple[int, int] = (0, -140),
        lease_in_store: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        plan = plan_mall(ctx, ctx.data, tier=tier, items=items, **kwargs)
        out = plan.brief()
        out["plan"] = plan
        if lease_in_store:
            w, h = plan.layout.size()
            snap = self.store.snapshot(ctx.surface)
            box = snap.spatial_registry().find_free_box(max(12, w + 4), max(12, h + 4), anchor=anchor)
            if box is None:
                raise CommandError("找不到容纳 Bot 商业街领地的空地")
            n = 1
            while f"mall-{n}" in snap.spatial.districts:
                n += 1
            did = f"mall-{n}"
            lease = DistrictLease(
                district_id=did,
                kind="mall",
                bounds=box,
                ports=[
                    ExternalPort(
                        port_id=f"dist:{did}:roboport:io",
                        district_id=did,
                        kind="roboport",
                        direction="N",
                        flow="bi",
                        resource="logistic",
                        rate=0.0,
                        tile=(box.x0, box.y0 - 1),
                        edge="N",
                    )
                ],
                allow_internal_traversal=False,
                metadata={"tier": tier, "items": list(items or [])},
            )
            self.store.commit(
                WorldTransaction(description=f"lease_mall:{did}", lease_districts=[lease]),
                surface=ctx.surface,
            )
            out["district_id"] = did
            out["bounds"] = list(box.as_tuple())
        return out

    def compile_bot_cell(
        self,
        ctx: PlanContext,
        product: str,
        rate: float,
        *,
        anchor: tuple[int, int] = (0, -200),
        lease_in_store: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        plan = plan_bot_production(ctx, ctx.data, product, rate, **kwargs)
        out = plan.brief()
        out["plan"] = plan
        if lease_in_store:
            w, h = plan.layout.size()
            snap = self.store.snapshot(ctx.surface)
            box = snap.spatial_registry().find_free_box(max(12, w + 4), max(12, h + 4), anchor=anchor)
            if box is None:
                raise CommandError(f"找不到容纳 Bot 产线领地（{product}）的空地")
            n = 1
            while f"bot-{n}" in snap.spatial.districts:
                n += 1
            did = f"bot-{n}"
            lease = DistrictLease(
                district_id=did,
                kind="bot_cell",
                bounds=box,
                ports=[
                    ExternalPort(
                        port_id=f"dist:{did}:roboport:io",
                        district_id=did,
                        kind="roboport",
                        direction="N",
                        flow="bi",
                        resource=product,
                        rate=float(rate),
                        tile=(box.x0, box.y0 - 1),
                        edge="N",
                    )
                ],
                allow_internal_traversal=False,
                metadata={"product": product, "rate": float(rate)},
            )
            self.store.commit(
                WorldTransaction(description=f"lease_bot_cell:{did}", lease_districts=[lease]),
                surface=ctx.surface,
            )
            out["district_id"] = did
            out["bounds"] = list(box.as_tuple())
        return out
