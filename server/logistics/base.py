"""L6 跨领地物流层纯向下上下文、计划契约与 WorldStore 辅助（server/logistics/base.py）。

严格遵守 MIT 公理设计独立公理（$U_{6,8} = 0$、$U_{4,6} = 0$）：
- L6 绝不接收或持有 L8 `FactoryRuntime` / `ExecutionEngine` / `PlacementService` / `BusManager` 实例；
- L6 仅通过 `LogisticsContext` 向下依赖 L0（`Settings`/`BridgeLike`）、L1（`GameData`/`TechState`）、
  L2（`PerceptionEngine`/`CapabilityProfile`）、L3（`WorldStore`/`SpatialRegistry`/`ExternalPort`/`CorridorLease`/`AssetLedger`）
  与 L4 纯函数几何模块；
- 严禁读取 `slot_reserve` / `slot_height_reserve` / `lane_reserve` / `_running` 或反向调用 `_save()` / `commit_crossing()` / `control_agent()`。
"""

from __future__ import annotations

import heapq
import math
import time
from collections.abc import Iterable
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from server.core.config import Settings
from server.core.rcon_client import BridgeError
from server.core.utils import Box, BridgeLike, CommandError, Tile
from server.geometry.bus_layout import BusManager, BusState
from server.geometry.templates.base import E, Entity, N, OPPOSITE, S, W, add, make
from server.geometry.upgrade_math import retier
from server.perception.capability import CapabilityProfile, build_capability_profile
from server.perception.scanner import FREE, Grid, PerceptionEngine
from server.rules.gamedata import GameData, bundled
from server.rules.tech import TechState
from server.world import (
    AssetRecord,
    CorridorLease,
    DeferredHook,
    ExecUnit,
    ExternalPort,
    WorldSnapshot,
    WorldStore,
    WorldTransaction,
    entities_to_asset_records,
)


class LogisticsPlan(BaseModel):
    """L6 跨领地物流纯规划产出（含待执行 ExecUnit 与可原子提交至 L3 WorldStore 的租约/端口/资产补丁）。"""

    plan_id: str
    kind: Literal["mining", "fluid", "rail_direct", "rail_network", "robonet", "interplanetary"]
    units: list[ExecUnit] = Field(default_factory=list)
    corridors: list[CorridorLease] = Field(default_factory=list)
    connect_ports: dict[str, str] = Field(default_factory=dict)
    assets: list[AssetRecord] = Field(default_factory=list)
    hooks: list[DeferredHook] = Field(default_factory=list)
    district_data_updates: dict[str, dict[str, Any]] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    def to_world_transaction(self, *, description: str = "") -> WorldTransaction:
        return WorldTransaction(
            description=description or f"logistics_plan:{self.kind}:{self.plan_id}",
            lease_corridors=list(self.corridors),
            connect_ports=dict(self.connect_ports),
            upsert_assets=list(self.assets),
            upsert_hooks=list(self.hooks),
            district_data_updates=dict(self.district_data_updates),
        )


class LogisticsHost(Protocol):
    """L6 物流服务所需的最小纯向下依赖协议（仅限 L0–L3，零 L8 执行运行时回边）。"""

    s: Settings
    perception: PerceptionEngine
    store: WorldStore | None

    @property
    def bridge(self) -> BridgeLike: ...
    @property
    def data(self) -> GameData: ...
    @property
    def tech(self) -> TechState: ...
    @property
    def surface(self) -> str: ...
    @property
    def active_district_id(self) -> str: ...

    def snapshot(self, surface: str | None = None) -> WorldSnapshot | None: ...
    def scan_grid(self, x0: int, y0: int, x1: int, y1: int) -> Grid: ...
    def ensure_chunks(self, x0: int, y0: int, x1: int, y1: int) -> int: ...
    def s_margin(self) -> int: ...
    def capability_profile(self, surface: str | None = None, build_mode: Any = None) -> CapabilityProfile: ...
    def zones(self) -> tuple[list[tuple[float, float, float, float]], list[tuple[float, float, float, float]]]: ...
    def demolisher_boxes(
        self,
        center: tuple[float, float] | None = None,
        radius: float = 512.0,
    ) -> list[tuple[float, float, float, float]]: ...
    def to_specs(self, ents: list[Entity]) -> list[dict[str, Any]]: ...
    def wait_job(self, job: int, timeout_s: float = 30.0) -> dict[str, Any]: ...
    def pump_ok(self, g: Grid, t: Tile, d: int) -> bool: ...
    def pole_line(
        self,
        a: Tile,
        b: Tile,
        pole: str,
        *,
        avoid: set[Tile] | None = None,
        margin: int = 24,
        wire: float | None = None,
    ) -> list[Entity]: ...


