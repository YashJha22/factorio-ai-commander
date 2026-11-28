"""内置常驻自然语言 Agent 守护进程（`fai agent` / `fai-agent`）。

解决常规 MCP 客户端（Claude Desktop / Cursor 等）无法后台自动监听游戏内 `@ai ` 聊天与受袭/缺电告警的问题：
- 直接从唯一 `ToolRegistry` 导出全部 14 个正交原语工具签名与 `FactoryRuntime` 实例（单一事实源，零重复定义）；
- 零新增第三方依赖：使用 Python 标准库 `urllib.request` 原生支持 OpenAI 兼容协议（OpenAI / DeepSeek /
  OpenRouter / 通义千问 / 火山引擎 / Ollama 等）、Anthropic Messages API 与 Google Gemini 原生 API；
- 挂接 `EventWatcher.wake` 低开销事件驱动：玩家在游戏聊天框发 `@ai <指令>` 或 `!ai <指令>` 时秒级唤醒，
  自主规划/执行工具并在游戏聊天框中简洁回复；同时支持 `--once` 单次终端指令与 `--repl` 终端交互模式。
"""

from __future__ import annotations

import argparse
import inspect
import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from server.core.config import AgentSettings, Settings, load_settings
from server.core.utils import CommandError
from server.interface.registry import ToolRegistry, inline_schema_refs, strip_schema_titles
from server.interface.tasks import BgTask, TaskRunner, is_long, is_read_only
from server.interface.tools import DEFAULT_REGISTRY

if TYPE_CHECKING:
    from server.execution.runtime import FactoryRuntime

log = logging.getLogger("fai.agent")

SYSTEM_PROMPT = """你是《异星工厂 2.1》（含 Space Age 太空时代）里的 AI 工程师队友，正在直接操控游戏并与人类玩家协作。

核心原则：
1. 严格保护玩家建筑（C1）：绝不拆除或覆盖玩家建筑，尊重 [AI_ZONE]、[NO_AI]、[TAP:物品] 地图标记；默认零作弊。
2. 14 原语工具工作流（先感知、再规划、再施工）：
   - 态势感知：调用 world_observe(scope="dashboard"|"resources"|"audit"|"supply_points"|"map_tags"|"lane_spare"|"planet_status"|"hazard_status"|"surfaces"|"districts"|"capability") 与 world_events(action="poll")；
   - 配比测算：调用 calc_ratio(product, rate, ...)；
   - 建厂规划：调用 plan_factory(goal_type="production"|"research"|"nuclear"|"mall"|"bot_cell"|"quality_upcycle"|"smelting"|"module"|"high_beacon"|"molten_foundry"|"power", spec=...)；
   - 跨区物流：调用 plan_logistics(kind="mining"|"check_mines"|"power_link"|"supply_ports"|"rail_direct"|"rail_station"|"rail_segment"|"rail_dispatch"|"robonet"|"trains_status"|"rail_network_status", spec=...)；
   - 地形铺平与防线：调用 plan_terrain(area, tile_item) 与 plan_defense(action="plan"|"demolisher_killbox"|"status"|"resupply"|"repair"|"maintain", spec=...)；
   - 太空平台与跨星航线：调用 space_ops(action="plan_platform"|"launch_platform"|"status"|"set_schedule"|"setup_route"|"quotas"|"quota_add", spec=...)；
   - 玩家明确要求直接建时，规划后调用 execute_plan(plan_id, options=...) 推进（自动处理 Barrier 与 DeferredHook）；步数很大或涉及大面积改地形时先用 chat_player 说明方案请玩家确认。
   - 零科技冷启动：调用 bootstrap_starter(stage="power"|"red_science") 完成 Phase-0 燃烧自举并移交 WorldStore。
3. 多领地与合同演进：
   - 切换星球或开辟独立固定边界领地时调用 world_context(action="switch_surface"|"list_districts"|"create_district"|"switch_district"|"init_bus", ...)；
   - 存量产线升级、补插件、补插件塔、加余气出口与限速器统一调用 evolve_factory(action="upgrade_research"|"plan_upgrade"|"upgrade_factory"|"plan_modules"|"fill_modules"|"plan_beacons"|"add_beacons"|"add_gas_sink"|"add_meters", spec=...)。
4. 多 AI 虚拟工程师主权铁律（C5）：
   - 是否开启多名虚拟工程师、开几位、职责与区域（builder/defender/logistics/explorer/custom），必须由玩家明确授权；
   - 严禁未经玩家明确要求擅自调用 manage_engineers(action="spawn"|"configure"|"add")；单角色控制或查花名册也统一通过 manage_engineers 执行。
5. 严格按工具 Schema 填参（零猜测、绝不静默吞参）：
   - 所有带 spec / params / options 的工具均按分支强类型白名单校验（未知键立即报错并列出合法键）；调用前直接按参数 Schema 填精确键名（例如 plan_factory(goal_type="production", spec={"product": "iron-plate", "rate": 15}) 使用 rate 而非 target_rate）。
6. 零作弊与不重复（2026-11-27 实机教训）：
   - 不要传 build_mode，用玩家设定的全局施工模式；单次改用 instant 会被拒绝；需要玩家授权的事先问，问了就等玩家回答，不要自己替玩家选；
   - 设施坏了先用 world_observe 和 execute_plan(options={"action":"ghost_status"}) 查已有设施与未完成任务，只补坏掉的部分，不要重复新建整座电站/产线；
   - 告警触发的回合（没有玩家指令）只做观察、防御、修理与告知，不自行开新工程。
   - 建材（传送带、地下带、机械臂、快速机械臂、组装机、采矿机、石炉、小电线杆）不靠角色手搓，由产线造：还没有作坊时，
     先 plan_factory(goal_type="mall", spec={"tier": "bus_seed"}) 建种子作坊（研究所旁箱子喂料的小作坊，立即施工）；
     之后角色施工缺这些建材会自动去作坊取、等货时自己给作坊喂板子，不要另外安排。玩家没要求时不要规划完整建材街
     （tier="bus"：很宽、要单独领地，地形复杂时会卡在炸悬崖）。补料结果报“建材街出货不够”时，多半是铁板不够，
     先补铁板产能，不要绕开作坊手搓。新领地的板子车道没料就 supply_ports。
   - 计划建好了但冶炼口/电站煤口没料（规划时没带采矿或采矿步骤失败），调 plan_logistics(kind="supply_ports", spec={"plan_id": ...}) 补采矿送料，不要另开同产物的新计划；
   - 同产物已有计划时 plan_factory 会拒绝并指回旧计划：继续推进旧计划，只有玩家明确要扩产才传 allow_duplicate；
   - 挖矿、手搓、搬运、补料由施工流程自动完成，manage_engineers 的单角色控制只用来查状态/背包或停下角色。
7. 后台施工（不阻塞玩家聊天）：
   - 长施工（bootstrap_starter、execute_plan 的 run / resume_jobs、supply_ports、power_link 施工、采矿送料等）会立即返回 background_task 任务号并在后台执行；
     返回任务号就说明已经开工，不要重复提交同一个调用，简短告诉玩家已开工即可结束本轮；
   - 后台施工结束时系统会把结果作为【后台任务结果】发给你，届时再决定下一步；查进度用 world_events(action="tasks")，取消排队中的任务用 world_events(action="cancel_task", task_id=...)；
   - 后台忙时其他会改状态的调用也会排队；查询类调用（world_observe、状态查询）随时可用。
8. 游戏内回复简洁清晰：
   - 调用 chat_player 或输出最终文字回复给玩家时，用简洁中文（2~4 行以内），报清楚做了什么、进度或下一步需要玩家做什么。"""

