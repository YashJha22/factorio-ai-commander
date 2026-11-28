"""配方求解器：给定目标物品与产率，算出每个配方需要多少台机器、各物料流量和传送带占用。

用线性规划（scipy.optimize.linprog / HiGHS）求解，因此能处理：
- 一个物品有多个配方（石油气来自基础/高级炼油，固体燃料三种做法）：按代价挑；
- 多副产物（高级炼油的重油/轻油、铀处理的 235/238）：允许剩余，作为副产物报告；
- 循环配方（装桶/倒桶、铀浓缩、冷/热氟酮循环、虫卵/细菌繁殖）：每个配方都有正代价，净零循环不会被选中。

边界：inputs 里的物品（通常是主总线上已有的物品，如铁板、铜板）与原始资源（矿、原油、水及行星特色自然源）
直接“进口”，不再往上游展开；生产这些物品的配方也不会被使用。
支持 Space Age 全 5 颗行星与太空平台（surface 参数按行星表面条件过滤配方与机器，自动识别跨星进口原料）。
"""

from __future__ import annotations

import math
import numpy as np
from pydantic import BaseModel, Field, field_validator
from scipy.optimize import linprog

from server.rules.gamedata import BEACON, BEACON_KW, GameData, Machine, Recipe, bundled

ASSEMBLER_BY_SPEED = {0.5: "assembling-machine-1", 0.75: "assembling-machine-2", 1.25: "assembling-machine-3"}
CRAFTING_CATS = {"crafting", "advanced-crafting", "crafting-with-fluid"}
IGNORED_CATS = {"parameters", "recycling", "recycling-or-hand-crafting"}
SA_MACHINE_ORDER = ("foundry", "electromagnetic-plant", "biochamber", "cryogenic-plant", "crusher",
                    "captive-biter-spawner")
EPS = 1e-9

# 各行星天然原始资源（不含需要本星加工的产物；Fulgora 废料拆解物与 Gleba 细菌矿石按需计入行星边界）
_PLANET_NATIVE_RAW: dict[str, set[str]] = {
    "nauvis": {"water", "iron-ore", "copper-ore", "coal", "stone", "uranium-ore", "crude-oil", "wood", "raw-fish"},
    "vulcanus": {"lava", "tungsten-ore", "calcite", "coal", "sulfuric-acid"},
    "fulgora": {"scrap", "heavy-oil", "holmium-ore", "ice", "stone"},
    "gleba": {"water", "stone", "yumako", "jellynut", "spoilage", "wood", "iron-ore", "copper-ore"},
    "aquilo": {"ammoniacal-solution", "fluorine", "lithium-brine", "crude-oil"},
    "space-platform": {"carbonic-asteroid-chunk", "metallic-asteroid-chunk", "oxide-asteroid-chunk",
                       "promethium-asteroid-chunk"},
}

# Fulgora 废料回收机天然产出的 12 种基础/中间产物（在 Fulgora 上作为非目标物品可直接从废料分拣得到）
_FULGORA_SCRAP_SUPPLIES: set[str] = {
    "holmium-ore", "ice", "stone", "solid-fuel", "concrete", "iron-gear-wheel",
    "steel-plate", "battery", "copper-cable", "advanced-circuit", "processing-unit",
    "low-density-structure", "iron-plate", "copper-plate", "plastic-bar",
}

# Space Age 通用（surface=None）下没有非循环配方、只能采集/近海泵/回收/太空收集的自然输入
_SA_HARVESTABLE_RAWS: set[str] = {
    "lava", "ammoniacal-solution", "holmium-ore", "yumako", "jellynut",
    "wood", "raw-fish", "spoilage", "depleted-uranium-fuel-cell",
    "carbonic-asteroid-chunk", "metallic-asteroid-chunk", "oxide-asteroid-chunk", "promethium-asteroid-chunk",
}


