"""L5 固定边界总线领地编译器（BusDistrictCompiler）。

彻底终结旧架构中「总线无限东延 + 外部矿带事后打孔 + 散落 base_state.json」的耦合：
- 每个总线工业区在创建时向 L3 `WorldStore`（`SpatialRegistry`）一次性申请固定矩形 `DistrictLease(kind="bus", bounds=Box(...))`；
- 默认固定尺寸 `240 × 96`（北留车道与走廊带、南留槽位带），所有内部模块严禁越界；
- 领地将外部输入/输出口导出为标准 `ExternalPort`，L6 外部物流只读 `SpatialRegistry` 与 `ExternalPort`，完全不感知总线内部；
- 当当前总线领地将满时，自动向 `SpatialRegistry` 申请第二块不重叠领地（如 `bus-2`），实现多领地横向扩展。
"""

from __future__ import annotations

from typing import Any

from server.core.utils import Box, CommandError
from server.geometry.bus_layout import BusManager, BusState
from server.geometry.templates.base import E, N, S, W
from server.rules.gamedata import GameData
from server.rules.surface_ctx import DEFAULT_BUS_ID, sanitize_bus_id
from server.world import DistrictLease, ExternalPort, WorldStore, WorldTransaction

DEFAULT_BUS_WIDTH = 240
DEFAULT_BUS_HEIGHT = 96
DEFAULT_BUS_NORTH_PAD = 36

_DIR_MAP = {N: "N", E: "E", S: "S", W: "W"}


def bus_district_id(bus_id: str = DEFAULT_BUS_ID) -> str:
    """将用户友好的总线 ID（如 'main' / 'east_chips'）归一化为标准领地 ID。"""
    bid = sanitize_bus_id(bus_id)
    if bid.startswith("bus-"):
        return bid
    return f"bus-{bid}"


def bus_bounds_for_origin(
    origin_x: int,
    origin_y: int,
    *,
    width: int = DEFAULT_BUS_WIDTH,
    height: int = DEFAULT_BUS_HEIGHT,
    north_pad: int = DEFAULT_BUS_NORTH_PAD,
) -> Box:
    """给定总线原点 (x0, B) 计算固定边界领地外包框 [x0 - 12, x0 + width) × [B - north_pad, B + height - north_pad)。"""
    x0 = int(origin_x) - 12
    y0 = int(origin_y) - north_pad
    return Box(x0=x0, y0=y0, x1=x0 + max(160, width), y1=y0 + max(80, height))


def _clamp_edge_tile(bounds: Box, tx: int, ty: int, edge: str) -> tuple[int, int]:
    """将端口坐标严格投影至领地外包框 `bounds` 外侧紧邻格，满足 SpatialRegistry 外缘不变式。"""
    cx = max(bounds.x0, min(bounds.x1 - 1, tx))
    cy = max(bounds.y0, min(bounds.y1 - 1, ty))
    if edge == "W":
        return (bounds.x0 - 1, cy)
    if edge == "E":
        return (bounds.x1, cy)
    if edge == "S":
        return (cx, bounds.y1)
    return (cx, bounds.y0 - 1)


