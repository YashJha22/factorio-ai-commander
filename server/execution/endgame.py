"""后期大佬级模块化与集群指挥 Mixin（Stage 2~4 总装接线）。

将以下 5 大后期子系统以薄适配层挂接到 `Commander`：
1. Stage 2：全自动 Bot 商业街（`plan_mall`）、Bot 单元生产（`plan_bot_production`）、凸形蜂窝无人机指令网（`build_robonet_grid`）；
2. Stage 3A：4~8 座插件塔夹心阵（`build_high_beacon_block`）、液态金属管道总管与就地铸造（`build_molten_foundry`）；
3. Stage 3B：严格隔离的独立品质循环洗炼块（`plan_quality_upcycle`）；
4. Stage 4A：双轨右行多车铁路干线网（`build_rail_network_station`、`build_rail_network_segment`、`dispatch_network_train`、`rail_network_status`）；
5. Stage 4B：玩家自主决定数量与分工的多 AI 虚拟工程师集群（`manage_engineers`、`engineer_swarm_status`）。
"""

from __future__ import annotations

from typing import Any

from server.execution.swarm import EngineerSwarm, SwarmError
from server.core.utils import CommandError
from server.planning.models import PlanContext
from server.planning.bot_district import (
    plan_bot_production as _plan_bot_production,
    plan_mall as _plan_mall,
)
from server.logistics.rail_network import RailNetworkError, RailNetworkManager
from server.geometry.routers.robonet_geom import (
    build_robonet_grid as _build_robonet_grid,
    build_swarm_feeder as _build_swarm_feeder,
)
from server.rules.surface_ctx import canonical_planet, planet_profile
from server.geometry.templates.base import Layout, Tile
from server.geometry.templates.bot_cell import BotCellError
from server.geometry.templates.molten_bus import (
    CASTING_RECIPES,
    LocalCastingSpec,
    MoltenBusError,
    MoltenSmelterSpec,
    build_local_casting_block,
    build_molten_smelter,
)
from server.geometry.templates.pro_beacons import (
    HighBeaconError,
    HighBeaconSpec,
    build_high_beacon_block as _build_high_beacon_block,
    verify_beacon_coverage,
)
from server.geometry.templates.quality_upcycle import (
    QualityUpcycleError,
    QualityUpcycleSpec,
    build_quality_upcycle_block,
)
from server.operations.terrain_ops import LIQUID_CHARS


