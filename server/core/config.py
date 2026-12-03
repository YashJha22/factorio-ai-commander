"""配置：RCON 连接、调用方式、建造模式、事件防抖阈值、状态文件位置。

读取顺序（后者覆盖前者）：
1. 内置默认值
2. TOML 配置文件：环境变量 FAI_CONFIG 指定，否则 server/config.toml（若存在）
3. 环境变量：FAI_RCON_HOST / FAI_RCON_PORT / FAI_RCON_PASSWORD / FAI_RCON_PASSWORD_FILE /
   FAI_TRANSPORT / FAI_BUILD_MODE / FAI_STATE_FILE
"""

from __future__ import annotations

import os
import tomllib
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, SecretStr, field_validator

SERVER_DIR = Path(__file__).resolve().parent.parent


class BuildMode(str, Enum):
    """建造模式：character 拟真（AI 工程师亲手放）、ghost 虚影（机器人施工）、instant 沙盒直接生成。"""

    CHARACTER = "character"
    GHOST = "ghost"
    INSTANT = "instant"


class Transport(str, Enum):
    """RCON 命令形式。

    silent-command：/silent-command remote.call("factorio_ai_bridge","dispatch",[==[JSON]==])
        任务书规定的方式；第一次执行 Lua 命令会让该存档禁用成就。
    fai-command：/fai JSON —— Mod 注册的自定义命令，不走 Lua 控制台，不影响成就。
    """

    SILENT_COMMAND = "silent-command"
    FAI_COMMAND = "fai-command"


class RconSettings(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=27015, ge=1, le=65535)
    password: SecretStr = SecretStr("")
    connect_timeout_s: float = Field(default=5.0, gt=0)
    timeout_s: float = Field(default=10.0, gt=0)
    transport: Transport = Transport.FAI_COMMAND
    # 单条 RCON 命令最大字节数；超过则分片上传（实测 12 KB 单包可用，默认留足余量）
    max_command_bytes: int = Field(default=8000, ge=1024)
    # 分片上传时每片 JSON 文本的字节数
    chunk_bytes: int = Field(default=6000, ge=512)
    # 断线重连的最大退避秒数
    reconnect_max_backoff_s: float = Field(default=10.0, gt=0)
    # 空响应（游戏吞掉第一条 Lua 命令）时的重发次数
    empty_retries: int = Field(default=2, ge=0, le=5)

    @field_validator("chunk_bytes")
    @classmethod
    def _chunk_fits(cls, v: int, info: Any) -> int:
        limit = info.data.get("max_command_bytes", 8000)
        if v > limit - 512:
            raise ValueError("chunk_bytes 必须比 max_command_bytes 小至少 512 字节")
        return v


class WatchSettings(BaseModel):
    """事件监听：低开销轮询与合并防抖。"""

    poll_interval_s: float = Field(default=0.2, gt=0)
    # 普通事件合并窗口：窗口内到达的事件合并为一次唤醒
    coalesce_window_s: float = Field(default=3.0, ge=0)
    # 同类型唤醒的冷却时间（秒）；聊天不受冷却限制
    type_cooldown_s: dict[str, float] = Field(
        default_factory=lambda: {
            "under_attack": 30.0,
            "entity_destroyed": 30.0,
            "turret_low_ammo": 120.0,
            "defense_damaged": 120.0,
            "low_power": 60.0,
            "agent_threat": 30.0,
            "research_idle": 300.0,
            # Space Age 行星与太空平台灾害防抖
            "entities_frozen": 120.0,
            "lightning_unprotected": 120.0,
            "demolisher_threat": 60.0,
            "spore_attack": 60.0,
            "asteroid_damage": 30.0,
        }
    )
    # 只有这些事件会唤醒大模型；其余只进入下一次仪表盘
    wake_types: list[str] = Field(
        default_factory=lambda: [
            "player_chat",
            "research_finished",
            "research_idle",
            "job_done",
            "job_blocked",
            "job_failed",
            "agent_idle",
            "agent_died",
            "agent_threat",
            "agent_task_failed",
            "under_attack",
            "entity_destroyed",
            "turret_low_ammo",
            "defense_damaged",
            "low_power",
            "entities_frozen",
            "lightning_unprotected",
            "demolisher_threat",
            "spore_attack",
            "asteroid_damage",
        ]
    )
    # 持续缺料：job_blocked 之后超过这么久仍未恢复，再唤醒一次
    missing_materials_rewake_s: float = Field(default=120.0, gt=0)


