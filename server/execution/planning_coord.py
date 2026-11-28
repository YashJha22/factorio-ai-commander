"""L8 规划协调服务（PlanningCoordinator）：全链生产/核电/科技研究规划、电网余量、矿区预检与车道实测。"""

from __future__ import annotations

import time
from typing import Any

from server.core.utils import CommandError
from server.execution.types import log
from server.planning.models import POWER_SOURCES, PlanContext
from server.rules.gamedata import lua_list
from server.perception.lane_audit import LaneReal, average, feed_boxes, lane_notes, lane_real
from server.planning import Plan, PlanContext, PlanError, PlanStep, Planner, compile_exec_units, make_plan
from server.geometry.solver import SolverError
from server.geometry.templates.lab_chain import MAX_PACKS as LAB_MAX_PACKS
from server.operations.terrain_ops import add_terrain_step
from server.geometry.upgrade_math import POWER_HEADROOM, power_capacity_w


MALL_PRODUCT = "mall:bus"
MALL_SEED_PRODUCT = "mall:bus:seed"
MALL_DISTRICT_WIDTH = 400   # 完整建材街单独开的领地宽度（默认领地 240 格放不下整条街）
MALL_SITE_TRIES = 3         # 新领地要炸悬崖（炸药没研究）就换地方，最多试几次
# 种子建材街：只造传送带和机械臂，成品箱多存（完整建材街本身就要几百节带、几十个机械臂）
BUS_MALL_SEED: dict[str, tuple[float, int]] = {
    "transport-belt": (0.5, 12),
    "inserter": (0.15, 4),
}
# 总线建材街默认清单：物品 → (产率 件/秒, 成品箱限几格)。产率小：建材是攒着用的，箱子满了产线就停
BUS_MALL_DEFAULT: dict[str, tuple[float, int]] = {
    "transport-belt": (0.5, 4),
    "underground-belt": (0.05, 2),
    "splitter": (0.02, 1),
    "inserter": (0.15, 2),
    "fast-inserter": (0.05, 1),
    "long-handed-inserter": (0.03, 1),
    "assembling-machine-1": (0.03, 1),
    "electric-mining-drill": (0.03, 1),
    "stone-furnace": (0.05, 1),
    "pipe": (0.05, 1),
}
# 原料不能从总线自动来的（小电线杆要木头）：不进建材街，仍由角色手搓
BUS_MALL_HAND_ONLY = frozenset({"small-electric-pole", "wooden-chest"})


