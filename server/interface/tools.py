"""L9 14 个领域正交原语工具定义与处理器（公理二达标核心）。

完整收敛旧 68 个工具为 14 个领域正交原语，并为每个判别分支提供强类型 Pydantic 子模型
（`extra='forbid'` 白名单校验 + 同源生成 OpenAI/DeepSeek/Anthropic/Gemini/MCP 精确 Schema）：
 1. world_observe       (L2/L3) 态势观测
 2. world_events        (L2)    事件拉取
 3. world_context       (L3)    表面与固定边界领地上下文切换
 4. calc_ratio          (L4)    纯数学配比求解
 5. plan_factory        (L5)    生产/科研/核电/商业街/Bot/品质/熔铸/高密插件塔/发电规划
 6. plan_logistics      (L6)    采矿/矿区巡检/专线铁路/双轨干线/无人机网物流
 7. plan_terrain        (L7)    全星球地形铺平与阿奎罗两阶段铺地
 8. plan_defense        (L7)    全行星防御/杀伤阵/态势/补弹/维修/运维
 9. evolve_factory      (L7)    存量演进事务（科研建议/原地升级/插件/插件塔/余气/限速器）
10. space_ops           (L5/L6) 太空平台规划/发射/状态/时刻表/跨星航线/定额
11. execute_plan        (L8)    统一执行引擎（执行计划/虚影状态/列车激活/研究队列/钩子刷新）
12. bootstrap_starter   (L8)    独立 Phase-0 零开局燃烧自举与 WorldStore 移交
13. manage_engineers    (L8)    玩家主权多虚拟工程师编组与角色控制（严格遵守 C5）
14. chat_player         (L0/L9) 游戏聊天框播报与玩家沟通
"""

from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from server.core.utils import CommandError
from server.interface.registry import (
    EmptySpec,
    StrictModel,
    StrictSpec,
    ToolDef,
    ToolRegistry,
    VariantArgsModel,
    VariantSchemaSpec,
    format_allowed_keys,
)

if TYPE_CHECKING:
    from server.execution.runtime import FactoryRuntime

# ---------------------------------------------------------------------------
# 复用类型别名（与 L4–L8 实际运行时常量 1:1 对齐）
# ---------------------------------------------------------------------------

BuildModeArg = Literal["ghost", "character", "instant"]
CardinalDir = Literal["N", "S", "E", "W"]
ModuleStrategy = Literal["none", "speed", "prod", "efficiency"]
ModuleRetrofitPolicy = Literal["auto", "speed", "prod", "efficiency"]
OilSourceArg = Literal["crude", "coal"]
SolidFuelArg = Literal["gas", "light", "heavy"]
MallTierArg = Literal["bus_seed", "bus", "early", "mid", "late", "space_age"]
QualityTierArg = Literal["normal", "uncommon", "rare", "epic", "legendary"]
TargetQualityArg = Literal["uncommon", "rare", "epic", "legendary"]
FeedingArg = Literal["belt", "bot"]
MoltenModeArg = Literal["auto", "smelter", "casting"]
MoltenSourceArg = Literal["auto", "ore", "lava"]
HighBeaconMachineArg = Literal[
    "assembling-machine-3",
    "electric-furnace",
    "foundry",
    "electromagnetic-plant",
    "cryogenic-plant",
]
PowerKindArg = Literal[
    "auto",
    "steam",
    "solar",
    "nuclear",
    "vulcanus_acid",
    "heating_tower",
    "fulgora_lightning",
    "fusion",
]
PowerSourceArg = Literal[
    "auto",
    "steam",
    "solar",
    "nuclear",
    "vulcanus_acid",
    "acid-neutralisation",
    "acid-neutralization",
    "heating_tower",
    "heating-tower",
    "fulgora_lightning",
    "lightning",
    "fusion",
]
ElevatedModeArg = Literal["auto", "always", "never"]
RailStationKindArg = Literal["load", "unload", "refuel"]
RailSegmentKindArg = Literal["straight", "curve_right", "curve_left", "t_junction"]
TurretModeArg = Literal["gun", "laser", "mixed", "tesla", "rocket", "railgun", "gleba", "auto"]
DefenseModeArg = Literal["lightning", "thermal", "platform", "demolisher"]
DemolisherTierArg = Literal["auto", "railgun", "tesla", "artillery", "gun"]
UpgradeKindArg = Literal["assembler", "furnace", "inserter", "belt"]
PlatformLayoutArg = Literal[
    "basic",
    "science",
    "inner_freighter",
    "aquilo_cruiser",
    "shattered_dreadnought",
]
PlanetArg = Literal["nauvis", "vulcanus", "fulgora", "gleba", "aquilo"]
ResearchQueueModeArg = Literal["append", "front", "replace"]
EngineerRoleArg = Literal["builder", "defender", "logistics", "explorer", "custom"]


def _upper_dir(v: Any) -> Any:
    return v.strip().upper() if isinstance(v, str) else v


def _lower_str(v: Any) -> Any:
    return v.strip().lower() if isinstance(v, str) else v


def _parse_json_dict(v: Any) -> Any:
    """兼容 Gemini 等不支持空 properties OBJECT 的协议传入 JSON 对象字符串。"""
    if isinstance(v, str):
        s = v.strip()
        if not s:
            raise ValueError("字典参数不能为空字符串")
        try:
            parsed = json.loads(s)
        except json.JSONDecodeError as ex:
            raise ValueError(f"无法解析 JSON 对象字符串：{ex.msg}") from ex
        if not isinstance(parsed, dict):
            raise ValueError("JSON 字符串必须解析为对象字典 {...}")
        return parsed
    return v


def _validate_machine_tier(v: Any) -> str | float | None:
    if v is None:
        return None
    if isinstance(v, bool):
        raise ValueError("machine_tier 不能传布尔值，请传组装机实体名或正数速度倍率")
    if isinstance(v, (int, float)):
        fv = float(v)
        if not math.isfinite(fv) or fv <= 0:
            raise ValueError("machine_tier 数值倍率必须为大于 0 的有限数")
        return fv
    if isinstance(v, str):
        s = v.strip()
        if not s:
            raise ValueError("machine_tier 字符串不能为空")
        return s
    return v


def _validate_area_4(area: list[int] | list[float] | None) -> Any:
    if area is None:
        return None
    if len(area) == 4:
        x0, y0, x1, y1 = area
        if x1 <= x0 or y1 <= y0:
            raise ValueError("area 必须满足 x1 > x0 且 y1 > y0")
    return area


def _parse_xy_pair(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, dict):
        if set(v.keys()) == {"x", "y"}:
            x, y = v["x"], v["y"]
            if isinstance(x, bool) or isinstance(y, bool):
                raise ValueError("坐标 x/y 不能为布尔值")
            return [x, y]
        raise ValueError("坐标对象只接受 {'x': ..., 'y': ...} 或 [x, y]")
    return v


# 统一高频复用字段说明，确保合并 JSON Schema 紧凑无重复
_DESC_BUILD_MODE = "施工模式 ghost/character/instant；一般留空用玩家设定的全局模式，instant 只在全局模式就是 instant 时可用"
_DESC_BUILD_NOW = "是否规划后立即施工"
_DESC_SURFACE = "目标表面名（留空默认当前激活表面）"
_DESC_REUSE = "是否复用已有余量与 [TAP] 供给点"
_DESC_MINE = "是否自动规划上游采矿与流体供给"
_DESC_MEASURE = "是否先实测总线公用车道真余量"
_DESC_POWER = "供电方式 auto/steam/solar/nuclear/vulcanus_acid/heating_tower/fulgora_lightning/fusion"
_DESC_MODULES = "插件策略 none/speed/prod/efficiency"
_DESC_FEEDING = "供料方式 belt/bot"
_DESC_POLICY = "插件优化策略 auto/speed/prod/efficiency"
_DESC_RECIPES = "限定配方名列表（留空扫描全部 AI 机器）"
_DESC_SAMPLES = "机器工作状态采样次数"
_DESC_INTERVAL = "采样间隔（秒，单测可传 0）"
_DESC_AREA_4F = "负责矩形区域 [x0,y0,x1,y1]"
_DESC_ROLE = "职能 builder/defender/logistics/explorer/custom"
_DESC_PLATFORM_LAYOUT = "平台布局模板 basic/science/inner_freighter/aquilo_cruiser/shattered_dreadnought"


# ---------------------------------------------------------------------------
# 1. world_observe 强类型子模型
# ---------------------------------------------------------------------------


class ObserveResourcesParams(StrictSpec):
    radius: int = Field(default=128, ge=1, description="扫描半径（格）")


class ObserveAuditParams(StrictSpec):
    radius: int | None = Field(default=None, ge=1, description="审计扫描半径（格，留空按默认范围）")


class ObserveSupplyPointsParams(StrictSpec):
    _schema_required_hints: ClassVar[tuple[str, ...]] = ("item",)

    item: str | None = Field(default=None, min_length=1, description="要查找供给点的物品名（必填）")
    item_name: str | None = Field(default=None, min_length=1, description="item 的兼容别名")

    @model_validator(mode="after")
    def _require_item(self) -> ObserveSupplyPointsParams:
        if self.item and self.item_name and self.item != self.item_name:
            raise CommandError(
                f"world_observe(scope='supply_points') 请勿同时传入不同的 item={self.item!r} 与 item_name={self.item_name!r}"
            )
        if not (self.item or self.item_name):
            raise CommandError(
                "world_observe(scope='supply_points') 缺少必填 params 字段：item"
                f"（必须在 params 中提供 item；允许的键：{format_allowed_keys(type(self))}）"
            )
        return self


class ObserveLaneSpareParams(StrictSpec):
    samples: int | None = Field(default=None, ge=1, description="车道流量采样次数")
    interval_s: float | None = Field(default=None, ge=0, description="采样间隔（秒）")


class ObserveSurfaceParams(StrictSpec):
    surface: str | None = Field(default=None, min_length=1, description=_DESC_SURFACE)


class ObserveCapabilityParams(StrictSpec):
    surface: str | None = Field(default=None, min_length=1, description=_DESC_SURFACE)
    build_mode: BuildModeArg | None = Field(default=None, description="预览指定施工模式下的能力档案")


WORLD_OBSERVE_PARAM_MODELS: dict[str, type[BaseModel]] = {
    "dashboard": EmptySpec,
    "resources": ObserveResourcesParams,
    "audit": ObserveAuditParams,
    "supply_points": ObserveSupplyPointsParams,
    "map_tags": EmptySpec,
    "lane_spare": ObserveLaneSpareParams,
    "planet_status": ObserveSurfaceParams,
    "hazard_status": ObserveSurfaceParams,
    "surfaces": EmptySpec,
    "districts": ObserveSurfaceParams,
    "capability": ObserveCapabilityParams,
}


class WorldObserveArgs(VariantArgsModel):
    tool_name: ClassVar[str] = "world_observe"
    variant_spec: ClassVar[VariantSchemaSpec] = VariantSchemaSpec(
        payload_field="params",
        discriminator="scope",
        variants=WORLD_OBSERVE_PARAM_MODELS,
    )

    scope: Literal[
        "dashboard",
        "resources",
        "audit",
        "supply_points",
        "map_tags",
        "lane_spare",
        "planet_status",
        "hazard_status",
        "surfaces",
        "districts",
        "capability",
    ] = Field(default="dashboard", description="观测维度")
    params: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 2. world_events 强类型模型
# ---------------------------------------------------------------------------


class WorldEventsArgs(StrictModel):
    action: Literal["poll", "summary", "tasks", "cancel_task"] = Field(
        default="poll",
        description="poll 拉取新事件 / summary 查看待处理摘要 / tasks 查看后台施工任务（运行中、排队、最近结果）/ cancel_task 取消排队中的后台任务",
    )
    max_events: int = Field(default=30, ge=1, le=200, description="单次最多拉取事件数（1..200）")
    task_id: str | None = Field(default=None, min_length=1, description="cancel_task 要取消的后台任务号（如 t3）")


# ---------------------------------------------------------------------------
# 3. world_context 强类型子模型
# ---------------------------------------------------------------------------


