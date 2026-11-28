"""太阳能场（D2）：太阳能板 + 蓄电池，变电站供电，建在总线外空地上（和炼油块一样走 place_detached）。

母星昼夜（2.1.24 实测 nauvis：ticks_per_day 25200，dusk 0.25、evening 0.45、morning 0.55、dawn 0.75）：
太阳能出力按 daytime 分段：dawn→1→dusk 全亮（一半时间），dusk→evening 线性降到 0，evening→morning 为 0，
morning→dawn 线性升回 1。所以一块板（峰值 60 kW）全天平均 70%，也就是 42 kW；恒定负载 l（峰值的比例）
要靠蓄电池撑过的能量 = ∫ max(0, l − 出力) dt。l = 0.7 时每块板要 4.23 MJ，约 0.847 个蓄电池（5 MJ）。

布局按变电站的供电范围切成 18×18 的格子，变电站在格子正中（偏移 8,8，占 2×2），相邻变电站中心距 18 = 导线长度：
- 板格：6×6 个 3×3 槽位，中间 4 个槽位（6..11 × 6..11）让给变电站和它周围 8 个蓄电池，其余 32 槽放板；
- 蓄电池格：9×9 个 2×2 槽位，去掉变电站那一格，80 个蓄电池。
先摆够板（最后一个板格可以不满），再把还差的蓄电池摆进蓄电池格。
场子北边外侧还有一座接线变电站（第一格变电站正北 18 格），接回总线的电线杆从它出发。
"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData
from server.geometry.templates.base import N, Layout

PANEL = "solar-panel"
ACC = "accumulator"
SUBSTATION = "substation"
PANEL_KW = 60.0            # 2.1.24 原型：峰值 60 kW
ACC_MJ = 5.0               # 2.1.24 实测 electric_buffer_size 5e6
CELL = 18
SUB_AT = 8                 # 变电站在格子里的偏移

# 母星昼夜（daytime 的分段点）和一天的秒数（2.1.24 实测）
DAY_S = 25200 / 60
DUSK, EVENING, MORNING, DAWN = 0.25, 0.45, 0.55, 0.75
AVG = 0.7                  # 全天平均出力 / 峰值


def light(t: float) -> float:
    """daytime t（0..1）时太阳能出力占峰值的比例。"""
    t %= 1.0
    if t <= DUSK or t >= DAWN:
        return 1.0
    if t < EVENING:
        return 1.0 - (t - DUSK) / (EVENING - DUSK)
    if t <= MORNING:
        return 0.0
    return (t - MORNING) / (DAWN - MORNING)


def storage_per_panel_mj(load: float = AVG, steps: int = 4200) -> float:
    """恒定负载 load（占峰值比例）时，每块板一天里要从蓄电池拿的能量（MJ）：出力不够负载的那部分之和。"""
    dt = DAY_S / steps
    lack = sum(max(0.0, load - light((i + 0.5) / steps)) for i in range(steps)) * dt
    return lack * PANEL_KW / 1000


def accs_for(panels: int, load: float = AVG) -> int:
    """panels 块板按恒定负载 load 全天供电要几个蓄电池。"""
    return math.ceil(panels * storage_per_panel_mj(load) / ACC_MJ - 1e-9)


def sustain_kw(panels: int, accs: int) -> float:
    """panels 块板、accs 个蓄电池能全天恒定供多少 kW：不超过平均出力，夜里缺的不超过蓄电池存量。"""
    if panels <= 0:
        return 0.0
    lo, hi = 0.0, AVG
    for _ in range(40):
        mid = (lo + hi) / 2
        if panels * storage_per_panel_mj(mid, 840) <= accs * ACC_MJ + 1e-9:
            lo = mid
        else:
            hi = mid
    return panels * PANEL_KW * lo


def panels_for_kw(kw: float) -> int:
    """全天恒定供 kw 要几块板（按平均出力 70%）。"""
    return max(1, math.ceil(kw / (PANEL_KW * AVG) - 1e-9))


class SolarSpec(BaseModel):
    panels: int = Field(gt=0, le=4000)
    accumulators: int = Field(ge=0, le=4000)
    pole: str = SUBSTATION


# 板格里放板的槽位（3×3，左上角）和放蓄电池的槽位（2×2，左上角）
_PANEL_SLOTS = [(x, y) for y in range(0, CELL, 3) for x in range(0, CELL, 3)
                if not (6 <= x <= 9 and 6 <= y <= 9)]
_CENTER_ACCS = [(x, y) for y in range(6, 12, 2) for x in range(6, 12, 2) if (x, y) != (SUB_AT, SUB_AT)]
_ACC_SLOTS = [(x, y) for y in range(0, CELL, 2) for x in range(0, CELL, 2) if (x, y) != (SUB_AT, SUB_AT)]


def cells_for(panels: int, accs: int) -> tuple[int, int]:
    """(板格数, 蓄电池格数)。"""
    pc = math.ceil(panels / len(_PANEL_SLOTS))
    rest = max(0, accs - pc * len(_CENTER_ACCS))
    return pc, math.ceil(rest / len(_ACC_SLOTS))


def build_solar(spec: SolarSpec, data: GameData) -> Layout:
    if spec.pole != SUBSTATION:
        raise ValueError("太阳能场按变电站的 18×18 供电范围排，要先研究变电站（electric-energy-distribution-2）")
    pc, ac = cells_for(spec.panels, spec.accumulators)
    n = pc + ac
    cols = max(1, math.ceil(math.sqrt(n)))
    lay = Layout(name="solar")
    left_p, left_a = spec.panels, spec.accumulators
    for k in range(n):
        ox, oy = (k % cols) * CELL, (k // cols) * CELL
        lay.place(data, SUBSTATION, ox + SUB_AT, oy + SUB_AT, N, role="power")
        if k < pc:
            for x, y in _PANEL_SLOTS:
                if left_p <= 0:
                    break
                lay.place(data, PANEL, ox + x, oy + y, N)
                left_p -= 1
            slots = _CENTER_ACCS
        else:
            slots = _ACC_SLOTS
        for x, y in slots:
            if left_a <= 0:
                break
            lay.place(data, ACC, ox + x, oy + y, N)
            left_a -= 1
    # 接线变电站：在第一格变电站正北 18 格（场子外），接回总线的电线杆从它出发
    # （场子里的变电站四周全是板，普通电线杆跳不出去）
    lay.place(data, SUBSTATION, SUB_AT, SUB_AT - CELL, N, role="link")
    w = max(e.x + e.w for e in lay.entities)
    lay.info = {"kind": "solar", "panels": spec.panels, "accumulators": spec.accumulators, "cells": n,
                "avg_kw": round(sustain_kw(spec.panels, spec.accumulators), 1), "width": w}
    return lay


def solar_spec_for_kw(kw: float, pole: str = SUBSTATION) -> SolarSpec:
    p = panels_for_kw(kw)
    return SolarSpec(panels=p, accumulators=accs_for(p), pole=pole)
