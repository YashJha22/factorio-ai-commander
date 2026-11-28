"""L8 防御与铁路协调服务（DefenseRailCoordinator）：火车远矿物流、虚影查询与全行星防御运维。"""

from __future__ import annotations

from typing import Any

from server.operations import defense as dfn
from server.core.utils import CommandError
from server.rules.gamedata import lua_list
from server.logistics.mining import SupplyError
from server.geometry.templates.base import Entity, N


class DefenseRailCoordinator:
    def __init__(self, rt: Any) -> None:
        self.rt = rt

    """远矿火车物流、建造虚影状态与全行星防御规划/补弹/补建/维修。"""

    def build_rail_supply(self, resource: str, rate: float = 15.0, max_radius: int = 2048,
                          wagons: int = 2, min_dist: float = 0.0, build_mode: str | None = None,
                          elevated: str = "auto", allow_foundation: bool = False,
                          signals: bool = False) -> dict[str, Any]:
        """用 1-N-1 双向货运/液罐列车把远矿或远距流体（最远 max_radius 格）运到主总线：
        - 固体原矿/煤/废料：总线南侧建原矿入口 + 卸货站与短送料带，远矿建装货站与采矿机；
        - 流体（原油/水/熔岩/重油/氨溶液/锂卤水/氟气等）：总线外建流体接收储罐 + 液罐卸货站与短管线，远源建液罐装货站与抽油机/抽水机；
        elevated 可选 auto / always / never；allow_foundation=True 允许深油海/熔岩打地基立墩；signals=True 沿地面直轨成对加装双向信号灯。"""
        self.rt._ensure_live()
        bm = self.rt._need_bus()
        mode = self.rt._mode(build_mode)
        belt = bm.state.belt_now
        pole = self.rt.tech.best("pole", self.rt.data)
        mid = self.rt._new_id(f"rail-{resource}")
        if self.rt.data.is_fluid(resource):
            from server.geometry.templates.utilities import FluidTankSpec, build_fluid_tank
            lay = build_fluid_tank(FluidTankSpec(fluid=resource, rate=rate, pole=pole), self.rt.data)
            placed = self.rt.place_detached(lay, mid, "fluid_tank", mode)
            if not placed.ok:
                raise CommandError(f"总线外建流体接收罐失败：{placed.reason}")
        else:
            from server.geometry.templates.raw_lane import RawLaneSpec, build_raw_lane
            lay = build_raw_lane(RawLaneSpec(item=resource, rate=rate, belt=belt, pole=pole), self.rt.data)
            placed = self.rt.place_module(lay, mid, "raw_lane", mode)
            if not placed.ok:
                raise CommandError(f"总线建原矿入口失败：{placed.reason}")
        p = placed.external[0]
        rec = self.rt._need_bus().state.module(mid)
        anchors = [(e.x, e.y) for e in rec.entities if e.name in self.rt.data.poles]
        try:
            rail = self.rt.rail.supply(
                f"rail:{mid}:in", resource, (int(p["at"][0]), int(p["at"][1])), int(p.get("d", N)),
                float(rate), anchors, mode, belt, max_radius=max_radius, wagons=wagons, min_dist=min_dist,
                elevated=elevated, allow_foundation=allow_foundation, signals=signals,
            )
        except SupplyError as ex:
            raise CommandError(str(ex)) from ex
        return {"ok": True, "module": mid, "x": placed.x, "rail": rail}

    def activate_trains(self, build_mode: str | None = None) -> dict[str, Any]:
        """激活 ghost / character 模式下等待机车建成的铁路线（含 1-N-1 专线与双轨干线网）：写入自动时刻表、补发燃料请求或派角色加油并切自动运行。"""
        self.rt._ensure_live()
        mode = self.rt._mode(build_mode) if build_mode is not None else None
        out = self.rt.rail.activate_pending_trains(build_mode=mode)
        rail_net = getattr(self.rt, "rail_net", None)
        if rail_net is not None:
            net_res = rail_net.activate_pending_trains(build_mode=mode)
            if net_res.get("activated") or net_res.get("pending") or net_res.get("failed"):
                out["network"] = net_res
        return out

    def trains_status(self) -> dict[str, Any]:
        """查询当前地表全部列车、车站与 AI 已建铁路线状态（含液罐车厢、流体载量与待激活队列）。"""
        self.rt._ensure_live()
        live = self.rt.bridge.call("trains_status", {"surface": self.rt.s.surface}) or {}
        lines = [{
            "id": r.id, "item": r.item, "is_fluid": r.is_fluid, "load": r.load_station, "unload": r.unload_station,
            "wagons": r.wagons, "length": r.length_tiles, "turns": r.turns, "signals": r.signals,
            "train_activated": r.train_activated,
        } for r in self.rt.rail.recs.values()]
        pending = [{
            "id": r.id, "item": r.item, "is_fluid": r.is_fluid, "mode": r.pending_mode,
            "load": r.load_station, "unload": r.unload_station,
            "pos": list(r.train_pos) if r.train_pos else None,
        } for r in self.rt.rail.recs.values() if not r.train_activated]
        return {
            "trains": lua_list(live.get("trains")),
            "stops": lua_list(live.get("stops")),
            "ai_lines": lines,
            "pending_activation": pending,
        }

    def ghost_status(self, plan_id: str | None = None) -> dict[str, Any]:
        """查询 AI 未完工的建造虚影与待送插件/弹药代理（item-request-proxy）；传 plan_id 只看该计划的施工任务。"""
        self.rt._ensure_live()
        args: dict[str, Any] = {"surface": self.rt.s.surface}
        if plan_id is not None:
            plan = self.rt.find_plan(plan_id)
            if plan is None:
                raise CommandError(f"没有计划 {plan_id}")
            jobs = sorted({
                int(jid)
                for s in plan.steps
                for jid in (s.jobs if s.jobs else ([s.job] if s.job is not None else []))
            })
            args["jobs"] = jobs
        return self.rt.bridge.call("ghost_status", args) or {}

    # ------------------------------------------------------------------ 防御工事

    def plan_defense(self, threat_radius: float = dfn.THREAT_R, spacing: int | None = None,
                     ammo: int = dfn.AMMO_FILL, walls: bool = False, turret: str | None = None,
                     wall_layers: int = 1, gates: bool = True, radar: bool | None = None,
                     flamethrower: bool = False, dedupe: bool = True,
                     artillery: bool = False, mode: str | None = None,
                     allow_explosive: bool = False) -> dict[str, Any]:
        """给 AI 建的产线就地设防（不施工，支持全行星自动分发）：
        - Nauvis / Gleba：机枪/激光/混合/特斯拉/火箭/重炮/火焰炮塔 + 连续石墙与闸门（Gleba 踩踏者默认无墙）+ 雷达；
        - Fulgora（或 mode='lightning'）：全站避雷网（lightning-rod / lightning-collector）；
        - Aquilo（或 mode='thermal'）：全站加热塔 + 热管防冻网；
        - Space Platform（或 mode='platform'）：小行星防线；
        - Vulcanus（或 mode='demolisher'）：毁灭者领地告警。
        artillery=True 在内侧加装重炮炮塔；allow_explosive=True 允许火箭炮塔装爆炸火箭（默认普通火箭防友伤）。"""
        self.rt._ensure_live()
        self.rt.refresh_game_data()
        pid = self.rt.new_plan_id()
        try:
            plan = dfn.plan_defense(
                self.rt.operations_context(), pid, threat_radius, spacing, ammo, walls, turret=turret,
                wall_layers=wall_layers, gates=gates, radar=radar, flamethrower=flamethrower, dedupe=dedupe,
                artillery=artillery, mode=mode, allow_explosive=allow_explosive,
            )
        except ValueError as ex:
            raise CommandError(str(ex)) from ex
        plan.district_id = self.rt.active_district_id   # 记下计划所属领地，执行时切回这里
        self.rt.plans[pid] = plan
        self.rt._save()
        return plan.brief()

    def plan_demolisher_killbox(self, target_x: float, target_y: float, tier: str = "auto",
                                count: int | None = None) -> dict[str, Any]:
        """在火山星毁灭者领地外缘构筑集中火力杀伤阵（railgun 电磁炮一字排阵或高密机枪阵；目标在领地内自动外推至边界外）。"""
        self.rt._ensure_live()
        pid = self.rt.new_plan_id()
        try:
            plan = dfn.plan_demolisher_killbox(
                self.rt.operations_context(), pid, (target_x, target_y), tier=tier, count=count
            )
        except ValueError as ex:
            raise CommandError(str(ex)) from ex
        plan.district_id = self.rt.active_district_id   # 记下计划所属领地，执行时切回这里
        self.rt.plans[pid] = plan
        self.rt._save()
        return plan.brief()

    def defense_status(self, low: int = 10) -> dict[str, Any]:
        """AI 炮塔（按机枪/激光/火焰分类）、石墙/闸门/雷达数、未通电激光/无油火焰、弹药统计、受损清单、战损与击杀。"""
        r = self.rt.bridge.call("turret_status", {"min": low, "surface": self.rt.s.surface}) or {}
        tur = lua_list(r.get("turrets"))
        ammo = [int(t["ammo"]) for t in tur if t.get("ammo") is not None]
        damaged_tur = sum(1 for t in tur if float(t.get("hp") or 1) < 1)
        damaged_all = int(r.get("damaged") if r.get("damaged") is not None else damaged_tur)
        return {
            "turrets": len(tur),
            "by_type": r.get("by_type") or {
                "gun": sum(1 for t in tur if t.get("name") == dfn.TURRET),
                "laser": sum(1 for t in tur if t.get("name") == dfn.LASER),
                "flamethrower": sum(1 for t in tur if t.get("name") == dfn.FLAMER),
                "tesla": sum(1 for t in tur if t.get("name") == dfn.TESLA),
                "rocket": sum(1 for t in tur if t.get("name") == dfn.ROCKET),
                "railgun": sum(1 for t in tur if t.get("name") == dfn.RAILGUN),
                "artillery": sum(1 for t in tur if t.get("name") == dfn.ARTILLERY),
            },
            "walls": int(r.get("walls") or 0),
            "gates": int(r.get("gates") or 0),
            "radars": int(r.get("radars") or 0),
            "lightning_attractors": int(r.get("lightning_attractors") or 0),
            "unpowered_lasers": int(r.get("unpowered_lasers") or 0),
            "unpowered_electric": int(r.get("unpowered_electric", r.get("unpowered_lasers") or 0) or 0),
            "unfueled_flamers": int(r.get("unfueled_flamers") or 0),
            "low": int(r.get("low") or 0),
            "ghosts": int(r.get("ghosts") or 0),
            "wall_ghosts": int(r.get("wall_ghosts") or 0),
            "ammo_total": sum(ammo),
            "ammo_min": min(ammo) if ammo else None,
            "damaged": damaged_all,
            "damaged_list": lua_list(r.get("damaged_list")),
            "lost": r.get("lost") or {},
            "kills": int(r.get("kills") or 0),
        }

    def _defense_agent_id(self) -> str:
        """若玩家已显式配置激活的 defender 虚拟工程师，则优先就近派给 defender（不打断 builder），否则回退默认 agent_id（绝不自动补建）。"""
        swarm = getattr(self.rt, "swarm", None)
        if swarm is not None:
            roster = swarm.list_roster(surface=self.rt.s.surface)
            if any(r.get("role") == "defender" and r.get("active", True) for r in roster):
                try:
                    anchor = (float(self.rt.bm.state.x0), float(self.rt.bm.state.B)) if self.rt.bm is not None else (0.0, 0.0)
                    pick = swarm.pick_agent_for("repair_defense", anchor, surface=self.rt.s.surface)
                    if pick.get("ok") and pick.get("agent_id"):
                        return str(pick["agent_id"])
                except Exception:  # noqa: BLE001
                    pass
        return self.rt.s.agent_id

    def repair_defense(self, build_mode: str | None = None, all_entities: bool = False) -> dict[str, Any]:
        """维修受损的 AI 防御设施（all_entities=True 含全部 AI 建筑）：instant 直接回满血；
        character 派 AI 工程师带维修包逐个维修（自动从材料箱取或手搓维修包）；ghost 汇报待机器人维修数量。"""
        mode = self.rt._mode(build_mode)
        return self.rt.bridge.call("repair_defense", {
            "mode": mode, "all": bool(all_entities), "agent": self._defense_agent_id(), "surface": self.rt.s.surface,
        }) or {}

    def resupply_turrets(self, min_ammo: int = 20, fill: int = dfn.AMMO_FILL, build_mode: str | None = None,
                         item: str | None = None, rebuild: bool = True, repair: bool = False,
                         upgrade_ammo: bool = False) -> dict[str, Any]:
        """弹药少于 min_ammo 的 AI 炮塔补到 fill（upgrade_ammo=True 时将低级弹匣原地换成更高级弹匣）：
        instant 直接塞、ghost 下物品请求、character 派 AI 角色背过去；rebuild=True 时按原位补建全部被拆的炮塔/墙/闸门/雷达/电杆；
        repair=True 时顺带维修受损防御设施。"""
        mode = self.rt._mode(build_mode)
        if item is None:
            self.rt.refresh_game_data()        # 按已解锁的科技挑弹匣（没刷新时科技状态是“全解锁”，会挑成铀弹）
        op_ctx = self.rt.operations_context()
        best_ammo = item or dfn.ammo_item(op_ctx)
        rearm_args: dict[str, Any] = {
            "item": best_ammo, "min": min_ammo, "fill": fill,
            "mode": mode, "agent": self._defense_agent_id(), "surface": self.rt.s.surface,
        }
        if item is None:
            ibt = dfn.rearm_items_by_turret(op_ctx, gun_item=best_ammo, gun_min=min_ammo, gun_fill=fill)
            if len(ibt) > 1:
                rearm_args["items_by_turret"] = ibt
        if upgrade_ammo:
            rearm_args["upgrade_ammo"] = True
        out = self.rt.bridge.call("rearm_turrets", rearm_args) or {}
        if rebuild:
            ents: list[Entity] = []
            for p in self.rt.plans.values():
                for st in p.steps:
                    if st.kind == "defense" and st.status in ("submitted", "done"):
                        ents += dfn.step_entities(
                            op_ctx, st, fill_override=int(fill),
                            ammo_override=(best_ammo if upgrade_ammo else None),
                        )
            if ents:
                sub = self.rt.bridge.call("build", {"entities": self.rt._specs(ents), "mode": mode, "label": "defense-rebuild",
                                                 "atomic": False, "surface": self.rt.s.surface}) or {}
                if mode in ("instant", "ghost") and sub.get("job") is not None:
                    self.rt._wait_job(int(sub["job"]))
                pre = sub.get("preflight") or {}
                out["rebuilt"] = int(pre.get("ok") or 0)
                out["rebuild_blocked"] = int(pre.get("conflict") or 0)
                if sub.get("job") is not None:
                    out["rebuild_job"] = sub.get("job")
        if repair:
            out["repair"] = self.repair_defense(build_mode=mode)
        return out

    def maintain_defense(self, min_ammo: int = 20, fill: int = dfn.AMMO_FILL, build_mode: str | None = None,
                         item: str | None = None, rebuild: bool = True, repair: bool = True,
                         upgrade_ammo: bool = False) -> dict[str, Any]:
        """一站式防御维护：补弹（可选升级弹匣）+ 战损全量补建 + 受损维修。"""
        return self.resupply_turrets(
            min_ammo=min_ammo, fill=fill, build_mode=build_mode, item=item,
            rebuild=rebuild, repair=repair, upgrade_ammo=upgrade_ammo,
        )