class WorldContextCreateDistrictParams(StrictSpec):
    bus_id: str | None = Field(default=None, min_length=1, description="领地/总线 ID（兼容别名，推荐直接填顶层 district）")
    origin_x: int | None = Field(default=None, description="领地总线原点 X（与 origin_y 成对填写；留空自动选址）")
    origin_y: int | None = Field(default=None, description="领地总线原点 Y（与 origin_x 成对填写；留空自动选址）")
    initial_lanes: list[str] | None = Field(default=None, description="初始公用车道物品列表")
    belt: str | None = Field(default=None, min_length=1, description="指定传送带实体名（默认按当前最高科技）")

    @model_validator(mode="after")
    def _pair_origin(self) -> WorldContextCreateDistrictParams:
        if (self.origin_x is None) != (self.origin_y is None):
            raise CommandError(
                "world_context(action='create_district') origin_x 与 origin_y 必须同时填写或同时留空"
            )
        return self


class WorldContextSwitchDistrictParams(StrictSpec):
    bus_id: str | None = Field(default=None, min_length=1, description="目标领地/总线 ID（兼容别名，推荐填顶层 district）")


class WorldContextInitBusParams(StrictSpec):
    origin_x: int | None = Field(default=None, description="主总线原点 X（与 origin_y 成对填写；留空自动选址）")
    origin_y: int | None = Field(default=None, description="主总线原点 Y（与 origin_x 成对填写；留空自动选址）")
    initial_lanes: list[str] | None = Field(default=None, description="初始公用车道物品列表")
    supply: dict[str, float] | None = Field(default=None, description="初始公用车道预设供给速率 {物品名: 件/秒}")
    belt: str | None = Field(default=None, min_length=1, description="指定传送带实体名（默认按当前最高科技）")

    @field_validator("supply", mode="before")
    @classmethod
    def _parse_supply(cls, v: Any) -> Any:
        if v is None:
            return None
        v = _parse_json_dict(v)
        if isinstance(v, dict):
            clean: dict[str, float] = {}
            for k, val in v.items():
                if not isinstance(k, str) or not k.strip():
                    raise ValueError(f"supply 物品名必须为非空字符串：{k!r}")
                if isinstance(val, bool) or not isinstance(val, (int, float)):
                    raise ValueError(f"supply[{k!r}] 速率须为数值，不能传 {val!r}")
                fv = float(val)
                if not math.isfinite(fv) or fv < 0:
                    raise ValueError(f"supply[{k!r}] 速率须为非负有限数值：{val!r}")
                clean[k.strip()] = fv
            return clean
        return v

    @model_validator(mode="after")
    def _pair_origin(self) -> WorldContextInitBusParams:
        if (self.origin_x is None) != (self.origin_y is None):
            raise CommandError(
                "world_context(action='init_bus') origin_x 与 origin_y 必须同时填写或同时留空"
            )
        return self


WORLD_CONTEXT_PARAM_MODELS: dict[str, type[BaseModel]] = {
    "switch_surface": EmptySpec,
    "list_districts": EmptySpec,
    "create_district": WorldContextCreateDistrictParams,
    "switch_district": WorldContextSwitchDistrictParams,
    "init_bus": WorldContextInitBusParams,
}


class WorldContextArgs(VariantArgsModel):
    tool_name: ClassVar[str] = "world_context"
    variant_spec: ClassVar[VariantSchemaSpec] = VariantSchemaSpec(
        payload_field="params",
        discriminator="action",
        variants=WORLD_CONTEXT_PARAM_MODELS,
    )

    action: Literal["switch_surface", "list_districts", "create_district", "switch_district", "init_bus"] = Field(
        description="上下文切换或领地初始化动作"
    )
    surface: str | None = Field(
        default=None,
        min_length=1,
        description="目标表面名（switch_surface 必填；list_districts 可选）",
    )
    district: str | None = Field(
        default=None,
        min_length=1,
        description="目标领地/总线 ID（create_district / switch_district 必填）",
    )
    params: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 4. calc_ratio 强类型模型
# ---------------------------------------------------------------------------


class CalcRatioArgs(StrictModel):
    product: str = Field(min_length=1, description="目标产物名（如 electronic-circuit）")
    rate: float = Field(gt=0, description="目标产出速率（件/秒）")
    machine_tier: str | float | None = Field(default=None, description="指定组装机实体名或制作速度倍率")
    belt_tier: float | None = Field(default=None, gt=0, description="指定单带吞吐量（件/秒）")
    modules: ModuleStrategy = Field(default="none", description="插件策略 none/speed/prod/efficiency")
    beacons: int = Field(default=0, ge=0, description="每台机器受影响的插件塔数（按 2.1 1.5/√n 递减）")

    @field_validator("machine_tier", mode="before")
    @classmethod
    def _check_machine_tier(cls, v: Any) -> Any:
        return _validate_machine_tier(v)


# ---------------------------------------------------------------------------
# 5. plan_factory 强类型子模型（11 分支）
# ---------------------------------------------------------------------------


class PlanProductionSpec(StrictSpec):
    product: str = Field(min_length=1, description="目标产物名（必填，如 iron-plate / automation-science-pack）")
    rate: float = Field(default=1.0, gt=0, description="目标产率（件/秒；注意键名是 rate 不是 target_rate）")
    reuse: bool = Field(default=True, description=_DESC_REUSE)
    labs: int = Field(default=0, ge=0, description="规划科研瓶时附加建造的实验室数量")
    mine: bool = Field(default=True, description=_DESC_MINE)
    modules: ModuleStrategy = Field(default="none", description=_DESC_MODULES)
    measure: bool = Field(default=True, description=_DESC_MEASURE)
    power: PowerSourceArg = Field(default="steam", description=_DESC_POWER)
    beacons: bool = Field(default=False, description="是否启用插件塔布局（bool）")
    furnace: str | None = Field(default=None, min_length=1, description="强制熔炉档位（如 electric-furnace）")
    oil_source: OilSourceArg = Field(default="crude", description="炼油来源 crude/coal")
    solid_fuel: SolidFuelArg = Field(default="gas", description="固体燃料配方来源 gas/light/heavy")
    allow_duplicate: bool = Field(default=False, description="同产物的旧计划都已建完、玩家明确要扩产时才设 true；旧计划没建完时设了也会被拒绝")


class PlanResearchSpec(StrictSpec):
    tech: str = Field(min_length=1, description="目标科技名（必填，如 automation-2）")
    labs: int = Field(default=6, ge=1, description="实验室数量")
    reuse: bool = Field(default=True, description=_DESC_REUSE)
    mine: bool = Field(default=True, description=_DESC_MINE)
    measure: bool = Field(default=True, description=_DESC_MEASURE)
    power: PowerSourceArg = Field(default="steam", description=_DESC_POWER)


class PlanNuclearSpec(StrictSpec):
    target_mw: float = Field(default=160.0, gt=0, description="目标核电功率（MW，典型 40/160/480）")
    reuse: bool = Field(default=True, description=_DESC_REUSE)
    mine: bool = Field(default=True, description=_DESC_MINE)
    measure: bool = Field(default=True, description=_DESC_MEASURE)
    reprocess: bool | None = Field(default=None, description="是否包含乏燃料后处理（默认按科技自动）")
    smart_fuel: bool = Field(default=False, description="是否启用蒸汽储罐控燃料节能电路")


class PlanMallSpec(StrictSpec):
    tier: MallTierArg = Field(default="mid", description=(
        "商业街档位。bus_seed = 种子作坊（默认用这个）：在研究所/电站旁建箱子喂料的小作坊（铜线、齿轮、电路板、传送带、"
        "机械臂、快速机械臂、地下带、采矿机、小电线杆、石炉、组装机），不拉长带、只手搓作坊本身，立即施工（后台任务）；"
        "之后角色施工缺这些建材自动从作坊取、等货时自己喂料。"
        "bus = 完整总线建材街（玩家要求时才用）：组装机从总线取料、成品进铁箱，整条街单独开一个 400 格宽的领地、"
        "自带冶炼采矿、接主电网；地形有宽悬崖时会卡在炸悬崖。规划后用 execute_plan 建。"
        "early/mid/late/space_age = 机器人商业街（要物流机器人与指令平台科技）"))
    items: list[str] | None = Field(default=None, description="自定义制造清单（留空按 tier 预设）")
    cols: int = Field(default=8, ge=1, description="每行制造机列数")
    include_feeder: bool = Field(default=False, description="是否附带机器人自动补给箱")
    logistic_target: int = Field(default=200, ge=0, description="物流机器人目标数")
    construction_target: int = Field(default=100, ge=0, description="建造机器人目标数")
    build: bool = Field(default=False, description=_DESC_BUILD_NOW)
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)


class PlanBotCellSpec(StrictSpec):
    product: str = Field(min_length=1, description="目标产物名（必填）")
    rate: float = Field(default=0.5, gt=0, description="目标产率（件/秒）")
    beacons: int = Field(default=0, ge=0, description="每台机器插件塔数量（非负整数）")
    stock_limit: int | None = Field(default=None, ge=0, description="供货箱库存上限（件）")
    quality: QualityTierArg | None = Field(default=None, description="目标品质 normal/uncommon/rare/epic/legendary")
    build: bool = Field(default=False, description=_DESC_BUILD_NOW)
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)


class PlanQualityUpcycleSpec(StrictSpec):
    recipe: str = Field(min_length=1, description="目标配方名（必填）")
    target_quality: TargetQualityArg = Field(default="legendary", description="目标成品品质 uncommon/rare/epic/legendary")
    target_rate: float = Field(default=0.05, gt=0, description="目标高品质产出速率（件/秒）")
    output_cap: int = Field(default=50, ge=1, description="成品供货箱封顶件数")
    machine: str | None = Field(default=None, min_length=1, description="指定制造机实体名（默认自动选最优）")
    quality_module: str | None = Field(default=None, min_length=1, description="指定品质插件名（默认按科技最高档）")
    module_quality: QualityTierArg = Field(default="normal", description="品质插件自身品质等级")
    include_roboport: bool = Field(default=True, description="是否内置独立指令平台")
    build: bool = Field(default=False, description=_DESC_BUILD_NOW)
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)


class PlanSmeltingSpec(StrictSpec):
    resource: str = Field(min_length=1, description=(
        "冶炼产物或原料名（必填，如 iron-plate / copper-plate / steel-plate）。若某条总线上这种板子的车道是西端外部来料、"
        "已有产线在取料却没人送料，冶炼会自动建在那条总线西端外，产出接到车道头（返回 head_feed）；"
        "否则建在当前总线东头空槽。熔炉的矿石/燃料口仍要另接采矿（plan_logistics mining）"))
    target_belts: float = Field(default=1.0, gt=0, description="目标满带条数")
    furnace_tier: str | None = Field(default=None, min_length=1, description="指定熔炉档位（默认按科技）")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)
    modules: ModuleStrategy = Field(default="none", description=_DESC_MODULES)
    beacons: bool = Field(default=False, description="是否启用插件塔布局（bool）")


class PlanModuleSpec(StrictSpec):
    product: str = Field(min_length=1, description="目标产物名（必填）")
    target_rate: float | None = Field(default=None, gt=0, description="目标产率（件/秒，默认 1.0）")
    rate: float | None = Field(default=None, gt=0, description="target_rate 的兼容别名（件/秒）")
    machine_tier: str | float | None = Field(default=None, description="指定机器名或速度倍率")
    belt_tier: float | None = Field(default=None, gt=0, description="指定单带吞吐量（件/秒）")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)
    modules: ModuleStrategy = Field(default="none", description=_DESC_MODULES)
    beacons: bool = Field(default=False, description="是否启用插件塔布局（bool）")

    @field_validator("machine_tier", mode="before")
    @classmethod
    def _check_machine_tier(cls, v: Any) -> Any:
        return _validate_machine_tier(v)

    @model_validator(mode="after")
    def _check_rate_conflict(self) -> PlanModuleSpec:
        if self.target_rate is not None and self.rate is not None and abs(self.target_rate - self.rate) > 1e-9:
            raise CommandError(
                f"plan_factory(goal_type='module') 请勿同时传入不同的 target_rate={self.target_rate} 与 rate={self.rate}"
            )
        return self


class PlanHighBeaconSpec(StrictSpec):
    recipe: str = Field(min_length=1, description="目标配方名（必填）")
    rate: float | None = Field(default=None, gt=0, description="目标产率（件/秒，与 machines 二选一；都不填默认 15.0）")
    machines: int | None = Field(default=None, ge=1, le=64, description="指定机器台数（1..64，与 rate 二选一）")
    machine: HighBeaconMachineArg = Field(
        default="assembling-machine-3",
        description="制造机实体名（assembling-machine-3/electric-furnace/foundry/electromagnetic-plant/cryogenic-plant）",
    )
    beacons_per_machine: int = Field(default=8, ge=4, le=8, description="每台机器插件塔数（4..8）")
    feeding: FeedingArg = Field(default="belt", description=_DESC_FEEDING)
    build: bool = Field(default=False, description=_DESC_BUILD_NOW)
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)

    @model_validator(mode="after")
    def _exclusive_rate_machines(self) -> PlanHighBeaconSpec:
        if self.rate is not None and self.machines is not None:
            raise CommandError(
                "plan_factory(goal_type='high_beacon') 请勿同时传入 rate 与 machines（二选一，避免 rate 被忽略）"
            )
        return self


