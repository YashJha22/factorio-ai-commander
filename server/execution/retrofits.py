"""指挥层：矿场巡检、余气/限速器改造、在位升级、插件与插件塔补装（L8 RetrofitService，经 L7 EvolutionService 与 L3 WorldStore 合同记账）。"""

from __future__ import annotations

import time
from typing import Any, Literal

from server.geometry.bus_layout import BusManager, ModuleRec
from server.core.utils import CommandError, mods_str as _mods_str
from server.execution.types import log
from server.planning.models import POWER_SOURCES, PlanContext, recipe_for
from server.rules.gamedata import BEACON, lua_list
from server.geometry.module_fit import POLICIES, decide, flow_limits, group_targets
from server.planning import BUS_KINDS, Plan, Planner, PlanStep, lay_capacity, meter_for, module_layout
from server.logistics.mining import SupplyError
from server.geometry.templates.base import Entity, Tile
from server.geometry.templates.beacon import beacons_covering, entity_effect
from server.operations.evolution import EvolutionProposal, plan_retrofit_beacons
from server.geometry.templates.fluids import FLUID_ENTITIES, check_fluids
from server.geometry.templates.refinery import ADV, SINK_GAP_MAX, RefinerySpec, build_refinery, refinery_sizes
from server.geometry.upgrade_math import (
    POWER_HEADROOM,
    UPGRADE_KINDS,
    best_upgrade_tier,
    compose,
    power_capacity_w,
    retier,
    summarize,
    tier_map,
    upgrade_items,
)
from server.world import (
    METER_OVERCAPACITY_RATIO,
    ExecUnit,
    FlowContract,
    WorldTransaction,
    entities_to_asset_records,
)


