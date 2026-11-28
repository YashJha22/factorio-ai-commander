"""规划器顶层工作流入口（plan / plan_depot / plan_research / plan_nuclear）、定额放行与收尾汇总（_tail）。"""

from __future__ import annotations

import math
from typing import Any

from server.geometry.templates.centrifuge import CENTRIFUGE, U238
from server.geometry.templates.meter import LANE_TILE_ITEMS, belt_trap
from server.geometry.templates.nuclear import FUEL_CELL, HEAT_PIPE, HX, REACTOR, REPROC_RECIPE, TURBINE, nuclear_spec_for_mw
from server.geometry.templates.platform import ROBOT

from server.planning.models import (
    ACID,
    AG_CROPS,
    BIG_SPARE,
    BIG_STEPS,
    BUS_KINDS,
    EPS,
    FLUID_BOM,
    FLUID_KINDS,
    GAS,
    HEAVY,
    LIGHT,
    LUBRICANT,
    METER_PARTS,
    POWER_GEN_KINDS,
    QUOTA_PARTS,
    SCRAP_SOURCED,
    Plan,
    PlanError,
    PlanStep,
    _Lane,
    _bom,
    module_layout,
    recipe_for,
    step_recipes,
)


class _WorkflowsMixin:
    # ---- 入口 ----

    def plan(self, product: str, rate: float, plan_id: str = "p1", labs: int = 0) -> Plan:
        if rate <= 0:
            raise PlanError("产率必须大于 0")
        vanilla_white = product == "space-science-pack" and self.data.vanilla_space_science() is not None
        if self.data.is_fluid(product):
            raw_fl = self._raw_fluids()
            has_prod = (
                product in raw_fl
                or product in (ACID, GAS, LIGHT, HEAVY, LUBRICANT)
                or self._recipe_for(product) is not None
            )
            if not has_prod:
                raise PlanError(f"{product} 流体没有生产方模板")
            self._pid = plan_id
            params = {"fluid": product, "rate": rate, "pole": self.tiers["pole"], "_recipes": ["storage-tank"]}
            lay = module_layout("fluid_tank", params, self.data)
            sid = self._sid(f"tank-{product}")
            self.steps.append(PlanStep(
                id=sid, kind="fluid_tank", title=f"纯流体储罐 {product} {rate:.1f}/s（总线外接收点）",
                item=product, rate=rate, params=params, entities=len(lay.entities), bom=_bom(lay),
                external=[{"port": p.name, "items": list(p.items), "rate": round(p.rate, 3)} for p in lay.ports],
            ))
            if product not in raw_fl:
                self.fluid_ports.append({"step": sid, "port": "in", "fluid": product, "rate": rate, "producer": None})
            return self._tail(product, rate, plan_id, 0)
        if (not vanilla_white and product not in AG_CROPS and product not in SCRAP_SOURCED
                and product not in self._solid_raws() and self._recipe_for(product) is None):
            raise PlanError(f"没有能生产 {product} 的配方")
        self._pid = plan_id
        self.ensure(product, rate, depth=0, final=True)
        fin = [s for s in self.steps if s.item == product and s.kind in BUS_KINDS]
        tot = sum(s.outputs.get(product) or s.rate for s in fin)
        for s in fin:
            s.params["_to_end"] = True      # 最终产物车道铺到总线尽头（总线截短公用车道时也不截）
            if not self.can_meter:
                s.params["_no_meter"] = True
                continue
            # 出口限速器按要的产率放行（步骤按整台机器做，产能可能远大于要的；分块的按产能比例分）
            if tot > 0:
                s.params["_meter_rate"] = rate * (s.outputs.get(product) or s.rate) / tot
        if fin and not self.can_meter:
            self.warnings.append("还没研究电路网络（组合器）：最终产物出口不装限速器，下游一直拿走时整条链按机器满速跑")
        return self._tail(product, rate, plan_id, labs)

    def plan_depot(self, cargo: dict[str, float], robots: int, bars: dict[str, int], plan_id: str = "p1",
                   title: str = "", landing: dict[str, float] | None = None,
                   counts: dict[str, int] | None = None, chest: str | None = None, mall: bool = False) -> Plan:
        """太空平台的地面补给站（templates/platform.py）：cargo 里每种物品按给的产率保证供给、送进补给站的
        被动供货箱；robots > 0 时再保证物流机器人、放进补给站的指令平台。补给站不出货，没有最终产物车道。
        landing：平台产出、要落到母星的物品（件/秒，名义）：每种建一个着陆台模块（templates/landing.py），
        落下来的货上总线成一条车道。
        counts：每种物品一共要几件（平台清单）。给了就按件数放行：为补给站新建的产物产线装定额放行（放够就停，
        不按 cargo 的名义产率慢慢放），只给这些产线供料的上游产线不装限速器；总线上已有的定额车道直接拿、加定额。"""
        if not cargo:
            raise PlanError("补给站至少要一种物品")
        for it in cargo:
            if recipe_for(it, self.data) is None:
                raise PlanError(f"没有能生产 {it} 的配方")
        self._pid = plan_id
        ins = {k: v for k, v in cargo.items() if v > 0}
        if robots > 0:
            ins[ROBOT] = ins.get(ROBOT, 0.0) + max(robots / 3600, 1e-4)
        need = dict(counts or {})
        if robots > 0 and counts is not None:
            need[ROBOT] = need.get(ROBOT, 0) + robots

        def _build_depot_body() -> None:
            grants = self._open_quota_lanes(need) if self.ctx.quota else {}
            n0 = len(self.steps)
            # 按件数要货：上游新产线另开车道（总线上的旧车道被西边的大户吃光时，补进去的一点点到不了补给站）
            self._fresh = bool(need) and self.ctx.quota
            try:
                taps = self._feeds(ins, 0)
            finally:
                self._fresh = False
            params = {"items": sorted(cargo), "rates": dict(ins), "bars": dict(bars),
                      "limits": {k: int(v) for k, v in need.items() if k != ROBOT and k in cargo},
                      "robots": robots, "belt": self.tiers["belt"], "inserter": self.tiers["inserter"],
                      "pole": self.tiers["pole"], **({"chest": chest} if chest else {}), **({"mall": True} if mall else {})}
            lay = module_layout("depot", params, self.data)
            self._finish(PlanStep(id=self._sid("depot"), kind="depot", title=title or f"太空平台补给站（{len(cargo)} 种物品"
                                  + (f"、{robots} 个物流机器人" if robots else "") + "）",
                                  rate=sum(ins.values()), params=params, inputs=ins,
                                  needs=self._lane_steps(ins, taps["keys"])), lay, taps)
            dep = self.steps[-1]
            used = self._close_quota_lanes(grants, taps)
            if used:
                dep.params["_grants"] = used
            if self.ctx.quota and need and self.can_meter:
                self._mark_quota(need, self.steps[n0:-1], dep)
            elif need and not self.can_meter:
                self.warnings.append("还没研究电路网络（组合器）：补给站物料产线不装定额放行，会按机器满速灌满车道")
            for item, r in sorted((landing or {}).items()):
                self._landing(item, r)

        self._depot_replan = _build_depot_body
        _build_depot_body()
        try:
            return self._tail("space-platform", 0.0, plan_id, 0)
        finally:
            self._depot_replan = None

    def _open_quota_lanes(self, need: dict[str, int]) -> dict[str, tuple[_Lane, int]]:
        """总线上已有的定额车道（以前为补给站建的产线）：这次要的物品放开给补给站拿（加定额，产线照旧）。"""
        out: dict[str, tuple[_Lane, int]] = {}
        if self.ctx.bus is None:
            return out
        quota = {ln.index for ln in self.ctx.bus.lanes if ln.quota}
        for item, n in need.items():
            ln = next((x for x in self.lanes.get(item, []) if x.index in quota), None)
            if ln is not None and n > 0:
                ln.spare = BIG_SPARE
                out[item] = (ln, n)
        return out

    def _close_quota_lanes(self, grants: dict[str, tuple[_Lane, int]], taps: dict[str, Any]) -> dict[str, int]:
        """补给站真接到的定额车道：{车道编号: 要加的定额}；放开的余量收回（别的计划不从定额车道拿）。"""
        used: dict[str, int] = {}
        for item, (ln, n) in grants.items():
            ref = (taps.get("from") or {}).get(item)
            if ref == {"lane": ln.index} and ln.index is not None:
                used[str(ln.index)] = n
            ln.spare = 0.0
        return used

    def _trap(self, step: PlanStep, item: str) -> int:
        try:
            return belt_trap(module_layout(step.kind, step.params, self.data), item, self.data)
        except Exception:  # noqa: BLE001 - 布局重建不了按一格算
            return LANE_TILE_ITEMS

    def _mark_quota(self, need: dict[str, int], new: list[PlanStep], depot: PlanStep) -> None:
        """为补给站新建的产物产线按件数放行。一条产线的消费者：走专用车道的是拿这条专用车道的那一个，公用车道的是
        本计划里吃这种物品的全部步骤。消费者只有补给站和别的定额产线、产物没并进总线上已有车道的，写定额
        _quota = 补给站要的件数（几条产线都送补给站时按产率分）+ 那些定额产线按配方要的件数；按产率的限速器
        留作装不上定额时的退路。补给站的箱子按件数收（DepotSpec.limits），不会多拿把同车道的定额产线饿着。
        上游产线的消费者都是定额产线（和只给它们供料的上游）的，去掉中间产物限速器：下游放够定额就停，车道回压，
        上游自然停；按名义产率限速的话上游一小时才送够一份清单（2026-11-24 实机：电炉一小时才放 1 台）。"""
        steps = new + [depot]

        def consumers(st: PlanStep) -> list[PlanStep]:
            item = st.item or ""
            key = st.params.get("_lane_key")
            if key:
                return [u for u in steps if (u.params.get("_tap_keys") or {}).get(item) == key]
            return [u for u in steps if item in u.inputs and item not in (u.params.get("_tap_keys") or {})]

        def on_bus_lane(st: PlanStep) -> bool:
            return "lane" in (st.params.get("_feed_to") or {})

        def per_unit(u: PlanStep, item: str) -> float:
            """u 每做 1 件产物要几件 item。"""
            rn = recipe_for(u.item or "", self.data)
            r = self.data.recipes.get(rn) if rn else None
            if r is None:
                return 0.0
            out = sum(p.amount for p in r.products if p.name == u.item) or 1.0
            return sum(i.amount for i in r.ingredients if i.name == item) / out

        cons = {st.id: consumers(st) for st in new if st.kind in BUS_KINDS and st.item}
        quota: dict[str, int] = {}          # 步骤编号 → 定额
        grew = True
        while grew:
            grew = False
            for item, n in need.items():
                prods = [st for st in new if st.item == item and st.id in cons and st.id not in quota
                         and not on_bus_lane(st)]
                ok = [st for st in prods if cons[st.id]
                      and all(u is depot or u.id in quota for u in cons[st.id])]
                if not ok or len(ok) < len(prods):
                    continue
                to_dep = [st for st in ok if any(u is depot for u in cons[st.id])]
                tot = sum(st.outputs.get(item) or st.rate for st in to_dep)
                left = n
                for st in ok:
                    k = 0
                    if st in to_dep:
                        share = (st.outputs.get(item) or st.rate) / tot if tot > 0 else 1 / len(to_dep)
                        k = left if st is to_dep[-1] else min(left, math.ceil(n * share))
                        left -= k
                    # 喂给别的定额产线的：加上消费者输入带末端死角能停的件数（那几件机械臂够不着）
                    k += sum(math.ceil(quota[u.id] * per_unit(u, item)) + self._trap(u, item)
                             for u in cons[st.id] if u is not depot)
                    quota[st.id] = max(1, k)
                    st.params["_quota"] = quota[st.id]
                grew = True
        if not quota:
            return
        free = set(quota)
        grew = True
        while grew:
            grew = False
            for st in new:
                if st.id in free or st.id not in cons or on_bus_lane(st):
                    continue
                us = cons[st.id]
                if us and all(u.id in free for u in us):
                    free.add(st.id)
                    grew = True
                    st.params.pop("_meter_rate", None)

    def plan_research(self, rates: dict[str, float], labs: int, tech: str | None = None, plan_id: str = "p1") -> Plan:
        """研究中心链（templates/lab_chain.py）：rates 是每种科技包要多少（件/秒），缺的包按这个产率建产线，
        总线上有余量的直接拿；白瓶只能从着陆台的车道拿。tech 给了就在计划开头排进研究队列。"""
        if not rates:
            raise PlanError("至少要一种科技包")
        bad = [p for p in rates if p not in self.data.lab_inputs]
        if bad:
            raise PlanError(f"{bad} 不是科技包")
        self._pid = plan_id
        ins = {k: v for k, v in rates.items() if v > 0}
        taps = self._feeds(ins, 0)
        packs = sorted(ins, key=lambda p: self.data.lab_inputs.index(p))
        use_biolab = len(packs) > 6 and "biolab" in self.data.sa_machines
        if use_biolab:
            params = {"labs": labs, "packs": packs, "rates": {k: round(v, 5) for k, v in ins.items()},
                      "belt": self.tiers["belt"], "inserter": self.tiers["inserter"], "pole": self.tiers["pole"],
                      "_recipes": ["biolab"]}
            lay = module_layout("sa_biolab", params, self.data)
            self._finish(PlanStep(id=self._sid("biolab"), kind="sa_biolab",
                                  title=f"生物实验室链 ×{labs}（吃 {len(packs)} 种科技包，消耗减半）" + (f"，研究 {tech}" if tech else ""),
                                  params=params, inputs=ins, needs=self._lane_steps(ins, taps["keys"])), lay, taps)
        else:
            params = {"labs": labs, "packs": packs, "rates": {k: round(v, 5) for k, v in ins.items()},
                      "belt": self.tiers["belt"], "inserter": self.tiers["inserter"], "pole": self.tiers["pole"]}
            lay = module_layout("lab_chain", params, self.data)
            self._finish(PlanStep(id=self._sid("labs"), kind="lab_chain",
                                  title=f"研究中心链 ×{labs}（吃 {len(packs)} 种科技包）" + (f"，研究 {tech}" if tech else ""),
                                  params=params, inputs=ins, needs=self._lane_steps(ins, taps["keys"])), lay, taps)
        plan = self._tail(f"research:{tech or '+'.join(packs)}", 0.0, plan_id, 0)
        if tech:
            plan.steps.insert(0, PlanStep(id=self._sid("research-target"), kind="research",
                                          title=f"排研究 {tech}", params={"techs": [tech]}))
        return plan

    def plan_nuclear(self, target_mw: float = 160.0, plan_id: str = "p1", reprocess: bool | None = None,
                     smart_fuel: bool = False) -> Plan:
        """完整核电规划（阶段 D4）：铀矿硫酸采矿 → 离心机浓缩（带 U-238 防堵缓冲箱）→ 铀燃料棒产线 →
        总线取料口 + 燃料送料带 → 总线外 40 MW（1×1）、160 MW（2×1）或 480 MW（2×2）核电站 + 自动接水口；
        已解锁乏燃料棒后处理（或显式 reprocess=True）时内置后处理离心机与防堵溢流箱，并把回收 U-238 经送料带送回总线；
        smart_fuel=True 时给每座反应堆的燃料机械臂接入 2.1 原生温度电路门控（T < 600℃ 才喂 1 根燃料棒）。"""
        if target_mw <= 0:
            raise PlanError("target_mw 要大于 0")
        self._pid = plan_id
        use_reproc = (self.tech.recipe_enabled(REPROC_RECIPE) if reprocess is None else bool(reprocess)) \
            and REPROC_RECIPE in self.data.recipes
        self._add_nuclear_chain(target_mw, reprocess=use_reproc, smart_fuel=smart_fuel)
        # 核电专项规划不再反向叠加蒸汽电站；电网原本完全没电时提醒启动离心机/采矿机需要约 1~3 MW 启动电
        saved_ok, saved_spare = self.ctx.power_ok, self.ctx.power_spare_w
        if not saved_ok:
            self.warnings.append("现有电网还没通电：铀矿采矿机、硫酸厂和离心机启动需要约 1~3 MW 电力（可先建一座小蒸汽电站或太阳能启动）")
        self.ctx.power_ok = True
        self.ctx.power_spare_w = None
        try:
            mw = 40.0 if target_mw <= 40.0 + 1e-6 else (160.0 if target_mw <= 160.0 + 1e-6 else 480.0)
            return self._tail(f"nuclear:{int(mw)}mw", mw, plan_id, 0)
        finally:
            self.ctx.power_ok = saved_ok
            self.ctx.power_spare_w = saved_spare

    def _add_nuclear_chain(self, target_mw: float, reprocess: bool = False, smart_fuel: bool = False) -> None:
        spec = nuclear_spec_for_mw(target_mw, belt=self.tiers["belt"], inserter=self.tiers["inserter"],
                                   pole=self.tiers["pole"], reprocess=reprocess, smart_fuel=smart_fuel)
        recs = [REACTOR, HEAT_PIPE, HX, TURBINE] + ([CENTRIFUGE, REPROC_RECIPE] if reprocess else [])
        extra_techs = ["circuit-network"] if (
            smart_fuel and "circuit-network" in self.tech.techs and not self.tech.researched("circuit-network")
        ) else []
        params = {**spec.model_dump(), "_recipes": recs, **({"_techs": extra_techs} if extra_techs else {})}
        lay = module_layout("nuclear", params, self.data)
        mw = float(lay.info["max_mw"])
        if target_mw > mw + 1e-6:
            self.warnings.append(f"目标 {target_mw:.1f} MW 超过单座 2×2 核电站上限（{mw:.0f} MW），先建一座，其余再调用 plan_nuclear")
        fuel_rate = float(lay.info["fuel_per_s"])
        taps = self._feeds({FUEL_CELL: fuel_rate}, 0)
        # 燃料棒首炉热机需要立刻送到反应堆：不对本计划新建的燃料棒产线装极低产率的限速器（上游离心机自然限速）
        for s in self.steps:
            if s.item == FUEL_CELL and s.kind == "module":
                s.params.pop("_meter_rate", None)
                s.params["_no_meter"] = True
        # 总线南沿放一个 2 格宽的燃料取料口，把燃料棒车道引出总线南侧
        ex_params = {"item": FUEL_CELL, "rate": fuel_rate, "belt": self.tiers["belt"], "pole": self.tiers["pole"]}
        ex_lay = module_layout("bus_export", ex_params, self.data)
        ex_sid = self._sid("export-fuel")
        ex_step = self._finish(PlanStep(id=ex_sid, kind="bus_export",
                                        title=f"总线导出 {FUEL_CELL} {fuel_rate:.3f}/s → 核电站",
                                        item=FUEL_CELL, rate=fuel_rate, params=ex_params,
                                        inputs={FUEL_CELL: fuel_rate},
                                        needs=self._lane_steps([FUEL_CELL], taps["keys"])), ex_lay, taps)
        # 总线外核电站
        n_sid = self._sid("nuclear")
        self.recipes_used |= set(recs)
        rep_tag = " + 乏燃料后处理" if reprocess else ""
        sf_tag = " + 温控省燃料" if smart_fuel else ""
        n_step = PlanStep(id=n_sid, kind="nuclear",
                          title=f"核电站 {int(mw)} MW（{spec.reactors} 反应堆 + {lay.info['heat_exchangers']} 热交换器 + {lay.info['turbines']} 汽轮机{rep_tag}{sf_tag}）",
                          rate=mw, params=params, entities=len(lay.entities), bom=_bom(lay),
                          external=[{"port": p.name, "items": list(p.items), "rate": round(p.rate, 3)}
                                    for p in lay.ports if p.kind == "in"])
        self.steps.append(n_step)
        # 用送料带路由器把总线导出的燃料棒连到核电站燃料口
        ug = self.data.underground_for(self.tiers["belt"])
        link_step = PlanStep(id=self._sid("belt-nuclear-fuel"), kind="belt_link",
                             title=f"燃料送料带 {ex_sid} → {n_sid}（{FUEL_CELL}）",
                             params={"from": ex_sid, "from_port": "out", "to": n_sid, "to_port": "fuel",
                                     "item": FUEL_CELL, "belt": self.tiers["belt"], "pole": self.tiers["pole"],
                                     "_bus": [self.tiers["belt"], ug]},
                             needs=[ex_sid, n_sid])
        self.steps.append(link_step)
        if reprocess:
            u238_r = float(lay.info.get("u238_reproc_s") or 0.0)
            if u238_r > EPS:
                in_params = {"item": U238, "rate": round(u238_r, 5), "belt": self.tiers["belt"], "pole": self.tiers["pole"]}
                in_lay = module_layout("raw_lane", in_params, self.data)
                in_sid = self._sid("reproc-u238")
                self._finish(PlanStep(id=in_sid, kind="raw_lane",
                                      title=f"后处理回收 {U238} {u238_r:.4f}/s 上总线",
                                      item=U238, rate=u238_r, params=in_params, outputs={U238: u238_r}), in_lay)
                self._add_lane(U238, u238_r, 0.0, in_sid)
                ret_step = PlanStep(id=self._sid("belt-reproc-u238"), kind="belt_link",
                                    title=f"后处理回收带 {n_sid} → {in_sid}（{U238}）",
                                    params={"from": n_sid, "from_port": "out_u238", "to": in_sid, "to_port": "in",
                                            "item": U238, "belt": self.tiers["belt"], "pole": self.tiers["pole"],
                                            "_bus": [self.tiers["belt"], ug]},
                                    needs=[n_sid, in_sid])
                self.steps.append(ret_step)

    def _landing(self, item: str, rate: float) -> None:
        params = {"item": item, "rate": rate, "belt": self.tiers["belt"], "inserter": self.tiers["inserter"],
                  "pole": self.tiers["pole"]}
        lay = module_layout("landing", params, self.data)
        sid = self._sid(f"landing-{item}")
        self._finish(PlanStep(id=sid, kind="landing", title=f"着陆台 {item} 约 {rate:g}/s（平台从轨道扔下来，上总线）",
                              item=item, rate=rate, params=params, outputs={item: rate}), lay)
        self._add_lane(item, rate, rate, sid)

    def _tail(self, product: str, rate: float, plan_id: str, labs: int) -> Plan:
        if self.ctx.mine:
            self._mine_fluid_demands()  # type: ignore[attr-defined]
        self._producers()  # type: ignore[attr-defined]
        if self.ctx.blocks:
            self._group_blocks()
        if labs:
            self._labs(product, labs)  # type: ignore[attr-defined]
        if self.ctx.mine:
            self._mining()  # type: ignore[attr-defined]
            if any(s.kind == "mining" for s in self.steps):
                self.warnings.append("采矿送料的传送带和电线杆要等实地寻路后才知道（矿区远时可达上千节），"
                                     "清单里只算了采矿机；执行后各采矿步骤的 bom 换成实际用料")
        self._fluids()  # type: ignore[attr-defined]
        if self.ctx.mine:
            if any(s.kind == "fluid" and s.title.startswith("管线送料") for s in self.steps):
                self.warnings.append("原油/水管线的管道、地下管道、电线杆要等实地寻路后才知道，清单里只算了抽油机/抽水机"
                                     "（抽油机按每井 10/s 估，实际按油井储量配）")
        if self.ctx.power_spare_w is not None:
            # 读得到现有电网：按“新线满载耗电 − 余量”配电站；余量是负的（已经超载）连旧缺口一起补
            # 满足率已经不到 0.9：余量再大也不算（power_budget 按整个地表数发电机，没接上的电站、玩家另一张电网也在里面），
            # 至少按新线全部耗电配
            load_kw = sum(s.power_kw for s in self.steps)
            spare_kw = self.ctx.power_spare_w / 1000
            if not self.ctx.power_ok:
                spare_kw = min(spare_kw, 0.0)
            if load_kw > spare_kw:
                if spare_kw < 0:
                    have = f"现有电网已经超载约 {-spare_kw / 1000:.1f} MW"
                elif not self.ctx.power_ok:
                    have = "现有电网已经缺电（满足率不到 90%）"
                else:
                    have = f"现有电网只剩约 {spare_kw / 1000:.1f} MW 余量"
                self.warnings.append(f"这条线满载耗电约 {load_kw / 1000:.1f} MW，{have}（按发电机组满载出力的 95% "
                                     f"减已有用电建筑满载耗电算），先按差额加电站")
                self._power(load_kw - spare_kw)  # type: ignore[attr-defined]
        elif not self.ctx.power_ok:
            self._power()  # type: ignore[attr-defined]
        if len(self.steps) > BIG_STEPS:
            self.warnings.insert(0, f"计划有 {len(self.steps)} 步，满载约 {sum(s.power_kw for s in self.steps) / 1000:.0f} MW，"
                                    "建造很久；不急的话降低产率")
        # 出口限速器 / 定额放行的组合器是接总线时才加的，模板里没有：清单里补上（角色模式要背包里有）
        for s in self.steps:
            if s.kind not in BUS_KINDS:
                continue
            parts = QUOTA_PARTS if s.params.get("_quota") else (
                METER_PARTS if s.params.get("_meter_rate") or (s.params.get("_to_end") and not s.params.get("_no_meter"))
                else ())
            for r in parts:
                s.bom[r] = s.bom.get(r, 0) + 1
        plan = Plan(id=plan_id, product=product, rate=rate, tiers=dict(self.tiers), steps=self.steps,
                    warnings=self.warnings)
        # 研究：所有用到的配方 + 用到的建筑 + 接总线要的分流器/地下带
        belt = self.tiers["belt"]
        bus_need = [belt, self.data.underground_for(belt), self.data.splitter_for(belt)]
        need = set(self.recipes_used)
        extra_techs: list[str] = []
        for s in self.steps:
            if s.kind in BUS_KINDS:
                s.params["_bus"] = list(bus_need) + (FLUID_BOM if s.kind in FLUID_KINDS else [])
            need |= set(s.bom) | set(s.params.get("_bus", []))
            for t in s.params.get("_techs") or []:
                if not self.tech.researched(str(t)) and str(t) not in extra_techs:
                    extra_techs.append(str(t))
        need = {n for n in need if n in self.data.recipes or n in self.tech.known}
        plan.research = self.tech.path_for_recipes(sorted(need))
        if extra_techs:
            for t in self.tech._closure(extra_techs):
                if t not in plan.research.techs:
                    plan.research.techs.append(t)
                    tobj = self.tech.techs.get(t)
                    if tobj:
                        if tobj.trigger and t not in plan.research.triggers:
                            plan.research.triggers.append(t)
                        for pk, amt in tobj.packs().items():
                            plan.research.packs[pk] = plan.research.packs.get(pk, 0.0) + amt
                        plan.research.seconds += tobj.count * tobj.seconds
        if plan.research.techs or plan.research.unknown:
            locked = {r for r in need if not self.tech.recipe_enabled(r)}
            for s in plan.steps:
                mine_r = {r for r in locked if r in s.bom or r in step_recipes(s)}
                mine_t = [str(t) for t in s.params.get("_techs") or [] if not self.tech.researched(str(t))]
                if mine_r or mine_t:
                    techs_s = list(self.tech.path_for_recipes(sorted(mine_r)).techs) if mine_r else []
                    for t in self.tech._closure(mine_t):
                        if t not in techs_s:
                            techs_s.append(t)
                    s.research = techs_s
                    s.status = "waiting_research"
            if plan.research.techs:
                plan.steps.insert(0, PlanStep(id="research", kind="research", title=f"研究 {' → '.join(plan.research.techs)}",
                                              params={"techs": plan.research.techs}))
            if plan.research.unknown:
                plan.warnings.append(f"这些配方没有科技能解锁：{plan.research.unknown}")
        plan.upgrades = self.tech.upgrade_suggestions(self.data)
        for s in plan.steps:
            for k, v in s.bom.items():
                plan.bom[k] = plan.bom.get(k, 0) + v
            plan.power_kw += s.power_kw if s.kind not in POWER_GEN_KINDS else 0.0
        plan.bom = dict(sorted(plan.bom.items()))
        return plan
