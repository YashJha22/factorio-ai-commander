"""防御规格、弹药/档位解析、场地与威胁扫描，以及实体还原与计划汇总。"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from server.operations.base import ensure_operations_context
from server.rules.gamedata import lua_list
from server.geometry.templates.base import E, Entity, N, S, W, make

if TYPE_CHECKING:  # pragma: no cover
    from server.operations.base import OperationsContext as Commander
    from server.planning import Plan

TURRET = "gun-turret"
LASER = "laser-turret"
FLAMER = "flamethrower-turret"
TESLA = "tesla-turret"
ROCKET = "rocket-turret"
RAILGUN = "railgun-turret"
ARTILLERY = "artillery-turret"
WALL = "stone-wall"
GATE = "gate"
RADAR = "radar"
LIGHTNING_ROD = "lightning-rod"
LIGHTNING_COLLECTOR = "lightning-collector"
HEATING_TOWER = "heating-tower"
HEAT_PIPE = "heat-pipe"

ALL_TURRETS = (TURRET, LASER, FLAMER, TESLA, ROCKET, RAILGUN, ARTILLERY)
ELECTRIC_TURRETS = (LASER, TESLA, RAILGUN)
AMMO_TURRETS = (TURRET, ROCKET, RAILGUN, ARTILLERY)

THREAT_R = 400            # 场地这么远以内有虫巢才设防
SPACING = 14              # 机枪炮塔沿场地周长的间距（射程 18：相邻覆盖重叠）
LASER_SPACING = 18        # 纯激光炮塔间距（射程 24：相邻覆盖重叠）
FLAMER_SPACING = 22       # 火焰喷射炮塔间距（射程 30、120° 扇形）
TESLA_SPACING = 24        # 特斯拉炮塔间距（射程 30、电弧跳跃）
ROCKET_SPACING = 28       # 火箭炮塔间距（射程 15..36）
RAILGUN_SPACING = 20      # 电磁炮塔间距（定向高穿深）
GLEBA_SPACING = 18        # 格莱巴混合防线间距（覆盖近程盲区）
ARTILLERY_DEDUPE_R = 180.0
MARGIN = 4                # 炮塔离场地外框几格
AMMO_FILL = 50            # 机枪炮塔默认装弹匣数（一格最多 100）
ROCKET_AMMO_FILL = 50     # 火箭炮塔默认装火箭数
RAILGUN_AMMO_FILL = 10    # 电磁炮塔默认装电磁弹数
ARTILLERY_AMMO_FILL = 10  # 重炮默认装炮弹数
SITE_GAP = 40             # 两片建筑相距小于这么多就算一片场地
SEARCH = 4                # 周长上的点被占了，往四周找空位的半径
GATE_STRIDE = 24          # 连续石墙每隔这么远开一处 2 格闸门
OK_TILES = {".", "R", "T"}
AMMO_ITEMS = ("uranium-rounds-magazine", "piercing-rounds-magazine", "firearm-magazine")
TURRET_MODES = ("gun", "laser", "mixed", "tesla", "rocket", "railgun", "gleba", "auto")
LASER_BUDGET_KW = 174.0   # 2.1.24 实测待机 24 kW + 实战脉冲平均预算 150 kW
TESLA_BUDGET_KW = 1500.0  # 待机 1 MW + 电弧脉冲均值预算
RAILGUN_BUDGET_KW = 1500.0
RADAR_KW = 300.0
FLAMER_FLUIDS = ("light-oil", "heavy-oil", "crude-oil")
LIGHTNING_ROD_RANGE = 15.0
LIGHTNING_COLLECTOR_RANGE = 25.0
HEAT_PIPE_MAX_DIST = 48

# 2.1.24 实机审计核实尺寸（SA 防御与灾害实体；避免旧 gamedata 兜底值偏差）
SA_DEFENSE_SIZES: dict[str, tuple[int, int]] = {
    TURRET: (2, 2),
    LASER: (2, 2),
    FLAMER: (2, 3),
    TESLA: (4, 4),
    ROCKET: (3, 3),
    RAILGUN: (3, 5),          # 2.1.24 实测：3×5，射程 40，min_range 3.5，turn_range 0.2（72° 扇区友伤）
    ARTILLERY: (3, 3),        # 2.1.24 实测：3×3，射程 224，min_range 32
    WALL: (1, 1),
    GATE: (1, 1),
    RADAR: (3, 3),
    LIGHTNING_ROD: (1, 1),
    LIGHTNING_COLLECTOR: (2, 2),
    HEATING_TOWER: (3, 3),
    HEAT_PIPE: (1, 1),
    "steel-chest": (1, 1),
    "inserter": (1, 1),
    "fast-inserter": (1, 1),
    "burner-inserter": (1, 1),
    "cryogenic-plant": (5, 5),
    "fusion-reactor": (6, 6),
    "fusion-generator": (3, 5),
    "rocket-silo": (9, 9),
}


def _size_of(c: Commander, name: str, d: int = N) -> tuple[int, int]:
    """查询实体旋转后的宽高：优先用实时 sa_turrets，其次 2.1.24 核实表 SA_DEFENSE_SIZES，最后回退 c.data.size_of。"""
    sa_t = getattr(c.data, "sa_turrets", None)
    if isinstance(sa_t, dict) and name in sa_t:
        w, h = sa_t[name].size
    elif name in SA_DEFENSE_SIZES:
        w, h = SA_DEFENSE_SIZES[name]
    else:
        w, h = c.data.size_of(name)
    if d in (E, W):
        w, h = h, w
    return w, h


def _make_def(c: Commander, name: str, x: int, y: int, d: int = N, **kw: Any) -> Entity:
    """安全构造防御实体（确保使用 2.1.24 实测精确尺寸，如 tesla-turret 4×4、railgun-turret 3×5）。"""
    w, h = _size_of(c, name, d)
    return Entity(name=name, x=x, y=y, w=w, h=h, d=d, **kw)


def surface_kind(c: Commander, surface: str | None = None) -> str:
    """识别当前地表类型：nauvis / gleba / vulcanus / fulgora / aquilo / platform。"""
    raw = str(surface or getattr(getattr(c, "s", None), "surface", None) or "nauvis").strip().lower()
    if raw == "gleba":
        return "gleba"
    if raw == "vulcanus":
        return "vulcanus"
    if raw == "fulgora":
        return "fulgora"
    if raw == "aquilo":
        return "aquilo"
    if raw.startswith("platform") or raw.startswith("space-platform"):
        return "platform"
    return "nauvis"


def ammo_item(c: Commander) -> str:
    """已解锁的最好的机枪弹匣。"""
    return next((a for a in AMMO_ITEMS if c.tech.recipe_enabled(a) and a in c.data.recipes),
                "firearm-magazine")


def ammo_for_turret(c: Commander, turret_name: str, allow_explosive: bool = False) -> tuple[str, int] | None:
    """按炮塔种类返回默认 (弹药名, 装弹数)；电力/流体炮塔返回 None。"""
    if turret_name == TURRET:
        return (ammo_item(c), AMMO_FILL)
    if turret_name == ROCKET:
        if allow_explosive and c.tech.recipe_enabled("explosive-rocket") and "explosive-rocket" in c.data.recipes:
            return ("explosive-rocket", ROCKET_AMMO_FILL)
        return ("rocket", ROCKET_AMMO_FILL)
    if turret_name == RAILGUN:
        return ("railgun-ammo", RAILGUN_AMMO_FILL)
    if turret_name == ARTILLERY:
        return ("artillery-shell", ARTILLERY_AMMO_FILL)
    return None


def rearm_items_by_turret(
    c: Commander,
    gun_item: str | None = None,
    gun_min: int = 20,
    gun_fill: int = AMMO_FILL,
    allow_explosive: bool = False,
) -> dict[str, dict[str, Any]]:
    """构造传给 Mod `rearm_turrets.items_by_turret` 的多弹种补弹表（仅含已解锁的实弹炮塔，火箭默认绝不升爆炸火箭）。"""
    out: dict[str, dict[str, Any]] = {
        TURRET: {"item": gun_item or ammo_item(c), "min": int(gun_min), "fill": int(gun_fill)},
    }
    if c.tech.recipe_enabled(ROCKET) and ROCKET in c.data.recipes:
        r_am = ammo_for_turret(c, ROCKET, allow_explosive=allow_explosive)
        if r_am:
            out[ROCKET] = {"item": r_am[0], "min": min(int(gun_min), max(5, r_am[1] // 2)), "fill": r_am[1]}
    if c.tech.recipe_enabled(RAILGUN) and RAILGUN in c.data.recipes:
        rg_am = ammo_for_turret(c, RAILGUN)
        if rg_am:
            out[RAILGUN] = {"item": rg_am[0], "min": max(3, rg_am[1] // 2), "fill": rg_am[1]}
    if c.tech.recipe_enabled(ARTILLERY) and ARTILLERY in c.data.recipes:
        ar_am = ammo_for_turret(c, ARTILLERY)
        if ar_am:
            out[ARTILLERY] = {"item": ar_am[0], "min": max(2, ar_am[1] // 2), "fill": ar_am[1]}
    return out


def _power_headroom_w(c: Any) -> float | None:
    """估算电网可用余量（W）；无法读取预算时返回 None。"""
    ctx = ensure_operations_context(c)
    budget = ctx.power_budget()
    if not budget:
        return None
    from server.geometry.upgrade_math import POWER_HEADROOM, power_capacity_w
    cap = power_capacity_w(budget, ctx.data)
    use = float(budget.get("use_w") or 0.0)
    return cap * POWER_HEADROOM - use


def resolve_turret_mode(c: Commander, turret: str = "gun", surface: str | None = None) -> str:
    """解析炮塔策略：gun / laser / mixed / tesla / rocket / railgun / gleba / auto（地表感知）。"""
    if turret not in TURRET_MODES:
        raise ValueError(f"turret 只能是 {list(TURRET_MODES)}，不能是 {turret!r}")
    if turret != "auto":
        return turret
    sk = surface_kind(c, surface)
    if sk == "gleba":
        return "gleba"
    if sk == "vulcanus":
        if c.tech.recipe_enabled(RAILGUN) and RAILGUN in c.data.recipes:
            return "railgun"
        return "gun"
    spare = _power_headroom_w(c)
    if c.tech.recipe_enabled(TESLA) and TESLA in c.data.recipes:
        if spare is None or spare >= 10_000_000.0:
            return "tesla"
    if c.tech.recipe_enabled(LASER) and LASER in c.data.recipes:
        if spare is None or spare >= 2_000_000.0:
            return "mixed"
    return "gun"


def _default_spacing(tmode: str) -> int:
    return {
        "laser": LASER_SPACING,
        "tesla": TESLA_SPACING,
        "rocket": ROCKET_SPACING,
        "railgun": RAILGUN_SPACING,
        "gleba": GLEBA_SPACING,
    }.get(tmode, SPACING)


def _dir_from_normal(nx: int, ny: int) -> int:
    if abs(ny) >= abs(nx):
        return N if ny < 0 else S
    return E if nx > 0 else W


def sites(c: Commander, scope: str = "polluters") -> list[tuple[float, float, float, float, int]]:
    """AI 建的建筑连成的一片片场地：(x0, y0, x1, y1, 建筑数)。scope='all' 含全设施（避雷/防冻）。"""
    args: dict[str, Any] = {"cell": 32, "surface": c.s.surface}
    if scope != "polluters":
        args["scope"] = scope
    cells = [(float(b["x0"]), float(b["y0"]), float(b["x1"]), float(b["y1"]), int(b["n"]))
             for b in lua_list((c.bridge.call("ai_sites", args) or {}).get("cells"))]
    groups: list[list[float]] = []
    for x0, y0, x1, y1, n in sorted(cells):
        for gp in groups:
            if x0 - SITE_GAP <= gp[2] and gp[0] <= x1 + SITE_GAP and y0 - SITE_GAP <= gp[3] and gp[1] <= y1 + SITE_GAP:
                gp[0], gp[1], gp[2], gp[3], gp[4] = min(gp[0], x0), min(gp[1], y0), max(gp[2], x1), max(gp[3], y1), gp[4] + n
                break
        else:
            groups.append([x0, y0, x1, y1, n])
    # 并完一轮后可能又挨上了：再并到不变
    changed = True
    while changed:
        changed = False
        for i in range(len(groups)):
            for j in range(i + 1, len(groups)):
                a, b = groups[i], groups[j]
                if a[0] - SITE_GAP <= b[2] and b[0] <= a[2] + SITE_GAP and a[1] - SITE_GAP <= b[3] and b[1] <= a[3] + SITE_GAP:
                    groups[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]), a[4] + b[4]]
                    del groups[j]
                    changed = True
                    break
            if changed:
                break
    return [(g[0], g[1], g[2], g[3], int(g[4])) for g in groups]


def existing_turrets(c: Commander) -> list[tuple[float, float]]:
    """游戏里已建的 AI 炮塔中心坐标（不含远程重炮），用于增量设防去重。"""
    try:
        r = c.bridge.call("turret_status", {"min": 10, "surface": c.s.surface}) or {}
    except Exception:  # noqa: BLE001
        return []
    return [
        (float(t["x"]), float(t["y"]))
        for t in lua_list(r.get("turrets"))
        if t.get("name") != ARTILLERY and "x" in t and "y" in t
    ]


def existing_flamers(c: Commander) -> list[tuple[float, float]]:
    """游戏里已建的 AI 火焰喷射炮塔中心坐标，用于增量设防去重。"""
    try:
        r = c.bridge.call("turret_status", {"min": 10, "surface": c.s.surface}) or {}
    except Exception:  # noqa: BLE001
        return []
    return [
        (float(t["x"]), float(t["y"]))
        for t in lua_list(r.get("turrets"))
        if t.get("name") == FLAMER and "x" in t and "y" in t
    ]


def existing_artillery(c: Commander) -> list[tuple[float, float]]:
    """游戏里已建的 AI 重炮中心坐标，用于大范围（180 格）去重。"""
    try:
        r = c.bridge.call("turret_status", {"min": 5, "surface": c.s.surface}) or {}
    except Exception:  # noqa: BLE001
        return []
    return [
        (float(t["x"]), float(t["y"]))
        for t in lua_list(r.get("turrets"))
        if t.get("name") == ARTILLERY and "x" in t and "y" in t
    ]


def nearest_nest(c: Commander, box: tuple[float, float, float, float],
                 radius: float) -> tuple[float, int, tuple[float, float]] | None:
    """场地外框 radius 以内最近的虫巢：(距离, 那个区块的虫巢 + 虫塔数, 位置)；没有返回 None。"""
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    half = max(box[2] - box[0], box[3] - box[1]) / 2
    r = (c.bridge.call("enemy_bases", {"center": [cx, cy], "radius": radius + half, "surface": c.s.surface}) or {})
    best = None
    for b in lua_list(r.get("bases")):
        x, y = float(b["x"]), float(b["y"])
        dx = max(box[0] - x, 0.0, x - box[2])
        dy = max(box[1] - y, 0.0, y - box[3])
        d = math.hypot(dx, dy)
        if d <= radius and (best is None or d < best[0]):
            cnt = (
                int(b.get("spawners") or 0)
                + int(b.get("worms") or 0)
                + int(b.get("spiders") or 0)
                + int(b.get("demolishers") or 0)
            )
            best = (d, cnt, (x, y))
    return best


def demolisher_territories(c: Commander, center: tuple[float, float] | None = None,
                           radius: float | None = None) -> dict[str, Any]:
    """查询火山星毁灭者领地（老 Mod / 原版时安全返回空结构）。"""
    args: dict[str, Any] = {"surface": c.s.surface}
    if center is not None and radius is not None:
        args["center"] = [center[0], center[1]]
        args["radius"] = radius
    try:
        r = c.bridge.call("demolisher_territories", args) or {}
    except Exception:  # noqa: BLE001
        return {"territories": [], "danger_boxes": [], "count": 0}
    return {
        "territories": lua_list(r.get("territories")),
        "danger_boxes": lua_list(r.get("danger_boxes")),
        "count": int(r.get("count") or 0),
    }


def check_demolisher_overlap(
    c: Commander,
    box: tuple[float, float, float, float],
    buffer: float = 16.0,
) -> list[dict[str, Any]]:
    """检查给定包围盒 box（外扩 buffer 格）是否落入活跃毁灭者领地，返回重叠领地列表。"""
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    half = max(box[2] - box[0], box[3] - box[1]) / 2
    info = demolisher_territories(c, center=(cx, cy), radius=half + buffer + 256.0)
    hits: list[dict[str, Any]] = []
    bx0, by0, bx1, by1 = box[0] - buffer, box[1] - buffer, box[2] + buffer, box[3] + buffer
    for terr in info["territories"]:
        bb = lua_list(terr.get("bbox"))
        if len(bb) != 4:
            continue
        tx0, ty0, tx1, ty1 = float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])
        if bx0 <= tx1 and tx0 <= bx1 and by0 <= ty1 and ty0 <= by1:
            hits.append(terr)
    return hits


def defense_entities(c: Commander, turrets: list[tuple[int, int]], wall: list[tuple[int, int]],
                     ammo: tuple[str, int]) -> list[Entity]:
    """向后兼容实体构造器（仅机枪炮塔 + 石墙）。"""
    ents = [make(c.data, TURRET, x, y, ammo=ammo, role="defense") for x, y in turrets]
    ents += [make(c.data, WALL, x, y, role="defense") for x, y in wall]
    return ents


def step_entities(c: Commander, step: Any, fill_override: int | None = None,
                  ammo_override: str | None = None) -> list[Entity]:
    """从防御计划步骤还原全部防御实体（多弹种安全：ammo_override 仅覆盖机枪弹匣，不串改火箭/电磁/重炮）。"""
    raw = step.params.get("entities")
    item, n = step.params.get("ammo") or (ammo_item(c), AMMO_FILL)
    use_item = str(ammo_override or item)
    use_n = int(fill_override if fill_override is not None else n)
    if isinstance(raw, list) and raw:
        out: list[Entity] = []
        for d in raw:
            e = Entity.model_validate(d)
            if e.name == TURRET and (fill_override is not None or ammo_override is not None):
                e = e.model_copy(update={"ammo": (use_item, use_n)})
            out.append(e)
        return out
    return defense_entities(
        c,
        [tuple(t) for t in step.params.get("turrets") or []],
        [tuple(t) for t in step.params.get("walls") or []],
        (use_item, use_n),
    )


def _attach_research_and_bom(c: Commander, plan: Plan, extra_recipes: set[str] | None = None) -> Plan:
    """汇总计划 BOM、电功率，并自动在开头插入未解锁防御配方的研究步骤。"""
    from server.planning import PlanStep

    need_recipes: set[str] = set(extra_recipes or ())
    for s in plan.steps:
        for k, v in s.bom.items():
            plan.bom[k] = plan.bom.get(k, 0) + v
            if k in c.data.recipes:
                need_recipes.add(k)
    plan.bom = dict(sorted(plan.bom.items()))

    path = c.tech.path_for_recipes(sorted(r for r in need_recipes if r in c.data.recipes))
    if path.techs:
        for s in plan.steps:
            s.status = "waiting_research"
            s.research = path.techs
        plan.steps.insert(0, PlanStep(
            id="research", kind="research", title=f"研究 {' → '.join(path.techs)}",
            params={"techs": list(path.techs)},
        ))
        plan.research = path
    return plan
