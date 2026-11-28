# Factorio AI Commander — MIT 公理设计达标改造蓝图

> **定位**：面向《异星工厂 2.1》（原版 + Space Age）AI 指挥层的架构级重构蓝图。  
> **目标**：将 Python 指挥层从当前的「局部耦合 $9 \times 9$ 架构」彻底重构为**数学上严格下三角（Decoupled Design，满足公理一）且工具面与状态熵极低（满足公理二）**的纯净公理设计架构；同时冻结已验证严格下三角的 Lua Mod 端，并以自动化 pytest 架构守卫保证长期零退化。

---

## 0. 已对齐的核心架构决策（8 项共识）

| 维度 | 已拍板决策 |
|---|---|
| 1. 交付节奏 | 先完成本蓝图并确认，再按 Phase 1–6 分阶段落地代码 |
| 2. 兼容性底线 | 追求最纯粹的公理设计架构：允许破坏性重构内部持久化 JSON 与工具分层，不背历史兼容包袱 |
| 3. 核心状态与分层 | 废弃 `Commander` 9-Mixin 上帝对象与 6 个分散 JSON；建立单一事实源 `WorldStore` + 严格单向分层 DAG（0 循环依赖） |
| 4. 空间解耦机制 | `SpatialRegistry` + 固定边界领地/端口租约制（`District` & `Port`）；外部物流与防线只读空间表与端口，完全不感知总线内部 |
| 5. 产能与演进解耦 | 合同账本制（`FlowLedger` + `PowerLedger`）；保留原地升级/插件/塔，但必须走账本事务前置校验电网并自动同步限速合同 |
| 6. 执行模式与开荒边界 | `CapabilityProfile` 下沉至底层感知层消除模式逆向渗漏；`ExecutionEngine` 统一栅栏与事件钩子；零开局燃烧自举独立为 Phase-0 引导器一次性移交 |
| 7. Agent 工具面（公理二） | 65+ 扁平/分散工具收敛为 **14 个领域正交原语工具**，由唯一 `ToolRegistry` 同源生成 `mcp_server` 与 `agent_loop` |
| 8. 改造边界与防退化 | 冻结 Lua Mod 主架构（10 个 `.lua` 文件已验证严格下三角）；在 `pytest` 引入 4 类强制架构公理守卫测试 |

---

## 1. 重构后的严格下三角设计矩阵 $[A^*]$（公理一证明）

### 1.1 全局设计约束（Constraints, Cs）

所有层级必须共同遵守以下全局约束（区别于 $FR$）：
- **$C_1$ 安全零破坏**：绝不拆除/覆盖玩家实体，强制 `human_margin >= 2` 格，严格避让 `[NO_AI]`。
- **$C_2$ 联机确定性**：Lua 端所有状态存于 `storage`，无 `math.random` / `game.player`。
- **$C_3$ 默认零作弊与成就保护**：默认 `allow_cheats=false`、`/fai` 通道不禁用成就。
- **$C_4$ 引擎物理铁律**：管网段外包框 $\le 320$ 格、单星单着陆台、Aquilo 禁石砖且必供热、Gleba 防线禁墙。
- **$C_5$ 多工程师主权**：虚拟工程师数量与职责必须由玩家显式授权，绝不静默自增。
- **$C_6$ LLM 上下文预算**：仪表盘 $\le 500$ Token，写状态事务串行锁保护。

### 1.2 重排后的 10 层严格下三角 FR–DP 映射（L0–L9）

通过**引入独立基础契约层（`WorldStore`、`CapabilityProfile`、`SpatialRegistry`）**并将原本交织在高层里的空间/产能/能力依赖下沉为单向底座，系统重排为 10 层（$L_0 \sim L_9$）：