class PlanMoltenFoundrySpec(StrictSpec):
    product: str = Field(min_length=1, description="熔炼目标（molten-iron/molten-copper）或铸造产物（iron-plate 等，必填）")
    rate: float = Field(default=45.0, gt=0, description="目标产率（液体/s 或成品件/s）")
    mode: MoltenModeArg = Field(default="auto", description="模式 auto/smelter/casting")
    source: MoltenSourceArg = Field(default="auto", description="液态金属来源 auto/ore/lava")
    beacons_per_machine: int = Field(default=0, ge=0, le=8, description="每台铸造厂插件塔数（0 或 4..8）")
    feeding: FeedingArg = Field(default="belt", description=_DESC_FEEDING)
    build: bool = Field(default=False, description=_DESC_BUILD_NOW)
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)


class PlanPowerSpec(StrictSpec):
    target_mw: float = Field(default=36.0, gt=0, description="目标发电装机功率（MW）")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)
    kind: PowerKindArg = Field(default="auto", description="发电类型 auto/steam/solar/nuclear/vulcanus_acid/heating_tower/fulgora_lightning/fusion")


PLAN_FACTORY_SPEC_MODELS: dict[str, type[BaseModel]] = {
    "production": PlanProductionSpec,
    "research": PlanResearchSpec,
    "nuclear": PlanNuclearSpec,
    "mall": PlanMallSpec,
    "bot_cell": PlanBotCellSpec,
    "quality_upcycle": PlanQualityUpcycleSpec,
    "smelting": PlanSmeltingSpec,
    "module": PlanModuleSpec,
    "high_beacon": PlanHighBeaconSpec,
    "molten_foundry": PlanMoltenFoundrySpec,
    "power": PlanPowerSpec,
}


class PlanFactoryArgs(VariantArgsModel):
    tool_name: ClassVar[str] = "plan_factory"
    variant_spec: ClassVar[VariantSchemaSpec] = VariantSchemaSpec(
        payload_field="spec",
        discriminator="goal_type",
        variants=PLAN_FACTORY_SPEC_MODELS,
    )

    goal_type: Literal[
        "production",
        "research",
        "nuclear",
        "mall",
        "bot_cell",
        "quality_upcycle",
        "smelting",
        "module",
        "high_beacon",
        "molten_foundry",
        "power",
    ] = Field(default="production", description="建厂目标类型")
    spec: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 6. plan_logistics 强类型子模型（9 分支）
# ---------------------------------------------------------------------------


class LogisticsMiningSpec(StrictSpec):
    items: list[str] = Field(min_length=1, description="要开采并输送的原矿/煤列表（必填，非空数组）")
    x: int = Field(description="目标输入口外侧 X 坐标（必填）")
    y: int = Field(description="目标输入口外侧 Y 坐标（必填）")
    rate: float = Field(default=15.0, gt=0, description="目标供矿速率（件/秒）")
    direction: CardinalDir = Field(default="N", description="料流进入端口的方向 N/S/E/W")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)

    @field_validator("direction", mode="before")
    @classmethod
    def _norm_dir(cls, v: Any) -> Any:
        return _upper_dir(v)


class LogisticsCheckMinesSpec(StrictSpec):
    repair: bool = Field(default=False, description="发现枯竭/欠产矿场时是否自动补建修复")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)


class LogisticsPowerLinkSpec(StrictSpec):
    max_gap: float = Field(default=128.0, ge=4.0, le=1024.0, description="两网最近杆距超过这么多格就不拉杆（改为建议就近建电站）")
    dry_run: bool = Field(default=False, description="只诊断电网拓扑与要拉的杆数，不施工")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)


class LogisticsSupplyPortsSpec(StrictSpec):
    plan_id: str = Field(min_length=1, description=(
        "要补送料的计划 id（如 p6）：给它已建好却没人送料的原矿/煤外部口补采矿并立即施工；"
        "计划所在领地里没人送料的西端车道（溢出到新领地时开的板子车道），从别的领地同物品车道东端拉带接到车道头（返回 lane_links）"))
    run: bool = Field(default=True, description="补完步骤后是否立即按计划施工（角色模式会等施工完成、缺料自动补料）")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)


class LogisticsRailDirectSpec(StrictSpec):
    resource: str = Field(min_length=1, description="远矿或流体名（必填，如 iron-ore / crude-oil / scrap）")
    rate: float = Field(default=15.0, gt=0, description="目标运力（件/秒或流体/秒）")
    max_radius: int = Field(default=2048, ge=1, description="最大搜矿半径（格）")
    wagons: int = Field(default=2, ge=1, description="单列车厢节数（1-N-1）")
    min_dist: float = Field(default=0.0, ge=0, description="排除距离总线小于 min_dist 的近矿")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)
    elevated: ElevatedModeArg = Field(default="auto", description="高架铁路策略 auto/always/never")
    allow_foundation: bool = Field(default=False, description="是否允许在深油海/熔岩打 foundation 地基立墩")
    signals: bool = Field(default=False, description="是否沿地面直轨成对加装双向信号灯")


class LogisticsRailStationSpec(StrictSpec):
    kind: RailStationKindArg = Field(description="站台类型 load/unload/refuel（必填）")
    item: str | None = Field(default=None, min_length=1, description="装卸物品名（load/unload 必填；refuel 请改用 fuel_item）")
    x: int | None = Field(default=None, description="站台放置 X 坐标（与 y 成对填写；留空自动选址）")
    y: int | None = Field(default=None, description="站台放置 Y 坐标（与 x 成对填写；留空自动选址）")
    wagons: int = Field(default=2, ge=1, description="适配车厢数")
    max_trains: int = Field(default=2, ge=1, description="动态限车上限")
    fuel_item: str = Field(default="auto", min_length=1, description="加油站燃料物品名（默认 auto）")
    station_name: str | None = Field(default=None, min_length=1, description="自定义站名（留空按标准 [L]/[U]/[Refuel]）")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)

    @model_validator(mode="after")
    def _validate_station_rules(self) -> LogisticsRailStationSpec:
        if self.kind in ("load", "unload") and not self.item:
            raise CommandError(
                f"plan_logistics(kind='rail_station') 缺少必填 spec 字段：item"
                f"（kind={self.kind!r} 时必须提供装卸物品名 item；允许的键：{format_allowed_keys(type(self))}）"
            )
        if self.kind == "refuel" and self.item is not None:
            raise CommandError(
                "plan_logistics(kind='rail_station') kind='refuel' 不使用 item（指定燃料请用 fuel_item）"
            )
        if (self.x is None) != (self.y is None):
            raise CommandError(
                "plan_logistics(kind='rail_station') x 与 y 必须同时填写或同时留空"
            )
        return self


class LogisticsRailSegmentSpec(StrictSpec):
    kind: RailSegmentKindArg = Field(description="双轨 RHD 积木类型 straight/curve_right/curve_left/t_junction（必填）")
    x: int = Field(description="积木放置基准 X 坐标（必填）")
    y: int = Field(description="积木放置基准 Y 坐标（必填）")
    length: int = Field(default=32, ge=1, description="直段长度（格，仅 straight 使用）")
    direction: CardinalDir = Field(default="E", description="朝向 N/S/E/W")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)

    @field_validator("direction", mode="before")
    @classmethod
    def _norm_dir(cls, v: Any) -> Any:
        return _upper_dir(v)


class LogisticsRailDispatchSpec(StrictSpec):
    item: str = Field(min_length=1, description="干线运输物品名（必填）")
    count: int = Field(default=1, ge=1, description="投放列车数量")
    wagons: int | None = Field(default=None, ge=1, description="每列车厢节数（留空跟随站台配置）")
    fuel_item: str = Field(default="auto", min_length=1, description="机车燃料物品名（默认 auto）")
    fuel_threshold: int | None = Field(default=None, ge=1, description="低燃料触发加油中断阈值")
    enable_refuel_interrupt: bool = Field(default=True, description="是否启用 Factorio 2.1 自动加油中断")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)


class LogisticsRobonetSpec(StrictSpec):
    _schema_required_hints: ClassVar[tuple[str, ...]] = ("area",)

    area: list[int] | None = Field(default=None, min_length=4, max_length=4, description="[x0,y0,x1,y1] 矩形区域（与 x0/y0/x1/y1 二选一必填）")
    x0: int | None = Field(default=None, description="区域左边界 X（未传 area 时必填）")
    y0: int | None = Field(default=None, description="区域上边界 Y（未传 area 时必填）")
    x1: int | None = Field(default=None, description="区域右边界 X（未传 area 时必填）")
    y1: int | None = Field(default=None, description="区域下边界 Y（未传 area 时必填）")
    spacing: int = Field(default=48, ge=1, description="指令平台网格间距（格）")
    charging_cluster: int = Field(default=2, ge=0, description="中央充电簇附加指令平台数")
    storage_chests: int = Field(default=6, ge=0, description="中央仓储箱数")
    include_feeder: bool = Field(default=False, description="是否附带机器人自动补给箱")
    logistic_target: int = Field(default=200, ge=0, description="物流机器人目标数")
    construction_target: int = Field(default=100, ge=0, description="建造机器人目标数")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)

    @model_validator(mode="after")
    def _require_bounds(self) -> LogisticsRobonetSpec:
        has_xy = any(v is not None for v in (self.x0, self.y0, self.x1, self.y1))
        if self.area is not None and has_xy:
            raise CommandError(
                "plan_logistics(kind='robonet') 请勿同时传入 area 与 x0/y0/x1/y1（二选一，避免部分坐标被忽略）"
            )
        if self.area is None and any(v is None for v in (self.x0, self.y0, self.x1, self.y1)):
            missing = [k for k in ("x0", "y0", "x1", "y1") if getattr(self, k) is None]
            raise CommandError(
                f"plan_logistics(kind='robonet') 缺少必填 spec 字段：{', '.join(missing)}"
                f"（必填：area=[x0,y0,x1,y1] 或 x0, y0, x1, y1；允许的键：{format_allowed_keys(type(self))}）"
            )
        coords = self.area if self.area is not None else [self.x0, self.y0, self.x1, self.y1]
        assert coords is not None and all(v is not None for v in coords)
        x0, y0, x1, y1 = int(coords[0]), int(coords[1]), int(coords[2]), int(coords[3])
        if x1 <= x0 or y1 <= y0:
            raise CommandError("plan_logistics(kind='robonet') 区域必须满足 x1 > x0 且 y1 > y0")
        return self


class LogisticsRailNetworkStatusSpec(StrictSpec):
    low_fuel_threshold: int = Field(default=20, ge=0, description="低燃料告警阈值")


PLAN_LOGISTICS_SPEC_MODELS: dict[str, type[BaseModel]] = {
    "mining": LogisticsMiningSpec,
    "check_mines": LogisticsCheckMinesSpec,
    "power_link": LogisticsPowerLinkSpec,
    "supply_ports": LogisticsSupplyPortsSpec,
    "rail_direct": LogisticsRailDirectSpec,
    "rail_station": LogisticsRailStationSpec,
    "rail_segment": LogisticsRailSegmentSpec,
    "rail_dispatch": LogisticsRailDispatchSpec,
    "robonet": LogisticsRobonetSpec,
    "trains_status": EmptySpec,
    "rail_network_status": LogisticsRailNetworkStatusSpec,
}


class PlanLogisticsArgs(VariantArgsModel):
    tool_name: ClassVar[str] = "plan_logistics"
    variant_spec: ClassVar[VariantSchemaSpec] = VariantSchemaSpec(
        payload_field="spec",
        discriminator="kind",
        variants=PLAN_LOGISTICS_SPEC_MODELS,
    )

    kind: Literal[
        "mining",
        "check_mines",
        "power_link",
        "supply_ports",
        "rail_direct",
        "rail_station",
        "rail_segment",
        "rail_dispatch",
        "robonet",
        "trains_status",
        "rail_network_status",
    ] = Field(description="外部物流类型")
    spec: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 7. plan_terrain 强类型模型