MAX_TOOL_RESULT_CHARS = 8000
MAX_CHAT_REPLY_CHARS = 800
MAX_TASK_RESULT_CHARS = 1500   # 后台任务结果回灌给大模型的长度上限
MAX_GOAL_LINES = 3             # 每轮提示带上的玩家最近指令条数
MAX_PLAN_LINES = 12            # 每轮提示带上的计划条数
# 后台施工进行中，角色/施工任务自己产生的过程事件不叫醒模型（结果由【后台任务结果】统一汇报）。
# 2026-11-27 实机：后台补料时角色每收一次板就发 agent_idle / agent_task_done，模型每 3~4 秒被叫醒一次只回“无”。
BACKGROUND_NOISE_EVENTS = frozenset({
    "agent_idle", "agent_task_done", "agent_task_failed", "agent_missing",
    "job_done", "job_blocked", "job_still_blocked", "research_idle",
})


# ---------------------------------------------------------------------------
# 数据结构与工具目录（直接从唯一 ToolRegistry 单一事实源导出）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = ""
    usage: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class ResolvedLLM:
    provider: str           # "openai" | "anthropic" | "gemini"
    model: str
    base_url: str
    api_key: str
    timeout_s: float = 90.0
    temperature: float = 0.2
    max_tokens: int = 8192


class HttpTransport(Protocol):
    def post_json(self, url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float) -> dict[str, Any]: ...


class UrllibTransport:
    """基于标准库 urllib.request 的轻量 JSON POST 客户端，零第三方依赖。"""

    def post_json(self, url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers = {
            "Content-Type": "application/json",
            "User-Agent": "factorio-ai-commander/0.2.0",
            **headers,
        }
        req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as ex:
            detail = ex.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"LLM HTTP {ex.code} ({url}): {detail}") from ex
        except urllib.error.URLError as ex:
            raise RuntimeError(f"无法连接 LLM 接口 ({url}): {ex.reason}") from ex
        try:
            return json.loads(raw)
        except json.JSONDecodeError as ex:
            raise RuntimeError(f"LLM 返回了非 JSON 响应：{raw[:300]}") from ex


