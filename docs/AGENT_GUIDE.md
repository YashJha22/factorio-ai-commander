# Factorio AI Commander — Agent 完整使用说明与部署安装指南

**简体中文** · [English](en/AGENT_GUIDE.md)

> 本文档面向 **AI Agent**（包括负责环境部署的运维/编码 Agent，以及通过 MCP / `fai agent` 操控游戏的 AI 工程师 Agent）。  
> 适用版本：`factorio-ai-commander`（MIT 公理设计 10 层严格下三角架构）/ Mod `factorio_ai_bridge` / Factorio `2.1`（原版 + Space Age 太空时代）。

---

## 1. 系统架构与核心能力（MIT 公理设计 L0–L9）

Factorio AI Commander 遵循 **MIT 公理设计（公理一：独立公理 + 公理二：信息公理）**，将 Python 指挥层严格划分为 10 层无环单向 DAG（`L0`–`L9`，由 `tests/test_architecture_axioms.py` 强制 AST 守卫），冻结已验证严格下三角的 Lua Mod，并通过唯一 `ToolRegistry` 向大模型暴露 **14 个领域正交、强类型校验的原语工具**（`mcp_server` 与 `agent_loop` 100% 同源生成）：

| 层级 | 包路径 | 核心组件与职责 |
|---|---|---|
| **Lua Mod（冻结）** | `mod/factorio_ai_bridge/` | RCON JSON-RPC（`/fai` / `remote.call`）、安全施工队列、事件环形队列、存量工厂扫描、多虚拟工程师与 5 星/太空平台操作 |
| **L0 `core`** | `server/core/` | `config`（配置加载）、`rcon_client`（幂等分片 RCON 桥）、`cli`（`setup`/`doctor`/`pack-mod`）、`utils` |
| **L1 `rules`** | `server/rules/` | `surface_ctx`（五星 + 平台物理档案）、`gamedata`（静态+热同步原型）、`tech`（科技树与档位） |
| **L2 `perception`** | `server/perception/` | `scanner`（`PerceptionEngine`）、`capability`（不可变 `CapabilityProfile`）、`watcher`（`EventWatcher`）、`compressor`（≤500 Token 仪表盘）、`lane_audit` |
| **L3 `world`** | `server/world/` | **单一事实源 `WorldStore`**（`SpatialRegistry` 固定边界领地与外部端口 + `FlowLedger` 流率合同 + `PowerLedger` 95% 裕度 + `AssetLedger` AI 归属 + `SwarmLedger` + `Plan`/`ExecUnit`/`DeferredHook`） |
| **L4 `geometry`** | `server/geometry/` | **纯函数几何层（零 I/O、零 `world`/RCON 依赖）**：`solver`、33 套 `templates/*`、传送带/管线/铁路/无人机 `routers/*`、`bus_layout`、`terrain_math`、`upgrade_math`、`module_fit` |
| **L5 `planning`** | `server/planning/` | `BusDistrictCompiler`（固定边界 `DistrictLease` 与溢出自动建新领地）、`DistrictPlanner`、`BotMallCompiler`、`QualityCompiler`、`PlatformCompiler`、`NuclearCompiler`、`ResearchCompiler` |
| **L6 `logistics`** | `server/logistics/` | **只读 `SpatialRegistry` 与 `ExternalPort`**：`MiningLogistics`、`FluidLogistics`、`DirectRailLogistics`、`RailNetworkLogistics`（RHD 双轨）、`RoboLogistics`、`InterplanetaryLogistics` |
| **L7 `operations`** | `server/operations/` | `EvolutionService`（`EvolutionProposal` 电网+限速合同事务）、全行星 `defense/`、`terrain_ops` |
| **L8 `execution`** | `server/execution/` | `ExecutionEngine`（`ExecUnit` + `Barrier` + `DeferredHookDispatcher`）、`SwarmDispatcher`（严守 C5 玩家主权）、独立 Phase-0 `BurnerBootstrap`（通电后一次性移交 `WorldStore`）、组合式 `FactoryRuntime` |
| **L9 `interface`** | `server/interface/` | 唯一 `ToolRegistry`（14 原语工具）、同源 `mcp_server`、`agent_loop`、顶层 `cli` |

