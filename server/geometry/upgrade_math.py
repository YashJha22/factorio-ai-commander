"""在位升级：研究出更高档建筑后，把 AI 已建的产线原地换成新档（零拆除、不碰玩家建筑）。

- 换哪些：组装机 1/2 → 最好档、石炉 → 钢炉、机械臂 → 快速机械臂、传送带（连同地下带、分流器）→ 最好档；
  只换同一快速替换组、同样大小的（电炉 3×3 不能原地换石炉，不在其内）；
- 换谁：只换 AI 记录里的实体（总线车道/取料口/汇入口、产线模块、送料带走廊、穿越口、采矿送料与分接、管线），
  游戏里还要再核对一遍是 AI 登记过的建筑；
- 记录只存“意图”：总线状态 BusState.tier_map 记“旧名 → 现在游戏里的名字”，生成布局和施工时统一换名，
  以后新建的产线、送料带也直接用新档；几何（地下带跳距、走廊行数）仍按原来的带级算，新档跳得更远，一定放得下；
- 游戏里用 create_entity{fast_replace=true}（instant/角色）或 order_upgrade（虚影模式，机器人去换）：
  2.1.24 实测配方、机器里的物品、带上物品、电路线、带子读取模式、机械臂启用条件都保留；地下带要两端都换才重新配对；
- 耗电：新档满载耗电更大，按电力预算（发电机组满载出力 vs 用电建筑满载耗电）核对，不够就在升级前加一组电站。
"""

from __future__ import annotations

from typing import Any

from server.rules.gamedata import GameData
from server.rules.tech import TIERS, TechState
from server.geometry.templates.base import SPLITTERS, UNDERGROUNDS, E, Entity, W

UPGRADE_KINDS: tuple[str, ...] = ("assembler", "furnace", "inserter", "belt")
# 在位升级额外涵盖 Space Age 顶级物流（不改 tech.TIERS，免得母星默认自动规划强行要求钨/果冻）：
# - belt：解锁 turbo-transport-belt（含地下带/分流器）后支持原地升到 turbo 档；
# - inserter：解锁 stack-inserter 后支持 bulk-inserter → stack-inserter（不把普通 fast-inserter 强升成 stack-inserter）。
SA_BELT_TOP = "turbo-transport-belt"
SA_INSERTER_PAIRS: tuple[tuple[str, str], ...] = (("bulk-inserter", "stack-inserter"),)
UPGRADE_HINT_ENTITIES: frozenset[str] = frozenset(
    {t for k in UPGRADE_KINDS for t in TIERS[k]} | {SA_BELT_TOP} | {hi for _, hi in SA_INSERTER_PAIRS}
)
INSERTER_KW = {
    "inserter": 13.2,
    "fast-inserter": 46.0,
    "bulk-inserter": 20.0,
    "long-handed-inserter": 20.0,
    "stack-inserter": 336.0,
}
STEAM_ENGINE_PER_BOILER = 2
POWER_HEADROOM = 0.95        # 满载耗电超过出力的 95% 就加电站
HX_THERMAL_W = 10_000_000.0
HEATING_TOWER_THERMAL_W = 40_000_000.0
FUSION_REACTOR_BASE_W = 100_000_000.0
FUSION_GEN_W = 50_000_000.0
LIGHTNING_ROD_AVG_W = 1_500_000.0
LIGHTNING_COLLECTOR_AVG_W = 3_000_000.0
FULGORA_ACC_SUSTAIN_W = 55_000.0   # 5 MJ / ~90s 非雷暴间隔保守稳态出力


def _upgrade_tiers(kind: str, data: GameData) -> list[str]:
    if kind == "belt":
        raw = [SA_BELT_TOP, *TIERS["belt"]]
        return [t for t in raw if t in data.belts]
    if kind == "inserter":
        return [t for t in TIERS["inserter"] if data.inserter_of(t) is not None]
    return [t for t in TIERS[kind] if data.machine_of(t) is not None]


def best_upgrade_tier(kind: str, tech: TechState, data: GameData) -> str:
    """在位升级用的最好已解锁档（belt 含 Space Age turbo-transport-belt；其余与 tech.best 一致）。"""
    tiers = _upgrade_tiers(kind, data)
    for t in tiers:
        if tech.entity_enabled(t, data):
            return t
    return tiers[-1] if tiers else tech.best(kind, data)


