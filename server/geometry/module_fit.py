"""给 AI 已建的机器补装插件：按配方分组，用多次状态采样判断每组卡在哪，挑让产出最高的插件组合。

模型（每组同一配方、同一种机器，n 台）：
- 合成能力 cap ∝ n × 速度倍数；产物 = 合成次数 × 产物倍数（1+产能）；
- 采样里“缺料”占比 ≥ STARVED 时，这组受原料限制：合成次数上限 L = 现在实际的合成次数（n × 现速度倍数 × 工作占比）；
- “出料堵”占比 ≥ BLOCKED 时，下游只吃这么多：产物上限 D = 现在实际的产物；
- 每种组合预测产物 = min(min(cap, L) × 产物倍数, D)，挑最大的；差不多时（<1%）选产能高的（省原料），再选耗电低的；
- 预测产物比现在（同一模型）低的组合不装（产能插件拖慢机器，机器本身是瓶颈时会降产）。

- 产量统计里某原料的产出 < 消耗 × (1-DEFICIT) 时，吃它的组是在吃传送带上的库存（采样看着“一直在干活”，
  其实撑不久），按 产出/消耗 的比例当原料上限；
- 某组主产物在已知的下游组里都不缺料（下游没人吃得下更多），同样当“出料堵”处理；
- policy=auto 时预测增产不到 MIN_GAIN 的组不装（插件贵、加耗电，而且装了产能插件以后就换不回速度插件）。

所以：一直在干活的组 → 速度插件；缺料的组 → 产能插件（同样的原料多出产物，只要机器还够快）；
堵料的组 → 产能插件（省上游原料），前提是装完还跟得上下游。
只用 available 里的插件；槽里已有插件时只考虑同类同档或更高档（和 Mod 里 module_diff 的规则一致）。
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from server.rules.gamedata import GameData

STARVED = 0.2
BLOCKED = 0.2
TIE = 0.01
DEFICIT = 0.05
MIN_GAIN = 0.02
POLICIES = ("auto", "speed", "prod", "efficiency")


def group_targets(samples: list[list[dict[str, Any]]]) -> dict[str, dict[str, Any]]:
    """多次 module_targets 采样 → 按 (配方/矿, 机器名) 分组：台数、各状态占比、实体列表（取最后一次）。"""
    groups: dict[str, dict[str, Any]] = {}
    if not samples:
        return groups
    last = samples[-1]
    for t in last:
        key = f"{t['k']}|{t['n']}"
        g = groups.setdefault(key, {"key": t["k"], "machine": t["n"], "recipe": t.get("r"), "type": t["t"],
                                    "ents": [], "status": Counter(), "w": float(t.get("w") or 0.0)})
        g["ents"].append(t)
    pos_key = {(t["n"], t["x"], t["y"]): f"{t['k']}|{t['n']}" for t in last}
    for smp in samples:
        for t in smp:
            k = pos_key.get((t["n"], t["x"], t["y"]))
            if k:
                groups[k]["status"][t["s"]] += 1
    for g in groups.values():
        tot = sum(g["status"].values()) or 1
        g["share"] = {k: v / tot for k, v in g["status"].items()}
        mods = Counter(tuple(e["mo"]) for e in g["ents"])
        top = list(mods.most_common(1)[0][0]) if mods else []
        g["current"] = top if any(top) else []
        g["n"] = len(g["ents"])
    return groups


def _product(g: dict[str, Any], data: GameData) -> str | None:
    if g.get("recipe") in data.recipes:
        prods = data.recipes[g["recipe"]].products
        return prods[0].name if prods else None
    key = g.get("key") or ""
    return key[5:] if key.startswith("mine:") else None


def flow_limits(groups: dict[str, dict[str, Any]], data: GameData, made: dict[str, float],
                used: dict[str, float] | None = None) -> None:
    """按产量统计给各组标上 supply（原料够用比例，<1 表示在吃库存）、short（缺的原料）、no_pull（下游不缺它）。

    made/used 是同一时间窗里每种物品的产出/消耗速度（游戏的产量统计）：消耗 > 产出 说明有组在吃库存，
    吃它的组按 产出/消耗 当原料上限。不用采样状态推算消耗——快配方（铜线 0.4 秒）的状态采样太抖。"""
    used = used or {}
    eats: dict[str, list[dict[str, Any]]] = {}
    for g in groups.values():
        r = data.recipes.get(g.get("recipe") or "")
        if r is None:
            continue
        for ing in r.ingredients:
            eats.setdefault(ing.name, []).append(g)
    for item, cons in eats.items():
        u, m = used.get(item, 0.0), made.get(item)
        if u <= 0 or m is None:
            continue
        ratio = m / u
        if ratio < 1 - DEFICIT:
            for g in cons:
                g["supply"] = min(g.get("supply", 1.0), ratio)
                g.setdefault("short", []).append(item)
    for g in groups.values():
        p = _product(g, data)
        cons = eats.get(p or "", [])
        if cons and not any(c["share"].get("starved", 0.0) >= STARVED or p in c.get("short", []) for c in cons):
            g["no_pull"] = True


def compatible(cur: list[str], want: list[str], data: GameData) -> bool:
    """槽里已有插件时，想装的必须是同类、同档或更高档（低档换高档）。"""
    for i, c in enumerate(cur):
        if not c:
            continue
        if i >= len(want):
            return False
        a, b = data.modules.get(c), data.modules.get(want[i])
        if a is None or b is None or a.category != b.category or b.tier < a.tier:
            return False
    return True


def candidates(data: GameData, machine: str, recipe: str | None, policy: str, available: list[str]) -> list[list[str]]:
    mspec = data.machine_of(machine)
    slots = mspec.module_slots if mspec is not None else 0
    if slots <= 0:
        return []
    best = {cat: data.best_module(cat, available) for cat in ("speed", "productivity", "efficiency")}
    fits = {cat: m for cat, m in best.items() if m and data.module_fits(m, machine, recipe)}
    if policy == "speed":
        return [[fits["speed"]] * slots] if "speed" in fits else []
    if policy == "efficiency":
        return [[fits["efficiency"]] * slots] if "efficiency" in fits else []
    if policy == "prod":
        if "productivity" in fits:
            return [[fits["productivity"]] * slots]
        return [[fits["speed"]] * slots] if "speed" in fits else []
    out: list[list[str]] = []
    p, s = fits.get("productivity"), fits.get("speed")
    for k in range(slots + 1):
        if k and not p:
            break
        if slots - k and not s:
            continue
        out.append([p] * k + [s] * (slots - k))   # type: ignore[list-item]
    return out


def _effective_out_mult(data: GameData, recipe: str | None, prod: float) -> float:
    """按配方主产物的催化剂比例折算有效产物倍数：催化剂部分不吃产能加成，仅非催化部分 (gross - catalyst) × (1+prod)。"""
    if not recipe or recipe not in data.recipes:
        return 1.0 + prod
    r = data.recipes[recipe]
    if not r.catalyst_out or not r.products:
        return 1.0 + prod
    primary = r.products[0].name
    base = r.gross(0.0).get(primary, 0.0)
    if base <= 0.0:
        return 1.0 + prod
    return r.gross(prod).get(primary, base) / base


def _eff(data: GameData, mods: list[str], machine: str, recipe: str | None) -> tuple[float, float, float]:
    e = data.effect([m for m in mods if m], machine if data.machine_of(machine) is not None else None, recipe)
    return e.speed_mult, _effective_out_mult(data, recipe, e.productivity), e.power_mult


def decide(g: dict[str, Any], data: GameData, policy: str, available: list[str]) -> dict[str, Any]:
    """一组的决定：{want, rel, why, delta_w}；want 为空表示不装。"""
    machine, recipe = g["machine"], g.get("recipe")
    mspec = data.machine_of(machine)
    if mspec is None or mspec.module_slots <= 0:
        return {"want": [], "why": "没有插件槽"}
    share = g["share"]
    if share.get("depleted", 0) > 0.5:
        return {"want": [], "why": "矿采完了"}
    if share.get("power", 0) > 0.3:
        return {"want": [], "why": "缺电"}
    cur = g["current"]
    sm0, om0, pm0 = _eff(data, cur, machine, recipe)
    w = share.get("working", 0.0)
    starved = share.get("starved", 0.0) >= STARVED
    blocked = share.get("blocked", 0.0) >= BLOCKED
    supply = min(1.0, g.get("supply", 1.0))
    short = supply < 1.0
    no_pull = bool(g.get("no_pull"))
    lim = sm0 * w * supply if (starved or short) else float("inf")   # 合成次数上限（以“1 台无插件满速”为单位 × n）
    dem = sm0 * w * om0 if (blocked or no_pull) else float("inf")     # 产物上限

    def predict(sm: float, om: float) -> float:
        return min(min(sm, lim) * om, dem)

    base = predict(sm0, om0)
    best: tuple[float, float, float] | None = None
    pick: list[str] = []
    for want in candidates(data, machine, recipe, policy, available):
        if not compatible(cur, want, data) or want == cur[:len(want)]:
            continue
        sm, om, pm = _eff(data, want, machine, recipe)
        out = predict(sm, om)
        key = (out, om, -pm)
        if best is None or out > best[0] * (1 + TIE) or (out >= best[0] * (1 - TIE) and (om, -pm) > best[1:]):
            best, pick = key, want
    state = ("缺料" if starved else f"原料不够（{'、'.join(g.get('short', []))} 只有需求的 {supply:.0%}，在吃库存）"
             if short else "堵料" if blocked else "下游不缺" if no_pull else "满负荷")
    if best is None:
        return {"want": [], "why": "已经装好" if cur else "没有可用的插件", "state": state}
    out, om, npm = best
    if base > 0 and out < base * (1 - 1e-3):
        return {"want": [], "why": f"会降产（{out / base - 1:+.0%}）", "state": state}
    rel = (out / base - 1) if base > 0 and base != float("inf") else 0.0
    if policy == "auto" and rel < MIN_GAIN:
        return {"want": [], "why": f"不增产（{rel:+.0%}）", "state": state}
    sm, _, pm = _eff(data, pick, machine, recipe)
    # 燃烧型机器（如 Space Age biochamber 烧营养素）不走电网，插件耗电增量不计入电网预算
    delta_w = g["w"] * (pm - pm0) * g["n"] if mspec.energy == "electric" else 0.0
    return {"want": pick, "rel": rel, "state": state,
            "speed_x": round(sm / sm0, 3), "out_x": round(om / om0, 3),
            "delta_w": delta_w, "why": ""}