### 能力范围与单一事实源持久化

- **配方覆盖**：原版 `2.1` 全部 **193/193** 产物（185 固体 + 7 纯流体 + 原版卫星白瓶）；太空时代全部 **285/285** 产物、5 星专属科技包、14/14 流体、5 行星电站与地形、5 档太空平台。
- **单一事实源 `WorldStore`**：彻底废弃分散的 6 个旧 JSON 文件，每个行星/平台表面统一原子落盘为单一快照：
  ```text
  <state_root>/worlds/<surface>.world.json   # schema_version = 2
  ```
  每次写入必须通过 `WorldStore.commit(tx)` 串行锁与 5 项原子不变式校验：
  1. 空间零重叠（领地零碰撞、外部走廊禁穿不可穿越领地、严避 `[NO_AI]` 与 `human_margin >= 2`）；
  2. 流率合同均衡（机器满速 > 1.15× 合同速率且具备电路能力时强制 `meter_enforced=True`）；
  3. 电网 95% 安全裕度（超限时自动前置补电步）；
  4. AI 资产唯一归属（C1：严禁修改/升级/拆除任何玩家实体）；
  5. 多工程师玩家主权（C5：未获玩家显式授权严禁创建或静默自增虚拟工程师）。
- **游戏数据热同步**：规划与执行前自动从运行中的游戏导出真实配方、机器、插件与科技树；离线回退 `server/data/base_2_1.json` / `space_age_2_1.json`。

---

## 2. 环境部署与自动化安装指南

### 2.1 前置要求

- **Python**：`>= 3.11`（核心依赖：`pydantic>=2.6`、`mcp>=1.2`、`numpy>=1.26`、`scipy>=1.11`；测试依赖：`pytest>=8`）。
- **Factorio**：`2.1.x`（`base >= 2.0.0` 及可选 `? space-age`）。

### 2.2 一键自动化部署（推荐）

```bash
# 1. 创建隔离虚拟环境并安装 editable 包与 CLI 入口
python3 -m venv .venv
.venv/bin/pip install -e .        # 如需运行测试请改用: .venv/bin/pip install -e ".[dev]"

# 2. 非交互一键配置：安装并启用 Mod、生成 rcon.pw 与 config.toml
.venv/bin/fai setup -y

# 同时自动开启客户端本地 RCON 并写入 MCP 配置（claude-desktop | cursor）：
.venv/bin/fai setup -y --enable-client-rcon --write-mcp cursor
```

也可直接调用平台引导脚本：
- **macOS / Linux**：`./scripts/setup.sh -y --enable-client-rcon`
- **Windows**：`scripts\setup_windows.bat -y --enable-client-rcon`

重新打包官方格式 Mod ZIP：
```bash
.venv/bin/fai pack-mod                  # 输出至 dist/factorio_ai_bridge_<version>.zip
```

> **重要避坑**：Factorio `mods/` 目录中不要同时存在解压目录 `factorio_ai_bridge/` 和压缩包 `factorio_ai_bridge_*.zip`，否则可能加载旧版（`fai doctor` 会以 `mod_conflict` 告警）。

### 2.3 配置 MCP 客户端与内置常驻 Agent（`fai agent`）

- **MCP 客户端（stdio）**：`stdout` 严格保留给 MCP JSON-RPC 协议，日志仅输出到 `stderr`。
  - **Claude Code**：
    ```bash
    claude mcp add factorio --env FAI_CONFIG=/abs/path/to/factorio-ai-commander/server/config.toml -- /abs/path/to/factorio-ai-commander/.venv/bin/fai-mcp
    ```
  - **通用 MCP JSON 配置（Claude Desktop / Cursor / Windsurf）**：
    ```json
    {
      "mcpServers": {
        "factorio": {
          "command": "/abs/path/to/factorio-ai-commander/.venv/bin/python",
          "args": ["-m", "server.interface.mcp_server"],
          "env": {
            "FAI_CONFIG": "/abs/path/to/factorio-ai-commander/server/config.toml"
          }
        }
      }
    }
    ```
