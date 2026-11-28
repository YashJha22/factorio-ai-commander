"""L9 后台任务调度器：长施工工具不阻塞玩家聊天（C6：写状态事务串行执行）。

- 只读工具（观察、查事件、配比测算、发聊天、各类 status）直接执行，不排队、不加锁；
- 长施工工具（自举、按计划施工、补料续建、补采矿、接电网施工等）进入**单工作线程串行队列**，立即返回任务号；
- 后台忙时，其余会改状态的工具也排进同一队列，保证所有写操作严格串行；后台空闲时短的写操作直接执行；
- 同一工具 + 同一参数已在排队/执行中，直接返回已有任务号（防大模型反复提交）；
- 任务结束后回调 on_finish（守护进程把它作为 task_done / task_failed 事件推回事件监视器，立即唤醒大模型）。

只依赖标准库；分类规则是纯函数，便于单测与 MCP 端复用。
"""

from __future__ import annotations

import itertools
import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("fai.tasks")

# 纯只读工具（任何参数都不改游戏/账本状态）
READ_ONLY_TOOLS = frozenset({"world_observe", "world_events", "calc_ratio", "chat_player"})
# 无条件长施工工具
LONG_TOOLS = frozenset({"bootstrap_starter"})
# 按分支判定的只读动作：(工具名, 判别字段, 取值)
_READ_ONLY_VARIANTS = {
    ("execute_plan", "options.action", "ghost_status"),
    ("manage_engineers", "action", "status"),
    ("plan_defense", "action", "status"),
    ("plan_logistics", "kind", "trains_status"),
    ("plan_logistics", "kind", "rail_network_status"),
    ("space_ops", "action", "status"),
    ("space_ops", "action", "quotas"),
}
# 按分支判定的长施工动作
_LONG_VARIANTS = {
    ("execute_plan", "options.action", "run"),
    ("execute_plan", "options.action", "resume_jobs"),
    ("plan_logistics", "kind", "supply_ports"),
    ("plan_logistics", "kind", "power_link"),
    ("plan_logistics", "kind", "mining"),
    ("plan_logistics", "kind", "check_mines"),
    ("plan_logistics", "kind", "rail_direct"),
    ("plan_defense", "action", "resupply"),
    ("plan_defense", "action", "maintain"),
    ("evolve_factory", "action", "upgrade_factory"),
    ("evolve_factory", "action", "fill_modules"),
    ("evolve_factory", "action", "add_beacons"),
    ("evolve_factory", "action", "add_gas_sink"),
    ("evolve_factory", "action", "add_meters"),
    ("plan_factory", "spec.tier", "bus_seed"),     # 种子作坊：规划完立即施工
}


def _field(args: dict[str, Any], path: str) -> Any:
    cur: Any = args
    for part in path.split("."):
        if isinstance(cur, str):
            try:
                cur = json.loads(cur)
            except ValueError:
                return None
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _matches(name: str, args: dict[str, Any], table: set[tuple[str, str, str]]) -> bool:
    return any(tool == name and _field(args, path) == value for tool, path, value in table)


def is_read_only(name: str, args: dict[str, Any] | None) -> bool:
    a = args or {}
    if name in READ_ONLY_TOOLS:
        return True
    if name == "manage_engineers" and a.get("action") == "control_agent":
        act = _field(a, "spec.agent_action") or _field(a, "spec.action") or "status"
        return act in ("status", "inventory")
    if name == "plan_logistics" and a.get("kind") == "power_link" and _field(a, "spec.dry_run") is True:
        return True
    if name == "plan_logistics" and a.get("kind") == "check_mines" and not _field(a, "spec.repair"):
        return True
    return _matches(name, a, _READ_ONLY_VARIANTS)


def is_long(name: str, args: dict[str, Any] | None) -> bool:
    a = args or {}
    if is_read_only(name, a):
        return False
    if name in LONG_TOOLS:
        return True
    if name == "execute_plan" and _field(a, "options.action") is None and a.get("plan_id"):
        return True  # 不写 action 默认就是 run
    return _matches(name, a, _LONG_VARIANTS)


@dataclass
class BgTask:
    id: str
    tool: str
    args: dict[str, Any]
    source: str = ""
    status: str = "queued"            # queued | running | done | failed | cancelled
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    result: str = ""

    def brief(self, result_chars: int = 0) -> dict[str, Any]:
        out: dict[str, Any] = {"task": self.id, "tool": self.tool, "args": self.args, "status": self.status}
        if self.started is not None:
            end = self.finished or time.time()
            out["secs"] = round(end - self.started, 1)
        if result_chars and self.result:
            out["result"] = self.result if len(self.result) <= result_chars else self.result[:result_chars] + "…"
        return out


def _key(tool: str, args: dict[str, Any]) -> str:
    return tool + ":" + json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)


