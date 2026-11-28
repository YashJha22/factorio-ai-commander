"""游戏数据：配方、机器、物流参数。

默认读取随包附带的 base 2.1.24 导出（server/data/base_2_1.json，由 tools/export_game_data.py 从
真实游戏导出，只含 base 模组）。如果用户的游戏装了别的模组，可以用同一个脚本导出一份 JSON，
通过 FAI_GAME_DATA 环境变量或 load_game_data(path) 加载，格式完全相同。
"""

from __future__ import annotations

import json
import math
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from server.core.utils import lua_list

BUNDLED = Path(__file__).resolve().parent.parent / "data" / "base_2_1.json"
BUNDLED_SA = Path(__file__).resolve().parent.parent / "data" / "space_age_2_1.json"


class Amount(BaseModel):
    type: Literal["item", "fluid"]
    name: str
    amount: float


class Recipe(BaseModel):
    name: str = ""
    time: float
    ingredients: list[Amount]
    products: list[Amount]
    categories: list[str]
    prod_ok: bool = True               # 允许产能插件（插件配方、铁轨、火箭部件以外的大多数配方都允许）
    surface_conditions: list[dict[str, Any]] = Field(default_factory=list)
    catalyst_out: dict[str, float] = Field(default_factory=dict)  # ignored_by_productivity（催化剂产出不吃产能加成）
    max_productivity: float | None = None
    prod_bonus: float = 0.0            # 配方产能研究加成（Factorio 2.1 LuaRecipe.productivity_bonus）

    def gross(self, prod: float = 0.0) -> dict[str, float]:
        """每次合成的总产出（不含原料扣除）。prod 是产能加成（非催化产物 ×(1+prod)，受 max_productivity 封顶）。"""
        eff_prod = max(0.0, prod)
        if self.max_productivity is not None:
            eff_prod = min(eff_prod, self.max_productivity)
        out: dict[str, float] = {}
        rem_cat = dict(self.catalyst_out)
        for p in self.products:
            cat = min(p.amount, rem_cat.get(p.name, 0.0))
            if cat > 0.0:
                rem_cat[p.name] = rem_cat.get(p.name, 0.0) - cat
            gross = cat + (p.amount - cat) * (1.0 + eff_prod)
            out[p.name] = out.get(p.name, 0.0) + gross
        return out

    def net(self, prod: float = 0.0) -> dict[str, float]:
        """每次合成的净产出（产物减原料），同名物品会抵消（如铀浓缩）。prod 是产能加成（非催化产物 ×(1+prod)）。"""
        out = self.gross(prod)
        for i in self.ingredients:
            out[i.name] = out.get(i.name, 0.0) - i.amount
        return out


class Machine(BaseModel):
    name: str = ""
    type: str
    speed: float
    categories: list[str] = Field(default_factory=list)
    size: tuple[int, int]
    power_w: float | None = None
    energy: Literal["electric", "burner"] = "electric"
    mining_radius: float | None = None
    module_slots: int = 0
    allowed: list[str] | None = None   # 允许的插件效果（None = 全部）
    rocket_parts_required: int = 0     # 仅发射井：原版 100、太空时代 50（由游戏导出覆盖）
    base_productivity: float = 0.0     # 内置产能加成（铸造厂 / 电磁厂 / 生物室 = 0.5）
    surface_conditions: list[dict[str, Any]] = Field(default_factory=list)
    heating_energy_w: float = 0.0      # Aquilo 防冻耗热功率（W）
    fuel_categories: list[str] = Field(default_factory=list)
    resource_drain: float = 1.0        # 采矿机矿脉消耗倍率（大型采矿机 = 0.5）
    science_drain: float = 1.0         # 研究中心科技包消耗倍率（生物实验室 = 0.5）
    resource_categories: list[str] = Field(default_factory=lambda: ["basic-solid"])


EFFECTS = ("speed", "productivity", "consumption", "pollution")
EFFECT_FLOOR = -0.8                    # 2.1.24 实测：速度、耗电加成下限 -80%
BEACON = "beacon"
BEACON_SLOTS = 2
BEACON_DIST_EFF = 1.5                  # 2.1.24 原型实测：distribution_effectivity = 1.5（1.1 是 0.5）
BEACON_REACH = 3                       # 3×3 插件塔往外各扩 3 格（9×9 供电/加成框，与机器间隔 ≤2 格可覆盖）
BEACON_KW = 480.0                      # 2.1.24 原型实测：每座插件塔恒定耗电 480 kW
# 2.1.24 原型实测 prototypes.entity["beacon"].profile（第 n 座起效系数 ≈ 1/√n）
BEACON_PROFILE: tuple[float, ...] = (
    1.0, 0.7071, 0.5773, 0.5, 0.4472, 0.4082, 0.3779, 0.3535, 0.3333, 0.3162,
    0.3015, 0.2886, 0.2773, 0.2672, 0.2581, 0.25, 0.2425, 0.2357, 0.2294, 0.2236,
    0.2182, 0.2132, 0.2085, 0.2041, 0.2, 0.1961, 0.1924, 0.1889, 0.1856, 0.1825,
    0.1796, 0.1767, 0.174, 0.1714, 0.169, 0.1666, 0.1643, 0.1622, 0.1601, 0.1581,
    0.1561, 0.1543, 0.1524, 0.1507, 0.149, 0.1474, 0.1458, 0.1443, 0.1428, 0.1414,
    0.14, 0.1386, 0.1373, 0.136, 0.1348, 0.1336, 0.1324, 0.1313, 0.1301, 0.129,
    0.128, 0.127, 0.1259, 0.125, 0.124, 0.123, 0.1221, 0.1212, 0.1203, 0.1195,
    0.1186, 0.1178, 0.117, 0.1162, 0.1154, 0.1147, 0.1139, 0.1132, 0.1125, 0.1118,
    0.1111, 0.1104, 0.1097, 0.1091, 0.1084, 0.1078, 0.1072, 0.1066, 0.1059, 0.1054,
    0.1048, 0.1042, 0.1036, 0.1031, 0.1025, 0.102, 0.1015, 0.101, 0.1005, 0.1,
)
BEACON_ALLOWED = {"speed", "consumption", "pollution"}