- **内置常驻自然语言守护进程（`fai agent` / `fai-agent`）**：挂载 `EventWatcher.wake` 与唯一 `ToolRegistry` 的全部 14 个原语工具，原生支持 OpenAI 兼容协议（OpenAI / DeepSeek / OpenRouter / Qwen / Ollama）、Anthropic 与 Gemini：
  ```bash
  .venv/bin/fai agent [--provider auto|openai|anthropic|gemini] [--model ...] [--base-url ...] [--chat-only]
  .venv/bin/fai agent --once "检查工厂仪表盘并给出瓶颈建议"
  .venv/bin/fai agent --repl
  ```

### 2.4 部署验收与排障

```bash
.venv/bin/fai doctor --json             # 退出码 0 = 全绿
.venv/bin/fai-rcon ping                 # 实机 RCON 往返延迟测试
.venv/bin/pytest tests/test_architecture_axioms.py tests/test_tool_schemas.py tests/test_tools_imports.py -v   # 验证 4 项公理架构守卫、14 工具强校验 Schema 与 tools/ 脚本导入
```

---

## 3. Agent 行为规范与全局约束（Cs）

1. **$C_1$ 安全零破坏**：绝不拆除/覆盖玩家实体，强制 `human_margin >= 2` 格，严格避让 `[NO_AI]`。
2. **$C_2$ 联机确定性**：Lua 端所有状态存于 `storage`，无 `math.random` / `game.player`。
3. **$C_3$ 默认零作弊与成就保护**：默认 `allow_cheats=false`、`/fai` 通道（`transport="fai-command"`）不禁用成就。
4. **$C_4$ 引擎物理铁律**：管网段外包框 ≤ 320 格、单星单着陆台、Aquilo 禁 `stone-brick` 且必供热、Gleba 防线禁墙。
5. **$C_5$ 多工程师主权铁律**：是否开启多名虚拟工程师、开几位、职责与区域（`builder`/`defender`/`logistics`/`explorer`/`custom`）**必须由玩家显式授权**，严禁擅自调用 `manage_engineers(action="spawn"|"configure"|"add")`。
6. **$C_6$ LLM 上下文预算**：仪表盘 ≤ 500 Token，所有工具调用受串行锁保护；错误统一返回紧凑 JSON `{"error":"..."}`（Pydantic 强校验会在参数错误时给出精确纠偏提示）。

---

## 4. 全部 14 个领域正交原语工具速查表（唯一 `ToolRegistry`）

所有工具参数均由 Pydantic `extra="forbid"` 强校验，按 `scope` / `action` / `goal_type` / `kind` / `stage` 判别分发：