| 层级 | 功能需求（$FR$） | 设计参数（$DP$） | Python 目标包 |
|---|---|---|---|
| **$L_0$** | 配置加载、CLI 运维与可靠双向通信 | `Config` + `CLI` + `RconBridge`（+ 冻结的 Lua Mod） | `server/core/`（`config`, `rcon_client`, `cli`） |
| **$L_1$** | 静态与实时游戏规则、行星物理与科技树真值 | `SurfaceProfile` + `GameData` + `TechTree` | `server/rules/`（`surface_ctx`, `gamedata`, `tech`） |
| **$L_2$** | 实时世界感知、能力档案生成、事件监听与低 Token 压缩 | `PerceptionEngine` + `CapabilityProfile` + `EventWatcher` + `DashboardCompressor` | `server/perception/`（`scanner`, `capability`, `watcher`, `compressor`） |
| **$L_3$** | 单一事实源世界账本（空间租约、流率合同、电网预算、资产与任务） | `WorldStore`（`SpatialRegistry` + `FlowLedger` + `PowerLedger` + `AssetLedger` + `SwarmLedger`） | `server/world/`（`store`, `spatial`, `flow`, `power`, `assets`, `swarm_state`） |
| **$L_4$** | 纯函数布局几何与路径求解（不读写游戏、不碰状态） | `Templates` + `BeltRouter` + `PipeRouter` + `RailRouter` + `Solver` | `server/geometry/`（`solver`, `templates/*`, `routers/*`） |
| **$L_5$** | 领地规划与内部编译（将目标编译为固定边界 `District` 蓝图与合同） | `DistrictPlanner` + `BusCompiler` + `BotMallCompiler` + `QualityCompiler` + `PlatformCompiler` | `server/planning/`（`production`, `bus_district`, `bot_district`, `quality`, `platform`, `nuclear`, `research`） |
| **$L_6$** | 跨领地外部物流与能源连线（只读 `SpatialRegistry` 与 `Port`） | `MiningLogistics` + `FluidLogistics` + `RailLogistics`（专线+RHD 双轨）+ `RoboLogistics` + `InterplanetaryLogistics` | `server/logistics/`（`mining`, `fluid`, `rail_direct`, `rail_network`, `robonet`, `interplanetary`） |
| **$L_7$** | 存量演进事务与全行星防御/灾害运维 | `EvolutionService`（升级/插件/插件塔/余气/限速事务）+ `DefenseService`（防线/避雷/防冻/杀伤阵/运维） | `server/operations/`（`evolution`, `defense`, `terrain_ops`） |
| **$L_8$** | 统一施工执行引擎、多工程师派单与独立 Phase-0 燃烧自举 | `ExecutionEngine`（`ExecUnit` + `Barrier` + `DeferredHook`）+ `SwarmDispatcher` + `BurnerBootstrap`（Phase-0） | `server/execution/`（`engine`, `hooks`, `swarm`, `bootstrap`） |
| **$L_9$** | 单一事实源工具面、MCP 协议服务与常驻自然语言 Agent 循环 | `ToolRegistry`（14 正交原语工具）+ `MCPServer` + `AgentLoop` | `server/interface/`（`registry`, `tools`, `mcp_server`, `agent_loop`） |

### 1.3 目标设计矩阵 $[A^*]$（严格下三角验证）

$$
\begin{Bmatrix}
FR_0 \\ FR_1 \\ FR_2 \\ FR_3 \\ FR_4 \\ FR_5 \\ FR_6 \\ FR_7 \\ FR_8 \\ FR_9
\end{Bmatrix}
=
\begin{bmatrix}
\mathbf{X} & 0 & 0 & 0 & 0 & 0 & 0 & 0 & 0 & 0 \\
x & \mathbf{X} & 0 & 0 & 0 & 0 & 0 & 0 & 0 & 0 \\
x & x & \mathbf{X} & 0 & 0 & 0 & 0 & 0 & 0 & 0 \\
0 & x & x & \mathbf{X} & 0 & 0 & 0 & 0 & 0 & 0 \\
0 & x & x & 0 & \mathbf{X} & 0 & 0 & 0 & 0 & 0 \\
0 & x & x & x & x & \mathbf{X} & 0 & 0 & 0 & 0 \\
0 & x & x & x & x & x & \mathbf{X} & 0 & 0 & 0 \\
0 & x & x & x & x & 0 & x & \mathbf{X} & 0 & 0 \\
x & x & x & x & 0 & x & x & x & \mathbf{X} & 0 \\
x & x & x & x & 0 & x & x & x & x & \mathbf{X}
\end{bmatrix}
\begin{Bmatrix}
DP_0 \\ DP_1 \\ DP_2 \\ DP_3 \\ DP_4 \\ DP_5 \\ DP_6 \\ DP_7 \\ DP_8 \\ DP_9
\end{Bmatrix}
$$

> **核心证明**：上三角元素 **$A^*_{ij} = 0\ (\forall j > i)$**，矩阵严格下三角！

### 1.4 原有 7 处上三角耦合点是如何被彻底清零的？

