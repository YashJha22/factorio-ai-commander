# Factorio AI Commander — 人类玩家使用说明与命令速查手册

**简体中文** · [English](en/USER_GUIDE.md)

> 把大模型变成你在《异星工厂 2.1》（原版 + 太空时代 Space Age）里的**真·AI 工程师队友**：  
> 它采用 **MIT 公理设计 10 层解耦架构 + 单一世界账本（`WorldStore`）+ 14 个高语义原语工具**，能看懂你的存量工厂、听懂你在游戏聊天里说的话、按地图标记在固定边界领地建厂、自动拉矿/建电站/搞科研/建防线/修炮塔/发火箭上太空，而且**绝不拆你建的任何东西、默认不禁用游戏成就**。

---

## 一、先选一种合作模式

你可以在游戏里随时切换（**设置 → Mod 设置 → 地图**，改完立刻生效，不用重启）：

| 模式 | 玩法体验 | 适合什么时候用 |
|---|---|---|
| **`ghost`（虚影模式，默认）** | AI 只放蓝图虚影（自动带电路线、插件和弹药请求），由建设机器人或你来盖；站台/枢纽建成后自动闭环激活列车与平台虚影 | 最省心、最稳妥，中后期有机器人网时强烈推荐 |
| **`character`（真角色模式）** | AI 拥有独立的虚拟工程师角色，在地图上真走、背材料、自己去箱子拿货/手搓、打落单虫子、遇强敌撤离，阵亡 10 秒后基地复活 | 想要「零作弊真队友」联机开荒体验 |
| **`instant`（沙盒模式）** | 建筑瞬间生成、锅炉自动点火、列车即时启程 | 创意沙盒实验、快速看布局效果 |

> **成就说明**：工具默认使用 Mod 自带的 `/fai` 指令通道（`transport = "fai-command"`），**不会禁用游戏成就**。

---

## 二、60 秒快速安装与启动

前置条件：**Factorio 2.1**（原版或太空时代均可）、**Python 3.11+**。

### 方式 1：一键引导脚本（推荐，最省事）

- **Windows**：直接双击项目里的 `scripts\setup_windows.bat`
- **macOS / Linux**：终端进入项目目录运行：
  ```bash
  ./scripts/setup.sh
  ```

脚本会自动检测 Python、创建独立虚拟环境 `.venv`、安装依赖、把 Mod 装进你的 Factorio `mods/` 目录并自动启用、生成随机 RCON 密码和配置文件，并打印出可直接粘贴的 AI（MCP）配置。

### 方式 2：使用打包好的 Mod 压缩包（适合手动安装或发给联机好友）

运行 `fai pack-mod` 生成官方格式的 Mod 压缩包：

```text
dist/factorio_ai_bridge_<版本>.zip
```

直接把它放进 Factorio 的 `mods` 文件夹即可（**注意**：不要同时保留同名的解压文件夹 `factorio_ai_bridge/`，二选一即可）：

| 平台 | `mods` 目录位置 |
|---|---|
| **macOS** | `~/Library/Application Support/factorio/mods` |
| **Linux** | `~/.factorio/mods` |
| **Windows（Steam / 安装版）** | `%APPDATA%\Factorio\mods` |
| **Windows 便携版** | 游戏根目录下的 `mods`（如 `D:\game\factorio\mods`） |

然后进游戏在 **模组（Mods）** 界面勾选启用 **「异星工厂 AI 工程师桥接（Factorio AI Bridge）」** 并重启游戏。

> **多人联机提醒**：由于 Mod 尚未上架官方门户，**一起联机的每一位好友**都要把同一份 `factorio_ai_bridge_<版本>.zip` 放进自己的 `mods` 目录并启用，否则无法加入房间。Mod 已按确定性联机规范编写并实测无不同步（desync）。

### 方式 3：开启游戏连接并一键体检