# ---------------------------------------------------------------------------


class PlanTerrainArgs(StrictModel):
    area: list[int] = Field(min_length=4, max_length=4, description="[x0, y0, x1, y1] 矩形区域")
    tile_item: str | None = Field(default=None, min_length=1, description="指定铺地物品（留空按星球规则自动选；Aquilo 禁 stone-brick）")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)

    @field_validator("area")
    @classmethod
    def _check_area_bounds(cls, v: list[int]) -> list[int]:
        return _validate_area_4(v)


# ---------------------------------------------------------------------------
# 8. plan_defense 强类型子模型（6 分支）
# ---------------------------------------------------------------------------


class DefensePlanSpec(StrictSpec):
    threat_radius: float = Field(default=400.0, gt=0, description="扫描虫巢威胁半径（格）")
    spacing: int | None = Field(default=None, ge=1, description="炮塔间距（格，默认按炮塔类型自动）")
    ammo: int = Field(default=50, ge=0, description="每座实弹炮塔初始配弹数")
    walls: bool = Field(default=False, description="是否修建连续石墙（Gleba 踩踏者默认禁墙）")
    turret: TurretModeArg | None = Field(default=None, description="炮塔策略 gun/laser/mixed/tesla/rocket/railgun/gleba/auto")
    wall_layers: int = Field(default=1, ge=1, description="石墙层数")
    gates: bool = Field(default=True, description="墙体跨路/带时是否自动留闸门")
    radar: bool | None = Field(default=None, description="是否沿防线加装雷达")
    flamethrower: bool = Field(default=False, description="是否加装火焰炮塔")
    dedupe: bool = Field(default=True, description="是否跳过已有防线覆盖的边界")
    artillery: bool = Field(default=False, description="是否在内侧加装重炮炮塔")
    mode: DefenseModeArg | None = Field(default=None, description="强制防御模式 lightning/thermal/platform/demolisher")
    allow_explosive: bool = Field(default=False, description="是否允许火箭炮塔装爆炸火箭（默认防友伤关闭）")


class DefenseDemolisherKillboxSpec(StrictSpec):
    target_x: float = Field(description="毁灭者目标坐标 X（必填）")
    target_y: float = Field(description="毁灭者目标坐标 Y（必填）")
    tier: DemolisherTierArg = Field(default="auto", description="杀伤阵档位 auto/railgun/tesla/artillery/gun")
    count: int | None = Field(default=None, ge=1, description="覆盖炮塔数量")

    @field_validator("tier", mode="before")
    @classmethod
    def _norm_tier(cls, v: Any) -> Any:
        return _lower_str(v)


class DefenseStatusSpec(StrictSpec):
    low: int = Field(default=10, ge=0, description="低弹药告警阈值")


class DefenseResupplySpec(StrictSpec):
    min_ammo: int = Field(default=20, ge=0, description="触发补弹的最低余弹数")
    fill: int = Field(default=50, ge=1, description="单座炮塔补弹目标数")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)
    item: str | None = Field(default=None, min_length=1, description="指定弹药物品名（留空自动按科技）")
    rebuild: bool = Field(default=True, description="是否顺带补建被摧毁工事")
    repair: bool = Field(default=False, description="是否顺带维修受损工事")
    upgrade_ammo: bool = Field(default=False, description="是否将旧弹药升级为更高档弹药")


class DefenseRepairSpec(StrictSpec):
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)
    all_entities: bool = Field(default=False, description="是否维修全厂受损实体（False 仅修防御工事）")


class DefenseMaintainSpec(StrictSpec):
    min_ammo: int = Field(default=20, ge=0, description="触发补弹的最低余弹数")
    fill: int = Field(default=50, ge=1, description="单座炮塔补弹目标数")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)
    item: str | None = Field(default=None, min_length=1, description="指定弹药物品名（留空自动按科技）")
    rebuild: bool = Field(default=True, description="是否顺带补建被摧毁工事")
    repair: bool = Field(default=True, description="是否顺带维修受损工事")
    upgrade_ammo: bool = Field(default=False, description="是否将旧弹药升级为更高档弹药")


PLAN_DEFENSE_SPEC_MODELS: dict[str, type[BaseModel]] = {
    "plan": DefensePlanSpec,
    "demolisher_killbox": DefenseDemolisherKillboxSpec,
    "status": DefenseStatusSpec,
    "resupply": DefenseResupplySpec,
    "repair": DefenseRepairSpec,
    "maintain": DefenseMaintainSpec,
}


class PlanDefenseArgs(VariantArgsModel):
    tool_name: ClassVar[str] = "plan_defense"
    variant_spec: ClassVar[VariantSchemaSpec] = VariantSchemaSpec(
        payload_field="spec",
        discriminator="action",
        variants=PLAN_DEFENSE_SPEC_MODELS,
    )

    action: Literal["plan", "demolisher_killbox", "status", "resupply", "repair", "maintain"] = Field(
        default="plan",
        description="防御规划或运维动作",
    )
    spec: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 9. evolve_factory 强类型子模型（9 分支）
# ---------------------------------------------------------------------------


class EvolveUpgradeResearchSpec(StrictSpec):
    apply: bool = Field(default=True, description="是否将建议的升级科技直接加入研究队列")


class EvolvePlanUpgradeSpec(StrictSpec):
    kinds: list[UpgradeKindArg] | None = Field(default=None, description="限定升级实体类别列表 assembler/furnace/inserter/belt（留空覆盖全部）")


class EvolveUpgradeFactorySpec(StrictSpec):
    kinds: list[UpgradeKindArg] | None = Field(default=None, description="限定升级实体类别列表 assembler/furnace/inserter/belt（留空覆盖全部）")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)


class EvolvePlanModulesSpec(StrictSpec):
    policy: ModuleRetrofitPolicy = Field(default="auto", description=_DESC_POLICY)
    recipes: list[str] | None = Field(default=None, description=_DESC_RECIPES)
    samples: int = Field(default=6, ge=1, description=_DESC_SAMPLES)
    interval_s: float = Field(default=5.0, ge=0, description=_DESC_INTERVAL)


class EvolveFillModulesSpec(StrictSpec):
    policy: ModuleRetrofitPolicy = Field(default="auto", description=_DESC_POLICY)
    recipes: list[str] | None = Field(default=None, description=_DESC_RECIPES)
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)
    samples: int = Field(default=6, ge=1, description=_DESC_SAMPLES)
    interval_s: float = Field(default=5.0, ge=0, description=_DESC_INTERVAL)


class EvolvePlanBeaconsSpec(StrictSpec):
    recipes: list[str] | None = Field(default=None, description=_DESC_RECIPES)
    max_beacons: int = Field(default=40, ge=0, description="最多新装插件塔座数（0 仅升级已有插件塔内插件）")
    power: PowerSourceArg = Field(default="steam", description="电网余量不足时的前置补电类型")


class EvolveAddBeaconsSpec(StrictSpec):
    recipes: list[str] | None = Field(default=None, description=_DESC_RECIPES)
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)
    max_beacons: int = Field(default=40, ge=0, description="最多新装插件塔座数（0 仅升级已有插件塔内插件）")
    power: PowerSourceArg = Field(default="steam", description="电网余量不足时的前置补电类型")


class EvolveModuleRetrofitSpec(StrictSpec):
    module_id: str | None = Field(default=None, min_length=1, description="指定目标模块 ID（留空处理全部符合条件的模块）")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)
    apply: bool = Field(default=True, description="True 立即执行施工，False 仅预览方案")


EVOLVE_FACTORY_SPEC_MODELS: dict[str, type[BaseModel]] = {
    "upgrade_research": EvolveUpgradeResearchSpec,
    "plan_upgrade": EvolvePlanUpgradeSpec,
    "upgrade_factory": EvolveUpgradeFactorySpec,
    "plan_modules": EvolvePlanModulesSpec,
    "fill_modules": EvolveFillModulesSpec,
    "plan_beacons": EvolvePlanBeaconsSpec,
    "add_beacons": EvolveAddBeaconsSpec,
    "add_gas_sink": EvolveModuleRetrofitSpec,
    "add_meters": EvolveModuleRetrofitSpec,
}


class EvolveFactoryArgs(VariantArgsModel):
    tool_name: ClassVar[str] = "evolve_factory"
    variant_spec: ClassVar[VariantSchemaSpec] = VariantSchemaSpec(
        payload_field="spec",
        discriminator="action",
        variants=EVOLVE_FACTORY_SPEC_MODELS,
    )

    action: Literal[
        "upgrade_research",
        "plan_upgrade",
        "upgrade_factory",
        "plan_modules",
        "fill_modules",
        "plan_beacons",
        "add_beacons",
        "add_gas_sink",
        "add_meters",
    ] = Field(description="存量工厂演进动作")
    spec: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 10. space_ops 强类型子模型（7 分支）
# ---------------------------------------------------------------------------


class PlatformWaitCondition(StrictSpec):
    """Factorio 2.1 太空平台站点等待条件条目。"""

    type: str = Field(min_length=1, description="等待条件类型（如 item_count/inactivity/time/full/empty/circuit）")
    compare_type: Literal["and", "or"] | None = Field(default=None, description="与前一条条件的逻辑组合 and/or")
    ticks: int | None = Field(default=None, ge=0, description="等待时长 tick（60 tick = 1 秒）")
    condition: dict[str, Any] | None = Field(default=None, description="物品/信号比较条件对象（如 {first_signal, comparator, constant}）")
    station: str | None = Field(default=None, min_length=1, description="可选关联站点名")
    planet: str | None = Field(default=None, min_length=1, description="可选关联星球名")
    invert: bool | None = Field(default=None, description="是否对条件取反")

    @field_validator("condition", mode="before")
    @classmethod
    def _parse_cond(cls, v: Any) -> Any:
        return None if v is None else _parse_json_dict(v)


class PlatformScheduleRecord(StrictSpec):
    """Factorio 2.1 太空平台航线站点条目。"""

    station: str = Field(min_length=1, description="目标星球/站点名（必填，如 nauvis/vulcanus/fulgora/gleba/aquilo）")
    wait_conditions: list[PlatformWaitCondition] | None = Field(default=None, description="离站等待条件列表")
    temporary: bool | None = Field(default=None, description="是否临时停靠站")
    allows_unloading: bool | None = Field(default=None, description="是否允许在此站卸货")
    unload_count: int | None = Field(default=None, ge=0, description="卸货数量上限")


class SpacePlanPlatformSpec(StrictSpec):
    layout: PlatformLayoutArg = Field(default="basic", description=_DESC_PLATFORM_LAYOUT)
    horizon_s: float = Field(default=3600.0, gt=0, description="地面补给产线备料周期（秒）")
    robots: int = Field(default=10, ge=0, description="补给站配置的物流机器人数量")
    reuse: bool = Field(default=True, description="是否复用已有产线余量")
    mine: bool = Field(default=True, description="是否自动规划上游采矿")
    measure: bool = Field(default=True, description="是否先实测总线车道余量")
    power: PowerSourceArg = Field(default="steam", description="前置补电类型")


class SpaceLaunchPlatformSpec(StrictSpec):
    name: str = Field(default="AI 平台 1", min_length=1, description="太空平台名称")
    layout: PlatformLayoutArg = Field(default="basic", description=_DESC_PLATFORM_LAYOUT)
    planet: str | None = Field(default=None, min_length=1, description="发射所在星球名（默认当前激活表面）")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)


class SpacePlatformStatusSpec(StrictSpec):
    name: str = Field(default="AI 平台 1", min_length=1, description="太空平台名称")


class SpaceSetScheduleSpec(StrictSpec):
    name: str = Field(min_length=1, description="太空平台名称（必填）")
    schedule: list[PlatformScheduleRecord] = Field(min_length=1, description="航线时刻表站点列表（必填，每项须含 station）")
    paused: bool | None = Field(default=None, description="是否暂停航线自动飞行")