| 原耦合点 | 原根因 | 新架构清零机制 |
|---|---|---|
| 原 $A_{3,4}$ 规划 $\leftrightarrow$ 模板/总线 | 规划器边算边试探无限东延总线 | $L_4$ 几何模板纯函数化（无状态）；$L_5$ 规划器单向调用 $L_4$ 测尺寸后，向 $L_3$ `SpatialRegistry` 一次性租下固定矩形 `District` |
| 原 $A_{4,5}$ 总线 $\leftrightarrow$ 矿带/管道 | 外部物流往总线里打穿越孔（`CrossRec`），总线靠 `slot_reserve` 猜矿带 | $L_5$ 先租固定边界 `District` 并导出 `Port` 到 $L_3$；$L_6$ 只读 $L_3$ 的矩形禁区与 `Port`，严禁侵入已有领地，需跨区时只走 $L_3$ 预留的公共走廊 |
| 原 $A_{3,6}, A_{4,6}$ 规划/模板 $\leftrightarrow$ 施工模式 | `character` 模式特判渗透进规划器与模板 | 执行能力抽象为不可变 `CapabilityProfile` 沉入 $L_2$；$L_4/L_5$ 只读 $L_2$ 能力档案；燃烧开荒独立为 $L_8$ 的 Phase-0 状态机，通电后一次性移交 $L_3$ |
| 原 $A_{5,6}$ 铁路 $\leftrightarrow$ 延迟投放机车 | `ghost`/`character` 模式需手工二段 `activate_trains` | $L_6$ 产出的 `ExecPlan` 携带声明式 `DeferredHook(on="station_built", action="spawn_train")`，由 $L_8$ `ExecutionEngine` 监听完工后自动闭环 |
| 原 $A_{3,7}, A_{4,7}$ 规划/总线 $\leftrightarrow$ 升级/插件 | 升级打破原有供需和电网，上游抢光下游料 | $L_7$ `EvolutionService` 仅产出 `EvolutionProposal`，先经 $L_3$ `PowerLedger`（不足前置补电）与 `FlowLedger` 事务校验，再连同限速器重调打包交由 $L_8$ 原子执行 |
| 原 `Commander` $\leftrightarrow$ 8 子模块循环 import | 子模块持有完整 `Commander` 实例互调 | 彻底移除 `Commander` 多重继承；所有层仅按 $L_k \to L_{<k}$ 单向依赖，由 `pytest` AST 守卫强制零违规 |
| 原 `agent_loop` 与 `mcp_server` 工具漂移 | 提示词手写工具名与装饰器注册分离 | $L_9$ 引入唯一 `ToolRegistry`，`mcp_server` 与 `agent_loop` 同源生成，单测强断言 100% 匹配 |

---

## 2. 系统分层依赖拓扑（Mermaid 单向 DAG）

```mermaid
flowchart TD
    L9["L9 interface: ToolRegistry / MCPServer / AgentLoop"]
    L8["L8 execution: ExecutionEngine / SwarmDispatcher / BurnerBootstrap"]
    L7["L7 operations: EvolutionService / DefenseService / TerrainOps"]
    L6["L6 logistics: Mining / Fluid / RailDirect / RailNetwork / Robonet / Interplanetary"]
    L5["L5 planning: DistrictPlanner / Bus / BotMall / Quality / Platform / Nuclear"]
    L4["L4 geometry: Pure Solver / Templates / Belt-Pipe-Rail Routers"]
    L3["L3 world: WorldStore (Spatial / Flow / Power / Asset / Swarm)"]
    L2["L2 perception: Scanner / CapabilityProfile / EventWatcher / Dashboard"]
    L1["L1 rules: SurfaceProfile / GameData / TechTree"]
    L0["L0 core: Config / CLI / RconBridge + Frozen Lua Mod"]

    L9 --> L8
    L9 --> L7
    L9 --> L6
    L9 --> L5
    L9 --> L3
    L9 --> L2
    L8 --> L7
    L8 --> L6
    L8 --> L5
    L8 --> L3
    L8 --> L0
    L7 --> L6
    L7 --> L4
    L7 --> L3
    L6 --> L5
    L6 --> L4
    L6 --> L3
    L5 --> L4
    L5 --> L3
    L4 --> L2
    L4 --> L1
    L3 --> L2
    L3 --> L1
    L2 --> L1
    L2 --> L0
    L1 --> L0
```

> **绝对铁律**：箭头**永远只向下指**。特别注意 **$L_4$（纯几何与求解层）不依赖 $L_3$（世界持久化账本）与 $L_0$（网络 RCON）**——任何模板和寻路算法都是纯确定性函数，可脱离游戏毫秒级单测。

---

## 3. 五大核心接口契约与数据模型

### 3.1 契约一：`WorldStore` 单一事实源（$L_3$）

废弃原先散落的 6 个 JSON 文件（`base_state.json`、`plans.json`、`supply.json`、`rail_supply.json`、`rail_network.json`、`engineer_swarm.json`），每个行星/平台表面统一落盘为单一原子快照：

```text
<state_root>/worlds/<surface>.world.json
```

```python
class WorldSnapshot(BaseModel):
    schema_version: int = 2
    surface: str
    planet: str
    spatial: SpatialRegistryState      # 所有领地、通道走廊、硬占用框、对外端口
    flow: FlowLedgerState              # 模块合同产率、车道/管网供给与消费账本、定额状态
    power: PowerLedgerState            # 发电装机、满载峰值负载、按电网 ID 聚合的裕度
    assets: AssetLedgerState           # AI 实体归属表、当前档位、插件与限速器配置
    plans: dict[str, PlanRecord]       # 计划与执行进度（含 Pending DeferredHooks）
    swarm: SwarmLedgerState            # 玩家显式授权的多虚拟工程师档案与占锁记录
```

