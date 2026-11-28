"""公用设施：蒸汽发电区、研究中心阵列。

蒸汽发电（模板朝北：水在抽水泵北边）。比例由游戏数据算出，base 2.1.24 为：
    抽水泵 1200 水/秒；锅炉 1.8 MW，(165-15)℃ × 200 J = 每秒 60 蒸汽；蒸汽机每秒吃 30 蒸汽出 900 kW
    → 1 泵 : 20 锅炉 : 40 蒸汽机，满载 36 MW。
布局：
    第 0 列：抽水泵在 (0,0)，下方管道一路向南到锅炉行，再向东接第一台锅炉的西侧进水口；
    锅炉朝北排成一行（3x2，左右进出水口相邻即相连），每台锅炉正上方竖着两台蒸汽机（3x5）；
    每两台锅炉之间空一列（放一节管道续水，上方放电线杆，杆子两侧正好各贴一列蒸汽机）；
    锅炉南边一行烧煤机械臂（不用电），再往南一条煤带。
"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData, bundled
from server.geometry.templates.base import E, N, S, W, Layout, Port

YB = 11  # 锅炉所在行（上面两台蒸汽机占 1..10 行）


class SteamSpec(BaseModel):
    boilers: int = Field(gt=0)
    belt: str = "transport-belt"
    inserter: str = "burner-inserter"
    pole: str = "small-electric-pole"
    fuel: str = "coal"


def steam_ratio(data: GameData | None = None) -> dict[str, float]:
    data = data or bundled()
    pw = data.power
    steam = pw.steam_per_boiler()
    return {
        "steam_per_boiler": steam,
        "engines_per_boiler": steam / pw.steam_engine.steam_per_s,
        "boilers_per_pump": pw.offshore_pump.water_per_s / steam,
        "mw_per_boiler": pw.boiler.consumption_w / 1e6,
    }


def build_steam_power(spec: SteamSpec, data: GameData | None = None) -> Layout:
    data = data or bundled()
    ratio = steam_ratio(data)
    lay = Layout(name="steam-power")
    if spec.boilers > ratio["boilers_per_pump"] + 1e-9:
        raise ValueError(f"一台抽水泵最多带 {ratio['boilers_per_pump']:g} 台锅炉")
    engines_per = round(ratio["engines_per_boiler"])
    if abs(engines_per - ratio["engines_per_boiler"]) > 1e-9 or engines_per != 2:
        raise ValueError(f"模板按每台锅炉 2 台蒸汽机设计，当前数据是 {ratio['engines_per_boiler']:g}")

    lay.place(data, "offshore-pump", 0, 0, N)
    for y in range(1, YB + 2):
        lay.place(data, "pipe", 0, y)
    gap_cols: list[int] = [1]
    lay.place(data, "pipe", 1, YB + 1)
    x = 2
    boiler_x: list[int] = []
    for i in range(spec.boilers):
        boiler_x.append(x)
        lay.place(data, "boiler", x, YB, N)
        lay.place(data, "steam-engine", x, YB - 5, N)
        lay.place(data, "steam-engine", x, YB - 10, N)
        lay.place(data, spec.inserter, x + 1, YB + 2, S)       # 从南边煤带取，放进北边锅炉
        x += 3
        if i % 2 == 1 and i != spec.boilers - 1:
            lay.place(data, "pipe", x, YB + 1)
            gap_cols.append(x)
            x += 1
    right = x - 1
    if spec.boilers % 2 == 0:
        # 偶数台时最后一对锅炉东侧没有空列，补一列电线杆（奇数台时最后一台紧挨着上一个空列，已覆盖）
        gap_cols.append(right + 1)
    for g in gap_cols:
        lay.place(data, spec.pole, g, 3, role="power")
        lay.place(data, spec.pole, g, 8, role="power")
    lay.belt_line(data, spec.belt, [(xx, YB + 3) for xx in range(right, 1, -1)], W, role="fuel")

    fuel_per_s = spec.boilers * data.power.boiler.consumption_w / data.fuel_values[spec.fuel]
    lay.ports.append(Port(kind="in", name="fuel", items=[spec.fuel], x=right, y=YB + 3, d=W, rate=fuel_per_s,
                          external=True))
    mw = spec.boilers * engines_per * data.power.steam_engine.max_power_w / 1e6
    lay.info = {"kind": "steam_power", "boilers": spec.boilers, "engines": spec.boilers * engines_per, "pumps": 1,
                "max_mw": mw, "fuel_per_s": fuel_per_s, "pump_tile": [0, 0], "water_side": "north",
                "boiler_x": boiler_x}
    cap = data.belts[spec.belt].items_per_s
    if fuel_per_s > cap + 1e-9:
        lay.warnings.append(f"燃料 {fuel_per_s:g}/s 超过一条 {spec.belt}")
    return lay


def boilers_for_mw(mw: float, data: GameData | None = None) -> int:
    return math.ceil(mw / (steam_ratio(data)["mw_per_boiler"]) - 1e-9)


class LabSpec(BaseModel):
    labs: int = Field(gt=0)
    packs: list[str] = Field(default_factory=lambda: ["automation-science-pack", "logistic-science-pack"])
    belt: str = "transport-belt"
    inserter: str = "inserter"
    pole: str = "small-electric-pole"


def build_lab_array(spec: LabSpec, data: GameData | None = None) -> Layout:
    """两排研究中心夹一条科技包带（两种包各占一侧车道），带从顶部进、向南流。"""
    data = data or bundled()
    if len(spec.packs) > 2:
        raise ValueError("一条带最多两种科技包，多于两种请用两个阵列或改用研究中心互传")
    bad = [p for p in spec.packs if p not in data.lab_inputs]
    if bad:
        raise ValueError(f"研究中心不吃 {bad}")
    lay = Layout(name="labs")
    rows = math.ceil(spec.labs / 2)
    for m in range(rows):
        a = 1 + 3 * m
        lay.place(data, "lab", 0, a)
        lay.place(data, spec.inserter, 3, a, E)
        lay.place(data, spec.pole, 3, a + 1, role="power")
        if 2 * m + 1 < spec.labs:
            lay.place(data, "lab", 6, a)
            lay.place(data, spec.inserter, 5, a, W)
            lay.place(data, spec.pole, 5, a + 1, role="power")
    last = 1 + 3 * (rows - 1)
    lay.belt_line(data, spec.belt, [(4, y) for y in range(0, last + 1)], S, role="in")
    lay.ports.append(Port(kind="in", name="packs", items=list(spec.packs), x=4, y=0, d=S))
    lay.info = {"kind": "lab_array", "labs": spec.labs, "width": 9}
    return lay


# 发射井满载耗电：游戏原型 energy_usage 只有 250 kW（导出数据里的数），造火箭 / 发射时是 active_energy_usage，
# 实测 get_max_energy_usage = 3.99 MW（2.1.24 太空时代测试服读回；Mod 的 power_budget 也按这个算）
SILO_MAX_W = 3.99e6
ROCKET_PARTS = 50          # 一枚火箭要的零件数（实测 rocket_parts_required）


class SiloSpec(BaseModel):
    items: list[str] = Field(min_length=1, max_length=4)    # 原料（每种一个输入口；原版白瓶第 4 口送卫星）
    rates: dict[str, float] = Field(default_factory=dict)
    recipe: str = "rocket-part"
    belt: str = "transport-belt"
    inserter: str = "inserter"
    pole: str = "small-electric-pole"
    auto_launch: bool = False                                # 原版 2.1：send_to_orbit_automatically=true（塞卫星自动发射）
    modules: list[str] = Field(default_factory=list)         # 发射井 4 槽插件（如 4×产能3 省 28.6% 火箭零件原料）


def build_rocket_silo(spec: SiloSpec, data: GameData | None = None) -> Layout:
    """火箭发射井（9x9）挂在总线下面，3~4 种原料各一条带从顶上进：

        1~3 料：第 0 列 (1,2) 往东、第 6 列 (6,1) 往南、第 12 列 (11,2) 往西（完全兼容太空时代）；
        4 料（含原版卫星）：第 0 列 (1,2) 往东、第 4 列 (4,1) 往南、第 8 列 (8,1) 往南、第 12 列 (11,2) 往西。
    发射井占 x2..10、y2..10，支持建造时设配方、插件及原版 auto_launch（send_to_orbit_automatically）。"""
    data = data or bundled()
    lay = Layout(name="rocket-silo")
    lay.place(data, "rocket-silo", 2, 2, N, recipe=spec.recipe,
              auto_launch=spec.auto_launch, modules=list(spec.modules) or None)
    if len(spec.items) <= 3:
        cols = [(0, (1, 2), E), (6, (6, 1), S), (12, (11, 2), W)]
        poles = ((1, 3), (5, 1), (11, 3))
    else:
        cols = [(0, (1, 2), E), (4, (4, 1), S), (8, (8, 1), S), (12, (11, 2), W)]
        poles = ((1, 3), (5, 1), (9, 1), (11, 3))
    for item, (bx, (ix, iy), drop) in zip(spec.items, cols):
        ys = range(0, 3) if bx in (0, 12) else range(0, 1)
        lay.belt_line(data, spec.belt, [(bx, y) for y in ys], S, role="in")
        # 机械臂朝向 = 取料那一侧（和研究中心阵列同一约定）
        lay.place(data, spec.inserter, ix, iy, {E: W, W: E, S: N}[drop])
        lay.ports.append(Port(kind="in", name=item, items=[item], x=bx, y=0, d=S, rate=spec.rates.get(item, 0.0)))
    for px, py in poles:
        lay.place(data, spec.pole, px, py, role="power")
    lay.info = {"kind": "rocket_silo", "width": 13, "auto_launch": spec.auto_launch}
    return lay


class FluidTankSpec(BaseModel):
    """纯流体储罐接收点（总线外空地）：支持 plan_production 直接拉任意纯流体产线（润滑油/硫酸/水/原油等）。"""

    fluid: str
    rate: float = Field(gt=0)
    pole: str = "small-electric-pole"


def build_fluid_tank(spec: FluidTankSpec, data: GameData | None = None) -> Layout:
    from server.geometry.templates.fluids import PIPE, TANK, fluid_role
    data = data or bundled()
    role = fluid_role(spec.fluid)
    lay = Layout(name=f"fluid_tank:{spec.fluid}")
    lay.place(data, TANK, 0, 0, N, role=role)
    lay.place(data, PIPE, 2, 3, role=role)
    lay.place(data, spec.pole, 3, 0, role="power")
    lay.ports.append(Port(kind="in", name="in", items=[spec.fluid], x=2, y=3, d=N,
                          rate=spec.rate, external=True))
    lay.info = {"kind": "fluid_tank", "fluid": spec.fluid, "rate": spec.rate, "width": 4, "height": 4}
    return lay
