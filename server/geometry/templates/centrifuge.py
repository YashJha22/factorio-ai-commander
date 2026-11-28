"""铀浓缩（D4）：离心机跑 uranium-processing，分拣出 U-235 和 U-238 上总线，多余 U-238 进防堵缓冲箱。

2.1.24 实测配方（uranium-processing，离心机 speed=1，12 秒）：
    10 铀矿 → 0.7% U-235 + 99.3% U-238
    单台离心机：0.8333 铀矿/秒 → 0.0005833 U-235/秒 + 0.08275 U-238/秒。
    每产 1 个 U-235 会伴生约 142 个 U-238，而造 10 根燃料棒只吃 1 个 U-235 + 19 个 U-238；
    如果 U-238 出口堵死，离心机就会停产导致 U-235 断供。

模块坐标（宽 10 列，x=0..9，y=0 在总线南沿，bot = 2 + 3*N）：
    x=0        U-235 回程带向北，顶口 (0,0) 上总线
    x=2        U-238 回程带向北，顶口 (2,0) 上总线
    x=4        离心机混合出料带向南（y=3..bot）
    x=5        铀矿输入带向南，顶口 (5,0) 从总线取铀矿
    x=6        每台离心机：(6,a) 进料机械臂、(6,a+1) 长臂出料到 x=4、(6,a+2) 电线杆
    x=7..9     离心机竖排（每台 3×3，y=a..a+2）
    底部       分拣分流器 (4..5, bot+1) 朝南：filter=U-235 走左 (x=5) 绕底回 x=0；
               U-238 走右 (x=4) 进优先分流器 (3, bot+1..bot+2) 朝西：优先北侧 (x=2) 上总线，
               满了走南侧溢出带进 4 只钢箱（19200 块 U-238 缓冲，够 160 MW 核电站跑 40+ 小时不堵）。
"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData, bundled
from server.geometry.templates.base import E, N, S, W, Layout, Port

URANIUM_RECIPE = "uranium-processing"
KOVAREX_RECIPE = "kovarex-enrichment-process"
URANIUM_ORE = "uranium-ore"
U235 = "uranium-235"
U238 = "uranium-238"
CENTRIFUGE = "centrifuge"


class UraniumSpec(BaseModel):
    centrifuges: int = Field(gt=0, le=32)
    belt: str = "transport-belt"
    inserter: str = "inserter"
    long_inserter: str = "long-handed-inserter"
    pole: str = "small-electric-pole"
    chest: str = "steel-chest"
    modules: list[str] = Field(default_factory=list)


def uranium_rates(centrifuges: int, data: GameData | None = None,
                  modules: list[str] | None = None) -> dict[str, float]:
    """给定离心机台数（与自身插件）的理论铀矿消耗与 U-235 / U-238 产率（件/秒）。"""
    data = data or bundled()
    r = data.recipes[URANIUM_RECIPE]
    m = data.machines[CENTRIFUGE]
    ef = data.effect(modules or None, CENTRIFUGE, URANIUM_RECIPE)
    crafts = centrifuges * m.speed * ef.speed_mult / r.time
    ore = sum(a.amount for a in r.ingredients if a.name == URANIUM_ORE) * crafts
    p235 = sum(a.amount for a in r.products if a.name == U235)
    p238 = sum(a.amount for a in r.products if a.name == U238)
    return {
        "ore": ore,
        "u235": crafts * p235 * ef.out_mult,
        "u238": crafts * p238 * ef.out_mult,
    }


def centrifuges_for(item: str, rate: float, data: GameData | None = None,
                    modules: list[str] | None = None) -> int:
    """按目标产物（U-235 或 U-238）所需速率算最少离心机台数。"""
    one = uranium_rates(1, data, modules)
    per = one["u235"] if item == U235 else one["u238"]
    if per <= 0:
        raise ValueError(f"{URANIUM_RECIPE} 不产 {item}")
    return max(1, math.ceil(rate / per - 1e-9))


def build_uranium_processing(spec: UraniumSpec, data: GameData | None = None) -> Layout:
    data = data or bundled()
    lay = Layout(name="uranium:processing")
    rates = uranium_rates(spec.centrifuges, data, spec.modules or None)
    n = spec.centrifuges
    bot = 2 + 3 * n
    spl = data.splitter_for(spec.belt)

    # 顶部电线杆接总线主干（距第 0 台离心机的杆 (6,4) 仅 4.24 格）
    lay.place(data, spec.pole, 3, 1, role="power")

    # 铀矿输入带（x=5）与混合出料带（x=4）
    lay.belt_line(data, spec.belt, [(5, y) for y in range(0, bot)], S, role="in")
    lay.belt_line(data, spec.belt, [(4, y) for y in range(3, bot + 1)], S, role="mix")

    for i in range(n):
        a = 2 + 3 * i
        lay.place(data, CENTRIFUGE, 7, a, N, recipe=URANIUM_RECIPE,
                  modules=list(spec.modules) if spec.modules else None)
        lay.place(data, spec.inserter, 6, a, W)                  # 从 x=5 取铀矿进离心机 (7,a)
        lay.place(data, spec.long_inserter, 6, a + 1, E)         # 从离心机 (7,a+1) 取产物放混合带 (4,a+1)
        lay.place(data, spec.pole, 6, a + 2, role="power")

    # 底部 1：分拣分流器 (4..5, bot+1) 朝南，filter=U-235 走左（x=5），U-238 走右（x=4）
    lay.place(data, spl, 4, bot + 1, S, filter=U235, out_prio="left", role="sort")

    # U-235 路径：沿 x=5 向南到 bot+7，绕底向西到 x=0，再沿 x=0 直线向北上总线
    lay.belt_line(data, spec.belt, [(5, y) for y in range(bot + 2, bot + 7)], S, role="u235")
    lay.belt_line(data, spec.belt, [(x, bot + 7) for x in range(5, 0, -1)], W, role="u235")
    lay.belt_line(data, spec.belt, [(0, y) for y in range(bot + 7, -1, -1)], N, role="u235")

    # 底部 2：U-238 从 (4, bot+2) 向西进优先分流器 (3, bot+1..bot+2) 朝西
    # 朝西时 right=北侧 (3, bot+1) 优先上总线 x=2；left=南侧 (3, bot+2) 溢出进 4 只钢箱防堵
    lay.place(data, spec.belt, 4, bot + 2, W, role="u238")
    lay.place(data, spl, 3, bot + 1, W, out_prio="right", role="overflow")
    lay.belt_line(data, spec.belt, [(2, y) for y in range(bot + 1, -1, -1)], N, role="u238")

    # U-238 溢出缓冲：4 只钢箱（19200 块，足够 160 MW 核电跑 40+ 小时）
    lay.place(data, spec.belt, 2, bot + 2, S, role="overflow")
    lay.place(data, spec.belt, 2, bot + 3, W, role="overflow")
    lay.place(data, spec.belt, 1, bot + 3, S, role="overflow")
    lay.belt_line(data, spec.belt, [(x, bot + 4) for x in range(1, 4)], E, role="overflow")
    # 末端 (4, bot+4) 朝南停在机械臂前，避免朝东把 U-238 侧插进 (5, bot+4) 的 U-235 传送带
    lay.place(data, spec.belt, 4, bot + 4, S, role="overflow")
    for x in range(1, 5):
        lay.place(data, spec.inserter, x, bot + 5, N, role="overflow")
        lay.place(data, spec.chest, x, bot + 6, role="overflow")
    # 一根电线杆 (3, bot+3) 同时覆盖全部 4 台溢出机械臂，且距最后一根离心机电杆 (6, bot-1) 仅 5 格
    lay.place(data, spec.pole, 3, bot + 3, role="power")

    lay.ports.append(Port(kind="in", name=URANIUM_ORE, items=[URANIUM_ORE], x=5, y=0, d=S, rate=rates["ore"]))
    lay.ports.append(Port(kind="out", name="out_u235", items=[U235], x=0, y=0, d=N, rate=rates["u235"]))
    lay.ports.append(Port(kind="out", name="out_u238", items=[U238], x=2, y=0, d=N, rate=rates["u238"]))
    lay.info = {
        "kind": "uranium",
        "recipe": URANIUM_RECIPE,
        "centrifuges": n,
        "ore_rate": rates["ore"],
        "u235_rate": rates["u235"],
        "u238_rate": rates["u238"],
        "width": 10,
    }
    return lay


class KovarexSpec(BaseModel):
    """科瓦雷克斯浓缩模块规格（kovarex-enrichment-process：40 U-235 + 5 U-238 → 41 U-235 + 2 U-238，净 3 U-238 → 1 U-235）。"""

    centrifuges: int = Field(gt=0, le=16)
    belt: str = "transport-belt"
    inserter: str = "fast-inserter"
    long_inserter: str = "long-handed-inserter"
    pole: str = "small-electric-pole"
    modules: list[str] = Field(default_factory=list)


def kovarex_rates(centrifuges: int, data: GameData | None = None,
                  modules: list[str] | None = None) -> dict[str, float]:
    """科瓦雷克斯浓缩净速率（件/秒）：净耗 3 U-238、净产 1 U-235（含产能插件时仅净产物 1 块 U-235 吃产能）。"""
    data = data or bundled()
    r = data.recipes[KOVAREX_RECIPE]
    m = data.machines[CENTRIFUGE]
    ef = data.effect(modules or None, CENTRIFUGE, KOVAREX_RECIPE)
    crafts = centrifuges * m.speed * ef.speed_mult / r.time
    # 2.1.24 催化剂：40 U-235 与 2 U-238 不吃产能，仅净增 +1 U-235 吃产能
    net_u235 = 1.0 * ef.out_mult
    net_u238 = 3.0
    return {
        "u235": crafts * net_u235,
        "u238": crafts * net_u238,
    }


def kovarex_for(u235_rate: float, data: GameData | None = None,
                modules: list[str] | None = None) -> int:
    one = kovarex_rates(1, data, modules)["u235"]
    if one <= 0:
        raise ValueError(f"{KOVAREX_RECIPE} 不产 {U235}")
    return max(1, math.ceil(u235_rate / one - 1e-9))


def build_kovarex(spec: KovarexSpec, data: GameData | None = None) -> Layout:
    """防死锁自循环科瓦雷克斯浓缩模块（宽 13 列 x=0..12，bot = 2 + 3*N）。

    - x=0：(0,1..0) N 为净产出 out_u235；(0,2..bot+6) S 为顶部分流器优先回流带，满环才溢流到 out_u235；
    - x=3：starter in_u235（经底部分流器低优口补种，环满后自动停取）；
    - x=4：fresh in_u238（经地下带越过 x=5 进 U-238 优先合流分流器低优口，回流 U-238 永远优先防堵）；
    - x=5：U-235 活跃循环带向北，离心机用长臂 (7,a) 取；
    - x=6：U-238 活跃循环带向北，离心机用快速臂 (7,a+1) 取；
    - x=8..10：离心机竖排；x=11 双出料臂；x=12 混合出料向南进底部分拣分流器。
    """
    data = data or bundled()
    lay = Layout(name="uranium:kovarex")
    rates = kovarex_rates(spec.centrifuges, data, spec.modules or None)
    n = spec.centrifuges
    bot = 2 + 3 * n
    spl = data.splitter_for(spec.belt)
    ug = data.underground_for(spec.belt)

    # 顶部电线杆接总线主干（距第 0 台离心机西侧杆 (7,4) 为 3.6 格）
    lay.place(data, spec.pole, 5, 0, role="power")

    # 顶部 U-235 溢流出口分流器 (1, 1..2) 朝西：out_prio="left"（南侧 (0,2) 回流优先，满环才从北侧 (0,1)→(0,0) 出总线）
    lay.place(data, spl, 1, 1, W, out_prio="left", role="overflow")
    lay.belt_line(data, spec.belt, [(0, 1), (0, 0)], N, role="u235_out")
    lay.belt_line(data, spec.belt, [(0, y) for y in range(2, bot + 6)], S, role="u235_loop")
    lay.place(data, ug, 5, 1, W, ug="input", role="u235_loop")
    lay.place(data, ug, 2, 1, W, ug="output", role="u235_loop")

    # 外部总线进料带：x=3 补种 U-235，x=4 新鲜 U-238
    lay.belt_line(data, spec.belt, [(3, y) for y in range(0, bot + 5)], S, role="in_u235")
    lay.belt_line(data, spec.belt, [(4, y) for y in range(0, bot + 2)], S, role="in_u238")

    # 活跃循环进料带（x=5 U-235，x=6 U-238，均向北）与东侧混合出料带（x=12 向南）
    lay.belt_line(data, spec.belt, [(5, y) for y in range(bot + 3, 1, -1)], N, role="u235_loop")
    lay.belt_line(data, spec.belt, [(6, y) for y in range(bot, 1, -1)], N, role="u238_loop")
    lay.belt_line(data, spec.belt, [(12, y) for y in range(2, bot + 1)], S, role="mix")

    for i in range(n):
        a = 2 + 3 * i
        lay.place(data, CENTRIFUGE, 8, a, N, recipe=KOVAREX_RECIPE,
                  modules=list(spec.modules) if spec.modules else None)
        lay.place(data, spec.long_inserter, 7, a, W)            # 从 x=5 取 U-235 进离心机
        lay.place(data, spec.inserter, 7, a + 1, W)             # 从 x=6 取 U-238 进离心机
        lay.place(data, spec.pole, 7, a + 2, role="power")
        lay.place(data, spec.inserter, 11, a, W)                # 从离心机出料到 x=12（双臂提速）
        lay.place(data, spec.inserter, 11, a + 1, W)
        lay.place(data, spec.pole, 11, a + 2, role="power")

    # 底部 1：分拣分流器 (11..12, bot+1) 朝南，filter=U-235 走左 (x=12)，U-238 走右 (x=11)
    lay.place(data, spl, 11, bot + 1, S, filter=U235, out_prio="left", role="sort")

    # 底部 2：U-238 回流合流分流器 (7..8, bot+1) 朝北，in_prio="right"（回流 2 U-238 优先，新鲜 in_u238 补差）
    lay.belt_line(data, spec.belt, [(x, bot + 2) for x in range(11, 8, -1)], W, role="u238_loop")
    lay.place(data, spec.belt, 8, bot + 2, N, role="u238_loop")
    lay.place(data, ug, 4, bot + 2, E, ug="input", role="in_u238")
    lay.place(data, ug, 6, bot + 2, E, ug="output", role="in_u238")
    lay.place(data, spec.belt, 7, bot + 2, N, role="in_u238")
    lay.place(data, spl, 7, bot + 1, N, in_prio="right", out_prio="left", role="u238_merge")
    lay.place(data, spec.belt, 7, bot, W, role="u238_loop")

    # 底部 3：U-235 双回流合并（Splitter A (5..6, bot+5)）再优先于补种 in_u235（Splitter B (4..5, bot+4)）
    lay.belt_line(data, spec.belt, [(12, y) for y in range(bot + 2, bot + 6)], S, role="u235_loop")
    lay.belt_line(data, spec.belt, [(x, bot + 6) for x in range(12, 6, -1)], W, role="u235_loop")
    lay.place(data, spec.belt, 6, bot + 6, N, role="u235_loop")
    lay.belt_line(data, spec.belt, [(x, bot + 6) for x in range(0, 5)], E, role="u235_loop")
    lay.place(data, spec.belt, 5, bot + 6, N, role="u235_loop")
    lay.place(data, spl, 5, bot + 5, N, out_prio="left", role="u235_merge")
    lay.place(data, spec.belt, 3, bot + 5, E, role="in_u235")
    lay.place(data, spec.belt, 4, bot + 5, N, role="in_u235")
    lay.place(data, spl, 4, bot + 4, N, in_prio="right", out_prio="right", role="u235_seed")

    # 端口：补种 U-235 需求按极小值记账（只需 40 块启动，之后自给）
    seed_rate = min(0.001, max(0.0005, rates["u235"] * 0.01))
    lay.ports.append(Port(kind="in", name="in_u235", items=[U235], x=3, y=0, d=S, rate=seed_rate))
    lay.ports.append(Port(kind="in", name="in_u238", items=[U238], x=4, y=0, d=S, rate=rates["u238"]))
    lay.ports.append(Port(kind="out", name="out_u235", items=[U235], x=0, y=0, d=N, rate=rates["u235"]))
    lay.info = {
        "kind": "kovarex",
        "recipe": KOVAREX_RECIPE,
        "centrifuges": n,
        "u235_rate": rates["u235"],
        "u238_rate": rates["u238"],
        "seed_rate": seed_rate,
        "width": 13,
    }
    return lay
