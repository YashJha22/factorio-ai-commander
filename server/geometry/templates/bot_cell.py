"""Bot 模块化生产单元（bot_cell）与全自动无人机商业街（bot_mall）。

设计原则（Factorio 2.1 + Space Age）：
- 零传送带：每台机器南侧配 1 座蓝箱（requester-chest，写入 2.1 `req` 物流请求与可选 `trash_unreq`）+ 1 座红箱（passive-provider-chest），
  出料机械臂配无线物流网限产条件 `lcond = (product, "<", stock_limit)`，满额自动停机，无需拉红线；
- 支持 1~8 种固体原料配方，覆盖原版组装机 1/2/3 以及 SA 铸造厂（5×5）、电磁厂（4×4）、生物室（3×3）、低温厂（5×5）；
- 支持 0 / 1 / 4 座插件塔（精确匹配 2.1 `1.5/√n` 递减公式，零跨机串扰）；
- Gleba 生物室与易腐配方自动请求营养物燃料、开启蓝箱 `trash_unreq=True`，并在机器东侧加装 `spoilage` 优先清理臂 + 主动供货箱；
- Aquilo 可选叠加 `add_heat_pipes` 防冻热管网（所有会结冰的机器、机械臂、插件塔与指令平台均贴热管且单网连通）；
- 全模板保证 0 碰撞、单连通供电网、通过 `simulate_flow` 离线物料流校验。
"""

from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, Field

from server.rules.gamedata import BEACON, BEACON_SLOTS, GameData, bundled
from server.geometry.templates.base import (
    E,
    N,
    S,
    W,
    Entity,
    Layout,
    check_power,
)
from server.geometry.templates.beacon import beacons_covering
from server.geometry.templates.platform import ROBOPORT, ROBOPORT_LINK, ROBOPORT_RANGE, STACKS
from server.geometry.templates.sa_machines import (
    BIOCHAMBER,
    CRYO,
    EMP,
    FOUNDRY,
    add_heat_pipes,
    ensure_connected_power,
)

REQUESTER = "requester-chest"
PROVIDER = "passive-provider-chest"
ACTIVE_PROVIDER = "active-provider-chest"
STORAGE = "storage-chest"
BUFFER = "buffer-chest"

# Gleba / Space Age 已知易腐物品（兼容离线数据里未填 spoil_ticks 的情况）
KNOWN_PERISHABLES: frozenset[str] = frozenset({
    "yumako",
    "jellynut",
    "yumako-mash",
    "jelly",
    "bioflux",
    "nutrients",
    "pentapod-egg",
    "biter-egg",
    "agricultural-science-pack",
    "iron-bacteria",
    "copper-bacteria",
    "raw-fish",
})

# 四档全自动无人机商业街清单（均为纯固体配方，覆盖带/臂/杆/机/防/填/轨/机网/塔）
MALL_TIERS: dict[str, list[str]] = {
    "early": [
        # 传送带家族
        "transport-belt", "underground-belt", "splitter",
        # 机械臂
        "inserter", "long-handed-inserter",
        # 电线杆
        "small-electric-pole", "medium-electric-pole",
        # 制造与采集
        "assembling-machine-1", "stone-furnace", "electric-mining-drill",
        # 防御与维修
        "gun-turret", "stone-wall", "firearm-magazine", "repair-pack",
        # 管道与填海
        "pipe", "pipe-to-ground", "landfill",
        # 物流基础箱
        "passive-provider-chest", "storage-chest",
    ],
    "mid": [
        # 传送带家族
        "fast-transport-belt", "fast-underground-belt", "fast-splitter",
        # 机械臂
        "fast-inserter", "long-handed-inserter", "bulk-inserter",
        # 电线杆
        "medium-electric-pole", "big-electric-pole",
        # 制造与采集
        "assembling-machine-2", "steel-furnace", "chemical-plant", "electric-mining-drill",
        # 防御与维修
        "gun-turret", "laser-turret", "stone-wall", "piercing-rounds-magazine", "radar", "repair-pack",
        # 管道与填海
        "pipe", "pipe-to-ground", "pump", "storage-tank", "landfill",
        # 铁路基建
        "rail", "rail-signal", "rail-chain-signal", "train-stop",
        # 机器人集群与物流箱
        "roboport", "logistic-robot", "construction-robot",
        "requester-chest", "passive-provider-chest", "storage-chest", "buffer-chest",
    ],
    "late": [
        # 传送带家族
        "fast-transport-belt", "fast-underground-belt", "fast-splitter",
        # 机械臂
        "fast-inserter", "long-handed-inserter", "bulk-inserter",
        # 电网与变电站
        "medium-electric-pole", "big-electric-pole", "substation",
        # 高阶制造与熔炼
        "assembling-machine-3", "electric-furnace", "chemical-plant", "electric-mining-drill",
        # 防线与弹药
        "laser-turret", "flamethrower-turret", "stone-wall", "gate",
        "uranium-rounds-magazine", "radar", "repair-pack",
        # 管道、填海、悬崖炸药与热管
        "pipe", "pipe-to-ground", "pump", "storage-tank",
        "landfill", "cliff-explosives", "heat-pipe",
        # 铁路基建
        "rail", "rail-signal", "rail-chain-signal", "train-stop",
        # 机器人集群与物流箱
        "roboport", "logistic-robot", "construction-robot",
        "requester-chest", "passive-provider-chest", "storage-chest",
        "buffer-chest", "active-provider-chest",
        # 插件塔与光伏
        "beacon", "solar-panel", "accumulator",
    ],
    "space_age": [
        # 传送带家族
        "fast-transport-belt", "fast-underground-belt", "fast-splitter",
        # 机械臂（含堆叠臂）
        "fast-inserter", "bulk-inserter", "stack-inserter",
        # 电网与变电站
        "medium-electric-pole", "big-electric-pole", "substation",
        # 制造、熔炼与 SA 特种厂
        "assembling-machine-3", "electric-furnace",
        "electromagnetic-plant", "cryogenic-plant", "recycler",
        # 防线、火箭炮塔与避雷
        "laser-turret", "rocket-turret", "stone-wall",
        "uranium-rounds-magazine", "radar", "repair-pack", "lightning-rod",
        # 填海、悬崖炸药、太空地基与热力
        "pipe", "pipe-to-ground", "landfill", "cliff-explosives",
        "space-platform-foundation", "heat-pipe", "heating-tower",
        # 铁路与高架桥墩/坡道
        "rail", "rail-signal", "rail-chain-signal", "train-stop",
        "rail-ramp", "rail-support",
        # 机器人集群与物流箱
        "roboport", "logistic-robot", "construction-robot",
        "requester-chest", "passive-provider-chest", "storage-chest",
        "buffer-chest", "active-provider-chest",
        # 插件塔与光伏
        "beacon", "solar-panel", "accumulator",
    ],
}

