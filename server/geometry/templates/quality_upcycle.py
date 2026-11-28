"""独立品质循环洗炼块模板（Factorio 2.1 Space Age 社区后期标配）。

核心原则：
1. **严格品质隔离**：不连接主总线传送带（`lay.ports` 为空，零混品污染主总线）；
   全流程在独立 Bot + Recycler 洗炼块内闭环运转，仅将达到 `target_quality` 的成品送入专属红箱（无线 `lcond` 限产）。
2. **分档制造 + 品质回收循环**：
   - `normal .. target-1` 各档制造机全插最高档 `quality-module`；每台制造机配双出料机械臂：
     - 达标直通臂（过滤 `quality=target_quality` + 无线 `lcond` 限产）→ 专属目标品质红箱；
     - 低品质回收臂（过滤该档品质）→ 紫箱回流至对应品质档的 `recycler`；
   - `normal .. target-1` 各档 `recycler`（2×4，4 插件槽全插 `quality-module`）从对应品质蓝箱取料，
     按 25% 返料率 + 品质跃迁概率拆解，前口直落紫箱（`active-provider-chest`）回流给各品质档制造机；
   - `target_quality` 最高档制造机只吃回收产出的目标品质原料，改插满 `productivity-module`（若配方允许产能，
     否则插速度插件），直接产出高价值目标品质成品入专属红箱。
3. **精确马尔可夫链成本估算器** `estimate_upcycle_ratio(...)`：
   - 精确模拟 Factorio 2.1 单步跃迁分布（首跃概率 `p`，每额外连跳 1 档条件概率 `0.1`，在封顶档位截断吸收），
   - 求解上三角线性方程 `(I - M) c = e_0`，规划前透明给出原料放大倍数、各档制造/回收次比、推荐机器与回收机配比及总耗电估算。
"""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData, bundled_space_age
from server.geometry.templates.base import E, N, S, W, Layout
from server.geometry.templates.sa_machines import add_heat_pipes, ensure_connected_power

QualityTier = Literal["normal", "uncommon", "rare", "epic", "legendary"]
TargetQuality = Literal["uncommon", "rare", "epic", "legendary"]

QUALITY_TIERS: tuple[QualityTier, ...] = (
    "normal",
    "uncommon",
    "rare",
    "epic",
    "legendary",
)
QUALITY_INDEX: dict[str, int] = {q: i for i, q in enumerate(QUALITY_TIERS)}

# Factorio 2.1.24 品质插件基础品质概率加成（普通品质插件单颗）
QUALITY_MODULE_BONUS: dict[str, float] = {
    "quality-module": 0.01,
    "quality-module-2": 0.02,
    "quality-module-3": 0.025,
}

# Factorio 2.1.24 不同品质插件的效果倍率（传说级 quality-module-3 实机为 6.2%，与 0.025 * 2.48 吻合）
QUALITY_EFFECT_MULT: dict[str, float] = {
    "normal": 1.0,
    "uncommon": 1.3,
    "rare": 1.6,
    "epic": 1.9,
    "legendary": 2.48,
}

# 回收机常量（Factorio 2.1 固定 25% 返料、4 插件槽、制作时间 = 原配方时间 / 16、速度 0.5）
RECYCLER = "recycler"
RECYCLER_RETURN = 0.25
RECYCLER_SLOTS = 4
RECYCLER_TIME_DIV = 16.0
RECYCLER_SPEED = 0.5
RECYCLER_KW = 180.0
EXTRA_JUMP_PROB = 0.1  # Factorio 2.1 每多跳一档的条件概率为 10%


class QualityUpcycleError(ValueError):
    """品质洗炼模板配置或配方校验错误。"""