**事务写入法则**：
- 所有 $L_5 \sim L_8$ 服务**只读 `WorldSnapshot` 不可变视图**；
- 唯一变更入口是 `WorldStore.commit(tx: WorldTransaction)`，在落盘前原子运行 4 项不变式断言：
  1. `spatial.assert_no_overlap()`（新领地/实体零碰撞且满足 `human_margin`）
  2. `flow.assert_contracts_balanced()`（无未经限速隔离的超契约截料）
  3. `power.assert_margin_ok()`（含新增/升级负载后的满载需求 $\le 95\%$ 装机，或计划中已前置补电步）
  4. `assets.assert_ai_ownership_only()`（变更目标不含任何玩家建筑）

### 3.2 契约二：`SpatialRegistry` + 领地/端口租约制（$L_3$）

彻底终结「总线无限东延 + 矿带事后穿孔 + 临时 `slot_height_reserve` 猜禁区」：

```python
class Box(BaseModel):
    x0: int; y0: int; x1: int; y1: int

class ExternalPort(BaseModel):
    port_id: str                       # 例如 "dist:bus-1:in:iron-ore:0"
    district_id: str
    kind: Literal["belt", "fluid", "rail", "power", "roboport"]
    direction: Literal["N", "S", "E", "W"]
    flow: Literal["in", "out", "bi"]
    resource: str                      # 物品/流体名或 "power" / "logistic"
    rate: float                        # 合同速率（/s 或 MW）
    tile: tuple[int, int]              # 紧邻领地边界外侧的标准接驳格
    edge: Literal["N", "S", "E", "W"]  # 位于领地哪一条外边

class DistrictLease(BaseModel):
    district_id: str                   # 例如 "bus-main", "mall-1", "refinery-1", "quality-1"
    kind: Literal["bus", "bot_cell", "mall", "quality", "power", "refinery", "nuclear", "rail_yard", "defense", "starter"]
    bounds: Box                        # 申请时即锁定的固定外包边界，内部模块绝不越界
    ports: list[ExternalPort]          # 唯一对外契约：外部物流只连这些端口
    allow_internal_traversal: bool = False  # 默认禁止任何外部管线/矿带穿越领地

class CorridorLease(BaseModel):
    corridor_id: str
    kind: Literal["rail_trunk", "belt_trunk", "pipe_trunk", "power_trunk"]
    boxes: list[Box]
```

**解耦效果**：
- 一个总线领地（如默认 `240×96`）规划时即向 `SpatialRegistry` 租下整块 `bounds`；总线快满时由 $L_5$ 自动申请第二块 `District`（如 `bus-2`），用 $L_6$ 的干线铁路/传送带连接两块 `District` 的 `ExternalPort`；
- $L_6$ 的矿带、管道、铁路与 $L_7$ 的防线**完全不需要 `import bus_manager`**，只需要调用：
  - `spatial.query_obstacles(search_box, ignore_corridors=...)`
  - `spatial.get_unconnected_ports(kind="belt", flow="in")`

### 3.3 契约三：`CapabilityProfile` 下沉至 $L_2$

在规划和模板生成之前，由 $L_2$ 综合「配置 `build_mode` + 实时科技树 + 行星档案 + 在线角色状态」一次性生成不可变能力档案：

```python
class CapabilityProfile(BaseModel, frozen=True):
    surface: str
    planet: str
    build_mode: Literal["ghost", "character", "instant"]
    # 供 L4/L5 纯函数消费的能力标志（绝不让 L4/L5 直接写 if build_mode == ...）
    can_use_underground_belt: bool
    can_use_circuit_meters: bool
    can_use_construction_bots: bool
    can_spawn_rolling_stock_directly: bool
    requires_walkable_corridor: bool       # character 模式为 True，模板自动保证无自锁死角
    requires_step_sync_barrier: bool       # character / ghost 模式为 True
    requires_manual_power_kickstart: bool  # 非 instant 模式为 True
    allow_walls: bool                      # Gleba 自动 False
    requires_thermal_piping: bool          # Aquilo 自动 True
    requires_lightning_protection: bool    # Fulgora 自动 True
```

### 3.4 契约四：`FlowLedger` + `PowerLedger` 合同演进事务（$L_3$ & $L_7$）

```python
class FlowContract(BaseModel):
    contract_id: str
    producer_module: str
    consumer_target: str               # 具体模块 ID、"bus_public" 或 "depot_quota"
    item: str
    contract_rate: float               # 合同承诺速率（含出口限速器设定值）
    machine_capacity: float            # 机器理论满速（随档位/插件/塔更新）
    meter_enforced: bool               # 若 machine_capacity > 1.15 * contract_rate 且支持电路则强制 True
    quota_limit: int | None = None     # 定额放行上限（太空平台补给站）

class EvolutionProposal(BaseModel):
    proposal_id: str
    kind: Literal["upgrade_tier", "install_modules", "add_beacons", "add_gas_sink", "sync_meters"]
    target_modules: list[str]
    delta_power_mw: float
    prerequisite_power_plan: list[ExecUnit]   # 若超出 PowerLedger 95%，自动前置补电步
    contract_updates: list[FlowContract]      # 同步更新的流率合同
    meter_recalibrations: list[ExecUnit]      # 自动附带的限速器补装/改参步骤
    entity_ops: list[ExecUnit]                # 原地替换/插件代理施工单元
```