ALL_MALL_ITEMS: frozenset[str] = frozenset(it for items in MALL_TIERS.values() for it in items)

MALL_DEFAULT_STOCKS: dict[str, int] = {
    "transport-belt": 400,
    "fast-transport-belt": 400,
    "underground-belt": 100,
    "fast-underground-belt": 100,
    "splitter": 50,
    "fast-splitter": 50,
    "inserter": 100,
    "fast-inserter": 100,
    "long-handed-inserter": 100,
    "bulk-inserter": 100,
    "stack-inserter": 100,
    "small-electric-pole": 100,
    "medium-electric-pole": 100,
    "big-electric-pole": 100,
    "substation": 50,
    "assembling-machine-1": 50,
    "assembling-machine-2": 50,
    "assembling-machine-3": 50,
    "stone-furnace": 50,
    "steel-furnace": 50,
    "electric-furnace": 50,
    "chemical-plant": 30,
    "electric-mining-drill": 50,
    "electromagnetic-plant": 20,
    "cryogenic-plant": 20,
    "recycler": 20,
    "gun-turret": 50,
    "laser-turret": 50,
    "flamethrower-turret": 30,
    "rocket-turret": 30,
    "stone-wall": 200,
    "gate": 50,
    "firearm-magazine": 400,
    "piercing-rounds-magazine": 400,
    "uranium-rounds-magazine": 400,
    "radar": 20,
    "repair-pack": 100,
    "lightning-rod": 50,
    "pipe": 200,
    "pipe-to-ground": 100,
    "pump": 20,
    "storage-tank": 20,
    "landfill": 500,
    "cliff-explosives": 50,
    "space-platform-foundation": 500,
    "heat-pipe": 100,
    "heating-tower": 10,
    "rail": 500,
    "rail-signal": 100,
    "rail-chain-signal": 100,
    "train-stop": 20,
    "rail-ramp": 20,
    "rail-support": 50,
    "roboport": 20,
    "logistic-robot": 200,
    "construction-robot": 100,
    "requester-chest": 50,
    "passive-provider-chest": 50,
    "storage-chest": 50,
    "buffer-chest": 50,
    "active-provider-chest": 50,
    "beacon": 50,
    "solar-panel": 50,
    "accumulator": 50,
}

# 自动选机偏好顺序（普通配方优先组装机，SA 专属类别落到对应 SA 特种厂）
_DEFAULT_MACHINE_ORDER: tuple[str, ...] = (
    "assembling-machine-3",
    "assembling-machine-2",
    "assembling-machine-1",
    EMP,
    BIOCHAMBER,
    FOUNDRY,
    CRYO,
    "electric-furnace",
    "centrifuge",
    "chemical-plant",
)


class BotCellError(ValueError):
    """Bot 单元或商业街参数/配方非法。"""


def default_stock_limit(item: str, data: GameData) -> int:
    """红箱无线限产默认库存上限：优先取商业街预置，否则取 2 组堆叠（至少 10 件）。"""
    if item in MALL_DEFAULT_STOCKS:
        return MALL_DEFAULT_STOCKS[item]
    it = data.items.get(item)
    stack = it.stack_size if it is not None and it.stack_size > 0 else STACKS.get(item, 50)
    return max(10, 2 * stack)


def is_perishable_recipe(recipe: str, machine: str, data: GameData) -> bool:
    """判断该配方/机器是否涉及易腐物（生物室或原料/产物含腐败计时），需开启清腐。"""
    if machine == BIOCHAMBER:
        return True
    r = data.recipes.get(recipe)
    if r is None:
        return False
    for a in (*r.ingredients, *r.products):
        if a.type != "item":
            continue
        if a.name in KNOWN_PERISHABLES:
            return True
        it = data.items.get(a.name)
        if it is not None and it.spoil_ticks > 0:
            return True
    return False