| # | 工具名 | 归属层 | 参数签名与核心能力 |
|---|---|---|---|
| 1 | **`world_observe`** | `L2/L3` | `world_observe(scope="dashboard", params={})` — `scope`: `"dashboard"`（≤500 Token 仪表盘）/ `"resources"`（矿区聚类）/ `"audit"`（体检已有工厂）/ `"supply_points"`（`params={"item":...}`）/ `"map_tags"`（`[AI_ZONE]`/`[NO_AI]`/`[TAP]`）/ `"lane_spare"`（实测车道真余量）/ `"planet_status"` / `"hazard_status"` / `"surfaces"` / `"districts"`（固定边界领地与外部端口）/ `"capability"`（当前 `CapabilityProfile`） |
| 2 | **`world_events`** | `L2` | `world_events(action="poll", max_events=30)` — `action`: `"poll"`（取走合并防抖事件）/ `"summary"`（仅看挂起摘要） |
| 3 | **`world_context`** | `L3` | `world_context(action, surface=None, district=None, params={})` — `action`: `"switch_surface"`（切换行星/平台）/ `"list_districts"`（列举总线/领地）/ `"create_district"`（开辟独立固定边界工业区）/ `"switch_district"`（切换当前领地）/ `"init_bus"`（初始化主总线） |
| 4 | **`calc_ratio`** | `L4` | `calc_ratio(product, rate, machine_tier=None, belt_tier=None, modules="none", beacons=0)` — 纯函数配比求解（每步机器数、原料速率、传送带占用、2.1 插件塔 `1.5/√n` 效果与耗电） |
| 5 | **`plan_factory`** | `L5` | `plan_factory(goal_type="production", spec={})` — `goal_type`: `"production"`（全链生产规划，`spec` 速率键为 `rate` 而非 `target_rate`）/ `"research"`（科研中心链）/ `"nuclear"`（40/160/480 MW 核电全链+温控）/ `"mall"`（四档 Bot 商业街）/ `"bot_cell"`（单品蓝红箱单元）/ `"quality_upcycle"`（严格隔离品质洗炼块）/ `"smelting"`（单条冶炼）/ `"module"`（单产线模块）/ `"high_beacon"`（4~8 塔夹心阵）/ `"molten_foundry"`（液态金属熔铸）/ `"power"`（全星球发电站） |
| 6 | **`plan_logistics`** | `L6` | `plan_logistics(kind, spec={})` — 只读 `SpatialRegistry` 与 `ExternalPort`：`kind`: `"mining"`（单口采矿送料）/ `"check_mines"`（枯竭巡检与 `repair=True` 补矿）/ `"rail_direct"`（1-N-1 固体/流体地面或高架专线，自动挂 `DeferredHook`）/ `"rail_station"`（RHD 双轨 `[L]`/`[U]`/`[Refuel]` 动态 `trains_limit` 站台）/ `"rail_segment"`（RHD 双轨直段/弯道/T 字岔口）/ `"rail_dispatch"`（投放快车 + 2.1 低燃料中断）/ `"robonet"`（凸形蜂窝无人机网，拒跨宽海凹网）/ `"trains_status"` / `"rail_network_status"` |
| 7 | **`plan_terrain`** | `L7` | `plan_terrain(area=[x0,y0,x1,y1], tile_item=None, build_mode=None)` — 全星球铺平（Nauvis/Gleba 填海、Vulcanus/Fulgora `foundation`、Aquilo 两阶段 `ice-platform`+`concrete` 禁 `stone-brick`） |
| 8 | **`plan_defense`** | `L7` | `plan_defense(action="plan", spec={})` — `action`: `"plan"`（全行星防线/避雷/防冻/太空平台）/ `"demolisher_killbox"`（火山星毁灭者杀伤阵）/ `"status"` / `"resupply"` / `"repair"` / `"maintain"`（一站式补弹+重建+维修） |
| 9 | **`evolve_factory`** | `L7` | `evolve_factory(action, spec={})` — 合同账本演进事务（自动前置补电 + 限速器同步，严禁动玩家建筑）：`action`: `"upgrade_research"` / `"plan_upgrade"` / `"upgrade_factory"` / `"plan_modules"` / `"fill_modules"` / `"plan_beacons"` / `"add_beacons"` / `"add_gas_sink"` / `"add_meters"` |
| 10 | **`space_ops`** | `L5/L6` | `space_ops(action, spec={})` — `action`: `"plan_platform"`（5 档平台地面补给站与定额产线，自动挂 `hub_ready` 钩子）/ `"launch_platform"` / `"status"` / `"set_schedule"` / `"setup_route"`（一键跨星货运编排+安全校核）/ `"quotas"` / `"quota_add"` |
| 11 | **`execute_plan`** | `L8` | `execute_plan(plan_id=None, options={})` — 默认按 `plan_id` 推进计划（强制 `CapabilityProfile` Barrier 并自动 flush `DeferredHook`）；`options.action` 亦支持 `"ghost_status"` / `"activate_trains"` / `"set_research"` / `"flush_hooks"` |
| 12 | **`bootstrap_starter`** | `L8` | `bootstrap_starter(stage="power", options={})` — 独立 Phase-0 零开局燃烧自举（`allow_cheats=false`）：`"power"` 建热能煤圈与蒸汽电站通电；`"red_science"` 自建实验室与全自动红瓶后一次性向 `WorldStore` 移交 `DistrictLease(kind="starter")` |
| 13 | **`manage_engineers`** | `L8` | `manage_engineers(action="status", spec={})` — 严守 C5 玩家主权：`action`: `"status"` / `"configure"` / `"spawn"` / `"add"` / `"assign"` / `"remove"`（多虚拟工程师编组与防抢单锁）/ `"control_agent"`（单角色 `spawn`/`goto`/`mine`/`build`/`repair`/`follow`/`set_home`/`dismiss` 等） |
| 14 | **`chat_player`** | `L0/L9` | `chat_player(message)` — 在游戏聊天框以 `[AI 工程师]` 前缀播报简洁中文（建议 2~4 行） |