def pump_tile_ok(g: Grid, t: Tile, d: int) -> bool:
    """2.1.24 抽水机放置规则：本格陆地，正前方及左右两格均为流体海。"""
    if g.at(t) not in FREE:
        return False
    f = add(t, d)
    side = E if d in (N, S) else S
    return all(g.at(x) in ("~", "L", "O", "D", "I", "W") for x in (f, add(f, side), add(f, OPPOSITE[side])))


def is_tile_in_boxes(t: Tile, boxes: list[tuple[float, float, float, float]]) -> bool:
    return any(l <= t[0] + 0.5 <= r and u <= t[1] + 0.5 <= b for l, u, r, b in boxes)


def box_from_entities(entities: list[Entity], pad: int = 0) -> Box | None:
    if not entities:
        return None
    x0 = min(e.x for e in entities) - pad
    y0 = min(e.y for e in entities) - pad
    x1 = max(e.x + e.w for e in entities) + pad
    y1 = max(e.y + e.h for e in entities) + pad
    return Box(x0=x0, y0=y0, x1=x1, y1=y1)


def _merge_tiles_to_boxes(tiles: set[Tile]) -> list[Box]:
    """将格子集合压缩为精确无额外留白的最小矩形条带列表，避免相邻外部走廊在 SpatialRegistry 中虚假重叠。"""
    if not tiles:
        return []
    by_row: dict[int, list[int]] = {}
    for x, y in tiles:
        by_row.setdefault(y, []).append(x)
    # 1. 每行合并连续水平区间 -> (x0, x1, y)
    runs_by_span: dict[tuple[int, int], list[int]] = {}
    for y in sorted(by_row):
        xs = sorted(by_row[y])
        start = prev = xs[0]
        for x in xs[1:]:
            if x == prev + 1:
                prev = x
            else:
                runs_by_span.setdefault((start, prev + 1), []).append(y)
                start = prev = x
        runs_by_span.setdefault((start, prev + 1), []).append(y)
    # 2. 将相同水平跨度的连续行纵向合并为矩形
    boxes: list[Box] = []
    for (x0, x1), ys in sorted(runs_by_span.items()):
        ys.sort()
        y_start = y_prev = ys[0]
        for y in ys[1:]:
            if y == y_prev + 1:
                y_prev = y
            else:
                boxes.append(Box(x0=x0, y0=y_start, x1=x1, y1=y_prev + 1))
                y_start = y_prev = y
        boxes.append(Box(x0=x0, y0=y_start, x1=x1, y1=y_prev + 1))
    return boxes


