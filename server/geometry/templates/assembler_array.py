"""组装机阵列：双排组装机夹两条输入带，近端普通机械臂、远端长臂，外侧出料带。可以多段串联。

中间产物规则（阶段二定下的约定）：
- 一个产线模块占一个槽位，内部可以有若干“段”，自北向南排列；
- 第 1 段的输入来自主总线（X、Y 两条带，每条最多两种物品，两种时各占一侧车道）；第 1 段要的总线物品
  超过两种时，X 放不下的挪到 Y（第 1 段两排机器近端臂、长臂分别取 X 和 Y），一个模块最多吃四种；
- 第 k+1 段的 X 带只装第 k 段的产物（西排产物在一侧车道、东排产物在另一侧），Y 带是第 1 段 Y 带
  的直通延续（在段间用地下带穿过合流行），所以后面各段需要的总线物品都要放在 Y 上；
- 最后一段的两条出料带在底部合流，经最西侧的回程列向北送到模块顶部的输出口，再由总线接成新车道。
不满足这个形状的配方链（比如第 3 段还要第 1 段的产物）会被拒绝，并建议把该中间产物做成总线车道。

列（共 15 列）：
    0 回程 | 1 西出料带 | 2 西出料臂 | 3-5 西组装机 | 6 西内侧臂 | 7 X | 8 Y | 9 东内侧臂 | 10-12 东组装机 | 13 东出料臂 | 14 东出料带
每台组装机占 3 行：内侧第 1 行普通臂（取紧邻那条带）、第 2 行长臂（取隔一格那条带）、第 3 行电线杆。
顶部 4 行是入口区：X 的西侧物品从第 6 列下来、东侧物品从第 10 列下来，在第 3 行从两侧侧挤进 X；
Y 的两种物品从第 7、9 列下来在第 1 行侧挤进 Y；X 有东侧物品时 Y 在第 2→4 行走地下穿过。
"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field

from server.rules.gamedata import BEACON, GameData, bundled
from server.geometry.solver import SolveRequest, SolveResult, solve
from server.geometry.templates.base import E, N, S, W, Layout, Port

C_RET, C_OW, C_IOW, C_MW, C_IW, C_X, C_Y, C_IE, C_ME, C_IOE, C_OE = 0, 1, 2, 3, 6, 7, 8, 9, 10, 13, 14
WIDTH = 15
HEADER = 4


class Stage(BaseModel):
    west: str
    east: str | None = None          # None 表示与西排同一配方
    n_west: int = Field(ge=0)
    n_east: int = Field(ge=0)

    def recipes(self) -> list[str]:
        return [self.west] if self.east in (None, self.west) else [self.west, self.east]

    def east_recipe(self) -> str:
        return self.east or self.west


class ChainSpec(BaseModel):
    product: str
    rate: float
    stages: list[Stage]
    x_items: list[str] = Field(default_factory=list)
    y_items: list[str] = Field(default_factory=list)
    x_rates: dict[str, float] = Field(default_factory=dict)       # X 带上每种物品的需求（第 1 段）
    y_rates: dict[str, float] = Field(default_factory=dict)       # Y 带上每种物品的需求（其余各段）
    assembler: str = "assembling-machine-2"
    belt: str = "transport-belt"
    inserter: str = "inserter"
    long_inserter: str = "long-handed-inserter"
    out_inserter: str = "inserter"
    pole: str = "small-electric-pole"
    inserter_stack: int = 1
    modules: dict[str, list[str]] = Field(default_factory=dict)   # 配方 -> 每台组装机装的插件
    beacons: bool = False                                         # 两侧外排加插件塔（每 3 台组装机共用 1 座，每台恰好受 1 座影响）
    beacon_modules: list[str] = Field(default_factory=list)       # 每座插件塔装的 2 个插件
    max_height: int = Field(default=64, ge=24, description="单段组装机列超限时自动横向折行成多列并排")


class ChainError(ValueError):
    pass


def plan_chain(product: str, rate: float, bus_items: list[str], assembler: str | float = 0.75,
               belt: str = "transport-belt", inserter: str = "inserter", inserter_stack: int = 1,
               data: GameData | None = None, modules: str = "none",
               module_items: list[str] | None = None, beacons: bool = False,
               beacon_modules: list[str] | None = None) -> tuple[ChainSpec, SolveResult]:
    """用求解器结果切分成段，并按机械臂吞吐修正台数。modules/module_items 是插件策略和可用插件；beacons 开启两侧插件塔。"""
    data = data or bundled()
    bmods = (list(beacon_modules) if beacon_modules is not None
             else data.pick_beacon_modules(module_items or [], "efficiency" if modules == "efficiency" else "speed")
             if beacons else [])
    res = solve(SolveRequest(product=product, rate=rate, assembler=assembler, inputs=bus_items,
                             belt=data.belts[belt].items_per_s, inserter_stack=inserter_stack,
                             modules=modules, module_items=module_items or [],
                             beacons=1 if beacons and bmods else 0, beacon_modules=bmods), data)
    by_recipe = {s.recipe: s for s in res.steps}
    producer: dict[str, str] = {}
    for s in res.steps:
        for it in s.outputs:
            producer[it] = s.recipe
    final = next(s.recipe for s in res.steps if product in s.outputs)
    asm_names = {s.machine for s in res.steps}
    if len(asm_names) != 1 or data.machines[next(iter(asm_names))].type != "assembling-machine":
        raise ChainError(f"组装机阵列只能放组装机配方，这条链需要 {sorted(asm_names)}")

    stages_rev: list[list[str]] = [[final]]
    used = {final}
    while True:
        need: set[str] = set()
        for rn in stages_rev[-1]:
            for a in data.recipes[rn].ingredients:
                if a.name not in bus_items:
                    if a.name not in producer:
                        raise ChainError(f"{a.name} 既不在总线上也没有配方")
                    need.add(producer[a.name])
        if not need:
            break
        if need & used:
            raise ChainError(f"配方 {sorted(need & used)} 被多段需要，请把它的产物做成总线车道")
        if len(need) > 2:
            raise ChainError(f"一段最多两种配方，{sorted(need)} 太多，请把其中的中间产物做成总线车道")
        stages_rev.append(sorted(need))
        used |= need
    if used != set(by_recipe):
        raise ChainError(f"配方 {sorted(set(by_recipe) - used)} 不在链上")
    order = list(reversed(stages_rev))

    # 每段产物只能被下一段消耗
    for k, recs in enumerate(order[:-1]):
        outs = {p.name for rn in recs for p in data.recipes[rn].products}
        for later in order[k + 2:]:
            for rn in later:
                if outs & {a.name for a in data.recipes[rn].ingredients}:
                    raise ChainError(f"第 {k + 1} 段的产物被第 {order.index(later) + 1} 段使用，请改成总线车道")

    first_bus = sorted({a.name for rn in order[0] for a in data.recipes[rn].ingredients if a.name in bus_items})
    later_bus = sorted({a.name for recs in order[1:] for rn in recs for a in data.recipes[rn].ingredients
                        if a.name in bus_items})
    if len(later_bus) > 2:
        raise ChainError(f"后续各段需要 {later_bus}，Y 带最多两种")
    x_items, y_items = first_bus, later_bus
    if len(first_bus) > 2:
        # 第 1 段要三四种总线物品：X、Y 两条带各两条车道，第 1 段两排机器本来就能从两条带取料。
        # 后续段要的留在 Y；第 1 段独有的先放 X，放不下的按用量从大到小挪到 Y（只有一种时独占整条 Y）
        first_rate = {it: sum(by_recipe[rn].inputs.get(it, 0.0) for rn in order[0]) for it in first_bus}
        only = sorted((it for it in first_bus if it not in later_bus), key=lambda it: (-first_rate[it], it))
        move = max(0, len(only) - 2)
        if len(later_bus) + move > 2:
            raise ChainError(f"第 1 段需要 {first_bus}、后续各段需要 {later_bus}：X、Y 两条带最多四种")
        y_items = sorted(later_bus + only[:move])
        x_items = sorted(only[move:])
    elif not later_bus and len(first_bus) == 2:
        # 只有一段时，两种物品分到两条带上，各占整条带，吞吐更高
        x_items, y_items = first_bus[:1], first_bus[1:]
    x_rates: dict[str, float] = {}
    y_rates: dict[str, float] = {}
    for k, recs in enumerate(order):
        for rn in recs:
            for it, v in by_recipe[rn].inputs.items():
                if it in bus_items:
                    on_x = it in x_items and (k == 0 or it not in y_items)
                    tgt = x_rates if on_x else y_rates
                    tgt[it] = tgt.get(it, 0.0) + v

    stages: list[Stage] = []
    asm = next(iter(asm_names))
    for recs in order:
        if len(recs) == 1:
            n = by_recipe[recs[0]].machines
            stages.append(Stage(west=recs[0], n_west=math.ceil(n / 2), n_east=n // 2))
        else:
            stages.append(Stage(west=recs[0], east=recs[1], n_west=by_recipe[recs[0]].machines,
                                n_east=by_recipe[recs[1]].machines))
    use_b = bool(beacons and bmods and data.can_beacon(asm))
    spec = ChainSpec(product=product, rate=rate, stages=stages, x_items=x_items, y_items=y_items,
                     x_rates=x_rates, y_rates=y_rates, assembler=asm, belt=belt, inserter=inserter,
                     out_inserter=inserter, inserter_stack=inserter_stack,
                     modules={s.recipe: list(s.modules) for s in res.steps if s.modules},
                     beacons=use_b, beacon_modules=list(bmods) if use_b else [])
    _derate(spec, res, data)
    return spec, res


def _side_ratios(spec: ChainSpec, k: int, rn: str, data: GameData) -> dict[str, float]:
    """第 k 段配方 rn 每一排（west/east）机械臂能让机器跑到满速的几成（1.0 表示跟得上）。
    每台机器的输入按所在带分给近端臂/远端臂，产出全靠出料臂。"""
    st = spec.stages[k]
    speed = data.machines[spec.assembler].speed
    cap_near = (data.inserter_of(spec.inserter) or data.inserters["inserter"]).items_per_s(spec.inserter_stack)
    cap_long = (data.inserter_of(spec.long_inserter) or data.inserters["long-handed-inserter"]).items_per_s(spec.inserter_stack)
    cap_out = (data.inserter_of(spec.out_inserter) or data.inserters["inserter"]).items_per_s(spec.inserter_stack)
    x_now = set(spec.x_items if k == 0 else _stage_products(spec.stages[k - 1], data))
    y_now = set(spec.y_items)
    r = data.recipes[rn]
    use_b = bool(spec.beacons and spec.beacon_modules and data.can_beacon(spec.assembler))
    ef = data.effect(spec.modules.get(rn), spec.assembler, rn,
                     beacon_modules=spec.beacon_modules if use_b else None, beacons=1 if use_b else 0)
    per = speed * ef.speed_mult / r.time  # 每台满速每秒合成次数（含插件与插件塔）
    load_x = sum(a.amount for a in r.ingredients if a.name in x_now) * per
    load_y = sum(a.amount for a in r.ingredients if a.name in y_now) * per
    out = sum(p.amount for p in r.products) * per * ef.out_mult
    sides = ["west", "east"] if len(st.recipes()) == 1 else (["west"] if rn == st.west else ["east"])
    ratios: dict[str, float] = {}
    for side in sides:
        near, far = (load_x, load_y) if side == "west" else (load_y, load_x)
        ratios[side] = min(1.0, cap_near / near if near else 1.0, cap_long / far if far else 1.0,
                           cap_out / out if out else 1.0)
    return ratios


def chain_capacity(spec: ChainSpec, res: SolveResult, data: GameData) -> float:
    """整条链满速能做多少倍 spec.rate：每个配方实际台数（按机械臂折算）÷ 求解器的精确台数，取最小。
    台数向上取整、机械臂补台以后，产线满速一般比计划多一些；下游全吃时它就按这个速率拿料。"""
    by_recipe = {s.recipe: s for s in res.steps}
    f = math.inf
    for k, st in enumerate(spec.stages):
        for rn in st.recipes():
            exact = by_recipe[rn].machines_exact
            if exact <= 1e-12:
                continue
            rat = _side_ratios(spec, k, rn, data)
            eff = sum((st.n_west if side == "west" else st.n_east) * v for side, v in rat.items())
            f = min(f, eff / exact)
    return 1.0 if f == math.inf else f


def _derate(spec: ChainSpec, res: SolveResult, data: GameData) -> None:
    """机械臂跟不上时加机器。"""
    by_recipe = {s.recipe: s for s in res.steps}
    cap_near = (data.inserter_of(spec.inserter) or data.inserters["inserter"]).items_per_s(spec.inserter_stack)
    cap_long = (data.inserter_of(spec.long_inserter) or data.inserters["long-handed-inserter"]).items_per_s(spec.inserter_stack)
    cap_out = (data.inserter_of(spec.out_inserter) or data.inserters["inserter"]).items_per_s(spec.inserter_stack)
    for k, st in enumerate(spec.stages):
        for rn in st.recipes():
            rats = _side_ratios(spec, k, rn, data)
            sides = list(rats)
            ratio = min(rats.values())
            if ratio >= 1.0 - 1e-9:
                continue
            have = st.n_west + st.n_east if len(sides) == 2 else (st.n_west if sides == ["west"] else st.n_east)
            exact = by_recipe[rn].machines_exact
            if len(sides) == 2:
                # 同一配方占两排：两排的机械臂不一样快（西排近端臂取 X、东排要长臂取 X），分开算，
                # 西排多一台（ceil）时总出力 = ceil(n/2)·西 + floor(n/2)·东
                rw, re_ = rats["west"], rats["east"]
                total = have
                while math.ceil(total / 2) * rw + (total // 2) * re_ < exact - 1e-9:
                    total += 1
                if total <= have:
                    continue
                need = total
                st.n_west, st.n_east = math.ceil(total / 2), total // 2
            else:
                need = math.ceil(exact / ratio - 1e-9)
                if need <= have:
                    continue
                extra = need - have
                if sides == ["west"]:
                    st.n_west += extra
                else:
                    st.n_east += extra
            res.warnings.append(f"{rn}: 机械臂只能跑满 {ratio:.0%}（近端 {cap_near:.2f}/s、长臂 {cap_long:.2f}/s、"
                                f"出料 {cap_out:.2f}/s），台数 {have} -> {need}；换快速机械臂可以少建")


def _stage_products(st: Stage, data: GameData) -> list[str]:
    return sorted({p.name for rn in st.recipes() for p in data.recipes[rn].products})


def build_chain(spec: ChainSpec, data: GameData | None = None) -> Layout:
    data = data or bundled()
    # 超长组装机阵列（单段或多段，高度 > max_height）自动横向折行成多列并排：
    # 顶部无交叉北向分配歧管（保持每项原料单一统一接口，不增加总线走廊拥堵且与规划器按带拆分兼容），
    # 底边合一回程经第 0 列送至 (0, 0) 单输出口。
    if spec.stages and all(st.east in (None, st.west) for st in spec.stages):
        use_b0 = bool(spec.beacons and spec.beacon_modules and data.can_beacon(spec.assembler))
        rows0 = sum(max(st.n_west, st.n_east) for st in spec.stages)
        inter_h = 3 * (len(spec.stages) - 1)
        est_h = HEADER + 3 * rows0 + inter_h + (5 if use_b0 else 2)
        last_st = spec.stages[-1]
        total_last = last_st.n_west + last_st.n_east
        max_stage_m = max(st.n_west + st.n_east for st in spec.stages)
        if est_h > spec.max_height and max_stage_m > 2:
            from server.geometry.templates.direct_insertion import _bridge_bay_poles
            k_in = len(spec.x_items) + len(spec.y_items)
            y_body = 4 * k_in
            max_rows = max(len(spec.stages), (spec.max_height - y_body - HEADER - inter_h - (6 if use_b0 else 3)) // 3)
            cols = math.ceil(rows0 / max_rows)
            if total_last >= 2:
                cols = min(cols, total_last)
            if cols >= 2:
                if total_last >= cols:
                    counts_last = [total_last // cols + (1 if i < total_last % cols else 0) for i in range(cols)]
                else:
                    counts_last = [max(1, math.ceil(total_last / cols)) for _ in range(cols)]
                lay = Layout(name=f"assembler:{spec.product}")
                ug = data.underground_for(spec.belt)
                spl = data.splitter_for(spec.belt)
                bay_widths: list[int] = []
                bay_xs: list[int] = []
                bay_bottoms: list[int] = []
                bay_poles: list[list[tuple[int, int]]] = []
                subs: list[Layout] = []
                ox = 0
                for idx in range(cols):
                    frac = (counts_last[idx] / total_last) if total_last >= cols else (1.0 / cols)
                    sub_stages: list[Stage] = []
                    for s_i, st in enumerate(spec.stages):
                        m_st = st.n_west + st.n_east
                        nm = counts_last[idx] if s_i == len(spec.stages) - 1 else max(1, math.ceil(m_st * frac))
                        nw, ne = math.ceil(nm / 2), nm // 2
                        sub_stages.append(Stage(west=st.west, east=st.east, n_west=nw, n_east=ne))
                    sub_spec = spec.model_copy(update={
                        "rate": spec.rate * frac,
                        "stages": sub_stages,
                        "x_rates": {k: v * frac for k, v in spec.x_rates.items()},
                        "y_rates": {k: v * frac for k, v in spec.y_rates.items()},
                        "max_height": 10**6,
                    })
                    sub = build_chain(sub_spec, data)
                    subs.append(sub)
                    sw, sh = sub.size()
                    bay_xs.append(ox)
                    bay_widths.append(sw)
                    bay_bottoms.append(y_body + sh - 1)
                    ox += sw
                max_bot = max(bay_bottoms)
                # 1) 放置各子列主体（平移至 y=y_body），非首列去掉自带回程并改从底边向西合流
                for idx, sub in enumerate(subs):
                    bx = bay_xs[idx]
                    moved = sub.moved(bx, y_body)
                    if idx == 0:
                        lay.entities.extend(moved.entities)
                    else:
                        for e in moved.entities:
                            if e.role == "return" and e.x == bx:
                                continue
                            lay.entities.append(e)
                        bot_i = bay_bottoms[idx]
                        if bot_i < max_bot:
                            lay.belt_line(data, spec.belt, [(bx, y) for y in range(bot_i, max_bot)], S, role="merge")
                    bay_poles.append([(e.x, e.y) for e in moved.entities if e.name in data.poles])
                # 2) 首列回程从 y_body 笔直延至 (0, 0) N，非首列在 max_bot 向西并入首列回程
                if y_body > 0:
                    lay.belt_line(data, spec.belt, [(0, y) for y in range(y_body - 1, -1, -1)], N, role="return")
                occ = lay.occupancy()
                for idx in range(1, cols):
                    bx = bay_xs[idx]
                    prev_end = bay_xs[idx - 1]
                    for x in range(bx, prev_end, -1):
                        if (x, max_bot) not in occ:
                            lay.place(data, spec.belt, x, max_bot, W, role="merge")
                            occ[(x, max_bot)] = len(lay.entities) - 1
                if bay_bottoms[0] < max_bot:
                    for y in range(max_bot, bay_bottoms[0], -1):
                        if (0, y) not in occ:
                            lay.place(data, spec.belt, 0, y, N, role="return")
                            occ[(0, y)] = len(lay.entities) - 1
                # 3) 顶部无交叉北向分配歧管（按原始端口 x 从东到西排列各条分流轨，竖向跨轨统一走 dy=3 地下带）
                in_ports = sorted((p for p in subs[0].ports if p.kind == "in"), key=lambda p: -p.x)
                cap = data.belts[spec.belt].items_per_s
                x_two = len(spec.x_items) == 2
                for s_idx, p0 in enumerate(in_ports):
                    px = p0.x
                    port_x = px - 2
                    r_s = 1 + 4 * s_idx
                    # 统一北入口竖直下落至本条分流轨 r_s（因按 px 降序，port_x 严格在所有上层轨西侧，零交叉）
                    lay.belt_line(data, spec.belt, [(port_x, y) for y in range(0, r_s)], S, role="feed")
                    lay.place(data, spec.belt, port_x, r_s, E, role="feed")
                    for c in range(cols):
                        bx = bay_xs[c]
                        col_x = bx + px
                        if c < cols - 1:
                            lay.place(data, spl, col_x - 1, r_s, E, role="feed")
                            nxt_stop = bay_xs[c + 1] + px - 1 if c + 1 < cols - 1 else bay_xs[c + 1] + px
                            lay.belt_line(data, spec.belt, [(x, r_s) for x in range(col_x, nxt_stop)], E, role="feed")
                            lay.place(data, spec.belt, col_x, r_s + 1, S, role="feed")
                        else:
                            lay.place(data, spec.belt, col_x, r_s, S, role="feed")
                            lay.place(data, spec.belt, col_x, r_s + 1, S, role="feed")
                        # 从 r_s+2 竖直落入 (col_x, y_body)，跨过下层各条分流轨时用 dy=3 地下带（全带级通用）
                        lay.place(data, spec.belt, col_x, r_s + 2, S, role="feed")
                        for t in range(s_idx + 1, len(in_ports)):
                            r_prev = 1 + 4 * (t - 1)
                            r_t = 1 + 4 * t
                            lay.place(data, ug, col_x, r_prev + 3, S, ug="input", role="feed")
                            lay.place(data, ug, col_x, r_t + 2, S, ug="output", role="feed")
                    item = p0.items[0]
                    full_rate = spec.x_rates.get(item, 0.0) if p0.name.startswith("x") else spec.y_rates.get(item, 0.0)
                    lay.ports.append(Port(kind="in", name=p0.name, items=list(p0.items), x=port_x, y=0, d=S, rate=full_rate))
                    lane_share = 0.5 if (p0.name.startswith("x") and x_two) or p0.name.startswith("y_") else 1.0
                    if full_rate > cap * lane_share + 1e-9:
                        lay.warnings.append(
                            f"{item} 需要 {full_rate:g}/s，超过所在{'单侧车道' if lane_share < 1 else '传送带'} "
                            f"{cap * lane_share:g}/s"
                        )
                # 4) 跨列电网桥接（沿 y_body+1）与首列北沿电网引出（沿 c_iow 从 y_body+1 连至 y=1，确保接总线单电网）
                occ = lay.occupancy()
                _bridge_bay_poles(lay, bay_poles, spec.pole, data, y_body + 1, occ)
                c_iow0 = C_IOW + (3 if use_b0 else 0)
                if y_body > 0:
                    wire = data.poles[spec.pole].wire_distance
                    step_y = max(1, int(wire - 1))
                    y_cur = y_body + 1
                    while y_cur > 1:
                        y_nxt = max(1, y_cur - step_y)
                        if (c_iow0, y_nxt) not in occ:
                            lay.place(data, spec.pole, c_iow0, y_nxt, role="power")
                            occ[(c_iow0, y_nxt)] = len(lay.entities) - 1
                        y_cur = y_nxt
                lay.ports.append(Port(kind="out", name="out", items=_stage_products(spec.stages[-1], data), x=0, y=0, d=N, rate=spec.rate))
                lay.info = {
                    "kind": "assembler_chain", "product": spec.product, "rate": spec.rate, "width": ox,
                    "beacons": sum(1 for en in lay.entities if en.name == BEACON),
                    "stages": [s.model_dump() for s in spec.stages], "x_items": spec.x_items, "y_items": spec.y_items,
                    "columns": cols,
                }
                return lay
    lay = Layout(name=f"assembler:{spec.product}")
    belt = spec.belt
    ug = data.underground_for(belt)
    has_y = bool(spec.y_items)
    x_two = len(spec.x_items) == 2
    use_b = bool(spec.beacons and spec.beacon_modules and data.can_beacon(spec.assembler))
    shift = 3 if use_b else 0
    c_ret = C_RET
    c_ow, c_iow, c_mw, c_iw = C_OW + shift, C_IOW + shift, C_MW + shift, C_IW + shift
    c_x, c_y, c_ie, c_me, c_ioe, c_oe = C_X + shift, C_Y + shift, C_IE + shift, C_ME + shift, C_IOE + shift, C_OE + shift
    c_bw, c_be = 1, c_oe + 1
    width = WIDTH + (6 if use_b else 0)

    # ---- 入口区（第 0..3 行）----
    cap = data.belts[belt].items_per_s
    if spec.x_items:
        lay.belt_line(data, belt, [(c_iw, y) for y in range(0, 3)], S, role="feed")
        lay.place(data, belt, c_iw, 3, E, role="feed")
        lay.ports.append(Port(kind="in", name="x_west", items=[spec.x_items[0]], x=c_iw, y=0, d=S,
                              rate=spec.x_rates.get(spec.x_items[0], 0.0)))
    if x_two:
        lay.belt_line(data, belt, [(c_me, y) for y in range(0, 3)], S, role="feed")
        lay.belt_line(data, belt, [(c_me, 3), (c_ie, 3), (c_y, 3)], W, role="feed")
        lay.ports.append(Port(kind="in", name="x_east", items=[spec.x_items[1]], x=c_me, y=0, d=S,
                              rate=spec.x_rates.get(spec.x_items[1], 0.0)))
    if spec.x_items:
        lay.place(data, belt, c_x, 3, S, role="x")
    if has_y:
        if len(spec.y_items) == 1:
            lay.place(data, belt, c_y, 0, S, role="y")
            lay.place(data, belt, c_y, 1, S, role="y")
            lay.ports.append(Port(kind="in", name="y", items=list(spec.y_items), x=c_y, y=0, d=S,
                                  rate=spec.y_rates.get(spec.y_items[0], 0.0)))
        else:
            lay.place(data, belt, c_x, 0, S, role="feed")
            lay.place(data, belt, c_x, 1, E, role="feed")
            lay.place(data, belt, c_ie, 0, S, role="feed")
            lay.place(data, belt, c_ie, 1, W, role="feed")
            lay.place(data, belt, c_y, 1, S, role="y")
            lay.ports.append(Port(kind="in", name="y_west", items=[spec.y_items[0]], x=c_x, y=0, d=S,
                                  rate=spec.y_rates.get(spec.y_items[0], 0.0)))
            lay.ports.append(Port(kind="in", name="y_east", items=[spec.y_items[1]], x=c_ie, y=0, d=S,
                                  rate=spec.y_rates.get(spec.y_items[1], 0.0)))
        if x_two:
            lay.place(data, ug, c_y, 2, S, ug="input", role="y")
            lay.place(data, ug, c_y, HEADER, S, ug="output", role="y")
        else:
            lay.belt_line(data, belt, [(c_y, 2), (c_y, 3)], S, role="y")
    for p in lay.ports:
        lane_share = 0.5 if (p.name.startswith("x") and x_two) or (p.name.startswith("y_")) else 1.0
        if p.rate > cap * lane_share + 1e-9:
            lay.warnings.append(f"{p.items[0]} 需要 {p.rate:g}/s，超过所在{'单侧车道' if lane_share < 1 else '传送带'} "
                                f"{cap * lane_share:g}/s")
    lay.place(data, spec.pole, c_iow, 1, role="power")
    if spec.stages and spec.stages[0].n_east > 0:
        lay.place(data, spec.pole, c_ioe, 1, role="power")

    # ---- 各段 ----
    s0 = HEADER
    total_stages = len(spec.stages)
    for k, st in enumerate(spec.stages):
        rows = max(st.n_west, st.n_east)
        if rows == 0:
            raise ChainError(f"第 {k + 1} 段没有机器")
        e = s0 + 3 * rows - 1
        # 带插件塔且某侧 ≥3 台时，每组 g=0,3,6... 的塔统一放在 s0+3g+3（9×9 范围严格切分 [s0+3g, s0+3g+9)，绝不跨组重叠）；
        # 若最后一组的塔底边超出 e（如 4 台机器：塔在 s0+12..s0+14，e=s0+11），段底顺延到塔底以南
        if use_b:
            for n_side in (st.n_west, st.n_east):
                if n_side >= 3:
                    last_g = ((n_side - 1) // 3) * 3
                    e = max(e, s0 + 3 * last_g + 5)
        x_items = spec.x_items if k == 0 else _stage_products(spec.stages[k - 1], data)
        # 中间两条输入带（后续段的 X 起点在合流行，已由上一段放好）
        lay.belt_line(data, belt, [(c_x, y) for y in range(s0, e + 1)], S, role="x")
        if has_y:
            occupied = {(en.x, en.y) for en in lay.entities}
            lay.belt_line(data, belt, [(c_y, y) for y in range(s0, e + 1) if (c_y, y) not in occupied], S, role="y")
        for m in range(rows):
            a = s0 + 3 * m
            if m < st.n_west:
                _machine(lay, data, spec, st.west, c_mw, a, west=True, x_items=x_items, shift=shift)
            if m < st.n_east:
                _machine(lay, data, spec, st.east_recipe(), c_me, a, west=False, x_items=x_items, shift=shift)
        if use_b:
            # <3 台时只有 1 座塔放在 s0；≥3 台时每组 g=0,3,6... 固定放在 s0+3g+3（覆盖 [s0+3g, s0+3g+9)，每台恰好 1 座）
            for g in range(0, st.n_west, 3):
                by = s0 if st.n_west < 3 else s0 + 3 * g + 3
                lay.place(data, BEACON, c_bw, by, N, modules=list(spec.beacon_modules), role="beacon")
            for g in range(0, st.n_east, 3):
                by = s0 if st.n_east < 3 else s0 + 3 * g + 3
                lay.place(data, BEACON, c_be, by, N, modules=list(spec.beacon_modules), role="beacon")
            # 若段底因末组插件塔顺延（如 4、7 台机器时 e 比末台机器底边多出 3 行），补齐两侧电线杆到 e，免得下一段断网
            if e > s0 + 3 * rows - 1:
                for n_side, col_p in ((st.n_west, c_iow), (st.n_east, c_ioe)):
                    if n_side > 0:
                        yp = s0 + 3 * n_side - 1
                        while yp < e:
                            yp = min(e, yp + 6)
                            lay.place(data, spec.pole, col_p, yp, role="power")
        # 出料带（向南）
        if st.n_west:
            lay.belt_line(data, belt, [(c_ow, y) for y in range(s0, e + 2)], S, role="out")
        if st.n_east:
            lay.belt_line(data, belt, [(c_oe, y) for y in range(s0, e + 2)], S, role="out")
        h = e + 2
        if k < total_stages - 1:
            # 合流行：西出料向东、东出料向西，两侧侧挤进下一段的 X
            if st.n_west:
                lay.belt_line(data, belt, [(x, h) for x in range(c_ow, c_x)], E, role="merge")
            if st.n_east:
                lay.belt_line(data, belt, [(x, h) for x in range(c_oe, c_x, -1)], W, role="merge")
            lay.place(data, belt, c_x, h, S, role="x")
            if has_y:
                lay.place(data, ug, c_y, e + 1, S, ug="input", role="y")
                lay.place(data, ug, c_y, h + 1, S, ug="output", role="y")
            s0 = h + 1
        else:
            # 最后一段：出料在底部合流后走回程列向北（带西侧插件塔时 c_ow=4 到 c_ret=0 要铺满 4..1）
            end_col = c_oe if st.n_east else c_ow
            lay.belt_line(data, belt, [(x, h) for x in range(end_col, c_ret, -1)], W, role="merge")
            lay.belt_line(data, belt, [(c_ret, y) for y in range(h, -1, -1)], N, role="return")
            lay.ports.append(Port(kind="out", name="out", items=_stage_products(st, data), x=c_ret, y=0, d=N,
                                  rate=spec.rate))
    lay.info = {"kind": "assembler_chain", "product": spec.product, "rate": spec.rate, "width": width,
                "beacons": sum(1 for en in lay.entities if en.name == BEACON),
                "stages": [s.model_dump() for s in spec.stages], "x_items": spec.x_items, "y_items": spec.y_items}
    return lay


def _machine(lay: Layout, data: GameData, spec: ChainSpec, recipe: str, col: int, a: int, west: bool,
             x_items: list[str], shift: int = 0) -> None:
    mods = spec.modules.get(recipe)
    lay.place(data, spec.assembler, col, a, recipe=recipe, modules=list(mods) if mods else None)
    needs = {i.name for i in data.recipes[recipe].ingredients}
    want_x = bool(needs & set(x_items))
    want_y = bool(needs & set(spec.y_items))
    if west:
        if want_x:
            lay.place(data, spec.inserter, C_IW + shift, a, E)              # 取 X（东侧紧邻）放进西机
        if want_y:
            lay.place(data, spec.long_inserter, C_IW + shift, a + 1, E)     # 取 Y（东侧隔一格）
        lay.place(data, spec.out_inserter, C_IOW + shift, a, E)             # 从西机取（东）放到西出料带
        lay.place(data, spec.pole, C_IOW + shift, a + 2, role="power")
        lay.place(data, spec.pole, C_IW + shift, a + 2, role="power")
    else:
        if want_y:
            lay.place(data, spec.inserter, C_IE + shift, a, W)              # 取 Y（西侧紧邻）放进东机
        if want_x:
            lay.place(data, spec.long_inserter, C_IE + shift, a + 1, W)     # 取 X（西侧隔一格）
        lay.place(data, spec.out_inserter, C_IOE + shift, a, W)
        lay.place(data, spec.pole, C_IOE + shift, a + 2, role="power")
        lay.place(data, spec.pole, C_IE + shift, a + 2, role="power")
    missing = needs - set(x_items) - set(spec.y_items)
    if missing:
        raise ChainError(f"{recipe} 需要的 {sorted(missing)} 不在 X/Y 带上")


def build_assembler_module(product: str, rate: float, bus_items: list[str], assembler: str | float = 0.75,
                           belt: str = "transport-belt", inserter: str = "inserter",
                           data: GameData | None = None) -> tuple[Layout, SolveResult]:
    data = data or bundled()
    spec, res = plan_chain(product, rate, bus_items, assembler, belt, inserter, data=data)
    lay = build_chain(spec, data)
    lay.warnings.extend(res.warnings)
    lay.info["spec"] = spec.model_dump()
    return lay, res
