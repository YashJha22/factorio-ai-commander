"""内置自然语言 Agent 守护进程（`server/agent_loop.py` / `fai agent`）单元测试。"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from server.interface.agent_loop import (
    AgentSession,
    AnthropicAdapter,
    GeminiAdapter,
    OpenAIAdapter,
    ToolDispatcher,
    _gemini_schema,
    format_events_prompt,
    load_tool_specs,
    make_adapter,
    resolve_llm_config,
)
from server.interface.cli import build_parser
from server.execution.runtime import FactoryRuntime as Commander
from server.core.config import AgentSettings, Settings, WatchSettings, load_settings
from server.perception.watcher import EventWatcher
from server.rules.gamedata import bundled


class _MockTransport:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def post_json(self, url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        self.calls.append({"url": url, "headers": headers, "payload": payload, "timeout_s": timeout_s})
        if not self.responses:
            raise AssertionError("MockTransport 响应队列已空")
        return self.responses.pop(0)


class _FakeBridge:
    def __init__(self, events: list[dict[str, Any]] | None = None) -> None:
        self.events = list(events or [])
        self.chats: list[str] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = dict(args or {})
        self.calls.append((cmd, args))
        if cmd == "events_summary":
            return {"pending": len(self.events)}
        if cmd == "poll_events":
            out = list(self.events)
            self.events.clear()
            return {"events": out}
        if cmd == "chat_reply":
            self.chats.append(str(args.get("message") or ""))
            return {"sent": True}
        if cmd == "get_state":
            return {"tick": 3600, "surface": "nauvis", "players": 1, "research": {}, "power": {"satisfaction": 1.0}}
        if cmd == "ping":
            return {"mod": "0.2.0", "base": "2.1.24", "tick": 3600}
        return {}


def _make_commander(tmp_path: Path, bridge: _FakeBridge, *, with_watcher: bool = False) -> Commander:
    s = Settings(
        state_file=tmp_path / "base_state.json",
        watch=WatchSettings(poll_interval_s=0.02, coalesce_window_s=0.0),
    )
    watch_bridge = bridge if with_watcher else None
    cmd = Commander(s, bridge, watch_bridge=watch_bridge, data=bundled())
    cmd.live = True
    return cmd


def test_load_tool_specs_covers_all_mcp_tools_and_encoders() -> None:
    specs = load_tool_specs()
    names = {s.name for s in specs}
    assert len(specs) == 14
    for required in (
        "world_observe", "world_events", "world_context", "calc_ratio",
        "plan_factory", "plan_logistics", "plan_terrain", "plan_defense",
        "evolve_factory", "space_ops", "execute_plan", "bootstrap_starter",
        "manage_engineers", "chat_player",
    ):
        assert required in names
    # 冗余 title 已被剥离
    for s in specs:
        assert "title" not in s.parameters

    # OpenAI / Anthropic / Gemini 三种工具定义均可无错生成
    oa = OpenAIAdapter.encode_tools(specs)
    an = AnthropicAdapter.encode_tools(specs)
    gm = GeminiAdapter.encode_tools(specs)
    assert len(oa) == 14 and oa[0]["type"] == "function"
    assert len(an) == 14 and "input_schema" in an[0]
    assert len(gm) == 1 and len(gm[0]["functionDeclarations"]) == 14

    # Gemini schema 展平 anyOf/null 并去掉 default/title；无固定属性的自由 object 降级为 JSON 字符串（避免 v1beta 400）
    g_param = _gemini_schema({"anyOf": [{"type": "string"}, {"type": "null"}], "default": None, "title": "Furnace"})
    assert g_param == {"type": "string", "nullable": True}
    g_free_obj = _gemini_schema({"type": "object", "additionalProperties": {"type": "integer"}, "minProperties": 1})
    assert g_free_obj["type"] == "string" and "properties" not in g_free_obj and "minProperties" not in g_free_obj

    # 强类型分支子模型 Schema 已同源透出到 OpenAI / Anthropic / Gemini（不再是空 spec: {}）
    oa_pf = next(t["function"]["parameters"] for t in oa if t["function"]["name"] == "plan_factory")
    assert oa_pf["properties"]["spec"]["additionalProperties"] is False
    assert {"product", "rate", "tech", "target_mw"} <= set(oa_pf["properties"]["spec"]["properties"])
    gm_pf = next(d["parameters"] for d in gm[0]["functionDeclarations"] if d["name"] == "plan_factory")
    assert {"product", "rate", "tech", "target_mw"} <= set(gm_pf["properties"]["spec"]["properties"])
    assert "additionalProperties" not in gm_pf["properties"]["spec"]


def test_resolve_llm_config_auto_detection() -> None:
    # DeepSeek 自动嗅探
    ds = resolve_llm_config(AgentSettings(), env={"DEEPSEEK_API_KEY": "sk-ds"})
    assert ds.provider == "openai" and "deepseek.com" in ds.base_url and ds.model == "deepseek-chat" and ds.api_key == "sk-ds"

    # Anthropic 自动嗅探
    cl = resolve_llm_config(AgentSettings(), env={"ANTHROPIC_API_KEY": "sk-ant"})
    assert cl.provider == "anthropic" and cl.model.startswith("claude") and cl.api_key == "sk-ant"

    # OpenAI 自动嗅探
    oa = resolve_llm_config(AgentSettings(), env={"OPENAI_API_KEY": "sk-oa"})
    assert oa.provider == "openai" and "openai.com" in oa.base_url and oa.api_key == "sk-oa"

    # OpenRouter 自动嗅探
    orr = resolve_llm_config(AgentSettings(), env={"OPENROUTER_API_KEY": "sk-or"})
    assert orr.provider == "openai" and "openrouter.ai" in orr.base_url and orr.api_key == "sk-or"

    # Gemini 自动嗅探
    gm = resolve_llm_config(AgentSettings(), env={"GEMINI_API_KEY": "gm-key"})
    assert gm.provider == "gemini" and gm.model.startswith("gemini") and gm.api_key == "gm-key"

    # 本地 Ollama 无需 API Key
    ol = resolve_llm_config(AgentSettings(base_url="http://localhost:11434/v1"), env={})
    assert ol.provider == "openai" and ol.model == "qwen2.5:14b" and ol.api_key == ""

    # OpenCode Go 密钥自动嗅探 + x-opencode-session 头 + cached_tokens 统计
    oc = resolve_llm_config(AgentSettings(api_key="oc_sk_demo_key"), env={})
    assert oc.provider == "openai" and oc.base_url == "https://opencode.ai/zen/go/v1" and oc.model == "deepseek-v4.1-flash"
    tr_oc = _MockTransport([{
        "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        "usage": {
            "prompt_tokens": 10000,
            "completion_tokens": 50,
            "total_tokens": 10050,
            "prompt_tokens_details": {"cached_tokens": 9000},
        },
    }])
    ad_oc = OpenAIAdapter(oc, tr_oc, session_id="sess-test-123")
    r_oc = ad_oc.complete("sys", [{"role": "user", "content": "hi"}], [])
    assert tr_oc.calls[0]["headers"]["x-opencode-session"] == "sess-test-123"
    assert r_oc.usage["cached_tokens"] == 9000

    # 远程端点无 Key 给出清晰报错
    with pytest.raises(ValueError, match="API Key"):
        resolve_llm_config(AgentSettings(), env={})


def test_openai_multi_turn_tool_calling_and_auto_chat_reply(tmp_path: Path) -> None:
    bridge = _FakeBridge()
    cmd = _make_commander(tmp_path, bridge)
    cfg = resolve_llm_config(AgentSettings(provider="openai", model="gpt-4.1", api_key="sk-test"), env={})
    transport = _MockTransport([
        {
            "choices": [{
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "calc_ratio",
                            "arguments": json.dumps({"product": "iron-gear-wheel", "rate": 2.0}),
                        },
                    }],
                },
            }],
        },
        {
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": "每秒 2 个齿轮大约需要 1 台 2 型组装机和 4 铁板/秒。",
                },
            }],
        },
    ])
    session = AgentSession(cmd, make_adapter(cfg, transport))
    res = session.handle_prompt("算一下每秒 2 个齿轮要什么配置", auto_chat_reply=True)

    assert "齿轮" in res["reply"]
    assert len(res["tool_calls"]) == 1
    assert res["tool_calls"][0]["tool"] == "calc_ratio"
    parsed_res = json.loads(res["tool_calls"][0]["result"])
    assert parsed_res["steps"][0][0] == "iron-gear-wheel"
    assert parsed_res["inputs"]["iron-plate"] == 4.0
    # 未显式调 send_game_chat 时，auto_chat_reply 自动把最终回复发回游戏聊天框
    assert res["sent_chat"] is True
    assert bridge.chats == ["每秒 2 个齿轮大约需要 1 台 2 型组装机和 4 铁板/秒。"]
    # 第二次请求包含 tool 角色结果
    second_msgs = transport.calls[1]["payload"]["messages"]
    assert any(m["role"] == "tool" and m["tool_call_id"] == "call_1" for m in second_msgs)


def test_anthropic_adapter_groups_parallel_tool_results(tmp_path: Path) -> None:
    bridge = _FakeBridge()
    cmd = _make_commander(tmp_path, bridge)
    cfg = resolve_llm_config(AgentSettings(provider="anthropic", model="claude-sonnet-4-5", api_key="sk-ant"), env={})
    transport = _MockTransport([
        {
            "stop_reason": "tool_use",
            "content": [
                {"type": "text", "text": "先看仪表盘并回复玩家。"},
                {"type": "tool_use", "id": "tu_1", "name": "world_observe", "input": {"scope": "dashboard"}},
                {"type": "tool_use", "id": "tu_2", "name": "chat_player", "input": {"message": "正在巡检基地！"}},
            ],
        },
        {
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "巡检完成，一切正常。"}],
        },
    ])
    session = AgentSession(cmd, make_adapter(cfg, transport))
    res = session.handle_prompt("看看家里怎么样", auto_chat_reply=True)

    assert res["reply"] == "巡检完成，一切正常。"
    assert len(res["tool_calls"]) == 2
    # 本轮模型已显式调用 send_game_chat，不再重复自动发第二条
    assert bridge.chats == ["正在巡检基地！"]
    # Anthropic 要求连续多个 tool_result 合并在同一条 user 消息中
    second_msgs = transport.calls[1]["payload"]["messages"]
    tool_user_msg = second_msgs[-1]
    assert tool_user_msg["role"] == "user" and isinstance(tool_user_msg["content"], list)
    assert [b["tool_use_id"] for b in tool_user_msg["content"]] == ["tu_1", "tu_2"]
    assert transport.calls[0]["headers"]["x-api-key"] == "sk-ant"


def test_gemini_adapter_function_call_roundtrip(tmp_path: Path) -> None:
    bridge = _FakeBridge()
    cmd = _make_commander(tmp_path, bridge)
    cfg = resolve_llm_config(AgentSettings(provider="gemini", model="gemini-2.5-pro", api_key="gm-key"), env={})
    transport = _MockTransport([
        {
            "candidates": [{
                "finishReason": "STOP",
                "content": {
                    "role": "model",
                    "parts": [{"functionCall": {"name": "calc_ratio", "args": {"product": "electronic-circuit", "rate": 1.0}}}],
                },
            }],
        },
        {
            "candidates": [{
                "finishReason": "STOP",
                "content": {
                    "role": "model",
                    "parts": [{"text": "每秒 1 块绿板配置已算好。"}],
                },
            }],
        },
    ])
    session = AgentSession(cmd, make_adapter(cfg, transport))
    res = session.handle_prompt("算绿板 1/s")
    assert "绿板" in res["reply"]
    assert len(res["tool_calls"]) == 1
    assert ":generateContent" in transport.calls[0]["url"]
    assert transport.calls[0]["headers"]["x-goog-api-key"] == "gm-key"
    second_contents = transport.calls[1]["payload"]["contents"]
    assert second_contents[-1]["parts"][0]["functionResponse"]["name"] == "calc_ratio"


def test_daemon_wakes_on_in_game_chat_and_respects_chat_only(tmp_path: Path) -> None:
    bridge = _FakeBridge(events=[
        {"type": "low_power", "tick": 100, "seq": 1, "prio": 2, "data": {"sat": 0.6}},
        {"type": "player_chat", "tick": 120, "seq": 2, "prio": 3, "data": {"player": "Alice", "surface": "nauvis", "pos": {"x": 10, "y": -5}, "text": "帮我看看电够不够"}},
    ])
    cmd = _make_commander(tmp_path, bridge, with_watcher=True)
    cfg = resolve_llm_config(AgentSettings(provider="openai", model="gpt-4.1", api_key="sk-test"), env={})
    transport = _MockTransport([
        {
            "choices": [{
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "Alice 你好，刚查过目前供电正常！"},
            }],
        },
    ])
    replied = threading.Event()
    session = AgentSession(
        cmd,
        make_adapter(cfg, transport),
        settings=AgentSettings(chat_only=True, announce_online=True),
        on_reply=lambda _t: replied.set(),
    )
    stop = threading.Event()
    t = threading.Thread(target=session.run_daemon, kwargs={"stop_event": stop, "wake_timeout_s": 0.05}, daemon=True)
    t.start()
    try:
        assert replied.wait(timeout=3.0), "守护进程未在规定时间内响应游戏内 @ai 聊天"
    finally:
        stop.set()
        t.join(timeout=2.0)

    # chat_only=True：过滤掉 low_power，只把 player_chat 发给模型，并在游戏内播报上线 + 回复玩家
    prompt_sent = transport.calls[0]["payload"]["messages"][1]["content"]
    assert "Alice" in prompt_sent and "帮我看看电够不够" in prompt_sent
    assert "low_power" not in prompt_sent
    assert len(bridge.chats) == 2
    assert "已上线" in bridge.chats[0]
    assert "Alice" in bridge.chats[1]


def test_history_trim_max_rounds_and_dispatcher_guards(tmp_path: Path) -> None:
    bridge = _FakeBridge()
    cmd = _make_commander(tmp_path, bridge)
    disp = ToolDispatcher(cmd)

    # 未知工具与多余幻觉参数保护（Pydantic extra="forbid" 明确拦截幻觉参数并返回纠偏提示）
    assert "未知工具" in disp.execute("not_a_real_tool", {})
    bad_json = json.loads(disp.execute("calc_ratio", {"product": "iron-gear-wheel", "rate": 1.0, "hallucinated_param": 123}))
    assert "error" in bad_json and "参数校验失败" in bad_json["error"]
    # spec 内部未知键同样严格拦截并给出合法键清单（杜绝静默吞参）
    bad_spec_json = json.loads(disp.execute("plan_factory", {"goal_type": "production", "spec": {"product": "iron-plate", "target_rate": 15}}))
    assert "error" in bad_spec_json and "target_rate" in bad_spec_json["error"] and "允许的键" in bad_spec_json["error"]
    ok_json = json.loads(disp.execute("calc_ratio", {"product": "iron-gear-wheel", "rate": 1.0}))
    assert ok_json["steps"][0][0] == "iron-gear-wheel"

    # max_tool_rounds 防止死循环
    cfg = resolve_llm_config(AgentSettings(provider="openai", model="gpt-4.1", api_key="sk-test"), env={})
    infinite_tool = {
        "choices": [{
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c", "type": "function", "function": {"name": "world_observe", "arguments": "{\"scope\":\"dashboard\"}"}}],
            },
        }],
    }
    session = AgentSession(
        cmd,
        make_adapter(cfg, _MockTransport([infinite_tool, infinite_tool])),
        settings=AgentSettings(max_tool_rounds=2, max_history_messages=6),
    )
    res = session.handle_prompt("循环测试")
    assert "工具调用上限" in res["reply"]
    assert len(res["tool_calls"]) == 2
    # 裁剪历史时第一条必须是 user，绝无孤立 tool 消息
    session.history = [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "name": "x", "arguments": {}}]},
        {"role": "tool", "tool_call_id": "1", "name": "x", "content": "{}"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u3"},
        {"role": "assistant", "content": "a3"},
    ]
    session._trim_history()
    assert session.history[0]["role"] == "user"


def test_config_agent_env_overrides_and_cli_parser(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[agent]\nprovider = "openai"\nmodel = "deepseek-chat"\n', encoding="utf-8")
    st = load_settings(
        path=cfg_file,
        env={
            "FAI_LLM_PROVIDER": "anthropic",
            "FAI_LLM_MODEL": "claude-sonnet-4-5",
            "FAI_LLM_API_KEY": "sk-override",
            "FAI_AGENT_CHAT_ONLY": "true",
        },
    )
    assert st.agent.provider == "anthropic"
    assert st.agent.model == "claude-sonnet-4-5"
    assert st.agent.api_key.get_secret_value() == "sk-override"
    assert st.agent.chat_only is True

    # `fai agent` 子命令完整解析
    ap = build_parser()
    ns = ap.parse_args(["agent", "--provider", "openai", "--model", "deepseek-chat", "--chat-only", "--once", "查看仪表盘"])
    assert ns.cmd == "agent" and ns.provider == "openai" and ns.model == "deepseek-chat" and ns.chat_only is True and ns.once == "查看仪表盘"

    # 事件提示格式化
    prompt = format_events_prompt(
        [{"type": "player_chat", "player": "Bob", "surface": "vulcanus", "pos": {"x": 12, "y": 34}, "text": "建硫酸电站"}],
        {"t": "1h20", "surf": "vulcanus"},
    )
    assert "Bob [vulcanus @(12,34)]: 建硫酸电站" in prompt and "当前工厂仪表盘" in prompt