1. **启动带 RCON 的游戏**（二选一）：
   - **最简单（在游戏里直接开房）**：安装时允许 `fai setup` 开启客户端本地 RCON（或手动执行 `fai setup --enable-client-rcon`），然后打开 Factorio → **多人游戏 → 主持已保存的游戏**。
   - **专用服务器（适合挂机/多人联机）**：
     - macOS / Linux：`./scripts/start_factorio_rcon.sh ~/saves/你的存档.zip 27015 34197`
     - Windows：`scripts\start_factorio_rcon.bat D:\saves\你的存档.zip 27015 34197`
2. **一键检查是否连通**：
   ```bash
   .venv/bin/fai doctor                 # Windows: .venv\Scripts\fai doctor
   ```
   全部显示 `[OK]` 即大功告成！

### 接入你的 AI（两种自然语言指挥方式，二选一或同时用）

- **方式 A：外部 AI 客户端（MCP）**——适合边玩边在 Claude / Cursor 里看详细规划：
  - **Claude Code**：复制 `fai setup` 打印的 `claude mcp add factorio ...` 一行命令即可；
  - **Claude Desktop / Cursor**：安装时加 `--write-mcp claude-desktop` 或 `--write-mcp cursor` 自动写入（入口模块为 `python -m server.interface.mcp_server` 或 `.venv/bin/fai-mcp`）。
  - MCP 仅暴露 **14 个精炼正交原语工具**（从原先 68 个压缩 78%），模型响应更快、选工具更准、Token 消耗大幅降低。
- **方式 B：游戏内聊天框直呼 `@ai <指令>`（推荐，全程不切出游戏！）**：
  设置任意一家模型 API Key 后启动内置常驻队友 `fai agent`（与 MCP 共享同一份 14 工具注册表，秒级响应 `@ai ` 聊天与受袭/缺电告警）：
  ```bash
  # 示例 1：DeepSeek
  DEEPSEEK_API_KEY=你的Key .venv/bin/fai agent

  # 示例 2：Claude（Anthropic 原生）
  ANTHROPIC_API_KEY=你的Key .venv/bin/fai agent

  # 示例 3：OpenAI / OpenRouter / Gemini / 本地 Ollama
  OPENAI_API_KEY=你的Key .venv/bin/fai agent
  # 本地免费模型：.venv/bin/fai agent --base-url http://localhost:11434/v1 --model qwen2.5:14b

  # 只响应 @ai 聊天 / 终端单次指令 / 终端交互聊天：
  .venv/bin/fai agent --chat-only
  .venv/bin/fai agent --once "帮我看下基地仪表盘和瓶颈"
  .venv/bin/fai agent --repl
  ```

---

## 三、游戏内怎么和 AI 队友配合

### 1. 聊天框直接叫它干活

按回车（或 `~`）打开游戏聊天框，消息以 **`@ai `** 或 **`!ai `** 开头（注意后面有一个空格），AI 会立刻收到并回复：

- `@ai 帮我拉一条每秒 0.5 瓶的绿瓶产线，顺便配好电站和矿场`
- `@ai 先看看我家里现在缺什么，别动我的老厂`
- `@ai 科技研究完了，帮我把已建的产线原地升级`
- `@ai 给我们的产线围一圈带城墙的机枪加火焰炮塔防线`
- `@ai 切换到火山星，查一下毁灭者领地并建一条冶金科学包`
- `@ai 帮我新开一个叫 east_chips 的独立工业区，顺便建一座 mid 档全自动 Bot 商业街`
- `@ai 帮我开 2 个建造工程师负责扩建东区芯片，再开 1 个防御工程师专管北墙补弹维修`
- `@ai 帮我规划一个严格隔离的传说级品质插件 3 独立洗炼块，先告诉我原料倍率再决定建不建`

> **多虚拟工程师主权保证**：AI **绝不会**背着你偷偷多建角色！开启几个虚拟工程师、分别叫什么、负责哪个区域和职责，完全由你明确下令决定。

### 2. 用地图标记「画圈指挥」（强烈推荐！）

按 `M` 打开大地图，点击「添加标记」，在文字里写上下面的标签，AI 就能看懂你的场地规划：

