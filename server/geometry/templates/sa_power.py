"""Space Age 四大行星专属发电站模板。

1. `build_vulcanus_acid_power`（Vulcanus 硫酸中和蒸汽发电）：
   `chemical-plant`（`acid-neutralization`: 1000 硫酸 + 1 方解石 / 5s → 10000 500℃ 蒸汽 = 2000 蒸汽/s）
   直连成排串联 `steam-turbine`（每台 60 蒸汽/s = 5.82 MW，1 台化工厂可带 33 台汽轮机 ≈ 192 MW）。
2. `build_heating_tower_power`（Gleba / Aquilo 加热塔发电）：
   `heating-tower`（3×3，40 MW 热功率，250% 燃料效率）+ `heat-pipe` + `heat-exchanger`（10 MW × 4）
   + `steam-turbine`（2 台/热交换器 = 40 MW/塔），可选 Aquilo 防冻热管。
3. `build_fulgora_lightning_power`（Fulgora 雷电收集 + 蓄电池阵列）：
   18×18 变电站格子内布设 `lightning-collector`（或 `lightning-rod`）+ 高密度 `accumulator` 储能阵。
4. `build_fusion_power`（Aquilo / 全星球聚变发电）：
   `fusion-reactor`（6×6，100 MW）面贴面直连 2 台 `fusion-generator`（3×5，各 50 MW）
   + `cryogenic-plant`（5×5，`fluoroketone-cooling`）闭环冷却氟酮（冷↔热闭环），零外部冷却水消耗！
"""

from __future__ import annotations

import math

from server.rules.gamedata import GameData, bundled
from server.geometry.templates.base import E, N, S, W, Layout, Port
from server.geometry.templates.fluids import PIPE, PTG, fluid_role
from server.geometry.templates.nuclear import HEAT_PIPE, HX, TURBINE, TURBINE_MW, WATER_PER_HX_S, _wing_xs
from server.geometry.templates.sa_machines import CRYO, HEATING_TOWER, add_heat_pipes, ensure_connected_power
from server.geometry.templates.solar import ACC, CELL, SUB_AT, SUBSTATION

FUSION_REACTOR = "fusion-reactor"
FUSION_GENERATOR = "fusion-generator"
LIGHTNING_ROD = "lightning-rod"
LIGHTNING_COLLECTOR = "lightning-collector"

ACID_STEAM_PER_CHEM_S = 2000.0     # 10000 steam / 5s
TURBINE_STEAM_S = 60.0
HEATING_TOWER_MW = 40.0
FUSION_UNIT_MW = 100.0
FULGORA_ACC_KW = 55.0


# ---------------------------------------------------------------------------
# 1. Vulcanus 硫酸中和发电
# ---------------------------------------------------------------------------