### 3.5 契约五：`ExecutionEngine` 与独立 Phase-0 `BurnerBootstrap`（$L_8$）

- **`ExecutionEngine` 统一执行模型**：
  - 所有 $L_5/L_6/L_7$ 产出的计划统一编译为有序的 `ExecUnit` 列表（类型：`research` / `terraform` / `build_entities` / `deconstruct_ai` / `agent_task` / `platform_op`）；
  - 每个 `ExecUnit` 可声明 `barrier: bool`（等待虚影/角色落成）、`assigned_role: Role | None`（若玩家启用多工程师集群，自动交由 `SwarmDispatcher` 按职能加锁派单，绝不偷偷建新角色）、以及 `on_complete_hooks: list[DeferredHook]`（例如铁路站台落成自动触发 `spawn_train_and_schedule`，平台枢纽落成自动触发 `draw_platform_ghosts`）。
- **独立 Phase-0 `BurnerBootstrap`**：
  - 仅在 `WorldStore` 判定处于「零电网且无自动化产线」的冷启动期运行；
  - 内部自闭环完成热能挖煤圈 → 石炉冶炼 → 蒸汽电站通电 → 手喂红瓶解锁 `automation`/`logistics`/`electric-mining-drill`；
  - 结束时提交一笔标准 `WorldTransaction`，将初始电站与开荒区登记为 `DistrictLease(kind="starter")` 写入 `WorldStore`，随后永久退出舞台，主规划器完全无需知晓燃烧时代规则。

### 3.6 契约六：后台施工任务与写操作串行（$L_9$，落实 $C_6$）

2026-11-27 实机：`execute_plan`、`resume_jobs`、`supply_ports` 等一次阻塞 5~15 分钟，期间玩家聊天全部排队。改为：

- **`TaskRunner`（`server/interface/tasks.py`，纯标准库）**：单工作线程串行队列。分类规则是纯函数 `is_read_only` / `is_long`：
  - 只读调用（观察、事件、配比、聊天、各类 status）：不排队、不持锁，可与后台施工并行；
  - 长施工：立即返回 `background_task` 任务号，进队列；
  - 后台忙时，其余写操作也进同一队列；后台空闲时，短写操作在调用线程执行（与工作线程互斥）。
  - 因此所有写状态事务严格串行（$C_6$）。同一工具 + 同参数重复提交时，返回已有任务号。
- **完成通知**：任务结束时由 $L_9$ 调用 $L_2$ `EventWatcher.push_local("task_done" | "task_failed", …)`，按聊天同等优先级立即唤醒守护进程，提示里带【后台任务结果】。
  - 依赖方向仍是 $L_9 \to L_2$ 单向，设计矩阵保持严格下三角。
  - 大模型中途 `world_events poll` 不会取走聊天和任务事件。
- **工具面不变**：仍是 14 个工具（公理二），只给 `world_events` 增加 `tasks` / `cancel_task` 两个动作。这两个动作在常驻 agent 的分发器里处理；MCP 单次调用仍是同步执行。
- **上下文**：每轮提示附【玩家最近的指令】【现有计划】【后台施工中】，防止告警轮遗忘目标。`plan_factory(production)` 遇到同产物已有计划时拒绝并指回旧计划（`allow_duplicate` 显式放行）。`control_agent` 只开放查询与少数管理动作，底层挖矿、手搓、搬运交给施工流程。
- **守卫**：
  - 静态：`tests/test_background_tasks.py` 断言 `tasks.py` 不依赖 `server` 包、分类表的工具名和分支值真实存在于 `ToolRegistry`；
  - 动态：同一文件里用真实多线程守护进程，断言后台施工期间玩家聊天照常得到回复，施工结束以事件唤醒模型。

### 3.7 契约七：车道头供料与总线建材街（$L_4$–$L_8$）

2026-11-27 对比实验：主总线满了溢出到新领地，绿瓶模块的铁、铜板车道是“西端外部来料”，却没人送料；后补的冶炼被排在东头下游槽位。总线车道一律往东流，板子流不到上游的取料口，绿瓶 0 产出。2026-11-28 用户要求：传送带、机械臂等建材不手搓，由产线造。

