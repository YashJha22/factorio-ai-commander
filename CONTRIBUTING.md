# 贡献指南

感谢你愿意为 Factorio AI Commander 出力！无论是报 bug、补一条产线模板、修一处寻路，还是改一个错别字，都欢迎。

> **English speakers:** Issues and pull requests in English are just as welcome as Chinese ones. The short version:
> fork → branch → make your change with tests → `pytest -q` passes → open a PR describing what changed and how you
> verified it (offline tests, and an in-game run if you touched building or the Lua mod). Please read the
> [Code of Conduct](CODE_OF_CONDUCT.md) first and report security issues privately as described in [SECURITY.md](SECURITY.md).

参与本项目即表示你同意遵守[行为准则](CODE_OF_CONDUCT.md)。

## 目录

- [可以怎么帮忙](#可以怎么帮忙)
- [开发环境](#开发环境)
- [项目结构与分层规则](#项目结构与分层规则)
- [改 Lua Mod 要注意的事](#改-lua-mod-要注意的事)
- [测试](#测试)
- [实机验证](#实机验证)
- [提交与 Pull Request](#提交与-pull-request)
- [不要提交的东西](#不要提交的东西)

## 可以怎么帮忙

- **报告问题**：用 [Bug 报告模板](https://github.com/saudademjj/factorio-ai-commander/issues/new/choose) 开 issue。异星工厂的问题很依赖现场，请尽量附上游戏版本、是否开了太空时代、Mod 版本、建造模式和日志。
- **提建议**：想要新产线、新星球支持、新的指挥方式，用功能建议模板说清楚使用场景。
- **改代码**：先看看有没有相关 issue；改动较大（新子系统、改工具接口、改存档结构）请先开 issue 讨论方向，避免白做。
- **改文档**：文档错漏、步骤跑不通、翻译，都可以直接提 PR。

不知道从哪下手？找带 `good first issue` 或 `help wanted` 标签的 issue。

## 开发环境

要求：

- Python 3.11 及以上（CI 在 3.11 和 3.13 上跑）
- 异星工厂 2.1（只跑离线测试时不需要；做实机验证时需要，原版或太空时代均可）

```bash
git clone https://github.com/saudademjj/factorio-ai-commander.git
cd factorio-ai-commander
python -m venv .venv
.venv/bin/pip install -e ".[dev]"        # Windows: .venv\Scripts\pip install -e ".[dev]"
```

要连游戏调试时，再按 [README 的快速上手](README.md#快速上手60-秒-3-步开玩) 跑 `fai setup` 和 `fai doctor`。

## 项目结构与分层规则

项目分两部分：

| 部分 | 位置 | 说明 |
|---|---|---|
| Lua Mod | `mod/factorio_ai_bridge/` | 在游戏里执行：RCON 接口、施工队列、AI 角色、事件队列 |
| Python 指挥层 | `server/` | 在游戏外规划和调度，分 `L0`–`L9` 十层 |

Python 指挥层是**严格下三角**的十层结构，高层可以依赖低层，反过来不行：

```
L0 core → L1 rules → L2 perception → L3 world → L4 geometry → L5 planning
       → L6 logistics → L7 operations → L8 execution → L9 interface
```

几条硬规则，都有自动化测试守着（`tests/test_architecture_axioms.py`、`tests/test_axiomatic_layers.py`、`tests/test_lua_axioms.py`），违反了 CI 会挂：

- 只能 import 同层或更低层的模块。
- `L4 geometry` 是纯函数层：不读写磁盘、不连网络、不依赖 `world`。
- 世界状态只通过 `L3` 的 `WorldStore` 读写，不要在别处另存一份。
- 工具只在 `L9` 的 `ToolRegistry` 里注册一次，MCP 服务和 `fai agent` 都从这里生成，不要两边各写一份。

全局安全约束（C1–C6）是这个项目的底线，改动不能破坏它们，详见 [架构蓝图](docs/AXIOMATIC_DESIGN_BLUEPRINT.md)。最常碰到的两条：

- **C1 安全零破坏**：AI 只在空地或树、石头上施工，和玩家建筑保持安全距离，绝不拆改玩家的实体，避开 `[NO_AI]` 标记。
- **C3 默认零作弊**：默认走 `/fai` 通道、不禁成就；`instant` 建造模式只有玩家明确开启才能用。

## 改 Lua Mod 要注意的事

Mod 运行在多人联机的确定性环境里，规矩比较多：

- **用 2.x 的 API**：状态存 `storage`（不是 1.1 的 `global`），JSON 用 `helpers.*`，原型用 `prototypes.*`。
- **不要破坏联机确定性**：不用 `math.random`（用 `game.create_random_generator`），不用 `game.player`（RCON 和服务器下是 `nil`）。
- **方向用 `defines.direction.*`**：2.x 是 16 方向，不要写死数字，也不要对方向做算术。
- **加了新的 `storage` 字段，要升 `info.json` 里的版本号**。新字段在 `init_storage` 里用 `storage.x = storage.x or {}` 初始化，它只在 `on_init` 和 `on_configuration_changed` 时运行；不升版本，老存档加载后拿不到新字段，会直接报错。
- `info.json` 的 `factorio_version` 写 `"2.1"`，不要写成具体小版本号。
- 改了 Mod 后跑一下 `fai pack-mod`，确认能正常打包。

上面前三条由 `tools/check_lua_api.py` 静态检查，CI 也会跑。如果本地装了游戏，可以用游戏自带的 API 文档做更完整的复核：

```bash
.venv/bin/python tools/check_lua_api.py <游戏目录>/doc-html/runtime-api.json
```

## 测试

```bash
.venv/bin/python -m pytest -q
```

- 全套是离线测试，用假游戏状态驱动，不需要开游戏。全部跑完要十几分钟，开发时可以先只跑相关文件，例如 `pytest -q tests/test_supply.py`。
- 修 bug 请加一个能复现它的测试；加功能请覆盖主要分支。
- 改了规划或布局，相关的布局碰撞、物料流、供电测试（如 `tests/test_layout_collision.py`）都要过。
- CI 会在 Python 3.11 和 3.13 上跑：Lua 禁用写法检查、全套测试、Mod 打包内容一致性检查。

## 实机验证

离线测试能抓住大部分问题，但施工、寻路、物流这类行为最终要在游戏里看。改动涉及下面这些时，请在 PR 里附上实机结果：

- AI 角色施工、寻路、取料
- Lua Mod 的任何改动
- 产线实际产量（比如“红瓶稳定 0.5/s”这类说法）

建议写清楚：游戏版本、是否开太空时代、地图种子或存档、建造模式（`ghost` / `character` / `instant`）、用了哪条指令，以及结果（建成了什么、产量多少、有没有报错）。有截图、录像或日志更好。

没有条件跑实机也没关系，在 PR 里说明“只跑了离线测试”，维护者会帮忙验证。

## 提交与 Pull Request

**分支**：从 `main` 拉分支，名字能看出在做什么就行，例如 `fix/lane-audit-empty-belt`、`feat/gleba-farm-template`。

**提交信息**沿用 [Conventional Commits](https://www.conventionalcommits.org/zh-hans/) 风格，中英文都可以：

```
fix(planning): 车道实测找不到出料机器时按 0 供给计
feat(mod): AI 角色复活时自带手枪和弹匣
docs(readme): 补充 Linux 专用服务器启动方法
```

常用类型：`feat` 新功能、`fix` 修 bug、`perf` 性能、`refactor` 重构、`docs` 文档、`test` 测试、`chore` 杂项。括号里写改动范围，比如 `mod`、`planning`、`logistics`、`agent`。

**PR 要求**：

1. 一个 PR 只做一件事，方便审阅和回滚。
2. 按 PR 模板写清楚改了什么、为什么改、怎么验证的。
3. 用户能感知到的改动，在 [CHANGELOG.md](CHANGELOG.md) 顶部的 `[Unreleased]` 下记一笔（没有这一节就新建）。
4. 改了 Mod 记得升版本号；改了工具参数记得同步 [Agent 指南](docs/AGENT_GUIDE.md)。
5. CI 全绿后等待审阅。审阅意见讨论清楚再改，有不同看法可以直接说。

提交的代码会以本仓库的 [MIT 许可](LICENSE)发布。

## 不要提交的东西

这些文件已经在 `.gitignore` 里，提交前再检查一遍：

- `server/config.toml`（本机配置，可能含大模型 API key）、`*.pw`（RCON 密码）
- 运行时状态：`server/base_state.json`、`server/plans.json`、`server/planets/` 等
- 录像、录屏和大体积存档（`videos/`、`recordings/`）
- 本机路径、内网 IP、服务器地址等个人信息

如果不小心提交了密钥，请立刻作废它，并按 [安全政策](SECURITY.md) 私下告诉维护者。