def build_vulcanus_acid_power(
    target_mw: float,
    data: GameData | None = None,
    *,
    belt: str = "fast-transport-belt",
    inserter: str = "fast-inserter",
    long_inserter: str = "long-handed-inserter",
    pole: str = "medium-electric-pole",
) -> Layout:
    """Vulcanus 硫酸中和发电站：化工厂产 500℃ 蒸汽直驱成排串联汽轮机。"""
    if target_mw <= 0:
        raise ValueError("target_mw 必须大于 0")
    data = data or bundled()
    lay = Layout(name=f"vulcanus_acid_power:{int(math.ceil(target_mw))}mw")

    n_turb = max(2, math.ceil(target_mw / TURBINE_MW - 1e-9))
    if n_turb % 2 == 1:
        n_turb += 1
    cols = n_turb // 2                        # 每列 2 台串联汽轮机（11.64 MW/列）
    n_chem = max(1, math.ceil(n_turb / 30))   # 保守每台化工厂带 ≤30 台汽轮机（1800 < 2000 蒸汽/s）

    xs, gaps = _wing_xs(cols, x_start=3)
    x_first, x_last = xs[0], xs[-1] + 2
    acid_role = fluid_role("sulfuric-acid")
    steam_role = fluid_role("steam")

    # 1) 顶部方解石带（y=0 东行）+ 硫酸总管（y=2 东行，贴着化工厂北口 y=2）
    chem_xs = [x_first + 4 * i for i in range(n_chem)]
    max_x = max(x_last, chem_xs[-1] + 2)
    lay.belt_line(data, belt, [(x, 0) for x in range(0, chem_xs[-1] + 2)], E, role="in")
    lay.ports.append(
        Port(
            kind="in",
            name="calcite",
            items=["calcite"],
            x=0,
            y=0,
            d=E,
            rate=round(n_turb * TURBINE_STEAM_S / 10000.0, 4),
            external=True,
        )
    )

    # 硫酸总管在 y=1，支管下到化工厂北侧西口 (cx, 2)（保留 (cx+1, 2) 给方解石长臂！）
    acid_x0 = chem_xs[0]
    acid_x1 = max_x + 1
    for x in range(acid_x0, acid_x1 + 1):
        lay.place(data, PIPE, x, 1, role=acid_role)
    lay.ports.append(
        Port(
            kind="in",
            name="sulfuric-acid",
            items=["sulfuric-acid"],
            x=acid_x1,
            y=1,
            d=W,
            rate=round(n_turb * TURBINE_STEAM_S / 10.0, 2),
            external=True,
        )
    )

    acid_rec = "acid-neutralisation" if "acid-neutralisation" in data.recipes else "acid-neutralization"
    for cx in chem_xs:
        lay.place(data, "chemical-plant", cx, 3, N, recipe=acid_rec, role="acid-steam")
        lay.place(data, PIPE, cx, 2, role=acid_role)
        # 长臂在 (cx+1, 2) 朝北：抓 y=0 方解石带 → 放进 y=4 化工厂，完全跳过 y=1 硫酸总管
        lay.place(data, long_inserter, cx + 1, 2, N, role="in")
        lay.place(data, PIPE, cx, 6, role=steam_role)

    # 2) y=6 蒸汽总管串联全部化工厂输出与汽轮机列
    for x in range(min(x_first, chem_xs[0]), max(x_last, chem_xs[-1] + 2) + 1):
        if (x, 6) not in lay.occupancy():
            lay.place(data, PIPE, x, 6, role=steam_role)

    # 3) 成对串联汽轮机（y=7..11 与 y=12..16，朝北 N，北口 (tx+1, 6) 接蒸汽总管）
    for tx in xs:
        lay.place(data, TURBINE, tx, 7, N, role="power-gen")
        lay.place(data, TURBINE, tx, 12, N, role="power-gen")
    occ_acid = lay.occupancy()
    for cx in chem_xs:
        if (cx + 3, 4) not in occ_acid:
            lay.place(data, pole, cx + 3, 4, N, role="power")
            occ_acid[(cx + 3, 4)] = len(lay.entities) - 1
    for gx in gaps:
        if (gx, 4) not in occ_acid:
            lay.place(data, pole, gx, 4, N, role="power")
            occ_acid[(gx, 4)] = len(lay.entities) - 1
        lay.place(data, pole, gx, 9, N, role="power")
        lay.place(data, pole, gx, 14, N, role="power")

    ensure_connected_power(lay, data, pole)
    max_mw = round(min(n_turb * TURBINE_MW, n_chem * ACID_STEAM_PER_CHEM_S / TURBINE_STEAM_S * TURBINE_MW), 2)
    w, h = lay.size()
    lay.info = {
        "kind": "vulcanus_acid_power",
        "acid_steam_plants": n_chem,
        "turbines": n_turb,
        "max_mw": max_mw,
        "width": w,
        "height": h,
    }
    return lay


# ---------------------------------------------------------------------------
# 2. Gleba / Aquilo 加热塔热电站
# ---------------------------------------------------------------------------