- **车道头供料（$L_8$ `ExecutionEngine.head_feed_target / place_head_feeder / link_to_lane_head`）**：
  - 找车道的依据是 $L_3$ `SpatialRegistry` 里尚未接通、`from_west` 的西端口，并且车道上已有取料口、取料口上游没有汇入口。
  - 找到时，冶炼建在那条总线西端外（复用 `place_detached`），出口用送料带接到车道头；接通后在账本里记为已接，同一车道不会补第二次。
  - 找不到时，仍放东头槽位。
  - 外放选址避开账本里已规划、游戏里还没建出来的格子（角色施工模式）。
  - 总线校验给外部口加模块编号前缀，几个外放模块同名的 `out` 不会互相“混入”。
- **跨领地接带（$L_8$ `ExecutionEngine.lane_sources / feed_starved_lanes`，由 `supply_ports` 触发）**：
  - 溢出到新领地时开出的西端车道，以前只写了“待 L6 跨领地物流接入”，没人送料。
  - 现在优先从别的领地同物品公用车道（非专用、非定额，账面有余量）的东端接过来：先沿源车道那一行直铺到源领地东边界（这几格本来就是该车道往东延要占的），出了领地再寻路接到车道头。
  - 接不上时返回原因，再用车道头补冶炼。
  - 已知取舍：源总线以后往东扩时，这段直铺带与扩出的车道同行同向，算作该车道的延长。
- **总线建材街（$L_4$ `build_depot(mall=True)` → $L_5$ `Planner.plan_depot(chest=…, mall=True)` → $L_8$ `plan_bus_mall` / `mall_stock`）**：
  - 复用补给站：各建材按小产率建整条产线，成品进限格铁箱；模块信息里记下“物品 → 成品箱坐标”。
  - 入口是 `plan_factory(goal_type="mall", spec={"tier": "bus"})`。工具面不变，仍是 14 个工具（公理二）。
  - 分两期（2026-11-28 用户定）：
    - 一期 `tier="bus_seed"` = **种子作坊**（`ZeroBootstrapper.build_workshop`）。
      - 在研究所/电站旁建箱子喂料的小作坊：铜线、齿轮、电路板、传送带、机械臂各一个工位（`build_starter_mall`）。
      - 不走总线，也不拉长带。只有作坊本身的 5 台组装机、10 个机械臂、10 个箱子需要手搓。
      - 它是后台长施工任务。
      - 原先的总线种子街要先从主总线接约 300 节带才有料，被用户否了。
    - 二期 `tier="bus"` 完整建材街，施工用料从作坊取。
    - `mall_stock` 汇总两类成品箱：作坊输出箱（自举状态 `mall_out_pos`）和各总线建材街。
    - 建材街一律用普通机械臂（规划上下文 `inserter_tier`）：产量低，用不着快速机械臂。
  - **喂作坊（`_tend_workshop`）**：取料等货时喂。
    - 把中间品从输出箱搬到下游工位，并按配方给工位补一批原料。
    - 只喂缺口物品那条链（`_workshop_chain`）。
    - 板子先从 AI 熔炉出口收（`_harvest_plates`，总线下游堵着时出口堆满板子），再照料燃烧村。
    - 每轮喂完等 `WORKSHOP_WAIT_GAME_S`。
  - **跨领地接带选源（分身审查后补）**：
    - 先实测候选源领地的车道（`_real_lane_spare`）：没机器出料的按 0，测不了的按账面。
    - 西端还没人送料的车道不能当料源，防止新领地互相接成环。
    - 只认车道自己朝东的实体。
    - 直铺到领地边界那一段要经过的格子被占，就跳过这个源。
  - **车道头冶炼**：送料带没接上时，在模块信息里记下出口；下次补冶炼只对它重试接带，不放第二座（`retry_head_feeder`）。
  - **作坊优先（2026-11-28 用户定）**：
    - 施工建材默认全部来自种子作坊。作坊 11 个工位覆盖施工常用建材，Mod 的施工自动手搓在有作坊后关闭（`set_config auto_craft=false`）。
    - 建作坊这一次 `allow_hand`：成品箱里有的先拿，剩下的手搓。
    - 完整总线建材街（`tier="bus"`）只在玩家要求时用：
      - 单独开 400 格宽领地并在空总线上规划（防止计划被溢出拆成两半，实机 bus-4/bus-5 成品箱断开）；
      - 主电网余量够时，把自建电站换成末尾一步接主电网（`_prefer_grid_link`，电力步骤 `mode="link"`）；
      - 要先炸悬崖的选址换地方，最多 3 次（实机这张图三次都碰悬崖，未建成）。
  - **手动采矿**：在离进料口最近的总线领地里做，接电锚点用那条总线的杆子（`_nearest_bus_district`）。
    寻路避开附近未接料进料口的口外格和侧插位（`_port_keep_tiles` → `supply(keep_free=…)`）。