class SpaceSetupRouteSpec(StrictSpec):
    name: str = Field(min_length=1, description="跨星货船平台名称（必填）")
    from_planet: PlanetArg = Field(description="出发装货星球 nauvis/vulcanus/fulgora/gleba/aquilo（必填）")
    to_planet: PlanetArg = Field(description="目的卸货星球 nauvis/vulcanus/fulgora/gleba/aquilo（必填）")
    items: dict[str, int] = Field(min_length=1, description="跨星运货清单 {物品名: 正整数数量}（必填，非空）")
    layout_hint: PlatformLayoutArg | None = Field(default=None, description=f"可选{_DESC_PLATFORM_LAYOUT}")
    wait_ticks: int = Field(default=1800, ge=0, description="站点停留等待 tick 数")
    paused: bool = Field(default=False, description="写入航线后是否保持暂停")

    @field_validator("from_planet", "to_planet", "layout_hint", mode="before")
    @classmethod
    def _norm_lower(cls, v: Any) -> Any:
        return _lower_str(v)

    @field_validator("items", mode="before")
    @classmethod
    def _parse_items(cls, v: Any) -> Any:
        v = _parse_json_dict(v)
        if isinstance(v, dict):
            clean: dict[str, int] = {}
            for k, val in v.items():
                if not isinstance(k, str) or not k.strip():
                    raise ValueError(f"items 物品名必须为非空字符串：{k!r}")
                if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                    raise ValueError(f"items[{k!r}] 运输数量必须为正整数，收到 {val!r}")
                clean[k.strip()] = val
            return clean
        return v

    @model_validator(mode="after")
    def _distinct_planets(self) -> SpaceSetupRouteSpec:
        if self.from_planet == self.to_planet:
            raise CommandError(
                f"space_ops(action='setup_route') from_planet 与 to_planet 不能是同一颗星球（{self.from_planet}）"
            )
        return self


class SpaceQuotaAddSpec(StrictSpec):
    module_id: str = Field(min_length=1, description="带定额放行的产线模块 ID（必填）")
    n: int = Field(gt=0, description="追加定额件数（正整数，必填）")


SPACE_OPS_SPEC_MODELS: dict[str, type[BaseModel]] = {
    "plan_platform": SpacePlanPlatformSpec,
    "launch_platform": SpaceLaunchPlatformSpec,
    "status": SpacePlatformStatusSpec,
    "set_schedule": SpaceSetScheduleSpec,
    "setup_route": SpaceSetupRouteSpec,
    "quotas": EmptySpec,
    "quota_add": SpaceQuotaAddSpec,
}


class SpaceOpsArgs(VariantArgsModel):
    tool_name: ClassVar[str] = "space_ops"
    variant_spec: ClassVar[VariantSchemaSpec] = VariantSchemaSpec(
        payload_field="spec",
        discriminator="action",
        variants=SPACE_OPS_SPEC_MODELS,
    )

    action: Literal[
        "plan_platform",
        "launch_platform",
        "status",
        "set_schedule",
        "setup_route",
        "quotas",
        "quota_add",
    ] = Field(description="太空平台与跨星物流动作")
    spec: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 11. execute_plan 强类型子模型（5 分支，按 options.action 判别，默认 run）
# ---------------------------------------------------------------------------


class ExecuteRunOptions(StrictSpec):
    action: Literal["run"] = Field(default="run", description="执行子动作（默认 run 推进计划）")
    plan_id: str | None = Field(default=None, min_length=1, description="计划 ID（兼容别名，推荐直接填顶层 plan_id）")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)
    max_steps: int = Field(default=20, ge=1, description="单次最多推进步骤数")
    wait_character: bool = Field(default=False, description="character 模式下是否阻塞等待当前步完工")
    step_timeout_s: float = Field(default=300.0, gt=0, description="单步等待超时（秒）")


class ExecuteGhostStatusOptions(StrictSpec):
    action: Literal["ghost_status"] = Field(default="ghost_status", description="查询未完工虚影与代理状态")
    plan_id: str | None = Field(default=None, min_length=1, description="仅查询指定计划的虚影（留空查全表面）")


class ExecuteActivateTrainsOptions(StrictSpec):
    action: Literal["activate_trains"] = Field(default="activate_trains", description="激活待机车完工的铁路列车")
    build_mode: BuildModeArg | None = Field(default=None, description=_DESC_BUILD_MODE)


class ExecuteSetResearchOptions(StrictSpec):
    _schema_required_hints: ClassVar[tuple[str, ...]] = ("tech_name",)

    action: Literal["set_research"] = Field(default="set_research", description="将科技加入研究队列")
    tech_name: str | None = Field(default=None, min_length=1, description="目标科技名（必填）")
    tech: str | None = Field(default=None, min_length=1, description="tech_name 的兼容别名")
    mode: ResearchQueueModeArg = Field(default="append", description="入队模式 append/front/replace")

    @model_validator(mode="after")
    def _require_tech(self) -> ExecuteSetResearchOptions:
        if self.tech_name and self.tech and self.tech_name != self.tech:
            raise CommandError(
                f"execute_plan(options.action='set_research') 请勿同时传入不同的 tech_name={self.tech_name!r} 与 tech={self.tech!r}"
            )
        if not (self.tech_name or self.tech):
            raise CommandError(
                "execute_plan(options.action='set_research') 缺少必填 options 字段：tech_name"
                f"（需指定 tech_name 或 tech；允许的键：{format_allowed_keys(type(self))}）"
            )
        return self


class ExecuteFlushHooksOptions(StrictSpec):
    action: Literal["flush_hooks"] = Field(default="flush_hooks", description="手动检查并触发已就绪的 DeferredHook")
    on_event: str | None = Field(default=None, min_length=1, description="仅刷新指定事件类型的钩子（留空刷新全部）")


class ExecuteResumeJobsOptions(StrictSpec):
    action: Literal["resume_jobs"] = Field(default="resume_jobs",
                                           description="把所有因缺料卡住的角色施工任务逐个补料（回燃烧村收板手搓）、恢复并等完工；不属于任何计划的任务也管")
    timeout_s: float = Field(default=600.0, ge=10.0, le=3600.0, description="每个任务最多等多少秒")
    max_jobs: int = Field(default=6, ge=1, le=50, description="本次最多处理几个卡住的任务")


EXECUTE_PLAN_OPTION_MODELS: dict[str, type[BaseModel]] = {
    "run": ExecuteRunOptions,
    "ghost_status": ExecuteGhostStatusOptions,
    "activate_trains": ExecuteActivateTrainsOptions,
    "set_research": ExecuteSetResearchOptions,
    "flush_hooks": ExecuteFlushHooksOptions,
    "resume_jobs": ExecuteResumeJobsOptions,
}


class ExecutePlanArgs(VariantArgsModel):
    tool_name: ClassVar[str] = "execute_plan"
    variant_spec: ClassVar[VariantSchemaSpec] = VariantSchemaSpec(
        payload_field="options",
        payload_discriminator="action",
        default_variant="run",
        variants=EXECUTE_PLAN_OPTION_MODELS,
    )

    plan_id: str | None = Field(default=None, min_length=1, description="要推进或查虚影的计划 ID（run 动作必填）")
    options: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 12. bootstrap_starter 强类型子模型（2 分支）
# ---------------------------------------------------------------------------


class BootstrapPowerOptions(StrictSpec):
    boilers: int = Field(default=4, ge=1, description="蒸汽锅炉数量（每台 1.8 MW）")


class BootstrapRedScienceOptions(StrictSpec):
    boilers: int = Field(default=4, ge=1, description="蒸汽锅炉数量（每台 1.8 MW）")
    target_rate: float = Field(default=0.5, gt=0, description="目标红瓶产率（瓶/秒）")
    target_labs: int = Field(default=4, ge=1, description="目标实验室数量")
    verify_tech: str = Field(default="military", min_length=1, description="验收研究科技名")


BOOTSTRAP_STARTER_OPTION_MODELS: dict[str, type[BaseModel]] = {
    "power": BootstrapPowerOptions,
    "red_science": BootstrapRedScienceOptions,
}


class BootstrapStarterArgs(VariantArgsModel):
    tool_name: ClassVar[str] = "bootstrap_starter"
    variant_spec: ClassVar[VariantSchemaSpec] = VariantSchemaSpec(
        payload_field="options",
        discriminator="stage",
        variants=BOOTSTRAP_STARTER_OPTION_MODELS,
    )

    stage: Literal["power", "red_science"] = Field(
        default="power",
        description="自举阶段：power（热能煤圈+蒸汽通电）/ red_science（通电+红瓶实验室+移交 WorldStore）",
    )
    options: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 13. manage_engineers 强类型子模型（7 分支）
# ---------------------------------------------------------------------------


class EngineerRosterItem(StrictSpec):
    """玩家显式指定的单个虚拟工程师花名册条目（严格 extra='forbid'，杜绝未知键与作弊字段）。"""

    id: str | None = Field(default=None, min_length=1, description="虚拟工程师 ID（留空自动编号）")
    role: EngineerRoleArg = Field(description=f"{_DESC_ROLE}（必填）")
    task: str | None = Field(default=None, description="任务描述")
    zone: str | None = Field(default=None, description="负责区域标签")
    area: list[float] | None = Field(default=None, min_length=4, max_length=4, description=_DESC_AREA_4F)
    surface: str | None = Field(default=None, min_length=1, description=_DESC_SURFACE)
    name: str | None = Field(default=None, description="工程师显示名")
    active: bool | None = Field(default=None, description="启停开关（默认 true）")
    home: list[float] | None = Field(default=None, min_length=2, max_length=2, description="常驻基地坐标 [x, y]")
    position: list[float] | None = Field(default=None, min_length=2, max_length=2, description="生成坐标 [x, y]")
    x: float | None = Field(default=None, description="生成坐标 X（与 position 二选一）")
    y: float | None = Field(default=None, description="生成坐标 Y（与 position 二选一）")

    @field_validator("role", mode="before")
    @classmethod
    def _norm_role(cls, v: Any) -> Any:
        return _lower_str(v)

    @field_validator("home", "position", mode="before")
    @classmethod
    def _norm_xy(cls, v: Any) -> Any:
        return _parse_xy_pair(v)

    @field_validator("area")
    @classmethod
    def _check_area(cls, v: list[float] | None) -> list[float] | None:
        return _validate_area_4(v)

    @model_validator(mode="after")
    def _check_pos_conflict(self) -> EngineerRosterItem:
        if self.position is not None and (self.x is not None or self.y is not None):
            raise ValueError("请勿同时传入 position 与 x/y")
        return self


class ManageEngineersStatusSpec(StrictSpec):
    surface: str | None = Field(default=None, min_length=1, description=_DESC_SURFACE)


class ManageEngineersConfigureSpec(StrictSpec):
    roster: list[EngineerRosterItem] = Field(min_length=1, description="玩家指定的工程师花名册（必填，非空数组）")
    surface: str | None = Field(default=None, min_length=1, description=_DESC_SURFACE)
    replace: bool = Field(default=False, description="True 替换旧花名册，False 增量合并")


class ManageEngineersSpawnSpec(StrictSpec):
    roster: list[EngineerRosterItem] | None = Field(default=None, min_length=1, description="显式工程师花名册（与 count+role 二选一）")
    count: int | None = Field(default=None, ge=1, description="玩家显式要求开启的工程师数量（与 role 配套）")
    role: EngineerRoleArg | None = Field(default=None, description=_DESC_ROLE)
    task: str | None = Field(default=None, description="任务描述")
    zone: str | None = Field(default=None, description="负责区域标签")
    area: list[float] | None = Field(default=None, min_length=4, max_length=4, description=_DESC_AREA_4F)
    surface: str | None = Field(default=None, min_length=1, description=_DESC_SURFACE)

    @field_validator("role", mode="before")
    @classmethod
    def _norm_role(cls, v: Any) -> Any:
        return _lower_str(v)

    @field_validator("area")
    @classmethod
    def _check_area(cls, v: list[float] | None) -> list[float] | None:
        return _validate_area_4(v)

    @model_validator(mode="after")
    def _require_roster_or_count_role(self) -> ManageEngineersSpawnSpec:
        if self.roster is not None and (self.count is not None or self.role is not None):
            raise CommandError(
                "manage_engineers(action='spawn') 请勿同时传入 roster 与 count/role（二选一）"
            )
        if self.roster is None and (self.count is None or self.role is None):
            raise CommandError(
                "manage_engineers(action='spawn') 必须显式提供 roster，或同时提供 count 与 role"
                f"（严守 C5 玩家主权，绝不自动猜测编组；允许的键：{format_allowed_keys(type(self))}）"
            )
        return self


