"""冶炼阵列：两侧混合输入带（矿 + 煤），中间共用一条成品带，物流向北（朝主总线）。

列（s 为熔炉边长，石炉/钢炉 2，电炉 3）：
    0 输入带A | 1 机械臂 | 2..1+s 熔炉 | 2+s 出料臂 | 3+s 成品带 | 4+s 出料臂 | 5+s..4+2s 熔炉 | 5+2s 机械臂 | 6+2s 输入带B
宽 7+2s。熔炉沿南北方向排列，第 k 座占第 1+k*s 行起的 s 行，机械臂都放在熔炉第一行。
电线杆每两座熔炉一组放在第二行的 1、2+s、5+2s 列。

输入口在底部（矿从南边矿场来），成品口在顶部第 0 行。往下加熔炉时旧实体位置都不变，
所以“动态扩展”只需要补新增的那几行（见 extend_smelting）。
"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field

from server.rules.gamedata import BEACON, GameData, bundled
from server.geometry.templates.base import E, N, W, Layout, Port

ORE_OF = {"iron-plate": "iron-ore", "copper-plate": "copper-ore", "stone-brick": "stone"}


class SmeltingSpec(BaseModel):
    product: str = "iron-plate"
    furnaces: int = Field(gt=0, description="熔炉总数（两侧平分，奇数时 A 侧多一座）")
    furnace: str = "stone-furnace"
    belt: str = "transport-belt"
    inserter: str = "inserter"
    pole: str = "small-electric-pole"
    fuel: str = "coal"
    inserter_stack: int = 1
    modules: list[str] = Field(default_factory=list)
    beacons: bool = False
    beacon_modules: list[str] = Field(default_factory=list)
    max_height: int = Field(default=64, ge=20, description="单列超限时自动横向折行成多列并排")


def furnaces_for(product: str, rate: float, furnace: str = "stone-furnace", data: GameData | None = None,
                 modules: list[str] | None = None, beacons: bool = False,
                 beacon_modules: list[str] | None = None) -> int:
    data = data or bundled()
    r = data.recipes[product]
    m = data.machines[furnace]
    use_b = bool(beacons and beacon_modules and data.can_beacon(furnace))
    ef = data.effect(modules or None, furnace, product,
                     beacon_modules=beacon_modules if use_b else None, beacons=1 if use_b else 0)
    per = m.speed * ef.speed_mult / r.time * next(p.amount for p in r.products if p.name == product) * ef.out_mult
    return math.ceil(rate / per - 1e-9)


def build_smelting(spec: SmeltingSpec, data: GameData | None = None) -> Layout:
    data = data or bundled()
    m = data.machines[spec.furnace]
    s = m.size[0]
    burner = m.energy == "burner"
    recipe = data.recipes[spec.product]
    if "smelting" not in recipe.categories:
        raise ValueError(f"{spec.product} 不是冶炼产物")
    ore = ORE_OF.get(spec.product) or recipe.ingredients[0].name
    n_a = math.ceil(spec.furnaces / 2)
    n_b = spec.furnaces // 2
    use_b = bool(spec.beacons and spec.beacon_modules and data.can_beacon(spec.furnace))
    if use_b and s < 3:
        raise ValueError(f"{spec.furnace} 尺寸 {m.size} 不支持外排插件塔冶炼模板")
    est_h = 1 + n_a * s + (3 if use_b else 0) + 1
    if est_h > spec.max_height and spec.furnaces > 2:
        from server.geometry.templates.direct_insertion import _fold_parallel_bays
        max_rows_side = max(1, (spec.max_height - (7 if use_b else 4)) // s)
        per_bay = max(2, max_rows_side * 2)
        cols = math.ceil(spec.furnaces / per_bay)
        counts = [spec.furnaces // cols + (1 if i < spec.furnaces % cols else 0) for i in range(cols)]
        subs = [build_smelting(spec.model_copy(update={"furnaces": n, "max_height": 10**6}), data) for n in counts]
        return _fold_parallel_bays(
            subs, spec.belt, spec.pole, data,
            name=f"smelting:{spec.product}", product=spec.product,
            info_base={
                "kind": "smelting", "furnaces": spec.furnaces, "ore": ore,
                "fuel_per_s": sum(float(sb.info.get("fuel_per_s", 0.0)) for sb in subs),
                "beacons": sum(int(sb.info.get("beacons", 0)) for sb in subs),
            },
        )
    shift = 3 if use_b else 0
    c_bw = 0
    c_in_a, c_ins_a, c_fa, c_out_a, c_out = shift, 1 + shift, 2 + shift, 2 + s + shift, 3 + s + shift
    c_out_b, c_fb, c_ins_b, c_in_b = 4 + s + shift, 5 + s + shift, 5 + 2 * s + shift, 6 + 2 * s + shift
    c_be = 7 + 2 * s + shift

    mods = list(spec.modules) if spec.modules and m.module_slots > 0 else []
    ef = data.effect(mods or None, spec.furnace, spec.product,
                     beacon_modules=spec.beacon_modules if use_b else None, beacons=1 if use_b else 0)
    per_craft = m.speed * ef.speed_mult / recipe.time
    ore_per = per_craft * next(a.amount for a in recipe.ingredients)
    out_per = per_craft * next(p.amount for p in recipe.products) * ef.out_mult
    fuel_per = (m.power_w or 0) * ef.power_mult / data.fuel_values[spec.fuel] if burner else 0.0
    ins_cap = data.inserters[spec.inserter].items_per_s(spec.inserter_stack)
    double_in = s >= 3 and ore_per > ins_cap - 1e-9
    double_out = s >= 3 and out_per > ins_cap - 1e-9

    b_ys_a = ([1] if n_a < 3 else [1 + 3 * g + 3 for g in range(0, n_a, 3)]) if (use_b and n_a) else []
    b_ys_b = ([1] if n_b < 3 else [1 + 3 * g + 3 for g in range(0, n_b, 3)]) if (use_b and n_b) else []
    bottom_a = max(1 + n_a * s, max((by + 3 for by in b_ys_a), default=0))
    bottom_b = max(1 + n_b * s, max((by + 3 for by in b_ys_b), default=0)) if n_b else 0
    bottom = max(bottom_a, bottom_b)
    lay = Layout(name=f"smelting:{spec.product}")

    lay.belt_line(data, spec.belt, [(c_in_a, y) for y in range(1, bottom + 1)], N, role="in")
    if n_b:
        lay.belt_line(data, spec.belt, [(c_in_b, y) for y in range(1, bottom + 1)], N, role="in")
    last_row = 1 + (n_a - 1) * s + (2 if double_out else 0)
    lay.belt_line(data, spec.belt, [(c_out, y) for y in range(0, last_row + 1)], N, role="out")

    last_pole_a = -10
    for k in range(n_a):
        r = 1 + k * s
        lay.place(data, spec.furnace, c_fa, r, smelts=spec.product, modules=list(mods) if mods else None)
        lay.place(data, spec.inserter, c_ins_a, r, W)      # 从输入带A取（西）放进熔炉
        lay.place(data, spec.inserter, c_out_a, r, W)      # 从熔炉取（西）放到成品带
        if double_in:
            lay.place(data, spec.inserter, c_ins_a, r + 2, W)
        if double_out:
            lay.place(data, spec.inserter, c_out_a, r + 2, W)
        if k % 2 == 0 or double_in or double_out or use_b:
            lay.place(data, spec.pole, c_ins_a, r + 1, role="power")
            lay.place(data, spec.pole, c_out_a, r + 1, role="power")
            last_pole_a = r + 1
    last_pole_b = -10
    for k in range(n_b):
        r = 1 + k * s
        lay.place(data, spec.furnace, c_fb, r, smelts=spec.product, modules=list(mods) if mods else None)
        lay.place(data, spec.inserter, c_out_b, r, E)      # 从熔炉B取（东）放到成品带
        lay.place(data, spec.inserter, c_ins_b, r, E)      # 从输入带B取（东）放进熔炉
        if double_in:
            lay.place(data, spec.inserter, c_ins_b, r + 2, E)
        if double_out:
            lay.place(data, spec.inserter, c_out_b, r + 2, E)
        if k % 2 == 0 or double_in or double_out or use_b:
            lay.place(data, spec.pole, c_ins_b, r + 1, role="power")
            last_pole_b = r + 1
    for by in b_ys_a:
        lay.place(data, BEACON, c_bw, by, N, modules=list(spec.beacon_modules), role="beacon")
    for by in b_ys_b:
        lay.place(data, BEACON, c_be, by, N, modules=list(spec.beacon_modules), role="beacon")
    if b_ys_a and b_ys_a[-1] + 1 > last_pole_a + 2:
        yp = last_pole_a
        while yp < b_ys_a[-1] + 1:
            yp = min(b_ys_a[-1] + 1, yp + 6)
            lay.place(data, spec.pole, c_ins_a, yp, role="power")
    if b_ys_b and b_ys_b[-1] + 1 > last_pole_b + 2:
        yp = last_pole_b
        while yp < b_ys_b[-1] + 1:
            yp = min(b_ys_b[-1] + 1, yp + 6)
            lay.place(data, spec.pole, c_ins_b, yp, role="power")

    items = [ore, spec.fuel] if burner else [ore]
    def split(n: int) -> dict[str, float]:
        return {ore: n * ore_per, spec.fuel: n * fuel_per} if burner else {ore: n * ore_per}

    lay.ports.append(Port(kind="in", name="in_a", items=items, x=c_in_a, y=bottom, d=N, external=True,
                          rate=n_a * (ore_per + fuel_per), split=split(n_a)))
    if n_b:
        lay.ports.append(Port(kind="in", name="in_b", items=items, x=c_in_b, y=bottom, d=N, external=True,
                              rate=n_b * (ore_per + fuel_per), split=split(n_b)))
    out_rate = spec.furnaces * out_per
    lay.ports.append(Port(kind="out", name="out", items=[spec.product], x=c_out, y=0, d=N, rate=out_rate))
    cap = data.belts[spec.belt].items_per_s
    if out_rate > cap + 1e-9:
        lay.warnings.append(f"成品 {out_rate:g}/s 超过一条 {spec.belt}（{cap:g}/s）")
    if burner and n_a * ore_per > cap / 2 + 1e-9:
        lay.warnings.append(f"A 侧矿石 {n_a * ore_per:g}/s 超过混合带单侧车道 {cap / 2:g}/s")
    if not burner and n_a * ore_per > cap + 1e-9:
        lay.warnings.append(f"A 侧矿石 {n_a * ore_per:g}/s 超过一条 {spec.belt}（{cap:g}/s）")
    # 机械臂吞吐核对（电炉超过单臂上限时已自动补第 2 只机械臂）
    eff_in_cap = ins_cap * (2 if double_in else 1)
    eff_out_cap = ins_cap * (2 if double_out else 1)
    if ore_per > eff_in_cap + 1e-9:
        lay.warnings.append(f"{spec.inserter} 进料约 {eff_in_cap:.2f}/s，跟不上单座熔炉 {ore_per:.2f}/s")
    if out_per > eff_out_cap + 1e-9:
        lay.warnings.append(f"{spec.inserter} 出料约 {eff_out_cap:.2f}/s，跟不上单座熔炉 {out_per:.2f}/s")
    width = 7 + 2 * s + (3 if b_ys_a else 0) + (3 if b_ys_b else 0)
    lay.info = {"kind": "smelting", "furnaces": spec.furnaces, "rate": out_rate, "ore": ore,
                "fuel_per_s": fuel_per * spec.furnaces, "width": width,
                "beacons": len(b_ys_a) + len(b_ys_b)}
    return lay


def extend_smelting(old: SmeltingSpec, extra: int, data: GameData | None = None) -> tuple[Layout, Layout]:
    """在已有冶炼阵列底部追加 extra 座熔炉。返回 (新的完整布局, 需要新增的实体)。

    旧布局里的实体在新布局中位置不变（输入带只是往南延长），所以只建新增部分即可；
    函数会核对这一点，不成立就抛错，避免误拆。
    """
    data = data or bundled()
    before = build_smelting(old, data)
    upd: dict[str, object] = {"furnaces": old.furnaces + extra}
    if int(before.info.get("columns") or 1) == 1:
        upd["max_height"] = 10**6
    new_spec = old.model_copy(update=upd)
    after = build_smelting(new_spec, data)
    key = lambda e: (e.name, e.x, e.y, e.d, e.recipe, e.smelts)  # noqa: E731
    have = {key(e) for e in after.entities}
    missing = [e for e in before.entities if key(e) not in have]
    if missing:
        raise ValueError(f"扩展后有 {len(missing)} 个旧实体位置变了，不能只增量建造")
    old_keys = {key(e) for e in before.entities}
    delta = Layout(name=after.name + ":extend", entities=[e for e in after.entities if key(e) not in old_keys])
    return after, delta
