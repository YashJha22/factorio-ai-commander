"""Stage 4B 测试：玩家显式控制的多 AI 虚拟工程师集群（agent_controller.lua + server/agent_swarm.py）。

覆盖：
1. 绝不静默自开默认工程师（初始化、查状态、派单、缺参校验全部严格拒绝隐式生成）；
2. 玩家显式编组（`configure_engineers` / `spawn_engineers(roster=...)`）与显式数量+职能
   （`spawn_engineers(count=N, role=...)`）及单星人数上限 `max_engineers_per_planet`；
3. 动态增删改派（`add_engineer` / `assign_engineer` / `remove_engineer`）与严格零作弊；
4. 职能隔离 + 区域/包围盒限定 + 就近空闲派单 + 原子防抢单锁（含多线程并发压测与死锁清理）；
5. 跨星球持久化（`<surface_dir>/engineer_swarm.json`）与重启恢复；
6. 未接线新 RPC 时自动降级 `control_agent` 兼容路径；
7. `mod/factorio_ai_bridge/modules/agent_controller.lua` Factorio 2.1 静态守卫（0 FORBIDDEN）与结构回归。
"""

from __future__ import annotations

import concurrent.futures
import json
import re
import threading
from pathlib import Path
from typing import Any

import pytest

from server.execution.swarm import (
    SWARM_STATE_FILENAME,
    VALID_ROLES,
    EngineerSpec,
    EngineerSwarm,
    SwarmError,
)
from server.core.config import Settings
from server.core.rcon_client import BridgeError