class ManageEngineersAddSpec(StrictSpec):
    agent_id: str = Field(min_length=1, description="目标虚拟工程师 ID（必填）")
    role: EngineerRoleArg = Field(description=f"{_DESC_ROLE}（必填）")
    task: str | None = Field(default=None, description="任务描述")
    zone: str | None = Field(default=None, description="负责区域标签")
    area: list[float] | None = Field(default=None, min_length=4, max_length=4, description=_DESC_AREA_4F)
    surface: str | None = Field(default=None, min_length=1, description=_DESC_SURFACE)

    @field_validator("role", mode="before")
    @classmethod
    def _norm_role(cls, v: Any) -> Any:
        return _lower_str(v)

    @field_validator("area")
    @classmethod
    def _check_area(cls, v: list[float] | None) -> list[float] | None:
        return _validate_area_4(v)


class ManageEngineersAssignSpec(StrictSpec):
    agent_id: str = Field(min_length=1, description="目标虚拟工程师 ID（必填）")
    role: EngineerRoleArg | None = Field(default=None, description=_DESC_ROLE)
    task: str | None = Field(default=None, description="任务描述")
    zone: str | None = Field(default=None, description="负责区域标签")
    area: list[float] | None = Field(default=None, min_length=4, max_length=4, description=_DESC_AREA_4F)
    active: bool | None = Field(default=None, description="启停开关")
    surface: str | None = Field(default=None, min_length=1, description=_DESC_SURFACE)

    @field_validator("role", mode="before")
    @classmethod
    def _norm_role(cls, v: Any) -> Any:
        return _lower_str(v)

    @field_validator("area")
    @classmethod
    def _check_area(cls, v: list[float] | None) -> list[float] | None:
        return _validate_area_4(v)


class ManageEngineersRemoveSpec(StrictSpec):
    agent_id: str = Field(min_length=1, description="目标虚拟工程师 ID（必填）")
    surface: str | None = Field(default=None, min_length=1, description=_DESC_SURFACE)


# 只对大模型开放查询与少数管理动作。挖矿、手搓、搬运、走路等底层动作由施工流程（execute_plan / resume_jobs /
# supply_ports / bootstrap_starter）内部自动完成，不交给大模型逐件操作（2026-11-27 实机：大模型一件件放箱子、
# 手搓木箱、挖 600 铁矿，代替高层工具，还清空角色队列造成孤儿任务）
ControlAgentAction = Literal["status", "inventory", "stop", "set_home", "rename", "claim", "release"]
_DESC_CONTROL_AGENT_PARAMS = (
    "动作参数。status / inventory / stop 无参数；set_home {position:{x,y}}；rename {name}；claim / release {job_id}。"
    "挖矿、手搓、搬运、补料都由 execute_plan / resume_jobs / supply_ports 自动完成，这里不提供"
)


class ManageEngineersControlAgentSpec(StrictSpec):
    agent_action: ControlAgentAction | None = Field(default=None, description="单角色底层动作（默认 status），只能取枚举里的值")
    action: ControlAgentAction | None = Field(default=None, description="agent_action 的兼容别名")
    params: dict[str, Any] | None = Field(default=None, description=_DESC_CONTROL_AGENT_PARAMS)

    @field_validator("params", mode="before")
    @classmethod
    def _parse_params(cls, v: Any) -> Any:
        return None if v is None else _parse_json_dict(v)

    @model_validator(mode="after")
    def _check_action_conflict(self) -> ManageEngineersControlAgentSpec:
        if self.agent_action and self.action and self.agent_action != self.action:
            raise CommandError(
                f"manage_engineers(action='control_agent') 请勿同时传入不同的 agent_action={self.agent_action!r} 与 action={self.action!r}"
            )
        return self


MANAGE_ENGINEERS_SPEC_MODELS: dict[str, type[BaseModel]] = {
    "status": ManageEngineersStatusSpec,
    "configure": ManageEngineersConfigureSpec,
    "spawn": ManageEngineersSpawnSpec,
    "add": ManageEngineersAddSpec,
    "assign": ManageEngineersAssignSpec,
    "remove": ManageEngineersRemoveSpec,
    "control_agent": ManageEngineersControlAgentSpec,
}


class ManageEngineersArgs(VariantArgsModel):
    tool_name: ClassVar[str] = "manage_engineers"
    variant_spec: ClassVar[VariantSchemaSpec] = VariantSchemaSpec(
        payload_field="spec",
        discriminator="action",
        variants=MANAGE_ENGINEERS_SPEC_MODELS,
    )

    action: Literal["status", "configure", "spawn", "add", "assign", "remove", "control_agent"] = Field(
        default="status",
        description="多工程师编组或单角色控制动作（spawn/configure/add 必须经玩家显式授权）",
    )
    spec: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 14. chat_player 强类型模型
# ---------------------------------------------------------------------------


class ChatPlayerArgs(StrictModel):
    message: str = Field(min_length=1, description="发送到游戏聊天框的简洁中文消息（2~4 行以内）")


# ---------------------------------------------------------------------------
# 处理器绑定（单向调度至 L0–L8 FactoryRuntime 服务，直接消费已强校验子模型）
# ---------------------------------------------------------------------------


def _guard_duplicate_plan(rt: FactoryRuntime, product: str, allow_duplicate: bool = False) -> None:
    """大模型另开同产物计划前先拦住，指回已有计划（2026-11-27 实机：红瓶/铁板/铜板计划被重复开到 p3~p10）。
    allow_duplicate 只在同产物的旧计划都已建完时才放行：旧计划没建完，先把它建完再说扩产
    （实机：玩家说“想办法提产量”，大模型自己带上 allow_duplicate 另开 1/s 红瓶计划，旧 p6 的铁口还没接通）。"""
    # 全部领地的计划（self.plans 只装当前领地的，换了领地就看不见别处的同产物计划）
    get_all = getattr(rt, "all_plans", None)
    plans = get_all() if callable(get_all) else getattr(rt, "plans", None)
    if not isinstance(plans, dict):
        return
    same = []
    unfinished = False
    for pid, plan in list(plans.items()):
        if getattr(plan, "product", None) != product:
            continue
        steps = list(getattr(plan, "steps", []) or [])
        built = sum(1 for st in steps if getattr(st, "status", "") in ("done", "submitted", "skipped"))
        unfinished = unfinished or built < len(steps)
        same.append(f"{pid}（{getattr(plan, 'rate', '')}/s，{built}/{len(steps)} 步已建）")
    if same and allow_duplicate and not unfinished:
        return
    if same:
        first = str(same[0]).split("（")[0]
        raise CommandError(
            f"已有同产物计划：{'、'.join(same)}。继续推进用 execute_plan(plan_id='{first}')；"
            f"建好了但冶炼口/煤口没料用 plan_logistics(kind='supply_ports', spec={{'plan_id': '{first}'}})；"
            "缺料卡住用 execute_plan(options={'action': 'resume_jobs'})；只有玩家明确要扩产才传 spec.allow_duplicate=true。"
        )


def _handle_world_observe(rt: FactoryRuntime, a: WorldObserveArgs) -> Any:
    if a.scope == "dashboard":
        return rt.get_factory_dashboard()
    if a.scope == "resources":
        p = a.parsed_payload(ObserveResourcesParams)
        return rt.scan_nearby_resources(radius=p.radius)
    if a.scope == "audit":
        p = a.parsed_payload(ObserveAuditParams)
        return rt.audit_existing_factory(radius=p.radius)
    if a.scope == "supply_points":
        p = a.parsed_payload(ObserveSupplyPointsParams)
        return rt.find_supply_points(str(p.item or p.item_name))
    if a.scope == "map_tags":
        return rt.read_map_tags()
    if a.scope == "lane_spare":
        p = a.parsed_payload(ObserveLaneSpareParams)
        return rt.lane_spare(samples=p.samples, interval_s=p.interval_s)
    if a.scope == "planet_status":
        p = a.parsed_payload(ObserveSurfaceParams)
        return rt.planet_status(surface=p.surface)
    if a.scope == "hazard_status":
        p = a.parsed_payload(ObserveSurfaceParams)
        return rt.hazard_status(surface=p.surface)
    if a.scope == "surfaces":
        return rt.list_surfaces()
    if a.scope == "districts":
        p = a.parsed_payload(ObserveSurfaceParams)
        return rt.bus_compiler.list_districts(str(p.surface or rt.s.surface))
    if a.scope == "capability":
        p = a.parsed_payload(ObserveCapabilityParams)
        return rt.capability_profile(surface=p.surface, build_mode=p.build_mode).model_dump()
    raise CommandError(f"不支持的观测范围：{a.scope}")


def _handle_world_events(rt: FactoryRuntime, a: WorldEventsArgs) -> Any:
    if a.action == "summary":
        return rt.watcher.summary() if rt.watcher is not None else {"pending": 0, "wake": []}
    if a.action in ("tasks", "cancel_task"):
        # 后台任务只存在于常驻 agent（AgentSession 的分发器会先拦截这两个动作）；MCP 单次调用是同步执行的
        return {"running": None, "queued": [], "recent": [], "note": "当前不是常驻 agent 模式，工具调用都是同步执行，没有后台任务"}
    # 玩家聊天、后台任务结果不在工具里取走：留给守护进程单独成一轮处理（聊天自动回复到游戏聊天框）
    return rt.poll_events(max_events=a.max_events,
                          exclude_types=frozenset({"player_chat", "task_done", "task_failed"}))


def _handle_world_context(rt: FactoryRuntime, a: WorldContextArgs) -> Any:
    if a.action == "switch_surface":
        if not a.surface:
            raise CommandError("world_context(action='switch_surface') 需要指定 surface")
        if a.district is not None:
            raise CommandError("world_context(action='switch_surface') 不接受 district 参数，请仅传 surface")
        return rt.switch_surface(a.surface)
    if a.action == "list_districts":
        if a.district is not None:
            raise CommandError("world_context(action='list_districts') 不接受 district 参数，仅可选 surface")
        return rt.list_districts(surface=a.surface)
    if a.action == "create_district":
        if a.surface is not None:
            raise CommandError("world_context(action='create_district') 不接受 surface 参数，请先调用 switch_surface 切换目标表面")
        p = a.parsed_payload(WorldContextCreateDistrictParams)
        if a.district and p.bus_id and a.district != p.bus_id:
            raise CommandError(
                f"world_context(action='create_district') 请勿同时传入不同的 district={a.district!r} 与 params.bus_id={p.bus_id!r}"
            )
        bid = a.district or p.bus_id
        if not bid:
            raise CommandError("world_context(action='create_district') 需要指定 district")
        return rt.create_bus(
            str(bid),
            origin_x=p.origin_x,
            origin_y=p.origin_y,
            initial_lanes=p.initial_lanes,
            belt=p.belt,
        )
    if a.action == "switch_district":
        if a.surface is not None:
            raise CommandError("world_context(action='switch_district') 不接受 surface 参数，请先调用 switch_surface 切换目标表面")
        p = a.parsed_payload(WorldContextSwitchDistrictParams)
        if a.district and p.bus_id and a.district != p.bus_id:
            raise CommandError(
                f"world_context(action='switch_district') 请勿同时传入不同的 district={a.district!r} 与 params.bus_id={p.bus_id!r}"
            )
        bid = a.district or p.bus_id
        if not bid:
            raise CommandError("world_context(action='switch_district') 需要指定 district")
        return rt.switch_district(str(bid))
    if a.action == "init_bus":
        if a.surface is not None:
            raise CommandError("world_context(action='init_bus') 不接受 surface 参数，请先调用 switch_surface 切换目标表面")
        if a.district is not None:
            raise CommandError("world_context(action='init_bus') 不接受 district 参数（新建其他领地请用 action='create_district'）")
        p = a.parsed_payload(WorldContextInitBusParams)
        return rt.init_main_bus(
            origin_x=p.origin_x,
            origin_y=p.origin_y,
            initial_lanes=p.initial_lanes,
            supply=p.supply,
            belt=p.belt,
        )
    raise CommandError(f"不支持的上下文动作：{a.action}")


def _handle_calc_ratio(rt: FactoryRuntime, a: CalcRatioArgs) -> Any:
    return rt.calculate_production(
        a.product,
        a.rate,
        machine_tier=a.machine_tier,
        belt_tier=a.belt_tier,
        modules=a.modules,
        beacons=a.beacons,
    )


