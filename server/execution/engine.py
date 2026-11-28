"""L8 统一施工执行引擎（ExecutionEngine）：计划逐步执行、Barrier 同步、采矿/流体/送料带/点火、定额放行与 ExecUnit 调度。"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from server.operations import defense as dfn
from server.core.utils import CommandError
from server.perception.scanner import FREE
from server.planning.models import LANE_KINDS, POWER_GEN_KINDS
from server.world import AssetRecord, DeferredHook, ExecUnit, WorldTransaction, entities_to_asset_records
from server.rules.gamedata import lua_list
from server.planning import BUS_KINDS, Plan, PlanStep, module_layout, step_recipes
from server.core.rcon_client import BridgeError
from server.logistics.mining import SupplyError, SupplyRec
from server.geometry.templates.base import BELTS, OPPOSITE, SPLITTERS, UNDERGROUNDS, E, Entity, Layout, N, S, Tile, W, add, make
from server.operations.terrain_ops import exec_terrain

log = logging.getLogger("fai.engine")

MAX_TAP_DIST = 400


class ExecutionEngine:
    def __init__(self, rt: Any) -> None:
        self.rt = rt

    """计划步骤分发、角色模式防竞态推进、采矿/流体/送料带执行、电站点火与定额控制。"""

    def execute_plan(self, plan_id: str, build_mode: str | None = None, max_steps: int = 20,
                     wait_character: bool = False, step_timeout_s: float = 300.0) -> dict[str, Any]:
        """按顺序执行计划里能做的步骤；等研究的步骤跳过，研究完成后再调用一次即可继续。

        character（拟真虚拟玩家）模式下为防前后步竞态（未建好旧总线带就拆/盖新带或电路接线找不到目标），
        每次推进前会核对前序施工任务是否完工：wait_character=True 时顺序等到虚拟玩家逐项建完（每步上限 step_timeout_s 秒）；
        wait_character=False 时若前序或刚下发的角色任务仍在运行/缺料，暂停返回 in_progress，待完工后再调用继续。"""
        plan = self.rt.find_plan(plan_id)
        if plan is None:
            raise CommandError(f"没有计划 {plan_id}")
        with self.in_plan_district(plan):
            before = self.rt.active_district_id
            out = self._execute_plan_here(plan, plan_id, build_mode, max_steps, wait_character, step_timeout_s)
            if self.rt.active_district_id != before:
                # 施工途中原领地满了、溢出到新领地：剩下的步骤在新领地接着建，计划改记新领地，
                # 否则下次继续时切回旧领地，又溢出再开一个领地（实机 2026-11-28 种子街）
                plan.district_id = self.rt.active_district_id
                out["district_moved"] = {"from": before, "to": plan.district_id}
                self.rt._save()
            return out

    @contextmanager
    def in_plan_district(self, plan: Plan) -> Iterator[None]:
        """在计划所属领地里执行（总线句柄、送料记录都按领地分开），结束后切回原领地。
        2026-11-27 实机第 5 局：大模型的计划建在新领地 bus-2 后激活领地停在 bus-2，再给 bus-main 的 p6 补送料时
        看不见 p6 已有的送料记录，重复补了两遍电站煤与铜矿送料。"""
        target = str(getattr(plan, "district_id", "") or "")
        prev = self.rt.active_district_id
        # 常见情况（就在计划领地里）不做账本快照：快照是整本深拷贝，execute_plan 调用很频繁
        if not target or target == prev or target not in self.rt.store.snapshot(self.rt.s.surface).spatial.districts:
            yield
            return
        self.rt.switch_district(target)
        try:
            yield
        finally:
            try:
                self.rt.switch_district(prev)
            except CommandError as ex:
                log.warning("切回领地 %s 失败：%s", prev, ex)

    def _execute_plan_here(self, plan: Plan, plan_id: str, build_mode: str | None, max_steps: int,
                           wait_character: bool, step_timeout_s: float) -> dict[str, Any]:
        self.rt.refresh_game_data()
        if self.rt.bm is None and any(s.kind in BUS_KINDS for s in plan.steps):
            self.rt.init_main_bus()
        results: list[dict[str, Any]] = []
        in_progress: dict[str, Any] | None = None
        self.rt._running = plan
        try:
            in_progress = self._run_steps(plan, build_mode, max_steps, results,
                                          wait_character=wait_character, step_timeout_s=step_timeout_s)
        finally:
            self.rt._running = None
        link = self._link_pending_power(plan, build_mode) if in_progress is None else None
        if link:
            results.append(link)
        self.rt._save()
        out: dict[str, Any] = {
            "plan": plan_id, "results": results,
            "left": [s.id for s in plan.steps if s.status not in ("done", "submitted", "skipped")],
        }
        hooks_res = self.rt.flush_hooks()
        if hooks_res.get("fired"):
            out["hooks_fired"] = hooks_res["fired"]
        if in_progress is not None:
            out["in_progress"] = in_progress
        return out

    def supply_plan_ports(self, plan_id: str, build_mode: str | None = None, run: bool = True,
                          step_timeout_s: float = 300.0) -> dict[str, Any]:
        """给已建好、却没有人送料的外部口（原矿/煤）补采矿送料步骤，然后按计划执行。
        用于规划时没带采矿（mine=False）或采矿步骤失败的计划：外部口坐标从步骤施工记录 _ports 里取，
        不用大模型猜坐标、也不另开新计划（2026-11-27 实机第 5 局：p6 红瓶线建成后冶炼口从没进过料，
        大模型找不到口子坐标、反复新开计划）。之前失败的同口采矿步骤改回待执行重试一次。"""
        plan = self.rt.find_plan(plan_id)
        if plan is None:
            raise CommandError(f"没有计划 {plan_id}")
        with self.in_plan_district(plan):
            return self._supply_plan_ports_here(plan, plan_id, build_mode, run, step_timeout_s)

    def _supply_plan_ports_here(self, plan: Plan, plan_id: str, build_mode: str | None, run: bool,
                                step_timeout_s: float) -> dict[str, Any]:
        raw = set(self.rt.data.resources)
        covered: dict[tuple[str, str], PlanStep] = {}
        for ms in plan.steps:
            if ms.kind == "mining":
                for port in ms.params.get("ports") or []:
                    covered[(str(ms.params.get("for")), str(port))] = ms
        belt = self.rt.bm.state.belt_now if self.rt.bm else "transport-belt"
        pole = self.rt.tech.best("pole", self.rt.data)
        added: list[str] = []
        retried: list[str] = []
        pending: list[str] = []
        already: list[str] = []
        for st in list(plan.steps):
            if st.status not in ("done", "submitted"):   # instant/ghost 建好是 submitted，角色模式完工是 done
                continue
            ports = [p for p in st.params.get("_ports") or []
                     if p.get("items") and all(i in raw for i in p["items"]) and p.get("at") is not None]
            todo: list[str] = []
            for p in ports:
                sid = f"{plan.id}:{st.id}:{p['port']}"
                if sid in self.rt.supplier.recs:
                    already.append(sid)
                    continue
                ms = covered.get((st.id, str(p["port"])))
                if ms is not None and ms.status == "failed":
                    ms.status = "pending"
                    if ms.id not in retried:
                        retried.append(ms.id)
                    continue
                if ms is not None and ms.status not in ("done", "submitted"):
                    if ms.id not in pending:
                        pending.append(ms.id)  # 已有待执行的采矿步骤（之前补过还没建）
                    continue
                todo.append(str(p["port"]))
            if not todo:
                continue
            what = "、".join("+".join(p["items"]) for p in ports if str(p["port"]) in todo)
            n = len(plan.steps) + 1
            sid_new = f"s{n}-mine-{st.item or st.kind}"
            while any(x.id == sid_new for x in plan.steps):
                n += 1
                sid_new = f"s{n}-mine-{st.item or st.kind}"
            ms_new = PlanStep(id=sid_new, kind="mining", title=f"采矿送料 → {st.id}（{what}，补接）",
                              params={"for": st.id, "ports": todo, "drill": "electric-mining-drill",
                                      "belt": belt, "pole": pole, "what": what, "fuel": {},
                                      "_bus": [belt, self.rt.data.underground_for(belt)]},
                              needs=[st.id])
            plan.steps.insert(plan.steps.index(st) + 1, ms_new)
            added.append(sid_new)
        self.rt._save()
        out: dict[str, Any] = {"plan": plan_id, "added": added, "retried": retried, "pending": pending,
                               "already_supplied": already}
        # 计划所在领地里没人送料的西端车道（溢出到新领地时开的）：从别的领地接过来
        links = self.feed_starved_lanes(build_mode)
        if links:
            out["lane_links"] = links
        if not added and not retried and not pending:
            if not links:
                out["note"] = "这个计划已建好的外部口都已有送料（或没有原矿/煤外部口）"
            return out
        if run:
            out["run"] = self.execute_plan(plan_id, build_mode=build_mode,
                                           max_steps=len(added) + len(retried) + len(pending) + 2,
                                           wait_character=True, step_timeout_s=step_timeout_s)
        return out

    def _job_state(self, job: int) -> dict[str, Any]:
        try:
            return self.rt.bridge.call("job_status", {"id": job}) or {}
        except BridgeError as ex:
            if "找不到任务" in str(ex):
                return {"state": "gone", "id": job}
            raise

    def _check_character_step(self, step: PlanStep, wait: bool, timeout_s: float) -> dict[str, Any] | None:
        """核对 character 模式下已下发步骤的施工任务；仍在进行或阻塞时返回状态摘要，已完工返回 None。"""
        job_ids = list(step.jobs) if step.jobs else ([int(step.job)] if step.job is not None else [])
        if not job_ids:
            return None
        all_done = True
        if wait:
            self._ensure_room()
        for jid in job_ids:
            st = self.rt._wait_job(int(jid), timeout_s=timeout_s) if wait else self._job_state(int(jid))
            state = str(st.get("state") or "")
            if state == "blocked":
                # 缺料阻塞的任务不会自己重试：要先补齐材料再显式恢复，否则 execute_plan 只会一直报缺料
                # （2026-11-27 第 3 局：背包里已有 2 台电动采矿机仍报缺）。等待模式下先用自举补料逻辑手搓齐；
                # 必须先补料再恢复——先恢复的话状态读成 running、补料分支进不去，任务很快又缺料阻塞。
                miss = {str(k): int(v) for k, v in (st.get("missing") or {}).items() if int(v or 0) > 0}
                supplied = bool(wait and miss and self._self_supply(miss))
                try:
                    self.rt.bridge.call("job_resume", {"id": int(jid)})
                    st = self.rt._wait_job(int(jid), timeout_s=timeout_s) if supplied else self._job_state(int(jid))
                    state = str(st.get("state") or "")
                except BridgeError:
                    pass
            if state in ("running", "blocked", "cancelled", "failed"):
                return {"step": step.id, "job": int(jid), "state": state,
                        "counts": st.get("counts"), "missing": st.get("missing")}
            if state not in ("done", "done_with_conflicts", "gone"):
                all_done = False
        if all_done:
            step.status = "done"
        return None

    def resume_blocked_jobs(self, timeout_s: float = 600.0, max_jobs: int = 6) -> dict[str, Any]:
        """所有因缺料卡住的角色施工任务（含不属于任何计划、大模型直接下的采矿送料任务）：逐个补料、恢复、等完工。
        2026-11-27 实机第 5 局：新送料腿的煤分接自一条卡在 376/691 的手动送料腿，那条腿不在任何计划里，没人去续建。"""
        jobs = lua_list(self.rt.bridge.call("job_status", {}) or [])
        out: list[dict[str, Any]] = []
        for j in jobs:
            if len(out) >= max_jobs:
                break
            if not isinstance(j, dict) or j.get("mode") != "character" or j.get("state") != "blocked":
                continue
            jid = int(j["id"])
            self._ensure_room()
            miss = {str(k): int(v) for k, v in (j.get("missing") or {}).items() if int(v or 0) > 0}
            supplied = bool(miss) and self._self_supply(miss)
            try:
                self.rt.bridge.call("job_resume", {"id": jid})
            except BridgeError as ex:
                out.append({"job": jid, "label": j.get("label"), "error": str(ex)})
                continue
            st = self.rt._wait_job(jid, timeout_s=timeout_s) or {}
            out.append({"job": jid, "label": j.get("label"), "supplied": supplied, "state": st.get("state"),
                        "counts": st.get("counts"), "missing": st.get("missing")})
        if not out:
            return {"jobs": [], "note": "没有因缺料卡住的角色施工任务"}
        return {"jobs": out}

    def _ensure_room(self) -> None:
        """角色背包满了会卡在手搓/挖矿上，施工任务看着是 running 却永远不动：等之前先腾地方。"""
        from server.execution.bootstrap import ZeroBootstrapper

        try:
            inv = self.rt.control_agent("inventory") or {}
            if int(inv.get("empty_slots") if inv.get("empty_slots") is not None else 99) >= 6:
                return
            boot = ZeroBootstrapper(self.rt)
            if not boot.st.depot_chests and not boot._find_depot():
                log.warning("角色背包满了，但找不到可存放的 AI 箱子")
                return
            self.rt.control_agent("clear")   # 被清的施工任务由 Mod 孤儿看门狗排回
            boot._make_room()
        except Exception as ex:  # noqa: BLE001 - 腾地方失败不打断施工等待
            log.warning("角色背包腾地方失败：%s", ex)

    def _self_supply(self, missing: dict[str, int]) -> bool:
        """角色模式缺料：复用零开局自举的补料逻辑（回燃烧村收板 → 按配方递归手搓），补齐返回 True。
        非零开局（世界账本里没有燃烧村记录）或补料失败返回 False，照旧把阻塞报给调用方。"""
        from server.execution.bootstrap import ZeroBootstrapper

        try:
            boot = ZeroBootstrapper(self.rt)
            if boot.st.hand_furnaces_center is None and boot.st.iron_center is None:
                return False
            inv = self.rt.control_agent("inventory") or {}
            if int(inv.get("empty_slots") if inv.get("empty_slots") is not None else 99) < 6:
                # 背包满了角色会卡在手搓/挖矿上永远空闲不下来：先清队列（被清的施工任务由 Mod 孤儿看门狗排回），再腾地方
                self.rt.control_agent("clear")
                boot._make_room(missing)
            boot._wait_idle()
            boot._acquire_and_craft(missing)
            return True
        except Exception as ex:  # noqa: BLE001 - 补料失败不打断 execute_plan，只把阻塞报出去
            log.warning("角色自动补料失败（%s）：%s", missing, ex)
            return False

    @property
    def lane_reserve(self) -> int:
        """正在执行的计划里还没建的、建完会加车道的步骤数。"""
        p = self.rt._running
        if p is None:
            return 0
        return sum(1 for s in p.steps if s.kind in LANE_KINDS and s.status not in ("done", "submitted", "skipped"))

    @property
    def slot_reserve(self) -> int:
        """正在执行的计划里还没建的总线模块一共要占多宽（模块宽 + 槽位间隙）：总线会往东延这么远，
        采矿场、送料带不能先占（2026-11-24 实机 p15：97 步的计划总线要东延 700 多格，第 2 步电站的送煤带
        铺在当时东头 200 格外，第 44 步炼钢模块的车道撞上它）。"""
        p = self.rt._running
        if p is None or self.rt.bm is None:
            return 0
        tot = 0
        for st in p.steps:
            if st.kind not in BUS_KINDS or st.kind in self.rt.detached_kinds or st.status in ("done", "submitted", "skipped"):
                continue
            try:
                w = module_layout(st.kind, st.params, self.rt.data).size()[0]
            except Exception:  # noqa: BLE001 - 估不出来按常见宽度
                w = 12
            tot += w + self.rt.bm.state.slot_gap
        return tot

    @property
    def slot_height_reserve(self) -> int:
        """正在执行的计划里还没建的总线模块最大高度 + 4 格余量（默认 45，含折行高模块时自动扩到最高 68）。"""
        p = self.rt._running
        if p is None:
            return 45
        h = 41
        for st in p.steps:
            if st.kind not in BUS_KINDS or st.kind in self.rt.detached_kinds or st.status in ("done", "submitted", "skipped"):
                continue
            try:
                h = max(h, module_layout(st.kind, st.params, self.rt.data).size()[1])
            except Exception:  # noqa: BLE001
                pass
        return min(68, h + 4)

    def _run_steps(self, plan: Plan, build_mode: str | None, max_steps: int, results: list[dict[str, Any]],
                   wait_character: bool = False, step_timeout_s: float = 300.0) -> dict[str, Any] | None:
        mode = self.rt._mode(build_mode)
        if mode == "character":
            # 先确认前序已下发步骤是否已由虚拟玩家建完；未完或阻塞时不抢跑下一步
            for prev in plan.steps:
                if prev.status == "submitted" and prev.job is not None:
                    pend = self._check_character_step(prev, wait_character, step_timeout_s)
                    if pend is not None:
                        results.append({"step": prev.id, "status": pend["state"], "job": pend["job"],
                                        **({"missing": pend["missing"]} if pend.get("missing") else {})})
                        return pend
        n = 0
        for step in plan.steps:
            if n >= max_steps:
                break
            if step.status in ("done", "submitted", "skipped"):
                continue
            if step.status == "waiting_research":
                path = self.rt.tech.path_for_recipes(step_recipes(step) + list(step.bom))
                extra_t = [str(t) for t in step.params.get("_techs") or [] if not self.rt.tech.researched(str(t))]
                if path.techs or extra_t:
                    results.append({"step": step.id, "status": "waiting_research",
                                    "techs": list(dict.fromkeys(path.techs + self.rt.tech._closure(extra_t)))})
                    continue
                step.status = "pending"
            if any(plan.step(d).status not in ("done", "submitted") for d in step.needs if d):
                results.append({"step": step.id, "status": "waiting", "needs": step.needs})
                continue
            out = self._exec_step(step, build_mode, plan)
            n += 1
            results.append({"step": step.id, **{k: v for k, v in out.items() if k in
                                                 ("ok", "job", "x", "reason", "external", "missing", "techs", "link",
                                                  "supply", "kick", "tap", "evolution")}})
            if not out.get("ok"):
                step.status = "failed"
                step.note = str(out.get("reason", ""))[:200]
                break
            if mode == "character" and step.job is not None:
                pend = self._check_character_step(step, wait_character, step_timeout_s)
                if pend is not None:
                    return pend
        return None

    def _link_pending_power(self, plan: Plan, build_mode: str | None) -> dict[str, Any] | None:
        """从零开局时电站先于总线建成，那时没有杆子可接；产线建好后在这里补拉电线。"""
        if self.rt.bm is None or not self.rt.bm.state.poles:
            return None
        for step in plan.steps:
            if step.kind != "power" or step.status not in ("submitted", "done") or step.params.get("_linked", True):
                continue
            px, py = step.params["_at"]
            lay = self.rt._power_block(module_layout("power", step.params, self.rt.data), int(step.params.get("_dir", N)),
                                    int(px), int(py))
            link = self.rt._link_power(lay, self.rt._mode(build_mode))
            step.params["_linked"] = bool(link.get("linked"))
            step.note = "" if step.params["_linked"] else f"接电网失败：{link.get('reason')}"
            return {"step": step.id, "ok": step.params["_linked"], "link": link}
        return None

    def _record_power_generation(
        self,
        step: PlanStep,
        plan: Plan | None,
        *,
        lay: Layout | None = None,
        out: dict[str, Any] | None = None,
    ) -> None:
        """将新建发电步的装机功率写入 L3 WorldStore PowerLedger，保持电网账本实时闭环。"""
        mw = 0.0
        if out and (out.get("mw") or out.get("max_mw")):
            mw = float(out.get("mw") or out.get("max_mw"))
        elif out and out.get("avg_kw"):
            mw = float(out["avg_kw"]) / 1000.0
        elif lay is not None and (lay.info.get("mw") or lay.info.get("max_mw")):
            mw = float(lay.info.get("mw") or lay.info.get("max_mw"))
        elif lay is not None and lay.info.get("avg_kw"):
            mw = float(lay.info["avg_kw"]) / 1000.0
        elif step.kind == "power" and step.params.get("boilers"):
            mw = float(step.params["boilers"]) * 2.0 * self.rt.data.power.steam_engine.max_power_w / 1e6
        elif step.params.get("target_mw"):
            mw = float(step.params["target_mw"])
        if mw <= 0:
            return
        gid = f"power:{plan.id if plan is not None else 'direct'}:{step.module_id or step.id}"
        self.rt.store.commit(
            WorldTransaction(
                description=f"record_power:{gid}",
                upsert_generators_mw={gid: round(mw, 4)},
                has_prerequisite_power_step=True,
            ),
            surface=self.rt.s.surface,
        )

    def _exec_step(self, step: PlanStep, build_mode: str | None, plan: Plan | None = None) -> dict[str, Any]:
        if step.kind == "research":
            queued, skipped = [], []
            for t in step.params.get("techs", []):
                tech = self.rt.tech.techs.get(t)
                if tech is None or tech.researched:
                    continue
                if tech.trigger:
                    skipped.append(f"{t}（触发式：{tech.trigger}）")
                    continue
                try:
                    self.rt.set_research(t, "append")
                    queued.append(t)
                except Exception as ex:  # noqa: BLE001 - 已在队列/不可研究
                    skipped.append(f"{t}（{str(ex)[:60]}）")
            step.status = "submitted"
            step.note = f"已排队 {queued}" + (f"，未排 {skipped}" if skipped else "")
            return {"ok": True, "techs": queued, "skipped": skipped}
        if step.kind == "power" and step.params.get("mode") == "link":
            # 不建电站，从有电源的电网拉一串电线杆接过来（建材街单独开的领地：主电网余量够时）
            res = self.rt.link_power_grids(build_mode=build_mode, max_gap=float(step.params.get("max_gap", 400.0)))
            bad = [lk for lk in res.get("links") or [] if lk.get("error") or lk.get("skipped") or lk.get("reason")]
            step.status = "failed" if bad else "submitted"
            step.note = res.get("note") or f"接通 {len(res.get('links') or []) - len(bad)} 处断开的电网"
            return {"ok": not bad, "link": res}
        if step.kind == "power":
            out = self.rt._place_power(step.params, build_mode)
            step.status = "submitted" if out.get("ok") else "failed"
            step.job = out.get("job")
            if out.get("ok"):
                step.params["_at"] = out["pump"]
                step.params["_ports"] = out.get("fuel_port") or []
                px, py = out["pump"]
                step.params["_dir"] = int(out.get("pump_dir", N))
                block = self.rt._power_block(module_layout("power", step.params, self.rt.data), step.params["_dir"],
                                          int(px), int(py))
                step.params["_anchors"] = [[e.x, e.y] for e in block.entities if e.name in self.rt.data.poles]
                step.params["_linked"] = bool((out.get("link") or {}).get("linked"))
                if not step.params["_linked"]:
                    step.note = "电站已建，总线还没有电线杆，建好第一条产线后自动接电网"
                self._record_power_generation(step, plan, lay=block, out=out)
            return out
        if step.kind == "mining":
            if plan is None:
                return {"ok": False, "reason": "采矿步骤要在计划里执行"}
            return self._exec_mining(step, plan, build_mode)
        if step.kind == "fluid":
            if plan is None:
                return {"ok": False, "reason": "管线步骤要在计划里执行"}
            return self._exec_fluid(step, plan, build_mode)
        if step.kind == "belt_link":
            if plan is None:
                return {"ok": False, "reason": "送料带连接步骤要在计划里执行"}
            return self._exec_belt_link(step, plan, build_mode)
        if step.kind == "terrain":
            out_t = exec_terrain(self.rt.operations_context(), step, build_mode)
            if out_t.get("dirty"):
                self.rt._save()
            return out_t
        if step.kind == "defense":
            return dfn.exec_defense(self.rt.operations_context(), step, build_mode)
        if step.kind == "upgrade":
            return self.rt._exec_upgrade(step, build_mode)
        if step.kind == "modules":
            return self.rt._exec_modules(step, build_mode)
        if step.kind == "beacons":
            return self.rt._exec_beacons(step, build_mode)
        if step.kind == "external_lane":
            bm = self.rt._need_bus()
            item = str(step.params["item"])
            mode = self.rt._mode(build_mode)
            if bm.state.lane_of(item) is None and hasattr(self.rt, "_ensure_crossing_clearance"):
                ok_clr, why_clr = self.rt._ensure_crossing_clearance(extra_lanes=1, mode=mode)
                if not ok_clr:
                    return {"ok": False, "reason": why_clr}
            lane = bm.add_lane(item, float(step.params["rate"]))
            self.rt._save()
            g = bm.state.geom
            tap_res = self._connect_player_tap(step, lane.index, plan, build_mode)
            step.status = "submitted"
            if tap_res.get("connected"):
                if tap_res.get("job") is not None:
                    step.job = int(tap_res["job"])
                if tap_res.get("bom"):
                    step.bom = dict(sorted(tap_res["bom"].items()))
                step.note = (
                    f"车道 {lane.index} 西端 ({lane.fc - 1},{g.lane_row(lane.index)}) "
                    f"已零破坏自动接入玩家 [TAP:{item}]（{tap_res.get('kind')}，{tap_res.get('entities', 0)} 个实体）"
                )
            else:
                why = str(tap_res.get("reason") or "未自动接线")
                step.note = (f"车道 {lane.index} 西端 ({lane.fc - 1},{g.lane_row(lane.index)}) 等待接入（{why}）；"
                             "来源是别的领地的车道时，产线建好后用 supply_ports 接带")
            self.rt._save()
            out_ext: dict[str, Any] = {"ok": True, "lane": lane.index, "reason": step.note, "tap": tap_res}
            if tap_res.get("job") is not None:
                out_ext["job"] = tap_res["job"]
            return out_ext
        lay = module_layout(step.kind, step.params, self.rt.data)
        if plan is not None:
            self._resolve_lane_refs(lay, plan)
        mid = step.module_id or self.rt._new_id(step.item or step.kind)
        if step.kind in self.rt.detached_kinds:
            res = self.rt.place_detached(lay, mid, step.kind, build_mode)
        else:
            res = self.rt.place_module(lay, mid, step.kind, build_mode)
        step.module_id = mid
        if res.ok:
            step.status = "submitted"
            step.job = res.job
            step.params["_ports"] = res.external
            rec = self.rt._need_bus().state.module(mid)
            step.params["_anchors"] = [[e.x, e.y] for e in rec.entities if e.name in self.rt.data.poles]
            # 生产流体的模块：出口登记成管网根，消耗方的“管线分接”步骤从这里接（固体外部出口如核电燃料导出不登记管网）
            outs = {p.name: p for p in lay.ports if p.kind == "out" and p.external}
            for e in res.external:
                p = outs.get(e["port"])
                if p is not None and p.items and self.rt.data.is_fluid(p.items[0]):
                    self.rt.fluids.register_producer(f"prod:{mid}:{p.name}", p.items[0], (int(e["at"][0]), int(e["at"][1])),
                                                  float(p.rate))
            if res.external:
                step.note = "外部输入：" + "；".join(f"{'+'.join(e['items'])} {e['rate']}/s 送到 {e['at']}" for e in res.external)
            for lane, n in dict(step.params.get("_grants") or {}).items():
                # 接的是以前为补给站建的定额车道：给那条产线加定额
                g = self._grant_lane(int(lane), int(n))
                step.note = (step.note + "；" if step.note else "") + g
            if step.kind in POWER_GEN_KINDS:
                self._record_power_generation(step, plan, lay=lay)
        return res.model_dump()

    def _grant_lane(self, lane: int, n: int) -> str:
        bm = self.rt._need_bus()
        for f in bm.state.feeds:
            if f.lane != lane:
                continue
            m = bm.state.module(f.module)
            if isinstance(m.info.get("quota"), dict):
                r = self.quota_add(m.id, n)
                return f"车道 {lane} 的定额产线 {m.id} 加定额 {n}（共 {r.get('grant')}）"
        return f"车道 {lane} 上没找到定额产线，没加定额"

    def quotas(self) -> list[dict[str, Any]]:
        """定额放行的产线：物品、定额、已放行件数（游戏里计数器的读数）。"""
        bm = self.rt._need_bus()
        mods = [m for m in bm.state.modules if isinstance(m.info.get("quota"), dict)]
        if not mods:
            return []
        q = [{"c": m.info["quota"]["const"], "i": m.info["quota"]["item"]} for m in mods]
        got = lua_list((self.rt.bridge.call("quota_status", {"list": q, "surface": self.rt.s.surface}) or {}).get("list"))
        out = []
        for k, m in enumerate(mods):
            r = got[k] if k < len(got) and isinstance(got[k], dict) else {}
            out.append({"module": m.id, "item": m.info["quota"]["item"], "grant": m.info["quota"]["grant"],
                        "game_grant": r.get("g"), "passed": r.get("passed"), "found": bool(r.get("ok"))})
        return out

    def quota_add(self, module_id: str, n: int) -> dict[str, Any]:
        """给定额放行的产线加 n 件定额（游戏里常量组合器的 signal-G 加 n）。"""
        bm = self.rt._need_bus()
        try:
            m = bm.state.module(module_id)
        except KeyError as ex:
            raise CommandError(f"没有产线 {module_id}") from ex
        q = m.info.get("quota")
        if not isinstance(q, dict):
            raise CommandError(f"产线 {module_id} 没装定额放行")
        if n <= 0:
            raise CommandError("n 要大于 0")
        r = self.rt.bridge.call("quota_add", {"c": q["const"], "i": q["item"], "n": int(n), "surface": self.rt.s.surface}) or {}
        if not r.get("ok"):
            raise CommandError(f"游戏里没找到 {module_id} 的定额常量组合器：{r.get('reason')}")
        m.info = dict(m.info) | {"quota": dict(q) | {"grant": int(q["grant"]) + int(n)}}
        self.rt._save()
        return {"module": module_id, "item": q["item"], "grant": m.info["quota"]["grant"], "game_grant": r.get("g"),
                "passed": r.get("passed")}

    @staticmethod
    def _resolve_lane_refs(lay: Layout, plan: Plan) -> None:
        """规划里“接/并哪条车道”写的是步骤编号，换成那一步实际建出来的产线编号；那一步没建的就不指定。"""
        def conv(r: dict[str, Any]) -> dict[str, Any] | None:
            if "module" not in r:
                return r
            try:
                mid = plan.step(str(r["module"])).module_id
            except KeyError:
                return None
            return {"module": mid} if mid else None
        tf = lay.info.get("tap_from")
        if isinstance(tf, dict):
            lay.info["tap_from"] = {k: c for k, r in tf.items() if (c := conv(r))}
        ft = lay.info.get("feed_to")
        if isinstance(ft, dict):
            c = conv(ft)
            if c:
                lay.info["feed_to"] = c
            else:
                lay.info.pop("feed_to", None)

    # ------------------------------------------------------------------ 玩家 [TAP:物品] 零破坏自动接线

    def _resolve_tap_pos(self, step: PlanStep, item: str) -> tuple[float, float] | None:
        raw = step.params.get("tap_pos")
        if raw is None:
            raw = (getattr(self.rt, "_tap_positions", None) or {}).get(item)
        if raw is not None:
            if isinstance(raw, dict) and "x" in raw and "y" in raw:
                return (float(raw["x"]), float(raw["y"]))
            if isinstance(raw, (list, tuple)) and len(raw) >= 2:
                return (float(raw[0]), float(raw[1]))
        # 兜底：从地图标记现场读取 [TAP:item]
        try:
            tags = self.rt.read_map_tags()
        except Exception:  # noqa: BLE001
            return None
        bm = self.rt.bm
        ref = (float(bm.state.x0), float(bm.state.B)) if bm else (0.0, 0.0)
        best: tuple[float, float] | None = None
        best_d = math.inf
        for t in lua_list(tags.get("taps")):
            if t.get("item") != item:
                continue
            p = t.get("pos")
            if isinstance(p, dict) and "x" in p and "y" in p:
                cand = (float(p["x"]), float(p["y"]))
            elif isinstance(p, (list, tuple)) and len(p) >= 2:
                cand = (float(p[0]), float(p[1]))
            else:
                continue
            d = math.hypot(cand[0] - ref[0], cand[1] - ref[1])
            if d < best_d:
                best_d = d
                best = cand
        return best

    def _connect_player_tap(self, step: PlanStep, lane_index: int, plan: Plan | None,
                            build_mode: str | None) -> dict[str, Any]:
        """将玩家标注的 [TAP:item] 零破坏自动拉带接到总线西端口：
        - 仅从玩家带尾正前方的空地或玩家箱旁空地（放机械臂 + 起步带）接出，绝不拆除或覆盖任何玩家实体('H')；
        - 仅在 1~2 格接口处局部放宽 human_margin（接口实体设 margin=0.0），其余全程严守安全边距；
        - 超过 400 格、被围死或无安全接口时优雅降级并保留总线西端口，返回清晰原因。"""
        bm = self.rt._need_bus()
        g0 = bm.state.geom
        lane = next((ln for ln in bm.state.lanes if ln.index == lane_index), None)
        if lane is None:
            return {"connected": False, "reason": f"找不到车道 {lane_index}"}
        item = str(step.params.get("item") or step.item or lane.item)
        goal: Tile = (lane.fc - 1, g0.lane_row(lane.index))
        sid = f"tap:{plan.id if plan else 'manual'}:{step.id}:{item}"
        if sid in self.rt.supplier.recs:
            return {"connected": True, "skipped": "已自动接入", "west_port": list(goal),
                    "entities": len(self.rt.supplier.recs[sid].entities)}

        tap_pos = self._resolve_tap_pos(step, item)
        if tap_pos is None:
            return {"connected": False, "west_port": list(goal),
                    "reason": f"未找到 [TAP:{item}] 世界坐标，已保留西端接口等待手动接入"}
        dist = math.hypot(tap_pos[0] - goal[0], tap_pos[1] - goal[1])
        if dist > MAX_TAP_DIST:
            return {
                "connected": False,
                "tap_pos": [tap_pos[0], tap_pos[1]],
                "west_port": list(goal),
                "dist": round(dist, 1),
                "reason": (
                    f"[TAP:{item}] ({round(tap_pos[0])},{round(tap_pos[1])}) 距总线西端口 ({goal[0]},{goal[1]}) "
                    f"达 {round(dist)} 格（超过自动拉带上限 {MAX_TAP_DIST} 格），已保留西端接口；建议用火车或手动拉带"
                ),
            }

        tx, ty = math.floor(tap_pos[0]), math.floor(tap_pos[1])
        mode = self.rt._mode(build_mode)
        belt = bm.state.belt_now
        inserter = self.rt.tech.best("inserter", self.rt.data)
        _, no_ai = self.rt._zones()
        occ_ai = {t for e in self.rt.supplier.built_entities() for t in e.tiles()}
        occ_ai |= {t for e in bm.full_layout().entities for t in e.tiles()}
        if goal in occ_ai:
            return {
                "connected": False,
                "tap_pos": [tap_pos[0], tap_pos[1]],
                "west_port": list(goal),
                "reason": f"总线西端口 ({goal[0]},{goal[1]}) 已被既有实体占用，已保留接口等待手动处理",
            }

        scan_r = 12
        local = self.rt.scan_grid(tx - scan_r, ty - scan_r, tx + scan_r + 1, ty + scan_r + 1)

        def is_free_empty(t: Tile) -> bool:
            return local.at(t) in FREE and t not in occ_ai and not self.rt._in_boxes(t, no_ai)

        # 收集候选零破坏接口：(优先级, 距离, kind, start_tile, d_in, pre_entities, relax_tiles, extra_avoid)
        # 优先级：0=含目标物品的玩家带尾/分流器出口, 1=find_supply_points 确认的含目标物品箱子,
        #        2=空带尾/分流器出口, 3=无 supply_points 时精确落于 [TAP] 坐标的兜底箱格
        candidates: list[tuple[int, float, str, Tile, int, list[Entity], set[Tile], set[Tile]]] = []
        player_belt_tiles: set[Tile] = set()

        # 1) 优先从玩家带尾（含分流器出口）正前方的空地无损续接
        for b in local.belts:
            if b.get("ai"):
                continue
            bx, by = float(b["x"]), float(b["y"])
            bd = int(b.get("dir", E))
            if b.get("name") in SPLITTERS:
                if bd in (N, S):
                    sx, sy = round(bx) - 1, math.floor(by)
                    bt_list: list[Tile] = [(sx, sy), (sx + 1, sy)]
                else:
                    sx, sy = math.floor(bx), round(by) - 1
                    bt_list = [(sx, sy), (sx, sy + 1)]
            else:
                bt_list = [(math.floor(bx), math.floor(by))]
            for bt in bt_list:
                player_belt_tiles.add(bt)
            if b.get("ug") == "input":
                continue
            items_map = b.get("items") or {}
            # 明确运着别的物品（不含目标 item）的玩家带绝不接入，防止污染总线车道
            if isinstance(items_map, dict) and items_map and item not in items_map:
                continue
            has_item = isinstance(items_map, dict) and item in items_map
            prio = 0 if has_item else 2
            for bt in bt_list:
                d_tap = math.hypot(bt[0] + 0.5 - tap_pos[0], bt[1] + 0.5 - tap_pos[1])
                if d_tap > 8.5:
                    continue
                if bt == goal and bd == E:
                    return {"connected": True, "kind": "direct", "entities": 0, "tap_pos": [tap_pos[0], tap_pos[1]],
                            "west_port": list(goal)}
                front = add(bt, bd)
                if not is_free_empty(front):
                    continue
                relax = {front, add(front, bd)} | {add(front, d) for d in (N, E, S, W)}
                relax = {t for t in relax if local.at(t) in FREE}
                candidates.append((prio, d_tap, "belt_tail", front, bd, [], relax, set(bt_list)))

        # 2) 其次从玩家箱子旁空地无损放机械臂 + 起步带接出（传 center=tap_pos 覆盖离世界原点 >160 格的箱子）
        chest_tiles: list[tuple[int, float, Tile]] = []
        seen_chests: set[Tile] = set()
        try:
            sp = self.rt.bridge.call("find_supply_points", {
                "item": item, "center": {"x": tap_pos[0], "y": tap_pos[1]}, "radius": 32,
                "surface": self.rt.s.surface,
            }) or {}
            for pt in lua_list(sp.get("points")):
                if pt.get("kind") in ("chest", "logistic_chest") and not pt.get("ai_built"):
                    ppos = pt.get("pos") or {}
                    if "x" in ppos and "y" in ppos:
                        ct = (math.floor(float(ppos["x"])), math.floor(float(ppos["y"])))
                        d_tap = math.hypot(ct[0] + 0.5 - tap_pos[0], ct[1] + 0.5 - tap_pos[1])
                        if d_tap <= 8.5 and local.at(ct) == "H" and ct not in seen_chests:
                            seen_chests.add(ct)
                            chest_tiles.append((1, d_tap, ct))
        except Exception:  # noqa: BLE001 - 轻量假游戏可能未实现 find_supply_points
            pass
        # 仅当 find_supply_points 未找到已确认箱子时，兜底检查精确落在 [TAP] 坐标本身的那一格（绝不误把周围围墙/电杆当箱子）
        if not seen_chests and (tx, ty) not in player_belt_tiles and local.at((tx, ty)) == "H":
            seen_chests.add((tx, ty))
            chest_tiles.append((3, 0.0, (tx, ty)))
        chest_tiles.sort()

        for c_prio, d_tap, ct in chest_tiles[:8]:
            # 按朝向总线西端口的优先顺序尝试四个方向
            dirs = sorted((N, E, S, W), key=lambda d: math.hypot(add(ct, d, 2)[0] - goal[0], add(ct, d, 2)[1] - goal[1]))
            for dd in dirs:
                ins_t = add(ct, dd)
                drop_t = add(ins_t, dd)
                if not (is_free_empty(ins_t) and is_free_empty(drop_t)):
                    continue
                ins_ent = make(self.rt.data, inserter, ins_t[0], ins_t[1], OPPOSITE[dd], role="tap", margin=0.0)
                relax = {ins_t, drop_t} | {add(drop_t, d) for d in (N, E, S, W)}
                relax = {t for t in relax if local.at(t) in FREE}
                candidates.append((c_prio, d_tap, "chest", drop_t, dd, [ins_ent], relax, {ct, ins_t}))

        if not candidates:
            return {
                "connected": False,
                "tap_pos": [tap_pos[0], tap_pos[1]],
                "west_port": list(goal),
                "reason": f"[TAP:{item}] ({tx},{ty}) 周围被围死或无玩家带尾/箱旁空地，无法零破坏自动接入，已保留西端接口",
            }

        # 保护同总线其余已有及待建西端口格，防止先接入的 TAP 沿 x0-1 列竖切堵死相邻车道的西端入口
        max_west_lanes = max(len(bm.state.lanes) + max(4, int(self.lane_reserve)), len(bm.state.lanes))
        west_port_reserve: set[Tile] = {
            (bm.state.x0 - 1, g0.lane_row(k))
            for k in range(max_west_lanes)
            if k != lane_index
        }

        candidates.sort(key=lambda c: (c[0], c[1]))
        last_err = ""
        for _, _, kind, start, d_in, pre_ents, relax, base_avoid in candidates[:8]:
            avoid = set(base_avoid) | (west_port_reserve - {start, goal})
            for _ in range(3):
                try:
                    # pre_ents（取料机械臂）的占地格已在 base_avoid 中，不放进 obstacles 以免 Router 把机械臂放料格 drop_t 标成不可放起点
                    path, cross = self.rt.supplier.route_smart(
                        belt, start, d_in, goal, E, [], avoid,
                        relax_tiles=relax, allow_cross=True, cid=sid, ignore_west_keepout=True,
                    )
                except SupplyError as ex:
                    last_err = str(ex)
                    break
                # 仅在 1~2 格局部接口处放宽 Mod 人类保护边距（margin=0.0），其余沿途严格保持默认保护边距
                path_ents = [
                    e.model_copy(update={"margin": 0.0}) if e.tile in relax else e
                    for e in path
                ]
                planned = list(pre_ents) + path_ents
                # 零破坏强守卫：二次确认绝无任何待建实体踩在玩家格('H')上
                if any(local.at(t) == "H" for e in planned for t in e.tiles()):
                    last_err = "接口路径触及玩家实体格，已中止"
                    break
                pre = self.rt.bridge.call("check_placement", {
                    "entities": self.rt._specs(planned), "mode": mode, "surface": self.rt.s.surface,
                }) or {}
                conflicts = lua_list(pre.get("conflicts"))
                if not conflicts and int((pre.get("preflight") or {}).get("conflict", 0)) == 0:
                    sub = self.rt.bridge.call("build", {
                        "entities": self.rt._specs(planned), "mode": mode,
                        "label": sid, "atomic": True, "surface": self.rt.s.surface,
                    }) or {}
                    if not sub.get("accepted"):
                        last_err = f"游戏拒绝施工：{sub.get('reason')}"
                        break
                    if mode in ("instant", "ghost") and sub.get("job") is not None:
                        self.rt._wait_job(int(sub["job"]))
                    self.rt.supplier.recs[sid] = SupplyRec(
                        id=sid, items=[item], target=goal, d=E, entities=planned, job=sub.get("job"),
                    )
                    self.rt.logistics_ctx.commit_logistics_artifacts(
                        description=f"player_tap:{sid}",
                        corridor_id=f"cor:belt:{sid}",
                        corridor_kind="belt_trunk",
                        corridor_entities=path_ents,
                        port_kind="belt",
                        port_resources=[item],
                        port_target=goal,
                        connector_id=f"cor:belt:{sid}",
                        built_entities=planned,
                        module_id=sid,
                        district_data_updates={
                            self.rt.supplier._store_key(): {
                                k: v.model_dump(mode="json") for k, v in self.rt.supplier.recs.items()
                            }
                        },
                    )
                    bom: dict[str, int] = {}
                    for e in planned:
                        bom[e.name] = bom.get(e.name, 0) + 1
                    return {
                        "connected": True,
                        "kind": kind,
                        "start": list(start),
                        "west_port": list(goal),
                        "tap_pos": [tap_pos[0], tap_pos[1]],
                        "entities": len(planned),
                        "job": sub.get("job"),
                        "bom": dict(sorted(bom.items())),
                    }
                for cf in conflicts:
                    if "x" in cf and "y" in cf:
                        cx_, cy_ = math.floor(float(cf["x"])), math.floor(float(cf["y"]))
                        avoid.add((cx_, cy_))
                last_err = f"预检冲突 {len(conflicts)} 处"
        return {
            "connected": False,
            "tap_pos": [tap_pos[0], tap_pos[1]],
            "west_port": list(goal),
            "reason": f"[TAP:{item}] 自动拉带未接通（{last_err or '路径被围死'}），已保留西端接口等待手动接入",
        }

    # ------------------------------------------------------------------ 车道头供料（上游补料）

    def starved_lanes(self, item: str | None = None, district_id: str | None = None) -> list[dict[str, Any]]:
        """等车道头供料的车道：西端外部来料、西端口还没接、车道上已有取料口、取料口上游没有汇入口。

        总线车道一律往东流，后加的产线只能排在东头空槽，产出喂不到西边已有的取料口；这种车道只能从西端车道头补料
        （对比实验 2026-11-27：主总线满了溢出到新领地，绿瓶模块的铁/铜板车道是“西端外部来料”但没人送料，
        后补的冶炼排在下游，板子顺着车道往东流走，绿瓶机器 0 产出）。当前领地、取料口多的排前面。"""
        from server.geometry.bus_layout import BusState

        snap = self.rt.store.snapshot(self.rt.s.surface)
        cands: list[dict[str, Any]] = []
        for port in snap.spatial_registry().get_unconnected_ports(kind="belt", flow="in", resource=item):
            md = port.metadata or {}
            if not md.get("from_west") or md.get("lane_index") is None:
                continue
            did = port.district_id
            if district_id is not None and did != district_id:
                continue
            st: BusState | None
            if did == self.rt.active_district_id and self.rt.bm is not None:
                st = self.rt.bm.state
            else:
                raw = (snap.district_data.get(did) or {}).get("bus_state")
                st = BusState.model_validate(raw) if isinstance(raw, dict) else None
            if st is None:
                continue
            li = int(md["lane_index"])
            lane = next((ln for ln in st.lanes if ln.index == li), None)
            if lane is None or not lane.from_west or (item is not None and lane.item != item):
                continue
            taps = [t for t in st.taps if t.lane == li]
            if not taps:
                continue
            first = min(t.x for t in taps)
            if any(f.lane == li and f.c < first for f in st.feeds):
                continue
            it = md.get("internal_tile")
            goal = (int(it[0]), int(it[1])) if isinstance(it, (list, tuple)) and len(it) == 2 else \
                (st.x0 - 1, st.geom.lane_row(li))
            cands.append({"district_id": did, "lane": li, "item": lane.item, "goal": goal, "port_id": port.port_id,
                          "taps": len(taps), "demand": round(sum(t.rate for t in taps), 3),
                          "active": did == self.rt.active_district_id})
        cands.sort(key=lambda c: (not c["active"], -c["taps"]))
        return cands

    def head_feed_target(self, item: str) -> dict[str, Any] | None:
        """item 车道里最该从车道头补料的一条（见 starved_lanes）；没有返回 None。"""
        lanes = self.starved_lanes(item)
        return lanes[0] if lanes else None

    def lane_sources(self, item: str, exclude_district: str) -> list[dict[str, Any]]:
        """别的领地里能往外接的 item 公用车道（不是专用/定额车道）：账面有余量、车道最东端是朝东的普通带或取料分流器。
        截短的公用车道末端是最后一个取料口的分流器，从它东边接出去，分流器直通口照样出料（支路吃不完时全部流出）。
        返回接带起点（末端东边一格），余量大的在前。"""
        from server.geometry.bus_layout import BusManager, BusState

        snap = self.rt.store.snapshot(self.rt.s.surface)
        # 西端还没人送料的车道账面按满载记、是假的，不能当料源（否则两个新领地互相接成环，谁都没料）
        unfed = {(p.district_id, int((p.metadata or {}).get("lane_index", -1)))
                 for p in snap.spatial_registry().get_unconnected_ports(kind="belt", flow="in", resource=item)
                 if (p.metadata or {}).get("from_west")}
        out: list[dict[str, Any]] = []
        for did, blob in snap.district_data.items():
            if did == exclude_district or not isinstance(blob, dict) or not isinstance(blob.get("bus_state"), dict):
                continue
            st = self.rt.bm.state if (did == self.rt.active_district_id and self.rt.bm is not None) else \
                BusState.model_validate(blob["bus_state"])
            lanes = [ln for ln in st.lanes if ln.item == item and not ln.key and not ln.quota
                     and ln.supply - ln.demand > 1e-6 and not (ln.from_west and (did, ln.index) in unfed)]
            if not lanes:
                continue
            try:
                bmx = BusManager(st, self.rt.data)
                occ = {t for e in bmx.full_layout(st).entities for t in e.tiles()}
                ents = bmx.bus_entities(st)
            except Exception as ex:  # noqa: BLE001 - 老存档几何不成立就跳过这个领地
                log.warning("领地 %s 总线几何读不出：%s", did, ex)
                continue
            dist = snap.spatial.districts.get(did)
            x1 = dist.bounds.x1 if dist is not None else None
            for ln in lanes:
                row = st.geom.lane_row(ln.index)
                # 只认这条车道自己的东西向实体（别的产线的支路在这一行从地面南北向穿过，不算车道末端）
                own = [e for e in ents if e.tile[1] == row and e.d == E and (e.name in BELTS or e.name in SPLITTERS)]
                if not own:
                    continue
                last = max(own, key=lambda e: e.tile[0] + e.w)
                start = (last.tile[0] + last.w, row) if last.name in SPLITTERS else (last.tile[0] + 1, row)
                # 直铺段（车道末端到领地东边界）不能压别的东西：截短车道末端以东那一行留给支路从地面过
                if x1 is not None and any((x, row) in occ for x in range(start[0], int(x1))):
                    continue
                out.append({"district_id": did, "lane": ln.index, "spare": round(ln.supply - ln.demand, 3),
                            "start": start, "bound_x1": x1})
        out.sort(key=lambda c: -c["spare"])
        return out

    def feed_starved_lanes(self, build_mode: str | None = None) -> list[dict[str, Any]]:
        """本星球所有领地里等车道头供料的车道，从别的领地同物品公用车道的东端拉带接过来（新领地的板子车道从主总线接，
        不用另起冶炼和几百格的采矿线）。逐个切到车道所在领地接，结束切回原领地。接不上的写明原因；
        之后仍可用 plan_factory(smelting) 在车道头补冶炼。
        不只看计划记的领地：计划在主总线规划、施工时溢出到新领地，计划记的仍是主总线（实机 2026-11-28 种子街）。"""
        prev = self.rt.active_district_id
        out: list[dict[str, Any]] = []
        starved = self.starved_lanes()
        if not starved:
            return out
        # 候选源领地先实测一次车道：账面余量靠不住（实机 2026-11-28：bus-2 的铁板车道账面 1.56/s，
        # 实际一台出铁板的机器都没有，接过去没料，主总线堵着的铁板反而没选上）
        src_districts = {c["district_id"] for t in starved
                         for c in self.lane_sources(t["item"], exclude_district=t["district_id"])}
        real = self._real_lane_spare(src_districts)
        by_district: dict[str, int] = {}
        for t in starved:
            by_district[t["district_id"]] = by_district.get(t["district_id"], 0) + 1
        for did in sorted(by_district, key=lambda d: d != prev):
            if did != self.rt.active_district_id:
                self.rt.switch_district(did)
            try:
                out += self._feed_starved_here(build_mode, real)
            finally:
                if self.rt.active_district_id != prev:
                    self.rt.switch_district(prev)
        return out

    def _real_lane_spare(self, district_ids: set[str]) -> dict[tuple[str, int], float]:
        """各领地公用车道的实测余量：测得出的按实测；“没找到做这个物品的机器”按 0；测不了的（外部来料）不给，按账面。"""
        prev = self.rt.active_district_id
        out: dict[tuple[str, int], float] = {}
        try:
            for did in sorted(district_ids):
                try:
                    if did != self.rt.active_district_id:
                        self.rt.switch_district(did)
                    lanes = self.rt.measure_lanes()
                except Exception as ex:  # noqa: BLE001 - 测不了就按账面
                    log.warning("实测领地 %s 车道失败：%s", did, ex)
                    continue
                for i, r in lanes.items():
                    if r.spare is not None:
                        out[(did, int(i))] = float(r.spare)
                    elif "没找到" in (r.why or ""):
                        out[(did, int(i))] = 0.0
        finally:
            if self.rt.active_district_id != prev:
                self.rt.switch_district(prev)
        return out

    def _feed_starved_here(self, build_mode: str | None,
                           real: dict[tuple[str, int], float] | None = None) -> list[dict[str, Any]]:
        did = self.rt.active_district_id
        out: list[dict[str, Any]] = []
        for tgt in self.starved_lanes(district_id=did):
            srcs = self.lane_sources(tgt["item"], exclude_district=did)
            for c in srcs:
                r = (real or {}).get((c["district_id"], c["lane"]))
                c["measured"] = r
                c["eff"] = min(c["spare"], r) if r is not None else c["spare"]
            srcs = [c for c in srcs if c["eff"] > 1e-6]
            if not srcs:
                out.append({"district": did, "lane": tgt["lane"], "item": tgt["item"], "connected": False,
                            "reason": "别的领地没有可往外接的同物品公用车道（或实测没有余量）"})
                continue
            srcs.sort(key=lambda c: (c["eff"] + 1e-9 < tgt["demand"],
                                     abs(c["start"][0] - tgt["goal"][0]) + abs(c["start"][1] - tgt["goal"][1])))
            res: dict[str, Any] = {}
            for src in srcs[:3]:
                sid = f"xlane:{src['district_id']}:{src['lane']}>{did}:{tgt['lane']}"
                # 先沿源车道那一行直铺到源领地东边界（那几格本来就是这条车道往东延要占的），出了领地再寻路
                sx, sy = src["start"]
                x1 = src.get("bound_x1")
                belt = self.rt._need_bus().state.belt_now
                pre = [make(self.rt.data, belt, x, sy, E) for x in range(sx, int(x1))] if x1 is not None and sx < x1 else []
                start = (max(sx, int(x1)), sy) if x1 is not None else (sx, sy)
                res = self.link_to_lane_head(tgt["lane"], start, E, tgt["item"], sid, build_mode, prefix=pre)
                how = (f"实测余量 {src['measured']:.3g}/s" if src.get("measured") is not None
                       else f"账面余量 {src['spare']}/s（测不了）")
                res = {"from": f"{src['district_id']} 车道 {src['lane']}（{how}）", **res}
                if res.get("connected"):
                    break
            out.append({"district": did, "lane": tgt["lane"], "item": tgt["item"], "demand": tgt["demand"], **res})
        return out

    def mall_stock(self) -> dict[str, list[tuple[float, float]]]:
        """本星球各领地总线建材街的成品箱：物品 → 箱子中心坐标（账本里的，箱子可能还没建出来）。"""
        from server.geometry.bus_layout import BusState

        snap = self.rt.store.snapshot(self.rt.s.surface)
        states: list[BusState] = []
        for did, blob in snap.district_data.items():
            if did == self.rt.active_district_id and self.rt.bm is not None:
                states.append(self.rt.bm.state)
                continue
            raw = (blob or {}).get("bus_state") if isinstance(blob, dict) else None
            if isinstance(raw, dict):
                states.append(BusState.model_validate(raw))
        if self.rt.bm is not None and all(st is not self.rt.bm.state for st in states):
            states.append(self.rt.bm.state)
        out: dict[str, list[tuple[float, float]]] = {}
        # 种子作坊（箱子喂料的小作坊）的输出箱：位置记在自举状态里
        boot = snap.district_data.get("bootstrap") or {}
        for item, xy in dict(boot.get("mall_out_pos") or {}).items():
            if isinstance(xy, (list, tuple)) and len(xy) == 2:
                out.setdefault(str(item), []).append((float(xy[0]), float(xy[1])))
        for st in states:
            for m in st.modules:
                stock = m.info.get("stock") if m.kind == "depot" and m.info.get("mall") else None
                if not isinstance(stock, dict):
                    continue
                for item, xy in stock.items():
                    if isinstance(xy, (list, tuple)) and len(xy) == 2:
                        out.setdefault(str(item), []).append((m.x + float(xy[0]) + 0.5, m.y + float(xy[1]) + 0.5))
        return out

    def build_seed_workshop(self) -> dict[str, Any]:
        """种子作坊：研究所/电站旁的箱子喂料小作坊（铜线、齿轮、电路板、传送带、机械臂各一个工位），
        角色施工缺传送带/机械臂时从它的输出箱取、等货时给它喂板子。用户定 2026-11-28：种子街不走总线、不拉长带。"""
        from server.execution.bootstrap import ZeroBootstrapper

        out = ZeroBootstrapper(self.rt).build_workshop()
        out["next"] = ("作坊建好后，施工缺建材会自动从作坊取（等货时角色自己给作坊喂板子），不用另外安排；"
                       "作坊产量取决于铁板，铁板紧时先补铁板产能")
        return out

    def place_head_feeder(self, lay: Layout, module_id: str, kind: str, target: dict[str, Any],
                          build_mode: str | None = None) -> dict[str, Any]:
        """在当前领地总线西端外放下产出 item 的模块，再拉送料带把它的出口接到目标车道的车道头。
        调用方先切到 target 所在领地。送料带没接上时模块照样留着，返回里写明原因和出口坐标。"""
        bm = self.rt._need_bus()
        st = bm.state
        lane = next((ln for ln in st.lanes if ln.index == int(target["lane"])), None)
        if lane is None:
            raise CommandError(f"领地 {self.rt.active_district_id} 没有车道 {target['lane']}")
        near = (float(st.x0) - 30.0, float(st.geom.slot_y) + 8.0)
        res = self.rt.place_detached(lay, module_id, kind, build_mode, near=near)
        out = res.model_dump()
        if not res.ok:
            return out
        port = next((e for e in res.external if e.get("port") == "out"), None)
        if port is None:
            out["warnings"] = list(out.get("warnings") or []) + ["模块没有 out 出口，没法接到车道头"]
            return out
        start = (int(port["at"][0]), int(port["at"][1]))
        rec = next((m for m in self.rt._need_bus().state.detached if m.id == module_id), None)   # 放置后换了新句柄
        if rec is not None:
            # 记下这座冶炼供哪条车道、出口在哪：送料带这次没接上，下次补冶炼时对它重试，不再放第二座
            rec.info = dict(rec.info) | {"head_feed": {"lane": lane.index, "item": lane.item,
                                                       "out": list(start), "d": int(port.get("d", N))}}
            self.rt._save()
        link = self.link_to_lane_head(lane.index, start, int(port.get("d", N)), lane.item,
                                      f"head:{module_id}:{lane.item}", build_mode)
        out["head_feed"] = {"district": self.rt.active_district_id, "lane": lane.index, "item": lane.item,
                            "taps": target.get("taps"), **link}
        note = (f"总线车道往东流，接在东头喂不到西边已有的 {target.get('taps')} 个取料口：{module_id} 建在总线西端外，"
                f"产出接到车道 {lane.index}（{lane.item}）的车道头 {list(target['goal'])}")
        if not link.get("connected"):
            note += f"；但车道头送料带没接上：{link.get('reason')}（出口在 {list(start)}）"
        out["warnings"] = [note] + list(out.get("warnings") or [])
        if link.get("job") is not None:
            out["link_job"] = link["job"]
        return out

    def retry_head_feeder(self, target: dict[str, Any], build_mode: str | None = None) -> dict[str, Any] | None:
        """目标车道已有车道头冶炼（送料带上次没接上）：对它重试接带并返回结果；没有返回 None。调用方先切到 target 所在领地。"""
        bm = self.rt._need_bus()
        for m in bm.state.detached:
            hf = m.info.get("head_feed")
            if not isinstance(hf, dict) or int(hf.get("lane", -1)) != int(target["lane"]):
                continue
            out = hf.get("out") or [0, 0]
            link = self.link_to_lane_head(int(target["lane"]), (int(out[0]), int(out[1])), int(hf.get("d", N)),
                                          str(hf.get("item") or target["item"]), f"head:{m.id}:{hf.get('item')}", build_mode)
            return {"ok": bool(link.get("connected")), "module": m.id, "x": m.x, "retried_head_feed": True,
                    "head_feed": {"district": self.rt.active_district_id, "lane": target["lane"], **link},
                    "warnings": [f"车道 {target['lane']} 已有车道头冶炼 {m.id}（上次送料带没接上），这次只重试接带，不再放第二座"]}
        return None

    def link_to_lane_head(self, lane_index: int, start: Tile, start_d: int, item: str, sid: str,
                          build_mode: str | None = None, prefix: list[Entity] | None = None) -> dict[str, Any]:
        """从 start（出口外一格，朝 start_d）拉送料带到车道 lane_index 的西端口（车道头），朝东接进车道；
        不压相邻车道的西端口，接通后在世界账本里把西端口记为已接。
        prefix：寻路前固定要铺的一段（跨领地接带时沿源车道那一行直铺到源领地边界，start 是它的下一格）。"""
        bm = self.rt._need_bus()
        g0 = bm.state.geom
        lane = next((ln for ln in bm.state.lanes if ln.index == lane_index), None)
        if lane is None:
            return {"connected": False, "reason": f"找不到车道 {lane_index}"}
        goal: Tile = (lane.fc - 1, g0.lane_row(lane.index))
        if sid in self.rt.supplier.recs:
            return {"connected": True, "skipped": "已接过", "west_port": list(goal)}
        mode = self.rt._mode(build_mode)
        belt = bm.state.belt_now
        n_west = max(len(bm.state.lanes) + max(4, int(self.lane_reserve)), len(bm.state.lanes))
        reserve = {(bm.state.x0 - 1, g0.lane_row(k)) for k in range(n_west) if k != lane_index}
        pre_ents = list(prefix or [])
        avoid: set[Tile] = (reserve | {t for e in pre_ents for t in e.tiles()}) - {start, goal}
        last_err = ""
        for _ in range(3):
            try:
                path, _cross = self.rt.supplier.route_smart(belt, start, start_d, goal, E, [], avoid,
                                                            allow_cross=True, cid=sid, ignore_west_keepout=True)
            except SupplyError as ex:
                last_err = str(ex)
                break
            path = pre_ents + path
            pre = self.rt.bridge.call("check_placement", {
                "entities": self.rt._specs(path), "mode": mode, "surface": self.rt.s.surface,
            }) or {}
            conflicts = lua_list(pre.get("conflicts"))
            if not conflicts and int((pre.get("preflight") or {}).get("conflict", 0)) == 0:
                sub = self.rt.bridge.call("build", {
                    "entities": self.rt._specs(path), "mode": mode, "label": sid, "atomic": True,
                    "surface": self.rt.s.surface,
                }) or {}
                if not sub.get("accepted"):
                    return {"connected": False, "west_port": list(goal), "reason": f"游戏拒绝施工：{sub.get('reason')}"}
                if mode in ("instant", "ghost") and sub.get("job") is not None:
                    self.rt._wait_job(int(sub["job"]))
                self.rt.supplier.recs[sid] = SupplyRec(id=sid, items=[item], target=goal, d=E, entities=path,
                                                       job=sub.get("job"))
                self.rt.logistics_ctx.commit_logistics_artifacts(
                    description=f"lane_head:{sid}",
                    corridor_id=f"cor:belt:{sid}",
                    corridor_kind="belt_trunk",
                    corridor_entities=path,
                    port_kind="belt",
                    port_resources=[item],
                    port_target=goal,
                    connector_id=f"cor:belt:{sid}",
                    built_entities=path,
                    module_id=sid,
                    district_data_updates={
                        self.rt.supplier._store_key(): {
                            k: v.model_dump(mode="json") for k, v in self.rt.supplier.recs.items()
                        }
                    },
                )
                bom: dict[str, int] = {}
                for e in path:
                    bom[e.name] = bom.get(e.name, 0) + 1
                return {"connected": True, "west_port": list(goal), "entities": len(path), "job": sub.get("job"),
                        "bom": dict(sorted(bom.items())), "missing": sub.get("missing") or None}
            for cf in conflicts:
                if "x" in cf and "y" in cf:
                    avoid.add((math.floor(float(cf["x"])), math.floor(float(cf["y"]))))
            last_err = f"预检冲突 {len(conflicts)} 处"
        return {"connected": False, "west_port": list(goal), "reason": last_err or "路径被围死"}

    # ------------------------------------------------------------------ 铁路自动兜底判别

    def _can_rail_fallback(self, is_fluid: bool = False) -> bool:
        """配置 rail_fallback=True 且铁路相关科技已解锁时，允许在死锁或超距时自动升级到 1-N-1 铁路。"""
        if not bool(getattr(self.rt.s, "rail_fallback", True)):
            return False
        if not self.rt.tech.researched("railway"):
            return False
        if not self.rt.tech.researched("automated-rail-transportation"):
            return False
        if is_fluid and "fluid-wagon" in self.rt.tech.techs and not self.rt.tech.researched("fluid-wagon"):
            return False
        return True

    def _can_rail_fluid(self, fluid: str) -> bool:
        return self.rt.fluids._vent_resource(fluid) is not None or self.rt.fluids._is_offshore_fluid(fluid)

    def _nearest_resource_dist(self, resource: str, target: Tile) -> float | None:
        raw = self.rt.data.raw_resources_for_surface(self.rt.s.surface)
        if resource not in raw:
            return None
        threshold = int(getattr(self.rt.s, "rail_escalation_dist", 500) or 500)
        try:
            cl = self.rt.supplier.clusters(resource, target, radius=max(2048, threshold))
        except Exception:  # noqa: BLE001
            return None
        if not cl:
            return None
        return min(
            float(c.get("dist", math.hypot(float(c["center"]["x"]) - target[0], float(c["center"]["y"]) - target[1])))
            for c in cl
        )

    def _has_near_fuel_feed(self, fuel_it: str, target: Tile, max_dist: float) -> bool:
        for rec in self.rt.supplier.recs.values():
            f = rec.feeds.get(fuel_it)
            if f is None or not f.tappable:
                continue
            if any(abs(t[0] - target[0]) + abs(t[1] - target[1]) <= max_dist for t in f.tiles):
                return True
        return False

    def _nearest_ore_dist(self, items: list[str], target: Tile) -> tuple[str | None, float | None]:
        from server.logistics.mining import FUEL_ITEMS
        if len(items) == 1:
            ore = str(items[0])
            return ore, self._nearest_resource_dist(ore, target)
        if len(items) == 2 and any(it in FUEL_ITEMS for it in items):
            ore = next((str(i) for i in items if i not in FUEL_ITEMS), str(items[0]))
            fuel_it = next(str(i) for i in items if i != ore)
            threshold = int(getattr(self.rt.s, "rail_escalation_dist", 500) or 500)
            ore_d = self._nearest_resource_dist(ore, target)
            fuel_d = None if self._has_near_fuel_feed(fuel_it, target, threshold) else self._nearest_resource_dist(fuel_it, target)
            if ore_d is not None and ore_d > threshold:
                return ore, ore_d
            if fuel_d is not None and fuel_d > threshold:
                return fuel_it, fuel_d
            return ore, ore_d
        return None, None

    def _nearest_fluid_dist(self, fluid: str, target: Tile) -> float | None:
        # 已有近处同种流体管网且有余量时，直接接支管不升铁路
        threshold = int(getattr(self.rt.s, "rail_escalation_dist", 500) or 500)
        for root in self.rt.fluids.nets(fluid):
            if math.dist(root.target, target) <= threshold:
                return math.dist(root.target, target)
        vent_res = self.rt.fluids._vent_resource(fluid)
        if vent_res is not None:
            try:
                cl = self.rt.fluids.oil_clusters(target, resource=vent_res)
            except Exception:  # noqa: BLE001
                return None
            return float(cl[0]["dist"]) if cl else None
        if self.rt.fluids._is_offshore_fluid(fluid):
            try:
                shores, _ = self.rt.fluids._shores(target, fluid=fluid)
            except Exception:  # noqa: BLE001
                return None
            if not shores:
                return None
            return min(
                float(sh.get("dist", math.hypot(float(sh["pos"]["x"]) - target[0], float(sh["pos"]["y"]) - target[1])))
                for sh in shores if isinstance(sh.get("pos"), dict)
            )
        return None

    def _rail_fallback_mining(
        self,
        sid: str,
        p: dict[str, Any],
        anchors: list[Tile],
        mode: str,
        belt: str,
        pole: str,
        drill: str,
        inserter: str,
        reserve: dict[str, float],
        *,
        force_ore_rail: bool = True,
    ) -> dict[str, Any]:
        from server.logistics.mining import FUEL_ITEMS
        from server.geometry.templates.mining import left_of, right_of
        t_pos = (int(p["at"][0]), int(p["at"][1]))
        t_dir = int(p.get("d", N))
        items = list(p["items"])
        if len(items) == 1:
            return self.rt.rail.supply(sid, str(items[0]), t_pos, t_dir, float(p.get("rate", 0.0)),
                                    anchors, mode, belt, drill=drill)
        if len(items) == 2 and any(it in FUEL_ITEMS for it in items):
            ore = next((i for i in items if i not in FUEL_ITEMS), items[0])
            fuel_it = next(i for i in items if i != ore)
            sp_map = p.get("split") or {}
            ore_rate = float(sp_map.get(ore, p.get("rate", 0.0)))
            fuel_rate = float(sp_map.get(fuel_it, float(p.get("rate", 0.0)) * 0.1))
            dist_limit = int(getattr(self.rt.s, "rail_escalation_dist", 500) or 500)
            ore_goal = add(t_pos, left_of(t_dir))
            fuel_goal = add(t_pos, right_of(t_dir))
            ore_d = self._nearest_resource_dist(ore, ore_goal)
            fuel_d = None if self._has_near_fuel_feed(fuel_it, fuel_goal, dist_limit) else self._nearest_resource_dist(fuel_it, fuel_goal)
            merge = [make(self.rt.data, belt, t_pos[0], t_pos[1], t_dir, role="merge")]
            merge_built = False

            def _ensure_merge(attach_rec: Any | None = None) -> None:
                nonlocal merge_built
                if merge_built:
                    return
                pre_m = self.rt.bridge.call("check_placement", {
                    "entities": self.rt._specs(merge), "mode": mode, "surface": self.rt.s.surface,
                }) or {}
                conflicts_m = lua_list(pre_m.get("conflicts"))
                if conflicts_m or int((pre_m.get("preflight") or {}).get("conflict", 0)) > 0:
                    raise SupplyError(f"合流带 {t_pos} 预检冲突：{conflicts_m[:2]}")
                sub_m = self.rt.bridge.call("build", {"entities": self.rt._specs(merge), "mode": mode,
                                                   "label": f"merge:{sid}", "atomic": True,
                                                   "surface": self.rt.s.surface}) or {}
                if not sub_m.get("accepted"):
                    raise SupplyError(f"合流带施工失败：{sub_m.get('reason')}")
                if mode in ("instant", "ghost") and sub_m.get("job") is not None:
                    self.rt._wait_job(int(sub_m["job"]))
                merge_built = True
                if attach_rec is not None:
                    attach_rec.entities = merge + attach_rec.entities

            ore_by_rail = force_ore_rail or (ore_d is not None and ore_d > dist_limit)
            res: dict[str, Any]
            if ore_by_rail:
                # 先建原矿铁路再落合流带：若铁路选址/铺轨失败则零残余实体
                res = self.rt.rail.supply(sid, ore, ore_goal, right_of(t_dir),
                                       ore_rate, anchors, mode, belt, drill=drill,
                                       extra_avoid={t_pos, fuel_goal})
                if not res.get("ok"):
                    raise SupplyError(f"原矿铁路失败：{res.get('reason')}")
                _ensure_merge(self.rt.rail.recs.get(sid))
                if sid in self.rt.rail.recs:
                    self.rt.rail.save()
            else:
                # 仅燃料超距/受阻时：原矿优先走近距传送带，传送带失败再自动升级铁路
                _ensure_merge()
                try:
                    res = self.rt.supplier.supply(
                        f"{sid}:ore", [ore], ore_goal, right_of(t_dir),
                        ore_rate, None, anchors, mode, belt, pole, drill, inserter=inserter,
                        tappable=False, share=False,
                    )
                except SupplyError as ex_o:
                    res = {"ok": False, "reason": str(ex_o)}
                if res.get("ok"):
                    if f"{sid}:ore" in self.rt.supplier.recs:
                        self.rt.supplier.recs[f"{sid}:ore"].entities = merge + self.rt.supplier.recs[f"{sid}:ore"].entities
                        self.rt.supplier.save()
                else:
                    res = self.rt.rail.supply(sid, ore, ore_goal, right_of(t_dir),
                                           ore_rate, anchors, mode, belt, drill=drill,
                                           extra_avoid={t_pos, fuel_goal})
                    if not res.get("ok"):
                        if merge_built and mode != "character":
                            self.rt.bridge.call("deconstruct_ai", {
                                "area": [[t_pos[0] + 0.1, t_pos[1] + 0.1], [t_pos[0] + 0.9, t_pos[1] + 0.9]],
                                "mode": "instant", "surface": self.rt.s.surface,
                            })
                        raise SupplyError(f"原矿传送带与铁路兜底均失败：{res.get('reason')}")
                    if sid in self.rt.rail.recs:
                        self.rt.rail.recs[sid].entities = merge + self.rt.rail.recs[sid].entities
                        self.rt.rail.save()

            # 燃料腿：超距直切铁路；近距优先走传送带/分接，受阻时同样自动切铁路兜底
            fuel_sid = f"{sid}:fuel"
            if fuel_d is not None and fuel_d > dist_limit:
                f_res = self.rt.rail.supply(fuel_sid, fuel_it, fuel_goal, left_of(t_dir),
                                         fuel_rate, anchors, mode, belt, drill=drill,
                                         extra_avoid={t_pos, ore_goal})
            else:
                try:
                    f_res = self.rt.supplier.supply(
                        fuel_sid, [fuel_it], fuel_goal, left_of(t_dir),
                        fuel_rate, None, anchors, mode, belt, pole, drill, inserter=inserter,
                        reserve=reserve, tappable=True, share=True,
                    )
                except SupplyError as ex_f:
                    f_res = {"ok": False, "id": fuel_sid, "reason": str(ex_f)}
                if not f_res.get("ok"):
                    f_err = str(f_res.get("reason", ""))
                    try:
                        f_res = self.rt.rail.supply(fuel_sid, fuel_it, fuel_goal, left_of(t_dir),
                                                 fuel_rate, anchors, mode, belt, drill=drill,
                                                 extra_avoid={t_pos, ore_goal})
                    except SupplyError as ex_fr:
                        raise SupplyError(f"燃料腿受阻（{f_err[:80]}）；燃料铁路兜底也失败：{ex_fr}") from ex_fr
            if not f_res.get("ok"):
                raise SupplyError(f"燃料腿失败：{f_res.get('reason')}")
            out = dict(res)
            if f_res.get("transport"):
                out["fuel_transport"] = f_res["transport"]
                if not out.get("transport"):
                    out["transport"] = f_res["transport"]
            return out
        raise SupplyError(f"火车兜底暂不支持多原矿混合口：{items}")

    # ------------------------------------------------------------------ 采矿送料

    def _exec_mining(self, step: PlanStep, plan: Plan, build_mode: str | None) -> dict[str, Any]:
        target = plan.step(str(step.params["for"]))
        ports = [p for p in target.params.get("_ports") or [] if p.get("port") in set(step.params.get("ports") or [])]
        if not ports:
            return {"ok": False, "reason": f"{target.id} 没有记录外部口坐标（是否已建成？）"}
        mode = self.rt._mode(build_mode)
        anchors = [(int(a[0]), int(a[1])) for a in target.params.get("_anchors") or []]
        belt = str(step.params.get("belt") or (self.rt.bm.state.belt_now if self.rt.bm else "transport-belt"))
        pole = str(step.params.get("pole") or self.rt.tech.best("pole", self.rt.data))
        drill = str(step.params.get("drill") or "electric-mining-drill")
        inserter = self.rt.tech.best("inserter", self.rt.data)
        is_power = target.kind == "power"
        rail_ok = (not is_power) and self._can_rail_fallback(is_fluid=False)
        dist_limit = int(getattr(self.rt.s, "rail_escalation_dist", 500) or 500)
        done: list[dict[str, Any]] = []
        for p in ports:
            sid = f"{plan.id}:{target.id}:{p['port']}"
            t_pos = (int(p["at"][0]), int(p["at"][1]))
            t_dir = int(p.get("d", N))
            reserve = {} if is_power else self._fuel_reserve(plan, exclude=sid)
            res: dict[str, Any] = {}
            escalated = False
            esc_reason = ""

            # 1) 若最近矿距已超过 rail_escalation_dist 且允许铁路兜底，优先直切 1-N-1 铁路
            proactive_dist: float | None = None
            if rail_ok:
                far_item, nearest_d = self._nearest_ore_dist(list(p["items"]), t_pos)
                if nearest_d is not None and nearest_d > dist_limit:
                    proactive_dist = nearest_d
                    from server.logistics.mining import FUEL_ITEMS
                    ore_is_far = far_item not in FUEL_ITEMS if len(p["items"]) > 1 else True
                    try:
                        res = self._rail_fallback_mining(
                            sid, p, anchors, mode, belt, pole, drill, inserter, reserve,
                            force_ore_rail=ore_is_far,
                        )
                        if res.get("ok"):
                            escalated = True
                            esc_reason = f"最近 {far_item} 矿距 {round(nearest_d)} 格超过阈值 {dist_limit} 格，自动升级 1-N-1 铁路"
                    except SupplyError as ex_r:
                        res = {"ok": False, "id": sid, "reason": f"超距铁路失败：{ex_r}"}

            # 2) 常规传送带采矿（若未直切铁路，或超距铁路在 <=512 格内失败则回退传送带）
            if not escalated and (proactive_dist is None or proactive_dist <= 512):
                try:
                    res = self.rt.supplier.supply(sid, list(p["items"]), t_pos, t_dir,
                                               float(p.get("rate", 0.0)), p.get("split"), anchors, mode, belt, pole, drill,
                                               inserter=inserter, reserve=reserve, tappable=not is_power,
                                               share=not is_power, keep_free=self._port_keep_tiles(t_pos))
                except SupplyError as ex:
                    res = {"ok": False, "id": sid, "reason": str(ex)}

                # 3) 传送带路由死锁 / 超距找不到矿：rail_fallback=True 且已解锁铁路时自动切 RailSupplier 兜底
                if not res.get("ok") and rail_ok and proactive_dist is None:
                    belt_err = str(res.get("reason", ""))
                    try:
                        r_res = self._rail_fallback_mining(sid, p, anchors, mode, belt, pole, drill, inserter, reserve)
                        if r_res.get("ok"):
                            res = r_res
                            escalated = True
                            esc_reason = f"传送带送料受阻（{belt_err[:80]}），自动切换 1-N-1 铁路兜底"
                    except SupplyError as ex2:
                        res = {"ok": False, "id": sid, "reason": f"{belt_err}；火车兜底也失败：{ex2}"}

            if escalated:
                res["escalated_to_rail"] = True
                res["escalation_reason"] = esc_reason
                res["warnings"] = list(res.get("warnings") or []) + [esc_reason]
                step.warnings.append(esc_reason)
                if esc_reason not in plan.warnings:
                    plan.warnings.append(esc_reason)
            notes = self.rt.supplier.pop_notes()
            if notes:
                res["warnings"] = list(res.get("warnings") or []) + notes
                step.warnings += notes
                plan.warnings += [n for n in notes if n not in plan.warnings]
            done.append({k: v for k, v in res.items() if k in ("id", "ok", "job", "mines", "poles", "reason", "skipped",
                                                               "missing", "warnings", "transport", "load_station",
                                                               "unload_station", "rail_length", "train",
                                                               "escalated_to_rail", "escalation_reason")})
            if not res.get("ok"):
                step.note = f"{p['port']}：{res.get('reason')}"[:200]
                return {"ok": False, "supply": done, "reason": res.get("reason")}
        step.status = "submitted"
        step.jobs = [int(d["job"]) for d in done if d.get("job") is not None]
        step.job = step.jobs[-1] if step.jobs else None
        # 规划时只知道采矿机台数，路线定下来后换成实际用料（送料带、地下带、电线杆一起算）；
        # 铀矿等需流体矿场把流体输入口和矿场电线杆记进 _ports/_anchors，供后续“管线分接”步骤送硫酸
        bom: dict[str, int] = {}
        mine_fports: list[dict[str, Any]] = []
        mine_anchors: list[list[int]] = []
        for p in ports:
            sid = f"{plan.id}:{target.id}:{p['port']}"
            for sub_sid in (sid, f"{sid}:ore", f"{sid}:fuel"):
                rec = self.rt.supplier.recs.get(sub_sid)
                if rec:
                    for e in rec.entities:
                        bom[e.name] = bom.get(e.name, 0) + 1
                        if e.name in self.rt.data.poles:
                            mine_anchors.append([e.x, e.y])
                    for mn in rec.mines:
                        fp = mn.get("fluid_port")
                        if isinstance(fp, dict):
                            mine_fports.append(fp)
                rrec = self.rt.rail.recs.get(sub_sid)
                if rrec:
                    for e in rrec.entities:
                        bom[e.name] = bom.get(e.name, 0) + 1
                        if e.name in self.rt.data.poles:
                            mine_anchors.append([e.x, e.y])
                    mine_fports.extend(rrec.fluid_ports)
        if mine_fports:
            step.params["_ports"] = mine_fports
        if mine_anchors:
            step.params["_anchors"] = mine_anchors
        if bom:
            step.bom = dict(sorted(bom.items()))
        out: dict[str, Any] = {"ok": True, "supply": done, "bom": step.bom}
        if target.kind == "power":
            out["kick"] = self._kickstart(target, done, mode)
            step.note = str(out["kick"].get("note", ""))
        return out

    def _exec_belt_link(self, step: PlanStep, plan: Plan, build_mode: str | None) -> dict[str, Any]:
        """用采矿送料路由器把一个模块的外部固体输出口连到另一个模块的外部固体输入口（例如总线导出燃料棒 → 核电站）。"""
        from server.logistics.mining import SupplyRec
        src_step = plan.step(str(step.params["from"]))
        dst_step = plan.step(str(step.params["to"]))
        sp = next((p for p in src_step.params.get("_ports") or [] if p.get("port") == step.params["from_port"]), None)
        dp = next((p for p in dst_step.params.get("_ports") or [] if p.get("port") == step.params["to_port"]), None)
        if sp is None or dp is None:
            return {"ok": False, "reason": f"找不到 {src_step.id}.{step.params['from_port']} 或 {dst_step.id}.{step.params['to_port']} 的外部口坐标"}
        sid = f"{plan.id}:{step.id}"
        if sid in self.rt.supplier.recs:
            step.status = "submitted"
            return {"ok": True, "skipped": "已建过"}
        belt = str(step.params.get("belt") or (self.rt.bm.state.belt_now if self.rt.bm else "transport-belt"))
        mode = self.rt._mode(build_mode)
        start = (int(sp["at"][0]), int(sp["at"][1]))
        start_d = int(sp.get("d", S))
        goal = (int(dp["at"][0]), int(dp["at"][1]))
        goal_d = int(dp.get("d", S))
        avoid: set[Tile] = set()
        last = ""
        for _ in range(3):
            try:
                path = self.rt.supplier.route(belt, start, start_d, goal, goal_d, [], avoid)
            except SupplyError as ex:
                return {"ok": False, "reason": str(ex)}
            pre = self.rt.bridge.call("check_placement", {"entities": self.rt._specs(path), "mode": mode,
                                                       "surface": self.rt.s.surface}) or {}
            conflicts = lua_list(pre.get("conflicts"))
            if not conflicts and int((pre.get("preflight") or {}).get("conflict", 0)) == 0:
                sub = self.rt.bridge.call("build", {"entities": self.rt._specs(path), "mode": mode, "label": sid,
                                                 "atomic": True, "surface": self.rt.s.surface}) or {}
                if not sub.get("accepted"):
                    return {"ok": False, "reason": f"游戏拒绝建送料带：{sub.get('reason')}"}
                if mode in ("instant", "ghost") and sub.get("job") is not None:
                    self.rt._wait_job(int(sub["job"]))
                item = str(step.params.get("item") or (sp.get("items") or [""])[0])
                self.rt.supplier.recs[sid] = SupplyRec(id=sid, items=[item], target=goal, d=goal_d, entities=path,
                                                    job=sub.get("job"))
                self.rt.logistics_ctx.commit_logistics_artifacts(
                    description=f"belt_link:{sid}",
                    corridor_id=f"cor:belt:{sid}",
                    corridor_kind="belt_trunk",
                    corridor_entities=path,
                    port_kind="belt",
                    port_resources=[item] if item else (),
                    port_target=goal,
                    connector_id=f"cor:belt:{sid}",
                    built_entities=path,
                    module_id=sid,
                    district_data_updates={
                        self.rt.supplier._store_key(): {
                            k: v.model_dump(mode="json") for k, v in self.rt.supplier.recs.items()
                        }
                    },
                )
                bom: dict[str, int] = {}
                for e in path:
                    bom[e.name] = bom.get(e.name, 0) + 1
                step.bom = dict(sorted(bom.items()))
                step.status = "submitted"
                step.job = sub.get("job")
                step.note = f"{len(path)} 节送料带"
                return {"ok": True, "job": step.job, "entities": len(path), "bom": step.bom,
                        "missing": sub.get("missing") or None}
            for cf in conflicts:
                if "x" in cf and "y" in cf:
                    cx, cy = math.floor(float(cf["x"])), math.floor(float(cf["y"]))
                    avoid |= {(cx + dx, cy + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)}
            last = f"冲突 {len(conflicts)} 处"
        return {"ok": False, "reason": f"连续 3 次预检都有冲突：{last}"}

    # ------------------------------------------------------------------ 流体管线

    def _exec_fluid(self, step: PlanStep, plan: Plan, build_mode: str | None) -> dict[str, Any]:
        target = plan.step(str(step.params["for"]))
        ports = [p for p in target.params.get("_ports") or [] if p.get("port") in set(step.params.get("ports") or [])]
        if not ports:
            return {"ok": False, "reason": f"{target.id} 没有记录外部口坐标（是否已建成？）"}
        mode = self.rt._mode(build_mode)
        anchors = [(int(a[0]), int(a[1])) for a in target.params.get("_anchors") or []]
        pole = str(step.params.get("pole") or self.rt.tech.best("pole", self.rt.data))
        belt = self.rt.bm.state.belt_now if self.rt.bm else self.rt.tech.best("belt", self.rt.data)
        rail_fluid_ok = self._can_rail_fallback(is_fluid=True)
        dist_limit = int(getattr(self.rt.s, "rail_escalation_dist", 500) or 500)
        done: list[dict[str, Any]] = []
        seen_p: dict[str, int] = {}
        sids: list[str] = []
        for p in ports:
            pn = str(p["port"])
            k = seen_p.get(pn, 0) + 1
            seen_p[pn] = k
            sid = f"{plan.id}:{target.id}:{pn}" if k == 1 else f"{plan.id}:{target.id}:{pn}-{k}"
            sids.append(sid)
            fluid = str(p["items"][0])
            t_pos = (int(p["at"][0]), int(p["at"][1]))
            t_dir = int(p.get("d", N))
            rate = float(p.get("rate", 0.0))
            reserve = self._fluid_reserve(plan, fluid, exclude=sid)
            can_rail = rail_fluid_ok and self._can_rail_fluid(fluid)
            res: dict[str, Any] = {}
            escalated = False
            esc_reason = ""
            proactive_dist: float | None = None

            # 1) 野外流体源距消费口超过 rail_escalation_dist 且无近处管网时，优先直切液罐火车
            if can_rail:
                nearest_d = self._nearest_fluid_dist(fluid, t_pos)
                if nearest_d is not None and nearest_d > dist_limit:
                    proactive_dist = nearest_d
                    try:
                        res = self.rt.rail.supply(sid, fluid, t_pos, t_dir, rate, anchors, mode, belt)
                        if res.get("ok"):
                            escalated = True
                            esc_reason = f"最近 {fluid} 流体源距 {round(nearest_d)} 格超过阈值 {dist_limit} 格，自动升级液罐铁路"
                    except SupplyError as ex_r:
                        res = {"ok": False, "id": sid, "reason": f"超距液罐铁路失败：{ex_r}"}

            # 2) 常规管线送料
            if not escalated and (proactive_dist is None or proactive_dist <= 768):
                try:
                    res = self.rt.fluids.supply(sid, fluid, t_pos, rate, anchors, mode, pole, reserve=reserve)
                except SupplyError as ex:
                    res = {"ok": False, "id": sid, "reason": str(ex)}

                # 3) 管线死锁 / 铺不过来时，rail_fallback=True 且已解锁铁路与液罐车厢则自动切液罐火车兜底
                if not res.get("ok") and can_rail and proactive_dist is None:
                    pipe_err = str(res.get("reason", ""))
                    try:
                        r_res = self.rt.rail.supply(sid, fluid, t_pos, t_dir, rate, anchors, mode, belt)
                        if r_res.get("ok"):
                            res = r_res
                            escalated = True
                            esc_reason = f"{fluid} 管线受阻（{pipe_err[:80]}），自动切换液罐铁路兜底"
                    except SupplyError as ex2:
                        res = {"ok": False, "id": sid, "reason": f"{pipe_err}；液罐铁路兜底也失败：{ex2}"}

            if escalated:
                res["escalated_to_rail"] = True
                res["escalation_reason"] = esc_reason
                res["warnings"] = list(res.get("warnings") or []) + [esc_reason]
                step.warnings.append(esc_reason)
                if esc_reason not in plan.warnings:
                    plan.warnings.append(esc_reason)
            done.append({k: v for k, v in res.items() if k in ("id", "ok", "job", "source", "root", "cap", "pumpjacks", "added_cap",
                                                               "pipes", "ptg", "pumps", "poles", "reason", "skipped", "missing",
                                                               "transport", "load_station", "unload_station", "rail_length",
                                                               "train", "escalated_to_rail", "escalation_reason", "warnings")})
            if not res.get("ok"):
                step.note = f"{p['port']}：{res.get('reason')}"[:200]
                return {"ok": False, "supply": done, "reason": res.get("reason")}
        step.status = "submitted"
        step.jobs = [int(d["job"]) for d in done if d.get("job") is not None]
        step.job = step.jobs[-1] if step.jobs else None
        bom: dict[str, int] = {}
        for sid in sids:
            rec = self.rt.supplier.recs.get(sid)
            for e in rec.entities if rec else []:
                bom[e.name] = bom.get(e.name, 0) + 1
            rrec = self.rt.rail.recs.get(sid)
            for e in rrec.entities if rrec else []:
                bom[e.name] = bom.get(e.name, 0) + 1
        if bom:
            step.bom = dict(sorted(bom.items()))
        return {"ok": True, "supply": done, "bom": step.bom}

    def _fluid_reserve(self, plan: Plan, fluid: str, exclude: str) -> float:
        """计划里还没铺管线的同种流体口合计：新开油田时一起配抽油机，后面的口接支线。"""
        out = 0.0
        for fs in plan.steps:
            if fs.kind != "fluid":
                continue
            tgt = plan.step(str(fs.params["for"]))
            for e in tgt.external:
                sid = f"{plan.id}:{tgt.id}:{e['port']}"
                if e["port"] in (fs.params.get("ports") or []) and e["items"] == [fluid] and sid != exclude \
                        and sid not in self.rt.supplier.recs:
                    out += float(e["rate"])
        return out

    def _fuel_reserve(self, plan: Plan, exclude: str) -> dict[str, float]:
        """计划里还没建送料的非电站口，各燃料的需求合计。"""
        from server.logistics.mining import FUEL_ITEMS
        out: dict[str, float] = {}
        for ms in plan.steps:
            if ms.kind != "mining":
                continue
            tgt = plan.step(str(ms.params["for"]))
            if tgt.kind in ("power", "raw_lane"):    # 原矿车道整口都是料，不是“燃料占一成”的混合口
                continue
            wanted = set(ms.params.get("ports") or [])
            for e in tgt.external:
                sid = f"{plan.id}:{tgt.id}:{e['port']}"
                if e["port"] not in wanted or sid == exclude or sid in self.rt.supplier.recs:
                    continue
                split = e.get("split") or {}
                for item in e["items"]:
                    if item in FUEL_ITEMS:
                        out[item] = out.get(item, 0.0) + float(split.get(item, e["rate"] * 0.1))
        return out

    def _kickstart(self, power: PlanStep, done: list[dict[str, Any]], mode: str) -> dict[str, Any]:
        """电站点火：电动采矿机要电，电站要煤。沙盒模式直接往锅炉和烧煤机械臂里放几块煤，
        其他模式交给玩家（或 AI 角色）放，否则整套永远起不来。"""
        if mode == "character":
            # 角色模式：排两个角色任务（排在已派的施工任务后面，电站建好后才轮到）：去材料箱拿煤，再给电站里
            # 的锅炉、烧煤机械臂各加 5 块（2.1.24 实机：不点火的话电动采矿机没电、锅炉没煤，整套永远起不来）
            lay = self.rt._power_block(module_layout("power", power.params, self.rt.data),
                                    int(power.params.get("_dir", N)), int(power.params["_at"][0]),
                                    int(power.params["_at"][1]))
            burners = [e for e in lay.entities if e.name in ("boiler", "burner-inserter", "stone-furnace")]
            x0, y0, x1, y1 = lay.bbox()
            center = {"x": (x0 + x1) / 2, "y": (y0 + y1) / 2}
            radius = max(x1 - x0, y1 - y0) / 2 + 2
            try:
                self.rt.control_agent("supply", {"items": {"coal": 5 * len(burners) + 5}})
                self.rt.control_agent("refuel", {"position": center, "radius": radius, "min": 5, "fuel": "coal"})
            except Exception as ex:  # noqa: BLE001 - 没有 AI 角色时交给玩家
                return {"ok": False, "note": f"电站点火：没能派给 AI 角色（{str(ex)[:80]}），锅炉和烧煤机械臂各放几块煤"}
            return {"ok": True, "note": f"电站点火已派给 AI 角色：拿 {5 * len(burners) + 5} 块煤，给 {len(burners)} 个烧煤建筑各加 5 块"}
        if mode != "instant":
            return {"ok": False, "note": "电站点火：锅炉和烧煤机械臂各放几块煤（或 control_agent put），之后由煤矿自己续上"}
        for d in done:
            if d.get("job") is not None:
                self.rt._wait_job(int(d["job"]))
        if power.job is not None:
            self.rt._wait_job(int(power.job))
        px, py = power.params["_at"]
        x0, y0, x1, y1 = self.rt._power_block(module_layout("power", power.params, self.rt.data),
                                           int(power.params.get("_dir", N)), int(px), int(py)).bbox()
        r = self.rt.bridge.call("kickstart_fuel", {"area": [[x0, y0], [x1, y1]], "item": "coal", "count": 5,
                                                "surface": self.rt.s.surface}) or {}
        n = len(lua_list(r.get("fueled")))
        return {"ok": n > 0, "fueled": n, "note": f"沙盒点火：{n} 个烧煤建筑各放了 5 块煤"}


    def build_mining(self, items: list[str], rate: float, x: int, y: int, direction: str = "N",
                     build_mode: str | None = None) -> dict[str, Any]:
        """单独给一个输入口送原料：(x, y) 是口外那一格，direction 是料流进口的方向。
        在离 (x, y) 最近的总线领地里做（接电锚点用那条总线的电线杆），结束切回原领地
        （实机 2026-11-28：车道头冶炼建在 bus-4，激活领地是 bus-3，采矿的电线杆去接几百格外 bus-3 的杆子，失败）。"""
        self.rt._ensure_live()
        d = {"N": N, "E": E, "S": S, "W": W}.get(direction.upper())
        if d is None:
            raise CommandError("direction 只能是 N/E/S/W")
        prev = self.rt.active_district_id
        near = self._nearest_bus_district((x, y))
        if near is not None and near != prev:
            self.rt.switch_district(near)
        try:
            out = self._build_mining_here(items, rate, x, y, d, build_mode)
        finally:
            if self.rt.active_district_id != prev:
                self.rt.switch_district(prev)
        if near is not None and near != prev:
            out["district"] = near
        return out

    def _port_keep_tiles(self, target: Tile, radius: float = 40.0) -> set[Tile]:
        """target 附近别的、还没人送料的外部进料口要用的格子（口外一格 + 左右侧插位），给采矿送料寻路让开。"""
        bm = self.rt.bm
        if bm is None:
            return set()
        fed = {tuple(r.target) for r in self.rt.supplier.recs.values() if getattr(r, "target", None) is not None}
        out: set[Tile] = set()
        for m in bm.state.modules + bm.state.detached:
            ext = set(m.external)
            for p in m.ports:
                if p.kind != "in" or (p.name not in ext and not p.external):
                    continue
                o = p.outside()
                if o == tuple(target) or o in fed or math.dist(o, target) > radius:
                    continue
                out |= {o, add(o, (p.d + 4) % 16), add(o, (p.d + 12) % 16)}
        return out

    def _nearest_bus_district(self, pt: Tile) -> str | None:
        """离 pt 最近的总线领地（点到外包矩形的距离）。"""
        snap = self.rt.store.snapshot(self.rt.s.surface)
        best: tuple[float, str] | None = None
        for did, dist in snap.spatial.districts.items():
            blob = snap.district_data.get(did)
            if not isinstance(blob, dict) or not isinstance(blob.get("bus_state"), dict):
                continue
            b = dist.bounds
            dx = max(b.x0 - pt[0], 0, pt[0] - (b.x1 - 1))
            dy = max(b.y0 - pt[1], 0, pt[1] - (b.y1 - 1))
            dd = math.hypot(dx, dy)
            if best is None or dd < best[0]:
                best = (dd, did)
        return best[1] if best else None

    def _build_mining_here(self, items: list[str], rate: float, x: int, y: int, d: int,
                           build_mode: str | None) -> dict[str, Any]:
        anchors: list[Tile] = []
        if self.rt.bm is not None:
            anchors = [(e.x, e.y) for e in self.rt.bm.full_layout().entities if e.name in self.rt.data.poles]
        sid = f"manual:{x},{y}:{'+'.join(items)}"
        belt = self.rt.bm.state.belt_now if self.rt.bm else self.rt.tech.best("belt", self.rt.data)
        try:
            out = self.rt.supplier.supply(sid, items, (x, y), d, rate, None, anchors, self.rt._mode(build_mode), belt,
                                       self.rt.tech.best("pole", self.rt.data), inserter=self.rt.tech.best("inserter", self.rt.data),
                                       keep_free=self._port_keep_tiles((x, y)))
        except SupplyError as ex:
            self.rt.supplier.pop_notes()
            raise CommandError(str(ex)) from ex
        notes = self.rt.supplier.pop_notes()
        if notes:
            out["warnings"] = list(out.get("warnings") or []) + notes
        return out

    def execute_units(
        self,
        units: list[ExecUnit],
        *,
        build_mode: str | None = None,
        wait_barrier: bool = False,
        step_timeout_s: float = 300.0,
    ) -> dict[str, Any]:
        """L8 统一执行模型：按序执行 ExecUnit 列表，强制 CapabilityProfile 栅栏（Barrier）、
        按角色派单给玩家授权的虚拟工程师（SwarmDispatcher）并在完工后自动触发 DeferredHook。"""
        cap = self.rt.capability_profile(build_mode=build_mode)
        mode = cap.build_mode
        results: list[dict[str, Any]] = []
        blocked_on: dict[str, Any] | None = None

        for unit in units:
            if unit.status in ("done", "skipped"):
                continue

            # 已提交但前次因 Barrier 暂停的单元：直接核对任务状态，绝不重复提交建造
            if unit.status == "submitted":
                if unit.job_id is not None:
                    st = self.rt._wait_job(int(unit.job_id), timeout_s=step_timeout_s) if wait_barrier else self._job_state(int(unit.job_id))
                    state = str(st.get("state") or "")
                    if state in ("running", "blocked", "cancelled", "failed"):
                        blocked_on = {"unit": unit.unit_id, "job": int(unit.job_id), "state": state, "missing": st.get("missing")}
                        break
                    if state in ("done", "done_with_conflicts", "gone"):
                        unit.status = "done"
                        results.append({"unit": unit.unit_id, "ok": True, "job": unit.job_id, "resumed": True})
                        if unit.on_complete_hooks:
                            from server.logistics.base import register_deferred_hook
                            for hk in unit.on_complete_hooks:
                                register_deferred_hook(self.rt.store, self.rt.s.surface, hk)
                        continue
                else:
                    unit.status = "done"
                    continue

            agent_id = self.rt.s.agent_id
            claimed_by_swarm = False
            if unit.assigned_role is not None and self.rt.swarm is not None:
                roster = self.rt.swarm.list_roster(surface=self.rt.s.surface)
                if any(r.get("role") == unit.assigned_role and r.get("active", True) for r in roster):
                    pick = self.rt.swarm.pick_agent_for(
                        unit.assigned_role, (0.0, 0.0), surface=self.rt.s.surface, job_id=unit.unit_id
                    )
                    if pick.get("ok") and pick.get("agent_id"):
                        agent_id = str(pick["agent_id"])
                        claimed_by_swarm = bool(pick.get("claimed"))

            try:
                if unit.kind == "research":
                    techs = list(unit.params.get("techs") or [])
                    queued = []
                    for t in techs:
                        try:
                            self.rt.set_research(t, "append")
                            queued.append(t)
                        except Exception:  # noqa: BLE001
                            pass
                    unit.status = "done"
                    results.append({"unit": unit.unit_id, "ok": True, "techs": queued})
                elif unit.kind == "terraform":
                    if unit.params.get("step_kind") == "terrain" and unit.params.get("step_id"):
                        pid = unit.unit_id.split(":", 1)[0]
                        plan = self.rt.plans.get(pid)
                        step = next((s for s in plan.steps if s.id == unit.params["step_id"]), None) if plan is not None else None
                        if step is not None:
                            sub = exec_terrain(self.rt.operations_context(), step, mode)
                            if sub.get("dirty"):
                                self.rt._save()
                            unit.job_id = sub.get("job")
                            if not sub.get("ok", True):
                                unit.status = "failed"
                                unit.note = str(sub.get("reason") or "")
                                results.append({"unit": unit.unit_id, **sub})
                                break
                            unit.status = "done" if not cap.requires_step_sync_barrier else "submitted"
                            results.append({"unit": unit.unit_id, **sub})
                        else:
                            payload = {**unit.params, "mode": mode, "agent": agent_id, "surface": self.rt.s.surface}
                            sub = self.rt.bridge.call("terraform", payload) or {}
                            unit.job_id = sub.get("job")
                            unit.status = "done" if not cap.requires_step_sync_barrier else "submitted"
                            results.append({"unit": unit.unit_id, "ok": True, "job": unit.job_id})
                    else:
                        payload = {**unit.params, "mode": mode, "agent": agent_id, "surface": self.rt.s.surface}
                        sub = self.rt.bridge.call("terraform", payload) or {}
                        unit.job_id = sub.get("job")
                        unit.status = "done" if not cap.requires_step_sync_barrier else "submitted"
                        results.append({"unit": unit.unit_id, "ok": True, "job": unit.job_id})
                elif unit.kind == "build_entities":
                    action = unit.params.get("action")
                    if unit.entities:
                        sub = self.rt.bridge.call(
                            "build",
                            {
                                "entities": unit.entities,
                                "mode": mode,
                                "label": unit.label or unit.unit_id,
                                "atomic": True,
                                "agent": agent_id,
                                "surface": self.rt.s.surface,
                            },
                        ) or {}
                        if not sub.get("accepted", True):
                            unit.status = "failed"
                            unit.note = str(sub.get("reason") or "")
                            results.append({"unit": unit.unit_id, "ok": False, "reason": unit.note})
                            break
                        unit.job_id = sub.get("job")
                        unit_assets = entities_to_asset_records(
                            unit.entities,
                            owner="ai",
                            district_id=self.rt.active_district_id,
                            module_id=unit.unit_id,
                        )
                        if unit_assets:
                            self.rt.store.commit(
                                WorldTransaction(description=f"exec_unit:{unit.unit_id}", upsert_assets=unit_assets),
                                surface=self.rt.s.surface,
                            )
                        unit.status = "done" if not cap.requires_step_sync_barrier else "submitted"
                        results.append({"unit": unit.unit_id, "ok": True, "job": unit.job_id})
                    elif action == "build_power":
                        target_mw = float(unit.params.get("target_mw") or 36.0)
                        pw_kind = str(unit.params.get("power_source") or "auto")
                        sub = self.rt.build_power_block(target_mw=target_mw, build_mode=mode, kind=pw_kind)
                        unit.job_id = sub.get("job")
                        if not sub.get("ok", True):
                            unit.status = "failed"
                            unit.note = str(sub.get("reason") or "")
                            results.append({"unit": unit.unit_id, "action": action, **sub})
                            break
                        unit.status = "done" if not (cap.requires_step_sync_barrier and unit.job_id is not None) else "submitted"
                        results.append({"unit": unit.unit_id, "action": action, **sub})
                    elif action == "recalibrate_meter":
                        mod_id = unit.params.get("module_id")
                        sub = self.rt.add_meters(module_id=str(mod_id) if mod_id else None, build_mode=mode, apply=True)
                        mods_out = sub.get("modules") or []
                        jobs_m = [int(m["job"]) for m in mods_out if isinstance(m, dict) and m.get("job") is not None]
                        unit.job_id = jobs_m[-1] if jobs_m else None
                        if not sub.get("ok", True):
                            unit.status = "failed"
                            unit.note = str(sub.get("reason") or "")
                            results.append({"unit": unit.unit_id, "action": action, **sub})
                            break
                        unit.status = "done" if not (cap.requires_step_sync_barrier and unit.job_id is not None) else "submitted"
                        results.append({"unit": unit.unit_id, "action": action, **sub})
                    elif unit.params.get("step_id"):
                        pid = unit.unit_id.split(":", 1)[0]
                        plan = self.rt.plans.get(pid)
                        step = next((s for s in plan.steps if s.id == unit.params["step_id"]), None) if plan is not None else None
                        if step is not None:
                            sub = self._exec_step(step, mode, plan)
                            unit.job_id = sub.get("job") or step.job
                            if not sub.get("ok", True):
                                unit.status = "failed"
                                unit.note = str(sub.get("reason") or "")
                                results.append({"unit": unit.unit_id, **sub})
                                break
                            unit.status = "done" if not (cap.requires_step_sync_barrier and unit.job_id is not None) else "submitted"
                            results.append({"unit": unit.unit_id, **sub})
                        else:
                            unit.status = "failed"
                            unit.note = f"找不到计划步骤 {unit.unit_id}"
                            results.append({"unit": unit.unit_id, "ok": False, "reason": unit.note})
                            break
                    else:
                        unit.status = "done"
                        results.append({"unit": unit.unit_id, "ok": True, "noop": True})
                elif unit.kind == "deconstruct_ai":
                    t_ids = [str(aid) for aid in (unit.params.get("asset_ids") or []) if aid]
                    t_tiles: list[Tile] = [(int(x[0]), int(x[1])) for x in (unit.params.get("tiles") or []) if len(x) >= 2]
                    raw_area = unit.params.get("area")
                    if (
                        isinstance(raw_area, (list, tuple))
                        and len(raw_area) == 2
                        and isinstance(raw_area[0], (list, tuple))
                        and isinstance(raw_area[1], (list, tuple))
                        and len(raw_area[0]) >= 2
                        and len(raw_area[1]) >= 2
                    ):
                        ax0 = int(math.floor(float(raw_area[0][0])))
                        ay0 = int(math.floor(float(raw_area[0][1])))
                        ax1 = int(math.ceil(float(raw_area[1][0])))
                        ay1 = int(math.ceil(float(raw_area[1][1])))
                        if (ax1 - ax0) * (ay1 - ay0) <= 16384:
                            for ax in range(ax0, ax1):
                                for ay in range(ay0, ay1):
                                    t_tiles.append((ax, ay))
                    all_tiles = list(dict.fromkeys(t_tiles))
                    snap = self.rt.store.snapshot(self.rt.s.surface)
                    rem_ids = list(
                        dict.fromkeys(t_ids + snap.asset_ledger().ai_asset_ids_at_tiles(all_tiles))
                    )
                    snap.asset_ledger().assert_ai_ownership_only(
                        target_asset_ids=rem_ids,
                        target_tiles=all_tiles,
                        extra_human_tiles=snap.spatial.human_tiles,
                        no_ai_boxes=snap.spatial.no_ai_boxes,
                        human_margin=snap.spatial.human_margin,
                    )
                    sub = self.rt.bridge.call(
                        "deconstruct_ai",
                        {**unit.params, "mode": mode, "agent": agent_id, "surface": self.rt.s.surface},
                    ) or {}
                    if rem_ids or all_tiles:
                        self.rt.store.commit(
                            WorldTransaction(
                                description=f"deconstruct_ai:{unit.unit_id}",
                                remove_assets=rem_ids,
                                mutate_asset_ids=rem_ids,
                                mutate_tiles=all_tiles,
                            ),
                            surface=self.rt.s.surface,
                        )
                    unit.job_id = sub.get("job")
                    unit.status = "done" if not cap.requires_step_sync_barrier else "submitted"
                    results.append({"unit": unit.unit_id, "ok": True, "job": unit.job_id, "removed_assets": len(rem_ids)})
                elif unit.kind == "agent_task":
                    act = str(unit.params.get("action") or "status")
                    sub = self.rt.bridge.call("control_agent", {"id": agent_id, "action": act, "params": unit.params.get("params") or {}}) or {}
                    unit.status = "done"
                    results.append({"unit": unit.unit_id, "ok": True, "agent": agent_id, "result": sub})
                elif unit.kind == "platform_op":
                    cmd = str(unit.params.get("cmd") or "platform_status")
                    sub = self.rt.bridge.call(cmd, unit.params.get("args") or {}) or {}
                    unit.status = "done"
                    results.append({"unit": unit.unit_id, "ok": True, "result": sub})

                if (unit.barrier or cap.requires_step_sync_barrier) and unit.job_id is not None and unit.status == "submitted":
                    st = self.rt._wait_job(int(unit.job_id), timeout_s=step_timeout_s) if wait_barrier else self._job_state(int(unit.job_id))
                    state = str(st.get("state") or "")
                    if state in ("running", "blocked", "cancelled", "failed"):
                        blocked_on = {"unit": unit.unit_id, "job": int(unit.job_id), "state": state, "missing": st.get("missing")}
                        break
                    if state in ("done", "done_with_conflicts", "gone"):
                        unit.status = "done"

                if unit.status == "done" and unit.on_complete_hooks:
                    from server.logistics.base import register_deferred_hook
                    for hk in unit.on_complete_hooks:
                        register_deferred_hook(self.rt.store, self.rt.s.surface, hk)
            finally:
                if claimed_by_swarm and unit.status in ("done", "failed") and self.rt.swarm is not None:
                    try:
                        self.rt.swarm.release_claim(job_id=unit.unit_id, agent_id=agent_id)
                    except Exception:  # noqa: BLE001
                        pass

        hooks_res = self.rt.flush_hooks()
        out: dict[str, Any] = {
            "ok": blocked_on is None and all(r.get("ok", True) for r in results),
            "mode": mode,
            "results": results,
            "hooks": hooks_res,
        }
        if blocked_on is not None:
            out["barrier_waiting"] = blocked_on
        return out
