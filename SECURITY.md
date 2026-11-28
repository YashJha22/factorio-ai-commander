# 安全政策

> English: Please report vulnerabilities privately via **Security → Report a vulnerability** in this repository.
> Do not open a public issue for security problems. Only the latest version on `main` receives fixes.

## 支持的版本

项目还在快速迭代，只对 `main` 分支的最新版本做安全修复。

| 版本 | 是否支持 |
|---|---|
| `main` 最新提交 | ✅ |
| 更早的提交与发布包 | ❌ 请升级到最新版 |

## 如何报告漏洞

**请不要在公开 issue 里报告安全问题。**

在本仓库的 **Security** 页面点 **Report a vulnerability**，提交一份私密报告。这个渠道只有维护者能看到。报告里请尽量写清楚：

- 问题是什么，影响哪个部分（Lua Mod、RCON 客户端、MCP 服务、`fai agent`、安装脚本等）；
- 复现步骤，或能触发问题的最小配置、指令、存档；
- 可能造成的后果，例如泄露密钥、在游戏外执行命令、破坏玩家存档。

维护者会尽快确认收到，与你沟通修复方案，修复发布后在安全通告里致谢（如果你愿意署名）。

## 使用时的安全建议

这个项目通过 RCON 控制游戏，而能连上 RCON 的人可以在服务器上执行任意游戏命令。请注意：

- **不要把 RCON 端口暴露到公网**。默认配置只连 `127.0.0.1`。指挥层和游戏服务器不在同一台机器时，请走内网、VPN 或 SSH 隧道。
- **RCON 密码要足够强，并且不要提交到 Git**。`fai setup` 生成的 `server/rcon.pw` 已在 `.gitignore` 里。
- **大模型 API key 建议放在环境变量里**（如 `OPENAI_API_KEY`、`DEEPSEEK_API_KEY`），不要写进会提交的文件；`server/config.toml` 已在 `.gitignore` 里。
- **默认建造模式是零作弊的**。`instant` 模式会在游戏里直接生成建筑，只在你明确需要时开启。
- **`fai agent` 会把游戏聊天交给大模型处理**。在公开服务器上运行时，任何玩家都能用 `@ai` 给它下指令，请只在信任的玩家之间使用，并留意它的操作。