class AgentSettings(BaseModel):
    """内置自然语言 Agent 守护进程（`fai agent`）配置：监听游戏内 `@ai` 聊天与事件告警并自主调用全部工具。"""

    provider: str = "auto"                  # auto | openai | anthropic | gemini
    model: str = ""                         # 留空按 provider 自动选默认模型
    base_url: str = ""                      # 自定义 API 地址（支持 DeepSeek / OpenRouter / Ollama 等 OpenAI 兼容端点）
    api_key: SecretStr = SecretStr("")      # 留空时从环境变量自动发现
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int = Field(default=8192, ge=128, le=32768)  # 推理型模型（deepseek-v4.1-flash）先输出思考，2048 会被截空
    timeout_s: float = Field(default=90.0, gt=0)
    max_tool_rounds: int = Field(default=12, ge=1, le=40)
    max_history_messages: int = Field(default=40, ge=6, le=200)
    chat_only: bool = False                 # True 时只响应游戏内 @ai/!ai 聊天，不主动响应受袭/缺电等自动告警
    announce_online: bool = True            # 守护进程启动时在游戏聊天框播报上线提示


class Settings(BaseModel):
    rcon: RconSettings = Field(default_factory=RconSettings)
    watch: WatchSettings = Field(default_factory=WatchSettings)
    agent: AgentSettings = Field(default_factory=AgentSettings)
    build_mode: BuildMode = BuildMode.GHOST
    agent_id: str = "main"
    surface: str = "nauvis"
    state_file: Path = SERVER_DIR / "base_state.json"
    dashboard_token_budget: int = Field(default=500, ge=100)
    # 规划前实测总线车道余量：采样几次、隔几秒（server/lane_audit.py）
    lane_samples: int = Field(default=5, ge=1)
    lane_sample_interval_s: float = Field(default=2.0, ge=0)
    # 新开矿场离虫巢（虫巢 / 虫塔）至少多少格；0 关掉。依据见 README“矿场选址避开虫巢”：2.1.24 默认地图实测，
    # 红瓶 0.5/s 一条线（24 座产污染建筑）的污染云只到 64~95 格那一圈区块，吸到污染的虫巢最远 67 格
    nest_clear: int = Field(default=128, ge=0)
    # 传送带/管线遇密集区死锁或超长距离时自动切换 1-N-1 铁路兜底
    rail_fallback: bool = True
    rail_escalation_dist: int = Field(default=500, ge=50)
    # 产线物流偏好：auto（按复杂度与星球自动混排总线/Bot）/ bus / bot
    default_logistics: Literal["auto", "bus", "bot"] = "auto"
    # 单星允许的虚拟 AI 工程师安全上限（实际开启几个、分别干什么完全由玩家显式指定，绝不擅自自动生成）
    max_engineers_per_planet: int = Field(default=8, ge=1, le=32)
    key_items: list[str] = Field(
        default_factory=lambda: [
            "iron-plate",
            "copper-plate",
            "steel-plate",
            "electronic-circuit",
            "automation-science-pack",
            "logistic-science-pack",
        ]
    )


def _deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _parse_int_env(env: dict[str, str], key: str) -> int:
    """Parse an integer environment variable, naming the variable on invalid input."""
    raw = env[key]
    try:
        return int(raw)
    except ValueError as ex:
        raise ValueError(f"Invalid integer for environment variable {key}: {raw!r}") from ex


