"""炼油块：炼油厂 + 重油/轻油裂解 + 润滑油，对外只出石油气、润滑油（可选轻油）。

模块内坐标（y 向南）。所有流体走一摞横向总管，机器都在总管下方，机器口用竖向地下管道接到各自那根总管：

    第 0 行        （有限流时）泵的出口弯管 + 储罐
    第 1,3,5… 行   总管，顺序见 _stack_order；两根总管之间隔一行（“出口行”），竖向地下管道在这里冒头接上总管
    第 T-1 行      机器口那一行：接最下面那根总管的用普通短管，接其他总管的用地下管道（朝南接机器）
    第 T..T+2 行   化工厂（朝北，中心 cx=3+4k）：先润滑油厂，再重油裂解，再轻油裂解；
                   流体产物从南侧东口 (cx+1,T+3) 出，经 (cx+2,T+3) 从间隙列 cx+2 的地下管道升回总管
    第 T..T+4 行   炼油厂（朝北），在化工厂东边，间隔 6，间隙列放电线杆
    第 T+5 行      炼油厂水口短管 (cx-1)；原油口地下管道 (cx+1) 朝北
    第 T+6 行      水总管（西端经 x=0 的竖管连到总管摞里的水总管）
    第 T+8 行      原油总管；原油口在东端，水口在 x=0，产物口在最东边几列，全部在南沿、两两相隔至少 2 格

重油限流（有润滑油又有重油裂解时）：重油裂解不直接接重油总管，而是接“重油（限流）”总管；
两者之间一台泵，泵的电路条件读重油总管上储罐的重油量（> 一半才开），润滑油厂直接接重油总管，所以润滑油优先，
多出来的重油才去裂解；润滑油停了，重油全部裂解，炼油厂照常按石油气需求运转。

接口与配方都按游戏数据算，2.1.24 实测：炼油厂朝北 水(-1,3) 原油(1,3) 重(-2,-3) 轻(0,-3) 气(2,-3)；
化工厂两种流体原料按配方顺序占 (-1,-2)/(1,-2)，产物占 (-1,2)/(1,2)；储罐四口 (-1,-2)/(1,2)/(2,1)/(-2,-1)；
泵朝向那一格往前出、后一格从后面进；储罐接红线后自动输出流体信号，泵（含虚影）能设电路条件。
"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData, bundled
from server.geometry.templates.base import E, N, S, W, Layout, Port, place_poles_along
from server.geometry.templates.fluids import PIPE, PTG, PTG_REACH, PUMP, TANK, fluid_role

ADV = "advanced-oil-processing"
BASIC = "basic-oil-processing"
COAL_LIQ = "coal-liquefaction"
HEAVY_CRACK = "heavy-oil-cracking"
LIGHT_CRACK = "light-oil-cracking"
LUBE = "lubricant"
GAS, LIGHT, HEAVY, WATER, CRUDE, STEAM, COAL = (
    "petroleum-gas", "light-oil", "heavy-oil", "water", "crude-oil", "steam", "coal"
)
GATED = "heavy-oil#gated"
EXPORTABLE = (GAS, LIGHT, LUBE, HEAVY)
TANK_CAP = 25000
GATE_AT = TANK_CAP // 2
COAL_GATE_AT = 5000                  # 煤液化重油催化回环：储罐 > 5000 才放余量给下游，绝不饿死炼油厂
SINK_RECIPE = "solid-fuel-from-petroleum-gas"
SINK_FUEL = "solid-fuel"
SINK_AT = TANK_CAP * 4 // 5          # 余气出口：石油气储罐过 80% 才开泵
SINK_LOAD = 0.25                     # 不知道电网负载时，按蒸汽机平均 25% 出力配台数
SINK_MAX = 8
SINK_GAP_MAX = 40                    # 原地加装时余气单元最多往东挪几列


class RefineryError(ValueError):
    pass


class RefinerySpec(BaseModel):
    recipe: str = ADV
    refineries: int = Field(gt=0)
    heavy_crackers: int = 0
    light_crackers: int = 0
    lube_plants: int = 0
    exports: dict[str, float] = Field(default_factory=dict)    # 对外产物 → 设计产率（/s）
    crafts: float = 0.0                                         # 炼油配方每秒总次数（设计值）
    pole: str = "small-electric-pole"
    sink_engines: int = 0                                       # 余气出口：石油气 → 固体燃料 → 锅炉 → 蒸汽机，几组
    sink_gap: int = 0                                           # 余气单元整体东移几列（原地加装时让开已有设施）
    inserter: str = "inserter"
    belt: str = "transport-belt"                                # 煤液化用运煤带与分流器
    steam_boilers: int = 0                                      # 煤液化内置蒸汽锅炉数（每台 60 蒸汽/s 供 6 座炼油厂）
    modules: list[str] = Field(default_factory=list)            # 炼油厂与化工厂新建插件（按配方允许自动过滤，余气销毁不装）


def _amt(items: list, name: str) -> float:  # type: ignore[type-arg]
    return sum(a.amount for a in items if a.name == name)


def _per(data: GameData, recipe: str, machine: str) -> float:
    """一台机器每秒做几次。"""
    return data.machines[machine].speed / data.recipes[recipe].time


def _fit_mods(data: GameData, machine: str, recipe: str, modules: list[str] | None) -> list[str]:
    if not modules:
        return []
    slots = data.machines[machine].module_slots
    if slots <= 0:
        return []
    return [m for m in modules if data.module_fits(m, machine, recipe)][:slots]


def sink_engines_for(gas: float, data: GameData, grid: tuple[float, float] | None = None) -> tuple[int, list[str]]:
    """烧掉 gas/s 石油气要几台蒸汽机（每台配一台锅炉）。

    蒸汽机按满载出力分摊电网负载，余气出口的蒸汽机只拿到 n·e/(C+n·e) 份：
    grid=(现有发电机满载出力 C, 当前发电 P)，要 P·n·e/(C+n·e) ≥ 需要的功率；不知道电网时按每台 25% 出力配。"""
    r = data.recipes[SINK_RECIPE]
    fuel = gas / _amt(r.ingredients, GAS) * _amt(r.products, SINK_FUEL)
    need = fuel * data.fuel_values[SINK_FUEL]
    e = data.power.steam_engine.max_power_w
    warns: list[str] = []
    if need <= 0:
        return 0, warns
    if grid and grid[1] > need * 1.05 and grid[0] > 0:
        cap, prod = grid
        n = math.ceil(need * cap / (e * (prod - need)) - 1e-9)
    else:
        if grid:
            warns.append(f"电网当前发电 {grid[1] / 1e6:.1f} MW，不够烧掉余气 {need / 1e6:.1f} MW：余气出口按 25% 负载配")
        n = math.ceil(need / (SINK_LOAD * e) - 1e-9)
    if n > SINK_MAX:
        warns.append(f"余气出口要 {n} 组锅炉+蒸汽机，只配 {SINK_MAX} 组：电网负载低时炼油块还会降速")
        n = SINK_MAX
    return max(1, n), warns


def refinery_sizes(demand: dict[str, float], data: GameData, advanced: bool = True, sink: bool = False,
                   grid: tuple[float, float] | None = None, coal: bool = False,
                   modules: list[str] | None = None) -> tuple[RefinerySpec, list[str]]:
    """按对外需求（石油气/轻油/润滑油/重油 每秒）配炼油块，系数全部来自配方数据。

    coal=True 时改走煤炭液化（coal-liquefaction）：内置锅炉造 165℃ 蒸汽 + 运煤带 + 重油催化闭环泵；
    modules 给出时按配方可装插件计算速度与产能倍数。"""
    G, Lt, Lb, H = demand.get(GAS, 0.0), demand.get(LIGHT, 0.0), demand.get(LUBE, 0.0), demand.get(HEAVY, 0.0)
    warns: list[str] = []
    mods = list(modules or [])
    if not advanced and not coal:
        if Lt > 0 or Lb > 0 or H > 0:
            raise RefineryError("重油、轻油、润滑油要高级炼油（advanced-oil-processing）")
        r = data.recipes[BASIC]
        rm = _fit_mods(data, "oil-refinery", BASIC, mods)
        ef_r = data.effect(rm or None, "oil-refinery", BASIC) if rm else data.effect(None)
        x = G / (_amt(r.products, GAS) * ef_r.out_mult)
        n = max(1, math.ceil(x / (_per(data, BASIC, "oil-refinery") * ef_r.speed_mult) - 1e-9))
        return RefinerySpec(recipe=BASIC, refineries=n, exports={GAS: G}, crafts=x, modules=mods), warns
    main_rec = COAL_LIQ if coal else ADV
    r, hc, lc, lu = (data.recipes[k] for k in (main_rec, HEAVY_CRACK, LIGHT_CRACK, LUBE))
    ef_r = data.effect(_fit_mods(data, "oil-refinery", main_rec, mods) or None, "oil-refinery", main_rec) if mods else data.effect(None)
    ef_hc = data.effect(_fit_mods(data, "chemical-plant", HEAVY_CRACK, mods) or None, "chemical-plant", HEAVY_CRACK) if mods else data.effect(None)
    ef_lc = data.effect(_fit_mods(data, "chemical-plant", LIGHT_CRACK, mods) or None, "chemical-plant", LIGHT_CRACK) if mods else data.effect(None)
    ef_lu = data.effect(_fit_mods(data, "chemical-plant", LUBE, mods) or None, "chemical-plant", LUBE) if mods else data.effect(None)
    # 煤液化输入的 25 重油为催化剂（不吃产能加成），净重油 = (90 - 25) × (1 + 产能)
    aH = (_amt(r.products, HEAVY) - _amt(r.ingredients, HEAVY)) * ef_r.out_mult
    aL = _amt(r.products, LIGHT) * ef_r.out_mult
    aG = _amt(r.products, GAS) * ef_r.out_mult
    kH = _amt(hc.products, LIGHT) * ef_hc.out_mult / _amt(hc.ingredients, HEAVY)
    kL = _amt(lc.products, GAS) * ef_lc.out_mult / _amt(lc.ingredients, LIGHT)
    Hu = Lb * _amt(lu.ingredients, HEAVY) / (_amt(lu.products, LUBE) * ef_lu.out_mult) + H
    x_gas = (G + kL * kH * Hu + kL * Lt) / (aG + kL * aL + kL * kH * aH)
    x_heavy = Hu / aH
    x_light = (Lt + kH * Hu) / (aL + kH * aH)
    x = max(x_gas, x_heavy, x_light, 1e-9)
    gas_made = aG * x + kL * (aL * x + kH * (aH * x - Hu) - Lt)
    if G > 0 and gas_made > G * 1.05:
        warns.append(f"按重油/润滑油/轻油需求配的炼油厂会多出石油气 {gas_made - G:.1f}/s：没有别的石油气消耗时炼油块会按石油气需求降速，"
                     "重油/润滑油/轻油可能跟不上")
    elif G <= 0 and gas_made > 0:
        warns.append(f"炼油块会产石油气 {gas_made:.1f}/s 但计划里没有消耗，石油气满了整块会停（重油/润滑油/轻油跟着停）")
    if Lt > 0:
        warns.append(f"轻油对外 {Lt:.1f}/s 没有泵限流：轻油裂解先吃，对外的轻油可能不足（加大炼油块或减少石油气需求时更明显）")
    if coal:
        warns.append("煤炭液化重油催化闭环启动需要一次性注入至少 25 重油（约 1 桶重油），之后靠自身产出永久自持")
    n_ref = max(1, math.ceil(x / (_per(data, main_rec, "oil-refinery") * ef_r.speed_mult) - 1e-9))
    h_max = max(0.0, aH * x - H) / _amt(hc.ingredients, HEAVY) if not coal else aH * x / _amt(hc.ingredients, HEAVY)
    # 保持旧行为：高级炼油下按全部重油裂解配，润滑油/重油导出停了也不堵
    if not coal:
        h_max = aH * x / _amt(hc.ingredients, HEAVY)
    l_max = max(0.0, aL * x + h_max * _amt(hc.products, LIGHT) * ef_hc.out_mult - Lt) / _amt(lc.ingredients, LIGHT)
    n_hc = math.ceil(h_max / (_per(data, HEAVY_CRACK, "chemical-plant") * ef_hc.speed_mult) - 1e-9) if h_max > 1e-9 else 0
    n_lc = math.ceil(l_max / (_per(data, LIGHT_CRACK, "chemical-plant") * ef_lc.speed_mult) - 1e-9) if l_max > 1e-9 else 0
    n_lu = math.ceil(Lb / (_amt(lu.products, LUBE) * ef_lu.out_mult) / (_per(data, LUBE, "chemical-plant") * ef_lu.speed_mult) - 1e-9) if Lb > 0 else 0
    exports = {k: v for k, v in ((GAS, max(G, 0.0)), (LIGHT, Lt), (LUBE, Lb), (HEAVY, H)) if v > 0}
    n_sink = 0
    if sink and (Lb > 0 or Lt > 0 or H > 0):
        x1 = max(x_heavy, x_light)
        gas_min = aG * x1 + kL * (aL * x1 + kH * (aH * x1 - Hu) - Lt)
        if gas_min > 1e-9:
            n_sink, w2 = sink_engines_for(gas_min, data, grid)
            warns += w2
    n_boil = 0
    if coal:
        steam_s = n_ref * _per(data, COAL_LIQ, "oil-refinery") * ef_r.speed_mult * _amt(r.ingredients, STEAM)
        n_boil = max(1, math.ceil(steam_s / data.power.steam_per_boiler() - 1e-9))
    return RefinerySpec(recipe=main_rec, refineries=n_ref, heavy_crackers=n_hc, light_crackers=n_lc,
                        lube_plants=n_lu, exports=exports, crafts=x, sink_engines=n_sink,
                        steam_boilers=n_boil, modules=mods), warns


def _stack_order(spec: RefinerySpec) -> list[str]:
    """总管从上到下的顺序。地下管道一段最多跨 10 格：化工厂产物从机器下方升回来，只够得着下面 4 根，
    所以石油气/轻油/润滑油放下面；限流重油和重油要相邻（中间那台泵）。"""
    adv = spec.recipe in (ADV, COAL_LIQ)
    coal = spec.recipe == COAL_LIQ
    gated = coal or ((spec.lube_plants > 0 or HEAVY in spec.exports) and spec.heavy_crackers > 0)
    have = {GAS}
    if adv:
        have |= {HEAVY, LIGHT}
        if spec.heavy_crackers or spec.light_crackers or spec.sink_engines:
            have.add(WATER)
        if spec.lube_plants:
            have.add(LUBE)
        if gated:
            have.add(GATED)
        if LIGHT in spec.exports:
            have.add(LIGHT)
    return [f for f in (GATED, HEAVY, WATER, GAS, LIGHT, LUBE) if f in have]


def _fluid(key: str) -> str:
    return HEAVY if key == GATED else key


def build_refinery(spec: RefinerySpec, data: GameData | None = None) -> Layout:
    data = data or bundled()
    coal = spec.recipe == COAL_LIQ
    adv = spec.recipe in (ADV, COAL_LIQ)
    if not adv and (spec.heavy_crackers or spec.light_crackers or spec.lube_plants):
        raise RefineryError("基础炼油没有重油/轻油，不能配裂解和润滑油")
    gated = coal or ((spec.lube_plants > 0 or HEAVY in spec.exports) and spec.heavy_crackers > 0)
    order = _stack_order(spec)
    n = len(order)
    y0 = 1 if gated else 0
    row = {k: y0 + 2 * i for i, k in enumerate(order)}
    T = y0 + 2 * n                       # 机器顶行
    lay = Layout(name=f"refinery:{spec.recipe}")
    conns: dict[str, list[tuple[int, str]]] = {k: [] for k in order}   # 总管 → [(列, stub/riser)]

    # ---- 化工厂 ----
    plants: list[tuple[str, int]] = ([(LUBE, k) for k in range(spec.lube_plants)]
                                     + [(HEAVY_CRACK, k) for k in range(spec.heavy_crackers)]
                                     + [(LIGHT_CRACK, k) for k in range(spec.light_crackers)])
    out_key = {LUBE: LUBE, HEAVY_CRACK: LIGHT, LIGHT_CRACK: GAS}
    plant_poles: list[tuple[int, int]] = []
    for i, (rn, _) in enumerate(plants):
        cx = 3 + 4 * i
        pmods = _fit_mods(data, "chemical-plant", rn, spec.modules) or None
        lay.place(data, "chemical-plant", cx - 1, T, N, recipe=rn, modules=pmods, role="refinery-machine")
        fl = [a.name for a in data.recipes[rn].ingredients if a.type == "fluid"]
        if len(fl) == 1:
            ports = [(cx + 1, fl[0])]          # 一种流体原料：两个口是同一个盒子，只接东口，西口外面留空
        else:
            ports = [(cx - 1, fl[0]), (cx + 1, fl[1])]
        for x, f in ports:
            # 煤液化下所有下游重油用户（润滑油 + 重油裂解）都吃限流后的余量，绝不抢炼油厂催化回环
            use_g = gated and f == HEAVY and (coal or rn == HEAVY_CRACK)
            key = GATED if use_g else f
            conns[key].append((x, "stub"))
        # 产物：东口 → 间隙列升回总管
        lay.place(data, PIPE, cx + 1, T + 3, role=fluid_role(_fluid(out_key[rn])))
        lay.place(data, PIPE, cx + 2, T + 3, role=fluid_role(_fluid(out_key[rn])))
        conns[out_key[rn]].append((cx + 2, "riser"))
        plant_poles.append((cx + 2, T))
    xr0 = max(3, 3 + 4 * len(plants)) if coal else 2 + 4 * len(plants)   # 煤液化多留 1 列空隙隔开化工厂出管与重油回环管
    if coal and plants:
        plant_poles.append((xr0 - 1, T))                                   # 跨重油回环管接回炼油厂电网
    # ---- 炼油厂 ----
    r = data.recipes[spec.recipe]
    r_in = {a.name for a in r.ingredients if a.type == "fluid"}
    r_out = {a.name for a in r.products if a.type == "fluid"}
    rmods = _fit_mods(data, "oil-refinery", spec.recipe, spec.modules) or None
    ref_poles: list[tuple[int, int]] = []
    rcx: list[int] = []
    for i in range(spec.refineries):
        left = xr0 + 1 + 6 * i
        cx = left + 2
        rcx.append(cx)
        lay.place(data, "oil-refinery", left, T, N, recipe=spec.recipe, modules=rmods, role="refinery-machine")
        for f, dx in ((HEAVY, -2), (LIGHT, 0), (GAS, 2)):
            if f in r_out:
                conns[f].append((cx + dx, "stub"))
        ref_poles.append((left + 5, T + 2))
        if coal:
            # 2.1.24 实测煤液化朝北：重油入 (-1,3)、运煤臂 (0,3)、蒸汽入 (+1,3)
            lay.place(data, PTG, cx - 1, T + 5, N, role=fluid_role(HEAVY))
            lay.place(data, PTG, cx - 1, T + 7, S, role=fluid_role(HEAVY))
            lay.place(data, spec.inserter, cx, T + 5, S, role="coal-feed")
            lay.place(data, PTG, cx + 1, T + 5, N, role=fluid_role(STEAM))
            lay.place(data, PTG, cx + 1, T + 9, S, role=fluid_role(STEAM))
            ref_poles.append((cx + 2, T + 5))                                      # 给运煤臂供电并连回 (left+5, T+2)
        else:
            if WATER in r_in:
                lay.place(data, PIPE, cx - 1, T + 5, role=fluid_role(WATER))       # 水口短管 → 水总管 T+6
            lay.place(data, PTG, cx + 1, T + 5, N, role=fluid_role(CRUDE))         # 原油口：钻过水总管
            lay.place(data, PTG, cx + 1, T + 7, S, role=fluid_role(CRUDE))
    n_boil = max(1, spec.steam_boilers) if coal else 0
    last_conn = max(x for cs in conns.values() for x, _ in cs)
    boil_right = (4 + 3 * n_boil) if coal else 0
    Ecol = max(last_conn, rcx[-1] + 2, boil_right) + 2     # 泵在 Ecol+1，储罐在 Ecol+3..Ecol+5

    # ---- 竖向接口 ----
    bottom = order[-1]
    for key, cs in conns.items():
        h = row[key]
        role = fluid_role(_fluid(key))
        for x, kind in cs:
            if kind == "stub":
                if key == bottom:
                    lay.place(data, PIPE, x, T - 1, role=role)
                    continue
                y_in = T - 1
                lay.place(data, PTG, x, y_in, S, role=role)
            else:
                y_in = T + 2
                lay.place(data, PTG, x, y_in, S, role=role)
            if y_in - (h + 1) > PTG_REACH:
                raise RefineryError(f"{key} 总管离机器 {y_in - h - 1} 格，超过地下管道 {PTG_REACH} 格")
            lay.place(data, PTG, x, h + 1, N, role=role)

    # ---- 对外产物口：最东边的竖管，下到南沿 ----
    y_bot = T + 16 if coal else T + 8
    if spec.sink_engines and GAS in row:
        y_bot = max(y_bot, row[GAS] + 13)        # 余气出口的蒸汽机下沿；南沿跟着下移，原油口/水口接长
    # 煤液化重油外导走限流总管 GATED（保持催化回环优先），其余产物直接走各自总管
    ex_hdr = {k: (GATED if coal and k == HEAVY else k) for k in spec.exports if (GATED if coal and k == HEAVY else k) in row}
    exports = sorted(ex_hdr, key=lambda k: -row[ex_hdr[k]])
    ex_col = {k: Ecol + 7 + 2 * i for i, k in enumerate(exports)}
    n_sink = spec.sink_engines
    if n_sink:
        if not adv or WATER not in row:
            raise RefineryError("余气出口要高级炼油或煤炭液化的石油气总管和水总管")
        gas_xs = [x for x, _ in conns[GAS]]
        X = max(gas_xs + [Ecol + 5] + list(ex_col.values())) + 1     # 石油气总管东端，储罐接在这格东边
        sink_cx = [X + 5 + spec.sink_gap + 4 * k for k in range(n_sink)]
        W_col = sink_cx[-1] + 3                                       # 水从最东边下来
    # ---- 总管 ----
    for key in order:
        xs = [x for x, _ in conns[key]]
        x_lo = 0 if key == WATER else min(xs) if xs else Ecol
        if coal and key == HEAVY:
            x_lo = min(x_lo, xr0)
        x_hi = max(xs) if xs else x_lo
        if key == GATED:
            x_hi = max(x_hi, Ecol)
        if key == HEAVY and gated:
            x_hi = max(x_hi, Ecol + 5)
        if key in ex_col and ex_hdr.get(key) == key:
            x_hi = max(x_hi, ex_col[key])
        if n_sink and key == GAS:
            x_hi = X
        if n_sink and key == WATER:
            x_hi = W_col
        for x in range(x_lo, x_hi + 1):
            lay.place(data, PIPE, x, row[key], role=fluid_role(_fluid(key)))
    # 煤液化重油外导走第 0 行：用水平地下管 (Ecol+2,0)↔(Ecol+6,0) 钻过重油储罐再连到 ex_col[HEAVY]
    if coal and HEAVY in ex_col:
        hr = fluid_role(HEAVY)
        lay.place(data, PTG, Ecol + 2, 0, W, role=hr)
        lay.place(data, PTG, Ecol + 6, 0, E, role=hr)
        for x in range(Ecol + 7, ex_col[HEAVY] + 1):
            lay.place(data, PIPE, x, 0, role=hr)
    occ_hdr = {(e.x, e.y) for e in lay.entities}
    for key, x in ex_col.items():
        hk = ex_hdr[key]
        y_start = 0 if (coal and key == HEAVY) else row[hk]
        role = fluid_role(key)
        ys_hit = [y for y in range(y_start + 1, y_bot + 1) if (x, y) in occ_hdr]
        if ys_hit:
            y_hi_ptg = min(ys_hit) - 1
            y_lo_ptg = max(ys_hit) + 1
            if y_hi_ptg <= y_start or y_lo_ptg > y_bot or y_lo_ptg - y_hi_ptg > PTG_REACH:
                raise RefineryError(f"{key} 导出管无法用地下管越过横向总管")
            for y in range(y_start + 1, y_hi_ptg):
                lay.place(data, PIPE, x, y, role=role)
            lay.place(data, PTG, x, y_hi_ptg, N, role=role)
            lay.place(data, PTG, x, y_lo_ptg, S, role=role)
            for y in range(y_lo_ptg + 1, y_bot + 1):
                lay.place(data, PIPE, x, y, role=role)
        else:
            for y in range(y_start + 1, y_bot + 1):
                lay.place(data, PIPE, x, y, role=role)
    # ---- 限流：泵 + 储罐 ----
    if gated:
        hr = fluid_role(HEAVY)
        lay.place(data, PUMP, Ecol + 1, row[GATED], N, role=hr,
                  gate=(Ecol + 4, 1, HEAVY, COAL_GATE_AT if coal else GATE_AT))     # 读储罐中心格
        lay.place(data, PIPE, Ecol + 1, 0, role=hr)
        lay.place(data, PIPE, Ecol, 0, role=hr)
        lay.place(data, TANK, Ecol + 3, 0, N, role=hr)                              # 南口 (Ecol+5,2)→(Ecol+5,3) 接重油总管
    # ---- 余气出口：储罐 → 泵（气过 80% 才开）→ 化工厂做固体燃料 → 机械臂 → 锅炉（朝南）→ 蒸汽机 ----
    if n_sink:
        rg = row[GAS]
        gr, wr = fluid_role(GAS), fluid_role(WATER)
        lay.place(data, TANK, X + 1, rg, N, role=gr)                                  # 西口 (X, rg) 接总管东端
        lay.place(data, PUMP, X + 4, rg + 2, E, role=gr, gate=(X + 2, rg + 1, GAS, SINK_AT))
        for x in range(X + 6, sink_cx[-1] + 2):
            lay.place(data, PIPE, x, rg + 2, role=gr)
        for cx in sink_cx:
            lay.place(data, "chemical-plant", cx - 1, rg + 3, N, recipe=SINK_RECIPE, role="gas-sink")
            lay.place(data, spec.inserter, cx, rg + 6, N, role="gas-sink")            # 从北边化工厂取，放进南边锅炉
            lay.place(data, "boiler", cx - 1, rg + 7, S, role="gas-sink")
            lay.place(data, "steam-engine", cx - 1, rg + 9, N, role="gas-sink")
            lay.place(data, PIPE, cx + 2, rg + 7, role=wr)                           # 锅炉之间串水
        for y in range(row[WATER] + 1, rg + 8):
            lay.place(data, PIPE, W_col, y, role=wr)
    # ---- 炼油厂下方 ----
    has_water = (WATER in r_in) or coal
    if coal:
        # 1) 重油催化回环竖管（沿 x=xr0 从 row[HEAVY] 下到 T+8，跳过下方横管与 T+6 煤带）
        hr = fluid_role(HEAVY)
        ys_hit = [y for y in range(row[HEAVY] + 1, T) if (xr0, y) in occ_hdr]
        if ys_hit:
            y_hi_p, y_lo_p = min(ys_hit) - 1, max(ys_hit) + 1
            for y in range(row[HEAVY] + 1, y_hi_p):
                lay.place(data, PIPE, xr0, y, role=hr)
            lay.place(data, PTG, xr0, y_hi_p, N, role=hr)
            lay.place(data, PTG, xr0, y_lo_p, S, role=hr)
            y_cur = y_lo_p + 1
        else:
            y_cur = row[HEAVY] + 1
        for y in range(y_cur, T + 5):
            lay.place(data, PIPE, xr0, y, role=hr)
        lay.place(data, PTG, xr0, T + 5, N, role=hr)
        lay.place(data, PTG, xr0, T + 7, S, role=hr)
        for x in range(xr0, rcx[-1]):
            lay.place(data, PIPE, x, T + 8, role=hr)
        # 2) 内置蒸汽锅炉（朝北，y=T+11..T+12）与 T+10 蒸汽总管
        sr = fluid_role(STEAM)
        bx_list = [4 + 3 * k for k in range(n_boil)]
        for bx in bx_list:
            lay.place(data, "boiler", bx, T + 11, N, role="coal-steam")
            lay.place(data, spec.inserter, bx + 1, T + 13, S, role="coal-feed")
        s_lo = min(bx_list[0] + 1, rcx[0] + 1)
        s_hi = max(bx_list[-1] + 1, rcx[-1] + 1)
        for x in range(s_lo, s_hi + 1):
            lay.place(data, PIPE, x, T + 10, role=sr)
        # 3) x=0 水竖管（连通上方裂解水总管、T+12 跳煤带喂锅炉、南沿水口）
        wr = fluid_role(WATER)
        w_top = row[WATER] + 1 if WATER in row else T + 12
        for y in range(w_top, y_bot + 1):
            lay.place(data, PIPE, 0, y, role=wr)
        lay.place(data, PTG, 1, T + 12, W, role=wr)
        lay.place(data, PTG, 3, T + 12, E, role=wr)
        # 4) 运煤带：南口 (2, y_bot) 北上 → 分流器 (2..3, T+15) → 东支喂锅炉 (T+14)、西支北上到 T+6 喂全部炼油厂
        spl = data.splitter_for(spec.belt)
        for y in range(y_bot, T + 15, -1):
            lay.place(data, spec.belt, 2, y, N, role="coal-feed")
        lay.place(data, spl, 2, T + 15, N, role="coal-feed")
        lay.belt_line(data, spec.belt, [(2, y) for y in range(T + 14, T + 6, -1)], N, role="coal-feed")
        lay.belt_line(data, spec.belt, [(x, T + 6) for x in range(2, rcx[-1] + 1)], E, role="coal-feed")
        lay.belt_line(data, spec.belt, [(x, T + 14) for x in range(3, bx_list[-1] + 2)], E, role="coal-feed")
    else:
        if has_water:
            for x in range(0, rcx[-1]):
                lay.place(data, PIPE, x, T + 6, role=fluid_role(WATER))
            top = row[WATER] + 1 if WATER in row else T + 7
            for y in range(top, y_bot + 1):
                if y != T + 6:
                    lay.place(data, PIPE, 0, y, role=fluid_role(WATER))
        for x in range(rcx[0] + 1, rcx[-1] + 2):
            lay.place(data, PIPE, x, y_bot, role=fluid_role(CRUDE))
        for cx in rcx:
            for y in range(T + 8, y_bot):
                lay.place(data, PIPE, cx + 1, y, role=fluid_role(CRUDE))
    # ---- 电线杆 ----
    pole = spec.pole
    for t in plant_poles + ref_poles:
        lay.place(data, pole, t[0], t[1], role="power")
    place_poles_along(lay, data, [(1, y) for y in range(0, T + 2)], pole)
    if coal:
        # 沿 x=1 跳过 (1, T+12) 水地下管，连到锅炉运煤臂行 T+13
        place_poles_along(lay, data, [(1, y) for y in range(T + 1, T + 12)], pole)
        lay.place(data, pole, 1, T + 13, role="power")
        for bx in [4 + 3 * k for k in range(n_boil)]:
            lay.place(data, pole, bx, T + 13, role="power")
    if gated:
        # 沿第 0 行从 (1,0) 往东接到泵旁边 (Ecol+2,1)
        step = int(data.poles[pole].wire_distance)
        last = (1, 0)
        for xx in range(1 + step, Ecol, step):
            lay.place(data, pole, xx, 0, role="power")
            last = (xx, 0)
        if math.hypot(Ecol + 2 - last[0], 1 - last[1]) > data.poles[pole].wire_distance:
            lay.place(data, pole, Ecol - 1, 0, role="power")
        lay.place(data, pole, Ecol + 2, 1, role="power")
    if n_sink:
        rg = row[GAS]
        path = ([(x, T + 2) for x in range(rcx[-1] + 3, Ecol + 7)] + [(Ecol + 6, y) for y in range(T + 1, rg + 2, -1)]
                + [(x, rg + 3) for x in range(Ecol + 7, sink_cx[0] - 1)])
        place_poles_along(lay, data, path, pole)
        for cx in sink_cx:
            lay.place(data, pole, cx + 2, rg + 4, role="power")
            lay.place(data, pole, cx + 2, rg + 11, role="power")

    # ---- 端口与速率 ----
    x = spec.crafts or spec.refineries * _per(data, spec.recipe, "oil-refinery")
    crude = 0.0 if coal else x * _amt(r.ingredients, CRUDE)
    water = x * _amt(r.ingredients, WATER)
    coal_rate = 0.0
    if coal:
        steam_s = x * _amt(r.ingredients, STEAM)
        water += steam_s / 10.0                                              # 2.0 水蒸比 1:10
        coal_boil = (steam_s * (data.power.boiler.target_temperature - data.power.water_temperature)
                     * data.power.steam_heat_capacity_j) / data.fuel_values[COAL]
        coal_rate = x * _amt(r.ingredients, COAL) + coal_boil
    for rn, cnt in ((HEAVY_CRACK, spec.heavy_crackers), (LIGHT_CRACK, spec.light_crackers)):
        if cnt:
            water += cnt * _per(data, rn, "chemical-plant") * _amt(data.recipes[rn].ingredients, WATER)
    water += n_sink * data.power.steam_engine.steam_per_s / 10.0             # 余气出口的锅炉水耗（2.0 水蒸比 1:10）
    if coal:
        lay.ports.append(Port(kind="in", name="coal", items=[COAL], x=2, y=y_bot, d=N, external=True, rate=coal_rate))
    else:
        lay.ports.append(Port(kind="in", name="crude", items=[CRUDE], x=rcx[-1] + 1, y=y_bot, d=N, external=True, rate=crude))
    if has_water:
        lay.ports.append(Port(kind="in", name="water", items=[WATER], x=0, y=y_bot, d=N, external=True, rate=water))
    for key, col in ex_col.items():
        lay.ports.append(Port(kind="out", name=key, items=[key], x=col, y=y_bot, d=S, external=True,
                              rate=spec.exports[key]))
    missing = [k for k in spec.exports if k not in ex_hdr]
    if missing:
        raise RefineryError(f"炼油块做不出 {missing}")
    lay.info = {"kind": "refinery", "recipe": spec.recipe, "refineries": spec.refineries, "crafts": x,
                "heavy_crackers": spec.heavy_crackers, "light_crackers": spec.light_crackers,
                "lube_plants": spec.lube_plants, "gated": gated, "crude": crude, "water": water,
                "coal": coal_rate, "steam_boilers": n_boil, "exports": dict(spec.exports), "stack": order,
                "gas_sink": n_sink}
    return lay