class UpcycleEstimate(BaseModel):
    """马尔可夫链品质洗炼成本与配比估算结果。"""

    target_quality: TargetQuality
    max_unlocked_quality: QualityTier
    craft_quality_chance: float        # 制造机单次合成品质跃迁总概率（0~1）
    recycle_quality_chance: float      # 回收机单次拆解品质跃迁总概率（0~1）
    craft_productivity: float          # 中间档位制造机产能加成（如电磁厂 +0.5）
    target_productivity: float         # 目标最高档制造机产能加成（含产能插件）
    yield_per_raw_craft: float         # 每投入 1 份普通原料配方，净产出多少份目标品质成品
    raw_input_multiplier: float        # 产 1 份目标品质成品所需普通原料份数（1 / yield_per_raw_craft）
    vs_normal_craft_ratio: float       # 相对直接造普通品的原料放大倍数
    crafts_per_target: dict[str, float] = Field(default_factory=dict)    # 每 1 份目标成品在各档的制造次数
    recycles_per_target: dict[str, float] = Field(default_factory=dict)  # 每 1 份目标成品在各档的回收件数


def quality_module_chance(module_name: str, slots: int, module_quality: QualityTier = "normal") -> float:
    """计算插满 `slots` 颗指定品质插件后的单次品质跃迁概率。"""
    base = QUALITY_MODULE_BONUS.get(module_name, 0.025)
    mult = QUALITY_EFFECT_MULT.get(module_quality, 1.0)
    return min(1.0, max(0.0, base * mult * max(0, slots)))


def quality_step_probs(from_idx: int, max_idx: int, q_chance: float) -> dict[int, float]:
    """Factorio 2.1 单步品质跃迁分布：从 `from_idx` 出发，封顶 `max_idx`。

    - 停留在原档概率 = `1 - p`
    - 至少升 1 档概率 = `p`，每额外连跳 1 档乘以 `0.1`，在 `max_idx` 处吸收剩余全部上行概率。
    """
    if from_idx >= max_idx or q_chance <= 0.0:
        return {from_idx: 1.0}
    p = min(1.0, max(0.0, float(q_chance)))
    probs: dict[int, float] = {from_idx: 1.0 - p}
    rem = p
    for dst in range(from_idx + 1, max_idx + 1):
        if dst == max_idx:
            probs[dst] = rem
        else:
            step = rem * (1.0 - EXTRA_JUMP_PROB)
            probs[dst] = step
            rem -= step
    return probs