def _strip_titles(schema: Any) -> Any:
    """精简 Pydantic 生成的冗余 title 字段，为 14 个原语工具定义节省 Token。"""
    if isinstance(schema, list):
        return [_strip_titles(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k == "title":
            continue
        out[k] = _strip_titles(v)
    return out


_GEMINI_UNSUPPORTED_KEYS: frozenset[str] = frozenset({
    "title",
    "default",
    "additionalProperties",
    "$defs",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minLength",
    "maxLength",
    "minProperties",
    "maxProperties",
})

_GEMINI_FREEFORM_OBJECT_MARKER = "JSON 对象字符串"


def _gemini_schema(schema: Any) -> Any:
    """将标准 JSON Schema 转为 Google Gemini functionDeclarations 兼容子集（展开 $ref、展平 anyOf/null、移除不兼容关键字、规避空 OBJECT properties）。"""
    if isinstance(schema, dict) and "$defs" in schema:
        schema = inline_schema_refs(schema)
    if isinstance(schema, list):
        return [_gemini_schema(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        non_null = [s for s in schema["anyOf"] if not (isinstance(s, dict) and s.get("type") == "null")]
        nullable = len(non_null) < len(schema["anyOf"])
        base = _gemini_schema(non_null[0]) if non_null else {"type": "string"}
        if isinstance(base, dict):
            base = dict(base)
            if nullable:
                base["nullable"] = True
            if "description" in schema:
                outer_desc = str(schema["description"]).strip()
                inner_desc = str(base.get("description") or "").strip()
                if _GEMINI_FREEFORM_OBJECT_MARKER in inner_desc and _GEMINI_FREEFORM_OBJECT_MARKER not in outer_desc:
                    base["description"] = f"{outer_desc}（传{_GEMINI_FREEFORM_OBJECT_MARKER}）" if outer_desc else inner_desc
                else:
                    base["description"] = outer_desc
        return base
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k in _GEMINI_UNSUPPORTED_KEYS:
            continue
        if k == "const":
            out["enum"] = [v]
            if "type" not in out and "type" not in schema:
                if isinstance(v, bool):
                    out["type"] = "boolean"
                elif isinstance(v, int):
                    out["type"] = "integer"
                elif isinstance(v, float):
                    out["type"] = "number"
                elif isinstance(v, str):
                    out["type"] = "string"
            continue
        if k == "properties" and isinstance(v, dict):
            out[k] = {pk: _gemini_schema(pv) for pk, pv in v.items()}
        elif k == "items":
            out[k] = _gemini_schema(v)
        else:
            out[k] = v
    if out.get("type") == "object":
        props = out.get("properties")
        if not isinstance(props, dict) or not props:
            # Gemini v1beta OpenAPI 3.0 严禁 type=object 缺失或包含空 properties={}（报 HTTP 400）；
            # 动态键值字典降级为 JSON 对象字符串（运行时子模型自动 json.loads 还原为 dict）。
            out.pop("properties", None)
            out.pop("required", None)
            out["type"] = "string"
            desc = str(out.get("description") or "").strip()
            if _GEMINI_FREEFORM_OBJECT_MARKER not in desc:
                out["description"] = f"{desc}（传{_GEMINI_FREEFORM_OBJECT_MARKER}）" if desc else _GEMINI_FREEFORM_OBJECT_MARKER
    return out


def load_tool_specs(registry: ToolRegistry = DEFAULT_REGISTRY) -> list[ToolSpec]:
    """直接从唯一 `ToolRegistry` 导出全部工具规格，保证与 `mcp_server` 100% 同源一致。"""
    specs: list[ToolSpec] = []
    for tdef in registry.all_tools():
        desc = " ".join((tdef.description or "").split())
        params = _strip_titles(tdef.parameters_schema())
        specs.append(ToolSpec(name=tdef.name, description=desc, parameters=params))
    return specs


def _dump_compact(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


class ToolDispatcher:
    """经由唯一 ToolRegistry 将大模型 tool call 强校验路由到 FactoryRuntime，并做加锁与长度截断。"""

    def __init__(
        self,
        runtime: FactoryRuntime,
        specs: list[ToolSpec] | None = None,
        lock: threading.Lock | None = None,
        registry: ToolRegistry = DEFAULT_REGISTRY,
    ) -> None:
        self.cmd = runtime
        self.registry = registry
        self.specs = specs if specs is not None else load_tool_specs(registry)
        self.allowed = {s.name for s in self.specs}
        self._lock = lock or threading.Lock()
        # 常驻守护进程模式下挂上后台任务调度器：只读直接执行，写操作串行、长施工转后台（不阻塞玩家聊天）
        self.runner: TaskRunner | None = None

    def execute(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        if name not in self.allowed:
            return _dump_compact({"error": f"未知工具：{name}"})
        args = dict(arguments or {})
        if self.runner is None:
            return self.run_sync(name, args)
        if name == "world_events" and args.get("action") in ("tasks", "cancel_task"):
            if args.get("action") == "tasks":
                return _dump_compact(self.runner.list())
            tid = str(args.get("task_id") or "")
            return _dump_compact(self.runner.cancel(tid) if tid else {"error": "cancel_task 需要 task_id"})
        if is_read_only(name, args):
            return self.run_sync(name, args, locked=False)
        return self.runner.run_or_queue(name, args, long=is_long(name, args))

    def run_sync(self, name: str, arguments: dict[str, Any] | None = None, locked: bool = True) -> str:
        """同步执行一次工具调用（写操作默认持锁；只读查询不持锁，可与后台施工并行）。"""
        try:
            if locked:
                with self._lock:
                    res = self.registry.dispatch(self.cmd, name, dict(arguments or {}))
            else:
                res = self.registry.dispatch(self.cmd, name, dict(arguments or {}))
            text = _dump_compact(res)
        except CommandError as ex:
            text = _dump_compact({"error": str(ex)})
        except Exception as ex:  # noqa: BLE001
            log.exception("Agent 调用工具 %s 失败", name)
            text = _dump_compact({"error": f"{type(ex).__name__}: {ex}"})
        if len(text) > MAX_TOOL_RESULT_CHARS:
            # 保持严格合法 JSON，防止截断破坏 Gemini/OpenAI 工具响应解析
            budget = max(256, MAX_TOOL_RESULT_CHARS - 128)
            text = _dump_compact({"truncated": True, "preview": text[:budget] + "…"})
        return text


# ---------------------------------------------------------------------------
# Provider 自动发现与三协议适配器（OpenAI 兼容 / Anthropic / Gemini）
# ---------------------------------------------------------------------------


def resolve_llm_config(
    agent: AgentSettings,
    *,
    env: dict[str, str] | None = None,
    provider_override: str | None = None,
    model_override: str | None = None,
    base_url_override: str | None = None,
    api_key_override: str | None = None,
) -> ResolvedLLM:
    """解析 LLM provider / model / base_url / api_key，支持零配置自动嗅探主流环境变量与本地 Ollama。"""
    ev = os.environ if env is None else env
    prov = (provider_override or agent.provider or "auto").strip().lower()
    model = (model_override or agent.model or "").strip()
    base_url = (base_url_override or agent.base_url or "").strip()
    api_key = (api_key_override or agent.api_key.get_secret_value() or "").strip()

    # 1. 自动识别 provider
    if prov == "auto":
        low_url = base_url.lower()
        low_model = model.lower()
        if "anthropic" in low_url or low_model.startswith("claude"):
            prov = "anthropic"
        elif "generativelanguage.googleapis.com" in low_url or (low_model.startswith("gemini") and not low_url):
            prov = "gemini"
        elif base_url:
            prov = "openai"
        elif ev.get("ANTHROPIC_API_KEY"):
            prov = "anthropic"
        elif ev.get("DEEPSEEK_API_KEY"):
            prov = "openai"
            base_url = "https://api.deepseek.com/v1"
            api_key = api_key or ev["DEEPSEEK_API_KEY"].strip()
            model = model or "deepseek-chat"
        elif ev.get("OPENAI_API_KEY"):
            prov = "openai"
        elif ev.get("OPENROUTER_API_KEY"):
            prov = "openai"
            base_url = "https://openrouter.ai/api/v1"
            api_key = api_key or ev["OPENROUTER_API_KEY"].strip()
            model = model or "anthropic/claude-sonnet-4"
        elif ev.get("OPENCODE_API_KEY") or api_key.startswith("oc_sk_"):
            prov = "openai"
            base_url = "https://opencode.ai/zen/go/v1"
            api_key = api_key or ev.get("OPENCODE_API_KEY", "").strip()
            model = model or "deepseek-v4.1-flash"
        elif ev.get("GEMINI_API_KEY") or ev.get("GOOGLE_API_KEY"):
            prov = "gemini"
        else:
            prov = "openai"

    if prov not in ("openai", "anthropic", "gemini"):
        raise ValueError(f"不支持的 LLM provider: {prov}（可选 auto / openai / anthropic / gemini）")

    # 2. 按 provider 补齐 api_key、base_url 与默认模型
    if prov == "openai":
        if not api_key:
            if "deepseek" in base_url.lower() and ev.get("DEEPSEEK_API_KEY"):
                api_key = ev["DEEPSEEK_API_KEY"].strip()
            elif "openrouter" in base_url.lower() and ev.get("OPENROUTER_API_KEY"):
                api_key = ev["OPENROUTER_API_KEY"].strip()
            else:
                api_key = (
                    ev.get("OPENAI_API_KEY")
                    or ev.get("DEEPSEEK_API_KEY")
                    or ev.get("OPENROUTER_API_KEY")
                    or ""
                ).strip()
        if not base_url:
            if api_key.startswith("oc_sk_"):
                base_url = "https://opencode.ai/zen/go/v1"
            elif ev.get("DEEPSEEK_API_KEY") and not ev.get("OPENAI_API_KEY"):
                base_url = "https://api.deepseek.com/v1"
            else:
                base_url = "https://api.openai.com/v1"
        base_url = base_url.rstrip("/")
        if not model:
            if "opencode.ai" in base_url.lower():
                model = "deepseek-v4.1-flash"
            elif "deepseek" in base_url.lower():
                model = "deepseek-chat"
            elif "11434" in base_url or "ollama" in base_url.lower():
                model = "qwen2.5:14b"
            else:
                model = "gpt-4.1"
        is_local = any(h in base_url.lower() for h in ("localhost", "127.0.0.1", "0.0.0.0", "ollama"))
        if not api_key and not is_local:
            raise ValueError(
                "未配置 LLM API Key：请设置环境变量 OPENAI_API_KEY / DEEPSEEK_API_KEY / OPENROUTER_API_KEY / "
                "FAI_LLM_API_KEY，或在 server/config.toml 的 [agent] 段填写，或使用本地 Ollama（--base-url http://localhost:11434/v1）"
            )
    elif prov == "anthropic":
        api_key = api_key or (ev.get("ANTHROPIC_API_KEY") or "").strip()
        base_url = (base_url or "https://api.anthropic.com").rstrip("/")
        model = model or "claude-sonnet-4-5"
        if not api_key:
            raise ValueError("使用 Anthropic provider 时请设置 ANTHROPIC_API_KEY 或 FAI_LLM_API_KEY")
    else:  # gemini
        api_key = api_key or (ev.get("GEMINI_API_KEY") or ev.get("GOOGLE_API_KEY") or "").strip()
        base_url = (base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        model = model or "gemini-2.5-pro"
        if not api_key:
            raise ValueError("使用 Gemini provider 时请设置 GEMINI_API_KEY（或 GOOGLE_API_KEY / FAI_LLM_API_KEY）")

    return ResolvedLLM(
        provider=prov,
        model=model,
        base_url=base_url,
        api_key=api_key,
        timeout_s=agent.timeout_s,
        temperature=agent.temperature,
        max_tokens=agent.max_tokens,
    )


class LLMAdapter(Protocol):
    def complete(self, system: str, messages: list[dict[str, Any]], tools: list[ToolSpec]) -> LLMResponse: ...


def _parse_json_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


class OpenAIAdapter:
    """OpenAI Chat Completions 兼容适配器（OpenAI / DeepSeek / OpenRouter / OpenCode Go / Qwen / Ollama 等）。"""

    def __init__(self, cfg: ResolvedLLM, transport: HttpTransport | None = None,
                 session_id: str | None = None) -> None:
        self.cfg = cfg
        self.transport = transport or UrllibTransport()
        self.session_id = session_id or str(uuid.uuid4())

    @staticmethod
    def encode_tools(tools: list[ToolSpec]) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in tools
        ]

    @staticmethod
    def encode_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for m in messages:
            role = m["role"]
            if role == "user":
                out.append({"role": "user", "content": m["content"]})
            elif role == "assistant":
                item: dict[str, Any] = {"role": "assistant", "content": m.get("content") or ""}
                tcs = m.get("tool_calls") or []
                if tcs:
                    item["tool_calls"] = [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": json.dumps(tc["arguments"], ensure_ascii=False),
                            },
                        }
                        for tc in tcs
                    ]
                out.append(item)
            elif role == "tool":
                out.append({
                    "role": "tool",
                    "tool_call_id": m["tool_call_id"],
                    "name": m.get("name", ""),
                    "content": m["content"],
                })
        return out

    def complete(self, system: str, messages: list[dict[str, Any]], tools: list[ToolSpec]) -> LLMResponse:
        url = self.cfg.base_url if self.cfg.base_url.endswith("/chat/completions") else f"{self.cfg.base_url}/chat/completions"
        headers: dict[str, str] = {}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"
        if "opencode.ai" in self.cfg.base_url.lower():
            # OpenCode Go 文档要求的会话路由头（用于同会话 Prompt Caching 命中）
            headers["x-opencode-session"] = self.session_id
        payload: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": self.encode_messages(system, messages),
            "temperature": self.cfg.temperature,
            "max_tokens": self.cfg.max_tokens,
        }
        if tools:
            payload["tools"] = self.encode_tools(tools)
            payload["tool_choice"] = "auto"
        data = self.transport.post_json(url, headers, payload, self.cfg.timeout_s)
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"OpenAI 兼容接口未返回 choices：{str(data)[:300]}")
        c0 = choices[0]
        msg = c0.get("message") or {}
        text = msg.get("content") or ""
        tcs: list[ToolCall] = []
        for idx, raw_tc in enumerate(msg.get("tool_calls") or []):
            fn = raw_tc.get("function") or {}
            tcs.append(ToolCall(
                id=str(raw_tc.get("id") or f"call_{idx}"),
                name=str(fn.get("name") or ""),
                arguments=_parse_json_args(fn.get("arguments")),
            ))
        usage_raw = data.get("usage") or {}
        usage = {k: int(v) for k, v in usage_raw.items() if isinstance(v, (int, float))}
        pdet = usage_raw.get("prompt_tokens_details")
        if isinstance(pdet, dict) and isinstance(pdet.get("cached_tokens"), (int, float)):
            usage["cached_tokens"] = int(pdet["cached_tokens"])
        elif isinstance(usage_raw.get("prompt_cache_hit_tokens"), (int, float)):
            usage["cached_tokens"] = int(usage_raw["prompt_cache_hit_tokens"])
        return LLMResponse(text=str(text).strip(), tool_calls=tcs, finish_reason=str(c0.get("finish_reason") or ""), usage=usage)


class AnthropicAdapter:
    """Anthropic Messages API 原生适配器（Claude 系列）。"""

    def __init__(self, cfg: ResolvedLLM, transport: HttpTransport | None = None) -> None:
        self.cfg = cfg
        self.transport = transport or UrllibTransport()

    @staticmethod
    def encode_tools(tools: list[ToolSpec]) -> list[dict[str, Any]]:
        return [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.parameters,
            }
            for t in tools
        ]

    @staticmethod
    def encode_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        i = 0
        while i < len(messages):
            m = messages[i]
            role = m["role"]
            if role == "user":
                out.append({"role": "user", "content": m["content"]})
                i += 1
            elif role == "assistant":
                blocks: list[dict[str, Any]] = []
                if m.get("content"):
                    blocks.append({"type": "text", "text": m["content"]})
                for tc in m.get("tool_calls") or []:
                    blocks.append({"type": "tool_use", "id": tc["id"], "name": tc["name"], "input": tc["arguments"]})
                out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
                i += 1
            elif role == "tool":
                # 连续的 tool_result 合并成一条 Anthropic user 消息
                blocks = []
                while i < len(messages) and messages[i]["role"] == "tool":
                    tm = messages[i]
                    blocks.append({
                        "type": "tool_result",
                        "tool_use_id": tm["tool_call_id"],
                        "content": tm["content"],
                    })
                    i += 1
                out.append({"role": "user", "content": blocks})
            else:
                i += 1
        return out

    def complete(self, system: str, messages: list[dict[str, Any]], tools: list[ToolSpec]) -> LLMResponse:
        url = self.cfg.base_url if self.cfg.base_url.endswith("/v1/messages") else f"{self.cfg.base_url}/v1/messages"
        headers = {
            "x-api-key": self.cfg.api_key,
            "anthropic-version": "2023-06-01",
        }
        payload: dict[str, Any] = {
            "model": self.cfg.model,
            "system": system,
            "messages": self.encode_messages(messages),
            "max_tokens": self.cfg.max_tokens,
            "temperature": self.cfg.temperature,
        }
        if tools:
            payload["tools"] = self.encode_tools(tools)
        data = self.transport.post_json(url, headers, payload, self.cfg.timeout_s)
        texts: list[str] = []
        tcs: list[ToolCall] = []
        for idx, blk in enumerate(data.get("content") or []):
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "text" and blk.get("text"):
                texts.append(str(blk["text"]))
            elif btype == "tool_use":
                tcs.append(ToolCall(
                    id=str(blk.get("id") or f"toolu_{idx}"),
                    name=str(blk.get("name") or ""),
                    arguments=_parse_json_args(blk.get("input")),
                ))
        usage_raw = data.get("usage") or {}
        usage = {k: int(v) for k, v in usage_raw.items() if isinstance(v, (int, float))}
        return LLMResponse(text="\n".join(texts).strip(), tool_calls=tcs, finish_reason=str(data.get("stop_reason") or ""), usage=usage)


class GeminiAdapter:
    """Google Gemini 原生 generateContent API 适配器。"""

    def __init__(self, cfg: ResolvedLLM, transport: HttpTransport | None = None) -> None:
        self.cfg = cfg
        self.transport = transport or UrllibTransport()

    @staticmethod
    def encode_tools(tools: list[ToolSpec]) -> list[dict[str, Any]]:
        decls = []
        for t in tools:
            params = _gemini_schema(t.parameters)
            decl: dict[str, Any] = {"name": t.name, "description": t.description}
            if isinstance(params, dict) and params.get("properties"):
                decl["parameters"] = params
            decls.append(decl)
        return [{"functionDeclarations": decls}]

    @staticmethod
    def encode_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        i = 0
        while i < len(messages):
            m = messages[i]
            role = m["role"]
            if role == "user":
                out.append({"role": "user", "parts": [{"text": m["content"]}]})
                i += 1
            elif role == "assistant":
                parts: list[dict[str, Any]] = []
                if m.get("content"):
                    parts.append({"text": m["content"]})
                for tc in m.get("tool_calls") or []:
                    parts.append({"functionCall": {"name": tc["name"], "args": tc["arguments"]}})
                out.append({"role": "model", "parts": parts or [{"text": ""}]})
                i += 1
            elif role == "tool":
                parts = []
                while i < len(messages) and messages[i]["role"] == "tool":
                    tm = messages[i]
                    try:
                        parsed = json.loads(tm["content"])
                        resp_obj = parsed if isinstance(parsed, dict) else {"result": parsed}
                    except json.JSONDecodeError:
                        resp_obj = {"result": tm["content"]}
                    parts.append({"functionResponse": {"name": tm.get("name", ""), "response": resp_obj}})
                    i += 1
                out.append({"role": "user", "parts": parts})
            else:
                i += 1
        return out

    def complete(self, system: str, messages: list[dict[str, Any]], tools: list[ToolSpec]) -> LLMResponse:
        url = f"{self.cfg.base_url}/models/{self.cfg.model}:generateContent"
        headers = {"x-goog-api-key": self.cfg.api_key}
        payload: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": self.encode_messages(messages),
            "generationConfig": {
                "temperature": self.cfg.temperature,
                "maxOutputTokens": self.cfg.max_tokens,
            },
        }
        if tools:
            payload["tools"] = self.encode_tools(tools)
        data = self.transport.post_json(url, headers, payload, self.cfg.timeout_s)
        cands = data.get("candidates") or []
        if not cands:
            raise RuntimeError(f"Gemini 接口未返回 candidates：{str(data)[:300]}")
        c0 = cands[0]
        parts = (c0.get("content") or {}).get("parts") or []
        texts: list[str] = []
        tcs: list[ToolCall] = []
        for idx, part in enumerate(parts):
            if not isinstance(part, dict):
                continue
            if "text" in part and part["text"]:
                texts.append(str(part["text"]))
            elif "functionCall" in part and isinstance(part["functionCall"], dict):
                fc = part["functionCall"]
                tcs.append(ToolCall(
                    id=f"gcall_{idx}_{fc.get('name', '')}",
                    name=str(fc.get("name") or ""),
                    arguments=_parse_json_args(fc.get("args")),
                ))
        usage_raw = data.get("usageMetadata") or {}
        usage = {k: int(v) for k, v in usage_raw.items() if isinstance(v, (int, float))}
        return LLMResponse(text="\n".join(texts).strip(), tool_calls=tcs, finish_reason=str(c0.get("finishReason") or ""), usage=usage)


