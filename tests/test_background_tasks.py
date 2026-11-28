"""后台施工任务：长工具不阻塞玩家聊天（2026-11-27 实机：execute_plan / resume_jobs 一次阻塞 5~15 分钟，聊天全部排队）。

静态：分类规则、串行队列语义；动态：守护进程真实多线程下，后台施工期间玩家聊天照常被回复，施工结束以事件唤醒模型。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
import threading
import time
from typing import Any

from server.core.config import WatchSettings
from server.interface.agent_loop import AgentSession, LLMResponse, ToolCall, ToolDispatcher, ToolSpec, format_events_prompt
from server.interface.tasks import TaskRunner, is_long, is_read_only
from server.perception.watcher import EventWatcher


# ---------------------------------------------------------------------------
# 静态：分类规则
# ---------------------------------------------------------------------------


def test_classification_read_only_vs_long() -> None:
    assert is_read_only("world_observe", {"scope": "dashboard"})
    assert is_read_only("execute_plan", {"options": {"action": "ghost_status"}})
    assert is_read_only("manage_engineers", {"action": "control_agent", "spec": {"agent_action": "inventory"}})
    assert is_read_only("plan_logistics", {"kind": "power_link", "spec": {"dry_run": True}})
    assert is_read_only("plan_logistics", {"kind": "check_mines", "spec": {"repair": False}})
    assert not is_read_only("plan_logistics", {"kind": "check_mines", "spec": {"repair": True}})
    assert is_long("bootstrap_starter", {"stage": "power"})
    assert is_long("execute_plan", {"plan_id": "p6", "options": {"action": "run", "wait_character": True}})
    assert is_long("execute_plan", {"plan_id": "p6"})          # 不写 action 默认 run
    assert is_long("execute_plan", {"options": {"action": "resume_jobs"}})
    assert is_long("plan_logistics", {"kind": "supply_ports", "spec": {"plan_id": "p6"}})
    assert is_long("plan_logistics", {"kind": "power_link", "spec": {}})
    assert not is_long("plan_logistics", {"kind": "power_link", "spec": {"dry_run": True}})
    assert not is_long("plan_factory", {"goal_type": "production", "spec": {"product": "iron-plate"}})
    assert not is_long("execute_plan", {"options": {"action": "set_research", "tech_name": "automation"}})
    # 字符串形式的嵌套参数（Gemini 有时把 options 编成 JSON 字符串）
    assert is_long("execute_plan", {"plan_id": "p1", "options": '{"action": "resume_jobs"}'})


# ---------------------------------------------------------------------------
# 静态 + 动态：串行队列
# ---------------------------------------------------------------------------


class _Slow:
    """可控的“工具执行”：按工具名阻塞在门闩上，记录执行区间用来验证写操作严格串行。"""

    def __init__(self) -> None:
        self.gates: dict[str, threading.Event] = {}
        self.spans: list[tuple[str, float, float]] = []
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def __call__(self, tool: str, args: dict[str, Any]) -> str:
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        t0 = time.monotonic()
        gate = self.gates.get(tool)
        if gate is not None:
            assert gate.wait(5), f"{tool} 门闩超时"
        with self._lock:
            self.active -= 1
        self.spans.append((tool, t0, time.monotonic()))
        return json.dumps({"ok": True, "tool": tool})


def test_runner_queues_long_and_writes_serially_dedupes_and_cancels() -> None:
    slow = _Slow()
    slow.gates["long_a"] = threading.Event()
    finished: list[str] = []
    runner = TaskRunner(slow, on_finish=lambda t: finished.append(f"{t.id}:{t.status}"))
    runner.start()
    try:
        r1 = json.loads(runner.run_or_queue("long_a", {"x": 1}, long=True))
        assert r1["background_task"] == "t1" and r1["new"] is True
        deadline = time.monotonic() + 2
        while runner.list()["running"] is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert runner.list()["running"]["task"] == "t1"
        # 同一调用重复提交：返回已有任务号
        again = json.loads(runner.run_or_queue("long_a", {"x": 1}, long=True))
        assert again["background_task"] == "t1" and again["new"] is False
        # 后台正忙：短的写操作也排队（不与后台并发）
        r2 = json.loads(runner.run_or_queue("short_w", {}, long=False))
        assert r2["background_task"] == "t2" and r2["queue_position"] == 1
        r3 = json.loads(runner.run_or_queue("short_x", {}, long=False))
        assert runner.cancel(r3["background_task"]) == {"cancelled": "t3"}
        assert "error" in runner.cancel("t1")       # 执行中的不能打断
        slow.gates["long_a"].set()
        deadline = time.monotonic() + 3
        while runner.busy() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not runner.busy()
        assert finished == ["t1:done", "t2:done"]
        assert slow.max_active == 1                   # 写操作严格串行
        # 后台空闲：短的写操作直接在调用线程执行，返回真实结果
        assert json.loads(runner.run_or_queue("short_y", {}, long=False)) == {"ok": True, "tool": "short_y"}
    finally:
        runner.stop()


# ---------------------------------------------------------------------------
# 动态：守护进程真实多线程——后台施工期间玩家聊天照常回复，施工结束以事件唤醒
# ---------------------------------------------------------------------------


class _ChatBridge:
    """事件监视器用的假游戏：测试往 queue 里塞玩家聊天。"""

    def __init__(self) -> None:
        self.queue: list[dict[str, Any]] = []
        self.seq = 0
        self._lock = threading.Lock()

    def say(self, text: str) -> None:
        with self._lock:
            self.seq += 1
            self.queue.append({"type": "player_chat", "seq": self.seq, "tick": self.seq, "prio": 3,
                               "data": {"player": "fai-player", "text": text}})

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        with self._lock:
            if cmd == "events_summary":
                return {"pending": len(self.queue)}
            if cmd == "poll_events":
                out, self.queue = self.queue, []
                return {"events": out, "remaining": 0}
        raise AssertionError(cmd)


class _RT:
    def __init__(self, watcher: EventWatcher) -> None:
        self.watcher = watcher
        self.plans: dict[str, Any] = {}
        self.sent: list[tuple[float, str]] = []

    def get_factory_dashboard(self) -> dict[str, Any]:
        return {"t": "1h00"}

    def send_game_chat(self, text: str) -> None:
        self.sent.append((time.monotonic(), text))

    def poll_events(self, max_events: int = 30, exclude_types: frozenset[str] | None = None) -> dict[str, Any]:
        self.watcher.poll_once()
        return self.watcher.take(max_events, exclude_types=exclude_types)


class _Registry:
    def __init__(self, gate: threading.Event) -> None:
        self.gate = gate
        self.calls: list[str] = []

    def dispatch(self, rt: Any, name: str, args: dict[str, Any]) -> Any:
        self.calls.append(name)
        if name == "execute_plan":
            assert self.gate.wait(10), "施工门闩超时"
            return {"plan": "p6", "results": [{"step": "s8-mine-iron-plate", "ok": True}], "left": []}
        if name == "world_observe":
            return {"t": "1h00", "jobs": [[61, "running", "44/907"]]}
        raise AssertionError(name)


class _LLM:
    """按最新一条用户消息决定动作：开工 → 调长工具；问进度 → 查状态后回复；收到后台结果 → 回复完工。"""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def complete(self, system: str, messages: list[dict[str, Any]], tools: list[Any]) -> LLMResponse:
        last_user = next(m for m in reversed(messages) if m["role"] == "user")["content"]
        if messages[-1]["role"] == "tool":
            if "background_task" in messages[-1]["content"]:
                return LLMResponse(text="已开工，后台施工中。", finish_reason="stop")
            return LLMResponse(text="还在施工，44/907。", finish_reason="stop")
        self.prompts.append(last_user)
        # 只看本轮新消息（提示里还带着【玩家最近的指令】上下文，里面有之前的“开工”）
        new_msg = last_user.split("【当前工厂仪表盘】")[0]
        if "【后台任务结果】" in new_msg:
            return LLMResponse(text="p6 铁矿送料完工了。", finish_reason="stop")
        if "开工" in new_msg:
            return LLMResponse(tool_calls=[ToolCall(id="c1", name="execute_plan",
                                                    arguments={"plan_id": "p6", "options": {"action": "run"}})],
                               finish_reason="tool_calls")
        return LLMResponse(tool_calls=[ToolCall(id="c2", name="world_observe", arguments={"scope": "dashboard"})],
                           finish_reason="tool_calls")


def test_daemon_answers_chat_while_long_build_runs_then_wakes_on_task_done() -> None:
    bridge = _ChatBridge()
    watcher = EventWatcher(bridge, WatchSettings(poll_interval_s=0.02, coalesce_window_s=0.0))
    rt = _RT(watcher)
    llm = _LLM()
    specs = [ToolSpec(name=n, description=n, parameters={"type": "object", "properties": {}})
             for n in ("execute_plan", "world_observe")]
    session = AgentSession(rt, llm, tools=specs)  # type: ignore[arg-type]
    gate = threading.Event()
    reg = _Registry(gate)
    session.dispatcher = ToolDispatcher(rt, specs, registry=reg)  # type: ignore[arg-type]
    session.cfg.announce_online = False
    stop = threading.Event()
    th = threading.Thread(target=session.run_daemon, args=(stop,), kwargs={"wake_timeout_s": 0.05}, daemon=True)
    th.start()
    try:
        bridge.say("开工：把 p6 建完")
        _wait(lambda: any("已开工" in t for _, t in rt.sent), "开工回复")
        assert session.dispatcher.runner is not None and session.dispatcher.runner.busy()
        # 施工还没结束（门闩未放）：玩家再问，必须马上得到回复
        t_ask = time.monotonic()
        bridge.say("现在进度怎么样？")
        _wait(lambda: any("还在施工" in t for _, t in rt.sent), "施工期间的聊天回复")
        assert not gate.is_set() and time.monotonic() - t_ask < 5
        assert any("【玩家最近的指令】" in p and "开工：把 p6 建完" in p and "现在进度" in p for p in llm.prompts)
        assert any("【后台施工中】" in p for p in llm.prompts)
        assert session.dispatcher.runner.busy()
        # 放行施工：完成事件立即唤醒模型，提示里带【后台任务结果】
        gate.set()
        _wait(lambda: any("完工" in t for _, t in rt.sent), "后台完成后的播报")
        assert any("【后台任务结果】" in p and "execute_plan" in p for p in llm.prompts)
        assert reg.calls.count("execute_plan") == 1
    finally:
        gate.set()
        stop.set()
        th.join(5)


def _wait(cond: Any, what: str, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError(f"等待超时：{what}")


def test_prompt_carries_goals_plans_and_task_results() -> None:
    p = format_events_prompt(
        [{"type": "task_done", "task": "t3", "tool": "plan_logistics", "args": {"kind": "supply_ports"},
          "secs": 335.5, "result": '{"added":["s8"]}'}],
        {"t": "2h"},
        context=["【玩家最近的指令】18:00 红瓶稳定自动量产", "【现有计划】p6 automation-science-pack 0.5/s 8/10步"],
    )
    assert "【后台任务结果】" in p and "t3 plan_logistics" in p and "335.5" in p
    assert "【玩家最近的指令】" in p and "【现有计划】p6" in p
    assert "不要另开同产物的新计划" in p


# ---------------------------------------------------------------------------
# 静态守卫：调度器是纯标准库模块；分类表里的工具名/分支值都真实存在
# ---------------------------------------------------------------------------


def test_tasks_module_is_stdlib_only_and_tables_match_registry() -> None:
    import ast
    from pathlib import Path

    from server.interface import tasks as tasks_mod
    from server.interface.tools import DEFAULT_REGISTRY

    tree = ast.parse(Path(tasks_mod.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("server"), f"tasks.py 不应依赖 server 包：{node.module}"
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith("server") for a in node.names)

    names = set(DEFAULT_REGISTRY.tool_names())
    assert tasks_mod.READ_ONLY_TOOLS <= names and tasks_mod.LONG_TOOLS <= names
    for tool, path, value in tasks_mod._READ_ONLY_VARIANTS | tasks_mod._LONG_VARIANTS:
        assert tool in names, tool
        model = DEFAULT_REGISTRY.get(tool).input_model
        head = path.split(".")[0]
        if head == "options":
            from server.interface.tools import EXECUTE_PLAN_OPTION_MODELS
            assert value in EXECUTE_PLAN_OPTION_MODELS, (tool, value)
        elif tool == "plan_factory" and head == "spec":
            # plan_factory 的 spec 按 goal_type 分模型：某个 spec 模型的这个字段要真有这个取值
            from typing import get_args
            from server.interface.tools import PLAN_FACTORY_SPEC_MODELS
            fld = path.split(".")[1]
            allowed = {v for m in PLAN_FACTORY_SPEC_MODELS.values() if fld in m.model_fields
                       for v in get_args(m.model_fields[fld].annotation)}
            assert value in allowed, (tool, path, value, allowed)
        else:
            from typing import get_args
            allowed = set(get_args(model.model_fields[head].annotation))
            assert value in allowed, (tool, path, value, allowed)


def test_background_noise_events_do_not_wake_model_while_task_runs() -> None:
    """后台施工进行中，角色收板/任务完成这类过程事件不调模型；玩家聊天和其他告警照常处理。"""
    calls: list[str] = []

    class _OneLLM:
        def complete(self, system: str, messages: list[dict[str, Any]], tools: list[Any]) -> LLMResponse:
            calls.append(messages[-1]["content"])
            return LLMResponse(text="无", finish_reason="stop")

    class _Busy:
        def busy(self) -> bool:
            return True

        def list(self) -> dict[str, Any]:
            return {"running": {"task": "t1", "tool": "execute_plan", "secs": 3.0}, "queued": []}

    rt = SimpleNamespace(watcher=None, plans={}, get_factory_dashboard=lambda: {}, send_game_chat=lambda t: None)
    s = AgentSession(rt, _OneLLM(), tools=[])  # type: ignore[arg-type]
    s.dispatcher.runner = _Busy()  # type: ignore[assignment]
    assert s.handle_events([{"type": "agent_idle"}, {"type": "agent_task_done"}, {"type": "job_still_blocked", "id": 62}]) is None
    assert calls == []
    s.handle_events([{"type": "agent_idle"}, {"type": "under_attack", "target": "boiler"}])
    assert len(calls) == 1 and "under_attack" in calls[0] and "agent_idle" not in calls[0]