class EndgameService:
    def __init__(self, rt: Any) -> None:
        self.rt = rt

    """后期模块化生产、蜂窝无人机网、双轨多车铁路与玩家主权工程师集群。"""

    def _rail_net(self) -> RailNetworkManager:
        mgr: RailNetworkManager | None = getattr(self.rt, "rail_net", None)
        if mgr is None:
            mgr = RailNetworkManager(self.rt)  # type: ignore[arg-type]
            self.rt.rail_net = mgr
        return mgr

    def _swarm(self) -> EngineerSwarm:
        sw: EngineerSwarm | None = getattr(self.rt, "swarm", None)
        if sw is None:
            sw = EngineerSwarm(self.rt, self.rt.s, state_root=self.rt._root_state_file.parent)
            self.rt.swarm = sw
        return sw

    def _endgame_ctx(self, *, power_ok: bool = True) -> Any:
        bus = self.rt.bm.state if self.rt.bm is not None else None
        return PlanContext(
            data=self.rt.data,
            tech=self.rt.tech,
            bus=bus,
            power_ok=power_ok,
            surface=self.rt.s.surface,
            capability=self.rt.capability_profile(),
        )

    def _endgame_id(self, prefix: str) -> str:
        """优先复用主总线编号器；无主总线的纯 Bot/孤岛星球独立自增编号，不强迫建主总线。"""
        if self.rt.bm is not None:
            return self.rt._new_id(prefix)
        seq = int(getattr(self.rt, "_endgame_seq", 0)) + 1
        self.rt._endgame_seq = seq
        return f"{prefix}-{seq}"

    def _deploy_detached_or_direct(
        self,
        lay: Layout,
        mid: str,
        kind: str,
        build_mode: str | None = None,
        at: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """若已有总线则走 `place_detached` 自动选空地并记入状态，否则直接按指定原点或 (0, 0) 下发施工。"""
        if self.rt.bm is not None and at is None:
            return self.rt.place_detached(lay, mid, kind, build_mode).model_dump()
        ox, oy = at if at is not None else (0, 0)
        moved = lay.moved(ox, oy)
        mode = self.rt._mode(build_mode)
        res = self.rt.bridge.call("build", {
            "entities": self.rt._specs(moved.entities),
            "mode": mode,
            "label": mid,
            "atomic": False,
            "surface": self.rt.s.surface,
        }) or {}
        if mode in ("instant", "ghost") and res.get("job") is not None:
            self.rt._wait_job(int(res["job"]))
        return {
            "ok": True,
            "id": mid,
            "kind": kind,
            "at": [ox, oy],
            "entities": len(moved.entities),
            "mode": mode,
            "job": res.get("job") or res.get("id"),
            "preflight": res.get("preflight"),
        }

    # -----------------------------------------------------------------------
    # Stage 2：Bot 商业街、Bot 单元生产、凸形蜂窝无人机指令网
    # -----------------------------------------------------------------------

    def plan_mall(
        self,
        tier: str = "mid",
        items: list[str] | None = None,
        cols: int = 8,
        include_feeder: bool = False,
        logistic_target: int = 200,
        construction_target: int = 100,
        build: bool = False,
        build_mode: str | None = None,
    ) -> dict[str, Any]:
        """规划（并可选立即建造）全自动 Bot 商业街（early / mid / late / space_age 四档）。"""
        self.rt._ensure_live()
        ctx = self._endgame_ctx()
        try:
            plan = _plan_mall(
                ctx,
                self.rt.data,
                tier=tier,  # type: ignore[arg-type]
                items=items,
                cols=cols,
                include_feeder=include_feeder,
                logistic_target=logistic_target,
                construction_target=construction_target,
            )
        except (BotCellError, ValueError) as ex:
            raise CommandError(str(ex)) from ex

        out = plan.brief()
        out["steps"] = plan.steps
        out["bom"] = plan.bom
        if build:
            if not plan.ready:
                out["built"] = False
                out["note"] = "商业街前置科技未解锁或条件未满足，未自动下发施工"
                return out
            mid = self._endgame_id(f"mall_{tier}")
            out["deploy"] = self._deploy_detached_or_direct(plan.layout, mid, "bot_mall", build_mode)
            if plan.feeder_layout is not None:
                fid = self._endgame_id("swarm_feeder")
                out["feeder_deploy"] = self._deploy_detached_or_direct(
                    plan.feeder_layout, fid, "bot_cell", build_mode
                )
            out["built"] = True
        return out

    def plan_bot_production(
        self,
        product: str,
        rate: float = 0.5,
        beacons: int = 0,
        stock_limit: int | None = None,
        quality: str | None = None,
        build: bool = False,
        build_mode: str | None = None,
    ) -> dict[str, Any]:
        """规划（并可选立即建造）单个产物的蓝红箱 Bot 模块化单元（无线物流网限产、支持 Gleba 清腐与 Aquilo 防冻）。"""
        self.rt._ensure_live()
        ctx = self._endgame_ctx()
        b_val: Any = beacons if beacons in (0, 1, 4) else (4 if beacons > 1 else 0)
        try:
            plan = _plan_bot_production(
                ctx,
                self.rt.data,
                product,
                rate,
                beacons=b_val,
                stock_limit=stock_limit,
                quality=quality,
            )
        except (BotCellError, ValueError) as ex:
            raise CommandError(str(ex)) from ex

        out = plan.brief()
        out["steps"] = plan.steps
        out["bom"] = plan.bom
        if build:
            if not plan.ready:
                out["built"] = False
                out["note"] = "前置科技未解锁或指令网未覆盖，未自动下发施工"
                return out
            mid = self._endgame_id(f"bot_{product}")
            out["deploy"] = self._deploy_detached_or_direct(plan.layout, mid, "bot_cell", build_mode)
            out["built"] = True
        return out

    def build_robonet_grid(
        self,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        spacing: int = 48,
        charging_cluster: int = 2,
        storage_chests: int = 6,
        include_feeder: bool = False,
        logistic_target: int = 200,
        construction_target: int = 100,
        build_mode: str | None = None,
    ) -> dict[str, Any]:
        """为指定矩形工业区 [x0, x1)×[y0, y1) 铺设凸形蜂窝无人机指令网（委托 L6 RoboLogistics 强制执行 C1 与 SpatialRegistry）。"""
        self.rt._ensure_live()
        plan_res = self.rt.robonet.plan_robonet_grid(
            x0,
            y0,
            x1,
            y1,
            spacing=spacing,
            charging_cluster=charging_cluster,
            storage_chests=storage_chests,
            include_feeder=include_feeder,
            logistic_target=logistic_target,
            construction_target=construction_target,
        )
        grid_lay = plan_res.pop("layout")
        feeder_lay = plan_res.pop("feeder_layout", None)
        out: dict[str, Any] = dict(plan_res)
        if not out.get("ok"):
            out["built"] = False
            return out

        mode = self.rt._mode(build_mode)
        mid = self._endgame_id("robonet")
        b_res = self._deploy_detached_or_direct(grid_lay, mid, "bot_cell", mode, at=(0, 0))
        out["built"] = True
        out["mode"] = mode
        out["job"] = b_res.get("job")
        out["entities"] = len(grid_lay.entities)
        if include_feeder and feeder_lay is not None:
            f_res = self._deploy_detached_or_direct(feeder_lay, self._endgame_id("swarm_feeder"), "bot_cell", mode, at=(0, 0))
            out["feeder_job"] = f_res.get("job")
            out["feeder_entities"] = len(feeder_lay.entities)
        return out

    # -----------------------------------------------------------------------
    # Stage 3A & 3B：4~8 插件塔夹心阵、液态金属铸造、独立品质循环洗炼
    # -----------------------------------------------------------------------

    def build_high_beacon_block(
        self,
        recipe: str,
        rate: float | None = None,
        machines: int | None = None,
        machine: str = "assembling-machine-3",
        beacons_per_machine: int = 8,
        feeding: str = "belt",
        build: bool = False,
        build_mode: str | None = None,
    ) -> dict[str, Any]:
        """生成（并可选建造）4~8 座插件塔双排夹心阵，精确按 Factorio 2.1 `1.5/√n` 递减公式核算速度与耗电。"""
        self.rt._ensure_live()
        prof = planet_profile(self.rt.s.surface)
        pole = "substation" if "substation" in self.rt.data.poles and self.rt.tech.recipe_enabled("substation") else "medium-electric-pole"
        try:
            spec = HighBeaconSpec(
                recipe=recipe,
                machine=machine,
                machines=machines,
                rate=rate if (rate is not None or machines is not None) else 15.0,
                beacons_per_machine=beacons_per_machine,
                feeding=feeding,  # type: ignore[arg-type]
                pole=pole,
                aquilo_heat=prof.requires_heat,
            )
            lay = _build_high_beacon_block(spec, self.rt.data)
            cov = verify_beacon_coverage(lay, self.rt.data, expected_beacons=beacons_per_machine)
        except (HighBeaconError, ValueError) as ex:
            raise CommandError(str(ex)) from ex

        out: dict[str, Any] = {
            "ok": cov.ok,
            "recipe": recipe,
            "machine": machine,
            "beacons_per_machine": beacons_per_machine,
            "feeding": feeding,
            "machines": lay.info.get("machines"),
            "beacons": lay.info.get("beacons"),
            "rate": lay.info.get("rate"),
            "power_kw": lay.info.get("power_kw"),
            "coverage_ok": cov.ok,
            "coverage_issues": cov.issues,
            "size": list(lay.size()),
            "entities": len(lay.entities),
            "bom": lay.count(),
            "warnings": list(lay.warnings),
        }
        if build:
            mid = self._endgame_id(f"hb_{recipe}")
            out["deploy"] = self._deploy_detached_or_direct(lay, mid, "high_beacon", build_mode)
            out["built"] = True
        return out

    def build_molten_foundry(
        self,
        product: str,
        rate: float = 45.0,
        mode: str = "auto",
        source: str = "auto",
        beacons_per_machine: int = 0,
        feeding: str = "belt",
        build: bool = False,
        build_mode: str | None = None,
    ) -> dict[str, Any]:
        """生成（并可选建造）液态金属管道总管铸造厂：`molten-iron`/`molten-copper` 熔炼站或就地直铸块（铁板/铜板/钢/齿轮/铜线/LDS）。"""
        self.rt._ensure_live()
        surf = self.rt.s.surface
        prof = planet_profile(surf)
        eff_mode = mode.strip().lower()
        if eff_mode == "auto":
            if product in ("iron", "copper", "molten-iron", "molten-copper"):
                eff_mode = "smelter"
            elif product in CASTING_RECIPES:
                eff_mode = "casting"
            else:
                raise CommandError(
                    f"无法自动识别 {product!r}：熔炼请填 molten-iron/molten-copper，就地铸造支持 {sorted(CASTING_RECIPES)}"
                )
        try:
            if eff_mode == "smelter":
                metal = product if product in ("iron", "copper", "molten-iron", "molten-copper") else "molten-iron"
                lay = build_molten_smelter(
                    MoltenSmelterSpec(
                        metal=metal,  # type: ignore[arg-type]
                        source=source,  # type: ignore[arg-type]
                        surface=surf,
                        rate=rate,
                        beacons_per_machine=beacons_per_machine,
                        feeding=feeding,  # type: ignore[arg-type]
                        aquilo_heat=prof.requires_heat,
                    ),
                    self.rt.data,
                )
                step_kind = "molten_smelter"
            elif eff_mode == "casting":
                lay = build_local_casting_block(
                    LocalCastingSpec(
                        product=product,
                        rate=rate,
                        beacons_per_machine=beacons_per_machine,
                        feeding=feeding,  # type: ignore[arg-type]
                        aquilo_heat=prof.requires_heat,
                    ),
                    self.rt.data,
                )
                step_kind = "local_casting"
            else:
                raise CommandError(f"mode 只能是 auto/smelter/casting，收到 {mode!r}")
        except (MoltenBusError, HighBeaconError, ValueError) as ex:
            raise CommandError(str(ex)) from ex

        out: dict[str, Any] = {
            "ok": True,
            "mode": eff_mode,
            "product": product,
            "surface": surf,
            "info": dict(lay.info),
            "size": list(lay.size()),
            "entities": len(lay.entities),
            "bom": lay.count(),
            "warnings": list(lay.warnings),
        }
        if build:
            mid = self._endgame_id(f"molten_{product}")
            out["deploy"] = self._deploy_detached_or_direct(lay, mid, step_kind, build_mode)
            out["built"] = True
        return out

    def plan_quality_upcycle(
        self,
        recipe: str,
        target_quality: str = "legendary",
        target_rate: float = 0.05,
        output_cap: int = 50,
        machine: str | None = None,
        quality_module: str | None = None,
        module_quality: str = "normal",
        include_roboport: bool = True,
        build: bool = False,
        build_mode: str | None = None,
    ) -> dict[str, Any]:
        """规划（并可选建造）严格与主总线隔离的独立品质循环洗炼块（分档制造 + Recycler 回收 + 精确马尔可夫原料倍数估算）。"""
        self.rt._ensure_live()
        prof = planet_profile(self.rt.s.surface)
        try:
            spec = QualityUpcycleSpec(
                recipe=recipe,
                target_quality=target_quality,  # type: ignore[arg-type]
                target_rate=target_rate,
                output_cap=output_cap,
                machine=machine,
                quality_module=quality_module,
                module_quality=module_quality,  # type: ignore[arg-type]
                include_roboport=include_roboport,
                aquilo_heat=prof.requires_heat,
            )
            lay = build_quality_upcycle_block(spec, self.rt.data)
        except (QualityUpcycleError, ValueError) as ex:
            raise CommandError(str(ex)) from ex

        out: dict[str, Any] = {
            "ok": True,
            "recipe": recipe,
            "product": lay.info.get("product"),
            "machine": lay.info.get("machine"),
            "target_quality": target_quality,
            "target_rate": target_rate,
            "output_cap": output_cap,
            "isolated": True,
            "raw_input_multiplier": lay.info.get("raw_input_multiplier"),
            "crafter_counts": lay.info.get("crafter_counts"),
            "recycler_counts": lay.info.get("recycler_counts"),
            "estimate": lay.info.get("estimate"),
            "power_kw": lay.info.get("power_kw"),
            "size": list(lay.size()),
            "entities": len(lay.entities),
            "bom": lay.count(),
            "warnings": list(lay.warnings),
        }
        if build:
            mid = self._endgame_id(f"upcycle_{recipe}_{target_quality}")
            out["deploy"] = self._deploy_detached_or_direct(lay, mid, "quality_upcycle", build_mode)
            out["built"] = True
        return out

    # -----------------------------------------------------------------------
    # Stage 4A：双轨右行多车铁路干线网（同名供需站 + 动态限车 + 2.1 加油中断）
    # -----------------------------------------------------------------------

    def build_rail_network_station(
        self,
        kind: str,
        item: str | None = None,
        x: int | None = None,
        y: int | None = None,
        wagons: int = 2,
        max_trains: int = 2,
        fuel_item: str = "auto",
        station_name: str | None = None,
        build_mode: str | None = None,
    ) -> dict[str, Any]:
        """建造双轨多车干线同名站台：kind='load'（[L] 物品）/ 'unload'（[U] 物品）/ 'refuel'（[Refuel]），带动态 trains_limit 电路。"""
        self.rt._ensure_live()
        at = (int(x), int(y)) if (x is not None and y is not None) else None
        try:
            return self._rail_net().build_station(
                kind,  # type: ignore[arg-type]
                item,
                at=at,
                wagons=wagons,
                max_trains=max_trains,
                fuel_item=fuel_item,
                station_name=station_name,
                build_mode=build_mode,
            )
        except (RailNetworkError, ValueError) as ex:
            raise CommandError(str(ex)) from ex

    def build_rail_network_segment(
        self,
        kind: str,
        x: int,
        y: int,
        length: int = 32,
        direction: str = "E",
        build_mode: str | None = None,
    ) -> dict[str, Any]:
        """建造双轨右行（RHD）铁路干线积木：kind='straight' / 'curve_right' / 'curve_left' / 't_junction'。"""
        self.rt._ensure_live()
        try:
            return self._rail_net().build_track_block(
                kind,  # type: ignore[arg-type]
                (int(x), int(y)),
                length=length,
                direction=direction,
                build_mode=build_mode,
            )
        except (RailNetworkError, ValueError) as ex:
            raise CommandError(str(ex)) from ex

    def dispatch_network_train(
        self,
        item: str,
        count: int = 1,
        wagons: int | None = None,
        fuel_item: str = "auto",
        fuel_threshold: int | None = None,
        enable_refuel_interrupt: bool = True,
        build_mode: str | None = None,
    ) -> dict[str, Any]:
        """向双轨干线网同名供需站投放单向快车（1-2 / 1-4），自动挂载 Factorio 2.1 低燃料 [Refuel] 中断与列车分组。"""
        self.rt._ensure_live()
        try:
            return self._rail_net().dispatch_train(
                item,
                count=count,
                wagons=wagons,
                fuel_item=fuel_item,
                fuel_threshold=fuel_threshold,
                enable_refuel_interrupt=enable_refuel_interrupt,
                build_mode=build_mode,
            )
        except (RailNetworkError, ValueError) as ex:
            raise CommandError(str(ex)) from ex

    def rail_network_status(self, low_fuel_threshold: int = 20) -> dict[str, Any]:
        """查看双轨干线网全部同名站台（[L]/[U]/[Refuel]）、动态 trains_limit、在途/等待/缺油列车汇总。"""
        self.rt._ensure_live()
        try:
            return self._rail_net().status(low_fuel_threshold=low_fuel_threshold)
        except (RailNetworkError, ValueError) as ex:
            raise CommandError(str(ex)) from ex

    # -----------------------------------------------------------------------
    # Stage 4B：玩家自主控制的多 AI 虚拟工程师集群（严禁擅自自动生成）
    # -----------------------------------------------------------------------

    def manage_engineers(
        self,
        action: str,
        roster: list[dict[str, Any]] | None = None,
        agent_id: str | None = None,
        count: int | None = None,
        role: str | None = None,
        task: str | None = None,
        zone: str | None = None,
        area: list[float] | None = None,
        surface: str | None = None,
        active: bool | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """玩家自主编组与管理多名零作弊 AI 虚拟工程师（开几个、各干什么完全由玩家显式指定）。

        action:
        - status：查看当前全部虚拟工程师花名册、职能、任务、坐标与忙碌状态；
        - configure：按玩家给出的 roster 列表（[{id, role, task, zone, area}]）创建/同步工程师集群（replace=True 替换旧花名册）；
        - spawn：按显式 roster 或显式 count + role（builder/defender/logistics/explorer/custom）+ task/zone 生成玩家指定的工程师；
        - add：新增 1 名指定 agent_id、role 与 task/zone 的虚拟工程师；
        - assign：动态调整已有工程师的 role / task / zone / area / active 开关；
        - remove：撤回并移除指定 agent_id 的虚拟工程师（自动取消其孤儿施工任务）。
        """
        self.rt._ensure_live()
        act = (action or "").strip().lower()
        sw = self._swarm()
        try:
            if act == "status":
                return sw.swarm_status(surface=surface)
            if act == "configure":
                return sw.configure_engineers(roster, surface=surface, replace=replace)
            if act == "spawn":
                return sw.spawn_engineers(
                    roster=roster,
                    count=count,
                    role=role,
                    task=task or "",
                    zone=zone or "",
                    area=area,
                    surface=surface,
                )
            if act == "add":
                if not agent_id or not role:
                    raise SwarmError("add 操作必须同时显式指定 agent_id 与 role")
                return sw.add_engineer(
                    agent_id,
                    role,
                    task=task or "",
                    zone=zone or "",
                    area=area,
                    surface=surface,
                )
            if act == "assign":
                if not agent_id:
                    raise SwarmError("assign 操作必须指定 agent_id")
                return sw.assign_engineer(
                    agent_id,
                    role=role,
                    task=task,
                    zone=zone,
                    area=area,
                    active=active,
                    surface=surface,
                )
            if act == "remove":
                if not agent_id:
                    raise SwarmError("remove 操作必须指定 agent_id")
                return sw.remove_engineer(agent_id, surface=surface)
            raise SwarmError(f"不支持的 action={action!r}，可选：status / configure / spawn / add / assign / remove")
        except (SwarmError, ValueError) as ex:
            raise CommandError(str(ex)) from ex

    def engineer_swarm_status(self, surface: str | None = None) -> dict[str, Any]:
        """查看玩家已编组的全部 AI 虚拟工程师花名册、职能、任务、位置、血量与防抢单任务锁状态。"""
        self.rt._ensure_live()
        try:
            return self._swarm().swarm_status(surface=surface)
        except (SwarmError, ValueError) as ex:
            raise CommandError(str(ex)) from ex