- **规划不吃假账（2026-11-28 绿瓶实机）**：
  - 车道实测时，账本里有产线、游戏里找不到出料机器，按 0 供给计（`lane_audit.lane_real`）。
  - 外部来料、测不了的车道，沿车道起点每 4 格采样带子上的货，10 个点全空也按 0 计（`PlanningCoordinator._lane_items`）。
  - 规划器因此会把冶炼和采矿一起规划进来，不再按账面以为有板子。
- **跨领地复用（`_remote_lane_supply`）**：
  - 别的领地公用车道上实测有余量的中间品和科技包进复用清单（板子除外，本地冶炼更划算），规划成西端外部来料车道，建好后由 `supply_ports` 接带。
  - 实机效果：研究“军事 2”只规划了 3 步（排研究、接入现有红瓶、4 台研究中心），不再自建红绿瓶产线。
- **作坊收板**：优先收出口堆满的熔炉（`HARVEST_MIN_STACK`），不跟正在供料的产线抢板子。
- **取料优先（$L_8$ `ZeroBootstrapper._acquire_and_craft`）**：
  - 游戏里已存在的成品箱，才算建材街建好了。
  - 建材街造的物品（包括手搓别的东西要用到的）一律从成品箱取；不够就等产线出货，最多 `MALL_WAIT_GAME_S` 游戏秒，再不够就报缺料，不手搓。
  - 建材街建成前照旧手搓（建材街自己的施工）。
- **守卫**：`tests/test_supply.py`（车道头供料、外放避让、建材街规划与成品箱定位），`tests/test_live_r1_fixes.py`（成品箱优先、等待后放弃不手搓、无建材街时手搓、`tier="bus"` 路由）。

---

## 4. 公理二（信息公理）达标设计：14 个正交领域原语工具

为彻底消除 65+ 扁平工具带来的大模型选错熵与提示词漂移，$L_9$ 引入唯一 **`ToolRegistry`**，同时生成 MCP stdio Schema 与 `agent_loop` 工具集，将全系统收敛为 **14 个领域正交、动词清晰的强类型工具**：

| # | 新原语工具 | 归属层 | 替代原旧工具（65+ → 14） |
|---|---|---|---|
| 1 | `world_observe(scope, params)` | $L_2/L_3$ | `get_factory_dashboard`, `scan_nearby_resources`, `audit_existing_factory`, `find_supply_points`, `read_map_tags`, `lane_spare`, `planet_status`, `hazard_status`, `list_surfaces` |
| 2 | `world_events(action="poll", max_events=30)` | $L_2$ | `poll_events` |
| 3 | `world_context(action, surface, district)` | $L_3$ | `switch_surface`, `list_buses`, `create_bus`, `switch_bus`, `init_main_bus` |
| 4 | `calc_ratio(product, rate, ...)` | $L_4$ | `calculate_production` |
| 5 | `plan_factory(goal_type, spec)` | $L_5$ | `plan_production`, `plan_research`, `plan_nuclear`, `plan_mall`, `plan_bot_production`, `plan_quality_upcycle`, `build_smelting_line`, `build_production_module`, `build_high_beacon_block`, `build_molten_foundry`, `build_power_block` |
| 6 | `plan_logistics(kind, spec)` | $L_6$ | `build_mining`, `check_mines`, `build_rail_supply`, `build_rail_network_station`, `build_rail_network_segment`, `dispatch_network_train`, `build_robonet_grid`, `trains_status`, `rail_network_status` |
| 7 | `plan_terrain(area, tile_item)` | $L_7$ | `pave_terrain` |
| 8 | `plan_defense(action, spec)` | $L_7$ | `plan_defense`, `plan_demolisher_killbox`, `defense_status`, `resupply_turrets`, `repair_defense`, `maintain_defense` |
| 9 | `evolve_factory(action, spec)` | $L_7$ | `upgrade_research`, `plan_upgrade`, `upgrade_factory`, `plan_modules`, `fill_modules`, `plan_beacons`, `add_beacons`, `add_gas_sink`, `add_meters` |
| 10 | `space_ops(action, spec)` | $L_5/L_6$ | `plan_platform`, `launch_platform`, `platform_status`, `set_platform_schedule`, `setup_interplanetary_route`, `quotas`, `quota_add` |
| 11 | `execute_plan(plan_id, options)` | $L_8$ | `execute_plan`, `ghost_status`, `activate_trains`, `set_research` |
| 12 | `bootstrap_starter(stage, options)` | $L_8$ | `bootstrap_base` |
| 13 | `manage_engineers(action, spec)` | $L_8$ | `control_agent`, `manage_engineers`, `engineer_swarm_status`（严格执行 $C_5$ 玩家主权守卫） |
| 14 | `chat_player(message)` | $L_0/L_9$ | `send_game_chat` |

**信息量（Entropy）收益**：
- 工具列表长度压缩 **78%**（65+ → 14），显著减少工具 Schema Token 占用与相似工具混淆；
- 每个工具的 `action` / `goal_type` 用 Pydantic 判别联合（Discriminated Union）强校验，错误参数即刻返回精确纠偏提示；
- `agent_loop.py` 与 `mcp_server.py` **禁止各自维护工具列表**，全部从 `ToolRegistry.all_tools()` 导出。

