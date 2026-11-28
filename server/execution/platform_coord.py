"""L8 太空平台协调服务（PlatformCoordinator）：太空平台规划、补给站机器人网串联、发射与航线调度。"""

from __future__ import annotations

import math
from typing import Any

from server.geometry.bus_layout import ModuleRec
from server.core.utils import CommandError
from server.execution.types import log
from server.rules.gamedata import lua_list
from server.planning import PlanError, Planner, compile_exec_units
from server.logistics.base import register_deferred_hook
from server.world import DeferredHook, entities_to_asset_records
from server.geometry.routers.robonet_geom import covers, linked, roboport_chain
from server.geometry.solver import SolverError
from server.geometry.templates.base import Entity
from server.geometry.templates.landing import PAD, PAD_MIN
from server.geometry.templates.platform import (
    ROBOPORT,
    STARTER_PACK,
    check_platform,
    depot_bars,
    platform_layout,
    platform_power,
    rockets_for,
)
from server.geometry.templates.utilities import ROCKET_PARTS
from server.operations.terrain_ops import add_terrain_step


class PlatformCoordinator:
    def __init__(self, rt: Any) -> None:
        self.rt = rt

    """太空平台地面补给站规划、着陆台协调、指令平台链、发射推进与时刻表管理。"""

    def plan_platform(self, layout: str = "basic", horizon_s: float = 3600.0, robots: int = 10,
                      reuse: bool = True, mine: bool = True, measure: bool = True,
                      power: str = "steam") -> dict[str, Any]:
        """太空平台的地面部分规划（不施工）：平台物料（起步包 + 布局里的地基和建筑）各按“清单数量 / horizon_s”
        保证产率，全部送进总线下的补给站（被动供货箱，限格），再保证 robots 个物流机器人放进补给站的指令平台。
        要先有发射井（plan_production('rocket-part', …)）。执行完用 launch_platform 发射。"""
        self.rt._ensure_live()
        bm = self.rt._need_bus()
        if not any(m.kind == "silo" for m in bm.state.modules):
            raise CommandError("还没有火箭发射井：先 plan_production('rocket-part', 0.05) 并执行，建好发射井再规划平台")
        try:
            lay = platform_layout(layout, self.rt.data)
        except ValueError as ex:
            raise CommandError(str(ex)) from ex
        errs = check_platform(lay, self.rt.data)
        if errs:
            raise CommandError(f"平台布局 {layout} 离线检查不过：{errs[:5]}")
        if horizon_s <= 0 or robots < 0:
            raise CommandError("horizon_s 要大于 0，robots 不能小于 0")
        bill = lay.bill(self.rt.data)
        bill[STARTER_PACK] = 1
        cargo = {it: max(n / horizon_s, 1e-4) for it, n in bill.items()}
        ctx, notes, pid = self.rt._plan_ctx(reuse, mine, "none", measure, power)
        landing, land_notes = self._landing_needs(lay.exports)
        try:
            plan = Planner(ctx).plan_depot(cargo, robots, depot_bars(bill), pid, landing=landing, counts=bill)
        except (PlanError, SolverError) as ex:
            raise CommandError(str(ex)) from ex
        if ctx.capability is not None:
            compile_exec_units(plan, ctx.capability)
        notes = notes + land_notes
        use_kw, gen_kw = platform_power(lay)
        if use_kw > gen_kw:
            notes.append(f"平台满载耗电约 {use_kw:.0f} kW，太阳能约 {gen_kw:.0f} kW（母星轨道按每块 180 kW 算）："
                         "满载时会降速，平时粉碎机多数在等料，够用")
        plan.product = f"platform:{layout}"
        add_terrain_step(self.rt.operations_context(), plan)
        rockets = rockets_for(bill)
        plan.warnings = notes + self.rt._check_ores(plan) + [
            f"平台 {layout} 要送上去：{bill}，约 {rockets} 枚火箭（起步包单独一枚，每枚 1 吨）；"
            f"发射井要攒够 {rockets * ROCKET_PARTS} 个火箭零件",
            "补给站建好后用 launch_platform：指令平台连到发射井、新建平台、画虚影；平台的起步包和施工材料由"
            "物流机器人装进发射井、发射井自动发射"] + plan.warnings
        plan.district_id = self.rt.active_district_id   # 记下计划所属领地，执行时切回这里
        self.rt.plans[pid] = plan
        self.rt._save()
        out = plan.brief()
        out["bill"] = bill
        out["rockets"] = rockets
        return out


    def _landing_pads(self) -> list[Entity]:
        """AI 建的货运着陆台（着陆台模块里的）。"""
        if self.rt.bm is None:
            return []
        return [e for m in self.rt.bm.state.modules if m.kind == "landing" for e in m.entities if e.name == PAD]

    def _landing_needs(self, exports: dict[str, float]) -> tuple[dict[str, float], list[str]]:
        """平台产出要不要新建着陆台：一颗星只能有一个着陆台。已有 AI 着陆台就不建（发射时给它加请求）；
        有玩家的着陆台就不建、也不动它（货不会自动上总线）。"""
        if not exports:
            return {}, []
        if self._landing_pads():
            return {}, [f"已有 AI 着陆台，不再建；发射时给它加 {sorted(exports)} 的请求（落下来的货只有着陆台模块那一种上总线）"]
        try:
            pads = lua_list((self.rt.bridge.call("landing_pads", {"surface": self.rt.s.surface}) or {}).get("pads"))
        except Exception as ex:  # noqa: BLE001 - 老版本 Mod 没有这个命令
            log.warning("读着陆台失败：%s", ex)
            pads = []
        if pads:
            p = pads[0]
            return {}, [f"这颗星已有一个着陆台（{p.get('x')}, {p.get('y')}，不是 AI 建的），一颗星只能有一个，没再建；"
                        f"{sorted(exports)} 不会自动落地上总线，要在那个着陆台上自己设请求"]
        return dict(exports), []

    def _platform_sites(self) -> tuple[list[Entity], list[Entity], ModuleRec]:
        """(补给站和链上的指令平台, AI 的发射井, 补给站产线)。"""
        bm = self.rt._need_bus()
        depot = next((m for m in reversed(bm.state.modules) if m.kind == "depot"), None)
        if depot is None:
            raise CommandError("还没有补给站：先 plan_platform 再 execute_plan")
        rps = [e for e in depot.entities if e.name == ROBOPORT]
        if not rps:
            raise CommandError(f"补给站 {depot.id} 里没有指令平台（规划时 robots=0）：机器人送不了货")
        silos = [e for m in bm.state.modules if m.kind == "silo" for e in m.entities if e.name == "rocket-silo"]
        if not silos:
            raise CommandError("没有 AI 建的火箭发射井")
        return rps, silos, depot

    def connect_depot(self, build_mode: str | None = None, apply: bool = True) -> dict[str, Any]:
        """补给站的物流网连到发射井：沿直线隔不到 48 格放指令平台（必要时补电线杆），直到盖住一座发射井。"""
        self.rt._ensure_live()
        rps, silos, depot = self._platform_sites()
        boxes = [(float(e.x), float(e.y), float(e.x + e.w), float(e.y + e.h)) for e in silos]
        # 以前的补给站和它们的指令平台链也算：新补给站接上已经连到发射井的网就不用再串一条
        rps = self._net_component(rps)
        if any(covers(r.center(), b) for r in rps for b in boxes):
            return {"ok": True, "linked": True, "added": 0}
        # 已经连到发射井的那张网（别的补给站和它们的链）：新链接上它就停
        alld = [e for m in self.rt._need_bus().state.modules if m.kind == "depot" for e in m.entities if e.name == ROBOPORT]
        seeds = [r for r in alld if any(covers(r.center(), b) for b in boxes)]
        joins = [r.center() for r in self._net_component(seeds)] if seeds else []
        start = min(rps, key=lambda r: min(math.dist(r.center(), ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)) for b in boxes))
        goal = min(boxes, key=lambda b: math.dist(start.center(), ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)))
        sx, sy = start.center()
        gx, gy = (goal[0] + goal[2]) / 2, (goal[1] + goal[3]) / 2
        pad = 40
        x0, x1 = int(min(sx, gx)) - pad, int(max(sx, gx)) + pad
        y0, y1 = int(min(sy, gy)) - pad, int(max(sy, gy)) + pad
        grid = self.rt.scan_grid(x0, y0, x1, y1)
        world = list(self.rt.fluids._world())
        blocked = grid.blocked_tiles(self.rt.s_margin()) | {t for e in world for t in e.tiles()}
        poles = [e for e in world if e.name in self.rt.data.poles]
        pole = self.rt.tech.best("pole", self.rt.data)
        mode = self.rt._mode(build_mode)
        for _ in range(4):
            chain = roboport_chain(self.rt.data, blocked, poles, start.center(), goal, pole, joins=joins)
            if chain is None:
                return {"ok": False, "reason": "补给站和发射井之间找不到放指令平台的空地（每隔 48 格内要一块 4x4 空地，还要接得上电）"}
            out: dict[str, Any] = {"entities": [[e.name, e.x, e.y] for e in chain]}
            pre = self.rt.bridge.call("check_placement", {"entities": self.rt._specs(chain), "mode": mode,
                                                       "surface": self.rt.s.surface}) or {}
            conflicts = lua_list(pre.get("conflicts"))
            if conflicts or int((pre.get("preflight") or {}).get("conflict", 0)):
                hit = {t for c in conflicts if isinstance(c, dict) and 1 <= int(c.get("i") or 0) <= len(chain)
                       for t in chain[int(c["i"]) - 1].tiles()}
                if not hit:
                    return {**out, "ok": False, "reason": "游戏里有东西挡着", "conflicts": conflicts[:10]}
                blocked |= hit
                continue
            if not apply:
                return {**out, "ok": True, "dry": True}
            sub = self.rt.bridge.call("build", {"entities": self.rt._specs(chain), "mode": mode, "label": f"robonet:{depot.id}",
                                             "atomic": True, "surface": self.rt.s.surface}) or {}
            if not sub.get("accepted"):
                return {**out, "ok": False, "reason": f"游戏拒绝施工：{sub.get('reason')}"}
            depot.entities.extend(chain)
            self.rt._save(
                upsert_assets=entities_to_asset_records(
                    chain,
                    owner="ai",
                    district_id=self.rt.active_district_id,
                    module_id=depot.id,
                )
            )
            return {**out, "ok": True, "linked": True, "added": sum(e.name == ROBOPORT for e in chain), "job": sub.get("job")}
        return {"ok": False, "reason": "换了 4 次位置都被游戏里的东西挡着"}

    def _net_component(self, seeds: list[Entity]) -> list[Entity]:
        """和 seeds 连成一张物流网的所有 AI 指令平台（各补给站里的、链上的）：中心相距 ≤ 48 格就相接。"""
        if self.rt.bm is None:
            return list(seeds)
        allr = [e for m in self.rt.bm.state.modules if m.kind == "depot" for e in m.entities if e.name == ROBOPORT]
        got = list(seeds)
        todo = list(seeds)
        while todo:
            r = todo.pop()
            for q in allr:
                if not any(q is g for g in got) and linked(r.center(), q.center()):
                    got.append(q)
                    todo.append(q)
        return got

    def launch_platform(self, name: str = "AI 平台 1", layout: str = "basic", planet: str | None = None,
                        build_mode: str | None = None) -> dict[str, Any]:
        """发射太空平台，可以反复调用推进：① 补给站物流网连到发射井（connect_depot）；② 新建平台（停在“等起步包”，
        物流网里有起步包时机器人装进发射井、自动发射）并打开 AI 发射井的自动请求；③ 枢纽出来以后在平台上画布局的虚影
        （枢纽缺材料自动向母星要，同样由机器人装货、自动发射，到货后平台自己施工）。"""
        from server.rules.surface_ctx import canonical_planet
        self.rt._ensure_live()
        target_planet = planet or canonical_planet(self.rt.s.surface)
        if target_planet == "space-platform":
            raise CommandError("不能在太空平台表面发射新平台，请先 switch_surface 切回行星表面或显式传入 planet")
        try:
            lay = platform_layout(layout, self.rt.data)
        except ValueError as ex:
            raise CommandError(str(ex)) from ex
        rps, silos, _ = self._platform_sites()
        net = self.connect_depot(build_mode)
        if not net.get("ok"):
            return {"ok": False, "stage": "connect_depot", **net}
        sp = [[e.x + e.w / 2, e.y + e.h / 2] for e in silos]
        made = self.rt.bridge.call("platform_create", {"name": name, "planet": target_planet, "silos": sp,
                                                    "surface": self.rt.s.surface}) or {}
        out: dict[str, Any] = {"ok": True, "network": net, "platform": made}
        gh = self.rt.bridge.call("platform_ghosts", {"name": name, **lay.ghost_spec()}) or {}
        out["ghosts"] = gh
        if not gh.get("ready"):
            # 注册声明式 DeferredHook：枢纽落成后由 L8 ExecutionEngine / flush_hooks 自动补画平台虚影
            hook = DeferredHook(
                hook_id=f"platform:{name}:hub_ready",
                on="hub_ready",
                action="draw_platform_ghosts",
                params={"name": name, "layout": layout, "planet": target_planet},
            )
            register_deferred_hook(self.rt.store, self.rt.s.surface, hook)
            out["deferred_hook"] = hook.hook_id
            out["next"] = (f"平台 {name} 在等起步包（{made.get('state')}）：已登记自动钩子 {hook.hook_id}；"
                           "补给站箱子里有起步包、物流网连到发射井、发射井有一枚备好的火箭时会自动发射，"
                           "枢纽落成后 execute_plan / flush_hooks 会自动画虚影")
        else:
            out["next"] = "虚影已画，枢纽会向母星要材料、平台自己施工；用 platform_status 看进度"
        if lay.exports:
            pads = self._landing_pads()
            if pads:
                out["landing"] = self.rt.bridge.call("landing_request", {
                    "surface": self.rt.s.surface, "pads": [list(e.center()) for e in pads], "planet": target_planet,
                    "items": {it: PAD_MIN for it in lay.exports}}) or {}
            else:
                out["landing"] = {"skipped": "没有 AI 着陆台：平台产出留在枢纽里"}
        out["status"] = self.platform_status(name)
        return out

    def platform_status(self, name: str = "AI 平台 1") -> dict[str, Any]:
        """平台阶段、地基/虚影/建筑数、枢纽库存、收集器状态；补给站物流网的机器人和库存；AI 发射井的状态和请求目标。"""
        self.rt._ensure_live()
        try:
            rps, silos, depot = self._platform_sites()
        except CommandError:
            rps, silos, depot = [], [], None
        st = self.rt.bridge.call("platform_status", {"name": name, "surface": self.rt.s.surface,
                                                  "silos": [[e.x + e.w / 2, e.y + e.h / 2] for e in silos]}) or {}
        if rps:
            st["network"] = self.rt.bridge.call("platform_network", {"surface": self.rt.s.surface,
                                                                 "roboports": [list(r.center()) for r in rps]})
        try:
            pads = lua_list((self.rt.bridge.call("landing_pads", {"surface": self.rt.s.surface}) or {}).get("pads"))
        except Exception:  # noqa: BLE001 - 老版本 Mod
            pads = []
        if pads:
            st["landing"] = pads
        return st

    def set_platform_schedule(self, name: str, schedule: list[dict[str, Any]],
                              paused: bool | None = None) -> dict[str, Any]:
        """配置太空平台航线时刻表（站点列表 + 可选暂停/发船 paused 标志）。"""
        args: dict[str, Any] = {"name": name, "records": schedule, "schedule": schedule}
        if paused is not None:
            args["paused"] = bool(paused)
        return self.rt.bridge.call("platform_schedule", args) or {}

    def setup_interplanetary_route(
        self,
        name: str,
        from_planet: str,
        to_planet: str,
        items: dict[str, int],
        layout_hint: str | None = None,
        wait_ticks: int = 1800,
        paused: bool = False,
    ) -> dict[str, Any]:
        """一站式配置太空平台跨星球货运航线：
        1. 校验起止行星与货单合法性，并按平台实况/布局档位检查阿奎罗与内行星航行安全（炮塔/核聚变/推进器告警）；
        2. 调用 platform_requests 为平台枢纽配置从 from_planet 轨道进口 items 的物流请求；
        3. 查询目标星 to_planet 的 AI 货运着陆台并下发 landing_request（若无 AI 着陆台则清晰告警、绝不改玩家着陆台）；
        4. 生成 2 站 Factorio 2.1 自动时刻表（from_planet 装满或超时发船 → to_planet 卸空或无活动返航）并下发。"""
        from server.rules.surface_ctx import canonical_planet

        valid_planets = ("nauvis", "vulcanus", "fulgora", "gleba", "aquilo")
        if not isinstance(name, str) or not name.strip():
            raise CommandError("平台名不能为空")
        src = (from_planet or "").strip().lower()
        dst = (to_planet or "").strip().lower()
        if src not in valid_planets:
            raise CommandError(f"起点星球无效：{from_planet!r}，可选 {', '.join(valid_planets)}")
        if dst not in valid_planets:
            raise CommandError(f"终点星球无效：{to_planet!r}，可选 {', '.join(valid_planets)}")
        if src == dst:
            raise CommandError(f"起点与终点不能是同一颗星球（{src}）")
        if not isinstance(items, dict) or not items:
            raise CommandError("跨星运货清单 items 不能为空")
        clean_items: dict[str, int] = {}
        for it, cnt in items.items():
            if not isinstance(it, str) or not it.strip():
                raise CommandError(f"物品名无效：{it!r}")
            try:
                n = int(cnt)
            except (TypeError, ValueError) as ex:
                raise CommandError(f"物品 {it} 的数量无效：{cnt!r}") from ex
            if n <= 0:
                raise CommandError(f"物品 {it} 的运输数量必须大于 0（当前 {n}）")
            clean_items[it.strip()] = n
        if wait_ticks < 0:
            raise CommandError("wait_ticks 不能小于 0")

        self.rt._ensure_live()
        warnings: list[str] = []

        # 1) 检查平台实况与跨星安全前置条件
        st = self.rt.bridge.call("platform_status", {
            "name": name, "surface": self.rt.s.surface, "silos": [],
        }) or {}
        if st.get("exists") is False:
            raise CommandError(f"平台 {name} 尚未创建，请先调用 launch_platform 建好平台")
        hub_ready = bool(st.get("hub"))
        if st.get("exists") is True and not hub_ready:
            warnings.append(f"平台 {name} 枢纽尚未建成（state={st.get('state')}），请求可能待枢纽就绪后才生效")

        turrets = st.get("turrets") or {}
        ents = st.get("entities") or {}
        thrusters = int(st.get("thrusters") or 0)
        if hub_ready and thrusters <= 0:
            warnings.append(f"平台 {name} 当前未检测到推进器（thruster=0），将无法自主跨星航行")

        hint = (layout_hint or "").strip().lower()
        if src == "aquilo" or dst == "aquilo":
            has_rocket = (
                int(turrets.get("rocket") or 0) > 0
                or int(ents.get("rocket-turret") or 0) > 0
                or hint in ("aquilo_cruiser", "shattered_dreadnought")
            )
            has_heavy_power = (
                int(ents.get("nuclear-reactor") or 0) > 0
                or int(ents.get("fusion-reactor") or 0) > 0
                or hint in ("aquilo_cruiser", "shattered_dreadnought")
            )
            if (hub_ready and not has_rocket) or hint in ("basic", "science", "inner_freighter"):
                warnings.append(
                    "安全告警：阿奎罗（Aquilo）航线存在大型小行星，平台缺少火箭炮塔（rocket-turret），"
                    "建议改用 aquilo_cruiser 或 shattered_dreadnought 模板"
                )
            if (hub_ready and not has_heavy_power) or hint in ("basic", "science", "inner_freighter"):
                warnings.append(
                    "安全告警：阿奎罗轨道光照仅 1%，平台缺少核反应堆或聚变反应堆，太阳能供电严重不足"
                )
        else:
            has_defense = (
                int(turrets.get("gun") or 0) > 0
                or int(turrets.get("rocket") or 0) > 0
                or int(turrets.get("laser") or 0) > 0
                or int(ents.get("gun-turret") or 0) > 0
                or int(ents.get("rocket-turret") or 0) > 0
                or hint in ("inner_freighter", "aquilo_cruiser", "shattered_dreadnought")
            )
            if (hub_ready and not has_defense) or hint in ("basic", "science"):
                warnings.append(
                    f"安全告警：跨星航线 {src}→{dst} 存在中型小行星，平台缺少炮塔防线，"
                    "建议先部署 inner_freighter 及以上武装舰"
                )

        # 2) 配置平台枢纽从 from_planet 进口的物流请求
        requests_res = self.rt.bridge.call("platform_requests", {
            "name": name,
            "planet": src,
            "items": clean_items,
            "clear_group": f"fai:{src}->{dst}",
        }) or {}

        # 3) 配置目标星 AI 货运着陆台的轨道进口请求（严格保护玩家着陆台）
        pads_raw = self.rt.bridge.call("landing_pads", {"surface": dst}) or {}
        all_pads = lua_list(pads_raw.get("pads"))
        ai_pads = [p for p in all_pads if isinstance(p, dict) and p.get("ai")]
        pad_coords: list[list[float]] = [
            [float(p["x"]), float(p["y"])] for p in ai_pads if "x" in p and "y" in p
        ]
        if not pad_coords and dst == canonical_planet(self.rt.s.surface):
            local_pads = self._landing_pads()
            if local_pads:
                pad_coords = [list(e.center()) for e in local_pads]

        if pad_coords:
            landing_res = self.rt.bridge.call("landing_request", {
                "surface": dst,
                "pads": pad_coords,
                "planet": dst,
                "items": clean_items,
            }) or {}
        elif all_pads:
            warnings.append(
                f"目标星球 {dst} 仅检测到非 AI 货运着陆台，按人类建筑保护未自动修改，"
                f"请手动在该着陆台设置 {sorted(clean_items)} 的轨道进口请求"
            )
            landing_res = {"ok": False, "skipped": "non_ai_pad_only", "pads": len(all_pads)}
        else:
            warnings.append(
                f"目标星球 {dst} 尚未建造货运着陆台（cargo-landing-pad），平台运抵后货物将暂留在枢纽内"
            )
            landing_res = {"ok": False, "skipped": "no_landing_pad", "pads": 0}

        # 4) 构造 Factorio 2.1 双站往返自动时刻表
        load_conds: list[dict[str, Any]] = [
            {
                "type": "item_count",
                "compare_type": "and",
                "condition": {
                    "first_signal": {"type": "item", "name": it},
                    "comparator": ">=",
                    "constant": cnt,
                },
            }
            for it, cnt in sorted(clean_items.items())
        ]
        unload_conds: list[dict[str, Any]] = [
            {
                "type": "item_count",
                "compare_type": "and",
                "condition": {
                    "first_signal": {"type": "item", "name": it},
                    "comparator": "=",
                    "constant": 0,
                },
            }
            for it in sorted(clean_items)
        ]
        if wait_ticks > 0:
            load_conds.append({"type": "inactivity", "compare_type": "or", "ticks": int(wait_ticks)})
            unload_conds.append({"type": "inactivity", "compare_type": "or", "ticks": int(wait_ticks)})

        schedule: list[dict[str, Any]] = [
            {"station": src, "wait_conditions": load_conds},
            {"station": dst, "wait_conditions": unload_conds},
        ]
        schedule_res = self.set_platform_schedule(name, schedule, paused=paused)

        ok = bool(requests_res.get("ok", True)) and bool(schedule_res.get("ok", True))
        return {
            "ok": ok,
            "name": name,
            "from_planet": src,
            "to_planet": dst,
            "items": clean_items,
            "requests": requests_res,
            "landing": landing_res,
            "schedule": {**schedule_res, "records": schedule},
            "warnings": warnings,
        }
