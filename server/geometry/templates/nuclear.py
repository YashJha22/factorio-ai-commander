"""核电站模板（阶段 D4）：1×1（40 MW）、2×1（160 MW）或 2×2（480 MW）对称核反应堆 + 热交换器 + 汽轮机，总线外空地建设。

2.1.24 实机验证过的物理与热力学参数：
- 核反应堆 nuclear-reactor（5×5）：单座基础热功率 40 MW，相邻加成 +100%/每座紧贴的运行反应堆：
  1 座 = 40 MW，2 座并排（2×1）= 2 × 80 MW = 160 MW，4 座方阵（2×2）= 4 × 120 MW = 480 MW。
- 铀燃料棒 uranium-fuel-cell：8 GJ/根 → 每座反应堆恒定消耗 1 根 / 200 秒 = 0.005 根/秒，
  烧完产出枯竭燃料棒 depleted-uranium-fuel-cell（抽进钢箱缓存，每箱 2400 根够单堆跑 133 小时；
  或 reprocess=True 内置离心机回收 U-238）。
- 温控省燃料（smart_fuel=True）：利用 2.1 核反应堆原生读温度（read_temperature → signal-T），
  给每座反应堆的燃料机械臂挂红线门控（T < 600℃ 才喂 1 根燃料棒，stack_size_override = 1），避免低载满温空烧。
- 热交换器 heat-exchanger（3×2）：10 MW，15℃ 水 → 500℃ 蒸汽（2.0 水蒸比 1:10 → 10.309 水/秒 → 103.09 蒸汽/秒）；
  一台抽水泵（1200 水/秒）远超 48 台热交换器（495 水/秒）。
- 蒸汽轮机 steam-turbine（3×5）：每台 60 蒸汽/秒 = 5.82 MW；每台热交换器直连 2 台串联汽轮机
  （5.82 + 4.18 = 10.00 MW），免去蒸汽总管瓶颈；2×2（480 MW）采用南北双排热管主干保证 24×2 台热交换器满载温裕。

布局特点（总线在北，建在总线外空地 place_detached）：
- 燃料入口在西北角 (0,0) 朝南接燃料带（2×1 二分，2×2 先东西二分再南北二分喂四座反应堆），枯竭燃料棒进钢箱或内置后处理；
- 水口合一在西侧外部口（2×1 / 2×2 均用一对地下管道跨过西侧燃料带连通南北两翼水路，单抽水泵即可供满）；
- 全部采用普通电线杆即可构成单张连通电网（不额外依赖变电站科技），北沿 (2,0) 留接线杆接回总线电网。
"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from server.rules.gamedata import GameData, bundled
from server.geometry.templates.base import E, N, S, W, Layout, Port
from server.geometry.templates.fluids import PIPE, PTG, fluid_role

REACTOR = "nuclear-reactor"
HEAT_PIPE = "heat-pipe"
HX = "heat-exchanger"
TURBINE = "steam-turbine"
FUEL_CELL = "uranium-fuel-cell"
DEPLETED_CELL = "depleted-uranium-fuel-cell"
REPROC_RECIPE = "nuclear-fuel-reprocessing"
CENTRIFUGE = "centrifuge"
U238 = "uranium-238"

REACTOR_BASE_MW = 40.0
HX_MW = 10.0
TURBINE_MW = 5.82
FUEL_CELL_J = 8_000_000_000.0
WATER_PER_HX_S = 10_000_000.0 / ((500.0 - 15.0) * 2000.0)   # 2.0 水比热 2000 J/(u·℃) → 10.3093 水/秒
SMART_FUEL_SIGNAL = "signal-T"
SMART_FUEL_TEMP = 600


class NuclearSpec(BaseModel):
    reactors: int = Field(default=2, ge=1, le=4)    # 1 = 40 MW，2 = 160 MW（2×1），4 = 480 MW（2×2）
    belt: str = "transport-belt"
    inserter: str = "inserter"
    pole: str = "small-electric-pole"
    chest: str = "steel-chest"
    reprocess: bool = False                         # 内置乏燃料棒后处理离心机 + U-238 优先导出与防堵溢流箱
    smart_fuel: bool = False                        # 反应堆温度电路门控（T < 600℃ 才喂 1 根燃料棒，低载省铀）

    @field_validator("reactors")
    @classmethod
    def _valid_reactors(cls, v: int) -> int:
        if v not in (1, 2, 4):
            raise ValueError("核电站模板仅支持 1 座（40 MW）、2 座并排（160 MW）或 4 座 2×2（480 MW）")
        return v


def nuclear_metrics(reactors: int) -> dict[str, float | int]:
    """给定反应堆数量（1、2 或 4）的额定电功率、热交换器/汽轮机台数、水耗与燃料棒消耗速率。"""
    mw_by_n = {1: 40.0, 2: 160.0, 4: 480.0}
    if reactors not in mw_by_n:
        raise ValueError("核电站模板支持 1 座（40 MW）、2 座并排（160 MW）或 4 座 2×2（480 MW）")
    mw = mw_by_n[reactors]
    hxs = int(round(mw / HX_MW))
    turbs = hxs * 2
    fuel_per_s = reactors * (REACTOR_BASE_MW * 1e6) / FUEL_CELL_J   # 每座 0.005 根/秒
    water_per_s = hxs * WATER_PER_HX_S
    u238_reproc_s = fuel_per_s * (3.0 / 5.0)                        # 5 乏燃料棒 → 3 U-238
    return {
        "reactors": reactors,
        "max_mw": mw,
        "heat_exchangers": hxs,
        "turbines": turbs,
        "fuel_per_s": fuel_per_s,
        "water_per_s": water_per_s,
        "u238_reproc_s": u238_reproc_s,
    }


def nuclear_spec_for_mw(target_mw: float, belt: str = "transport-belt",
                        inserter: str = "inserter", pole: str = "small-electric-pole",
                        reprocess: bool = False, smart_fuel: bool = False) -> NuclearSpec:
    """按目标功率挑核电站档位：≤40 MW 用 1×1（40 MW），≤160 MW 用 2×1（160 MW），否则用 2×2（480 MW）。"""
    if target_mw <= REACTOR_BASE_MW + 1e-6:
        n_r = 1
    elif target_mw <= 160.0 + 1e-6:
        n_r = 2
    else:
        n_r = 4
    return NuclearSpec(reactors=n_r, belt=belt, inserter=inserter, pole=pole,
                       reprocess=reprocess, smart_fuel=smart_fuel)


def _wing_xs(count: int, x_start: int = 3) -> tuple[list[int], list[int]]:
    """一翼 count 台热交换器的左上角 x，以及每两台之间的管道/电杆空列 x。"""
    xs: list[int] = []
    gaps: list[int] = [x_start - 1]
    x = x_start
    for i in range(count):
        xs.append(x)
        x += 3
        if i % 2 == 1 and i != count - 1:
            gaps.append(x)
            x += 1
    gaps.append(x)
    return xs, gaps


def _reactor_gate(rx: int, ry: int, enabled: bool) -> tuple[int, int, str, int] | None:
    """开启 smart_fuel 时返回 5×5 反应堆中心格的温度电路门控 (cx, cy, 'signal-T', 600)。"""
    if not enabled:
        return None
    return (rx + 2, ry + 2, SMART_FUEL_SIGNAL, SMART_FUEL_TEMP)


def build_nuclear(spec: NuclearSpec, data: GameData | None = None) -> Layout:
    data = data or bundled()
    m = nuclear_metrics(spec.reactors)
    lay = Layout(name=f"nuclear:{int(m['max_mw'])}mw")
    n_r = spec.reactors
    per_wing = 4 if n_r == 1 else (8 if n_r == 2 else 24)
    xs, gaps = _wing_xs(per_wing, x_start=3)
    x_first, x_last = xs[0], xs[-1] + 2     # 热交换器覆盖的 x 范围（1×1: 3..15；2×1: 3..29；2×2: 3..85）
    w_role = fluid_role("water")

    # 1) 北翼（朝北：汽轮机 y=3..7, 8..12；热交换器 y=13..14，水路 y=14；热管 y=15 [2×2 为双排 y=15..16]）
    for hx in xs:
        lay.place(data, TURBINE, hx, 3, N)
        lay.place(data, TURBINE, hx, 8, N)
        lay.place(data, HX, hx, 13, N)
    for gx in gaps[1:-1]:
        lay.place(data, PIPE, gx, 14, role=w_role)
    for gx in gaps:
        lay.place(data, spec.pole, gx, 5, role="power")
        lay.place(data, spec.pole, gx, 10, role="power")
    for x in range(x_first, x_last + 1):
        lay.place(data, HEAT_PIPE, x, 15)

    # 接线杆：北沿 (2,0)，离 (2,5) 仅 5 格，方便 place_detached 拉回总线电网
    lay.place(data, spec.pole, 2, 0, role="link")

    # 2) 反应堆区
    if n_r == 1:
        rx = 7
        lay.place(data, REACTOR, rx, 16, N)
        # 燃料带从 (0,0) 沿西沿南下到 y=17 折向东喂反应堆；枯竭燃料棒抽进钢箱
        lay.belt_line(data, spec.belt, [(0, y) for y in range(0, 17)], S, role="fuel")
        lay.belt_line(data, spec.belt, [(x, 17) for x in range(0, rx - 1)], E, role="fuel")
        lay.place(data, spec.inserter, rx - 1, 17, W, gate=_reactor_gate(rx, 16, spec.smart_fuel), role="fuel")
        lay.place(data, spec.inserter, rx - 1, 19, E, filter=DEPLETED_CELL, role="depleted")
        if spec.reprocess:
            spl = data.splitter_for(spec.belt)
            # 枯竭燃料棒 → 离心机后处理（8..10, 21..23）→ 优先分流器：优先出 U-238、溢流进 2 钢箱防堵反应堆
            lay.belt_line(data, spec.belt, [(rx - 2, y) for y in range(19, 22)], S, role="depleted")
            lay.belt_line(data, spec.belt, [(rx - 2, 22), (rx - 1, 22)], E, role="depleted")
            lay.place(data, spec.inserter, rx, 22, W, role="reprocess")
            lay.place(data, CENTRIFUGE, rx + 1, 21, N, recipe=REPROC_RECIPE, role="reprocess")
            lay.place(data, spec.inserter, rx + 4, 22, W, role="reprocess")
            lay.belt_line(data, spec.belt, [(rx + 5, 22), (rx + 5, 23)], S, role="reprocess")
            lay.place(data, spl, rx + 4, 24, S, out_prio="left", role="reprocess")
            # 优先侧（朝南左手 = 东侧 rx+5）外导；溢流侧（西侧 rx+4）进 2 只钢箱（9600 U-238 缓冲）
            lay.place(data, spec.belt, rx + 5, 25, S, role="reprocess")
            lay.ports.append(Port(kind="out", name="out_u238", items=[U238], x=rx + 5, y=25, d=S,
                                  rate=float(m["u238_reproc_s"]), external=True))
            lay.belt_line(data, spec.belt, [(rx + 4, 25), (rx + 3, 25)], W, role="reprocess")
            lay.place(data, spec.inserter, rx + 4, 26, N, role="reprocess")
            lay.place(data, spec.inserter, rx + 3, 26, N, role="reprocess")
            lay.place(data, spec.chest, rx + 4, 27, role="reprocess")
            lay.place(data, spec.chest, rx + 3, 27, role="reprocess")
            for px, py in ((rx, 21), (rx + 4, 23), (rx + 2, 26)):
                lay.place(data, spec.pole, px, py, role="power")
        else:
            lay.place(data, spec.chest, rx - 2, 19, role="depleted")
        # 反应堆机械臂供电 + 桥接回北翼
        lay.place(data, spec.pole, 2, 15, role="power")
        lay.place(data, spec.pole, rx - 1, 18, role="power")
        # 水口在东沿 (x_last+1, 14) → (x_last+2, 14) 外部朝西进水，彻底避开西侧燃料带
        wx = x_last + 1
        lay.place(data, PIPE, wx, 14, role=w_role)
        lay.ports.append(Port(kind="in", name="water", items=["water"], x=wx, y=14, d=W,
                              rate=float(m["water_per_s"]), external=True))
    elif n_r == 2:
        rx1, rx2 = 11, 16
        lay.place(data, REACTOR, rx1, 16, N)
        lay.place(data, REACTOR, rx2, 16, N)

        # 3) 南翼热管（y=21）与南翼换热器/汽轮机（朝南：热交换器 y=22..23，水路 y=22；汽轮机 y=24..28, 29..33）
        for x in range(x_first, x_last + 1):
            lay.place(data, HEAT_PIPE, x, 21)
        for hx in xs:
            lay.place(data, HX, hx, 22, S)
            lay.place(data, TURBINE, hx, 24, S)
            lay.place(data, TURBINE, hx, 29, S)
        for gx in gaps[1:-1]:
            lay.place(data, PIPE, gx, 22, role=w_role)
        for gx in gaps:
            lay.place(data, spec.pole, gx, 26, role="power")
            lay.place(data, spec.pole, gx, 31, role="power")

        # 西侧合流供水：一对地下管道 (2,15)↔(2,21) 跨过反应堆区和西侧燃料带，把南北两翼水路并成单个外部水口
        lay.place(data, PIPE, 2, 14, role=w_role)
        lay.place(data, PTG, 2, 15, N, role=w_role)
        lay.place(data, PTG, 2, 21, S, role=w_role)
        lay.place(data, PIPE, 2, 22, role=w_role)
        lay.place(data, PIPE, 1, 22, role=w_role)
        lay.ports.append(Port(kind="in", name="water", items=["water"], x=1, y=22, d=E,
                              rate=float(m["water_per_s"]), external=True))

        # 燃料分流：顶口 (0,0) 进分流器 (0..1, 1) 均分，西支喂反应堆 1，东支绕北沿到 x=x_last+2 南下喂反应堆 2
        spl = data.splitter_for(spec.belt)
        ug = data.underground_for(spec.belt)
        east_x = x_last + 2
        lay.place(data, spec.belt, 0, 0, S, role="fuel")
        lay.place(data, spl, 0, 1, S, role="fuel")
        # 西支
        lay.belt_line(data, spec.belt, [(0, y) for y in range(2, 17)], S, role="fuel")
        lay.belt_line(data, spec.belt, [(x, 17) for x in range(0, rx1 - 1)], E, role="fuel")
        lay.place(data, spec.inserter, rx1 - 1, 17, W, gate=_reactor_gate(rx1, 16, spec.smart_fuel), role="fuel")
        lay.place(data, spec.inserter, rx1 - 1, 19, E, filter=DEPLETED_CELL, role="depleted")
        # 东支
        lay.belt_line(data, spec.belt, [(x, 2) for x in range(1, east_x)], E, role="fuel")
        lay.belt_line(data, spec.belt, [(east_x, y) for y in range(2, 17)], S, role="fuel")
        lay.belt_line(data, spec.belt, [(x, 17) for x in range(east_x, rx2 + 5, -1)], W, role="fuel")
        lay.place(data, spec.inserter, rx2 + 5, 17, E, gate=_reactor_gate(rx2, 16, spec.smart_fuel), role="fuel")
        lay.place(data, spec.inserter, rx2 + 5, 19, W, filter=DEPLETED_CELL, role="depleted")

        if spec.reprocess:
            # 反应堆 1 枯竭棒往西沿 x=1 南下钻过 (1,22) 水管，经南沿 y=34 绕到东侧 x=east_x+1 北上汇合反应堆 2
            rep_x = east_x + 1                                     # 32
            lay.belt_line(data, spec.belt, [(x, 19) for x in range(rx1 - 2, 1, -1)], W, role="depleted")
            lay.belt_line(data, spec.belt, [(1, 19), (1, 20)], S, role="depleted")
            lay.place(data, ug, 1, 21, S, ug="input", role="depleted")
            lay.place(data, ug, 1, 23, S, ug="output", role="depleted")
            lay.belt_line(data, spec.belt, [(1, y) for y in range(24, 34)], S, role="depleted")
            lay.belt_line(data, spec.belt, [(x, 34) for x in range(1, rep_x)], E, role="depleted")
            lay.belt_line(data, spec.belt, [(rep_x, y) for y in range(34, 18, -1)], N, role="depleted")
            # 反应堆 2 枯竭棒往东侧插汇入 (rep_x, 19)
            lay.belt_line(data, spec.belt, [(x, 19) for x in range(rx2 + 6, rep_x)], E, role="depleted")
            # 东侧单台离心机（足够处理 16 座反应堆）+ 优先分流器：优先向北导出 U-238 上总线，溢流进 2 钢箱防堵反应堆
            lay.place(data, spec.inserter, rep_x + 1, 19, W, role="reprocess")
            lay.place(data, CENTRIFUGE, rep_x + 2, 18, N, recipe=REPROC_RECIPE, role="reprocess")
            lay.place(data, spec.inserter, rep_x + 3, 17, S, role="reprocess")
            lay.place(data, spec.belt, rep_x + 3, 16, N, role="reprocess")
            lay.place(data, spl, rep_x + 2, 15, N, out_prio="left", role="reprocess")
            # 朝北左手 = 西侧 (rep_x+2)：优先向北直通 y=0 外部口 out_u238
            lay.belt_line(data, spec.belt, [(rep_x + 2, y) for y in range(14, -1, -1)], N, role="reprocess")
            lay.ports.append(Port(kind="out", name="out_u238", items=[U238], x=rep_x + 2, y=0, d=N,
                                  rate=float(m["u238_reproc_s"]), external=True))
            # 溢流侧 = 东侧 (rep_x+3)：进 2 只钢箱（9600 U-238 防堵缓冲）
            lay.belt_line(data, spec.belt, [(rep_x + 3, 14), (rep_x + 3, 13)], N, role="reprocess")
            lay.place(data, spec.inserter, rep_x + 4, 14, W, role="reprocess")
            lay.place(data, spec.inserter, rep_x + 4, 13, W, role="reprocess")
            lay.place(data, spec.chest, rep_x + 5, 14, role="reprocess")
            lay.place(data, spec.chest, rep_x + 5, 13, role="reprocess")
            for px, py in ((rep_x + 1, 15), (rep_x + 1, 20), (rep_x + 5, 15)):
                lay.place(data, spec.pole, px, py, role="power")
        else:
            lay.place(data, spec.chest, rx1 - 2, 19, role="depleted")
            lay.place(data, spec.chest, rx2 + 6, 19, role="depleted")

        # 反应堆区电线杆：同时给两堆机械臂供电，并把北翼与南翼连成同一张电网
        for px, py in ((rx1 - 2, 16), (rx1 - 2, 20), (rx2 + 6, 16), (rx2 + 6, 20)):
            lay.place(data, spec.pole, px, py, role="power")
    else:
        # 2×2（480 MW）：北翼双排热管 y=15..16，四座紧贴反应堆 y=17..26，南翼双排热管 y=27..28，南翼 24 HX + 48 汽轮机
        for x in range(x_first, x_last + 1):
            lay.place(data, HEAT_PIPE, x, 16)
        rx1, rx2 = 39, 44
        ry1, ry2 = 17, 22
        lay.place(data, REACTOR, rx1, ry1, N)
        lay.place(data, REACTOR, rx2, ry1, N)
        lay.place(data, REACTOR, rx1, ry2, N)
        lay.place(data, REACTOR, rx2, ry2, N)

        # 南翼双排热管（y=27..28）与南翼 24 台热交换器/48 台汽轮机（热交换器 y=29..30，水路 y=29；汽轮机 y=31..35, 36..40）
        for x in range(x_first, x_last + 1):
            lay.place(data, HEAT_PIPE, x, 27)
            lay.place(data, HEAT_PIPE, x, 28)
        for hx in xs:
            lay.place(data, HX, hx, 29, S)
            lay.place(data, TURBINE, hx, 31, S)
            lay.place(data, TURBINE, hx, 36, S)
        for gx in gaps[1:-1]:
            lay.place(data, PIPE, gx, 29, role=w_role)
        for gx in gaps:
            lay.place(data, spec.pole, gx, 33, role="power")
            lay.place(data, spec.pole, gx, 38, role="power")

        # 西侧合流供水：地下管道 (2,17)↔(2,26)（跨距 9 ≤ 10）跨过西侧全部燃料/枯竭带，南北两翼并成单个外部水口 (1,29)
        for wy in (14, 15, 16, 27, 28, 29):
            lay.place(data, PIPE, 2, wy, role=w_role)
        lay.place(data, PTG, 2, 17, N, role=w_role)
        lay.place(data, PTG, 2, 26, S, role=w_role)
        lay.place(data, PIPE, 1, 29, role=w_role)
        lay.ports.append(Port(kind="in", name="water", items=["water"], x=1, y=29, d=E,
                              rate=float(m["water_per_s"]), external=True))

        # 燃料分流：顶口 (0,0) → 主分流器 (0..1,1) 东西二分 → 西侧分流器 (35,20..21) 均分 NW/SW，东侧分流器 (52,20..21) 均分 NE/SE
        spl = data.splitter_for(spec.belt)
        ug = data.underground_for(spec.belt)
        east_x = x_last + 2                                        # 87
        lay.place(data, spec.belt, 0, 0, S, role="fuel")
        lay.place(data, spl, 0, 1, S, role="fuel")

        # 西支（喂 NW 与 SW 反应堆）
        lay.belt_line(data, spec.belt, [(0, y) for y in range(2, 21)], S, role="fuel")
        lay.belt_line(data, spec.belt, [(x, 21) for x in range(0, rx1 - 4)], E, role="fuel")
        lay.place(data, spl, rx1 - 4, 20, E, role="fuel")          # (35, 20..21)
        lay.belt_line(data, spec.belt, [(rx1 - 3, 20), (rx1 - 2, 20)], E, role="fuel")
        lay.place(data, spec.belt, rx1 - 3, 21, S, role="fuel")
        lay.belt_line(data, spec.belt, [(rx1 - 3, 22), (rx1 - 2, 22)], E, role="fuel")
        lay.place(data, spec.inserter, rx1 - 1, 20, W, gate=_reactor_gate(rx1, ry1, spec.smart_fuel), role="fuel")
        lay.place(data, spec.inserter, rx1 - 1, 22, W, gate=_reactor_gate(rx1, ry2, spec.smart_fuel), role="fuel")
        lay.place(data, spec.inserter, rx1 - 1, 18, E, filter=DEPLETED_CELL, role="depleted")
        lay.place(data, spec.inserter, rx1 - 1, 25, E, filter=DEPLETED_CELL, role="depleted")

        # 东支（喂 NE 与 SE 反应堆）
        lay.belt_line(data, spec.belt, [(x, 2) for x in range(1, east_x)], E, role="fuel")
        lay.belt_line(data, spec.belt, [(east_x, y) for y in range(2, 21)], S, role="fuel")
        lay.belt_line(data, spec.belt, [(x, 21) for x in range(east_x, rx2 + 8, -1)], W, role="fuel")
        lay.place(data, spl, rx2 + 8, 20, W, role="fuel")          # (52, 20..21)
        lay.belt_line(data, spec.belt, [(rx2 + 7, 20), (rx2 + 6, 20)], W, role="fuel")
        lay.place(data, spec.belt, rx2 + 7, 21, S, role="fuel")
        lay.belt_line(data, spec.belt, [(rx2 + 7, 22), (rx2 + 6, 22)], W, role="fuel")
        lay.place(data, spec.inserter, rx2 + 5, 20, E, gate=_reactor_gate(rx2, ry1, spec.smart_fuel), role="fuel")
        lay.place(data, spec.inserter, rx2 + 5, 22, E, gate=_reactor_gate(rx2, ry2, spec.smart_fuel), role="fuel")
        lay.place(data, spec.inserter, rx2 + 5, 18, W, filter=DEPLETED_CELL, role="depleted")
        lay.place(data, spec.inserter, rx2 + 5, 25, W, filter=DEPLETED_CELL, role="depleted")

        if spec.reprocess:
            # 枯竭燃料棒汇合：NW/SW 沿 x=1 南下钻过燃料带 (1,21) 与水管 (1,29)，经南沿 y=41 绕到东侧 rep_x=89 北上汇合 SE/NE
            rep_x = east_x + 2                                     # 89
            lay.belt_line(data, spec.belt, [(x, 18) for x in range(rx1 - 2, 1, -1)], W, role="depleted")
            lay.belt_line(data, spec.belt, [(1, 18), (1, 19)], S, role="depleted")
            lay.place(data, ug, 1, 20, S, ug="input", role="depleted")
            lay.place(data, ug, 1, 22, S, ug="output", role="depleted")
            lay.belt_line(data, spec.belt, [(1, y) for y in range(23, 28)], S, role="depleted")
            lay.belt_line(data, spec.belt, [(x, 25) for x in range(rx1 - 2, 1, -1)], W, role="depleted")
            lay.place(data, ug, 1, 28, S, ug="input", role="depleted")
            lay.place(data, ug, 1, 30, S, ug="output", role="depleted")
            lay.belt_line(data, spec.belt, [(1, y) for y in range(31, 41)], S, role="depleted")
            lay.belt_line(data, spec.belt, [(x, 41) for x in range(1, rep_x)], E, role="depleted")
            lay.belt_line(data, spec.belt, [(rep_x, y) for y in range(41, 17, -1)], N, role="depleted")
            # NE 枯竭棒向东钻过东侧燃料带 (east_x, 18) 汇入 (rep_x, 18)；SE 枯竭棒直通侧插汇入 (rep_x, 25)
            lay.belt_line(data, spec.belt, [(x, 18) for x in range(rx2 + 6, east_x - 1)], E, role="depleted")
            lay.place(data, ug, east_x - 1, 18, E, ug="input", role="depleted")
            lay.place(data, ug, east_x + 1, 18, E, ug="output", role="depleted")
            lay.belt_line(data, spec.belt, [(x, 25) for x in range(rx2 + 6, rep_x)], E, role="depleted")
            # 东侧单台后处理离心机（满载可处理 16 座反应堆）+ 优先分流器（北出 U-238 + 双钢箱防堵）
            lay.place(data, spec.inserter, rep_x + 1, 18, W, role="reprocess")
            lay.place(data, CENTRIFUGE, rep_x + 2, 17, N, recipe=REPROC_RECIPE, role="reprocess")
            lay.place(data, spec.inserter, rep_x + 3, 16, S, role="reprocess")
            lay.place(data, spec.belt, rep_x + 3, 15, N, role="reprocess")
            lay.place(data, spl, rep_x + 2, 14, N, out_prio="left", role="reprocess")
            lay.belt_line(data, spec.belt, [(rep_x + 2, y) for y in range(13, -1, -1)], N, role="reprocess")
            lay.ports.append(Port(kind="out", name="out_u238", items=[U238], x=rep_x + 2, y=0, d=N,
                                  rate=float(m["u238_reproc_s"]), external=True))
            lay.belt_line(data, spec.belt, [(rep_x + 3, 13), (rep_x + 3, 12)], N, role="reprocess")
            lay.place(data, spec.inserter, rep_x + 4, 13, W, role="reprocess")
            lay.place(data, spec.inserter, rep_x + 4, 12, W, role="reprocess")
            lay.place(data, spec.chest, rep_x + 5, 13, role="reprocess")
            lay.place(data, spec.chest, rep_x + 5, 12, role="reprocess")
            for px, py in ((rep_x + 1, 14), (rep_x + 1, 19), (rep_x + 5, 14)):
                lay.place(data, spec.pole, px, py, role="power")
        else:
            lay.place(data, spec.chest, rx1 - 2, 18, role="depleted")
            lay.place(data, spec.chest, rx1 - 2, 25, role="depleted")
            lay.place(data, spec.chest, rx2 + 6, 18, role="depleted")
            lay.place(data, spec.chest, rx2 + 6, 25, role="depleted")

        # 反应堆核心电线杆：西桥 x=37、东桥 x=50，同时覆盖四堆八台机械臂并无缝桥接南北两翼电网
        for px, py in ((rx1 - 2, 17), (rx1 - 2, 21), (rx1 - 2, 26),
                       (rx2 + 6, 17), (rx2 + 6, 21), (rx2 + 6, 26)):
            lay.place(data, spec.pole, px, py, role="power")

    lay.ports.append(Port(kind="in", name="fuel", items=[FUEL_CELL], x=0, y=0, d=S,
                          rate=float(m["fuel_per_s"]), external=True))
    w, h = lay.size()
    lay.info = {
        "kind": "nuclear",
        "reactors": n_r,
        "heat_exchangers": int(m["heat_exchangers"]),
        "turbines": int(m["turbines"]),
        "max_mw": float(m["max_mw"]),
        "fuel_per_s": float(m["fuel_per_s"]),
        "water_per_s": float(m["water_per_s"]),
        "reprocess": spec.reprocess,
        "smart_fuel": spec.smart_fuel,
        "u238_reproc_s": float(m["u238_reproc_s"]) if spec.reprocess else 0.0,
        "width": w,
        "height": h,
    }
    return lay