def extract_external_ports(district_id: str, bm: BusManager, bounds: Box) -> list[ExternalPort]:
    """从 BusState 提取全部尚未接通或对外声明的外部口，投影为位于领地外缘的标准 `ExternalPort`。"""
    ports: list[ExternalPort] = []
    seen_ids: set[str] = set()
    st = bm.state

    def _push(port: ExternalPort) -> None:
        if port.port_id not in seen_ids:
            seen_ids.add(port.port_id)
            ports.append(port)

    # 1. 西端外部来料车道
    for ln in st.lanes:
        if ln.from_west:
            y = st.geom.lane_row(ln.index)
            _push(
                ExternalPort(
                    port_id=f"dist:{district_id}:west:in:{ln.item}:{ln.index}",
                    district_id=district_id,
                    kind="belt",
                    direction="E",
                    flow="in",
                    resource=ln.item,
                    rate=float(ln.supply or 15.0),
                    tile=_clamp_edge_tile(bounds, bounds.x0 - 1, y, "W"),
                    edge="W",
                    metadata={
                        "lane_index": ln.index,
                        "from_west": True,
                        "internal_tile": [st.x0 - 1, y],
                    },
                )
            )
    # 2. 模块外部口（矿石/煤/流体等）
    for mod in st.modules + st.detached:
        ext_names = set(mod.external)
        for idx, pt in enumerate(mod.ports):
            if not pt.external and pt.name not in ext_names:
                continue
            d_str = _DIR_MAP.get(pt.d, "N")
            res = pt.items[0] if pt.items else "unknown"
            kind = "fluid" if bm.data.is_fluid(res) else "belt"
            tx, ty = int(pt.x), int(pt.y)
            ox, oy = pt.outside()
            edge = "S" if ty >= st.B else "N"
            _push(
                ExternalPort(
                    port_id=f"dist:{district_id}:{mod.id}:{pt.name}:{idx}",
                    district_id=district_id,
                    kind=kind,  # type: ignore[arg-type]
                    direction=d_str,  # type: ignore[arg-type]
                    flow="in" if pt.kind == "in" else "out",
                    resource=res,
                    rate=float(pt.rate or 0.0),
                    tile=_clamp_edge_tile(bounds, tx, ty, edge),
                    edge=edge,  # type: ignore[arg-type]
                    metadata={
                        "module_id": mod.id,
                        "port_name": pt.name,
                        "items": list(pt.items),
                        "internal_tile": [ox, oy],
                        "port_tile": [tx, ty],
                    },
                )
            )
    # 3. 电网主干接驳口
    if st.poles:
        p0 = st.poles[0]
        _push(
            ExternalPort(
                port_id=f"dist:{district_id}:power:main",
                district_id=district_id,
                kind="power",
                direction="N",
                flow="bi",
                resource="power",
                rate=0.0,
                tile=_clamp_edge_tile(bounds, int(p0.x), int(p0.y), "N"),
                edge="N",
                metadata={"internal_tile": [int(p0.x), int(p0.y)]},
            )
        )
    return ports


def find_bounds_overflow(bounds: Box, bm: BusManager) -> list[dict[str, Any]]:
    """检查总线槽位模块是否超出固定领地边界 `bounds`，返回所有越界模块的结构化清单。"""
    overflow: list[dict[str, Any]] = []
    for mod in bm.state.modules:
        if (
            mod.x < bounds.x0
            or mod.x + mod.width > bounds.x1
            or mod.y < bounds.y0
            or mod.y + mod.height > bounds.y1
        ):
            overflow.append({
                "module_id": mod.id,
                "box": [mod.x, mod.y, mod.x + mod.width, mod.y + mod.height],
                "bounds": list(bounds.as_tuple()),
            })
    return overflow


