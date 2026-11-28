"""L8 统一指挥运行时（FactoryRuntime）：纯粹组合式依赖注入容器，彻底取代 9-Mixin Commander 上帝对象。

核心特征：
1. **零多重继承**：`FactoryRuntime` 仅继承自 `object`，通过清晰组合装配 L0–L8 各层专职服务；
2. **单一事实源 `WorldStore`**：所有领地租约、总线布局、计划、完工钩子、采矿/流体/铁路与工程师花名册
   统一原子落盘至 `<state_root>/worlds/<surface>.world.json`（彻底废弃 6 个分散 JSON 文件）；
3. **能力抽象下沉**：通过 `L2 PerceptionEngine.capability_profile()` 提供不可变 `CapabilityProfile`；
4. **严格单向依赖**：仅向下依赖 L0–L7 与 L8 同层组件，绝不反向依赖 L9 `interface`。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from server.core.config import BuildMode, Settings
from server.core.rcon_client import FactorioBridge
from server.core.utils import Box, BridgeLike, CommandError, Tile, lua_list
from server.execution.bootstrap import BurnerBootstrap, handoff_starter_to_world_store
from server.execution.defense_rail import DefenseRailCoordinator
from server.execution.endgame import EndgameService
from server.execution.engine import ExecutionEngine
from server.execution.hooks import DeferredHookDispatcher
from server.execution.placement import PlacementService
from server.execution.platform_coord import PlatformCoordinator
from server.execution.planning_coord import PlanningCoordinator
from server.execution.power_macros import PowerMacroService
from server.execution.retrofits import RetrofitService
from server.execution.swarm import SwarmDispatcher
from server.execution.types import PlaceResult, log
from server.geometry.bus_layout import BusManager, BusState
from server.geometry.solver import SolverError, calculate_production as _calc_prod
from server.geometry.terrain_math import CONCRETE_ITEM, LIQUID_CHARS, MELTABLE_CHARS, planet_terrain_plan
from server.geometry.upgrade_math import UPGRADE_HINT_ENTITIES, power_capacity_w
from server.logistics import (
    DirectRailLogistics,
    FluidLogistics,
    InterplanetaryLogistics,
    LogisticsContext,
    MiningLogistics,
    RailNetworkLogistics,
    RoboLogistics,
)
from server.operations.base import OperationsContext
from server.operations.evolution import EvolutionService
from server.operations.terrain_ops import pave_meltable_area
from server.perception import (
    CapabilityProfile,
    DashInput,
    EventWatcher,
    Grid,
    PerceptionEngine,
    build_dashboard,
    lane_sample_positions,
)
from server.planning import (
    DEFAULT_BUS_HEIGHT,
    DEFAULT_BUS_NORTH_PAD,
    DEFAULT_BUS_WIDTH,
    DETACHED_KINDS,
    BusDistrictCompiler,
    DistrictPlanner,
    NuclearCompiler,
    PlanContext,
    PlatformCompiler,
    QualityCompiler,
    ResearchCompiler,
    bus_bounds_for_origin,
    bus_district_id,
)
from server.rules.gamedata import BEACON, GameData, bundled
from server.rules.surface_ctx import (
    DEFAULT_BUS_ID,
    canonical_planet,
    is_platform_surface,
    planet_profile,
    sanitize_bus_id,
    state_root_from_file,
)
from server.rules.tech import TechState
from server.world import (
    AssetRecord,
    DistrictLease,
    ExecUnit,
    Plan,
    PlanRecord,
    WorldStore,
    WorldTransaction,
)


class FactoryRuntime:
    """组合式工厂运行时（L8）：衔接 L0–L7 服务并提供统一的领域操作接口给 L9 ToolRegistry。"""

    def __init__(
        self,
        settings: Settings,
        bridge: BridgeLike,
        watch_bridge: BridgeLike | None = None,
        data: GameData | None = None,
        *,
        strict_district_bounds: bool = True,
        auto_overflow_district: bool = True,
    ) -> None:
        self.s = settings
        self._root_state_file: Path = Path(settings.state_file)
        self.state_root: Path = state_root_from_file(self._root_state_file)
        self._bridge = bridge
        self.strict_district_bounds: bool = bool(strict_district_bounds)
        self.auto_overflow_district: bool = bool(auto_overflow_district)
        self._last_bounds_overflow: list[dict[str, Any]] = []

        # L2 感知引擎与事件监听
        self.perception = PerceptionEngine(settings, bridge, data=data or bundled(), tech=TechState.everything())
        self.watcher = EventWatcher(watch_bridge, settings.watch) if watch_bridge is not None else None

        # L3 单一事实源 WorldStore
        self.store = WorldStore(self.state_root, default_surface=settings.surface)

        # 当前激活领地 / 缓存
        self._bus_id: str = DEFAULT_BUS_ID
        self._surface_active_bus: dict[str, str] = {settings.surface: DEFAULT_BUS_ID}
        self._running: Plan | None = None
        self.terrain_log: list[dict[str, Any]] = []
        self._power_tiles: set[Tile] = set()
        self.detached_kinds: set[str] = set(DETACHED_KINDS)
        self._bus_cache: dict[tuple[str, str], BusManager | None] = {}
        self._plans_cache: dict[tuple[str, str], dict[str, Plan]] = {}

        # L5 规划与领地编译器
        self.bus_compiler = BusDistrictCompiler(self.store, self.data)
        self.district_planner = DistrictPlanner()
        self.quality_compiler = QualityCompiler(self.store, self.data, self.tech)
        self.platform_compiler = PlatformCompiler()
        self.nuclear_compiler = NuclearCompiler()
        self.research_compiler = ResearchCompiler()

        # L7 演进服务
        self.evolution = EvolutionService(self.store)

        # L8 组合子服务（零多重继承）
        self.hooks = DeferredHookDispatcher(self.store)
        self.placement = PlacementService(self)
        self.power_macros = PowerMacroService(self)
        self.planning_coord = PlanningCoordinator(self)
        self.defense_rail = DefenseRailCoordinator(self)
        self.platform_coord = PlatformCoordinator(self)
        self.engine = ExecutionEngine(self)
        self.retrofits = RetrofitService(self)
        self.endgame = EndgameService(self)

        # 从 WorldStore 恢复当前表面的总线与计划（优先还原持久化 active_district，防止重启/迁移丢失激活领地）
        self.bm: BusManager | None = None
        self.plans: dict[str, Plan] = {}
        self._load_context_from_store(settings.surface, self._resolve_saved_bus_id(settings.surface))

        # L6 纯向下物流上下文与跨领地外部物流服务（绝不向 L6 注入 L8 FactoryRuntime，只读 SpatialRegistry / ExternalPort）
        self.logistics_ctx = LogisticsContext(
            settings,
            self.perception,
            self.store,
            district_id=self.active_district_id,
            power_tiles=self._power_tiles,
        )
        self.supplier = MiningLogistics(self.logistics_ctx)
        self.fluids = FluidLogistics(self.logistics_ctx, self.supplier)
        self.rail = DirectRailLogistics(self.logistics_ctx, supplier=self.supplier, fluids=self.fluids)
        self.rail_net = RailNetworkLogistics(self.logistics_ctx)
        self.robonet = RoboLogistics(self.logistics_ctx)
        self.interplanetary = InterplanetaryLogistics(self.logistics_ctx)

        # L8 多虚拟工程师调度器（统一落盘到 WorldStore，严守 C5 玩家主权）
        self.swarm = SwarmDispatcher(self, settings, state_root=self.state_root)

    def _refresh_logistics_services(self) -> None:
        """上下文切换（领地/表面变更）后同步刷新纯向下 L6 上下文与物流服务。"""
        self.logistics_ctx.set_active_district(self.active_district_id)
        self.logistics_ctx._power_tiles = self._power_tiles
        self.supplier = MiningLogistics(self.logistics_ctx)
        self.fluids = FluidLogistics(self.logistics_ctx, self.supplier)
        self.rail = DirectRailLogistics(self.logistics_ctx, supplier=self.supplier, fluids=self.fluids)
        if hasattr(self, "rail_net"):
            self.rail_net.reload()

    def operations_context(self) -> OperationsContext:
        """构造纯向下 L7 OperationsContext（携带只读 BusState 值快照，严禁把 L8 FactoryRuntime 注入 L7）。"""
        self.logistics_ctx.set_active_district(self.active_district_id)
        self.logistics_ctx._power_tiles = self._power_tiles
        return OperationsContext(
            self.logistics_ctx,
            supplier=self.supplier,
            fluids=self.fluids,
            rail=self.rail,
            bus_state=self.bm.state if self.bm is not None else None,
            detached_kinds=self.detached_kinds,
        )

    # ------------------------------------------------------------------
    # L1 / L2 基础属性代理
    # ------------------------------------------------------------------

    @property
    def bridge(self) -> BridgeLike:
        return self._bridge

    @bridge.setter
    def bridge(self, value: BridgeLike) -> None:
        self._bridge = value
        if hasattr(self, "perception"):
            self.perception.bridge = value

    @property
    def lane_reserve(self) -> int:
        return self.engine.lane_reserve

    @property
    def slot_reserve(self) -> int:
        return self.engine.slot_reserve

    @property
    def slot_height_reserve(self) -> int:
        return self.engine.slot_height_reserve

    @property
    def data(self) -> GameData:
        return self.perception.data

    @data.setter
    def data(self, value: GameData) -> None:
        self.perception.data = value
        self.bus_compiler.data = value
        self.quality_compiler.data = value
        if self.bm is not None:
            self.bm.data = value

    @property
    def tech(self) -> TechState:
        return self.perception.tech

    @tech.setter
    def tech(self, value: TechState) -> None:
        self.perception.tech = value
        self.quality_compiler.tech = value

    @property
    def live(self) -> bool:
        return self.perception.live

    @live.setter
    def live(self, value: bool) -> None:
        self.perception.live = value

    @property
    def active_bus_id(self) -> str:
        return self._bus_id

    @property
    def active_district_id(self) -> str:
        return bus_district_id(self._bus_id)

    def capability_profile(
        self,
        surface: str | None = None,
        build_mode: BuildMode | str | None = None,
    ) -> CapabilityProfile:
        return self.perception.capability_profile(surface=surface or self.s.surface, build_mode=build_mode)

    def _mode(self, mode: str | None) -> str:
        return BuildMode(mode).value if mode else self.s.build_mode.value

    def _need_bus(self) -> BusManager:
        if self.bm is None:
            raise CommandError("还没有主总线，先初始化总线领地（world_context(action='init_bus')）")
        return self.bm

    # ------------------------------------------------------------------
    # L3 WorldStore 单一事实源存取与上下文切换（零 6 分散 JSON）
    # ------------------------------------------------------------------

    def _resolve_saved_bus_id(self, surface: str) -> str:
        """从 L3 WorldSnapshot 还原当前表面的激活总线 ID（优先 active_district，缺失 bus-main 时落点首个总线领地）。"""
        snap = self.store.snapshot(surface)
        active_did = str(snap.active_district or "").strip()
        if active_did:
            lease = snap.spatial.districts.get(active_did)
            if lease is not None and lease.kind == "bus":
                bid = str(lease.metadata.get("bus_id") or "").strip()
                if bid:
                    return sanitize_bus_id(bid)
                if active_did.startswith("bus-"):
                    return sanitize_bus_id(active_did[len("bus-"):])
            if "bus_state" in (snap.district_data.get(active_did) or {}) and active_did.startswith("bus-"):
                return sanitize_bus_id(active_did[len("bus-"):])
        main_did = bus_district_id(DEFAULT_BUS_ID)
        if main_did not in snap.spatial.districts and "bus_state" not in (snap.district_data.get(main_did) or {}):
            for did, lease in snap.spatial.districts.items():
                if lease.kind == "bus":
                    bid = str(lease.metadata.get("bus_id") or "").strip()
                    if bid:
                        return sanitize_bus_id(bid)
                    if did.startswith("bus-"):
                        return sanitize_bus_id(did[len("bus-"):])
        return DEFAULT_BUS_ID

    def all_plans(self) -> dict[str, Plan]:
        """本星球全部领地的计划（含已建完的）。self.plans 只装当前领地的，防重复、找旧计划要看这里
        （实机 2026-11-28：种子街计划在新领地、已建完，换领地后再规划没认出来，又开了一份）。"""
        out = {pid: rec.plan for pid, rec in self.store.plans(self.s.surface).items()}
        out.update(self.plans)
        return out

    def new_plan_id(self, reserved: set[str] | None = None) -> str:
        """新计划编号：与本星球账本里所有领地的计划都不重号（self.plans 只装当前领地的计划，
        只看它会在新领地里重新从 p2 编号，覆盖主总线的同号计划）。"""
        taken = set(self.plans) | set(self.store.plans(self.s.surface)) | set(reserved or ())
        n = len(taken) + 1
        while f"p{n}" in taken:
            n += 1
        return f"p{n}"

    def find_plan(self, plan_id: str) -> Plan | None:
        """按计划号取计划：当前领地没有时从世界账本补查（计划可能建在别的领地，切回原领地后不在 self.plans 里；
        对比实验 2026-11-27：ghost_status(plan_id=p11) 报“没有计划 p11”，而账本里 p11 好好的）。"""
        plan = self.plans.get(plan_id)
        if plan is not None:
            return plan
        rec = self.store.plans(self.s.surface).get(plan_id)
        if rec is None:
            return None
        if not rec.plan.district_id:
            # 老计划没记领地，约定是主总线（见 _load_context_from_store）；不补上的话下次落盘会被盖成当前领地
            rec.plan.district_id = "bus-main"
        self.plans[plan_id] = rec.plan
        return rec.plan

    def dashboard_plans(self, limit: int = 5) -> list[Plan]:
        """仪表盘列的计划：全部领地里没建完的（按编号，最多 limit 个），不足 3 个用最近建完的补齐。
        以前只列当前领地的最后 3 个：计划建到新领地后，主总线上没建完的计划从仪表盘消失（对比实验 2026-11-27）。"""
        allp = {pid: rec.plan for pid, rec in self.store.plans(self.s.surface).items()}
        allp.update(self.plans)

        def num(p: Plan) -> tuple[int, str]:
            digits = "".join(ch for ch in p.id if ch.isdigit())
            return (int(digits) if digits else 0, p.id)

        ordered = sorted(allp.values(), key=num)
        open_ = [p for p in ordered if any(s.status not in ("done", "submitted", "skipped") for s in p.steps)][-limit:]
        if len(open_) < 3:
            ids = {p.id for p in open_}
            extra = [p for p in ordered if p.id not in ids][-(3 - len(open_)):]
            open_ = sorted(open_ + extra, key=num)
        return open_

    def _load_context_from_store(self, surface: str, bus_id: str) -> None:
        did = bus_district_id(bus_id)
        self.s.surface = surface
        self._bus_id = sanitize_bus_id(bus_id)
        self._surface_active_bus[surface] = self._bus_id
        snap = self.store.snapshot(surface)
        blob = snap.district_data.get(did) or {}
        if "bus_state" in blob:
            self.bm = BusManager(BusState.model_validate(blob["bus_state"]), self.data)
        else:
            self.bm = None
        self.plans = {
            pid: rec.plan
            for pid, rec in snap.plans.items()
            if rec.plan.district_id == did or (did == "bus-main" and not rec.plan.district_id)
        }
        self._bus_cache[(surface, self._bus_id)] = self.bm
        self._plans_cache[(surface, self._bus_id)] = self.plans

    def _save(
        self,
        *,
        strict_bounds: bool | None = None,
        upsert_assets: list[AssetRecord] | None = None,
        remove_assets: list[str] | None = None,
        mutate_asset_ids: list[str] | None = None,
        mutate_tiles: list[Tile] | None = None,
    ) -> None:
        """通过 L5 BusDistrictCompiler 统一校验固定边界并原子提交总线租约、端口、资产账本与全部计划至 L3 WorldStore。"""
        surf = self.s.surface
        did = self.active_district_id
        # 仅在显式要求 strict_bounds=True（如 place_module 新放槽位模块）时于落盘阶段硬拦截；
        # 非放槽位操作（如 quota_add / place_detached / 计划状态落盘）对既有老存档越界保持固定边界不扩张并显式标记 bounds_overflow
        eff_strict = False if strict_bounds is None else bool(strict_bounds)

        leases: list[DistrictLease] = []
        data_updates: dict[str, dict[str, Any]] = {}
        overflow: list[dict[str, Any]] = []
        if self.bm is not None:
            lease, blob, overflow = self.bus_compiler.prepare_bus_commit(
                surf,
                did,
                self.bm,
                strict_bounds=eff_strict,
                bus_id=self._bus_id,
            )
            leases.append(lease)
            data_updates[did] = blob

        plan_records: list[PlanRecord] = []
        plans_to_save: dict[str, Plan] = dict(self.plans)
        if self._running is not None and self._running.id not in plans_to_save:
            plans_to_save[self._running.id] = self._running
        for pid, plan in plans_to_save.items():
            if not plan.district_id:
                plan.district_id = did
            plan_records.append(
                PlanRecord(
                    plan_id=pid,
                    product=plan.product,
                    rate=plan.rate,
                    status="done" if all(s.status in ("done", "skipped") for s in plan.steps) and plan.steps else "planned",
                    plan=plan,
                    pending_hooks=list(plan.pending_hooks),
                )
            )

        self.store.commit(
            WorldTransaction(
                description=f"runtime_save:{surf}:{did}",
                set_active_district=did,
                lease_districts=leases,
                upsert_assets=list(upsert_assets or ()),
                remove_assets=list(remove_assets or ()),
                mutate_asset_ids=list(mutate_asset_ids or ()),
                mutate_tiles=list(mutate_tiles or ()),
                upsert_plans=plan_records,
                district_data_updates=data_updates,
            ),
            surface=surf,
        )
        self._last_bounds_overflow = overflow
        self._bus_cache[(surf, self._bus_id)] = self.bm
        self._plans_cache[(surf, self._bus_id)] = self.plans

    def allocate_overflow_district(
        self,
        *,
        initial_lanes: list[str] | None = None,
        belt: str | None = None,
        pole: str | None = None,
        width: int = DEFAULT_BUS_WIDTH,
        height: int = DEFAULT_BUS_HEIGHT,
    ) -> dict[str, Any]:
        """当前总线领地已满时，优先结合实时地形扫描避开水域/悬崖/玩家建筑，再通过 BusDistrictCompiler 自动申请下一块不重叠固定边界领地并切换上下文。"""
        surf = self.s.surface
        if self.bm is not None or self.plans:
            self._save(strict_bounds=False)
        use_belt = belt or (self.bm.state.belt_now if self.bm is not None else self.tech.best("belt", self.data))
        use_pole = pole or (self.bm.state.pole if self.bm is not None else self.tech.best("pole", self.data))

        snap = self.store.snapshot(surf)
        n = 2
        while f"bus-{n}" in snap.spatial.districts:
            n += 1
        next_bid = f"bus-{n}"
        ox: int | None = None
        oy: int | None = None
        cur = snap.spatial.districts.get(snap.active_district)
        anchor_center = (
            (float(cur.bounds.x1 + 12 + width / 2.0), float(cur.bounds.y0 + DEFAULT_BUS_NORTH_PAD))
            if cur is not None
            else self._center()
        )
        obstacles = snap.spatial_registry().query_obstacles(include_traversable=True)
        # bus_bounds_for_origin 会在西侧外扩 12 格：将障碍右边界扩展 +12 可严格保证选出的固定边界零重叠
        padded_ko = [(b.x0, b.y0, b.x1 + 12, b.y1) for b in obstacles]
        try:
            cand_x, cand_y = self.placement.find_bus_site(
                center=anchor_center,
                width=max(160, int(width)),
                north=DEFAULT_BUS_NORTH_PAD,
                south=max(44, int(height) - DEFAULT_BUS_NORTH_PAD),
                extra_keepout=padded_ko,
            )
            cand_box = bus_bounds_for_origin(cand_x, cand_y, width=width, height=height)
            if not any(cand_box.overlaps(ob) for ob in obstacles):
                ox, oy = int(cand_x), int(cand_y)
        except Exception as ex:  # noqa: BLE001 - 离线/无 scan_area 环境优雅退回 SpatialRegistry 空框搜索
            log.debug("allocate_overflow_district(%s) 地形选址回退至 SpatialRegistry：%s", next_bid, ex)

        res = self.bus_compiler.allocate_overflow_district(
            surf,
            initial_lanes=initial_lanes,
            origin_x=ox,
            origin_y=oy,
            belt=use_belt,
            pole=use_pole,
            width=width,
            height=height,
        )
        new_bid = str(res["bus_id"])
        running = self._running
        self._load_context_from_store(surf, new_bid)
        if running is not None:
            self.plans[running.id] = running
        self.terrain_log = []
        self._power_tiles = set()
        self._refresh_logistics_services()
        res["state_file"] = str(self.store.path_for(surf))
        return res

    def _other_bus_keepout(
        self,
        surface: str | None = None,
        exclude_bus_id: str | None = None,
    ) -> list[tuple[int, int, int, int]]:
        surf = (surface or self.s.surface).strip() or self.s.surface
        ex_did = bus_district_id(exclude_bus_id) if exclude_bus_id is not None else self.active_district_id
        snap = self.store.snapshot(surf)
        return [b.as_tuple() for b in snap.spatial_registry().query_obstacles(exclude_districts={ex_did})]

    def list_buses(self, surface: str | None = None) -> dict[str, Any]:
        surf = (surface or self.s.surface).strip() or self.s.surface
        snap = self.store.snapshot(surf)
        active_bid = self._bus_id if surf == self.s.surface else self._surface_active_bus.get(surf, DEFAULT_BUS_ID)
        buses: list[dict[str, Any]] = []
        seen: set[str] = set()
        for did, lease in sorted(snap.spatial.districts.items()):
            if lease.kind != "bus":
                continue
            bid = str(lease.metadata.get("bus_id") or (did[4:] if did.startswith("bus-") else did))
            seen.add(bid)
            bm = self.bus_compiler.load_bus(surf, did)
            row: dict[str, Any] = {
                "bus_id": bid,
                "district_id": did,
                "active": surf == self.s.surface and bid == self._bus_id,
                "exists": bm is not None,
                "state_file": str(self.store.path_for(surf)),
                "origin": [bm.state.x0, bm.state.B] if bm is not None else None,
                "end_x": bm.state.end_x if bm is not None else None,
                "length": max(0, bm.state.end_x - bm.state.x0) if bm is not None else 0,
                "lanes": len(bm.state.lanes) if bm is not None else 0,
                "modules": (len(bm.state.modules) + len(bm.state.detached)) if bm is not None else 0,
                "belt": bm.state.belt_now if bm is not None else None,
                "keepout": list(lease.bounds.as_tuple()),
                "bounds": list(lease.bounds.as_tuple()),
                "bounds_overflow": bool(lease.metadata.get("bounds_overflow", False)),
                "ports": len(lease.ports),
            }
            if lease.metadata.get("overflow_modules"):
                row["overflow_modules"] = lease.metadata["overflow_modules"]
            buses.append(row)
        if not buses:
            buses.append({
                "bus_id": active_bid,
                "district_id": bus_district_id(active_bid),
                "active": surf == self.s.surface,
                "exists": False,
                "state_file": str(self.store.path_for(surf)),
                "origin": None,
                "end_x": None,
                "length": 0,
                "lanes": 0,
                "modules": 0,
                "belt": None,
                "keepout": None,
                "bounds": None,
                "bounds_overflow": False,
                "ports": 0,
            })
        return {"surface": surf, "active": active_bid, "buses": buses}

    def switch_bus(self, bus_id: str) -> dict[str, Any]:
        raw = (bus_id or "").strip()
        if not raw:
            raise CommandError("bus_id 不能为空")
        try:
            target = sanitize_bus_id(raw)
        except ValueError as ex:
            raise CommandError(str(ex)) from ex
        surf = self.s.surface
        prev = self._bus_id
        did = bus_district_id(target)
        snap = self.store.snapshot(surf)
        exists = (target == prev) or (target == DEFAULT_BUS_ID) or (did in snap.spatial.districts)
        if not exists:
            raise CommandError(f"表面 {surf} 上不存在总线 {target}，请先创建")
        if target != prev:
            if self.bm is not None or self.plans:
                self._save()
            self._load_context_from_store(surf, target)
            self._refresh_logistics_services()
            self.store.commit(WorldTransaction(description=f"switch_bus:{did}", set_active_district=did), surface=surf)
        return {
            "surface": surf,
            "bus_id": target,
            "district_id": did,
            "previous": prev,
            "state_file": str(self.store.path_for(surf)),
            "has_bus": self.bm is not None,
            "origin": [self.bm.state.x0, self.bm.state.B] if self.bm is not None else None,
            "lanes": len(self.bm.state.lanes) if self.bm is not None else 0,
            "modules": len(self.bm.state.modules) if self.bm is not None else 0,
            "plans": len(self.plans),
        }

    def list_districts(self, surface: str | None = None) -> dict[str, Any]:
        """列举指定表面在 WorldStore 中登记的全部领地（含 bus / mall / bot_cell / quality / starter 等）。"""
        surf = (surface or self.s.surface).strip() or self.s.surface
        out = self.bus_compiler.list_districts(surf)
        out["buses"] = self.list_buses(surf)["buses"]
        return out

    def switch_district(self, district_id: str) -> dict[str, Any]:
        """切换当前激活领地：bus 领地同步刷新总线与物流句柄，非 bus 领地（如 mall-1 / quality-1）直连 WorldStore 不篡改 ID。"""
        raw = (district_id or "").strip()
        if not raw:
            raise CommandError("district 不能为空")
        surf = self.s.surface
        snap = self.store.snapshot(surf)
        lease = snap.spatial.districts.get(raw)
        if lease is not None and lease.kind != "bus":
            if self.bm is not None or self.plans:
                self._save()
            self.logistics_ctx.set_active_district(raw)
            return self.bus_compiler.switch_district(surf, raw)
        if lease is not None and lease.kind == "bus":
            bid = str(lease.metadata.get("bus_id") or (raw[4:] if raw.startswith("bus-") else raw))
            return self.switch_bus(bid)
        cand = bus_district_id(raw)
        if cand in snap.spatial.districts or cand == "bus-main":
            bid = raw[4:] if raw.startswith("bus-") else raw
            return self.switch_bus(bid)
        raise CommandError(f"表面 {surf} 上不存在领地 {raw}，请先创建")

    def create_bus(
        self,
        bus_id: str,
        origin_x: int | None = None,
        origin_y: int | None = None,
        initial_lanes: list[str] | None = None,
        belt: str | None = None,
    ) -> dict[str, Any]:
        raw = (bus_id or "").strip()
        if not raw:
            raise CommandError("bus_id 不能为空")
        try:
            target = sanitize_bus_id(raw)
        except ValueError as ex:
            raise CommandError(str(ex)) from ex
        surf = self.s.surface
        did = bus_district_id(target)
        snap = self.store.snapshot(surf)
        if did in snap.spatial.districts:
            raise CommandError(f"表面 {surf} 上已存在总线 {target}，请调用切换或更换名称")
        self._ensure_live()
        use_belt = belt or self.tech.best("belt", self.data)
        if use_belt not in self.data.belts:
            raise CommandError(f"未知的传送带类型：{use_belt}")
        self._last_site_pave = None
        other_ko = self._other_bus_keepout(surf, exclude_bus_id=target)
        if origin_x is None or origin_y is None:
            zones, _ = self._zones()
            center = None
            for l, u, r, b in zones:
                zcx, zcy = (l + r) / 2, (u + b) / 2
                if not any(k[0] <= zcx < k[2] and k[1] <= zcy < k[3] for k in other_ko):
                    center = (zcx, zcy)
                    break
            # bus_bounds_for_origin 相对 find_bus_site(160×80) 在西侧多 12、东侧多 68、北侧多 16 格，预扩禁区保证零重叠
            padded_ko = [(k[0] - 68, k[1], k[2] + 12, k[3] + 16) for k in other_ko]
            origin_x, origin_y = self.placement.find_bus_site(center, extra_keepout=padded_ko)
        else:
            ox, oy = int(origin_x), int(origin_y)
            cand = bus_bounds_for_origin(ox, oy)
            for k in other_ko:
                if cand.overlaps(Box.from_tuple(k)):
                    raise CommandError(
                        f"指定原点 ({ox},{oy}) 与表面 {surf} 上已有工业区固定边界 {list(k)} 重叠；"
                        "请换一个坐标或留空让系统自动选址"
                    )
            origin_x, origin_y = ox, oy

        if self.bm is not None or self.plans:
            self._save()
        res = self.bus_compiler.create_bus_district(
            surf,
            target,
            int(origin_x),
            int(origin_y),
            initial_lanes=initial_lanes,
            belt=use_belt,
            pole=self.tech.best("pole", self.data),
            activate=True,
        )
        self._load_context_from_store(surf, target)
        self.terrain_log = []
        self._power_tiles = set()
        self._refresh_logistics_services()
        res["state_file"] = str(self.store.path_for(surf))
        pre_pave = getattr(self, "_last_site_pave", None)
        if pre_pave is None and canonical_planet(surf) == "aquilo":
            pre_pave = self.placement.aquilo_pre_pave_plan(int(origin_x), int(origin_y))
        if pre_pave is not None:
            res["pre_pave"] = pre_pave
            res["warnings"] = [pre_pave["guidance"]]
        return res

    def list_surfaces(self) -> dict[str, Any]:
        raw = self.perception.list_raw_surfaces(known_surfaces=self.store.list_known_surfaces())
        out: list[dict[str, Any]] = []
        for item in raw:
            name = str(item.get("name") or "")
            if not name:
                continue
            prof = planet_profile(name)
            snap = self.store.snapshot(name)
            bus_ids = [
                str(d.metadata.get("bus_id") or d.district_id)
                for d in snap.spatial.districts.values()
                if d.kind == "bus"
            ]
            out.append({
                **item,
                "planet": canonical_planet(name),
                "active": name == self.s.surface,
                "world_file": str(self.store.path_for(name)),
                "has_bus": bool(bus_ids) or (name == self.s.surface and self.bm is not None),
                "buses": bus_ids,
                "districts": len(snap.spatial.districts),
                "profile": {
                    "fill_tile": prof.fill_tile,
                    "overlay_tile": prof.overlay_tile,
                    "offshore_fluid": prof.offshore_fluid,
                    "hazards": list(prof.hazards),
                    "pollutant": prof.pollutant,
                    "wall_safe": prof.wall_safe,
                    "requires_heat": prof.requires_heat,
                    "requires_lightning_rod": prof.requires_lightning_rod,
                },
            })
        return {"active": self.s.surface, "surfaces": out}

    def switch_surface(self, surface: str) -> dict[str, Any]:
        target = (surface or "").strip()
        if not target:
            raise CommandError("surface 不能为空")
        prev = self.s.surface
        if target != prev:
            if self.bm is not None or self.plans:
                self._save()
            target_bus = self._surface_active_bus.get(target) or self._resolve_saved_bus_id(target)
            self._load_context_from_store(target, target_bus)
            self._refresh_logistics_services()
        prof = planet_profile(target)
        return {
            "surface": target,
            "previous": prev,
            "planet": canonical_planet(target),
            "bus_id": self._bus_id,
            "district_id": self.active_district_id,
            "world_file": str(self.store.path_for(target)),
            "has_bus": self.bm is not None,
            "plans": len(self.plans),
            "profile": prof.model_dump(),
        }

    # ------------------------------------------------------------------
    # L2 感知与仪表盘
    # ------------------------------------------------------------------

    def refresh_game_data(self) -> dict[str, Any]:
        out = self.perception.refresh_game_data()
        self.bus_compiler.data = self.data
        self.quality_compiler.data = self.data
        self.quality_compiler.tech = self.tech
        if self.bm is not None:
            self.bm.data = self.data
        return out

    def _ensure_live(self) -> None:
        self.perception.ensure_live()

    def scan_grid(self, x0: int, y0: int, x1: int, y1: int) -> Grid:
        return self.logistics_ctx.scan_grid(x0, y0, x1, y1)

    def ensure_chunks(self, x0: int, y0: int, x1: int, y1: int) -> int:
        return self.perception.ensure_chunks(x0, y0, x1, y1, surface=self.s.surface)

    def s_margin(self, *, force_refresh: bool = False) -> int:
        return self.perception.human_margin(force_refresh=force_refresh)

    def set_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        out = self.perception.set_config(cfg)
        raw_margin = cfg.get("human_margin")
        if raw_margin is not None and not isinstance(raw_margin, bool):
            try:
                eff_margin = max(2, int(float(raw_margin)))
            except (TypeError, ValueError):
                eff_margin = None
            if eff_margin is not None:
                snap = self.store.snapshot(self.s.surface)
                if snap.spatial.human_margin != eff_margin:
                    self.store.commit(
                        WorldTransaction(description="sync_human_margin", human_margin=eff_margin),
                        surface=self.s.surface,
                    )
        return out

    def _zones(self) -> tuple[list[tuple[float, float, float, float]], list[tuple[float, float, float, float]]]:
        return self.logistics_ctx.zones()

    @staticmethod
    def _in_boxes(t: Tile, boxes: list[tuple[float, float, float, float]]) -> bool:
        return any(l <= t[0] + 0.5 <= r and u <= t[1] + 0.5 <= b for l, u, r, b in boxes)

    def _demolisher_boxes(
        self,
        center: tuple[float, float] | None = None,
        radius: float = 512.0,
    ) -> list[tuple[float, float, float, float]]:
        return self.perception.demolisher_boxes(surface=self.s.surface, center=center, radius=radius)

    def _center(self) -> tuple[float, float]:
        fb = (float(self.bm.state.x0), float(self.bm.state.B)) if self.bm is not None else (0.0, 0.0)
        return self.perception.agent_center(surface=self.s.surface, fallback=fb)

    def get_factory_dashboard(self) -> dict[str, Any]:
        args: dict[str, Any] = {"items": list(self.s.key_items), "surface": self.s.surface}
        if self.bm is not None and self.bm.state.lanes:
            args["lanes"] = lane_sample_positions(self.bm.state)
        st = self.bridge.call("get_state", args) or {}
        plans = []
        for p in self.dashboard_plans():
            done = sum(1 for s in p.steps if s.status in ("done", "submitted"))
            nxt = next((s.id for s in p.steps if s.status in ("pending", "waiting_research")), None)
            plans.append({"id": p.id, "product": p.product, "done": done, "total": len(p.steps), "next": nxt})
        ev = self.watcher.summary() if self.watcher else {"pending": (st.get("events") or {}).get("pending", 0)}
        return build_dashboard(
            DashInput(state=st, bus=self.bm.state if self.bm else None, events=ev, plans=plans),
            self.s.dashboard_token_budget,
        )

    def poll_events(self, max_events: int = 30, exclude_types: frozenset[str] | None = None) -> dict[str, Any]:
        if self.watcher is not None:
            self.watcher.poll_once()
            out = self.watcher.take(max_events, exclude_types=exclude_types)
        else:
            got = self.bridge.call("poll_events", {"max": max_events}) or {}
            out = {
                "events": [
                    {
                        "type": e.get("type"),
                        "tick": e.get("tick"),
                        **(e.get("data") or {}),
                        **({"count": e["count"]} if e.get("count", 1) > 1 else {}),
                    }
                    for e in got.get("events") or []
                ],
                "more": got.get("remaining", 0),
            }
        for ev in out.get("events") or []:
            if isinstance(ev, dict) and ev.get("type") == "research_finished":
                hint = self.upgrade_hint(lua_list(ev.get("unlocks")))
                if hint:
                    ev["hint"] = hint
        return out

    def upgrade_hint(self, unlocks: list[str]) -> str:
        new = [u for u in unlocks if u in UPGRADE_HINT_ENTITIES]
        if not new or self.bm is None:
            return ""
        return f"解锁 {'、'.join(new)}：可调 evolve_factory(action='upgrade_factory') 把 AI 已建产线原地换成新档"

    def scan_nearby_resources(self, radius: int = 128, center: tuple[float, float] | None = None) -> dict[str, Any]:
        c = center or self._center()
        origin = (float(self.bm.state.x0), float(self.bm.state.B)) if self.bm else c
        return self.perception.scan_nearby_resources(radius=radius, center=c, origin=origin, surface=self.s.surface)

    def audit_existing_factory(self, radius: int | None = None) -> dict[str, Any]:
        return self.perception.audit_existing_factory(radius=radius, center=self._center(), surface=self.s.surface)

    def find_supply_points(self, item_name: str) -> dict[str, Any]:
        return self.perception.find_supply_points(item_name, surface=self.s.surface)

    def read_map_tags(self) -> dict[str, Any]:
        return self.perception.read_map_tags(surface=self.s.surface)

    def hazard_status(self, surface: str | None = None) -> dict[str, Any]:
        return self.perception.hazard_status(surface=surface or self.s.surface)

    def planet_status(self, surface: str | None = None) -> dict[str, Any]:
        surf = (surface or self.s.surface).strip() or self.s.surface
        planet = canonical_planet(surf)
        prof = planet_profile(surf)
        pw = self.perception.power_status(surf)
        budget = self.perception.power_budget(surf)
        cap_w = power_capacity_w(budget, self.data) if budget else 0.0
        use_w = float(budget.get("use_w") or 0.0) if budget else 0.0
        snap = self.store.snapshot(surf)
        has_bus = any(d.kind == "bus" for d in snap.spatial.districts.values()) or (
            surf == self.s.surface and self.bm is not None
        )
        return {
            "surface": surf,
            "planet": planet,
            "active": surf == self.s.surface,
            "world_file": str(self.store.path_for(surf)),
            "has_bus": has_bus,
            "districts": len(snap.spatial.districts),
            "properties": self.data.surface_properties(surf),
            "profile": prof.model_dump(),
            "power": {
                "satisfaction": pw.get("satisfaction"),
                "capacity_mw": round(cap_w / 1e6, 2),
                "full_load_mw": round(use_w / 1e6, 2),
                "surface_solar_mult": budget.get("surface_solar_mult", prof.default_solar_mult),
            },
            "hazards": self.hazard_status(surf),
        }

    def pave_terrain(
        self,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        tile_item: str | None = None,
        build_mode: str | None = None,
    ) -> dict[str, Any]:
        if x1 <= x0 or y1 <= y0:
            raise CommandError("区域必须满足 x1 > x0 且 y1 > y0")
        mode = self._mode(build_mode)
        surf = self.s.surface
        planet = canonical_planet(surf)
        if tile_item == "stone-brick" and planet == "aquilo":
            raise CommandError("Aquilo 可融化冰面只能铺 concrete / refined-concrete，不能使用 stone-brick")
        if tile_item is None and planet == "aquilo":
            return pave_meltable_area(self.operations_context(), x0, y0, x1, y1, mode=mode)
        if tile_item in (CONCRETE_ITEM, "refined-concrete") and planet == "aquilo":
            return pave_meltable_area(self.operations_context(), x0, y0, x1, y1, mode=mode, concrete_item=tile_item)
        self.ensure_chunks(x0, y0, x1, y1)
        if tile_item is not None:
            pts = [[x, y] for y in range(y0, y1) for x in range(x0, x1)]
            payload: dict[str, Any] = {
                "tiles": pts, "tile_item": tile_item, "cliffs": [], "mode": mode,
                "agent": self.s.agent_id, "surface": surf,
            }
            out = self.bridge.call("terraform", payload) or {}
            return {"ok": True, "surface": surf, "mode": mode, "bom": {tile_item: len(pts)}, "stages": 1, "results": [out]}
        tiles: dict[tuple[int, int], str] = {}
        step = 192
        for ty in range(y0, y1, step):
            ey = min(y1, ty + step)
            for tx in range(x0, x1, step):
                ex = min(x1, tx + step)
                raw = self.bridge.call("scan_area", {"area": [[tx, ty], [ex, ey]], "surface": surf, "extended": True}) or {}
                gx0 = int(raw.get("x0", tx))
                gy0 = int(raw.get("y0", ty))
                for dy, row in enumerate(lua_list(raw.get("rows"))):
                    for dx, ch in enumerate(str(row)):
                        if ch in LIQUID_CHARS or ch in MELTABLE_CHARS:
                            tiles[(gx0 + dx, gy0 + dy)] = ch
        plan = planet_terrain_plan(surf, tiles)
        results = []
        for st in plan["stages"]:
            payload = {**st, "cliffs": st.get("cliffs", []), "mode": mode, "agent": self.s.agent_id, "surface": surf}
            results.append(self.bridge.call("terraform", payload) or {})
        return {"ok": True, "surface": surf, "mode": mode, "bom": plan["bom"], "stages": len(plan["stages"]), "results": results}

    def send_game_chat(self, message: str) -> dict[str, Any]:
        return self.bridge.call("chat_reply", {"message": message}) or {}

    def set_research(self, tech_name: str, mode: str = "append") -> dict[str, Any]:
        return self.bridge.call("set_research", {"tech": tech_name, "mode": mode}) or {}

    def control_agent(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.bridge.call("control_agent", {"id": self.s.agent_id, "action": action, "params": params or {}}) or {}

    def calculate_production(
        self,
        product: str,
        target_rate: float,
        machine_tier: str | float | None = None,
        belt_tier: float | None = None,
        modules: str = "none",
        beacons: int = 0,
    ) -> dict[str, Any]:
        offline = ""
        try:
            self._ensure_live()
        except Exception as ex:  # noqa: BLE001
            offline = f"游戏未连接，按内置原版数据计算（{str(ex)[:60]}）"
        asm: str | float = machine_tier if machine_tier is not None else self.tech.best("assembler", self.data)
        belt = belt_tier if belt_tier is not None else self.data.belts[self.tech.best("belt", self.data)].items_per_s
        bus_items = [ln.item for ln in self.bm.state.lanes] if self.bm else ["iron-plate", "copper-plate"]
        try:
            avail = sorted(m for m in self.data.modules if self.tech.recipe_enabled(m))
            r = _calc_prod(
                product, target_rate, asm, belt, bus_items, self.tech.best("furnace", self.data),
                self.data, modules=modules, module_items=avail, beacons=beacons, surface=self.s.surface,
            )
        except (SolverError, ValueError) as ex:
            raise CommandError(str(ex)) from ex
        return {
            "steps": [
                [s.recipe, s.machine, round(s.machines_exact, 2), s.machines]
                + ([f"{len(s.modules)}×{s.modules[0]}" if len(set(s.modules)) == 1 else "+".join(s.modules)] if s.modules else [])
                + ([f"{s.beacons}×beacon({len(s.beacon_modules)}×{s.beacon_modules[0]})"] if s.beacons and s.beacon_modules else [])
                for s in r.steps
            ],
            "inputs": {k: round(v, 3) for k, v in r.raw_inputs.items()},
            "belts": [[b.item, round(b.utilization * 100), b.belts_needed] for b in r.belts if b.utilization > 0.01],
            "byproducts": {k: round(v, 3) for k, v in r.byproducts.items()},
            "beacons": r.total_machines.get(BEACON, 0) or None,
            "power_mw": round(r.power_kw / 1000, 2),
            "warn": ([offline] if offline else []) + r.warnings[:5],
        }

    # ------------------------------------------------------------------
    # Phase-0 BurnerBootstrap（带 WorldStore 一次性移交）与 DeferredHook 刷新
    # ------------------------------------------------------------------

    def bootstrap_base(
        self,
        stage: str = "power",
        boilers: int = 4,
        target_rate: float = 0.5,
        target_labs: int = 4,
        verify_tech: str = "military",
    ) -> dict[str, Any]:
        out = self.power_macros.bootstrap_base(stage, boilers, target_rate, target_labs, verify_tech)
        if out.get("ok"):
            ctr = self._center()
            handoff = handoff_starter_to_world_store(
                self.store,
                self.s.surface,
                origin=(int(ctr[0]), int(ctr[1])),
                starter_power_mw=round(boilers * 1.8, 2),
            )
            out["starter_handoff"] = handoff
        return out

    def flush_hooks(self, on_event: str | None = None) -> dict[str, Any]:
        return self.hooks.flush(
            self.s.surface,
            on_event=on_event,
            rail_direct=self.rail,
            rail_network=self.rail_net,
            bridge=self.bridge,
            data=self.data,
        )

    def execute_units(
        self,
        units: list[ExecUnit],
        *,
        build_mode: str | None = None,
        wait_barrier: bool = False,
        step_timeout_s: float = 300.0,
    ) -> dict[str, Any]:
        return self.engine.execute_units(
            units,
            build_mode=build_mode,
            wait_barrier=wait_barrier,
            step_timeout_s=step_timeout_s,
        )

    # 组合子服务静态辅助暴露（便于外部/测试直接调用纯静态变换函数）
    _resolve_lane_refs = staticmethod(ExecutionEngine._resolve_lane_refs)
    _parse_tap_pos = staticmethod(PlanningCoordinator._parse_tap_pos)
    _power_block = staticmethod(PowerMacroService._power_block)
    _pump_ok = staticmethod(PowerMacroService._pump_ok)

    # ------------------------------------------------------------------
    # 组合子服务统一显式委托（无多重继承、无 Mixin 隐式耦合）
    # ------------------------------------------------------------------

    def __getattr__(self, name: str) -> Any:
        # 严格单向委托至 L8 已装配组合子服务（仅按明确清单查找，绝不动态挂属性）
        for svc_name in (
            "placement",
            "power_macros",
            "planning_coord",
            "defense_rail",
            "platform_coord",
            "engine",
            "retrofits",
            "endgame",
        ):
            svc = self.__dict__.get(svc_name)
            if svc is not None and hasattr(svc, name):
                return getattr(svc, name)
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")


def make_runtime(settings: Settings) -> FactoryRuntime:
    main = FactorioBridge(settings.rcon)
    watch = FactorioBridge(settings.rcon)
    return FactoryRuntime(settings, main, watch)