class PlanningCoordinator:
    def __init__(self, rt: Any) -> None:
        self.rt = rt

    """生产/核电/研究规划入口、规划上下文采样、电网/矿区预检与车道余量测量。"""

    def plan_production(self, product: str, rate: float, reuse: bool = True, labs: int = 0,
                        mine: bool = True, modules: str = "none", measure: bool = True,
                        power: str = "steam", beacons: bool = False, furnace: str | None = None,
                        oil_source: str = "crude", solid_fuel: str = "gas") -> dict[str, Any]:
        """规划整条链：研究 → 电力 → 冶炼 → 中间品 → 目标，返回步骤与缺口；不施工。

        modules：组装机/电炉/绿板/炼油/流体产线的插件策略 none/speed/prod/efficiency（只用配方已解锁的插件，台数按插件效果算）。
        beacons：组装机阵列、电炉冶炼/炼钢和流体模块带插件塔（没研究时自动排进前置研究）。
        furnace：强制熔炉档位（如 electric-furnace；不填时开插件/插件塔且已解锁电炉则自动用电炉）。
        oil_source：crude 原油炼油（默认）或 coal 煤炭液化炼油块。
        solid_fuel：gas（石油气，默认）/ light（轻油）/ heavy（重油）固体燃料配方。
        measure：先实测总线公用车道的真余量（采样供料产线状态，约 10 秒），车道余量取 min(账面, 实测)。"""
        ctx, notes, pid = self._plan_ctx(reuse, mine, modules, measure, power, beacons=beacons, furnace=furnace,
                                         oil_source=oil_source, solid_fuel=solid_fuel)
        try:
            plan = make_plan(ctx, product, rate, pid, labs)
        except (PlanError, SolverError) as ex:
            raise CommandError(str(ex)) from ex
        self._attach_tap_positions(plan)
        plan.warnings = notes + self._check_ores(plan) + plan.warnings
        add_terrain_step(self.rt.operations_context(), plan)
        plan.district_id = self.rt.active_district_id   # 记下计划所属领地，执行时切回这里
        self.rt.plans[pid] = plan
        self.rt._save()
        out = plan.brief()
        avail = sorted(m for m in self.rt.data.modules if self.rt.tech.recipe_enabled(m))
        if avail or modules != "none" or beacons:
            out["modules"] = {"policy": modules, "beacons": beacons, "available": avail}
        return out

    def plan_bus_mall(self, items: list[str] | None = None, reuse: bool = True, mine: bool = True,
                      measure: bool = True, power: str = "steam", seed: bool = False) -> dict[str, Any]:
        """总线建材街（不施工）：每种建材按小产率建产线（从总线取板子/中间品，缺的整条链补上），成品送进总线下
        普通铁箱（限格，满了产线自然停）。角色施工缺这些建材时自动去成品箱取，不再手搓（建材街没建成前除外）。
        items 不填按默认清单（只取已解锁配方、原料能从总线/矿区来的）。

        seed=True：种子建材街，只造传送带和机械臂（成品箱多存），建它要手搓的料最少；建好后再规划完整建材街，
        扩建用的传送带和机械臂从种子街取（2026-11-28 用户定：先建小种子街，不一次手搓整条建材街）。
        两期都用普通机械臂（建材街产量低，用不着快速机械臂，第一次手搓省料）。"""
        product = MALL_SEED_PRODUCT if seed else MALL_PRODUCT
        blocking = {MALL_SEED_PRODUCT, MALL_PRODUCT} if seed else {MALL_PRODUCT}
        for p in self.rt.all_plans().values():
            if p.product in blocking:
                kind = "种子建材街" if p.product == MALL_SEED_PRODUCT else "建材街"
                raise CommandError(f"已经有{kind}计划 {p.id}：用 execute_plan(plan_id='{p.id}') 继续建，不要再规划一份")
        catalog = BUS_MALL_SEED if seed else BUS_MALL_DEFAULT
        want = list(items) if items else list(catalog)
        unknown = [it for it in want if it not in self.rt.data.recipes]
        if unknown:
            raise CommandError(f"没有这些物品的配方：{unknown}")
        locked = [it for it in want if not self.rt.tech.recipe_enabled(it)]
        no_auto = [it for it in want if it in BUS_MALL_HAND_ONLY]
        cargo = {it: catalog.get(it, BUS_MALL_DEFAULT.get(it, (0.05, 1)))[0]
                 for it in want if it not in locked and it not in no_auto}
        if not cargo:
            raise CommandError(f"清单里没有能自动生产的建材（未解锁：{locked}，原料不在总线上：{no_auto}）")
        bars = {it: catalog.get(it, BUS_MALL_DEFAULT.get(it, (0.05, 1)))[1] for it in cargo}
        # 整条建材街放进一个单独开的宽领地，在空总线上规划（冶炼、采矿一并规划，自成一体，不依赖别处的板子车道）。
        # 实机 2026-11-28：完整建材街比默认领地（240 格）还宽，施工途中溢出两次，成品箱被挤到 bus-5，
        # 和 bus-4 的建材产线断开，10 种建材全部到不了成品箱
        prev = self.rt.active_district_id
        fresh: str | None = None
        abandoned: list[str] = []
        title = (f"种子建材街（{len(cargo)} 种建材进成品箱，建好后再扩建完整建材街）" if seed
                 else f"建材街（{len(cargo)} 种建材进成品箱）")
        try:
            for _attempt in range(MALL_SITE_TRIES if not seed else 1):
                fresh = None
                if not seed and hasattr(self.rt, "allocate_overflow_district"):
                    if self.rt.active_district_id != prev:
                        self.rt.switch_district(prev)
                    try:
                        fresh = str(self.rt.allocate_overflow_district(width=MALL_DISTRICT_WIDTH)["district_id"])
                    except Exception as ex:  # noqa: BLE001 - 开不出新领地就在当前领地规划（可能溢出）
                        log.warning("建材街开新领地失败，在当前领地规划：%s", ex)
                ctx, notes, pid = self._plan_ctx(reuse, mine, "none", measure, power)
                if "inserter" in self.rt.data.inserters:
                    ctx.inserter_tier = "inserter"
                try:
                    plan = Planner(ctx).plan_depot(cargo, 0, bars, pid, title=title, chest="iron-chest", mall=True)
                except (PlanError, SolverError) as ex:
                    raise CommandError(str(ex)) from ex
                add_terrain_step(self.rt.operations_context(), plan)
                blocked = [st for st in plan.steps if st.kind == "terrain" and st.status == "waiting_research"]
                if fresh is None or not blocked:
                    break
                # 新领地要炸悬崖、炸药没研究：整条街会卡在第一步（实机 2026-11-28）。这块地留着占位（免得下次又选中），换个地方
                abandoned.append(fresh)
                log.warning("建材街领地 %s 要先炸悬崖（%s），换个地方", fresh, blocked[0].title)
            link_note = self._prefer_grid_link(plan) if fresh is not None else ""
            if ctx.capability is not None:
                compile_exec_units(plan, ctx.capability)
            plan.product = product
            plan.district_id = self.rt.active_district_id
            self._attach_tap_positions(plan)
            skipped = ([f"未解锁、先不造：{locked}"] if locked else []) + \
                ([f"原料不在总线上（如木头）、仍由角色手搓：{no_auto}"] if no_auto else [])
            tail = ("种子街建好后用 plan_factory(goal_type='mall', spec={'tier': 'bus'}) 规划完整建材街，扩建用的传送带和机械臂从种子街取"
                    if seed else "建好后角色施工缺这些建材会先去成品箱取，不够就等产线出货，不再手搓；成品箱满了产线自然停")
            if not seed and not self.rt.mall_stock():
                tail += "；目前还没有作坊，这一期的建材全靠手搓：建议先建种子作坊（tier='bus_seed'）"
            head = ([f"整条建材街放在单独开的领地 {fresh}（{MALL_DISTRICT_WIDTH} 格宽），冶炼采矿一并建，不依赖别处的板子"]
                    if fresh is not None else []) + ([link_note] if link_note else []) + \
                ([f"领地 {abandoned} 要先炸悬崖（炸药没研究），弃用"] if abandoned else [])
            plan.warnings = head + notes + skipped + self._check_ores(plan) + [tail] + plan.warnings
            self.rt.plans[pid] = plan
            self.rt._save()
        finally:
            if fresh is not None and self.rt.active_district_id != prev:
                self.rt.switch_district(prev)
        out = plan.brief()
        out["mall_items"] = {it: {"rate": r, "stacks": bars[it]} for it, r in cargo.items()}
        if fresh is not None:
            out["district"] = fresh
        return out

    def _prefer_grid_link(self, plan: Plan) -> str:
        """新领地没接电网时规划器会自建电站（锅炉、蒸汽机作坊不造、只能手搓，还要一条采煤线）。主电网余量够这条计划用时，
        把“建电站 + 给电站采煤”换成计划末尾一步“从主电网拉电线杆接过来”（实机 2026-11-28 建材街）。返回说明，没换返回空串。"""
        pw = [st for st in plan.steps if st.kind == "power" and st.params.get("boilers")]
        if not pw:
            return ""
        budget = self._power_budget()
        cap = power_capacity_w(budget, self.rt.data) if budget else 0.0
        spare = cap * POWER_HEADROOM - float(budget.get("use_w") or 0.0) if cap > 0 else 0.0
        need = sum(float(st.params.get("boilers") or 0) * 1.8e6 for st in pw)
        if spare < need:
            return ""
        ids = {st.id for st in pw}
        drop = ids | {st.id for st in plan.steps if st.kind == "mining" and str(st.params.get("for")) in ids}
        plan.steps = [st for st in plan.steps if st.id not in drop]
        for st in plan.steps:
            st.needs = [n for n in st.needs if n not in drop]
        plan.steps.append(PlanStep(id="link-grid", kind="power", title="从主电网拉电线杆接过来（不另建电站）",
                                   params={"mode": "link", "max_gap": 400.0}))
        return f"主电网余量约 {spare / 1e6:.1f} MW，够用：不另建电站，建完后从主电网拉电线杆接过来"

    def plan_nuclear(self, target_mw: float = 160.0, reuse: bool = True, mine: bool = True,
                     measure: bool = True, reprocess: bool | None = None,
                     smart_fuel: bool = False) -> dict[str, Any]:
        """完整核电规划（阶段 D4，不施工）：铀矿硫酸采矿 → 离心机浓缩（带 U-238 防堵缓冲箱）→ 铀燃料棒 →
        总线导出 + 燃料送料带 → 总线外 40 MW（1×1）、160 MW（2×1）或 480 MW（2×2）核电站 + 自动接水口；
        已解锁乏燃料棒后处理（或显式 reprocess=True）时内置后处理离心机与防堵溢流箱并把回收 U-238 送回总线；
        smart_fuel=True 时启用 2.1 反应堆温度电路门控（T < 600℃ 才喂 1 根燃料棒）。"""
        ctx, notes, pid = self._plan_ctx(reuse, mine, "none", measure, power="steam")
        plan = self.rt.nuclear_compiler.compile_nuclear(
            ctx, plan_id=pid, target_mw=target_mw, reprocess=reprocess, smart_fuel=smart_fuel
        )
        self._attach_tap_positions(plan)
        plan.warnings = notes + self._check_ores(plan) + plan.warnings
        add_terrain_step(self.rt.operations_context(), plan)
        plan.district_id = self.rt.active_district_id   # 记下计划所属领地，执行时切回这里
        self.rt.plans[pid] = plan
        self.rt._save()
        return plan.brief()


    def _bus_powered(self) -> bool | None:
        """总线的电线杆在不在一张发过电的电网上：True / False；没有总线、老 Mod 不支持按杆子查时返回 None（照旧）。
        2.1.24 实机：同一张图上另开一条总线，全图发电量够，计划就没建电站，新总线的产线全是“无电力”。"""
        if self.rt.bm is None:
            return None
        st = self.rt.bm.state
        p = st.poles[0] if st.poles else None
        at = [p.x + 0.5, p.y + 0.5] if p is not None else [st.x0 + 0.5, st.geom.B + 2.5]
        try:
            r = self.rt.bridge.call("power_flow", {"at": at, "surface": self.rt.s.surface}) or {}
        except Exception:  # noqa: BLE001
            return None
        info = r.get("at")
        if not isinstance(info, dict):
            return None
        if info.get("missing"):
            return False if p is None else None
        return bool(info.get("produced"))

    def _plan_ctx(self, reuse: bool, mine: bool, modules: str,
                  measure: bool = True, power: str = "steam",
                  beacons: bool = False, furnace: str | None = None,
                  oil_source: str = "crude", solid_fuel: str = "gas") -> tuple[PlanContext, list[str], str]:
        """规划上下文（读游戏：可复用的产线、电网余量、流体余量、总线车道实测余量）、提醒、新计划编号。"""
        if power not in POWER_SOURCES:
            raise CommandError(f"power 只能是 {' / '.join(POWER_SOURCES)}，不是 {power}")
        if oil_source not in ("crude", "coal"):
            raise CommandError(f"oil_source 只能是 crude（原油）或 coal（煤炭液化），不是 {oil_source}")
        if solid_fuel not in ("gas", "light", "heavy"):
            raise CommandError(f"solid_fuel 只能是 gas / light / heavy，不是 {solid_fuel}")
        self.rt.refresh_game_data()
        reuse_map: dict[str, float] = {}
        notes: list[str] = []
        if reuse:
            reuse_map, notes = self._reusable_supply()
            remote, rnotes = self._remote_lane_supply()
            for item, rate in remote.items():
                reuse_map[item] = reuse_map.get(item, 0.0) + rate
            notes += rnotes
        power_ok = True
        try:
            pw = self.rt.bridge.call("power", {"surface": self.rt.s.surface}) or {}
            nets = lua_list(pw.get("networks"))
            power_ok = bool(nets) and float(pw.get("satisfaction", 0)) >= 0.9
            dry = int(pw.get("boilers_no_fuel") or 0)
            if not power_ok and dry:
                # 发电机组在但锅炉没煤：再建一座也一样没电，先让玩家送燃料
                power_ok = True
                notes.append(f"电力不足是因为 {dry}/{int(pw.get('boilers') or 0)} 台锅炉缺燃料，没有加建电站；先给锅炉送煤")
        except Exception:  # noqa: BLE001
            power_ok = False
        bus_powered = self._bus_powered()
        spare: dict[str, float] = {}
        for r in self.rt.supplier.recs.values():
            f = r.fluid
            if f and f.root == r.id and f.fluid not in ("crude-oil", "water"):
                spare[f.fluid] = spare.get(f.fluid, 0.0) + max(0.0, f.cap - f.load)
        budget = self._power_budget()
        spare_w: float | None = None
        cap_w = power_capacity_w(budget, self.rt.data) if budget else 0.0
        if cap_w > 0:
            spare_w = cap_w * POWER_HEADROOM - float(budget.get("use_w") or 0.0)
        if bus_powered is False:
            # 全图的发电够不够不算数：总线自己的电网没接到发电机上（新总线、离已有电站很远），按整条线配电站
            power_ok, spare_w = False, None
            notes.append("总线的电网还没接到任何发电机上（全图别处的电站不算），计划里先建一座电站")
        lane_spare: dict[int, float] = {}
        if measure and self.rt.bm is not None:
            try:
                real = self.measure_lanes()
            except Exception as ex:  # noqa: BLE001 - 老版本 Mod 没有 machine_flow；测不了就按账面
                log.warning("实测车道余量失败：%s", ex)
                real = {}
            lane_spare = {i: r.spare for i, r in real.items() if r.spare is not None}
            notes += lane_notes(real)
            # 测不了的（外部来料）再看带子上有没有货：沿车道起点往东采样全空，就是账面上的假供给，按 0 计
            # （实机 2026-11-28：主总线铁板车道 4 账面 7.19/s“有外部来料测不了”，带子上一块板都没有，
            # 绿瓶计划只规划了 0.94/s 铁冶炼，绿瓶线只出到 0.2/s）
            unknown = [i for i, r in real.items() if r.spare is None and "外部来料" in (r.why or "")]
            for i, n_items in self._lane_items(unknown).items():
                if n_items == 0:
                    lane_spare[i] = 0.0
                    r0 = real[i]
                    notes.append(f"车道 {i}（{r0.item}）账面余量 {r0.book:.3g}/s，但车道上没有货（外部来料没接上），按 0 供给规划")
        ctx = PlanContext(data=self.rt.data, tech=self.rt.tech, bus=self.rt.bm.state if self.rt.bm else None, reuse=reuse_map,
                          power_ok=power_ok, mine=mine, modules=modules, beacons=beacons, furnace=furnace,
                          fluid_spare=spare, grid=self._grid_load(budget), power_spare_w=spare_w,
                          lane_spare=lane_spare, power_source=power, oil_source=oil_source, solid_fuel=solid_fuel,
                          surface=self.rt.s.surface, capability=self.rt.capability_profile())
        pid = self._next_plan_id()
        return ctx, notes, pid

    def _next_plan_id(self) -> str:
        """生成不与已有计划及总线专用车道前缀冲突的新计划编号。"""
        used = {str(ln.key).split("/")[0] for ln in self.rt.bm.state.lanes if ln.key} if self.rt.bm else set()
        return self.rt.new_plan_id(used)


    def plan_research(self, tech: str, labs: int = 6, reuse: bool = True, mine: bool = True,
                      measure: bool = True, power: str = "steam") -> dict[str, Any]:
        """研究某项科技的研究中心阵列（不施工）：labs 台研究中心排成链，吃这项科技要的全部科技包（最多 6 种）；
        每种包按“labs × 每单位用量 / 每单位秒数”保证产率（不算研究速度加成，加成高时研究中心吃得更快，包不够就等），
        总线上有余量的直接拿，缺的建产线。白瓶只能从着陆台的车道拿，不够就报错。计划开头把这项科技排进研究队列。"""
        self.rt._ensure_live()
        self.rt._need_bus()
        t = self.rt.tech.techs.get(tech)
        if t is None:
            raise CommandError(f"没有科技 {tech}")
        if t.researched:
            raise CommandError(f"{tech} 已经研究完了")
        if not t.ingredients or t.seconds <= 0:
            raise CommandError(f"{tech} 不用科技包（触发式科技）")
        if labs <= 0:
            raise CommandError("labs 要大于 0")
        rates = {p: labs * n / t.seconds for p, n in t.ingredients.items()}
        max_packs = 12 if ("biolab" in self.rt.data.sa_machines and "biolab" in self.rt.tech.enabled) else LAB_MAX_PACKS
        if len(rates) > max_packs:
            raise CommandError(f"{tech} 要 {len(rates)} 种科技包（{sorted(rates)}），研究中心链最多接 {max_packs} 种")
        ctx, notes, pid = self._plan_ctx(reuse, mine, "none", measure, power)
        plan, rates = self.rt.research_compiler.compile_research(ctx, plan_id=pid, tech_name=tech, labs=labs)
        self._attach_tap_positions(plan)
        add_terrain_step(self.rt.operations_context(), plan)
        plan.warnings = notes + self._check_ores(plan) + plan.warnings
        plan.district_id = self.rt.active_district_id   # 记下计划所属领地，执行时切回这里
        self.rt.plans[pid] = plan
        self.rt._save()
        out = plan.brief()
        out["packs"] = {k: round(v, 4) for k, v in rates.items()}
        return out


    def _power_budget(self) -> dict[str, Any]:
        """Mod 的 power_budget（发电机组、锅炉数、用电建筑满载耗电）；拿不到返回 {}。"""
        try:
            return self.rt.bridge.call("power_budget", {"surface": self.rt.s.surface}) or {}
        except Exception as ex:  # noqa: BLE001 - 老版本 Mod 没有这个命令
            log.warning("power_budget 失败：%s", ex)
            return {}

    def _grid_load(self, budget: dict[str, Any] | None = None) -> tuple[float, float] | None:
        """(发电机组满载出力 W, 当前发电 W)：炼油块余气出口按它配蒸汽机台数。拿不到返回 None。"""
        if budget is None:
            budget = self._power_budget()
        if not budget:
            return None
        try:
            flow = self.rt.bridge.call("power_flow", {"surface": self.rt.s.surface}) or {}
        except Exception as ex:  # noqa: BLE001
            log.warning("读电网负载失败：%s", ex)
            return None
        cap = power_capacity_w(budget, self.rt.data)
        prod = sum(float(n.get("production_w") or 0.0) for n in lua_list(flow.get("networks")))
        return (cap, prod) if cap > 0 else None

    def _check_ores(self, plan: Plan) -> list[str]:
        """规划时就核对矿在不在附近，别等施工到一半才发现。"""
        need: set[str] = set()
        for s in plan.steps:
            if s.kind == "fluid" and any(e["items"] == ["crude-oil"] for e in plan.step(str(s.params["for"])).external):
                need.add("crude-oil")
            if s.kind != "mining":
                continue
            target = plan.step(str(s.params["for"]))
            for e in target.external:
                if e["port"] in s.params.get("ports", []):
                    need |= set(e["items"])
        oil: list[str] = []
        c = (float(self.rt.bm.state.x0), float(self.rt.bm.state.B)) if self.rt.bm else self.rt._center()
        if "crude-oil" in need:
            need.discard("crude-oil")
            try:
                cl = self.rt.fluids.oil_clusters((int(c[0]), int(c[1])))
                oil = [f"最近原油 {round(cl[0]['dist'])} 格"] if cl else ["1280 格内没有原油，原油管线会失败"]
            except Exception as ex:  # noqa: BLE001
                oil = [f"没能核对油田：{ex}"]
        if not need:
            return oil
        try:
            res = self.rt.bridge.call("scan_resources", {"center": {"x": c[0], "y": c[1]}, "radius": 512,
                                                      "names": sorted(need), "limit": 64, "surface": self.rt.s.surface}) or {}
        except Exception as ex:  # noqa: BLE001
            return [f"没能核对矿区：{ex}"]
        found: dict[str, float] = {}
        for cl in lua_list(res.get("clusters")):
            r = cl.get("resource")
            if r in need:
                found[r] = min(found.get(r, 1e9), float(cl.get("dist", 0)))
        out = [f"512 格内没有 {r} 矿，采矿送料会失败" for r in sorted(need - set(found))]
        if found:
            out.append("最近矿区：" + "，".join(f"{r} {round(d)} 格" for r, d in sorted(found.items())))
        return out + oil

    @staticmethod
    def _parse_tap_pos(raw: Any) -> tuple[float, float] | None:
        if isinstance(raw, dict) and "x" in raw and "y" in raw:
            return (float(raw["x"]), float(raw["y"]))
        if isinstance(raw, (list, tuple)) and len(raw) >= 2:
            return (float(raw[0]), float(raw[1]))
        return None

    def _attach_tap_positions(self, plan: Plan) -> None:
        """把 _reusable_supply 捕获的 [TAP:物品] 世界坐标写入对应 external_lane 步骤的 params['tap_pos']。"""
        taps = getattr(self.rt, "_tap_positions", None) or {}
        if not taps:
            return
        for step in plan.steps:
            if step.kind != "external_lane":
                continue
            item = str(step.params.get("item") or step.item or "")
            if item in taps and "tap_pos" not in step.params:
                px, py = taps[item]
                step.params["tap_pos"] = [px, py]

    def _remote_lane_supply(self) -> tuple[dict[str, float], list[str]]:
        """别的领地公用车道上实测有余量的物品（板子除外：本地冶炼比跨领地拉几百节带划算）。
        规划器把它们当外部来料开西端车道，建好后 supply_ports 从源车道接带过来
        （实机 2026-11-28：研究“自动化 2”没复用已有的红瓶/绿瓶，自带一整套红绿瓶产线）。"""
        snap = self.rt.store.snapshot(self.rt.s.surface)
        cands: dict[str, list[tuple[str, int]]] = {}
        for did, blob in snap.district_data.items():
            if did == self.rt.active_district_id or not isinstance(blob, dict) or not isinstance(blob.get("bus_state"), dict):
                continue
            for ln in blob["bus_state"].get("lanes") or []:
                item = str(ln.get("item") or "")
                if not item or ln.get("key") or ln.get("quota") or self._is_plate(item):
                    continue
                cands.setdefault(item, []).append((did, int(ln.get("index", -1))))
        if not cands:
            return {}, []
        real = self.rt.engine._real_lane_spare({d for v in cands.values() for d, _ in v})
        out: dict[str, float] = {}
        notes: list[str] = []
        for item, spots in cands.items():
            got = [(d, i, real[(d, i)]) for d, i in spots if real.get((d, i), 0.0) > 1e-6]
            if not got:
                continue
            out[item] = sum(r for _, _, r in got)
            notes.append(f"复用别的领地的 {item}：{'、'.join(f'{d} 车道 {i} 实测余量 {r:.3g}/s' for d, i, r in got)}"
                         "（规划成西端外部来料车道，建好后 supply_ports 从源车道接带）")
        return out, notes

    def _is_plate(self, item: str) -> bool:
        r = self.rt.data.recipes.get(item)
        return r is not None and "smelting" in r.categories

    def _reusable_supply(self) -> tuple[dict[str, float], list[str]]:
        """玩家现有产线里能匀出来的：只算打了 [TAP:物品] 标记、且净产量为正的物品；
        同时在 self._tap_positions 保留每个可复用物品的世界坐标 tap_pos 供执行阶段零破坏自动接线。"""
        self.rt._tap_positions: dict[str, tuple[float, float]] = {}
        tags = self.rt.read_map_tags()
        taps = lua_list(tags.get("taps"))
        if not taps:
            return {}, []
        audit = self.rt.audit_existing_factory()
        bal = audit.get("balance") or {}
        out: dict[str, float] = {}
        notes: list[str] = []
        on_bus = {ln.item for ln in self.rt.bm.state.lanes} if self.rt.bm else set()
        ref = (float(self.rt.bm.state.x0), float(self.rt.bm.state.B)) if self.rt.bm else self.rt._center()
        for t in taps:
            item = str(t.get("item") or "").strip()
            if not item:
                continue
            if item in on_bus:
                notes.append(f"{item} 已在总线上，TAP 不重复计入（体检盈余里含 AI 产线自己的产量）")
                continue
            net = float((bal.get(item) or {}).get("net", 0))
            if net > 0:
                out[item] = out.get(item, 0.0) + net
                pos = self._parse_tap_pos(t.get("pos"))
                if pos is not None:
                    prev_pos = self.rt._tap_positions.get(item)
                    if prev_pos is None or ((pos[0] - ref[0]) ** 2 + (pos[1] - ref[1]) ** 2
                                            < (prev_pos[0] - ref[0]) ** 2 + (prev_pos[1] - ref[1]) ** 2):
                        self.rt._tap_positions[item] = pos
                notes.append(f"复用玩家 {item}：净盈余 {net:.2f}/s（TAP {t.get('pos')}）")
            else:
                notes.append(f"{item} 有 TAP 标记但没有盈余，不复用")
        return out, notes

    def _lane_items(self, lanes: list[int], points: int = 10, step: int = 4) -> dict[int, int]:
        """沿车道起点往东每 step 格采样一次带子上的货件数（采样到的带子 0 节的车道不返回）。"""
        if not lanes or self.rt.bm is None:
            return {}
        st = self.rt.bm.state
        g = st.geom
        req = []
        for ln in st.lanes:
            if ln.index not in lanes:
                continue
            end = st.key_end(ln) if (ln.key or st.trimmed(ln)) else st.end_x
            xs = [x for x in range(ln.fc, max(ln.fc + 1, end), step)][:points]
            req.append({"id": str(ln.index), "positions": [{"x": x + 0.5, "y": g.lane_row(ln.index) + 0.5} for x in xs]})
        try:
            got = lua_list((self.rt.bridge.call("belt_saturation", {"lanes": req, "surface": self.rt.s.surface}) or []))
        except Exception as ex:  # noqa: BLE001 - 老 Mod 没这个接口就不判断
            log.warning("车道采样失败：%s", ex)
            return {}
        out: dict[int, int] = {}
        for b in got:
            if isinstance(b, dict) and int(b.get("sampled") or 0) > 0:
                out[int(b["id"])] = sum(int(v) for v in (b.get("items") or {}).values())
        return out

    def measure_lanes(self, samples: int | None = None, interval_s: float | None = None) -> dict[int, LaneReal]:
        """总线公用车道的账面余量和实测余量（server/lane_audit.py）：汇入车道的产线模块里，做这种物品的机器
        隔 interval_s 秒采样 samples 次状态，出料堵住的那部分产能算真余量。第一次采样一台机器都没找到就不再等。"""
        if self.rt.bm is None:
            return {}
        st = self.rt.bm.state
        boxes = feed_boxes(st)
        got: list[dict[str, dict[str, dict[str, float]]]] = []
        if boxes:
            ids = list(boxes)
            n = self.rt.s.lane_samples if samples is None else samples
            dt = self.rt.s.lane_sample_interval_s if interval_s is None else interval_s
            for i in range(max(1, n)):
                if i:
                    time.sleep(dt)
                res = self.rt.bridge.call("machine_flow", {"surface": self.rt.s.surface,
                                                        "boxes": [list(boxes[k]) for k in ids]}) or {}
                arr = lua_list(res.get("boxes"))
                smp = {mid: {it: v for it, v in items.items() if isinstance(v, dict)}
                       for mid, items in zip(ids, arr) if isinstance(items, dict)}
                got.append(smp)
                if i == 0 and not any(smp.values()):
                    break
        return lane_real(st, average(got))

    def lane_spare(self, samples: int | None = None, interval_s: float | None = None) -> dict[str, Any]:
        """看总线公用车道的账面余量和实测余量（规划时用两者取小）。"""
        real = self.measure_lanes(samples, interval_s)
        return {"lanes": [r.brief() for r in sorted(real.values(), key=lambda r: r.index)], "notes": lane_notes(real)}