def tier_map(tech: TechState, data: GameData, kinds: tuple[str, ...] | list[str] = UPGRADE_KINDS) -> dict[str, str]:
    """每类建筑里比已解锁最好档低的那些 → 最好档（严格只收同样大小的，不跨尺寸替换）。"""
    out: dict[str, str] = {}
    for kind in kinds:
        tiers = _upgrade_tiers(kind, data)
        if not tiers:
            continue
        best = best_upgrade_tier(kind, tech, data)
        if not tech.entity_enabled(best, data):
            continue
        lower = tiers[tiers.index(best) + 1:]
        for t in lower:
            if kind == "belt":
                if data.size_of(t) == data.size_of(best):
                    out[t] = best
                ug0, ug1 = data.underground_for(t), data.underground_for(best)
                if data.size_of(ug0) == data.size_of(ug1):
                    out[ug0] = ug1
                sp0, sp1 = data.splitter_for(t), data.splitter_for(best)
                if data.size_of(sp0) == data.size_of(sp1):
                    out[sp0] = sp1
            elif data.size_of(t) == data.size_of(best):
                out[t] = best
        if kind == "inserter":
            for lo, hi in SA_INSERTER_PAIRS:
                if (data.inserter_of(lo) is not None and data.inserter_of(hi) is not None
                        and tech.entity_enabled(hi, data) and data.size_of(lo) == data.size_of(hi)):
                    out[lo] = hi
    return out


def retier(ents: list[Entity], m: dict[str, str]) -> list[Entity]:
    """按换名表换名（只换名字，其余字段不动）。"""
    if not m:
        return ents
    return [e.model_copy(update={"name": m[e.name]}) if e.name in m else e for e in ents]


def compose(old: dict[str, str], new: dict[str, str]) -> dict[str, str]:
    """先按 old 换、再按 new 换的合成表（键是最初的意图名）。"""
    out = {k: new.get(v, v) for k, v in old.items()}
    for k, v in new.items():
        out.setdefault(k, v)
    return {k: v for k, v in out.items() if k != v}


def kind_of(name: str, data: GameData) -> str:
    if name in UNDERGROUNDS or name in SPLITTERS or name in data.belts:
        return "belt"
    if data.inserter_of(name) is not None:
        return "inserter"
    for kind, tiers in TIERS.items():
        if name in tiers:
            return kind
    return "other"


def entity_kw(name: str, data: GameData) -> float:
    m = data.machine_of(name)
    if m and m.energy == "electric" and m.power_w:
        return m.power_w / 1000
    ins = data.inserter_of(name)
    if ins and ins.electric:
        return INSERTER_KW.get(name, 20.0)
    return 0.0


def machine_speed(name: str, data: GameData) -> float:
    m = data.machine_of(name)
    if m:
        return m.speed
    if name in data.belts:
        return data.belts[name].items_per_s
    ins = data.inserter_of(name)
    if ins:
        return ins.items_per_s()
    return 0.0


def upgrade_items(current: list[Entity], m: dict[str, str]) -> list[tuple[Entity, Entity]]:
    """current 是游戏里现在的名字；返回 (旧, 新) 对，同一格只出现一次。"""
    seen: set[tuple[int, int, str]] = set()
    out: list[tuple[Entity, Entity]] = []
    for e in current:
        to = m.get(e.name)
        if not to or to == e.name:
            continue
        k = (e.x, e.y, e.name)
        if k in seen:
            continue
        seen.add(k)
        out.append((e, e.model_copy(update={"name": to})))
    # 地下带：同方向、同一行（列）按位置排，一对的两端在列表里挨着，换完一端马上换另一端，
    # 免得新档入口先和更远处已经换好的新档出口配上
    ugs = [pr for pr in out if pr[0].ug]
    rest = [pr for pr in out if not pr[0].ug]
    ugs.sort(key=lambda pr: (pr[0].d, pr[0].y, pr[0].x) if pr[0].d in (E, W) else (pr[0].d, pr[0].x, pr[0].y))
    return rest + ugs


def summarize(pairs: list[tuple[Entity, Entity]], data: GameData) -> dict[str, Any]:
    """按 旧→新 统计数量、耗电增量、单台速度倍数。"""
    groups: dict[str, dict[str, Any]] = {}
    kw = 0.0
    bom: dict[str, int] = {}
    for old, new in pairs:
        key = f"{old.name}->{new.name}"
        g = groups.setdefault(key, {"kind": kind_of(old.name, data), "n": 0})
        g["n"] += 1
        s0, s1 = machine_speed(old.name, data), machine_speed(new.name, data)
        if s0 > 0 and s1 > 0:
            g["speed_x"] = round(s1 / s0, 2)
        kw += entity_kw(new.name, data) - entity_kw(old.name, data)
        bom[new.name] = bom.get(new.name, 0) + 1
    return {"groups": groups, "delta_kw": round(kw, 1), "bom": dict(sorted(bom.items()))}


def _solar_mult(budget: dict[str, Any], data: GameData, surface: str | None) -> float:
    if budget.get("surface_solar_mult") is not None:
        return max(0.0, float(budget["surface_solar_mult"]))
    surf = surface or (str(budget["surface"]) if budget.get("surface") else None)
    if surf:
        props = data.surface_properties(surf)
        return max(0.0, float(props.get("solar-power", 100.0)) / 100.0)
    return 1.0


