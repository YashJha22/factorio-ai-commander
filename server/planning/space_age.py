"""Space Age 特种产线（铸造厂/电磁厂/生物室/低温厂/农业塔/废料回收/驯化虫巢）与多轮流体生产方解析。"""

from __future__ import annotations

import math
from typing import Any

from server.rules.gamedata import BEACON
from server.rules.surface_ctx import planet_profile
from server.geometry.templates.refinery import (ADV, BASIC, COAL_LIQ, HEAVY_CRACK, LIGHT_CRACK, LUBE, SINK_RECIPE, RefineryError,
                                       refinery_sizes)
from server.geometry.templates.sa_agriculture import ag_tower_rate
from server.geometry.templates.sa_machines import BIOCHAMBER, CRYO, EMP, FOUNDRY, SAMachineError
from server.geometry.templates.sa_recycler import SCRAP_OUTPUTS, SCRAP_YIELDS, recycle_yields

from server.planning.models import (
    ACID,
    BUS_KINDS,
    EPS,
    FULGORA_SCRAP_ITEMS,
    GAS,
    HEAVY,
    LIGHT,
    LUBRICANT,
    MAX_STEPS,
    PlanError,
    PlanStep,
    module_layout,
)


class _SpaceAgeMixin:
    # ---- Space Age 特种产线（铸造厂 / 电磁厂 / 生物室 / 低温厂 / 农业塔 / 废料回收 / 驯化虫巢） ----

    def _sa_machine(self, kind: str, machine: str, item: str, rn: str, rate: float, depth: int,
                    whole: bool = False, fluid_out: bool = False) -> str:
        r = self.data.recipes[rn]
        m_obj = self.data.machine_of(machine)
        spd = m_obj.speed if m_obj is not None else 2.0
        fmods = self.data.pick_modules(machine, rn, self.ctx.modules, self.module_items)
        use_b = bool(self.beacons and self.beacon_modules and self.data.can_beacon(machine) and kind in ("sa_foundry", "sa_emp", "sa_cryo"))
        bmods = list(self.beacon_modules) if use_b else []
        ef = self.data.effect(fmods or None, machine, rn, beacon_modules=bmods if use_b else None, beacons=1 if use_b else 0)
        net_out = r.net(ef.productivity).get(item, 0.0)
        gross_out = sum(p.amount for p in r.products if p.name == item) * ef.out_mult
        per_craft = net_out if net_out > EPS else max(gross_out, 1e-6)
        per_machine = spd * ef.speed_mult / max(r.time, 1e-6) * per_craft
        n = max(1, min(32, math.ceil(rate / max(per_machine, 1e-9) - EPS)))
        # 按实际所需产率配料（由全计划共享合并统一汇总多消费者需求，避免 1 台机器按满速放大 5~15× 拖爆上游流体/矿量）
        build_rate = rate
        aquilo_heat = planet_profile(self.ctx.surface).requires_heat
        sa_pole = self.tiers["pole"]
        if sa_pole == "small-electric-pole" and "medium-electric-pole" in self.data.poles and (
            aquilo_heat or "medium-electric-pole" in self.ctx.tech.enabled
        ):
            sa_pole = "medium-electric-pole"
        extra_recs = ([BEACON] + sorted(set(bmods))) if use_b else []
        base_params: dict[str, Any] = {
            "recipe": rn,
            "machines": n,
            "rate": build_rate,
            "belt": self.tiers["belt"],
            "inserter": self.tiers["inserter"],
            "pole": sa_pole,
            "aquilo_heat": aquilo_heat,
            "_recipes": sorted({rn, machine, *fmods, *extra_recs, *([sa_pole] if sa_pole != self.tiers["pole"] else [])}),
            **({"modules": fmods} if fmods else {}),
        }
        if kind != "sa_chem_fluid":
            base_params["long_inserter"] = self.tiers["long_inserter"]
            base_params["inserter_stack"] = self.ctx.inserter_stack
            if use_b:
                base_params["beacons"] = True
                base_params["beacon_modules"] = bmods
        if kind == "sa_biochamber":
            base_params["target"] = item
            base_params["egg_burner"] = item in ("pentapod-egg", "agricultural-science-pack")
        try:
            lay = module_layout(kind, base_params, self.data)
        except SAMachineError as ex:
            raise PlanError(f"{item} 无法用 {machine} 模板生产：{ex}") from ex
        out = float(lay.info.get("rate") or rate)
        if not whole and not fluid_out and (k := self._chunks(lay, rate, out)) > 1:
            self._split(f"{machine} {item}", k, rate)
            sids = [self._sa_machine(kind, machine, item, rn, rate / k, depth, whole=True, fluid_out=False) for _ in range(k)]
            return sids[0]
        # 收集非外部固体输入（过滤自催化种子与营养物闭环，避免 bioflux <-> nutrients 无限递归）
        ins: dict[str, float] = {}
        bio_nut_loop = {"nutrients", "bioflux", "yumako-mash", "jelly", "yumako-seed", "jellynut-seed", "spoilage"}
        for p in lay.ports:
            if p.kind != "in" or p.external:
                continue
            it = p.items[0]
            if self.data.is_fluid(it):
                continue
            if it == item or it in self._stack:
                self.warnings.append(f"{item} 产线的 {it} 口为催化/自供启动口，本地回流补给")
                continue
            if kind == "sa_biochamber" and p.name == "in_nutrients" and (item in bio_nut_loop or "nutrients" in self._stack):
                self.warnings.append(f"{item} 生物室营养物由本地营养物环路自给（外部启动口）")
                continue
            ins[it] = ins.get(it, 0.0) + p.rate
        taps = self._feeds(ins, depth)
        self.recipes_used |= {rn, machine, *fmods, *extra_recs}
        sid = self._sid(f"{kind[3:]}-{item}")
        title_map = {"sa_foundry": "铸造厂", "sa_emp": "电磁厂", "sa_biochamber": "生物室",
                     "sa_cryo": "低温厂", "sa_chem_fluid": "制液化工厂"}
        self._finish(
            PlanStep(
                id=sid, kind=kind,  # type: ignore[arg-type]
                title=f"{title_map.get(kind, machine)} {item} {out:.2f}/s（{n} 台 {machine}）",
                item=item, rate=out, params=base_params, inputs=ins, outputs={item: out},
                needs=self._lane_steps(ins, taps["keys"]),
            ),
            lay,
            taps,
        )
        raw_fl = self._raw_fluids()
        for p in lay.ports:
            if p.kind == "in" and p.external and self.data.is_fluid(p.items[0]) and p.items[0] not in raw_fl:
                self.fluid_ports.append({"step": sid, "port": p.name, "fluid": p.items[0], "rate": p.rate,
                                         "producer": None})
        if not fluid_out:
            self._add_lane(item, out, rate, sid)
        return sid

    def _ag_farm(self, crop: str, rate: float, depth: int) -> None:
        towers = max(1, min(16, math.ceil(rate / max(ag_tower_rate(crop), 1e-6) - EPS)))
        pole = "big-electric-pole" if "big-electric-pole" in self.data.poles else self.tiers["pole"]
        params = {
            "crop": crop, "towers": towers, "belt": self.tiers["belt"],
            "inserter": self.tiers["inserter"], "pole": pole,
            "aquilo_heat": planet_profile(self.ctx.surface).requires_heat,
            "_recipes": ["agricultural-tower"],
        }
        lay = module_layout("sa_ag_farm", params, self.data)
        out = float(lay.info.get("rate") or rate)
        self.recipes_used.add("agricultural-tower")
        sid = self._sid(f"ag-{crop}")
        self.warnings.append(f"农业塔 {crop} 种子口为闭环回喂启动口（加工果实产出的种子送回种植）")
        self._finish(
            PlanStep(
                id=sid, kind="sa_ag_farm", title=f"农业塔种植 {crop} {out:.2f}/s（{towers} 座农业塔）",
                item=crop, rate=out, params=params, inputs={}, outputs={crop: out},
            ),
            lay,
        )
        self._add_lane(crop, out, rate, sid)

    def _scrap_recycler(self, item: str, rate: float, depth: int) -> None:
        if self._planet() == "fulgora":
            self._scrap_demands[item] = self._scrap_demands.get(item, 0.0) + rate
            if self._scrap_hub_plan is not None and not self._scrap_hub_built:
                self._scrap_hub_built = True
                self._build_scrap_hub(self._scrap_hub_plan, item, rate, depth)
                return
        yld = SCRAP_YIELDS.get(item, 0.01)
        scrap_need = rate / max(yld, 1e-6)
        n_rec = max(1, min(48, math.ceil(scrap_need / 2.5 - EPS)))
        in_rate = math.ceil(max(scrap_need, 0.01) * 1e6) / 1e6
        params = {
            "recyclers": n_rec, "input_item": "scrap", "in_rate": in_rate, "outputs": [item],
            "belt": self.tiers["belt"], "inserter": self.tiers["inserter"], "pole": self.tiers["pole"],
            "aquilo_heat": planet_profile(self.ctx.surface).requires_heat,
            "_recipes": ["recycler"],
        }
        lay = module_layout("sa_scrap_recycler", params, self.data)
        scrap_in = float(lay.info.get("input_rate", in_rate))
        out = max(rate, float((lay.info.get("output_rates") or {}).get(item, scrap_in * yld)))
        taps = self._feeds({"scrap": scrap_in}, depth)
        self.recipes_used.add("recycler")
        sid = self._sid(f"scrap-{item}")
        step = self._finish(
            PlanStep(
                id=sid, kind="sa_scrap_recycler",
                title=f"废料回收分拣 {item} {out:.3f}/s（{n_rec} 台回收机 + 防堵销毁回路）",
                item=item, rate=out, params=params, inputs={"scrap": scrap_in}, outputs={item: out},
                needs=self._lane_steps(["scrap"], taps["keys"]),
            ),
            lay,
            taps,
        )
        self._caps.pop(step.id, None)
        self._add_lane(item, out, rate, sid)

    def _build_scrap_hub(self, hub_demands: dict[str, float], trigger_item: str, trigger_rate: float, depth: int) -> None:
        """Fulgora 统一多产物废料分拣枢纽：一次按 max(need_i / yield_i) 配齐回收机并把全部所需产物送上总线。"""
        demands = dict(hub_demands)
        if trigger_item not in demands:
            demands[trigger_item] = trigger_rate
        outputs = sorted(demands, key=lambda it: SCRAP_OUTPUTS.index(it) if it in SCRAP_OUTPUTS else 99)
        scrap_need = max(need / max(SCRAP_YIELDS.get(it, 0.01), 1e-6) for it, need in demands.items())
        n_total = max(1, math.ceil(scrap_need / 2.5 - EPS))
        belt_cap = self._cap()
        # 双排紧凑回收机同时受两路进料带（2*belt_cap）与单一 x=3 上行收集带（sum(SCRAP_YIELDS)≈0.61/scrap）上限约束
        max_by_in = int(belt_cap / 2.5) * 2
        max_by_out = max(1, int(belt_cap / (2.5 * sum(SCRAP_YIELDS.values()))))
        max_per = max(4, min(48, max_by_in, max_by_out))
        chunks = max(1, math.ceil(n_total / max_per))
        if chunks > 1:
            self._split("Fulgora 废料分拣枢纽", chunks, scrap_need)
        trigger_lane = None
        for ci in range(chunks):
            n_rec = max(1, math.ceil(n_total / chunks))
            chunk_in = math.ceil((scrap_need / chunks) * 1e6) / 1e6
            params = {
                "recyclers": n_rec,
                "input_item": "scrap",
                "in_rate": chunk_in,
                "outputs": list(outputs),
                "belt": self.tiers["belt"],
                "inserter": self.tiers["inserter"],
                "pole": self.tiers["pole"],
                "aquilo_heat": planet_profile(self.ctx.surface).requires_heat,
                "_recipes": ["recycler"],
            }
            lay = module_layout("sa_scrap_recycler", params, self.data)
            scrap_in = float(lay.info.get("input_rate", chunk_in))
            out_rates = {it: float((lay.info.get("output_rates") or {}).get(it, scrap_in * SCRAP_YIELDS.get(it, 0.01)))
                         for it in outputs}
            taps = self._feeds({"scrap": scrap_in}, depth)
            self.recipes_used.add("recycler")
            sid = self._sid("scrap-hub" if chunks == 1 else f"scrap-hub{ci + 1}")
            step = self._finish(
                PlanStep(
                    id=sid,
                    kind="sa_scrap_recycler",
                    title=f"Fulgora 统一废料分拣枢纽（{n_rec} 台回收机，吃 {scrap_in:.1f} scrap/s → {len(outputs)} 路输出 + 防堵销毁）",
                    item=trigger_item,
                    rate=out_rates.get(trigger_item, trigger_rate),
                    params=params,
                    inputs={"scrap": scrap_in},
                    outputs=out_rates,
                    needs=self._lane_steps(["scrap"], taps["keys"]),
                ),
                lay,
                taps,
            )
            self._caps.pop(step.id, None)
            for out_it in outputs:
                used_r = (trigger_rate if ci == chunks - 1 else 0.0) if out_it == trigger_item else 0.0
                self._add_lane(out_it, out_rates[out_it], used_r, sid)
                if out_it == trigger_item:
                    trigger_lane = self._last_add.get(trigger_item)
        if trigger_lane is not None:
            self._last_add[trigger_item] = trigger_lane

    def _secondary_recycler(self, item: str, src_item: str, rate: float, depth: int) -> None:
        """Fulgora 二次回收拆解（如齿轮→铁板、轻质结构→铜板+塑料、处理器→绿板）：同源产物自动合并为单一紧凑单元。"""
        dmap = self._sec_demands.setdefault(src_item, {})
        dmap[item] = dmap.get(item, 0.0) + rate
        if src_item in self._sec_plan and src_item not in self._sec_built:
            self._sec_built.add(src_item)
            out_demands = dict(self._sec_plan[src_item])
            out_demands.setdefault(item, rate)
        else:
            out_demands = {item: rate}
        in_per_rec, yields = recycle_yields(src_item)
        outputs = sorted(out_demands)
        in_need = max(need / max(yields.get(it, 0.01), 1e-6) for it, need in out_demands.items())
        n_total = max(1, math.ceil(in_need / max(in_per_rec, 1e-6) - EPS))
        belt_cap = self._cap()
        out_per_rec = in_per_rec * sum(yields.values())
        max_by_in = max(1, int(belt_cap / max(in_per_rec, 1e-6)) * 2)
        max_by_out = max(1, int(belt_cap / max(out_per_rec, 1e-6)))
        max_per = max(1, min(32, max_by_in, max_by_out))
        chunks = max(1, math.ceil(n_total / max_per))
        if chunks > 1:
            self._split(f"二次回收 {src_item}", chunks, in_need)
        is_pure = len(yields) == 1 and set(outputs) == set(yields)
        void_n = 0 if is_pure else 2
        trigger_lane = None
        for ci in range(chunks):
            n_rec = max(1, math.ceil(n_total / chunks))
            in_rate = math.ceil(max(in_need / chunks, 1e-4) * 1e6) / 1e6
            params = {
                "recyclers": n_rec,
                "input_item": src_item,
                "in_rate": in_rate,
                "outputs": outputs,
                "void_recyclers": void_n,
                "belt": self.tiers["belt"],
                "inserter": self.tiers["inserter"],
                "pole": self.tiers["pole"],
                "aquilo_heat": planet_profile(self.ctx.surface).requires_heat,
                "_recipes": ["recycler"],
            }
            lay = module_layout("sa_scrap_recycler", params, self.data)
            actual_in = float(lay.info.get("input_rate", in_rate))
            out_rates = {it: max(out_demands.get(it, 0.0) / chunks, float((lay.info.get("output_rates") or {}).get(it, actual_in * yields.get(it, 0.01))))
                         for it in outputs}
            taps = self._feeds({src_item: actual_in}, depth)
            self.recipes_used.add("recycler")
            base_name = f"recycle-{src_item}" if len(outputs) > 1 else f"recycle-{item}"
            sid = self._sid(base_name if chunks == 1 else f"{base_name}-{ci + 1}")
            out_desc = " + ".join(f"{it} {out_rates[it]:.2f}/s" for it in outputs)
            step = self._finish(
                PlanStep(
                    id=sid,
                    kind="sa_scrap_recycler",
                    title=f"二次回收 {src_item} → {out_desc}（{n_rec} 台回收机）",
                    item=item,
                    rate=out_rates[item],
                    params=params,
                    inputs={src_item: actual_in},
                    outputs=out_rates,
                    needs=self._lane_steps([src_item], taps["keys"]),
                ),
                lay,
                taps,
            )
            self._caps.pop(step.id, None)
            for out_it in outputs:
                used_r = (rate if ci == chunks - 1 else 0.0) if out_it == item else 0.0
                self._add_lane(out_it, out_rates[out_it], used_r, sid)
                if out_it == item:
                    trigger_lane = self._last_add.get(item)
        if trigger_lane is not None:
            self._last_add[item] = trigger_lane

    def _sa_captive_spawner(self, rate: float, depth: int) -> None:
        count = max(1, min(16, math.ceil(rate / (5.0 / 30.0) - EPS)))
        params = {
            "count": count, "belt": self.tiers["belt"], "inserter": self.tiers["inserter"],
            "pole": self.tiers["pole"], "turrets_per_spawner": 2, "egg_burner": True,
            "_recipes": ["captive-biter-spawner", "laser-turret", "heating-tower"],
        }
        lay = module_layout("sa_captive_spawner", params, self.data)
        out = float(lay.info.get("egg_rate") or rate)
        bio_in = float(lay.info.get("bioflux_rate") or count * 0.02)
        taps = self._feeds({"bioflux": bio_in}, depth)
        self.recipes_used |= {"captive-biter-spawner", "laser-turret", "heating-tower"}
        sid = self._sid("biter-egg")
        self._finish(
            PlanStep(
                id=sid, kind="sa_captive_spawner",
                title=f"驯化虫巢阵列 biter-egg {out:.2f}/s（{count} 座 + 激光卫队 + 溢流焚烧）",
                item="biter-egg", rate=out, params=params, inputs={"bioflux": bio_in},
                outputs={"biter-egg": out}, needs=self._lane_steps(["bioflux"], taps["keys"]),
            ),
            lay,
            taps,
        )
        self._add_lane("biter-egg", out, rate, sid)

    def _from_spare(self, fluid: str) -> float:
        """本计划还要新产多少 fluid：一个口整口接已建管网（一个口只接一根管子，不拆）。"""
        short = 0.0
        for e in self.fluid_ports:
            if e["fluid"] != fluid or e.get("_seen"):
                continue
            e["_seen"] = True
            if self.fluid_spare.get(fluid, 0.0) >= e["rate"] - EPS:
                self.fluid_spare[fluid] -= e["rate"]
                e["producer"] = None
            else:
                e["producer"] = "?"
                short += e["rate"]
        return short

    def _produce_sa_fluid(self, fl: str, rate: float) -> str:
        """为 Space Age 流体选择对应生产模板并返回生产方步骤 ID。"""
        rn = self._recipe_for(fl)
        if rn is None:
            raise PlanError(f"{fl} 流体没有可用生产配方")
        r = self.data.recipes[rn]
        cset = set(r.categories)
        if "metallurgy" in cset and FOUNDRY in self.data.sa_machines:
            return self._sa_machine("sa_foundry", FOUNDRY, fl, rn, rate, 1, fluid_out=True)
        if "electromagnetics" in cset and EMP in self.data.sa_machines:
            return self._sa_machine("sa_emp", EMP, fl, rn, rate, 1, fluid_out=True)
        if "organic" in cset and BIOCHAMBER in self.data.sa_machines and (
            self._planet() == "gleba" or "chemistry" not in cset
        ):
            return self._sa_machine("sa_biochamber", BIOCHAMBER, fl, rn, rate, 1, fluid_out=True)
        if "cryogenics" in cset and CRYO in self.data.sa_machines and (
            "chemistry" not in cset or len(r.products) > 1 or self._planet() == "aquilo"
        ):
            return self._sa_machine("sa_cryo", CRYO, fl, rn, rate, 1, fluid_out=True)
        # 化工厂产流体：含流体原料的走 fluidmod，纯固体→流体（如 ice-melting）走 sa_chem_fluid
        has_fl_in = any(a.type == "fluid" for a in r.ingredients)
        if "chemistry" in cset and has_fl_in and len(r.products) == 1:
            return self._fluidmod(fl, rn, rate, 1)  # type: ignore[attr-defined]
        if "chemistry" in cset and not has_fl_in and len(r.products) == 1:
            return self._sa_machine("sa_chem_fluid", "chemical-plant", fl, rn, rate, 1, fluid_out=True)
        if CRYO in self.data.sa_machines and "cryogenics" in cset:
            return self._sa_machine("sa_cryo", CRYO, fl, rn, rate, 1, fluid_out=True)
        raise PlanError(f"{fl}（配方 {rn}）没有匹配的流体生产模板")

    def _producers(self) -> None:
        """递归完以后按全计划的流体需求多轮配生产方，并在需要时合并重复共享基础中间品与 Fulgora 统一废料枢纽。"""
        self._run_producers_body()
        self._consolidate_if_needed()

    def _run_producers_body(self) -> None:
        """先解析全部 Space Age 衍生流体（含 Fulgora 重油海直接裂解与冰融水），再配硫酸，最后在需要时配炼油块。"""
        if not self.fluid_ports:
            return
        raw_fl = self._raw_fluids()
        oil_set = {GAS, LIGHT, LUBRICANT, HEAVY}
        fulgora_oil = self._planet() == "fulgora" and HEAVY in raw_fl
        allow_oil_sa = {LUBRICANT} if self._planet() == "gleba" else ({GAS, LIGHT, LUBRICANT} if fulgora_oil else set())
        # 依赖顺序：下游流体先展开，触发其上游流体需求（如 gas->light->heavy+water; fluoroketone-cold->hot->ammonia; electrolyte->holmium-solution->water）
        sa_priority = [
            "fluoroketone-cold", "fluoroketone-hot", "electrolyte", "holmium-solution",
            "molten-iron", "molten-copper", "ammonia", "thruster-fuel", "thruster-oxidizer",
            GAS, LIGHT, LUBRICANT, "steam", "water",
        ]
        for _ in range(10):
            progressed = False
            pending = [e["fluid"] for e in self.fluid_ports if not e.get("_seen")]
            if not pending:
                break
            ordered = [
                f for f in sa_priority
                if f in pending and f not in raw_fl and (f not in oil_set or f in allow_oil_sa)
            ]
            # 其他未知非炼油/非硫酸流体
            for f in pending:
                if f in raw_fl or f in ordered or f == ACID:
                    continue
                if f in oil_set and f not in allow_oil_sa:
                    continue
                ordered.append(f)
            for fl in ordered:
                short = self._from_spare(fl)
                if short <= EPS:
                    continue
                sid = self._produce_sa_fluid(fl, short)
                for e in self.fluid_ports:
                    if e["fluid"] == fl and e["producer"] == "?":
                        e["producer"] = sid
                progressed = True
            if ACID in pending and ACID not in raw_fl:
                acid = self._from_spare(ACID)
                if acid > EPS:
                    sid = self._fluidmod(ACID, ACID, acid, 1)  # type: ignore[attr-defined]
                    for e in self.fluid_ports:
                        if e["fluid"] == ACID and e["producer"] == "?":
                            e["producer"] = sid
                    progressed = True
            if not progressed:
                break

        dem = {f: self._from_spare(f) for f in (GAS, LIGHT, LUBRICANT, HEAVY) if f not in raw_fl}
        bad = sorted({e["fluid"] for e in self.fluid_ports if e["fluid"] not in raw_fl and e["producer"] is None and not e.get("_seen")})
        if bad:
            raise PlanError(f"{bad} 没有生产方模板")
        dem = {f: v for f, v in dem.items() if v > EPS}
        if not dem:
            return
        coal = self.ctx.oil_source == "coal"
        advanced = coal or self.tech.recipe_enabled(ADV) or LIGHT in dem or LUBRICANT in dem or HEAVY in dem
        main_rec = COAL_LIQ if coal else (ADV if advanced else BASIC)
        rmods = self.data.pick_modules("oil-refinery", main_rec, self.ctx.modules, self.module_items)
        try:
            spec, warns = refinery_sizes(dem, self.data, advanced=advanced,
                                         sink=self.ctx.gas_sink and self.tech.recipe_enabled(SINK_RECIPE),
                                         grid=self.ctx.grid, coal=coal, modules=rmods)
        except RefineryError as ex:
            raise PlanError(str(ex)) from ex
        recs = sorted({spec.recipe, *rmods} | {r for r, n in ((HEAVY_CRACK, spec.heavy_crackers),
                                                              (LIGHT_CRACK, spec.light_crackers),
                                                              (LUBE, spec.lube_plants),
                                                              (SINK_RECIPE, spec.sink_engines)) if n})
        params = {**spec.model_dump(), "pole": self.tiers["pole"], "inserter": self.tiers["inserter"],
                  "belt": self.tiers["belt"], "_recipes": recs}
        lay = module_layout("refinery", params, self.data)
        lay.warnings.extend(warns)
        self.recipes_used |= set(recs)
        sid = self._sid("refinery")
        ex = "、".join(f"{k} {v:.1f}/s" for k, v in spec.exports.items())
        kind_tag = "煤液化炼油块" if coal else "炼油块"
        parts = [f"{spec.refineries} 炼油厂"] + [f"{n} {w}" for n, w in ((spec.heavy_crackers, "重油裂解"),
                                                                       (spec.light_crackers, "轻油裂解"),
                                                                       (spec.lube_plants, "润滑油"),
                                                                       (spec.steam_boilers, "蒸汽锅炉"),
                                                                       (spec.sink_engines, "余气发电")) if n]
        self._finish(PlanStep(id=sid, kind="refinery", title=f"{kind_tag} {ex}（{' + '.join(parts)}）", params=params,
                              outputs=dict(spec.exports)), lay)
        for e in self.fluid_ports:
            if e["producer"] == "?":
                e["producer"] = sid

    def _consolidate_if_needed(self) -> None:
        """若本轮规划出现了重复的共享基础中间品或 Fulgora 零散废料回收，汇总全计划总需求后重排一轮，
        把多份同类共享产线合并为单一按需规模产线（以及 Fulgora 单一多输出废料分拣枢纽 + 同源二次回收单元）。"""
        if self._consolidating or self._consolidated or (self._root_ensure is None and self._depot_replan is None):
            return
        cap = self._cap()

        def _actual_new_used(it: str) -> float:
            """本轮在新建公用车道 + 已有公用车道补量上实际被消费掉的精确速率（消除整台机器取整误差）。"""
            used = sum(max(0.0, ln.supply - ln.spare) for ln in self.lanes.get(it, []) if ln.index is None and not ln.key)
            if self.ctx.bus is not None:
                orig_sup = {ln.index: ln.supply for ln in self.ctx.bus.lanes if ln.item == it and not ln.key}
                for ln in self.lanes.get(it, []):
                    if ln.index is not None and not ln.key:
                        added = ln.supply - orig_sup.get(ln.index, ln.supply)
                        if added > EPS:
                            used += max(0.0, added - ln.spare)
            return max(self._shared_new_demand.get(it, 0.0), used)

        def _collect_plan() -> tuple[dict[str, float] | None, dict[str, dict[str, float]], dict[str, float]]:
            scrap_plan: dict[str, float] | None = None
            scrap_steps = sum(
                1 for s in self.steps
                if s.kind == "sa_scrap_recycler" and s.params.get("input_item", "scrap") == "scrap"
            )
            if self._planet() == "fulgora" and self._scrap_demands and (len(self._scrap_demands) > 1 or scrap_steps > 1):
                scrap_plan = dict(self._scrap_demands)

            sec_plan: dict[str, dict[str, float]] = {}
            sec_items: set[str] = set()
            for src, dmap in self._sec_demands.items():
                src_steps = sum(
                    1 for s in self.steps
                    if s.kind == "sa_scrap_recycler" and s.params.get("input_item") == src
                )
                if len(dmap) > 1 or src_steps > 1:
                    sec_plan[src] = dict(dmap)
                    sec_items |= set(dmap)

            hints: dict[str, float] = {}
            skip = (set(scrap_plan or ()) | sec_items) if self._planet() == "fulgora" else set()
            for it, cnt in self._shared_new_count.items():
                if it in skip or cnt <= 1:
                    continue
                tot = _actual_new_used(it)
                if tot <= EPS:
                    continue
                if tot <= cap + EPS or cnt > math.ceil(tot / cap - 1e-6):
                    hints[it] = tot
            return scrap_plan, sec_plan, hints

        scrap_plan, sec_plan, hints = _collect_plan()
        if not (scrap_plan or sec_plan or hints):
            self._consolidated = True
            if len(self.steps) > MAX_STEPS:
                raise PlanError(f"规划超过 {MAX_STEPS} 步，目标产率太高，降低产率或分几次规划")
            return

        self._consolidating = True
        try:
            for _ in range(2):
                self._scrap_hub_plan = dict(scrap_plan) if scrap_plan else None
                self._sec_plan = {src: dict(d) for src, d in sec_plan.items()}
                self._demand_hints = dict(hints)
                self._reset_for_replan()
                if self._depot_replan is not None:
                    self._depot_replan()
                else:
                    assert self._root_ensure is not None
                    root_item, root_rate = self._root_ensure
                    self.ensure(root_item, root_rate, depth=0, final=True)
                    # 恢复 plan() 对最终产物设置的 _to_end / _meter_rate / _no_meter
                    fin = [s for s in self.steps if s.item == root_item and s.kind in BUS_KINDS]
                    tot_fin = sum(s.outputs.get(root_item) or s.rate for s in fin)
                    for s in fin:
                        s.params["_to_end"] = True
                        if not self.can_meter:
                            s.params["_no_meter"] = True
                            continue
                        if tot_fin > 0:
                            s.params["_meter_rate"] = root_rate * (s.outputs.get(root_item) or s.rate) / tot_fin
                    if fin and not self.can_meter:
                        self.warnings.append("还没研究电路网络（组合器）：最终产物出口不装限速器，下游一直拿走时整条链按机器满速跑")
                if self.ctx.mine:
                    self._mine_fluid_demands()  # type: ignore[attr-defined]
                self._run_producers_body()

                # 检查是否完全收敛（无漏网重复共享项、无额外废料枢纽溢出）
                changed = False
                if self._planet() == "fulgora" and self._scrap_demands:
                    base_sp = dict(scrap_plan or {})
                    # 若某项因枢纽余量略差又新开了回收机，累加缺口进枢纽计划
                    scrap_steps = [
                        s for s in self.steps
                        if s.kind == "sa_scrap_recycler" and s.params.get("input_item", "scrap") == "scrap"
                    ]
                    if len(scrap_steps) > 1:
                        for it, v in self._scrap_demands.items():
                            if it not in base_sp:
                                base_sp[it] = v
                                changed = True
                            elif v > base_sp[it] + EPS:
                                base_sp[it] = v
                                changed = True
                        # 也有可能单次枢纽余量不足引发了第 2 座回收机，把各步骤同物品产出求和保证一次够用
                        if not changed:
                            for s in scrap_steps[1:]:
                                if s.item:
                                    base_sp[s.item] = base_sp.get(s.item, 0.0) + s.rate
                                    changed = True
                        scrap_plan = base_sp
                for src, dmap in self._sec_demands.items():
                    src_steps = [
                        s for s in self.steps
                        if s.kind == "sa_scrap_recycler" and s.params.get("input_item") == src
                    ]
                    if len(src_steps) > 1:
                        cur = sec_plan.setdefault(src, {})
                        sec_changed = False
                        for it, v in dmap.items():
                            if v > cur.get(it, 0.0) + EPS:
                                cur[it] = v
                                sec_changed = True
                        if not sec_changed:
                            for s in src_steps[1:]:
                                for it, out_v in (s.outputs or {}).items():
                                    cur[it] = cur.get(it, 0.0) + max(out_v, 1e-4)
                                    sec_changed = True
                        if sec_changed:
                            changed = True
                skip = (set(scrap_plan or ()) | {it for d in sec_plan.values() for it in d}) if self._planet() == "fulgora" else set()
                for it, cnt in self._shared_new_count.items():
                    if it in skip or cnt <= 1:
                        continue
                    tot = _actual_new_used(it)
                    if (tot <= cap + EPS or cnt > math.ceil(tot / cap - 1e-6)) and tot > hints.get(it, 0.0) + EPS:
                        hints[it] = tot
                        changed = True
                if not changed:
                    break
        finally:
            self._consolidating = False
            self._consolidated = True
            self._demand_hints.clear()
            self._scrap_hub_plan = None
            self._sec_plan.clear()
        if len(self.steps) > MAX_STEPS:
            raise PlanError(f"规划超过 {MAX_STEPS} 步，目标产率太高，降低产率或分几次规划")