def build_corridor_lease(
    corridor_id: str,
    kind: Literal["rail_trunk", "belt_trunk", "pipe_trunk", "power_trunk"],
    entities: Iterable[Entity],
    snapshot: WorldSnapshot | None,
    *,
    metadata: dict[str, Any] | None = None,
) -> CorridorLease | None:
    """为 L6 外部干线（传送带/管线/铁路）构造严格满足 SpatialRegistry 零重叠不变式的 CorridorLease。

    仅登记落在不可穿越领地外、现有其他走廊外、且不触碰硬占用/[NO_AI]/玩家边距的精确外侧干线格，
    保证多条并行矿带/管线/铁轨的走廊租约严格互不干涉且可被 `SpatialRegistry.query_obstacles()` 精确感知。
    """
    raw_tiles: set[Tile] = {t for e in entities for t in e.tiles()}
    if not raw_tiles:
        return None
    if snapshot is not None:
        reg = snapshot.spatial_registry()
        margin = max(2, snapshot.spatial.human_margin)
        blocked_boxes: list[Box] = []
        for lease in snapshot.spatial.districts.values():
            if not lease.allow_internal_traversal:
                blocked_boxes.append(lease.bounds)
        for cid, cor in snapshot.spatial.corridors.items():
            if cid != corridor_id:
                blocked_boxes.extend(cor.boxes)
        blocked_boxes.extend(snapshot.spatial.hard_occupancy)
        blocked_boxes.extend(snapshot.spatial.no_ai_boxes)
        for hx, hy in reg._all_human_tiles():
            blocked_boxes.append(Box(x0=hx - margin, y0=hy - margin, x1=hx + margin + 1, y1=hy + margin + 1))
        if blocked_boxes:
            raw_tiles = {
                t for t in raw_tiles if not any(b.contains_tile(t) for b in blocked_boxes)
            }
    if not raw_tiles:
        return None
    boxes = _merge_tiles_to_boxes(raw_tiles)
    if not boxes:
        return None
    return CorridorLease(
        corridor_id=corridor_id,
        kind=kind,
        boxes=boxes,
        metadata=dict(metadata or {}),
    )


def match_district_ports(
    snapshot: WorldSnapshot | None,
    *,
    district_id: str | None,
    kind: Literal["belt", "fluid", "rail", "power", "roboport"],
    flow: Literal["in", "out", "bi"] = "in",
    resources: Iterable[str] = (),
    target: Tile | None = None,
) -> list[ExternalPort]:
    """通过 L3 SpatialRegistry 查询待接通的 ExternalPort，匹配当前物流线路接入的领地外缘端口。"""
    if snapshot is None:
        return []
    reg = snapshot.spatial_registry()
    res_set = {str(r) for r in resources if r}
    cands = reg.get_unconnected_ports(district_id=district_id, kind=kind, flow=flow)
    if not cands and district_id is not None:
        cands = reg.get_unconnected_ports(kind=kind, flow=flow)
    if not cands:
        return []

    matched: list[ExternalPort] = []
    for port in cands:
        p_items = set(port.metadata.get("items") or ()) | {port.resource}
        res_ok = (not res_set) or bool(res_set & p_items)
        if not res_ok:
            continue
        if target is None:
            matched.append(port)
        else:
            itile = port.metadata.get("internal_tile")
            ptile = port.metadata.get("port_tile")
            t_list = [int(target[0]), int(target[1])]
            if (
                port.tile == target
                or (isinstance(itile, (list, tuple)) and list(itile) == t_list)
                or (isinstance(ptile, (list, tuple)) and list(ptile) == t_list)
            ):
                matched.append(port)
                continue
            # 若 target 紧邻港口格或内口格（例如混合口拆分左右 1~2 格）也视为匹配
            ref = tuple(itile) if isinstance(itile, (list, tuple)) and len(itile) == 2 else port.tile
            if abs(int(ref[0]) - target[0]) + abs(int(ref[1]) - target[1]) <= 2:
                matched.append(port)
    return matched