class ModuleSpec(BaseModel):
    category: str
    tier: int
    speed: float = 0.0
    productivity: float = 0.0
    consumption: float = 0.0
    pollution: float = 0.0

    def nonzero(self) -> list[str]:
        return [k for k in EFFECTS if abs(getattr(self, k)) > 1e-12]


class Effect(BaseModel):
    """插件合计效果（已按下限截断）。速度倍数 = 1+speed，产物倍数 = 1+productivity，耗电倍数 = 1+consumption。"""

    speed: float = 0.0
    productivity: float = 0.0
    consumption: float = 0.0
    pollution: float = 0.0

    @property
    def speed_mult(self) -> float:
        return 1.0 + self.speed

    @property
    def out_mult(self) -> float:
        return 1.0 + self.productivity

    @property
    def power_mult(self) -> float:
        return 1.0 + self.consumption


class Belt(BaseModel):
    items_per_s: float


class Underground(BaseModel):
    max_distance: int


class InserterSpec(BaseModel):
    rotation_speed: float  # 圈/tick
    extension_speed: float
    reach: int
    electric: bool
    belt_stack_size_bonus: int = 0
    filter_count: int = 0
    heating_energy_w: float = 0.0

    def items_per_s(self, stack: int = 1) -> float:
        """粗估吞吐：取放一次转一整圈（半圈去、半圈回），手上一次 stack 个。

        从传送带上抓取还要追物品，实际会再慢一点，所以这只是上限估计。
        """
        return self.rotation_speed * 60.0 * stack


Inserter = InserterSpec


class Pole(BaseModel):
    supply_distance: float
    wire_distance: float
    size: tuple[int, int]


class BoilerSpec(BaseModel):
    consumption_w: float
    target_temperature: float
    water_connections: list[tuple[float, float]]
    steam_output: tuple[float, float]


class EngineSpec(BaseModel):
    max_power_w: float
    steam_per_s: float
    connections: list[tuple[float, float]]


class PumpSpec(BaseModel):
    water_per_s: float
    output: tuple[float, float]
    output_direction: int


class PowerData(BaseModel):
    boiler: BoilerSpec
    steam_engine: EngineSpec = Field(alias="steam-engine")
    offshore_pump: PumpSpec = Field(alias="offshore-pump")
    steam_heat_capacity_j: float
    water_temperature: float

    model_config = {"populate_by_name": True}

    def steam_per_boiler(self) -> float:
        """一台锅炉每秒产蒸汽 = 功率 / (温差 × 比热)。"""
        dt = self.boiler.target_temperature - self.water_temperature
        return self.boiler.consumption_w / (dt * self.steam_heat_capacity_j)


class Resource(BaseModel):
    time: float
    category: str
    products: list[tuple[str, str, float]]
    fluid: str | None = None
    fluid_amount: float = 10.0         # 2.1.24 实测：每 10 个矿消耗的流体量（铀矿 10 = 每矿 1 硫酸）
    infinite: bool = False


class SurfaceProto(BaseModel):
    """星球 / 表面属性原型（Space Age surface_properties）。"""

    name: str = ""
    gravity: float = 10.0
    pressure: float = 1000.0
    magnetic_field: float = 90.0
    solar_power: float = 100.0
    pollutant: str | None = None
    daytime_ticks: int | None = None
    properties: dict[str, float] = Field(default_factory=dict)

    def all_properties(self) -> dict[str, float]:
        out = {
            "gravity": self.gravity,
            "pressure": self.pressure,
            "magnetic-field": self.magnetic_field,
            "solar-power": self.solar_power,
        }
        out.update(self.properties)
        return out


class ItemProto(BaseModel):
    """物品原型补充信息（腐败、燃料、火箭载重）。"""

    name: str = ""
    spoil_ticks: int = 0
    spoil_result: str | None = None
    fuel_category: str | None = None
    fuel_value_j: float = 0.0
    rocket_lift_weight: float | None = None
    stack_size: int = 50


class TileProto(BaseModel):
    """地砖原型补充信息（填海物品、近海流体、高架铁路桥墩兼容性）。"""

    name: str = ""
    fluid: str | None = None
    collision_layers: list[str] = Field(default_factory=list)
    fill_item: str | None = None
    overlay_item: str | None = None
    supports_rail_support: bool = False


class TurretProto(BaseModel):
    """炮塔 / 防御原型补充信息（Space Age 特斯拉、火箭、磁轨炮、火炮等）。"""

    name: str = ""
    type: str = ""
    size: tuple[int, int] = (2, 2)
    range: float = 0.0
    min_range: float = 0.0
    power_w: float | None = None
    ammo_categories: list[str] = Field(default_factory=list)
    heating_energy_w: float = 0.0
    surface_conditions: list[dict[str, Any]] = Field(default_factory=list)