def pick_bot_machine(
    recipe: str,
    data: GameData,
    preferred: str | None = None,
    *,
    require_beacon: bool = False,
) -> str:
    """为纯固体配方挑选合法的制造机（支持原版组装机及 SA 四大特种厂）。"""
    r = data.recipes.get(recipe)
    if r is None:
        raise BotCellError(f"没有配方 {recipe}")
    rcats = set(r.categories)

    if preferred is not None:
        m = data.machine_of(preferred)
        if m is None:
            raise BotCellError(f"未知机器类型 {preferred}")
        if rcats and m.categories and not (rcats & set(m.categories)):
            raise BotCellError(
                f"{preferred} 不支持配方 {recipe}（配方类别 {sorted(rcats)}，机器类别 {sorted(m.categories)}）"
            )
        if require_beacon and not data.can_beacon(preferred):
            raise BotCellError(f"{preferred} 没有插件槽，无法接受插件塔加成")
        return preferred

    for cand in _DEFAULT_MACHINE_ORDER:
        m = data.machine_of(cand)
        if m is None:
            continue
        if require_beacon and not data.can_beacon(cand):
            continue
        if not rcats or not m.categories or (rcats & set(m.categories)):
            return cand
    # 回退扫描全部机器
    for name in sorted({*data.machines, *data.sa_machines}):
        m = data.machine_of(name)
        if m is None or m.type == "mining-drill":
            continue
        if require_beacon and not data.can_beacon(name):
            continue
        if not rcats or not m.categories or (rcats & set(m.categories)):
            return name
    raise BotCellError(f"找不到能制作配方 {recipe} 的机器（类别 {sorted(rcats)}）")


_STACK_FALLBACK: dict[str, int] = {
    "low-density-structure": 10,
    "rocket-fuel": 10,
    "nuclear-fuel": 1,
    "satellite": 1,
    "rocket-silo": 1,
    "spidertron": 1,
    "cargo-landing-pad": 1,
    "nuclear-reactor": 10,
    "roboport": 10,
    "cargo-bay": 10,
    "thruster": 10,
    "beacon": 20,
    "foundry": 20,
    "electromagnetic-plant": 20,
    "cryogenic-plant": 20,
    "biochamber": 20,
    "recycler": 20,
    "iron-plate": 100,
    "copper-plate": 100,
    "steel-plate": 100,
    "stone-brick": 100,
    "iron-gear-wheel": 100,
    "plastic-bar": 100,
    "processing-unit": 100,
    "copper-cable": 200,
    "electronic-circuit": 200,
    "advanced-circuit": 200,
    "battery": 200,
}


def _item_stack_size(item: str, data: GameData) -> int:
    it = data.items.get(item)
    if it is not None and it.stack_size > 0:
        return it.stack_size
    if item in _STACK_FALLBACK:
        return _STACK_FALLBACK[item]
    return STACKS.get(item, 50)


def _validate_reach1_inserter(inserter: str, data: GameData) -> None:
    ins = data.inserter_of(inserter)
    if ins is None:
        raise BotCellError(f"未知机械臂 {inserter}")
    if ins.reach != 1:
        raise BotCellError(f"bot_cell / bot_mall 要求臂长为 1 的机械臂，{inserter} 臂长为 {ins.reach}")


def _cap_requester_stacks(
    req: dict[str, int],
    qty_by_item: dict[str, float],
    data: GameData,
    *,
    max_slots: int = 46,
) -> tuple[dict[str, int], bool]:
    """防止单座 48 格蓝箱因高耗料配方溢满死锁：超过 max_slots 格时按比例压缩时间缓冲（至少保底 1 次配方量）。"""
    def total_slots(m: dict[str, int]) -> int:
        return sum(math.ceil(cnt / max(1, _item_stack_size(it, data))) for it, cnt in m.items() if cnt > 0)

    if total_slots(req) <= max_slots:
        return req, False

    # 先尝试缩减超过 2× 配方量的缓冲部分；若仍超槽再缩减到 1× 配方量以上
    out = dict(req)
    for floor_mult in (2.0, 1.0):
        floors = {
            it: max(1, int(math.ceil(qty_by_item[it] * floor_mult))) if it in qty_by_item else min(out[it], 20)
            for it in out
        }
        floor_slots = total_slots(floors)
        if floor_slots >= max_slots:
            out = dict(floors)
            continue
        cur_slots = total_slots(out)
        if cur_slots <= max_slots:
            return out, True
        avail = max_slots - floor_slots
        excess = max(1, cur_slots - floor_slots)
        scale = avail / excess
        scaled: dict[str, int] = {}
        for it, cnt in out.items():
            fl = floors[it]
            scaled[it] = max(fl, fl + int(math.floor((cnt - fl) * scale)))
        out = scaled
        # 逐项微调确保严格 <= max_slots
        while total_slots(out) > max_slots:
            reducible = [it for it, cnt in out.items() if cnt > floors[it]]
            if not reducible:
                break
            worst = max(reducible, key=lambda it: math.ceil(out[it] / max(1, _item_stack_size(it, data))))
            st = max(1, _item_stack_size(worst, data))
            cur_st = math.ceil(out[worst] / st)
            out[worst] = max(floors[worst], (cur_st - 1) * st)
        if total_slots(out) <= max_slots:
            return out, True
    return out, True


