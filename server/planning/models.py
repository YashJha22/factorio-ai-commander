"""规划器数据模型、常量定义、配方查找、模板重建与出口限速计算。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from server.geometry.bus_layout import BusState
from server.rules.gamedata import BEACON, BEACON_KW, GameData
from server.rules.surface_ctx import canonical_planet
from server.perception.capability import CapabilityProfile
from server.rules.tech import ResearchPath, TechState
from server.world.plans import DeferredHook, ExecUnit, Plan, PlanStep, StepKind
from server.geometry.templates.assembler_array import ChainSpec, build_chain
from server.geometry.templates.base import Layout
from server.geometry.templates.beacon import entity_effect
from server.geometry.templates.bot_cell import BotCellSpec, BotMallSpec, build_bot_cell, build_bot_mall
from server.geometry.templates.centrifuge import KovarexSpec, UraniumSpec, build_kovarex, build_uranium_processing
from server.geometry.templates.chem import OIL_RECIPE, ChemSpec, build_chem
from server.geometry.templates.direct_insertion import GreenCircuitSpec, SteelSpec, build_green_circuit, build_steel
from server.geometry.templates.fluidmod import FluidModSpec, build_fluidmod
from server.geometry.templates.lab_chain import LabChainSpec, build_lab_chain
from server.geometry.templates.landing import LandingSpec, build_landing
from server.geometry.templates.molten_bus import (
    LocalCastingSpec,
    MoltenSmelterSpec,
    build_local_casting_block,
    build_molten_smelter,
)
from server.geometry.templates.nuclear import NuclearSpec, build_nuclear
from server.geometry.templates.platform import ROBOPORT, ROBOPORT_KW, DepotSpec, build_depot
from server.geometry.templates.pro_beacons import HighBeaconSpec, build_high_beacon_block
from server.geometry.templates.quality_upcycle import QualityUpcycleSpec, build_quality_upcycle_block
from server.geometry.templates.raw_lane import BusExportSpec, RawLaneSpec, build_bus_export, build_raw_lane
from server.geometry.templates.refinery import RefinerySpec, build_refinery
from server.geometry.templates.sa_agriculture import AgFarmSpec, build_ag_farm
from server.geometry.templates.sa_biolab import BiolabSpec, CaptiveSpawnerSpec, build_biolab_array, build_captive_spawner
from server.geometry.templates.sa_machines import (BiochamberSpec, ChemFluidSpec, CryoSpec, EmpSpec, FoundrySpec,
                                          build_biochamber_row, build_chem_fluid_row, build_cryogenic_row,
                                          build_emp_row, build_foundry_row)
from server.geometry.templates.sa_power import (build_fulgora_lightning_power, build_fusion_power, build_heating_tower_power,
                                       build_vulcanus_acid_power)
from server.geometry.templates.sa_recycler import SCRAP_YIELDS, ScrapSortSpec, build_scrap_recycler
from server.geometry.templates.smelting import SmeltingSpec, build_smelting
from server.geometry.templates.solar import SolarSpec, build_solar
from server.geometry.templates.utilities import (SILO_MAX_W, FluidTankSpec, LabSpec, SiloSpec, SteamSpec, build_fluid_tank,
                                        build_lab_array, build_rocket_silo, build_steam_power)

EPS = 1e-9
MAX_DEPTH = 10
# 步骤数上限只防失控（配方环、速率填错）：着陆台卸货舱这类多层物品哪怕 0.005/s 也要 46 步（各层最小模块向上取整），
# 原来 40 步一律报错；超过 BIG_STEPS 只提醒
MAX_STEPS = 150
BIG_STEPS = 60
# 自给块模式下仍然上公共总线、可以被多个产线共用的物品（社区主总线的常见做法）：板材（冶炼产物）、原矿/煤、
# 这几样电路和化工产物。其余中间品（齿轮、发动机、电动机、机器人框架、低密度结构……）只给一个消费者用，走专用车道
# 没有配方、也不是矿的母星物品（砍树、钓鱼得来）：产线照样排，这个口留作外部口，玩家自己送
HAND_ITEMS = {"wood", "raw-fish"}
# 太空收集/反应堆副产等无法在地面制造的外部输入物品
SA_EXTERNAL_ITEMS = {"carbonic-asteroid-chunk", "metallic-asteroid-chunk", "oxide-asteroid-chunk",
                     "promethium-asteroid-chunk", "depleted-uranium-fuel-cell"}
# Gleba 可由农业塔种植的果实与 Fulgora 废料分拣来源
AG_CROPS = {"yumako", "jellynut"}
SCRAP_SOURCED = {"holmium-ore"}
FULGORA_SCRAP_ITEMS = set(SCRAP_YIELDS)
# Fulgora 无铁/铜/煤/石矿，以下基础中间品由废料产物二次回收拆出（零假矿）
FULGORA_SECONDARY_MAP: dict[str, str] = {
    "iron-plate": "iron-gear-wheel",
    "copper-plate": "low-density-structure",
    "plastic-bar": "low-density-structure",
    "electronic-circuit": "processing-unit",
    "stone-brick": "concrete",
}
SA_ONLY_CATS = {"metallurgy", "electromagnetics", "organic", "cryogenics", "captive-spawner-process"}
VANILLA_CRAFT_CATS = {"crafting", "advanced-crafting", "crafting-with-fluid", "smelting",
                      "chemistry", "oil-processing", "centrifuging", "rocket-building"}
SHARED_ITEMS = {"electronic-circuit", "advanced-circuit", "processing-unit", "plastic-bar", "sulfur", "battery",
                "uranium-235", "uranium-238", "uranium-fuel-cell",
                "tungsten-carbide", "tungsten-plate", "holmium-plate", "superconductor", "supercapacitor",
                "bioflux", "nutrients", "carbon-fiber", "lithium", "lithium-plate", "quantum-processor",
                "ice", "carbon", "spoilage", "biter-egg", "pentapod-egg", "yumako", "jellynut",
                "yumako-mash", "jelly", "holmium-ore"}


class PlanError(ValueError):
    pass


class PlanContext(BaseModel):
    """规划输入：游戏数据、科技、现有总线、可复用的现有产线。"""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    data: GameData
    tech: TechState
    bus: BusState | None = None
    reuse: dict[str, float] = Field(default_factory=dict)        # 玩家现有产线可匀出的物品/秒（已打 TAP 标记）
    power_ok: bool = True                                        # 现有电网是否够用（没有电网为 False）
    belt: str | None = None                                      # 强制总线带级（默认按科技）
    furnace: str | None = None                                   # 强制熔炉档位（默认按科技；开插件/插件塔且已解锁电炉时自动用电炉）
    inserter_tier: str | None = None                             # 强制机械臂档位（建材街用普通机械臂：产量低，手搓省料）
    mine: bool = True                                            # 原矿/煤口自动排采矿送料步骤
    inserter_stack: int = 1
    modules: str = "none"                                        # 新建组装机/流体产线的插件策略 none/speed/prod/efficiency
    beacons: bool = False                                        # 新建组装机阵列和流体模块带插件塔（阶段 D3）
    oil_block: bool = True                                       # 吃流体的配方走流体模块 + 炼油块（False：老的自带基础炼油的化工模块）
    fluid_spare: dict[str, float] = Field(default_factory=dict)  # 已建的石油气/轻油/润滑油/硫酸管网还能分出的量（/s）
    # 总线公用车道的实测余量（车道编号 → 件/秒，server/lane_audit.py）：有的话车道余量取 min(账面, 实测)
    lane_spare: dict[int, float] = Field(default_factory=dict)
    # 中间产物出口限速（见 METER_RATIO）；False 时只有计划最终产物装限速器
    meter_mid: bool = True
    # 按件数要货的补给站：产物产线装定额放行（templates/meter.py place_quota）代替按产率的限速器
    quota: bool = True
    # 计划缺电时加什么电站：steam 蒸汽电站（要水和煤），solar 太阳能场（templates/solar.py，要变电站科技）
    power_source: str = "steam"
    oil_source: str = "crude"                                    # 原油炼油（crude）或煤炭液化（coal）
    solid_fuel: str = "gas"                                      # 固体燃料配方：gas（石油气）/ light（轻油）/ heavy（重油）
    gas_sink: bool = True                                        # 出润滑油/轻油的炼油块带余气出口（石油气 → 固体燃料 → 发电）
    grid: tuple[float, float] | None = None                      # 现有电网（发电机满载出力 W, 当前发电 W），余气出口按它配
    # 现有电网还能再带的满载耗电（W）= 发电机组满载出力 ×95% − 已有用电建筑满载耗电（可为负：已超载）；
    # None：没有电网或读不到，按 power_ok 走老规则。计划满载耗电超过它就按差额加电站
    # （原来只看满足率：红瓶电站够用时蓝瓶计划不加电站、建完全线缺电；已缺电时只按新线配、不补旧缺口）
    power_spare_w: float | None = None
    # 自给块：只给一个消费者用的中间品走专用车道（只接这一个消费者、铺到它的取料口为止，不给别的产线取），
    # 同一块的产线排在一起；目标产线按满速产能配料。False 时和以前一样所有车道公用、按计划速率配料
    blocks: bool = True
    # Space Age 目标星球/表面（nauvis/vulcanus/fulgora/gleba/aquilo/space-platform）；默认 nauvis 保持原版行为
    surface: str = "nauvis"
    # 是否对原版也支持 SA 机器的配方优先使用 SA 特种机器（默认 False，避免母星自动切换到铸造/电磁厂）
    use_sa_machines: bool = False
    # L2 不可变能力档案（禁止 L5 直接分支比较 build_mode 字符串）
    capability: CapabilityProfile | None = None


def module_layout(kind: str, params: dict[str, Any], data: GameData) -> Layout:
    """按步骤参数重建产线模板（规划时和执行时都用它，保证一致）。下划线开头的键是规划器自用的。"""
    lay = _module_layout(kind, {k: v for k, v in params.items() if not k.startswith("_")}, data)
    # 专用车道：产物汇入哪条专用车道、哪些输入口从哪条专用车道取（总线按这两个键接）
    if params.get("_lane_key"):
        lay.info["lane_key"] = params["_lane_key"]
    if params.get("_tap_keys"):
        lay.info["tap_keys"] = dict(params["_tap_keys"])
    if params.get("_to_end"):
        lay.info["to_end"] = True            # 最终产物：车道铺到总线尽头
    if params.get("_meter_rate"):
        lay.info["meter_rate"] = float(params["_meter_rate"])   # 最终产物出口限速器的放行产率（计划产率）
    if params.get("_quota"):
        lay.info["quota"] = int(params["_quota"])                # 定额放行：放这么多件（按件数要货的补给站）
    if params.get("_no_meter"):
        lay.info["no_meter"] = True                              # 没研究组合器：最终产物出口也不装限速器
    # 接哪条公用车道 / 并进哪条：{"lane": 编号} 或 {"module": 产线编号}。规划里写的是步骤编号，
    # 离线（产线编号就是步骤编号）直接用；执行时 commander 换成真实产线编号
    for src, dst in (("_tap_from", "tap_from"), ("_feed_to", "feed_to")):
        v = params.get(src)
        if not v:
            continue
        refs = v if src == "_tap_from" else {"_": v}
        conv = {k: ({"module": r["step"]} if "step" in r else dict(r)) for k, r in refs.items()}
        lay.info[dst] = conv if src == "_tap_from" else conv["_"]
    return lay


def _module_layout(kind: str, params: dict[str, Any], data: GameData) -> Layout:
    if kind == "solar":
        return build_solar(SolarSpec(**params), data)
    if kind == "nuclear":
        return build_nuclear(NuclearSpec(**params), data)
    if kind == "uranium":
        return build_uranium_processing(UraniumSpec(**params), data)
    if kind == "kovarex":
        return build_kovarex(KovarexSpec(**params), data)
    if kind == "bus_export":
        return build_bus_export(BusExportSpec(**params), data)
    if kind == "smelting":
        return build_smelting(SmeltingSpec(**params), data)
    if kind == "steel":
        return build_steel(SteelSpec(**params), data)
    if kind == "circuit":
        return build_green_circuit(GreenCircuitSpec(**params), data)
    if kind == "module":
        lay = build_chain(ChainSpec(**params), data)
        return lay
    if kind == "raw_lane":
        return build_raw_lane(RawLaneSpec(**params), data)
    if kind == "chem":
        return build_chem(ChemSpec(**params), data)
    if kind == "fluidmod":
        return build_fluidmod(FluidModSpec(**params), data)
    if kind == "refinery":
        return build_refinery(RefinerySpec(**params), data)
    if kind == "labs":
        return build_lab_array(LabSpec(**params), data)
    if kind == "silo":
        return build_rocket_silo(SiloSpec(**params), data)
    if kind == "depot":
        return build_depot(DepotSpec(**params), data)
    if kind == "landing":
        return build_landing(LandingSpec(**params), data)
    if kind == "lab_chain":
        return build_lab_chain(LabChainSpec(**params), data)
    if kind == "power":
        return build_steam_power(SteamSpec(**params), data)
    if kind == "fluid_tank":
        return build_fluid_tank(FluidTankSpec(**params), data)
    if kind == "sa_foundry":
        return build_foundry_row(FoundrySpec(**params), data)
    if kind == "sa_emp":
        return build_emp_row(EmpSpec(**params), data)
    if kind == "sa_biochamber":
        return build_biochamber_row(BiochamberSpec(**params), data)
    if kind == "sa_cryo":
        return build_cryogenic_row(CryoSpec(**params), data)
    if kind == "sa_chem_fluid":
        return build_chem_fluid_row(ChemFluidSpec(**params), data)
    if kind == "sa_scrap_recycler":
        return build_scrap_recycler(ScrapSortSpec(**params), data)
    if kind == "sa_ag_farm":
        return build_ag_farm(AgFarmSpec(**params), data)
    if kind == "sa_biolab":
        return build_biolab_array(BiolabSpec(**params), data)
    if kind == "sa_captive_spawner":
        return build_captive_spawner(CaptiveSpawnerSpec(**params), data)
    if kind == "vulcanus_acid_power":
        return build_vulcanus_acid_power(
            float(params["target_mw"]), data,
            belt=str(params.get("belt", "fast-transport-belt")),
            inserter=str(params.get("inserter", "fast-inserter")),
            long_inserter=str(params.get("long_inserter", "long-handed-inserter")),
            pole=str(params.get("pole", "medium-electric-pole")),
        )
    if kind == "heating_tower_power":
        return build_heating_tower_power(
            float(params["target_mw"]), data,
            belt=str(params.get("belt", "fast-transport-belt")),
            inserter=str(params.get("inserter", "fast-inserter")),
            pole=str(params.get("pole", "medium-electric-pole")),
            fuel_item=str(params.get("fuel_item", "rocket-fuel")),
            aquilo_heat=bool(params.get("aquilo_heat", False)),
        )
    if kind == "fulgora_lightning_power":
        return build_fulgora_lightning_power(
            float(params["target_mw"]), data,
            use_collector=bool(params.get("use_collector", True)),
            pole=str(params.get("pole", "substation")),
        )
    if kind == "fusion_power":
        return build_fusion_power(
            float(params["target_mw"]), data,
            belt=str(params.get("belt", "fast-transport-belt")),
            inserter=str(params.get("inserter", "fast-inserter")),
            pole=str(params.get("pole", "medium-electric-pole")),
            aquilo_heat=bool(params.get("aquilo_heat", True)),
        )
    if kind == "bot_cell":
        return build_bot_cell(BotCellSpec(**params), data)
    if kind == "bot_mall":
        return build_bot_mall(BotMallSpec(**params), data)
    if kind == "high_beacon":
        return build_high_beacon_block(HighBeaconSpec(**params), data)
    if kind == "molten_smelter":
        return build_molten_smelter(MoltenSmelterSpec(**params), data)
    if kind == "local_casting":
        return build_local_casting_block(LocalCastingSpec(**params), data)
    if kind == "quality_upcycle":
        return build_quality_upcycle_block(QualityUpcycleSpec(**params), data)
    raise PlanError(f"步骤类型 {kind} 没有模板")


def _bom(lay: Layout) -> dict[str, int]:
    out = dict(lay.count())
    for e in lay.entities:
        for m in e.modules or []:
            out[m] = out.get(m, 0) + 1
    return dict(sorted(out.items()))


def _power_kw(lay: Layout, data: GameData) -> float:
    kw = 0.0
    beacons = [e for e in lay.entities if e.name == BEACON]
    for e in lay.entities:
        m = data.machine_of(e.name)
        ins = data.inserter_of(e.name)
        if e.name == "rocket-silo":
            kw += SILO_MAX_W / 1000
        elif e.name == ROBOPORT:
            kw += ROBOPORT_KW
        elif e.name == BEACON:
            kw += BEACON_KW
        elif m and m.energy == "electric" and m.power_w:
            mult = entity_effect(e, beacons, data).power_mult if (e.modules or beacons) else 1.0
            kw += m.power_w * mult / 1000
        elif ins and ins.electric:
            kw += 336.0 if e.name == "stack-inserter" else (13.2 if e.name == "inserter" else 46.0 if e.name == "fast-inserter" else 20.0)
    return kw


FUEL = {"coal", "wood", "solid-fuel"}      # 与 supply.FUEL_ITEMS 一致（避免循环导入）
BUS_KINDS = {"smelting", "steel", "circuit", "module", "labs", "raw_lane", "chem", "fluidmod", "refinery", "silo", "depot",
             "landing", "lab_chain", "uranium", "kovarex", "bus_export",
             "sa_foundry", "sa_emp", "sa_biochamber", "sa_cryo", "sa_chem_fluid",
             "sa_scrap_recycler", "sa_ag_farm", "sa_biolab", "sa_captive_spawner"}
# 只能在太空平台上做的（配方要零重力）：地面规划不建，只从总线车道（着陆台落下来的）拿
PLATFORM_ONLY = {"space-science-pack"}
FLUID_KINDS = {"chem", "fluidmod", "refinery", "nuclear", "mining", "fluid_tank",
               "sa_foundry", "sa_emp", "sa_biochamber", "sa_cryo", "sa_chem_fluid",
               "vulcanus_acid_power", "heating_tower_power", "fusion_power"}
POWER_GEN_KINDS = {"power", "nuclear", "vulcanus_acid_power", "heating_tower_power", "fulgora_lightning_power", "fusion_power"}
FLUID_BOM = ["pipe", "pipe-to-ground"]
CHEM_CATS = {"chemistry", "oil-processing"}
RAW_FLUIDS = {"crude-oil", "water"}                          # 原版默认原始流体；行星动态原始流体见 Planner._raw_fluids()
SA_ALWAYS_RAW_FLUIDS = {"lava", "ammoniacal-solution", "fluorine", "lithium-brine"}
PUMPJACK_FLUIDS = {"crude-oil", "sulfuric-acid", "lithium-brine", "fluorine"}
ACID = "sulfuric-acid"
GAS, LIGHT, HEAVY, LUBRICANT = "petroleum-gas", "light-oil", "heavy-oil", "lubricant"
PREFER = {
    "solid-fuel": "solid-fuel-from-petroleum-gas",
    "nutrients": "nutrients-from-bioflux",
    "spoilage": "iron-bacteria",
    "ice": "ammoniacal-solution-separation",
    "ammonia": "ammoniacal-solution-separation",
    "fluoroketone-cold": "fluoroketone-cooling",
    "fluoroketone-hot": "fluoroketone",
    "molten-iron": "iron-ore-melting",
    "molten-copper": "copper-ore-melting",
    "steam": "acid-neutralisation",
    "yumako-mash": "yumako-processing",
    "yumako-seed": "yumako-processing",
    "jelly": "jellynut-processing",
    "jellynut-seed": "jellynut-processing",
    "iron-bacteria": "iron-bacteria",
    "copper-bacteria": "copper-bacteria",
    "thruster-fuel": "thruster-fuel",
    "thruster-oxidizer": "thruster-oxidizer",
    "holmium-solution": "holmium-solution",
    "electrolyte": "electrolyte",
    "water": "ice-melting",
}
_PLANET_PREFER: dict[str, dict[str, str]] = {
    "vulcanus": {
        "molten-iron": "molten-iron-from-lava",
        "molten-copper": "molten-copper-from-lava",
        "iron-plate": "casting-iron",
        "copper-plate": "casting-copper",
        "steel-plate": "casting-steel",
        "water": "steam-condensation",
        "steam": "acid-neutralisation",
        "heavy-oil": "simple-coal-liquefaction",
    },
    "fulgora": {
        "light-oil": "heavy-oil-cracking",
        "petroleum-gas": "light-oil-cracking",
        "lubricant": "lubricant",
        "water": "ice-melting",
    },
    "gleba": {
        "plastic-bar": "bioplastic",
        "sulfur": "biosulfur",
        "lubricant": "biolubricant",
        "rocket-fuel": "rocket-fuel-from-jelly",
        "carbon": "burnt-spoilage",
        "nutrients": "nutrients-from-bioflux",
    },
    "aquilo": {
        "rocket-fuel": "ammonia-rocket-fuel",
        "water": "ice-melting",
        "ice": "ammoniacal-solution-separation",
        "ammonia": "ammoniacal-solution-separation",
    },
}


def step_recipes(step: PlanStep) -> list[str]:
    """步骤要用到的配方（不含模板建筑）：产线配方 + 接总线的分流器/地下带。"""
    return [str(r) for r in list(step.params.get("_recipes", [])) + list(step.params.get("_bus", [])) if r]


def recipe_for(item: str, data: GameData, surface: str | None = None) -> str | None:
    if surface:
        pp = _PLANET_PREFER.get(canonical_planet(surface), {})
        if item in pp and pp[item] in data.recipes:
            return pp[item]
    if item in data.recipes:
        r0 = data.recipes[item]
        if any(p.name == item for p in r0.products) and not (set(r0.categories) & {"recycling", "parameters"}):
            return item
    if item in PREFER and PREFER[item] in data.recipes:
        return PREFER[item]
    if item == "petroleum-gas" and OIL_RECIPE in data.recipes:
        return OIL_RECIPE          # 只用基础炼油（不出重油/轻油，接口少，模板简单）
    cands = sorted(
        n for n, r in data.recipes.items()
        if any(p.name == item for p in r.products)
        and not (set(r.categories) & {"recycling", "parameters"})
        and (item.endswith("-barrel") or not any(a.name.endswith("-barrel") for a in (*r.ingredients, *r.products)))
    )
    non_crush = [n for n in cands if "crushing" not in data.recipes[n].categories]
    if non_crush and canonical_planet(surface or "") != "space-platform":
        return non_crush[0]
    return cands[0] if cands else None


# 中间产物出口限速：从总线取料、机器产能超过计划 METER_RATIO 倍的产线，出口按计划 × METER_SLACK 放行。
# 不限的话这种产线（整台机器取整：0.006/s 的处理器建 1 台组装机就是 0.125/s）在下游车道灌缓冲时按满速取料，
# 2026-11-24 E2 实机：两条处理器产线按满速吃 5 个电路/秒（全总线才 2.4/s），往 400 格长的处理器车道里灌，
# 几个小时都灌不满，铜板/电路整条被吃光，总线东头的补给站一直缺料。基准是规划给这一步记的供给（不是某个消费者要的量：
# 记账供给里的余量会分给后面的消费者），绿板直插按模板算的实际产率（机械臂吞吐）当产能，记账供给就是它，不装。
METER_PARTS = ("decider-combinator", "arithmetic-combinator", "constant-combinator")   # 出口限速器（令牌桶）
QUOTA_PARTS = ("decider-combinator", "constant-combinator")                           # 定额放行
BIG_SPARE = 1e6          # 定额车道放开给补给站拿时的余量（按件数放行，不看产率）
METER_RATIO = 1.25
METER_SLACK = 1.1


def lay_capacity(lay: Layout, item: str, data: GameData) -> float:
    """模块里做 item 的机器满速一共能出多少（件/秒，含自身插件与模块内插件塔及机器内置产能）。"""
    tot = 0.0
    beacons = [e for e in lay.entities if e.name == BEACON]
    for e in lay.entities:
        m = data.machine_of(e.name)
        rn = e.recipe or (recipe_for(e.smelts, data) if e.smelts else None)
        r = data.recipes.get(rn) if rn else None
        if m is None or r is None:
            continue
        amt = sum(p.amount for p in r.products if p.name == item and p.type == "item")
        if amt:
            ef = entity_effect(e, beacons, data) if (e.modules or beacons or m.base_productivity) else None
            sm = ef.speed_mult if ef is not None else 1.0
            om = ef.out_mult if ef is not None else 1.0
            tot += m.speed * sm / r.time * amt * om
    return tot


def meter_for(cap: float, booked: float) -> float | None:
    """产能 cap、计划记账供给 booked 时中间产物出口限速器的放行产率；不用装返回 None。"""
    if booked <= 0 or cap <= booked * METER_RATIO:
        return None
    return booked * METER_SLACK


class _Lane(BaseModel):
    item: str
    spare: float
    supply: float = 0.0          # 车道上的总供给（判断再并一条产线会不会超过一条带）
    merged: float = 0.0          # 其中侧挤进来的（只进南侧，判断南侧会不会超过半条带）
    step: str | None = None      # 由哪个规划步骤产出（已有车道为 None）
    key: str | None = None       # 专用车道的键（只给一个消费者）；公用车道为 None
    index: int | None = None     # 总线上已有车道的编号（本计划新开的为 None）


LANE_KINDS = {
    "external_lane", "raw_lane", "smelting", "steel", "circuit", "module", "chem", "fluidmod", "landing",
    "uranium", "kovarex", "sa_foundry", "sa_emp", "sa_biochamber", "sa_cryo", "sa_chem_fluid",
    "sa_scrap_recycler", "sa_ag_farm", "sa_captive_spawner",
}
DETACHED_KINDS = {
    "refinery", "solar", "nuclear", "fluid_tank",
    "vulcanus_acid_power", "heating_tower_power", "fulgora_lightning_power", "fusion_power",
    "bot_cell", "bot_mall", "high_beacon", "molten_smelter", "local_casting", "quality_upcycle",
}
POWER_SOURCES = (
    "auto", "steam", "solar", "nuclear",
    "vulcanus_acid", "acid-neutralisation", "acid-neutralization",
    "heating_tower", "heating-tower",
    "fulgora_lightning", "lightning",
    "fusion",
)
TERRAIN_CONFLICTS = ("water", "cliff", "meltable")
