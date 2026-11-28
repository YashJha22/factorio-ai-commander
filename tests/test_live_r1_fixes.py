"""2026-11-27 实机联机第 1 局暴露问题的回归测试：

- 大模型不得经工具单次把施工模式改成 instant（全局模式不是 instant 时）；
- 大模型在一轮中途 world_events poll 不能吞掉玩家聊天；
- 告警轮提示禁止自行开新工程；
- control_agent 动作只能取枚举值。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core.config import BuildMode, Settings, WatchSettings
from server.core.utils import CommandError
from server.interface.agent_loop import SYSTEM_PROMPT, format_events_prompt
from server.interface.registry import _guard_instant_override
from server.interface.tools import DEFAULT_REGISTRY
from server.perception.watcher import EventWatcher


def _rt(mode: BuildMode) -> Any:
    return SimpleNamespace(s=Settings(build_mode=mode))


def test_instant_override_rejected_unless_global_mode_is_instant() -> None:
    args = {"goal_type": "power", "spec": {"kind": "steam", "target_mw": 7.2, "build_mode": "instant"}}
    for mode in (BuildMode.CHARACTER, BuildMode.GHOST):
        with pytest.raises(CommandError, match="不允许单次改用 instant"):
            DEFAULT_REGISTRY.dispatch(_rt(mode), "plan_factory", args)
    # 嵌套在 options 里同样拦截
    with pytest.raises(CommandError, match="不允许单次改用 instant"):
        _guard_instant_override(_rt(BuildMode.CHARACTER), "execute_plan",
                                {"plan_id": "p1", "options": {"action": "run", "build_mode": "INSTANT"}})
    # 全局就是 instant、或改成 ghost/character、或不传，都放行
    _guard_instant_override(_rt(BuildMode.INSTANT), "plan_factory", args)
    _guard_instant_override(_rt(BuildMode.CHARACTER), "plan_factory",
                            {"goal_type": "power", "spec": {"build_mode": "ghost"}})
    _guard_instant_override(_rt(BuildMode.CHARACTER), "plan_factory", {"goal_type": "power", "spec": {}})


def test_capability_preview_with_instant_is_allowed() -> None:
    called: dict[str, Any] = {}

    def capability_profile(surface: Any = None, build_mode: Any = None) -> Any:
        called["mode"] = build_mode
        return SimpleNamespace(model_dump=lambda: {"build_mode": build_mode})

    rt = SimpleNamespace(s=Settings(build_mode=BuildMode.CHARACTER), capability_profile=capability_profile)
    out = DEFAULT_REGISTRY.dispatch(rt, "world_observe", {"scope": "capability", "params": {"build_mode": "instant"}})
    assert out == {"build_mode": "instant"} and called["mode"] == "instant"


class _Bridge:
    def __init__(self) -> None:
        self.queue: list[dict[str, Any]] = []

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "events_summary":
            return {"pending": len(self.queue)}
        if cmd == "poll_events":
            out, self.queue = self.queue, []
            return {"events": out, "remaining": 0}
        raise AssertionError(cmd)


def test_mid_turn_poll_keeps_player_chat_for_daemon() -> None:
    b = _Bridge()
    w = EventWatcher(b, WatchSettings(coalesce_window_s=0.0), clock=lambda: 1000.0)
    b.queue += [
        {"type": "player_chat", "seq": 7, "tick": 10, "prio": 3, "data": {"player": "fai-player", "text": "你好"}},
        {"type": "under_attack", "tick": 11, "prio": 2, "data": {"target": "boiler", "pos": {"x": 1, "y": 2}, "damage": 7}},
    ]
    w.poll_once()
    assert w.wake.is_set()
    mid = w.take(30, exclude_types=frozenset({"player_chat"}))
    assert [e["type"] for e in mid["events"]] == ["under_attack"]
    assert mid["deferred"] == 1
    # 聊天仍在缓冲里且保持唤醒，守护进程下一轮能单独拿到
    assert w.wake.is_set()
    rest = w.take(30)
    assert [e["type"] for e in rest["events"]] == ["player_chat"] and rest["events"][0]["text"] == "你好"
    assert not w.wake.is_set()


def test_alarm_turn_prompt_forbids_new_projects_and_instant() -> None:
    p = format_events_prompt([{"type": "under_attack", "target": "boiler", "damage": 7}])
    assert "没有玩家指令" in p and "不要自行新建" in p and "bootstrap_starter" in p
    chat = format_events_prompt([{"type": "player_chat", "player": "P", "text": "建红瓶"}])
    assert "不要自行新建" not in chat
    assert "instant 会被拒绝" in SYSTEM_PROMPT


def test_control_agent_actions_are_enumerated() -> None:
    # 底层动作（挖矿/手搓/搬运/走路/清队列）不再开放给大模型
    for bad in ("help", "capabilities", "move", "list_actions", "teleport", "give",
                "craft", "mine", "put", "take", "collect", "goto", "clear", "wait"):
        with pytest.raises(CommandError, match="参数校验失败"):
            DEFAULT_REGISTRY.dispatch(_rt(BuildMode.CHARACTER), "manage_engineers",
                                      {"action": "control_agent", "spec": {"agent_action": bad}})
    seen: dict[str, Any] = {}

    def control_agent(act: str, params: Any = None) -> dict[str, Any]:
        seen.update(act=act, params=params)
        return {"queued": act}

    rt = SimpleNamespace(s=Settings(build_mode=BuildMode.CHARACTER), control_agent=control_agent)
    out = DEFAULT_REGISTRY.dispatch(rt, "manage_engineers", {
        "action": "control_agent", "spec": {"agent_action": "inventory"},
    })
    assert out == {"queued": "inventory"} and seen["act"] == "inventory"


# ---------------------------------------------------------------------------
# 第 2 局：stage='red_science' 不得重跑已完成的 Phase A（自举进度存入世界账本）
# ---------------------------------------------------------------------------


class _PowerBridge:
    """只回答 Phase A 电站范围内的锅炉（全局别处缺煤的锅炉不应影响续跑判断）。"""

    def __init__(self, boilers: int) -> None:
        self.boilers = boilers

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "inspect_entities":
            assert (args or {}).get("names") == ["boiler"]
            return {"entities": [{"name": "boiler", "fuel": {"coal": 5}} for _ in range(self.boilers)]}
        raise AssertionError(cmd)


class _Pack:
    """会随存取变化的角色背包：空格按各物品堆叠数算（80 格）。"""

    def __init__(self, cmd: Any, items: dict[str, int], slots: int = 80) -> None:
        self.cmd = cmd
        self.items = dict(items)
        self.slots = slots
        self.calls: list[tuple[str, dict[str, Any]]] = []
        cmd.control_agent = self.control_agent

    def empty(self) -> int:
        used = 0
        for k, v in self.items.items():
            proto = self.cmd.data.items.get(k)
            used += -(-v // (proto.stack_size if proto is not None else 50))
        return self.slots - used

    def take(self, items: dict[str, int]) -> dict[str, int]:
        out = {k: min(int(v), self.items.get(k, 0)) for k, v in items.items()}
        for k, v in out.items():
            self.items[k] -= v
            if self.items[k] <= 0:
                del self.items[k]
        return {k: v for k, v in out.items() if v > 0}

    def control_agent(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append((action, dict(params or {})))
        if action == "inventory":
            return {"items": dict(self.items), "empty_slots": self.empty()}
        if action == "status":
            return {"state": "IDLE", "queue": 0}
        return {"ok": True}


def _boot_cmd(tmp_path: Any, bridge: Any) -> Any:
    from server.rules.gamedata import bundled
    from server.world import WorldStore

    return SimpleNamespace(bridge=bridge, data=bundled(), s=Settings(state_file=tmp_path / "s.json"),
                           store=WorldStore(tmp_path))


def test_bootstrap_state_roundtrips_through_world_store(tmp_path: Any) -> None:
    from server.execution.bootstrap import BootstrapState, ZeroBootstrapper

    cmd = _boot_cmd(tmp_path, _PowerBridge(4))
    a = ZeroBootstrapper(cmd)
    assert a.st == BootstrapState()
    a.st.hand_furnaces_center = (1.5, 2.0)
    a.st.power_center = (-20.0, 60.5)
    a.st.power_poles = [(-22, 58), (-18, 58)]
    a.st.mall_in_pos = {"iron-gear-wheel": (3.5, 4.5)}
    a.st.power_done = True
    a.st.power_result = {"ok": True, "stage": "power", "power": {"capacity_mw": 7.2}}
    a._checkpoint()
    b = ZeroBootstrapper(cmd)
    assert b.st == a.st
    assert isinstance(b.st.power_poles[0], tuple) and isinstance(b.st.mall_in_pos["iron-gear-wheel"], tuple)


def test_resume_power_skips_rebuild_only_when_station_still_runs(tmp_path: Any) -> None:
    from server.execution.bootstrap import ZeroBootstrapper

    cmd = _boot_cmd(tmp_path, _PowerBridge(4))
    boot = ZeroBootstrapper(cmd)
    boot.st.power_center = (-20.0, 60.0)
    boot.st.power_done = True
    boot.st.power_result = {"ok": True, "stage": "power", "power": {"capacity_mw": 7.2}}
    boot._checkpoint()
    out = ZeroBootstrapper(cmd)._resume_power(4)
    assert out is not None and out["resumed"] is True and out["power"]["capacity_mw"] == 7.2

    # 电站被拆（锅炉不够）→ 返回 None 走重建，并把 power_done 清掉落盘
    cmd.bridge = _PowerBridge(0)
    again = ZeroBootstrapper(cmd)
    assert again._resume_power(4) is None
    assert ZeroBootstrapper(cmd).st.power_done is False


# ---------------------------------------------------------------------------
# 第 3 局：告警轮的播报（含要玩家决定的问题）要发到游戏聊天框；回“无”不发
# ---------------------------------------------------------------------------


class _ChatRT:
    watcher = None

    def __init__(self) -> None:
        self.sent: list[str] = []

    def send_game_chat(self, text: str) -> None:
        self.sent.append(text)

    def get_factory_dashboard(self) -> dict[str, Any]:
        return {"t": "0h43"}


class _OneReply:
    def __init__(self, text: str) -> None:
        self.text = text

    def complete(self, system: str, messages: list[dict[str, Any]], tools: list[Any]) -> Any:
        from server.interface.agent_loop import LLMResponse

        return LLMResponse(text=self.text, tool_calls=[], finish_reason="stop", usage={})


def test_alarm_turn_broadcast_reaches_game_chat_but_nothing_reply_is_silent() -> None:
    from server.interface.agent_loop import AgentSession

    rt = _ChatRT()
    ask = "红瓶计划卡在建电站，要不要我继续推进 p3？回复“继续”我就开始。"
    AgentSession(rt, _OneReply(ask), tools=[]).handle_events([{"type": "job_done", "id": 3}])
    assert rt.sent == [ask]

    rt2 = _ChatRT()
    AgentSession(rt2, _OneReply("无。"), tools=[]).handle_events([{"type": "job_done", "id": 4}])
    assert rt2.sent == []


class _Scripted:
    def __init__(self, replies: list[tuple[str, str]]) -> None:
        self.replies = list(replies)
        self.seen: list[list[dict[str, Any]]] = []

    def complete(self, system: str, messages: list[dict[str, Any]], tools: list[Any]) -> Any:
        from server.interface.agent_loop import LLMResponse

        self.seen.append([dict(m) for m in messages])
        text, finish = self.replies.pop(0)
        return LLMResponse(text=text, tool_calls=[], finish_reason=finish, usage={})


def test_length_truncated_empty_reply_is_retried_not_silently_dropped() -> None:
    from server.core.config import AgentSettings
    from server.interface.agent_loop import AgentSession

    rt = _ChatRT()
    llm = _Scripted([("", "length"), ("好的，继续建 p4。", "stop")])
    res = AgentSession(rt, llm, tools=[]).handle_prompt("批准，继续 p4", auto_chat_reply=True)
    assert res["reply"] == "好的，继续建 p4。" and rt.sent == ["好的，继续建 p4。"]
    assert any("长度上限被截断" in str(m.get("content")) for m in llm.seen[1])
    assert AgentSettings().max_tokens >= 8192


def test_resume_power_uses_recorded_station_even_if_power_done_flag_lost(tmp_path: Any) -> None:
    """上一次 Phase A 因全局有缺煤锅炉被判 ok=False、power_done 没置上：只要记录了电站位置且那里锅炉够，就复用不重建。"""
    from server.execution.bootstrap import ZeroBootstrapper

    cmd = _boot_cmd(tmp_path, _PowerBridge(4))
    boot = ZeroBootstrapper(cmd)
    boot.st.power_center = (-21.5, 87.0)
    boot.st.power_done = False
    boot._checkpoint()
    again = ZeroBootstrapper(cmd)
    assert again.st.power_center is not None and not again.st.power_done
    assert again._resume_power(4) is not None


def test_execute_plan_resumes_blocked_character_job() -> None:
    """角色补齐材料后，execute_plan 查到阻塞任务要先 job_resume 再报状态（不能一直报缺料）。"""
    from server.execution.engine import ExecutionEngine
    from server.planning import PlanStep

    calls: list[str] = []
    states = {"s": "blocked"}

    class _B:
        def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
            calls.append(cmd)
            if cmd == "job_resume":
                states["s"] = "running"
                return {"ok": True}
            raise AssertionError(cmd)

    eng = ExecutionEngine.__new__(ExecutionEngine)
    eng.rt = SimpleNamespace(bridge=_B())
    eng._job_state = lambda jid: {"state": states["s"], "missing": {} if states["s"] == "running" else {"pipe": 3}}
    step = PlanStep(id="s8-mine-power", kind="mining", title="t")
    step.job = 24
    out = eng._check_character_step(step, wait=False, timeout_s=1)
    assert calls == ["job_resume"]
    assert out is not None and out["state"] == "running"


def test_execute_plan_self_supplies_missing_then_resumes(monkeypatch: Any) -> None:
    """角色模式等待施工时任务缺料：先用自举补料逻辑手搓齐，再 job_resume 并等任务完成。"""
    from server.execution.engine import ExecutionEngine
    from server.planning import PlanStep

    calls: list[str] = []
    st = {"s": "blocked"}

    class _B:
        def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
            calls.append(cmd)
            if cmd == "job_resume":
                return {"ok": True}
            raise AssertionError(cmd)

    supplied: list[dict[str, int]] = []

    def wait_job(jid: int, timeout_s: float = 0) -> dict[str, Any]:
        return {"state": st["s"], "missing": {"transport-belt": 290} if st["s"] == "blocked" else {}}

    eng = ExecutionEngine.__new__(ExecutionEngine)
    eng.rt = SimpleNamespace(bridge=_B(), _wait_job=wait_job)
    eng._job_state = lambda jid: wait_job(jid)

    def fake_supply(missing: dict[str, int]) -> bool:
        assert calls == []  # 补料发生在 job_resume 之前
        supplied.append(missing)
        st["s"] = "done"
        return True

    eng._self_supply = fake_supply
    step = PlanStep(id="s1-copper-plate", kind="smelting", title="t")
    step.job = 33
    assert eng._check_character_step(step, wait=True, timeout_s=1) is None
    assert supplied == [{"transport-belt": 290}] and step.status == "done"
    assert calls == ["job_resume"]  # 先补料（fake_supply）后恢复
    # 不等待（wait=False）时不自动补料
    st["s"] = "blocked"
    supplied.clear()
    step2 = PlanStep(id="s2", kind="smelting", title="t")
    step2.job = 34
    out = eng._check_character_step(step2, wait=False, timeout_s=1)
    assert supplied == [] and out is not None and out["state"] == "blocked"


def test_make_room_deposits_surplus_but_keeps_what_is_needed(tmp_path: Any) -> None:
    """背包快满时把囤货存进储备箱，正在缺的东西和每样的基本余量留在身上（第 5 局：背包满导致施工全停）。"""
    from server.execution.bootstrap import ZeroBootstrapper

    cmd = _boot_cmd(tmp_path, _PowerBridge(4))
    pack = _Pack(cmd, {"copper-plate": 3103, "stone": 924, "wood": 750, "stone-furnace": 139,
                       "iron-plate": 435, "transport-belt": 2}, slots=70)
    boot = ZeroBootstrapper(cmd)
    boot.st.depot_chests = [(30.5, -110.5)]
    put: list[dict[str, int]] = []
    boot._deposit_to_depot = lambda items: put.append(pack.take(items))  # type: ignore[method-assign]
    boot._add_depot_chests = lambda n=6: False  # type: ignore[method-assign]  # 本测试只看存箱子
    out = boot._make_room({"iron-plate": 1000, "stone": 300})
    assert out == {"copper-plate": 2703, "stone": 624, "wood": 650, "stone-furnace": 129}
    assert put == [out]  # 铁板正缺（要 1000），一块不存；传送带不在囤货清单里
    put.clear()
    assert boot._make_room() == {} and put == []  # 空格够就不动


def test_make_room_finds_ai_chests_when_depot_not_recorded(tmp_path: Any) -> None:
    """B3 中途失败、储备箱坐标没落盘：从 AI 建的箱子里挑空位多的当储备箱（第 5 局 depot_chests 为空，腾背包静默跳过）。"""
    from server.execution.bootstrap import ZeroBootstrapper

    class _ChestBridge:
        def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
            assert cmd == "inspect_entities"
            if (args or {}).get("types"):
                return {"entities": []}   # 附近没有机械臂
            assert (args or {}).get("ai_only") is True
            return {"entities": [
                {"name": "iron-chest", "x": 24.5, "y": -109.5, "chest": {"copper-plate": 1200}},
                {"name": "iron-chest", "x": 26.5, "y": -109.5},
            ]}

    cmd = _boot_cmd(tmp_path, _ChestBridge())
    pack = _Pack(cmd, {"stone": 924}, slots=19)
    boot = ZeroBootstrapper(cmd)
    boot.st.lab_center = (-22.0, 70.0)
    boot._deposit_to_depot = lambda items: pack.take(items)  # type: ignore[method-assign]
    assert boot._make_room() == {"stone": 824}
    assert boot.st.depot_chests[0] == (26.5, -109.5)  # 空箱子排前面
    assert ZeroBootstrapper(cmd).st.depot_chests == boot.st.depot_chests  # 已落盘


def test_resume_blocked_jobs_supplies_and_resumes_every_stuck_character_job() -> None:
    """不属于任何计划的卡住任务（大模型直接下的采矿送料）也要能补料续建（第 5 局任务 53）。"""
    from server.execution.engine import ExecutionEngine

    calls: list[tuple[str, Any]] = []

    class _B:
        def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
            calls.append((cmd, (args or {}).get("id")))
            if cmd == "job_status":
                return [
                    {"id": 53, "mode": "character", "state": "blocked", "label": "supply:manual", "missing": {"transport-belt": 311}},
                    {"id": 54, "mode": "character", "state": "running"},
                    {"id": 60, "mode": "instant", "state": "blocked", "missing": {"pipe": 1}},
                ]
            if cmd == "job_resume":
                return {"ok": True}
            raise AssertionError(cmd)

    eng = ExecutionEngine.__new__(ExecutionEngine)
    eng.rt = SimpleNamespace(bridge=_B(), _wait_job=lambda jid, timeout_s=0: {"state": "done", "id": jid})
    eng._ensure_room = lambda: None
    supplied: list[dict[str, int]] = []
    eng._self_supply = lambda miss: supplied.append(miss) or True
    out = eng.resume_blocked_jobs(timeout_s=10)
    assert [j["job"] for j in out["jobs"]] == [53] and out["jobs"][0]["state"] == "done"
    assert supplied == [{"transport-belt": 311}]
    assert ("job_resume", 53) in calls and ("job_resume", 54) not in calls and ("job_resume", 60) not in calls


def test_duplicate_production_plan_is_refused_with_pointer_to_existing() -> None:
    """同产物已有计划时，大模型另开新计划被拦住并指回旧计划；玩家要扩产时可显式放行（第 5 局 p3~p10 重复计划）。"""
    plan = SimpleNamespace(product="automation-science-pack", rate=0.5,
                           steps=[SimpleNamespace(status="done")] * 8 + [SimpleNamespace(status="pending")] * 2)
    called: dict[str, Any] = {}

    def plan_production(**kw: Any) -> dict[str, Any]:
        called.update(kw)
        return {"id": "p11"}

    rt = SimpleNamespace(s=Settings(build_mode=BuildMode.CHARACTER), plans={"p6": plan}, plan_production=plan_production)
    with pytest.raises(CommandError, match="已有同产物计划：p6.*8/10 步已建.*supply_ports"):
        DEFAULT_REGISTRY.dispatch(rt, "plan_factory", {"goal_type": "production",
                                                       "spec": {"product": "automation-science-pack", "rate": 0.5}})
    assert not called
    # 旧计划还没建完：带 allow_duplicate 也拒绝（实机：模型自己放行另开 1/s 红瓶，旧 p6 铁口还没接通）
    with pytest.raises(CommandError, match="已有同产物计划"):
        DEFAULT_REGISTRY.dispatch(rt, "plan_factory", {"goal_type": "production", "spec": {
            "product": "automation-science-pack", "rate": 1.0, "allow_duplicate": True}})
    assert not called
    # 旧计划全部建完：显式扩产放行
    plan.steps = [SimpleNamespace(status="done")] * 10
    out = DEFAULT_REGISTRY.dispatch(rt, "plan_factory", {"goal_type": "production", "spec": {
        "product": "automation-science-pack", "rate": 0.5, "allow_duplicate": True}})
    assert out == {"id": "p11"} and called["product"] == "automation-science-pack"
    # 不同产物不受影响
    called.clear()
    DEFAULT_REGISTRY.dispatch(rt, "plan_factory", {"goal_type": "production", "spec": {"product": "iron-plate", "rate": 1.0}})
    assert called["product"] == "iron-plate"


def test_make_room_adds_chests_when_depot_is_full(tmp_path: Any) -> None:
    """储备箱都满了、存完背包还是满：用木头搓几个木箱当新储备箱再存（第 5 局石头 1843 个存不出去，挖不了煤）。"""
    from server.execution.bootstrap import ZeroBootstrapper

    cmd = _boot_cmd(tmp_path, _PowerBridge(4))
    cmd.control_agent = lambda action, params=None: {"items": {"stone": 1843, "wood": 700}, "empty_slots": 3}
    boot = ZeroBootstrapper(cmd)
    boot.st.depot_chests = [(-22.5, 72.5)]
    put: list[dict[str, int]] = []
    added: list[int] = []
    boot._deposit_to_depot = lambda items: put.append(dict(items))  # type: ignore[method-assign]

    def add(n: int = 6) -> bool:
        added.append(n)
        return True

    boot._add_depot_chests = add  # type: ignore[method-assign]
    boot._find_depot = lambda min_free=0: False  # type: ignore[method-assign]  # 没有别的散箱可用
    boot._make_room()
    assert added == [6] and len(put) == 2 and put[1]["stone"] == 1743  # 新搭箱子后再存一次


def test_add_depot_chests_uses_wooden_chests_already_in_pack(tmp_path: Any) -> None:
    """背包里已有木箱时直接用，不要求木头（第 5 局：身上 12 个木箱却报“木头不够搓新箱子”）。"""
    from server.execution.bootstrap import ZeroBootstrapper

    cmd = _boot_cmd(tmp_path, _PowerBridge(4))
    cmd.control_agent = lambda action, params=None: {"items": {"wooden-chest": 12, "wood": 0}, "empty_slots": 0}
    boot = ZeroBootstrapper(cmd)
    boot.st.lab_center = (-22.0, 70.0)
    crafted: list[dict[str, int]] = []
    built: list[str] = []
    boot._find_clear_placement = lambda lay, center, radius=36, avoid=None, step=2: lay  # type: ignore[method-assign]
    boot._craft_items = lambda want: crafted.append(dict(want))  # type: ignore[method-assign]
    boot._build_layout = lambda lay, label, **kw: built.append(label) or {}  # type: ignore[method-assign]
    assert boot._add_depot_chests(6) is True
    assert crafted == [] and built == ["extra-depot-chests"] and len(boot.st.depot_chests) == 6


# ---- 对比实验 2026-11-27：背包 0 空格，储备箱存不进去，清障拿不到东西，两边施工全部卡死 ----


def test_deposit_to_depot_does_not_pin_chest_name(tmp_path: Any) -> None:
    """储备箱可能是木箱：存箱不能写死 entity_name=iron-chest（以前木箱一直存不进去，日志却天天“存入储备箱”）。"""
    from server.execution.bootstrap import ZeroBootstrapper

    cmd = _boot_cmd(tmp_path, _PowerBridge(4))
    pack = _Pack(cmd, {"stone": 1843})
    boot = ZeroBootstrapper(cmd)
    boot.st.depot_chests = [(-20.5, 70.5)]
    boot._deposit_to_depot({"stone": 1743})
    puts = [p for a, p in pack.calls if a == "put"]
    assert puts and all("entity_name" not in p for p in puts)
    assert puts[0]["slot"] == "chest" and puts[0]["items"] == {"stone": 1743}


class _DepotBridge:
    """主储备箱已满；另有一个挨着机械臂的空箱（产线缓冲箱）和一个半空的散箱。"""

    FULL = (-20.5, 70.5)
    BUFFER = (40.5, 10.5)
    LOOSE = (60.5, 12.5)

    def __init__(self) -> None:
        self.cmds: list[tuple[str, dict[str, Any]]] = []

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        a = dict(args or {})
        self.cmds.append((cmd, a))
        if cmd == "ping":
            return {"tick": 1000}
        if cmd == "inspect_entities" and a.get("types"):
            assert "mining-drill" in a["types"]          # 热能矿机出矿木箱也不当储备箱
            pos = (a["position"]["x"], a["position"]["y"])
            return {"entities": [{"name": "inserter", "x": 41.5, "y": 10.5}] if pos == self.BUFFER else []}
        if cmd == "inspect_entities":
            return {"entities": [
                {"name": "iron-chest", "x": self.FULL[0], "y": self.FULL[1], "chest": {"stone": 1600}},
                {"name": "iron-chest", "x": self.BUFFER[0], "y": self.BUFFER[1]},
                {"name": "wooden-chest", "x": self.LOOSE[0], "y": self.LOOSE[1], "chest": {"coal": 100}},
            ]}
        raise AssertionError(cmd)


def test_make_room_rescans_ai_chests_when_depot_full_and_skips_production_buffers(tmp_path: Any) -> None:
    from server.execution.bootstrap import ZeroBootstrapper

    br = _DepotBridge()
    cmd = _boot_cmd(tmp_path, br)
    pack = _Pack(cmd, {"copper-plate": 3398, "stone": 1843, "wood": 100})
    pack.slots -= pack.empty()   # 背包刚好 0 空格
    boot = ZeroBootstrapper(cmd)
    boot.st.lab_center = (-22.0, 70.0)
    boot.st.depot_chests = [br.FULL]
    added: list[int] = []
    boot._add_depot_chests = lambda n=6: added.append(n) or False  # type: ignore[method-assign]

    def deposit(items: dict[str, int]) -> None:
        if boot.st.depot_chests[0] == br.FULL:
            return                                    # 满箱子一个也塞不进
        assert br.BUFFER not in boot.st.depot_chests  # 产线缓冲箱不能当储备箱
        pack.take({"stone": min(items.get("stone", 0), 14 * 50)})

    boot._deposit_to_depot = deposit  # type: ignore[method-assign]
    out = boot._make_room()
    assert boot.st.depot_chests == [br.LOOSE, br.FULL]           # 有空位的排前面，旧储备箱留着盘点
    assert out == {"stone": 700} and pack.empty() >= 6 and added == []
    assert ZeroBootstrapper(cmd).st.depot_chests == [br.LOOSE, br.FULL]   # 已落盘


def test_add_depot_chests_gives_up_at_zero_slots_without_chests_and_backs_off(tmp_path: Any) -> None:
    """0 空格、身上没有箱子：搓不出木箱（成品没地方放），直接放弃并退避，不再每 26 秒提交一个必然卡住的施工任务。"""
    from server.execution.bootstrap import ZeroBootstrapper

    br = _DepotBridge()
    cmd = _boot_cmd(tmp_path, br)
    _Pack(cmd, {"stone": 4000}, slots=80)
    boot = ZeroBootstrapper(cmd)
    built: list[str] = []
    boot._build_layout = lambda lay, label, **kw: built.append(label) or {}  # type: ignore[method-assign]
    assert boot._add_depot_chests() is False and built == []
    assert boot.st.depot_fail_tick == 1000
    cmd.control_agent = _Pack(cmd, {"wooden-chest": 6}).control_agent   # 后来身上有箱子了，但还在退避期
    assert boot._add_depot_chests() is False and built == []


def test_failed_depot_build_cancels_its_job_then_retries_after_backoff(tmp_path: Any) -> None:
    from server.execution.bootstrap import DEPOT_RETRY_TICKS, ZeroBootstrapper

    class _BuildBridge(_DepotBridge):
        tick = 1000

        def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
            if cmd == "ping":
                return {"tick": self.tick}
            if cmd == "build":
                self.cmds.append((cmd, dict(args or {})))
                return {"accepted": True, "job": 86}
            if cmd == "job_cancel":
                self.cmds.append((cmd, dict(args or {})))
                return {"ok": True}
            return super().call(cmd, args)

    br = _BuildBridge()
    cmd = _boot_cmd(tmp_path, br)
    pk = _Pack(cmd, {"wooden-chest": 6, "stone": 1843})
    pk.slots -= pk.empty()
    cmd._specs = lambda ents: [e.name for e in ents]
    cmd._wait_job = lambda jid, timeout_s=0: {"state": "blocked", "missing": {"wooden-chest": 6}}
    boot = ZeroBootstrapper(cmd)
    boot.st.lab_center = (-22.0, 70.0)
    boot._find_clear_placement = lambda lay, center, radius=36, avoid=None, step=2: lay  # type: ignore[method-assign]
    assert boot._add_depot_chests() is False
    assert ("job_cancel", {"id": 86}) in br.cmds          # 卡住的施工任务不留在游戏里
    assert ZeroBootstrapper(cmd).st.depot_fail_tick == 1000   # 退避落盘（每次补料都会新建 ZeroBootstrapper）
    n_build = sum(1 for c, _ in br.cmds if c == "build")
    br.tick = 1000 + DEPOT_RETRY_TICKS - 1
    assert boot._add_depot_chests() is False and sum(1 for c, _ in br.cmds if c == "build") == n_build
    br.tick = 1000 + DEPOT_RETRY_TICKS
    cmd._wait_job = lambda jid, timeout_s=0: {"state": "done"}
    assert boot._add_depot_chests() is True and boot.st.depot_fail_tick is None
    assert len(boot.st.depot_chests) == 6


def test_hand_furnace_collection_is_capped_unless_more_is_needed(tmp_path: Any) -> None:
    """手动炼板那排炉子以前收板不设上限（对比实验 2026-11-27：身上囤 3400 铜板，背包 0 空格）；正缺的量更大时按缺的收。"""
    from server.execution.bootstrap import COLLECT_CAP, ZeroBootstrapper

    cmd = _boot_cmd(tmp_path, _PowerBridge(4))
    pack = _Pack(cmd, {"coal": 100})
    boot = ZeroBootstrapper(cmd)
    boot.st.hand_furnaces_center = (1.5, 2.0)
    boot._tend_village_once()
    col = [p for a, p in pack.calls if a == "collect"]
    assert col and col[-1]["items"]["copper-plate"] == COLLECT_CAP["copper-plate"]
    assert col[-1]["items"]["iron-plate"] == COLLECT_CAP["iron-plate"] and col[-1]["items"]["steel-plate"] is True
    pack.calls.clear()
    boot._tend_village_once({"copper-plate": 1500})
    col = [p for a, p in pack.calls if a == "collect"]
    assert col[-1]["items"]["copper-plate"] == 1500


def test_deposit_spreads_over_chests_but_stores_only_the_requested_amount(tmp_path: Any) -> None:
    """实机（对比实验复测）：28 个储备箱，每个都按全额存，结果该留身上的 400 铜板、100 石头也被存光。"""
    from server.execution.bootstrap import ZeroBootstrapper

    cmd = _boot_cmd(tmp_path, _PowerBridge(4))
    pack = _Pack(cmd, {"copper-plate": 3449, "stone": 1843})
    cap = {"n": 1000}   # 每个箱子最多放 1000 件

    def agent(action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if action == "put":
            room = cap["n"]
            for k, v in (params or {})["items"].items():
                moved = pack.take({k: min(v, room)})
                room -= sum(moved.values())
            return {"ok": True}
        return _Pack.control_agent(pack, action, params)

    cmd.control_agent = agent
    boot = ZeroBootstrapper(cmd)
    boot.st.depot_chests = [(float(i), 0.0) for i in range(28)]
    boot._deposit_to_depot({"copper-plate": 3049, "stone": 1743})
    assert pack.items == {"copper-plate": 400, "stone": 100}


# ---- 用户要求 2026-11-28：传送带、机械臂等建材不手搓，由建材街产线造 ----


class _MallWorld:
    """建材街成品箱（物品 → 坐标 → 库存）+ 会动的游戏刻；collect 从箱子拿到背包。"""

    def __init__(self, cmd: Any, pack: _Pack, chests: dict[str, dict[tuple[float, float], int]]) -> None:
        self.cmd, self.pack, self.chests = cmd, pack, chests
        self.tick = 1000
        self.crafted: list[tuple[str, int]] = []
        cmd.mall_stock = lambda: {k: list(v) for k, v in chests.items()}
        cmd.control_agent = self.agent

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        a = dict(args or {})
        if cmd == "ping":
            return {"tick": self.tick}
        if cmd == "set_config":
            self.config = dict(a)
            return {"changed": list(a)}
        if cmd == "inspect_entities":
            pos = (a["position"]["x"], a["position"]["y"])
            return {"entities": [{"name": "iron-chest"}] if any(pos in v for v in self.chests.values()) else []}
        raise AssertionError(cmd)

    def agent(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        p = dict(params or {})
        if action == "collect":
            pos = (p["position"]["x"], p["position"]["y"])
            for item, cap in p["items"].items():
                box = self.chests.get(item, {})
                take = min(box.get(pos, 0), max(0, int(cap) - self.pack.items.get(item, 0)))
                if take:
                    box[pos] -= take
                    self.pack.items[item] = self.pack.items.get(item, 0) + take
            return {"ok": True}
        if action == "craft":
            self.crafted.append((str(p.get("recipe") or p.get("item")), int(p.get("count") or 0)))
        return _Pack.control_agent(self.pack, action, params)


def _mall_boot(tmp_path: Any, chests: dict[str, dict[tuple[float, float], int]], items: dict[str, int]) -> Any:
    from server.execution.bootstrap import ZeroBootstrapper

    cmd = _boot_cmd(tmp_path, None)
    pack = _Pack(cmd, items)
    world = _MallWorld(cmd, pack, chests)
    cmd.bridge = world
    boot = ZeroBootstrapper(cmd)
    boot._sleep_game_seconds = lambda s, max_real_s=60.0: setattr(world, "tick", world.tick + int(s * 60))  # type: ignore
    crafted: list[dict[str, int]] = []
    boot._craft_items = lambda want: crafted.append(dict(want))  # type: ignore[method-assign]
    boot._ensure_raw_materials = lambda need, **kw: None  # type: ignore[method-assign]
    return boot, world, pack, crafted


def test_mall_items_are_taken_from_stock_chests_not_hand_crafted(tmp_path: Any) -> None:
    boot, world, pack, crafted = _mall_boot(
        tmp_path, {"transport-belt": {(10.5, 3.5): 300}, "inserter": {(12.5, 3.5): 50}},
        {"iron-plate": 200, "electronic-circuit": 10})
    boot._acquire_and_craft({"transport-belt": 120, "inserter": 20, "fast-inserter": 5})
    assert pack.items["transport-belt"] == 120 and pack.items["inserter"] >= 20 + 5
    assert crafted == [{"fast-inserter": 5}]                 # 只手搓建材街不造的；它要的 5 个机械臂也从箱子拿
    assert world.chests["transport-belt"][(10.5, 3.5)] == 180


def test_mall_short_stock_waits_for_production_then_gives_up_without_hand_crafting(tmp_path: Any) -> None:
    from server.core.utils import CommandError
    from server.execution.bootstrap import MALL_WAIT_GAME_S

    boot, world, pack, crafted = _mall_boot(tmp_path, {"transport-belt": {(10.5, 3.5): 40}}, {"iron-plate": 500})
    with pytest.raises(CommandError, match="建材街出货不够"):
        boot._acquire_and_craft({"transport-belt": 200})
    assert pack.items["transport-belt"] == 40 and crafted == []      # 拿光箱子里的，剩下的不手搓
    assert world.tick >= 1000 + MALL_WAIT_GAME_S * 60                 # 等过产线


def test_without_built_mall_chests_hand_crafting_still_works(tmp_path: Any) -> None:
    """建材街还没建出来（账本里有、游戏里没有箱子）：建材街自己施工要的建材照旧手搓。"""
    boot, world, pack, crafted = _mall_boot(tmp_path, {"transport-belt": {}}, {"iron-plate": 500})
    world.cmd.mall_stock = lambda: {"transport-belt": [(99.5, 99.5)]}
    boot._acquire_and_craft({"transport-belt": 50})
    assert crafted == [{"transport-belt": 50}]


def test_plan_factory_mall_tier_bus_routes_to_bus_mall() -> None:
    called: dict[str, Any] = {}
    rt = SimpleNamespace(s=Settings(build_mode=BuildMode.CHARACTER), plans={},
                         plan_bus_mall=lambda **kw: called.update(kw) or {"id": "p12"},
                         plan_mall=lambda **kw: (_ for _ in ()).throw(AssertionError("不该走机器人商业街")))
    out = DEFAULT_REGISTRY.dispatch(rt, "plan_factory", {"goal_type": "mall", "spec": {"tier": "bus"}})
    assert out == {"id": "p12"} and called == {"items": None}
    DEFAULT_REGISTRY.dispatch(rt, "plan_factory", {"goal_type": "mall",
                                                   "spec": {"tier": "bus", "items": ["transport-belt"]}})
    assert called == {"items": ["transport-belt"]}
    rt.build_seed_workshop = lambda: {"ok": True, "built": ["transport-belt"]}
    out = DEFAULT_REGISTRY.dispatch(rt, "plan_factory", {"goal_type": "mall", "spec": {"tier": "bus_seed"}})
    assert out["built"] == ["transport-belt"]



# ---- 用户定 2026-11-28：种子街改成箱子喂料的小作坊（不拉长带、只手搓作坊本身） ----


def test_build_workshop_places_missing_stations_and_records_chests(tmp_path: Any) -> None:
    from server.execution.bootstrap import WORKSHOP_RECIPES, ZeroBootstrapper

    cmd = _boot_cmd(tmp_path, _PowerBridge(4))
    _Pack(cmd, {})
    boot = ZeroBootstrapper(cmd)
    boot.st.lab_center = (-22.0, 70.0)
    boot.st.power_poles = [(-30, 70)]
    boot.st.mall_in_pos = {"iron-gear-wheel": (1.5, 1.5)}
    boot.st.mall_out_pos = {"iron-gear-wheel": (1.5, 7.5)}
    crafted: list[dict[str, int]] = []
    built: list[str] = []
    wired: list[tuple[Any, Any]] = []
    boot._find_clear_placement = lambda lay, center, radius=36, avoid=None, step=2: lay.moved(-40, 60)  # type: ignore
    boot._acquire_and_craft = lambda want, allow_hand=False: crafted.append(dict(want) | {"_hand": allow_hand})  # type: ignore
    boot._build_layout = lambda lay, label, **kw: built.append(label) or {}  # type: ignore[method-assign]
    boot._wire_poles_between = lambda a, b, label, avoid=None: wired.append((a, b)) or []  # type: ignore
    out = boot.build_workshop()
    new = [r for r in WORKSHOP_RECIPES if r != "iron-gear-wheel"]
    assert out["built"] == new and built == ["seed-workshop"]
    assert crafted and crafted[0]["assembling-machine-1"] == len(new)       # 只手搓作坊本身
    assert crafted[0]["_hand"] is True                                       # 作坊是产线起点：允许手搓、不等建材街
    assert set(boot.st.mall_out_pos) == set(WORKSHOP_RECIPES) and boot.st.mall_out_pos["iron-gear-wheel"] == (1.5, 7.5)
    assert ZeroBootstrapper(cmd).st.mall_in_pos == boot.st.mall_in_pos        # 已落盘
    assert boot.build_workshop()["note"] == "作坊工位都已建好"


def test_tend_workshop_moves_intermediates_and_fills_inputs(tmp_path: Any) -> None:
    from server.execution.bootstrap import WORKSHOP_BATCH, ZeroBootstrapper

    cmd = _boot_cmd(tmp_path, _PowerBridge(4))
    pack = _Pack(cmd, {"iron-plate": 2000, "copper-plate": 2000})
    boot = ZeroBootstrapper(cmd)
    for i, rn in enumerate(["copper-cable", "iron-gear-wheel", "electronic-circuit", "transport-belt", "inserter"]):
        boot.st.mall_in_pos[rn] = (4.0 * i + 1.5, 0.5)
        boot.st.mall_out_pos[rn] = (4.0 * i + 1.5, 6.5)
    boot._ensure_raw_materials = lambda need, **kw: None  # type: ignore[method-assign]
    slept: list[float] = []
    boot._sleep_game_seconds = lambda sec, max_real_s=60.0: slept.append(sec)  # type: ignore[method-assign]
    assert boot._tend_workshop() is True
    assert slept                                          # 喂完等组装机干活，不空转
    collects = [p for a, p in pack.calls if a == "collect"]
    assert [list(p["items"]) for p in collects] == [["copper-cable"], ["iron-gear-wheel"], ["electronic-circuit"]]
    puts = {(p["position"]["x"], p["position"]["y"]): p for a, p in pack.calls if a == "put"}
    gear = puts[(5.5, 0.5)]
    assert gear["items"] == {"iron-plate": 2 * WORKSHOP_BATCH} and gear["fill_to"] is True   # 放满一批，不超量
    assert puts[(1.5, 0.5)]["items"] == {"copper-plate": WORKSHOP_BATCH}


def test_waiting_for_mall_tends_workshop_instead_of_idling(tmp_path: Any) -> None:
    from server.core.utils import CommandError

    boot, world, pack, crafted = _mall_boot(tmp_path, {"transport-belt": {(10.5, 3.5): 0}}, {"iron-plate": 500})
    tended: list[int] = []

    def tend(short: Any = None) -> bool:
        tended.append(world.tick)
        world.chests["transport-belt"][(10.5, 3.5)] += 60      # 喂一轮料，作坊出 60 节带
        world.tick += 600
        return True

    boot._tend_workshop = tend  # type: ignore[method-assign]
    boot._acquire_and_craft({"transport-belt": 150})
    assert pack.items["transport-belt"] == 150 and len(tended) == 3 and crafted == []
    tended.clear()
    world.chests["transport-belt"][(10.5, 3.5)] = 0
    boot._tend_workshop = lambda short=None: tended.append(1) or (setattr(world, "tick", world.tick + 6000) or True)  # type: ignore
    with pytest.raises(CommandError, match="建材街出货不够"):
        boot._acquire_and_craft({"transport-belt": 400})


def test_seed_workshop_is_a_long_background_task() -> None:
    from server.interface.tasks import is_long

    assert is_long("plan_factory", {"goal_type": "mall", "spec": {"tier": "bus_seed"}})
    assert not is_long("plan_factory", {"goal_type": "mall", "spec": {"tier": "bus"}})



def test_tend_workshop_feeds_only_the_chain_of_short_items(tmp_path: Any) -> None:
    """缺机械臂：只喂铜线、齿轮、电路板、机械臂工位，不喂传送带工位（实机 2026-11-28 齿轮全被传送带吃掉）。"""
    from server.execution.bootstrap import ZeroBootstrapper

    cmd = _boot_cmd(tmp_path, _PowerBridge(4))
    pack = _Pack(cmd, {"iron-plate": 2000, "copper-plate": 2000, "iron-gear-wheel": 40})
    boot = ZeroBootstrapper(cmd)
    pos = {}
    for i, rn in enumerate(["copper-cable", "iron-gear-wheel", "electronic-circuit", "transport-belt", "inserter"]):
        boot.st.mall_in_pos[rn] = pos[rn] = (4.0 * i + 1.5, 0.5)
        boot.st.mall_out_pos[rn] = (4.0 * i + 1.5, 6.5)
    boot._ensure_raw_materials = lambda need, **kw: None  # type: ignore[method-assign]
    boot._sleep_game_seconds = lambda sec, max_real_s=60.0: None  # type: ignore[method-assign]
    boot._tend_workshop({"inserter": 14})
    fed = {(p["position"]["x"], p["position"]["y"]) for a, p in pack.calls if a == "put"}
    assert pos["transport-belt"] not in fed and pos["inserter"] in fed and pos["iron-gear-wheel"] in fed


def test_harvest_plates_from_ai_furnace_outputs_nearest_first(tmp_path: Any) -> None:
    from server.execution.bootstrap import ZeroBootstrapper

    class _FurnBridge:
        def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
            assert cmd == "inspect_entities" and (args or {}).get("ai_only") is True
            return {"entities": [
                {"name": "stone-furnace", "x": 100.0, "y": 0.0, "output": {"iron-plate": 100}},
                {"name": "stone-furnace", "x": 10.0, "y": 0.0, "output": {"iron-plate": 100}},
                {"name": "stone-furnace", "x": 12.0, "y": 0.0, "output": {"iron-plate": 100}},
                {"name": "stone-furnace", "x": 2.0, "y": 0.0, "output": {"iron-plate": 3}},      # 零星几块：正在供料的炉子
                {"name": "stone-furnace", "x": 5.0, "y": 0.0, "output": {"copper-plate": 100}},
            ]}

    cmd = _boot_cmd(tmp_path, _FurnBridge())
    pack = _Pack(cmd, {"iron-plate": 10})
    boot = ZeroBootstrapper(cmd)
    boot.st.lab_center = (0.0, 0.0)
    boot._harvest_plates({"iron-plate": 300})
    col = [p for a, p in pack.calls if a == "collect"]
    assert [p["position"]["x"] for p in col] == [10.0, 100.0]       # 堆满的先收、同样多时近的先；零星的 2 不碰
    assert all(p["ai_only"] and p["slot"] == "output" and p["items"] == {"iron-plate": 300} for p in col)



def test_allow_hand_takes_whats_in_stock_then_crafts_rest_without_waiting(tmp_path: Any) -> None:
    boot, world, pack, crafted = _mall_boot(
        tmp_path, {"assembling-machine-1": {(10.5, 3.5): 2}, "transport-belt": {(12.5, 3.5): 50}}, {"iron-plate": 500})
    t0 = world.tick
    boot._acquire_and_craft({"assembling-machine-1": 6, "transport-belt": 20}, allow_hand=True)
    assert pack.items["assembling-machine-1"] == 2 and pack.items["transport-belt"] == 20
    assert world.tick == t0                                        # 没有等货
    assert crafted == [{"assembling-machine-1": 6, "transport-belt": 20}]   # 剩下的手搓（_craft_items 按持有量补足）



def test_mod_auto_craft_is_turned_off_once_a_mall_exists(tmp_path: Any) -> None:
    """Mod 施工任务缺料时会自己让角色手搓（auto_craft），有建材街以后要关掉，缺料交回 Python 按规则处理。"""
    boot, world, pack, crafted = _mall_boot(tmp_path, {"transport-belt": {(10.5, 3.5): 300}}, {"iron-plate": 50})
    boot._acquire_and_craft({"transport-belt": 10})
    assert getattr(world, "config", None) == {"auto_craft": False}