class RetrofitService:
    def __init__(self, rt: Any) -> None:
        self.rt = rt

    """矿区巡检补矿、存量炼油余气出口、出口限速器、在位升档、插件补装与插件塔补摆。"""

    def check_mines(self, repair: bool = False, build_mode: str | None = None) -> dict[str, Any]:
        """查 AI 建的采矿场有没有挖空（采矿范围里没矿了）或快挖空（剩下的储量按当前负荷不够挖 LOW_LIFE_H 小时）；
        repair=True 时两种都就近新开同种矿，带子并进原来的送料腿（快挖空的旧矿场照挖，挖完自然由新矿场接上）。"""
        self.rt._ensure_live()
        dead = self.rt.supplier.depleted()
        low = self.rt.supplier.running_low()
        out: dict[str, Any] = {"depleted": dead, "low": low}
        if not repair or not (dead or low):
            return out
        anchors: list[Tile] = []
        if self.rt.bm is not None:
            anchors = [(e.x, e.y) for e in self.rt.bm.full_layout().entities if e.name in self.rt.data.poles]
        belt = self.rt.bm.state.belt_now if self.rt.bm else self.rt.tech.best("belt", self.rt.data)
        pole = self.rt.tech.best("pole", self.rt.data)
        fixed = []
        for d in dead + low:
            try:
                r = self.rt.supplier.extend(d["id"], d["item"], anchors, self.rt._mode(build_mode), belt, pole)
            except SupplyError as ex:
                r = {"ok": False, "id": d["id"], "item": d["item"], "reason": str(ex)}
            notes = self.rt.supplier.pop_notes()
            if notes:
                r["warnings"] = list(r.get("warnings") or []) + notes
            fixed.append(r)
        out["repaired"] = fixed
        return out

    def add_gas_sink(self, module_id: str | None = None, build_mode: str | None = None,
                     apply: bool = True) -> dict[str, Any]:
        """给已建的炼油块加装余气出口（石油气过 80% 时烧成固体燃料发电），防止石油气满了整块停、润滑油断供。

        按模板新旧两版的差异只建新增的实体（储罐、泵、化工厂、锅炉、蒸汽机、延长的总管、电线杆），旧实体一个不动；
        新版要拆旧实体、或游戏里有东西挡着时不施工。apply=False 只算不建。"""
        self.rt._ensure_live()
        bm = self.rt._need_bus()
        st = bm.state
        refs = [m for m in st.detached + st.modules if m.kind == "refinery" and module_id in (None, m.id)]
        if not refs:
            raise CommandError(f"没有炼油块 {module_id or ''}".strip())
        m = refs[0]
        step = next((s for p in self.rt.plans.values() for s in p.steps if s.module_id == m.id and s.kind == "refinery"),
                    None)
        if step is None:
            raise CommandError(f"{m.id} 找不到规划步骤，不知道它的配置")
        params = {k: v for k, v in step.params.items() if not k.startswith("_")}
        spec = RefinerySpec(**params)
        if spec.sink_engines:
            return {"ok": True, "id": m.id, "already": spec.sink_engines}
        grid = self.rt._grid_load()
        sized, warns = refinery_sizes(spec.exports, self.rt.data, advanced=spec.recipe == ADV, sink=True, grid=grid)
        if not sized.sink_engines:
            return {"ok": True, "id": m.id, "skipped": "这个炼油块不出润滑油/轻油，用不着余气出口", "warnings": warns}
        old_l = build_refinery(spec, self.rt.data)
        old_pos = {(e.x, e.y) for e in old_l.entities}
        ox, oy = m.x - old_l.bbox()[0], m.y - old_l.bbox()[1]
        # 采矿送料、流体管线这些不在总线状态里，单独核对：压着就把余气单元往东挪，最多挪 SINK_GAP_MAX 列
        world = self.rt.fluids._world()
        occ = {t for e in world for t in e.tiles()}
        hit: list[Tile] = []
        for gap in range(SINK_GAP_MAX + 1):
            new_spec = spec.model_copy(update={"sink_engines": sized.sink_engines, "sink_gap": gap,
                                               "inserter": self.rt.tech.best("inserter", self.rt.data)})
            new_l = build_refinery(new_spec, self.rt.data)
            if old_l.bbox()[:2] != new_l.bbox()[:2]:
                raise CommandError("加装后模板左上角变了，不能原地加装")
            gone = old_pos - {(e.x, e.y) for e in new_l.entities}
            if gone:
                raise CommandError(f"加装要拆 {len(gone)} 个旧实体（{sorted(gone)[:3]}…），不原地加装")
            added = [e.moved(ox, oy) for e in new_l.entities if (e.x, e.y) not in old_pos]
            hit = sorted({t for e in added for t in e.tiles() if t in occ})
            if not hit:
                break
        trial = st.model_copy(deep=True)
        tm = next(x for x in trial.detached + trial.modules if x.id == m.id)
        tm.entities = tm.entities + added
        w, h = new_l.size()
        for pt in new_l.ports:
            w, h = max(w, pt.x + 1), max(h, pt.y + 1)
        tm.width, tm.height = max(tm.width, w), max(tm.height, h)
        tm.info = dict(tm.info) | {"gas_sink": sized.sink_engines}
        rep = bm.validate(trial)
        out: dict[str, Any] = {"id": m.id, "engines": sized.sink_engines, "gap": new_spec.sink_gap,
                               "entities": len(added), "grid": grid,
                               "bbox": [min(e.x for e in added), min(e.y for e in added),
                                        max(e.x + e.w for e in added), max(e.y + e.h for e in added)],
                               "warnings": warns}
        if not rep.ok:
            return {**out, "ok": False, "reason": f"总线状态校验不过：碰撞 {rep.collisions[:3]}，"
                                                  f"问题 {[i.detail for i in rep.issues[:5]]}，未供电 {rep.power.unpowered[:5]}"}
        if hit:
            return {**out, "ok": False, "reason": f"加装区域压着已建设施 {len(hit)} 格", "conflicts": hit[:10]}
        fl0 = check_fluids([e for e in world if e.name in FLUID_ENTITIES], self.rt.data, fed=False)
        fl1 = check_fluids([e for e in world + added if e.name in FLUID_ENTITIES], self.rt.data, fed=False)
        before = {(i.kind, i.at) for i in fl0.issues}
        new_issues = [i for i in fl1.issues if (i.kind, i.at) not in before]
        if new_issues:
            return {**out, "ok": False, "reason": f"加装后管网有问题：{[i.detail for i in new_issues[:3]]}"}
        mode = self.rt._mode(build_mode)
        self._assert_ai_ownership_for_tiles({t for e in added for t in e.tiles()})
        pre = self.rt.bridge.call("check_placement", {"entities": self.rt._specs(added), "mode": mode,
                                                   "surface": self.rt.s.surface}) or {}
        conflicts = lua_list(pre.get("conflicts"))
        if conflicts or int((pre.get("preflight") or {}).get("conflict", 0)):
            return {**out, "ok": False, "reason": "游戏里有东西挡着", "conflicts": conflicts[:10]}
        if not apply:
            return {**out, "ok": True, "dry": True}
        sub = self.rt.bridge.call("build", {"entities": self.rt._specs(added), "mode": mode, "label": f"gas-sink:{m.id}",
                                         "atomic": True, "surface": self.rt.s.surface}) or {}
        if not sub.get("accepted"):
            return {**out, "ok": False, "reason": f"游戏拒绝施工：{sub.get('reason')}"}
        bm.state = trial
        step.params = {**step.params, "sink_engines": sized.sink_engines, "sink_gap": new_spec.sink_gap,
                       "inserter": new_spec.inserter}
        self.rt._save(
            upsert_assets=entities_to_asset_records(
                added,
                owner="ai",
                district_id=self.rt.active_district_id,
                module_id=m.id,
            )
        )
        evo_info = self._commit_simple_evolution(
            proposal_id=f"gas_sink:{m.id}",
            kind="add_gas_sink",
            target_modules=[m.id],
            delta_power_mw=0.0,
        )
        return {**out, "ok": True, "job": sub.get("job"), "missing": sub.get("missing") or None, "evolution": evo_info}

    def add_meters(self, module_id: str | None = None, build_mode: str | None = None,
                   apply: bool = True) -> dict[str, Any]:
        """给已建的产线补装出口限速器（按计划产率放行），防止它按机器满速吃料、把共用车道上更下游的产线饿断
        （templates/meter.py）：计划最终产物产线，和从总线取料、机器产能超过计划 1.25 倍的中间产物产线
        （planner.METER_RATIO，放行计划 × 1.1）。只建组合器（和必要时一根电线杆），受控的是出口外已有的那格传送带。
        module_id 不给时补所有还没装的；apply=False 只算不建。"""
        self.rt._ensure_live()
        bm = self.rt._need_bus()
        todo = [m.id for m in bm.state.modules
                if not m.info.get("meter") and module_id in (None, m.id)
                and (m.info.get("to_end") or self._mid_meter_rate(m.id) is not None)]
        if module_id and not todo:
            m = next((x for x in bm.state.modules if x.id == module_id), None)
            if m is None:
                raise CommandError(f"没有产线 {module_id}")
            return {"ok": True, "modules": [{"id": module_id, "ok": True,
                                             "skipped": "已装过" if m.info.get("meter") else
                                             "不是计划最终产物产线，产能也没超过计划太多"}]}
        world = {t for e in self.rt.fluids._world() for t in e.tiles()}
        mode = self.rt._mode(build_mode)
        res = [self._add_meter_one(bm, mid, set(world), mode, apply) for mid in todo]
        return {"ok": all(r["ok"] for r in res), "modules": res}

    def _mid_meter_rate(self, mid: str) -> float | None:
        """已建中间产物产线该不该补限速器、放行多少：计划里记了就用；老计划按模板重算产能，和步骤产率比
        （绿板等步骤产率记的是产能，算不出来就不装）。"""
        step = next((s for pl in self.rt.plans.values() for s in pl.steps if s.module_id == mid), None)
        if step is None or step.params.get("_to_end"):
            return None
        if step.params.get("_meter_rate"):
            return float(step.params["_meter_rate"])
        if not (step.inputs and step.item and step.kind in BUS_KINDS):
            return None
        try:
            lay = module_layout(step.kind, step.params, self.rt.data)
        except Exception:  # noqa: BLE001 - 模板参数对不上（老计划）就不装
            return None
        cap = lay_capacity(lay, step.item, self.rt.data)
        if step.kind == "circuit":
            cap = min(cap, float(lay.info.get("rate") or cap))
        return meter_for(cap, step.rate)

    def _add_meter_one(
        self,
        bm: BusManager,
        mid: str,
        extra: set[Tile],
        mode: str,
        apply: bool,
        *,
        explicit_rate: float | None = None,
        sync_ledger: bool = True,
    ) -> dict[str, Any]:
        for _ in range(4):
            trial = bm.state.model_copy(deep=True)
            tm = next(x for x in trial.modules if x.id == mid)
            bus_outs = [p for p in tm.ports if p.kind == "out" and not p.external and len(p.items) == 1 and p.name not in tm.external]
            if len(bus_outs) > 1:
                return {"id": mid, "ok": True, "skipped": f"多产物出口模块（{len(bus_outs)} 路），跳过单一出口限速"}
            port = bus_outs[0] if bus_outs else None
            if port is None:
                return {"id": mid, "ok": True, "skipped": "没有接总线的单一产物出口"}
            n0 = len(tm.entities)
            step = next((s for pl in self.rt.plans.values() for s in pl.steps if s.module_id == mid), None)
            rate: float | None = float(explicit_rate) if (explicit_rate is not None and float(explicit_rate) > 0) else None
            if rate is None and step is not None:
                rate = float(step.params.get("_meter_rate") or 0) or None
            if rate is None and not tm.info.get("to_end"):
                rate = self._mid_meter_rate(mid)
            if step is not None and rate is None:
                pl = next(pl for pl in self.rt.plans.values() if step in pl.steps)
                fin = [s for s in pl.steps if s.params.get("_to_end") and s.item == step.item]
                tot = sum(s.outputs.get(port.items[0]) or s.rate for s in fin)
                if tot > 0 and pl.product == step.item:   # 老计划没记：按计划要的产率、各块产能比例分
                    rate = pl.rate * (step.outputs.get(port.items[0]) or step.rate) / tot
            warn = bm.add_meter(trial, tm, port, extra, rate)
            if warn:
                return {"id": mid, "ok": False, "reason": warn}
            added = tm.entities[n0:]
            rep = bm.validate(trial)
            if not rep.ok:
                return {"id": mid, "ok": False, "reason": f"总线状态校验不过：碰撞 {rep.collisions[:3]}，"
                                                          f"未供电 {rep.power.unpowered[:5]}"}
            out: dict[str, Any] = {"id": mid, "rate": (tm.info.get("meter") or {}).get("rate"),  # type: ignore[union-attr]
                                   "entities": [[e.name, e.x, e.y] for e in added]}
            pre = self.rt.bridge.call("check_placement", {"entities": self.rt._specs(added), "mode": mode,
                                                       "surface": self.rt.s.surface}) or {}
            conflicts = lua_list(pre.get("conflicts"))
            if conflicts or int((pre.get("preflight") or {}).get("conflict", 0)):
                hit = {t for c in conflicts if isinstance(c, dict) and 1 <= int(c.get("i") or 0) <= len(added)
                       for t in added[int(c["i"]) - 1].tiles()}
                if not hit:
                    return {**out, "ok": False, "reason": "游戏里有东西挡着", "conflicts": conflicts[:10]}
                extra |= hit                      # 换个空位再摆
                continue
            if not apply:
                return {**out, "ok": True, "dry": True}
            sub = self.rt.bridge.call("build", {"entities": self.rt._specs(added), "mode": mode, "label": f"meter:{mid}",
                                             "atomic": True, "surface": self.rt.s.surface}) or {}
            if not sub.get("accepted"):
                return {**out, "ok": False, "reason": f"游戏拒绝施工：{sub.get('reason')}"}
            bm.state = trial
            self.rt._save(
                upsert_assets=entities_to_asset_records(
                    added,
                    owner="ai",
                    district_id=self.rt.active_district_id,
                    module_id=mid,
                )
            )
            if sync_ledger:
                self._sync_meter_contract(mid, float(out["rate"] or 0.0))
            return {**out, "ok": True, "job": sub.get("job")}
        return {"id": mid, "ok": False, "reason": "换了 4 个位置都被游戏里的东西挡着"}


    def _ai_entities(self) -> list[Entity]:
        """AI 记录里的全部实体，名字是游戏里现在的档位。"""
        out: list[Entity] = list(self.rt.bm.full_layout().entities) if self.rt.bm is not None else []
        out += retier(self.rt.supplier.built_entities(), self.rt.tier_map)
        return out

    # ------------------------------------------------------------------ EvolutionService ↔ WorldStore 合同账本闭环

    def _read_power_budget(self) -> dict[str, Any]:
        try:
            return self.rt.bridge.call("power_budget", {"surface": self.rt.s.surface}) or {}
        except Exception as ex:  # noqa: BLE001 - 老版本 Mod 没有这个命令
            log.warning("power_budget 失败：%s", ex)
            return {}

    def _all_bus_beacons(self) -> list[Entity]:
        if self.rt.bm is None:
            return []
        st = self.rt.bm.state
        return [e for m in st.modules + st.detached for e in m.entities if e.name == BEACON]

    def _module_capacity(
        self,
        mod: ModuleRec,
        item: str,
        *,
        tmap: dict[str, str],
        beacons: list[Entity],
        mod_overrides: dict[tuple[float, float], list[str]] | None = None,
    ) -> float:
        """计算模块对指定产物的理论满速产能（件/秒），计入档位换名、机器插件、跨模块插件塔与内置产能。"""
        tot = 0.0
        data = self.rt.data
        for raw_e in retier(mod.entities, tmap):
            m = data.machine_of(raw_e.name)
            rn = raw_e.recipe or (recipe_for(raw_e.smelts, data) if raw_e.smelts else None)
            r = data.recipes.get(rn) if rn else None
            if m is None or r is None:
                continue
            amt = sum(p.amount for p in r.products if p.name == item and p.type == "item")
            if not amt:
                continue
            e = raw_e
            if mod_overrides:
                cx, cy = raw_e.center()
                ov = mod_overrides.get((round(cx, 1), round(cy, 1)))
                if ov is not None:
                    e = raw_e.model_copy(update={"modules": list(ov)})
            ef = entity_effect(e, beacons, data) if (e.modules or beacons or m.base_productivity) else None
            sm = ef.speed_mult if ef is not None else 1.0
            om = ef.out_mult if ef is not None else 1.0
            tot += m.speed * sm / r.time * amt * om
        return round(tot, 4)

    def _colliding_asset_ids(self, tiles: set[Tile]) -> list[str]:
        if not tiles:
            return []
        snap = self.rt.store.snapshot(self.rt.s.surface)
        return [aid for aid, rec in snap.assets.assets.items() if tiles & set(rec.tiles())]

    def _assert_ai_ownership_for_tiles(self, tiles: set[Tile]) -> None:
        if not tiles:
            return
        aids = self._colliding_asset_ids(tiles)
        snap = self.rt.store.snapshot(self.rt.s.surface)
        eff_margin = max(2, snap.spatial.human_margin, self.rt.s_margin())
        snap.asset_ledger().assert_ai_ownership_only(
            target_asset_ids=aids,
            target_tiles=tiles,
            extra_human_tiles=snap.spatial.human_tiles,
            no_ai_boxes=snap.spatial.no_ai_boxes,
            human_margin=eff_margin,
        )

    def _sync_world_ledgers_for_evolution(self, budget: dict[str, Any] | None = None) -> None:
        """在构建 EvolutionProposal 前，将实机电网基线与总线模块的存量流率合同同步至 L3 WorldStore（不覆盖已有记录）。"""
        surf = self.rt.s.surface
        snap = self.rt.store.snapshot(surf)
        net = snap.power_ledger().network("main")
        cap_profile = self.rt.capability_profile()

        upsert_gens: dict[str, float] = {}
        upsert_loads: dict[str, float] = {}
        has_prereq = False
        cold = False
        if budget and not net.generators and not net.loads:
            cap_mw = round(power_capacity_w(budget, self.rt.data) / 1e6, 6)
            use_mw = round(float(budget.get("use_w") or 0.0) / 1e6, 6)
            if cap_mw > 0:
                upsert_gens["observed_grid"] = cap_mw
            if use_mw > 0:
                upsert_loads["observed_grid"] = use_mw
            if use_mw > 0 and cap_mw <= 0:
                cold = True
            elif cap_mw > 0 and use_mw > cap_mw * POWER_HEADROOM:
                has_prereq = True

        new_contracts: list[FlowContract] = []
        if self.rt.bm is not None:
            st = self.rt.bm.state
            all_beacons = self._all_bus_beacons()
            existing_producers = {c.producer_module for c in snap.flow.contracts.values()}
            did = self.rt.active_district_id
            for mod in st.modules:
                if mod.id in existing_producers:
                    continue
                feeds = [f for f in st.feeds if f.module == mod.id]
                for f in feeds:
                    if f.lane < 0 or f.lane >= len(st.lanes):
                        continue
                    lane = st.lanes[f.lane]
                    item = lane.item
                    cap = self._module_capacity(mod, item, tmap=st.tier_map, beacons=all_beacons)
                    if cap <= 0 and f.rate <= 0:
                        continue
                    meter_info = mod.info.get("meter") if isinstance(mod.info.get("meter"), dict) else None
                    quota_info = mod.info.get("quota") if isinstance(mod.info.get("quota"), dict) else None
                    has_meter = bool(meter_info or quota_info)
                    booked = (
                        float(meter_info["rate"])
                        if (meter_info and meter_info.get("rate"))
                        else (float(f.rate) if f.rate > 0 else cap)
                    )
                    eff_cap = max(booked, cap)
                    # 存量未装限速器的模块若改造前本身已超 1.15 倍，以改造前自然满速作为基线合同，避免误拦截，
                    # 同时后续升级/插件/插件塔再次提速 >1.15 倍仍会严格触发限速器补装。
                    contract_rate = (
                        eff_cap
                        if (not has_meter and cap_profile.can_use_circuit_meters and eff_cap > METER_OVERCAPACITY_RATIO * booked)
                        else booked
                    )
                    target = (
                        "depot_quota"
                        if (lane.quota or quota_info)
                        else (f"lane:{lane.key}" if lane.key else "bus_public")
                    )
                    q_lim = int(quota_info["grant"]) if (quota_info and quota_info.get("grant") is not None) else None
                    new_contracts.append(
                        FlowContract(
                            contract_id=f"bus:{did}:{mod.id}:{item}:{f.lane}",
                            producer_module=mod.id,
                            consumer_target=target,
                            item=item,
                            contract_rate=round(contract_rate, 4),
                            machine_capacity=round(eff_cap, 4),
                            meter_enforced=has_meter,
                            quota_limit=q_lim,
                            district_id=did,
                            direction="supply",
                        )
                    )

        if upsert_gens or upsert_loads or new_contracts:
            self.rt.store.commit(
                WorldTransaction(
                    description="sync_evolution_baseline",
                    can_use_circuit_meters=cap_profile.can_use_circuit_meters,
                    upsert_generators_mw=upsert_gens,
                    upsert_loads_mw=upsert_loads,
                    upsert_contracts=new_contracts,
                    has_prerequisite_power_step=has_prereq,
                    allow_cold_start=cold,
                ),
                surface=surf,
            )

    def _estimate_upgrade_evolution(
        self,
        tier_delta: dict[str, str],
        pairs: list[tuple[Entity, Entity]],
    ) -> tuple[list[str], dict[str, float], list[str], set[Tile]]:
        bm = self.rt._need_bus()
        st = bm.state
        new_tmap = compose(st.tier_map, tier_delta)
        all_beacons = self._all_bus_beacons()
        target_mods: list[str] = []
        mod_by_id: dict[str, ModuleRec] = {}
        for mod in st.modules + st.detached:
            mod_by_id[mod.id] = mod
            if any(e.name in tier_delta for e in retier(mod.entities, st.tier_map)):
                target_mods.append(mod.id)
        snap = self.rt.store.snapshot(self.rt.s.surface)
        new_caps: dict[str, float] = {}
        target_set = set(target_mods)
        for cid, c in snap.flow.contracts.items():
            if c.direction != "supply" or c.producer_module not in target_set:
                continue
            mod = mod_by_id.get(c.producer_module)
            if mod is None:
                continue
            after_cap = self._module_capacity(mod, c.item, tmap=new_tmap, beacons=all_beacons)
            if after_cap > 0:
                new_caps[cid] = after_cap
        tiles = {t for old, _ in pairs for t in old.tiles()}
        return target_mods, new_caps, self._colliding_asset_ids(tiles), tiles

    def _estimate_module_evolution(
        self,
        ents: list[dict[str, Any]],
        group_factors: dict[str, float],
    ) -> tuple[list[str], dict[str, float], list[str], set[Tile]]:
        bm = self.rt._need_bus()
        st = bm.state
        all_beacons = self._all_bus_beacons()
        overrides: dict[tuple[float, float], list[str]] = {
            (round(float(e["x"]), 1), round(float(e["y"]), 1)): list(e["mo"])
            for e in ents
        }
        target_mods: list[str] = []
        mod_by_id: dict[str, ModuleRec] = {}
        for mod in st.modules + st.detached:
            mod_by_id[mod.id] = mod
            hit = any(
                (round(e.center()[0], 1), round(e.center()[1], 1)) in overrides
                for e in mod.entities
            )
            if hit:
                target_mods.append(mod.id)
        snap = self.rt.store.snapshot(self.rt.s.surface)
        new_caps: dict[str, float] = {}
        target_set = set(target_mods)
        for cid, c in snap.flow.contracts.items():
            if c.direction != "supply":
                continue
            if c.producer_module in target_set:
                mod = mod_by_id.get(c.producer_module)
                if mod is not None:
                    after_cap = self._module_capacity(
                        mod, c.item, tmap=st.tier_map, beacons=all_beacons, mod_overrides=overrides
                    )
                    if after_cap > 0:
                        new_caps[cid] = after_cap
            elif c.producer_module not in mod_by_id and c.item in group_factors:
                # 仅对未落在总线模块表中的外部/独立供给合同按配方组提速因子同步产能（绝不篡改 consume 合同或未改造总线模块）
                target_mods.append(c.producer_module)
                target_set.add(c.producer_module)
                new_caps[cid] = round(c.machine_capacity * group_factors[c.item], 4)
        tiles: set[Tile] = set()
        for e in ents:
            w, h = self.rt.data.size_of(str(e["n"]))
            x0, y0 = int(round(float(e["x"]) - w / 2.0)), int(round(float(e["y"]) - h / 2.0))
            for dx in range(w):
                for dy in range(h):
                    tiles.add((x0 + dx, y0 + dy))
        return list(dict.fromkeys(target_mods)), new_caps, self._colliding_asset_ids(tiles), tiles

    def _estimate_beacon_evolution(
        self,
        placements: list[tuple[str, Entity, Entity | None]],
        upgrades: list[dict[str, Any]],
    ) -> tuple[list[str], dict[str, float], list[str], set[Tile]]:
        bm = self.rt._need_bus()
        st = bm.state
        up_map = {(round(float(u["x"]), 1), round(float(u["y"]), 1)): list(u["mo"]) for u in upgrades}
        sim_beacons: list[Entity] = []
        changed_beacons: list[Entity] = []
        for b in self._all_bus_beacons():
            cx, cy = b.center()
            mo = up_map.get((round(cx, 1), round(cy, 1)))
            if mo is not None:
                nb = b.model_copy(update={"modules": mo})
                sim_beacons.append(nb)
                changed_beacons.append(nb)
            else:
                sim_beacons.append(b)
        for _, b_ent, _ in placements:
            sim_beacons.append(b_ent)
            changed_beacons.append(b_ent)

        target_mods: list[str] = []
        mod_by_id: dict[str, ModuleRec] = {}
        for mod in st.modules + st.detached:
            mod_by_id[mod.id] = mod
            if any(
                self.rt.data.machine_of(e.name) is not None
                and self.rt.data.can_beacon(e.name)
                and beacons_covering(e, changed_beacons, self.rt.data)
                for e in retier(mod.entities, st.tier_map)
            ):
                target_mods.append(mod.id)
        for mid, _, _ in placements:
            if mid not in target_mods:
                target_mods.append(mid)
        for u in upgrades:
            mid = str(u.get("mod_id") or "")
            if mid and mid not in target_mods:
                target_mods.append(mid)

        snap = self.rt.store.snapshot(self.rt.s.surface)
        new_caps: dict[str, float] = {}
        target_set = set(target_mods)
        for cid, c in snap.flow.contracts.items():
            if c.direction != "supply" or c.producer_module not in target_set:
                continue
            mod = mod_by_id.get(c.producer_module)
            if mod is None:
                continue
            after_cap = self._module_capacity(mod, c.item, tmap=st.tier_map, beacons=sim_beacons)
            if after_cap > 0:
                new_caps[cid] = after_cap

        tiles: set[Tile] = set()
        for _, b_ent, p_ent in placements:
            tiles |= set(b_ent.tiles())
            if p_ent is not None:
                tiles |= set(p_ent.tiles())
        bw, bh = self.rt.data.size_of(BEACON)
        for u in upgrades:
            ux0 = int(round(float(u["x"]) - bw / 2.0))
            uy0 = int(round(float(u["y"]) - bh / 2.0))
            for dx in range(bw):
                for dy in range(bh):
                    tiles.add((ux0 + dx, uy0 + dy))
        return target_mods, new_caps, self._colliding_asset_ids(tiles), tiles

    def _beacon_delta_kw(
        self,
        placements: list[tuple[str, Entity, Entity | None]],
        upgrades: list[dict[str, Any]],
    ) -> float:
        """按实际落地的插件塔与升级项精确估算耗电增量（kW），避免部分冲突跳过后虚记功率。"""
        from server.rules.gamedata import BEACON_KW

        if not placements and not upgrades:
            return 0.0
        bm = self.rt._need_bus()
        st = bm.state
        data = self.rt.data
        up_map = {(round(float(u["x"]), 1), round(float(u["y"]), 1)): list(u["mo"]) for u in upgrades}
        before_beacons = self._all_bus_beacons()
        after_beacons: list[Entity] = []
        for b in before_beacons:
            cx, cy = b.center()
            mo = up_map.get((round(cx, 1), round(cy, 1)))
            after_beacons.append(b.model_copy(update={"modules": mo}) if mo is not None else b)
        after_beacons.extend(b_ent for _, b_ent, _ in placements)

        delta_kw = len(placements) * BEACON_KW
        for mod in st.modules + st.detached:
            for e in retier(mod.entities, st.tier_map):
                m = data.machine_of(e.name)
                if m is None or m.energy != "electric" or not m.power_w or not data.can_beacon(e.name):
                    continue
                ef0 = entity_effect(e, before_beacons, data)
                ef1 = entity_effect(e, after_beacons, data)
                delta_kw += m.power_w * (ef1.power_mult - ef0.power_mult) / 1000.0
        return round(delta_kw, 1)

    @staticmethod
    def _proposal_summary(
        proposal: EvolutionProposal,
        *,
        committed: bool = False,
        meter_results: list[dict[str, Any]] | None = None,
        meter_errors: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "proposal_id": proposal.proposal_id,
            "kind": proposal.kind,
            "committed": committed,
            "delta_power_mw": proposal.delta_power_mw,
            "prerequisite_power": len(proposal.prerequisite_power_plan),
            "contract_updates": len(proposal.contract_updates),
            "meter_recalibrations": len(proposal.meter_recalibrations),
            "warnings": list(proposal.warnings),
        }
        if meter_results:
            out["meters"] = meter_results
        if meter_errors:
            out["meter_errors"] = meter_errors
        return out

    def _resolve_step_proposal(
        self,
        step: PlanStep,
        *,
        kind: Literal["upgrade_tier", "install_modules", "add_beacons", "add_gas_sink", "sync_meters"],
        delta_power_mw: float,
        target_modules: list[str] | None = None,
        new_capacities: dict[str, float] | None = None,
    ) -> EvolutionProposal:
        raw_prop = step.params.get("_evolution_proposal")
        if isinstance(raw_prop, dict):
            return EvolutionProposal.model_validate(raw_prop)
        snap = self.rt.store.snapshot(self.rt.s.surface)
        return self.rt.evolution.build_proposal(
            self.rt.s.surface,
            proposal_id=f"exec:{step.id}",
            kind=kind,
            target_modules=list(target_modules or []),
            delta_power_mw=delta_power_mw,
            new_capacities=new_capacities,
            capability=self.rt.capability_profile(),
            human_margin=self.rt.s_margin(),
            allow_cold_start=snap.power_ledger().total_capacity_mw("main") <= 1e-9,
        )

    def _preflight_proposal_meters(
        self,
        proposal: EvolutionProposal,
        mode: str,
        *,
        extra_blocked: set[Tile] | None = None,
    ) -> list[dict[str, Any]]:
        """在提交存量改造施工前预检所需出口限速器能否落位，防止升级建成后组合器受阻导致超契约截料或账本失真。"""
        if not proposal.meter_recalibrations or self.rt.bm is None:
            return []
        if not self.rt.capability_profile().can_use_circuit_meters:
            return []
        bm = self.rt.bm
        world = {t for e in self.rt.fluids._world() for t in e.tiles()} | set(extra_blocked or ())
        failed: list[dict[str, Any]] = []
        seen_mods: set[str] = set()
        for unit in proposal.meter_recalibrations:
            mid = str(unit.params.get("module_id") or "")
            if not mid or mid in seen_mods:
                continue
            seen_mods.add(mid)
            mod = next((m for m in bm.state.modules if m.id == mid), None)
            if mod is None or mod.info.get("meter"):
                continue
            rate = float(unit.params.get("contract_rate") or 0.0) or None
            r = self._add_meter_one(bm, mid, set(world), mode, apply=False, explicit_rate=rate, sync_ledger=False)
            if not r.get("ok"):
                failed.append(r)
        return failed

    def _apply_proposal_meters(self, proposal: EvolutionProposal, mode: str) -> list[dict[str, Any]]:
        """按 EvolutionProposal.meter_recalibrations 为超契约 1.15× 的总线模块实装出口限速器。"""
        if not proposal.meter_recalibrations or self.rt.bm is None:
            return []
        if not self.rt.capability_profile().can_use_circuit_meters:
            return []
        bm = self.rt.bm
        world = {t for e in self.rt.fluids._world() for t in e.tiles()}
        results: list[dict[str, Any]] = []
        seen_mods: set[str] = set()
        for unit in proposal.meter_recalibrations:
            mid = str(unit.params.get("module_id") or "")
            if not mid or mid in seen_mods:
                continue
            seen_mods.add(mid)
            mod = next((m for m in bm.state.modules if m.id == mid), None)
            if mod is None or mod.info.get("meter"):
                continue
            rate = float(unit.params.get("contract_rate") or 0.0) or None
            r = self._add_meter_one(bm, mid, set(world), mode, apply=True, explicit_rate=rate, sync_ledger=False)
            results.append(r)
        return results

    def _commit_evolution_after_exec(
        self,
        step: PlanStep,
        *,
        kind: Literal["upgrade_tier", "install_modules", "add_beacons", "add_gas_sink", "sync_meters"],
        delta_power_mw: float,
        mode: str,
        target_modules: list[str] | None = None,
        new_capacities: dict[str, float] | None = None,
        proposal_override: EvolutionProposal | None = None,
    ) -> dict[str, Any]:
        proposal = (
            proposal_override
            if proposal_override is not None
            else self._resolve_step_proposal(
                step,
                kind=kind,
                delta_power_mw=delta_power_mw,
                target_modules=target_modules,
                new_capacities=new_capacities,
            )
        )
        meter_results = self._apply_proposal_meters(proposal, mode)
        meter_errors = [r for r in meter_results if not r.get("ok")]
        if meter_errors:
            # 绝不向 WorldStore 虚报 meter_enforced=True：剔除限速器安装失败模块的合同更新，仅提交其余合法变更并告警
            failed_mids = {str(r.get("id")) for r in meter_errors}
            safe_contracts = [c for c in proposal.contract_updates if c.producer_module not in failed_mids]
            safe_prop = proposal.model_copy(
                update={
                    "contract_updates": safe_contracts,
                    "warnings": list(proposal.warnings)
                    + [f"限速器实装失败（未在 WorldStore 标记 meter_enforced）：{sorted(failed_mids)}"],
                }
            )
            self.rt.evolution.commit_proposal(self.rt.s.surface, safe_prop)
            return self._proposal_summary(
                safe_prop, committed=False, meter_results=meter_results, meter_errors=meter_errors
            )
        self.rt.evolution.commit_proposal(self.rt.s.surface, proposal)
        return self._proposal_summary(proposal, committed=True, meter_results=meter_results)

    def _commit_simple_evolution(
        self,
        *,
        proposal_id: str,
        kind: Literal["add_gas_sink", "sync_meters"],
        target_modules: list[str],
        delta_power_mw: float,
        new_capacities: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        self._sync_world_ledgers_for_evolution()
        snap = self.rt.store.snapshot(self.rt.s.surface)
        proposal = self.rt.evolution.build_proposal(
            self.rt.s.surface,
            proposal_id=proposal_id,
            kind=kind,
            target_modules=target_modules,
            delta_power_mw=delta_power_mw,
            new_capacities=new_capacities,
            capability=self.rt.capability_profile(),
            human_margin=self.rt.s_margin(),
            allow_cold_start=snap.power_ledger().total_capacity_mw("main") <= 1e-9,
        )
        self.rt.evolution.commit_proposal(self.rt.s.surface, proposal)
        return self._proposal_summary(proposal, committed=True)

    def _sync_meter_contract(self, mid: str, rate: float) -> None:
        """add_meters 补装限速器后，同步更新 WorldStore 中该模块的 FlowContract.meter_enforced=True。"""
        self._sync_world_ledgers_for_evolution()
        surf = self.rt.s.surface
        snap = self.rt.store.snapshot(surf)
        updates: list[FlowContract] = []
        for c in snap.flow.contracts.values():
            if c.direction != "supply" or c.producer_module != mid:
                continue
            eff_rate = min(rate, c.machine_capacity) if rate > 0 else c.contract_rate
            updates.append(c.model_copy(update={"contract_rate": round(eff_rate, 4), "meter_enforced": True}))
        if updates:
            proposal = EvolutionProposal(
                proposal_id=f"meter:{mid}",
                kind="sync_meters",
                target_modules=[mid],
                delta_power_mw=0.0,
                can_use_circuit_meters=self.rt.capability_profile().can_use_circuit_meters,
                contract_updates=updates,
            )
            self.rt.evolution.commit_proposal(surf, proposal)

    def plan_upgrade(self, kinds: list[str] | None = None) -> dict[str, Any]:
        """把 AI 已建的产线换成已研究的最好档（组装机、熔炉、机械臂、传送带），出一个计划，不施工。

        耗电按电力预算与 WorldStore PowerLedger 双重核对：满载耗电 + 升级增量超过 95% 装机时前置电站，
        并经 L7 EvolutionService 生成强类型 EvolutionProposal（自动核对 FlowLedger 限速与 C1 所有权）。"""
        self.rt.refresh_game_data()
        bm = self.rt._need_bus()
        ks = tuple(kinds) if kinds else UPGRADE_KINDS
        bad = [k for k in ks if k not in UPGRADE_KINDS]
        if bad:
            raise CommandError(f"不支持的建筑类别 {bad}，可选 {list(UPGRADE_KINDS)}")
        m = tier_map(self.rt.tech, self.rt.data, ks)
        pairs = upgrade_items(self._ai_entities(), m)
        best = {k: best_upgrade_tier(k, self.rt.tech, self.rt.data) for k in ks}
        if not pairs:
            return {"nothing": True, "best": best, "reason": "AI 已建的产线都已是已研究的最好档",
                    "suggest": [{"kind": s["kind"], "next": s["next"], "tech": s["tech"]}
                                for s in self.rt.tech.upgrade_suggestions(self.rt.data) if s["kind"] in ks]}
        budget = self._read_power_budget()
        self._sync_world_ledgers_for_evolution(budget)
        target_mods, new_caps, asset_ids, target_tiles = self._estimate_upgrade_evolution(m, pairs)
        summ = summarize(pairs, self.rt.data)
        step = PlanStep(id="s1-upgrade", kind="upgrade", title=f"在位升级 {len(pairs)} 个建筑",
                        params={"map": m, "kinds": list(ks)}, bom=summ["bom"], power_kw=summ["delta_kw"],
                        entities=len(pairs))
        plan, power, evo = self._plan_with_power(
            step, summ["delta_kw"], "upgrade", best, "升级",
            budget=budget,
            evo_kind="upgrade_tier",
            target_modules=target_mods,
            new_capacities=new_caps,
            target_asset_ids=asset_ids,
            target_tiles=target_tiles,
        )
        return {**plan.brief(), "upgrade": summ["groups"], "delta_mw": round(summ["delta_kw"] / 1000, 2),
                "power": power, "evolution": evo}

    def _plan_with_power(
        self,
        step: PlanStep,
        delta_kw: float,
        product: str,
        tiers: dict[str, str],
        what: str,
        power: str = "auto",
        *,
        budget: dict[str, Any] | None = None,
        evo_kind: Literal["upgrade_tier", "install_modules", "add_beacons", "add_gas_sink", "sync_meters"] = "upgrade_tier",
        target_modules: list[str] | None = None,
        new_capacities: dict[str, float] | None = None,
        target_asset_ids: list[str] | None = None,
        target_tiles: set[Tile] | None = None,
    ) -> tuple[Plan, dict[str, float], dict[str, Any]]:
        """单步演进计划（升级、补装插件、加插件塔）：经 L7 EvolutionService 构建提案并核对电网/流率/C1 账本。"""
        if power not in POWER_SOURCES:
            raise CommandError(f"power 只能是 {' / '.join(POWER_SOURCES)}，不能是 {power!r}")
        bm = self.rt._need_bus()
        if budget is None:
            budget = self._read_power_budget()
            self._sync_world_ledgers_for_evolution(budget)
        cap_w = power_capacity_w(budget, self.rt.data)
        use_w = float(budget.get("use_w") or 0.0)
        need_w = use_w + delta_kw * 1000
        live_short_kw = max(0.0, need_w - cap_w * POWER_HEADROOM) / 1000 if budget else 0.0
        pid = self.rt._next_plan_id()
        cap_profile = self.rt.capability_profile()
        snap_before = self.rt.store.snapshot(self.rt.s.surface)
        ledger_net = snap_before.power_ledger().network("main")
        ledger_deficit_mw = (
            snap_before.power_ledger().deficit_for_delta_mw(delta_kw / 1000.0)
            if ledger_net.installed_capacity_mw > 0
            else 0.0
        )
        short_kw = max(live_short_kw, ledger_deficit_mw * 1000.0)
        cold_start_power = (not budget) and ledger_net.installed_capacity_mw <= 1e-9
        proposal = self.rt.evolution.build_proposal(
            self.rt.s.surface,
            proposal_id=f"{pid}:{step.id}",
            kind=evo_kind,
            target_modules=list(target_modules or []),
            delta_power_mw=delta_kw / 1000.0,
            new_capacities=new_capacities,
            capability=cap_profile,
            power_source=power,
            target_asset_ids=target_asset_ids or None,
            target_tiles=target_tiles or None,
            human_margin=self.rt.s_margin(),
            allow_cold_start=cold_start_power,
        )
        ctx = PlanContext(data=self.rt.data, tech=self.rt.tech, bus=bm.state, power_ok=short_kw <= 0, power_source=power,
                          surface=self.rt.s.surface, capability=cap_profile)
        pl = Planner(ctx)
        pl._n = 1
        pl.steps = [step]
        warnings: list[str] = []
        if short_kw > 0:
            step.power_kw = short_kw                     # _power 按步骤耗电 ×1.2 配锅炉/太阳能
            pl._power()
            step.power_kw = delta_kw
            step.needs = [s.id for s in pl.steps
                          if s.kind in ("power", "solar", "nuclear", "vulcanus_acid_power", "heating_tower_power",
                                        "fulgora_lightning_power", "fusion_power", "mining")
                          and pl.steps.index(s) < pl.steps.index(step)]
            eff_cap_mw = cap_w / 1e6 if cap_w > 0 else ledger_net.installed_capacity_mw
            eff_need_mw = need_w / 1e6 if cap_w > 0 else (ledger_net.peak_demand_mw + max(0.0, delta_kw / 1000.0))
            warnings.append(f"{what}后满载耗电约 {eff_need_mw:.1f} MW，超过现有发电 {eff_cap_mw:.1f} MW 的 95%，先加电站")
            if not proposal.prerequisite_power_plan:
                proposal.prerequisite_power_plan.append(
                    ExecUnit(
                        unit_id=f"{proposal.proposal_id}:prereq_power",
                        kind="build_entities",
                        label=f"前置补电 +{short_kw / 1000.0:.2f} MW",
                        params={"action": "build_power", "target_mw": round(short_kw / 1000.0 * 1.15, 2), "power_source": power},
                        barrier=cap_profile.requires_step_sync_barrier,
                        assigned_role="builder",
                    )
                )
        step.params["_evolution_proposal"] = proposal.model_dump(mode="json")
        plan = Plan(id=pid, product=product, rate=0.0, tiers=tiers, steps=pl.steps, warnings=warnings + pl.warnings,
                    upgrades=self.rt.tech.upgrade_suggestions(self.rt.data))
        for s in plan.steps:
            for k, v in s.bom.items():
                plan.bom[k] = plan.bom.get(k, 0) + v
        plan.power_kw = delta_kw
        plan.district_id = self.rt.active_district_id   # 记下计划所属领地，执行时切回这里
        self.rt.plans[pid] = plan
        self.rt._save()
        eff_cap_mw = cap_w / 1e6 if budget else ledger_net.installed_capacity_mw
        eff_use_mw = use_w / 1e6 if budget else ledger_net.peak_demand_mw
        eff_after_mw = need_w / 1e6 if budget else (ledger_net.peak_demand_mw + delta_kw / 1000.0)
        return (
            plan,
            {"capacity_mw": round(eff_cap_mw, 2), "full_load_mw": round(eff_use_mw, 2), "after_mw": round(eff_after_mw, 2)},
            self._proposal_summary(proposal, committed=False),
        )

    def _exec_upgrade(self, step: PlanStep, build_mode: str | None) -> dict[str, Any]:
        bm = self.rt._need_bus()
        m = {str(k): str(v) for k, v in (step.params.get("map") or {}).items()}
        pairs = upgrade_items(self._ai_entities(), m)
        if not pairs:
            bm.state.tier_map = compose(bm.state.tier_map, m)
            step.status = "submitted"
            step.note = "没有要换的建筑"
            return {"ok": True, "reason": step.note}
        self._assert_ai_ownership_for_tiles({t for old, _ in pairs for t in old.tiles()})
        mode = self.rt._mode(build_mode)
        summ = summarize(pairs, self.rt.data)
        proposal = self._resolve_step_proposal(
            step, kind="upgrade_tier", delta_power_mw=float(summ["delta_kw"]) / 1000.0
        )
        meter_pre_fail = self._preflight_proposal_meters(proposal, mode)
        if meter_pre_fail:
            return {
                "ok": False,
                "reason": (
                    "限速器预检失败（为防止升级后超契约截料已中止施工）："
                    + "；".join(f"{r.get('id')}: {r.get('reason')}" for r in meter_pre_fail[:3])
                ),
                "meter_errors": meter_pre_fail,
            }
        specs = [{**new.to_spec(), "up": old.name} for old, new in pairs]
        jobs: list[int] = []
        conflicts: list[Any] = []
        missing: dict[str, int] = {}
        for i in range(0, len(specs), 4000):
            sub = self.rt.bridge.call("build", {"entities": specs[i:i + 4000], "mode": mode, "label": f"{step.id}-{i // 4000}",
                                             "atomic": False, "surface": self.rt.s.surface}) or {}
            if not sub.get("accepted"):
                return {"ok": False, "reason": f"游戏拒绝升级：{sub.get('reason')} {lua_list(sub.get('conflicts'))[:3]}"}
            jobs.append(int(sub["job"]))
            conflicts += lua_list(sub.get("conflicts"))
            for k, v in (sub.get("missing") or {}).items():
                missing[k] = missing.get(k, 0) + int(v)
        bm.state.tier_map = compose(bm.state.tier_map, m)
        conflict_tiles: set[Tile] = {
            (int(math.floor(float(c["x"]))), int(math.floor(float(c["y"]))))
            for c in conflicts
            if isinstance(c, dict) and "x" in c and "y" in c
        }
        applied_pairs = [
            (old, new)
            for old, new in pairs
            if not (set(old.tiles()) & conflict_tiles) and not (set(new.tiles()) & conflict_tiles)
        ]
        mut_tiles = sorted({t for old, _ in applied_pairs for t in old.tiles()})
        mut_ids = self._colliding_asset_ids(set(mut_tiles))
        up_assets = entities_to_asset_records(
            [new for _, new in applied_pairs],
            owner="ai",
            district_id=self.rt.active_district_id,
            module_id="upgrade",
        )
        up_ids = {r.asset_id for r in up_assets}
        old_rem_ids = [aid for aid in mut_ids if aid not in up_ids]
        self.rt._save(
            upsert_assets=up_assets,
            remove_assets=old_rem_ids,
            mutate_asset_ids=mut_ids,
            mutate_tiles=mut_tiles,
        )
        evo_info = self._commit_evolution_after_exec(
            step,
            kind="upgrade_tier",
            delta_power_mw=float(summ["delta_kw"]) / 1000.0,
            mode=mode,
            proposal_override=proposal,
        )
        step.status = "submitted"
        step.job = jobs[0]
        step.jobs = list(jobs)
        step.note = "；".join(f"{k} ×{g['n']}" for k, g in summ["groups"].items())[:200]
        if conflicts:
            step.note = (step.note + f"；预检有 {len(conflicts)} 处跳过（例 {conflicts[0].get('reason')}）")[:200]
        return {"ok": True, "job": jobs[0], "jobs": jobs, "upgraded": len(pairs), "conflicts": conflicts[:5],
                "missing": missing or None, "evolution": evo_info,
                "reason": step.note}

    def upgrade_factory(self, kinds: list[str] | None = None, build_mode: str | None = None) -> dict[str, Any]:
        """plan_upgrade + execute_plan 一步做完（研究完成新档建筑后调用）。"""
        out = self.plan_upgrade(kinds)
        if out.get("nothing"):
            return out
        run = self.rt.execute_plan(out["id"], build_mode)
        return {"plan": out, "run": run}

    # ------------------------------------------------------------------ 补装插件

    def _sample_targets(self, samples: int, interval_s: float) -> list[list[dict[str, Any]]]:
        out: list[list[dict[str, Any]]] = []
        for i in range(max(1, samples)):
            if i:
                time.sleep(interval_s)
            res = self.rt.bridge.call("module_targets", {"surface": self.rt.s.surface}) or {}
            out.append(lua_list(res.get("targets")))
        return out

    def plan_modules(self, policy: str = "auto", recipes: list[str] | None = None, samples: int = 6,
                     interval_s: float = 5.0) -> dict[str, Any]:
        """给 AI 已建、有插件槽的机器（组装机、化工厂、炼油厂、采矿机、抽油机）补装插件，只出计划。

        按配方分组，隔 interval_s 秒采样 samples 次机器状态，再看近十分钟产量统计（原料消耗大于产出的，吃它的组按原料不够处理）：
        policy=auto 时一直在干活的组装速度插件、缺料的组装产能插件、堵料的组装产能插件（装完还跟得上下游才装），
        预测不增产的组不装；speed/prod/efficiency 是全组统一装。会降产的组不装。
        只用配方已解锁的插件；耗电不够时计划前面先加电站，并经 L7 EvolutionService 校验流率合同与限速器。"""
        if policy not in POLICIES:
            raise CommandError(f"插件策略只能是 {list(POLICIES)}")
        self.rt.refresh_game_data()
        avail = sorted(m for m in self.rt.data.modules if self.rt.tech.recipe_enabled(m))
        if not avail:
            return {"nothing": True, "reason": "还没有解锁任何插件配方（先研究 modules → speed-module / productivity-module）"}
        groups = group_targets(self._sample_targets(samples, interval_s))
        names = sorted({i.name for g in groups.values() if g.get("recipe") in self.rt.data.recipes
                        for r in [self.rt.data.recipes[g["recipe"]]] for i in r.ingredients + r.products})
        made: dict[str, float] = {}
        used: dict[str, float] = {}
        if names:
            prod = self.rt.bridge.call("production", {"surface": self.rt.s.surface, "items": names, "precision": "ten_minutes"}) or {}
            for k, v in prod.items():
                if isinstance(v, dict):
                    made[k] = float(v.get("made") or 0) / 60
                    used[k] = float(v.get("used") or 0) / 60
        flow_limits(groups, self.rt.data, made, used)
        if recipes:
            groups = {k: g for k, g in groups.items() if g["key"] in recipes or g.get("recipe") in recipes}
        ents: list[dict[str, Any]] = []
        report: dict[str, Any] = {}
        bom: dict[str, int] = {}
        delta_w = 0.0
        group_factors: dict[str, float] = {}
        for k, g in sorted(groups.items()):
            d = decide(g, self.rt.data, policy, avail)
            row: dict[str, Any] = {"n": g["n"], "now": _mods_str(g["current"]),
                                   "status": {s: round(v, 2) for s, v in sorted(g["share"].items())}}
            if d.get("state"):
                row["state"] = d["state"]
            if g.get("short"):
                row["supply"] = round(g["supply"], 2)
            if not d["want"]:
                row["skip"] = d["why"]
                report[k] = row
                continue
            row.update({"want": _mods_str(d["want"]), "speed_x": d["speed_x"], "out_x": d["out_x"],
                        "pred": f"{d['rel']:+.0%}"})
            report[k] = row
            delta_w += d["delta_w"]
            rn = g.get("recipe")
            if rn and rn in self.rt.data.recipes:
                fac = float(d["speed_x"]) * float(d["out_x"])
                for p_it in self.rt.data.recipes[rn].products:
                    group_factors[p_it.name] = max(group_factors.get(p_it.name, 0.0), fac)
            for e in g["ents"]:
                ents.append({"n": e["n"], "x": e["x"], "y": e["y"], "mo": d["want"], "fill": True})
                cur = list(e["mo"])
                for i, m in enumerate(d["want"]):
                    if i >= len(cur) or cur[i] != m:
                        bom[m] = bom.get(m, 0) + 1
        if not ents:
            return {"nothing": True, "groups": report, "available": avail}
        budget = self._read_power_budget()
        self._sync_world_ledgers_for_evolution(budget)
        target_mods, new_caps, asset_ids, target_tiles = self._estimate_module_evolution(ents, group_factors)
        step = PlanStep(id="s1-modules", kind="modules", title=f"补装插件 {len(ents)} 台",
                        params={"entities": ents, "policy": policy}, bom=dict(sorted(bom.items())),
                        power_kw=round(delta_w / 1000, 1), entities=len(ents))
        plan, power, evo = self._plan_with_power(
            step, delta_w / 1000, "modules", {}, "装插件",
            budget=budget,
            evo_kind="install_modules",
            target_modules=target_mods,
            new_capacities=new_caps,
            target_asset_ids=asset_ids,
            target_tiles=target_tiles,
        )
        return {**plan.brief(), "groups": report, "available": avail, "delta_mw": round(delta_w / 1e6, 2),
                "power": power, "evolution": evo}

    def _exec_modules(self, step: PlanStep, build_mode: str | None) -> dict[str, Any]:
        specs = [dict(e) for e in step.params.get("entities") or []]
        if not specs:
            step.status = "submitted"
            return {"ok": True, "reason": "没有要装的"}
        tiles: set[Tile] = set()
        for e in specs:
            w, h = self.rt.data.size_of(str(e["n"]))
            x0, y0 = int(round(float(e["x"]) - w / 2.0)), int(round(float(e["y"]) - h / 2.0))
            for dx in range(w):
                for dy in range(h):
                    tiles.add((x0 + dx, y0 + dy))
        self._assert_ai_ownership_for_tiles(tiles)
        mode = self.rt._mode(build_mode)
        proposal = self._resolve_step_proposal(
            step, kind="install_modules", delta_power_mw=float(step.power_kw) / 1000.0
        )
        meter_pre_fail = self._preflight_proposal_meters(proposal, mode)
        if meter_pre_fail:
            return {
                "ok": False,
                "reason": (
                    "限速器预检失败（为防止补装插件后超契约截料已中止施工）："
                    + "；".join(f"{r.get('id')}: {r.get('reason')}" for r in meter_pre_fail[:3])
                ),
                "meter_errors": meter_pre_fail,
            }
        jobs: list[int] = []
        conflicts: list[Any] = []
        need: dict[str, int] = {}
        missing: dict[str, int] = {}
        for i in range(0, len(specs), 4000):
            sub = self.rt.bridge.call("build", {"entities": specs[i:i + 4000], "mode": mode, "label": f"{step.id}-{i // 4000}",
                                             "atomic": False, "surface": self.rt.s.surface}) or {}
            if not sub.get("accepted"):
                return {"ok": False, "reason": f"游戏拒绝装插件：{sub.get('reason')} {lua_list(sub.get('conflicts'))[:3]}"}
            jobs.append(int(sub["job"]))
            conflicts += lua_list(sub.get("conflicts"))
            for k, v in (sub.get("need") or {}).items():
                need[k] = need.get(k, 0) + int(v)
            for k, v in (sub.get("missing") or {}).items():
                missing[k] = missing.get(k, 0) + int(v)
        # 同步总线模块内已补装插件的实体记录与 AssetLedger
        if self.rt.bm is not None:
            conflict_tiles: set[Tile] = {
                (int(math.floor(float(c["x"]))), int(math.floor(float(c["y"]))))
                for c in conflicts
                if isinstance(c, dict) and "x" in c and "y" in c
            }
            ov = {(round(float(e["x"]), 1), round(float(e["y"]), 1)): list(e["mo"]) for e in specs}
            updated_ents: list[Entity] = []
            for mr in self.rt.bm.state.modules + self.rt.bm.state.detached:
                for ent in mr.entities:
                    if set(ent.tiles()) & conflict_tiles:
                        continue
                    cx, cy = ent.center()
                    mo = ov.get((round(cx, 1), round(cy, 1)))
                    if mo is not None:
                        ent.modules = list(mo)
                        updated_ents.append(ent)
            if updated_ents:
                upd_tiles = {t for ent in updated_ents for t in ent.tiles()}
                upd_assets = entities_to_asset_records(
                    updated_ents,
                    owner="ai",
                    district_id=self.rt.active_district_id,
                    module_id="modules",
                )
                self.rt._save(
                    upsert_assets=upd_assets,
                    mutate_asset_ids=self._colliding_asset_ids(upd_tiles),
                    mutate_tiles=sorted(upd_tiles),
                )
        evo_info = self._commit_evolution_after_exec(
            step,
            kind="install_modules",
            delta_power_mw=float(step.power_kw) / 1000.0,
            mode=mode,
            proposal_override=proposal,
        )
        step.status = "submitted"
        step.job = jobs[0]
        step.jobs = list(jobs)
        step.note = f"{len(specs)} 台，插件 {need}"[:200]
        if conflicts:
            step.note = (step.note + f"；预检有 {len(conflicts)} 处跳过（例 {conflicts[0].get('reason')}）")[:200]
        return {"ok": True, "job": jobs[0], "jobs": jobs, "machines": len(specs), "need": need,
                "missing": missing or None, "conflicts": conflicts[:5], "evolution": evo_info, "reason": step.note}

    def fill_modules(self, policy: str = "auto", recipes: list[str] | None = None, build_mode: str | None = None,
                     samples: int = 6, interval_s: float = 5.0) -> dict[str, Any]:
        """plan_modules + execute_plan 一步做完。"""
        out = self.plan_modules(policy, recipes, samples, interval_s)
        if out.get("nothing"):
            return out
        run = self.rt.execute_plan(out["id"], build_mode)
        return {"plan": out, "run": run}

    # ------------------------------------------------------------------ 插件塔补摆（阶段 D3）

    def plan_beacons(self, recipes: list[str] | None = None, max_beacons: int = 40,
                     power: str = "steam") -> dict[str, Any]:
        """给已建的 AI 产线（组装机、化工厂、电炉、炼油厂、发射井、研究中心）周围空位规划加装插件塔（只出计划）：
        贪心挑 3×3 空位并装满最高档已解锁速度插件（顺带给已有低档插件塔升级插件）；避开穿越口列、总线预留区、
        管线送料带与玩家建筑；耗电超现有发电 95% 时计划前面先加电站（power=steam 或 solar）。未研究插件塔时排进前置研究。"""
        self.rt.refresh_game_data()
        self.rt._need_bus()
        if max_beacons < 0:
            raise CommandError("max_beacons 不能小于 0")
        res = plan_retrofit_beacons(self.rt.operations_context(), recipes=recipes, max_beacons=max_beacons)
        if res.get("nothing"):
            return {"nothing": True, "reason": res.get("reason", "没有可加装的位置"), "groups": res.get("groups", {})}
        placements = res["placements"]
        upgrades = res["upgrades"]
        budget = self._read_power_budget()
        self._sync_world_ledgers_for_evolution(budget)
        target_mods, new_caps, asset_ids, target_tiles = self._estimate_beacon_evolution(placements, upgrades)
        placed_param = [
            {"mod_id": mid, "beacon": b.model_dump(), "pole": p.model_dump() if p is not None else None}
            for mid, b, p in placements
        ]
        n_b = len(placements)
        n_u = len(upgrades)
        title = (f"加装插件塔 {n_b} 座（装 2×{res['beacon_module']}）"
                 + (f"、升级已有插件塔 {n_u} 座" if n_u else ""))
        step = PlanStep(id="s1-beacons", kind="beacons", title=title,
                        params={"placements": placed_param, "upgrades": upgrades, "recipes": recipes or [],
                                "_recipes": [BEACON, res["beacon_module"]]},
                        bom=res["bom"], power_kw=res["delta_kw"], entities=n_b + n_u)
        plan, pw_info, evo = self._plan_with_power(
            step, res["delta_kw"], "beacons", {}, "加装插件塔", power=power,
            budget=budget,
            evo_kind="add_beacons",
            target_modules=target_mods,
            new_capacities=new_caps,
            target_asset_ids=asset_ids,
            target_tiles=target_tiles,
        )
        path = self.rt.tech.path_for_recipes([BEACON, res["beacon_module"]])
        if path.techs:
            step.status = "waiting_research"
            step.research = list(path.techs)
            plan.research = path
            plan.steps.insert(0, PlanStep(id="research", kind="research",
                                          title=f"研究 {' → '.join(path.techs)}",
                                          params={"techs": list(path.techs)}))
            self.rt._save()
        return {**plan.brief(), "beacons_added": n_b, "beacons_upgraded": n_u,
                "beacon_module": res["beacon_module"], "groups": res["groups"],
                "delta_mw": round(res["delta_kw"] / 1000, 2), "power": pw_info, "evolution": evo}

    def _exec_beacons(self, step: PlanStep, build_mode: str | None) -> dict[str, Any]:
        bm = self.rt._need_bus()
        mode = self.rt._mode(build_mode)
        raw_pl = list(step.params.get("placements") or [])
        upgrades = [dict(u) for u in (step.params.get("upgrades") or [])]
        trial = bm.state.model_copy(deep=True)
        by_id = {m.id: m for m in trial.modules + trial.detached}
        to_build: list[tuple[str, Entity, Entity | None, list[Entity]]] = []
        specs: list[dict[str, Any]] = []
        target_tiles: set[Tile] = set()
        for item in raw_pl:
            mid = str(item["mod_id"])
            b = Entity.model_validate(item["beacon"])
            p = Entity.model_validate(item["pole"]) if item.get("pole") else None
            ents = [b] + ([p] if p is not None else [])
            target_tiles |= {t for ent in ents for t in ent.tiles()}
            to_build.append((mid, b, p, ents))
            specs.extend(self.rt._specs(ents))
        bw, bh = self.rt.data.size_of(BEACON)
        for u in upgrades:
            ux0 = int(round(float(u["x"]) - bw / 2.0))
            uy0 = int(round(float(u["y"]) - bh / 2.0))
            for dx in range(bw):
                for dy in range(bh):
                    target_tiles.add((ux0 + dx, uy0 + dy))
        self._assert_ai_ownership_for_tiles(target_tiles)
        jobs: list[int] = []
        missing: dict[str, int] = {}
        placed = 0
        skipped = 0
        clean_placements: list[tuple[str, Entity, Entity | None]] = []
        clean_specs: list[dict[str, Any]] = []
        clean_tiles: set[Tile] = set()
        trial2: Any = None
        if specs:
            # 先在副本上校验总线供电与零重叠
            for mid, _, _, ents in to_build:
                if mid in by_id:
                    by_id[mid].entities.extend(ents)
            rep = bm.validate(trial)
            if not rep.ok:
                return {"ok": False, "reason": f"总线状态校验不过：碰撞 {rep.collisions[:3]}，未供电 {rep.power.unpowered[:5]}"}
            pre = self.rt.bridge.call("check_placement", {"entities": specs, "mode": mode, "surface": self.rt.s.surface}) or {}
            bad_idx = {int(cf["i"]) - 1 for cf in lua_list(pre.get("conflicts"))
                       if isinstance(cf, dict) and cf.get("i") is not None}
            # 过滤掉游戏里临时有冲突的单座插件塔，其余照建
            trial2 = bm.state.model_copy(deep=True)
            by_id2 = {m.id: m for m in trial2.modules + trial2.detached}
            idx = 0
            for mid, b, p, ents in to_build:
                idxs = list(range(idx, idx + len(ents)))
                idx += len(ents)
                if any(k in bad_idx for k in idxs):
                    skipped += 1
                    continue
                placed += 1
                clean_placements.append((mid, b, p))
                clean_tiles |= {t for ent in ents for t in ent.tiles()}
                if mid in by_id2:
                    by_id2[mid].entities.extend(ents)
                clean_specs.extend(self.rt._specs(ents))

        # 构造精准的演进提案（若有冲突跳过，按实际待建项重算）并在施工前预检所需限速器
        planned_proposal = self._resolve_step_proposal(
            step, kind="add_beacons", delta_power_mw=float(step.power_kw) / 1000.0
        )
        if skipped > 0:
            if clean_placements or upgrades:
                t_mods, n_caps, a_ids, t_tiles = self._estimate_beacon_evolution(clean_placements, upgrades)
                actual_kw = self._beacon_delta_kw(clean_placements, upgrades)
                snap_now = self.rt.store.snapshot(self.rt.s.surface)
                eff_proposal = self.rt.evolution.build_proposal(
                    self.rt.s.surface,
                    proposal_id=planned_proposal.proposal_id,
                    kind="add_beacons",
                    target_modules=t_mods,
                    delta_power_mw=actual_kw / 1000.0,
                    new_capacities=n_caps,
                    capability=self.rt.capability_profile(),
                    target_asset_ids=a_ids or None,
                    target_tiles=t_tiles or None,
                    human_margin=self.rt.s_margin(),
                    allow_cold_start=snap_now.power_ledger().total_capacity_mw("main") <= 1e-9,
                )
                if planned_proposal.prerequisite_power_plan and not eff_proposal.prerequisite_power_plan:
                    eff_proposal.prerequisite_power_plan = list(planned_proposal.prerequisite_power_plan)
            else:
                eff_proposal = None
        else:
            eff_proposal = planned_proposal

        if eff_proposal is not None and (clean_specs or upgrades):
            meter_pre_fail = self._preflight_proposal_meters(eff_proposal, mode, extra_blocked=clean_tiles)
            if meter_pre_fail:
                return {
                    "ok": False,
                    "reason": (
                        "限速器预检失败（为防止加插件塔后超契约截料已中止施工）："
                        + "；".join(f"{r.get('id')}: {r.get('reason')}" for r in meter_pre_fail[:3])
                    ),
                    "meter_errors": meter_pre_fail,
                }

        if clean_specs:
            sub = self.rt.bridge.call("build", {"entities": clean_specs, "mode": mode, "label": step.id,
                                             "atomic": True, "surface": self.rt.s.surface}) or {}
            if not sub.get("accepted"):
                return {"ok": False, "reason": f"游戏拒绝建插件塔：{sub.get('reason')}"}
            jobs.append(int(sub["job"]))
            for k, v in (sub.get("missing") or {}).items():
                missing[k] = missing.get(k, 0) + int(v)
            bm.state = trial2
            new_b_ents = [
                ent
                for _, b_e, p_e in clean_placements
                for ent in ([b_e] + ([p_e] if p_e is not None else []))
            ]
            self.rt._save(
                upsert_assets=entities_to_asset_records(
                    new_b_ents,
                    owner="ai",
                    district_id=self.rt.active_district_id,
                    module_id="beacons",
                )
            )

        upgraded_ok = 0
        upgrade_err = ""
        if upgrades:
            up_specs = [{k: v for k, v in u.items() if k != "mod_id"} for u in upgrades]
            sub_u = self.rt.bridge.call("build", {"entities": up_specs, "mode": mode, "label": f"{step.id}-fill",
                                               "atomic": False, "surface": self.rt.s.surface}) or {}
            if not sub_u.get("accepted"):
                upgrade_err = str(sub_u.get("reason") or "未接受")
                if placed == 0:
                    return {
                        "ok": False,
                        "placed": 0,
                        "upgraded": 0,
                        "skipped": skipped,
                        "reason": f"游戏拒绝升级插件塔：{upgrade_err}",
                    }
            else:
                upgraded_ok = len(upgrades)
                if sub_u.get("job") is not None:
                    jobs.append(int(sub_u["job"]))
                for k, v in (sub_u.get("missing") or {}).items():
                    missing[k] = missing.get(k, 0) + int(v)
                # 同步总线记录里已有插件塔的插件列表与 AssetLedger
                by_cur = {m.id: m for m in bm.state.modules + bm.state.detached}
                for u in upgrades:
                    mr = by_cur.get(str(u.get("mod_id") or ""))
                    if mr:
                        for e in mr.entities:
                            cx, cy = e.center()
                            if e.name == BEACON and abs(cx - float(u["x"])) < 0.1 and abs(cy - float(u["y"])) < 0.1:
                                e.modules = list(u["mo"])
                up_tiles: set[Tile] = set()
                up_beacon_specs: list[dict[str, Any]] = []
                for u in upgrades:
                    ux0 = int(round(float(u["x"]) - bw / 2.0))
                    uy0 = int(round(float(u["y"]) - bh / 2.0))
                    up_beacon_specs.append({
                        "name": BEACON,
                        "x": ux0,
                        "y": uy0,
                        "w": bw,
                        "h": bh,
                        "modules": list(u["mo"]),
                    })
                    for dx in range(bw):
                        for dy in range(bh):
                            up_tiles.add((ux0 + dx, uy0 + dy))
                up_beacon_assets = entities_to_asset_records(
                    up_beacon_specs,
                    owner="ai",
                    district_id=self.rt.active_district_id,
                    module_id="beacons",
                )
                self.rt._save(
                    upsert_assets=up_beacon_assets,
                    mutate_asset_ids=self._colliding_asset_ids(up_tiles),
                    mutate_tiles=sorted(up_tiles),
                )

        evo_info: dict[str, Any] | None = None
        if placed > 0 or upgraded_ok > 0:
            if upgrades and upgraded_ok == 0:
                # 新建成功但升级被拒：按实际仅落地的新塔重算演进提案
                t_mods, n_caps, _, _ = self._estimate_beacon_evolution(clean_placements, [])
                actual_kw = self._beacon_delta_kw(clean_placements, [])
                snap_now = self.rt.store.snapshot(self.rt.s.surface)
                eff_proposal = self.rt.evolution.build_proposal(
                    self.rt.s.surface,
                    proposal_id=planned_proposal.proposal_id,
                    kind="add_beacons",
                    target_modules=t_mods,
                    delta_power_mw=actual_kw / 1000.0,
                    new_capacities=n_caps,
                    capability=self.rt.capability_profile(),
                    allow_cold_start=snap_now.power_ledger().total_capacity_mw("main") <= 1e-9,
                )
                if planned_proposal.prerequisite_power_plan and not eff_proposal.prerequisite_power_plan:
                    eff_proposal.prerequisite_power_plan = list(planned_proposal.prerequisite_power_plan)
            evo_info = self._commit_evolution_after_exec(
                step,
                kind="add_beacons",
                delta_power_mw=eff_proposal.delta_power_mw if eff_proposal is not None else 0.0,
                mode=mode,
                proposal_override=eff_proposal,
            )
        step.status = "submitted"
        step.job = jobs[0] if jobs else None
        step.jobs = list(jobs)
        step.note = (
            f"新建插件塔 {placed} 座"
            + (f"、升级 {upgraded_ok} 座" if upgraded_ok else "")
            + (f"（升级被拒：{upgrade_err}）" if upgrade_err else "")
            + (f"（冲突跳过 {skipped} 座）" if skipped else "")
        )
        return {"ok": True, "job": step.job, "jobs": jobs, "placed": placed, "upgraded": upgraded_ok,
                "skipped": skipped, "missing": missing or None, "evolution": evo_info, "reason": step.note}

    def add_beacons(self, recipes: list[str] | None = None, build_mode: str | None = None,
                    max_beacons: int = 40, power: str = "steam") -> dict[str, Any]:
        """plan_beacons + execute_plan 一步做完。"""
        out = self.plan_beacons(recipes=recipes, max_beacons=max_beacons, power=power)
        if out.get("nothing"):
            return out
        run = self.rt.execute_plan(out["id"], build_mode)
        return {"plan": out, "run": run}

    # ------------------------------------------------------------------ 升级科技

    def upgrade_research(self, apply: bool = True) -> dict[str, Any]:
        """把“下一档建筑”的研究（2 型组装机、快速机械臂、快速传送带等）排进研究队列末尾。"""
        self.rt.refresh_game_data()
        sugg = self.rt.tech.upgrade_suggestions(self.rt.data)
        queued: list[str] = []
        if apply:
            for sg in sugg:
                for t in sg["path"]:
                    tech = self.rt.tech.techs.get(t)
                    if tech is None or tech.researched or tech.trigger or t in queued:
                        continue
                    try:
                        self.rt.set_research(t, "append")
                        queued.append(t)
                    except Exception:  # noqa: BLE001 - 已在队列
                        continue
        return {"suggest": [{"kind": s["kind"], "now": s["now"], "next": s["next"], "tech": s["tech"],
                             "packs": s["packs"], **({"triggers": s["triggers"]} if s["triggers"] else {})}
                            for s in sugg], "queued": queued}