class BusDistrictCompiler:
    """以 WorldStore 为单一事实源的固定边界总线领地管理器。"""

    def __init__(self, store: WorldStore, data: GameData) -> None:
        self.store = store
        self.data = data

    def load_bus(self, surface: str, district_id: str | None = None) -> BusManager | None:
        snap = self.store.snapshot(surface)
        did = district_id or snap.active_district
        blob = snap.district_data.get(did)
        if not blob or "bus_state" not in blob:
            return None
        st = BusState.model_validate(blob["bus_state"])
        return BusManager(st, self.data)

    def check_bounds(self, surface: str, district_id: str, bm: BusManager) -> tuple[Box, list[dict[str, Any]]]:
        """返回指定总线领地的固定边界与当前越界槽位模块列表（纯只读检查，不写盘）。"""
        snap = self.store.snapshot(surface)
        existing_lease = snap.spatial.districts.get(district_id)
        bounds = (
            existing_lease.bounds
            if existing_lease is not None
            else bus_bounds_for_origin(bm.state.x0, bm.state.B)
        )
        return bounds, find_bounds_overflow(bounds, bm)

    def prepare_bus_commit(
        self,
        surface: str,
        district_id: str,
        bm: BusManager,
        *,
        strict_bounds: bool = True,
        bus_id: str | None = None,
    ) -> tuple[DistrictLease, dict[str, Any], list[dict[str, Any]]]:
        """构建总线领地租约、外缘端口与持久化数据块，并统一执行固定边界校验。

        - `strict_bounds=True`：任意内部槽位模块越出固定领地边界即抛 `CommandError`；
        - `strict_bounds=False`：保持固定领地边界不被非法扩张，同时在 `lease.metadata` 中显式标记
          `bounds_overflow=True` 与 `overflow_modules`，供上层运行时告警或引导开辟新领地。
        """
        snap = self.store.snapshot(surface)
        existing_lease = snap.spatial.districts.get(district_id)
        bounds = (
            existing_lease.bounds
            if existing_lease is not None
            else bus_bounds_for_origin(bm.state.x0, bm.state.B)
        )
        overflow = find_bounds_overflow(bounds, bm)
        if strict_bounds and overflow:
            first = overflow[0]
            bx0, by0, bx1, by1 = first["box"]
            raise CommandError(
                f"模块 {first['module_id']} ({bx0},{by0})..({bx1},{by1}) "
                f"超出总线领地 {district_id} 固定边界 {bounds.as_tuple()}，"
                "请调用 allocate_overflow_district() 开辟新领地"
            )
        ports = extract_external_ports(district_id, bm, bounds)
        prev_conn = {p.port_id: p.connected_by for p in (existing_lease.ports if existing_lease else []) if p.connected_by}
        for p in ports:
            if p.port_id in prev_conn:
                p.connected_by = prev_conn[p.port_id]
        eff_bus_id = (
            sanitize_bus_id(bus_id)
            if bus_id
            else str(
                (existing_lease.metadata if existing_lease else {}).get("bus_id")
                or (district_id[4:] if district_id.startswith("bus-") else district_id)
            )
        )
        meta: dict[str, Any] = {
            "bus_id": eff_bus_id,
            "origin": [bm.state.x0, bm.state.B],
            "belt": bm.state.belt_now,
            "lanes": len(bm.state.lanes),
        }
        if overflow:
            meta["bounds_overflow"] = True
            meta["overflow_modules"] = overflow
            meta["overflow_hint"] = (
                f"总线领地 {district_id} 有 {len(overflow)} 个模块超出固定边界 {list(bounds.as_tuple())}，"
                "请调用 allocate_overflow_district() 或 world_context(action='create_district') 开辟新领地"
            )
        lease = DistrictLease(
            district_id=district_id,
            kind="bus",
            bounds=bounds,
            ports=ports,
            allow_internal_traversal=False,
            metadata=meta,
        )
        blob = dict(snap.district_data.get(district_id) or {})
        blob["bus_state"] = bm.state.model_dump(mode="json")
        return lease, blob, overflow

    def save_bus(
        self,
        surface: str,
        district_id: str,
        bm: BusManager,
        *,
        description: str = "update_bus",
        strict_bounds: bool = True,
    ) -> DistrictLease:
        lease, blob, _ = self.prepare_bus_commit(
            surface,
            district_id,
            bm,
            strict_bounds=strict_bounds,
        )
        self.store.commit(
            WorldTransaction(
                description=description,
                lease_districts=[lease],
                district_data_updates={district_id: blob},
            ),
            surface=surface,
        )
        return lease

    def create_bus_district(
        self,
        surface: str,
        bus_id: str,
        origin_x: int,
        origin_y: int,
        *,
        initial_lanes: list[str] | None = None,
        belt: str = "transport-belt",
        pole: str = "small-electric-pole",
        width: int = DEFAULT_BUS_WIDTH,
        height: int = DEFAULT_BUS_HEIGHT,
        activate: bool = True,
    ) -> dict[str, Any]:
        did = bus_district_id(bus_id)
        snap = self.store.snapshot(surface)
        if did in snap.spatial.districts:
            raise CommandError(f"表面 {surface} 上已存在领地 {did}，请切换或更换名称")
        bounds = bus_bounds_for_origin(origin_x, origin_y, width=width, height=height)
        bm = BusManager.create(
            int(origin_x),
            int(origin_y),
            initial_lanes or [],
            belt=belt,
            pole=pole,
            data=self.data,
            trim_shared=True,
        )
        ports = extract_external_ports(did, bm, bounds)
        lease = DistrictLease(
            district_id=did,
            kind="bus",
            bounds=bounds,
            ports=ports,
            allow_internal_traversal=False,
            metadata={
                "bus_id": sanitize_bus_id(bus_id),
                "origin": [bm.state.x0, bm.state.B],
                "belt": belt,
                "lanes": len(bm.state.lanes),
            },
        )
        tx = WorldTransaction(
            description=f"create_bus_district:{did}",
            lease_districts=[lease],
            set_active_district=did if activate else None,
            district_data_updates={did: {"bus_state": bm.state.model_dump(mode="json")}},
        )
        self.store.commit(tx, surface=surface)
        g = bm.state.geom
        return {
            "district_id": did,
            "bus_id": sanitize_bus_id(bus_id),
            "surface": surface,
            "origin": [bm.state.x0, bm.state.B],
            "bounds": list(bounds.as_tuple()),
            "belt": belt,
            "lanes": list(initial_lanes or []),
            "slot_y": g.slot_y,
            "north_edge": g.north_edge(max(1, len(bm.state.lanes))),
            "ports": len(ports),
        }

    def fits_in_district(self, surface: str, district_id: str, extra_width: int) -> bool:
        """检查当前固定边界总线领地是否还能容纳宽度为 extra_width 的新槽位模块。"""
        snap = self.store.snapshot(surface)
        lease = snap.spatial.districts.get(district_id)
        bm = self.load_bus(surface, district_id)
        if lease is None or bm is None:
            return True
        next_x = bm.next_slot_x()
        return next_x + extra_width <= lease.bounds.x1 - 4

    def allocate_overflow_district(
        self,
        surface: str,
        *,
        initial_lanes: list[str] | None = None,
        origin_x: int | None = None,
        origin_y: int | None = None,
        belt: str = "transport-belt",
        pole: str = "small-electric-pole",
        width: int = DEFAULT_BUS_WIDTH,
        height: int = DEFAULT_BUS_HEIGHT,
    ) -> dict[str, Any]:
        """当前总线领地已满时，自动向 SpatialRegistry 申请下一块不重叠固定矩形领地（如 bus-2）。"""
        snap = self.store.snapshot(surface)
        n = 2
        while f"bus-{n}" in snap.spatial.districts:
            n += 1
        if origin_x is not None and origin_y is not None:
            ox, oy = int(origin_x), int(origin_y)
        else:
            anchor = (0, 0)
            cur = snap.spatial.districts.get(snap.active_district)
            if cur is not None:
                anchor = (cur.bounds.x1 + 24, cur.bounds.y0)
            free_box = snap.spatial_registry().find_free_box(width, height, anchor=anchor, step=32)
            if free_box is None:
                raise CommandError(f"表面 {surface} 上找不到可容纳新总线领地 ({width}×{height}) 的空闲矩形区域")
            ox = free_box.x0 + 12
            oy = free_box.y0 + DEFAULT_BUS_NORTH_PAD
        return self.create_bus_district(
            surface,
            f"bus-{n}",
            ox,
            oy,
            initial_lanes=initial_lanes,
            belt=belt,
            pole=pole,
            width=width,
            height=height,
            activate=True,
        )

    def switch_district(self, surface: str, district_id: str) -> dict[str, Any]:
        raw_id = (district_id or "").strip()
        snap = self.store.snapshot(surface)
        if raw_id in snap.spatial.districts:
            did = raw_id
        elif raw_id.lower() == "main":
            did = "bus-main"
        else:
            cand = bus_district_id(raw_id)
            did = cand if cand in snap.spatial.districts or cand == "bus-main" else raw_id
        if did not in snap.spatial.districts and did != "bus-main":
            raise CommandError(f"表面 {surface} 上不存在领地 {did}")
        prev = snap.active_district
        self.store.commit(WorldTransaction(description=f"switch_district:{did}", set_active_district=did), surface=surface)
        bm = self.load_bus(surface, did)
        return {
            "surface": surface,
            "district_id": did,
            "previous": prev,
            "has_bus": bm is not None,
            "origin": [bm.state.x0, bm.state.B] if bm is not None else None,
            "lanes": len(bm.state.lanes) if bm is not None else 0,
            "modules": len(bm.state.modules) if bm is not None else 0,
        }

    def list_districts(self, surface: str) -> dict[str, Any]:
        snap = self.store.snapshot(surface)
        rows: list[dict[str, Any]] = []
        for did, lease in sorted(snap.spatial.districts.items()):
            bm = self.load_bus(surface, did) if lease.kind == "bus" else None
            row: dict[str, Any] = {
                "district_id": did,
                "kind": lease.kind,
                "active": did == snap.active_district,
                "bounds": list(lease.bounds.as_tuple()),
                "bounds_overflow": bool(lease.metadata.get("bounds_overflow", False)),
                "ports": len(lease.ports),
                "unconnected_ports": sum(1 for p in lease.ports if not p.connected_by),
                "origin": [bm.state.x0, bm.state.B] if bm is not None else None,
                "lanes": len(bm.state.lanes) if bm is not None else 0,
                "modules": (len(bm.state.modules) + len(bm.state.detached)) if bm is not None else 0,
                "belt": bm.state.belt_now if bm is not None else None,
            }
            if lease.metadata.get("overflow_modules"):
                row["overflow_modules"] = lease.metadata["overflow_modules"]
            rows.append(row)
        return {"surface": surface, "active": snap.active_district, "districts": rows}