---

## 5. 自动化架构公理守卫测试（`tests/test_architecture_axioms.py`）

为保证项目在后续长期迭代中**永不退化出上三角耦合**，在 `pytest` 默认套件中加入 4 项强制门禁测试：

1. **守卫一：严格下三角分层 AST 检查（`test_strict_lower_triangular_imports`）**
   - 扫描 `server/` 下全部 `.py` 文件的 AST `import` / `import from` 语句；
   - 按 `LAYER_ORDER = {"core": 0, "rules": 1, "perception": 2, "world": 3, "geometry": 4, "planning": 5, "logistics": 6, "operations": 7, "execution": 8, "interface": 9}` 校验：
     - 严禁任何模块导入**高于自己层级**的包（`target_layer > source_layer` 直接失败）；
     - 严禁**同层循环导入**；
     - 特别硬约束：`geometry` 层不得导入 `world` 或 `core.rcon_client`（保证纯函数几何）。
2. **守卫二：Lua Mod DAG 守卫（`test_lua_mod_strict_dag`）**
   - 解析 `mod/factorio_ai_bridge/` 全部 `.lua` 的 `require(...)` 图，确保零循环依赖。
3. **守卫三：能力抽象零渗漏守卫（`test_no_build_mode_branching_in_planning_and_geometry`）**
   - 检查 `server/planning/` 与 `server/geometry/` 中禁止出现直接比较 `"character"` / `"ghost"` / `"instant"` 的分支，强制全部通过 `CapabilityProfile` 布尔属性决策。
4. **守卫四：单一事实源与提示词一致性守卫（`test_tool_registry_and_prompt_sync`）**
   - 断言 `mcp_server` 暴露的工具名集合 == `agent_loop` 加载的工具名集合 == `ToolRegistry` 集合；
   - 正则提取 `agent_loop.SYSTEM_PROMPT` 中提及的所有工具调用名，断言 **100% 存在于 `ToolRegistry`**；
   - 断言 `WorldStore.commit()` 对空间重叠、玩家实体越界、电网欠容、流率失衡 4 项不变式均能准确拦截。

---

## 6. 分阶段实施路线图（Phase 1 → Phase 6）

每一阶段均为可独立提交、独立跑通测试的完整里程碑：

| 阶段 | 核心交付 | 验收门禁（DoD） |
|---|---|---|
| **Phase 1：地基与公理守卫就位** | 建立 `core/`、`rules/`、`perception/`（含 `CapabilityProfile`）与 `tests/test_architecture_axioms.py`（先针对新包生效） | 底层全通过单测；`CapabilityProfile` 覆盖原版+SA 5 星与 3 种建造模式 |
| **Phase 2：`WorldStore` 单一事实源** | 实现 `server/world/`（`WorldStore` + `SpatialRegistry`/`District`/`Port` + `FlowLedger` + `PowerLedger` + `AssetLedger` + `SwarmLedger`）与原子不变式校验 | 空间零重叠、流率合同、电网裕度、AI 所有权 4 项不变式单测全绿 |
| **Phase 3：纯函数几何层迁移** | 将 `solver`、`templates/*`、三大 `router` 迁入 `server/geometry/`，拔除其中全部对 `Commander` 与 `build_mode` 的直接引用 | `geometry` 层零外部 I/O、零 `world`/`core` 依赖；原有原版 193/193 + SA 285/285 离线布局校验 100% 通过 |
| **Phase 4：规划、物流与运维单向重构** | 重构 `planning/`（领地编译器）、`logistics/`（只读 `SpatialRegistry` 与 `Port`）、`operations/`（`EvolutionProposal` 合同事务 + 全行星防御），彻底删除旧 `Commander` 9-Mixin | AST 分层守卫对 `L0–L7` 全面开启 0 违规；所有规划、采矿、流体、铁路、升级、插件、防线测试全绿 |
| **Phase 5：统一执行引擎与 Phase-0 自举** | 实现 `execution/engine.py`（`ExecUnit` + `Barrier` + `DeferredHook`）、迁移 `SwarmDispatcher` 与独立 `BurnerBootstrap` | `ghost`/`character`/`instant` 执行、自动列车激活、多工程师防抢单、燃烧自举移交测试全绿 |
| **Phase 6：14 工具 `ToolRegistry` 与文档刷新** | 上线 `interface/registry.py`，切换 `mcp_server` 与 `agent_loop` 同源生成；全库启用 4 项架构公理守卫；同步更新 `docs/AGENT_GUIDE.md` 与 `docs/USER_GUIDE.md` | 全库 `pytest` 100% 通过、4 项公理守卫全绿、旧散落代码清退完毕 |