def compute_requester_counts(
    recipe: str,
    rate_per_machine: float,
    data: GameData,
    *,
    buffer_seconds: float = 15.0,
    out_mult: float = 1.0,
    machine: str | None = None,
    power_mult: float = 1.0,
    nutrient_buffer: int = 40,
    product: str | None = None,
) -> dict[str, int]:
    """计算单台机器蓝箱的每种物品请求量：`max(2 × recipe_qty, ceil(ing_rate × buffer_seconds))`。

    生物室自动附带营养物（`nutrients`）燃料请求；其他燃烧型机器附带对应燃料请求。
    """
    r = data.recipes.get(recipe)
    if r is None:
        raise BotCellError(f"没有配方 {recipe}")
    so_out = [a for a in r.products if a.type == "item"]
    if not so_out:
        raise BotCellError(f"配方 {recipe} 没有固体产物")
    if product is not None:
        if not any(a.name == product for a in so_out):
            raise BotCellError(f"配方 {recipe} 不产出 {product}（固体产物：{[a.name for a in so_out]}）")
        main_prod = product
    else:
        main_prod = so_out[0].name
    prod_bonus = max(0.0, out_mult - 1.0)
    gross_main = r.gross(prod_bonus).get(main_prod, sum(a.amount for a in so_out if a.name == main_prod))
    craft_s = max(0.0, rate_per_machine) / max(gross_main, 1e-9)

    qty_by_item: dict[str, float] = {}
    for a in r.ingredients:
        if a.type == "item":
            qty_by_item[a.name] = qty_by_item.get(a.name, 0.0) + a.amount

    req: dict[str, int] = {}
    for item, qty in qty_by_item.items():
        ing_rate = craft_s * qty
        req[item] = max(int(math.ceil(2.0 * qty)), int(math.ceil(ing_rate * buffer_seconds)))

    if machine is not None:
        m = data.machine_of(machine)
        if m is not None and m.energy == "burner":
            if "nutrients" in m.fuel_categories:
                pw = m.power_w or 500_000.0
                fv = data.fuel_values.get("nutrients") or (
                    data.items["nutrients"].fuel_value_j if "nutrients" in data.items and data.items["nutrients"].fuel_value_j > 0 else 2_000_000.0
                )
                nut_rate = (pw * max(power_mult, 0.2)) / max(fv, 1.0)
                nut_need = max(int(nutrient_buffer), int(math.ceil(nut_rate * buffer_seconds)))
                req["nutrients"] = max(req.get("nutrients", 0), nut_need)
            elif "food" in m.fuel_categories:
                req["bioflux"] = max(req.get("bioflux", 0), 20)
            else:
                req["coal"] = max(req.get("coal", 0), 20)
    return req


class BotCellSpec(BaseModel):
    """单个或多个并排 Bot 模块化生产单元的参数。"""

    recipe: str
    product: str | None = None
    rate: float = Field(default=0.5, gt=0)
    machines: int | None = Field(default=None, ge=1, le=64)
    machine: str | None = None
    inserter: str = "fast-inserter"
    pole: str = "medium-electric-pole"
    requester_chest: str = REQUESTER
    provider_chest: str = PROVIDER
    spoilage_chest: str = ACTIVE_PROVIDER
    stock_limit: int | None = Field(default=None, ge=1)
    buffer_seconds: float = Field(default=15.0, gt=0)
    modules: list[str] = Field(default_factory=list)
    beacons: Literal[0, 1, 4] = 0
    beacon_modules: list[str] = Field(default_factory=list)
    aquilo_heat: bool = False
    trash_unreq: bool = False
    quality: str | None = None
    nutrient_buffer: int = Field(default=40, ge=1)


def _resolve_beacon_modules(spec_mods: list[str], data: GameData) -> list[str]:
    if spec_mods:
        if len(spec_mods) > BEACON_SLOTS:
            raise BotCellError(f"插件塔最多 {BEACON_SLOTS} 个槽，给了 {len(spec_mods)} 个")
        for m in spec_mods:
            if not data.beacon_module_fits(m):
                raise BotCellError(f"{m} 不能装进插件塔")
        return list(spec_mods)
    picked = data.pick_beacon_modules(list(data.modules), "speed")
    if picked:
        return picked
    if "speed-module" in data.modules:
        return ["speed-module"] * BEACON_SLOTS
    raise BotCellError("游戏数据里没有可用的速度插件")