def load_settings(path: Path | None = None, env: dict[str, str] | None = None) -> Settings:
    """加载配置：默认值 < TOML 文件 < 环境变量。"""
    env = dict(os.environ) if env is None else env
    data: dict[str, Any] = {}
    cfg_path = path or (Path(env["FAI_CONFIG"]) if env.get("FAI_CONFIG") else SERVER_DIR / "config.toml")
    if cfg_path.exists():
        with cfg_path.open("rb") as f:
            data = tomllib.load(f)

    rcon_env: dict[str, Any] = {}
    if env.get("FAI_RCON_HOST"):
        rcon_env["host"] = env["FAI_RCON_HOST"]
    if env.get("FAI_RCON_PORT"):
        rcon_env["port"] = _parse_int_env(env, "FAI_RCON_PORT")
    if env.get("FAI_RCON_PASSWORD"):
        rcon_env["password"] = env["FAI_RCON_PASSWORD"]
    elif env.get("FAI_RCON_PASSWORD_FILE"):
        pw_f = Path(env["FAI_RCON_PASSWORD_FILE"])
        if not pw_f.is_file():
            raise ValueError(f"FAI_RCON_PASSWORD_FILE 指向的密码文件不存在或不可读：{pw_f}")
        try:
            rcon_env["password"] = pw_f.read_text(encoding="utf-8-sig").strip()
        except OSError as ex:
            raise ValueError(f"无法读取 FAI_RCON_PASSWORD_FILE ({pw_f})：{ex}") from ex
    if env.get("FAI_TRANSPORT"):
        rcon_env["transport"] = env["FAI_TRANSPORT"]
    top_env: dict[str, Any] = {}
    if rcon_env:
        top_env["rcon"] = rcon_env
    if env.get("FAI_BUILD_MODE"):
        top_env["build_mode"] = env["FAI_BUILD_MODE"]
    if env.get("FAI_STATE_FILE"):
        top_env["state_file"] = env["FAI_STATE_FILE"]
    if env.get("FAI_NEST_CLEAR"):
        top_env["nest_clear"] = _parse_int_env(env, "FAI_NEST_CLEAR")
    if env.get("FAI_RAIL_FALLBACK"):
        top_env["rail_fallback"] = env["FAI_RAIL_FALLBACK"].strip().lower() in ("1", "true", "yes", "on")
    if env.get("FAI_RAIL_ESCALATION_DIST"):
        top_env["rail_escalation_dist"] = _parse_int_env(env, "FAI_RAIL_ESCALATION_DIST")
    if env.get("FAI_LOGISTICS"):
        top_env["default_logistics"] = env["FAI_LOGISTICS"].strip().lower()
    if env.get("FAI_MAX_ENGINEERS_PER_PLANET"):
        top_env["max_engineers_per_planet"] = _parse_int_env(env, "FAI_MAX_ENGINEERS_PER_PLANET")

    agent_env: dict[str, Any] = {}
    if env.get("FAI_LLM_PROVIDER"):
        agent_env["provider"] = env["FAI_LLM_PROVIDER"].strip().lower()
    if env.get("FAI_LLM_MODEL"):
        agent_env["model"] = env["FAI_LLM_MODEL"].strip()
    if env.get("FAI_LLM_BASE_URL"):
        agent_env["base_url"] = env["FAI_LLM_BASE_URL"].strip()
    if env.get("FAI_LLM_API_KEY"):
        agent_env["api_key"] = env["FAI_LLM_API_KEY"].strip()
    if env.get("FAI_AGENT_CHAT_ONLY"):
        agent_env["chat_only"] = env["FAI_AGENT_CHAT_ONLY"].strip().lower() in ("1", "true", "yes", "on")
    if agent_env:
        top_env["agent"] = agent_env

    # 若未显式提供密码，自动尝试读取配置同目录下的 rcon.pw（fai setup 默认生成，MCP 配置无需手写环境变量）
    merged = _deep_merge(data, top_env)
    rcon_merged = merged.setdefault("rcon", {}) if isinstance(merged.get("rcon"), dict) else {}
    if isinstance(rcon_merged, dict):
        pw_file = rcon_merged.pop("password_file", None)
        if not rcon_merged.get("password"):
            base_dir = cfg_path.parent if cfg_path.exists() else SERVER_DIR
            cand = (Path(pw_file) if pw_file and Path(pw_file).is_absolute()
                    else (base_dir / pw_file if pw_file else base_dir / "rcon.pw"))
            if cand.exists():
                rcon_merged["password"] = cand.read_text(encoding="utf-8-sig").strip()
            merged["rcon"] = rcon_merged
    # 相对路径的状态文件以配置文件所在目录为基准
    sf = merged.get("state_file")
    if isinstance(sf, str) and not Path(sf).is_absolute():
        merged["state_file"] = str((cfg_path.parent if cfg_path.exists() else SERVER_DIR) / sf)
    return Settings.model_validate(merged)
