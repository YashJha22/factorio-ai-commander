# Changelog

All notable changes to **Factorio AI Commander** and **Factorio AI Bridge** (`factorio_ai_bridge`) are documented in this file.

## [Unreleased]

### Fixed
- 整数环境变量（`FAI_RCON_PORT`、`FAI_NEST_CLEAR`、`FAI_RAIL_ESCALATION_DIST`、`FAI_MAX_ENGINEERS_PER_PLANET`）填了非法值时，启动报错会指名是哪个变量、原值是什么，而不是一句裸的 `invalid literal for int()`。

## [0.2.0] - 2026-11-26

### Added
- **v2 后期大佬级「三层混合模块化 + 无人机集群」全面升级（MCP 工具扩至 68 个）**：
  - **Stage 1 — 单星多工业区、`[TAP]` 零破坏自动接线、穿越口防撞、铁路兜底与 SA 全地形修复**：
    - `surface_ctx.py` / `commander/{surfaces,placement}.py` 新增 `list_buses`、`create_bus`、`switch_bus` 与跨区对称 keepout（`"main"` 100% 沿用原 `base_state.json`，新工业区隔离在 `buses/<id>/`）；
    - 修复 `east_run` / `_port_terrain` / `_bridge_gaps` 统一识别 Space Age 扩展地形 `L/O/D/I/W/M`，支持 Fulgora 阶梯式最大主岛选址与 Aquilo 冰面预铺混凝土（禁 `stone-brick`）；
    - `execution.py` 实现 `[TAP:物品]` 零破坏自动拉带接入（含多 TAP 兄弟口预留防自锁与错物带拦截）、密集/超距自动切 `RailSupplier` 兜底；
    - `bus_tap.py` / `bus_manager.py` / `placement.py` 穿越口北端默认预留 3 组（18 格）并在老存档扩车道前安全北移传送带与完整流体管网。
  - **Stage 2 — 无人机集群模块化（Bot Cell、凸形蜂窝网、自扩编电路与全自动 Bot Mall）**：
    - `builder.lua` 补齐 Factorio 2.1 蓝/绿箱物流请求（`get_logistic_sections` + `trash_not_requested`）、机械臂无线物流网限产（`connect_to_logistic_network` / `logistic_condition`）、`set_recipe(recipe, quality)` 配方品质、指令平台空闲机器人统计信号与通用组合器/火车站电路接线重试；
    - 新增 `server/templates/bot_cell.py`（`bot_cell` + 四档 `bot_mall`）、`server/robonet.py` 凸形蜂窝指令网（含 45° 凹湾检测严防跨海飞死 + `build_swarm_feeder` 自动补机器人）与 `server/planner/bot_planner.py`（`auto|bus|bot` 物流决策、`plan_mall`、`plan_bot_production`）。
  - **Stage 3 — 社区后期特种产线引擎（4~8 插件塔夹心阵 + 液态金属总管 + 独立品质循环洗炼块）**：
    - 新增 `server/templates/pro_beacons.py`（4~8 塔双排夹心阵、`belt`/`bot` 双喂料、对向 T 型防饿死并带、精确核对 2.1 `1.5/√n` 递减公式）、`server/templates/molten_bus.py`（铸造厂液态铁/铜熔炼与就地直铸块）与 `server/templates/quality_upcycle.py`（严格与主总线隔离的独立品质洗炼块 + 精确马尔可夫链成本估算器）；同步修复 `gamedata.py` 全局禁止品质插件放入插件塔。
  - **Stage 4 — 双轨右行多车铁路干线网 & 玩家主权多 AI 虚拟工程师集群**：
    - `train.lua` 升级支持 Factorio 2.1 `LuaSchedule` 自动加油中断（`interrupts`）、列车分组与 `rail_network_summary` RPC；新增 `server/templates/rail_network.py`（RHD 双轨直段/弯道/T字岔口 + 同名站 `[L]`/`[U]`/`[Refuel]` + 组合器动态 `trains_limit` 信号 `L`）与 `server/rail_network.py`（与既有 1-N-1 `rail_supply.py` 100% 共存）；
    - `agent_controller.lua` 与 `server/agent_swarm.py` 实现**玩家全权决定数量与各自分工**的多虚拟 AI 工程师集群（`manage_engineers` / `engineer_swarm_status`：显式花名册/数量+职能/任务/区域、零擅自补建、零作弊、原子防抢单锁、撤回自动取消孤儿任务，防御运维自动派给玩家创建的 `defender`）。
- **真·零开局燃烧时代自举 (`bootstrap_base`)**：
  - 新增 `server/bootstrap.py`、`server/templates/burner.py` 与 `bootstrap_base` MCP 工具；支持 0 补给箱、0 预解锁科技、`allow_cheats=false` 下完成 Phase A（空手挖煤/石/矿 → 热矿机互怼煤圈与直插石炉 → 原生解锁蒸汽动力 → 纯地面黄带蒸汽电站点火通电）与 Phase B（通电实验室手喂红瓶解锁自动化/物流/电动采矿机 → 开荒小商业街与建材库 → 移交主总线实走建成全自动红瓶产线）。