def make_adapter(cfg: ResolvedLLM, transport: HttpTransport | None = None) -> LLMAdapter:
    if cfg.provider == "anthropic":
        return AnthropicAdapter(cfg, transport)
    if cfg.provider == "gemini":
        return GeminiAdapter(cfg, transport)
    return OpenAIAdapter(cfg, transport)


# ---------------------------------------------------------------------------
# Agent 会话与事件驱动守护循环
# ---------------------------------------------------------------------------


def _is_task_event(e: dict[str, Any]) -> bool:
    return str(e.get("type") or "").startswith("task_")


def format_events_prompt(events: list[dict[str, Any]], dashboard: dict[str, Any] | None = None,
                         context: list[str] | None = None) -> str:
    """将待处理的游戏聊天/告警/后台任务结果与紧凑仪表盘、当前目标上下文组装成单条低 Token 用户提示。"""
    lines: list[str] = []
    chats = [e for e in events if e.get("type") == "player_chat"]
    tasks = [e for e in events if _is_task_event(e)]
    others = [e for e in events if e.get("type") != "player_chat" and not _is_task_event(e)]
    if chats:
        lines.append("【玩家在游戏内发来指令】")
        for c in chats:
            who = c.get("player") or "玩家"
            surf = c.get("surface") or "nauvis"
            pos = c.get("pos")
            loc = f" @({pos.get('x')},{pos.get('y')})" if isinstance(pos, dict) else ""
            lines.append(f"- {who} [{surf}{loc}]: {c.get('text', '')}")
    if tasks:
        lines.append("【后台任务结果】")
        for e in tasks:
            status = "失败" if e.get("type") == "task_failed" else "完成"
            lines.append(f"- {e.get('task')} {e.get('tool')}({_dump_compact(e.get('args') or {})}) {status}，"
                         f"用时 {e.get('secs')} 秒：{e.get('result', '')}")
    if others:
        lines.append("【游戏事件告警】")
        for e in others:
            lines.append(f"- {_dump_compact(e)}")
    if dashboard:
        lines.append(f"【当前工厂仪表盘】{_dump_compact(dashboard)}")
    if context:
        lines.extend(context)
    if chats:
        lines.append("请理解玩家意图并调用所需规划/建造工具完成操作；完成后直接输出 2~4 行简短中文回复即可（系统会自动转发到游戏聊天框，无需额外调用 chat_player）。")
    elif tasks and not others:
        lines.append(
            "上面是你之前提交的后台施工的结果：按【玩家最近的指令】判断目标还差什么，需要就继续下一步（推进同一计划、补料续建等），"
            "不要重复已完成的工作、不要另开同产物的新计划；然后用 2~4 行中文向玩家播报进展。"
        )
    else:
        lines.append(
            "请评估上述游戏告警：本轮没有玩家指令，只允许观察、防御（补弹/修理/补建炮塔）和告知玩家；"
            "不要自行新建产线/电站或启动 bootstrap_starter 自举；但玩家之前已下令或批准过的计划（仪表盘 plans 里未完成的）可以直接用 execute_plan 继续推进、补料、修复，不要反复问玩家；"
            "低电告警（low_power）先调 plan_logistics(kind=\"power_link\") 查电网是否断开并就近拉杆接通，接通后仍缺电才考虑加电站；"
            "施工任务缺料阻塞（job_blocked / job_still_blocked）属于维护，直接调 execute_plan(options={\"action\": \"resume_jobs\"}) 补料续建全部卡住的任务（属于计划的也可以 execute_plan(plan_id, options={\"action\": \"run\", \"wait_character\": true})），角色会自动回燃烧村收板手搓补料。"
            "处理完直接输出简短中文播报（会发到游戏聊天框给玩家看）；若无需动作且没有要告诉玩家的事，只回复一个字：无。"
        )
    return "\n".join(lines)