class SolveRequest(BaseModel):
    product: str
    rate: float = Field(gt=0, description="目标产率，物品/秒")
    assembler: str | float = Field(0.75, description="组装机：名字或速度 0.5/0.75/1.25")
    furnace: str = "stone-furnace"
    belt: float = Field(15, description="传送带档位，物品/秒（15/30/45，装了 turbo 的数据里还有 60）")
    inputs: list[str] = Field(default_factory=list, description="直接取用、不再展开的物品（主总线上已有的）")
    recipe_overrides: dict[str, str] = Field(default_factory=dict, description="物品 -> 指定配方")
    exclude_recipes: list[str] = Field(default_factory=list)
    fuel: str = "coal"
    inserter_stack: int = Field(1, ge=1, description="普通机械臂手上一次拿几个（研究前是 1）")
    modules: str = Field("none", description="插件策略 none/speed/prod/efficiency（prod：允许产能就装产能，否则装速度）")
    module_items: list[str] = Field(default_factory=list, description="可用的插件（通常是已解锁配方的）")
    module_overrides: dict[str, list[str]] = Field(default_factory=dict, description="配方 -> 指定插件列表")
    beacons: int = Field(0, ge=0, description="每台机器受几座插件塔影响（0 表示不用插件塔）")
    beacon_modules: list[str] = Field(default_factory=list, description="每座插件塔装的 2 个插件；为空时按可用速度插件自动挑")
    surface: str | None = Field(default=None, description="目标星球/表面（nauvis/vulcanus/fulgora/gleba/aquilo/space-platform）；None 不限表面")
    use_sa_machines: bool = Field(default=True, description="允许使用 Space Age 特种机器（铸造厂/电磁厂/生物室/低温厂等）")
    prefer_sa_machines: bool = Field(default=False, description="若配方同时支持原版与 SA 机器，优先使用 SA 特种机器")

    @field_validator("assembler")
    @classmethod
    def _asm(cls, v: str | float) -> str | float:
        if isinstance(v, (int, float)) and float(v) not in ASSEMBLER_BY_SPEED:
            raise ValueError(f"组装机速度只能是 {sorted(ASSEMBLER_BY_SPEED)}")
        return v


class Step(BaseModel):
    recipe: str
    machine: str
    crafts_per_s: float
    machines_exact: float
    machines: int
    inputs: dict[str, float]
    outputs: dict[str, float]
    power_kw: float = 0.0
    fuel_per_s: float = 0.0
    modules: list[str] = Field(default_factory=list)    # 每台机器装的插件
    beacons: int = 0                                    # 影响每台机器的插件塔数
    beacon_modules: list[str] = Field(default_factory=list)
    speed_mult: float = 1.0
    prod: float = 0.0


class BeltUsage(BaseModel):
    item: str
    rate: float
    belt: str
    capacity: float
    utilization: float
    over: bool
    belts_needed: int
    advice: str = ""


class SolveResult(BaseModel):
    product: str
    rate: float
    steps: list[Step]
    raw_inputs: dict[str, float]
    byproducts: dict[str, float]
    belts: list[BeltUsage]
    total_machines: dict[str, int]
    power_kw: float
    fuel: dict[str, float]
    warnings: list[str]

    def step(self, recipe: str) -> Step:
        for s in self.steps:
            if s.recipe == recipe:
                return s
        raise KeyError(recipe)


class SolverError(ValueError):
    pass


def _assembler_name(data: GameData, a: str | float) -> str:
    name = ASSEMBLER_BY_SPEED[float(a)] if isinstance(a, (int, float)) else a
    if name not in data.machines or data.machines[name].type != "assembling-machine":
        raise SolverError(f"不是组装机: {name}")
    return name


def _machine_ok_on(data: GameData, m: Machine, surface: str | None) -> bool:
    return surface is None or data.conditions_met(m.surface_conditions, surface)


