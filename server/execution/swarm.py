"""玩家显式控制的多 AI 虚拟工程师集群调度器（Stage 4B）。

核心原则（严格遵守玩家主权与零作弊红线）：
1. **绝不擅自自动生成默认工程师**：开启几位虚拟工程师、每位负责什么角色（`builder` / `defender` /
   `logistics` / `explorer` / `custom`）与具体自由文本任务（如 `"扩建绿板区"`、`"守卫北墙并自动补弹维修"`）、
   限定哪个区域（`zone` / `area` / `surface`），完全由玩家显式指定。
2. **职责隔离与防抢单原子锁**：`pick_agent_for()` 仅在玩家已创建且处于激活/存活/空闲状态的对应职能工程师中
   就近派单，并通过 Lua 端 `agent_claim` + Python 线程锁原子占锁，确保同星多名工程师绝不抢单或重复施工/维修，
   无可用工程师时返回 `agent_id=None` 及明确原因（绝不偷偷补建角色）。
3. **跨重启持久化**：按地表持久化到 `<surface_dir>/engineer_swarm.json`（`nauvis` 落在状态根目录，
   其余星球隔离在 `planets/<surface>/engineer_swarm.json`）。
4. **严格零作弊**：所有虚拟工程师均为普通行走角色实体，绝不附带作弊起始物品（`allow_cheats=false`）。
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

from server.core.config import Settings
from server.core.utils import lua_list
from server.core.rcon_client import BridgeError
from server.rules.surface_ctx import DEFAULT_SURFACE, surface_state_dir
from server.world import WorldStore, WorldTransaction

log = logging.getLogger("fai.swarm")

SWARM_STATE_FILENAME = "engineer_swarm.json"

VALID_ROLES: tuple[str, ...] = ("builder", "defender", "logistics", "explorer", "custom")

ROLE_DISPLAY_NAMES: dict[str, str] = {
    "builder": "建造工程师",
    "defender": "防御工程师",
    "logistics": "物流工程师",
    "explorer": "探索工程师",
    "custom": "专职工程师",
}

# 任务类型 -> 允许承接的工程师角色（严格职责隔离：防御维护不打断建厂，建造任务不抢走守卫）
TASK_KIND_ROLES: dict[str, tuple[str, ...]] = {
    # 施工 / 建厂 / 改地形 / 拆旧 / 铁路铺设
    "build": ("builder",),
    "builder": ("builder",),
    "construct": ("builder",),
    "terraform": ("builder",),
    "pave": ("builder",),
    "mine_ai": ("builder",),
    "deconstruct": ("builder",),
    "clear_area": ("builder",),
    "upgrade": ("builder",),
    "rail": ("builder",),
    # 防御 / 补弹 / 维修 / 巡逻战斗
    "defend": ("defender",),
    "defender": ("defender",),
    "defense": ("defender",),
    "repair": ("defender",),
    "repair_defense": ("defender",),
    "rearm": ("defender",),
    "rearm_turrets": ("defender",),
    "patrol": ("defender",),
    "combat": ("defender",),
    # 物流 / 补给 / 加油 / 搬运 / 采矿 / 手搓
    "logistics": ("logistics",),
    "supply": ("logistics",),
    "refuel": ("logistics",),
    "take": ("logistics",),
    "put": ("logistics",),
    "collect": ("logistics",),
    "craft": ("logistics",),
    "deliver": ("logistics",),
    "haul": ("logistics",),
    "mine": ("logistics",),
    # 探索 / 侦察 / 移动 / 跟随
    "explore": ("explorer",),
    "explorer": ("explorer",),
    "scout": ("explorer",),
    "goto": ("explorer",),
    "scan": ("explorer",),
    "follow": ("explorer",),
    # 玩家自定义专职任务
    "custom": ("custom",),
}


class SwarmError(ValueError):
    """工程师集群配置、校验或调度错误（继承 ValueError 便于通用校验捕获）。"""


def _is_real_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _normalize_role(role: Any) -> str:
    if not isinstance(role, str) or not role.strip():
        raise SwarmError(f"必须显式指定工程师职能 role，可选值：{', '.join(VALID_ROLES)}")
    norm = role.strip().lower()
    if norm not in VALID_ROLES:
        raise SwarmError(f"不支持的工程师职能 {role!r}，可选值：{', '.join(VALID_ROLES)}")
    return norm


def _normalize_id(agent_id: Any) -> str:
    if not isinstance(agent_id, str) or not agent_id.strip():
        raise SwarmError("工程师 id 必须为非空字符串")
    return agent_id.strip()


def _normalize_surface(surface: str | None, default: str) -> str:
    if surface is None:
        return default
    s = str(surface).strip()
    return s or default


def _normalize_optional_surface(surface: str | None) -> str | None:
    if surface is None:
        return None
    s = str(surface).strip()
    return s or None


def _normalize_job_id(job_id: Any, *, label: str = "job_id") -> str | None:
    if job_id is None:
        return None
    if isinstance(job_id, bool):
        raise SwarmError(f"{label} 不能为布尔值：{job_id!r}")
    if not isinstance(job_id, (str, int)):
        raise SwarmError(f"{label} 必须为字符串或整数，收到：{type(job_id).__name__}")
    s = str(job_id).strip()
    return s or None


def _try_parse_area(area: Any) -> tuple[float, float, float, float] | None:
    if area is None:
        return None
    try:
        return _parse_area(area)
    except SwarmError:
        return None


def _parse_pos(pos: Any, label: str = "target_pos") -> tuple[float, float]:
    if isinstance(pos, Mapping):
        x, y = pos.get("x"), pos.get("y")
    elif isinstance(pos, (tuple, list)) and len(pos) == 2:
        x, y = pos[0], pos[1]
    else:
        raise SwarmError(f"{label} 必须是 (x, y) 二元组或 {{'x': ..., 'y': ...}} 坐标对象")
    if not (_is_real_number(x) and _is_real_number(y)):
        raise SwarmError(f"{label} 坐标必须为有限数值：{pos!r}")
    return float(x), float(y)


def _parse_area(area: Any) -> tuple[float, float, float, float] | None:
    if area is None:
        return None
    if isinstance(area, Mapping):
        if "left_top" in area and "right_bottom" in area:
            lt = _parse_pos(area["left_top"], "area.left_top")
            rb = _parse_pos(area["right_bottom"], "area.right_bottom")
            x0, y0, x1, y1 = lt[0], lt[1], rb[0], rb[1]
        elif all(k in area for k in ("x0", "y0", "x1", "y1")):
            x0, y0, x1, y1 = area["x0"], area["y0"], area["x1"], area["y1"]
        else:
            raise SwarmError(f"area 字典格式错误：{area!r}")
    elif isinstance(area, (tuple, list)):
        if len(area) == 4:
            x0, y0, x1, y1 = area
        elif len(area) == 2:
            lt = _parse_pos(area[0], "area[0]")
            rb = _parse_pos(area[1], "area[1]")
            x0, y0, x1, y1 = lt[0], lt[1], rb[0], rb[1]
        else:
            raise SwarmError(f"area 长度错误，应为 4 元组 (x0, y0, x1, y1) 或两点列表：{area!r}")
    else:
        raise SwarmError(f"无法解析 area：{area!r}")
    if not all(_is_real_number(v) for v in (x0, y0, x1, y1)):
        raise SwarmError(f"area 坐标必须为有限数值：{area!r}")
    fx0, fy0, fx1, fy1 = float(x0), float(y0), float(x1), float(y1)
    if fx0 >= fx1 or fy0 >= fy1:
        raise SwarmError(f"area 范围无效，需满足 x0 < x1 且 y0 < y1：{area!r}")
    return (fx0, fy0, fx1, fy1)


def _area_to_lua(area: tuple[float, float, float, float] | None) -> dict[str, dict[str, float]] | None:
    if area is None:
        return None
    return {
        "left_top": {"x": area[0], "y": area[1]},
        "right_bottom": {"x": area[2], "y": area[3]},
    }


def _is_unknown_cmd_error(exc: BridgeError) -> bool:
    err = (exc.err or "").lower()
    return "未知命令" in err or "unknown command" in err


def _is_missing_agent_error(exc: BridgeError) -> bool:
    err = (exc.err or "").lower()
    return "不存在" in err or "not found" in err


class EngineerSpec(BaseModel):
    """玩家为单个虚拟 AI 工程师定义的持久化配置档案。"""

    id: str
    role: str
    task: str = ""
    zone: str = ""
    area: tuple[float, float, float, float] | None = None
    surface: str = DEFAULT_SURFACE
    name: str = ""
    active: bool = True
    home: tuple[float, float] | None = None

    @field_validator("id")
    @classmethod
    def _v_id(cls, v: str) -> str:
        return _normalize_id(v)

    @field_validator("role")
    @classmethod
    def _v_role(cls, v: str) -> str:
        return _normalize_role(v)

    @field_validator("task", "zone", "name")
    @classmethod
    def _v_str(cls, v: Any) -> str:
        return str(v).strip() if v is not None else ""

    @field_validator("surface")
    @classmethod
    def _v_surface(cls, v: Any) -> str:
        s = str(v).strip() if v is not None else ""
        return s or DEFAULT_SURFACE

    @field_validator("area", mode="before")
    @classmethod
    def _v_area(cls, v: Any) -> tuple[float, float, float, float] | None:
        return _parse_area(v)

    @field_validator("home", mode="before")
    @classmethod
    def _v_home(cls, v: Any) -> tuple[float, float] | None:
        if v is None:
            return None
        return _parse_pos(v, "home")

    def display_name(self) -> str:
        if self.name:
            return self.name
        label = ROLE_DISPLAY_NAMES.get(self.role, "AI 工程师")
        return f"{label}({self.id})"


class SwarmSurfaceState(BaseModel):
    """单颗星球 / 地表的虚拟工程师编组持久化状态。"""

    version: int = 1
    surface: str = DEFAULT_SURFACE
    engineers: dict[str, EngineerSpec] = Field(default_factory=dict)


class EngineerSwarm:
    """玩家显式控制的多 AI 虚拟工程师调度器。

    可传入 `Commander` 实例（与 `RailSupplier` / `Supplier` 同构，自动跟随 `switch_surface()`），
    也可直接传入 `(bridge, settings, state_root=...)` 独立运行。
    初始化阶段绝不自动生成任何虚拟工程师。
    """

    def __init__(
        self,
        commander_or_bridge: Any,
        settings: Settings | None = None,
        *,
        state_root: Path | None = None,
    ) -> None:
        if hasattr(commander_or_bridge, "bridge") and hasattr(commander_or_bridge, "s"):
            self._commander: Any = commander_or_bridge
            self._bridge: Any = None
            self._settings: Settings | None = settings
            root_sf = getattr(commander_or_bridge, "_root_state_file", commander_or_bridge.s.state_file)
        else:
            self._commander = None
            self._bridge = commander_or_bridge
            self._settings = settings or Settings()
            root_sf = self._settings.state_file

        if state_root is not None:
            p = Path(state_root)
            self._root_state_file = (p / "base_state.json") if p.suffix != ".json" else p
        else:
            self._root_state_file = Path(root_sf)

        self._store: WorldStore = getattr(self._commander, "store", None) or WorldStore(self._root_state_file.parent)
        self._lock = threading.RLock()
        self._surfaces: dict[str, SwarmSurfaceState] = {}
        # 进程内任务锁缓存（与 Lua storage.agent_claims 双重原子一致性）
        self._claims: dict[str, str] = {}          # job_id -> agent_id
        self._agent_claims: dict[str, str] = {}    # agent_id -> job_id
        self._load_all_persisted()

    # ------------------------------------------------------------------
    # 属性与路径
    # ------------------------------------------------------------------

    @property
    def bridge(self) -> Any:
        return self._commander.bridge if self._commander is not None else self._bridge

    @property
    def settings(self) -> Settings:
        if self._settings is not None:
            return self._settings
        assert self._commander is not None
        return self._commander.s

    @property
    def default_surface(self) -> str:
        s = (self.settings.surface or "").strip()
        return s or DEFAULT_SURFACE

    @property
    def max_engineers_per_planet(self) -> int:
        return int(self.settings.max_engineers_per_planet)

    def state_file_for(self, surface: str) -> Path:
        return self._store.path_for(surface)

    # ------------------------------------------------------------------
    # 持久化（统一经由 L3 WorldStore 落盘至 worlds/<surface>.world.json）
    # ------------------------------------------------------------------

    def _load_from_store(self, surface: str) -> SwarmSurfaceState | None:
        snap = self._store.snapshot(surface)
        if not snap.swarm.engineers and not snap.swarm.player_authorized:
            return None
        engs = {
            eid: EngineerSpec.model_validate(spec.model_dump(mode="json"))
            for eid, spec in snap.swarm.engineers.items()
        }
        st = SwarmSurfaceState(surface=surface, engineers=engs)
        self._surfaces[surface] = st
        return st

    def _load_all_persisted(self) -> None:
        for surf in self._store.list_known_surfaces():
            self._load_from_store(surf)

    def _surface_state(self, surface: str) -> SwarmSurfaceState:
        surf = _normalize_surface(surface, self.default_surface)
        st = self._surfaces.get(surf)
        if st is None:
            loaded = self._load_from_store(surf)
            if loaded is not None:
                return loaded
            st = SwarmSurfaceState(surface=surf)
            self._surfaces[surf] = st
        return st

    def _save_surface(self, surface: str) -> Path:
        from server.world.swarm_state import EngineerSpec as WorldEngineerSpec

        surf = _normalize_surface(surface, self.default_surface)
        st = self._surface_state(surf)
        prev = self._store.snapshot(surf).swarm.engineers
        removed = [eid for eid in prev if eid not in st.engineers]
        upserts = [
            WorldEngineerSpec.model_validate(spec.model_dump(mode="json"))
            for spec in st.engineers.values()
        ]
        self._store.commit(
            WorldTransaction(
                description=f"swarm_save:{surf}",
                upsert_engineers=upserts,
                remove_engineers=removed,
                set_swarm_authorized=bool(st.engineers),
            ),
            surface=surf,
        )
        return self._store.path_for(surf)

    def _all_managed_engineers(self) -> dict[str, EngineerSpec]:
        out: dict[str, EngineerSpec] = {}
        for surf in sorted(self._surfaces):
            for aid, spec in self._surfaces[surf].engineers.items():
                out[aid] = spec
        return out

    def _find_managed(self, agent_id: str, surface: str | None = None) -> tuple[str, EngineerSpec] | None:
        if surface is not None:
            surf = _normalize_surface(surface, self.default_surface)
            st = self._surface_state(surf)
            rec = st.engineers.get(agent_id)
            return (surf, rec) if rec is not None else None
        # 先查当前默认地表，再查其他地表
        cur = self.default_surface
        st_cur = self._surface_state(cur)
        if agent_id in st_cur.engineers:
            return (cur, st_cur.engineers[agent_id])
        for surf in sorted(self._surfaces):
            rec = self._surfaces[surf].engineers.get(agent_id)
            if rec is not None:
                return (surf, rec)
        return None

    def get_engineer(self, agent_id: str) -> EngineerSpec | None:
        with self._lock:
            found = self._find_managed(agent_id)
            return found[1].model_copy(deep=True) if found else None

    def list_roster(self, surface: str | None = None) -> list[dict[str, Any]]:
        """返回本地持久化的玩家编组清单（不触发任何 RCON 调用，绝不自动生成）。"""
        filter_surf = _normalize_optional_surface(surface)
        with self._lock:
            out: list[dict[str, Any]] = []
            surfs = [filter_surf] if filter_surf is not None else sorted(self._surfaces)
            for s in surfs:
                st = self._surface_state(s)
                for aid in sorted(st.engineers):
                    out.append(st.engineers[aid].model_dump(mode="json"))
            return out

    # ------------------------------------------------------------------
    # Lua Bridge 适配层（优先走新 RPC，兼容未接线 control.lua 自动降级 control_agent）
    # ------------------------------------------------------------------

    def _bridge_spawn(self, spec: EngineerSpec, x: float | None = None, y: float | None = None) -> dict[str, Any]:
        # 严格零作弊：绝不传入 items 等作弊字段
        args: dict[str, Any] = {
            "id": spec.id,
            "name": spec.display_name(),
            "surface": spec.surface,
            "role": spec.role,
            "task": spec.task,
            "task_desc": spec.task,
            "zone": spec.zone,
            "active": spec.active,
        }
        if spec.area is not None:
            args["area"] = _area_to_lua(spec.area)
        else:
            args["clear_area"] = True
        if x is not None or y is not None:
            args["x"] = float(x if x is not None else 0.0)
            args["y"] = float(y if y is not None else 0.0)
        elif spec.home is not None:
            args["x"] = spec.home[0]
            args["y"] = spec.home[1]
        res = self.bridge.call("spawn_ai_engineer", args)
        return res if isinstance(res, dict) else {}

    def _bridge_assign(self, agent_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        req = {"id": agent_id, **payload}
        try:
            res = self.bridge.call("agent_assign", req)
        except BridgeError as exc:
            if not _is_unknown_cmd_error(exc):
                raise
            res = self.bridge.call("control_agent", {"id": agent_id, "action": "assign", "params": payload})
        return res if isinstance(res, dict) else {}

    def _bridge_claim(self, agent_id: str, job_id: str) -> dict[str, Any]:
        req = {"id": agent_id, "job_id": job_id}
        try:
            res = self.bridge.call("agent_claim", req)
        except BridgeError as exc:
            if not _is_unknown_cmd_error(exc):
                raise
            res = self.bridge.call(
                "control_agent",
                {"id": agent_id, "action": "claim", "params": {"job_id": job_id}},
            )
        return res if isinstance(res, dict) else {}

    def _bridge_release(self, agent_id: str | None, job_id: str | None) -> dict[str, Any]:
        req: dict[str, Any] = {}
        if agent_id is not None:
            req["id"] = agent_id
        if job_id is not None:
            req["job_id"] = job_id
        try:
            res = self.bridge.call("agent_release", req)
        except BridgeError as exc:
            if not _is_unknown_cmd_error(exc):
                raise
            params: dict[str, Any] = {}
            if job_id is not None:
                params["job_id"] = job_id
            ctrl_args: dict[str, Any] = {"action": "release", "params": params}
            if agent_id is not None:
                ctrl_args["id"] = agent_id
            res = self.bridge.call("control_agent", ctrl_args)
        return res if isinstance(res, dict) else {}

    def _bridge_remove(self, agent_id: str, surface: str | None = None) -> dict[str, Any]:
        req: dict[str, Any] = {"id": agent_id, "ignore_missing": True}
        if surface is not None:
            req["surface"] = surface
        try:
            res = self.bridge.call("agent_remove", req)
        except BridgeError as exc:
            if not _is_unknown_cmd_error(exc):
                raise
            params: dict[str, Any] = {"ignore_missing": True}
            if surface is not None:
                params["surface"] = surface
            res = self.bridge.call("control_agent", {"id": agent_id, "action": "remove", "params": params})
        return res if isinstance(res, dict) else {}

    def _fetch_live_agents(self) -> dict[str, dict[str, Any]]:
        raw = self.bridge.call("agent_status", {})
        items: list[dict[str, Any]] = []
        if isinstance(raw, list):
            items = [x for x in raw if isinstance(x, dict) and x.get("id")]
        elif isinstance(raw, dict):
            if raw.get("id"):
                items = [raw]
            elif isinstance(raw.get("agents"), list):
                items = [x for x in raw["agents"] if isinstance(x, dict) and x.get("id")]
            else:
                items = [x for x in lua_list(raw) if isinstance(x, dict) and x.get("id")]
        return {str(a["id"]): a for a in items}

    # ------------------------------------------------------------------
    # 角色与任务匹配
    # ------------------------------------------------------------------

    @staticmethod
    def eligible_roles_for(task_kind: str) -> tuple[str, ...]:
        if not isinstance(task_kind, str) or not task_kind.strip():
            raise SwarmError("task_kind 必须为非空字符串")
        key = task_kind.strip().lower()
        return TASK_KIND_ROLES.get(key, ("custom",))

    def _next_auto_id(self, role: str, surface: str, reserved: set[str]) -> str:
        prefix = role if surface == DEFAULT_SURFACE else f"{surface}-{role}"
        idx = 1
        while True:
            cand = f"{prefix}-{idx}"
            if cand not in reserved:
                reserved.add(cand)
                return cand
            idx += 1

    # ------------------------------------------------------------------
    # 玩家控制 API：配置 / 生成 / 新增 / 改派 / 移除
    # ------------------------------------------------------------------

    def _parse_roster_item(
        self,
        item: EngineerSpec | Mapping[str, Any],
        default_surface: str,
        reserved_ids: set[str],
    ) -> tuple[EngineerSpec, float | None, float | None]:
        if isinstance(item, EngineerSpec):
            spec = item.model_copy(deep=True)
            if "surface" not in item.model_fields_set:
                spec = spec.model_copy(update={"surface": default_surface})
            if spec.id in reserved_ids:
                raise SwarmError(f"编组清单中存在重复的工程师 id: {spec.id!r}")
            reserved_ids.add(spec.id)
            hx = spec.home[0] if spec.home else None
            hy = spec.home[1] if spec.home else None
            return spec, hx, hy

        if not isinstance(item, Mapping):
            raise SwarmError(f"工程师配置项必须是字典或 EngineerSpec，收到：{type(item).__name__}")

        # 严格零作弊守卫
        if item.get("items") or item.get("allow_cheats") is True:
            raise SwarmError("严禁作弊（allow_cheats=false）：不允许给虚拟工程师预设初始物品 items 或开启作弊")

        role = _normalize_role(item.get("role"))
        surf = _normalize_surface(item.get("surface"), default_surface)
        raw_id = item.get("id")
        if raw_id is None or (isinstance(raw_id, str) and not raw_id.strip()):
            aid = self._next_auto_id(role, surf, reserved_ids)
        else:
            aid = _normalize_id(raw_id)
            if aid in reserved_ids:
                raise SwarmError(f"编组清单中存在重复的工程师 id: {aid!r}")
            reserved_ids.add(aid)

        x: float | None = None
        y: float | None = None
        if item.get("position") is not None:
            x, y = _parse_pos(item["position"], "position")
        elif item.get("x") is not None or item.get("y") is not None:
            rx = item.get("x", 0.0)
            ry = item.get("y", 0.0)
            if not (_is_real_number(rx) and _is_real_number(ry)):
                raise SwarmError(f"坐标 x/y 必须为有限数值：({rx!r}, {ry!r})")
            x, y = float(rx), float(ry)

        home = (x, y) if (x is not None and y is not None) else None
        if home is None and item.get("home") is not None:
            home = _parse_pos(item["home"], "home")

        parsed_area = _parse_area(item.get("area"))
        raw_active = item.get("active", True)
        if not isinstance(raw_active, bool):
            raise SwarmError(f"active 必须是布尔值，收到：{raw_active!r}")

        spec = EngineerSpec(
            id=aid,
            role=role,
            task=str(item.get("task") or "").strip(),
            zone=str(item.get("zone") or "").strip(),
            area=parsed_area,
            surface=surf,
            name=str(item.get("name") or "").strip(),
            active=raw_active,
            home=home,
        )
        return spec, x, y

    def configure_engineers(
        self,
        roster: Sequence[EngineerSpec | Mapping[str, Any]] | None,
        surface: str | None = None,
        *,
        replace: bool = False,
    ) -> dict[str, Any]:
        """按玩家显式提交的工程师编组清单创建/更新虚拟工程师。

        - `roster` 必须是非空序列，且每一项必须明确包含 `role`（绝不猜测/自动生成默认编组）。
        - 同一地表总数严格受 `settings.max_engineers_per_planet` 上限约束（全量预校验，不留半成品）。
        - `replace=True` 时会在全部新工程师生成成功后再移除目标地表上不在新清单中的旧工程师（避免半途失败误删旧编组）。
        """
        if roster is None or not isinstance(roster, Sequence) or isinstance(roster, (str, bytes)) or len(roster) == 0:
            raise SwarmError(
                "必须由玩家显式提供非空的工程师编组清单 roster（例如 [{'id': 'b1', 'role': 'builder', 'task': '建主总线'}]）；"
                "系统绝不会擅自自动生成默认工程师。"
            )

        with self._lock:
            target_surf = _normalize_surface(surface, self.default_surface)
            existing_all = self._all_managed_engineers()
            # 用于生成匿名 id 时避免撞现有已纳管及游戏内未纳管 id，同时允许显式更新同一地表已有 id
            used_for_autogen = set(existing_all.keys())
            live_ids_loaded = False
            batch_ids: set[str] = set()
            parsed: list[tuple[EngineerSpec, float | None, float | None]] = []

            for entry in roster:
                if isinstance(entry, Mapping) and (entry.get("id") is None or str(entry.get("id")).strip() == ""):
                    if entry.get("items") or entry.get("allow_cheats") is True:
                        raise SwarmError("严禁作弊（allow_cheats=false）：不允许给虚拟工程师预设初始物品 items 或开启作弊")
                    role_preview = _normalize_role(entry.get("role"))
                    surf_preview = _normalize_surface(entry.get("surface"), target_surf)
                    if not live_ids_loaded:
                        used_for_autogen.update(self._fetch_live_agents().keys())
                        live_ids_loaded = True
                    used_for_autogen.update(batch_ids)
                    gen_id = self._next_auto_id(role_preview, surf_preview, used_for_autogen)
                    enriched = dict(entry)
                    enriched["id"] = gen_id
                    spec, x, y = self._parse_roster_item(enriched, target_surf, batch_ids)
                else:
                    spec, x, y = self._parse_roster_item(entry, target_surf, batch_ids)
                # 防止跨星球复用同一 agent_id（Lua storage.agents 全局按 id 索引）
                prev = existing_all.get(spec.id)
                if prev is not None and prev.surface != spec.surface:
                    raise SwarmError(
                        f"工程师 ID {spec.id!r} 已在地表 {prev.surface!r} 上存在，"
                        f"不能在地表 {spec.surface!r} 重复使用（跨星球请使用不同的 ID）"
                    )
                if prev is not None and spec.home is None and prev.home is not None:
                    spec = spec.model_copy(update={"home": prev.home})
                parsed.append((spec, x, y))

            # 计算每颗星球的最终数量并先做上限校验（全量原子校验）
            by_surf_new: dict[str, set[str]] = {}
            for spec, _, _ in parsed:
                by_surf_new.setdefault(spec.surface, set()).add(spec.id)

            to_remove: list[tuple[str, str]] = []
            cap = self.max_engineers_per_planet
            for sname, new_ids in by_surf_new.items():
                cur_ids = set(self._surface_state(sname).engineers.keys())
                if replace:
                    obsolete = sorted(cur_ids - new_ids)
                    for oid in obsolete:
                        to_remove.append((sname, oid))
                    final_count = len(new_ids)
                else:
                    final_count = len(cur_ids | new_ids)
                if final_count > cap:
                    raise SwarmError(
                        f"地表 {sname!r} 的虚拟工程师数量将达到 {final_count}，"
                        f"超过单星上限 max_engineers_per_planet={cap}"
                    )

            results: list[dict[str, Any]] = []
            touched_surfaces: set[str] = set()
            try:
                for idx, (spec, x, y) in enumerate(parsed):
                    # 玩家未指定具体坐标时，小幅错开避免全部叠在原点
                    sx = x if x is not None else (spec.home[0] if spec.home else float(idx * 2))
                    sy = y if y is not None else (spec.home[1] if spec.home else 0.0)
                    live = self._bridge_spawn(spec, x=sx, y=sy)
                    pos = live.get("pos") if isinstance(live.get("pos"), dict) else None
                    if pos and _is_real_number(pos.get("x")) and _is_real_number(pos.get("y")):
                        spec = spec.model_copy(update={"home": (float(pos["x"]), float(pos["y"]))})
                    elif spec.home is None:
                        spec = spec.model_copy(update={"home": (sx, sy)})

                    st = self._surface_state(spec.surface)
                    st.engineers[spec.id] = spec
                    touched_surfaces.add(spec.surface)
                    results.append(
                        {
                            "id": spec.id,
                            "name": spec.display_name(),
                            "role": spec.role,
                            "task": spec.task,
                            "zone": spec.zone,
                            "area": list(spec.area) if spec.area is not None else None,
                            "surface": spec.surface,
                            "active": spec.active,
                            "position": {"x": spec.home[0], "y": spec.home[1]} if spec.home else None,
                            "existed": bool(live.get("existed")),
                            "respawned": bool(live.get("respawned")),
                        }
                    )
            finally:
                for sname in sorted(touched_surfaces):
                    self._save_surface(sname)

            # 全部新角色落位成功后再移除旧角色（obsolete 与 new_ids 严格互斥，避免生成失败导致旧编组丢失）
            removed_ids: list[str] = []
            for sname, oid in to_remove:
                self._remove_unlocked(oid, surface=sname)
                removed_ids.append(oid)

            return {
                "ok": True,
                "surface": target_surf,
                "count": len(results),
                "engineers": results,
                "removed": removed_ids,
                "total_on_surface": len(self._surface_state(target_surf).engineers),
                "max_engineers_per_planet": cap,
            }

    def spawn_engineers(
        self,
        roster: Sequence[EngineerSpec | Mapping[str, Any]] | None = None,
        *,
        count: int | None = None,
        role: str | None = None,
        task: str = "",
        zone: str = "",
        area: Any = None,
        surface: str | None = None,
        x: float | None = None,
        y: float | None = None,
    ) -> dict[str, Any]:
        """按玩家显式意图开启一批虚拟工程师。

        支持两种显式模式（二选一，缺一不可）：
        1. `roster=[{"id": "b1", "role": "builder", "task": "建主总线", "zone": "main"}, ...]`
           （若同时提供 `task`/`zone`/`area`/`surface`/`x`/`y`，作为未显式填写对应字段条目的默认值）
        2. 显式 `count` + `role`（可附带 `task` / `zone` / `area` / `surface` / `x` / `y`），
           例如玩家说“开 2 个建造工程师负责扩建铁板区”→ `spawn_engineers(count=2, role="builder", task="扩建铁板区")`。

        若既未传 `roster`，又未同时提供合法的 `count` 与 `role`，立即抛 `SwarmError`（绝不默认自开）。
        """
        if roster is not None:
            if count is not None or role is not None:
                raise SwarmError("请只传 roster 或只传 count+role，不要同时混传")
            if not isinstance(roster, Sequence) or isinstance(roster, (str, bytes)) or len(roster) == 0:
                return self.configure_engineers(roster, surface=surface, replace=False)
            parsed_area = _parse_area(area) if area is not None else None
            if (x is not None and not _is_real_number(x)) or (y is not None and not _is_real_number(y)):
                raise SwarmError(f"起始坐标 x/y 必须为有限数值：({x!r}, {y!r})")
            def_task = str(task or "").strip()
            def_zone = str(zone or "").strip()
            has_defaults = bool(def_task or def_zone or parsed_area is not None or x is not None or y is not None)
            if not has_defaults:
                return self.configure_engineers(roster, surface=surface, replace=False)
            merged_roster: list[EngineerSpec | dict[str, Any]] = []
            for idx, entry in enumerate(roster):
                if isinstance(entry, EngineerSpec):
                    upd: dict[str, Any] = {}
                    if def_task and "task" not in entry.model_fields_set:
                        upd["task"] = def_task
                    if def_zone and "zone" not in entry.model_fields_set:
                        upd["zone"] = def_zone
                    if parsed_area is not None and "area" not in entry.model_fields_set:
                        upd["area"] = parsed_area
                    if (x is not None or y is not None) and "home" not in entry.model_fields_set:
                        upd["home"] = (float(x if x is not None else 0.0) + float(idx * 2), float(y if y is not None else 0.0))
                    merged_roster.append(entry.model_copy(update=upd) if upd else entry)
                elif isinstance(entry, Mapping):
                    d = dict(entry)
                    if def_task and not d.get("task"):
                        d["task"] = def_task
                    if def_zone and not d.get("zone"):
                        d["zone"] = def_zone
                    if parsed_area is not None and d.get("area") is None:
                        d["area"] = parsed_area
                    if (x is not None or y is not None) and d.get("position") is None and d.get("x") is None and d.get("y") is None and d.get("home") is None:
                        d["x"] = float(x if x is not None else 0.0) + float(idx * 2)
                        d["y"] = float(y if y is not None else 0.0)
                    merged_roster.append(d)
                else:
                    merged_roster.append(entry)  # 交给 configure_engineers 统一报类型错误
            return self.configure_engineers(merged_roster, surface=surface, replace=False)

        if count is None or role is None:
            raise SwarmError(
                "必须由玩家显式指定要开启的工程师：请传入非空 roster，或同时指定 count（正整数）与 role"
                f"（可选：{', '.join(VALID_ROLES)}）；系统不会擅自自动生成默认工程师。"
            )
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise SwarmError(f"count 必须是 >= 1 的正整数，收到：{count!r}")

        norm_role = _normalize_role(role)
        parsed_area = _parse_area(area)
        if (x is not None and not _is_real_number(x)) or (y is not None and not _is_real_number(y)):
            raise SwarmError(f"起始坐标 x/y 必须为有限数值：({x!r}, {y!r})")

        with self._lock:
            target_surf = _normalize_surface(surface, self.default_surface)
            cur_count = len(self._surface_state(target_surf).engineers)
            cap = self.max_engineers_per_planet
            if cur_count + count > cap:
                raise SwarmError(
                    f"地表 {target_surf!r} 已有 {cur_count} 名虚拟工程师，再开 {count} 名将达到 {cur_count + count}，"
                    f"超过单星上限 max_engineers_per_planet={cap}"
                )

            reserved = set(self._all_managed_engineers().keys()) | set(self._fetch_live_agents().keys())
            base_x = float(x) if x is not None else 0.0
            base_y = float(y) if y is not None else 0.0
            specs: list[dict[str, Any]] = []
            for i in range(count):
                aid = self._next_auto_id(norm_role, target_surf, reserved)
                specs.append(
                    {
                        "id": aid,
                        "role": norm_role,
                        "task": str(task or "").strip(),
                        "zone": str(zone or "").strip(),
                        "area": parsed_area,
                        "surface": target_surf,
                        "x": base_x + float(i * 2),
                        "y": base_y,
                    }
                )
            return self.configure_engineers(specs, surface=target_surf, replace=False)

    def add_engineer(
        self,
        agent_id: str,
        role: str,
        *,
        task: str = "",
        zone: str = "",
        area: Any = None,
        surface: str | None = None,
        x: float | None = None,
        y: float | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """生成并登记单个由玩家指定的虚拟工程师。"""
        aid = _normalize_id(agent_id)
        norm_role = _normalize_role(role)
        parsed_area = _parse_area(area)
        if (x is not None and not _is_real_number(x)) or (y is not None and not _is_real_number(y)):
            raise SwarmError(f"起始坐标 x/y 必须为有限数值：({x!r}, {y!r})")

        spec_dict: dict[str, Any] = {
            "id": aid,
            "role": norm_role,
            "task": str(task or "").strip(),
            "zone": str(zone or "").strip(),
            "area": parsed_area,
            "surface": _normalize_surface(surface, self.default_surface),
            "name": str(name or "").strip(),
        }
        if x is not None or y is not None:
            spec_dict["x"] = float(x if x is not None else 0.0)
            spec_dict["y"] = float(y if y is not None else 0.0)

        res = self.configure_engineers([spec_dict], surface=spec_dict["surface"], replace=False)
        eng = res["engineers"][0]
        return {
            "ok": True,
            "engineer": eng,
            "existed": eng["existed"],
            "respawned": eng["respawned"],
            "total_on_surface": res["total_on_surface"],
            "max_engineers_per_planet": res["max_engineers_per_planet"],
        }

    def assign_engineer(
        self,
        agent_id: str,
        *,
        role: str | None = None,
        task: str | None = None,
        zone: str | None = None,
        area: Any = None,
        clear_area: bool = False,
        active: bool | None = None,
        name: str | None = None,
        surface: str | None = None,
    ) -> dict[str, Any]:
        """动态修改已有虚拟工程师的职能、任务描述、负责区域或启停状态（绝不隐式新建角色）。"""
        aid = _normalize_id(agent_id)
        if clear_area and area is not None:
            raise SwarmError("assign_engineer 不能同时传入 clear_area=True 与 area")
        if all(v is None for v in (role, task, zone, area, active, name)) and not clear_area:
            raise SwarmError("assign_engineer 至少需要提供一个要修改的字段（role / task / zone / area / active / name）")

        norm_role = _normalize_role(role) if role is not None else None
        parsed_area = _parse_area(area) if area is not None else None
        if active is not None and not isinstance(active, bool):
            raise SwarmError(f"active 必须是布尔值，收到：{active!r}")
        surf_filter = _normalize_optional_surface(surface)

        with self._lock:
            found = self._find_managed(aid)
            adopted_from_live = False
            if found is not None:
                surf, spec = found
                if surf_filter is not None and surf_filter != surf:
                    raise SwarmError(f"AI 工程师 {aid!r} 位于地表 {surf!r}，与请求地表 {surf_filter!r} 不匹配")
            else:
                # 若本地尚未纳管，但玩家之前用单角色命令生过（例如 main），仅当其确实存在于游戏中时才允许纳管改派
                live_all = self._fetch_live_agents()
                live_entry = live_all.get(aid)
                if live_entry is None:
                    raise SwarmError(f"AI 工程师 {aid!r} 不存在，无法改派（请先通过 add_engineer / spawn_engineers 显式创建）")
                live_surf = str(live_entry.get("surface") or self.default_surface)
                if surf_filter is not None and surf_filter != live_surf:
                    raise SwarmError(f"AI 工程师 {aid!r} 位于地表 {live_surf!r}，与请求地表 {surf_filter!r} 不匹配")
                init_role = norm_role or (
                    str(live_entry["role"]).strip().lower()
                    if isinstance(live_entry.get("role"), str) and str(live_entry["role"]).strip().lower() in VALID_ROLES
                    else None
                )
                if init_role is None:
                    raise SwarmError(
                        f"现有角色 {aid!r} 尚未设定职能，首次改派请显式提供 role（可选：{', '.join(VALID_ROLES)}）"
                    )
                st_live = self._surface_state(live_surf)
                if aid not in st_live.engineers and len(st_live.engineers) >= self.max_engineers_per_planet:
                    raise SwarmError(
                        f"地表 {live_surf!r} 已达到单星上限 max_engineers_per_planet={self.max_engineers_per_planet}"
                    )
                live_pos = live_entry.get("pos") if isinstance(live_entry.get("pos"), dict) else None
                home = (
                    (float(live_pos["x"]), float(live_pos["y"]))
                    if live_pos and _is_real_number(live_pos.get("x")) and _is_real_number(live_pos.get("y"))
                    else None
                )
                surf = live_surf
                spec = EngineerSpec(
                    id=aid,
                    role=init_role,
                    task=str(live_entry.get("task_desc") or "").strip(),
                    zone=str(live_entry.get("zone") or "").strip(),
                    area=_try_parse_area(live_entry.get("area")),
                    surface=surf,
                    name=str(live_entry.get("name") or "").strip(),
                    active=bool(live_entry.get("active", True)),
                    home=home,
                )
                adopted_from_live = True

            updates: dict[str, Any] = {}
            lua_payload: dict[str, Any] = {"surface": surf}
            if norm_role is not None:
                updates["role"] = norm_role
                lua_payload["role"] = norm_role
            if task is not None:
                tstr = str(task).strip()
                updates["task"] = tstr
                lua_payload["task"] = tstr
                lua_payload["task_desc"] = tstr
            if zone is not None:
                zstr = str(zone).strip()
                updates["zone"] = zstr
                lua_payload["zone"] = zstr
            if clear_area:
                updates["area"] = None
                lua_payload["clear_area"] = True
            elif parsed_area is not None:
                updates["area"] = parsed_area
                lua_payload["area"] = _area_to_lua(parsed_area)
            if active is not None:
                updates["active"] = active
                lua_payload["active"] = active
            if name is not None:
                nstr = str(name).strip()
                if not nstr:
                    raise SwarmError("name 不能为空字符串")
                updates["name"] = nstr
                lua_payload["name"] = nstr

            updated = spec.model_copy(update=updates)
            if norm_role is not None and name is None and not updated.name:
                lua_payload["name"] = updated.display_name()
            synced_live = True
            try:
                self._bridge_assign(aid, lua_payload)
            except BridgeError as exc:
                if _is_missing_agent_error(exc) and not adopted_from_live:
                    synced_live = False
                else:
                    raise

            self._surface_state(surf).engineers[aid] = updated
            self._save_surface(surf)
            return {
                "ok": True,
                "synced_live": synced_live,
                "engineer": {
                    "id": updated.id,
                    "name": updated.display_name(),
                    "role": updated.role,
                    "task": updated.task,
                    "zone": updated.zone,
                    "area": list(updated.area) if updated.area is not None else None,
                    "surface": updated.surface,
                    "active": updated.active,
                },
            }

    def _remove_unlocked(self, agent_id: str, surface: str | None = None) -> dict[str, Any]:
        aid = _normalize_id(agent_id)
        surf_filter = _normalize_optional_surface(surface)
        found = self._find_managed(aid)
        live_all = self._fetch_live_agents()
        live_entry = live_all.get(aid)

        if found is None and live_entry is None:
            raise SwarmError(f"AI 工程师 {aid!r} 不存在，无法移除")

        surf = found[0] if found is not None else str(live_entry.get("surface") or self.default_surface)  # type: ignore[union-attr]
        if surf_filter is not None and surf_filter != surf:
            raise SwarmError(f"AI 工程师 {aid!r} 位于地表 {surf!r}，与请求地表 {surf_filter!r} 不匹配")

        # 先释放本地与 Lua 锁
        prev_job = self._agent_claims.pop(aid, None)
        if prev_job is not None and self._claims.get(prev_job) == aid:
            self._claims.pop(prev_job, None)

        lua_res = self._bridge_remove(aid, surface=surf)
        if prev_job is None and lua_res.get("released_job"):
            prev_job = str(lua_res["released_job"])
            if self._claims.get(prev_job) == aid:
                self._claims.pop(prev_job, None)
        cancelled_jobs = int(lua_res.get("cancelled_jobs") or 0) if _is_real_number(lua_res.get("cancelled_jobs")) else 0

        st = self._surface_state(surf)
        if aid in st.engineers:
            del st.engineers[aid]
            self._save_surface(surf)

        return {
            "ok": True,
            "removed": aid,
            "surface": surf,
            "released_job": prev_job,
            "cancelled_jobs": cancelled_jobs,
            "remaining_on_surface": len(st.engineers),
        }

    def remove_engineer(self, agent_id: str, *, surface: str | None = None) -> dict[str, Any]:
        """按玩家要求解散并移除指定虚拟工程师（同步释放任务锁、销毁游戏实体并更新持久化文件）。"""
        with self._lock:
            return self._remove_unlocked(agent_id, surface=surface)

    # ------------------------------------------------------------------
    # 调度派单与原子防抢单锁
    # ------------------------------------------------------------------

    @staticmethod
    def _live_is_alive(live: dict[str, Any] | None) -> bool:
        if not live:
            return False
        if "alive" in live:
            return bool(live["alive"]) and str(live.get("state") or "") != "DEAD"
        return str(live.get("state") or "") != "DEAD" and live.get("pos") is not None

    @staticmethod
    def _live_is_busy(live: dict[str, Any] | None, local_claim: str | None) -> bool:
        if local_claim is not None:
            return True
        if not live:
            return True
        if live.get("claimed_job"):
            return True
        if live.get("task"):
            return True
        if int(live.get("queue") or 0) > 0:
            return True
        state = str(live.get("state") or "IDLE")
        if state != "IDLE":
            return True
        return bool(live.get("busy", False))

    @staticmethod
    def _live_pos(live: dict[str, Any] | None, spec: EngineerSpec) -> tuple[float, float] | None:
        if live and isinstance(live.get("pos"), dict):
            px, py = live["pos"].get("x"), live["pos"].get("y")
            if _is_real_number(px) and _is_real_number(py):
                return float(px), float(py)
        return spec.home

    def _sync_claims_from_live(self, live_all: dict[str, dict[str, Any]]) -> None:
        """以 Lua 实时状态为准同步进程内任务锁缓存（处理施工完工自动释放、角色阵亡或外部释放）。"""
        for aid, held_job in list(self._agent_claims.items()):
            lv = live_all.get(aid)
            if lv is None or not self._live_is_alive(lv):
                self._agent_claims.pop(aid, None)
                if self._claims.get(held_job) == aid:
                    self._claims.pop(held_job, None)
                continue
            # 新版 agent_controller.lua 始终返回 alive/busy 布尔字段；此时若无 claimed_job 即表示 Lua 端已释放
            if "claimed_job" in lv or "busy" in lv or "alive" in lv:
                live_job = str(lv["claimed_job"]) if lv.get("claimed_job") else None
                if live_job is None:
                    self._agent_claims.pop(aid, None)
                    if self._claims.get(held_job) == aid:
                        self._claims.pop(held_job, None)
                elif live_job != held_job:
                    if self._claims.get(held_job) == aid:
                        self._claims.pop(held_job, None)
                    self._agent_claims[aid] = live_job
                    self._claims[live_job] = aid

        for aid, lv in live_all.items():
            if self._live_is_alive(lv) and lv.get("claimed_job"):
                lj = str(lv["claimed_job"])
                prev_owner = self._claims.get(lj)
                if prev_owner is not None and prev_owner != aid and self._agent_claims.get(prev_owner) == lj:
                    self._agent_claims.pop(prev_owner, None)
                self._agent_claims[aid] = lj
                self._claims[lj] = aid

    def pick_agent_for(
        self,
        task_kind: str,
        target_pos: tuple[float, float] | list[float] | Mapping[str, Any],
        *,
        surface: str | None = None,
        zone: str | None = None,
        claim_job_id: str | int | None = None,
    ) -> dict[str, Any]:
        """在玩家已创建的虚拟工程师中，按职能与区域就近挑选一名空闲工程师并可选原子加锁。

        - 严格只从玩家显式创建的已有工程师中选择（绝不偷偷自动生成）。
        - 严格职责隔离：例如 `repair`/`rearm` 只派给 `defender`，绝不打断正在建厂的 `builder`。
        - 提供 `claim_job_id` 时，通过 Python 锁 + Lua `agent_claim` 原子抢占，确保同一任务不被两名工程师重复认领。
        - 无符合条件的空闲存活工程师时，返回 `{"ok": False, "agent_id": None, "reason": "..."}`。
        """
        req_roles = self.eligible_roles_for(task_kind)
        tx, ty = _parse_pos(target_pos, "target_pos")
        surf = _normalize_surface(surface, self.default_surface)
        req_zone = str(zone or "").strip()
        job_key = _normalize_job_id(claim_job_id, label="claim_job_id")

        def _miss(reason: str, *, owner: str | None = None) -> dict[str, Any]:
            out: dict[str, Any] = {
                "ok": False,
                "agent_id": None,
                "role": "",
                "task": "",
                "zone": req_zone,
                "surface": surf,
                "distance": None,
                "claimed_job": None,
                "reason": reason,
            }
            if owner is not None:
                out["owner"] = owner
            return out

        with self._lock:
            st = self._surface_state(surf)
            live_all = self._fetch_live_agents()
            self._sync_claims_from_live(live_all)

            # 若该任务已被其他存活工程师锁定，立即拒绝重复派单
            if job_key is not None:
                existing_owner = self._claims.get(job_key)
                if existing_owner is not None:
                    return _miss(
                        f"任务 {job_key!r} 已被工程师 {existing_owner!r} 认领锁定，禁止重复派单",
                        owner=existing_owner,
                    )

            managed = st.engineers
            if not managed:
                return _miss(
                    f"地表 {surf!r} 尚未由玩家创建任何虚拟工程师（请先通过 spawn_engineers / add_engineer 显式指定数量与职能）"
                )

            role_matched = [spec for spec in managed.values() if spec.role in req_roles]
            if not role_matched:
                return _miss(
                    f"地表 {surf!r} 上没有匹配任务 {task_kind!r}（需要职能：{'/'.join(req_roles)}）的虚拟工程师"
                )

            active_matched = [spec for spec in role_matched if spec.active]
            if not active_matched:
                return _miss(
                    f"地表 {surf!r} 上匹配职能 {'/'.join(req_roles)} 的虚拟工程师均已暂停（active=false）"
                )

            # 区域与包围盒过滤
            scoped_candidates: list[tuple[int, EngineerSpec]] = []
            for spec in active_matched:
                if spec.area is not None:
                    x0, y0, x1, y1 = spec.area
                    if not (x0 <= tx <= x1 and y0 <= ty <= y1):
                        continue
                if req_zone:
                    if spec.zone and spec.zone.lower() != req_zone.lower():
                        continue
                    zone_tier = 0 if spec.zone.lower() == req_zone.lower() else 1
                else:
                    zone_tier = 0 if not spec.zone else 1
                scoped_candidates.append((zone_tier, spec))

            if not scoped_candidates:
                return _miss(
                    f"地表 {surf!r} 上没有负责目标区域（zone={req_zone or '未限定'}, pos=({tx:.1f},{ty:.1f})）的 {'/'.join(req_roles)} 工程师"
                )

            alive_candidates: list[tuple[int, EngineerSpec, dict[str, Any]]] = []
            for zt, spec in scoped_candidates:
                lv = live_all.get(spec.id)
                if self._live_is_alive(lv) and str(lv.get("surface") or surf) == surf:  # type: ignore[union-attr]
                    alive_candidates.append((zt, spec, lv))  # type: ignore[arg-type]

            if not alive_candidates:
                return _miss(
                    f"地表 {surf!r} 上匹配的 {'/'.join(req_roles)} 工程师当前均未存活或尚未在游戏内生成"
                )

            idle_ranked: list[tuple[int, float, str, EngineerSpec]] = []
            busy_notes: list[str] = []
            for zt, spec, lv in alive_candidates:
                local_claim = self._agent_claims.get(spec.id)
                if self._live_is_busy(lv, local_claim):
                    why = f"claimed:{lv.get('claimed_job') or local_claim}" if (lv.get("claimed_job") or local_claim) else str(lv.get("state") or "BUSY")
                    busy_notes.append(f"{spec.id}({why})")
                    continue
                pos = self._live_pos(lv, spec) or (0.0, 0.0)
                dist = math.hypot(pos[0] - tx, pos[1] - ty)
                idle_ranked.append((zt, dist, spec.id, spec))

            if not idle_ranked:
                return _miss(
                    f"地表 {surf!r} 上所有匹配的 {'/'.join(req_roles)} 工程师均忙碌中：{', '.join(sorted(busy_notes))}"
                )

            idle_ranked.sort(key=lambda item: (item[0], item[1], item[2]))

            if job_key is None:
                _, dist, aid, spec = idle_ranked[0]
                return {
                    "ok": True,
                    "agent_id": aid,
                    "role": spec.role,
                    "task": spec.task,
                    "zone": spec.zone,
                    "surface": surf,
                    "distance": round(dist, 2),
                    "claimed_job": None,
                    "reason": "",
                }

            # 依次向 Lua 端原子抢占任务锁：若候选刚变忙则顺延尝试下一名空闲工程师；
            # 若任务本身已被他人认领（含另一进程刚占住同一角色）则立即停止返回冲突原因。
            reject_notes: list[str] = []
            for _, dist, aid, spec in idle_ranked:
                claim_res = self._bridge_claim(aid, job_key)
                if claim_res.get("already_owned"):
                    owner = str(claim_res.get("owner") or claim_res.get("id") or aid)
                    self._claims[job_key] = owner
                    self._agent_claims[owner] = job_key
                    return _miss(
                        f"任务 {job_key!r} 已被工程师 {owner!r} 认领锁定，禁止重复派单",
                        owner=owner,
                    )
                if claim_res.get("claimed"):
                    self._claims[job_key] = aid
                    self._agent_claims[aid] = job_key
                    return {
                        "ok": True,
                        "agent_id": aid,
                        "role": spec.role,
                        "task": spec.task,
                        "zone": spec.zone,
                        "surface": surf,
                        "distance": round(dist, 2),
                        "claimed_job": job_key,
                        "reason": "",
                    }
                creason = str(claim_res.get("reason") or "claim_rejected")
                if creason == "job_already_claimed":
                    owner = str(claim_res.get("owner") or "")
                    if owner:
                        self._claims[job_key] = owner
                        self._agent_claims[owner] = job_key
                    return _miss(
                        f"任务 {job_key!r} 已被工程师 {owner or '其他角色'} 认领锁定，禁止重复派单",
                        owner=owner or None,
                    )
                reject_notes.append(f"{aid}({creason})")

            return _miss(
                f"地表 {surf!r} 上匹配的 {'/'.join(req_roles)} 工程师均无法认领任务 {job_key!r}：{', '.join(reject_notes)}"
            )

    def release_claim(self, agent_id: str | None = None, job_id: str | int | None = None) -> dict[str, Any]:
        """释放工程师持有的防抢单任务锁（可按 `agent_id`、`job_id` 或两者组合校验释放，幂等安全）。"""
        aid = agent_id.strip() if isinstance(agent_id, str) and agent_id.strip() else None
        jkey = _normalize_job_id(job_id, label="job_id")
        if aid is None and jkey is None:
            raise SwarmError("release_claim 必须提供 agent_id 或 job_id")

        with self._lock:
            lua_res = self._bridge_release(aid, jkey)
            reason = str(lua_res.get("reason") or "")
            if reason == "job_mismatch":
                # 同步纠偏本地缓存：Lua 已确认 aid 持有的是 current_job 而非 jkey
                cur_live = lua_res.get("current_job")
                if aid is not None and jkey is not None and self._claims.get(jkey) == aid:
                    self._claims.pop(jkey, None)
                if aid is not None and cur_live is not None and str(cur_live):
                    self._agent_claims[aid] = str(cur_live)
                    self._claims[str(cur_live)] = aid
                return {
                    "ok": False,
                    "released": False,
                    "agent_id": aid,
                    "job_id": jkey,
                    "current_job": cur_live,
                    "reason": "job_mismatch",
                }

            released_job = str(lua_res["job_id"]) if lua_res.get("job_id") is not None else None
            released_agent = str(lua_res["id"]) if lua_res.get("id") else aid
            released = bool(lua_res.get("released", False))

            # 同步清理本地锁缓存（包括 Lua 端返回的真实持有者/任务号与本地残留映射）
            if released_job is not None and released_agent is not None:
                if self._claims.get(released_job) == released_agent:
                    self._claims.pop(released_job, None)
                if self._agent_claims.get(released_agent) == released_job:
                    self._agent_claims.pop(released_agent, None)

            if aid is not None and jkey is not None:
                cur = self._agent_claims.get(aid)
                if cur == jkey:
                    self._agent_claims.pop(aid, None)
                    if self._claims.get(jkey) == aid:
                        self._claims.pop(jkey, None)
                    released = True
                    released_job = jkey
                elif self._claims.get(jkey) == aid:
                    self._claims.pop(jkey, None)
            elif aid is not None:
                prev = self._agent_claims.pop(aid, None)
                if prev is not None:
                    if self._claims.get(prev) == aid:
                        self._claims.pop(prev, None)
                    released = True
                    released_job = released_job or prev
            elif jkey is not None:
                owner = self._claims.pop(jkey, None)
                if owner is not None:
                    if self._agent_claims.get(owner) == jkey:
                        self._agent_claims.pop(owner, None)
                    released = True
                    released_agent = released_agent or owner
                    released_job = jkey

            return {
                "ok": True,
                "released": released,
                "agent_id": released_agent,
                "job_id": released_job,
                "reason": reason,
            }

    # ------------------------------------------------------------------
    # 状态总览
    # ------------------------------------------------------------------

    def swarm_status(self, surface: str | None = None) -> dict[str, Any]:
        """汇总虚拟 AI 工程师集群状态（传 `surface` 过滤单星，不传或空串汇总全星系，绝不隐式生成角色）。"""
        filter_surf = _normalize_optional_surface(surface)

        with self._lock:
            live_all = self._fetch_live_agents()
            self._sync_claims_from_live(live_all)
            managed_all = self._all_managed_engineers()
            all_ids = sorted(set(managed_all.keys()) | set(live_all.keys()))

            engineers: list[dict[str, Any]] = []
            by_surface: dict[str, int] = {}
            by_role: dict[str, int] = {}
            claims: dict[str, str] = {}

            for aid in all_ids:
                spec = managed_all.get(aid)
                lv = live_all.get(aid)
                surf = (
                    str(lv.get("surface"))
                    if lv and lv.get("surface")
                    else (spec.surface if spec is not None else self.default_surface)
                )
                if filter_surf is not None and surf != filter_surf:
                    continue

                role = spec.role if spec is not None else str(lv.get("role") or "") if lv else ""
                task = spec.task if spec is not None else str(lv.get("task_desc") or "") if lv else ""
                zone = spec.zone if spec is not None else str(lv.get("zone") or "") if lv else ""
                if spec is not None:
                    area = list(spec.area) if spec.area is not None else None
                else:
                    parsed_lv_area = _try_parse_area(lv.get("area")) if lv else None
                    area = list(parsed_lv_area) if parsed_lv_area is not None else None
                active = spec.active if spec is not None else bool(lv.get("active", True)) if lv else False
                name = (
                    spec.display_name()
                    if spec is not None
                    else str((lv or {}).get("name") or aid)
                )

                alive = self._live_is_alive(lv)
                pos_dict: dict[str, float] | None = None
                if lv and isinstance(lv.get("pos"), dict) and _is_real_number(lv["pos"].get("x")) and _is_real_number(lv["pos"].get("y")):
                    pos_dict = {"x": float(lv["pos"]["x"]), "y": float(lv["pos"]["y"])}
                elif spec is not None and spec.home is not None:
                    pos_dict = {"x": spec.home[0], "y": spec.home[1]}

                claimed_job: str | None = None
                if alive:
                    raw_cj = (lv.get("claimed_job") if lv else None) or self._agent_claims.get(aid)
                    if raw_cj is not None:
                        claimed_job = str(raw_cj)
                        claims[claimed_job] = aid

                if lv is None:
                    state = "NOT_SPAWNED"
                elif not alive:
                    state = "DEAD"
                else:
                    state = str(lv.get("state") or "IDLE")
                active_step = str(lv["task"]) if (lv and alive and lv.get("task")) else None
                queue_len = int(lv.get("queue") or 0) if lv else 0
                busy = self._live_is_busy(lv, claimed_job) if alive else False
                health = float(lv["health"]) if (lv and alive and _is_real_number(lv.get("health"))) else (0.0 if not alive else None)
                armed = bool(lv.get("armed", False)) if (lv and alive) else False
                raw_inv = lv.get("inv") if (lv and alive) else None
                inv_summary = (
                    {str(k): int(v) for k, v in raw_inv.items() if _is_real_number(v)}
                    if isinstance(raw_inv, Mapping)
                    else {}
                )

                engineers.append(
                    {
                        "id": aid,
                        "name": name,
                        "role": role,
                        "task": task,
                        "zone": zone,
                        "area": area,
                        "surface": surf,
                        "active": active,
                        "position": pos_dict,
                        "state": state,
                        "active_step": active_step,
                        "queue": queue_len,
                        "busy": busy,
                        "claimed_job": claimed_job,
                        "alive": alive,
                        "health": health,
                        "armed": armed,
                        "inventory_summary": inv_summary,
                        "empty_slots": (int(lv["empty_slots"]) if (lv and alive and _is_real_number(lv.get("empty_slots")))
                                        else None),
                        "managed": spec is not None,
                    }
                )
                by_surface[surf] = by_surface.get(surf, 0) + 1
                role_key = role or "unassigned"
                by_role[role_key] = by_role.get(role_key, 0) + 1

            return {
                "surface": filter_surf,
                "total": len(engineers),
                "active": sum(1 for e in engineers if e["active"]),
                "alive": sum(1 for e in engineers if e["alive"]),
                "idle": sum(1 for e in engineers if e["active"] and e["alive"] and not e["busy"]),
                "busy": sum(1 for e in engineers if e["alive"] and e["busy"]),
                "max_engineers_per_planet": self.max_engineers_per_planet,
                "by_surface": by_surface,
                "by_role": by_role,
                "claims": claims,
                "engineers": engineers,
            }


__all__ = [
    "SWARM_STATE_FILENAME",
    "VALID_ROLES",
    "ROLE_DISPLAY_NAMES",
    "TASK_KIND_ROLES",
    "SwarmError",
    "EngineerSpec",
    "SwarmSurfaceState",
    "EngineerSwarm",
]

SwarmDispatcher = EngineerSwarm