def power_capacity_w(budget: dict[str, Any], data: GameData, surface: str | None = None) -> float:
    """发电机组满载出力（兼容原版与 Space Age 全行星能源）：
    - 蒸汽机受锅炉数量限制（1 锅炉带 2 蒸汽机）；
    - 汽轮机：有 Vulcanus 硫酸中和（acid_steam_plants > 0）时不按热交换器截断；
      否则按热交换器（每台 10 MW）截断，纯加热塔供热时再受加热塔热功率（每座 40 MW）限制；
    - 太阳能板按星球光照倍率 surface_solar_mult（Vulcanus 4.0 / Gleba 0.5 / Fulgora 0.2 / Aquilo 0.01）
      和全天稳态模型折算；
    - 聚变发电机按聚变反应堆数量（每座基础 100 MW）折算；
    - Fulgora 避雷针 / 避雷收集器结合蓄电池组估算稳态发电能力。
    """
    from server.geometry.templates.solar import AVG, PANEL_KW, storage_per_panel_mj, sustain_kw, ACC_MJ

    gens = budget.get("generators") or {}
    if not isinstance(gens, dict):
        gens = {}
    solar_mult = _solar_mult(budget, data, surface)
    steam_w, steam_n, turb_w, fusion_w, other = 0.0, 0, 0.0, 0.0, 0.0
    accs_raw = budget.get("accumulators")
    has_gen_lightning = ("lightning-rod" in gens) or ("lightning-collector" in gens)
    lightning_rods = 0 if has_gen_lightning else int(budget.get("lightning_rods") or 0)
    lightning_collectors = 0 if has_gen_lightning else int(budget.get("lightning_collectors") or 0)
    lightning_generic = 0 if has_gen_lightning else int(budget.get("lightning_attractors") or 0)

    for name, g in gens.items():
        if not isinstance(g, dict):
            continue
        if name == "steam-engine":
            steam_w += float(g.get("w", 0.0))
            steam_n += int(g.get("n", 0))
        elif name == "steam-turbine":
            turb_w += float(g.get("w", 0.0))
        elif name == "fusion-generator":
            w = float(g.get("w", 0.0))
            n = int(g.get("n", 0))
            fusion_w += w if w > 0 else n * FUSION_GEN_W
        elif name == "lightning-rod":
            lightning_rods += int(g.get("n", 0))
        elif name == "lightning-collector":
            lightning_collectors += int(g.get("n", 0))
        elif name == "solar-panel":
            # 2.1.24 实测：Mod 读太阳能板原型的最大出力是 0，所以按块数算，不用 w
            n_p = int(g.get("n", 0))
            if n_p <= 0 or solar_mult <= 0:
                continue
            if accs_raw is None:
                other += n_p * PANEL_KW * solar_mult * 1000.0 * AVG
            elif abs(solar_mult - 1.0) < 1e-9:
                other += sustain_kw(n_p, int(accs_raw)) * 1000.0
            else:
                # 昼夜蓄电池约束按光照倍率缩放单板峰值功率
                accs = int(accs_raw)
                lo, hi = 0.0, AVG
                for _ in range(40):
                    mid = (lo + hi) / 2.0
                    if n_p * solar_mult * storage_per_panel_mj(mid, 840) <= accs * ACC_MJ + 1e-9:
                        lo = mid
                    else:
                        hi = mid
                other += n_p * PANEL_KW * solar_mult * lo * 1000.0
        else:
            other += float(g.get("w", 0.0))

    if steam_n:
        per = steam_w / steam_n
        usable = min(steam_n, int(budget.get("boilers") or 0) * STEAM_ENGINE_PER_BOILER)
        steam_w = per * usable

    if turb_w:
        acid_plants = int(budget.get("acid_steam_plants") or 0)
        if acid_plants <= 0:
            # 汽轮机受热交换器（每台 10 MW）限制；两台汽轮机（11.64 MW）配一台热交换器时按 10 MW 计
            hxs = budget.get("heat_exchangers")
            if hxs is not None:
                turb_w = min(turb_w, int(hxs) * HX_THERMAL_W)
            # 纯加热塔供热（无核反应堆）时再受加热塔额定热功率限制（每座 40 MW）
            towers = int(budget.get("heating_towers") or 0)
            reactors = int(budget.get("reactors") or 0)
            if towers > 0 and reactors == 0:
                turb_w = min(turb_w, towers * HEATING_TOWER_THERMAL_W)

    if fusion_w:
        f_reactors = budget.get("fusion_reactors")
        if f_reactors is not None:
            per_r = float(budget.get("fusion_reactor_w") or FUSION_REACTOR_BASE_W)
            fusion_w = min(fusion_w, int(f_reactors) * per_r)

    lightning_w = 0.0
    if lightning_rods or lightning_collectors or lightning_generic:
        cap_light = (
            lightning_rods * LIGHTNING_ROD_AVG_W
            + lightning_collectors * LIGHTNING_COLLECTOR_AVG_W
            + lightning_generic * LIGHTNING_ROD_AVG_W
        )
        if accs_raw is not None:
            lightning_w = min(cap_light, int(accs_raw) * FULGORA_ACC_SUSTAIN_W)
        else:
            lightning_w = cap_light * 0.5

    return steam_w + turb_w + fusion_w + lightning_w + other