class LogisticsContext:
    """L6 跨领地物流层纯向下上下文（只持有 L0 Settings、L2 PerceptionEngine、L3 WorldStore）。"""

    def __init__(
        self,
        settings: Settings,
        perception: PerceptionEngine,
        store: WorldStore | None,
        *,
        district_id: str | None = None,
        power_tiles: set[Tile] | None = None,
    ) -> None:
        self.s = settings
        self.perception = perception
        self.store = store
        self._district_id: str | None = district_id
        self._power_tiles: set[Tile] = power_tiles if power_tiles is not None else set()

    @property
    def bridge(self) -> BridgeLike:
        return self.perception.bridge

    @property
    def data(self) -> GameData:
        return self.perception.data

    @property
    def tech(self) -> TechState:
        return self.perception.tech

    @property
    def surface(self) -> str:
        return (self.s.surface or "nauvis").strip() or "nauvis"

    @property
    def active_district_id(self) -> str:
        if self._district_id:
            return self._district_id
        if self.store is not None:
            return self.store.snapshot(self.surface).active_district
        return "bus-main"

    def set_active_district(self, district_id: str | None) -> None:
        self._district_id = district_id

    @property
    def power_tiles(self) -> set[Tile]:
        return self._power_tiles

    def snapshot(self, surface: str | None = None) -> WorldSnapshot | None:
        if self.store is None:
            return None
        return self.store.snapshot(surface or self.surface)

    # ---- L2 感知与观测同步至 L3 WorldStore ----

    def sync_observed_human_tiles(self, tiles: Iterable[Tile]) -> None:
        if self.store is None:
            return
        tile_set = {(int(t[0]), int(t[1])) for t in tiles}
        if not tile_set:
            return
        snap = self.store.snapshot(self.surface)
        known = set(snap.spatial.human_tiles) | set(snap.assets.player_tiles)
        fresh = sorted(tile_set - known)
        if not fresh:
            return
        self.store.commit(
            WorldTransaction(
                description=f"observe_human_tiles:{len(fresh)}",
                add_human_tiles=fresh,
                record_player_tiles=fresh,
            ),
            surface=self.surface,
        )

    def sync_observed_no_ai(self, boxes: Iterable[tuple[float, float, float, float]]) -> None:
        if self.store is None:
            return
        new_boxes: list[Box] = []
        for l, u, r, b in boxes:
            bx0, by0 = int(math.floor(l)), int(math.floor(u))
            bx1, by1 = int(math.ceil(r)), int(math.ceil(b))
            if bx1 > bx0 and by1 > by0:
                new_boxes.append(Box(x0=bx0, y0=by0, x1=bx1, y1=by1))
        if not new_boxes:
            return
        snap = self.store.snapshot(self.surface)
        existing = list(snap.spatial.no_ai_boxes)
        existing_set = {b.as_tuple() for b in existing}
        added = [b for b in new_boxes if b.as_tuple() not in existing_set]
        if not added:
            return
        self.store.commit(
            WorldTransaction(
                description=f"observe_no_ai:{len(added)}",
                set_no_ai_boxes=existing + added,
            ),
            surface=self.surface,
        )

    def scan_grid(self, x0: int, y0: int, x1: int, y1: int) -> Grid:
        g = self.perception.scan_grid(x0, y0, x1, y1, surface=self.surface)
        humans = g.human_tiles()
        if humans:
            self.sync_observed_human_tiles(humans)
        return g

    def ensure_chunks(self, x0: int, y0: int, x1: int, y1: int) -> int:
        return self.perception.ensure_chunks(x0, y0, x1, y1, surface=self.surface)

    def s_margin(self) -> int:
        return self.perception.human_margin()

    def zones(self) -> tuple[list[tuple[float, float, float, float]], list[tuple[float, float, float, float]]]:
        z, no_ai = self.perception.zones(surface=self.surface)
        if no_ai:
            self.sync_observed_no_ai(no_ai)
        return z, no_ai

    def demolisher_boxes(
        self,
        center: tuple[float, float] | None = None,
        radius: float = 512.0,
    ) -> list[tuple[float, float, float, float]]:
        return self.perception.demolisher_boxes(surface=self.surface, center=center, radius=radius)

    def capability_profile(
        self,
        surface: str | None = None,
        build_mode: Any = None,
    ) -> CapabilityProfile:
        return self.perception.capability_profile(surface=surface or self.surface, build_mode=build_mode)

    # ---- L3 WorldStore 只读视图（绝不持有或修改 L8 BusManager）----

    def bus_state(self, district_id: str | None = None) -> BusState | None:
        snap = self.snapshot()
        if snap is None:
            return None
        did = district_id or self.active_district_id
        blob = snap.district_data.get(did)
        if not isinstance(blob, dict) or "bus_state" not in blob:
            return None
        return BusState.model_validate(blob["bus_state"])

    def bus_entities(self, district_id: str | None = None) -> list[Entity]:
        st = self.bus_state(district_id)
        if st is None:
            return []
        return BusManager(st, self.data).full_layout().entities

    def bus_poles(self, district_id: str | None = None) -> list[Tile]:
        st = self.bus_state(district_id)
        if st is None:
            return []
        out = [(p.x, p.y) for p in st.poles]
        for e in BusManager(st, self.data).full_layout().entities:
            if e.name in self.data.poles and e.tile not in out:
                out.append(e.tile)
        return out

    def tier_map(self, district_id: str | None = None) -> dict[str, str]:
        st = self.bus_state(district_id)
        return dict(st.tier_map) if st is not None else {}

    def district_keepout_boxes(
        self,
        *,
        include_active_interior_subzones: bool = True,
    ) -> list[tuple[int, int, int, int]]:
        """从 L3 SpatialRegistry 构建固定边界领地与走廊禁区（零 slot_reserve / lane_reserve 猜测）。"""
        snap = self.snapshot()
        if snap is None:
            return []
        did = self.active_district_id
        reg = snap.spatial_registry()
        # 其他领地、全部外部走廊、硬占用、[NO_AI] 与玩家安全框
        other_boxes = [
            b.as_tuple()
            for b in reg.query_obstacles(exclude_districts={did}, include_traversable=False)
        ]
        lease = snap.spatial.districts.get(did)
        if lease is None:
            return other_boxes
        if not include_active_interior_subzones or lease.kind != "bus":
            return [lease.bounds.as_tuple()] + other_boxes

        # 当前激活总线领地：严格以固定外包边界 lease.bounds 为唯一真值，划分车道带/西端入口/东侧预留槽位区，
        # 既保护未来车道与东侧预留槽位，又允许向已建模块的外部南侧/西侧进料口接驳
        b = lease.bounds
        st = self.bus_state(did)
        if st is None:
            return [b.as_tuple()] + other_boxes
        g = st.geom
        bm = BusManager(st, self.data)
        end = bm.next_slot_x()
        active_boxes: list[tuple[int, int, int, int]] = []
        # 1. 东侧未来槽位预留区（紧锁至固定东边界 b.x1 与固定南边界 b.y1）
        east_x1 = max(end + 1, b.x1)
        active_boxes.append((end, b.y0, east_x1, b.y1))
        # 2. 西端来料口区
        active_boxes.append((b.x0, b.y0, st.x0 + 1, g.B + 1))
        # 3. 已有段车道带与走廊（北沿锁至固定北边界 b.y0，彻底取代动态 lane_reserve）
        if end > st.x0:
            active_boxes.append((st.x0, b.y0, end, g.slot_y))
        return active_boxes + other_boxes

    def get_ports(
        self,
        *,
        district_id: str | None = None,
        kind: str | None = None,
        flow: str | None = None,
        resource: str | None = None,
    ) -> list[ExternalPort]:
        snap = self.snapshot()
        if snap is None:
            return []
        return snap.spatial_registry().get_ports(
            district_id=district_id, kind=kind, flow=flow, resource=resource
        )

    def get_unconnected_ports(
        self,
        *,
        district_id: str | None = None,
        kind: str | None = None,
        flow: str | None = None,
        resource: str | None = None,
    ) -> list[ExternalPort]:
        snap = self.snapshot()
        if snap is None:
            return []
        return snap.spatial_registry().get_unconnected_ports(
            district_id=district_id, kind=kind, flow=flow, resource=resource
        )

    # ---- 纯 L0 / L4 辅助 ----

    def to_specs(self, ents: list[Entity]) -> list[dict[str, Any]]:
        return [e.to_spec() for e in retier(ents, self.tier_map())]

    def wait_job(self, job: int, timeout_s: float = 30.0) -> dict[str, Any]:
        t0 = time.monotonic()
        st: dict[str, Any] = {}
        while time.monotonic() - t0 < timeout_s:
            try:
                st = self.bridge.call("job_status", {"id": job}) or {}
            except BridgeError as ex:
                if "找不到任务" in str(ex):
                    return {"state": "gone", "id": job}
                raise
            if st.get("state") != "running":
                break
            time.sleep(0.3)
        return st

    @staticmethod
    def pump_ok(g: Grid, t: Tile, d: int) -> bool:
        return pump_tile_ok(g, t, d)

    def dispatch_agent_command(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """直接经由 L0 BridgeLike 向游戏下发角色动作（绝不向上回调 L8 FactoryRuntime）。"""
        return self.bridge.call(
            "control_agent",
            {"id": self.s.agent_id, "action": action, "params": params or {}},
        ) or {}

    def pole_line(
        self,
        a: Tile,
        b: Tile,
        pole: str,
        *,
        avoid: set[Tile] | None = None,
        margin: int = 24,
        wire: float | None = None,
    ) -> list[Entity]:
        """从杆子 a 拉一串杆子到杆子 b（纯 L2 感知 + L3 SpatialRegistry + L4 几何 A*，零 L8 依赖）。"""
        eff_wire = min(self.data.poles[pole].wire_distance, wire or math.inf)
        reach = eff_wire - 0.3
        done = eff_wire - 0.5
        if math.dist(a, b) <= done:
            return []
        x0, x1 = min(a[0], b[0]) - margin, max(a[0], b[0]) + margin + 1
        y0, y1 = min(a[1], b[1]) - margin, max(a[1], b[1]) + margin + 1

        bus_keep: list[tuple[int, int, int, int]] = []
        st = self.bus_state()
        snap = self.snapshot()
        if st is not None:
            g0 = st.geom
            lease = snap.spatial.districts.get(self.active_district_id) if snap is not None else None
            b_x0 = lease.bounds.x0 if lease is not None else st.x0 - 12
            b_y0 = lease.bounds.y0 if lease is not None else g0.north_edge(len(st.lanes)) - 2
            b_x1 = lease.bounds.x1 if lease is not None else st.x0 + 228
            b_y1 = lease.bounds.y1 if lease is not None else g0.slot_y + 54
            end = BusManager(st, self.data).next_slot_x()
            bus_keep = [
                (end, b_y0, max(end + 1, b_x1), b_y1),
                (b_x0, b_y0, st.x0 + 1, g0.B + 1),
                (st.x0, b_y0, end, g0.B + 1),
            ]
            if (a[1] < g0.B <= b[1] or b[1] < g0.B <= a[1]) and st.x0 - 14 < x0:
                x0 = max(st.x0 - 18, min(a[0], b[0]) - 256)
        if snap is not None:
            # 起点/终点所在的领地不算障碍：从开荒区电站往外（或在开荒区内部）拉杆时，
            # 激活领地已切到 bus-main，整块 starter 领地若当障碍会把两端围死（2026-11-27 第 3 局：9 格也连不上）
            ex_d = {self.active_district_id}
            for did, lease in snap.spatial.districts.items():
                if lease.bounds.contains_tile(a) or lease.bounds.contains_tile(b):
                    ex_d.add(did)
            for ob in snap.spatial_registry().query_obstacles(
                exclude_districts=ex_d,
                include_traversable=False,
            ):
                bus_keep.append(ob.as_tuple())

        g = self.scan_grid(x0, y0, x1, y1)
        blocked = g.blocked_tiles(self.s_margin()) | (avoid or set())
        _, no_ai = self.zones()
        if no_ai:
            for t in ((x, y) for x in range(x0, x1) for y in range(y0, y1)):
                if is_tile_in_boxes(t, no_ai):
                    blocked.add(t)
        for kx0, ky0, kx1, ky1 in bus_keep:
            cx0, cy0 = max(x0, kx0), max(y0, ky0)
            cx1, cy1 = min(x1, kx1), min(y1, ky1)
            if cx0 < cx1 and cy0 < cy1:
                blocked.update((x, y) for x in range(cx0, cx1) for y in range(cy0, cy1))
        blocked.discard(a)
        blocked.discard(b)
        for e in self.bus_entities():
            blocked.update(e.tiles())

        r = int(math.floor(reach))
        offs = [
            (dx, dy)
            for dx in range(-r, r + 1)
            for dy in range(-r, r + 1)
            if (dx, dy) != (0, 0) and math.hypot(dx, dy) <= reach
        ]
        offs.sort(key=lambda o: -math.hypot(*o))

        def h(t: Tile) -> int:
            return max(0, math.ceil((math.dist(t, b) - done) / reach))

        best: dict[Tile, int] = {a: 0}
        prev: dict[Tile, Tile] = {}
        heap: list[tuple[int, float, int, Tile]] = [(h(a), math.dist(a, b), 0, a)]
        end_t: Tile | None = None
        while heap:
            _, _, n, t = heapq.heappop(heap)
            if n > best.get(t, 1 << 30):
                continue
            if t != a and math.dist(t, b) <= done:
                end_t = t
                break
            for dx, dy in offs:
                q = (t[0] + dx, t[1] + dy)
                if not (x0 <= q[0] < x1 and y0 <= q[1] < y1) or q in blocked or n + 1 >= best.get(q, 1 << 30):
                    continue
                best[q] = n + 1
                prev[q] = t
                heapq.heappush(heap, (n + 1 + h(q), math.dist(q, b), n + 1, q))
        if end_t is None:
            raise CommandError(f"电线杆从 {a} 连不到 {b}（外扩 {margin} 格内没有能落杆的路线，可能隔着水或建筑）")
        out: list[Entity] = []
        t_cur = end_t
        while t_cur != a:
            out.append(make(self.data, pole, t_cur[0], t_cur[1], N, role="power"))
            t_cur = prev[t_cur]
        return out[::-1]

    def with_district(self, district_id: str) -> LogisticsContext:
        """返回绑定到指定领地 ID 的轻量纯向下视图（不修改调用方 active_district_id）。"""
        if district_id == self._district_id:
            return self
        return LogisticsContext(
            self.s,
            self.perception,
            self.store,
            district_id=district_id,
            power_tiles=self._power_tiles,
        )

    def commit_logistics_artifacts(
        self,
        *,
        description: str,
        district_id: str | None = None,
        corridor_id: str | None = None,
        corridor_kind: Literal["rail_trunk", "belt_trunk", "pipe_trunk", "power_trunk"] | None = None,
        corridor_entities: Iterable[Entity] = (),
        port_kind: Literal["belt", "fluid", "rail", "power", "roboport"] | None = None,
        port_resources: Iterable[str] = (),
        port_target: Tile | None = None,
        connector_id: str = "",
        built_entities: Iterable[Entity] = (),
        module_id: str = "",
        hooks: list[DeferredHook] | None = None,
        district_data_updates: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """将 L6 产出的走廊租约、ExternalPort 接通、AI AssetRecord 与完工钩子一次性原子提交至 L3 WorldStore。"""
        if self.store is None:
            return {"corridor": None, "connected_ports": [], "assets": 0}
        snap = self.store.snapshot(self.surface)
        did = district_id or self.active_district_id

        corridors: list[CorridorLease] = []
        if corridor_id and corridor_kind is not None:
            cor = build_corridor_lease(
                corridor_id,
                corridor_kind,
                corridor_entities,
                snap,
                metadata={"district_id": did, "connector_id": connector_id or corridor_id},
            )
            if cor is not None:
                corridors.append(cor)

        connect_ports: dict[str, str] = {}
        if port_kind is not None and connector_id:
            for p in match_district_ports(
                snap,
                district_id=did,
                kind=port_kind,
                flow="in",
                resources=port_resources,
                target=port_target,
            ):
                connect_ports[p.port_id] = connector_id

        assets = entities_to_asset_records(
            built_entities,
            owner="ai",
            district_id=did,
            module_id=module_id or connector_id,
        )

        if not (corridors or connect_ports or assets or hooks or district_data_updates):
            return {"corridor": None, "connected_ports": [], "assets": 0}

        self.store.commit(
            WorldTransaction(
                description=description,
                lease_corridors=corridors,
                connect_ports=connect_ports,
                upsert_assets=assets,
                upsert_hooks=list(hooks or []),
                district_data_updates=dict(district_data_updates or {}),
            ),
            surface=self.surface,
        )
        return {
            "corridor": corridors[0].corridor_id if corridors else None,
            "connected_ports": sorted(connect_ports),
            "assets": len(assets),
        }


class _NullBridge:
    def call(self, cmd: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        return {}


def ensure_logistics_context(ctx_or_stub: Any) -> LogisticsContext:
    """将输入统一归一化为纯向下 `LogisticsContext`（严禁在 L6 内部持有任何 L8 运行时实例）。"""
    if isinstance(ctx_or_stub, LogisticsContext):
        return ctx_or_stub
    lctx = getattr(ctx_or_stub, "logistics_ctx", None)
    if isinstance(lctx, LogisticsContext):
        return lctx
    # 轻量测试桩兼容（如 SimpleNamespace(s=..., data=..., tech=..., bridge=...)）
    s = getattr(ctx_or_stub, "s", None)
    if not isinstance(s, Settings):
        surf = str(getattr(s, "surface", "nauvis") or "nauvis")
        s = Settings(surface=surf)
    perc = getattr(ctx_or_stub, "perception", None)
    if not isinstance(perc, PerceptionEngine):
        bridge = getattr(ctx_or_stub, "bridge", None) or _NullBridge()
        data = getattr(ctx_or_stub, "data", None) or bundled()
        tech = getattr(ctx_or_stub, "tech", None) or TechState.everything()
        perc = PerceptionEngine(s, bridge, data=data, tech=tech)
    store = getattr(ctx_or_stub, "store", None)
    if not isinstance(store, WorldStore):
        store = None
    did = getattr(ctx_or_stub, "active_district_id", None)
    return LogisticsContext(s, perc, store, district_id=did if isinstance(did, str) else None)


def host_capability(host: Any, build_mode: str | None = None, surface: str | None = None) -> CapabilityProfile:
    """统一通过 L2 CapabilityProfile 解析执行能力，彻底消除 L6 中对 build_mode 字面量的直接判断。"""
    ctx = ensure_logistics_context(host)
    surf = (surface or ctx.surface).strip() or ctx.surface
    return ctx.capability_profile(surface=surf, build_mode=build_mode)


def spatial_keepout_boxes(
    store: WorldStore | None,
    surface: str,
    *,
    exclude_districts: set[str] | None = None,
) -> list[tuple[int, int, int, int]]:
    """只读 L3 `SpatialRegistry` 获取全部领地固定边界与走廊禁区（绝不窥探总线内部槽位/车道细节）。"""
    if store is None:
        return []
    snap = store.snapshot(surface)
    boxes = snap.spatial_registry().query_obstacles(
        exclude_districts=exclude_districts,
        include_traversable=False,
    )
    return [b.as_tuple() for b in boxes]


def read_store_blob(store: WorldStore | None, surface: str, key: str) -> dict[str, Any]:
    if store is None:
        return {}
    snap = store.snapshot(surface)
    val = snap.district_data.get(key)
    return dict(val) if isinstance(val, dict) else {}


def write_store_blob(
    store: WorldStore | None,
    surface: str,
    key: str,
    payload: dict[str, Any],
    *,
    description: str = "",
) -> None:
    if store is None:
        return
    store.commit(
        WorldTransaction(
            description=description or f"logistics:{key}",
            district_data_updates={key: payload},
        ),
        surface=surface,
    )


def register_deferred_hook(
    store: WorldStore | None,
    surface: str,
    hook: DeferredHook,
) -> None:
    """将 L6 产出的声明式完工钩子直接登记进 WorldSnapshot.hooks 单一事实源，由 L8 ExecutionEngine 自动闭环。"""
    if store is None:
        return
    store.commit(
        WorldTransaction(
            description=f"hook:{hook.hook_id}",
            upsert_hooks=[hook],
        ),
        surface=surface,
    )
