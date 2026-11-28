# Factorio AI Commander

**《异星工厂》里会自己规划、自己动手造工厂的 AI 工程师队友。**

[![CI](https://img.shields.io/github/actions/workflow/status/saudademjj/factorio-ai-commander/ci.yml?branch=main&style=flat-square&label=CI&logo=githubactions&logoColor=fff&labelColor=0F172A)](https://github.com/saudademjj/factorio-ai-commander/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-1E52B8?style=flat-square&labelColor=0F172A)](LICENSE)
[![Factorio 2.1](https://img.shields.io/badge/Factorio-2.1%20%2B%20Space%20Age-E39827?style=flat-square&labelColor=0F172A)](https://factorio.com)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=fff&labelColor=0F172A)](https://www.python.org)
[![MCP](https://img.shields.io/badge/MCP-server-6E56CF?style=flat-square&logo=modelcontextprotocol&logoColor=fff&labelColor=0F172A)](https://modelcontextprotocol.io)

[中文简介](#中文简介) · [English](#english) · [快速上手](#快速上手60-秒-3-步开玩) · [玩家手册](docs/USER_GUIDE.md) · [参与贡献](CONTRIBUTING.md)

## 中文简介

Factorio AI Commander 是《异星工厂 2.1》（原版和太空时代都支持）的 AI 队友。它由两部分组成：游戏里的 Lua Mod，和游戏外的 Python 指挥层，两者通过 RCON 通信。

你只需要说想要什么，比如在游戏聊天里打 `@ai 建一条 0.5/s 的绿瓶`，AI 就会：

1. **看懂现场**：读取地图、资源、电网、已有产线和科技进度；
2. **做好规划**：算配比、选址、排总线和车道，缺的冶炼、采矿、电力一起补上，没研究的科技先排研究；
3. **亲手施工**：用自己的角色走过去、挖矿、从建材街取料、一件件放下去，默认零作弊、不禁成就；
4. **持续维护**：报告进度和缺料，矿挖空了换矿，受到攻击时补弹、补建。

它的几个特点：

- **两种指挥方式**：在游戏聊天里用 `@ai` 直接说话（`fai agent`，支持 OpenAI、DeepSeek、Claude、Gemini、本地 Ollama 等模型），或者从 Claude、Cursor 等 MCP 客户端调用。
- **尊重玩家**：只在空地施工，和玩家建筑保持距离，绝不拆改你的东西；可以用地图标记 `[AI_ZONE]` 圈出施工区，用 `[NO_AI]` 划出禁区。
- **支持联机**：多人游戏中保持确定性，真客户端联机、中途重连都实测过。
- **覆盖面广**：从零开局的燃烧时代，到流体、火车、插件塔、核电，再到太空时代的火箭、太空平台和其他星球。

## English

An AI engineer teammate for *Factorio 2.1* (base game and Space Age). A Lua mod talks to a Python
commander over RCON; you give orders in game chat (`@ai …`) or from any MCP client, and the AI plans the factory,
then builds it with its own character — walking, mining, crafting from its own mall and placing entities, without
cheating. It works in multiplayer and extends existing factories without touching what players built.
Issues and pull requests in English are welcome — see the [contributing guide](CONTRIBUTING.en.md).

## 实机里做到了什么

以下都是在真实游戏（Windows 专用服务器 + 图形客户端，Factorio 2.1.24）测试的成果

- **零开局到自动红瓶**：无虫地图从一无所有开始，AI 自己挖煤、建电站、拉产线，红瓶稳定自动量产约 0.31/s；全程玩家只在聊天里说话。
- **种子作坊与绿瓶**：11 个工位的建材作坊 74 秒建成，之后施工用的带子、机械臂、电杆、组装机都从作坊取，不再手搓；
  绿瓶产线打通，研究中心吃上自动化产出的红瓶和绿瓶；再排研究时复用已有的红绿瓶车道，不重复建产线，连续研究完自动化 2、军事 2、物流 2、发动机。
- **防线**：有虫地图上就地布置机枪炮塔、补弹、战损补建，45 分钟内红瓶产线不断。
- **太空时代**：火箭发射井、太空平台补给站与白瓶平台、太阳能场、插件塔、核电在母星实机建成。
- **多人联机**：真客户端联机下 CRC 一致，中途断线重连不出错。

已知不足：有虫地图上开荒期选址离虫巢太近时会被拆家；绿瓶线目前约 0.2 瓶/秒，受电路板产能限制。

## 架构（冻结 Lua Mod + Python 10 层严格下三角 `L0`–`L9`）

| 层级 | 包路径 | 核心组件与职责 |
|---|---|---|
| **Lua Mod（冻结）** | `mod/factorio_ai_bridge/` | RCON JSON-RPC（`/fai` 不禁成就）、安全施工队列（虚影/角色/沙盒）、事件环形队列、存量体检、多虚拟工程师与 5 星/太空平台操作 |
| **$L_0$ `core`** | `server/core/` | 配置加载（`config`）、幂等分片 RCON 桥（`rcon_client`）、基础运维 CLI（`cli`）、共享类型（`utils`） |
| **$L_1$ `rules`** | `server/rules/` | 五星+平台物理档案（`surface_ctx`）、静态+实时热同步游戏数据（`gamedata`）、科技树与档位（`tech`） |
| **$L_2$ `perception`** | `server/perception/` | 实时网格感知（`PerceptionEngine`）、不可变能力档案（`CapabilityProfile`）、事件防抖监听（`EventWatcher`）、≤500 Token 仪表盘压缩与车道实测 |
| **$L_3$ `world`** | `server/world/` | **单一事实源 `WorldStore`**（每星单文件 `<state_root>/worlds/<surface>.world.json`）：固定边界 `SpatialRegistry`（`DistrictLease` / `ExternalPort` / `CorridorLease`）、`FlowLedger`、`PowerLedger`、`AssetLedger`、`SwarmLedger`、`Plan` / `ExecUnit` / `DeferredHook`，写入强制串行锁与 5 项原子不变式守卫 |
| **$L_4$ `geometry`** | `server/geometry/` | **纯函数几何与求解层（零磁盘/网络 I/O、零 `world` 依赖）**：`solver`、33 套 `templates/*`、带/管/铁/无人机 `routers/*`、`bus_layout`、`terrain_math`、`upgrade_math`、`module_fit` |
| **$L_5$ `planning`** | `server/planning/` | 固定边界总线领地编译（`BusDistrictCompiler`，支持溢出检测与自动开辟新领地）、`DistrictPlanner`、`BotMallCompiler`、`QualityCompiler`、`PlatformCompiler`、`NuclearCompiler`、`ResearchCompiler` |
| **$L_6$ `logistics`** | `server/logistics/` | **只读 `SpatialRegistry` 与 `ExternalPort`**：采矿（`MiningLogistics`）、流体（`FluidLogistics`）、专线/高架铁路（`DirectRailLogistics`）、双轨右行干线（`RailNetworkLogistics`）、蜂窝机器人网（`RoboLogistics`）、跨星货运（`InterplanetaryLogistics`） |
| **$L_7$ `operations`** | `server/operations/` | 合同演进事务（`EvolutionService` / `EvolutionProposal`，前置补电 + 限速器重调 + C1 资产校验）、全行星防线与灾害防护（`defense/`）、地形铺平（`terrain_ops`） |
| **$L_8$ `execution`** | `server/execution/` | 统一执行引擎（`ExecutionEngine` + `Barrier` + `DeferredHookDispatcher`）、组合式运行时（`FactoryRuntime`）、存量演进执行（`RetrofitService`）、多工程师派单（`SwarmDispatcher`，严守 C5 玩家主权）、独立 Phase-0 燃烧自举（`BurnerBootstrap`） |
| **$L_9$ `interface`** | `server/interface/` | **唯一 `ToolRegistry`（14 个领域正交原语工具）**、同源 `mcp_server`（stdio）、常驻自然语言 `agent_loop`（`@ai` 聊天唤醒）、顶层 CLI（`fai` / `fai-mcp` / `fai-agent`） |

全局安全约束（Cs）：**$C_1$ 安全零破坏**（只建空地/树石、距玩家建筑至少 `human_margin >= 2` 格且支持游戏内实时热改、严避 `[NO_AI]`、绝不拆改玩家实体）、**$C_2$ 联机确定性**、**$C_3$ 默认零作弊与 `/fai` 不禁成就**、**$C_4$ 引擎物理铁律**（管网段 ≤320 格、Aquilo 禁石砖且必供热、Gleba 防线禁墙）、**$C_5$ 多虚拟工程师玩家主权**（绝不静默自增）、**$C_6$ 仪表盘 ≤500 Token 与写事务串行锁**。


- 详细文档：玩家使用手册 [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md) · Agent 部署与工具契约 [`docs/AGENT_GUIDE.md`](docs/AGENT_GUIDE.md) · 架构蓝图 [`docs/AXIOMATIC_DESIGN_BLUEPRINT.md`](docs/AXIOMATIC_DESIGN_BLUEPRINT.md) · 子系统原理与实机记录 [`docs/FEATURES.md`](docs/FEATURES.md)

---

## 快速上手（60 秒 3 步开玩）

要求 Python 3.11+、Factorio `2.1`（原版或太空时代均可）。

- **不想碰命令行的玩家**：Windows 直接双击 [`scripts/setup_windows.bat`](scripts/setup_windows.bat)，macOS / Linux 运行 `./scripts/setup.sh`，自动建好虚拟环境、装好并启用 Mod、生成 RCON/配置文件并打印 MCP 配置。
- **命令行 3 步上手**：

```bash
# 第 1 步：安装 Python 指挥层与一键工具
git clone https://github.com/saudademjj/factorio-ai-commander.git && cd factorio-ai-commander
python -m venv .venv
.venv/bin/pip install -e .                 # Windows: .venv\Scripts\pip install -e .

# 第 2 步：一键安装并启用 Mod、生成 RCON/配置文件、打印或写入 MCP 配置
.venv/bin/fai setup                        # Windows: .venv\Scripts\fai setup
# 全自动免交互（同时自动配置客户端本地 RCON 并写入 Claude Desktop / Cursor）：
# .venv/bin/fai setup -y --enable-client-rcon --write-mcp claude-desktop
```

**第 3 步**：打开 Factorio → **多人游戏 → 主持已保存的游戏**（无需折腾专用服务器命令），然后终端跑一行自检：

```bash
.venv/bin/fai doctor                       # Windows: .venv\Scripts\fai doctor
```

看到全绿 `[OK]` 即可在 Claude / Cursor / MCP 客户端直接对 AI 下达指令！

- **游戏内零门槛交互**：
  - 在 Factorio 原生 **设置 → Mod 设置 → 地图** 里可视化调整建造模式（`ghost`/`character`/`instant`）、安全边距（`fai-human-margin`）、AI 角色自动补料/手搓/防卫/阵亡自动重生秒数（改完实时生效，无需重启）；
  - 聊天框输入 `/fai-status` 随时查看 Mod 版本、AI 角色与施工进度，输入 `/fai-help` 查看 `[AI_ZONE]` / `[NO_AI]` / `[TAP:物品]` 标记用法；
  - 想在**游戏聊天框直接敲 `@ai <自然语言>` 指挥 AI 队友（无需切出游戏）**：运行一行 `.venv/bin/fai agent`（支持 OpenAI / DeepSeek / Claude / Gemini / OpenRouter / 本地 Ollama，与 MCP 同源挂载唯一 `ToolRegistry` 的全部 **14 个领域正交原语工具**，秒级响应 `@ai` 聊天与受袭/缺电告警）；
  - 默认走 `/fai` 通道（`transport = "fai-command"`），**不会禁用游戏成就**。
- **联机分发 / 官方 Mod 格式打包**：跑一行 `fai pack-mod` 即可在 `dist/` 生成标准 `factorio_ai_bridge_0.2.0.zip`，直接拖进 `mods/` 目录或发给联机好友。

> 以下第 1~4 节保留手动配置、专用服务器与多人联机 CRC 细则，按需查阅。

---

## 1. 手动安装 Python 端

要求 Python 3.11+。

```bash
cd factorio-ai-commander
python -m venv .venv
.venv/bin/pip install -e ".[dev]"          # Windows: .venv\Scripts\pip install -e ".[dev]"
```

复制配置：`server/config.example.toml` → `server/config.toml`，按需修改。环境变量会覆盖配置文件：

| 变量 | 作用 |
|---|---|
| `FAI_CONFIG` | 配置文件路径 |
| `FAI_RCON_HOST` / `FAI_RCON_PORT` | RCON 地址，默认 127.0.0.1:27015 |
| `FAI_RCON_PASSWORD_FILE` | 从文件读 RCON 密码（推荐） |
| `FAI_RCON_PASSWORD` | 直接给密码 |
| `FAI_BUILD_MODE` | `ghost`（默认，放虚影，玩家或建设机器人来建）/ `character`（AI 角色背包里有料才放）/ `instant`（直接生成，只适合沙盒） |
| `FAI_TRANSPORT` | `fai-command`（**默认**，Mod 自带 `/fai` 命令，**不禁用成就**）/ `silent-command`（第一次执行会让存档禁用成就） |
| `FAI_STATE_FILE` | 状态根目录定位路径（默认 `server/base_state.json`）；`WorldStore` 统一将每星完整快照原子落盘至 `<state_root>/worlds/<surface>.world.json` |
| `FAI_RAIL_FALLBACK` / `FAI_RAIL_ESCALATION_DIST` | 传送带/管线遇密集区死锁或超距（默认 `500` 格）时自动切换 1-N-1 火车兜底 |
| `FAI_LOGISTICS` | 产线物流模式偏好：`auto`（大宗走总线/火车，复杂多料/商业街/孤岛走 Bot）/ `bus` / `bot` |
| `FAI_MAX_ENGINEERS_PER_PLANET` | 单星虚拟 AI 工程师安全上限（默认 `8`；实际开几个、各干什么完全由玩家指定） |

## 2. 把 Mod 链接进游戏 mods 目录

Mod 文件夹名必须是 `factorio_ai_bridge`。用链接而不是复制，改代码后重开存档即可生效。

**mods 目录在哪**：看游戏目录里的 `config-path.cfg`。
`use-system-read-write-data-directories=true` 时是 `%APPDATA%\Factorio\mods`；为 `false`（便携版）时是游戏目录下的 `mods`，例如 `D:\game\factorio\mods`。

Windows（目录联接，不需要管理员权限）：

```bat
mklink /J "D:\game\factorio\mods\factorio_ai_bridge" "C:\path\to\factorio-ai-commander\mod\factorio_ai_bridge"
```

Linux：

```bash
ln -s "$PWD/mod/factorio_ai_bridge" ~/.factorio/mods/factorio_ai_bridge
```

macOS：

```bash
ln -s "$PWD/mod/factorio_ai_bridge" ~/Library/Application\ Support/factorio/mods/factorio_ai_bridge
```

然后在游戏的 Mod 管理里启用 “Factorio AI Bridge”。`info.json` 写的是 `factorio_version: "2.1"`，2.1 会拒绝标成 2.0 的 Mod。

**联机**：这个 Mod 没有发布到官方 Mod 门户，所以每个加入的玩家都要把同一版本的 Mod 放进自己的 mods 目录，否则进不了服。
Mod 的所有状态都在 `storage` 里、只在游戏事件里改，不会造成 desync。

实机核对过（2.1.24，专用服务器 + 同一台机器上另开一个图形客户端，回环地址；客户端由脚本驱动，没人在键盘前操作）：
- 客户端在线时从零跑完整套计划（instant），之后强制 CRC 校验；
- AI 工程师角色模式施工进行中（任务还在跑、角色在走），客户端重新加入（下载地图、追帧），之后两次强制 CRC；
- 以上过程中服务端只给两个 peer 发过地图（首次连接、重新加入各一次），两边日志都没有不同步记录；
- 玩家站在要施工的格子上（instant 模式）：AI 等 10 秒，人走开就放，不走就记一次冲突，不把人挤走；
- 玩家放的建筑（脚本调用玩家的 `build_from_cursor`）：AI 在 2 格边距内不放（`human_margin`）；
- AI 放的虚影（8 个实体）由玩家手放或玩家身上的个人机器人建成，都记成 AI 的建筑（地图扫描里标为 AI，而不是人类建筑）。
没测：真实网络（跨机器、延迟、丢包、防火墙）；客户端自己的输入（除了进服、退出，键鼠什么都没动）；玩家在聊天里跟 AI 说话；非管理员用 `/fai`。
复测脚本 `tools/verify_mp.py`（`crc` / `player` / `shot`）。

自己加入时，可以不改自己的 mods 目录，启动参数里指定一份带本 Mod 的目录（未实测这一种写法；测试时另外指定了独立的 `--config`）：

```bat
D:\game\factorio\bin\x64\factorio.exe --mod-directory C:\path\to\mods-with-bridge --mp-connect 服务器IP:34197
```

## 3. 开启 RCON

### 方式 A：专用服务器（推荐，联机最省事）

```bat
scripts\start_factorio_rcon.bat D:\saves\my-world.zip 27015 34197
```

```bash
scripts/start_factorio_rcon.sh ~/saves/my-world.zip 27015 34197
```

- 第一次运行会生成随机密码到 `server/rcon.pw`（已被 `.gitignore` 忽略），指挥层通过 `FAI_RCON_PASSWORD_FILE` 读它；
- RCON 只监听 `127.0.0.1`，不暴露到局域网；
- 自己和朋友在游戏里选“多人游戏 → 直接连接”，连 `本机IP:34197`；
- 游戏目录默认 `D:\game\factorio`，用环境变量 `FACTORIO_DIR`（Windows）/ `FACTORIO_BIN`（Linux/macOS）修改。

### 方式 B：在游戏客户端里“主持游戏”

在游戏的 `config.ini` 的 `[other]` 段里设置：

```ini
local-rcon-socket=127.0.0.1:27015
local-rcon-password=你的密码
```

然后在游戏里用“多人游戏 → 主持已保存的游戏”开图。这个方式要改客户端配置文件，本项目的测试只用了方式 A。

## 4. 配置 MCP 客户端

MCP 服务走 stdio，入口是 `python -m server.interface.mcp_server`（安装后也可以直接用命令 `fai-mcp`）。游戏没开时也能启动，第一次调用工具时才连接。

**Claude Code**：

```bash
claude mcp add factorio --env FAI_RCON_PASSWORD_FILE=/path/to/factorio-ai-commander/server/rcon.pw -- /path/to/factorio-ai-commander/.venv/bin/fai-mcp
```

**Claude Desktop 或其他读 JSON 配置的客户端**（Windows 示例）：

```json
{
  "mcpServers": {
    "factorio": {
      "command": "C:\\path\\to\\factorio-ai-commander\\.venv\\Scripts\\python.exe",
      "args": ["-m", "server.interface.mcp_server"],
      "env": {
        "FAI_CONFIG": "C:\\path\\to\\factorio-ai-commander\\server\\config.toml",
        "FAI_RCON_PASSWORD_FILE": "C:\\path\\to\\factorio-ai-commander\\server\\rcon.pw"
      }
    }
  }
}
```

日志只写 stderr，stdout 是协议通道。

## 5. 工具一览（14 个领域正交原语工具）

由唯一 `server.interface.registry.ToolRegistry` 同源生成 MCP stdio Schema 与 `fai agent` 工具集（所有参数均由 Pydantic 强校验，缺参或非法枚举立即返回精确纠偏提示；完整参数说明见 [`docs/AGENT_GUIDE.md`](docs/AGENT_GUIDE.md)）：

| # | 原语工具 | 归属层 | 核心动作 / 范围与能力覆盖 |
|---|---|---|---|
| 1 | `world_observe(scope, params)` | $L_2/L_3$ | `scope`: `dashboard`（≤500 Token 仪表盘）/ `resources` / `audit`（存量体检）/ `supply_points` / `map_tags` / `lane_spare`（实测余量）/ `planet_status` / `hazard_status` / `surfaces` / `districts` / `capability`（不可变能力档案） |
| 2 | `world_events(action, max_events)` | $L_2$ | `action`: `poll` / `summary` — 拉取合并防抖后的聊天、施工完成/缺料、受袭、研究完成、行星灾害事件 |
| 3 | `world_context(action, surface, district, params)` | $L_3$ | `action`: `switch_surface`（5 星 + 太空平台隔离切换）/ `list_districts` / `create_district`（开辟独立固定边界工业区）/ `switch_district` / `init_bus`（自动选址初始化主总线） |
| 4 | `calc_ratio(product, rate, ...)` | $L_4$ | 纯函数配比求解：机器数、原料速率、带占用、插件与 2.1 插件塔 `1.5/√n` 递减效果、耗电估算 |
| 5 | `plan_factory(goal_type, spec)` | $L_5$ | `goal_type`: `production`（原版 193/193 + SA 285/285 全链）/ `research`（最多 12 瓶含 `biolab`）/ `nuclear`（40/160/480 MW + 乏燃料回环）/ `mall`（4 档 Bot 商业街）/ `bot_cell` / `quality_upcycle`（独立品质洗炼块）/ `smelting` / `module` / `high_beacon`（4–8 塔夹心阵）/ `molten_foundry` / `power`（全 7 类行星电站） |
| 6 | `plan_logistics(kind, spec)` | $L_6$ | 只读 `SpatialRegistry` 与 `ExternalPort`；`kind`: `mining` / `check_mines` / `rail_direct`（固体/流体/3D 高架 1-N-1 列车）/ `rail_station` / `rail_segment` / `rail_dispatch`（RHD 双轨多车干线网与低燃料中断）/ `robonet`（凸形蜂窝无人机网）/ `trains_status` / `rail_network_status` |
| 7 | `plan_terrain(area, tile_item, build_mode)` | $L_7$ | 全星球规则铺地 `area=[x0,y0,x1,y1]`（`landfill` / `foundation` / `artificial-*-soil` / Aquilo 两阶段 `ice-platform` + `concrete`，严禁 `stone-brick`） |
| 8 | `plan_defense(action, spec)` | $L_7$ | `action`: `plan`（机枪/激光/火焰/特斯拉/火箭/磁轨/火炮/Gleba 禁墙/Fulgora 避雷/Aquilo 加热塔防冻）/ `demolisher_killbox` / `status` / `resupply` / `repair` / `maintain` |
| 9 | `evolve_factory(action, spec)` | $L_7$ | 合同账本驱动的存量演进事务（经 `EvolutionService` 校验 `PowerLedger` 95% 裕度、`FlowLedger` 1.15× 自动限速与 C1 资产所有权并提交 `WorldStore`）；`action`: `upgrade_research` / `plan_upgrade` / `upgrade_factory` / `plan_modules` / `fill_modules` / `plan_beacons` / `add_beacons` / `add_gas_sink` / `add_meters` |
| 10 | `space_ops(action, spec)` | $L_5/L_6$ | `action`: `plan_platform` / `launch_platform` / `status` / `set_schedule` / `setup_route`（跨星一键货运编排）/ `quotas` / `quota_add` |
| 11 | `execute_plan(plan_id, options)` | $L_8$ | 统一执行引擎（`Barrier` 同步 + `DeferredHook` 完工自动闭环）；`options.action`: `run`（默认）/ `ghost_status` / `activate_trains` / `set_research` / `flush_hooks` |
| 12 | `bootstrap_starter(stage, options)` | $L_8$ | 独立 Phase-0 零开局燃烧自举（`power` / `red_science`），通电后一次性移交 `DistrictLease(kind="starter")` 写入 `WorldStore` |
| 13 | `manage_engineers(action, spec)` | $L_8$ | 严格执行 $C_5$ 玩家主权守卫；`action`: `status` / `configure` / `spawn` / `add` / `assign` / `remove` / `control_agent` |
| 14 | `chat_player(message)` | $L_0/L_9$ | 在游戏聊天框向玩家播报规划、施工进度与告警 |

> 各子系统（自动规划、采矿送料、流体、太空时代、防线、火车等）的原理与实机验证记录见 [`docs/FEATURES.md`](docs/FEATURES.md)。

## 路线图

表里的“见……”指 [`docs/FEATURES.md`](docs/FEATURES.md) 中的同名章节。

目标：想要什么产线就能拉什么产线，效率高（插件进一步提高），规划细致，利用游戏特性，随科技持续升级已建产线，还能设置火车。

| 阶段 | 内容 | 状态 |
|---|---|---|
| 多输入产线、采矿送料、共用煤线、钻过总线 | 一个模块最多 4 种料（多原料组装扩至 **8 种**），原矿上总线，重油导出，科瓦雷克斯闭环 | 已完成；离线全量覆盖扫描原版 2.1 全部 **185 / 185** 种固体可造物品 0 失败；实机通过重油桶（含跨横管）、8 料蜘蛛机甲与科瓦雷克斯闭环（`sa-m2a.zip`） |
| 原版 2.1 全对齐 | 原版卫星白瓶闭环（4 料发射井自动发射 + 着陆台）、核电乏燃料后处理闭环、煤液化自给炼油块（`oil_source="coal"`）、7/7 纯流体直出（`fluid_tank`）、拆桶双输出、`solid_fuel` 路线与绿板/炼油厂新建插件 | 已完成并实机通过（Mod 0.1.21，原版 `base 2.1.24` 独立测试服）：离线 **193 / 193** 原版全产物（185 固体 + 7 纯流体 + 白瓶）0 失败；同总线实机通过自动发卫星上白瓶（176 瓶上总线）、0 抽油机煤液化产润滑油（248.09，5,000 重油门控）、核电后处理回收 U-238 上总线、绿板直插新建插件与水桶拆桶双输出，总线 0 碰撞单电网 |
| 流体：基础炼油、塑料、硫磺、蓝瓶 | 管线寻路、自动插泵、管网大小上限、竖向地下管道跨总线 | 已完成；自然北湖管道跨总线实机通过（`water=16,095.36`，`sa-m3a.zip`） |
| A 在位升级 + 研究完成时提示升级 | 见“在位升级” | 已完成 |
| B 插件 | 求解器计入插件效果，新建产线带插件，按状态和产量统计给已建产线补插件；见“插件” | 已完成 |
| C 油线补全 | 高级炼油与裂解、硫酸、润滑油、重油导出、电池；紫瓶、黄瓶要用；按需加抽油机；见“油线补全”“自给块与车道截短” | 电池线、炼油块余气出口、重油跨横管导出均实机通过；自给块 + 车道截短后新地图黄瓶实机 0.129/s（计划 0.1/s，满速设计 0.179/s，卡石油气） |
| D 插件塔、规模 | 插件塔模板（含 3×3 电炉冶炼/炼钢）、太阳能/核电、科瓦雷克斯浓缩、同一物品多条带；分 D1–D4 与后续电炉/科瓦雷克斯交付 | 全部实机通过：D1 多条带（新图 10 齿轮/秒）；D2 太阳能场（昼夜实测一致，5 MW 并网）；D3 插件塔（存量补 12 塔 28 机 0 误差、新建带塔整链稳态 0.504/s）；D4 核电（160 MW 整链含拆分铀矿双排硫酸、离心分流/溢流、自然 U-235 点火、16 热交换器 32 汽轮机并网与乏燃料抽出，独立 40 MW 块通过）；3×3 电炉冶炼/直插炼钢带塔（11/11 电炉 0 误差、0 耗煤实产）与科瓦雷克斯闭环（18 轮净出 7 U-235、0 混入）实机通过 |
| 总线对付地形 | 窄的水 / 悬崖让车道钻地下、选原点看往东能走多远、没生成区块当障碍、进料口要接得出去、送料不连通换矿区、新总线没接发电机时补电站；宽湖 / 宽悬崖按需填海、炸悬崖；见“总线对付地形”“宽湖、宽悬崖” | 默认地图不改地形实机通过：悬崖带上的新总线自配电站、红瓶 0.500/s；自动选原点核对一致、红瓶 0.501/s；湖岸 9 个槽位因进料口跳过；83 格湖只填车道带 884 格、过湖红瓶 0.499/s；68 格悬崖带炸 20 处、车道跨过去；角色 / 虚影模式单测改地形通过；送料换矿区只有离线测试；材料来源没做（instant 不扣，虚影 / 角色靠脚本放箱子） |
| 防线和防御工事 | AI 产线就地围机枪/激光/火焰炮塔（近巢整圈、远巢单侧分级）、连续城墙/闸门/雷达、建好装弹、多弹种升级、战损自动原位补建与一键运维（`plan_defense(action="maintain")`）；矿场与流体水源选址避开虫巢（`nest_clear=128`）；见“防线和防御工事”“矿场选址避开虫巢与分级设防” | 已完成并零作弊实机通过（Mod 0.2.0，Factorio `2.1.24` 原版 `27125` 独立服，`build_mode="character"`, `allow_cheats=False`）：`solar-1` 零震荡完工 + 蓝瓶/炼油/插件 21/21 轮全成 + 5 处阵地 **58 座炮塔**（机枪 27/激光 24/火焰 7，0 缺电、0 缺油、3 轮去重 `dup_steps=0`）+ 角色阵亡 10 秒自动复活保活任务 + 24 虫波次零战损全歼（`kills: 135→159`）+ 实战损毁重建、修 6 塔与 **27/27（100%）穿甲弹升级**一次完成（95.7s，空跑 7.0s）+ 实产蓝瓶 462 并研究完成 `toolbelt`，总线 0 碰撞单电网，物资箱真搬运消耗 13,072 件 |
| F 火车物流 | 2.1 `curved-rail-a/b`、`LuaRailEnd` / `LuaSchedule`、远矿装货站到总线卸货站 1-N-1 双向列车、沿轨供电与 `plan_logistics(kind="trains_status")`；见“火车物流” | 已完成并实机通过（Mod 0.1.19，`sa-f1a.zip`）：579.6 格外自然铜矿，472 格铁轨含 2 处精确 90° 弯道，15/15 采矿机并入主电网 `#5`，1-2-1 列车满载 4,000/4,000 铜矿卸上总线并自动返程第 2 趟；双轨多车信号网与流体罐车、`ghost`/`character` 列车延迟激活已纳入后续单元测试 |
| 流体跨总线与 `ghost` 机器人网大计划 | 竖向地下管道跨总线接入对侧水源/油田；`ghost` 步间同步等待 + 地图扫描识别 AI 虚影 + `execute_plan(options={"action": "ghost_status"})`；见“流体管道跨总线与 ghost 机器人网大计划” | 已完成并实机通过（Mod 0.1.20，`sa-m3a.zip`）：自然北湖跨总线管道注水 16,095.36 且后续跨列建 4 模块/4 车道 0 碰撞；`ghost` 4 步带塔快速机械臂计划 4.8s 下发 641 虚影 + 5 插件代理，真实建设机器人 100% 建完认领（`ai=598, human=0`）、0 加成误差、限速器红线完整、4 级自动投产 |
| SA 太空时代全对齐（Mod 0.2.0） | 全 5 星 + 武装太空平台三大目标全对齐：285/285 全产线、5/5 SA 科技包、14/14 流体、4 大行星电站、全敌对/灾害防御（Tesla/Rocket/Railgun/Artillery/Demolisher/Pentapod/避雷/防冻）、全地形铺地与 3D 高架铁路、3 档武装航行舰；见“太空时代全行星 100% 覆盖” | 已完成并实机通过（Mod 0.2.0，Factorio `2.1.24` 独立 Space Age 服）：离线 **285/285** 产物 0 失败；实机 5 行星 + 3 档武装平台 **45/45 项 100% 通过（61.25s）**，12 套 SA 模板全部 0 冲突建成，Fulgora 100% 避雷与 3D 高架跨浅油海、Gleba 无墙防线实杀 8 只五足兽、Aquilo 两阶段铺地解冻至 0、3 档武装平台零失败复活 |
| 产线效率与占地深度优化 + MIT 公理 10 层解耦 | 4 项产线紧凑化优化（Fulgora 原生统一废料分拣枢纽 + 重油海裂解零假矿、SA 五大机器动态剪枝走廊、超长产线 `max_height=64` 自动折行与二维实验室矩阵、`blocks=True` 公共基础中间品去重）+ MIT 公理设计 10 层严格下三角架构（`server/core`–`server/interface` + 单一事实源 `WorldStore` + 14 个正交原语工具）+ 60 秒上手 CLI（`fai setup`/`doctor`/`pack-mod`）与中英原生 Mod 设置 | 已完成并通过 **192/192** 全计划 `BusManager` 挂载压测（0 错）：Fulgora 电磁瓶 1.0/s 总线长 **759 → 239 格（-68.5%）**、占地 **10,196 → 3,822（-62.5%）**、0 假矿 0 炼油块；20 个 SA 模板总占地 **-35.5%**；原版黄瓶总线长 **-25.8%**；30/s 绿板最大高度 **248 → 46 格（-81.5%）** |
| 零开局燃烧自举 + 终局收尾完善 | 无作弊真·零开局燃烧时代自举（`bootstrap_starter` Phase-0 挖煤到发电与红瓶实验室，通电后一次性移交 `WorldStore`）；配方产能研究加成（`productivity_bonus`）与催化剂质量守恒建模；**2×2（480 MW）核电站**与反应堆堆温红线省燃料控料（`smart_fuel`）；流体罐车铁路（`fluid-wagon` + 泵/储罐装卸站）、`ghost`/`character` 列车延迟激活（`DeferredHook` / `execute_plan(options={"action": "activate_trains"})`）与直轨成对双向信号灯；跨行星货运一键编排（`space_ops(action="setup_route")` + `platform_requests`） | 已完成并全面纳入自动化单元测试与 4 项公理架构守卫（唯一 `ToolRegistry` 14 个正交原语工具在 MCP 与 `fai agent` 间 100% 同源对齐，11 个 Lua 文件 0 禁用写法） |
| E 火箭发射井 + 太空平台 | 火箭零件（太空时代为低密度结构、处理器、火箭燃料各 1 个，50 个零件一枚火箭）、太空平台、白瓶；提前到 D2–D4、F 之前；分 E1 发射井、E2 太空平台、E3 白瓶平台与着陆台；见“火箭发射井” | E1 实机建成、零件攒满两枚火箭的量后井停住（第一个窗口 0.025–0.03 零件/秒，计划 0.05，稳态没测）；途中冶炼缺煤查清是分接煤链的根煤矿挖空，已补矿恢复，并改了选址看储量、`plan_logistics(kind="check_mines")` 报快挖空；E2 太空平台实机通过：第一轮补给站物料靠脚本补；加了中间产物限速和车道实测余量后重来一轮，物料全部由产线产出、平台建成、收集器工作；E3 白瓶平台实机通过：约 0.38 白瓶/秒，落到着陆台上总线；研究中心链吃 6 种包（含白瓶）实机通过，约 0.1/s；补给站按件数放行（定额放行）实机通过：整份清单按数收齐，电炉只多做 2 台、不再堵带 |


## 测试

```bash
.venv/bin/python -m pytest -q    # 全套自动化测试，含架构分层守卫
```

各测试文件覆盖范围、实机校验脚本说明，以及每个子系统的算法原理与实机验证记录，见 [`docs/FEATURES.md`](docs/FEATURES.md)。

## 参与贡献

欢迎各种形式的参与：报 bug、提建议、补产线模板、改文档、帮忙实机测试。

- 开始之前请读 [贡献指南](CONTRIBUTING.md)（[English](CONTRIBUTING.en.md)），里面有开发环境、分层规则、Lua Mod 注意事项和 PR 要求。
- 报问题或提建议请用 [issue 模板](https://github.com/saudademjj/factorio-ai-commander/issues/new/choose)。
- 参与本项目请遵守 [行为准则](CODE_OF_CONDUCT.md)（[English](CODE_OF_CONDUCT.en.md)）。
- 安全问题请按 [安全政策](SECURITY.md)（[English](SECURITY.en.md)）私下报告，不要开公开 issue。

## 许可

代码以 [MIT](LICENSE) 许可发布。Factorio 及其素材归 Wube Software 所有；本项目与 Wube Software 无关，需要自备正版游戏。