| 地图标记写法 | 作用 | 示例 |
|---|---|---|
| `[AI_ZONE]` | 划出 AI 优先建厂区（默认 64×64） | `[AI_ZONE]` |
| `[AI_ZONE:宽x高]` | 指定大小的 AI 建厂区 | `[AI_ZONE:160x96]` |
| 两个同名 `[AI_ZONE:名字]` | 用两个对角点精确框出任意矩形 AI 区 | 左上角放 `[AI_ZONE:新厂]`，右下角再放一个 `[AI_ZONE:新厂]` |
| `[NO_AI]` / `[NO_AI:宽x高]` | 划出禁建区，AI 的领地、矿场、走廊、防线都会严格绕开 | `[NO_AI:100x80]` |
| `[TAP:物品英文名]` | 把你建好的产线出口分享给 AI 复用，AI 不再重复造上游 | 放在铁板出口传送带上：`[TAP:iron-plate]` |

### 3. 游戏内可视化设置（无需重启实时生效）

打开 **设置 → Mod 设置 → 地图**，可随时调整：

| 设置项 | 默认值 | 说明 |
|---|---|---|
| 默认建造模式 | `ghost` | 在 `ghost`（虚影）/ `character`（真角色）/ `instant`（沙盒）间随时切换 |
| 与玩家建筑的最小安全边距（格） | `2` | AI 施工时自动离你的建筑至少隔开几格（世界账本强校验 ≥ 2） |
| 允许角色作弊动作 | 关闭 | 关闭即严格零作弊；仅沙盒测试时开启 |
| AI 角色自动去材料箱补料 / 缺料手搓 | 开启 | 真角色模式缺料时自动去附近箱子拿货或少量手搓 |
| AI 角色自动迎战与遇强敌撤离 | 开启 | 遇落单虫子反击，遇虫巢/毁灭者/巨步者自动后撤 |
| AI 角色阵亡自动重生延迟（秒） | `10` | 阵亡后自动在基地复活并保留任务队列（`0` 关闭） |
| AI 聊天消息前缀 | `[AI 工程师]` | 自定义 AI 在游戏聊天框的名字前缀 |

---

## 四、全部常用命令速查表

### 1. 游戏内斜杠命令

| 命令 | 权限 | 作用 |
|---|---|---|
| `/fai-status` | 所有玩家 | 一键查看 Mod 版本、当前模式、安全边距、AI 角色位置与状态、施工中/缺料任务数、待处理事件数 |
| `/fai-help` | 所有玩家 | 在聊天框打印快速上手命令和 `[AI_ZONE]` / `[NO_AI]` / `[TAP:...]` 标记用法 |
| `/fai <JSON>` | 仅管理员 / RCON | 底层调试用，直接向 Mod 发送 JSON 请求 |

### 2. 终端 CLI 命令

```bash
# 一键配置 / 自检 / 打包 Mod
.venv/bin/fai setup [-y] [--enable-client-rcon] [--write-mcp claude-desktop|cursor]
.venv/bin/fai doctor [--json]
.venv/bin/fai pack-mod [--out ~/Desktop]

# 启动常驻自然语言队友（监听 @ai 聊天与事件告警）
.venv/bin/fai agent [--chat-only] [--once "..."] [--repl]

# 手动启动 MCP stdio 服务（通常由 Claude / Cursor 自动拉起）
.venv/bin/fai-mcp
# 或: .venv/bin/python -m server.interface.mcp_server

# 底层 RCON 调试
.venv/bin/fai-rcon ping
.venv/bin/fai-rcon call job_status '{}'

# 运行全套单元测试与 4 项 MIT 公理架构守卫
.venv/bin/pytest -q
```

---

## 五、直接复制就能用的 AI 指挥话术（Prompt 示例）

### 开荒与基础生产
- 「这是全新零开局存档，帮我用零作弊真角色从空手挖煤一直自举到蒸汽发电和全自动红瓶产线（`bootstrap_starter`）。」
- 「先看下全局仪表盘和地图标记，别动我现有建筑，在我画的 `[AI_ZONE]` 里建一条 0.5/s 红瓶 + 绿瓶产线。」
- 「帮我算一下每秒 1 个蓝瓶需要多少台机器和原料，先别建。」
- 「帮我开一条 480 MW（2×2）温控省燃料核电全链（含铀矿采矿、离心浓缩、燃料棒、乏燃料后处理和堆温红线控料）。」

