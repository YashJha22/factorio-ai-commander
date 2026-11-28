"""规划器核心状态初始化、车道记账、递归展开（ensure）与调度分派（_dispatch）。"""

from __future__ import annotations

import math
from typing import Any

from server.rules.gamedata import BEACON_SLOTS
from server.rules.surface_ctx import canonical_planet
from server.geometry.templates.base import Layout
from server.geometry.templates.centrifuge import U235, U238
from server.geometry.templates.sa_machines import BIOCHAMBER, CRYO, EMP, FOUNDRY

from server.planning.models import (
    ACID,
    AG_CROPS,
    BUS_KINDS,
    CHEM_CATS,
    EPS,
    FULGORA_SCRAP_ITEMS,
    FULGORA_SECONDARY_MAP,
    HAND_ITEMS,
    HEAVY,
    MAX_DEPTH,
    MAX_STEPS,
    METER_PARTS,
    PLATFORM_ONLY,
    SA_ALWAYS_RAW_FLUIDS,
    SA_EXTERNAL_ITEMS,
    SA_ONLY_CATS,
    SCRAP_SOURCED,
    SHARED_ITEMS,
    VANILLA_CRAFT_CATS,
    PlanContext,
    PlanError,
    PlanStep,
    _Lane,
    _bom,
    _power_kw,
    lay_capacity,
    meter_for,
    recipe_for,
)


