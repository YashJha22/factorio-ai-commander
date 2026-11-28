"""流体产线：化工厂或 2/3 型组装机做“吃流体”的配方，流体全部从模块南沿的外部管线口进来。

覆盖：塑料、硫磺、硫酸（流体产物）、电池、固体燃料、处理器、电动机、极速传送带……
（润滑油和裂解在炼油块里，见 refinery.py）。

模块内坐标（总线在北，y 向南；机器一排朝南，中心 cx=3+4k，间隙列 cx+2）：
    第 0 行   端口：成品口 (0,0) 朝北；固体原料口：一种时 (2,0)，两种时 (1,0) 和 (3,0)
    第 1 行   两种原料从两侧侧挤进 (2,1)（朝南、背后没有带子 → 两侧都是侧挤，各占一侧车道）；
              (4,1) 电线杆（接总线主干）
    第 2 行   输入带向东（两种原料各在一侧车道）
    第 3 行   成品带向西，到 x=0 转向北
    第 4 行   每台机器：(cx-1) 长臂取料；原料太多一台长臂不够时 (cx) 再放一台；
              (cx+1) 出料臂放到第 3 行；流体产物时 (cx+1) 是产物出口短管，经 (cx+2,4) 从间隙列地下钻到下方产物总管
    第 5-7 行 机器（朝南）；(cx+2,6) 电线杆
    第 8 行   机器南侧流体口：化工厂第一种流体在 (cx+1)、第二种在 (cx-1)；组装机在 (cx)
    第 9 行起 流体总管，每根隔一行；接第一根总管的口用普通短管，其余用地下管道（朝北接机器）
    最东边    每根总管一根竖管下到南沿，就是外部口（输入口 d=N，产物口 d=S），两两相隔 2 格

固体原料 3~4 种（只有组装机配方：钢筋混凝土、特快分流器）：前两种照旧走第 2 行；后两种走第二条输入带
（第 9 行）：口在最后一台机器东边 x0=last+2（只有一台时 6）（一种时 (x0,0)，两种时 (x0-1,0)、(x0+1,0) 从两侧侧挤进 (x0,1)），
沿第 x0 列向南、第 4→8 行地下穿过电线杆，第 9 行向西到第一台机器；每台机器 (cx±1,8) 两台机械臂从第 9 行抓、
放进机器；流体口 (cx,8) 改用地下管道钻过第 9 行，总管从第 11 行起。

不吃流体、固体原料 5~6 种（炼油厂、火箭发射井、能量装甲 Mk2，组装机阵列 X、Y 两条带放不下）：dry=True，
同一个模板不接流体：第五、六种走第三条输入带（第 10 行），口在 xz=x0+3（两种时 xz±1），沿第 xz 列直下到第 10 行
向西；每台机器 (cx,8) 一台长臂从第 10 行抓、放进机器。
"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field

from server.rules.gamedata import BEACON, GameData, bundled
from server.geometry.templates.base import E, N, S, W, Layout, Port
from server.geometry.templates.fluids import PIPE, PTG, PTG_REACH, fluid_role

FLUID_CATS = {"chemistry", "crafting-with-fluid"}
ASSEMBLERS_FLUID = ("assembling-machine-2", "assembling-machine-3")
ASSEMBLERS_ALL = ("assembling-machine-1",) + ASSEMBLERS_FLUID
H0 = 9                      # 第一根流体总管的行
Y2 = 9                      # 第二条输入带的行（3~4 种固体原料时）
Y3 = 10                     # 第三条输入带的行（不吃流体、5~6 种固体原料时）


class FluidModError(ValueError):
    pass


class FluidModSpec(BaseModel):
    recipe: str
    machine: str = "chemical-plant"
    machines: int = Field(gt=0)
    rate: float = Field(gt=0, description="目标产率（产物/秒）")
    long_in: int = Field(default=1, ge=1, le=2, description="每台机器几台长臂取料")
    belt: str = "transport-belt"
    inserter: str = "inserter"
    long_inserter: str = "long-handed-inserter"
    pole: str = "small-electric-pole"
    inserter_stack: int = 1
    dry: bool = False               # 不吃流体的多原料组装（5~6 种固体）
    modules: list[str] = Field(default_factory=list)
    beacons: bool = False
    beacon_modules: list[str] = Field(default_factory=list)


def fluid_recipe_info(recipe: str, data: GameData, dry: bool = False) -> dict[str, object]:
    """流体模块能不能做：要有流体原料，固体原料最多 2 种（组装机配方 4 种），产物恰好一种（固体或流体）。
    dry：不吃流体的组装机配方，固体原料最多 8 种（含蜘蛛机甲 spidertron）。"""
    r = data.recipes.get(recipe)
    if r is None:
        raise FluidModError(f"没有配方 {recipe}")
    if dry:
        outs = list(r.products)
        so_in = [(a.name, a.amount) for a in r.ingredients if a.type == "item"]
        if any(a.type == "fluid" for a in r.ingredients) or len(outs) != 1 or outs[0].type != "item":
            raise FluidModError(f"{recipe} 吃流体或不止一种产物，不走多原料组装")
        if len(so_in) > 8:
            raise FluidModError(f"{recipe} 要 {len(so_in)} 种固体原料，多原料组装最多八种（四条带）")
        if not any(set(r.categories) & set(data.machines[m].categories) for m in ASSEMBLERS_ALL if m in data.machines):
            raise FluidModError(f"{recipe} 不能在组装机里做")
        return {"fluids": [], "solids": so_in, "product": outs[0].name, "amount": outs[0].amount, "fluid_out": False,
                "time": r.time, "chem": False}
    cats = set(r.categories) & FLUID_CATS
    if not cats:
        raise FluidModError(f"{recipe} 不是化工厂/流体组装机配方")
    fl_in = [(a.name, a.amount) for a in r.ingredients if a.type == "fluid"]
    so_in = [(a.name, a.amount) for a in r.ingredients if a.type == "item"]
    outs = list(r.products)
    chem = "chemistry" in cats
    # 倒桶配方（empty-*-barrel）：无输入流体，产出 1 固体（空桶）+ 1 流体（如 water）
    fl_outs = [p for p in outs if p.type == "fluid"]
    so_outs = [p for p in outs if p.type == "item"]
    if not fl_in and len(fl_outs) == 1 and len(so_outs) == 1 and not chem and len(so_in) <= 2:
        return {"fluids": [], "solids": so_in, "product": so_outs[0].name, "amount": so_outs[0].amount,
                "fluid_out": False, "fluid_prod": (fl_outs[0].name, fl_outs[0].amount),
                "time": r.time, "chem": False}
    if len(outs) != 1:
        raise FluidModError(f"{recipe} 有 {len(outs)} 种产物，流体模块只做一种产物的配方")
    if len(so_in) > 4 or (len(so_in) > 2 and (chem or len(fl_in) != 1)):
        raise FluidModError(f"{recipe} 要 {len(so_in)} 种固体原料、{len(fl_in)} 种流体，流体模块最多两种固体"
                            "（组装机配方只吃一种流体时最多四种，两条带）")
    if len(fl_in) > (2 if chem else 1):
        raise FluidModError(f"{recipe} 要 {len(fl_in)} 种流体")
    if not fl_in:
        raise FluidModError(f"{recipe} 不用流体，走普通组装机产线")
    p = outs[0]
    return {"fluids": fl_in, "solids": so_in, "product": p.name, "amount": p.amount, "fluid_out": p.type == "fluid",
            "fluid_prod": None, "time": r.time, "chem": chem}


def machine_for(recipe: str, assembler: str, data: GameData, dry: bool = False) -> str:
    if dry:
        fluid_recipe_info(recipe, data, dry=True)
        return assembler if assembler in ASSEMBLERS_ALL else ASSEMBLERS_ALL[-1]
    info = fluid_recipe_info(recipe, data)
    if info["chem"]:
        return "chemical-plant"
    return assembler if assembler in ASSEMBLERS_FLUID else ASSEMBLERS_FLUID[0]


def _spec_effect(spec: FluidModSpec, data: GameData):  # type: ignore[no-untyped-def]
    use_b = bool(spec.beacons and spec.beacon_modules and data.can_beacon(spec.machine))
    return data.effect(spec.modules or None, spec.machine, spec.recipe,
                       beacon_modules=spec.beacon_modules if use_b else None, beacons=1 if use_b else 0)


def fluidmod_capacity(spec: FluidModSpec, data: GameData) -> tuple[float, list[str]]:
    """单台机器每秒合成次数（受机械臂吞吐限制，含插件和插件塔）和原因。"""
    info = fluid_recipe_info(spec.recipe, data, spec.dry)
    ef = _spec_effect(spec, data)
    crafts = data.machines[spec.machine].speed * ef.speed_mult / float(info["time"])  # type: ignore[arg-type]
    why: list[str] = []
    ins_s = data.inserter_of(spec.inserter) or data.inserters["inserter"]
    long_s = data.inserter_of(spec.long_inserter) or data.inserters["long-handed-inserter"]
    if not info["fluid_out"]:
        out_amt = float(info["amount"]) * ef.out_mult  # type: ignore[arg-type]
        out_cap = ins_s.items_per_s(spec.inserter_stack) / out_amt
        if out_cap < crafts:
            why.append(f"出料 {spec.inserter} 约 {out_cap * out_amt:.2f}/s")
            crafts = out_cap
    solids = list(info["solids"])  # type: ignore[call-overload]
    if solids:
        per = sum(float(a) for _, a in solids[:2])
        in_cap = spec.long_in * long_s.items_per_s(spec.inserter_stack) / per
        if in_cap < crafts:
            why.append(f"送料 {spec.long_in} 台 {spec.long_inserter} 约 {in_cap * per:.2f}/s")
            crafts = in_cap
    if len(solids) > 6:
        per = sum(float(a) for _, a in solids[6:8])
        in_cap = ins_s.items_per_s(spec.inserter_stack) / per
        if in_cap < crafts:
            why.append(f"第四条带送料 1 台 {spec.inserter} 约 {in_cap * per:.2f}/s")
            crafts = in_cap
    if len(solids) > 4:
        per = sum(float(a) for _, a in solids[4:6])
        in_cap = long_s.items_per_s(spec.inserter_stack) / per
        if in_cap < crafts:
            why.append(f"第三条带送料 1 台 {spec.long_inserter} 约 {in_cap * per:.2f}/s")
            crafts = in_cap
    if len(solids) > 2:
        per = sum(float(a) for _, a in solids[2:4])
        in_cap = 2 * ins_s.items_per_s(spec.inserter_stack) / per
        if in_cap < crafts:
            why.append(f"第二条带送料 2 台 {spec.inserter} 约 {in_cap * per:.2f}/s")
            crafts = in_cap
    return crafts, why


def fluidmod_sizes(recipe: str, rate: float, machine: str, data: GameData, inserter: str = "inserter",
                   long_inserter: str = "long-handed-inserter", stack: int = 1, dry: bool = False,
                   modules: list[str] | None = None, beacons: bool = False,
                   beacon_modules: list[str] | None = None) -> tuple[int, int]:
    """(机器台数, 每台长臂数)。一台长臂跟不上机器就放两台。"""
    best = (0, 1)
    for long_in in (1, 2):
        probe = FluidModSpec(recipe=recipe, machine=machine, machines=1, rate=rate, long_in=long_in, inserter=inserter,
                             long_inserter=long_inserter, inserter_stack=stack, dry=dry,
                             modules=list(modules or []), beacons=beacons, beacon_modules=list(beacon_modules or []))
        crafts, _ = fluidmod_capacity(probe, data)
        ef = _spec_effect(probe, data)
        info = fluid_recipe_info(recipe, data, dry)
        per = crafts * float(info["amount"]) * ef.out_mult  # type: ignore[arg-type]
        n = max(1, math.ceil(rate / per - 1e-9))
        if best[0] == 0 or n < best[0]:
            best = (n, long_in)
        if not info["solids"]:
            break
    return best


def build_fluidmod(spec: FluidModSpec, data: GameData | None = None) -> Layout:
    data = data or bundled()
    info = fluid_recipe_info(spec.recipe, data, spec.dry)
    if spec.dry and spec.machine not in ASSEMBLERS_ALL:
        raise FluidModError(f"多原料组装要组装机（{spec.machine}）")
    elif spec.dry:
        pass
    elif info["chem"] and spec.machine != "chemical-plant":
        raise FluidModError(f"{spec.recipe} 要化工厂")
    if not info["chem"] and spec.machine not in ASSEMBLERS_FLUID:
        raise FluidModError(f"{spec.recipe} 要 2 型或 3 型组装机（{spec.machine} 没有流体口）")
    fluids: list[tuple[str, float]] = info["fluids"]  # type: ignore[assignment]
    solids: list[tuple[str, float]] = info["solids"]  # type: ignore[assignment]
    product = str(info["product"])
    fluid_out = bool(info["fluid_out"])
    n = spec.machines
    lay = Layout(name=f"fluid:{spec.recipe}")
    belt = spec.belt
    has4 = len(solids) > 6
    use_b = bool(spec.beacons and spec.beacon_modules and data.can_beacon(spec.machine) and not has4)
    if use_b:
        # 每两台机器夹一座 3×3 插件塔（都在第 5..7 行）：[机器(b0+2..b0+4), 杆列(b0+5), 插件塔(b0+6..b0+8), 杆列(b0+9), 机器(b0+10..b0+12), 杆列(b0+13)]
        # 相邻组之间隔 5 格，每台机器恰好受 1 座插件塔影响（间隔 1 格 ≤ 2），两侧小电线杆完整覆盖第 4..8 行全部机械臂与机器
        cxs = [12 * (k // 2) + (3 if k % 2 == 0 else 11) for k in range(n)]
        beacon_xs = [12 * g + 6 for g in range((n + 1) // 2)]
        east_end = max(cxs[-1] + 2, beacon_xs[-1] + 3)
    elif has4:
        # 7~8 种固体原料（如蜘蛛机甲）：第 3 行改走第 4 条输入带，产物由机器东侧 (cx+2,5) 机械臂出到 (cx+3) 下穿至第 12 行回程
        cxs = [3 + 5 * k for k in range(n)]
        beacon_xs = []
        east_end = cxs[-1] + 4
    else:
        cxs = [3 + 4 * k for k in range(n)]
        beacon_xs = []
        east_end = cxs[-1] + 2
    last = cxs[-1]

    # ---- 传送带 ----
    ug = data.underground_for(belt)
    if has4:
        # 出料回程：第 12 行向西到 x=0，再沿 x=0 向北直出 (0,0)
        lay.belt_line(data, belt, [(x, 12) for x in range(last + 3, 0, -1)], W, role="out")
        lay.belt_line(data, belt, [(0, y) for y in range(12, -1, -1)], N, role="out")
    elif not fluid_out:
        lay.belt_line(data, belt, [(x, 3) for x in range(last + 1, 0, -1)], W, role="out")
        lay.belt_line(data, belt, [(0, y) for y in (3, 2, 1, 0)], N, role="out")
    in_end = last if (spec.long_in == 2 and not has4) else last - 1
    solids4 = solids[6:8]
    solids3 = solids[4:6]
    solids2 = solids[2:4]
    solids = solids[:2]
    x0 = max(east_end, 6)          # 只有一台机器时 (4,1) 是电线杆，第二条带的口往东挪（带插件塔时还在最东塔东侧）
    if solids2:
        if len(solids2) == 1:
            lay.belt_line(data, belt, [(x0, 0), (x0, 1)], S, role="in")
        else:
            lay.place(data, belt, x0 - 1, 0, S, role="in")
            lay.place(data, belt, x0 - 1, 1, E, role="in")
            lay.place(data, belt, x0 + 1, 0, S, role="in")
            lay.place(data, belt, x0 + 1, 1, W, role="in")
            lay.place(data, belt, x0, 1, S, role="in")
        lay.belt_line(data, belt, [(x0, 2), (x0, 3)], S, role="in")
        lay.place(data, ug, x0, 4, S, ug="input", role="in")              # 钻过最后一台机器东边的电线杆
        lay.place(data, ug, x0, 8, S, ug="output", role="in")
        lay.belt_line(data, belt, [(x, Y2) for x in range(x0, 1, -1)], W, role="in")
    xz = x0 + 3
    if solids3:
        if len(solids3) == 1:
            lay.belt_line(data, belt, [(xz, y) for y in range(0, Y3)], S, role="in")
        else:
            lay.place(data, belt, xz - 1, 0, S, role="in")
            lay.place(data, belt, xz - 1, 1, E, role="in")
            lay.place(data, belt, xz + 1, 0, S, role="in")
            lay.place(data, belt, xz + 1, 1, W, role="in")
            lay.belt_line(data, belt, [(xz, y) for y in range(1, Y3)], S, role="in")
        lay.belt_line(data, belt, [(x, Y3) for x in range(xz, 2, -1)], W, role="in")
    xw = xz + 3
    if solids4:
        # 第 4 条输入带（7~8 种原料）：从 xw 列进入第 3 行向西，用地下带跳过 x0 和 xz 两根竖向进料带
        if len(solids4) == 1:
            lay.belt_line(data, belt, [(xw, 0), (xw, 1), (xw, 2)], S, role="in")
        else:
            lay.place(data, belt, xw - 1, 0, S, role="in")
            lay.place(data, belt, xw - 1, 1, E, role="in")
            lay.place(data, belt, xw + 1, 0, S, role="in")
            lay.place(data, belt, xw + 1, 1, W, role="in")
            lay.belt_line(data, belt, [(xw, 1), (xw, 2)], S, role="in")
        # 第 3 行：xw → xz+1 地面，xz+1 一跳钻地下到 x0-1 越过 xz 和 x0 两根竖带（跨度 4 格，黄地下带也够），再地面西行到 x=3（首台机器取料列，不碰 x=0 出料回程带）
        lay.belt_line(data, belt, [(x, 3) for x in range(xw, xz + 1, -1)], W, role="in")
        lay.place(data, ug, xz + 1, 3, W, ug="input", role="in")
        lay.place(data, ug, x0 - 1, 3, W, ug="output", role="in")
        lay.belt_line(data, belt, [(x, 3) for x in range(x0 - 2, 2, -1)], W, role="in")
    if len(solids) == 1:
        lay.belt_line(data, belt, [(2, 0), (2, 1)], S, role="in")
    elif len(solids) == 2:
        lay.place(data, belt, 1, 0, S, role="in")
        lay.place(data, belt, 1, 1, E, role="in")
        lay.place(data, belt, 3, 0, S, role="in")
        lay.place(data, belt, 3, 1, W, role="in")
        lay.place(data, belt, 2, 1, S, role="in")
    if solids:
        lay.belt_line(data, belt, [(x, 2) for x in range(2, in_end + 1)], E, role="in")
    lay.place(data, spec.pole, 4, 1, role="power")
    lay.place(data, spec.pole, 1, 6, role="power")                       # 第一台机器西侧的长臂

    # ---- 机器 ----
    fluid_prod: tuple[str, float] | None = info.get("fluid_prod")  # type: ignore[assignment]
    out_role = fluid_role(product) if fluid_out else ""
    conns: dict[str, list[tuple[int, str]]] = {f: [] for f, _ in fluids}
    if fluid_out:
        conns[product] = []
    if fluid_prod is not None:
        conns[fluid_prod[0]] = []
    for cx in cxs:
        lay.place(data, spec.machine, cx - 1, 5, N if fluid_prod else S, recipe=spec.recipe,
                  modules=list(spec.modules) if spec.modules else None, role="fluid-machine")
        if solids:
            lay.place(data, spec.long_inserter, cx - 1, 4, N)           # 从第 2 行抓、放进机器
            if spec.long_in == 2 and not has4:
                lay.place(data, spec.long_inserter, cx, 4, N)
        if solids4:
            lay.place(data, spec.inserter, cx, 4, N)                    # 从第 3 行抓第 7~8 种原料、放进机器
        if solids2:
            lay.place(data, spec.inserter, cx - 1, 8, S)                   # 从第 9 行抓、放进机器
            lay.place(data, spec.inserter, cx + 1, 8, S)
        if solids3:
            lay.place(data, spec.long_inserter, cx, 8, S)                  # 从第 10 行抓、放进机器
        if fluid_out:
            lay.place(data, PIPE, cx + 1, 4, role=out_role)               # 化工厂朝南时产物口在北侧 (±1,-2)
            lay.place(data, PIPE, cx + 2, 4, role=out_role)
            conns[product].append((cx + 2, "riser"))
        elif has4:
            lay.place(data, spec.inserter, cx + 2, 5, W)                   # 从机器东侧抓出到 cx+3
            lay.belt_line(data, belt, [(cx + 3, y) for y in (5, 6, 7)], S, role="out")
            lay.place(data, ug, cx + 3, 8, S, ug="input", role="out")      # 地下钻过第 9、10 行输入带
            lay.place(data, ug, cx + 3, 11, S, ug="output", role="out")
        else:
            lay.place(data, spec.inserter, cx + 1, 4, S)                  # 从机器抓、放到第 3 行
        lay.place(data, spec.pole, cx + 2, 6, role="power")
        if info["chem"]:
            # 朝南时第一种流体原料在 (1,2)、第二种在 (-1,2)；只有一种时两个口是同一个盒子，接东口
            conns[fluids[0][0]].append((cx + 1, "stub"))
            if len(fluids) == 2:
                conns[fluids[1][0]].append((cx - 1, "stub"))
        elif fluids:
            conns[fluids[0][0]].append((cx, "stub"))
        elif fluid_prod is not None:
            # 倒桶组装机朝北：南侧流体出口 (0,+2) 正对 (cx, 8)，直落第 9 行流体输出总管
            conns[fluid_prod[0]].append((cx, "stub"))
    for g_idx, bx in enumerate(beacon_xs):
        lay.place(data, BEACON, bx, 5, N, modules=list(spec.beacon_modules), role="beacon")
        if 2 * g_idx + 1 < n or solids2 or solids3:
            lay.place(data, spec.pole, bx + 3, 6, role="power")

    # ---- 流体总管 ----
    order = [f for f, _ in fluids] + ([product] if fluid_out else []) + ([fluid_prod[0]] if fluid_prod else [])
    h0 = Y2 + 2 if solids2 else H0
    row = {f: h0 + 2 * i for i, f in enumerate(order)}
    for f in order:
        h = row[f]
        role = fluid_role(f)
        for x, kind in conns[f]:
            if kind == "stub":
                if h == H0:
                    lay.place(data, PIPE, x, 8, role=role)
                    continue
                y_in = 8
                lay.place(data, PTG, x, y_in, N, role=role)
            else:
                y_in = 5
                lay.place(data, PTG, x, y_in, N, role=role)              # 产物：接 (cx+2,4)，地下往南
            if (h - 1) - y_in > PTG_REACH:
                raise FluidModError(f"{f} 总管离机器口 {(h - 1) - y_in} 格，超过地下管道 {PTG_REACH} 格")
            lay.place(data, PTG, x, h - 1, S, role=role)
    y_bot = h0 + 2 * (len(order) - 1) + 2
    x_end = max(last + 3, east_end + 1)
    col = {f: x_end + 2 * (len(order) - 1 - i) for i, f in enumerate(order)}   # 越靠下的总管竖管越靠西
    for f in order:
        xs = [x for x, _ in conns[f]]
        for x in range(min(xs), col[f] + 1):
            lay.place(data, PIPE, x, row[f], role=fluid_role(f))
        for y in range(row[f] + 1, y_bot + 1):
            lay.place(data, PIPE, col[f], y, role=fluid_role(f))

    # ---- 速率与端口 ----
    crafts, why = fluidmod_capacity(spec, data)
    ef = _spec_effect(spec, data)
    amount = float(info["amount"]) * ef.out_mult  # type: ignore[arg-type]
    cap = n * crafts * amount
    rate = min(spec.rate, cap)
    craft_s = rate / amount
    if spec.rate > cap + 1e-9:
        lay.warnings.append(f"{n} 台 {spec.machine} 最多 {cap:.2f}/s" + (f"（{'，'.join(why)}）" if why else ""))
    bcap = data.belts[belt].items_per_s
    if fluid_out:
        lay.ports.append(Port(kind="out", name=product, items=[product], x=col[product], y=y_bot, d=S, external=True,
                              rate=rate))
    else:
        lay.ports.append(Port(kind="out", name="out", items=[product], x=0, y=0, d=N, rate=rate))
        if rate > bcap + 1e-9:
            lay.warnings.append(f"{product} {rate:.2f}/s 超过一条 {belt}")
    if fluid_prod is not None:
        fp_name, fp_amt = fluid_prod
        lay.ports.append(Port(kind="out", name=fp_name, items=[fp_name], x=col[fp_name], y=y_bot, d=S, external=True,
                              rate=craft_s * fp_amt))
    if len(solids) == 1:
        lay.ports.append(Port(kind="in", name="in", items=[solids[0][0]], x=2, y=0, d=S, rate=craft_s * solids[0][1]))
    elif len(solids) == 2:
        for (item, amt), x, nm in ((solids[0], 1, "in_a"), (solids[1], 3, "in_b")):
            r = craft_s * amt
            lay.ports.append(Port(kind="in", name=nm, items=[item], x=x, y=0, d=S, rate=r))
            if r > bcap / 2 + 1e-9:
                lay.warnings.append(f"{item} 要 {r:.2f}/s，超过单侧车道 {bcap / 2:g}/s")
    if len(solids2) == 1:
        lay.ports.append(Port(kind="in", name="in_c", items=[solids2[0][0]], x=x0, y=0, d=S,
                              rate=craft_s * solids2[0][1]))
    for (item, amt), x, nm in zip(solids2 if len(solids2) == 2 else [], (x0 - 1, x0 + 1), ("in_c", "in_d")):
        r = craft_s * amt
        lay.ports.append(Port(kind="in", name=nm, items=[item], x=x, y=0, d=S, rate=r))
        if r > bcap / 2 + 1e-9:
            lay.warnings.append(f"{item} 要 {r:.2f}/s，超过单侧车道 {bcap / 2:g}/s")
    if len(solids3) == 1:
        lay.ports.append(Port(kind="in", name="in_e", items=[solids3[0][0]], x=xz, y=0, d=S,
                              rate=craft_s * solids3[0][1]))
    for (item, amt), x, nm in zip(solids3 if len(solids3) == 2 else [], (xz - 1, xz + 1), ("in_e", "in_f")):
        r = craft_s * amt
        lay.ports.append(Port(kind="in", name=nm, items=[item], x=x, y=0, d=S, rate=r))
    if len(solids4) == 1:
        lay.ports.append(Port(kind="in", name="in_g", items=[solids4[0][0]], x=xw, y=0, d=S,
                              rate=craft_s * solids4[0][1]))
    for (item, amt), x, nm in zip(solids4 if len(solids4) == 2 else [], (xw - 1, xw + 1), ("in_g", "in_h")):
        r = craft_s * amt
        lay.ports.append(Port(kind="in", name=nm, items=[item], x=x, y=0, d=S, rate=r))
    for f, amt in fluids:
        lay.ports.append(Port(kind="in", name=f, items=[f], x=col[f], y=y_bot, d=N, external=True, rate=craft_s * amt))
    lay.info = {"kind": "fluidmod", "recipe": spec.recipe, "machine": spec.machine, "rate": rate, "cap": cap,
                "crafts_per_machine": crafts, "machines": n, "long_in": spec.long_in,
                "fluids": {f: craft_s * a for f, a in fluids}, "product": product, "fluid_out": fluid_out}
    return lay