def build_bot_cell(spec: BotCellSpec, data: GameData | None = None) -> Layout:
    """构建零传送带 Bot 模块化生产单元：蓝箱请求 + 机器 + 红箱无线限产 + 可选 0/1/4 插件塔 + Gleba 清腐 + Aquilo 热管。"""
    data = data or bundled()
    r = data.recipes.get(spec.recipe)
    if r is None:
        raise BotCellError(f"没有配方 {spec.recipe}")
    fl_in = [a for a in r.ingredients if a.type == "fluid"]
    fl_out = [a for a in r.products if a.type == "fluid"]
    if fl_in or fl_out:
        raise BotCellError(
            f"配方 {spec.recipe} 含流体（入 {[a.name for a in fl_in]} / 出 {[a.name for a in fl_out]}），"
            "bot_cell 仅支持纯固体配方"
        )
    so_in = [a for a in r.ingredients if a.type == "item"]
    so_out = [a for a in r.products if a.type == "item"]
    if not (1 <= len(so_in) <= 8):
        raise BotCellError(f"配方 {spec.recipe} 有 {len(so_in)} 种固体原料，bot_cell 支持 1~8 种")
    if not so_out:
        raise BotCellError(f"配方 {spec.recipe} 没有固体产物")
    if spec.beacons not in (0, 1, 4):
        raise BotCellError(f"beacons 只能为 0、1 或 4，不是 {spec.beacons}")
    if spec.pole not in data.poles:
        raise BotCellError(f"未知电线杆 {spec.pole}")
    if spec.pole == "big-electric-pole":
        raise BotCellError("big-electric-pole 仅适合远程输电，局部供电请使用 small-electric-pole / medium-electric-pole / substation")
    _validate_reach1_inserter(spec.inserter, data)

    m_name = pick_bot_machine(spec.recipe, data, spec.machine, require_beacon=spec.beacons > 0)
    m_obj = data.machine_of(m_name)
    assert m_obj is not None
    mw, mh = data.size_of(m_name)
    if mw < 3 or mh < 3:
        raise BotCellError(f"{m_name} 尺寸 {mw}×{mh} 过小，bot_cell 要求机器至少 3×3")

    bmods = _resolve_beacon_modules(spec.beacon_modules, data) if spec.beacons > 0 else []
    ef = data.effect(
        spec.modules or None,
        m_name,
        spec.recipe,
        beacon_modules=bmods if spec.beacons > 0 else None,
        beacons=spec.beacons,
    )
    if spec.product is not None:
        if not any(a.name == spec.product for a in so_out):
            raise BotCellError(f"配方 {spec.recipe} 不产出 {spec.product}（固体产物：{[a.name for a in so_out]}）")
        main_prod = spec.product
    else:
        main_prod = so_out[0].name
    byproducts = sorted({a.name for a in so_out if a.name != main_prod})
    gross_main = r.gross(ef.productivity).get(main_prod, sum(a.amount for a in so_out if a.name == main_prod))
    per_machine_rate = m_obj.speed * ef.speed_mult / max(r.time, 1e-9) * gross_main
    n = spec.machines if spec.machines is not None else max(1, math.ceil(spec.rate / max(per_machine_rate, 1e-9) - 1e-9))

    perishable = is_perishable_recipe(spec.recipe, m_name, data)
    trash_unreq = bool(spec.trash_unreq or perishable)
    stock_limit = spec.stock_limit if spec.stock_limit is not None else default_stock_limit(main_prod, data)

    # 若显式指定机器台数，则按满速单机产率配蓝箱缓冲，防止高速/插件塔机器断料
    rate_per_m = max(spec.rate / n, per_machine_rate) if spec.machines is not None else (spec.rate / n)
    raw_req_counts = compute_requester_counts(
        spec.recipe,
        rate_per_m,
        data,
        buffer_seconds=spec.buffer_seconds,
        out_mult=1.0 + ef.productivity,
        machine=m_name,
        power_mult=ef.power_mult,
        nutrient_buffer=spec.nutrient_buffer,
        product=main_prod,
    )
    qty_by_item: dict[str, float] = {}
    for a in so_in:
        qty_by_item[a.name] = qty_by_item.get(a.name, 0.0) + a.amount
    req_counts, req_capped = _cap_requester_stacks(raw_req_counts, qty_by_item, data)

    lay = Layout(name=f"bot_cell:{spec.recipe}")
    if req_capped:
        lay.warnings.append(f"配方 {spec.recipe} 蓝箱请求量超过 46 格，已自动按比例压缩缓冲防止 48 格蓝箱满槽死锁")
    if byproducts and spec.provider_chest == PROVIDER:
        lay.warnings.append(
            f"配方 {spec.recipe} 含固体副产物 {byproducts}：请确保下游消耗或将 provider_chest 设为 active-provider-chest 以防副产堵箱"
        )

    # 几何排版：
    # - 机器位于 (mx, my)，宽 mw、高 mh
    # - 南侧 (mx, my+mh) 进料臂(S) + (mx, my+mh+1) 蓝箱；(mx+mw-1, my+mh) 出料臂(N) + (mx+mw-1, my+mh+1) 红箱
    #   中间 (mx+1, my+mh) 留空供中电杆与 Aquilo 热管通行
    # - 易腐/生物室东侧 (mx+mw, my+1) 腐败清理臂(W) + (mx+mw+1, my+1) 紫箱（主动供货箱）
    # - beacons == 1: 北侧 (mx + (mw-3)//2, my-4) 放 1 座插件塔，pitch 避免跨机串扰（严格每机 1 座）
    # - beacons == 4: 北侧 y=my-4 与南侧 y=my+mh+2 各放 2 座插件塔 (mx-2, mx+2)，中间 mx+1 留空供杆/热管，严格每机 4 座
    if spec.beacons == 4:
        mx0, my = 2, 4
        pitch = max(8, mw + 5)
    elif spec.beacons == 1:
        mx0, my = 0, 4
        base_pitch = max((mw - 3) // 2 + 6, mw + 3 - (mw - 3) // 2)
        if perishable:
            base_pitch = max(base_pitch, mw + (3 if spec.aquilo_heat else 2))
        pitch = base_pitch
    else:
        mx0, my = 0, 0
        extra_w = (3 if spec.aquilo_heat else 2) if perishable else (2 if spec.aquilo_heat else 1)
        pitch = mw + extra_w

    machine_ents: list[Entity] = []
    beacon_ents: list[Entity] = []
    for k in range(n):
        mx = mx0 + k * pitch
        m_ent = lay.place(
            data,
            m_name,
            mx,
            my,
            N,
            recipe=spec.recipe,
            modules=list(spec.modules) if spec.modules else None,
            quality=spec.quality,
            role="bot-machine",
        )
        machine_ents.append(m_ent)

        y_ins = my + mh
        y_chest = my + mh + 1
        # 进料臂：朝南从 (mx, y_chest) 蓝箱抓取，放到 (mx, my+mh-1) 机器
        lay.place(data, spec.inserter, mx, y_ins, S, role="bot-in")
        lay.place(
            data,
            spec.requester_chest,
            mx,
            y_chest,
            N,
            req=dict(req_counts),
            trash_unreq=trash_unreq,
            quality=spec.quality,
            role="bot-req",
        )
        # 出料臂：朝北从 (mx+mw-1, my+mh-1) 机器抓取，放到 (mx+mw-1, y_chest) 红箱，无线物流网限产（继承品质）
        lay.place(
            data,
            spec.inserter,
            mx + mw - 1,
            y_ins,
            N,
            lcond=(main_prod, "<", stock_limit),
            quality=spec.quality,
            role="bot-out",
        )
        lay.place(data, spec.provider_chest, mx + mw - 1, y_chest, N, role="bot-prov")

        # Gleba 生物室 / 易腐配方：东侧腐败清理臂 + 主动供货箱
        if perishable:
            lay.place(
                data,
                spec.inserter,
                mx + mw,
                my + 1,
                W,
                filter="spoilage",
                spoil_priority="spoiled-first",
                role="bot-spoilage-out",
            )
            lay.place(data, spec.spoilage_chest, mx + mw + 1, my + 1, N, role="bot-spoilage-chest")

        # 插件塔
        if spec.beacons == 1:
            bx = mx + (mw - 3) // 2
            beacon_ents.append(lay.place(data, BEACON, bx, my - 4, N, modules=list(bmods), role="beacon"))
        elif spec.beacons == 4:
            for by in (my - 4, my + mh + 2):
                beacon_ents.append(lay.place(data, BEACON, mx - 2, by, N, modules=list(bmods), role="beacon"))
                beacon_ents.append(lay.place(data, BEACON, mx + 2, by, N, modules=list(bmods), role="beacon"))

    # 供电：先在空隙补首选电杆，再用 ensure_connected_power 兜底保证 100% 供电 + 单张电网
    pw, ph = data.size_of(spec.pole)
    occ = lay.occupancy()
    for k in range(n):
        mx = mx0 + k * pitch
        if pw == 1 and ph == 1:
            for cand in ((mx + 1, my + mh), (mx + 1, my - 1) if my >= 1 else (mx + 1, my + mh + 1)):
                if cand not in occ:
                    lay.place(data, spec.pole, cand[0], cand[1], N, role="power")
                    occ[cand] = len(lay.entities) - 1
                    break
    ensure_connected_power(lay, data, spec.pole)

    # Aquilo 伴热热管叠加
    if spec.aquilo_heat:
        lay = add_heat_pipes(lay, data)

    # 归一化到非负原点，便于外层复用与拼装
    x0, y0, _, _ = lay.bbox()
    if x0 < 0 or y0 < 0:
        lay = lay.moved(-x0, -y0)

    # 核对实际每台机器被覆盖的插件塔数
    beacons_final = [e for e in lay.entities if e.name == BEACON]
    machines_final = [e for e in lay.entities if e.role == "bot-machine"]
    cov_counts = [len(beacons_covering(m, beacons_final, data)) for m in machines_final]

    ins_obj = data.inserter_of(spec.inserter)
    if ins_obj is not None:
        eff_stack = 8 if spec.inserter == "stack-inserter" else (4 if spec.inserter == "bulk-inserter" else 2)
        max_ins = ins_obj.items_per_s(eff_stack)
        tot_in_m = sum(a.amount for a in so_in) * (rate_per_m / max(gross_main, 1e-9))
        if tot_in_m > max_ins * 1.5:
            hint = "提高机械臂堆叠科技或增加机器台数" if spec.inserter in ("bulk-inserter", "stack-inserter") else "升级 bulk-inserter / stack-inserter 或提高机械臂堆叠科技"
            lay.warnings.append(f"单机输入速率约 {tot_in_m:.1f}/s，建议{hint}")

    w, h = lay.size()
    lay.info.update({
        "kind": "bot_cell",
        "recipe": spec.recipe,
        "product": main_prod,
        "byproducts": byproducts,
        "machine": m_name,
        "machines": n,
        "rate": round(n * per_machine_rate, 4),
        "target_rate": spec.rate,
        "beacons": spec.beacons,
        "beacons_per_machine": cov_counts,
        "total_beacons": len(beacons_final),
        "stock_limit": stock_limit,
        "requester_counts": dict(req_counts),
        "perishable": perishable,
        "trash_unreq": trash_unreq,
        "aquilo_heat": spec.aquilo_heat,
        "width": w,
        "height": h,
    })
    return lay


# ---------------------------------------------------------------------------
# 全自动无人机商业街（Bot Mall）
# ---------------------------------------------------------------------------


class BotMallSpec(BaseModel):
    """四档预置（early / mid / late / space_age）或自定义物品清单的全自动 Bot 商业街。"""

    tier: Literal["early", "mid", "late", "space_age"] = "mid"
    items: list[str] | None = None
    stock_limits: dict[str, int] = Field(default_factory=dict)
    assembler: str = "assembling-machine-3"
    inserter: str = "fast-inserter"
    pole: str = "medium-electric-pole"
    requester_chest: str = REQUESTER
    provider_chest: str = PROVIDER
    storage_chests: int = Field(default=6, ge=1, le=24)
    cols: int = Field(default=8, ge=2, le=16)
    aquilo_heat: bool = False
    quality: str | None = None


def _mall_machine_for(item: str, preferred_assembler: str, data: GameData) -> str:
    """为商业街单项挑制造机：能用首选组装机则统一用首选，否则自动回退到兼容机器（如 SA 专属配方）。"""
    r = data.recipes.get(item)
    if r is None:
        raise BotCellError(f"没有配方 {item}")
    m = data.machine_of(preferred_assembler)
    if m is not None and (not r.categories or not m.categories or (set(r.categories) & set(m.categories))):
        return preferred_assembler
    return pick_bot_machine(item, data, None)


def _mall_hub_rp_xs(total_w: int) -> list[int]:
    """计算水平中心带指令平台 x 左上角坐标：保证覆盖 [0, total_w) 全宽、相邻间隔 ≥ 5 且互联距离 ≤ ROBOPORT_LINK。"""
    if total_w <= 2 * ROBOPORT_RANGE:
        return [max(0, (total_w - 4) // 2)]
    rx_first = min(total_w - 4, ROBOPORT_RANGE - 2)
    rx_last = max(0, min(total_w - 4, total_w - ROBOPORT_RANGE - 2))
    if rx_last - rx_first < 5:
        # 51..58 格宽：两座对称微偏 5 格（留 1 格隙给电杆/热管），各自覆盖至左右边界
        mid = (total_w - 4) // 2
        a = max(0, min(ROBOPORT_RANGE - 2, mid - 3))
        b = min(total_w - 4, max(a + 5, total_w - ROBOPORT_RANGE - 2))
        return [a, b]
    k = max(1, math.ceil((rx_last - rx_first) / float(ROBOPORT_LINK)))
    xs = [int(round(rx_first + i * (rx_last - rx_first) / k)) for i in range(k + 1)]
    return xs


def build_bot_mall(spec: BotMallSpec, data: GameData | None = None) -> Layout:
    """构建紧凑型全自动 Bot 商业街矩阵：内置中心指令平台、黄箱缓冲、单电网、0 碰撞、通过 simulate_flow。"""
    data = data or bundled()
    if spec.pole not in data.poles:
        raise BotCellError(f"未知电线杆 {spec.pole}")
    if spec.pole == "big-electric-pole":
        raise BotCellError("big-electric-pole 仅适合远程输电，局部供电请使用 small-electric-pole / medium-electric-pole / substation")
    _validate_reach1_inserter(spec.inserter, data)

    raw_items = list(spec.items) if spec.items is not None else list(MALL_TIERS[spec.tier])
    if not raw_items:
        raise BotCellError("商业街物品列表不能为空")

    # 过滤掉当前数据包不存在或含流体的配方（如原版数据跑 space_age 档时优雅降级并记入 warnings）
    active_items: list[str] = []
    skipped_items: list[str] = []
    seen_items: set[str] = set()
    for it in raw_items:
        if it in seen_items:
            continue
        seen_items.add(it)
        r = data.recipes.get(it)
        if r is None:
            skipped_items.append(it)
            continue
        has_fluid = any(a.type == "fluid" for a in (*r.ingredients, *r.products))
        so_in = [a for a in r.ingredients if a.type == "item"]
        so_out = [a for a in r.products if a.type == "item"]
        if has_fluid or not (1 <= len(so_in) <= 8) or not so_out:
            skipped_items.append(it)
            continue
        active_items.append(it)

    if not active_items:
        raise BotCellError(f"商业街档位 {spec.tier} 在当前游戏数据中没有可用的纯固体配方")

    # 计算每个单元的尺寸、机器类型与真实输出物品名
    cell_meta: list[tuple[str, str, str, int, int, bool]] = []
    for it in active_items:
        r = data.recipes[it]
        so_out = [a for a in r.products if a.type == "item"]
        prod_name = it if any(a.name == it for a in so_out) else so_out[0].name
        m_name = _mall_machine_for(it, spec.assembler, data)
        mw, mh = data.size_of(m_name)
        perish = is_perishable_recipe(it, m_name, data)
        cell_meta.append((it, prod_name, m_name, mw, mh, perish))

    cols = min(spec.cols, len(cell_meta))
    rows: list[list[tuple[str, str, str, int, int, bool]]] = [
        cell_meta[i : i + cols] for i in range(0, len(cell_meta), cols)
    ]
    x_gap = 2 if spec.aquilo_heat else 1
    y_gap = 2 if spec.aquilo_heat else 1
    hub_h = 6 if spec.aquilo_heat else 5

    # 计算每一行真实高度、箱子偏移及总宽
    row_blocks = [max(mh + 2 for _, _, _, _, mh, _ in row) for row in rows]
    row_steps = [rb + y_gap for rb in row_blocks]
    chest_offs = [rb - 1 for rb in row_blocks]
    total_row_h = sum(row_steps)

    row_widths: list[int] = []
    for row in rows:
        w_sum = 0
        for _, _, _, mw, _, perish in row:
            cw = mw + (2 if perish else 0)
            w_sum += cw + x_gap
        row_widths.append(max(0, w_sum - x_gap))
    grid_w = max(row_widths) if row_widths else 12
    hub_min_w = 4 + 2 + spec.storage_chests
    total_w = max(grid_w, hub_min_w)

    lay = Layout(name=f"bot_mall:{spec.tier}")
    if skipped_items:
        lay.warnings.append(f"以下物品在当前数据中不存在或含流体，已跳过：{skipped_items}")

    applied_limits: dict[str, int] = {}
    cur_y = 0
    hubs_placed = 0
    last_hub_y: int | None = None
    last_chest_y = 0
    rp_xs = _mall_hub_rp_xs(total_w)
    single_hub_fits = total_row_h <= (2 * ROBOPORT_RANGE - hub_h - 2)
    single_hub_target_y = total_row_h // 2

    def _place_hub(y_pos: int, with_storage: bool) -> None:
        nonlocal hubs_placed, last_hub_y
        hubs_placed += 1
        last_hub_y = y_pos
        for rx in rp_xs:
            lay.place(
                data,
                ROBOPORT,
                rx,
                y_pos,
                N,
                circuit={
                    "read_robot_stats": True,
                    "available_logistic_output_signal": "signal-X",
                    "total_logistic_output_signal": "signal-Y",
                    "available_construction_output_signal": "signal-Z",
                    "total_construction_output_signal": "signal-T",
                },
                role="mall-roboport",
            )
        if not with_storage:
            return
        # 在各中心指令平台两侧（严格落在物流覆盖范围内）整齐放置黄箱（storage-chest）缓冲
        occ_h = lay.occupancy()
        placed_st = 0
        cand_tiles: list[tuple[int, int]] = []
        seen_c: set[tuple[int, int]] = set()
        for main_rx in rp_xs:
            for d_abs in range(2, ROBOPORT_RANGE - 2):
                for tx in (main_rx + 3 + d_abs, main_rx - d_abs):
                    if tx < 0 or tx >= max(total_w, main_rx + 4 + spec.storage_chests):
                        continue
                    if not any(abs((tx + 0.5) - (r_x + 2.0)) < ROBOPORT_RANGE - 1 for r_x in rp_xs):
                        continue
                    for dy in (0, 2):
                        pt = (tx, y_pos + dy)
                        if pt not in seen_c:
                            seen_c.add(pt)
                            cand_tiles.append(pt)
        for tx, ty in cand_tiles:
            if placed_st >= spec.storage_chests:
                break
            if (tx, ty) not in occ_h:
                lay.place(data, STORAGE, tx, ty, N, role="mall-storage")
                occ_h[(tx, ty)] = len(lay.entities) - 1
                placed_st += 1

    # 按真实行高自适应插入互联中心指令平台带，确保 100% 物流箱覆盖且相邻平台带距离 <= ROBOPORT_LINK (48)
    for r_idx, row in enumerate(rows):
        if last_hub_y is None:
            if single_hub_fits:
                if cur_y >= single_hub_target_y:
                    _place_hub(cur_y, with_storage=True)
                    cur_y += hub_h
            else:
                # 保证第 0 行箱子距第一座指令平台中心不超过 25 格（y_hub + 2 - 25 <= chest_offs[0] -> y_hub <= chest_offs[0] + 23）
                if cur_y + row_steps[r_idx] > chest_offs[0] + (ROBOPORT_RANGE - 2):
                    _place_hub(cur_y, with_storage=True)
                    cur_y += hub_h
        else:
            rem_bottom = cur_y + sum(row_steps[r_idx:-1]) + chest_offs[-1]
            # 若剩余行底部箱子已全部在上一座中心带南向覆盖内（<= last_hub_y + 26），无需再插
            if rem_bottom > last_hub_y + (ROBOPORT_RANGE + 1):
                if cur_y + row_steps[r_idx] > last_hub_y + ROBOPORT_LINK:
                    _place_hub(cur_y, with_storage=False)
                    cur_y += hub_h

        row_h = row_blocks[r_idx]
        cur_x = 0
        for rec_name, prod_name, m_name, mw, mh, perish in row:
            cap = int(spec.stock_limits.get(prod_name, spec.stock_limits.get(rec_name, default_stock_limit(prod_name, data))))
            applied_limits[prod_name] = cap
            m_obj = data.machine_of(m_name)
            req_counts = compute_requester_counts(
                rec_name,
                rate_per_machine=0.1,
                data=data,
                buffer_seconds=15.0,
                out_mult=1.0 + (m_obj.base_productivity if m_obj else 0.0),
                machine=m_name,
                product=prod_name,
            )
            lay.place(data, m_name, cur_x, cur_y, N, recipe=rec_name, quality=spec.quality, role="mall-machine")
            y_ins = cur_y + mh
            y_ch = cur_y + mh + 1
            last_chest_y = max(last_chest_y, y_ch)
            lay.place(data, spec.inserter, cur_x, y_ins, S, role="mall-in")
            lay.place(
                data,
                spec.requester_chest,
                cur_x,
                y_ch,
                N,
                req=req_counts,
                trash_unreq=perish,
                quality=spec.quality,
                role="mall-req",
            )
            lay.place(
                data,
                spec.inserter,
                cur_x + mw - 1,
                y_ins,
                N,
                lcond=(prod_name, "<", cap),
                quality=spec.quality,
                role="mall-out",
            )
            lay.place(data, spec.provider_chest, cur_x + mw - 1, y_ch, N, role="mall-prov")
            if perish:
                lay.place(
                    data,
                    spec.inserter,
                    cur_x + mw,
                    cur_y + 1,
                    W,
                    filter="spoilage",
                    spoil_priority="spoiled-first",
                    role="mall-spoilage-out",
                )
                lay.place(data, ACTIVE_PROVIDER, cur_x + mw + 1, cur_y + 1, N, role="mall-spoilage-chest")
            cur_x += mw + (2 if perish else 0) + x_gap
        cur_y += row_h + y_gap

    if last_hub_y is None or last_chest_y > last_hub_y + (ROBOPORT_RANGE + 1):
        _place_hub(cur_y, with_storage=(hubs_placed == 0))
        cur_y += hub_h

    # 供电：自动铺设零碰撞单连通电网
    ensure_connected_power(lay, data, spec.pole)

    # Aquilo 伴热热管
    if spec.aquilo_heat:
        lay = add_heat_pipes(lay, data)

    # 归一化到非负坐标
    x0, y0, _, _ = lay.bbox()
    if x0 < 0 or y0 < 0:
        lay = lay.moved(-x0, -y0)

    pw_rep = check_power(lay, data)
    if not pw_rep.ok:
        lay.warnings.append(f"商业街电网异常：未供电 {len(pw_rep.unpowered)}，分量 {pw_rep.components}")

    w, h = lay.size()
    lay.info.update({
        "kind": "bot_mall",
        "tier": spec.tier,
        "items": active_items,
        "skipped_items": skipped_items,
        "stock_limits": applied_limits,
        "machines": sum(1 for e in lay.entities if e.role == "mall-machine"),
        "roboports": sum(1 for e in lay.entities if e.name == ROBOPORT),
        "storage_chests": sum(1 for e in lay.entities if e.name == STORAGE),
        "aquilo_heat": spec.aquilo_heat,
        "width": w,
        "height": h,
    })
    return lay