def build_heating_tower_power(
    target_mw: float,
    data: GameData | None = None,
    *,
    belt: str = "fast-transport-belt",
    inserter: str = "fast-inserter",
    pole: str = "medium-electric-pole",
    fuel_item: str = "rocket-fuel",
    aquilo_heat: bool = False,
) -> Layout:
    """加热塔发电站（每塔 40 MW = 4 热交换器 + 8 汽轮机），适用于 Gleba（烧腐败物/果冻/火箭燃料）与 Aquilo。"""
    if target_mw <= 0:
        raise ValueError("target_mw 必须大于 0")
    data = data or bundled()
    n_towers = max(1, math.ceil(target_mw / HEATING_TOWER_MW - 1e-9))
    n_hx = 4 * n_towers
    n_turb = 2 * n_hx
    lay = Layout(name=f"heating_tower_power:{int(n_towers * HEATING_TOWER_MW)}mw")

    xs, gaps = _wing_xs(n_hx, x_start=3)
    x_first, x_last = xs[0], xs[-1] + 2
    w_role = fluid_role("water")

    # 1) 汽轮机（y=0..4, 5..9）+ 热交换器（y=10..11）+ 水管（y=11）
    # Aquilo 模式：中间通道用 1 根柱子放 y=-1 / y=10，留通 y=0..9 让单张热管网贯穿全部汽轮机
    for hx in xs:
        lay.place(data, TURBINE, hx, 0, N, role="power-gen")
        lay.place(data, TURBINE, hx, 5, N, role="power-gen")
        lay.place(data, HX, hx, 10, N, role="heat-exchanger")
    for gx in gaps[1:-1]:
        lay.place(data, PIPE, gx, 11, role=w_role)
    wx = x_last + 1
    lay.place(data, PIPE, wx, 11, role=w_role)
    lay.ports.append(
        Port(
            kind="in",
            name="water",
            items=["water"],
            x=wx,
            y=11,
            d=W,
            rate=round(n_hx * WATER_PER_HX_S, 2),
            external=True,
        )
    )

    # 2) 热管母线（y=12）+ 加热塔行（y=13..15）
    for x in range(x_first, x_last + 1):
        lay.place(data, HEAT_PIPE, x, 12, N, role="heat")

    span = x_last - x_first + 1
    tower_xs: list[int] = []
    for i in range(n_towers):
        tx = x_first + int(round((i + 0.5) * span / n_towers)) - 1
        tx = max(x_first, min(x_last - 2, tx))
        if tower_xs and tx < tower_xs[-1] + 4:
            tx = tower_xs[-1] + 4
        tower_xs.append(tx)
        lay.place(data, HEATING_TOWER, tx, 13, N, role="heating-tower")
        lay.place(data, inserter, tx + 1, 16, S, role="fuel")

    # 3) 底部燃料带（y=17 东行）
    fuel_end = max(tower_xs[-1] + 2, x_first + 2)
    lay.belt_line(data, belt, [(x, 17) for x in range(0, fuel_end + 1)], E, role="fuel")
    # 加热塔效率 250% → 40 MW 热功率只需 16 MW 化学燃料热值
    fuel_j = data.fuel_values.get(fuel_item, 100_000_000.0)
    fuel_rate = (n_towers * HEATING_TOWER_MW * 1e6 / 2.5) / max(fuel_j, 1e6)
    lay.ports.append(
        Port(kind="in", name="fuel", items=[fuel_item], x=0, y=17, d=E, rate=round(fuel_rate, 4), external=True)
    )

    occ_now = lay.occupancy()
    for gx in gaps:
        if aquilo_heat and gx in gaps[1:-1]:
            # Aquilo 模式下电杆放在通道西侧一格 (gx-1, -1)，留通 (gx, -1..9) 让热管贯通全部汽轮机
            lay.place(data, pole, gx - 1, -1, N, role="power")
            lay.place(data, pole, gx, 10, N, role="power")
        else:
            lay.place(data, pole, gx, 2, N, role="power")
            lay.place(data, pole, gx, 7, N, role="power")
        if (gx, 16) not in occ_now:
            lay.place(data, pole, gx, 16, N, role="power")
            occ_now[(gx, 16)] = len(lay.entities) - 1
        elif (gx, 18) not in occ_now:
            lay.place(data, pole, gx, 18, N, role="power")
            occ_now[(gx, 18)] = len(lay.entities) - 1

    ensure_connected_power(lay, data, pole)
    if aquilo_heat:
        lay = add_heat_pipes(lay, data)

    w, h = lay.size()
    lay.info.update(
        {
            "kind": "heating_tower_power",
            "heating_towers": n_towers,
            "heat_exchangers": n_hx,
            "turbines": n_turb,
            "max_mw": n_towers * HEATING_TOWER_MW,
            "water_per_s": round(n_hx * WATER_PER_HX_S, 2),
            "fuel_per_s": round(fuel_rate, 4),
            "width": w,
            "height": h,
        }
    )
    return lay


# ---------------------------------------------------------------------------
# 3. Fulgora 雷电收集 + 高密度蓄电池电站
# ---------------------------------------------------------------------------