def estimate_upcycle_ratio(
    target_quality: TargetQuality = "legendary",
    module_bonus: float = 0.10,
    *,
    recycle_bonus: float | None = None,
    craft_productivity: float = 0.0,
    target_productivity: float | None = None,
    max_unlocked_quality: QualityTier | None = None,
) -> UpcycleEstimate:
    """用精确马尔可夫链求解「制造 → 低品回收 → 高品再造」品质循环的稳态原料倍率与各档配比。

    Parameters
    ----------
    target_quality:
        目标成品品质（`uncommon` / `rare` / `epic` / `legendary`）。
    module_bonus:
        低档制造机合计品质概率（如 4 颗普通 QM3 = `0.10`，5 颗电磁厂普通 QM3 = `0.125`）。
    recycle_bonus:
        回收机合计品质概率（默认等于 `module_bonus`；实际 4 槽回收机常为 `4 * per_module`）。
    craft_productivity:
        中间档位制造机固有/研究产能加成（如电磁厂/铸造厂基础 `+0.5`）。
    target_productivity:
        最高目标档位制造机产能加成（默认等于 `craft_productivity`，可含满槽产能插件加成）。
    max_unlocked_quality:
        当前科技解锁的最高品质上限（默认与 `target_quality` 一致，至少不低于 `target_quality`）。
    """
    if target_quality not in QUALITY_INDEX or target_quality == "normal":
        raise QualityUpcycleError(f"目标品质必须是 uncommon/rare/epic/legendary，不能是 {target_quality!r}")
    t_idx = QUALITY_INDEX[target_quality]
    max_q: QualityTier = max_unlocked_quality or target_quality
    if max_q not in QUALITY_INDEX:
        raise QualityUpcycleError(f"未知最高解锁品质: {max_q!r}")
    max_idx = max(t_idx, QUALITY_INDEX[max_q])
    p_craft = min(1.0, max(0.0, float(module_bonus)))
    p_rec = min(1.0, max(0.0, float(module_bonus if recycle_bonus is None else recycle_bonus)))
    if p_craft <= 0.0 and p_rec <= 0.0:
        raise QualityUpcycleError("制造机与回收机的品质概率不能同时为 0，否则永远无法产出高阶品质")

    c_prod = max(0.0, float(craft_productivity))
    t_prod = c_prod if target_productivity is None else max(0.0, float(target_productivity))

    # 计算单次 i 档制造后，经过低品质回收返流到各档 j (0..t_idx) 的原料套数转移矩阵 M[i][j]
    # 任意产出品质 >= t_idx 视为达标成品直接留存出货，不进入回收机
    q_craft = [quality_step_probs(i, max_idx, p_craft) for i in range(t_idx)]
    q_rec = [quality_step_probs(r, max_idx, p_rec) for r in range(t_idx)]

    trans: list[list[float]] = [[0.0] * (t_idx + 1) for _ in range(t_idx)]
    direct_keeper: list[float] = [0.0] * t_idx
    for i in range(t_idx):
        for r, pr in q_craft[i].items():
            if r >= t_idx:
                direct_keeper[i] += (1.0 + c_prod) * pr
            else:
                recycled_sets = (1.0 + c_prod) * pr * RECYCLER_RETURN
                for k, pk in q_rec[r].items():
                    dst = min(k, t_idx)
                    trans[i][dst] += recycled_sets * pk

    # 上三角系统 (I - M_sub) * c = e_0 前向回代求解（M[i][j] = 0 for j < i）
    crafts = [0.0] * (t_idx + 1)
    for j in range(t_idx):
        inflow = 1.0 if j == 0 else 0.0
        for i in range(j):
            inflow += crafts[i] * trans[i][j]
        denom = 1.0 - trans[j][j]
        if denom <= 1e-9:
            raise QualityUpcycleError("产能过高导致回收循环发散（请检查 craft_productivity 参数）")
        crafts[j] = inflow / denom

    # 最高目标档位的原料全部来自低档回收跃迁
    crafts[t_idx] = sum(crafts[i] * trans[i][t_idx] for i in range(t_idx))

    y_direct = sum(crafts[i] * direct_keeper[i] for i in range(t_idx))
    y_top = crafts[t_idx] * (1.0 + t_prod)
    y_total = y_direct + y_top
    if y_total <= 1e-15:
        raise QualityUpcycleError("目标品质期望产出为 0，请提高品质插件加成")

    raw_mult = 1.0 / y_total
    vs_normal = (1.0 + c_prod) / y_total

    crafts_per_target = {QUALITY_TIERS[i]: round(crafts[i] / y_total, 4) for i in range(t_idx + 1)}
    recycles = [0.0] * t_idx
    for i in range(t_idx):
        for r, pr in q_craft[i].items():
            if r < t_idx:
                recycles[r] += (crafts[i] / y_total) * (1.0 + c_prod) * pr
    recycles_per_target = {QUALITY_TIERS[r]: round(recycles[r], 4) for r in range(t_idx)}

    return UpcycleEstimate(
        target_quality=target_quality,
        max_unlocked_quality=QUALITY_TIERS[max_idx],
        craft_quality_chance=round(p_craft, 6),
        recycle_quality_chance=round(p_rec, 6),
        craft_productivity=round(c_prod, 4),
        target_productivity=round(t_prod, 4),
        yield_per_raw_craft=y_total,
        raw_input_multiplier=round(raw_mult, 3),
        vs_normal_craft_ratio=round(vs_normal, 3),
        crafts_per_target=crafts_per_target,
        recycles_per_target=recycles_per_target,
    )