class TaskRunner:
    """单工作线程串行执行写操作；只读操作不经过这里。"""

    def __init__(self, execute: Callable[[str, dict[str, Any]], str],
                 on_finish: Callable[[BgTask], None] | None = None, history: int = 50) -> None:
        self._execute = execute
        self._on_finish = on_finish
        self._cv = threading.Condition()
        self._queue: deque[BgTask] = deque()
        self._running: BgTask | None = None
        self._inline = 0
        self._done: deque[BgTask] = deque(maxlen=history)
        self._ids = itertools.count(1)
        self._stop = False
        self._thread: threading.Thread | None = None

    # ---- 生命周期 ----

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop = False
        self._thread = threading.Thread(target=self._loop, name="fai-tasks", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        with self._cv:
            self._stop = True
            self._cv.notify_all()
        if self._thread:
            self._thread.join(timeout)

    # ---- 提交 ----

    def busy(self) -> bool:
        with self._cv:
            return self._running is not None or bool(self._queue) or self._inline > 0

    def submit(self, tool: str, args: dict[str, Any], source: str = "") -> tuple[BgTask, bool]:
        """进队列；同工具同参数已在排队/执行时返回 (已有任务, False)。"""
        k = _key(tool, args)
        with self._cv:
            for t in ([self._running] if self._running else []) + list(self._queue):
                if _key(t.tool, t.args) == k:
                    return t, False
            task = BgTask(id=f"t{next(self._ids)}", tool=tool, args=dict(args), source=source)
            self._queue.append(task)
            self._cv.notify_all()
            return task, True

    def run_or_queue(self, tool: str, args: dict[str, Any], long: bool, source: str = "") -> str:
        """写操作入口：长的、或后台正忙时排队并返回任务说明；否则在调用线程里直接执行（与工作线程互斥）。"""
        with self._cv:
            idle = self._running is None and not self._queue and self._inline == 0
            if not long and idle:
                self._inline += 1
                inline = True
            else:
                inline = False
        if not inline:
            task, new = self.submit(tool, args, source)
            pos = self.position(task.id)
            return json.dumps({
                "background_task": task.id, "status": task.status, "queue_position": pos, "new": new,
                "note": ("长施工已转入后台执行，完成后会作为【后台任务结果】事件通知你；不要重复提交，查进度用 "
                         "world_events(action='tasks')" if long else
                         "后台正在施工，这个改动已排在它后面执行，完成后会通知你"),
            }, ensure_ascii=False)
        try:
            return self._execute(tool, args)
        finally:
            with self._cv:
                self._inline -= 1
                self._cv.notify_all()

    # ---- 查询 / 取消 ----

    def position(self, task_id: str) -> int:
        with self._cv:
            if self._running and self._running.id == task_id:
                return 0
            for i, t in enumerate(self._queue, start=1):
                if t.id == task_id:
                    return i
            return -1

    def list(self) -> dict[str, Any]:
        with self._cv:
            return {
                "running": self._running.brief() if self._running else None,
                "queued": [t.brief() for t in self._queue],
                "recent": [t.brief(result_chars=300) for t in list(self._done)[-5:]],
            }

    def cancel(self, task_id: str) -> dict[str, Any]:
        with self._cv:
            for t in list(self._queue):
                if t.id == task_id:
                    self._queue.remove(t)
                    t.status = "cancelled"
                    t.finished = time.time()
                    self._done.append(t)
                    return {"cancelled": task_id}
            if self._running and self._running.id == task_id:
                return {"error": f"任务 {task_id} 正在执行，施工中途不能安全打断；等它结束或在游戏里处理"}
        return {"error": f"没有排队中的任务 {task_id}"}

    # ---- 工作线程 ----

    def _loop(self) -> None:
        while True:
            with self._cv:
                while not self._stop and (not self._queue or self._inline > 0):
                    self._cv.wait(0.5)
                if self._stop:
                    return
                task = self._queue.popleft()
                task.status = "running"
                task.started = time.time()
                self._running = task
            try:
                res = self._execute(task.tool, task.args)
                failed = res.lstrip().startswith('{"error"')
            except Exception as ex:  # noqa: BLE001 - 后台任务异常不能杀掉工作线程
                log.exception("后台任务 %s 异常", task.id)
                res = json.dumps({"error": f"{type(ex).__name__}: {ex}"}, ensure_ascii=False)
                failed = True
            with self._cv:
                task.result = res
                task.status = "failed" if failed else "done"
                task.finished = time.time()
                self._running = None
                self._done.append(task)
                self._cv.notify_all()
            if self._on_finish:
                try:
                    self._on_finish(task)
                except Exception:  # noqa: BLE001
                    log.exception("后台任务 %s 完成回调失败", task.id)