class _CoreMixin:
    def __init__(self, ctx: PlanContext) -> None:
        self.ctx = ctx
        self.data = ctx.data
        self.tech = ctx.tech
        d = ctx.data
        furnace = ctx.furnace or ctx.tech.best("furnace", d)
        if (ctx.furnace is None and (ctx.beacons or ctx.modules != "none")
                and "electric-furnace" in d.machines and ctx.tech.recipe_enabled("electric-furnace")):
            furnace = "electric-furnace"
        self.tiers = {
            "assembler": ctx.tech.best("assembler", d),
            "furnace": furnace,
            "inserter": ctx.inserter_tier or ctx.tech.best("inserter", d),
            "long_inserter": ctx.tech.best("long_inserter", d),
            "belt": ctx.belt or (ctx.bus.belt_now if ctx.bus else ctx.tech.best("belt", d)),
            "pole": ctx.tech.best("pole", d),
        }
        # 能用的插件：配方已解锁的（ghost/角色模式还要真有这些物品，缺的在施工预检里报）
        self.module_items = sorted(m for m in d.modules if ctx.tech.recipe_enabled(m))
        self.beacons = bool(ctx.beacons)
        self.beacon_modules: list[str] = []
        if self.beacons:
            bpol = "efficiency" if ctx.modules == "efficiency" else "speed"
            self.beacon_modules = d.pick_beacon_modules(self.module_items, bpol)
            if not self.beacon_modules:
                fallback = "efficiency-module" if bpol == "efficiency" else "speed-module"
                if fallback in d.modules:
                    self.beacon_modules = [fallback] * BEACON_SLOTS
            # 1 型组装机没有插件槽、不吃插件塔加成：开插件塔时至少按 2 型组装机排（没研究时自动排进研究步骤）
            if self.tiers["assembler"] == "assembling-machine-1" and "assembling-machine-2" in d.machines:
                self.tiers["assembler"] = "assembling-machine-2"
        # 同一物品可以有几条车道（每条一个 _Lane）
        self._orig_reuse: dict[str, float] = dict(ctx.reuse)
        self._root_ensure: tuple[str, float] | None = None
        self._depot_replan: Any = None
        self._consolidating: bool = False
        self._consolidated: bool = False
        self._demand_hints: dict[str, float] = {}
        self._extra_spare: dict[str, float] = {}
        self._scrap_hub_plan: dict[str, float] | None = None
        self._sec_plan: dict[str, dict[str, float]] = {}
        # 出口限速器、定额放行要组合器：优先消费 L2 CapabilityProfile.can_use_circuit_meters，回退到科技树查询
        self.can_meter = (
            bool(ctx.capability.can_use_circuit_meters)
            if ctx.capability is not None
            else all(ctx.tech.recipe_enabled(r) for r in METER_PARTS)
        )
        self._reset_for_replan()

    def _reset_for_replan(self) -> None:
        """重置可变的规划过程状态（保留跨轮次的合并提示与枢纽规划）。"""
        ctx = self.ctx
        self.lanes: dict[str, list[_Lane]] = {}
        if ctx.bus:
            for ln in ctx.bus.lanes:
                if ln.key:
                    continue          # 别的产线的专用车道，不拿
                spare = max(0.0, ln.supply - ln.demand)
                if ln.index in ctx.lane_spare:
                    spare = min(spare, max(0.0, ctx.lane_spare[ln.index]))
                if ln.quota:
                    spare = 0.0       # 定额车道只给按件数要货的补给站（plan_depot 加定额后拿）
                self.lanes.setdefault(ln.item, []).append(
                    _Lane(item=ln.item, spare=spare, supply=ln.supply,
                          merged=ctx.bus.merged(ln), index=ln.index))
        self.ctx.reuse = dict(self._orig_reuse)
        self._topup: dict[str, _Lane] = {}
        self._caps: dict[str, float] = {}       # 步骤编号 → 机器满速产能（_finish 算，_add_lane 定限速）
        self._keys: list[str | None] = []       # 正在建的产物要汇入的专用车道键（递归栈）
        self._nown = 0
        self._took: _Lane | None = None         # 最近一次 _take 整口拿料/补缺口用的车道
        # 按件数要货（plan_depot 给了 counts）：新产线不并进总线上已有的车道（另开车道，只给这个计划的产线吃），
        # 已有车道余量不够时也不拿一部分再补缺口
        self._fresh = False
        self._last_add: dict[str, _Lane] = {}   # 每种物品最近一次新产线汇入的车道
        self.steps: list[PlanStep] = []
        self.warnings: list[str] = []
        self.recipes_used: set[str] = set()
        self._n = 0
        # 吃流体的外部口（原油、水以外）：{step, port, fluid, rate, producer}；producer 为 None 表示接已建的管网
        self.fluid_ports: list[dict[str, Any]] = []
        self.fluid_spare = dict(ctx.fluid_spare)
        self._stack: set[str] = set()   # 当前递归展开中的物品栈，用于打破催化/燃料闭环
        self._extra_spare.clear()
        self._shared_new_count: dict[str, int] = {}
        self._shared_new_demand: dict[str, float] = {}
        self._scrap_demands: dict[str, float] = {}
        self._scrap_hub_built: bool = False
        self._sec_demands: dict[str, dict[str, float]] = {}
        self._sec_built: set[str] = set()
        if not hasattr(self, "_pid"):
            self._pid = "p"

    def _planet(self) -> str:
        return canonical_planet(self.ctx.surface)

    def _raw_fluids(self) -> set[str]:
        """当前表面不需要本地工厂生产、直接由近海泵/抽油机采集的原始流体集合。"""
        planet = self._planet()
        out = set(SA_ALWAYS_RAW_FLUIDS) | {"crude-oil"}
        if planet in ("nauvis", "gleba"):
            out.add("water")
        if planet == "vulcanus":
            out.add(ACID)
        if planet == "fulgora":
            out.add(HEAVY)
        return out

    def _recipe_for(self, item: str) -> str | None:
        return recipe_for(item, self.data, surface=self.ctx.surface)

    # ---- 递归保证某物品在总线上有供给 ----

    def _sid(self, base: str) -> str:
        self._n += 1
        return f"s{self._n}-{base}"

    def _cap(self) -> float:
        """一条带的容量：产线内部带级和总线现在的带级取小。"""
        cap = self.data.belts[self.tiers["belt"]].items_per_s
        if self.ctx.bus is not None:
            cap = min(cap, self.data.belts[self.ctx.bus.belt_now].items_per_s)
        return cap

    def _take(self, item: str, rate: float) -> float:
        """从已有/已规划车道拿料，返回还缺多少。取料口只接一条车道：
        有一条余量够的就整口从它拿；否则余量最多的那条要是补上缺口后不超过一条带，就先拿它的余量、
        缺口由新产线并进这条车道补；都不行就整口另建（新产线另开车道）。"""
        self._took = None
        lanes = [ln for ln in self.lanes.get(item, []) if ln.spare > EPS and not ln.key]
        if not lanes:
            return rate
        ok = [ln for ln in lanes if ln.spare >= rate - EPS]
        if ok:
            ln = max(ok, key=lambda ln: ln.spare)
            ln.spare -= rate
            self._took = ln
            return 0.0
        if self._fresh:
            lanes = [ln for ln in lanes if ln.index is None]
            if not lanes:
                return rate
        ln = max(lanes, key=lambda ln: ln.spare)
        short = rate - ln.spare
        need_fit = short
        if item in self._demand_hints and not self._fresh:
            need_fit = max(short, min(self._demand_hints[item], self._cap()))
        if self._fits(ln, need_fit):
            ln.spare = 0.0
            self._topup[item] = ln
            self._took = ln
            return short
        return rate

    def _fits(self, ln: _Lane, add: float) -> bool:
        """再侧挤 add 进这条车道放不放得下：总量不超过一条带，南侧（起点来料一半 + 侧挤的）不超过半条带。"""
        cap = self._cap()
        south = max(0.0, ln.supply - ln.merged) / 2 + ln.merged
        return ln.supply + add <= cap + EPS and south + add <= cap / 2 + EPS

    def _chunks(self, lay: Layout, rate: float, out: float) -> int:
        """这个模块要拆成几份：传送带口超过一条带（混合带、两种物品共用的带按半条算），或单模块做不到 rate。"""
        cap = self._cap()
        x_two = any(p.name == "x_east" for p in lay.ports)
        load = 0.0
        for p in lay.ports:
            if any(self.data.is_fluid(i) for i in p.items):
                continue
            if len(p.items) > 1:
                for it in p.items:
                    load = max(load, float(p.split.get(it, p.rate / len(p.items))) / (cap / 2))
            elif (x_two and p.name.startswith("x_")) or p.name.startswith("y_"):
                load = max(load, p.rate / (cap / 2))
            else:
                load = max(load, p.rate / cap)
        k = math.ceil(load - 1e-6)
        if EPS < out < rate - 1e-6:
            k = max(k, math.ceil(rate / out - 1e-6))
        return max(1, k)

    def _split(self, what: str, k: int, rate: float) -> None:
        self.warnings.append(f"{what} {rate:.2f}/s 超过一条带或单模块上限，拆成 {k} 个模块，各 {rate / k:.2f}/s")

    def _lane_steps(self, items: Any, keys: dict[str, str] | None = None) -> list[str]:
        """items 的车道由哪些步骤产出；走专用车道的输入只算它那条专用车道。"""
        keys = keys or {}
        return sorted({ln.step for i in items for ln in self.lanes.get(i, [])
                       if ln.step and (ln.key == keys[i] if i in keys else not ln.key)})

    def _shared(self, item: str) -> bool:
        """自给块模式下这个物品上不上公共车道。科技包只给研究中心吃，一律走公用车道（总线上有就拿）。"""
        if item in SHARED_ITEMS or item in self.data.raw_resources() or item in self.data.lab_inputs:
            return True
        if self._planet() == "fulgora" and (item in FULGORA_SCRAP_ITEMS or item in FULGORA_SECONDARY_MAP):
            return True
        rn = recipe_for(item, self.data)
        return rn is not None and "smelting" in self.data.recipes[rn].categories

    def _owner(self) -> str:
        self._nown += 1
        return f"k{self._nown}"

    @staticmethod
    def _ref(ln: _Lane | None) -> dict[str, Any] | None:
        """车道在执行时怎么找：总线已有车道按编号，本计划新开的按开出它的步骤。"""
        if ln is None or ln.key:
            return None
        if ln.index is not None:
            return {"lane": ln.index}
        return {"step": ln.step} if ln.step else None

    def ensure(self, item: str, rate: float, depth: int, final: bool = False,
               owner: str | None = None) -> tuple[str | None, dict[str, Any] | None]:
        """保证 item 有 rate/s 的供给。返回 (专用车道键, 公用车道的引用)：owner 给了、物品不公用时新建专用产线，
        返回它的键；否则返回消费者该接哪条公用车道（规划时的记账，执行时总线照这个接，不另挑）。"""
        if depth > MAX_DEPTH:
            raise PlanError(f"规划层数超过 {MAX_DEPTH} 层（{item}），多半是配方成环")
        if depth == 0 and final and not self._consolidating:
            self._root_ensure = (item, rate)
        if item in PLATFORM_ONLY and self._planet() != "space-platform":
            vss = self.data.vanilla_space_science()
            short = rate if final else self._take(item, rate)
            took = None if final else self._took
            if short <= EPS:
                return None, self._ref(took)
            if vss is None:
                have = sum(ln.spare for ln in self.lanes.get(item, []))
                raise PlanError(f"{item} 只能在太空平台上做（配方要零重力），总线上只剩 {have:.3g}/s、要 {rate:.3g}/s："
                                "先建白瓶平台和着陆台（plan_platform('science')），或者少放几台研究中心")
            self._vanilla_white_science(short, depth, vss)  # type: ignore[attr-defined]
            return None, self._ref(self._last_add.get(item))
        step_lim = MAX_STEPS * 4 if (not self._consolidated and self._root_ensure is not None) else MAX_STEPS
        if len(self.steps) > step_lim:
            raise PlanError(f"规划超过 {MAX_STEPS} 步（排到 {item}），目标产率太高，降低产率或分几次规划")
        key: str | None = None
        if (owner and self.ctx.blocks and not final and not self._shared(item)
                and self.ctx.reuse.get(item, 0.0) <= EPS and not self.data.is_fluid(item)):
            key = f"{self._pid}/{owner}:{item}"
        short = rate if final or key else self._take(item, rate)
        took = None if final or key else self._took
        if short <= EPS:
            return None, self._ref(took)
        dispatch_short = short
        if not final and not key and self._shared(item):
            if item in self._demand_hints and not self._fresh:
                hint = self._demand_hints.pop(item)
                cap = self._cap()
                if short <= cap + EPS:
                    target = max(short, min(hint, cap))
                    if target > short + EPS:
                        self._extra_spare[item] = target - short
                        dispatch_short = target
            self._shared_new_count[item] = self._shared_new_count.get(item, 0) + 1
            self._shared_new_demand[item] = self._shared_new_demand.get(item, 0.0) + dispatch_short
        self._last_add.pop(item, None)
        self._keys.append(key)
        self._stack.add(item)
        try:
            self._dispatch(item, dispatch_short, depth, final)
        finally:
            self._extra_spare.pop(item, None)
            self._stack.discard(item)
            self._keys.pop()
        if key:
            return key, None
        last = self._last_add.get(item)
        if took is not None and last is not None and last is not took:
            # 补缺口的新产线（按整台机器向上取整）并不进原车道、另开了一条：取料口只接一条车道，
            # 改成整口从新车道拿，原车道上先拿走的余量还回去
            prev = rate - short
            took.spare += prev
            last.spare -= prev
            if last.spare < -1e-6:
                self.warnings.append(f"{item} 补缺口的产线另开了车道，余量差 {-last.spare:.3f}/s")
            took = last
        return None, self._ref(took or last)

    def _sa_kind_for(self, cats: list[str], rn: str | None = None) -> tuple[str, str] | None:
        """若配方类别需要（或偏好）Space Age 特种机器，返回 (step_kind, machine_name)。"""
        cset = set(cats)
        if "captive-spawner-process" in cset:
            return ("sa_captive_spawner", "captive-biter-spawner")
        requires_sa = not (cset & VANILLA_CRAFT_CATS)
        prefer_sa = self.ctx.use_sa_machines or self._planet() != "nauvis"
        if not requires_sa and not prefer_sa:
            return None
        r_obj = self.data.recipes.get(rn) if rn else None
        n_solids = sum(1 for a in r_obj.ingredients if a.type == "item") if r_obj is not None else 0
        for cat, kind, mach in (
            ("metallurgy", "sa_foundry", FOUNDRY),
            ("electromagnetics", "sa_emp", EMP),
            ("organic", "sa_biochamber", BIOCHAMBER),
            ("cryogenics", "sa_cryo", CRYO),
        ):
            if cat in cset and mach in self.data.sa_machines:
                # 生物室模板最多支持 2 种固体输入；若配方同时兼容组装机（如 5 料 biochamber），回退到多原料组装
                if kind == "sa_biochamber" and n_solids > 2 and (cset & VANILLA_CRAFT_CATS):
                    continue
                if kind in ("sa_foundry", "sa_emp", "sa_cryo") and n_solids > 6 and (cset & VANILLA_CRAFT_CATS):
                    continue
                return (kind, mach)
        return None

    def _dispatch(self, item: str, short: float, depth: int, final: bool) -> None:
        if self.data.is_fluid(item):
            raise PlanError(f"{item} 是流体，不能上传送带总线（原油、水等流体由产线管线口直接接）")
        planet = self._planet()
        reuse = self.ctx.reuse.get(item, 0.0)
        if reuse > EPS and not final and item not in self._solid_raws():
            got = min(reuse, short)
            self.ctx.reuse[item] = reuse - got
            sid = self._sid("ext")
            self.steps.append(PlanStep(id=sid, kind="external_lane",
                                       title=f"接入现有 {item} {got:.2f}/s 到总线（玩家 TAP 或别的领地车道）",
                                       item=item, rate=got, outputs={item: got}, params={"item": item, "rate": got}))
            self._add_lane(item, got, got, sid)
            short -= got
            if short <= EPS:
                return
        # Fulgora 无铁/铜/煤/石矿：12 种废料原生掉落走统一废料分拣枢纽，二次基础中间品走废料二次回收（零假矿）
        if planet == "fulgora":
            if item in FULGORA_SCRAP_ITEMS:
                self._scrap_recycler(item, short, depth)  # type: ignore[attr-defined]
                return
            sec_src = FULGORA_SECONDARY_MAP.get(item)
            if sec_src is not None and sec_src not in self._stack:
                self._secondary_recycler(item, sec_src, short, depth)  # type: ignore[attr-defined]
                return
        if item in self._solid_raws():
            self._raw_lane(item, short)  # type: ignore[attr-defined]
            return
        if item in AG_CROPS:
            can_grow = (planet == "gleba") or (item == "wood" and planet == "nauvis")
            if not final and not can_grow:
                origin_p = "Gleba" if item != "wood" else "Nauvis/Gleba"
                self.warnings.append(f"{item} 仅在 {origin_p} 种植，在 {planet} 上按星际进口车道处理（需着陆台送入 {short:.2f}/s）")
                self._raw_lane(item, short)  # type: ignore[attr-defined]
                return
            self._ag_farm(item, short, depth)  # type: ignore[attr-defined]
            return
        if item in SCRAP_SOURCED:
            if not final and planet != "fulgora" and planet != "nauvis":
                self.warnings.append(f"{item} 源自 Fulgora 废料回收，在 {planet} 上按星际进口车道处理（需着陆台送入 {short:.2f}/s）")
                self._raw_lane(item, short)  # type: ignore[attr-defined]
                return
            self._scrap_recycler(item, short, depth)  # type: ignore[attr-defined]
            return
        if item in (U235, U238):
            self._uranium(item, short, depth)  # type: ignore[attr-defined]
            return
        if item == "solid-fuel":
            sf_map = {"gas": "solid-fuel-from-petroleum-gas", "light": "solid-fuel-from-light-oil",
                      "heavy": "solid-fuel-from-heavy-oil"}
            rn = sf_map.get(self.ctx.solid_fuel, "solid-fuel-from-petroleum-gas")
            if rn not in self.data.recipes:
                rn = self._recipe_for(item)
        else:
            rn = self._recipe_for(item)
        if rn is None:
            raise PlanError(f"没有能生产 {item} 的配方")
        if not final and planet != "nauvis" and not self.data.recipe_allowed_on(rn, self.ctx.surface):
            self.warnings.append(f"{item}（配方 {rn}）不满足 {planet} 表面条件，按星际进口车道处理（需着陆台送入 {short:.2f}/s）")
            self._raw_lane(item, short)  # type: ignore[attr-defined]
            return
        r = self.data.recipes[rn]
        # 多产物化学/低温配方（如 ammoniacal-solution-separation 产出 ice + ammonia）直接走低温厂
        if rn == "ammoniacal-solution-separation" and CRYO in self.data.sa_machines:
            self._sa_machine("sa_cryo", CRYO, item, rn, short, depth)  # type: ignore[attr-defined]
            return
        # 多固体产物有机配方（如 yumako-processing / jellynut-processing / iron-bacteria / copper-bacteria）直接走生物室
        so_outs = [p for p in r.products if p.type == "item"]
        if len(so_outs) > 1 and "organic" in r.categories and BIOCHAMBER in self.data.sa_machines:
            self._sa_machine("sa_biochamber", BIOCHAMBER, item, rn, short, depth)  # type: ignore[attr-defined]
            return
        # fish-breeding（raw-fish 自催化）直接走生物室
        if rn == "fish-breeding" and BIOCHAMBER in self.data.sa_machines:
            self._sa_machine("sa_biochamber", BIOCHAMBER, item, rn, short, depth)  # type: ignore[attr-defined]
            return
        sa = self._sa_kind_for(r.categories, rn)
        if sa is not None:
            kind, mach = sa
            if kind == "sa_captive_spawner":
                self._sa_captive_spawner(short, depth)  # type: ignore[attr-defined]
            else:
                self._sa_machine(kind, mach, item, rn, short, depth)  # type: ignore[attr-defined]
            return
        if self.ctx.oil_block and self._is_fluid_recipe(rn):  # type: ignore[attr-defined]
            self._fluidmod(item, rn, short, depth)  # type: ignore[attr-defined]
        elif set(r.categories) & CHEM_CATS:
            self._chem(item, rn, short, depth)  # type: ignore[attr-defined]
        elif "rocket-building" in r.categories:
            self._silo(item, rn, short, depth)  # type: ignore[attr-defined]
        elif "smelting" in r.categories and item == "steel-plate":
            self._steel(short)  # type: ignore[attr-defined]
        elif "smelting" in r.categories:
            self._smelting(item, short)  # type: ignore[attr-defined]
        elif item == "electronic-circuit":
            self._circuit(short, depth)  # type: ignore[attr-defined]
        else:
            self._module(item, short, depth, final=final)  # type: ignore[attr-defined]

    def _feeds(self, ins: dict[str, float], depth: int) -> dict[str, Any]:
        """消费者保证各输入的供给；返回 {"keys": 走专用车道的输入 {物品: 车道键}, "from": 公用车道输入 {物品: 引用}}。"""
        own = self._owner()
        keys: dict[str, str] = {}
        froms: dict[str, dict[str, Any]] = {}
        for it, v in sorted(ins.items()):
            if it in HAND_ITEMS and (it == "wood" or self._recipe_for(it) is None or it in self._stack):
                msg = f"{it} 没有配方（砍树/钓鱼得来），产线的 {it} 口是外部口，要自己送 {v:.2f}/s"
                if msg not in self.warnings:
                    self.warnings.append(msg)
                continue
            if it in SA_EXTERNAL_ITEMS:
                msg = f"{it} 需由太空平台收集或反应堆回收，产线的 {it} 口保留为外部口（需 {v:.3f}/s）"
                if msg not in self.warnings:
                    self.warnings.append(msg)
                continue
            if it in self._stack:
                msg = f"{it} 为闭环催化/自供物料（{v:.3f}/s），产线入口保留为本地回流/启动种子口"
                if msg not in self.warnings:
                    self.warnings.append(msg)
                continue
            k, ref = self.ensure(it, v, depth + 1, owner=own)
            if k:
                keys[it] = k
            elif ref:
                froms[it] = ref
        return {"keys": keys, "from": froms}

    def _group_blocks(self) -> None:
        """同一块的产线排在一起：不碰专用车道的步骤（公用车道的冶炼、电路、塑料……）先建，
        专用车道的生产方和消费者（以及依赖它们的步骤）保持原来的相对顺序排在后面，专用车道就短。"""
        block: set[str] = set()
        for s in self.steps:
            if s.params.get("_lane_key") or s.params.get("_tap_keys") or any(d in block for d in s.needs):
                block.add(s.id)
        if block:
            self.steps = [s for s in self.steps if s.id not in block] + [s for s in self.steps if s.id in block]

    def _add_lane(self, item: str, supply: float, used: float, sid: str) -> None:
        """新产线的产物并进放得下的同物品车道（和 BusManager._connect_feed 同一规则），否则另开一条。
        从总线取料、机器产能远超记账供给的产线出口装限速器，按记账供给 × METER_SLACK 放行
        （记账供给里没被这个消费者用掉的部分照样留给后面的消费者）。"""
        cap = self._caps.pop(sid, None)
        if cap is not None and self.ctx.meter_mid and self.can_meter and (m := meter_for(cap, supply)) is not None:
            st = next((x for x in self.steps if x.id == sid), None)
            if st is not None:
                st.params["_meter_rate"] = m
        lanes = self.lanes.setdefault(item, [])
        key = self._keys[-1] if self._keys else None
        fits = [ln for ln in lanes if ln.key == key and self._fits(ln, supply)
                and not (self._fresh and ln.index is not None)]
        top = None if key else self._topup.pop(item, None)
        if top is not None and any(ln is top for ln in fits):
            lane = top
        elif fits:
            lane = max(fits, key=lambda ln: ln.spare)
        else:
            lane = _Lane(item=item, spare=0.0, step=sid, key=key)
            lanes.append(lane)
        self._last_add[item] = lane
        if lane.supply > EPS:
            lane.merged += supply
            ref = self._ref(lane)
            if ref and self.ctx.blocks:
                # 并进已有车道：执行时也并进这一条（总线按余量挑的话，建造顺序变了会挑到别的）
                st = next((x for x in self.steps if x.id == sid), None)
                if st is not None:
                    st.params["_feed_to"] = ref
        lane.supply += supply
        extra = self._extra_spare.get(item, 0.0)
        if extra > EPS:
            give = min(extra, used)
            used -= give
            self._extra_spare[item] = extra - give
        lane.spare += max(0.0, supply - used)

    def _finish(self, step: PlanStep, lay: Layout, taps: dict[str, Any] | None = None) -> PlanStep:
        key = self._keys[-1] if self._keys else None
        if key and step.item and key.endswith(f":{step.item}"):
            step.params["_lane_key"] = key
            lay.info["lane_key"] = key
        if taps and taps.get("keys"):
            step.params["_tap_keys"] = dict(taps["keys"])
            lay.info["tap_keys"] = dict(taps["keys"])
        if taps and taps.get("from") and self.ctx.blocks:
            step.params["_tap_from"] = dict(taps["from"])
        if step.inputs and step.item and step.kind in BUS_KINDS:
            # 专用车道也算：车道从生产方铺到消费者，几十格也能存几百件（地基 50 格 ≈ 200 块 ≈ 4000 钢板）
            cap = lay_capacity(lay, step.item, self.data)
            if step.kind == "circuit":
                cap = min(cap, float(lay.info["rate"]))   # 绿板直插受机械臂吞吐限制，模板算的产率就是实际上限
            self._caps[step.id] = cap
        step.entities = len(lay.entities)
        step.bom = _bom(lay)
        step.power_kw = _power_kw(lay, self.data)
        step.warnings = list(lay.warnings)
        step.external = [{"port": p.name, "items": list(p.items), "rate": round(p.rate, 3),
                          "split": {k: round(v, 4) for k, v in p.split.items()}} for p in lay.ports
                         if p.kind == "in" and (
                             p.external or len(p.items) != 1 or p.items[0] in HAND_ITEMS
                             or p.items[0] in SA_EXTERNAL_ITEMS
                             or (p.items[0] not in step.inputs and not p.external)
                         )]
        self.steps.append(step)
        return step

    def _solid_raws(self) -> set[str]:
        return {r for r in self.data.raw_resources() if not self.data.is_fluid(r)}

    def _bus_items(self) -> list[str]:
        plates = {n for n, r in self.data.recipes.items() if "smelting" in r.categories
                  for p in r.products if p.name == n}
        # 化工厂/流体/离心机产物不上组装机内部链，一律走总线车道
        cats = {"chemistry", "crafting-with-fluid", "centrifuging"}
        special = {p.name for r in self.data.recipes.values() if set(r.categories) & cats
                   for p in r.products if p.type == "item"}
        # Space Age 特种机器专属产物（普通组装机做不了的）也走总线车道；
        # 绝不把齿轮/铜线/管子/低密度结构等原版组装机能做的物品因铸造厂替代配方而强行拆出组装机链！
        vanilla_asm = {p.name for r in self.data.recipes.values()
                       if set(r.categories) & {"crafting", "advanced-crafting"}
                       for p in r.products if p.type == "item"}
        sa_special = {p.name for r in self.data.recipes.values()
                      if (set(r.categories) & SA_ONLY_CATS) and not (set(r.categories) & VANILLA_CRAFT_CATS)
                      for p in r.products if p.type == "item" and p.name not in vanilla_asm}
        sa_bus = AG_CROPS | SCRAP_SOURCED | SA_EXTERNAL_ITEMS | {
            "yumako-mash", "jelly", "yumako-seed", "jellynut-seed", "spoilage",
            "iron-bacteria", "copper-bacteria", "ice", "nutrients", "lithium", "lithium-plate",
            "tungsten-carbide", "tungsten-plate", "holmium-plate", "carbon",
        }
        if self._planet() == "fulgora":
            sa_bus = sa_bus | FULGORA_SCRAP_ITEMS | set(FULGORA_SECONDARY_MAP)
        return sorted(set(self.lanes) | plates | special | sa_special | sa_bus)

    def step_by_id(self, sid: str) -> PlanStep:
        return next(s for s in self.steps if s.id == sid)