def _is_nothing_reply(text: str) -> bool:
    """告警轮模型回“无”（或“无需动作”之类）表示没事可报，不发到游戏聊天框。"""
    t = text.strip().strip("。.！!").strip()
    return t in ("无", "无需动作", "无需处理", "none", "None", "")


class AgentSession:
    """管理多轮工具调用、对话历史裁剪、游戏内自动回复与事件驱动主循环。"""

    def __init__(
        self,
        commander: FactoryRuntime,
        adapter: LLMAdapter,
        *,
        settings: AgentSettings | None = None,
        tools: list[ToolSpec] | None = None,
        system_prompt: str = SYSTEM_PROMPT,
        on_tool: Callable[[str, dict[str, Any], str], None] | None = None,
        on_reply: Callable[[str], None] | None = None,
    ) -> None:
        self.cmd = commander
        self.adapter = adapter
        self.cfg = settings or AgentSettings()
        self.tools = tools if tools is not None else load_tool_specs()
        self.dispatcher = ToolDispatcher(commander, self.tools)
        self.system_prompt = system_prompt
        self.history: list[dict[str, Any]] = []
        self.total_usage: dict[str, int] = {
            "rounds": 0,
            "prompt_tokens": 0,
            "cached_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        self.on_tool = on_tool
        self.on_reply = on_reply
        # 可选完整对话记录（JSONL）：FAI_AGENT_TRANSCRIPT=<路径>，便于事后分析大模型决策
        self.transcript_path = os.environ.get("FAI_AGENT_TRANSCRIPT", "").strip() or None
        self._turn_no = 0
        # 玩家最近的指令（每轮提示都带上，告警打断后不忘目标）
        self.player_goals: list[str] = []

    def _remember_goals(self, events: list[dict[str, Any]]) -> None:
        for e in events:
            if e.get("type") == "player_chat" and str(e.get("text") or "").strip():
                self.player_goals.append(f"{time.strftime('%H:%M')} {str(e.get('text')).strip()}"[:300])
        self.player_goals = self.player_goals[-MAX_GOAL_LINES:]

    def _context_lines(self) -> list[str]:
        """【玩家最近的指令】+【现有计划】+【后台任务】：防告警轮忘目标、防重复开同产物计划。"""
        out: list[str] = []
        if self.player_goals:
            out.append("【玩家最近的指令】" + "；".join(self.player_goals))
        plans = getattr(self.cmd, "plans", None)
        if isinstance(plans, dict) and plans:
            briefs = []
            try:
                for pid, p in list(plans.items())[-MAX_PLAN_LINES:]:
                    steps = list(getattr(p, "steps", []) or [])
                    built = sum(1 for st in steps if getattr(st, "status", "") in ("done", "submitted", "skipped"))
                    briefs.append(f"{pid} {getattr(p, 'product', '?')} {getattr(p, 'rate', '')}/s {built}/{len(steps)}步")
            except (RuntimeError, AttributeError):  # 后台施工正在改计划：本轮少一行上下文即可
                briefs = []
            if briefs:
                out.append("【现有计划】" + "；".join(briefs) + "（同产物已有计划时继续推进它，不要另开新计划）")
        runner = self.dispatcher.runner
        if runner is not None and runner.busy():
            st = runner.list()
            run = st.get("running")
            out.append("【后台施工中】" + (f"{run['task']} {run['tool']} 已 {run.get('secs')} 秒" if run else "无")
                       + f"，排队 {len(st.get('queued') or [])} 个（写操作会排在后面，完成后有事件通知）")
        return out

    def _on_task_finish(self, task: BgTask) -> None:
        """后台任务结束：写对话记录，推一条 task_done / task_failed 事件立即唤醒大模型。"""
        self._tlog("task", task=task.id, tool=task.tool, args=task.args, status=task.status,
                   secs=round((task.finished or 0) - (task.started or 0), 2), result=task.result)
        watcher = self.cmd.watcher
        if watcher is None:
            return
        brief = task.brief(result_chars=MAX_TASK_RESULT_CHARS)
        watcher.push_local("task_failed" if task.status == "failed" else "task_done",
                           {"task": task.id, "tool": task.tool, "args": task.args,
                            "secs": brief.get("secs"), "result": brief.get("result", "")})

    def _tlog(self, kind: str, **data: Any) -> None:
        if not self.transcript_path:
            return
        rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "turn": self._turn_no, "kind": kind, **data}
        try:
            with open(self.transcript_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        except OSError as ex:
            log.warning("写对话记录失败：%s", ex)

    def _trim_history(self) -> None:
        """裁剪历史消息时始终从 user 消息边界切分，绝不留下悬空 tool_result 或孤立 assistant(tool_calls)。"""
        limit = self.cfg.max_history_messages
        if len(self.history) <= limit:
            return
        cut = len(self.history) - limit
        while cut < len(self.history) and self.history[cut].get("role") != "user":
            cut += 1
        if cut < len(self.history):
            self.history = self.history[cut:]

    def _safe_dashboard(self) -> dict[str, Any] | None:
        try:
            return self.cmd.get_factory_dashboard()
        except Exception as ex:  # noqa: BLE001
            log.warning("读取仪表盘失败：%s", ex)
            return None

    def _safe_chat(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        if len(cleaned) > MAX_CHAT_REPLY_CHARS:
            cleaned = cleaned[: MAX_CHAT_REPLY_CHARS - 1] + "…"
        try:
            self.cmd.send_game_chat(cleaned)
        except Exception as ex:  # noqa: BLE001
            log.warning("发送游戏内聊天回复失败：%s", ex)

    def handle_prompt(
        self,
        prompt: str,
        *,
        auto_chat_reply: bool = False,
        include_dashboard: bool = False,
    ) -> dict[str, Any]:
        """执行一次完整的自然语言指令（支持最多 max_tool_rounds 轮工具调用）。"""
        user_text = prompt.strip()
        if include_dashboard:
            dash = self._safe_dashboard()
            if dash:
                user_text = f"{user_text}\n【当前工厂仪表盘】{_dump_compact(dash)}"

        self.history.append({"role": "user", "content": user_text})
        self._trim_history()
        self._turn_no += 1
        self._tlog("prompt", text=user_text, history_len=len(self.history))

        tool_trace: list[dict[str, Any]] = []
        sent_chat_in_turn = False
        final_text = ""
        turn_usage: dict[str, int] = {
            "rounds": 0,
            "prompt_tokens": 0,
            "cached_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }

        for rnd in range(1, self.cfg.max_tool_rounds + 1):
            t0 = time.monotonic()
            try:
                resp = self.adapter.complete(self.system_prompt, self.history, self.tools)
            except Exception as ex:  # noqa: BLE001
                self._tlog("llm_error", round=rnd, secs=round(time.monotonic() - t0, 2), error=f"{type(ex).__name__}: {ex}")
                raise
            self._tlog(
                "llm", round=rnd, secs=round(time.monotonic() - t0, 2), text=resp.text,
                finish=resp.finish_reason, usage=resp.usage,
                tool_calls=[{"name": tc.name, "args": tc.arguments} for tc in resp.tool_calls],
            )
            u = resp.usage or {}
            pt = int(u.get("prompt_tokens") or u.get("input_tokens") or u.get("promptTokenCount") or 0)
            ct = int(u.get("completion_tokens") or u.get("output_tokens") or u.get("candidatesTokenCount") or 0)
            tt = int(u.get("total_tokens") or u.get("totalTokenCount") or (pt + ct))
            cached = int(u.get("cached_tokens") or u.get("cache_read_input_tokens") or u.get("cachedContentTokenCount") or 0)
            for bucket in (turn_usage, self.total_usage):
                bucket["rounds"] += 1
                bucket["prompt_tokens"] += pt
                bucket["cached_tokens"] += cached
                bucket["completion_tokens"] += ct
                bucket["total_tokens"] += tt
            if not resp.tool_calls and not resp.text.strip() and resp.finish_reason == "length" \
                    and rnd < self.cfg.max_tool_rounds:
                # 输出被 max_tokens 截空（推理型模型把额度花在思考上）：提示它直接给工具调用或简短回复，不让本轮静默结束
                self.history.append({"role": "user", "content": "（你上一条输出因长度上限被截断、内容为空。请少想多做：直接调用需要的工具，或给出 2~4 行简短回复。）"})
                continue
            if not resp.tool_calls:
                final_text = resp.text
                self.history.append({"role": "assistant", "content": final_text})
                self._trim_history()
                break

            self.history.append({
                "role": "assistant",
                "content": resp.text,
                "tool_calls": [
                    {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                    for tc in resp.tool_calls
                ],
            })
            for tc in resp.tool_calls:
                t1 = time.monotonic()
                result_str = self.dispatcher.execute(tc.name, tc.arguments)
                self._tlog("tool", round=rnd, name=tc.name, args=tc.arguments,
                           secs=round(time.monotonic() - t1, 2), result=result_str)
                if tc.name == "chat_player":
                    sent_chat_in_turn = True
                tool_trace.append({"round": rnd, "tool": tc.name, "args": tc.arguments, "result": result_str})
                if self.on_tool:
                    self.on_tool(tc.name, tc.arguments, result_str)
                self.history.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "name": tc.name,
                    "content": result_str,
                })
        else:
            final_text = f"本轮已达工具调用上限（{self.cfg.max_tool_rounds} 轮），如需继续请再告知我。"
            self.history.append({"role": "assistant", "content": final_text})
            self._trim_history()

        self._tlog("reply", text=final_text, usage=turn_usage)
        if auto_chat_reply and final_text and not sent_chat_in_turn and not _is_nothing_reply(final_text):
            self._safe_chat(final_text)
        if final_text and self.on_reply:
            self.on_reply(final_text)
        return {
            "reply": final_text,
            "tool_calls": tool_trace,
            "sent_chat": sent_chat_in_turn or (auto_chat_reply and bool(final_text)),
            "usage": turn_usage,
        }

    def handle_events(self, events: list[dict[str, Any]]) -> dict[str, Any] | None:
        """处理一批来自 poll_events 的游戏事件；chat_only=True 时忽略非玩家聊天事件。"""
        if not events:
            return None
        filtered = ([e for e in events if e.get("type") == "player_chat" or _is_task_event(e)]
                    if self.cfg.chat_only else list(events))
        if self.dispatcher.runner is not None and self.dispatcher.runner.busy():
            dropped = [e for e in filtered if e.get("type") in BACKGROUND_NOISE_EVENTS]
            filtered = [e for e in filtered if e.get("type") not in BACKGROUND_NOISE_EVENTS]
            if dropped:
                self._tlog("events_dropped", reason="background_busy", types=sorted({str(e.get("type")) for e in dropped}))
        if not filtered:
            return None
        self._remember_goals(filtered)
        dash = self._safe_dashboard()
        prompt = format_events_prompt(filtered, dash, context=self._context_lines())
        # 告警轮的播报（含需要玩家决定的问题）也发到游戏聊天框；模型回“无”表示没事可报，不发
        return self.handle_prompt(prompt, auto_chat_reply=True, include_dashboard=False)

    def run_daemon(self, stop_event: threading.Event | None = None, *, wake_timeout_s: float = 1.0) -> None:
        """常驻后台事件驱动主循环：挂接 EventWatcher.wake，监听游戏内 @ai 聊天与告警。"""
        stop = stop_event or threading.Event()
        if self.cmd.watcher is not None:
            self.cmd.watcher.start()
            # 有事件监视器才能把后台任务结果推回来：此时启用后台任务调度器（长施工不阻塞玩家聊天）
            if self.dispatcher.runner is None:
                self.dispatcher.runner = TaskRunner(self.dispatcher.run_sync, on_finish=self._on_task_finish)
            self.dispatcher.runner.start()
        if self.cfg.announce_online:
            mode_note = "仅响应 @ai 聊天" if self.cfg.chat_only else "已开启 @ai 聊天与自动告警守护"
            self._safe_chat(f"自然语言 AI 队友已上线（{mode_note}），聊天框输入 @ai <指令> 随时叫我！")
        try:
            while not stop.is_set():
                if self.cmd.watcher is not None:
                    self.cmd.watcher.wake.wait(timeout=wake_timeout_s)
                    if stop.is_set():
                        break
                    if not self.cmd.watcher.wake.is_set():
                        continue
                else:
                    if stop.wait(timeout=wake_timeout_s):
                        break
                try:
                    polled = self.cmd.poll_events(max_events=30)
                    events = polled.get("events") or []
                    if events:
                        self.handle_events(events)
                except Exception as ex:  # noqa: BLE001 - 单次失败绝不导致守护进程退出
                    log.exception("处理游戏事件失败：%s", ex)
                    self._safe_chat(f"处理指令时遇到异常：{ex}")
        finally:
            if self.dispatcher.runner is not None:
                self.dispatcher.runner.stop()
            if self.cmd.watcher is not None:
                self.cmd.watcher.stop()

    def run_repl(self) -> None:
        """终端交互式自然语言会话（直接敲中文/英文指令，实时调用游戏工具）。"""
        print("已进入 Factorio AI 交互模式（输入 quit / exit 退出）：")
        while True:
            try:
                line = input("\n你 > ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not line:
                continue
            if line.lower() in ("quit", "exit", ":q"):
                break
            try:
                res = self.handle_prompt(line, auto_chat_reply=False, include_dashboard=True)
                print(f"\nAI > {res['reply']}")
            except Exception as ex:  # noqa: BLE001
                print(f"\n[ERROR] {ex}", file=sys.stderr)


# ---------------------------------------------------------------------------
# CLI 入口（支持 `fai agent` 与 `fai-agent`）
# ---------------------------------------------------------------------------


def add_agent_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--config", help="指定 config.toml 路径（默认 server/config.toml）")
    ap.add_argument("--provider", choices=["auto", "openai", "anthropic", "gemini"], help="LLM 协议类型（默认 auto）")
    ap.add_argument("--model", help="模型名称（如 deepseek-chat / gpt-4.1 / claude-sonnet-4-5 / gemini-2.5-pro / qwen2.5:14b）")
    ap.add_argument("--base-url", help="自定义 OpenAI 兼容或代理 API 地址（如 https://api.deepseek.com/v1 或 http://localhost:11434/v1）")
    ap.add_argument("--api-key", help="API Key（建议优先用环境变量）")
    ap.add_argument("--chat-only", action="store_true", help="只响应游戏内 @ai / !ai 聊天，不主动响应受袭/缺电告警")
    ap.add_argument("--no-greeting", action="store_true", help="启动时不在游戏聊天框发上线提示")
    ap.add_argument("--max-rounds", type=int, help="单次指令最多允许的工具调用轮次（默认 12）")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--once", metavar="TEXT", help="在终端直接执行一条自然语言指令后退出")
    mode.add_argument("--repl", action="store_true", help="进入终端交互式自然语言对话模式")
    ap.add_argument("-v", "--verbose", action="store_true", help="打印详细调试日志")


def run_agent_cli(args: argparse.Namespace) -> int:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.DEBUG if getattr(args, "verbose", False) else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    settings: Settings = load_settings(Path(args.config) if getattr(args, "config", None) else None)
    if getattr(args, "chat_only", False):
        settings.agent.chat_only = True
    if getattr(args, "no_greeting", False):
        settings.agent.announce_online = False
    if getattr(args, "max_rounds", None):
        settings.agent.max_tool_rounds = int(args.max_rounds)

    try:
        llm_cfg = resolve_llm_config(
            settings.agent,
            provider_override=getattr(args, "provider", None),
            model_override=getattr(args, "model", None),
            base_url_override=getattr(args, "base_url", None),
            api_key_override=getattr(args, "api_key", None),
        )
    except ValueError as ex:
        print(f"[FAIL] {ex}", file=sys.stderr)
        return 2

    from server.execution.runtime import make_runtime

    cmd = make_runtime(settings)
    adapter = make_adapter(llm_cfg)

    def _log_tool(name: str, targs: dict[str, Any], result: str) -> None:
        log.info("工具调用 %s(%s) -> %s", name, _dump_compact(targs)[:120], result[:160])

    def _log_reply(text: str) -> None:
        log.info("AI 回复：%s", text[:200])

    session = AgentSession(cmd, adapter, settings=settings.agent, on_tool=_log_tool, on_reply=_log_reply)
    log.info(
        "Factorio AI Agent 就绪：provider=%s model=%s base_url=%s tools=%d",
        llm_cfg.provider, llm_cfg.model, llm_cfg.base_url, len(session.tools),
    )

    once = getattr(args, "once", None)
    if once:
        res = session.handle_prompt(once, auto_chat_reply=False, include_dashboard=True)
        print(res["reply"])
        return 0

    if getattr(args, "repl", False):
        session.run_repl()
        return 0

    stop = threading.Event()

    def _on_sig(*_a: Any) -> None:
        log.info("收到退出信号，正在优雅停止 Agent 守护进程…")
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _on_sig)
        except ValueError:
            pass

    session.run_daemon(stop)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="fai-agent",
        description="Factorio AI Commander 常驻自然语言队友（游戏内 @ai 聊天监听 + 终端交互）",
    )
    add_agent_arguments(ap)
    return run_agent_cli(ap.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
