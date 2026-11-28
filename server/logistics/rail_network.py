"""双轨右行（RHD）多车铁路干线网管理器（Stage 4A）。

负责按地表隔离持久化管理共享同名站铁路网（`<surface_dir>/rail_network.json`），与既有 1-N-1 双向专线
`server/rail_supply.py` 完全共存、互不干扰：
- 注册 / 建造共享同名站台：`[L] <item>`（装货站）、`[U] <item>`（卸货站）、`[Refuel]`（加油站）；
- 建造标准双轨右行积木（直段 / 90° 弯道 / T 字岔口）；
- 投放共享列车池（1-2 / 1-4 单向快车），自动写入 Factorio 2.1 `LuaSchedule` 低燃料自动加油中断
  （`fuel_item_count_all < threshold` → 前往 `[Refuel]` 加满燃料后恢复原航线）与列车分组 `group`；
- 完整支持 `instant` / `ghost` / `character` 三模式及延迟激活（`activate_pending_trains`）；
- 汇总本地持久化网络拓扑与游戏实时 `rail_network_summary` RPC 状态。
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field

from server.logistics.base import (
    LogisticsContext,
    ensure_logistics_context,
    host_capability,
    read_store_blob,
    register_deferred_hook,
    spatial_keepout_boxes,
    write_store_blob,
)
from server.rules.gamedata import lua_list
from server.world.plans import DeferredHook
from server.geometry.templates.base import E, Entity, Layout, N, S, Tile, W
from server.geometry.templates.rail import LOCOMOTIVE
from server.geometry.templates.rail_network import (
    BIG_ELECTRIC_POLE,
    DEFAULT_STACK_SIZES,
    REFUEL_STATION_NAME,
    NetworkStationSpec,
    build_dual_curve_90,
    build_dual_straight,
    build_dual_t_junction,
    build_network_load_station,
    build_network_unload_station,
    build_refuel_station,
    item_stack_size,
    load_station_name,
    train_cargo_capacity,
    unidirectional_stock_entities,
    unload_station_name,
)

if TYPE_CHECKING:
    from server.logistics.base import LogisticsHost as Commander

log = logging.getLogger("fai.rail_network")

RAIL_NETWORK_TECHS = ("railway", "automated-rail-transportation")
DEFAULT_FUEL_THRESHOLD = 20
DEFAULT_FUEL_COUNT = 150


class RailNetworkError(RuntimeError):
    """双轨多车铁路网建站/发车/校验错误。"""


# ---------------------------------------------------------------------------
# Factorio 2.1 时刻表与自动加油中断 Payload 构造器
# ---------------------------------------------------------------------------


def train_group_name(item: str, wagons: int = 2) -> str:
    """按物料与编组生成标准 Factorio 2.1 列车分组名。"""
    clean = item.strip()
    if not clean:
        raise ValueError("物品名不能为空")
    return f"[Net] {clean} (1-{int(wagons)})"


LOCOMOTIVE_FUEL_SLOTS = 3


def default_fuel_threshold(fuel_item: str, data: Any = None) -> int:
    """按燃料堆叠数计算安全的低燃料触发阈值（严格小于单台机车 3 格满仓容量，避免核燃料等低堆叠燃料陷入死循环）。"""
    clean = (fuel_item or "").strip().lower()
    if not clean or clean == "any":
        return DEFAULT_FUEL_THRESHOLD
    if data is not None:
        stack = item_stack_size(clean, data)
    else:
        stack = int(DEFAULT_STACK_SIZES.get(clean, 50))
    max_loco_fuel = max(2, LOCOMOTIVE_FUEL_SLOTS * stack)
    if stack >= 50:
        return DEFAULT_FUEL_THRESHOLD
    return max(1, min(DEFAULT_FUEL_THRESHOLD, max(2, stack // 2), max_loco_fuel - 1))


def build_refuel_interrupt(
    fuel_item: str = "coal",
    *,
    threshold: int | None = None,
    refuel_station: str = REFUEL_STATION_NAME,
    name: str = "Refuel",
    inactivity_ticks: int | None = None,
) -> dict[str, Any]:
    """构造 Factorio 2.1 `LuaSchedule` 自动加油中断规则（ScheduleInterrupt）。

    当全部机车燃料总数低于 `threshold` 时，自动插队前往 `refuel_station`（默认 `[Refuel]`），
    等待 `fuel_full`（可选叠加无活动超时兜底）后恢复原航线。
    `fuel_item` 传入 `"any"` 或空串时使用 Factorio 2.1 原生燃料通配信号 `signal-fuel-parameter`。
    """
    eff_threshold = default_fuel_threshold(fuel_item) if threshold is None else int(threshold)
    if eff_threshold < 1:
        raise ValueError(f"低燃料触发阈值 threshold 必须 ≥ 1，收到 {eff_threshold}")
    target_stop = refuel_station.strip()
    if not target_stop:
        raise ValueError("加油站名 refuel_station 不能为空")
    intr_name = name.strip()
    if not intr_name:
        raise ValueError("中断名称 name 不能为空")

    clean_fuel = (fuel_item or "").strip()
    if not clean_fuel or clean_fuel.lower() == "any":
        first_signal: dict[str, str] = {"type": "virtual", "name": "signal-fuel-parameter"}
    else:
        first_signal = {"type": "item", "name": clean_fuel}

    wait_conditions: list[dict[str, Any]] = [
        {"type": "fuel_full", "compare_type": "and"},
    ]
    if inactivity_ticks is not None and inactivity_ticks > 0:
        wait_conditions.append(
            {"type": "inactivity", "compare_type": "or", "ticks": int(inactivity_ticks)}
        )

    return {
        "name": intr_name,
        "conditions": [
            {
                "type": "fuel_item_count_all",
                "compare_type": "or",
                "condition": {
                    "first_signal": first_signal,
                    "comparator": "<",
                    "constant": eff_threshold,
                },
            }
        ],
        "targets": [
            {
                "station": target_stop,
                "wait_conditions": wait_conditions,
            }
        ],
        "inside_interrupt": False,
    }


def build_network_schedule(
    item: str,
    *,
    load_station: str | None = None,
    unload_station: str | None = None,
    inactivity_ticks: int = 300,
) -> list[dict[str, Any]]:
    """构造共享同名站 2 站循环时刻表：`[L] <item>`（装满）↔ `[U] <item>`（卸空）。"""
    l_name = (load_station or load_station_name(item)).strip()
    u_name = (unload_station or unload_station_name(item)).strip()
    load_waits: list[dict[str, Any]] = [{"type": "full", "compare_type": "and"}]
    unload_waits: list[dict[str, Any]] = [{"type": "empty", "compare_type": "and"}]
    if inactivity_ticks > 0:
        load_waits.append({"type": "inactivity", "compare_type": "or", "ticks": int(inactivity_ticks)})
        unload_waits.append({"type": "inactivity", "compare_type": "or", "ticks": int(inactivity_ticks)})
    return [
        {"station": l_name, "wait_conditions": load_waits},
        {"station": u_name, "wait_conditions": unload_waits},
    ]


# ---------------------------------------------------------------------------
# 持久化状态模型（<surface_dir>/rail_network.json）
# ---------------------------------------------------------------------------


class NetworkStationRec(BaseModel):
    """共享同名铁路站台持久化记录。"""

    id: str
    kind: Literal["load", "unload", "refuel"]
    name: str
    item: str | None = None
    at: tuple[int, int]
    facing: Literal[4, 12] = W
    wagons: int = 2
    max_trains: int = 2
    train_capacity: int = 0
    buffer_capacity: int = 0
    fuel_item: str | None = None
    train_local: list[dict[str, Any]] = Field(default_factory=list)
    rail_entry: dict[str, Any] = Field(default_factory=dict)
    rail_exit: dict[str, Any] = Field(default_factory=dict)
    ports: list[dict[str, Any]] = Field(default_factory=list)
    entities: list[Entity] = Field(default_factory=list)
    surface: str = "nauvis"


class NetworkTrainRec(BaseModel):
    """共享列车池持久化记录（含 2.1 中断规则与延迟激活状态）。"""

    id: str
    item: str
    group: str
    wagons: int = 2
    load_station: str
    unload_station: str
    refuel_station: str = REFUEL_STATION_NAME
    spawn_station_id: str = ""
    train_pos: tuple[float, float] | None = None
    train_id: int | None = None
    fuel_item: str = "coal"
    fuel_threshold: int = DEFAULT_FUEL_THRESHOLD
    schedule: list[dict[str, Any]] = Field(default_factory=list)
    interrupts: list[dict[str, Any]] = Field(default_factory=list)
    activated: bool = False
    pending_mode: str = ""
    surface: str = "nauvis"


class TrackSegmentRec(BaseModel):
    """已铺设的双轨基础设施积木记录（直段 / 弯道 / T 字岔口）。"""

    id: str
    kind: Literal["straight", "curve_right", "curve_left", "t_junction"]
    at: tuple[int, int]
    direction: int = E
    length: int = 0
    entities: list[Entity] = Field(default_factory=list)
    surface: str = "nauvis"


class RailNetworkState(BaseModel):
    surface: str = "nauvis"
    stations: dict[str, NetworkStationRec] = Field(default_factory=dict)
    trains: dict[str, NetworkTrainRec] = Field(default_factory=dict)
    segments: dict[str, TrackSegmentRec] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# RailNetworkManager
# ---------------------------------------------------------------------------


class RailNetworkManager:
    """管理按地表隔离的双轨右行（RHD）多车铁路干线网（同名供需站 + 动态限车 + 2.1 自动加油中断）。"""

    def __init__(self, commander: Any) -> None:
        self.c: LogisticsContext = ensure_logistics_context(commander)
        self.state = RailNetworkState(surface=self._surface_name())
        self._loaded_file: Path | None = None
        self.reload()

    @property
    def data(self):
        return self.c.data

    def _surface_name(self) -> str:
        return self.c.surface

    def _store_key(self) -> str:
        return "_logistics_rail_network"

    def reload(self) -> None:
        """从 L3 WorldStore 加载当前地表的铁路干线网状态（零散落 rail_network.json）。"""
        surf = self._surface_name()
        self._loaded_file = Path(surf)
        store = self.c.store
        if store is not None:
            raw = read_store_blob(store, surf, self._store_key())
            if raw:
                try:
                    self.state = RailNetworkState.model_validate(raw)
                    return
                except Exception as ex:  # noqa: BLE001
                    log.warning("铁路干线网原始数据校验失败，尝试按字段容错恢复（%s）：%s", surf, ex)
                    st = RailNetworkState(surface=str(raw.get("surface") or surf))
                    for sid, srec in (raw.get("stations") or {}).items():
                        try:
                            st.stations[str(sid)] = NetworkStationRec.model_validate(srec)
                        except Exception:  # noqa: BLE001
                            continue
                    for tid, trec in (raw.get("trains") or {}).items():
                        try:
                            st.trains[str(tid)] = NetworkTrainRec.model_validate(trec)
                        except Exception:  # noqa: BLE001
                            continue
                    for seg_id, seg_rec in (raw.get("segments") or {}).items():
                        try:
                            st.segments[str(seg_id)] = TrackSegmentRec.model_validate(seg_rec)
                        except Exception:  # noqa: BLE001
                            continue
                    self.state = st
                    return
        self.state = RailNetworkState(surface=surf)

    def _ensure_loaded(self) -> None:
        if Path(self._surface_name()) != self._loaded_file:
            self.reload()

    def save(self) -> None:
        """原子持久化当前地表的铁路干线网状态至 L3 WorldStore。"""
        surf = self._surface_name()
        self.state.surface = surf
        store = self.c.store
        if store is not None:
            write_store_blob(store, surf, self._store_key(), self.state.model_dump(mode="json"), description="save_rail_network")
        self._loaded_file = Path(surf)

    def built_entities(self) -> list[Entity]:
        """返回本干线网当前地表所有已登记站台与轨道积木实体（供其他规划器避障）。"""
        self._ensure_loaded()
        out: list[Entity] = []
        for st in self.state.stations.values():
            out.extend(st.entities)
        for seg in self.state.segments.values():
            out.extend(seg.entities)
        return out

    # ------------------------------------------------------------------ 内部辅助

    def _resolve_mode(self, build_mode: str | None) -> str:
        return host_capability(self.c, build_mode, self._surface_name()).build_mode

    def _specs(self, ents: list[Entity]) -> list[dict[str, Any]]:
        return self.c.to_specs(ents)

    def _check_rail_techs(self) -> None:
        tech = self.c.tech
        missing = [t for t in RAIL_NETWORK_TECHS if not tech.researched(t)]
        if missing:
            raise RailNetworkError(f"尚未研究铁路科技：{', '.join(missing)}")

    def _station_pole(self, pole: str | None) -> str:
        if pole:
            return pole
        if "medium-electric-pole" in self.data.poles and self.c.tech.recipe_enabled("medium-electric-pole"):
            return "medium-electric-pole"
        return "small-electric-pole"

    def _station_belt(self, belt: str | None) -> str:
        if belt:
            return belt
        st = self.c.bus_state()
        if st is not None:
            return str(st.belt_now)
        return "fast-transport-belt"

    def _station_inserter(self, inserter: str | None) -> str:
        if inserter:
            return inserter
        best = self.c.tech.best("inserter", self.data)
        if best == "inserter" and self.c.tech.recipe_enabled("fast-inserter"):
            return "fast-inserter"
        return best

    def _default_fuel(self, fuel: str | None) -> str:
        if fuel and fuel != "auto":
            return fuel
        surf = self._surface_name().lower()
        if surf in ("fulgora", "aquilo"):
            for cand in ("rocket-fuel", "solid-fuel"):
                if cand in self.data.recipes and self.c.tech.recipe_enabled(cand):
                    return cand
            return "solid-fuel"
        return "coal"

    def _default_refuel_chest(self, chest: str | None) -> str:
        if chest:
            return chest
        if self.c.tech.researched("logistic-system") or self.c.tech.recipe_enabled("requester-chest"):
            return "requester-chest"
        return "steel-chest"

    def _wait_job(self, job_id: int | None, timeout_s: float = 20.0) -> dict[str, Any]:
        if job_id is None:
            return {"state": "done"}
        deadline = time.monotonic() + timeout_s
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            try:
                st = self.c.bridge.call("job_status", {"id": job_id}) or {}
            except Exception:  # noqa: BLE001
                return {"state": "done"}
            last = st
            if st.get("state") in ("done", "failed", "blocked", "cancelled"):
                return st
            time.sleep(0.1)
        return last

    def _next_station_id(self, kind: str, item: str | None) -> str:
        prefix = f"{kind}:{item}" if item else kind
        n = 1
        while f"{prefix}:{n}" in self.state.stations:
            n += 1
        return f"{prefix}:{n}"

    def _next_train_id(self, item: str) -> str:
        prefix = f"net-train:{item}"
        n = 1
        while f"{prefix}:{n}" in self.state.trains:
            n += 1
        return f"{prefix}:{n}"

    def _next_segment_id(self, kind: str) -> str:
        prefix = f"seg:{kind}"
        n = 1
        while f"{prefix}:{n}" in self.state.segments:
            n += 1
        return f"{prefix}:{n}"

    def _dispatch_character_refuel(self, pos: tuple[float, float], fuel_item: str) -> dict[str, Any]:
        """character 模式下零作弊派 AI 工程师从背包/箱子取燃料给机车加油（无角色时不报错）。"""
        try:
            self.c.dispatch_agent_command("supply", {"items": {fuel_item: 100}})
            res = self.c.dispatch_agent_command(
                "refuel",
                {
                    "position": {"x": pos[0], "y": pos[1]},
                    "radius": 36,
                    "min": 50,
                    "amount": 50,
                    "fuel": fuel_item,
                    "entity_names": [LOCOMOTIVE],
                },
            )
            return {"ok": True, "fuel": fuel_item, "agent": res}
        except Exception as ex:  # noqa: BLE001
            log.debug("character 模式网络列车自动补燃料跳过：%s", ex)
            return {"ok": False, "reason": str(ex)}

    def _build_station_layout(
        self,
        kind: Literal["load", "unload", "refuel"],
        item: str | None,
        *,
        wagons: int,
        facing: Literal[4, 12],
        belt: str,
        inserter: str,
        pole: str,
        chest: str,
        bar: int | None,
        max_trains: int,
        fuel_item: str,
        refuel_chest: str,
        trains_limit: int,
        station_name: str | None,
    ) -> Layout:
        if kind == "refuel":
            return build_refuel_station(
                self.data,
                fuel_item=fuel_item,
                wagons=wagons,
                facing=facing,
                inserter=inserter,
                pole=pole,
                chest=refuel_chest,
                belt=belt,
                trains_limit=trains_limit,
                station=station_name or REFUEL_STATION_NAME,
            )
        if not item or not item.strip():
            raise RailNetworkError(f"{kind} 站台必须指定物品名 item")
        if kind == "load":
            return build_network_load_station(
                item,
                self.data,
                wagons=wagons,
                facing=facing,
                belt=belt,
                inserter=inserter,
                pole=pole,
                chest=chest,
                bar=bar,
                max_trains=max_trains,
                station=station_name,
            )
        return build_network_unload_station(
            item,
            self.data,
            wagons=wagons,
            facing=facing,
            belt=belt,
            inserter=inserter,
            pole=pole,
            chest=chest,
            bar=bar,
            max_trains=max_trains,
            station=station_name,
        )

    def _pick_auto_station_site(self, lay: Layout, mode: str) -> tuple[int, int]:
        """当调用方未指定坐标 at 时，只读 L3 SpatialRegistry/AssetLedger 在固定领地外寻找偶数对齐无冲突空地。"""
        bx0, by0, bx1, by1 = lay.bbox()
        w, h = bx1 - bx0, by1 - by0
        occupied = {t for e in self.built_entities() for t in e.tiles()}
        occupied |= {t for e in self.c.bus_entities() for t in e.tiles()}
        snap = self.c.snapshot()
        if snap is not None:
            for rec in snap.assets.assets.values():
                occupied.update(rec.tiles())
        other_ko = spatial_keepout_boxes(self.c.store, self._surface_name())
        anchor_x, anchor_y = 0, 60
        st = self.c.bus_state()
        if st is not None:
            anchor_x = int(st.x0)
            anchor_y = int(st.B) + 60
        if snap is not None:
            lease = snap.spatial.districts.get(self.c.active_district_id)
            if lease is not None:
                anchor_y = max(anchor_y, int(lease.bounds.y1) + 4)
        ax, ay = (anchor_x // 2) * 2, (anchor_y // 2) * 2
        step_x = max(16, ((w + 8) // 2) * 2)
        step_y = max(16, ((h + 8) // 2) * 2)

        candidates: list[tuple[int, int]] = []
        for ry in range(0, 6):
            for rx in range(-3, 4):
                candidates.append((ax + rx * step_x, ay + ry * step_y))

        for ox, oy in candidates:
            cx0, cy0, cx1, cy1 = ox + bx0, oy + by0, ox + bx1, oy + by1
            if any(cx0 < k[2] and k[0] < cx1 and cy0 < k[3] and k[1] < cy1 for k in other_ko):
                continue
            moved = lay.moved(ox, oy)
            if any(t in occupied for e in moved.entities for t in e.tiles()):
                continue
            pre = self.c.bridge.call(
                "check_placement",
                {"entities": self._specs(moved.entities), "mode": mode, "surface": self._surface_name()},
            ) or {}
            if int((pre.get("preflight") or {}).get("conflict", 0)) == 0:
                return (ox, oy)
        raise RailNetworkError("自动选址未找到无冲突空地放置双轨站台，请显式指定偶数坐标 at=(x, y)")

    # ------------------------------------------------------------------ 站台注册与建造

    def register_station(
        self,
        kind: Literal["load", "unload", "refuel"],
        *,
        at: tuple[int, int],
        item: str | None = None,
        facing: Literal[4, 12] = W,
        wagons: int = 2,
        station_name: str | None = None,
        station_id: str | None = None,
        max_trains: int = 2,
        fuel_item: str | None = None,
        layout: Layout | None = None,
        snap_even: bool = True,
    ) -> NetworkStationRec:
        """登记一座共享同名站台（`[L] <item>` / `[U] <item>` / `[Refuel]`）并持久化到 `rail_network.json`。"""
        self._ensure_loaded()
        if kind not in ("load", "unload", "refuel"):
            raise RailNetworkError(f"无效站台类型：{kind!r}（仅支持 load / unload / refuel）")
        if kind in ("load", "unload") and (not item or not item.strip()):
            raise RailNetworkError(f"{kind} 站台必须指定物品名 item")
        if wagons < 1 or wagons > 4:
            raise RailNetworkError(f"站台货厢数 wagons 需在 1..4 之间，收到 {wagons}")

        raw_x, raw_y = int(at[0]), int(at[1])
        if not snap_even and (raw_x % 2 != 0 or raw_y % 2 != 0):
            raise RailNetworkError(f"铁路站台坐标必须对齐 2×2 偶数格，收到 {at}")
        ox, oy = (raw_x // 2) * 2, (raw_y // 2) * 2

        use_fuel = self._default_fuel(fuel_item) if kind == "refuel" else fuel_item
        if layout is None:
            layout = self._build_station_layout(
                kind,
                item,
                wagons=wagons,
                facing=facing,
                belt=self._station_belt(None),
                inserter=self._station_inserter(None),
                pole=self._station_pole(None),
                chest="steel-chest",
                bar=16,
                max_trains=max_trains,
                fuel_item=use_fuel or "rocket-fuel",
                refuel_chest=self._default_refuel_chest(None),
                trains_limit=1,
                station_name=station_name,
            )

        info = layout.info or {}
        resolved_name = (
            station_name.strip()
            if station_name and station_name.strip()
            else str(
                info.get("station")
                or (
                    REFUEL_STATION_NAME
                    if kind == "refuel"
                    else (load_station_name(item or "") if kind == "load" else unload_station_name(item or ""))
                )
            )
        )
        sid = station_id or self._next_station_id(kind, None if kind == "refuel" else item)
        moved = layout.moved(ox, oy)
        ports_out = [
            {
                "kind": p.kind,
                "name": p.name,
                "items": list(p.items),
                "at": [p.x, p.y],
                "outside": list(p.outside()),
                "d": p.d,
                "rate": p.rate,
            }
            for p in moved.ports
        ]
        t_cap = int(
            info.get("train_capacity")
            or (train_cargo_capacity(item, wagons, self.data) if (kind != "refuel" and item) else 0)
        )
        b_cap = int(info.get("buffer_capacity") or 0)
        rec = NetworkStationRec(
            id=sid,
            kind=kind,
            name=resolved_name,
            item=(None if kind == "refuel" else item),
            at=(ox, oy),
            facing=facing,
            wagons=wagons,
            max_trains=max_trains if kind != "refuel" else int(info.get("trains_limit") or 1),
            train_capacity=t_cap,
            buffer_capacity=b_cap,
            fuel_item=(str(info.get("fuel_item") or use_fuel) if kind == "refuel" else None),
            train_local=list(info.get("train_local") or []),
            rail_entry=dict(info.get("rail_entry") or {}),
            rail_exit=dict(info.get("rail_exit") or {}),
            ports=ports_out,
            entities=moved.entities,
            surface=self._surface_name(),
        )
        self.state.stations[sid] = rec
        self.save()
        return rec

    def build_station(
        self,
        kind: Literal["load", "unload", "refuel"],
        item: str | None = None,
        *,
        at: tuple[int, int] | None = None,
        wagons: int = 2,
        facing: Literal[4, 12] = W,
        belt: str | None = None,
        inserter: str | None = None,
        pole: str | None = None,
        chest: str = "steel-chest",
        bar: int | None = 16,
        max_trains: int = 2,
        fuel_item: str = "auto",
        refuel_chest: str | None = None,
        trains_limit: int = 1,
        build_mode: str | None = None,
        station_name: str | None = None,
        station_id: str | None = None,
    ) -> dict[str, Any]:
        """在游戏中建造并登记一座共享同名站台（`[L] <item>` / `[U] <item>` / `[Refuel]`）。"""
        self._ensure_loaded()
        self._check_rail_techs()
        mode = self._resolve_mode(build_mode)
        use_fuel = self._default_fuel(fuel_item)
        lay = self._build_station_layout(
            kind,
            item,
            wagons=wagons,
            facing=facing,
            belt=self._station_belt(belt),
            inserter=self._station_inserter(inserter),
            pole=self._station_pole(pole),
            chest=chest,
            bar=bar,
            max_trains=max_trains,
            fuel_item=use_fuel,
            refuel_chest=self._default_refuel_chest(refuel_chest),
            trains_limit=trains_limit,
            station_name=station_name,
        )

        if at is None:
            ox, oy = self._pick_auto_station_site(lay, mode)
        else:
            ox, oy = (int(at[0]) // 2) * 2, (int(at[1]) // 2) * 2

        moved = lay.moved(ox, oy)
        specs = self._specs(moved.entities)
        pre = self.c.bridge.call(
            "check_placement",
            {"entities": specs, "mode": mode, "surface": self._surface_name()},
        ) or {}
        conflicts = lua_list(pre.get("conflicts"))
        if conflicts or int((pre.get("preflight") or {}).get("conflict", 0)) > 0:
            ex3 = [(c.get("name"), c.get("x"), c.get("y"), c.get("reason")) for c in conflicts[:3]]
            raise RailNetworkError(f"铁路网建站预检冲突 {len(conflicts)} 处：{ex3}")

        sid = station_id or self._next_station_id(kind, None if kind == "refuel" else item)
        sub = self.c.bridge.call(
            "build",
            {
                "entities": specs,
                "mode": mode,
                "label": f"rail-net:{sid}",
                "atomic": True,
                "surface": self._surface_name(),
            },
        ) or {}
        if not sub.get("accepted"):
            raise RailNetworkError(f"游戏拒绝建造铁路站台：{sub.get('reason')}")
        job_id = sub.get("job")
        cap = host_capability(self.c, mode, self._surface_name())
        if not cap.requires_walkable_corridor:
            st = self._wait_job(job_id, timeout_s=20.0)
            if st.get("state") not in ("done", None):
                raise RailNetworkError(f"铁路站台施工未完成：{st.get('state')}")

        rec = self.register_station(
            kind,
            at=(ox, oy),
            item=item,
            facing=facing,
            wagons=wagons,
            station_name=station_name,
            station_id=sid,
            max_trains=max_trains,
            fuel_item=use_fuel if kind == "refuel" else None,
            layout=lay,
        )
        self.c.commit_logistics_artifacts(
            description=f"rail_network_station:{rec.id}",
            corridor_id=f"cor:railnet:{rec.id}",
            corridor_kind="rail_trunk",
            corridor_entities=rec.entities,
            built_entities=rec.entities,
            module_id=rec.id,
        )
        return {
            "ok": True,
            "id": rec.id,
            "kind": rec.kind,
            "station": rec.name,
            "item": rec.item,
            "at": list(rec.at),
            "wagons": rec.wagons,
            "train_config": f"1-{rec.wagons}",
            "facing": rec.facing,
            "train_capacity": rec.train_capacity,
            "buffer_capacity": rec.buffer_capacity,
            "max_trains": rec.max_trains,
            "fuel_item": rec.fuel_item,
            "ports": rec.ports,
            "entities_count": len(rec.entities),
            "job": job_id,
            "mode": mode,
            "surface": rec.surface,
        }

    def build_track_block(
        self,
        kind: Literal["straight", "curve_right", "curve_left", "t_junction"],
        at: tuple[int, int],
        *,
        length: int = 32,
        direction: int | str = E,
        signal_spacing: int = 32,
        pole: str = BIG_ELECTRIC_POLE,
        build_mode: str | None = None,
    ) -> dict[str, Any]:
        """在游戏中铺设标准 2.1 双轨右行积木（直段 / 90° 左右弯 / T 字岔口）并登记。"""
        self._ensure_loaded()
        self._check_rail_techs()
        mode = self._resolve_mode(build_mode)

        if kind == "straight":
            lay = build_dual_straight(length, direction, self.data, signal_spacing=signal_spacing, pole=pole)
        elif kind == "curve_right":
            lay = build_dual_curve_90(self.data, turn="right", direction=direction, pole=pole)
        elif kind == "curve_left":
            lay = build_dual_curve_90(self.data, turn="left", direction=direction, pole=pole)
        elif kind == "t_junction":
            lay = build_dual_t_junction(self.data, direction=direction, pole=pole)
        else:
            raise RailNetworkError(f"未知双轨积木类型：{kind!r}")

        ox, oy = (int(at[0]) // 2) * 2, (int(at[1]) // 2) * 2
        moved = lay.moved(ox, oy)
        specs = self._specs(moved.entities)
        pre = self.c.bridge.call(
            "check_placement",
            {"entities": specs, "mode": mode, "surface": self._surface_name()},
        ) or {}
        conflicts = lua_list(pre.get("conflicts"))
        if conflicts or int((pre.get("preflight") or {}).get("conflict", 0)) > 0:
            ex3 = [(c.get("name"), c.get("x"), c.get("y"), c.get("reason")) for c in conflicts[:3]]
            raise RailNetworkError(f"双轨积木预检冲突 {len(conflicts)} 处：{ex3}")

        seg_id = self._next_segment_id(kind)
        sub = self.c.bridge.call(
            "build",
            {
                "entities": specs,
                "mode": mode,
                "label": f"rail-seg:{seg_id}",
                "atomic": True,
                "surface": self._surface_name(),
            },
        ) or {}
        if not sub.get("accepted"):
            raise RailNetworkError(f"游戏拒绝铺设双轨积木：{sub.get('reason')}")
        job_id = sub.get("job")
        cap = host_capability(self.c, mode, self._surface_name())
        if not cap.requires_walkable_corridor:
            st = self._wait_job(job_id, timeout_s=20.0)
            if st.get("state") not in ("done", None):
                raise RailNetworkError(f"双轨积木施工未完成：{st.get('state')}")

        rec = TrackSegmentRec(
            id=seg_id,
            kind=kind,
            at=(ox, oy),
            direction=int(lay.info.get("direction", E)),
            length=int(lay.info.get("length", 0)),
            entities=moved.entities,
            surface=self._surface_name(),
        )
        self.state.segments[seg_id] = rec
        self.state.surface = self._surface_name()
        self._loaded_file = Path(self.state.surface)
        self.c.commit_logistics_artifacts(
            description=f"rail_network_segment:{seg_id}",
            corridor_id=f"cor:railnet:{seg_id}",
            corridor_kind="rail_trunk",
            corridor_entities=moved.entities,
            built_entities=moved.entities,
            module_id=seg_id,
            district_data_updates={self._store_key(): self.state.model_dump(mode="json")},
        )
        return {
            "ok": True,
            "id": seg_id,
            "kind": kind,
            "at": [ox, oy],
            "direction": rec.direction,
            "entities_count": len(rec.entities),
            "job": job_id,
            "mode": mode,
            "surface": rec.surface,
        }

    # ------------------------------------------------------------------ 共享列车池投放与延迟激活

    def _eligible_spawn_stations(
        self,
        item: str,
        *,
        station_id: str | None,
        wagons: int | None,
    ) -> list[NetworkStationRec]:
        if station_id is not None:
            st = self.state.stations.get(station_id)
            if st is None:
                raise RailNetworkError(f"找不到已登记的站台 {station_id!r}")
            if wagons is not None and st.wagons != wagons:
                raise RailNetworkError(f"站台 {station_id} 编组为 1-{st.wagons}，与请求的 1-{wagons} 不符")
            return [st]
        # 优先同物品装货站，其次同物品卸货站
        loads = [
            s for s in self.state.stations.values()
            if s.kind == "load" and s.item == item and (wagons is None or s.wagons == wagons)
        ]
        unloads = [
            s for s in self.state.stations.values()
            if s.kind == "unload" and s.item == item and (wagons is None or s.wagons == wagons)
        ]
        return loads + unloads

    def _resolve_item_stop_name(self, kind: Literal["load", "unload"], item: str, explicit: str | None) -> str:
        if explicit and explicit.strip():
            return explicit.strip()
        std = load_station_name(item) if kind == "load" else unload_station_name(item)
        matched = [s.name for s in self.state.stations.values() if s.kind == kind and s.item == item]
        if std in matched or not matched:
            return std
        return matched[0]

    def dispatch_train(
        self,
        item: str,
        *,
        station_id: str | None = None,
        wagons: int | None = None,
        fuel_item: str = "auto",
        fuel_threshold: int | None = None,
        refuel_station: str = REFUEL_STATION_NAME,
        enable_refuel_interrupt: bool = True,
        group: str | None = None,
        build_mode: str | None = None,
        count: int = 1,
        inactivity_ticks: int = 300,
        load_station: str | None = None,
        unload_station: str | None = None,
    ) -> dict[str, Any]:
        """向双轨铁路网投放共享列车池（1-2 / 1-4 单向快车 + Factorio 2.1 自动加油中断）。

        支持 `instant`（立即加燃料并启程）、`ghost`（下发燃料代理或挂起待激活）与
        `character`（零作弊派 AI 角色加油或挂起待激活）全部三种建造模式。
        """
        self._ensure_loaded()
        self._check_rail_techs()
        clean_item = item.strip()
        if not clean_item:
            raise RailNetworkError("投放列车必须指定物品名 item")
        if count < 1:
            raise RailNetworkError(f"投放列车数 count 必须 ≥ 1，收到 {count}")

        mode = self._resolve_mode(build_mode)
        use_fuel = self._default_fuel(fuel_item)
        eff_threshold = (
            default_fuel_threshold(use_fuel, self.data) if fuel_threshold is None else int(fuel_threshold)
        )
        eligible = self._eligible_spawn_stations(clean_item, station_id=station_id, wagons=wagons)
        if not eligible:
            raise RailNetworkError(
                f"当前地表 {self._surface_name()} 尚未登记物品 {clean_item} 的 [L]/[U] 站台，请先 build_station 或 register_station"
            )

        # 过滤已有未激活挂起列车占据车位的站台（防同位重复下车厢虚影冲突）
        busy_bays = {tr.spawn_station_id for tr in self.state.trains.values() if not tr.activated}
        free_bays = [s for s in eligible if s.id not in busy_bays]
        if not free_bays:
            raise RailNetworkError(f"物品 {clean_item} 的可用站台车位均已有待激活列车，请先 activate_pending_trains")
        if count > len(free_bays):
            raise RailNetworkError(
                f"单次投放最多 {len(free_bays)} 列（每个空闲站台车位 1 列防车厢重叠），请求了 {count} 列"
            )

        warnings: list[str] = []
        has_refuel = any(s.kind == "refuel" and s.name == refuel_station for s in self.state.stations.values())
        if enable_refuel_interrupt and not has_refuel:
            warnings.append(f"当前地表尚未登记加油站 {refuel_station}，请尽快建造以便低燃料自动加油中断生效")
        if enable_refuel_interrupt and use_fuel.lower() != "any":
            max_loco_fuel = LOCOMOTIVE_FUEL_SLOTS * item_stack_size(use_fuel, self.data)
            if eff_threshold >= max_loco_fuel:
                warnings.append(
                    f"低燃料阈值 {eff_threshold} ≥ {use_fuel} 单机车满仓量 {max_loco_fuel}，可能触发反复回加油站循环"
                )

        l_stop = self._resolve_item_stop_name("load", clean_item, load_station)
        u_stop = self._resolve_item_stop_name("unload", clean_item, unload_station)
        schedule = build_network_schedule(
            clean_item, load_station=l_stop, unload_station=u_stop, inactivity_ticks=inactivity_ticks
        )
        interrupts = (
            [
                build_refuel_interrupt(
                    use_fuel,
                    threshold=eff_threshold,
                    refuel_station=refuel_station,
                )
            ]
            if enable_refuel_interrupt
            else []
        )

        dispatched: list[dict[str, Any]] = []
        activated_n = 0
        pending_n = 0

        try:
            for idx in range(count):
                bay = free_bays[idx % len(free_bays)]
                if not bay.train_local:
                    raise RailNetworkError(f"站台 {bay.id} 缺少车厢对齐信息 train_local，无法投放列车")
                stock = unidirectional_stock_entities({"train_local": bay.train_local}, bay.at[0], bay.at[1])
                tid = self._next_train_id(clean_item)
                grp = group or train_group_name(clean_item, bay.wagons)
                sub = self.c.bridge.call(
                    "build",
                    {
                        "entities": self._specs(stock),
                        "mode": mode,
                        "label": f"net-train:{tid}",
                        "atomic": True,
                        "surface": self._surface_name(),
                    },
                ) or {}
                if not sub.get("accepted"):
                    raise RailNetworkError(f"游戏拒绝投放列车车厢（{tid}）：{sub.get('reason')}")
                job_id = sub.get("job")
                front_pos = stock[0].center()

                cap = host_capability(self.c, mode, self._surface_name())
                rec = NetworkTrainRec(
                    id=tid,
                    item=clean_item,
                    group=grp,
                    wagons=bay.wagons,
                    load_station=l_stop,
                    unload_station=u_stop,
                    refuel_station=refuel_station,
                    spawn_station_id=bay.id,
                    train_pos=front_pos,
                    fuel_item=use_fuel,
                    fuel_threshold=eff_threshold,
                    schedule=schedule,
                    interrupts=interrupts,
                    activated=False,
                    pending_mode="" if cap.can_spawn_rolling_stock_directly else mode,
                    surface=self._surface_name(),
                )

                setup_payload: dict[str, Any] = {
                    "pos": [front_pos[0], front_pos[1]],
                    "records": schedule,
                    "group": grp,
                    "fuel_item": use_fuel,
                    "fuel_count": DEFAULT_FUEL_COUNT,
                    "insert_fuel": cap.can_spawn_rolling_stock_directly,
                    "request_fuel": (not cap.can_spawn_rolling_stock_directly and not cap.requires_walkable_corridor),
                    "auto": True,
                    "surface": self._surface_name(),
                }
                if interrupts:
                    setup_payload["interrupts"] = interrupts

                entry: dict[str, Any]
                if cap.can_spawn_rolling_stock_directly:
                    self._wait_job(job_id, timeout_s=15.0)
                    t_res = self.c.bridge.call("setup_train", setup_payload) or {}
                    if not t_res.get("ok"):
                        raise RailNetworkError(f"列车 {tid} 时刻表/中断配置失败：{t_res.get('reason')}")
                    rec.activated = True
                    rec.pending_mode = ""
                    rec.train_id = int(t_res["train_id"]) if t_res.get("train_id") is not None else None
                    activated_n += 1
                    entry = {
                        "id": tid,
                        "station_id": bay.id,
                        "wagons": bay.wagons,
                        "group": grp,
                        "activated": True,
                        "mode": mode,
                        "job": job_id,
                        "train": t_res,
                    }
                else:
                    try:
                        t_res = self.c.bridge.call("setup_train", setup_payload) or {}
                    except Exception:  # noqa: BLE001
                        t_res = {}
                    if t_res.get("ok"):
                        refuel_info = (
                            self._dispatch_character_refuel(front_pos, use_fuel) if cap.requires_walkable_corridor else None
                        )
                        rec.activated = True
                        rec.pending_mode = ""
                        rec.train_id = int(t_res["train_id"]) if t_res.get("train_id") is not None else None
                        activated_n += 1
                        entry = {
                            "id": tid,
                            "station_id": bay.id,
                            "wagons": bay.wagons,
                            "group": grp,
                            "activated": True,
                            "mode": mode,
                            "job": job_id,
                            "train": t_res,
                            **({"refuel": refuel_info} if refuel_info is not None else {}),
                        }
                    else:
                        rec.activated = False
                        rec.pending_mode = mode
                        pending_n += 1
                        register_deferred_hook(
                            getattr(self.c, "store", None),
                            self._surface_name(),
                            DeferredHook(
                                hook_id=f"rail_network:{tid}:spawn_train",
                                on="station_built",
                                action="spawn_train_and_schedule",
                                params={"train_id": tid, "kind": "network", "mode": mode},
                            ),
                        )
                        entry = {
                            "id": tid,
                            "station_id": bay.id,
                            "wagons": bay.wagons,
                            "group": grp,
                            "activated": False,
                            "pending_mode": mode,
                            "job": job_id,
                            "schedule": [l_stop, u_stop],
                            "interrupts": [i["name"] for i in interrupts],
                            "hint": "车厢建完后调用 activate_pending_trains 自动写时刻表、2.1 加油中断并切自动运行",
                        }

                self.state.trains[tid] = rec
                dispatched.append(entry)
        finally:
            if dispatched:
                self.save()

        return {
            "ok": True,
            "item": clean_item,
            "count": len(dispatched),
            "activated_count": activated_n,
            "pending_count": pending_n,
            "fuel_item": use_fuel,
            "fuel_threshold": eff_threshold,
            "refuel_interrupt_enabled": enable_refuel_interrupt,
            "trains": dispatched,
            **({"warnings": warnings} if warnings else {}),
        }

    def activate_pending_trains(self, build_mode: str | None = None) -> dict[str, Any]:
        """激活全部挂起等待车厢建成的共享池列车（ghost / character 延迟激活，含 2.1 自动加油中断）。"""
        self._ensure_loaded()
        activated: list[dict[str, Any]] = []
        pending: list[dict[str, Any]] = []
        changed = False

        for rec in self.state.trains.values():
            if rec.activated or not rec.train_pos or not rec.schedule:
                continue
            mode = build_mode or rec.pending_mode or self._resolve_mode(None)
            cap = host_capability(self.c, mode, self._surface_name())
            fuel_item = rec.fuel_item or self._default_fuel("auto")
            payload: dict[str, Any] = {
                "pos": [rec.train_pos[0], rec.train_pos[1]],
                "records": rec.schedule,
                "group": rec.group,
                "fuel_item": fuel_item,
                "fuel_count": DEFAULT_FUEL_COUNT,
                "insert_fuel": cap.can_spawn_rolling_stock_directly,
                "request_fuel": (not cap.can_spawn_rolling_stock_directly and not cap.requires_walkable_corridor),
                "auto": True,
                "surface": self._surface_name(),
            }
            if rec.interrupts:
                payload["interrupts"] = rec.interrupts

            try:
                res = self.c.bridge.call("setup_train", payload) or {}
            except Exception as ex:  # noqa: BLE001
                res = {"ok": False, "reason": str(ex)}

            if res.get("ok"):
                entry: dict[str, Any] = {
                    "id": rec.id,
                    "item": rec.item,
                    "group": rec.group,
                    "wagons": rec.wagons,
                    "mode": mode,
                    "fuel_item": fuel_item,
                    "train": res,
                }
                if cap.requires_walkable_corridor:
                    entry["refuel"] = self._dispatch_character_refuel(rec.train_pos, fuel_item)
                rec.activated = True
                rec.pending_mode = ""
                rec.train_id = int(res["train_id"]) if res.get("train_id") is not None else rec.train_id
                changed = True
                activated.append(entry)
            else:
                pending.append(
                    {
                        "id": rec.id,
                        "item": rec.item,
                        "group": rec.group,
                        "mode": mode,
                        "reason": res.get("reason") or "机车尚未建成或仍为虚影",
                    }
                )

        if changed:
            self.save()

        return {
            "ok": True,
            "activated": activated,
            "pending": pending,
            "activated_count": len(activated),
            "pending_count": len(pending),
        }

    # ------------------------------------------------------------------ 状态汇总（本地 + 实时 RPC）

    def status(self, *, low_fuel_threshold: int = DEFAULT_FUEL_THRESHOLD) -> dict[str, Any]:
        """汇总当前地表双轨铁路网状态：合并持久化站台/列车池数据与实时 `rail_network_summary` RPC。"""
        self._ensure_loaded()
        surf = self._surface_name()

        live_available = False
        live: dict[str, Any] = {}
        live_error: str | None = None
        try:
            resp = self.c.bridge.call(
                "rail_network_summary",
                {"surface": surf, "low_fuel_threshold": int(low_fuel_threshold)},
            )
            if isinstance(resp, dict):
                live = resp
                live_available = True
        except Exception as ex:  # noqa: BLE001
            live_error = str(ex)

        by_item: dict[str, dict[str, int]] = {}
        stations_out: list[dict[str, Any]] = []
        refuel_stations: list[dict[str, Any]] = []

        for st in self.state.stations.values():
            brief = {
                "id": st.id,
                "kind": st.kind,
                "name": st.name,
                "item": st.item,
                "at": list(st.at),
                "facing": st.facing,
                "wagons": st.wagons,
                "max_trains": st.max_trains,
                "train_capacity": st.train_capacity,
                "buffer_capacity": st.buffer_capacity,
                "fuel_item": st.fuel_item,
            }
            stations_out.append(brief)
            if st.kind == "refuel":
                refuel_stations.append(brief)
            elif st.item:
                slot = by_item.setdefault(
                    st.item,
                    {"load_stations": 0, "unload_stations": 0, "trains": 0, "active_trains": 0, "pending_trains": 0},
                )
                if st.kind == "load":
                    slot["load_stations"] += 1
                else:
                    slot["unload_stations"] += 1

        trains_out: list[dict[str, Any]] = []
        pending_out: list[dict[str, Any]] = []
        for tr in self.state.trains.values():
            slot = by_item.setdefault(
                tr.item,
                {"load_stations": 0, "unload_stations": 0, "trains": 0, "active_trains": 0, "pending_trains": 0},
            )
            slot["trains"] += 1
            if tr.activated:
                slot["active_trains"] += 1
            else:
                slot["pending_trains"] += 1
                pending_out.append(
                    {
                        "id": tr.id,
                        "item": tr.item,
                        "group": tr.group,
                        "mode": tr.pending_mode,
                        "pos": list(tr.train_pos) if tr.train_pos else None,
                    }
                )
            trains_out.append(
                {
                    "id": tr.id,
                    "item": tr.item,
                    "group": tr.group,
                    "wagons": tr.wagons,
                    "load_station": tr.load_station,
                    "unload_station": tr.unload_station,
                    "refuel_station": tr.refuel_station,
                    "train_id": tr.train_id,
                    "activated": tr.activated,
                    "pending_mode": tr.pending_mode,
                    "fuel_item": tr.fuel_item,
                    "has_refuel_interrupt": bool(tr.interrupts),
                }
            )

        store = getattr(self.c, "store", None)
        st_file = str(store.path_for(surf)) if store is not None else str(surf)
        return {
            "ok": True,
            "surface": surf,
            "state_file": st_file,
            "local": {
                "stations": stations_out,
                "trains": trains_out,
                "segments": len(self.state.segments),
                "by_item": by_item,
                "has_refuel_station": bool(refuel_stations),
                "refuel_stations": refuel_stations,
                "pending_activation": pending_out,
            },
            "live_available": live_available,
            "live": {
                "station_groups": lua_list(live.get("station_groups")),
                "stations_by_name": live.get("stations_by_name") if isinstance(live.get("stations_by_name"), dict) else {},
                "train_groups": live.get("train_groups") if isinstance(live.get("train_groups"), dict) else {},
                "low_fuel_alerts": lua_list(live.get("low_fuel_alerts")),
                "totals": live.get("totals") if isinstance(live.get("totals"), dict) else {},
            },
            **({"live_error": live_error} if live_error else {}),
        }

RailNetworkLogistics = RailNetworkManager