class GameData(BaseModel):
    game_version: str
    mods: list[str]
    recipes: dict[str, Recipe]
    machines: dict[str, Machine]
    resources: dict[str, Resource]
    belts: dict[str, Belt]
    undergrounds: dict[str, Underground]
    inserters: dict[str, InserterSpec]
    poles: dict[str, Pole]
    sizes: dict[str, tuple[int, int]]
    fuel_values: dict[str, float]
    power: PowerData
    lab_inputs: list[str]
    electric_entities: list[str]
    modules: dict[str, ModuleSpec] = Field(default_factory=dict)
    # Space Age 扩展注册表（独立于 vanilla machines/inserters，确保母星默认行为与测试 100% 兼容）
    sa_machines: dict[str, Machine] = Field(default_factory=dict)
    sa_inserters: dict[str, InserterSpec] = Field(default_factory=dict)
    sa_turrets: dict[str, TurretProto] = Field(default_factory=dict)
    surfaces: dict[str, SurfaceProto] = Field(default_factory=dict)
    items: dict[str, ItemProto] = Field(default_factory=dict)
    tiles: dict[str, TileProto] = Field(default_factory=dict)

    def model_post_init(self, _ctx: object) -> None:
        for k, r in self.recipes.items():
            r.name = k
        for k, m in self.machines.items():
            m.name = k
        for k, m in self.sa_machines.items():
            m.name = k
        for k, t in self.sa_turrets.items():
            t.name = k
        for k, s in self.surfaces.items():
            s.name = k
        for k, it in self.items.items():
            it.name = k
        for k, tl in self.tiles.items():
            tl.name = k
        # 同类不同档的传送带家族外形相同
        for fam, base in (("transport-belt", "transport-belt"), ("underground-belt", "underground-belt"),
                          ("splitter", "splitter")):
            if base not in self.sizes:
                continue
            for tier in ("fast-", "express-", "turbo-"):
                self.sizes.setdefault(tier + fam, self.sizes[base])
        # 出口限速器用的组合器（老数据文件里没有）：朝北时判断/算术 1x2、常量 1x1，判断/算术用电
        for name, size in (("decider-combinator", (1, 2)), ("arithmetic-combinator", (1, 2)),
                           ("constant-combinator", (1, 1)),
                           # 太空平台（E2）：补给站和平台布局用到的（老数据文件里没有）
                           ("roboport", (4, 4)), ("passive-provider-chest", (1, 1)), ("storage-chest", (1, 1)),
                           ("requester-chest", (1, 1)), ("active-provider-chest", (1, 1)), ("buffer-chest", (1, 1)),
                           ("asteroid-collector", (3, 3)), ("crusher", (2, 3)),
                           ("space-platform-hub", (8, 8)), ("cargo-bay", (4, 4)), ("thruster", (4, 5)),
                           # 白瓶平台和着陆台（E3）、插件塔（D3）、核电（D4）
                           ("cargo-landing-pad", (8, 8)), ("electric-furnace", (3, 3)), ("beacon", (3, 3)),
                           ("nuclear-reactor", (5, 5)), ("heat-pipe", (1, 1)), ("heat-exchanger", (3, 2)),
                           ("steam-turbine", (3, 5)), ("centrifuge", (3, 3)), ("steel-chest", (1, 1)),
                           # 火车物流（阶段 F）与高架铁路（Space Age）
                           ("straight-rail", (2, 2)), ("half-diagonal-rail", (2, 2)),
                           ("curved-rail-a", (4, 4)), ("curved-rail-b", (4, 4)),
                           ("elevated-straight-rail", (2, 2)), ("elevated-half-diagonal-rail", (2, 2)),
                           ("elevated-curved-rail-a", (4, 4)), ("elevated-curved-rail-b", (4, 4)),
                           ("rail-ramp", (2, 16)), ("rail-support", (3, 3)),
                           ("train-stop", (2, 2)), ("rail-signal", (1, 1)), ("rail-chain-signal", (1, 1)),
                           ("locomotive", (2, 6)), ("cargo-wagon", (2, 6)), ("fluid-wagon", (2, 6)),
                           # 防御设施（含 Space Age 炮塔与避雷设施）
                           ("gun-turret", (2, 2)), ("laser-turret", (2, 2)), ("flamethrower-turret", (2, 3)),
                           ("stone-wall", (1, 1)), ("gate", (1, 1)), ("radar", (3, 3)), ("land-mine", (1, 1)),
                           ("tesla-turret", (4, 4)), ("rocket-turret", (3, 3)),
                           ("railgun-turret", (3, 5)), ("artillery-turret", (3, 3)),
                           ("lightning-rod", (1, 1)), ("lightning-collector", (2, 2)),
                           # Space Age 生产与能源建筑
                           ("foundry", (5, 5)), ("electromagnetic-plant", (4, 4)), ("cryogenic-plant", (5, 5)),
                           ("biochamber", (3, 3)), ("recycler", (2, 4)), ("captive-biter-spawner", (5, 5)),
                           ("big-mining-drill", (5, 5)), ("biolab", (5, 5)), ("agricultural-tower", (3, 3)),
                           ("heating-tower", (3, 3)), ("fusion-reactor", (6, 6)), ("fusion-generator", (3, 5)),
                           ("stack-inserter", (1, 1))):
            self.sizes.setdefault(name, size)
        self.fuel_values.setdefault("uranium-fuel-cell", 8_000_000_000.0)
        # 太阳能场（D2）、插件塔（D3）、核电汽轮机（D4）、防御、以及 Space Age 用电建筑：要在电线杆供电范围里才接得上电网
        for name in ("decider-combinator", "arithmetic-combinator", "solar-panel", "accumulator", "beacon",
                     "steam-turbine", "laser-turret", "radar",
                     "foundry", "electromagnetic-plant", "cryogenic-plant", "recycler", "crusher",
                     "big-mining-drill", "biolab", "agricultural-tower", "stack-inserter",
                     "tesla-turret", "railgun-turret", "fusion-reactor", "fusion-generator",
                     "lightning-rod", "lightning-collector", "asteroid-collector"):
            if name not in self.electric_entities:
                self.electric_entities.append(name)

    # ---- 插件 ----

    def module_fits(self, module: str, machine: str, recipe: str | None = None) -> bool:
        """插件能不能插进这台机器（做这个配方时）：插件的每种效果都要机器和配方允许（品质不管）。"""
        mod = self.modules.get(module)
        m = self.machine_of(machine)
        if mod is None or m is None or m.module_slots <= 0:
            return False
        for k in mod.nonzero():
            if m.allowed is not None and k not in m.allowed:
                return False
            if k == "productivity" and recipe and recipe in self.recipes and not self.recipes[recipe].prod_ok:
                return False
        return True

    @staticmethod
    def beacon_profile(count: int) -> float:
        if count <= 0:
            return 0.0
        return BEACON_PROFILE[count - 1] if count <= len(BEACON_PROFILE) else BEACON_PROFILE[-1]

    def can_beacon(self, machine: str) -> bool:
        """2.1.24 实测：有插件槽（assembling-machine-1、石炉、钢炉没有插件槽，不吃插件塔）且允许速度效果的机器才受插件塔影响。"""
        m = self.machine_of(machine)
        return m is not None and m.module_slots > 0 and (m.allowed is None or "speed" in m.allowed)

    def beacon_module_fits(self, module: str) -> bool:
        """插件能不能放进插件塔（只允许速度、节能，不允许产能和品质）。"""
        mod = self.modules.get(module)
        if mod is None or mod.category not in ("speed", "efficiency"):
            return False
        return all(k in BEACON_ALLOWED for k in mod.nonzero())

    def pick_beacon_modules(self, available: list[str] | set[str], policy: str = "speed") -> list[str]:
        """给一座插件塔挑 2 个插件：默认挑最高档速度插件（efficiency 策略挑节能插件）。"""
        if policy == "none" or not available:
            return []
        cat = "efficiency" if policy == "efficiency" else "speed"
        best = self.best_module(cat, available)
        if best and self.beacon_module_fits(best):
            return [best] * BEACON_SLOTS
        return []

    def effect(self, modules: list[str] | None, machine: str | None = None, recipe: str | None = None,
               beacon_modules: list[str] | list[list[str]] | None = None, beacons: int = 0) -> Effect:
        """一台机器装这些插件（外加 beacons 座插件塔）的合计效果。包含机器内置产能加成（如铸造厂/电磁厂/生物室 +50%）及配方产能科技加成。"""
        tot = dict.fromkeys(EFFECTS, 0.0)
        m_obj = self.machine_of(machine) if machine is not None else None
        if m_obj is not None and m_obj.base_productivity:
            tot["productivity"] += m_obj.base_productivity
        if recipe and recipe in self.recipes and self.recipes[recipe].prod_bonus:
            tot["productivity"] += self.recipes[recipe].prod_bonus
        for name in modules or []:
            mod = self.modules.get(name)
            if mod is None:
                raise KeyError(f"没有插件数据: {name}")
            if machine is not None and not self.module_fits(name, machine, recipe):
                raise ValueError(f"{name} 不能装进 {machine}" + (f"（配方 {recipe}）" if recipe else ""))
            for k in EFFECTS:
                tot[k] += getattr(mod, k)
        if beacons > 0 and beacon_modules and (machine is None or self.can_beacon(machine)):
            if isinstance(beacon_modules[0], list):
                per_beacon: list[list[str]] = [list(b) for b in beacon_modules[:beacons]]  # type: ignore[arg-type]
            else:
                per_beacon = [list(beacon_modules)] * beacons  # type: ignore[arg-type]
            btot = dict.fromkeys(EFFECTS, 0.0)
            for bms in per_beacon:
                if len(bms) > BEACON_SLOTS:
                    raise ValueError(f"插件塔只有 {BEACON_SLOTS} 个槽，给了 {len(bms)} 个")
                for name in bms:
                    if not name:
                        continue
                    mod = self.modules.get(name)
                    if mod is None:
                        raise KeyError(f"没有插件数据: {name}")
                    if not self.beacon_module_fits(name):
                        raise ValueError(f"{name} 不能放进插件塔")
                    for k in BEACON_ALLOWED:
                        btot[k] += getattr(mod, k)
            mult = BEACON_DIST_EFF * self.beacon_profile(len(per_beacon))
            for k in BEACON_ALLOWED:
                if m_obj is not None and m_obj.allowed is not None and k not in m_obj.allowed:
                    continue
                raw = btot[k] * mult
                # 2.1.24 实测：插件塔传过来的合计效果按 0.01%（1e-4）截断（例如 2 座塔传耗电 2.96982 → 2.9698）
                tot[k] += math.trunc(raw * 10000 + (1e-9 if raw >= 0 else -1e-9)) / 10000
        for k in ("speed", "consumption", "pollution"):
            tot[k] = max(EFFECT_FLOOR, tot[k])
        tot["productivity"] = max(0.0, tot["productivity"])
        if recipe and recipe in self.recipes and self.recipes[recipe].max_productivity is not None:
            tot["productivity"] = min(tot["productivity"], self.recipes[recipe].max_productivity)
        return Effect(**tot)

    def best_module(self, category: str, available: list[str] | set[str]) -> str | None:
        cands = [n for n in available if n in self.modules and self.modules[n].category == category]
        return max(cands, key=lambda n: (self.modules[n].tier, n)) if cands else None

    def pick_modules(self, machine: str, recipe: str | None, policy: str, available: list[str] | set[str]) -> list[str]:
        """按策略给一台机器挑插件（插满）：
        - none：不装；speed：速度插件；efficiency：节能插件；
        - prod：配方和机器允许产能就装产能插件，否则装速度插件。
        每类都用 available 里最高档的。"""
        m = self.machine_of(machine)
        if policy == "none" or m is None or m.module_slots <= 0 or not available:
            return []
        order = {"speed": ["speed"], "efficiency": ["efficiency"], "prod": ["productivity", "speed"]}.get(policy)
        if order is None:
            raise ValueError(f"插件策略只能是 none/speed/prod/efficiency，不是 {policy}")
        for cat in order:
            best = self.best_module(cat, available)
            if best and self.module_fits(best, machine, recipe):
                return [best] * m.module_slots
        return []

    # ---- 查询 ----

    def machine_of(self, name: str) -> Machine | None:
        """按名字查找机器（优先本体 machines，其次 sa_machines）。"""
        return self.machines.get(name) or self.sa_machines.get(name)

    def inserter_of(self, name: str) -> InserterSpec | None:
        """按名字查找机械臂（优先本体 inserters，其次 sa_inserters）。"""
        return self.inserters.get(name) or self.sa_inserters.get(name)

    def surface_properties(self, surface: str) -> dict[str, float]:
        """查询某表面的物理属性（优先实时导出 surfaces，回退到 PLANET_PROFILES 默认值）。"""
        from server.rules.surface_ctx import canonical_planet, planet_profile
        key = (surface or "").strip()
        sp = self.surfaces.get(key) or self.surfaces.get(canonical_planet(key))
        if sp is not None:
            return sp.all_properties()
        return dict(planet_profile(key).default_properties)

    def conditions_met(self, conditions: list[dict[str, Any]], surface: str) -> bool:
        """判断 surface_conditions 是否满足目标表面的物理属性。"""
        if not conditions:
            return True
        props = self.surface_properties(surface)
        for cond in conditions:
            prop = cond.get("property")
            if not prop:
                continue
            val = float(props.get(prop, 0.0))
            lo = cond.get("min")
            hi = cond.get("max")
            if lo is not None and val < float(lo) - 1e-9:
                return False
            if hi is not None and val > float(hi) + 1e-9:
                return False
        return True

    def machines_for_surface(self, surface: str, include_sa: bool = True) -> dict[str, Machine]:
        """返回在指定表面上允许建造的机器集合（include_sa=True 时合并 sa_machines）。"""
        pool: dict[str, Machine] = dict(self.machines)
        if include_sa:
            pool.update(self.sa_machines)
        return {name: m for name, m in pool.items() if self.conditions_met(m.surface_conditions, surface)}

    def recipe_allowed_on(self, recipe: str | Recipe, surface: str) -> bool:
        """判断配方是否允许在指定表面上生产。"""
        r = self.recipes.get(recipe) if isinstance(recipe, str) else recipe
        if r is None:
            return False
        return self.conditions_met(r.surface_conditions, surface)

    def net_product_rate(self, recipe: str | Recipe, item: str, prod_bonus: float = 0.0, speed: float = 1.0) -> float:
        """配方对某物品的净产出速率（件/秒，按催化剂不吃产能及 max_productivity 折算）。"""
        r = self.recipes[recipe] if isinstance(recipe, str) else recipe
        if r.time <= 0:
            return 0.0
        return r.net(prod_bonus).get(item, 0.0) * speed / r.time

    def raw_resources_for_surface(self, surface: str) -> set[str]:
        """包含该表面近海流体（如 Vulcanus 熔岩、Fulgora 重油海、Aquilo 氨溶液）的原矿集合。"""
        from server.rules.surface_ctx import planet_profile
        out = self.raw_resources()
        fluid = planet_profile(surface).offshore_fluid
        if fluid:
            out.add(fluid)
        return out

    def size_of(self, name: str) -> tuple[int, int]:
        if name in self.sizes:
            return self.sizes[name]
        if name in self.machines:
            return self.machines[name].size
        if name in self.sa_machines:
            return self.sa_machines[name].size
        if name in self.sa_turrets:
            return self.sa_turrets[name].size
        raise KeyError(f"没有实体尺寸数据: {name}")

    def is_electric(self, name: str) -> bool:
        return name in self.electric_entities

    def is_fluid(self, name: str) -> bool:
        if name == "fusion-plasma":
            return True
        for r in self.recipes.values():
            for a in (*r.ingredients, *r.products):
                if a.name == name:
                    return a.type == "fluid"
        return False

    def raw_resources(self) -> set[str]:
        out: set[str] = {"water"}
        for res in self.resources.values():
            for _, name, _ in res.products:
                out.add(name)
        return out

    def belt_for_rate(self, rate: float) -> str:
        for name, b in sorted(self.belts.items(), key=lambda kv: kv[1].items_per_s):
            if b.items_per_s >= rate:
                return name
        return max(self.belts, key=lambda k: self.belts[k].items_per_s)

    def belt_by_throughput(self, items_per_s: float) -> str:
        for name, b in self.belts.items():
            if abs(b.items_per_s - items_per_s) < 1e-6:
                return name
        raise KeyError(f"本游戏数据里没有 {items_per_s}/s 的传送带（有 {sorted(b.items_per_s for b in self.belts.values())}）")

    def underground_for(self, belt: str) -> str:
        return {"transport-belt": "underground-belt", "fast-transport-belt": "fast-underground-belt",
                "express-transport-belt": "express-underground-belt", "turbo-transport-belt": "turbo-underground-belt"}[belt]

    def splitter_for(self, belt: str) -> str:
        return {"transport-belt": "splitter", "fast-transport-belt": "fast-splitter",
                "express-transport-belt": "express-splitter", "turbo-transport-belt": "turbo-splitter"}[belt]

    @classmethod
    def load_vanilla(cls) -> GameData:
        """加载内置原版 2.1.24 游戏数据。"""
        return bundled()

    @classmethod
    def load_space_age(cls) -> GameData:
        """加载内置太空时代（Space Age 2.1.24）离线完整数据包。"""
        return bundled_space_age()

    def vanilla_space_science(self) -> tuple[str, int, int] | None:
        """原版 2.1（无太空时代）通过火箭发射卫星换白瓶：(载荷物品, 每发白瓶数, 每发所需火箭零件数)。
        太空时代无 satellite 配方（且存在 space-platform-foundation），返回 None。"""
        if "satellite" not in self.recipes or "rocket-part" not in self.recipes:
            return None
        if "space-platform-foundation" in self.recipes:
            return None
        silo = self.machines.get("rocket-silo")
        parts = (silo.rocket_parts_required if silo and silo.rocket_parts_required > 0 else 100)
        return ("satellite", 1000, parts)


