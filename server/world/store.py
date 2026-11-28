"""L3 单一事实源世界账本（WorldStore）：统一持久化 + 串行事务锁 + 四大原子不变式守卫。

取代原先散落的 6 个 JSON 文件（base_state.json / plans.json / supply.json / rail_supply.json /
rail_network.json / engineer_swarm.json），每个行星/太空平台表面统一落盘为单一原子快照：
    <state_root>/worlds/<surface>.world.json

所有 L5~L8 服务只读 `WorldSnapshot` 不可变视图，唯一变更入口是 `WorldStore.commit(tx: WorldTransaction)`：
落盘前原子运行 4 项不变式断言，任一项失败立即回滚并抛出 `WorldInvariantError`：
1. `spatial.assert_no_overlap()`（零领地碰撞、零走廊入侵、零 [NO_AI] 越界、human_margin >= 2）
2. `flow.assert_contracts_balanced()`（无未经限速器隔离的超契约截料、无公共总线超配消费）
3. `power.assert_margin_ok()`（满载需求 <= 95% 装机，或事务已前置补电步）
4. `assets.assert_ai_ownership_only()`（变更目标严禁包含任何玩家建筑）
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from server.core.utils import Box, CommandError, Tile, atomic_write_text
from server.rules.surface_ctx import DEFAULT_SURFACE, canonical_planet, sanitize_surface_name, world_snapshot_path
from server.world.assets import AssetLedger, AssetLedgerState, AssetOwnershipError, AssetRecord
from server.world.flow import FlowContract, FlowInvariantError, FlowLedger, FlowLedgerState
from server.world.migration import LegacyMigrationBundle, collect_legacy_surface, discover_legacy_surfaces
from server.world.plans import DeferredHook, Plan, PlanRecord
from server.world.power import PowerInvariantError, PowerLedger, PowerLedgerState, PowerNetworkRecord
from server.world.spatial import (
    CorridorLease,
    DistrictLease,
    ExternalPort,
    SpatialInvariantError,
    SpatialRegistry,
    SpatialRegistryState,
)
from server.world.swarm_state import EngineerSpec, SwarmLedgerState, SwarmLockRecord, SwarmSovereigntyError


class WorldInvariantError(CommandError):
    """WorldStore.commit 事务不变式违约异常（含触发守卫类别）。"""

    def __init__(self, invariant: str, message: str) -> None:
        super().__init__(f"[{invariant}] {message}")
        self.invariant = invariant
        self.detail = message


class WorldSnapshot(BaseModel):
    """单一表面的完整世界账本快照（schema_version=2）。"""

    schema_version: int = 2
    surface: str = DEFAULT_SURFACE
    planet: str = DEFAULT_SURFACE
    active_district: str = "bus-main"
    spatial: SpatialRegistryState = Field(default_factory=SpatialRegistryState)
    flow: FlowLedgerState = Field(default_factory=FlowLedgerState)
    power: PowerLedgerState = Field(default_factory=PowerLedgerState)
    assets: AssetLedgerState = Field(default_factory=AssetLedgerState)
    plans: dict[str, PlanRecord] = Field(default_factory=dict)
    hooks: dict[str, DeferredHook] = Field(default_factory=dict)
    swarm: SwarmLedgerState = Field(default_factory=SwarmLedgerState)
    # 领地内部编译态 / 外部物流记录（bus_state / supply / rail_direct / rail_network / bootstrap）统一收纳于单文件
    district_data: dict[str, dict[str, Any]] = Field(default_factory=dict)
    starter_handoff_done: bool = False

    def spatial_registry(self) -> SpatialRegistry:
        return SpatialRegistry(self.spatial, extra_human_tiles=AssetLedger(self.assets).player_tile_set())

    def flow_ledger(self) -> FlowLedger:
        return FlowLedger(self.flow)

    def power_ledger(self) -> PowerLedger:
        return PowerLedger(self.power)

    def asset_ledger(self) -> AssetLedger:
        return AssetLedger(self.assets)


class WorldTransaction(BaseModel):
    """原子状态变更事务批次（唯一合法写入路径）。"""

    description: str = ""
    set_active_district: str | None = None
    set_starter_handoff_done: bool | None = None

    # ---- 空间租约变更 ----
    lease_districts: list[DistrictLease] = Field(default_factory=list)
    release_districts: list[str] = Field(default_factory=list)
    add_ports: list[ExternalPort] = Field(default_factory=list)
    connect_ports: dict[str, str] = Field(default_factory=dict)        # port_id -> connector_id
    lease_corridors: list[CorridorLease] = Field(default_factory=list)
    release_corridors: list[str] = Field(default_factory=list)
    add_hard_occupancy: list[Box] = Field(default_factory=list)
    set_no_ai_boxes: list[Box] | None = None
    add_human_tiles: list[tuple[int, int]] = Field(default_factory=list)
    human_margin: int | None = None

    # ---- 流率合同变更 ----
    upsert_contracts: list[FlowContract] = Field(default_factory=list)
    remove_contracts: list[str] = Field(default_factory=list)
    can_use_circuit_meters: bool | None = None

    # ---- 电网预算变更 ----
    power_network_id: str = "main"
    upsert_generators_mw: dict[str, float] = Field(default_factory=dict)
    remove_generators: list[str] = Field(default_factory=list)
    upsert_loads_mw: dict[str, float] = Field(default_factory=dict)
    remove_loads: list[str] = Field(default_factory=list)
    set_installed_capacity_mw: float | None = None
    set_peak_demand_mw: float | None = None
    has_prerequisite_power_step: bool = False
    allow_cold_start: bool = False

    # ---- 资产归属与所有权变更 ----
    upsert_assets: list[AssetRecord] = Field(default_factory=list)
    remove_assets: list[str] = Field(default_factory=list)
    record_player_tiles: list[tuple[int, int]] = Field(default_factory=list)
    # 明确声明本事务要修改/升级/拆除的目标资产 ID 与坐标，用于 C1 玩家资产零破坏校验
    mutate_asset_ids: list[str] = Field(default_factory=list)
    mutate_tiles: list[tuple[int, int]] = Field(default_factory=list)

    # ---- 计划与完工钩子 ----
    upsert_plans: list[PlanRecord] = Field(default_factory=list)
    remove_plans: list[str] = Field(default_factory=list)
    update_hooks: dict[str, list[DeferredHook]] = Field(default_factory=dict)  # plan_id -> hooks
    upsert_hooks: list[DeferredHook] = Field(default_factory=list)             # 统一顶层 DeferredHook 账本
    remove_hooks: list[str] = Field(default_factory=list)

    # ---- 多工程师集群状态 ----
    upsert_engineers: list[EngineerSpec] = Field(default_factory=list)
    remove_engineers: list[str] = Field(default_factory=list)
    upsert_locks: list[SwarmLockRecord] = Field(default_factory=list)
    release_locks: list[str] = Field(default_factory=list)
    set_swarm_authorized: bool | None = None

    # ---- 结构化领地/物流负载（单文件收纳）----
    district_data_updates: dict[str, dict[str, Any]] = Field(default_factory=dict)
    remove_district_data: list[str] = Field(default_factory=list)


class WorldStore:
    """线程安全的单一事实源世界账本管理器。"""

    def __init__(self, state_root: Path, default_surface: str = DEFAULT_SURFACE) -> None:
        self.state_root = Path(state_root)
        self.default_surface = default_surface
        self._lock = threading.RLock()
        self._snapshots: dict[str, WorldSnapshot] = {}

    def _cache_key(self, surface: str | None) -> str:
        surf = (surface or self.default_surface).strip() or self.default_surface
        return sanitize_surface_name(surf).lower()

    def path_for(self, surface: str | None = None) -> Path:
        surf = (surface or self.default_surface).strip() or self.default_surface
        return world_snapshot_path(self.state_root, surf)

    @staticmethod
    def _snapshot_from_legacy_bundle(bundle: LegacyMigrationBundle) -> WorldSnapshot:
        return WorldSnapshot(
            schema_version=2,
            surface=bundle.surface,
            planet=bundle.planet,
            active_district=bundle.active_district,
            spatial=SpatialRegistryState(districts=bundle.districts),
            assets=AssetLedgerState(assets=bundle.assets),
            plans=bundle.plans,
            hooks=bundle.hooks,
            swarm=bundle.swarm,
            district_data=bundle.district_data,
        )

    def _load_or_init(self, surface: str) -> WorldSnapshot:
        surf = surface.strip() or self.default_surface
        key = self._cache_key(surf)
        cached = self._snapshots.get(key)
        if cached is not None:
            return cached
        p = self.path_for(surf)
        if p.exists():
            raw = json.loads(p.read_text(encoding="utf-8"))
            snap = WorldSnapshot.model_validate(raw)
        else:
            bundle = collect_legacy_surface(self.state_root, surf)
            if bundle is not None:
                snap = self._snapshot_from_legacy_bundle(bundle)
                self._validate_invariants(snap, WorldTransaction(description=f"migrate_legacy:{surf}"))
                atomic_write_text(p, json.dumps(snap.model_dump(mode="json"), ensure_ascii=False, indent=2))
            else:
                snap = WorldSnapshot(surface=surf, planet=canonical_planet(surf))
        self._snapshots[key] = snap
        return snap

    def migrate_legacy(
        self,
        surface: str | None = None,
        *,
        all_surfaces: bool = False,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """显式将旧版分散 JSON（base_state/plans/supply/rail_supply/rail_network/engineer_swarm/planets/buses）导入 worlds/<surface>.world.json。"""
        with self._lock:
            if all_surfaces:
                targets = discover_legacy_surfaces(self.state_root)
            else:
                targets = [(surface or self.default_surface).strip() or self.default_surface]
            migrated: list[str] = []
            skipped: list[str] = []
            sources: dict[str, list[str]] = {}
            for surf in targets:
                p = self.path_for(surf)
                if p.exists() and not overwrite:
                    skipped.append(surf)
                    continue
                bundle = collect_legacy_surface(self.state_root, surf)
                if bundle is None:
                    skipped.append(surf)
                    continue
                snap = self._snapshot_from_legacy_bundle(bundle)
                self._validate_invariants(snap, WorldTransaction(description=f"migrate_legacy:{surf}"))
                atomic_write_text(p, json.dumps(snap.model_dump(mode="json"), ensure_ascii=False, indent=2))
                self._snapshots[self._cache_key(surf)] = snap
                migrated.append(surf)
                sources[surf] = list(bundle.sources)
            return {
                "ok": True,
                "migrated": migrated,
                "skipped": skipped,
                "sources": sources,
            }

    def snapshot(self, surface: str | None = None) -> WorldSnapshot:
        """返回指定表面的深拷贝只读快照视图，外部修改不会污染内存账本。"""
        surf = (surface or self.default_surface).strip() or self.default_surface
        with self._lock:
            return self._load_or_init(surf).model_copy(deep=True)

    def plans(self, surface: str | None = None) -> dict[str, PlanRecord]:
        """只拷贝计划表（比整本 snapshot 便宜得多：仪表盘每轮都要列全部领地的计划）。"""
        surf = (surface or self.default_surface).strip() or self.default_surface
        with self._lock:
            return {pid: rec.model_copy(deep=True) for pid, rec in self._load_or_init(surf).plans.items()}

    def list_known_surfaces(self) -> list[str]:
        """返回内存、世界快照目录以及旧版 `planets/*` 存档中存在的全部表面名。"""
        with self._lock:
            seen_keys: set[str] = set()
            names: list[str] = []
            for key, snap in self._snapshots.items():
                if key not in seen_keys:
                    seen_keys.add(key)
                    names.append(snap.surface)
            wdir = self.state_root / "worlds"
            if wdir.is_dir():
                for f in sorted(wdir.glob("*.world.json")):
                    s = f.name[: -len(".world.json")]
                    k = s.lower()
                    if s and k not in seen_keys:
                        seen_keys.add(k)
                        names.append(s)
            for s in discover_legacy_surfaces(self.state_root):
                k = self._cache_key(s)
                if k not in seen_keys:
                    seen_keys.add(k)
                    names.append(s)
            def_key = self._cache_key(self.default_surface)
            if def_key not in seen_keys:
                names.insert(0, self.default_surface)
            return names

    def is_cold_start(self, surface: str | None = None) -> bool:
        """判定是否处于零电网且无自动化产线的冷启动期（供 Phase-0 BurnerBootstrap 使用）。"""
        snap = self.snapshot(surface)
        if snap.starter_handoff_done:
            return False
        has_power = snap.power_ledger().total_capacity_mw() > 0.0
        has_auto_district = any(
            d.kind not in ("starter", "defense") for d in snap.spatial.districts.values()
        )
        return not has_power and not has_auto_district

    def commit(self, tx: WorldTransaction, surface: str | None = None) -> WorldSnapshot:
        """在串行锁保护下应用事务、原子校验全部不变式（空间/流率/电网/资产/集群主权），全部通过后原子落盘并返回最新快照。"""
        surf = (surface or self.default_surface).strip() or self.default_surface
        key = self._cache_key(surf)
        with self._lock:
            current = self._load_or_init(surf)
            trial = current.model_copy(deep=True)
            self._apply_tx(trial, tx)
            self._validate_invariants(trial, tx, previous=current)
            # 全部不变式通过，原子落盘并提交内存态
            p = self.path_for(surf)
            atomic_write_text(p, json.dumps(trial.model_dump(mode="json"), ensure_ascii=False, indent=2))
            self._snapshots[key] = trial
            return trial.model_copy(deep=True)

    @staticmethod
    def _apply_tx(snap: WorldSnapshot, tx: WorldTransaction) -> None:
        if tx.set_active_district is not None:
            snap.active_district = tx.set_active_district
        if tx.set_starter_handoff_done is not None:
            snap.starter_handoff_done = tx.set_starter_handoff_done

        # 1. Spatial
        for did in tx.release_districts:
            snap.spatial.districts.pop(did, None)
        for lease in tx.lease_districts:
            snap.spatial.districts[lease.district_id] = lease.model_copy(deep=True)
        for port in tx.add_ports:
            d = snap.spatial.districts.get(port.district_id)
            if d is not None:
                d.ports = [p for p in d.ports if p.port_id != port.port_id] + [port.model_copy(deep=True)]
        for pid, conn in tx.connect_ports.items():
            for d in snap.spatial.districts.values():
                for p in d.ports:
                    if p.port_id == pid:
                        p.connected_by = conn
        for cid in tx.release_corridors:
            snap.spatial.corridors.pop(cid, None)
        for cor in tx.lease_corridors:
            snap.spatial.corridors[cor.corridor_id] = cor.model_copy(deep=True)
        if tx.add_hard_occupancy:
            snap.spatial.hard_occupancy.extend(tx.add_hard_occupancy)
        if tx.set_no_ai_boxes is not None:
            snap.spatial.no_ai_boxes = list(tx.set_no_ai_boxes)
        if tx.add_human_tiles:
            existing = set(snap.spatial.human_tiles)
            for t in tx.add_human_tiles:
                if t not in existing:
                    snap.spatial.human_tiles.append(t)
                    existing.add(t)
        if tx.human_margin is not None:
            snap.spatial.human_margin = max(2, int(tx.human_margin))

        # 2. Flow
        if tx.can_use_circuit_meters is not None:
            snap.flow.can_use_circuit_meters = tx.can_use_circuit_meters
        for cid in tx.remove_contracts:
            snap.flow.contracts.pop(cid, None)
        for contract in tx.upsert_contracts:
            snap.flow.contracts[contract.contract_id] = contract.model_copy(deep=True)

        # 3. Power
        if (
            tx.upsert_generators_mw
            or tx.remove_generators
            or tx.upsert_loads_mw
            or tx.remove_loads
            or tx.set_installed_capacity_mw is not None
            or tx.set_peak_demand_mw is not None
        ):
            net = snap.power.networks.get(tx.power_network_id)
            if net is None:
                net = PowerNetworkRecord(network_id=tx.power_network_id)
                snap.power.networks[tx.power_network_id] = net
            for gid in tx.remove_generators:
                net.generators.pop(gid, None)
            for gid, mw in tx.upsert_generators_mw.items():
                net.generators[gid] = float(mw)
            for lid in tx.remove_loads:
                net.loads.pop(lid, None)
            for lid, mw in tx.upsert_loads_mw.items():
                net.loads[lid] = float(mw)
            net.recompute_totals(
                force_generators=bool(tx.upsert_generators_mw or tx.remove_generators),
                force_loads=bool(tx.upsert_loads_mw or tx.remove_loads),
            )
            if tx.set_installed_capacity_mw is not None:
                net.installed_capacity_mw = float(tx.set_installed_capacity_mw)
            if tx.set_peak_demand_mw is not None:
                net.peak_demand_mw = float(tx.set_peak_demand_mw)

        # 4. Assets (先记录玩家地块，随后更新资产表；严禁偷偷覆盖既有玩家资产，留待不变式拦截)
        if tx.record_player_tiles:
            existing_pt = set(snap.assets.player_tiles)
            for t in tx.record_player_tiles:
                if t not in existing_pt:
                    snap.assets.player_tiles.append(t)
                    existing_pt.add(t)
        for rec in tx.upsert_assets:
            prev = snap.assets.assets.get(rec.asset_id)
            if prev is not None and prev.owner == "player":
                # 既有玩家资产不得在校验前被覆写（无论新 rec.owner 为 ai 还是修改坐标/尺寸的 player）
                continue
            snap.assets.assets[rec.asset_id] = rec.model_copy(deep=True)

        # 5. Plans & Canonical DeferredHooks
        for pid in tx.remove_plans:
            snap.plans.pop(pid, None)
        for prec in tx.upsert_plans:
            snap.plans[prec.plan_id] = prec.model_copy(deep=True)
            for hk in prec.pending_hooks:
                snap.hooks[hk.hook_id] = hk.model_copy(deep=True)
        for pid, hooks in tx.update_hooks.items():
            if pid in snap.plans:
                snap.plans[pid].pending_hooks = [h.model_copy(deep=True) for h in hooks]
                snap.plans[pid].plan.pending_hooks = [h.model_copy(deep=True) for h in hooks]
            for hk in hooks:
                snap.hooks[hk.hook_id] = hk.model_copy(deep=True)
        for hid in tx.remove_hooks:
            snap.hooks.pop(hid, None)
        for hk in tx.upsert_hooks:
            snap.hooks[hk.hook_id] = hk.model_copy(deep=True)
            # 若该 hook 归属于某个计划，同步状态回计划副本，保持单一事实源一致
            for prec in snap.plans.values():
                for i, ph in enumerate(prec.pending_hooks):
                    if ph.hook_id == hk.hook_id:
                        prec.pending_hooks[i] = hk.model_copy(deep=True)
                for i, ph in enumerate(prec.plan.pending_hooks):
                    if ph.hook_id == hk.hook_id:
                        prec.plan.pending_hooks[i] = hk.model_copy(deep=True)

        # 6. Swarm
        if tx.set_swarm_authorized is not None:
            snap.swarm.player_authorized = tx.set_swarm_authorized
        for eid in tx.remove_engineers:
            snap.swarm.engineers.pop(eid, None)
        for spec in tx.upsert_engineers:
            snap.swarm.engineers[spec.id] = spec.model_copy(deep=True)
        for lk in tx.release_locks:
            snap.swarm.locks.pop(lk, None)
        for lkrec in tx.upsert_locks:
            snap.swarm.locks[lkrec.task_key] = lkrec.model_copy(deep=True)

        # 7. District structured data
        for key in tx.remove_district_data:
            snap.district_data.pop(key, None)
        for key, payload in tx.district_data_updates.items():
            snap.district_data[key] = json.loads(json.dumps(payload, default=str))

    @staticmethod
    def _validate_invariants(
        trial: WorldSnapshot,
        tx: WorldTransaction,
        *,
        previous: WorldSnapshot | None = None,
    ) -> None:
        # Invariant 1: Spatial non-overlap + exterior port validation + hard_occupancy + [NO_AI] + human_margin >= 2
        # 仅对本事务新增或改变外包边界的领地/走廊强检观测障碍，避免玩家后续步入已有领地时锁死无关观测同步提交
        new_or_resized_districts: set[str] = set()
        for lease in tx.lease_districts:
            prev_d = previous.spatial.districts.get(lease.district_id) if previous is not None else None
            if prev_d is None or prev_d.bounds != lease.bounds:
                new_or_resized_districts.add(lease.district_id)
        new_or_resized_corridors: set[str] = set()
        for cor in tx.lease_corridors:
            prev_c = previous.spatial.corridors.get(cor.corridor_id) if previous is not None else None
            if prev_c is None or prev_c.boxes != cor.boxes:
                new_or_resized_corridors.add(cor.corridor_id)
        for port in tx.add_ports:
            if port.district_id not in trial.spatial.districts:
                raise WorldInvariantError(
                    "spatial",
                    f"无法为不存在的领地 {port.district_id} 注册外部端口 {port.port_id}",
                )
        try:
            SpatialRegistry(
                trial.spatial,
                extra_human_tiles=AssetLedger(trial.assets).player_tile_set(),
            ).assert_no_overlap(
                human_margin=trial.spatial.human_margin,
                check_districts=new_or_resized_districts,
                check_corridors=new_or_resized_corridors,
            )
        except SpatialInvariantError as ex:
            raise WorldInvariantError("spatial", str(ex)) from ex

        # Invariant 2: Flow contracts balanced + mandatory metering on over-capacity modules
        try:
            FlowLedger(trial.flow).assert_contracts_balanced(
                can_use_circuit_meters=trial.flow.can_use_circuit_meters,
            )
        except FlowInvariantError as ex:
            raise WorldInvariantError("flow", str(ex)) from ex

        # Invariant 3: Power margin <= 95% installed capacity (or prerequisite power step included)
        # 仅在本事务变更电网装机/负载时重检 95% 裕度，避免合法前置补电（has_prerequisite_power_step=True）
        # 或冷启动提交后，后续无关的计划保存/钩子刷新/领地元数据提交被历史瞬态欠容锁死。
        power_touched = bool(
            tx.upsert_generators_mw
            or tx.remove_generators
            or tx.upsert_loads_mw
            or tx.remove_loads
            or tx.set_installed_capacity_mw is not None
            or tx.set_peak_demand_mw is not None
        )
        if power_touched:
            try:
                PowerLedger(trial.power).assert_margin_ok(
                    has_prerequisite_power_step=tx.has_prerequisite_power_step,
                    allow_cold_start=tx.allow_cold_start,
                )
            except PowerInvariantError as ex:
                raise WorldInvariantError("power", str(ex)) from ex

        # Invariant 4: AI ownership only (C1: never mutate/deconstruct/overwrite player entities or violate human_margin >= 2)
        prev_assets = previous.assets.assets if previous is not None else {}
        for r in tx.upsert_assets:
            prev_rec = prev_assets.get(r.asset_id)
            if prev_rec is not None and prev_rec.owner == "player":
                if (
                    r.owner != "player"
                    or (r.name, r.x, r.y, r.w, r.h) != (prev_rec.name, prev_rec.x, prev_rec.y, prev_rec.w, prev_rec.h)
                ):
                    raise WorldInvariantError(
                        "assets",
                        f"禁止覆盖、缩小或修改既有玩家资产 {r.asset_id}（{prev_rec.name} @ ({prev_rec.x},{prev_rec.y}) {prev_rec.w}×{prev_rec.h}）",
                    )
        target_ids = list(tx.mutate_asset_ids) + list(tx.remove_assets) + [
            r.asset_id for r in tx.upsert_assets if r.owner == "ai"
        ]
        target_tiles: list[Tile] = list(tx.mutate_tiles)
        tap_tiles: set[Tile] = set()
        for r in tx.upsert_assets:
            if r.owner == "ai":
                rtiles = r.tiles()
                target_tiles.extend(rtiles)
                if r.tap_authorized:
                    tap_tiles.update(rtiles)
        try:
            AssetLedger(trial.assets).assert_ai_ownership_only(
                target_asset_ids=target_ids,
                target_tiles=target_tiles,
                extra_human_tiles=trial.spatial.human_tiles,
                no_ai_boxes=trial.spatial.no_ai_boxes,
                human_margin=trial.spatial.human_margin,
                tap_authorized_tiles=tap_tiles,
            )
        except AssetOwnershipError as ex:
            raise WorldInvariantError("assets", str(ex)) from ex

        # Invariant 5: C5 玩家主权守卫 — 未经玩家显式授权严禁创建或自增虚拟工程师
        if tx.upsert_engineers and not trial.swarm.player_authorized:
            err = SwarmSovereigntyError(
                "违反 C5 玩家主权约束：未获玩家显式授权（player_authorized=False），严禁创建或静默自增虚拟工程师"
            )
            raise WorldInvariantError("swarm", str(err)) from err

        # 校验通过后再执行 remove_assets（确认被移除的资产全部为 AI 归属；同 ID 原地替换时保留新写入的 upsert_assets）
        upserted_ids = {r.asset_id for r in tx.upsert_assets}
        for aid in tx.remove_assets:
            if aid not in upserted_ids:
                trial.assets.assets.pop(aid, None)

    def save_plan(self, plan: Plan, surface: str | None = None, status: str = "planned") -> WorldSnapshot:
        rec = PlanRecord(
            plan_id=plan.id,
            product=plan.product,
            rate=plan.rate,
            status=status,  # type: ignore[arg-type]
            plan=plan,
            pending_hooks=list(plan.pending_hooks),
        )
        return self.commit(
            WorldTransaction(description=f"save_plan:{plan.id}", upsert_plans=[rec]),
            surface=surface,
        )
