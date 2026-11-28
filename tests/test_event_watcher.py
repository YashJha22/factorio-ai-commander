"""事件监听：合并、聊天立即唤醒、冷却与合并窗口、缺料长时间不恢复再唤醒。"""

from __future__ import annotations

from typing import Any

from server.core.config import WatchSettings
from server.perception.watcher import EventWatcher


class FakeBridge:
    def __init__(self) -> None:
        self.queue: list[dict[str, Any]] = []
        self.jobs: dict[int, dict[str, Any]] = {}
        self.calls: list[str] = []

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        self.calls.append(cmd)
        if cmd == "events_summary":
            return {"pending": len(self.queue)}
        if cmd == "poll_events":
            n = (args or {}).get("max", 64)
            out, self.queue = self.queue[:n], self.queue[n:]
            return {"events": out, "remaining": len(self.queue)}
        if cmd == "job_status":
            return self.jobs[(args or {})["id"]]
        raise AssertionError(cmd)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def make() -> tuple[FakeBridge, Clock, EventWatcher]:
    b, c = FakeBridge(), Clock()
    s = WatchSettings(coalesce_window_s=3.0, missing_materials_rewake_s=120.0)
    return b, c, EventWatcher(b, s, clock=c)


def test_idle_poll_is_one_cheap_call() -> None:
    b, _, w = make()
    assert w.poll_once() == 0
    assert b.calls == ["events_summary"]
    assert not w.wake.is_set()


def test_chat_wakes_immediately() -> None:
    b, _, w = make()
    b.queue.append({"type": "player_chat", "seq": 1, "tick": 10, "prio": 3, "data": {"player": "x", "message": "hi"}})
    w.poll_once()
    assert w.wake.is_set()
    got = w.take()
    assert got["events"][0]["message"] == "hi"
    assert not w.wake.is_set()


def test_attacks_merge_by_area_and_coalesce() -> None:
    b, c, w = make()
    for i in range(5):
        b.queue.append({"type": "under_attack", "tick": 100 + i, "prio": 2, "data": {"pos": {"x": 10 + i, "y": 5}}})
    b.queue.append({"type": "under_attack", "tick": 200, "prio": 2, "data": {"pos": {"x": 500, "y": 5}}})
    w.poll_once()
    assert not w.wake.is_set()          # 合并窗口内先不唤醒
    c.t += 3.5
    w.poll_once()
    assert w.wake.is_set()
    evs = w.take()["events"]
    assert len(evs) == 2
    near = next(e for e in evs if e["pos"]["x"] < 100)
    assert near["count"] == 5 and near["since"] == 100 and near["tick"] == 104
    # 冷却：30 秒内同类不再唤醒
    b.queue.append({"type": "under_attack", "tick": 300, "prio": 2, "data": {"pos": {"x": 10, "y": 5}}})
    c.t += 5
    w.poll_once()
    c.t += 5
    w.poll_once()
    assert not w.wake.is_set()
    c.t += 30
    w.poll_once()
    assert w.wake.is_set()


def test_blocked_job_rewakes() -> None:
    b, c, w = make()
    b.queue.append({"type": "job_blocked", "tick": 1, "prio": 2, "data": {"id": 7, "missing": {"pipe": 3}}})
    c.t += 4
    w.poll_once()
    w.take()
    b.jobs[7] = {"state": "blocked", "missing": {"pipe": 3}}
    c.t += 60
    w.poll_once()
    assert not w.wake.is_set()
    c.t += 70
    w.poll_once()
    c.t += 4
    w.poll_once()
    assert w.wake.is_set()
    evs = w.take()["events"]
    assert any(e["type"] == "job_still_blocked" and e["id"] == 7 for e in evs)
    # 恢复后不再提醒
    b.jobs[7] = {"state": "running"}
    c.t += 200
    w.poll_once()
    assert 7 not in w._blocked


def test_space_age_multi_surface_events_merge_and_cooldown_isolation() -> None:
    """Space Age 跨星球事件隔离：
    1) 同类事件（turret_low_ammo / defense_damaged / entity_destroyed / agent_threat / 行星灾害）在不同星球互不合并；
    2) 冷却按 (类型, 星球) 隔离：Nauvis 触发 turret_low_ammo 后，Gleba 的同事件立刻在合并窗口后唤醒；
    3) agent_threat / entities_frozen / lightning_unprotected / defense_damaged 均携带 surface 并正常唤醒。"""
    from server.perception.watcher import merge_key

    # 1) 全套 Mod 0.2.0 跨星球事件合并键严格隔离
    assert merge_key({"type": "entity_destroyed", "data": {"surface": "nauvis", "pos": {"x": 10, "y": 10}}}) != \
        merge_key({"type": "entity_destroyed", "data": {"surface": "gleba", "pos": {"x": 10, "y": 10}}})
    assert merge_key({"type": "agent_threat", "data": {"agent": "main", "surface": "vulcanus"}}) != \
        merge_key({"type": "agent_threat", "data": {"agent": "main", "surface": "gleba"}})
    for ev_t in ("lightning_unprotected", "lightning_uncovered", "entities_frozen", "thermal_frozen",
                 "demolisher_threat", "demolisher_territory", "turret_low_ammo", "defense_damaged"):
        k_a = merge_key({"type": ev_t, "data": {"surface": "vulcanus"}})
        k_b = merge_key({"type": ev_t, "data": {"surface": "aquilo"}})
        assert k_a != k_b and "vulcanus" in k_a and "aquilo" in k_b

    # 2) 跨星球冷却隔离：Nauvis turret_low_ammo 刚唤醒并消费后，Gleba 的 turret_low_ammo 不被 Nauvis 120s 冷却吞掉
    b, c, w = make()
    b.queue.append({"type": "turret_low_ammo", "tick": 100, "prio": 2, "data": {"surface": "nauvis", "low": 2}})
    w.poll_once()
    c.t += 4
    w.poll_once()
    assert w.wake.is_set()
    evs1 = w.take()["events"]
    assert evs1[0]["surface"] == "nauvis"

    # 10 秒后（远小于 120s 冷却）Gleba 炮塔缺弹，应照常唤醒
    b.queue.append({"type": "turret_low_ammo", "tick": 700, "prio": 2, "data": {"surface": "gleba", "low": 4}})
    c.t += 10
    w.poll_once()
    c.t += 4
    w.poll_once()
    assert w.wake.is_set()
    evs2 = w.take()["events"]
    assert evs2[0]["surface"] == "gleba" and evs2[0]["low"] == 4

    # 3) agent_threat（火山星毁灭者/格莱巴踩踏者自动规避）保留 surface 并唤醒
    b.queue.append({"type": "agent_threat", "tick": 900, "prio": 2,
                    "data": {"agent": "main", "enemy": "small-demolisher", "surface": "vulcanus"}})
    c.t += 4
    w.poll_once()
    c.t += 4
    w.poll_once()
    assert w.wake.is_set()
    evs3 = w.take()["events"]
    assert evs3[0]["type"] == "agent_threat" and evs3[0]["surface"] == "vulcanus" and evs3[0]["enemy"] == "small-demolisher"