def load_game_data(path: str | Path | None = None) -> GameData:
    """读取游戏数据。path 为空时依次看 FAI_GAME_DATA 环境变量、内置 base 数据。"""
    p = Path(path) if path else Path(os.environ["FAI_GAME_DATA"]) if os.environ.get("FAI_GAME_DATA") else BUNDLED
    return GameData.model_validate(json.loads(p.read_text(encoding="utf-8")))


@lru_cache(maxsize=1)
def bundled() -> GameData:
    return load_game_data(BUNDLED)


@lru_cache(maxsize=1)
def bundled_space_age() -> GameData:
    return load_game_data(BUNDLED_SA)


def load_bundled(space_age: bool = False) -> GameData:
    """加载内置数据包：space_age=False 为原版 2.1.24，space_age=True 为太空时代 2.1.24。"""
    return bundled_space_age() if space_age else bundled()


def lua_list(v: object) -> list[Any]:
    """Lua 的 table_to_json 把空数组编成 {}，这里统一还原成列表。"""
    return list(v) if isinstance(v, list) else []


# Space Age 已知机器默认补充参数（兼容未导出 bp/fuel_cats/drain/heat_w 的老 Mod 导出数据）
_SA_MACHINE_DEFAULTS: dict[str, dict[str, Any]] = {
    "foundry": {"base_productivity": 0.5, "heating_energy_w": 300_000.0},
    "electromagnetic-plant": {"base_productivity": 0.5, "heating_energy_w": 100_000.0},
    "cryogenic-plant": {"base_productivity": 0.0, "heating_energy_w": 100_000.0},
    "biochamber": {"base_productivity": 0.5, "energy": "burner", "fuel_categories": ["nutrients"],
                   "heating_energy_w": 100_000.0},
    "recycler": {"heating_energy_w": 100_000.0},
    "big-mining-drill": {"resource_drain": 0.5, "heating_energy_w": 200_000.0},
    "biolab": {"science_drain": 0.5},
    "agricultural-tower": {"heating_energy_w": 100_000.0},
}