---

## 5. 标准作业流程（SOP）

### SOP 0：零开局冷启动自举（Phase-0）
当存档尚无电网与自动化产线时，直接调用：
- `bootstrap_starter(stage="power", options={"boilers": 4})`
- 或 `bootstrap_starter(stage="red_science", options={"boilers": 4, "target_rate": 0.5, "target_labs": 4})`
完成后 `WorldStore` 自动登记 `starter` 领地与初始发电装机，随后由主规划器接管。

### SOP 1：冷启动巡检 → 规划 → 执行闭环
1. `world_observe(scope="dashboard")` + `world_events(action="poll")` + `world_observe(scope="map_tags")` + `world_observe(scope="capability")`；
2. 规划产线：`plan_factory(goal_type="production", spec={"product": "logistic-science-pack", "rate": 0.5, "power": "auto"})`；
3. 若步数较大或涉及大面积改地形，用 `chat_player` 说明方案请玩家确认；
4. `execute_plan(plan_id="p1", options={"max_steps": 20})` 推进执行（`character`/`ghost` 模式自带 Barrier 同步保护，完工时自动触发已登记的列车激活/平台画虚影 `DeferredHook`）；
5. 完成后 `chat_player` 简洁播报结果。

### SOP 2：多领地扩展与存量合同演进
- 当主总线领地接近固定边界或需要独立产区时，调用 `world_context(action="create_district", district="east_chips")` 开辟不重叠领地，绝不破坏既有主总线；
- 收到 `research_finished` 解锁新档建筑提示时，先 `evolve_factory(action="plan_upgrade")` 核对电网与限速器同步方案，确认后 `evolve_factory(action="upgrade_factory")` 原地升档；
- 收到受袭/低弹药/冻僵/雷击事件时，先 `world_observe(scope="hazard_status")`，再按星球调用 `plan_defense(action="maintain")` 或 `plan_defense(action="plan", spec={"mode": "thermal"|"lightning"})`。

### SOP 3：五星专属规则速记
- **Nauvis**：默认 `steam`/`solar`/`nuclear`，允许城墙与火焰炮塔；
- **Vulcanus**：近海为 `lava`，优先 `vulcanus_acid` 发电与 `foundation` 铺熔岩，先查 `world_observe(scope="hazard_status")` 避让/清除毁灭者领地（`plan_defense(action="demolisher_killbox")`）；
- **Fulgora**：强雷击 + 油海，优先 `plan_defense(action="plan", spec={"mode": "lightning"})` 与高架铁路（`plan_logistics(kind="rail_direct", spec={"elevated": "auto", ...})`）；
- **Gleba**：腐败 + 孢子，**防线严格禁墙**（`CapabilityProfile.allow_walls == False`），供电 `heating_tower`；
- **Aquilo**：严寒防冻（`CapabilityProfile.requires_thermal_piping == True`），铺地自动两阶段 `ice-platform` + `concrete`（**严禁 `stone-brick`**），供电 `heating_tower`/`fusion`。

---

## 6. 底层 RCON 调试命令

```bash
.venv/bin/fai-rcon ping
.venv/bin/fai-rcon call get_config '{}'
.venv/bin/fai-rcon call set_config '{"build_mode":"character","human_margin":3}'
.venv/bin/fai-rcon call job_status '{}'
.venv/bin/fai-rcon call deconstruct_ai '{"area":[[0,0],[32,32]],"surface":"nauvis"}'
```
