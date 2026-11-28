"""L8 快捷建造宏与全星球发电设施部署服务（PowerMacroService）。"""

from __future__ import annotations

import heapq
import math
from typing import Any

from server.core.utils import CommandError
from server.perception.scanner import FREE, SITE_FREE, Grid
from server.planning.models import PlanContext
from server.rules.gamedata import lua_list
from server.planning import make_plan, module_layout
from server.geometry.templates.base import OPPOSITE, E, Entity, Layout, N, S, Tile, W, add, make
from server.geometry.templates.nuclear import build_nuclear, nuclear_spec_for_mw
from server.geometry.templates.solar import build_solar, solar_spec_for_kw
from server.world import WorldTransaction, entities_to_asset_records


class PowerMacroService:
    def __init__(self, rt: Any) -> None:
        self.rt = rt

    """档位解析、冶炼/单产线宏建造、全星球电站放置与电线杆自动寻路接线。"""

    def _tier(self, kind: str, given: str | float | None) -> str:
        """档位参数：None/"auto" 取已解锁最好档；组装机可写速度 0.5/0.75/1.25，传送带可写每秒物品数。"""
        if given is None or given == "auto":
            return self.rt.tech.best(kind, self.rt.data)
        if isinstance(given, str):
            try:
                given = float(given)
            except ValueError:
                return given
        if kind == "assembler":
            nominal = {0.5: "assembling-machine-1", 0.75: "assembling-machine-2", 1.25: "assembling-machine-3"}
            if float(given) in nominal:
                return nominal[float(given)]
            for name in ("assembling-machine-1", "assembling-machine-2", "assembling-machine-3"):
                m = self.rt.data.machines.get(name)
                if m is not None and abs(m.speed - float(given)) < 1e-6:
                    return name
            raise CommandError(f"没有速度为 {given} 的组装机")
        if kind == "belt":
            try:
                return self.rt.data.belt_by_throughput(float(given))
            except KeyError as ex:
                raise CommandError(str(ex)) from ex
        raise CommandError(f"{kind} 档位要写建筑名")

    def build_smelting_line(self, resource: str, target_belts: float = 1.0, furnace_tier: str | None = None,
                            build_mode: str | None = None, modules: str = "none",
                            beacons: bool = False) -> dict[str, Any]:
        """冶炼阵列：resource 可写矿或板（iron-ore / iron-plate / stone），target_belts 是成品占几条总线带。
        furnace_tier 可填 stone-furnace / steel-furnace / electric-furnace；开 modules/beacons 且已解锁电炉时自动用电炉。"""
        self.rt._ensure_live()
        bm = self.rt._need_bus()
        product = {"iron-ore": "iron-plate", "copper-ore": "copper-plate", "stone": "stone-brick"}.get(resource, resource)
        rate = target_belts * self.rt.data.belts[bm.state.belt_now].items_per_s
        from server.geometry.templates.smelting import furnaces_for
        if furnace_tier is None and (beacons or modules != "none") and self.rt.tech.recipe_enabled("electric-furnace"):
            furnace = "electric-furnace"
        else:
            furnace = self._tier("furnace", furnace_tier)
        avail = sorted(m for m in self.rt.data.modules if self.rt.tech.recipe_enabled(m))
        fmods = self.rt.data.pick_modules(furnace, product, modules, avail)
        use_b = bool(beacons and self.rt.data.can_beacon(furnace))
        bmods = self.rt.data.pick_beacon_modules(avail, "efficiency" if modules == "efficiency" else "speed") if use_b else []
        use_b = bool(use_b and bmods)
        params = {"product": product,
                  "furnaces": furnaces_for(product, rate, furnace, self.rt.data, modules=fmods, beacons=use_b, beacon_modules=bmods),
                  "furnace": furnace, "belt": bm.state.belt_now, "inserter": self.rt.tech.best("inserter", self.rt.data),
                  "pole": bm.state.pole,
                  **({"modules": fmods} if fmods else {}),
                  **({"beacons": True, "beacon_modules": bmods} if use_b else {})}
        lay = module_layout("smelting", params, self.rt.data)
        target = self.rt.head_feed_target(product)
        if target is None:
            mid = self._new_id(product)
            return self.rt.place_module(lay, mid, "smelting", build_mode).model_dump()
        # 有车道在等车道头供料（西端外部来料、已有取料口、没人送）：建在那条总线西端外、接到车道头
        prev = self.rt.active_district_id
        switched = target["district_id"] != prev
        if switched:
            self.rt.switch_district(target["district_id"])
        try:
            retry = self.rt.retry_head_feeder(target, build_mode)
            if retry is not None:
                return retry
            mid = self._new_id(product)
            return self.rt.place_head_feeder(lay, mid, "smelting", target, build_mode)
        finally:
            if switched:
                self.rt.switch_district(prev)

    def build_production_module(self, product: str, target_rate: float, machine_tier: str | float | None = None,
                                belt_tier: float | None = None, build_mode: str | None = None,
                                modules: str = "none", beacons: bool = False) -> dict[str, Any]:
        """单个产线：自动选模板（绿板直插/炼钢直插/组装机阵列/流体模块），从总线取料、产物回总线。缺的上游车道会报出来。"""
        self.rt._ensure_live()
        bm = self.rt._need_bus()
        # 只建这一个产线、从总线现有车道取料：不开专用车道（上游缺的只报出来）
        ctx = PlanContext(data=self.rt.data, tech=self.rt.tech, bus=bm.state, power_ok=True, blocks=False,
                          modules=modules, beacons=beacons, surface=self.rt.s.surface)
        planner_plan = make_plan(ctx, product, target_rate, plan_id="single")
        main = [s for s in planner_plan.steps if s.item == product and s.kind not in ("research", "external_lane")]
        if not main:
            raise CommandError(f"{product} 没有可用模板")
        # 超过一条带时规划器拆成了几个相同的模块（同一物品多条带），都建
        last = main[-1]
        steps = [s for s in main if s.kind == last.kind]
        for step in steps:
            if machine_tier is not None and "assembler" in step.params:
                step.params["assembler"] = self._tier("assembler", machine_tier)
            if belt_tier is not None and "belt" in step.params:
                step.params["belt"] = self._tier("belt", belt_tier)
        upstream = [s.title for s in planner_plan.steps if all(s is not t for t in steps) and s.kind != "research"]
        outs = []
        for step in steps:
            outs.append(self.rt._exec_step(step, build_mode))
            if not outs[-1].get("ok", True):
                break
        out = outs[0] if len(outs) == 1 else {"ok": all(o.get("ok", True) for o in outs), "parts": outs,
                                               "note": f"超过一条带，拆成 {len(steps)} 个模块"}
        out["upstream_missing"] = upstream
        if planner_plan.research.techs:
            out["research_needed"] = planner_plan.research.techs
        return out

    def _record_power_ledger(self, gid: str, mw: float) -> None:
        if mw <= 0 or not hasattr(self.rt, "store"):
            return
        self.rt.store.commit(
            WorldTransaction(
                description=f"record_power:{gid}",
                upsert_generators_mw={gid: round(float(mw), 4)},
                has_prerequisite_power_step=True,
            ),
            surface=self.rt.s.surface,
        )

    def build_power_block(self, target_mw: float, build_mode: str | None = None, kind: str = "steam") -> dict[str, Any]:
        """kind = steam：最近的岸边建一组蒸汽电站；solar：总线外空地上建全天恒定供 target_mw 的太阳能场；
        nuclear：总线外空地建 40 MW（1×1）、160 MW（2×1）或 480 MW（2×2）核电站并自动拉水管接岸边，燃料口按返回坐标接入（完整链用 plan_nuclear）。"""
        self.rt._ensure_live()
        if kind == "solar":
            if target_mw <= 0:
                raise CommandError("target_mw 要大于 0")
            spec = solar_spec_for_kw(target_mw * 1000)
            lay = build_solar(spec, self.rt.data)
            mid = self._new_id("solar")
            res = self.rt.place_detached(lay, mid, "solar", build_mode)
            out = res.model_dump()
            out.update({"panels": spec.panels, "accumulators": spec.accumulators, "avg_kw": lay.info["avg_kw"]})
            if res.ok:
                self._record_power_ledger(f"power:direct:{mid}", float(lay.info["avg_kw"]) / 1000.0)
            return out
        if kind == "nuclear":
            if target_mw <= 0:
                raise CommandError("target_mw 要大于 0")
            belt = self.rt.bm.state.belt_now if self.rt.bm else self.rt.tech.best("belt", self.rt.data)
            ins = self.rt.tech.best("inserter", self.rt.data)
            pole = self.rt.tech.best("pole", self.rt.data)
            spec = nuclear_spec_for_mw(target_mw, belt=belt, inserter=ins, pole=pole)
            lay = build_nuclear(spec, self.rt.data)
            mid = self._new_id("nuclear")
            res = self.rt.place_detached(lay, mid, "nuclear", build_mode)
            out = res.model_dump()
            out.update({"reactors": spec.reactors, "heat_exchangers": lay.info["heat_exchangers"],
                        "turbines": lay.info["turbines"], "max_mw": lay.info["max_mw"]})
            if res.ok:
                self._record_power_ledger(f"power:direct:{mid}", float(lay.info["max_mw"]))
                rec = self.rt._need_bus().state.module(mid)
                anchors = [(e.x, e.y) for e in rec.entities if e.name in self.rt.data.poles]
                wport = next((p for p in res.external if p.get("port") == "water"), None)
                if wport is not None:
                    out["water"] = self.rt.fluids.supply(f"nuclear:{mid}:water", "water",
                                                      (int(wport["at"][0]), int(wport["at"][1])),
                                                      float(wport.get("rate", 0.0)), anchors,
                                                      self.rt._mode(build_mode), pole)
                fport = next((p for p in res.external if p.get("port") == "fuel"), None)
                if fport is not None:
                    out["fuel_port"] = fport
                if target_mw > float(lay.info["max_mw"]) + 1e-6:
                    out["note"] = f"单座 2×2 核电站额定 {lay.info['max_mw']:g} MW，已建一座，其余再调用一次"
            return out
        if kind == "auto":
            surf = (self.rt.s.surface or "nauvis").lower()
            if surf == "vulcanus":
                kind = "vulcanus_acid"
            elif surf == "fulgora":
                kind = "fulgora_lightning"
            elif surf == "gleba":
                kind = "heating_tower"
            elif surf == "aquilo":
                kind = "fusion" if self.rt.tech.recipe_enabled("fusion-reactor") else "heating_tower"
            else:
                kind = "steam"
        if kind in ("vulcanus_acid", "heating_tower", "fulgora_lightning", "fusion"):
            if target_mw <= 0:
                raise CommandError("target_mw 要大于 0")
            from server.geometry.templates.sa_power import (
                build_fulgora_lightning_power,
                build_fusion_power,
                build_heating_tower_power,
                build_vulcanus_acid_power,
            )
            belt = self.rt.bm.state.belt_now if self.rt.bm else self.rt.tech.best("belt", self.rt.data)
            ins = self.rt.tech.best("inserter", self.rt.data)
            pole = self.rt.tech.best("pole", self.rt.data)
            step_kind = f"{kind}_power"
            if kind == "vulcanus_acid":
                lay = build_vulcanus_acid_power(target_mw, self.rt.data, belt=belt, inserter=ins, pole=pole)
            elif kind == "heating_tower":
                lay = build_heating_tower_power(
                    target_mw, self.rt.data, belt=belt, inserter=ins, pole=pole,
                    aquilo_heat=(self.rt.s.surface or "").lower() == "aquilo",
                )
            elif kind == "fulgora_lightning":
                coll = self.rt.tech.recipe_enabled("lightning-collector")
                lay = build_fulgora_lightning_power(target_mw, self.rt.data, use_collector=coll)
            else:
                lay = build_fusion_power(
                    target_mw, self.rt.data, belt=belt, inserter=ins, pole=pole,
                    aquilo_heat=(self.rt.s.surface or "").lower() == "aquilo",
                )
            mid = self._new_id(kind)
            res = self.rt.place_detached(lay, mid, step_kind, build_mode)
            out = res.model_dump()
            out.update({"kind": step_kind, **{k: v for k, v in lay.info.items() if k != "kind"}})
            if res.ok and lay.info.get("max_mw"):
                self._record_power_ledger(f"power:direct:{mid}", float(lay.info["max_mw"]))
            return out
        if kind != "steam":
            raise CommandError(f"kind 只能是 steam、solar、nuclear、vulcanus_acid、heating_tower、fulgora_lightning、fusion 或 auto，不是 {kind}")
        from server.geometry.templates.utilities import boilers_for_mw, steam_ratio
        cap = int(steam_ratio(self.rt.data)["boilers_per_pump"] + 1e-9)
        want = boilers_for_mw(target_mw, self.rt.data)
        boilers = min(want, cap)
        out = self._place_power({"boilers": boilers, "pole": self.rt.tech.best("pole", self.rt.data)}, build_mode)
        if out.get("ok"):
            steam_mw = boilers * 2.0 * self.rt.data.power.steam_engine.max_power_w / 1e6
            px, py = out.get("pump", [0, 0])
            self._record_power_ledger(f"power:direct:steam:{px}:{py}", steam_mw)
        if want > cap:
            out["note"] = f"{target_mw} MW 需要 {want} 台锅炉，一组电站最多 {cap} 台，已建一组，剩下的再调用一次"
        return out

    def _new_id(self, base: str) -> str:
        bm = self.rt._need_bus()
        used = {m.id for m in bm.state.modules + bm.state.detached}
        k = 1
        while f"{base}-{k}" in used:
            k += 1
        return f"{base}-{k}"

    @staticmethod
    def _power_block(lay: Layout, d: int, px: int, py: int) -> Layout:
        """把朝北的电站模板转到抽水机朝 d，再平移到抽水机落在 (px, py)。"""
        r = lay.rotated(d // 4)
        pump = next(e for e in r.entities if e.name == "offshore-pump")
        return r.moved(px - pump.x, py - pump.y)

    @staticmethod
    def _pump_ok(g: Grid, t: Tile, d: int) -> bool:
        """2.1.24 抽水机放置规则（实测）：本格是陆地，正前方一格和它左右两格都是对应流体海。"""
        if g.at(t) not in FREE:
            return False
        f = add(t, d)
        side = E if d in (N, S) else S
        return all(g.at(x) in ("~", "L", "O", "D", "I", "W") for x in (f, add(f, side), add(f, OPPOSITE[side])))

    def _place_power(self, params: dict[str, Any], build_mode: str | None) -> dict[str, Any]:
        """电站：找离总线最近的岸边，抽水机朝水落在水边（模板按需转四个方向），再拉一串电线杆接到总线电网。"""
        mode = self.rt._mode(build_mode)
        lay = module_layout("power", params, self.rt.data)
        reach = 30 + max(lay.size()) + 2
        c = self.rt._center() if self.rt.bm is None else (float(self.rt.bm.state.x0), float(self.rt.bm.state.B))
        # 先找总线起点附近的岸；工厂大了起点一带挤满，再找总线东头附近的（2026-11-24 实机：起点 12 个岸点都放不下）
        centers = [c]
        if self.rt.bm is not None and self.rt.bm.state.end_x - c[0] > 256:
            centers.append((float(self.rt.bm.state.end_x), float(self.rt.bm.state.B)))
        shores: list[dict[str, Any]] = []
        seen: set[tuple[int, int]] = set()
        for cx, cy in centers:
            water = self.rt.bridge.call("scan_water", {"center": {"x": cx, "y": cy}, "radius": 256, "limit": 12,
                                                    "surface": self.rt.s.surface}) or {}
            for sh in lua_list(water.get("shores")):
                k = (int(math.floor(sh["pos"]["x"])), int(math.floor(sh["pos"]["y"])))
                if k not in seen:
                    seen.add(k)
                    shores.append(sh)
        if not shores:
            return {"ok": False, "reason": "总线起点和东头附近 256 格内都没有水"}
        _, no_ai = self.rt._zones()
        # 总线预留区（正在执行的计划后面还要加的车道往北变宽、往东的槽位）：电站和它的燃料口都不能占
        keep = [tuple(float(v) for v in k) for k in self.rt.supplier.keepout()]
        ports = self.rt.supplier.port_reserve()
        tried = 0
        for sh in shores:
            sx, sy = int(math.floor(sh["pos"]["x"])), int(math.floor(sh["pos"]["y"]))
            g = self.rt.scan_grid(sx - reach, sy - reach, sx + reach, sy + reach)
            # 候选：抽水机格在岸边、朝水；布局整体（除抽水机）落在陆地上；离岸点近的先试
            cands = sorted(((abs(dx) + abs(dy), sx + dx, sy + dy, d) for dy in range(-30, 31) for dx in range(-30, 31)
                            for d in (N, E, S, W) if self._pump_ok(g, (sx + dx, sy + dy), d)))
            for _, px, py, d in cands:
                moved = self._power_block(lay, d, px, py)
                tiles = [t for e in moved.entities if e.name != "offshore-pump" for t in e.tiles()]
                if any(g.at(t) not in SITE_FREE or self.rt._in_boxes(t, no_ai) or t in ports for t in tiles):
                    continue
                if keep and any(self.rt._in_boxes(t, keep) for t in
                                [t for e in moved.entities for t in e.tiles()] +
                                [p.outside() for p in moved.ports if p.kind == "in"]):
                    continue
                tried += 1
                pre = self.rt.bridge.call("check_placement", {"entities": self.rt._specs(moved.entities), "mode": mode,
                                                           "surface": self.rt.s.surface}) or {}
                if int((pre.get("preflight") or {}).get("conflict", 0)) == 0:
                    sub = self.rt.bridge.call("build", {"entities": self.rt._specs(moved.entities), "mode": mode, "label": "power",
                                                     "atomic": True, "surface": self.rt.s.surface}) or {}
                    if not sub.get("accepted"):
                        continue
                    if mode in ("instant", "ghost") and sub.get("job") is not None:
                        self.rt._wait_job(int(sub["job"]))
                    self.rt._power_tiles.update(t for e in moved.entities for t in e.tiles())
                    if hasattr(self.rt, "store"):
                        pw_assets = entities_to_asset_records(
                            moved.entities,
                            owner="ai",
                            district_id=self.rt.active_district_id,
                            module_id=f"power:{px}:{py}",
                        )
                        if pw_assets:
                            self.rt.store.commit(
                                WorldTransaction(description=f"power_block:{px}:{py}", upsert_assets=pw_assets),
                                surface=self.rt.s.surface,
                            )
                    link = self._link_power(moved, mode)
                    return {"ok": True, "pump": [px, py], "pump_dir": d, "job": sub.get("job"),
                            "entities": len(moved.entities),
                            "fuel_port": [{"port": p.name, "items": p.items, "at": list(p.outside()), "d": p.d,
                                           "rate": round(p.rate, 3)} for p in moved.ports if p.kind == "in"],
                            "link": link, "missing": sub.get("missing")}
                if tried >= 20:
                    break
            if tried >= 20:
                break
        return {"ok": False, "reason": f"{len(shores)} 个岸点附近试了 {tried} 个位置都放不下（水形、地形、建筑冲突或总线预留区）"}

    def link_power_grids(self, build_mode: str | None = None, max_gap: float = 128.0, dry_run: bool = False,
                         wait: bool = True, timeout_s: float = 600.0) -> dict[str, Any]:
        """接通断开的电网：找出“有用电机器缺电、自己又没有可用电源”的网，从它离“有可用电源的网”最近的一对杆之间
        拉一串电线杆接过去（按当前施工模式建；角色模式缺杆会自动回燃烧村补料手搓）。
        低电告警时先用它查拓扑，而不是先建电站（2026-11-27 实机：两网相隔 20 格，AI 反复加建电站、工厂 10 小时全黑）。"""
        surf = self.rt.s.surface
        nets = lua_list((self.rt.bridge.call("pole_networks", {"surface": surf}) or {}).get("networks"))
        summary = [
            {"id": n.get("id"), "poles": len(lua_list(n.get("poles"))), "gen_ready": int(n.get("gen_ready") or 0),
             "consumers": int(n.get("consumers") or 0), "starved": int(n.get("starved") or 0)}
            for n in nets
        ]
        sources = [n for n in nets if int(n.get("gen_ready") or 0) > 0 and lua_list(n.get("poles"))]
        starved = [n for n in nets if int(n.get("starved") or 0) > 0 and int(n.get("gen_ready") or 0) == 0
                   and lua_list(n.get("poles"))]
        out: dict[str, Any] = {"networks": summary, "links": []}
        if not starved:
            out["note"] = "没有“有机器缺电却没有电源”的孤立电网；若仍低电，是总装机或燃料/水不足"
            return out
        if not sources:
            out["note"] = "全图没有可用电源（蒸汽机没蒸汽 / 没有发电设施）：先给锅炉加煤、接水，或建电站"
            return out
        mode = self.rt._mode(build_mode)
        pole = self.rt.tech.best("pole", self.rt.data)
        src_pts = [(n.get("id"), (float(p[0]), float(p[1]))) for n in sources for p in lua_list(n.get("poles"))]
        for n in starved:
            pts = [(float(p[0]), float(p[1])) for p in lua_list(n.get("poles"))]
            best = min(((a, sid, b) for a in pts for sid, b in src_pts), key=lambda t: math.dist(t[0], t[2]))
            a, sid, b = best
            gap = round(math.dist(a, b), 1)
            link: dict[str, Any] = {"from_net": n.get("id"), "to_net": sid, "from": list(a), "to": list(b),
                                    "gap": gap, "starved": int(n.get("starved") or 0)}
            out["links"].append(link)
            if gap > max_gap:
                link["skipped"] = f"两网最近距离 {gap} 格超过 max_gap={max_gap}，请就近建电站或调大 max_gap"
                continue
            ta = (int(math.floor(a[0])), int(math.floor(a[1])))
            tb = (int(math.floor(b[0])), int(math.floor(b[1])))
            try:
                poles = self.pole_line(ta, tb, pole, margin=24 if gap < 64 else 64)
            except CommandError as ex:
                link["error"] = str(ex)
                continue
            link["poles"] = len(poles)
            if dry_run or not poles:
                continue
            sub = self.rt.bridge.call("build", {"entities": self.rt._specs(poles), "mode": mode, "label": "grid-link",
                                             "atomic": True, "surface": surf}) or {}
            link["accepted"] = bool(sub.get("accepted"))
            link["job"] = sub.get("job")
            if not sub.get("accepted"):
                link["reason"] = sub.get("reason") or sub.get("conflicts")
                continue
            assets = entities_to_asset_records(poles, owner="ai", district_id=self.rt.active_district_id,
                                               module_id="grid-link")
            if assets:
                self.rt.store.commit(WorldTransaction(description="grid_link", upsert_assets=assets), surface=surf)
            if mode == "character" and wait and sub.get("job") is not None:
                link["state"] = self._finish_character_job(int(sub["job"]), timeout_s)
        return out

    def _finish_character_job(self, jid: int, timeout_s: float) -> str:
        """等角色施工完成；缺料阻塞就用自举补料逻辑手搓后恢复一次。"""
        st = self.rt._wait_job(jid, timeout_s=timeout_s) or {}
        if str(st.get("state") or "") == "blocked":
            miss = {str(k): int(v) for k, v in (st.get("missing") or {}).items() if int(v or 0) > 0}
            if miss and self.rt.engine._self_supply(miss):
                self.rt.bridge.call("job_resume", {"id": jid})
                st = self.rt._wait_job(jid, timeout_s=timeout_s) or {}
        return str(st.get("state") or "")

    def _link_power(self, block: Layout, mode: str) -> dict[str, Any]:
        """从电站最近的电线杆拉一串小电线杆到总线电网最近的杆子。"""
        if self.rt.bm is None or not self.rt.bm.state.poles:
            return {"linked": False, "reason": "总线还没有电线杆，建好产线后再接"}
        src = [e for e in block.entities if e.name in self.rt.data.poles]
        dst = self.rt.bm.state.poles
        if not src:
            return {"linked": False, "reason": "电站没有电线杆"}
        a, b = min(((p, q) for p in src for q in dst), key=lambda pq: abs(pq[0].x - pq[1].x) + abs(pq[0].y - pq[1].y))
        # 进料口外面几格留给送料带（煤线要从这里接进来），电线杆不能落在上面
        keep = {add(p.outside(), OPPOSITE[p.d], k) for p in block.ports if p.kind == "in" for k in range(3)}
        try:
            poles = self.pole_line((a.x, a.y), (b.x, b.y), self.rt.tech.best("pole", self.rt.data), avoid=keep)
        except CommandError as ex:
            return {"linked": False, "reason": str(ex)}
        if not poles:
            return {"linked": True, "poles": 0}
        sub = self.rt.bridge.call("build", {"entities": self.rt._specs(poles), "mode": mode, "label": "power-link",
                                         "atomic": True, "surface": self.rt.s.surface}) or {}
        if sub.get("accepted") and hasattr(self.rt, "store"):
            lp_assets = entities_to_asset_records(
                poles,
                owner="ai",
                district_id=self.rt.active_district_id,
                module_id="power-link",
            )
            if lp_assets:
                self.rt.store.commit(
                    WorldTransaction(description="power_link", upsert_assets=lp_assets),
                    surface=self.rt.s.surface,
                )
        return {"linked": bool(sub.get("accepted")), "poles": len(poles), "job": sub.get("job"),
                "reason": sub.get("reason")}

    def pole_line(self, a: Tile, b: Tile, pole: str, avoid: set[Tile] | None = None, margin: int = 24,
                  wire: float | None = None) -> list[Entity]:
        """从杆子 a 拉一串杆子到杆子 b：统一委托至 L6 LogisticsContext.pole_line（纯 L2+L3+L4 A*）。"""
        extra_avoid = set(avoid or ())
        if self.rt.bm is not None:
            for e in self.rt.bm.full_layout().entities:
                extra_avoid.update(e.tiles())
        extra_avoid.discard(a)
        extra_avoid.discard(b)
        return self.rt.logistics_ctx.pole_line(
            a,
            b,
            pole,
            avoid=extra_avoid,
            margin=margin,
            wire=wire,
        )

    def bootstrap_base(self, stage: str = "power", boilers: int = 4, target_rate: float = 0.5,
                       target_labs: int = 4, verify_tech: str = "military") -> dict[str, Any]:
        """真·零开局（燃烧时代自举，allow_cheats=False、无开局补给箱、无预解锁科技）：
        - stage='power'（Phase A）：空手挖煤/石/铁/铜 → 热矿机煤圈与直插石炉 → 触发蒸汽发电 → 建蒸汽电站与纯黄带自供煤热煤矿并手动加煤通电；
        - stage='red_science'（Phase A+B）：通电后自建实验室研究自动化/物流/电动采矿机 → 自建开荒小商业街与建材库 → 移交主总线实走建出全自动红瓶产线。"""
        from server.execution.bootstrap import bootstrap_base as _run_bootstrap
        return _run_bootstrap(self.rt, stage=stage, boilers=boilers, target_rate=target_rate,
                              target_labs=target_labs, verify_tech=verify_tech)

    def s_margin(self) -> int:
        return self.rt.s_margin()
