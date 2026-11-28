"""化工产线：炼油厂（基础炼油）就地产石油气，化工厂做塑料/硫磺这类“流体进、固体出”的配方，成品上总线。

石油气不上总线，整条“原油 → 石油气 → 化工”都在一个模块里；模块对外只有：
顶部固体输入口（塑料的煤，来自总线）和成品口；底部原油口、水口（外部管线送来，见 fluid_supply.py）。

模块内坐标（总线在北，y 向南；nr 座炼油厂在西，nc 座化工厂在东）：
    第 0 行   端口：成品口 (xo,0) 朝北；固体输入口 (xi,0) 朝南（xi = xo+1）
    第 1 行   固体输入带，向东（长臂从这里抓）
    第 2 行   成品带，向西，到 xo 转向北
    第 3 行   每座化工厂：长臂 (cx-1) 朝北放料、电线杆 (cx)、机械臂 (cx+1) 朝南出料
    第 4-6 行 化工厂（朝南，中心 (cx,5)，cx 间隔 4）
    第 7-9 行 石油气竖管 (cx-1)；水的地下管道入口 (cx+1,7) 朝北
    第 10 行  石油气总管，西起炼油厂出口、东到最后一座化工厂
    第 11 行  炼油厂出口短管 (rx+2,11)，其余空着（总管不贴炼油厂走）
    第 12-16 行 炼油厂（朝北，中心 (rx,14)，rx = 2+6i），间隙列 6i+5 放电线杆 (第 3、8、14 行)
    第 17 行  炼油厂原油口短管 (rx+1,17)；水的地下管道出口 (cx+1,17) 朝南
    第 18 行  原油总管（炼油厂下方，西端是原油口）；水总管（化工厂下方，东端是水口）
所有管子离机器至少隔一行，只有接口那一格的短管贴着机器：炼油厂换成别的配方时多出来的口也接不到总管。
"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData, bundled
from server.geometry.templates.base import E, N, S, W, Layout, Port
from server.geometry.templates.fluids import PIPE, PTG, fluid_role

GAS = "petroleum-gas"
OIL_RECIPE = "basic-oil-processing"
FLUID_INPUTS = {GAS, "water"}


class ChemError(ValueError):
    pass


class ChemSpec(BaseModel):
    recipe: str = "plastic-bar"
    plants: int = Field(gt=0)
    refineries: int = Field(gt=0)
    rate: float = Field(gt=0, description="目标产率（物品/秒），决定原油/水口的流量")
    belt: str = "transport-belt"
    inserter: str = "inserter"
    long_inserter: str = "long-handed-inserter"
    pole: str = "small-electric-pole"
    inserter_stack: int = 1


def chem_recipe_info(recipe: str, data: GameData) -> dict[str, object]:
    """配方是不是本模板能做的：流体原料只有石油气/水、没有流体产物、最多一种固体原料、一种固体产物。"""
    r = data.recipes.get(recipe)
    if r is None or "chemistry" not in r.categories:
        raise ChemError(f"{recipe} 不是化工厂配方")
    fl_in = {a.name: a.amount for a in r.ingredients if a.type == "fluid"}
    so_in = {a.name: a.amount for a in r.ingredients if a.type == "item"}
    fl_out = [a.name for a in r.products if a.type == "fluid"]
    so_out = [a for a in r.products if a.type == "item"]
    bad = set(fl_in) - FLUID_INPUTS
    if bad:
        raise ChemError(f"{recipe} 要 {sorted(bad)}，目前只支持用石油气和水的化工配方（暂不支持硫酸、润滑油、高级炼油）")
    if fl_out:
        raise ChemError(f"{recipe} 产出流体 {fl_out}，目前只支持产固体的化工配方")
    if len(so_in) > 1 or len(so_out) != 1:
        raise ChemError(f"{recipe} 固体原料 {sorted(so_in)}、产物 {[a.name for a in so_out]}，模板只支持一进一出")
    return {"fluids": fl_in, "solid": next(iter(so_in.items()), None), "product": so_out[0].name,
            "amount": so_out[0].amount, "time": r.time}


def chem_capacity(spec: ChemSpec, data: GameData) -> tuple[float, list[str]]:
    """单座化工厂每秒合成次数（受机械臂吞吐限制）和原因。"""
    info = chem_recipe_info(spec.recipe, data)
    crafts = data.machines["chemical-plant"].speed / float(info["time"])  # type: ignore[arg-type]
    why: list[str] = []
    out_cap = data.inserters[spec.inserter].items_per_s(spec.inserter_stack) / float(info["amount"])  # type: ignore[arg-type]
    if out_cap < crafts:
        why.append(f"出料 {spec.inserter} 约 {out_cap * float(info['amount']):.2f}/s")  # type: ignore[arg-type]
        crafts = out_cap
    solid = info["solid"]
    if solid:
        in_cap = data.inserters[spec.long_inserter].items_per_s(spec.inserter_stack) / float(solid[1])  # type: ignore[index]
        if in_cap < crafts:
            why.append(f"送料 {spec.long_inserter} 约 {in_cap * float(solid[1]):.2f}/s")  # type: ignore[index]
            crafts = in_cap
    return crafts, why


def gas_per_s(data: GameData) -> float:
    r = data.recipes[OIL_RECIPE]
    return next(p.amount for p in r.products if p.name == GAS) / r.time * data.machines["oil-refinery"].speed


def crude_per_gas(data: GameData) -> float:
    r = data.recipes[OIL_RECIPE]
    return next(a.amount for a in r.ingredients if a.name == "crude-oil") / next(p.amount for p in r.products if p.name == GAS)


def chem_sizes(recipe: str, rate: float, data: GameData, inserter: str = "inserter",
               long_inserter: str = "long-handed-inserter", stack: int = 1) -> tuple[int, int]:
    """(化工厂座数, 炼油厂座数)。炼油厂按要的产率配，不按化工厂满产。"""
    info = chem_recipe_info(recipe, data)
    probe = ChemSpec(recipe=recipe, plants=1, refineries=1, rate=rate, inserter=inserter, long_inserter=long_inserter,
                     inserter_stack=stack)
    crafts, _ = chem_capacity(probe, data)
    per = crafts * float(info["amount"])  # type: ignore[arg-type]
    plants = max(1, math.ceil(rate / per - 1e-9))
    gas = rate / float(info["amount"]) * float(info["fluids"].get(GAS, 0.0))  # type: ignore[union-attr, arg-type]
    refineries = max(1, math.ceil(gas / gas_per_s(data) - 1e-9))
    return plants, refineries


def build_chem(spec: ChemSpec, data: GameData | None = None) -> Layout:
    data = data or bundled()
    info = chem_recipe_info(spec.recipe, data)
    fluids: dict[str, float] = info["fluids"]  # type: ignore[assignment]
    if GAS not in fluids:
        raise ChemError(f"{spec.recipe} 不用石油气，不需要炼油厂")
    product = str(info["product"])
    solid = info["solid"]
    water = "water" in fluids
    nr, nc = spec.refineries, spec.plants
    lay = Layout(name=f"chem:{spec.recipe}")
    gas_r, oil_r, water_r = fluid_role(GAS), fluid_role("crude-oil"), fluid_role("water")

    # ---- 炼油厂 ----
    rxs = [2 + 6 * i for i in range(nr)]
    for i, rx in enumerate(rxs):
        lay.place(data, "oil-refinery", rx - 2, 12, N, recipe=OIL_RECIPE, role="chem-machine")
        lay.place(data, PIPE, rx + 2, 11, role=gas_r)            # 石油气出口短管
        lay.place(data, PIPE, rx + 1, 17, role=oil_r)            # 原油口短管
        g = 6 * i + 5
        for y in (3, 8, 14):
            lay.place(data, spec.pole, g, y, role="power")
    for x in range(rxs[0] + 1, rxs[-1] + 2):
        lay.place(data, PIPE, x, 18, role=oil_r)                 # 原油总管
    # ---- 化工厂 ----
    cx0 = 6 * nr + 2
    cxs = [cx0 + 4 * k for k in range(nc)]
    xo, xi = cx0 - 2, cx0 - 1
    for cx in cxs:
        lay.place(data, "chemical-plant", cx - 1, 4, S, recipe=spec.recipe, role="chem-machine")
        if solid:
            lay.place(data, spec.long_inserter, cx - 1, 3, N)     # 从第 1 行抓、放进化工厂
        lay.place(data, spec.inserter, cx + 1, 3, S)              # 从化工厂抓、放到第 2 行
        lay.place(data, spec.pole, cx, 3, role="power")
        for y in (7, 8, 9):
            lay.place(data, PIPE, cx - 1, y, role=gas_r)          # 石油气竖管（朝南时石油气口在 (-1,2)）
        if water:
            lay.place(data, PTG, cx + 1, 7, N, role=water_r)      # 水口在 (1,2)：地下管道钻过石油气总管
            lay.place(data, PTG, cx + 1, 17, S, role=water_r)
    for x in range(rxs[0] + 2, cxs[-1]):
        lay.place(data, PIPE, x, 10, role=gas_r)                  # 石油气总管
    if water:
        for x in range(cxs[0] + 1, cxs[-1] + 2):
            lay.place(data, PIPE, x, 18, role=water_r)            # 水总管
    # ---- 传送带 ----
    lay.belt_line(data, spec.belt, [(x, 2) for x in range(xo + 1, cxs[-1] + 2)], W, role="out")
    lay.belt_line(data, spec.belt, [(xo, y) for y in (2, 1, 0)], N, role="out")
    if solid:
        lay.place(data, spec.belt, xi, 0, S, role="in")
        lay.belt_line(data, spec.belt, [(x, 1) for x in range(xi, cxs[-1])], E, role="in")

    # ---- 速率 ----
    crafts, why = chem_capacity(spec, data)
    amount = float(info["amount"])  # type: ignore[arg-type]
    cap = nc * crafts * amount
    rate = min(spec.rate, cap)
    craft_s = rate / amount
    gas = craft_s * fluids[GAS]
    crude = gas * crude_per_gas(data)
    if gas > nr * gas_per_s(data) + 1e-9:
        lay.warnings.append(f"石油气要 {gas:.1f}/s，{nr} 座炼油厂只能出 {nr * gas_per_s(data):.1f}/s")
    if spec.rate > cap + 1e-9:
        lay.warnings.append(f"{nc} 座化工厂最多 {cap:.2f}/s" + (f"（{'，'.join(why)}）" if why else ""))
    lay.ports.append(Port(kind="out", name="out", items=[product], x=xo, y=0, d=N, rate=rate))
    if solid:
        lay.ports.append(Port(kind="in", name="in", items=[solid[0]], x=xi, y=0, d=S,  # type: ignore[index]
                              rate=craft_s * float(solid[1])))  # type: ignore[index]
    lay.ports.append(Port(kind="in", name="crude", items=["crude-oil"], x=rxs[0] + 1, y=18, d=N, external=True,
                          rate=crude))
    if water:
        lay.ports.append(Port(kind="in", name="water", items=["water"], x=cxs[-1] + 1, y=18, d=N, external=True,
                              rate=craft_s * fluids["water"]))
    lay.info = {"kind": "chem", "rate": rate, "cap": cap, "crafts_per_plant": crafts, "gas": gas, "crude": crude,
                "water": craft_s * fluids.get("water", 0.0), "refineries": nr, "plants": nc}
    return lay