### 升级、提速与维护
- 「查一下哪些 AI 矿场快挖空了，挖空的帮我自动就近补新矿。」
- 「把下一档组装机/传送带/机械臂科技排进研究队列；研究完后帮我原地升级全厂并自动同步限速器。」
- 「给 AI 已建的产线智能补装速度/产能插件，并顺便加插件塔，电不够先自动前置补电。」
- 「附近的矿或油不够了，用火车从 2000 格内拉一条 15/s 的铜矿（或原油流体罐车）回总线；车厢建完后自动激活列车跑起来。」
- 「帮我给旧炼油块加装余气出口，防止石油气满了卡死润滑油。」

### 防御与清虫
- 「查看防御状态，给所有 AI 产线补一圈机枪 + 激光 + 火焰炮塔，加双层城墙、闸门和预警雷达。」
- 「一键维护防线：低弹药炮塔补弹并升级穿甲弹，把被虫子打坏的炮塔原地重建并修好。」

### 太空时代（Space Age）与太空平台
- 「建一座火箭发射井，然后规划并帮我发射一个 `science` 白瓶太空平台，落地上总线吃 6 瓶科研。」
- 「切换到 `fulgora`（福尔戈拉）：先铺满 100% 避雷网，建雷电储能电站，再用高架铁路跨浅油海拉废料，拉一条 0.5/s 电磁科学包。」
- 「切换到 `vulcanus`（火山星）：查一下毁灭者领地，建硫酸中和电站，在坐标 `(300, -200)` 外侧布置磁轨炮杀伤阵。」
- 「切换到 `gleba`（格莱巴）：建无墙特斯拉加火箭炮塔防线防踩踏者，拉 0.5/s 农业科学包。」
- 「切换到 `aquilo`（阿奎罗）：先铺平冰平台加混凝土并保证供热不冻僵，建核聚变电站，拉低温科学包。」
- 「用已建好的武装货船一键开通从 `vulcanus` 往 `nauvis` 运送 1000 瓶冶金科学包的跨星自动货运航线。」

---

## 六、常见问题与排障（FAQ）

1. **`fai doctor` 提示 `rcon_tcp` 连不上 `127.0.0.1:27015`**
   - 单人游戏界面默认不开启 RCON，必须走 **多人游戏 → 主持已保存的游戏**（且已跑过 `fai setup --enable-client-rcon` 并重启过游戏），或者使用 `scripts/start_factorio_rcon` 专用服务器启动存档。
2. **提示 `mod_conflict` 或游戏加载了旧版 Mod**
   - 检查 Factorio 的 `mods/` 目录，不要同时保留 `factorio_ai_bridge/` 文件夹和 `factorio_ai_bridge_*.zip` 压缩包，二选一后重启游戏。
3. **真角色模式（`character`）卡着不动 / 提示缺料（`blocked`）**
   - 聊天框输入 `/fai-status` 查看是否缺料；在角色附近（48 格内）放一个装有所需建材的箱子，AI 角色会自动取货继续盖。
4. **从零开局时，蒸汽电站和煤矿死锁**
   - 空手新存档可直接让 AI 执行 `bootstrap_starter(stage="red_science")` 全程零作弊自建热能煤圈与自供煤蒸汽电站；普通计划建电动煤矿时，往第一台锅炉手塞几块煤即可点火。
5. **换了新存档，AI 还记着老存档的总线与领地坐标怎么办？**
   - 新版采用单一事实源 `WorldStore`，所有表面状态统一存在 **`server/worlds/<surface>.world.json`**（无散落多文件）。关闭 MCP / `fai agent` 后备份或删除 `server/worlds/` 目录，重新连接即可从零开始记录新世界！
6. **真角色模式想让 AI 换个重生点或召回身边**
   - 直接对 AI 说「把你的基地重生点设到我身边」或「先停掉手头任务来跟我汇合」，AI 会通过 `manage_engineers(action="control_agent", ...)` 执行 `set_home` / `stop` / `follow`。