- **配方产能研究加成与催化剂质量守恒建模**：
  - `scanner.lua` 导出运行时 `LuaRecipe.productivity_bonus`（`pb`）；`gamedata.py`、`solver.py`、`module_fit.py` 与 `beacon.py` 全面计入配方产能研究加成、`max_productivity` 封顶及 `ignored_by_productivity`（`catalyst_out`）催化产物质量守恒。
- **核电站 2×2（480 MW）模板与堆温红线节燃料控制 (`smart_fuel`)**：
  - `server/templates/nuclear.py` 扩展支持 1×1（40 MW）、2×1（160 MW）与 **2×2（480 MW，4 堆 + 48 热交换器 + 96 汽轮机）** 对称核电站及乏燃料后处理闭环。
  - `builder.lua` 扩展 `B.apply_gate` 支持 `reactor` 原生测温信号（`read_temperature` / `temperature_signal`）与可选比较符；`plan_nuclear(..., smart_fuel=True)` 支持 `T < 600℃` 单根精准投料省燃料。
- **铁路物流完善（流体罐车 + 延迟激活 + 双向信号灯）**：
  - `server/templates/rail.py` 新增 `FluidStationSpec` / `build_fluid_station`（1-N-1 流体罐车 + 泵/储罐装卸站），`build_rail_supply` 自动识别固体矿石与流体（原油/水/熔岩/重油/氨海等）。
  - `server/rail_router.py` 新增 `place_track_signals` 支持沿直轨布设成对双向 `rail-signal`（`signals=True`）。
  - `train.lua` 与 `rail_supply.py` 支持 `ghost`/`character` 模式下延迟激活列车（新增 `activate_trains` MCP 工具：写入时刻表、`ghost` 下发燃料 `item-request-proxy`、`character` 派角色补燃料并切自动运行），`trains_status` 同步汇报流体罐车、流体载量与待激活线路。
- **跨行星货运一键编排 (`setup_interplanetary_route`)**：
  - `platform.lua` 新增 `platform_requests` RPC 配置平台枢纽轨道进口请求；`PlatformOpsMixin.setup_interplanetary_route` 一站式完成飞船武备/能源校核、源星枢纽进口、目标星 AI 着陆台空投请求与两星往返自动时刻表下发。
- **太空时代（Space Age）全 5 行星 100% 覆盖**：
  - 覆盖 285/285 产物、5/5 SA 科技包、14/14 流体、4 大行星电站、10 类地形铺地、3D 高架铁路、全行星灾害/敌对防线与 3 档武装航行太空平台（45/45 项实机验证通过）。
- **内置常驻自然语言 Agent 守护进程 (`fai agent` / `fai-agent`)**：
  - 新增 `server/agent_loop.py` 与 `[agent]` 配置段，零新增第三方依赖支持 OpenAI 兼容协议（OpenAI / DeepSeek / OpenRouter / Qwen / Ollama）、Anthropic 与 Gemini 原生 API；
  - 挂接 `EventWatcher.wake` 实现游戏聊天框 `@ai <自然语言>` 免切屏秒级响应与自动告警处理，并支持 `--chat-only`、`--once` 与 `--repl` 终端交互模式。
- **开发者与玩家体验 (DX / Release)**：
  - 新增一键安装、自检与打包 CLI（`fai setup` / `fai doctor` / `fai pack-mod`）、原生 Mod 设置与中英双语本地化、跨平台一键引导脚本（`scripts/setup.sh` / `scripts/setup_windows.bat`）。
  - 新增人类使用手册（`docs/USER_GUIDE.md`）、Agent 操作手册（`docs/AGENT_GUIDE.md`）、`LICENSE`（MIT）与 GitHub Actions CI（`.github/workflows/ci.yml`）。

### Changed
- **全星系产线紧凑化与效率深度优化**：Fulgora 电磁瓶总线长 -68.5% / 占地 -62.5%，20 套 SA 模板总占地 -35.5%，超长模块按 `max_height=64` 自动折行，研究中心阵升级二维矩阵直传，并动态预留总线东侧禁区高度（`slot_height_reserve`）。
- **架构模块化重构**：将原三大单文件拆分为内聚子包：`server/commander/`（10 模块）、`server/defense/`（7 模块）、`server/planner/`（7 模块）。

## [0.1.x] - 2026-11-23 ~ 2026-11-25

### Added
- 初始三层架构：Factorio 2.1 Lua 桥接 Mod（RCON 分片/幂等、安全建造队列、`ghost`/`character`/`instant` 三模式、独立 AI 角色与事件队列）、Python 指挥层与 stdio MCP 服务。
- 原版 2.1 全 193/193 产物覆盖、HiGHS 线性规划求解器、主总线与自给块/车道截短、出口限速与定额放行、车道实测余量。
- 阶段 A 在位升级、阶段 B 智能插件、阶段 C 高级炼油/余气销毁/煤液化、阶段 D1–D4 多条带/太阳能场/插件塔/核电/科瓦雷克斯、阶段 E 火箭发射井与白瓶太空平台、阶段 F 远矿 1-N-1 列车、地形钻地/填海/炸悬崖、分级防御工事与多人联机 CRC 确定性实测。