def _pick_crafter_for_recipe(recipe_name: str, data: GameData, preferred: str | None = None) -> str:
    """为品质洗炼配方选择最合适的制造机（优先 SA 专用机如电磁厂/铸造厂，否则 assembling-machine-3）。"""
    if recipe_name not in data.recipes:
        raise QualityUpcycleError(f"游戏数据中不存在配方: {recipe_name}")
    rec = data.recipes[recipe_name]
    if preferred:
        m = data.machine_of(preferred)
        if m is None:
            raise QualityUpcycleError(f"未知制造机: {preferred}")
        if not (set(rec.categories) & set(m.categories)):
            raise QualityUpcycleError(f"机器 {preferred} 不支持配方 {recipe_name}（类别 {rec.categories}）")
        return preferred

    # 优先顺序：电磁厂(+50%, 5槽) > 铸造厂(+50%, 4槽) > 低温厂(8槽) > 组装机3(4槽) > 组装机2(2槽)
    candidates = [
        "electromagnetic-plant",
        "foundry",
        "cryogenic-plant",
        "assembling-machine-3",
        "assembling-machine-2",
    ]
    cats = set(rec.categories)
    for cname in candidates:
        m = data.machine_of(cname)
        if m is not None and (cats & set(m.categories)) and m.module_slots > 0:
            return cname
    raise QualityUpcycleError(f"没有找到带插件槽且支持配方 {recipe_name} 的制造机")


def _pick_quality_module(data: GameData, requested: str | None = None) -> str:
    if requested:
        if requested not in QUALITY_MODULE_BONUS:
            raise QualityUpcycleError(f"无效的品质插件名称: {requested}")
        return requested
    for name in ("quality-module-3", "quality-module-2", "quality-module"):
        if name in data.modules:
            return name
    return "quality-module-3"


def _pick_target_tier_modules(
    machine: str,
    recipe_name: str,
    data: GameData,
    quality_module: str,
    use_prod_on_target: bool,
) -> tuple[list[str], float]:
    """为最高目标档位制造机挑选插件：允许产能则满产能插件，否则速度插件或留用品质插件。"""
    m = data.machine_of(machine)
    slots = m.module_slots if m is not None else 4
    if slots <= 0:
        return [], 0.0
    if use_prod_on_target:
        for pmod in ("productivity-module-3", "productivity-module-2", "productivity-module"):
            if pmod in data.modules and data.module_fits(pmod, machine, recipe_name):
                extra_prod = data.modules[pmod].productivity * slots
                return [pmod] * slots, extra_prod
    for smod in ("speed-module-3", "speed-module-2", "speed-module"):
        if smod in data.modules and data.module_fits(smod, machine, recipe_name):
            return [smod] * slots, 0.0
    return [quality_module] * slots, 0.0


class QualityUpcycleSpec(BaseModel):
    """独立品质循环洗炼块配置。"""

    recipe: str
    target_quality: TargetQuality = "legendary"
    target_rate: float = Field(default=0.05, gt=0)          # 目标品质期望速率（件/秒，如 0.05/s = 3 件/分钟）
    output_cap: int = Field(default=50, ge=1, le=10000)     # 专属输出红箱无线限产上限（件）
    machine: str | None = None                              # 可选强制制造机名；默认自动挑最优带槽机器
    quality_module: str | None = None                       # 可选品质插件档位（默认最高可用 quality-module-3）
    module_quality: QualityTier = "normal"                  # 插件自身品质（用于精确估算倍率）
    use_prod_on_target: bool = True                         # 最高目标档位制造机切产能插件
    inserter: str = "fast-inserter"
    pole: str = "substation"
    include_roboport: bool = True                           # 内置独立指令平台 + 黄箱，支撑完全独立子网
    max_crafters_per_tier: int = Field(default=6, ge=1, le=16)
    max_recyclers_per_tier: int = Field(default=6, ge=1, le=16)
    aquilo_heat: bool = False


