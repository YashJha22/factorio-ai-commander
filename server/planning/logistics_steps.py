"""电力、采矿送料与流体管线步骤规划（含原版蒸汽/太阳能/核电与 Space Age 四大行星电站）。"""

from __future__ import annotations

import math

from server.rules.surface_ctx import planet_profile
from server.geometry.templates.fluids import PUMPJACK_KW
from server.geometry.templates.mining import DRILL_KW, drill_rate, drills_for
from server.geometry.templates.nuclear import HEAT_PIPE, HX, TURBINE
from server.geometry.templates.sa_machines import CRYO
from server.geometry.templates.sa_mining import BIG_DRILL, BIG_DRILL_KW, big_drill_rate, big_drills_for
from server.geometry.templates.solar import solar_spec_for_kw
from server.geometry.templates.utilities import boilers_for_mw, steam_ratio

from server.planning.models import (
    EPS,
    FLUID_BOM,
    FLUID_KINDS,
    FUEL,
    HEAVY,
    PUMPJACK_FLUIDS,
    PlanStep,
    _bom,
    module_layout,
)


class _LogisticsMixin:
    def _power(self, short_kw: float | None = None) -> None:
        """电站步骤：按整条线耗电或给定缺口 ×1.2 配电站。支持 steam / solar / nuclear 及 Space Age 四大行星专属电站。"""
        kw = (sum(s.power_kw for s in self.steps) if short_kw is None else short_kw) * 1.2
        src = self.ctx.power_source
        if src == "auto":
            order = planet_profile(self.ctx.surface).power_order
            src = order[0] if order else "steam"
        if src == "solar":
            self._solar(max(1800.0, kw))
            return
        if src == "nuclear":
            self._add_nuclear_chain(max(40.0, kw / 1000))  # type: ignore[attr-defined]
            if self.ctx.mine:
                self._mine_fluid_demands()
            self._producers()  # type: ignore[attr-defined]
            if self.ctx.mine:
                self._mining()
            self._fluids()
            return
        if src in ("acid-neutralisation", "acid-neutralization", "vulcanus_acid"):
            mw = max(11.6, kw / 1000.0)
            acid_rec = "acid-neutralisation" if "acid-neutralisation" in self.data.recipes else "acid-neutralization"
            params = {"target_mw": mw, "belt": self.tiers["belt"], "inserter": self.tiers["inserter"],
                      "long_inserter": self.tiers["long_inserter"], "pole": self.tiers["pole"],
                      "_recipes": [acid_rec, TURBINE]}
            lay = module_layout("vulcanus_acid_power", params, self.data)
            self.recipes_used |= {acid_rec, TURBINE}
            step = PlanStep(id=self._sid("vulcanus-power"), kind="vulcanus_acid_power",
                            title=f"Vulcanus 硫酸中和发电（{lay.info['acid_steam_plants']} 化工厂 + {lay.info['turbines']} 汽轮机，约 {lay.info['max_mw']} MW）",
                            rate=float(lay.info["max_mw"]), params=params, entities=len(lay.entities), bom=_bom(lay),
                            external=[{"port": p.name, "items": list(p.items), "rate": round(p.rate, 3)}
                                      for p in lay.ports if p.kind == "in"])
            self.steps.insert(0, step)
            return
        if src in ("heating-tower", "heating_tower"):
            mw = max(40.0, kw / 1000.0)
            aq = planet_profile(self.ctx.surface).requires_heat
            params = {"target_mw": mw, "belt": self.tiers["belt"], "inserter": self.tiers["inserter"],
                      "pole": self.tiers["pole"], "aquilo_heat": aq,
                      "_recipes": ["heating-tower", HX, TURBINE, HEAT_PIPE]}
            lay = module_layout("heating_tower_power", params, self.data)
            self.recipes_used |= {"heating-tower", HX, TURBINE, HEAT_PIPE}
            step = PlanStep(id=self._sid("heat-power"), kind="heating_tower_power",
                            title=f"加热塔热电站（{lay.info['heating_towers']} 塔 + {lay.info['turbines']} 汽轮机，{lay.info['max_mw']} MW）",
                            rate=float(lay.info["max_mw"]), params=params, entities=len(lay.entities), bom=_bom(lay),
                            external=[{"port": p.name, "items": list(p.items), "rate": round(p.rate, 3)}
                                      for p in lay.ports if p.kind == "in"])
            self.steps.insert(0, step)
            return
        if src in ("lightning", "fulgora_lightning"):
            mw = max(5.0, kw / 1000.0)
            use_col = self.tech.recipe_enabled("lightning-collector") and "lightning-collector" in self.data.recipes
            attr = "lightning-collector" if use_col else "lightning-rod"
            params = {"target_mw": mw, "use_collector": use_col, "pole": "substation",
                      "_recipes": [attr, "accumulator", "substation"]}
            lay = module_layout("fulgora_lightning_power", params, self.data)
            self.recipes_used |= {attr, "accumulator", "substation"}
            step = PlanStep(id=self._sid("lightning-power"), kind="fulgora_lightning_power",
                            title=f"Fulgora 雷电储能电站（{lay.info['attractors']} {attr} + {lay.info['accumulators']} 蓄电池，约 {lay.info['max_mw']} MW）",
                            rate=float(lay.info["max_mw"]), params=params, entities=len(lay.entities), bom=_bom(lay))
            self.steps.insert(0, step)
            return
        if src == "fusion":
            mw = max(100.0, kw / 1000.0)
            aq = planet_profile(self.ctx.surface).requires_heat
            params = {"target_mw": mw, "belt": self.tiers["belt"], "inserter": self.tiers["inserter"],
                      "pole": self.tiers["pole"], "aquilo_heat": aq,
                      "_recipes": ["fusion-reactor", "fusion-generator", CRYO, "fluoroketone-cooling"]}
            lay = module_layout("fusion_power", params, self.data)
            self.recipes_used |= {"fusion-reactor", "fusion-generator", CRYO, "fluoroketone-cooling"}
            step = PlanStep(id=self._sid("fusion-power"), kind="fusion_power",
                            title=f"聚变电站（{lay.info['fusion_reactors']} 堆 + {lay.info['fusion_generators']} 发电机，{lay.info['max_mw']} MW）",
                            rate=float(lay.info["max_mw"]), params=params, entities=len(lay.entities), bom=_bom(lay),
                            external=[{"port": p.name, "items": list(p.items), "rate": round(p.rate, 3)}
                                      for p in lay.ports if p.kind == "in"])
            self.steps.insert(0, step)
            return
        mw = max(1.8, kw / 1000)
        boilers = boilers_for_mw(mw, self.data)
        cap = int(steam_ratio(self.data)["boilers_per_pump"] + 1e-9)
        if boilers > cap:
            self.warnings.append(f"耗电约 {mw:.1f} MW，超过一组电站（{cap} 锅炉），先建一组，其余再调用 build_power_block")
            boilers = cap
        params = {"boilers": boilers, "belt": self.tiers["belt"], "pole": self.tiers["pole"]}
        lay = module_layout("power", params, self.data)
        step = PlanStep(id=self._sid("power"), kind="power", title=f"蒸汽电站 {boilers} 锅炉（约 {mw:.1f} MW）",
                        params=params, entities=len(lay.entities), bom=_bom(lay),
                        external=[{"port": p.name, "items": list(p.items), "rate": round(p.rate, 3)}
                                  for p in lay.ports if p.kind == "in"])
        self.steps.insert(0, step)
        if self.ctx.mine:
            # 电站的煤矿紧跟电站：先有电，采矿机才能转
            ms = self._mining_step(step)
            if ms is not None:
                self.steps.remove(ms)
                self.steps.insert(1, ms)

    def _solar(self, kw: float) -> None:
        # 按星球日照系数折算所需太阳能板规模（Vulcanus 4× 只需 1/4，Gleba 0.5× 需 2×）
        solar_mult = max(0.01, planet_profile(self.ctx.surface).default_solar_mult)
        spec = solar_spec_for_kw(kw / solar_mult)
        params = spec.model_dump()
        lay = module_layout("solar", params, self.data)
        step = PlanStep(id=self._sid("solar"), kind="solar",
                        title=f"太阳能场 {spec.panels} 块板 + {spec.accumulators} 个蓄电池（全天约 {kw / 1000:.1f} MW）",
                        params=params, entities=len(lay.entities), bom=_bom(lay))
        # 太阳能场建在总线外、靠电线杆接回总线电网：总线还没有电线杆时排到最后（先建的产线等它接上电）
        if self.ctx.bus is not None and self.ctx.bus.poles:
            self.steps.insert(0, step)
        else:
            self.steps.append(step)
            self.warnings.append("总线还没有电线杆：太阳能场排在最后建，建好后接回总线电网，之前建的产线先没电")

    # ---- 采矿送料 ----

    def _mine_fluid_demands(self) -> None:
        """铀矿等采矿机要吃流体（硫酸）的原矿步骤：先登记流体需求，让 _producers 自动配硫酸厂与炼油块。"""
        seen = {e.get("_mine_for") for e in self.fluid_ports if e.get("_mine_for")}
        raw_fl = self._raw_fluids()
        for step in list(self.steps):
            if step.kind not in ("smelting", "steel", "raw_lane") or step.id in seen:
                continue
            for ext in step.external:
                for it in ext["items"]:
                    res = self.data.resources.get(it)
                    if res is None or not res.fluid:
                        continue
                    drill = BIG_DRILL if res.category == "hard-solid" else "electric-mining-drill"
                    r = float((ext.get("split") or {}).get(it, ext["rate"] / len(ext["items"])))
                    n = big_drills_for(it, r, self.data) if drill == BIG_DRILL else drills_for(it, r, drill, self.data)
                    rate_1 = big_drill_rate(it, self.data) if drill == BIG_DRILL else drill_rate(it, drill, self.data)
                    acid_r = n * rate_1 * (res.fluid_amount / 10.0)
                    if res.fluid not in raw_fl:
                        self.fluid_ports.append({"step": step.id, "port": "fluid", "fluid": res.fluid,
                                                 "rate": acid_r, "producer": None, "_mine_for": step.id})
                    seen.add(step.id)

    def _mining(self) -> None:
        already = {str(s.params.get("for")) for s in self.steps if s.kind == "mining"}
        made = [ms for step in list(self.steps) if step.kind in ("smelting", "steel", "raw_lane", "refinery") and step.id not in already
                if (ms := self._mining_step(step, share=True)) is not None]
        # 共用煤线：燃料只开一次矿，配在第一个采矿步骤上，后面的口从这条煤线分接
        total: dict[str, float] = {}
        for ms in made:
            for item, r in ms.params.get("fuel", {}).items():
                total[item] = total.get(item, 0.0) + r
        if made and total:
            first = made[0]
            drill = first.params["drill"]
            dkw = BIG_DRILL_KW if drill == BIG_DRILL else DRILL_KW.get(drill, 0.0)
            for item, r in total.items():
                n = big_drills_for(item, r, self.data) if drill == BIG_DRILL else drills_for(item, r, drill, self.data)
                first.bom[drill] = first.bom.get(drill, 0) + n
                first.power_kw += n * dkw
            for ms in made:
                n = ms.bom.get(drill, 0)
                note = "，含全计划燃料矿" if ms is first else ("，燃料从已有煤线分接" if ms.params.get("fuel") else "")
                ms.title = f"{ms.title.split('（')[0]}（{ms.params['what']}，约 {n} 台采矿机{note}）"

    def _mining_step(self, step: PlanStep, share: bool = False) -> PlanStep | None:
        """给 step 的原矿/煤外部口排一个采矿送料步骤，插在 step 后面。

        硬矿（如 Vulcanus 钨矿 hard-solid）自动选用 5×5 大型采矿机（big-mining-drill）。
        """
        raw = self._solid_raws()
        ports = [e for e in step.external if e["items"] and all(i in raw for i in e["items"])]
        if not ports:
            return None
        need_big = any(
            (res := self.data.resources.get(it)) is not None and res.category == "hard-solid"
            for e in ports for it in e["items"]
        )
        drill = BIG_DRILL if need_big else "electric-mining-drill"
        dkw = BIG_DRILL_KW if drill == BIG_DRILL else DRILL_KW.get(drill, 0.0)
        drills = 0
        fuel: dict[str, float] = {}
        what: list[str] = []
        for e in ports:
            split = e.get("split") or {}
            for item in e["items"]:
                r = float(split.get(item, e["rate"] / len(e["items"])))
                if share and item in FUEL and len(e["items"]) > 1:
                    fuel[item] = fuel.get(item, 0.0) + r
                    continue
                drills += big_drills_for(item, r, self.data) if drill == BIG_DRILL else drills_for(item, r, drill, self.data)
            what.append("+".join(e["items"]))
        ms = PlanStep(id=self._sid(f"mine-{step.item or step.kind}"), kind="mining",
                      title=f"采矿送料 → {step.id}（{'、'.join(what)}，约 {drills} 台采矿机）",
                      params={"for": step.id, "ports": [e["port"] for e in ports], "drill": drill,
                              "belt": self.tiers["belt"], "pole": self.tiers["pole"], "what": "、".join(what),
                              "fuel": fuel,
                              # 送料寻路会用地下带过障碍，研究时一并算上
                              "_bus": [self.tiers["belt"], self.data.underground_for(self.tiers["belt"])]},
                      needs=[step.id], bom={drill: drills} if drills else {}, power_kw=drills * dkw)
        # 铀矿等需流体采矿：把之前登记在原矿步骤上的流体需求改挂到采矿步骤上，并加上流体采矿科技依赖
        for fp in self.fluid_ports:
            if fp.get("_mine_for") == step.id:
                fp["step"] = ms.id
                ms.external.append({"port": "fluid", "items": [str(fp["fluid"])], "rate": round(float(fp["rate"]), 3)})
                ms.params["_techs"] = ["uranium-mining"]
                ms.params["_bus"] = list(ms.params.get("_bus") or []) + ["pipe"]
        self.steps.insert(self.steps.index(step) + 1, ms)
        return ms

    # ---- 流体管线 ----

    def _fluids(self) -> None:
        """有流体外部口的步骤：本星原始流体（原油/水/熔岩/重油海/氨溶液/硫酸泉/锂卤水/氟气）排“管线送料”；
        其余衍生流体排“管线分接”（排在消耗方和生产方都建好之后）。"""
        raw_fl = self._raw_fluids()
        fed = {(e["step"], e["port"]): e["producer"] for e in self.fluid_ports}
        done_ports = {(str(s.params.get("for")), p) for s in self.steps if s.kind == "fluid"
                      for p in (s.params.get("ports") or [])}
        for step in [s for s in self.steps if s.kind in FLUID_KINDS]:
            ports = [e for e in step.external if e["items"] and all(self.data.is_fluid(i) for i in e["items"])
                     and (step.id, e["port"]) not in done_ports]
            raw = [e for e in ports if e["items"][0] in raw_fl] if (self.ctx.mine or step.kind in ("nuclear", "fluid_tank")) else []
            made = [e for e in ports if e["items"][0] not in raw_fl]
            if raw:
                bom: dict[str, int] = {}
                for e in raw:
                    fl_name = e["items"][0]
                    if fl_name in PUMPJACK_FLUIDS and not (fl_name == HEAVY and self._planet() == "fulgora"):
                        bom["pumpjack"] = bom.get("pumpjack", 0) + max(1, math.ceil(e["rate"] * 1.2 / 10 - EPS))
                    else:
                        bom["offshore-pump"] = bom.get("offshore-pump", 0) + 1
                what = "、".join(e["items"][0] for e in raw)
                fs = PlanStep(id=self._sid(f"fluid-{step.item or step.kind}"), kind="fluid",
                              title=f"管线送料 → {step.id}（{what}）",
                              params={"for": step.id, "ports": [e["port"] for e in raw], "pole": self.tiers["pole"],
                                      "_bus": list(FLUID_BOM)},
                              needs=[step.id], bom=bom, power_kw=bom.get("pumpjack", 0) * PUMPJACK_KW)
                self.steps.insert(self.steps.index(step) + 1, fs)
            if made:
                prods = sorted({p for e in made if (p := fed.get((step.id, e["port"])))})
                what = "、".join(f"{e['items'][0]}←{fed.get((step.id, e['port'])) or '已建管网'}" for e in made)
                fs = PlanStep(id=self._sid(f"tee-{step.item or step.kind}"), kind="fluid",
                              title=f"管线分接 → {step.id}（{what}）",
                              params={"for": step.id, "ports": [e["port"] for e in made], "pole": self.tiers["pole"],
                                      "from": prods, "_bus": list(FLUID_BOM)},
                              needs=[step.id] + prods)
                last = max([self.steps.index(step)] + [self.steps.index(self.step_by_id(p)) for p in prods])
                self.steps.insert(last + 1, fs)