def build_fulgora_lightning_power(
    target_mw: float,
    data: GameData | None = None,
    *,
    use_collector: bool = True,
    pole: str = SUBSTATION,
) -> Layout:
    """Fulgora 雷电发电与储能阵列：18×18 变电站格子内布设避雷收集器/避雷针 + 满格蓄电池组。"""
    if target_mw <= 0:
        raise ValueError("target_mw 必须大于 0")
    data = data or bundled()
    attractor = LIGHTNING_COLLECTOR if use_collector else LIGHTNING_ROD
    avg_mw_each = 3.0 if use_collector else 1.5

    n_accs = max(20, math.ceil(target_mw * 1000.0 / FULGORA_ACC_KW - 1e-9))
    n_attr = max(1, math.ceil(target_mw / avg_mw_each - 1e-9))
    # 每格 18×18（9×9 个 2×2 槽）：1 变电站(8,8) + 1 避雷设备(6,8) + 最多 79 个蓄电池
    slots_per_cell = [(x, y) for y in range(0, CELL, 2) for x in range(0, CELL, 2) if (x, y) not in {(SUB_AT, SUB_AT), (6, 8)}]
    n_cells = max(n_attr, math.ceil(n_accs / len(slots_per_cell)))
    cols = max(1, math.ceil(math.sqrt(n_cells)))

    lay = Layout(name=f"fulgora_lightning:{int(math.ceil(target_mw))}mw")
    left_accs = n_accs
    placed_attr = 0
    for k in range(n_cells):
        ox, oy = (k % cols) * CELL, (k // cols) * CELL
        lay.place(data, pole, ox + SUB_AT, oy + SUB_AT, N, role="power")
        if placed_attr < n_attr or k < n_cells:
            lay.place(data, attractor, ox + 6, oy + 8, N, role="lightning")
            placed_attr += 1
        for sx, sy in slots_per_cell:
            if left_accs <= 0:
                break
            lay.place(data, ACC, ox + sx, oy + sy, N, role="accumulator")
            left_accs -= 1

    # 接线变电站：在第一格变电站正北 18 格（场子外），接回总线的电线杆从它出发
    # （场子里的变电站四周全是蓄电池，普通电线杆跳不出去；与 solar.py 保持一致）
    lay.place(data, pole, SUB_AT, SUB_AT - CELL, N, role="link")

    ensure_connected_power(lay, data, pole)
    sustain_mw = round(min(placed_attr * avg_mw_each, n_accs * FULGORA_ACC_KW / 1000.0), 2)
    w, h = lay.size()
    lay.info = {
        "kind": "fulgora_lightning_power",
        "attractor": attractor,
        "attractors": placed_attr,
        "accumulators": n_accs,
        "cells": n_cells,
        "max_mw": sustain_mw,
        "width": w,
        "height": h,
    }
    return lay


# ---------------------------------------------------------------------------
# 4. 聚变发电站（闭环冷/热氟酮 + 面贴面聚变等离子体耦合）
# ---------------------------------------------------------------------------


def build_fusion_power(
    target_mw: float,
    data: GameData | None = None,
    *,
    belt: str = "fast-transport-belt",
    inserter: str = "fast-inserter",
    pole: str = "medium-electric-pole",
    aquilo_heat: bool = True,
) -> Layout:
    """闭环聚变发电站：每单元 1 座聚变反应堆(6×6) + 2 台面贴面聚变发电机(3×5) + 1 台氟酮冷却低温厂(5×5) = 100 MW。"""
    if target_mw <= 0:
        raise ValueError("target_mw 必须大于 0")
    data = data or bundled()
    if pole == "small-electric-pole" and "medium-electric-pole" in data.poles:
        pole = "medium-electric-pole"
    n_units = max(1, math.ceil(target_mw / FUSION_UNIT_MW - 1e-9))
    lay = Layout(name=f"fusion_power:{int(n_units * FUSION_UNIT_MW)}mw")

    hot_role = fluid_role("fluoroketone-hot")
    cold_role = fluid_role("fluoroketone-cold")
    unit_w = 13

    for u in range(n_units):
        ox = u * unit_w
        rx, ry = ox + 4, 15  # 聚变反应堆 6×6 占 (ox+4..ox+9, 15..20)
        lay.place(data, FUSION_REACTOR, rx, ry, N, role="fusion-reactor")
        # 2 台聚变发电机 3×5（y=10..14）：
        # 发电机 0 在 (ox+3, 10) → 南东口 (ox+5, 14)↔(ox+5, 15) 直连反应堆北西等离子体口！
        # 发电机 1 在 (ox+8, 10) → 南西口 (ox+8, 14)↔(ox+8, 15) 直连反应堆北东等离子体口！
        lay.place(data, FUSION_GENERATOR, ox + 3, 10, N, role="fusion-generator")
        lay.place(data, FUSION_GENERATOR, ox + 8, 10, N, role="fusion-generator")

        # 热氟酮总管：y=9 (ox+5..ox+8) 汇流两台发电机内侧北口再从 (ox+5,8) 进低温厂，留空 y=8 (ox+6..ox+12) 供热管直连外侧，避开 (ox+4,10)/(ox+9,10) 等离子体口！
        for x in range(ox + 5, ox + 9):
            lay.place(data, PIPE, x, 9, role=hot_role)
        lay.place(data, PIPE, ox + 5, 8, role=hot_role)

        # 冷却低温厂 5×5（(ox+5, 3)，y=3..7）：南输入口 0 (ox+5, 8) 进热氟酮，北输出口 0 (ox+5, 2) 出冷氟酮
        lay.place(data, CRYO, ox + 5, 3, N, recipe="fluoroketone-cooling", role="fusion-cooler")

        # 冷氟酮回流管：相邻单元间用地下管跨过 y=2（留通北侧热管通道！），竖段用地下管跨过 y=4..12
        if u > 0:
            lay.place(data, PTG, ox - unit_w + 6, 2, W, role=cold_role)
            lay.place(data, PTG, ox, 2, E, role=cold_role)
        for x in range(ox + 1, ox + 6):
            lay.place(data, PIPE, x, 2, role=cold_role)
        lay.place(data, PTG, ox + 1, 3, N, role=cold_role)
        lay.place(data, PTG, ox + 1, 13, S, role=cold_role)
        for y in range(14, 17):
            lay.place(data, PIPE, ox + 1, y, role=cold_role)
        lay.place(data, PIPE, ox + 2, 16, role=cold_role)
        lay.place(data, PIPE, ox + 3, 16, role=cold_role)

        # 聚变燃料电池进料臂（y=21 抓 y=22 燃料带喂反应堆）
        lay.place(data, inserter, rx + 2, 21, S, role="fuel")

        # 供电杆（每单元 3 根中电杆覆盖冷却低温厂、两台发电机、反应堆与燃料臂）
        lay.place(data, pole, ox + 10, 5, N, role="power")
        lay.place(data, pole, ox + 6, 12, N, role="power")
        lay.place(data, pole, ox + 10, 18, N, role="power")

    # 共享冷氟酮初次注液外部口（在第一单元回流管西侧 (0, 16)）
    lay.place(data, PIPE, 0, 16, role=cold_role)
    lay.ports.append(
        Port(kind="in", name="fluoroketone-cold", items=["fluoroketone-cold"], x=0, y=16, d=E, rate=1.0, external=True)
    )

    # 共享燃料带（y=22 东行，喂所有反应堆）
    fuel_end = (n_units - 1) * unit_w + 7
    lay.belt_line(data, belt, [(x, 22) for x in range(0, fuel_end + 1)], E, role="fuel")
    # 每座聚变反应堆 100 MW / 40 GJ 电池 ≈ 0.0025 燃料电池/秒
    fuel_rate = round(n_units * 0.0025, 4)
    lay.ports.append(
        Port(kind="in", name="fuel", items=["fusion-power-cell"], x=0, y=22, d=E, rate=fuel_rate, external=True)
    )

    ensure_connected_power(lay, data, pole)
    if aquilo_heat:
        lay = add_heat_pipes(lay, data)

    w, h = lay.size()
    lay.info.update(
        {
            "kind": "fusion_power",
            "fusion_reactors": n_units,
            "fusion_generators": 2 * n_units,
            "coolers": n_units,
            "max_mw": n_units * FUSION_UNIT_MW,
            "fuel_per_s": fuel_rate,
            "width": w,
            "height": h,
        }
    )
    return lay
