"""后台低开销事件监听：每 200 ms 只问一次 events_summary（几十字节），有新事件才拉正文。

- 拉到的事件在 Python 端按 (类型, 合并键) 合并：数量累加、保留最新数据和首末时间；
- 只有 wake_types 里的事件会“唤醒”大模型，并受同类冷却与合并窗口约束；聊天不受冷却，立即唤醒；
- job_blocked 后迟迟不恢复，过 missing_materials_rewake_s 再唤醒一次；
- 用独立的 RCON 连接（Factorio 支持多条），不和建造等长请求抢同一把锁。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, Field

from server.core.config import WatchSettings
from server.core.utils import BridgeLike

log = logging.getLogger("fai.watcher")


class MergedEvent(BaseModel):
    type: str
    key: str
    count: int = 1
    first_tick: int = 0
    last_tick: int = 0
    prio: int = 1
    data: dict[str, Any] = Field(default_factory=dict)

    def brief(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type, "tick": self.last_tick, **self.data}
        if self.count > 1:
            out["count"] = self.count
            out["since"] = self.first_tick
        return out


def merge_key(ev: dict[str, Any]) -> str:
    """同一类事件里哪些可以合并：聊天每条独立；任务按 id；受袭按区域（跨星球隔离）；行星灾害按星球；其余按类型。"""
    t = str(ev.get("type"))
    d = ev.get("data") or {}
    surf = d.get("surface")
    s_pre = f"{surf}:" if (surf and str(surf) != "nauvis") else ""
    if t == "player_chat":
        return f"chat:{ev.get('seq')}"
    if t.startswith("task_"):
        return f"task:{d.get('task')}"
    if t.startswith("job_"):
        return f"job:{d.get('id')}"
    if t in ("under_attack", "entity_destroyed"):
        pos = d.get("pos") or d.get("position") or {}
        if isinstance(pos, dict) and "x" in pos:
            return f"{s_pre}{t}:{int(pos['x']) // 64},{int(pos['y']) // 64}"
        return f"{s_pre}{t}"
    if t.startswith("agent_"):
        return f"{s_pre}{t}:{d.get('agent') or d.get('id')}"
    if t == "research_finished":
        return f"research:{d.get('tech')}"
    if surf and t in ("turret_low_ammo", "defense_damaged", "low_power",
                      "entities_frozen", "thermal_frozen",
                      "lightning_unprotected", "lightning_uncovered",
                      "demolisher_threat", "demolisher_territory",
                      "spore_attack", "asteroid_damage"):
        return f"{t}:{surf}"
    if surf and str(surf) != "nauvis":
        return f"{t}:{surf}"
    return t


class EventWatcher:
    def __init__(self, bridge: BridgeLike, settings: WatchSettings | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.bridge = bridge
        self.s = settings or WatchSettings()
        self.clock = clock
        self._lock = threading.Lock()
        self._events: dict[str, MergedEvent] = {}
        self._order: list[str] = []
        self._wake_types: set[str] = set()
        self._wake_cd_keys: dict[str, str] = {}   # cd_key (按星球隔离) -> 事件类型
        self._last_wake: dict[str, float] = {}
        self._first_pending: float | None = None
        self._blocked: dict[int, float] = {}
        self.wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.errors = 0
        self.last_error = ""
        self.polls = 0

    # ---- 轮询 ----

    def poll_once(self) -> int:
        """问一次摘要，有事件就拉回来合并。返回新拉到的事件数。"""
        self.polls += 1
        summ = self.bridge.call("events_summary") or {}
        n = 0
        if int(summ.get("pending", 0)) > 0:
            got = self.bridge.call("poll_events", {"max": 64}) or {}
            evs = got.get("events") or []
            if isinstance(evs, list):
                for ev in evs:
                    self._ingest(ev)
                    n += 1
            if got.get("dropped"):
                self._ingest({"type": "events_dropped", "tick": 0, "prio": 1, "data": {"n": got["dropped"]}})
        self._check_blocked()
        self._decide_wake()
        return n

    def _ingest(self, ev: dict[str, Any]) -> None:
        t = str(ev.get("type"))
        key = merge_key(ev)
        tick = int(ev.get("last_tick") or ev.get("tick") or 0)
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        now = self.clock()
        with self._lock:
            cur = self._events.get(key)
            if cur is None:
                self._events[key] = MergedEvent(type=t, key=key, count=int(ev.get("count", 1)),
                                                first_tick=int(ev.get("tick") or tick), last_tick=tick,
                                                prio=int(ev.get("prio", 1)), data=dict(data))
                self._order.append(key)
            else:
                cur.count += int(ev.get("count", 1))
                cur.last_tick = max(cur.last_tick, tick)
                cur.data.update(data)
                cur.type = t
            if t in self.s.wake_types or t == "player_chat" or t.startswith("task_"):
                self._wake_types.add(t)
                surf = data.get("surface")
                cd_key = f"{t}:{surf}" if (surf and str(surf) != "nauvis") else t
                self._wake_cd_keys[cd_key] = t
                if self._first_pending is None:
                    self._first_pending = now
            if t == "job_blocked" and data.get("id") is not None:
                self._blocked[int(data["id"])] = now
            if t in ("job_done", "job_failed") and data.get("id") is not None:
                self._blocked.pop(int(data["id"]), None)

    def _check_blocked(self) -> None:
        """缺料卡住太久的任务再唤醒一次。"""
        now = self.clock()
        for jid, since in list(self._blocked.items()):
            if now - since < self.s.missing_materials_rewake_s:
                continue
            try:
                st = self.bridge.call("job_status", {"id": jid}) or {}
            except Exception as ex:  # noqa: BLE001 - 任务可能已被清理
                log.debug("job_status %s: %s", jid, ex)
                self._blocked.pop(jid, None)
                continue
            if st.get("state") != "blocked":
                self._blocked.pop(jid, None)
                continue
            self._blocked[jid] = now
            self._ingest({"type": "job_still_blocked", "tick": 0, "prio": 1,
                          "data": {"id": jid, "missing": st.get("missing")}})
            with self._lock:
                self._wake_types.add("job_blocked")
                self._wake_cd_keys["job_blocked"] = "job_blocked"
                if self._first_pending is None:
                    self._first_pending = now

    def _decide_wake(self) -> None:
        now = self.clock()
        with self._lock:
            if not self._wake_types:
                return
            if "player_chat" in self._wake_types or any(t.startswith("task_") for t in self._wake_types):
                self.wake.set()
                return
            ready = [ck for ck, t in self._wake_cd_keys.items()
                     if now - self._last_wake.get(ck, -1e18) >= self.s.type_cooldown_s.get(t, 0.0)]
            waited = now - (self._first_pending or now)
            if ready and waited >= self.s.coalesce_window_s:
                self.wake.set()

    def push_local(self, ev_type: str, data: dict[str, Any], prio: int = 3) -> None:
        """上层（L9 后台任务调度器）推入本地事件：不经游戏，按聊天同等优先级立即唤醒。"""
        self._ingest({"type": ev_type, "tick": 0, "prio": prio, "data": dict(data)})
        self._decide_wake()

    # ---- 取出 ----

    def take(self, max_events: int = 30, exclude_types: frozenset[str] | set[str] | None = None) -> dict[str, Any]:
        """取走合并后的事件（聊天和高优先级在前），并清掉唤醒标记。

        exclude_types 里的事件不取走、留在缓冲里并保持唤醒（大模型在一轮中途 poll 时不吞掉玩家聊天，
        聊天留给守护进程作为一轮独立的玩家指令处理并自动回复）。
        """
        now = self.clock()
        excl = set(exclude_types or ())
        with self._lock:
            evs = [self._events[k] for k in self._order]
            evs.sort(key=lambda e: (-e.prio, e.last_tick))
            kept = [e for e in evs if e.type in excl]
            cand = [e for e in evs if e.type not in excl]
            taken = cand[:max_events]
            rest = cand[max_events:] + kept
            self._events = {e.key: e for e in rest}
            self._order = [e.key for e in rest]
            kept_types = {e.type for e in kept}
            for ck, t in list(self._wake_cd_keys.items()):
                if t not in kept_types:
                    self._last_wake[ck] = now
            self._wake_types = {t for t in self._wake_types if t in kept_types}
            self._wake_cd_keys = {ck: t for ck, t in self._wake_cd_keys.items() if t in kept_types}
            if self._wake_types:
                self.wake.set()
            else:
                self._first_pending = None
                self.wake.clear()
        return {"events": [e.brief() for e in taken], "more": len(cand) - len(taken),
                **({"deferred": len(kept)} if kept else {})}

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {"pending": len(self._order), "wake": sorted(self._wake_types)}

    # ---- 后台线程 ----

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="fai-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _run(self) -> None:
        backoff = self.s.poll_interval_s
        while not self._stop.is_set():
            try:
                self.poll_once()
                backoff = self.s.poll_interval_s
            except Exception as ex:  # noqa: BLE001 - 断线等，退避后继续
                self.errors += 1
                self.last_error = str(ex)[:200]
                log.warning("事件轮询失败：%s", ex)
                backoff = min(10.0, max(backoff * 2, 1.0))
            self._stop.wait(backoff)