def build_quality_upcycle_block(
    spec: QualityUpcycleSpec,
    data: GameData | None = None,
) -> Layout:
    """构建严格与主总线隔离的「分档制造 + 品质回收」洗炼块。

    空间布局（每档占 1 纵列，从左到右按 normal → ... → target_quality 排列）：
    - 顶行（y=0..4）：可选集成 `roboport` (4×4) + `storage-chest` 缓冲 + 变电站主干；
    - 制造带（y=6..）：每档若干台制造机（配北侧蓝箱+进料臂、南侧「目标品质直通红箱臂」与「非目标回流紫箱臂」）；
    - 回收带（仅 `normal .. target-1` 档）：每档对应数量的 `recycler`（2×4 朝南），北侧配该档产品蓝箱+进料臂，
      南口直接落入 `active-provider-chest` 紫箱回流给高档制造机蓝箱；
    - 严格零传送带外部接口（`lay.ports == []`），绝不混品污染主总线。
    """
    data = data or bundled_space_age()
    machine = _pick_crafter_for_recipe(spec.recipe, data, spec.machine)
    rec = data.recipes[spec.recipe]
    solid_ings = [a for a in rec.ingredients if a.type == "item"]
    fluid_ings = [a for a in rec.ingredients if a.type == "fluid"]
    solid_prods = [a for a in rec.products if a.type == "item"]
    if not solid_prods:
        raise QualityUpcycleError(f"配方 {spec.recipe} 没有固体产物，无法进行品质洗炼")
    if not solid_ings:
        raise QualityUpcycleError(f"配方 {spec.recipe} 没有固体原料，回收机无法返料循环")

    product = solid_prods[0].name
    prod_amount = max(1e-6, solid_prods[0].amount)
    q_mod = _pick_quality_module(data, spec.quality_module)
    m_proto = data.machine_of(machine)
    assert m_proto is not None
    m_w, m_h = data.size_of(machine)
    slots = m_proto.module_slots
    craft_q_chance = quality_module_chance(q_mod, slots, spec.module_quality)
    rec_q_chance = quality_module_chance(q_mod, RECYCLER_SLOTS, spec.module_quality)

    base_prod = float(m_proto.base_productivity) + float(rec.prod_bonus)
    target_mods, extra_target_prod = _pick_target_tier_modules(
        machine, spec.recipe, data, q_mod, spec.use_prod_on_target
    )
    estimate = estimate_upcycle_ratio(
        spec.target_quality,
        craft_q_chance,
        recycle_bonus=rec_q_chance,
        craft_productivity=base_prod,
        target_productivity=base_prod + extra_target_prod,
    )

    t_idx = QUALITY_INDEX[spec.target_quality]
    active_tiers = list(QUALITY_TIERS[: t_idx + 1])

    # 按目标速率估算各档所需制造机与回收机台数（每档至少 1 台保证完整晋升链路）
    q_speed_pen = (data.modules[q_mod].speed if q_mod in data.modules else -0.05) * slots
    craft_speed_eff = m_proto.speed * max(0.2, 1.0 + q_speed_pen)
    crafts_per_s_per_m = craft_speed_eff / max(0.05, rec.time)

    rec_speed_pen = (data.modules[q_mod].speed if q_mod in data.modules else -0.05) * RECYCLER_SLOTS
    rec_speed_eff = RECYCLER_SPEED * max(0.2, 1.0 + rec_speed_pen)
    rec_time = max(0.05, rec.time / RECYCLER_TIME_DIV)
    recycles_per_s_per_r = rec_speed_eff / rec_time

    # 目标成品的每秒目标配方份数（考虑单次配方产出多个如 2 个齿轮）
    target_cycles_per_s = spec.target_rate / prod_amount
    crafter_counts: dict[str, int] = {}
    recycler_counts: dict[str, int] = {}
    for tier in active_tiers:
        need_c = target_cycles_per_s * estimate.crafts_per_target.get(tier, 0.0)
        crafter_counts[tier] = max(1, min(spec.max_crafters_per_tier, math.ceil(need_c / crafts_per_s_per_m)))
        if tier != spec.target_quality:
            need_r = spec.target_rate * estimate.recycles_per_target.get(tier, 0.0)
            recycler_counts[tier] = max(1, min(spec.max_recyclers_per_tier, math.ceil(need_r / recycles_per_s_per_r)))

    lay = Layout(name=f"quality_upcycle_{product}_{spec.target_quality}")
    if fluid_ings:
        fl_names = ", ".join(a.name for a in fluid_ings)
        lay.warnings.append(
            f"配方 {spec.recipe} 含流体原料（{fl_names}）：回收机拆解不返还流体，请额外独立接入流体管线"
        )

    # 统一采用紧凑网格布局（列间距由机器宽与回收机宽共同决定，留足 1 格通道方便 Aquilo 热管与电杆）
    gap_x = 2 if spec.aquilo_heat else 1
    cell_pitch_x = max(m_w, 3) + gap_x
    rec_pitch_x = 3 if spec.aquilo_heat else 2

    # 顶部预留 y=0..4 给指令平台 + 黄箱 + 电杆脊
    y_craft_req = 6
    y_craft_ins_in = 7
    y_craft_mach = 8
    y_craft_ins_out = y_craft_mach + m_h
    y_craft_out_chest = y_craft_ins_out + 1

    # 回收机区紧随制造区下方（留 2 格过道方便变电站/热管横穿）
    y_rec_req = y_craft_out_chest + 3
    y_rec_ins = y_rec_req + 1
    y_rec_mach = y_rec_ins + 1
    y_rec_out = y_rec_mach + 4  # recycler 2×4 朝南，前口直落 y_rec_mach + 4

    # 逐档横向铺排制造机（左→右：normal .. target_quality），并在下方对应铺排回收机
    cur_x = 1
    tier_spans: dict[str, tuple[int, int]] = {}
    total_crafters = 0
    total_recyclers = 0

    for tier in active_tiers:
        is_target = tier == spec.target_quality
        n_c = crafter_counts[tier]
        n_r = recycler_counts.get(tier, 0)
        craft_span_w = n_c * cell_pitch_x
        rec_span_w = n_r * rec_pitch_x
        col_w = max(craft_span_w, rec_span_w)
        tier_spans[tier] = (cur_x, cur_x + col_w)

        # 请求缓冲量：每台至少 4 倍配方原料（且满足至少 15 秒缓冲），防止机器人断供
        req_map: dict[str, int] = {}
        for ing in solid_ings:
            per_s = ing.amount * crafts_per_s_per_m
            req_map[ing.name] = max(int(math.ceil(ing.amount * 4)), int(math.ceil(per_s * 15.0)))

        # 1) 制造机列
        mods = target_mods if is_target else [q_mod] * slots
        for k in range(n_c):
            mx = cur_x + k * cell_pitch_x
            # 北侧：蓝箱（按当前档位品质请求原料，清理非请求杂物）+ 朝北取料向南放入制造机的机械臂
            lay.place(
                data,
                "requester-chest",
                mx,
                y_craft_req,
                N,
                req=dict(req_map),
                trash_unreq=True,
                quality=tier,
                role=f"craft_req_{tier}",
            )
            lay.place(
                data,
                spec.inserter,
                mx,
                y_craft_ins_in,
                N,
                quality=tier,
                role=f"craft_in_{tier}",
            )
            # 制造机本体（严格标记配方品质与插件）
            lay.place(
                data,
                machine,
                mx,
                y_craft_mach,
                N,
                recipe=spec.recipe,
                quality=tier,
                modules=list(mods) if mods else None,
                role=f"crafter_{tier}",
            )
            total_crafters += 1

            # 南侧出料：
            # - 最高档：唯一出料臂（无线 lcond 限产）→ 专属目标品质红箱
            # - 低档：左列出料臂（过滤 target_quality + 无线 lcond）→ 专属目标品质红箱；
            #         右列出料臂（过滤非目标回流产物）→ 紫箱回流至各档回收机
            lay.place(
                data,
                spec.inserter,
                mx,
                y_craft_ins_out,
                N,
                filter=product,
                quality=spec.target_quality,
                lcond=(product, "<", spec.output_cap),
                role="target_keeper_inserter",
            )
            lay.place(
                data,
                "passive-provider-chest",
                mx,
                y_craft_out_chest,
                N,
                quality=spec.target_quality,
                role="target_output",
            )
            if not is_target:
                lay.place(
                    data,
                    spec.inserter,
                    mx + 1,
                    y_craft_ins_out,
                    N,
                    filter=product,
                    quality=tier,
                    role=f"cycle_out_inserter_{tier}",
                )
                lay.place(
                    data,
                    "active-provider-chest",
                    mx + 1,
                    y_craft_out_chest,
                    N,
                    role=f"cycle_out_{tier}",
                )

        # 2) 对应档位回收机列（仅 normal .. target-1，目标品质绝不进回收机！）
        if not is_target and n_r > 0:
            rec_req_qty = max(10, int(math.ceil(recycles_per_s_per_r * 15.0)))
            for k in range(n_r):
                rx = cur_x + k * rec_pitch_x
                lay.place(
                    data,
                    "requester-chest",
                    rx,
                    y_rec_req,
                    N,
                    req={product: rec_req_qty},
                    trash_unreq=True,
                    quality=tier,
                    role=f"recycle_req_{tier}",
                )
                lay.place(
                    data,
                    spec.inserter,
                    rx,
                    y_rec_ins,
                    N,
                    filter=product,
                    quality=tier,
                    role=f"recycle_in_{tier}",
                )
                lay.place(
                    data,
                    RECYCLER,
                    rx,
                    y_rec_mach,
                    S,
                    smelts=product if product in data.recipes else None,
                    modules=[q_mod] * RECYCLER_SLOTS,
                    role=f"recycler_{tier}",
                )
                # 回收机朝南前口直接落入紫箱，零机械臂、不堵口，立即回流给高阶档位蓝箱
                lay.place(
                    data,
                    "active-provider-chest",
                    rx,
                    y_rec_out,
                    N,
                    role=f"recycle_return_{tier}",
                )
                total_recyclers += 1

        cur_x += col_w + 1

    # 顶部控制区：独立指令平台（4×4）+ 黄箱循环缓冲（接收紫箱回收料与中转品，确保绝不卡死）
    if spec.include_roboport:
        lay.place(data, "roboport", 1, 0, N, role="quality_roboport")
        for sx in range(6, 10):
            lay.place(data, "storage-chest", sx, 1, N, role="quality_buffer")

    # 单电网覆盖：自动使用 substation（或指定电杆）保证 100% 供电且单连通分量
    pole_name = spec.pole if spec.pole in data.poles else "medium-electric-pole"
    ensure_connected_power(lay, data, pole_name)

    if spec.aquilo_heat:
        lay = add_heat_pipes(lay, data)

    # 功耗估算（含制造机、回收机、可选指令平台）
    m_kw = (m_proto.power_w or 375_000.0) / 1000.0
    roboport_kw = 2000.0 if spec.include_roboport else 0.0
    total_power_kw = round(total_crafters * m_kw + total_recyclers * RECYCLER_KW + roboport_kw, 1)

    w, h = lay.size()
    lay.info.update(
        {
            "kind": "quality_upcycle",
            "recipe": spec.recipe,
            "product": product,
            "machine": machine,
            "target_quality": spec.target_quality,
            "target_rate": spec.target_rate,
            "output_cap": spec.output_cap,
            "quality_module": q_mod,
            "module_quality": spec.module_quality,
            "isolated": True,
            "quality_isolated": True,
            "tiers": active_tiers,
            "crafter_counts": crafter_counts,
            "recycler_counts": recycler_counts,
            "total_crafters": total_crafters,
            "total_recyclers": total_recyclers,
            "estimate": estimate.model_dump(),
            "raw_input_multiplier": estimate.raw_input_multiplier,
            "power_kw": total_power_kw,
            "width": w,
            "height": h,
        }
    )
    return lay