_SA_INSERTER_DEFAULTS: dict[str, dict[str, Any]] = {
    "stack-inserter": {"extension_speed": 0.1, "reach": 1, "electric": True,
                       "belt_stack_size_bonus": 3, "filter_count": 5, "heating_energy_w": 50_000.0},
}


def _parse_surface_conditions(raw: object) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in lua_list(raw):
        if isinstance(item, dict) and item.get("property"):
            entry: dict[str, Any] = {"property": str(item["property"])}
            if item.get("min") is not None:
                entry["min"] = float(item["min"])
            if item.get("max") is not None:
                entry["max"] = float(item["max"])
            out.append(entry)
    return out


def _parse_catalyst_out(raw: object) -> dict[str, float]:
    out: dict[str, float] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if v is not None and float(v) > 0:
                out[str(k)] = float(v)
    elif isinstance(raw, list):
        for pair in raw:
            if isinstance(pair, (list, tuple)) and len(pair) >= 2 and float(pair[1]) > 0:
                out[str(pair[0])] = out.get(str(pair[0]), 0.0) + float(pair[1])
    return out


def _apply_machine_sa_fields(target: Machine, m: dict[str, Any]) -> None:
    if m.get("bp") is not None:
        target.base_productivity = float(m["bp"])
    if m.get("sc") is not None:
        target.surface_conditions = _parse_surface_conditions(m["sc"])
    if m.get("heat_w") is not None:
        target.heating_energy_w = float(m["heat_w"])
    fuel_cats = lua_list(m.get("fuel_cats"))
    if fuel_cats:
        target.fuel_categories = [str(c) for c in fuel_cats]
    if m.get("energy") in ("electric", "burner"):
        target.energy = m["energy"]
    elif fuel_cats and target.type != "mining-drill":
        target.energy = "burner"
    if m.get("drain") is not None:
        if target.type == "lab":
            target.science_drain = float(m["drain"])
        else:
            target.resource_drain = float(m["drain"])
    res_cats = lua_list(m.get("res_cats"))
    if res_cats:
        target.resource_categories = [str(c) for c in res_cats]
    elif target.type == "mining-drill" and target.categories:
        target.resource_categories = list(target.categories)
    if m.get("w") is not None:
        target.power_w = float(m["w"])