def _handle_plan_factory(rt: FactoryRuntime, a: PlanFactoryArgs) -> Any:
    g = a.goal_type
    if g == "production":
        p = a.parsed_payload(PlanProductionSpec)
        _guard_duplicate_plan(rt, p.product, allow_duplicate=p.allow_duplicate)
        return rt.plan_production(
            product=p.product,
            rate=p.rate,
            reuse=p.reuse,
            labs=p.labs,
            mine=p.mine,
            modules=p.modules,
            measure=p.measure,
            power=p.power,
            beacons=p.beacons,
            furnace=p.furnace,
            oil_source=p.oil_source,
            solid_fuel=p.solid_fuel,
        )
    if g == "research":
        p = a.parsed_payload(PlanResearchSpec)
        return rt.plan_research(
            tech=p.tech,
            labs=p.labs,
            reuse=p.reuse,
            mine=p.mine,
            measure=p.measure,
            power=p.power,
        )
    if g == "nuclear":
        p = a.parsed_payload(PlanNuclearSpec)
        return rt.plan_nuclear(
            target_mw=p.target_mw,
            reuse=p.reuse,
            mine=p.mine,
            measure=p.measure,
            reprocess=p.reprocess,
            smart_fuel=p.smart_fuel,
        )
    if g == "mall":
        p = a.parsed_payload(PlanMallSpec)
        if p.tier == "bus_seed":
            return rt.build_seed_workshop()
        if p.tier == "bus":
            return rt.plan_bus_mall(items=p.items)
        return rt.plan_mall(
            tier=p.tier,
            items=p.items,
            cols=p.cols,
            include_feeder=p.include_feeder,
            logistic_target=p.logistic_target,
            construction_target=p.construction_target,
            build=p.build,
            build_mode=p.build_mode,
        )
    if g == "bot_cell":
        p = a.parsed_payload(PlanBotCellSpec)
        return rt.plan_bot_production(
            product=p.product,
            rate=p.rate,
            beacons=p.beacons,
            stock_limit=p.stock_limit,
            quality=p.quality,
            build=p.build,
            build_mode=p.build_mode,
        )
    if g == "quality_upcycle":
        p = a.parsed_payload(PlanQualityUpcycleSpec)
        return rt.plan_quality_upcycle(
            recipe=p.recipe,
            target_quality=p.target_quality,
            target_rate=p.target_rate,
            output_cap=p.output_cap,
            machine=p.machine,
            quality_module=p.quality_module,
            module_quality=p.module_quality,
            include_roboport=p.include_roboport,
            build=p.build,
            build_mode=p.build_mode,
        )
    if g == "smelting":
        p = a.parsed_payload(PlanSmeltingSpec)
        return rt.build_smelting_line(
            resource=p.resource,
            target_belts=p.target_belts,
            furnace_tier=p.furnace_tier,
            build_mode=p.build_mode,
            modules=p.modules,
            beacons=p.beacons,
        )
    if g == "module":
        p = a.parsed_payload(PlanModuleSpec)
        eff_rate = p.target_rate if p.target_rate is not None else (p.rate if p.rate is not None else 1.0)
        return rt.build_production_module(
            product=p.product,
            target_rate=eff_rate,
            machine_tier=p.machine_tier,
            belt_tier=p.belt_tier,
            build_mode=p.build_mode,
            modules=p.modules,
            beacons=p.beacons,
        )
    if g == "high_beacon":
        p = a.parsed_payload(PlanHighBeaconSpec)
        return rt.build_high_beacon_block(
            recipe=p.recipe,
            rate=p.rate,
            machines=p.machines,
            machine=p.machine,
            beacons_per_machine=p.beacons_per_machine,
            feeding=p.feeding,
            build=p.build,
            build_mode=p.build_mode,
        )
    if g == "molten_foundry":
        p = a.parsed_payload(PlanMoltenFoundrySpec)
        return rt.build_molten_foundry(
            product=p.product,
            rate=p.rate,
            mode=p.mode,
            source=p.source,
            beacons_per_machine=p.beacons_per_machine,
            feeding=p.feeding,
            build=p.build,
            build_mode=p.build_mode,
        )
    if g == "power":
        p = a.parsed_payload(PlanPowerSpec)
        return rt.build_power_block(
            target_mw=p.target_mw,
            build_mode=p.build_mode,
            kind=p.kind,
        )
    raise CommandError(f"不支持的建厂目标类型：{g}")


def _handle_plan_logistics(rt: FactoryRuntime, a: PlanLogisticsArgs) -> Any:
    k = a.kind
    if k == "mining":
        p = a.parsed_payload(LogisticsMiningSpec)
        return rt.build_mining(
            items=p.items,
            rate=p.rate,
            x=p.x,
            y=p.y,
            direction=p.direction,
            build_mode=p.build_mode,
        )
    if k == "check_mines":
        p = a.parsed_payload(LogisticsCheckMinesSpec)
        return rt.check_mines(repair=p.repair, build_mode=p.build_mode)
    if k == "power_link":
        p = a.parsed_payload(LogisticsPowerLinkSpec)
        return rt.link_power_grids(build_mode=p.build_mode, max_gap=p.max_gap, dry_run=p.dry_run)
    if k == "supply_ports":
        p = a.parsed_payload(LogisticsSupplyPortsSpec)
        return rt.supply_plan_ports(p.plan_id, build_mode=p.build_mode, run=p.run)
    if k == "rail_direct":
        p = a.parsed_payload(LogisticsRailDirectSpec)
        return rt.build_rail_supply(
            resource=p.resource,
            rate=p.rate,
            max_radius=p.max_radius,
            wagons=p.wagons,
            min_dist=p.min_dist,
            build_mode=p.build_mode,
            elevated=p.elevated,
            allow_foundation=p.allow_foundation,
            signals=p.signals,
        )
    if k == "rail_station":
        p = a.parsed_payload(LogisticsRailStationSpec)
        return rt.build_rail_network_station(
            kind=p.kind,
            item=p.item,
            x=p.x,
            y=p.y,
            wagons=p.wagons,
            max_trains=p.max_trains,
            fuel_item=p.fuel_item,
            station_name=p.station_name,
            build_mode=p.build_mode,
        )
    if k == "rail_segment":
        p = a.parsed_payload(LogisticsRailSegmentSpec)
        return rt.build_rail_network_segment(
            kind=p.kind,
            x=p.x,
            y=p.y,
            length=p.length,
            direction=p.direction,
            build_mode=p.build_mode,
        )
    if k == "rail_dispatch":
        p = a.parsed_payload(LogisticsRailDispatchSpec)
        return rt.dispatch_network_train(
            item=p.item,
            count=p.count,
            wagons=p.wagons,
            fuel_item=p.fuel_item,
            fuel_threshold=p.fuel_threshold,
            enable_refuel_interrupt=p.enable_refuel_interrupt,
            build_mode=p.build_mode,
        )
    if k == "robonet":
        p = a.parsed_payload(LogisticsRobonetSpec)
        if p.area is not None:
            x0, y0, x1, y1 = p.area
        else:
            assert p.x0 is not None and p.y0 is not None and p.x1 is not None and p.y1 is not None
            x0, y0, x1, y1 = p.x0, p.y0, p.x1, p.y1
        return rt.build_robonet_grid(
            x0, y0, x1, y1,
            spacing=p.spacing,
            charging_cluster=p.charging_cluster,
            storage_chests=p.storage_chests,
            include_feeder=p.include_feeder,
            logistic_target=p.logistic_target,
            construction_target=p.construction_target,
            build_mode=p.build_mode,
        )
    if k == "trains_status":
        return rt.trains_status()
    if k == "rail_network_status":
        p = a.parsed_payload(LogisticsRailNetworkStatusSpec)
        return rt.rail_network_status(low_fuel_threshold=p.low_fuel_threshold)
    raise CommandError(f"不支持的物流类型：{k}")


def _handle_plan_terrain(rt: FactoryRuntime, a: PlanTerrainArgs) -> Any:
    x0, y0, x1, y1 = a.area
    return rt.pave_terrain(x0, y0, x1, y1, tile_item=a.tile_item, build_mode=a.build_mode)


def _handle_plan_defense(rt: FactoryRuntime, a: PlanDefenseArgs) -> Any:
    if a.action == "plan":
        p = a.parsed_payload(DefensePlanSpec)
        return rt.plan_defense(
            threat_radius=p.threat_radius,
            spacing=p.spacing,
            ammo=p.ammo,
            walls=p.walls,
            turret=p.turret,
            wall_layers=p.wall_layers,
            gates=p.gates,
            radar=p.radar,
            flamethrower=p.flamethrower,
            dedupe=p.dedupe,
            artillery=p.artillery,
            mode=p.mode,
            allow_explosive=p.allow_explosive,
        )
    if a.action == "demolisher_killbox":
        p = a.parsed_payload(DefenseDemolisherKillboxSpec)
        return rt.plan_demolisher_killbox(
            target_x=p.target_x,
            target_y=p.target_y,
            tier=p.tier,
            count=p.count,
        )
    if a.action == "status":
        p = a.parsed_payload(DefenseStatusSpec)
        return rt.defense_status(low=p.low)
    if a.action == "resupply":
        p = a.parsed_payload(DefenseResupplySpec)
        return rt.resupply_turrets(
            min_ammo=p.min_ammo,
            fill=p.fill,
            build_mode=p.build_mode,
            item=p.item,
            rebuild=p.rebuild,
            repair=p.repair,
            upgrade_ammo=p.upgrade_ammo,
        )
    if a.action == "repair":
        p = a.parsed_payload(DefenseRepairSpec)
        return rt.repair_defense(build_mode=p.build_mode, all_entities=p.all_entities)
    if a.action == "maintain":
        p = a.parsed_payload(DefenseMaintainSpec)
        return rt.maintain_defense(
            min_ammo=p.min_ammo,
            fill=p.fill,
            build_mode=p.build_mode,
            item=p.item,
            rebuild=p.rebuild,
            repair=p.repair,
            upgrade_ammo=p.upgrade_ammo,
        )
    raise CommandError(f"不支持的防御动作：{a.action}")


def _handle_evolve_factory(rt: FactoryRuntime, a: EvolveFactoryArgs) -> Any:
    act = a.action
    if act == "upgrade_research":
        p = a.parsed_payload(EvolveUpgradeResearchSpec)
        return rt.upgrade_research(apply=p.apply)
    if act == "plan_upgrade":
        p = a.parsed_payload(EvolvePlanUpgradeSpec)
        return rt.plan_upgrade(kinds=p.kinds)
    if act == "upgrade_factory":
        p = a.parsed_payload(EvolveUpgradeFactorySpec)
        return rt.upgrade_factory(kinds=p.kinds, build_mode=p.build_mode)
    if act == "plan_modules":
        p = a.parsed_payload(EvolvePlanModulesSpec)
        return rt.plan_modules(
            policy=p.policy,
            recipes=p.recipes,
            samples=p.samples,
            interval_s=p.interval_s,
        )
    if act == "fill_modules":
        p = a.parsed_payload(EvolveFillModulesSpec)
        return rt.fill_modules(
            policy=p.policy,
            recipes=p.recipes,
            build_mode=p.build_mode,
            samples=p.samples,
            interval_s=p.interval_s,
        )
    if act == "plan_beacons":
        p = a.parsed_payload(EvolvePlanBeaconsSpec)
        return rt.plan_beacons(
            recipes=p.recipes,
            max_beacons=p.max_beacons,
            power=p.power,
        )
    if act == "add_beacons":
        p = a.parsed_payload(EvolveAddBeaconsSpec)
        return rt.add_beacons(
            recipes=p.recipes,
            build_mode=p.build_mode,
            max_beacons=p.max_beacons,
            power=p.power,
        )
    if act == "add_gas_sink":
        p = a.parsed_payload(EvolveModuleRetrofitSpec)
        return rt.add_gas_sink(module_id=p.module_id, build_mode=p.build_mode, apply=p.apply)
    if act == "add_meters":
        p = a.parsed_payload(EvolveModuleRetrofitSpec)
        return rt.add_meters(module_id=p.module_id, build_mode=p.build_mode, apply=p.apply)
    raise CommandError(f"不支持的演进动作：{act}")


