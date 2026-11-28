"""L7 运维与演进层纯向下上下文（OperationsContext）：零 L8 逆向注入，仅消费 L0–L6 接口与不可变快照。"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from typing import Any

from server.core.config import Settings
from server.core.utils import BridgeLike
from server.geometry.bus_layout import BusManager, BusState
from server.geometry.templates.base import OPPOSITE, Entity, Tile, add
from server.logistics.base import LogisticsContext, ensure_logistics_context
from server.logistics.fluid import FluidLogistics
from server.logistics.mining import MiningLogistics
from server.logistics.rail_direct import DirectRailLogistics
from server.perception import CapabilityProfile, Grid, PerceptionEngine
from server.rules.gamedata import GameData
from server.rules.tech import TechState
from server.world import (
    WorldSnapshot,
    WorldStore,
    WorldTransaction,
    entities_to_asset_records,
)

log = logging.getLogger("fai.operations")

DEFAULT_DETACHED_KINDS: frozenset[str] = frozenset({"refinery", "nuclear"})


class OperationsContext:
    """L7 运维/防御/地形/演进纯向下上下文。

    约束（公理一）：
    - 仅持有 L6 `LogisticsContext` / 物流服务实例与可选的只读 `BusState` 值快照；
    - 严禁持有 L8 `FactoryRuntime` 或 `BusManager` 可变句柄；
    - 所有地图观测与资产落盘均经由 L2 `PerceptionEngine` 与 L3 `WorldStore` 单一事实源。
    """

    def __init__(
        self,
        logistics: LogisticsContext,
        *,
        supplier: MiningLogistics | None = None,
        fluids: FluidLogistics | None = None,
        rail: DirectRailLogistics | None = None,
        bus_state: BusState | None = None,
        detached_kinds: Iterable[str] | None = None,
        ensure_chunks_fn: Callable[[int, int, int, int], Any] | None = None,
    ) -> None:
        self.logistics = logistics
        self._supplier = supplier
        self._fluids = fluids
        self._rail = rail
        self._bus_state: BusState | None = bus_state.model_copy(deep=True) if bus_state is not None else None
        self.detached_kinds: frozenset[str] = (
            frozenset(detached_kinds) if detached_kinds is not None else DEFAULT_DETACHED_KINDS
        )
        self._ensure_chunks_fn = ensure_chunks_fn

    @property
    def s(self) -> Settings:
        return self.logistics.s

    @property
    def perception(self) -> PerceptionEngine:
        return self.logistics.perception

    @property
    def store(self) -> WorldStore | None:
        return self.logistics.store

    @property
    def bridge(self) -> BridgeLike:
        return self.logistics.bridge

    @property
    def data(self) -> GameData:
        return self.logistics.data

    @property
    def tech(self) -> TechState:
        return self.logistics.tech

    @property
    def surface(self) -> str:
        return self.logistics.surface

    @property
    def active_district_id(self) -> str:
        return self.logistics.active_district_id

    @property
    def supplier(self) -> MiningLogistics:
        if self._supplier is None:
            self._supplier = MiningLogistics(self.logistics)
        return self._supplier

    @property
    def fluids(self) -> FluidLogistics:
        if self._fluids is None:
            self._fluids = FluidLogistics(self.logistics, self.supplier)
        return self._fluids

    @property
    def rail(self) -> DirectRailLogistics:
        if self._rail is None:
            self._rail = DirectRailLogistics(self.logistics, supplier=self.supplier, fluids=self.fluids)
        return self._rail

    def snapshot(self, surface: str | None = None) -> WorldSnapshot | None:
        return self.logistics.snapshot(surface)

    def bus_state(self, district_id: str | None = None) -> BusState | None:
        if self._bus_state is not None and district_id in (None, self.active_district_id):
            return self._bus_state
        return self.logistics.bus_state(district_id)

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

    def world_entities(self, bus_state: BusState | None = None) -> list[Entity]:
        out = list(self.supplier.built_entities())
        st = bus_state or self.bus_state()
        if st is not None:
            out += BusManager(st, self.data).full_layout().entities
        return out

    def port_reserve(self, bus_state: BusState | None = None) -> set[Tile]:
        st = bus_state or self.bus_state()
        out: set[Tile] = set()
        if st is not None:
            for m in st.modules + st.detached:
                for p in m.ports:
                    if p.name in m.external and p.items and self.data.is_fluid(p.items[0]):
                        o = p.outside()
                        out |= {o, (2 * o[0] - p.x, 2 * o[1] - p.y)}
        for r in self.supplier.recs.values():
            for mn in r.mines:
                fp = mn.get("fluid_port")
                if isinstance(fp, dict) and fp.get("at"):
                    o = (int(fp["at"][0]), int(fp["at"][1]))
                    out |= {o, add(o, OPPOSITE[int(fp.get("d", 0))])}
        return out

    def district_keepout_boxes(self, district_id: str | None = None) -> list[tuple[int, int, int, int]]:
        """只读 L3 SpatialRegistry 获取当前固定边界领地的禁区框（绝不读取 L8 slot_reserve）。"""
        did = district_id or self.active_district_id
        snap = self.snapshot()
        st = self.bus_state(did)
        out: list[tuple[int, int, int, int]] = []
        if snap is not None:
            lease = snap.spatial.districts.get(did)
            if lease is not None:
                b = lease.bounds
                if lease.kind == "bus" and st is not None:
                    g = st.geom
                    end = min(st.end_x, BusManager(st, self.data).next_slot_x())
                    out.append((b.x0, b.y0, max(b.x1, end + 1), g.slot_y))
                    out.append((end, b.y0, max(b.x1, end + 1), b.y1))
                else:
                    out.append(b.as_tuple())
            for other_id, other in snap.spatial.districts.items():
                if other_id != did and not other.allow_internal_traversal:
                    out.append(other.bounds.as_tuple())
            return out
        if st is not None:
            g = st.geom
            top = g.north_edge(len(st.lanes)) - 12
            out.append((st.x0 - 2, top, st.end_x + 240, g.slot_y))
            out.append((st.end_x, top, st.end_x + 240, g.slot_y + 40))
        return out

    def scan_grid(self, x0: int, y0: int, x1: int, y1: int) -> Grid:
        return self.logistics.scan_grid(x0, y0, x1, y1)

    def ensure_chunks(self, x0: int, y0: int, x1: int, y1: int) -> int:
        if self._ensure_chunks_fn is not None:
            res = self._ensure_chunks_fn(x0, y0, x1, y1)
            return int(res or 0)
        return self.logistics.ensure_chunks(x0, y0, x1, y1)

    def s_margin(self) -> int:
        return self.logistics.s_margin()

    def zones(self) -> tuple[list[tuple[float, float, float, float]], list[tuple[float, float, float, float]]]:
        return self.logistics.zones()

    def capability_profile(
        self,
        surface: str | None = None,
        build_mode: str | None = None,
    ) -> CapabilityProfile:
        return self.logistics.capability_profile(surface=surface, build_mode=build_mode)

    def to_specs(self, ents: list[Entity]) -> list[dict[str, Any]]:
        return self.logistics.to_specs(ents)

    def wait_job(self, job: int, timeout_s: float = 30.0) -> dict[str, Any]:
        return self.logistics.wait_job(job, timeout_s=timeout_s)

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
        return self.logistics.pole_line(a, b, pole, avoid=avoid, margin=margin, wire=wire)

    def power_budget(self) -> dict[str, Any]:
        """直接调用 L0 Mod RPC `power_budget` 读取供电裕度（零向上依赖 L8）。"""
        try:
            return self.bridge.call("power_budget", {"surface": self.surface}) or {}
        except Exception as ex:  # noqa: BLE001
            log.debug("power_budget 失败：%s", ex)
            return {}

    def commit_assets(
        self,
        entities: Iterable[Entity],
        *,
        description: str,
        module_id: str = "",
        tap_authorized: bool = False,
    ) -> int:
        """将 L7 防御/运维新建实体提交进 L3 AssetLedger 单一事实源。"""
        if self.store is None:
            return 0
        assets = entities_to_asset_records(
            entities,
            owner="ai",
            district_id=self.active_district_id,
            module_id=module_id,
            tap_authorized=tap_authorized,
        )
        if not assets:
            return 0
        self.store.commit(
            WorldTransaction(description=description, upsert_assets=assets),
            surface=self.surface,
        )
        return len(assets)


def ensure_operations_context(ctx_or_stub: Any) -> OperationsContext:
    """将输入统一归一化为纯向下 `OperationsContext`（严禁持有 L8 运行时）。"""
    if isinstance(ctx_or_stub, OperationsContext):
        return ctx_or_stub
    op_factory = getattr(ctx_or_stub, "operations_context", None)
    if callable(op_factory):
        res = op_factory()
        if isinstance(res, OperationsContext):
            return res
    lctx = ensure_logistics_context(ctx_or_stub)
    sup = getattr(ctx_or_stub, "supplier", None)
    fl = getattr(ctx_or_stub, "fluids", None)
    rl = getattr(ctx_or_stub, "rail", None)
    dk = getattr(ctx_or_stub, "detached_kinds", None)
    ec = getattr(ctx_or_stub, "ensure_chunks", None)
    ec_owner = getattr(ec, "__self__", None) if callable(ec) else None
    safe_ec = (
        ec
        if (
            callable(ec)
            and not isinstance(ctx_or_stub, LogisticsContext)
            and (
                ec_owner is None
                or not (
                    hasattr(ec_owner, "operations_context")
                    or type(ec_owner).__module__.startswith("server.execution")
                )
            )
        )
        else None
    )
    return OperationsContext(
        lctx,
        supplier=sup if isinstance(sup, MiningLogistics) else None,
        fluids=fl if isinstance(fl, FluidLogistics) else None,
        rail=rl if isinstance(rl, DirectRailLogistics) else None,
        detached_kinds=dk if isinstance(dk, (set, frozenset, list, tuple)) else None,
        ensure_chunks_fn=safe_ec,
    )


__all__ = ["DEFAULT_DETACHED_KINDS", "OperationsContext", "ensure_operations_context"]