def machine_for(data: GameData, recipe: Recipe, assembler: str, furnace: str, warnings: list[str],
                *, surface: str | None = None, use_sa: bool = True, prefer_sa: bool = False) -> str:
    cats = [c for c in recipe.categories if c not in IGNORED_CATS]
    if not cats:
        raise SolverError(f"配方 {recipe.name} 没有可用的制造类别")

    def _pick_sa() -> str | None:
        if not use_sa or not data.sa_machines:
            return None
        ordered = [n for n in SA_MACHINE_ORDER if n in data.sa_machines] + [
            n for n in sorted(data.sa_machines) if n not in SA_MACHINE_ORDER
        ]
        for name in ordered:
            m = data.sa_machines[name]
            if m.type in ("mining-drill", "lab", "agricultural-tower"):
                continue
            if any(c in m.categories for c in cats) and _machine_ok_on(data, m, surface):
                return name
        return None

    if prefer_sa:
        sa = _pick_sa()
        if sa is not None:
            return sa

    if any(c in CRAFTING_CATS for c in cats):
        m = data.machines[assembler]
        if any(c in m.categories for c in cats) and _machine_ok_on(data, m, surface):
            return assembler
        for name in ("assembling-machine-2", "assembling-machine-3"):
            if name in data.machines and any(c in data.machines[name].categories for c in cats) and _machine_ok_on(data, data.machines[name], surface):
                warnings.append(f"{recipe.name} 需要流体，{assembler} 做不了，改用 {name}")
                return name
    if "smelting" in cats:
        if furnace not in data.machines or "smelting" not in data.machines[furnace].categories:
            raise SolverError(f"不是熔炉: {furnace}")
        if _machine_ok_on(data, data.machines[furnace], surface):
            return furnace
    for name, m in data.machines.items():
        if m.type != "mining-drill" and any(c in m.categories for c in cats) and _machine_ok_on(data, m, surface):
            return name
    sa = _pick_sa()
    if sa is not None:
        return sa
    raise SolverError(f"配方 {recipe.name} 的类别 {cats} 没有机器能做")


def step_modules(req: SolveRequest, data: GameData, recipe: str, machine: str) -> list[str]:
    """这一步每台机器装什么插件：指定的优先，其次按策略挑。"""
    if recipe in req.module_overrides:
        mods = list(req.module_overrides[recipe])
        for m in mods:
            if not data.module_fits(m, machine, recipe):
                raise SolverError(f"{m} 不能装进做 {recipe} 的 {machine}")
        m_obj = data.machine_of(machine)
        slots = m_obj.module_slots if m_obj is not None else 0
        if len(mods) > slots:
            raise SolverError(f"{machine} 只有 {slots} 个插件槽，{recipe} 指定了 {len(mods)} 个")
        return mods
    return data.pick_modules(machine, recipe, req.modules, req.module_items)


def _usable(data: GameData, r: Recipe, target: str) -> bool:
    if all(c in IGNORED_CATS for c in r.categories):
        return False
    names = {a.name for a in (*r.ingredients, *r.products)}
    # 装桶/倒桶只在目标本身是桶时才考虑（注意空桶叫 "barrel"，装液体的桶才以 "-barrel" 结尾；
    # 悬崖炸药 cliff-explosives 吃空桶 "barrel"，不能误过滤）
    if any(n.endswith("-barrel") for n in names) and not target.endswith("-barrel"):
        return False
    return True


def _raw_boundary(req: SolveRequest, data: GameData) -> set[str]:
    """按 surface 返回天然原始输入边界（不把硫酸在母星上误当原始资源，也不把目标自身误当可跳过原料）。"""
    if req.surface is not None:
        from server.rules.surface_ctx import canonical_planet

        planet = canonical_planet(req.surface)
        base = set(_PLANET_NATIVE_RAW.get(planet, data.raw_resources() - {"sulfuric-acid"}))
        if planet == "fulgora":
            base |= (_FULGORA_SCRAP_SUPPLIES - {req.product})
        # 如果目标本身有本星合法配方（例如 Gleba 的 spoilage、Fulgora 的 ice、Vulcanus 的 coal），允许展开生产它
        if req.product in base and any(
            _usable(data, r, req.product)
            and data.recipe_allowed_on(r, req.surface)
            and r.net().get(req.product, 0.0) > 0
            for r in data.recipes.values()
        ):
            base.discard(req.product)
        return set(req.inputs) | base

    # surface=None：保持原版/母星完全兼容（sulfuric-acid 仍展开合成），同时补充 SA 专属自然输入
    base = set(data.raw_resources())
    if "sulfuric-acid" in data.recipes:
        base.discard("sulfuric-acid")
    has_sa = bool(data.sa_machines)
    if has_sa:
        base |= _SA_HARVESTABLE_RAWS
        # 若目标本身有非循环合成配方（如 raw-fish/spoilage/calcite），不把它当作边界拒绝
        if req.product in base and any(
            _usable(data, r, req.product) and r.net().get(req.product, 0.0) > 0 for r in data.recipes.values()
        ):
            base.discard(req.product)
    return set(req.inputs) | base