def overlay_live(base: GameData, recipes: dict[str, dict[str, Any]] | None = None,
                 machines: dict[str, dict[str, Any]] | None = None,
                 logistics: dict[str, dict[str, dict[str, Any]]] | None = None,
                 modules: dict[str, dict[str, Any]] | None = None,
                 resources: dict[str, dict[str, Any]] | None = None,
                 sa_entities: dict[str, dict[str, Any]] | None = None,
                 surfaces: dict[str, dict[str, Any]] | None = None,
                 items: dict[str, dict[str, Any]] | None = None,
                 tiles: dict[str, dict[str, Any]] | None = None) -> GameData:
    """把游戏里导出的真实数据盖到内置数据上（MachineSpeedMultiplier 之类的 Mod 会改速度）。

    recipes / machines / logistics / modules / resources / sa_entities / surfaces / items / tiles
    分别是 Mod export_prototypes 的同名结果。
    只覆盖能从游戏里读到的字段：配方时间、原料、产物、类别、表面条件、催化剂；本体机器更新到 machines，
    太空时代新增机器/机械臂/炮塔分别写入 sa_machines / sa_inserters / sa_turrets，保持本体默认规划向后兼容。
    """
    d = base.model_copy(deep=True)
    for name, r in (recipes or {}).items():
        ing = [Amount(type=t, name=n, amount=float(a)) for t, n, a in lua_list(r.get("i"))]
        prod = [Amount(type=t, name=n, amount=float(a)) for t, n, a in lua_list(r.get("p"))]
        # 兼容 0.1.17 及更老 Mod：未读 shared_probability 时把 uranium-processing 的 U-235/U-238 都导出成 1.0
        if (name == "uranium-processing" and len(prod) == 2
                and all(abs(p.amount - 1.0) < 1e-6 for p in prod) and name in base.recipes):
            prod = [p.model_copy() for p in base.recipes[name].products]
        cats = [str(c) for c in lua_list(r.get("c"))]
        d.recipes[name] = Recipe(
            name=name, time=float(r["t"]), ingredients=ing, products=prod, categories=cats,
            prod_ok=not r.get("np"),
            surface_conditions=_parse_surface_conditions(r.get("sc")),
            catalyst_out=_parse_catalyst_out(r.get("cat")),
            max_productivity=(float(r["max_prod"]) if r.get("max_prod") is not None else None),
            prod_bonus=float(r.get("pb") or 0.0),
        )
    for name, m in (machines or {}).items():
        if name in d.machines:
            target = d.machines[name]
            target.speed = float(m["speed"])
            cats = lua_list(m.get("cats"))
            if cats:
                target.categories = [str(c) for c in cats]
            if m.get("slots") is not None:
                target.module_slots = int(m["slots"])
            allowed = m.get("allowed")
            if isinstance(allowed, (list, dict)):
                target.allowed = sorted(str(a) for a in lua_list(allowed))
            if m.get("rpr"):
                target.rocket_parts_required = int(m["rpr"])
            _apply_machine_sa_fields(target, m)
        else:
            sz_raw = lua_list(m.get("size"))
            size = (int(sz_raw[0]), int(sz_raw[1])) if len(sz_raw) >= 2 else d.sizes.get(name, (3, 3))
            d.sizes.setdefault(name, size)
            cats = [str(c) for c in lua_list(m.get("cats"))]
            allowed_raw = m.get("allowed")
            allowed = sorted(str(a) for a in lua_list(allowed_raw)) if isinstance(allowed_raw, (list, dict)) else None
            defs = _SA_MACHINE_DEFAULTS.get(name, {})
            m_type = str(m.get("type") or "assembling-machine")
            mach = Machine(
                name=name,
                type=m_type,
                speed=float(m.get("speed", 1.0)),
                categories=cats,
                size=size,
                power_w=(float(m["w"]) if m.get("w") is not None else None),
                energy=defs.get("energy", "electric"),
                mining_radius=(float(m["radius"]) if m.get("radius") is not None else None),
                module_slots=int(m.get("slots", 0)),
                allowed=allowed,
                rocket_parts_required=int(m.get("rpr", 0) or 0),
                base_productivity=float(defs.get("base_productivity", 0.0)),
                heating_energy_w=float(defs.get("heating_energy_w", 0.0)),
                fuel_categories=list(defs.get("fuel_categories", [])),
                resource_drain=float(defs.get("resource_drain", 1.0)),
                science_drain=float(defs.get("science_drain", 1.0)),
                resource_categories=(list(cats) if m_type == "mining-drill" and cats else ["basic-solid"]),
            )
            _apply_machine_sa_fields(mach, m)
            d.sa_machines[name] = mach
        # 实时 lab/biolab 科技包列表（保留原有 7 包顺序，新增太空时代科技包追加在后面）
        for pack in lua_list(m.get("lab_inputs")):
            ps = str(pack)
            if ps and ps not in d.lab_inputs:
                d.lab_inputs.append(ps)
    for name, mo in (modules or {}).items():
        eff = mo.get("eff") or {}
        d.modules[name] = ModuleSpec(category=str(mo["cat"]), tier=int(mo["tier"]),
                                     **{k: float(eff.get(k, 0.0)) for k in EFFECTS})
    logi = logistics or {}
    # 游戏里有、内置数据没有的传送带 / 地下带（太空时代的 turbo）也加进来：玩家建的这些带子会出现在寻路障碍里，
    # 地下带配对要知道它的最大距离。只加数据，不进自动档位（TIERS），要用得在计划里指定带级
    for name, b in (logi.get("belts") or {}).items():
        if name in d.belts:
            d.belts[name].items_per_s = float(b["items_per_s"])
        elif b.get("items_per_s"):
            d.belts[name] = Belt(items_per_s=float(b["items_per_s"]))
    for name, u in (logi.get("undergrounds") or {}).items():
        if u.get("max"):
            d.undergrounds[name] = Underground(max_distance=int(u["max"]))
    for name, ins in (logi.get("inserters") or {}).items():
        if name in d.inserters:
            if ins.get("rot"):
                d.inserters[name].rotation_speed = float(ins["rot"])
            if ins.get("stack_bonus") is not None:
                d.inserters[name].belt_stack_size_bonus = int(ins["stack_bonus"])
            if ins.get("filters") is not None:
                d.inserters[name].filter_count = int(ins["filters"])
            if ins.get("heat_w") is not None:
                d.inserters[name].heating_energy_w = float(ins["heat_w"])
        elif ins.get("rot") or name in _SA_INSERTER_DEFAULTS:
            defs = _SA_INSERTER_DEFAULTS.get(name, {})
            d.sa_inserters[name] = InserterSpec(
                rotation_speed=float(ins.get("rot", 0.04)),
                extension_speed=float(ins.get("ext", defs.get("extension_speed", 0.1))),
                reach=int(ins.get("reach", defs.get("reach", 1))),
                electric=bool(ins.get("electric", defs.get("electric", True))),
                belt_stack_size_bonus=int(ins.get("stack_bonus", defs.get("belt_stack_size_bonus", 0))),
                filter_count=int(ins.get("filters", defs.get("filter_count", 0))),
                heating_energy_w=float(ins.get("heat_w", defs.get("heating_energy_w", 0.0))),
            )
    for name, res in (resources or {}).items():
        raw_p = lua_list(res.get("p") if res.get("p") is not None else res.get("products"))
        prods = [(str(t), str(n), float(a)) for t, n, a in raw_p]
        d.resources[name] = Resource(
            time=float(res.get("t", res.get("time", 1.0))),
            category=str(res.get("cat", res.get("category", "basic-solid"))),
            products=prods,
            fluid=(str(res["fluid"]) if res.get("fluid") else None),
            fluid_amount=float(res.get("fluid_amount", 10.0)),
            infinite=bool(res.get("inf", res.get("infinite", False))),
        )
    for name, ent in (sa_entities or {}).items():
        sz_raw = lua_list(ent.get("size"))
        size = (int(sz_raw[0]), int(sz_raw[1])) if len(sz_raw) >= 2 else d.sizes.get(name, (2, 2))
        d.sizes.setdefault(name, size)
        etype = str(ent.get("type", ""))
        if etype in ("ammo-turret", "electric-turret", "fluid-turret", "artillery-turret") or ent.get("range") is not None:
            d.sa_turrets[name] = TurretProto(
                name=name,
                type=etype,
                size=size,
                range=float(ent.get("range", 0.0)),
                min_range=float(ent.get("min_range", 0.0)),
                power_w=(float(ent["w"]) if ent.get("w") is not None else None),
                ammo_categories=[str(c) for c in lua_list(ent.get("ammo_cats"))],
                heating_energy_w=float(ent.get("heat_w", 0.0)),
                surface_conditions=_parse_surface_conditions(ent.get("sc")),
            )
        elif etype in ("agricultural-tower", "assembling-machine", "furnace", "lab", "mining-drill"):
            if name not in d.machines and name not in d.sa_machines:
                defs = _SA_MACHINE_DEFAULTS.get(name, {})
                mach = Machine(
                    name=name, type=etype, speed=float(ent.get("speed", 1.0)),
                    categories=[str(c) for c in lua_list(ent.get("cats"))], size=size,
                    power_w=(float(ent["w"]) if ent.get("w") is not None else None),
                    energy=defs.get("energy", "electric"),
                    module_slots=int(ent.get("slots", 0)),
                    base_productivity=float(defs.get("base_productivity", 0.0)),
                    heating_energy_w=float(defs.get("heating_energy_w", 0.0)),
                )
                _apply_machine_sa_fields(mach, ent)
                d.sa_machines[name] = mach
        if ent.get("electric") and name not in d.electric_entities:
            d.electric_entities.append(name)
    for name, s in (surfaces or {}).items():
        props_raw = s.get("properties") if isinstance(s.get("properties"), dict) else {}
        props = {str(k): float(v) for k, v in props_raw.items() if v is not None}
        d.surfaces[name] = SurfaceProto(
            name=name,
            gravity=float(s.get("gravity", props.get("gravity", 10.0))),
            pressure=float(s.get("pressure", props.get("pressure", 1000.0))),
            magnetic_field=float(s.get("magnetic_field", props.get("magnetic-field", 90.0))),
            solar_power=float(s.get("solar_power", props.get("solar-power", 100.0))),
            pollutant=(str(s["pollutant"]) if s.get("pollutant") else None),
            daytime_ticks=(int(s["daytime_ticks"]) if s.get("daytime_ticks") is not None else None),
            properties=props,
        )
    for name, it in (items or {}).items():
        fv = float(it.get("fuel_value_j", it.get("fuel_value", 0.0)) or 0.0)
        d.items[name] = ItemProto(
            name=name,
            spoil_ticks=int(it.get("spoil_ticks", 0) or 0),
            spoil_result=(str(it["spoil_result"]) if it.get("spoil_result") else None),
            fuel_category=(str(it["fuel_category"]) if it.get("fuel_category") else None),
            fuel_value_j=fv,
            rocket_lift_weight=(float(it["rocket_lift_weight"]) if it.get("rocket_lift_weight") is not None else None),
            stack_size=int(it.get("stack_size", 50) or 50),
        )
        if fv > 0 and name not in d.fuel_values:
            d.fuel_values[name] = fv
    for name, tl in (tiles or {}).items():
        d.tiles[name] = TileProto(
            name=name,
            fluid=(str(tl["fluid"]) if tl.get("fluid") else None),
            collision_layers=[str(c) for c in lua_list(tl.get("collision_layers") or tl.get("layers"))],
            fill_item=(str(tl["fill_item"]) if tl.get("fill_item") else None),
            overlay_item=(str(tl["overlay_item"]) if tl.get("overlay_item") else None),
            supports_rail_support=bool(tl.get("supports_rail_support", False)),
        )
    return d