def _handle_space_ops(rt: FactoryRuntime, a: SpaceOpsArgs) -> Any:
    act = a.action
    if act == "plan_platform":
        p = a.parsed_payload(SpacePlanPlatformSpec)
        return rt.plan_platform(
            layout=p.layout,
            horizon_s=p.horizon_s,
            robots=p.robots,
            reuse=p.reuse,
            mine=p.mine,
            measure=p.measure,
            power=p.power,
        )
    if act == "launch_platform":
        p = a.parsed_payload(SpaceLaunchPlatformSpec)
        return rt.launch_platform(
            name=p.name,
            layout=p.layout,
            planet=p.planet,
            build_mode=p.build_mode,
        )
    if act == "status":
        p = a.parsed_payload(SpacePlatformStatusSpec)
        return rt.platform_status(name=p.name)
    if act == "set_schedule":
        p = a.parsed_payload(SpaceSetScheduleSpec)
        return rt.set_platform_schedule(
            name=p.name,
            schedule=[rec.model_dump(exclude_none=True) for rec in p.schedule],
            paused=p.paused,
        )
    if act == "setup_route":
        p = a.parsed_payload(SpaceSetupRouteSpec)
        return rt.setup_interplanetary_route(
            name=p.name,
            from_planet=p.from_planet,
            to_planet=p.to_planet,
            items=p.items,
            layout_hint=p.layout_hint,
            wait_ticks=p.wait_ticks,
            paused=p.paused,
        )
    if act == "quotas":
        return rt.quotas()
    if act == "quota_add":
        p = a.parsed_payload(SpaceQuotaAddSpec)
        return rt.quota_add(module_id=p.module_id, n=p.n)
    raise CommandError(f"不支持的太空动作：{act}")


def _handle_execute_plan(rt: FactoryRuntime, a: ExecutePlanArgs) -> Any:
    p = a.parsed_payload()
    if isinstance(p, ExecuteGhostStatusOptions):
        if a.plan_id and p.plan_id and a.plan_id != p.plan_id:
            raise CommandError(
                f"execute_plan(options.action='ghost_status') 请勿同时传入不同的 plan_id={a.plan_id!r} 与 options.plan_id={p.plan_id!r}"
            )
        return rt.ghost_status(plan_id=a.plan_id or p.plan_id)
    if isinstance(p, ExecuteActivateTrainsOptions):
        if a.plan_id is not None:
            raise CommandError("execute_plan(options.action='activate_trains') 不接受顶层 plan_id 参数")
        return rt.activate_trains(build_mode=p.build_mode)
    if isinstance(p, ExecuteSetResearchOptions):
        if a.plan_id is not None:
            raise CommandError("execute_plan(options.action='set_research') 不接受顶层 plan_id 参数")
        tech = p.tech_name or p.tech
        assert tech is not None
        return rt.set_research(tech, mode=p.mode)
    if isinstance(p, ExecuteFlushHooksOptions):
        if a.plan_id is not None:
            raise CommandError("execute_plan(options.action='flush_hooks') 不接受顶层 plan_id 参数")
        return rt.flush_hooks(on_event=p.on_event)
    if isinstance(p, ExecuteResumeJobsOptions):
        if a.plan_id is not None:
            raise CommandError("execute_plan(options.action='resume_jobs') 不接受顶层 plan_id 参数")
        return rt.resume_blocked_jobs(timeout_s=p.timeout_s, max_jobs=p.max_jobs)
    assert isinstance(p, ExecuteRunOptions)
    if a.plan_id and p.plan_id and a.plan_id != p.plan_id:
        raise CommandError(
            f"execute_plan(options.action='run') 请勿同时传入不同的 plan_id={a.plan_id!r} 与 options.plan_id={p.plan_id!r}"
        )
    pid = a.plan_id or p.plan_id
    if not pid:
        raise CommandError("execute_plan 需要提供 plan_id（或在 options 中指定 action）")
    return rt.execute_plan(
        str(pid),
        build_mode=p.build_mode,
        max_steps=p.max_steps,
        wait_character=p.wait_character,
        step_timeout_s=p.step_timeout_s,
    )


def _handle_bootstrap_starter(rt: FactoryRuntime, a: BootstrapStarterArgs) -> Any:
    if a.stage == "power":
        p = a.parsed_payload(BootstrapPowerOptions)
        return rt.bootstrap_base(stage="power", boilers=p.boilers)
    p = a.parsed_payload(BootstrapRedScienceOptions)
    return rt.bootstrap_base(
        stage="red_science",
        boilers=p.boilers,
        target_rate=p.target_rate,
        target_labs=p.target_labs,
        verify_tech=p.verify_tech,
    )


def _handle_manage_engineers(rt: FactoryRuntime, a: ManageEngineersArgs) -> Any:
    if a.action == "control_agent":
        p = a.parsed_payload(ManageEngineersControlAgentSpec)
        act = str(p.agent_action or p.action or "status")
        return rt.control_agent(act, params=p.params)
    if a.action == "status":
        p = a.parsed_payload(ManageEngineersStatusSpec)
        if p.surface is None:
            return rt.engineer_swarm_status()
        return rt.manage_engineers(action="status", surface=p.surface)
    if a.action == "configure":
        p = a.parsed_payload(ManageEngineersConfigureSpec)
        return rt.manage_engineers(
            action="configure",
            roster=[item.model_dump(exclude_none=True) for item in p.roster],
            surface=p.surface,
            replace=p.replace,
        )
    if a.action == "spawn":
        p = a.parsed_payload(ManageEngineersSpawnSpec)
        return rt.manage_engineers(
            action="spawn",
            roster=[item.model_dump(exclude_none=True) for item in p.roster] if p.roster is not None else None,
            count=p.count,
            role=p.role,
            task=p.task,
            zone=p.zone,
            area=p.area,
            surface=p.surface,
        )
    if a.action == "add":
        p = a.parsed_payload(ManageEngineersAddSpec)
        return rt.manage_engineers(
            action="add",
            agent_id=p.agent_id,
            role=p.role,
            task=p.task,
            zone=p.zone,
            area=p.area,
            surface=p.surface,
        )
    if a.action == "assign":
        p = a.parsed_payload(ManageEngineersAssignSpec)
        return rt.manage_engineers(
            action="assign",
            agent_id=p.agent_id,
            role=p.role,
            task=p.task,
            zone=p.zone,
            area=p.area,
            surface=p.surface,
            active=p.active,
        )
    if a.action == "remove":
        p = a.parsed_payload(ManageEngineersRemoveSpec)
        return rt.manage_engineers(
            action="remove",
            agent_id=p.agent_id,
            surface=p.surface,
        )
    raise CommandError(f"不支持的工程师动作：{a.action}")


def _handle_chat_player(rt: FactoryRuntime, a: ChatPlayerArgs) -> Any:
    return rt.send_game_chat(a.message)


def build_default_registry() -> ToolRegistry:
    """构建包含 14 个领域正交原语工具的唯一 ToolRegistry。"""
    reg = ToolRegistry()
    reg.register(ToolDef(
        name="world_observe",
        layer="L2/L3",
        description=(
            "全厂与行星观测（<=500 Token 仪表盘与多维查询）：scope 可选 "
            "dashboard/resources/audit/supply_points/map_tags/lane_spare/planet_status/hazard_status/surfaces/districts/capability；"
            "params 字段按 scope 白名单强校验（见 params schema）。"
        ),
        input_model=WorldObserveArgs,
        handler=_handle_world_observe,
    ))
    reg.register(ToolDef(
        name="world_events",
        layer="L2",
        description="拉取或查看合并防抖后的游戏事件队列（聊天、施工完成/缺料、受袭、研究完成、行星灾害等）。",
        input_model=WorldEventsArgs,
        handler=_handle_world_events,
    ))
    reg.register(ToolDef(
        name="world_context",
        layer="L3",
        description=(
            "多表面与固定边界领地上下文切换：action 可选 switch_surface / list_districts / "
            "create_district / switch_district / init_bus（surface/district 填顶层，扩展选项见 params schema）。"
        ),
        input_model=WorldContextArgs,
        handler=_handle_world_context,
    ))
    reg.register(ToolDef(
        name="calc_ratio",
        layer="L4",
        description="纯函数生产配比计算：每步机器数、原料速率、传送带占用、插件/插件塔效果与耗电（支持 2.1 1.5/√n 递减）。",
        input_model=CalcRatioArgs,
        handler=_handle_calc_ratio,
    ))
    reg.register(ToolDef(
        name="plan_factory",
        layer="L5",
        description=(
            "规划或构建生产/科研/核电/发电/商业街/Bot 单元/品质洗炼/熔铸/高密插件塔："
            "goal_type 可选 production/research/nuclear/mall/bot_cell/quality_upcycle/smelting/module/high_beacon/molten_foundry/power；"
            "spec 按 goal_type 白名单强校验（未知键立即报错，详见 spec schema）。"
        ),
        input_model=PlanFactoryArgs,
        handler=_handle_plan_factory,
    ))
    reg.register(ToolDef(
        name="plan_logistics",
        layer="L6",
        description=(
            "跨领地外部物流：kind 可选 mining/check_mines/power_link（接通断开的电网：缺电的孤立网拉杆接到有电源的网）/supply_ports（给计划里已建好却没人送料的原矿/煤口补采矿送料，坐标自动取）/rail_direct/rail_station/rail_segment/"
            "rail_dispatch/robonet/trains_status/rail_network_status（只读 SpatialRegistry 与 ExternalPort；"
            "spec 按 kind 白名单强校验，详见 spec schema）。"
        ),
        input_model=PlanLogisticsArgs,
        handler=_handle_plan_logistics,
    ))
    reg.register(ToolDef(
        name="plan_terrain",
        layer="L7",
        description="全星球地形铺平 area=[x0,y0,x1,y1]（Nauvis/Gleba 填海、Vulcanus/Fulgora foundation、Aquilo 两阶段 ice-platform+concrete 禁 stone-brick）。",
        input_model=PlanTerrainArgs,
        handler=_handle_plan_terrain,
    ))
    reg.register(ToolDef(
        name="plan_defense",
        layer="L7",
        description=(
            "全行星防御与灾害防护：action 可选 plan / demolisher_killbox / status / resupply / repair / maintain"
            "（自动适配 Nauvis/Gleba 禁墙/Fulgora 避雷/Aquilo 防冻/Vulcanus 杀伤阵/太空平台；spec 按 action 强校验）。"
        ),
        input_model=PlanDefenseArgs,
        handler=_handle_plan_defense,
    ))
    reg.register(ToolDef(
        name="evolve_factory",
        layer="L7",
        description=(
            "合同账本驱动的存量工厂演进事务：action 可选 upgrade_research / plan_upgrade / upgrade_factory / "
            "plan_modules / fill_modules / plan_beacons / add_beacons / add_gas_sink / add_meters"
            "（自动校验电网与限速器，严禁动玩家建筑；spec 按 action 强校验）。"
        ),
        input_model=EvolveFactoryArgs,
        handler=_handle_evolve_factory,
    ))
    reg.register(ToolDef(
        name="space_ops",
        layer="L5/L6",
        description=(
            "太空平台与跨星物流：action 可选 plan_platform / launch_platform / status / "
            "set_schedule / setup_route / quotas / quota_add（spec 按 action 白名单强校验）。"
        ),
        input_model=SpaceOpsArgs,
        handler=_handle_space_ops,
    ))
    reg.register(ToolDef(
        name="execute_plan",
        layer="L8",
        description=(
            "统一执行引擎：按 plan_id 推进计划（自动校验 Barrier 并触发 DeferredHook）；"
            "也可通过 options.action 执行 ghost_status / activate_trains / set_research / flush_hooks / resume_jobs（补料续建所有缺料卡住的角色施工任务）（options 按 action 强校验）。"
        ),
        input_model=ExecutePlanArgs,
        handler=_handle_execute_plan,
    ))
    reg.register(ToolDef(
        name="bootstrap_starter",
        layer="L8",
        description=(
            "独立 Phase-0 零开局燃烧自举（allow_cheats=false）：stage='power' 建热能煤圈与蒸汽电站通电；"
            "stage='red_science' 自建红瓶与实验室后一次性向 WorldStore 移交 starter 领地（options 按 stage 强校验）。"
        ),
        input_model=BootstrapStarterArgs,
        handler=_handle_bootstrap_starter,
    ))
    reg.register(ToolDef(
        name="manage_engineers",
        layer="L8",
        description=(
            "玩家显式授权的多 AI 虚拟工程师管理与单角色控制（严守 C5 玩家主权，绝不擅自自动生成）："
            "action 可选 status / configure / spawn / add / assign / remove / control_agent（spec 按 action 强校验）。"
        ),
        input_model=ManageEngineersArgs,
        handler=_handle_manage_engineers,
    ))
    reg.register(ToolDef(
        name="chat_player",
        layer="L0/L9",
        description="在游戏聊天框向玩家汇报进度、缺口、选址或请玩家确认（简洁 2~4 行中文）。",
        input_model=ChatPlayerArgs,
        handler=_handle_chat_player,
    ))
    return reg


DEFAULT_REGISTRY: ToolRegistry = build_default_registry()
