"""原版产线规划：冶炼、炼钢、绿板直插、铀离心/科瓦雷克斯、组装机链、火箭发射井、化工与流体模块、研究中心。"""

from __future__ import annotations

import math

from server.rules.gamedata import BEACON
from server.geometry.solver import SolverError, SolveResult
from server.geometry.templates.assembler_array import ChainError, ChainSpec, chain_capacity, plan_chain
from server.geometry.templates.centrifuge import (CENTRIFUGE, KOVAREX_RECIPE, U235, U238, URANIUM_ORE, URANIUM_RECIPE,
                                         centrifuges_for, kovarex_for)
from server.geometry.templates.chem import OIL_RECIPE, ChemError, chem_recipe_info, chem_sizes
from server.geometry.templates.fluidmod import FluidModError, fluid_recipe_info, fluidmod_sizes, machine_for
from server.geometry.templates.smelting import furnaces_for
from server.geometry.templates.utilities import ROCKET_PARTS

from server.planning.models import (
    ACID,
    EPS,
    HAND_ITEMS,
    SA_EXTERNAL_ITEMS,
    PlanError,
    PlanStep,
    module_layout,
    recipe_for,
)


class _VanillaMixin:
    def _smelting(self, item: str, rate: float, whole: bool = False) -> None:
        furnace = self.tiers["furnace"]
        fmods = self.data.pick_modules(furnace, item, self.ctx.modules, self.module_items)
        use_b = bool(self.beacons and self.beacon_modules and self.data.can_beacon(furnace))
        bmods = list(self.beacon_modules) if use_b else []
        n = furnaces_for(item, rate, furnace, self.data, modules=fmods, beacons=use_b, beacon_modules=bmods)
        extra_recs = ([BEACON] + sorted(set(bmods))) if use_b else []
        rn = str(recipe_for(item, self.data))
        params = {"product": item, "furnaces": n, "furnace": furnace, "belt": self.tiers["belt"],
                  "inserter": self.tiers["inserter"], "pole": self.tiers["pole"],
                  "inserter_stack": self.ctx.inserter_stack,
                  "_recipes": sorted({rn, *fmods, *extra_recs}),
                  **({"modules": fmods} if fmods else {}),
                  **({"beacons": True, "beacon_modules": bmods} if use_b else {})}
        lay = module_layout("smelting", params, self.data)
        out = float(lay.info.get("rate", rate))
        if not whole and (k := self._chunks(lay, rate, out)) > 1:
            self._split(f"冶炼 {item}", k, rate)
            for _ in range(k):
                self._smelting(item, rate / k, whole=True)
            return
        self.recipes_used |= {rn, *fmods, *extra_recs}
        nb = int(lay.info.get("beacons") or 0)
        b_tag = f" + {nb} 插件塔" if nb else ""
        sid = self._sid(item)
        self._finish(PlanStep(id=sid, kind="smelting", title=f"冶炼 {item} {out:.2f}/s（{n} 座 {furnace}{b_tag}）", item=item,
                              rate=out, params=params, outputs={item: out}), lay)
        self._add_lane(item, out, rate, sid)

    def _steel(self, rate: float, whole: bool = False) -> None:
        furnace = self.tiers["furnace"]
        fmods = self.data.pick_modules(furnace, "steel-plate", self.ctx.modules, self.module_items)
        use_b = bool(self.beacons and self.beacon_modules and self.data.can_beacon(furnace))
        bmods = list(self.beacon_modules) if use_b else []
        extra_recs = ([BEACON] + sorted(set(bmods))) if use_b else []
        base = {"furnace": furnace, "belt": self.tiers["belt"], "inserter": self.tiers["inserter"],
                "long_inserter": self.tiers["long_inserter"], "pole": self.tiers["pole"],
                "inserter_stack": self.ctx.inserter_stack,
                "_recipes": sorted({"steel-plate", "iron-plate", *fmods, *extra_recs}),
                **({"modules": fmods} if fmods else {}),
                **({"beacons": True, "beacon_modules": bmods} if use_b else {})}
        per_pair = float(module_layout("steel", {**base, "pairs": 1}, self.data).info["rate"])
        pairs = max(1, math.ceil(rate / per_pair - EPS))
        params = {**base, "pairs": pairs}
        lay = module_layout("steel", params, self.data)
        out = float(lay.info.get("rate", rate))
        if not whole and (k := self._chunks(lay, rate, out)) > 1:
            self._split("炼钢", k, rate)
            for _ in range(k):
                self._steel(rate / k, whole=True)
            return
        self.recipes_used |= {"steel-plate", "iron-plate", *fmods, *extra_recs}
        nb = int(lay.info.get("beacons") or 0)
        b_tag = f" + {nb} 插件塔" if nb else ""
        sid = self._sid("steel")
        self._finish(PlanStep(id=sid, kind="steel", title=f"炼钢 {out:.2f}/s（{pairs} 组 {furnace} 直插{b_tag}）", item="steel-plate",
                              rate=out, params=params, outputs={"steel-plate": out}), lay)
        self._add_lane("steel-plate", out, rate, sid)

    def _circuit(self, rate: float, depth: int, whole: bool = False) -> None:
        asm = self.tiers["assembler"]
        cmods = self.data.pick_modules(asm, "electronic-circuit", self.ctx.modules, self.module_items)
        base = {"assembler": asm, "belt": self.tiers["belt"], "inserter": self.tiers["inserter"],
                "long_inserter": self.tiers["long_inserter"], "pole": self.tiers["pole"],
                "inserter_stack": self.ctx.inserter_stack,
                **({"modules": cmods} if cmods else {})}
        n = 2
        lay = module_layout("circuit", {**base, "circuit_machines": n}, self.data)
        while float(lay.info["rate"]) + EPS < rate and n < 40:
            n += 2
            lay = module_layout("circuit", {**base, "circuit_machines": n}, self.data)
        out = float(lay.info["rate"])
        if not whole and (k := self._chunks(lay, rate, out)) > 1:
            self._split("绿板", k, rate)
            for _ in range(k):
                self._circuit(rate / k, depth, whole=True)
            return
        if out + EPS < rate:
            self.warnings.append(f"绿板 {rate:.2f}/s 超过单模块上限，按 {out:.2f}/s 规划")
        ins = {p.items[0]: p.rate for p in lay.ports if p.kind == "in"}
        taps = self._feeds(ins, depth)
        self.recipes_used |= {"electronic-circuit", "copper-cable", *cmods}
        sid = self._sid("circuit")
        params = {**base, "circuit_machines": n, "_recipes": sorted({"electronic-circuit", "copper-cable", *cmods})}
        self._finish(PlanStep(id=sid, kind="circuit", title=f"绿板直插 {out:.2f}/s（{n} 电路机 + {lay.info['cable_machines']} 铜线机）",
                              item="electronic-circuit", rate=out, params=params, inputs=ins,
                              outputs={"electronic-circuit": out},
                              needs=self._lane_steps(ins, taps["keys"])), lay, taps)
        self._add_lane("electronic-circuit", out, rate, sid)

    def _uranium(self, item: str, rate: float, depth: int, allow_kovarex: bool = True) -> None:
        """铀浓缩（centrifuge.py）：同时产出 U-235 和 U-238 上总线，多余 U-238 进防堵缓冲箱。
        需求 U-235 超过 4 台基础离心机且已解锁科瓦雷克斯浓缩时，自动挂接科瓦雷克斯浓缩（3 U-238 → 1 U-235）；
        单模块超过 32 台离心机时自动拆成多个模块。"""
        cmods = self.data.pick_modules(CENTRIFUGE, URANIUM_RECIPE, self.ctx.modules, self.module_items)
        n_raw = centrifuges_for(item, rate, self.data, cmods)
        if (allow_kovarex and item == U235 and n_raw > 4
                and KOVAREX_RECIPE in self.data.recipes and self.ctx.tech.recipe_enabled(KOVAREX_RECIPE)):
            self._kovarex(rate, depth)
            return
        max_per = 32
        if n_raw > max_per:
            k = math.ceil(n_raw / max_per)
            self._split(f"铀浓缩 {item}", k, rate)
            for _ in range(k):
                self._uranium(item, rate / k, depth, allow_kovarex=False)
            return
        n = n_raw
        params = {"centrifuges": n, "belt": self.tiers["belt"], "inserter": self.tiers["inserter"],
                  "long_inserter": self.tiers["long_inserter"], "pole": self.tiers["pole"],
                  "_recipes": sorted({URANIUM_RECIPE, CENTRIFUGE, *cmods}),
                  **({"modules": cmods} if cmods else {})}
        lay = module_layout("uranium", params, self.data)
        ore_rate = float(lay.info["ore_rate"])
        u235_rate = float(lay.info["u235_rate"])
        u238_rate = float(lay.info["u238_rate"])
        taps = self._feeds({URANIUM_ORE: ore_rate}, depth)
        self.recipes_used |= {URANIUM_RECIPE, CENTRIFUGE, *cmods}
        sid = self._sid("uranium")
        step = self._finish(PlanStep(id=sid, kind="uranium",
                                     title=f"铀浓缩（{n} 台离心机，产 {u235_rate:.4f} U-235/s + {u238_rate:.3f} U-238/s）",
                                     item=item, rate=u235_rate if item == U235 else u238_rate, params=params,
                                     inputs={URANIUM_ORE: ore_rate},
                                     outputs={U235: u235_rate, U238: u238_rate},
                                     needs=self._lane_steps([URANIUM_ORE], taps["keys"])), lay, taps)
        # 铀浓缩两路产物伴生，靠溢出箱防堵，不装中间产物出口限速器
        self._caps.pop(step.id, None)
        self._add_lane(U235, u235_rate, rate if item == U235 else 0.0, sid)
        self._add_lane(U238, u238_rate, rate if item == U238 else 0.0, sid)

    def _kovarex(self, u235_rate: float, depth: int) -> None:
        """科瓦雷克斯浓缩（3 U-238 → 1 U-235），上游自动配基础铀处理供给 U-238 与启动 U-235 种子。"""
        kmods = self.data.pick_modules(CENTRIFUGE, KOVAREX_RECIPE, self.ctx.modules, self.module_items)
        n = kovarex_for(u235_rate, self.data, kmods)
        max_per = 16
        if n > max_per:
            k = math.ceil(n / max_per)
            self._split("科瓦雷克斯浓缩", k, u235_rate)
            for _ in range(k):
                self._kovarex(u235_rate / k, depth)
            return
        ins_name = "fast-inserter" if self.ctx.tech.recipe_enabled("fast-inserter") else self.tiers["inserter"]
        params = {"centrifuges": n, "belt": self.tiers["belt"], "inserter": ins_name,
                  "long_inserter": self.tiers["long_inserter"], "pole": self.tiers["pole"],
                  "_recipes": sorted({KOVAREX_RECIPE, CENTRIFUGE, *kmods}),
                  **({"modules": kmods} if kmods else {})}
        lay = module_layout("kovarex", params, self.data)
        out_235 = float(lay.info["u235_rate"])
        need_238 = float(lay.info["u238_rate"])
        need_seed = float(lay.info["seed_rate"])
        # 先保证基础铀处理产出 U-238（同时也提供启动 U-235 种子，不走递归科瓦雷克斯）
        if sum(ln.spare for ln in self.lanes.get(U238, []) if ln.key is None) < need_238 - EPS:
            self._uranium(U238, need_238, depth + 1, allow_kovarex=False)
        if sum(ln.spare for ln in self.lanes.get(U235, []) if ln.key is None) < need_seed - EPS:
            self._uranium(U235, need_seed, depth + 1, allow_kovarex=False)
        taps = self._feeds({U235: need_seed, U238: need_238}, depth)
        self.recipes_used |= {KOVAREX_RECIPE, CENTRIFUGE, *kmods}
        sid = self._sid("kovarex")
        step = self._finish(PlanStep(id=sid, kind="kovarex",
                                     title=f"科瓦雷克斯浓缩（{n} 台离心机，吃 {need_238:.2f} U-238/s → 产 {out_235:.3f} U-235/s）",
                                     item=U235, rate=out_235, params=params,
                                     inputs={U235: need_seed, U238: need_238},
                                     outputs={U235: out_235},
                                     needs=self._lane_steps([U235, U238], taps["keys"])), lay, taps)
        self._caps.pop(step.id, None)
        self._add_lane(U235, out_235, u235_rate, sid)

    def _raw_lane(self, item: str, rate: float, whole: bool = False) -> None:
        """组装机配方要的原矿/煤（手雷的煤、铁轨的石头）：从矿场直接送上总线成一条车道。"""
        params = {"item": item, "rate": rate, "belt": self.tiers["belt"], "pole": self.tiers["pole"]}
        lay = module_layout("raw_lane", params, self.data)
        if not whole and (k := self._chunks(lay, rate, rate)) > 1:
            self._split(f"原矿车道 {item}", k, rate)
            for _ in range(k):
                self._raw_lane(item, rate / k, whole=True)
            return
        sid = self._sid(f"raw-{item}")
        self._finish(PlanStep(id=sid, kind="raw_lane", title=f"原矿上总线 {item} {rate:.2f}/s", item=item, rate=rate,
                              params=params, outputs={item: rate}), lay)
        self._add_lane(item, rate, rate, sid)

    def _module(self, item: str, rate: float, depth: int, whole: bool = False, final: bool = False) -> None:
        promoted: list[str] = []
        spec: ChainSpec | None = None
        res: SolveResult | None = None
        for _ in range(6):
            # 产物自己已经在总线上（再建一条同样的产线）时，不能把它当成原料
            # 原矿/煤也算总线物品：缺的时候 ensure 会建一条原矿车道
            hand = {h for h in HAND_ITEMS if self._recipe_for(h) is None or h == "wood"} | SA_EXTERNAL_ITEMS
            bus_items = sorted((set(self._bus_items()) | set(promoted) | self._solid_raws() | hand) - {item})
            try:
                spec, res = plan_chain(item, rate, bus_items, self.tiers["assembler"], self.tiers["belt"],
                                       self.tiers["inserter"], self.ctx.inserter_stack, self.data,
                                       modules=self.ctx.modules, module_items=self.module_items,
                                       beacons=self.beacons, beacon_modules=self.beacon_modules)
                break
            except ChainError as ex:
                # 共用或太多的中间品：把末道配方的非总线原料提成车道，各自单独建产线
                rn = recipe_for(item, self.data)
                cands = [a.name for a in self.data.recipes[rn or item].ingredients if a.name not in bus_items
                         and a.type == "item"] if rn else []
                if not cands:
                    if rn and self._dry_ok(rn):
                        # X、Y 两条带放不下（5~6 种总线原料）：改用三条带的多原料组装模块
                        self._fluidmod(item, rn, rate, depth, whole=whole, dry=True)
                        return
                    raise PlanError(f"{item} 无法用组装机阵列生产：{ex}") from ex
                promoted += cands
            except SolverError as ex:
                raise PlanError(f"{item} 求解失败：{ex}") from ex
        if spec is None or res is None:
            raise PlanError(f"{item} 拆分中间品后仍无法排成产线")
        if final and self.ctx.blocks:
            # 目标产线下游全吃（研究中心/玩家取走），机器按满速跑：台数向上取整多出来的产能也要配上原料，
            # 不然缺口落在总线最下游的取料口。中间品走专用车道，有回压，按消费者实际拿的量就够，不再放大
            f = chain_capacity(spec, res, self.data)
            if f > 1.0 + 1e-6:
                spec.rate = rate * f
                spec.x_rates = {k: v * f for k, v in spec.x_rates.items()}
                spec.y_rates = {k: v * f for k, v in spec.y_rates.items()}
                self.warnings.append(f"{item} 产线满速 {spec.rate:.3f}/s（计划 {rate:.3f}/s），原料按满速配")
        lay = module_layout("module", spec.model_dump(), self.data)
        if not whole and (k := self._chunks(lay, rate, float(spec.rate))) > 1:
            self._split(item, k, rate)
            for _ in range(k):
                self._module(item, rate / k, depth, whole=True, final=final)
            return
        lay.warnings.extend(res.warnings)
        ins = {**spec.x_rates}
        for k, v in spec.y_rates.items():
            ins[k] = ins.get(k, 0.0) + v
        taps = self._feeds(ins, depth)
        recs = sorted(s.recipe for s in res.steps)
        nb = int(lay.info.get("beacons") or 0)
        extra_recs = ([BEACON] + sorted(set(spec.beacon_modules))) if nb else []
        self.recipes_used |= set(recs) | set(extra_recs)
        out = float(spec.rate)
        sid = self._sid(item)
        params = {**spec.model_dump(), "_recipes": sorted(set(recs) | set(extra_recs))}
        machines = sum(st.n_west + st.n_east for st in spec.stages)
        if spec.modules or nb:
            mods = sorted({m for ms in spec.modules.values() for m in ms} | (set(spec.beacon_modules) if nb else set()))
            self.warnings.append(f"{item} 产线按插件{('与插件塔 ' if nb else ' ')}{mods} 配台数；虚影/角色模式下插件没到位前出力不足")
        b_tag = f" + {nb} 插件塔" if nb else ""
        self._finish(PlanStep(id=sid, kind="module", title=f"{item} {out:.2f}/s（{machines} 台 {spec.assembler}{b_tag}）",
                              item=item, rate=out, params=params, inputs=ins, outputs={item: out},
                              needs=self._lane_steps(ins, taps["keys"])), lay, taps)
        self._add_lane(item, out, rate, sid)

    def _silo(self, item: str, rn: str, rate: float, depth: int, whole: bool = False) -> None:
        """火箭零件：发射井里做，零件留在井里攒（不上总线）。原料按计划速率配（不按满速：一座井满速 0.33/s，
        按满速配整条链太大）；超过一座井的产能就拆成几座。"""
        r = self.data.recipes[rn]
        silo = next((m for m in self.data.machines.values() if "rocket-building" in m.categories), None)
        if silo is None:
            raise PlanError(f"{item} 要在火箭发射井里做，游戏数据里没有发射井")
        per = sum(p.amount for p in r.products if p.name == item) or 1.0
        cap = silo.speed / r.time * per
        if not whole and (k := math.ceil(rate / cap - 1e-6)) > 1:
            self._split(f"火箭发射井 {item}", k, rate)
            for _ in range(k):
                self._silo(item, rn, rate / k, depth, whole=True)
            return
        ins = {a.name: a.amount * rate / per for a in r.ingredients if a.type == "item"}
        if any(a.type == "fluid" for a in r.ingredients):
            raise PlanError(f"{rn} 要流体原料，发射井模板只接传送带")
        if len(ins) > 3:
            raise PlanError(f"{rn} 有 {len(ins)} 种原料，发射井模板最多接 3 种")
        taps = self._feeds(ins, depth)
        self.recipes_used.add(rn)
        params = {"items": sorted(ins), "rates": {k: round(v, 4) for k, v in ins.items()}, "recipe": rn,
                  "belt": self.tiers["belt"], "inserter": self.tiers["inserter"], "pole": self.tiers["pole"],
                  "_recipes": [rn]}
        lay = module_layout("silo", params, self.data)
        if item == "rocket-part":
            mins = ROCKET_PARTS / rate / 60
            title = f"火箭发射井（{item} {rate:.3f}/s，约 {mins:.0f} 分钟攒够一枚火箭的 {ROCKET_PARTS} 个零件）"
            self.warnings.append("火箭零件攒在发射井里不上总线；太空时代里火箭要有太空平台作目的地才发射，"
                                 "没有平台时不发射；第一枚备好后零件继续攒给下一枚（实机看到过），再往后原料车道迟早回压")
        else:
            title = f"火箭发射井（{item} {rate:.3f}/s）"
        self._finish(PlanStep(id=self._sid("silo"), kind="silo", title=title, rate=rate, params=params, inputs=ins,
                              needs=self._lane_steps(ins, taps["keys"])), lay, taps)

    def _vanilla_white_science(self, rate: float, depth: int, vss: tuple[str, int, int]) -> None:
        """原版 2.1（无太空时代）白瓶闭环：火箭发射井（装火箭零件原料 + 卫星，开启 send_to_orbit_automatically）
        自动发射，每枚卫星向行星唯一的货运着陆台（cargo-landing-pad）空投 1000 瓶 space-science-pack 上总线。"""
        sat_item, packs_per_launch, parts_per_launch = vss
        rn = "rocket-part"
        r = self.data.recipes[rn]
        silo = self.data.machines.get("rocket-silo")
        if silo is None:
            raise PlanError("原版白瓶需要火箭发射井（rocket-silo），游戏数据里没有发射井")
        per = sum(p.amount for p in r.products if p.name == rn) or 1.0
        smods = self.data.pick_modules("rocket-silo", rn, self.ctx.modules, self.module_items)
        ef = self.data.effect(smods or None, "rocket-silo", rn) if smods else self.data.effect(None)
        craft_s = parts_per_launch * r.time / (silo.speed * ef.speed_mult * ef.out_mult * per)
        launch_period_s = craft_s + 42.0   # 2.1 火箭发射动画约 42 秒
        cap_packs_s = packs_per_launch / launch_period_s
        k = max(1, math.ceil(rate / cap_packs_s - 1e-6))
        if k > 1:
            self._split("原版白瓶发射井", k, rate)
        launches_each = (rate / packs_per_launch) / k
        parts_crafts_each = launches_each * parts_per_launch / (ef.out_mult * per)
        ins = {a.name: a.amount * parts_crafts_each for a in r.ingredients if a.type == "item"}
        ins[sat_item] = launches_each
        for _ in range(k):
            taps = self._feeds(ins, depth)
            self.recipes_used |= {rn, *smods}
            params = {
                "items": sorted(ins),
                "rates": {nm: round(v, 5) for nm, v in ins.items()},
                "recipe": rn,
                "belt": self.tiers["belt"],
                "inserter": self.tiers["inserter"],
                "pole": self.tiers["pole"],
                "auto_launch": True,
                **({"modules": list(smods)} if smods else {}),
                "_recipes": sorted({rn, *smods}),
            }
            lay = module_layout("silo", params, self.data)
            mins = 1.0 / (launches_each * 60.0) if launches_each > 0 else 0.0
            title = (f"原版白瓶火箭发射井（space-science-pack {rate / k:.3f}/s，"
                     f"每 {mins:.1f} 分钟自动发射 1 枚卫星 → {packs_per_launch} 白瓶）")
            self._finish(PlanStep(id=self._sid("silo-white"), kind="silo", title=title, rate=rate / k,
                                  params=params, inputs=ins, needs=self._lane_steps(ins, taps["keys"])), lay, taps)
        # 行星唯一货运着陆台：已有着陆台则直接复用，否则新建着陆台接白瓶上总线
        has_pad = (self.ctx.bus is not None and any(m.kind == "landing" for m in self.ctx.bus.modules)) or any(
            s.kind == "landing" for s in self.steps
        )
        if not has_pad:
            self._landing("space-science-pack", rate)  # type: ignore[attr-defined]
            self.steps[-1].params["_no_meter"] = True
        else:
            existing = next((ln for ln in self.lanes.get("space-science-pack", []) if not ln.key), None)
            if existing is not None:
                existing.supply += rate
                existing.spare += rate
                self._last_add["space-science-pack"] = existing
            else:
                self._add_lane("space-science-pack", rate, rate, self.steps[-1].id)
            self.warnings.append("总线已有货运着陆台（每颗星只能建一座）：新发射井空投的白瓶自动落入现有着陆台")

    def _chem(self, item: str, rn: str, rate: float, depth: int, whole: bool = False) -> None:
        try:
            chem_recipe_info(rn, self.data)
            plants, refs = chem_sizes(rn, rate, self.data, self.tiers["inserter"], self.tiers["long_inserter"],
                                      self.ctx.inserter_stack)
        except ChemError as ex:
            raise PlanError(str(ex)) from ex
        params = {"recipe": rn, "plants": plants, "refineries": refs, "rate": rate, "belt": self.tiers["belt"],
                  "inserter": self.tiers["inserter"], "long_inserter": self.tiers["long_inserter"],
                  "pole": self.tiers["pole"], "inserter_stack": self.ctx.inserter_stack, "_recipes": [rn, OIL_RECIPE]}
        lay = module_layout("chem", params, self.data)
        if not whole and (k := self._chunks(lay, rate, float(lay.info["rate"]))) > 1:
            self._split(f"化工 {item}", k, rate)
            for _ in range(k):
                self._chem(item, rn, rate / k, depth, whole=True)
            return
        ins = {p.items[0]: p.rate for p in lay.ports if p.kind == "in" and not p.external}
        taps = self._feeds(ins, depth)
        out = float(lay.info["rate"])
        self.recipes_used |= {rn, OIL_RECIPE}
        sid = self._sid(item)
        self._finish(PlanStep(id=sid, kind="chem", title=f"化工 {item} {out:.2f}/s（{plants} 化工厂 + {refs} 炼油厂）",
                              item=item, rate=out, params=params, inputs=ins, outputs={item: out},
                              needs=self._lane_steps(ins, taps["keys"])), lay, taps)
        self._add_lane(item, out, rate, sid)

    # ---- 吃流体的配方：流体模块 + 炼油块 ----

    def _dry_ok(self, rn: str) -> bool:
        try:
            fluid_recipe_info(rn, self.data, dry=True)
        except FluidModError:
            return False
        return len(self.data.recipes[rn].ingredients) > 4

    def _is_fluid_recipe(self, rn: str) -> bool:
        try:
            info = fluid_recipe_info(rn, self.data)
        except FluidModError:
            return False
        return not info["fluid_out"] or rn == ACID

    def _fluidmod(self, item: str, rn: str, rate: float, depth: int, whole: bool = False, dry: bool = False) -> str:
        try:
            info = fluid_recipe_info(rn, self.data, dry)
            machine = machine_for(rn, self.tiers["assembler"], self.data, dry)
            fmods = self.data.pick_modules(machine, rn, self.ctx.modules, self.module_items)
            use_b = bool(self.beacons and self.beacon_modules and self.data.can_beacon(machine))
            bmods = list(self.beacon_modules) if use_b else []
            n, long_in = fluidmod_sizes(rn, rate, machine, self.data, self.tiers["inserter"], self.tiers["long_inserter"],
                                        self.ctx.inserter_stack, dry, modules=fmods, beacons=use_b, beacon_modules=bmods)
        except FluidModError as ex:
            raise PlanError(str(ex)) from ex
        extra_recs = ([BEACON] + sorted(set(bmods))) if use_b else []
        params = {"recipe": rn, "machine": machine, "machines": n, "rate": rate, "long_in": long_in,
                  "belt": self.tiers["belt"], "inserter": self.tiers["inserter"],
                  "long_inserter": self.tiers["long_inserter"], "pole": self.tiers["pole"],
                  "inserter_stack": self.ctx.inserter_stack,
                  "_recipes": sorted({rn, *extra_recs, *fmods}),
                  **({"dry": True} if dry else {}),
                  **({"modules": fmods} if fmods else {}),
                  **({"beacons": True, "beacon_modules": bmods} if use_b else {})}
        lay = module_layout("fluidmod", params, self.data)
        # 出流体的（硫酸）只有一个生产方，不拆；出固体的按传送带口拆
        if not whole and info["fluid_out"] is False and (k := self._chunks(lay, rate, float(lay.info["rate"]))) > 1:
            self._split(f"{item}", k, rate)
            sids = [self._fluidmod(item, rn, rate / k, depth, whole=True, dry=dry) for _ in range(k)]
            return sids[0]
        ins = {p.items[0]: p.rate for p in lay.ports if p.kind == "in" and not p.external}
        taps = self._feeds(ins, depth)
        out = float(lay.info["rate"])
        nb = sum(1 for en in lay.entities if en.name == BEACON)
        self.recipes_used |= {rn, *extra_recs, *fmods}
        sid = self._sid(item)
        fl = "、".join(f for f, _ in info["fluids"])  # type: ignore[union-attr]
        what = "化工" if info["chem"] else "多原料组装" if dry else "流体组装"
        eat = f"，吃 {fl}" if fl else f"，{len(ins)} 种原料"
        b_tag = f" + {nb} 插件塔" if nb else ""
        self._finish(PlanStep(id=sid, kind="fluidmod", title=f"{what} {item} {out:.2f}/s（{n} 台 {machine}{b_tag}{eat}）",
                              item=item, rate=out, params=params, inputs=ins, outputs={item: out},
                              needs=self._lane_steps(ins, taps["keys"])), lay, taps)
        raw_fl = self._raw_fluids()
        for p in lay.ports:
            if p.kind == "in" and p.external and p.items[0] not in raw_fl:
                self.fluid_ports.append({"step": sid, "port": p.name, "fluid": p.items[0], "rate": p.rate,
                                         "producer": None})
        if not info["fluid_out"]:
            self._add_lane(item, out, rate, sid)
        return sid

    def _labs(self, pack: str, labs: int) -> None:
        if pack not in self.data.lab_inputs:
            raise PlanError(f"{pack} 不是科技包，不能接研究中心")
        params = {"labs": labs, "packs": [pack], "belt": self.tiers["belt"], "inserter": self.tiers["inserter"],
                  "pole": self.tiers["pole"]}
        lay = module_layout("labs", params, self.data)
        sid = self._sid("labs")
        self._finish(PlanStep(id=sid, kind="labs", title=f"研究中心 ×{labs}（吃 {pack}）", params=params,
                              inputs={pack: 0.0}, needs=self._lane_steps([pack])), lay)