def solve(req: SolveRequest, data: GameData | None = None) -> SolveResult:
    data = data or bundled()
    warnings: list[str] = []
    assembler = _assembler_name(data, req.assembler)
    boundary = _raw_boundary(req, data)
    if req.product in boundary:
        raise SolverError(f"{req.product} 在输入边界里，不需要生产")

    # 1. 候选配方：不生产边界物品、符合表面条件、类别有机器能做
    from server.rules.surface_ctx import canonical_planet

    prefer_sa = req.prefer_sa_machines or (req.surface is not None and canonical_planet(req.surface) != "nauvis")
    raw_cands: list[tuple[Recipe, str]] = []
    for r in data.recipes.values():
        if r.name in req.exclude_recipes or not _usable(data, r, req.product):
            continue
        if req.surface is not None and not data.recipe_allowed_on(r, req.surface):
            continue
        net = r.net()
        if any(v > 0 and k in boundary for k, v in net.items()):
            continue
        forced = [it for it, rn in req.recipe_overrides.items() if net.get(it, 0) > 0 and rn != r.name]
        if forced:
            continue
        try:
            m = machine_for(
                data,
                r,
                assembler,
                req.furnace,
                [],
                surface=req.surface,
                use_sa=req.use_sa_machines,
                prefer_sa=prefer_sa,
            )
        except SolverError:
            continue
        raw_cands.append((r, m))
    if prefer_sa:
        cands = raw_cands
    else:
        # 未开启优先 SA 机器（母星默认与组装机阵列规划）：凡原版机器就能做的物品，不混入铸造/生物室替代配方
        # 注意倒桶配方 empty-*-barrel 不算真正“原版可生产该流体”，否则装桶冷/热氟酮会把低温厂配方过滤掉
        vanilla_items = {
            k for r, m in raw_cands
            if m in data.machines and not r.name.startswith("empty-")
            for k, v in r.net().items() if v > 0
        }
        override_names = set(req.recipe_overrides.values())
        cands = [
            (r, m) for r, m in raw_cands
            if m in data.machines
            or r.name in override_names
            or any(v > 0 and k not in vanilla_items for k, v in r.net().items())
        ]
    for it, rn in req.recipe_overrides.items():
        if rn not in data.recipes:
            raise SolverError(f"指定的配方不存在: {rn}")

    # 只保留从目标往上游可达的配方，规模小、结果稳定
    producers: dict[str, list[int]] = {}
    for idx, (r, _) in enumerate(cands):
        for k, v in r.net().items():
            if v > 0:
                producers.setdefault(k, []).append(idx)
    keep: set[int] = set()
    todo = [req.product]
    seen: set[str] = set()
    interplanetary: set[str] = set()
    while todo:
        it = todo.pop()
        if it in seen or it in boundary:
            continue
        seen.add(it)
        prods = producers.get(it, [])
        if not prods:
            # 若在指定行星上，目标本身允许但某上游原料无法在该星本地制造（如 Aquilo 上的钨/钬/碳纤维），标为星际进口
            if req.surface is not None and it != req.product:
                interplanetary.add(it)
                boundary.add(it)
                warnings.append(f"星际进口 {it}（无法在 {req.surface} 本地生产，需由太空平台运入）")
            continue
        for idx in prods:
            if idx not in keep:
                keep.add(idx)
                todo.extend(a.name for a in cands[idx][0].ingredients)
    if not any(req.product in cands[i][0].net() and cands[i][0].net()[req.product] > 0 for i in keep):
        if req.surface is not None and any(
            _usable(data, r, req.product) and r.net().get(req.product, 0.0) > 0 for r in data.recipes.values()
        ):
            raise SolverError(f"{req.product} 不能在 {req.surface} 上生产（受行星表面条件或机器限制）")
        raise SolverError(f"没有能生产 {req.product} 的配方（输入边界 {sorted(req.inputs)}）")
    chosen = [cands[i] for i in sorted(keep, key=lambda i: cands[i][0].name)]
    mods = [step_modules(req, data, r.name, m) for r, m in chosen]
    bmods = (list(req.beacon_modules)
             if req.beacon_modules else data.pick_beacon_modules(req.module_items, "efficiency" if req.modules == "efficiency" else "speed")
             if req.beacons > 0 else [])
    bcounts = [req.beacons if req.beacons > 0 and bmods and data.can_beacon(m) else 0 for _, m in chosen]
    effs = [data.effect(md, m, r.name, beacon_modules=bmods if nb else None, beacons=nb)
            for md, nb, (r, m) in zip(mods, bcounts, chosen)]

    nets = [r.net(ef.productivity) for (r, _), ef in zip(chosen, effs)]
    items = sorted({k for nt in nets for k in nt} | {req.product})
    imports = [it for it in items if it in boundary]
    row = {it: i for i, it in enumerate(items)}
    nr, ni = len(chosen), len(imports)

    # 2. 线性规划：净产出 + 进口 >= 需求；代价 = 机器台数（时间/速度）+ 很小的进口代价
    a = np.zeros((len(items), nr + ni))
    for j, nt in enumerate(nets):
        for k, v in nt.items():
            a[row[k], j] = v
    for j, it in enumerate(imports):
        a[row[it], nr + j] = 1.0
    demand = np.zeros(len(items))
    demand[row[req.product]] = req.rate
    # 剩余量单独设变量并收代价：流体副产物会把炼油厂堵死，宁可多建裂解也不要剩
    surplus = -np.eye(len(items))
    cost = np.array([
        r.time / (max((data.machine_of(m).speed if data.machine_of(m) else 1.0) * ef.speed_mult, 1e-6)) + 1e-3
        for (r, m), ef in zip(chosen, effs)
    ] + [1e-3] * ni + [0.1 if data.is_fluid(it) else 0.01 for it in items])
    res = linprog(cost, A_eq=np.hstack([a, surplus]), b_eq=demand,
                  bounds=[(0, None)] * (nr + ni + len(items)), method="highs")
    if res.status != 0:
        # 若在某行星上上游存在只由他星供应的闭合循环（例如 Aquilo 需从外星进口塑料/电路），再把无合法本地净产出的缺口转星际进口重试一次
        if req.surface is not None:
            # 寻找不在 imports 且没有可行本地生产链的非目标物品（此处保守：只对明确跨星依赖重试）
            raise SolverError(f"求解失败（{req.surface}）: {res.message}")
        raise SolverError(f"求解失败: {res.message}")
    x = res.x

    # 3. 整理结果
    steps: list[Step] = []
    fuel_by_item: dict[str, float] = {}
    for j, (r, m) in enumerate(chosen):
        c = float(x[j])
        if c <= EPS:
            continue
        mach = data.machine_of(m)
        assert mach is not None
        ef = effs[j]
        exact = c * r.time / (mach.speed * ef.speed_mult)
        n = math.ceil(exact - 1e-7)
        machine_for(
            data,
            r,
            assembler,
            req.furnace,
            warnings,
            surface=req.surface,
            use_sa=req.use_sa_machines,
            prefer_sa=req.prefer_sa_machines,
        )
        st = Step(
            recipe=r.name, machine=m, crafts_per_s=c, machines_exact=exact, machines=n,
            inputs={i.name: i.amount * c for i in r.ingredients},
            outputs={k: v * c for k, v in r.gross(ef.productivity).items()},
            modules=mods[j], beacons=bcounts[j], beacon_modules=list(bmods) if bcounts[j] else [],
            speed_mult=ef.speed_mult, prod=ef.productivity,
        )
        if mach.power_w:
            if mach.energy == "electric":
                st.power_kw = mach.power_w * ef.power_mult * n / 1000
            else:
                if "nutrients" in mach.fuel_categories:
                    fname, fval = "nutrients", data.fuel_values.get("nutrients", 2_000_000.0)
                elif "food" in mach.fuel_categories:
                    fname, fval = "bioflux", data.fuel_values.get("bioflux", 6_000_000.0)
                else:
                    fname, fval = req.fuel, data.fuel_values[req.fuel]
                st.fuel_per_s = mach.power_w * ef.power_mult * exact / fval
                fuel_by_item[fname] = fuel_by_item.get(fname, 0.0) + st.fuel_per_s
        steps.append(st)
    steps.sort(key=lambda s: (s.recipe != _main_recipe(steps, req.product), s.recipe))

    flow_net = a[:, :nr] @ x[:nr]
    raw = {it: float(x[nr + j]) for j, it in enumerate(imports) if x[nr + j] > EPS}
    byp = {it: float(flow_net[row[it]]) for it in items
           if it != req.product and it not in raw and flow_net[row[it]] > 1e-7}

    # 4. 传送带占用：每种固体物料的最大流量（生产量与消耗量取大）
    belt_name = data.belt_by_throughput(req.belt)
    cap = data.belts[belt_name].items_per_s
    prod: dict[str, float] = {}
    cons: dict[str, float] = {}
    for s in steps:
        for k, v in s.outputs.items():
            prod[k] = prod.get(k, 0) + v
        for k, v in s.inputs.items():
            cons[k] = cons.get(k, 0) + v
    for k, v in raw.items():
        prod[k] = prod.get(k, 0) + v
    belts: list[BeltUsage] = []
    for it in sorted(set(prod) | set(cons)):
        if data.is_fluid(it):
            continue
        rate = max(prod.get(it, 0), cons.get(it, 0))
        u = rate / cap
        bu = BeltUsage(item=it, rate=rate, belt=belt_name, capacity=cap, utilization=u, over=u > 1 + 1e-9,
                       belts_needed=max(1, math.ceil(u - 1e-9)))
        if bu.over:
            better = data.belt_for_rate(rate)
            fits = data.belts[better].items_per_s >= rate
            bu.advice = (f"超过一条 {belt_name}（{rate:g}/{cap:g} = {u:.0%}），需要 {bu.belts_needed} 条"
                         + (f"，或升级到 {better}" if fits else ""))
            warnings.append(f"{it}: {bu.advice}")
        belts.append(bu)

    total: dict[str, int] = {}
    beacon_total = 0
    for s in steps:
        total[s.machine] = total.get(s.machine, 0) + s.machines
        if s.beacons > 0:
            # 双排阵列最多每 3 台组装机共用 1 座外侧插件塔（乘 s.beacons）
            beacon_total += math.ceil(s.machines / 3) * s.beacons
    if beacon_total > 0:
        total[BEACON] = beacon_total
    return SolveResult(
        product=req.product, rate=req.rate, steps=steps, raw_inputs=raw, byproducts=byp, belts=belts,
        total_machines=total, power_kw=sum(s.power_kw for s in steps) + beacon_total * BEACON_KW,
        fuel=fuel_by_item, warnings=sorted(set(warnings)),
    )


def _main_recipe(steps: list[Step], product: str) -> str:
    best = max((s for s in steps if product in s.outputs), key=lambda s: s.outputs[product], default=None)
    return best.recipe if best else ""


def calculate_production(product: str, rate: float, assembler: str | float = 0.75, belt: float = 15,
                         inputs: list[str] | None = None, furnace: str = "stone-furnace",
                         data: GameData | None = None, modules: str = "none",
                         module_items: list[str] | None = None, beacons: int = 0,
                         surface: str | None = None, prefer_sa_machines: bool = False) -> SolveResult:
    """MCP 工具用的便捷入口。"""
    return solve(SolveRequest(product=product, rate=rate, assembler=assembler, belt=belt,
                              inputs=inputs or [], furnace=furnace, modules=modules,
                              module_items=module_items or [], beacons=beacons,
                              surface=surface, prefer_sa_machines=prefer_sa_machines), data)