class FakeAgentBridge:
    """忠实模拟 agent_controller.lua 的多线程安全假桥接器。

    - 复现 Lua table_to_json 省略 nil 键的行为（未锁定时不返回 claimed_job 键）；
    - 支持 `legacy_control_lua=True` 模拟 control.lua 尚未接线新 RPC 的降级场景；
    - 严格校验零作弊（默认 allow_cheats=False）。
    """

    def __init__(self, *, legacy_control_lua: bool = False) -> None:
        self._lock = threading.Lock()
        self.legacy_control_lua = legacy_control_lua
        self.allow_cheats = False
        self.tick = 1000
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.agents: dict[str, dict[str, Any]] = {}
        self.claims: dict[str, str] = {}
        self.jobs: dict[int, dict[str, Any]] = {}
        self.claim_hook: Any = None  # 可选钩子：模拟并发瞬间 Lua 端状态突变
        self.spawn_hook: Any = None  # 可选钩子：模拟 spawn_ai_engineer 失败

    # ---- 测试操控辅助 ----

    def add_running_job(self, job_id: int, agent_id: str, state: str = "running") -> None:
        with self._lock:
            self.jobs[job_id] = {"id": job_id, "mode": "character", "agent_id": agent_id, "state": state}

    def set_pos(self, aid: str, x: float, y: float) -> None:
        with self._lock:
            self.agents[aid]["pos"] = {"x": float(x), "y": float(y)}

    def set_busy(self, aid: str, state: str = "BUILDING", step: str | None = "build", queue: int = 0) -> None:
        with self._lock:
            a = self.agents[aid]
            a["state"] = state
            a["runtime_task"] = step
            a["queue"] = queue

    def set_idle(self, aid: str) -> None:
        with self._lock:
            a = self.agents[aid]
            a["state"] = "IDLE"
            a["runtime_task"] = None
            a["queue"] = 0

    def set_inventory(self, aid: str, inv: dict[str, int], empty_slots: int | None = None) -> None:
        with self._lock:
            self.agents[aid]["inv"] = dict(inv)
            if empty_slots is not None:
                self.agents[aid]["empty_slots"] = empty_slots

    def set_health(self, aid: str, ratio: float) -> None:
        with self._lock:
            self.agents[aid]["health"] = float(ratio)

    def kill_agent(self, aid: str) -> None:
        with self._lock:
            a = self.agents[aid]
            a["alive"] = False
            a["state"] = "DEAD"
            a["health"] = 0.0
            prev = a.get("claimed_job")
            if prev is not None and self.claims.get(prev) == aid:
                self.claims.pop(prev, None)
            a["claimed_job"] = None

    def complete_build_job(self, aid: str, job_id: str) -> None:
        """模拟 Lua agent_tick 在 build 完工后自动释放 claimed_job 并回到 IDLE。"""
        with self._lock:
            a = self.agents[aid]
            if a.get("claimed_job") == job_id:
                a["claimed_job"] = None
                if self.claims.get(job_id) == aid:
                    self.claims.pop(job_id, None)
            a["state"] = "IDLE"
            a["runtime_task"] = None
            a["queue"] = 0

    # ---- 模拟 Lua 方法 ----

    def _status_of(self, aid: str) -> dict[str, Any]:
        a = self.agents[aid]
        alive = bool(a["alive"])
        state = a["state"] if alive else "DEAD"
        claimed_job = a.get("claimed_job") if alive else None
        busy = alive and (
            bool(a.get("runtime_task")) or int(a.get("queue", 0)) > 0 or bool(claimed_job) or state != "IDLE"
        )
        out: dict[str, Any] = {
            "id": aid,
            "name": a["name"],
            "surface": a["surface"],
            "state": state,
            "queue": int(a.get("queue", 0)),
            "task_desc": a.get("task_desc", ""),
            "zone": a.get("zone", ""),
            "active": a.get("active", True),
            "alive": alive,
            "busy": busy,
        }
        if a.get("role") is not None:
            out["role"] = a["role"]
        if a.get("area") is not None:
            out["area"] = a["area"]
        # 忠实模拟 Lua table：nil 值不写入 dict
        if claimed_job is not None:
            out["claimed_job"] = claimed_job
        if a.get("runtime_task") is not None:
            out["task"] = a["runtime_task"]
        if alive:
            out["pos"] = dict(a["pos"])
            out["health"] = a["health"]
            out["inv"] = dict(a.get("inv") or {})
            if a.get("empty_slots") is not None:
                out["empty_slots"] = a["empty_slots"]
            out["armed"] = bool(a.get("armed", False))
        return out

    def _spawn(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.spawn_hook is not None:
            self.spawn_hook(self, args)
        aid = str(args.get("id") or "main")
        req_surf = str(args.get("surface") or "").strip() or None
        old = self.agents.get(aid)
        if old is not None and req_surf and old["surface"] != req_surf:
            raise BridgeError("spawn_ai_engineer", f"AI 工程师 {aid} 已存在于地表 {old['surface']}")
        surf = req_surf or (old["surface"] if old is not None else "nauvis")
        if old and old["alive"]:
            self._apply_fields(old, args)
            return {
                "id": aid,
                "existed": True,
                "surface": old["surface"],
                "pos": dict(old["pos"]),
                "name": old["name"],
                "role": old.get("role"),
                "task_desc": old.get("task_desc", ""),
                "zone": old.get("zone", ""),
                "active": old.get("active", True),
            }
        pos = {"x": float(args.get("x", 0.0)), "y": float(args.get("y", 0.0))}
        if old:
            old["alive"] = True
            old["surface"] = surf
            old["pos"] = pos
            old["state"] = "IDLE"
            old["health"] = 1.0
            old["claimed_job"] = None
            self._apply_fields(old, args)
            return {"id": aid, "respawned": True, "surface": surf, "pos": pos, "name": old["name"]}
        rec: dict[str, Any] = {
            "id": aid,
            "name": str(args.get("name") or "AI 工程师"),
            "surface": surf,
            "pos": pos,
            "state": "IDLE",
            "queue": 0,
            "runtime_task": None,
            "role": args.get("role"),
            "task_desc": str(args.get("task_desc") if args.get("task_desc") is not None else (args.get("task") or "")),
            "zone": str(args.get("zone") or ""),
            "area": args.get("area"),
            "active": args.get("active", True) is not False,
            "claimed_job": None,
            "alive": True,
            "health": 1.0,
            "inv": {},
            "armed": False,
        }
        self.agents[aid] = rec
        return {
            "id": aid,
            "surface": surf,
            "pos": pos,
            "name": rec["name"],
            "role": rec["role"],
            "task_desc": rec["task_desc"],
            "zone": rec["zone"],
            "active": rec["active"],
        }

    @staticmethod
    def _apply_fields(a: dict[str, Any], args: dict[str, Any]) -> None:
        if args.get("role") is not None:
            a["role"] = str(args["role"])
        td = args.get("task_desc")
        if td is None and isinstance(args.get("task"), str):
            td = args["task"]
        if td is not None:
            a["task_desc"] = str(td)
        if args.get("zone") is not None:
            a["zone"] = str(args["zone"])
        if args.get("clear_area"):
            a["area"] = None
        elif args.get("area") is not None:
            a["area"] = args["area"]
        if args.get("active") is not None:
            a["active"] = args["active"] is not False
        if args.get("name"):
            a["name"] = str(args["name"])

    def _assign(self, args: dict[str, Any]) -> dict[str, Any]:
        aid = str(args.get("id") or "main")
        if aid not in self.agents:
            raise BridgeError("agent_assign", f"AI 工程师不存在: {aid}")
        req_surf = str(args.get("surface") or "").strip() or None
        if req_surf and self.agents[aid]["surface"] != req_surf:
            raise BridgeError("agent_assign", f"地表不匹配: {self.agents[aid]['surface']} != {req_surf}")
        self._apply_fields(self.agents[aid], args)
        return self._status_of(aid)

    def _claim(self, args: dict[str, Any]) -> dict[str, Any]:
        aid = str(args.get("id") or "")
        raw_job = args.get("job_id")
        if raw_job is None:
            raw_job = args.get("job")
        job = "" if raw_job is None else str(raw_job)
        if not aid or aid not in self.agents:
            raise BridgeError("agent_claim", f"AI 工程师不存在: {aid}")
        if not job:
            raise BridgeError("agent_claim", "agent_claim 缺少 job_id")
        if self.claim_hook is not None:
            self.claim_hook(self, aid, job)
        a = self.agents[aid]
        owner_id = self.claims.get(job)
        if owner_id is not None:
            owner = self.agents.get(owner_id)
            if not (owner and owner["alive"] and owner["state"] != "DEAD" and owner.get("claimed_job") == job):
                self.claims.pop(job, None)
                owner_id = None
        if owner_id is not None:
            if owner_id == aid and args.get("reentrant") is True:
                return {"claimed": True, "id": aid, "job_id": job, "already_owned": True}
            return {"claimed": False, "id": aid, "job_id": job, "owner": owner_id, "reason": "job_already_claimed"}
        if not a["alive"] or a["state"] == "DEAD":
            return {"claimed": False, "id": aid, "job_id": job, "reason": "agent_dead"}
        if not a.get("active", True):
            return {"claimed": False, "id": aid, "job_id": job, "reason": "agent_inactive"}
        if a.get("claimed_job") is not None and a["claimed_job"] != job:
            return {"claimed": False, "id": aid, "job_id": job, "current_job": a["claimed_job"], "reason": "agent_already_claimed"}
        if args.get("require_idle", True) and (a.get("runtime_task") or a.get("queue", 0) > 0 or a["state"] != "IDLE"):
            return {"claimed": False, "id": aid, "job_id": job, "state": a["state"], "reason": "agent_busy"}
        self.claims[job] = aid
        a["claimed_job"] = job
        return {"claimed": True, "id": aid, "job_id": job, "tick": self.tick}

    def _release(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_aid = args.get("id")
        aid = str(raw_aid) if (raw_aid is not None and str(raw_aid) != "") else None
        raw_job = args.get("job_id")
        if raw_job is None:
            raw_job = args.get("job")
        job = str(raw_job) if (raw_job is not None and str(raw_job) != "") else None
        if not aid and not job:
            raise BridgeError("agent_release", "agent_release 必须提供 id 或 job_id")
        if aid and job:
            a = self.agents.get(aid)
            if not a:
                if self.claims.get(job) == aid:
                    self.claims.pop(job, None)
                    return {"released": True, "id": aid, "job_id": job}
                return {"released": False, "id": aid, "job_id": job, "reason": "agent_not_found"}
            if a.get("claimed_job") is None:
                if self.claims.get(job) == aid:
                    self.claims.pop(job, None)
                return {"released": False, "id": aid, "job_id": job}
            if a.get("claimed_job") != job:
                return {"released": False, "id": aid, "job_id": job, "current_job": a.get("claimed_job"), "reason": "job_mismatch"}
            a["claimed_job"] = None
            if self.claims.get(job) == aid:
                self.claims.pop(job, None)
            return {"released": True, "id": aid, "job_id": job}
        if aid:
            a = self.agents.get(aid)
            if not a:
                return {"released": False, "id": aid, "job_id": None, "reason": "agent_not_found"}
            prev = a.get("claimed_job")
            a["claimed_job"] = None
            if prev is not None and self.claims.get(prev) == aid:
                self.claims.pop(prev, None)
            return {"released": prev is not None, "id": aid, "job_id": prev}
        assert job is not None
        owner_id = self.claims.pop(job, None)
        if not owner_id:
            return {"released": False, "id": None, "job_id": job}
        owner = self.agents.get(owner_id)
        if owner and owner.get("claimed_job") == job:
            owner["claimed_job"] = None
        return {"released": True, "id": owner_id, "job_id": job}

    def _remove(self, args: dict[str, Any]) -> dict[str, Any]:
        aid = str(args.get("id") or "")
        a = self.agents.get(aid)
        if not a:
            if args.get("ignore_missing"):
                return {"removed": False, "existed": False, "id": aid}
            raise BridgeError("agent_remove", f"AI 工程师不存在: {aid}")
        if args.get("surface") and a["surface"] != args["surface"]:
            raise BridgeError("agent_remove", "地表不匹配")
        prev = a.get("claimed_job")
        if prev is not None and self.claims.get(prev) == aid:
            self.claims.pop(prev, None)
        cancelled = 0
        for j in self.jobs.values():
            if j["mode"] == "character" and j["agent_id"] == aid and j["state"] in ("running", "blocked"):
                j["state"] = "cancelled"
                cancelled += 1
        del self.agents[aid]
        return {
            "removed": True,
            "id": aid,
            "name": a["name"],
            "surface": a["surface"],
            "released_job": prev,
            "cancelled_jobs": cancelled,
        }

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = dict(args or {})
        with self._lock:
            self.calls.append((cmd, args))
            if cmd == "spawn_ai_engineer":
                return self._spawn(args)
            if cmd == "agent_status":
                if args.get("id"):
                    aid = str(args["id"])
                    if aid not in self.agents:
                        raise BridgeError("agent_status", f"AI 工程师不存在: {aid}")
                    return self._status_of(aid)
                return [self._status_of(k) for k in sorted(self.agents)]
            if cmd in ("agent_assign", "agent_claim", "agent_release", "agent_remove"):
                if self.legacy_control_lua:
                    raise BridgeError(cmd, f"未知命令 {cmd}")
                return {
                    "agent_assign": self._assign,
                    "agent_claim": self._claim,
                    "agent_release": self._release,
                    "agent_remove": self._remove,
                }[cmd](args)
            if cmd == "control_agent":
                action = str(args.get("action") or "")
                p = dict(args.get("params") or {})
                if action == "assign":
                    p.setdefault("id", args.get("id") or "main")
                    return self._assign(p)
                if action == "claim":
                    p.setdefault("id", args.get("id") or "main")
                    return self._claim(p)
                if action == "release":
                    if "id" not in p:
                        if args.get("id") is not None:
                            p["id"] = args["id"]
                        elif "job_id" not in p and "job" not in p:
                            p["id"] = "main"
                    return self._release(p)
                if action == "remove":
                    p.setdefault("id", args.get("id") or "main")
                    return self._remove(p)
                raise BridgeError("control_agent", f"未知动作 {action}")
            raise BridgeError(cmd, f"未知命令 {cmd}")


def _make_swarm(
    tmp_path: Path,
    *,
    max_per_planet: int = 8,
    surface: str = "nauvis",
    legacy_control_lua: bool = False,
    bridge: FakeAgentBridge | None = None,
) -> tuple[EngineerSwarm, FakeAgentBridge]:
    b = bridge or FakeAgentBridge(legacy_control_lua=legacy_control_lua)
    s = Settings(
        state_file=tmp_path / "base_state.json",
        surface=surface,
        max_engineers_per_planet=max_per_planet,
    )
    return EngineerSwarm(b, s), b


# ---------------------------------------------------------------------------
# 1. 绝不静默自开默认工程师 & 显式玩家意图校验
# ---------------------------------------------------------------------------


def test_no_silent_auto_spawn_on_init_status_or_pick(tmp_path: Path) -> None:
    swarm, bridge = _make_swarm(tmp_path)
    # 初始化阶段不做任何桥接调用、不生成任何默认角色
    assert bridge.calls == []
    assert bridge.agents == {}

    st = swarm.swarm_status()
    assert st["total"] == 0
    assert st["engineers"] == []
    assert not any(cmd == "spawn_ai_engineer" for cmd, _ in bridge.calls)

    pick = swarm.pick_agent_for("build", (10, 20), claim_job_id="job-1")
    assert pick["ok"] is False
    assert pick["agent_id"] is None
    assert "尚未" in pick["reason"]
    assert bridge.agents == {}
    assert not any(cmd == "spawn_ai_engineer" for cmd, _ in bridge.calls)


def test_spawn_and_configure_require_explicit_player_intent(tmp_path: Path) -> None:
    swarm, bridge = _make_swarm(tmp_path)

    # 既无 roster 又无 count+role：拒绝猜测默认编组
    with pytest.raises(SwarmError):
        swarm.spawn_engineers()
    with pytest.raises(ValueError):  # SwarmError 继承 ValueError
        swarm.spawn_engineers(count=2)
    with pytest.raises(SwarmError):
        swarm.spawn_engineers(role="builder")
    with pytest.raises(SwarmError):
        swarm.spawn_engineers(count=0, role="builder")
    with pytest.raises(SwarmError):
        swarm.spawn_engineers(count=-1, role="builder")
    with pytest.raises(SwarmError):
        swarm.spawn_engineers(count=True, role="builder")  # type: ignore[arg-type]
    with pytest.raises(SwarmError):
        swarm.spawn_engineers(roster=[])
    with pytest.raises(SwarmError):
        swarm.configure_engineers(None)
    with pytest.raises(SwarmError):
        swarm.configure_engineers([])
    # 不允许混传 roster 与 count/role
    with pytest.raises(SwarmError):
        swarm.spawn_engineers(roster=[{"id": "b1", "role": "builder"}], count=1, role="builder")
    # 缺少或非法 role
    with pytest.raises(SwarmError):
        swarm.configure_engineers([{"id": "b1", "task": "扩建绿板区"}])
    with pytest.raises(SwarmError):
        swarm.configure_engineers([{"id": "b1", "role": "wizard"}])
    # 清单内重复 ID
    with pytest.raises(SwarmError):
        swarm.configure_engineers([
            {"id": "b1", "role": "builder", "task": "A"},
            {"id": "b1", "role": "defender", "task": "B"},
        ])
    # 非法 area
    with pytest.raises(SwarmError):
        swarm.configure_engineers([{"id": "b1", "role": "builder", "area": (10, 10, 5, 20)}])

    assert bridge.agents == {}
    assert not any(cmd == "spawn_ai_engineer" for cmd, _ in bridge.calls)


# ---------------------------------------------------------------------------
# 2. 玩家显式编组 / 数量+职能 / 零作弊 / 单星上限
# ---------------------------------------------------------------------------


def test_configure_engineers_explicit_roster_and_zero_cheat(tmp_path: Path) -> None:
    swarm, bridge = _make_swarm(tmp_path)

    # 严格零作弊：携带 items 直接拒绝，且不生成任何角色
    with pytest.raises(SwarmError, match="作弊"):
        swarm.configure_engineers([
            {"id": "b1", "role": "builder", "task": "建主总线", "items": {"iron-plate": 200}},
        ])
    assert bridge.agents == {}

    res = swarm.configure_engineers(
        [
            {"id": "b1", "role": "builder", "task": "建主总线", "zone": "main", "x": 10, "y": 20},
            {"id": "d1", "role": "defender", "task": "修北防线并补弹", "zone": "north-wall", "area": (-100, -200, 100, 0)},
            {"id": "l1", "role": "logistics", "task": "给矿场和电站加煤"},
            {"id": "e1", "role": "explorer", "task": "侦察东侧油田"},
            {"id": "c1", "role": "custom", "task": "只负责矿场铺铁轨", "zone": "rail-east"},
        ]
    )
    assert res["ok"] is True
    assert res["count"] == 5
    assert res["total_on_surface"] == 5

    # 校验所有 spawn_ai_engineer RPC 均严格无作弊字段
    spawn_calls = [args for cmd, args in bridge.calls if cmd == "spawn_ai_engineer"]
    assert len(spawn_calls) == 5
    assert all("items" not in a for a in spawn_calls)
    assert bridge.agents["b1"]["role"] == "builder"
    assert bridge.agents["b1"]["task_desc"] == "建主总线"
    assert bridge.agents["b1"]["zone"] == "main"
    assert bridge.agents["c1"]["role"] == "custom"
    assert bridge.agents["c1"]["task_desc"] == "只负责矿场铺铁轨"

    # 幂等更新已有工程师，且 replace=True 移除不在新清单中的旧角色
    pick = swarm.pick_agent_for("build", (10, 20), claim_job_id="job-replace")
    assert pick["agent_id"] == "b1"
    rep = swarm.configure_engineers(
        [{"id": "d1", "role": "defender", "task": "升级为全北线守卫", "zone": "north-wall"}],
        replace=True,
    )
    assert rep["ok"] is True
    assert set(rep["removed"]) == {"b1", "c1", "e1", "l1"}
    assert "job-replace" not in bridge.claims
    assert list(bridge.agents.keys()) == ["d1"]


def test_spawn_engineers_by_explicit_count_and_role(tmp_path: Path) -> None:
    swarm, bridge = _make_swarm(tmp_path)

    r1 = swarm.spawn_engineers(count=2, role="builder", task="扩建铁板区", zone="iron", x=10, y=5)
    assert r1["ok"] is True
    assert r1["count"] == 2
    ids1 = [e["id"] for e in r1["engineers"]]
    assert ids1 == ["builder-1", "builder-2"]
    assert bridge.agents["builder-1"]["pos"] == {"x": 10.0, "y": 5.0}
    assert bridge.agents["builder-2"]["pos"] == {"x": 12.0, "y": 5.0}
    assert all(bridge.agents[i]["task_desc"] == "扩建铁板区" and bridge.agents[i]["zone"] == "iron" for i in ids1)

    # 追加式开启第 3 个建造工程师与 1 个防御工程师，不覆盖已有
    r2 = swarm.spawn_engineers(count=1, role="builder", task="扩建绿板区", zone="circuits")
    r3 = swarm.spawn_engineers(count=1, role="defender", task="守卫西墙", zone="west-wall")
    assert [e["id"] for e in r2["engineers"]] == ["builder-3"]
    assert [e["id"] for e in r3["engineers"]] == ["defender-1"]
    assert swarm.swarm_status("nauvis")["total"] == 4


def test_max_engineers_per_planet_enforced_per_surface(tmp_path: Path) -> None:
    swarm, bridge = _make_swarm(tmp_path, max_per_planet=3)

    # 超上限必须整批原子拒绝（0 生成）
    with pytest.raises(SwarmError, match="上限"):
        swarm.spawn_engineers(count=4, role="builder", task="超限测试")
    assert bridge.agents == {}

    swarm.spawn_engineers(count=3, role="builder", task="主星建造")
    with pytest.raises(SwarmError, match="上限"):
        swarm.add_engineer("d1", "defender", task="第 4 人超限")

    # 更新已有 ID 不重复计数
    upd = swarm.add_engineer("builder-1", "builder", task="改建绿板")
    assert upd["ok"] is True and upd["total_on_surface"] == 3

    # 跨星球独立配额：vulcanus 也可开 3 名
    v = swarm.spawn_engineers(count=3, role="builder", task="火山星铸造区", surface="vulcanus")
    assert v["ok"] is True and v["total_on_surface"] == 3
    assert [e["id"] for e in v["engineers"]] == ["vulcanus-builder-1", "vulcanus-builder-2", "vulcanus-builder-3"]

    # 跨星球不得复用同名 ID
    with pytest.raises(SwarmError, match="跨星球"):
        swarm.add_engineer("builder-1", "defender", surface="fulgora", task="冲突 ID")

    # 移除 1 名后释放名额，允许再新增 1 名
    rem = swarm.remove_engineer("builder-3")
    assert rem["ok"] is True and rem["remaining_on_surface"] == 2
    added = swarm.add_engineer("d1", "defender", task="守北墙")
    assert added["ok"] is True and added["total_on_surface"] == 3


# ---------------------------------------------------------------------------
# 3. 动态增删改派（add / assign / remove）
# ---------------------------------------------------------------------------


def test_add_assign_and_remove_engineer_lifecycle(tmp_path: Path) -> None:
    swarm, bridge = _make_swarm(tmp_path)

    a = swarm.add_engineer("e-alpha", "builder", task="建绿板", zone="main", x=4, y=8, name="阿法")
    assert a["ok"] is True
    assert a["engineer"]["id"] == "e-alpha"
    assert a["engineer"]["name"] == "阿法"

    # 改派未知工程师必须报错，绝不隐式创建
    with pytest.raises(SwarmError, match="不存在"):
        swarm.assign_engineer("ghost", role="defender", task="不存在")
    assert "ghost" not in bridge.agents

    # 不传任何改动字段必须报错
    with pytest.raises(SwarmError):
        swarm.assign_engineer("e-alpha")

    # 玩家随时动态改派角色、任务、区域与包围盒
    asg = swarm.assign_engineer(
        "e-alpha",
        role="defender",
        task="守卫北墙并自动补弹维修",
        zone="north-wall",
        area=(-50, -120, 50, -10),
    )
    assert asg["ok"] is True and asg["synced_live"] is True
    assert asg["engineer"]["role"] == "defender"
    assert asg["engineer"]["task"] == "守卫北墙并自动补弹维修"
    assert bridge.agents["e-alpha"]["role"] == "defender"
    assert bridge.agents["e-alpha"]["task_desc"] == "守卫北墙并自动补弹维修"

    # 暂停后不可被派单
    swarm.assign_engineer("e-alpha", active=False)
    p_paused = swarm.pick_agent_for("repair", (0, -50), zone="north-wall")
    assert p_paused["ok"] is False and p_paused["agent_id"] is None
    assert "暂停" in p_paused["reason"]

    # 恢复激活并清除包围盒限制后，可承接区域外维修
    swarm.assign_engineer("e-alpha", active=True, clear_area=True)
    p_ok = swarm.pick_agent_for("repair", (500, 500), zone="north-wall", claim_job_id="rep-1")
    assert p_ok["ok"] is True and p_ok["agent_id"] == "e-alpha"

    # 跨地表误删报错
    with pytest.raises(SwarmError, match="不匹配"):
        swarm.remove_engineer("e-alpha", surface="vulcanus")

    # 正常移除：释放锁、销毁角色、从持久化删除
    rem = swarm.remove_engineer("e-alpha")
    assert rem["ok"] is True
    assert rem["removed"] == "e-alpha"
    assert rem["released_job"] == "rep-1"
    assert "e-alpha" not in bridge.agents
    assert "rep-1" not in bridge.claims

    with pytest.raises(SwarmError, match="不存在"):
        swarm.remove_engineer("e-alpha")


# ---------------------------------------------------------------------------
# 4. 职责隔离、区域/包围盒匹配、就近派单与原子防抢单锁
# ---------------------------------------------------------------------------


def test_role_isolation_and_closest_idle_routing(tmp_path: Path) -> None:
    swarm, bridge = _make_swarm(tmp_path)
    swarm.configure_engineers([
        {"id": "b1", "role": "builder", "task": "建主总线", "x": 0, "y": 0},
        {"id": "b2", "role": "builder", "task": "建冶炼区", "x": 100, "y": 0},
        {"id": "d1", "role": "defender", "task": "防御维修补弹", "x": 10, "y": 0},
        {"id": "l1", "role": "logistics", "task": "燃料搬运", "x": 5, "y": 0},
        {"id": "e1", "role": "explorer", "task": "探图侦察", "x": 8, "y": 0},
        {"id": "c1", "role": "custom", "task": "只负责矿场铺铁轨", "x": 2, "y": 0},
    ])

    # 建造任务只挑最近 builder（b2 距 (90,0) 为 10，绝不抢更近的 d1/l1/e1/c1）
    r_build = swarm.pick_agent_for("build", (90, 0))
    assert r_build["ok"] is True and r_build["agent_id"] == "b2" and r_build["distance"] == 10.0

    # 防御维修/补弹只挑 defender（绝不打断 builder）
    r_rep = swarm.pick_agent_for("repair", (90, 0))
    r_rearm = swarm.pick_agent_for("rearm", (90, 0))
    assert r_rep["agent_id"] == "d1" and r_rearm["agent_id"] == "d1"

    # 物流 / 探索 / 自定义严格隔离
    assert swarm.pick_agent_for("supply", (90, 0))["agent_id"] == "l1"
    assert swarm.pick_agent_for("refuel", (90, 0))["agent_id"] == "l1"
    assert swarm.pick_agent_for("scout", (90, 0))["agent_id"] == "e1"
    assert swarm.pick_agent_for("custom", (90, 0))["agent_id"] == "c1"
    assert swarm.pick_agent_for("rail_patrol_custom", (90, 0))["agent_id"] == "c1"

    # 等距时按 agent_id 字典序确定性决胜
    r_tie = swarm.pick_agent_for("build", (50, 0))
    assert r_tie["agent_id"] == "b1"

    # 当 defender 忙碌时，维修任务返回 None 且绝不打断空闲的 builder！
    bridge.set_busy("d1", state="REPAIRING", step="repair")
    r_busy = swarm.pick_agent_for("repair", (0, 0))
    assert r_busy["ok"] is False and r_busy["agent_id"] is None
    assert "忙碌" in r_busy["reason"]


def test_zone_and_area_scoping(tmp_path: Path) -> None:
    swarm, bridge = _make_swarm(tmp_path)
    swarm.configure_engineers([
        {"id": "b_north", "role": "builder", "task": "北区扩建", "zone": "north", "x": 50, "y": 0},
        {"id": "b_south", "role": "builder", "task": "南区扩建", "zone": "south", "x": 0, "y": 0},
        {"id": "b_global", "role": "builder", "task": "全星支援", "zone": "", "x": 10, "y": 0},
        {"id": "b_box", "role": "builder", "task": "东矿场专用", "area": (200, 200, 300, 300), "x": 250, "y": 250},
    ])

    # 指定 zone="north"：优先专区专家 b_north（即使 b_global 更近），绝不选 b_south
    r1 = swarm.pick_agent_for("build", (12, 0), zone="north")
    assert r1["agent_id"] == "b_north"

    # b_north 忙碌时可由未限区的 b_global 兜底，但绝不跨区调用 b_south
    bridge.set_busy("b_north", state="BUILDING", step="build")
    r2 = swarm.pick_agent_for("build", (12, 0), zone="north")
    assert r2["agent_id"] == "b_global"

    # 仅保留专区工程师时，请求无关区域返回 None + 清晰原因
    swarm.remove_engineer("b_global")
    swarm.remove_engineer("b_box")
    bridge.set_idle("b_north")
    r3 = swarm.pick_agent_for("build", (0, 0), zone="east-oil")
    assert r3["ok"] is False and r3["agent_id"] is None
    assert "east-oil" in r3["reason"]

    # area 几何包围盒严格限制：目标在盒外被排除，盒内命中
    swarm.add_engineer("b_box2", "builder", task="框内施工", area=(200, 200, 300, 300), x=210, y=210)
    swarm.remove_engineer("b_north")
    swarm.remove_engineer("b_south")
    assert swarm.pick_agent_for("build", (50, 50))["agent_id"] is None
    assert swarm.pick_agent_for("build", (250, 250))["agent_id"] == "b_box2"


def test_atomic_claim_lock_anti_steal_and_release(tmp_path: Path) -> None:
    swarm, bridge = _make_swarm(tmp_path)
    swarm.configure_engineers([
        {"id": "b1", "role": "builder", "task": "建厂 1", "x": 0, "y": 0},
        {"id": "b2", "role": "builder", "task": "建厂 2", "x": 100, "y": 0},
    ])

    # 1) 认领 job-101 -> 分配给最近的 b2 并原子锁定
    p1 = swarm.pick_agent_for("build", (90, 0), claim_job_id="job-101")
    assert p1["ok"] is True and p1["agent_id"] == "b2" and p1["claimed_job"] == "job-101"
    assert bridge.claims == {"job-101": "b2"}

    # 2) 再次尝试派发同一个 job-101 -> 原子拒绝，绝不派给空闲的 b1！
    p_dup = swarm.pick_agent_for("build", (90, 0), claim_job_id="job-101")
    assert p_dup["ok"] is False and p_dup["agent_id"] is None and p_dup.get("owner") == "b2"
    assert "job-101" in p_dup["reason"]

    # 3) 派发新任务 job-102 -> b2 已被锁，自动派给空闲的 b1
    p2 = swarm.pick_agent_for("build", (90, 0), claim_job_id="job-102")
    assert p2["ok"] is True and p2["agent_id"] == "b1" and p2["claimed_job"] == "job-102"

    # 4) 再派 job-103 -> 两人全忙，返回 None 绝不偷偷加人
    p3 = swarm.pick_agent_for("build", (50, 0), claim_job_id="job-103")
    assert p3["ok"] is False and p3["agent_id"] is None
    assert len(bridge.agents) == 2

    # 5) 错误 job_id 释放被拒绝且保留原锁
    bad_rel = swarm.release_claim("b2", "wrong-job")
    assert bad_rel["ok"] is False and bad_rel["released"] is False and bad_rel["reason"] == "job_mismatch"
    assert bridge.claims["job-101"] == "b2"

    # 6) 正确释放 b2 的 job-101 -> b2 立刻可接 job-103
    ok_rel = swarm.release_claim("b2", "job-101")
    assert ok_rel["ok"] is True and ok_rel["released"] is True and ok_rel["job_id"] == "job-101"
    p4 = swarm.pick_agent_for("build", (90, 0), claim_job_id="job-103")
    assert p4["ok"] is True and p4["agent_id"] == "b2"

    # 7) Lua 端 build 完工自动释放 b1 的 job-102 -> Python 同步状态后 b1 立刻可接 job-104
    bridge.complete_build_job("b1", "job-102")
    p5 = swarm.pick_agent_for("build", (10, 0), claim_job_id="job-104")
    assert p5["ok"] is True and p5["agent_id"] == "b1"

    # 8) 角色阵亡自动清陈旧锁：b2 死亡后，释放出来的 b1 可重接 job-103
    swarm.release_claim("b1", "job-104")
    bridge.kill_agent("b2")
    p6 = swarm.pick_agent_for("build", (90, 0), claim_job_id="job-103")
    assert p6["ok"] is True and p6["agent_id"] == "b1"

    # 9) 竞态顺延：当第 1 候选在 claim 瞬间突然变忙时，自动顺延认领第 2 候选
    swarm.release_claim("b1", "job-103")
    swarm.add_engineer("b3", "builder", task="替补", x=85, y=0)
    tripped = {"done": False}

    def _make_b3_busy_at_claim(br: FakeAgentBridge, aid: str, _job: str) -> None:
        if aid == "b3" and not tripped["done"]:
            tripped["done"] = True
            br.agents["b3"]["state"] = "BUILDING"
            br.agents["b3"]["runtime_task"] = "build"

    bridge.claim_hook = _make_b3_busy_at_claim
    p_fall = swarm.pick_agent_for("build", (90, 0), claim_job_id="job-race")
    bridge.claim_hook = None
    assert p_fall["ok"] is True and p_fall["agent_id"] == "b1" and p_fall["claimed_job"] == "job-race"


def test_concurrent_threads_never_double_claim_same_job(tmp_path: Path) -> None:
    swarm, bridge = _make_swarm(tmp_path)
    swarm.spawn_engineers(count=6, role="builder", task="并发施工压测")

    # 12 线程同时争抢同一 job-same -> 必须且仅有 1 个成功
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        futs = [ex.submit(swarm.pick_agent_for, "build", (0, 0), claim_job_id="job-same") for _ in range(12)]
        results = [f.result() for f in futs]

    winners = [r for r in results if r["ok"]]
    losers = [r for r in results if not r["ok"]]
    assert len(winners) == 1
    assert len(losers) == 11
    assert all(r["agent_id"] is None for r in losers)

    swarm.release_claim(winners[0]["agent_id"], "job-same")

    # 6 个不同任务并发派发给 6 名工程师 -> 6 人 6 单互不撞车
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs2 = [ex.submit(swarm.pick_agent_for, "build", (i * 5, 0), claim_job_id=f"j-{i}") for i in range(6)]
        res2 = [f.result() for f in futs2]

    assert all(r["ok"] for r in res2)
    picked_agents = [r["agent_id"] for r in res2]
    assert len(set(picked_agents)) == 6
    assert len(bridge.claims) == 6


# ---------------------------------------------------------------------------
# 5. 状态总览、跨星球持久化与重启恢复
# ---------------------------------------------------------------------------


def test_swarm_status_full_schema_and_multi_surface(tmp_path: Path) -> None:
    swarm, bridge = _make_swarm(tmp_path)
    swarm.configure_engineers([
        {"id": "b1", "role": "builder", "task": "扩建绿板区", "zone": "main", "x": 12, "y": -5},
        {"id": "d1", "role": "defender", "task": "守卫北墙并自动补弹维修", "zone": "north-wall", "x": 0, "y": -80},
    ], surface="nauvis")
    swarm.add_engineer("v-b1", "builder", task="火山星熔炼", surface="vulcanus", x=30, y=40)

    bridge.set_inventory("b1", {"transport-belt": 120, "inserter": 40}, empty_slots=0)
    bridge.set_health("d1", 0.75)
    swarm.pick_agent_for("build", (12, -5), surface="nauvis", claim_job_id="job-7")

    st_all = swarm.swarm_status()
    assert st_all["total"] == 3
    assert st_all["by_surface"] == {"nauvis": 2, "vulcanus": 1}
    assert st_all["by_role"] == {"builder": 2, "defender": 1}
    assert st_all["claims"] == {"job-7": "b1"}
    assert st_all["busy"] == 1 and st_all["idle"] == 2

    required_keys = {
        "id", "role", "task", "zone", "surface", "position",
        "busy", "claimed_job", "alive", "health", "inventory_summary",
    }
    by_id = {e["id"]: e for e in st_all["engineers"]}
    for rec in by_id.values():
        assert required_keys.issubset(rec.keys())

    assert by_id["b1"]["busy"] is True
    assert by_id["b1"]["claimed_job"] == "job-7"
    assert by_id["b1"]["inventory_summary"] == {"transport-belt": 120, "inserter": 40}
    assert by_id["b1"]["empty_slots"] == 0          # 背包空格透传（对比实验：0 空格时模型看不出背包满了）
    assert by_id["b1"]["position"] == {"x": 12.0, "y": -5.0}
    assert by_id["d1"]["health"] == 0.75
    assert by_id["d1"]["busy"] is False

    # 按地表过滤
    st_nauvis = swarm.swarm_status(surface="nauvis")
    st_vulc = swarm.swarm_status(surface="vulcanus")
    assert st_nauvis["total"] == 2 and {e["id"] for e in st_nauvis["engineers"]} == {"b1", "d1"}
    assert st_vulc["total"] == 1 and [e["id"] for e in st_vulc["engineers"]] == ["v-b1"]


def test_persistence_across_restart_multi_planet(tmp_path: Path) -> None:
    swarm1, bridge = _make_swarm(tmp_path)
    swarm1.configure_engineers([
        {"id": "b1", "role": "builder", "task": "建主总线", "zone": "main", "x": 1, "y": 2},
        {"id": "d1", "role": "defender", "task": "修北墙", "zone": "north", "area": (-10, -50, 10, 0)},
    ], surface="nauvis")
    swarm1.add_engineer("v1", "logistics", task="火山星送方解石", surface="vulcanus", x=20, y=30)

    nauvis_file = tmp_path / "worlds" / "nauvis.world.json"
    vulcanus_file = tmp_path / "worlds" / "vulcanus.world.json"
    assert nauvis_file.is_file()
    assert vulcanus_file.is_file()

    # 校验磁盘 WorldStore 单一事实源 JSON 内容准确
    raw_n = json.loads(nauvis_file.read_text(encoding="utf-8"))["swarm"]
    assert set(raw_n["engineers"].keys()) == {"b1", "d1"}
    assert raw_n["engineers"]["d1"]["area"] == [-10.0, -50.0, 10.0, 0.0]

    # 模拟服务重启：新实例读取同一目录（不传旧内存状态）
    swarm2, _ = _make_swarm(tmp_path, bridge=bridge)
    assert swarm2.get_engineer("b1") == EngineerSpec(
        id="b1", role="builder", task="建主总线", zone="main", surface="nauvis", home=(1.0, 2.0),
    )
    assert swarm2.get_engineer("d1").area == (-10.0, -50.0, 10.0, 0.0)  # type: ignore[union-attr]
    assert swarm2.get_engineer("v1").surface == "vulcanus"  # type: ignore[union-attr]
    assert swarm2.swarm_status()["total"] == 3

    # 重启后移除 1 名并再次重启验证删除持久化
    swarm2.remove_engineer("d1")
    swarm3, _ = _make_swarm(tmp_path, bridge=bridge)
    assert swarm3.get_engineer("d1") is None
    assert [e["id"] for e in swarm3.list_roster("nauvis")] == ["b1"]

    # 重启面对全新游戏存档（Lua 中尚无角色）：查状态/派单绝不偷生，但可用 list_roster 一键按玩家原编组恢复
    fresh_bridge = FakeAgentBridge()
    swarm4, _ = _make_swarm(tmp_path, bridge=fresh_bridge)
    st_unspawned = swarm4.swarm_status("nauvis")
    assert st_unspawned["total"] == 1
    assert st_unspawned["engineers"][0]["alive"] is False
    assert st_unspawned["engineers"][0]["state"] == "NOT_SPAWNED"
    assert swarm4.pick_agent_for("build", (0, 0))["agent_id"] is None
    assert fresh_bridge.agents == {}

    restored = swarm4.configure_engineers(swarm4.list_roster("nauvis"), surface="nauvis")
    assert restored["ok"] is True and restored["count"] == 1
    assert "b1" in fresh_bridge.agents


def test_edge_cases_invalid_inputs_and_job_only_release(tmp_path: Path) -> None:
    swarm, bridge = _make_swarm(tmp_path)
    swarm.add_engineer("b1", "builder", task="边界测试", area={"left_top": {"x": 0, "y": 0}, "right_bottom": {"x": 50, "y": 50}})

    # 非法坐标 / 非法 task_kind / 空 release_claim
    with pytest.raises(SwarmError):
        swarm.pick_agent_for("", (0, 0))
    with pytest.raises(SwarmError):
        swarm.pick_agent_for("build", (float("nan"), 0))
    with pytest.raises(SwarmError):
        swarm.pick_agent_for("build", (True, 0))  # type: ignore[arg-type]
    with pytest.raises(SwarmError):
        swarm.release_claim(None, None)

    # 仅凭 job_id 释放锁
    p = swarm.pick_agent_for("build", {"x": 10, "y": 10}, claim_job_id="job-by-id")
    assert p["ok"] is True and p["agent_id"] == "b1"
    rel = swarm.release_claim(None, "job-by-id")
    assert rel["ok"] is True and rel["released"] is True and rel["agent_id"] == "b1"
    assert bridge.claims == {}

    # 释放一个并未锁定的工程师：干净返回 released=False
    rel_noop = swarm.release_claim("b1")
    assert rel_noop["ok"] is True and rel_noop["released"] is False


# ---------------------------------------------------------------------------
# 6. 降级兼容（未接线 control.lua -> control_agent）& Commander 集成
# ---------------------------------------------------------------------------


def test_fallback_to_control_agent_when_new_rpcs_unwired(tmp_path: Path) -> None:
    swarm, bridge = _make_swarm(tmp_path, legacy_control_lua=True)

    swarm.add_engineer("b1", "builder", task="旧桥测试")
    asg = swarm.assign_engineer("b1", task="通过 control_agent 改派", zone="west")
    assert asg["ok"] is True and bridge.agents["b1"]["task_desc"] == "通过 control_agent 改派"

    pick = swarm.pick_agent_for("build", (0, 0), zone="west", claim_job_id="legacy-job")
    assert pick["ok"] is True and pick["agent_id"] == "b1" and bridge.claims == {"legacy-job": "b1"}

    rel = swarm.release_claim("b1", "legacy-job")
    assert rel["ok"] is True and rel["released"] is True and bridge.claims == {}

    rem = swarm.remove_engineer("b1")
    assert rem["ok"] is True and "b1" not in bridge.agents
    ctrl_actions = [a["action"] for cmd, a in bridge.calls if cmd == "control_agent"]
    assert ctrl_actions == ["assign", "claim", "release", "remove"]


def test_commander_integration_and_adopt_legacy_agent(tmp_path: Path) -> None:
    from server.execution.runtime import FactoryRuntime as Commander

    bridge = FakeAgentBridge()
    settings = Settings(state_file=tmp_path / "base_state.json", surface="nauvis")
    cmd = Commander(settings, bridge)
    swarm = EngineerSwarm(cmd)

    # 玩家先用老接口生成了 "main"（无 role），未纳管前 pick_agent_for 不会擅自征用
    bridge.call("spawn_ai_engineer", {"id": "main", "x": 0, "y": 0, "name": "老工程师"})
    assert swarm.pick_agent_for("build", (0, 0))["agent_id"] is None

    # 玩家显式改派 "main" 为 builder 后正式纳管
    adopted = swarm.assign_engineer("main", role="builder", task="主基地扩建")
    assert adopted["ok"] is True
    assert swarm.pick_agent_for("build", (0, 0))["agent_id"] == "main"

    # Commander 切换地表后 EngineerSwarm 自动跟随 default_surface
    cmd.s.surface = "vulcanus"
    assert swarm.default_surface == "vulcanus"
    swarm.add_engineer("v-def", "defender", task="守卫火山基地")
    assert swarm.get_engineer("v-def").surface == "vulcanus"  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# 7. Lua 静态合规校验（Factorio 2.1 FORBIDDEN=0 + 新接口与结构守卫）
# ---------------------------------------------------------------------------


def test_agent_controller_lua_api_compliance_and_structure() -> None:
    from tools.check_lua_api import FORBIDDEN, strip_lua

    lua_path = Path(__file__).resolve().parents[1] / "mod" / "factorio_ai_bridge" / "modules" / "agent_controller.lua"
    raw = lua_path.read_text(encoding="utf-8")
    cleaned = strip_lua(raw)

    # 1) 0 FORBIDDEN 违规
    for ln, line in enumerate(cleaned.splitlines(), 1):
        for rx, why in FORBIDDEN:
            assert not rx.search(line), f"agent_controller.lua:{ln} 触发禁用规则 {why}: {line}"

    # 2) 新增导出函数与存储表全部存在
    for sym in (
        "storage.agent_claims",
        "function A.spawn(args)",
        "function A.status(id)",
        "function A.list(args)",
        "function A.assign(args)",
        "function A.claim(args)",
        "function A.release(args)",
        "function A.claims()",
        "function A.remove(args)",
    ):
        assert sym in raw, f"agent_controller.lua 缺少关键定义：{sym}"

    # 3) role / task_desc / zone / claimed_job / alive / busy 与 A.command 降级分支齐全
    for token in (
        "task_desc",
        "claimed_job",
        "job_already_claimed",
        "job_mismatch",
        'action == "assign"',
        'action == "claim"',
        'action == "release"',
        'action == "remove"',
        "release_agent_claim",
        "cancel_agent_jobs",
        "non_empty",
        "args.reentrant == true",
        "a.claimed_job == nil",
        "if a.active == false then return end",
        'job.state ~= "running" and job.state ~= "blocked"',
        "claim_job_id",
        "cancelled_jobs",
    ):
        assert token in raw, f"agent_controller.lua 缺少关键字段/分支：{token}"

    # 4) 保持运行时任务步表 a.task 完整语义不被 task_desc 污染
    assert "if a.task then s.task = a.task.kind; s.job = a.task.job end" in raw
    assert "a.task = nil" in raw

    # 5) 严格块栈平衡校验 + 无 Python 误写 + Lua 5.2 顶层 local 数量 < 200
    assert cleaned.count("(") == cleaned.count(")")
    assert cleaned.count("{") == cleaned.count("}")
    assert cleaned.count("[") == cleaned.count("]")

    for pat in (r"!=", r"\belif\b", r"\bNone\b", r"\bTrue\b", r"\bFalse\b"):
        assert not re.search(pat, cleaned), f"agent_controller.lua 疑似混入 Python 语法: {pat}"

    top_locals = [ln for ln in cleaned.splitlines() if ln.startswith("local ")]
    assert len(top_locals) < 180, f"顶层 local 数量过多（Lua 5.2 上限 200）：{len(top_locals)}"

    tokens = list(re.finditer(r"\b(?:function|if|then|elseif|else|for|while|do|repeat|until|end)\b|[(){}\[\]]", cleaned))
    stack: list[tuple[str, int]] = []
    expect_do = False
    for m in tokens:
        tok = m.group(0)
        ln = cleaned[: m.start()].count("\n") + 1
        if tok in ("(", "{", "["):
            stack.append((tok, ln))
        elif tok in (")", "}", "]"):
            pair = {")": "(", "}": "{", "]": "["}[tok]
            assert stack and stack[-1][0] == pair, f"line {ln}: unmatched {tok}"
            stack.pop()
        elif tok in ("function", "if", "repeat"):
            stack.append((tok, ln))
        elif tok in ("for", "while"):
            stack.append((tok, ln))
            expect_do = True
        elif tok == "do":
            if expect_do:
                expect_do = False
            else:
                stack.append(("do", ln))
        elif tok == "until":
            assert stack and stack[-1][0] == "repeat", f"line {ln}: unmatched until"
            stack.pop()
        elif tok == "end":
            assert stack and stack[-1][0] in ("function", "if", "for", "while", "do"), f"line {ln}: unmatched end"
            stack.pop()
    assert not stack, f"Lua 存在未闭合块：{stack}"

    # 6) 全部枚举角色常量一致
    assert VALID_ROLES == ("builder", "defender", "logistics", "explorer", "custom")


# ---------------------------------------------------------------------------
# 8. 深度回归测试（对抗性审查发现的全部边界条件）
# ---------------------------------------------------------------------------


def test_dual_swarm_instances_atomic_claim_never_double_grants_same_agent(tmp_path: Path) -> None:
    """Bug A 回归：两套独立 EngineerSwarm 实例并发争抢同一 job_id 且挑中同一最近工程师时，
    Lua A.claim 必须拒绝二次占锁（不能因 owner_id == id 而返回 claimed=true）。"""
    bridge = FakeAgentBridge()
    swarm_a, _ = _make_swarm(tmp_path, bridge=bridge)
    swarm_a.add_engineer("b1", "builder", task="主总线施工", x=0, y=0)

    # 第二个实例读取同一持久化目录与同一桥接器（模拟多进程/并发客户端）
    swarm_b, _ = _make_swarm(tmp_path, bridge=bridge)

    # 模拟竞态：在 swarm_b 发起 claim 瞬间，swarm_a 刚抢先锁住同一工程师 b1 的同一任务 job-dup
    raced = {"fired": False}

    def _steal_same_agent_before_claim(br: FakeAgentBridge, aid: str, job: str) -> None:
        if not raced["fired"] and aid == "b1" and job == "job-dup":
            raced["fired"] = True
            br.claims[job] = "b1"
            br.agents["b1"]["claimed_job"] = job

    bridge.claim_hook = _steal_same_agent_before_claim
    res_b = swarm_b.pick_agent_for("build", (0, 0), claim_job_id="job-dup")
    bridge.claim_hook = None

    assert res_b["ok"] is False
    assert res_b["agent_id"] is None
    assert res_b.get("owner") == "b1"
    assert "job-dup" in res_b["reason"]

    # 直接连续两次调 agent_claim 也绝不允许非 reentrant 重复拿锁
    direct = bridge.call("agent_claim", {"id": "b1", "job_id": "job-dup"})
    assert direct["claimed"] is False and direct["reason"] == "job_already_claimed"


def test_idempotent_release_after_auto_release_or_death_and_numeric_job_ids(tmp_path: Path) -> None:
    """Bug B + 数值 job_id 回归：build 完工/角色阵亡自动释放后再次 release_claim(aid, jid) 必须幂等成功
    且清理本地缓存，而非误报 job_mismatch；同时支持整数 0 / 42 作为 job_id 并拒绝 bool。"""
    swarm, bridge = _make_swarm(tmp_path)
    swarm.add_engineer("b1", "builder", task="施工", x=0, y=0)

    # 1) 整数 job_id=42（如 Lua build job ID）与 0 均可正常锁定和释放
    p_num = swarm.pick_agent_for("build", (0, 0), claim_job_id=42)
    assert p_num["ok"] is True and p_num["claimed_job"] == "42"
    assert bridge.claims == {"42": "b1"}

    # Lua 端 build 完工自动释放（不经由 Python release_claim）
    bridge.complete_build_job("b1", "42")

    # Python finally 清理调用 release_claim("b1", 42) 必须幂等成功（ok=True）并清掉本地缓存
    rel1 = swarm.release_claim("b1", 42)
    assert rel1["ok"] is True
    assert rel1["reason"] == ""
    assert "42" not in swarm._claims
    assert "b1" not in swarm._agent_claims

    # 第二次重复调用同样幂等返回 ok=True, released=False
    rel2 = swarm.release_claim("b1", 42)
    assert rel2["ok"] is True and rel2["released"] is False

    # 2) job_id=0 不被 falsy 误判
    p_zero = swarm.pick_agent_for("build", (0, 0), claim_job_id=0)
    assert p_zero["ok"] is True and p_zero["claimed_job"] == "0"
    rel_zero = swarm.release_claim("b1", 0)
    assert rel_zero["ok"] is True and rel_zero["released"] is True and rel_zero["job_id"] == "0"

    # 3) 拒绝 bool 类型 job_id / claim_job_id
    with pytest.raises(SwarmError):
        swarm.pick_agent_for("build", (0, 0), claim_job_id=True)  # type: ignore[arg-type]
    with pytest.raises(SwarmError):
        swarm.release_claim("b1", False)  # type: ignore[arg-type]


def test_replace_rolls_back_safely_on_spawn_error_and_cancels_running_jobs(tmp_path: Path) -> None:
    """Bug D + G3 回归：
    - replace=True 新角色生成失败时，旧角色不得被提前误删；
    - replace=True 或 remove_engineer 移除正在施工的角色时，返回 cancelled_jobs 并取消孤儿 character 任务。"""
    swarm, bridge = _make_swarm(tmp_path)
    swarm.configure_engineers([
        {"id": "b1", "role": "builder", "task": "老建造 1"},
        {"id": "b2", "role": "builder", "task": "老建造 2"},
    ])
    bridge.add_running_job(11, "b1", state="running")
    bridge.add_running_job(12, "b1", state="blocked")

    # 模拟新角色生成失败：旧角色 b1/b2 必须完好保留
    def _fail_new_spawn(_br: FakeAgentBridge, args: dict[str, Any]) -> None:
        if args.get("id") == "b-new":
            raise BridgeError("spawn_ai_engineer", "附近找不到可站立的位置")

    bridge.spawn_hook = _fail_new_spawn
    with pytest.raises(BridgeError):
        swarm.configure_engineers([{"id": "b-new", "role": "builder", "task": "新建造"}], replace=True)
    bridge.spawn_hook = None
    assert set(bridge.agents.keys()) == {"b1", "b2"}
    assert bridge.jobs[11]["state"] == "running"

    # 移除 b1 时取消其名下 running/blocked 施工任务并报告 cancelled_jobs=2
    rem = swarm.remove_engineer("b1")
    assert rem["ok"] is True
    assert rem["cancelled_jobs"] == 2
    assert bridge.jobs[11]["state"] == "cancelled"
    assert bridge.jobs[12]["state"] == "cancelled"


def test_reconfigure_clears_stale_area_and_respects_spec_surface_and_defaults(tmp_path: Path) -> None:
    """Bug G1/G2/G4/G5/G6/G7/G8 回归：
    - 重新配置去掉 area 时必须同步向 Lua 发 clear_area=True；
    - EngineerSpec 未显式指定 surface 时应继承 configure_engineers(..., surface=...)；
    - blank surface="" 在查询/移除/改派中被视作未指定过滤；
    - spawn_engineers(roster=..., task=..., zone=...) 补齐缺省字段，且自动 ID 避开未纳管活体角色；
    - assign_engineer 纳管未纳管活体角色时保留其 area，且禁止同时传 clear_area=True 与 area；
    - swarm_status 对已阵亡角色返回 state="DEAD"/busy=False/claimed_job=None，并保留未纳管角色 area。"""
    swarm, bridge = _make_swarm(tmp_path)

    # G8: 禁止 allow_cheats=True
    with pytest.raises(SwarmError, match="作弊"):
        swarm.configure_engineers([{"id": "cheat1", "role": "builder", "allow_cheats": True}])

    # G1: 先设 area，再重新配置去掉 area -> Lua 侧 area 必须被清空
    swarm.add_engineer("b1", "builder", task="限定区施工", area=(0, 0, 10, 10))
    assert bridge.agents["b1"]["area"] is not None
    swarm.add_engineer("b1", "builder", task="全星施工")
    assert bridge.agents["b1"]["area"] is None
    assert swarm.pick_agent_for("build", (500, 500))["agent_id"] == "b1"

    # G2: EngineerSpec 未显式传 surface 时应采用 configure_engineers 的 surface="vulcanus"
    spec_v = EngineerSpec(id="v-spec", role="builder", task="火山铸造")
    res_v = swarm.configure_engineers([spec_v], surface="vulcanus")
    assert res_v["engineers"][0]["surface"] == "vulcanus"
    assert bridge.agents["v-spec"]["surface"] == "vulcanus"

    # G4: surface="" 在 swarm_status / list_roster / assign_engineer / remove_engineer 中视作不限定地表
    assert swarm.swarm_status(surface="")["total"] == 2
    assert len(swarm.list_roster(surface="")) == 2
    assert swarm.assign_engineer("v-spec", task="火山铸造升级", surface="")["ok"] is True

    # G6: clear_area=True 与 area 互斥报错
    with pytest.raises(SwarmError):
        swarm.assign_engineer("b1", clear_area=True, area=(0, 0, 5, 5))

    # G5: 存在未纳管的活体 builder-1 时，spawn_engineers(count=1, role="builder") 必须跳过 builder-1 生成 builder-2
    bridge.call(
        "spawn_ai_engineer",
        {"id": "builder-1", "role": "builder", "surface": "nauvis", "area": {"left_top": {"x": 1, "y": 2}, "right_bottom": {"x": 30, "y": 40}}},
    )
    sp = swarm.spawn_engineers(count=1, role="builder", task="不撞名测试")
    assert [e["id"] for e in sp["engineers"]] == ["builder-2"]

    # G5: spawn_engineers(roster=..., task=..., zone=...) 将外层参数补齐给未填条目
    sp_r = swarm.spawn_engineers(
        roster=[{"id": "d-def", "role": "defender"}],
        task="默认守卫任务",
        zone="east-wall",
    )
    assert sp_r["engineers"][0]["task"] == "默认守卫任务"
    assert sp_r["engineers"][0]["zone"] == "east-wall"

    # G7: 未纳管活体 builder-1 在 swarm_status 中保留 area，且被 assign_engineer 纳管后仍保留 area
    st_unmanaged = {e["id"]: e for e in swarm.swarm_status()["engineers"]}["builder-1"]
    assert st_unmanaged["managed"] is False
    assert st_unmanaged["area"] == [1.0, 2.0, 30.0, 40.0]
    adopted = swarm.assign_engineer("builder-1", task="纳管老建造")
    assert adopted["engineer"]["area"] == [1.0, 2.0, 30.0, 40.0]

    # G7: 角色阵亡时即使上一状态为 BUILDING，swarm_status 仍返回 DEAD / busy=False / claimed_job=None
    swarm.pick_agent_for("build", (0, 0), claim_job_id="j-dead")
    bridge.agents["b1"]["alive"] = False
    bridge.agents["b1"]["state"] = "BUILDING"  # 模拟同 tick 尚未运行 agent_tick
    st_dead = {e["id"]: e for e in swarm.swarm_status("nauvis")["engineers"]}["b1"]
    assert st_dead["alive"] is False
    assert st_dead["state"] == "DEAD"
    assert st_dead["busy"] is False
    assert st_dead["claimed_job"] is None

    # G6: 未在游戏内生成的已纳管角色若传错地表，报地表不匹配而非不存在
    fresh_swarm, _ = _make_swarm(tmp_path, bridge=FakeAgentBridge())
    with pytest.raises(SwarmError, match="不匹配"):
        fresh_swarm.assign_engineer("v-spec", task="错星球", surface="nauvis")
    assert swarm.remove_engineer("v-spec", surface="")["ok"] is True
