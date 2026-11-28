"""太空平台（阶段 E2 + Track C 全航线武装飞船布局）：平台布局、小行星防线、物料清单、地面补给站模板。

内置 5 套经离线几何/供电/机械臂/推进器尾焰/电磁炮 72° 射界全检的平台布局（LAYOUTS）：
- `basic`：母星轨道碎块采集平台（4 收集器 + 3 太阳能）；
- `science`：母星轨道白瓶生产平台（4 收集器 + 3 粉碎机 + 电炉 + 组装机 + 8 太阳能）；
- `inner_freighter`：内行星货运舰（Nauvis ↔ Vulcanus / Fulgora / Gleba）— 船首 4 座机枪炮塔 + 舰载弹药工厂 + 2 推进器 + 货舱 + 太阳能；
- `aquilo_cruiser`：外行星巡洋舰（Aquilo 航线）— 船首火箭炮塔（打大型小行星）+ 内层机枪炮塔（覆盖 15 格盲区与中小型）+ 核电核心 + 2 推进器 + 双货舱；
- `shattered_dreadnought`：深空无畏舰（太阳系边缘 / 破碎星球 / 钷矿）— 舰首无遮挡 3×5 电磁炮塔（打巨型小行星）+ 火箭炮塔 + 机枪炮塔三层防线 + 聚变堆/发电机 + 3 推进器 + 双货舱。
"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData
from server.geometry.templates.base import E, N, S, W, Entity, Layout, Port, Tile, make

STARTER_PACK = "space-platform-starter-pack"
FOUNDATION = "space-platform-foundation"
HUB_HALF = 4                 # 枢纽 8x8
START_HALF = 5               # 起步包自带地基 10x10
ROBOPORT = "roboport"
ROBOT = "logistic-robot"
PROVIDER = "passive-provider-chest"
ROBOPORT_RANGE = 25          # 指令平台物流范围（半边长，正方形）
ROBOPORT_LINK = 48           # 两座指令平台中心最远隔多少还连成一张网
ROBOPORT_KW = 500.0          # 规划耗电：待机 50 kW + 给少量机器人充电

# 2.1.24 实测太空时代平台实体精确尺寸（防止老数据缺失或偏差）
_PLATFORM_SIZES: dict[str, tuple[int, int]] = {
    "gun-turret": (2, 2),
    "rocket-turret": (3, 3),
    "railgun-turret": (3, 5),      # 2.1.24 实测 3×5，72° 前向锥区友伤
    "thruster": (4, 5),            # 2.1.24 实测 4×5，南侧尾焰净空
    "cargo-bay": (4, 4),
    "fusion-reactor": (6, 6),
    "fusion-generator": (3, 5),
    "nuclear-reactor": (5, 5),
    "heat-exchanger": (3, 2),
    "steam-turbine": (3, 5),
    "heat-pipe": (1, 1),
    "chemical-plant": (3, 3),
    "accumulator": (2, 2),
    "solar-panel": (3, 3),
    "asteroid-collector": (3, 3),
    "crusher": (2, 3),
    "electric-furnace": (3, 3),
    "assembling-machine-3": (3, 3),
    "pipe": (1, 1),
}

# 小行星抗性分层目标优先级（2.1.24 实测：大型 2000 固定物理减伤需火箭，巨型 99% 爆炸减伤需电磁炮）
ASTEROID_PRIO_GUN = [
    "medium-metallic-asteroid", "medium-carbonic-asteroid", "medium-oxide-asteroid",
    "small-metallic-asteroid", "small-carbonic-asteroid", "small-oxide-asteroid",
]
ASTEROID_PRIO_ROCKET = [
    "big-metallic-asteroid", "big-carbonic-asteroid", "big-oxide-asteroid",
]
ASTEROID_PRIO_RAILGUN = [
    "huge-metallic-asteroid", "huge-carbonic-asteroid", "huge-oxide-asteroid", "huge-promethium-asteroid",
]


def _pmake(data: GameData, name: str, x: int, y: int, d: int = N, **kw: object) -> Entity:
    """使用 2.1.24 实测精确尺寸构造平台实体（确保 railgun-turret 3×5、thruster 4×5、fusion-reactor 6×6）。"""
    if name in _PLATFORM_SIZES:
        w, h = _PLATFORM_SIZES[name]
        if d in (E, W):
            w, h = h, w
        return Entity(name=name, x=x, y=y, w=w, h=h, d=d, **kw)  # type: ignore[arg-type]
    return make(data, name, x, y, d, **kw)


class PlatformLayout(BaseModel):
    name: str
    tiles: list[Tile] = Field(default_factory=list)          # 平台上要铺地基的格（含起步包自带的）
    entities: list[Entity] = Field(default_factory=list)     # 平台上的建筑（不含枢纽）
    exports: dict[str, float] = Field(default_factory=dict)  # 平台产出、要落到母星的物品（件/秒）
    # 炮塔目标优先级（实体左上角 "x,y" → {targets: [...], ignore_unprioritized: bool}），供 platform.lua 写虚影
    turret_priorities: dict[str, dict[str, object]] = Field(default_factory=dict)
    route_tier: str = "orbit"                                # orbit / inner / aquilo / deep_space

    def bill(self, data: GameData) -> dict[str, int]:
        """要从母星送上去的物品（起步包自带的 10x10 地基不算）。"""
        out: dict[str, int] = {}
        for e in self.entities:
            out[e.name] = out.get(e.name, 0) + 1
        new = [t for t in self.tiles if not (-START_HALF <= t[0] < START_HALF and -START_HALF <= t[1] < START_HALF)]
        if new:
            out[FOUNDATION] = len(new)
        return dict(sorted(out.items()))

    def ghost_spec(self) -> dict[str, object]:
        ent_specs: list[dict[str, object]] = []
        for e in self.entities:
            sp = e.to_spec()
            tp = self.turret_priorities.get(f"{e.x},{e.y}")
            if tp:
                if tp.get("targets"):
                    sp["pt"] = list(tp["targets"])  # type: ignore[arg-type]
                if tp.get("ignore_unprioritized"):
                    sp["iu"] = True
            ent_specs.append(sp)
        return {"tiles": [[x, y] for x, y in self.tiles], "entities": ent_specs}


def _box_tiles(x0: int, y0: int, x1: int, y1: int) -> list[Tile]:
    return [(x, y) for y in range(y0, y1) for x in range(x0, x1)]


def holes(tiles: set[Tile]) -> set[Tile]:
    """地基围住的空格（从外框外面走不到的非地基格）。游戏不许平台地基里有洞。"""
    if not tiles:
        return set()
    xs, ys = [t[0] for t in tiles], [t[1] for t in tiles]
    x0, x1, y0, y1 = min(xs) - 1, max(xs) + 1, min(ys) - 1, max(ys) + 1
    seen = {(x0, y0)}
    todo = [(x0, y0)]
    while todo:
        x, y = todo.pop()
        for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if x0 <= n[0] <= x1 and y0 <= n[1] <= y1 and n not in tiles and n not in seen:
                seen.add(n)
                todo.append(n)
    return {(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1) if (x, y) not in tiles and (x, y) not in seen}


def _finish_tiles(ents: list[Entity], extra_tiles: list[Tile] | None = None) -> list[Tile]:
    """起步包地基 + 建筑压的格（收集器朝外一排悬空）+ 可选桥接格 + 补上围出来的洞。"""
    tiles = set(_box_tiles(-START_HALF, -START_HALF, START_HALF, START_HALF))
    if extra_tiles:
        tiles |= set(extra_tiles)
    for e in ents:
        tiles |= set(e.tiles()) - set(overhang(e))
    # 确保地基为单一连通分量（如孤立侧翼自动向 (0,0) 拉 1 格连桥）
    tiles |= holes(tiles)
    return sorted(tiles, key=lambda t: (t[1], t[0]))


def _wire_platform_poles(ents: list[Entity], data: GameData, tiles: set[Tile]) -> list[Entity]:
    """自动在平台上未占用的地基格补放中电线杆，确保全部用电设备供电且电杆单网连通。"""
    pole_name = "medium-electric-pole"
    pspec = data.poles[pole_name]
    sd = int(math.floor(pspec.supply_distance))
    wire = float(pspec.wire_distance)
    hub = set(_box_tiles(-HUB_HALF, -HUB_HALF, HUB_HALF, HUB_HALF))
    occ = {t for e in ents for t in e.tiles()} | hub
    # 排除推力器南侧尾焰与机械臂扔太空目标格
    forb: set[Tile] = set()
    for e in ents:
        if e.name == "thruster":
            for tx in range(e.x, e.x + e.w):
                for ty in range(e.y + e.h, e.y + e.h + 20):
                    forb.add((tx, ty))
        if e.name in INSERTERS and e.role == "dump":
            _, drop = inserter_ends(e)
            forb.add(drop)
        if e.name == "railgun-turret":
            for step in range(1, 12):
                sp = step // 2
                for tx in range(e.x - sp, e.x + e.w + sp):
                    forb.add((tx, e.y - step))

    poles = [e for e in ents if e.name in data.poles]
    need = [e for e in ents if e.name not in data.poles
            and (data.is_electric(e.name) or e.name in POWERED or e.name in GENERATORS)]
    uncovered = [e for e in need if not any(_covers(p, e, data) for p in poles)]

    def can_put(px: int, py: int) -> bool:
        return (px, py) in tiles and (px, py) not in occ and (px, py) not in forb

    added: list[Entity] = []
    while uncovered:
        e0 = uncovered[0]
        cx, cy = int(round(e0.x + e0.w / 2)), int(round(e0.y + e0.h / 2))
        best: tuple[int, float, int, int] | None = None
        for dy in range(-sd, sd + 1):
            for dx in range(-sd, sd + 1):
                px, py = cx + dx, cy + dy
                if not can_put(px, py):
                    continue
                pe = make(data, pole_name, px, py, N, role="power")
                if not _covers(pe, e0, data):
                    continue
                cov = sum(1 for u in uncovered if _covers(pe, u, data))
                d_near = min((math.dist(pe.center(), p.center()) for p in poles), default=0.0)
                sc = (-cov, d_near, px, py)
                if best is None or sc < best:
                    best = sc
        if best is None:
            uncovered.pop(0)
            continue
        _, _, px, py = best
        pe = make(data, pole_name, px, py, N, role="power")
        added.append(pe)
        poles.append(pe)
        occ.add((px, py))
        uncovered = [u for u in uncovered if not _covers(pe, u, data)]

    # 桥接不连通的电杆分量
    def components() -> list[list[Entity]]:
        seen: set[int] = set()
        comps: list[list[Entity]] = []
        for i in range(len(poles)):
            if i in seen:
                continue
            comp, stack = [], [i]
            seen.add(i)
            while stack:
                u = stack.pop()
                comp.append(poles[u])
                for v in range(len(poles)):
                    if v not in seen and math.dist(poles[u].center(), poles[v].center()) <= wire - 1e-6:
                        seen.add(v)
                        stack.append(v)
            comps.append(comp)
        return comps

    for _ in range(30):
        comps = components()
        if len(comps) <= 1:
            break
        a_comp = comps[0]
        rest = [p for c2 in comps[1:] for p in c2]
        pa, pb = min(((u, v) for u in a_comp for v in rest), key=lambda uv: math.dist(uv[0].center(), uv[1].center()))
        mx, my = (pa.x + pb.x) / 2.0, (pa.y + pb.y) / 2.0
        # 找距中点最近且在 pa 导线范围内的空地基格
        best_b: tuple[float, int, int] | None = None
        for t in tiles:
            if not can_put(t[0], t[1]):
                continue
            c0 = (t[0] + 0.5, t[1] + 0.5)
            if math.dist(pa.center(), c0) <= wire - 0.2 and math.dist(c0, pb.center()) < math.dist(pa.center(), pb.center()) - 0.5:
                sc2 = (math.dist(c0, pb.center()) + 0.2 * math.hypot(t[0] - mx, t[1] - my), t[0], t[1])
                if best_b is None or sc2 < best_b:
                    best_b = sc2
        if best_b is None:
            break
        _, bx, by = best_b
        pe = make(data, pole_name, bx, by, N, role="power")
        added.append(pe)
        poles.append(pe)
        occ.add((bx, by))
    return added


def basic_platform(data: GameData) -> PlatformLayout:
    """基础平台：枢纽东西两侧各 2 台小行星收集器（朝外），各一个机械臂把碎块放进枢纽；北边 3 块太阳能板，四角 4 根中电线杆。"""
    ents: list[Entity] = []
    for y in (-3, 0):
        ents.append(make(data, "asteroid-collector", 5, y, E))
        ents.append(make(data, "asteroid-collector", -8, y, W))
        ents.append(make(data, "inserter", HUB_HALF, y + 1, E))
        ents.append(make(data, "inserter", -HUB_HALF - 1, y + 1, W))
    for x in (-5, -2, 1):
        ents.append(make(data, "solar-panel", x, -8, N))
    for x, y in ((HUB_HALF, -START_HALF), (HUB_HALF, HUB_HALF), (-START_HALF, -START_HALF), (-START_HALF, HUB_HALF)):
        ents.append(make(data, "medium-electric-pole", x, y, N))
    return PlatformLayout(name="basic", tiles=_finish_tiles(ents), entities=ents)


SCIENCE_RATE = 0.3     # 白瓶平台的名义产率（件/秒）


def science_platform(data: GameData) -> PlatformLayout:
    """白瓶平台（E3）：停在母星轨道上收碎块 → 粉碎 → 电炉炼铁板 + 碳 + 冰 → 组装机做太空科技包 → 放进枢纽。"""
    ents: list[Entity] = []
    for i, x0 in enumerate((-8, -4, 0, 4)):
        ents.append(make(data, "asteroid-collector", x0, -18, N))
        ents.append(make(data, "inserter", x0 + 1, -15, N))
    for x in range(-8, 7):
        ents.append(make(data, "transport-belt", x, -14, E))
    ents.append(make(data, "inserter", 7, -14, W, role="dump"))
    for a, recipe, chunk in ((-5, "metallic-asteroid-crushing", "metallic-asteroid-chunk"),
                             (-2, "carbonic-asteroid-crushing", "carbonic-asteroid-chunk"),
                             (1, "oxide-asteroid-crushing", "oxide-asteroid-chunk")):
        ents.append(make(data, "inserter", a, -13, S, filter=chunk))
        ents.append(make(data, "inserter", a + 1, -13, N))
        ents.append(make(data, "crusher", a, -12, N, recipe=recipe))
    ents.append(make(data, "inserter", -4, -9, N))
    ents.append(make(data, "inserter", -1, -9, N))
    ents.append(make(data, "inserter", 1, -9, N))
    ents.append(make(data, "electric-furnace", -5, -8, N))
    ents.append(make(data, "assembling-machine-3", -1, -8, N, recipe="space-science-pack"))
    ents.append(make(data, "inserter", -2, -7, W))
    ents.append(make(data, "inserter", 0, -5, N))
    for x in (-6, -3, 0, 3):
        for y in (5, 8):
            ents.append(make(data, "solar-panel", x, y, N))
    for x, y in ((-6, -13), (0, -13), (4, -13), (-2, -9), (3, -5), (4, 0), (-4, 4), (3, 4), (-4, 11), (3, 11)):
        ents.append(make(data, "medium-electric-pole", x, y, N))
    return PlatformLayout(name="science", tiles=_finish_tiles(ents), entities=ents,
                          exports={"space-science-pack": SCIENCE_RATE})


def inner_freighter_platform(data: GameData) -> PlatformLayout:
    """内行星货运舰（Nauvis ↔ Vulcanus / Fulgora / Gleba）：
    - 船首 4 座机枪炮塔（gun-turret，目标优先中/小型小行星）+ 舰载弹药工厂（金属碎块 → 粉碎 → 电炉 → 弹匣直供炮塔带）；
    - 完整推进剂闭环（经 2.1.24 实机流体口核对）：
      · 氧化物粉碎 → 冰 → `ice-melting` 化工厂 → 供水管线同时喂入 `thruster-fuel`（吃碳+水）与 `thruster-oxidizer`（吃铁矿+水）；
      · `thruster-fuel` 独立东侧管网接入双推进器燃料口，`thruster-oxidizer` 独立西侧管网经地下管跨越 T1 接入双推进器氧化剂口，
        零串液、零尾焰遮挡；
    - 枢纽东侧 1 座货舱扩展（cargo-bay）+ 10 块太阳能板与蓄电池。
    """
    ents: list[Entity] = []
    prios: dict[str, dict[str, object]] = {}

    # 1. 船首 4 座机枪炮塔（y=-17..-16）+ 供弹机械臂（y=-15）+ 双向弹药带（y=-14）
    for tx, ix in ((-8, -7), (-3, -2), (2, 3), (6, 7)):
        ents.append(_pmake(data, "gun-turret", tx, -17, N, ammo=("firearm-magazine", 50), role="defense"))
        prios[f"{tx},-17"] = {"targets": ASTEROID_PRIO_GUN, "ignore_unprioritized": False}
        ents.append(_pmake(data, "inserter", ix, -15, S, role="ammo_feed"))
    for x in range(-7, -1):
        ents.append(_pmake(data, "transport-belt", x, -14, W, role="ammo_belt"))
    for x in range(-1, 8):
        ents.append(_pmake(data, "transport-belt", x, -14, E, role="ammo_belt"))

    # 2. 舰载弹药工厂（y=-12..-10）：西侧收集器 → 金属粉碎机 → 电炉 → 弹匣组装机 → 弹药带
    ents.append(_pmake(data, "asteroid-collector", -14, -12, W))          # x=-14 悬空
    ents.append(_pmake(data, "inserter", -11, -11, W, filter="metallic-asteroid-chunk"))
    ents.append(_pmake(data, "crusher", -10, -12, N, recipe="metallic-asteroid-crushing"))
    ents.append(_pmake(data, "inserter", -8, -11, W, filter="iron-ore"))
    ents.append(_pmake(data, "electric-furnace", -7, -12, N))
    ents.append(_pmake(data, "inserter", -4, -11, W))
    ents.append(_pmake(data, "assembling-machine-3", -3, -12, N, recipe="firearm-magazine"))
    ents.append(_pmake(data, "inserter", -2, -13, S))                     # 喂西段弹药带
    ents.append(_pmake(data, "inserter", -1, -13, S))                     # 喂东段弹药带

    # 3. 推进剂三联化工厂（ice-melting + thruster-fuel + thruster-oxidizer）
    # 3a) 东侧收集器 + 碳质粉碎 → thruster-fuel（(2,-12) d=S：水入 (4,-9)，燃料出 (4,-13)）
    ents.append(_pmake(data, "asteroid-collector", 9, -12, E))            # x=11 悬空
    ents.append(_pmake(data, "inserter", 8, -11, E, filter="carbonic-asteroid-chunk"))
    ents.append(_pmake(data, "crusher", 6, -12, N, recipe="carbonic-asteroid-crushing"))
    ents.append(_pmake(data, "inserter", 5, -11, E, filter="carbon"))
    ents.append(_pmake(data, "chemical-plant", 2, -12, S, recipe="thruster-fuel"))
    # 3b) 东侧收集器 + 氧化物粉碎 → 冰 → ice-melting（(2,-8) d=S：水出 (4,-9) 与 (2,-9)）
    ents.append(_pmake(data, "asteroid-collector", 9, -8, E))             # x=11 悬空
    ents.append(_pmake(data, "inserter", 8, -7, E, filter="oxide-asteroid-chunk"))
    ents.append(_pmake(data, "crusher", 6, -8, N, recipe="oxide-asteroid-crushing"))
    ents.append(_pmake(data, "inserter", 5, -7, E, filter="ice"))
    ents.append(_pmake(data, "chemical-plant", 2, -8, S, recipe="ice-melting"))
    # 3c) 西侧金属粉碎机南向分出铁矿 → thruster-oxidizer（(-10,-8) d=E：水入 (-7,-8)，氧化剂出 (-11,-8)）
    ents.append(_pmake(data, "inserter", -9, -9, N, filter="iron-ore"))
    ents.append(_pmake(data, "chemical-plant", -10, -8, E, recipe="thruster-oxidizer"))

    # 3d) 供水管网（water）：ice-melting (4,-9) → thruster-fuel (4,-9) & 沿 y=-9 西延至 thruster-oxidizer (-7,-8)
    for x in range(-7, 5):
        ents.append(_pmake(data, "pipe", x, -9, N, role="fluid:water"))
    ents.append(_pmake(data, "pipe", -7, -8, N, role="fluid:water"))

    # 3e) 燃料管网（thruster-fuel）：thruster-fuel (4,-13) → 东侧地下管跨机械臂 → x=9 南下 → T2 东口 (5,12)
    #     → 经 T2 内部直通到 T2 西口 (0,10) → 沿 y=9 西连 T1 西口 (-6,10)
    for x in range(4, 9):
        ents.append(_pmake(data, "pipe", x, -13, N, role="fluid:thruster-fuel"))
    ents.append(_pmake(data, "pipe-to-ground", 8, -12, N, role="fluid:thruster-fuel"))
    ents.append(_pmake(data, "pipe-to-ground", 8, -6, S, role="fluid:thruster-fuel"))
    ents.append(_pmake(data, "pipe", 8, -5, N, role="fluid:thruster-fuel"))
    for y in range(-5, 13):
        ents.append(_pmake(data, "pipe", 9, y, N, role="fluid:thruster-fuel"))
    for x in range(5, 9):
        ents.append(_pmake(data, "pipe", x, 12, N, role="fluid:thruster-fuel"))
    ents.append(_pmake(data, "pipe", 0, 10, N, role="fluid:thruster-fuel"))
    for x in range(-6, 1):
        ents.append(_pmake(data, "pipe", x, 9, N, role="fluid:thruster-fuel"))
    ents.append(_pmake(data, "pipe", -6, 10, N, role="fluid:thruster-fuel"))

    # 3f) 氧化剂管网（thruster-oxidizer）：thruster-oxidizer (-11,-8) → x=-11 南下 → T1 西口 (-6,12)
    #     → 经 (-6,13) W ↔ (-1,13) E 地下管跨 T1 → (0,13) → T2 西口 (0,12)（与燃料管间距 ≥ 2 格，零串液）
    for y in range(-8, 13):
        ents.append(_pmake(data, "pipe", -11, y, N, role="fluid:thruster-oxidizer"))
    for x in range(-10, -5):
        ents.append(_pmake(data, "pipe", x, 12, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", -7, 13, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe-to-ground", -6, 13, W, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe-to-ground", -1, 13, E, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", 0, 13, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", 0, 12, N, role="fluid:thruster-oxidizer"))

    # 4. 枢纽东侧扩展货舱（4×4 紧贴枢纽 x=4..7, y=-4..-1）
    ents.append(_pmake(data, "cargo-bay", 4, -4, N))

    # 5. 能源区（10 块太阳能板 + 2 座蓄电池，避开 x=-11 / x=9 / y=9 管廊）
    for x in (-10, -7, 4):
        ents.append(_pmake(data, "solar-panel", x, 0, N))
    for x in (-9, -6, -3, 0, 3, 6):
        ents.append(_pmake(data, "solar-panel", x, 4, N))
    ents.append(_pmake(data, "solar-panel", -9, 7, N))
    ents.append(_pmake(data, "accumulator", -3, 7, N))
    ents.append(_pmake(data, "accumulator", 0, 7, N))

    # 6. 船尾双推进器（y=10..14，x=-5..-2 与 x=1..4，y>=15 完全净空！）
    ents.append(_pmake(data, "thruster", -5, 10, N))
    ents.append(_pmake(data, "thruster", 1, 10, N))

    # 铺满矩形主舰体地基（留出收集器悬空排与推力器尾焰区 y>=15）并自动布线供电
    hull = _box_tiles(-13, -17, 11, 10) + _box_tiles(-11, 10, 10, 15)
    tiles = _finish_tiles(ents, extra_tiles=hull)
    ents.extend(_wire_platform_poles(ents, data, set(tiles)))
    return PlatformLayout(
        name="inner_freighter", tiles=tiles, entities=ents,
        turret_priorities=prios, route_tier="inner",
    )


def aquilo_cruiser_platform(data: GameData) -> PlatformLayout:
    """阿奎罗外行星巡洋舰（Aquilo 航线）：
    - 船首 3 座火箭炮塔（3×3，目标优先大型小行星，装普通 rocket 防友伤）+ 内层 4 座机枪炮塔（覆盖 15 格盲区与中小型小行星）；
    - 枢纽双侧补弹带（火箭 + 机枪弹匣直供全船炮塔）+ 2 座货舱扩展；
    - 完整推进剂 + 核电供水管网（经 2.1.24 实机流体口与热口核对）：
      · 东翼氧化物粉碎 → 冰 → `ice-melting` 化工厂 → 供水管网同时喂入 `thruster-fuel`、`thruster-oxidizer` 及两座 `heat-exchanger`；
      · 核电核心：5×5 `nuclear-reactor` 经东西两侧热管紧贴对称 `heat-exchanger`（朝外）直连 `steam-turbine`（零串液、11.6 MW 无惧阿奎罗低光照）；
      · `thruster-fuel`（东翼碳质）与 `thruster-oxidizer`（西翼金属）两张独立管网连通船尾双推进器，零串液、零尾焰遮挡。
    """
    ents: list[Entity] = []
    prios: dict[str, dict[str, object]] = {}

    # 1. 船首 3 座火箭炮塔（y=-20..-18，3×3）+ 供弹机械臂（y=-17）+ 火箭弹药带（y=-16）
    for rx, ix in ((-7, -6), (-1, 0), (5, 6)):
        ents.append(_pmake(data, "rocket-turret", rx, -20, N, ammo=("rocket", 50), role="defense"))
        prios[f"{rx},-20"] = {"targets": ASTEROID_PRIO_ROCKET, "ignore_unprioritized": True}
        ents.append(_pmake(data, "inserter", ix, -17, S, role="ammo_feed"))
    for x in range(-6, 0):
        ents.append(_pmake(data, "transport-belt", x, -16, W, role="rocket_belt"))
    for x in range(0, 7):
        ents.append(_pmake(data, "transport-belt", x, -16, E, role="rocket_belt"))
    # 从枢纽北缘引火箭供给带直上（x=0 与 x=-1，枢纽 (-4..3,-4..3) 经 (-1,-5) / (0,-5) 取出）
    ents.append(_pmake(data, "inserter", 0, -5, S, filter="rocket"))
    for y in range(-6, -16, -1):
        ents.append(_pmake(data, "transport-belt", 0, y, N, role="rocket_belt"))
    ents.append(_pmake(data, "inserter", -1, -5, S, filter="rocket"))
    for y in range(-6, -16, -1):
        ents.append(_pmake(data, "transport-belt", -1, y, N, role="rocket_belt"))

    # 2. 内层 4 座机枪炮塔（y=-14..-13，2×2，全覆盖火箭 15 格盲区）+ 供弹机械臂（y=-12）+ 弹匣带（y=-11）
    for tx, ix in ((-8, -7), (-4, -3), (2, 3), (6, 7)):
        ents.append(_pmake(data, "gun-turret", tx, -14, N, ammo=("piercing-rounds-magazine", 50), role="defense"))
        prios[f"{tx},-14"] = {"targets": ASTEROID_PRIO_GUN, "ignore_unprioritized": False}
        ents.append(_pmake(data, "inserter", ix, -12, S, role="ammo_feed"))
    for x in range(-7, -2):
        ents.append(_pmake(data, "transport-belt", x, -11, W, role="ammo_belt"))
    for x in range(2, 8):
        ents.append(_pmake(data, "transport-belt", x, -11, E, role="ammo_belt"))
    # 从枢纽北缘引两条弹匣带（x=-3 与 x=2）
    ents.append(_pmake(data, "inserter", -3, -5, S, filter="piercing-rounds-magazine"))
    for y in range(-6, -11, -1):
        ents.append(_pmake(data, "transport-belt", -3, y, N, role="ammo_belt"))
    ents.append(_pmake(data, "inserter", 2, -5, S, filter="piercing-rounds-magazine"))
    for y in range(-6, -11, -1):
        ents.append(_pmake(data, "transport-belt", 2, y, N, role="ammo_belt"))

    # 3. 东西两翼小行星采集 + 三联推进剂/融冰化工厂 + 双扩展货舱
    # 3a) 东翼碳质收集 → thruster-fuel（(8,-10) d=S：水入 (10,-7)/(8,-7)，燃料出 (10,-11)）
    ents.append(_pmake(data, "asteroid-collector", 15, -10, E))           # x=17 悬空
    ents.append(_pmake(data, "inserter", 14, -9, E, filter="carbonic-asteroid-chunk"))
    ents.append(_pmake(data, "crusher", 12, -10, N, recipe="carbonic-asteroid-crushing"))
    ents.append(_pmake(data, "inserter", 11, -9, E, filter="carbon"))
    ents.append(_pmake(data, "chemical-plant", 8, -10, S, recipe="thruster-fuel"))
    # 3b) 东翼氧化物收集 → 冰 → ice-melting（(8,-6) d=S：水出 (10,-7)/(8,-7)）
    ents.append(_pmake(data, "asteroid-collector", 15, -6, E))            # x=17 悬空
    ents.append(_pmake(data, "inserter", 14, -5, E, filter="oxide-asteroid-chunk"))
    ents.append(_pmake(data, "crusher", 12, -6, N, recipe="oxide-asteroid-crushing"))
    ents.append(_pmake(data, "inserter", 11, -5, E, filter="ice"))
    ents.append(_pmake(data, "chemical-plant", 8, -6, S, recipe="ice-melting"))
    # 3c) 西翼金属收集 → 铁矿 → thruster-oxidizer（(-11,-6) d=E：水入 (-8,-6)，氧化剂出 (-12,-6)）
    ents.append(_pmake(data, "asteroid-collector", -16, -10, W))          # x=-16 悬空
    ents.append(_pmake(data, "inserter", -13, -9, W, filter="metallic-asteroid-chunk"))
    ents.append(_pmake(data, "crusher", -12, -10, N, recipe="metallic-asteroid-crushing"))
    ents.append(_pmake(data, "inserter", -11, -7, N, filter="iron-ore"))
    ents.append(_pmake(data, "chemical-plant", -11, -6, E, recipe="thruster-oxidizer"))
    # 3d) 双扩展货舱 + 2 块起步太阳能板（冷启动冰融化与燃料臂）
    ents.append(_pmake(data, "cargo-bay", -8, -4, N))
    ents.append(_pmake(data, "cargo-bay", 4, -4, N))
    ents.append(_pmake(data, "solar-panel", -7, 0, N))
    ents.append(_pmake(data, "solar-panel", 4, 0, N))

    # 4. 核电核心（y=5..9）：5×5 反应堆 + 东西对称热管 + 热交换器（蒸汽口朝外）直连 5×3 蒸汽轮机
    ents.append(_pmake(data, "nuclear-reactor", -2, 5, N))                # x=-2..2, y=5..9
    ents.append(_pmake(data, "inserter", 0, 4, N, filter="uranium-fuel-cell"))
    ents.append(_pmake(data, "heat-pipe", -3, 7, N))                      # 连反应堆西中 (-2,7) 与西 HX 东中 (-4,7)
    ents.append(_pmake(data, "heat-exchanger", -5, 6, W))                 # x=-5..-4, y=6..8；蒸汽西出 (-5,7)
    ents.append(_pmake(data, "steam-turbine", -10, 6, W))                 # x=-10..-6, y=6..8；蒸汽东入 (-6,7) 直连！
    ents.append(_pmake(data, "heat-pipe", 3, 7, N))                       # 连反应堆东中 (2,7) 与东 HX 西中 (4,7)
    ents.append(_pmake(data, "heat-exchanger", 4, 6, E))                  # x=4..5, y=6..8；蒸汽东出 (5,7)
    ents.append(_pmake(data, "steam-turbine", 6, 6, E))                   # x=6..10, y=6..8；蒸汽西入 (6,7) 直连！

    # 5. 三张完全隔离的管网（water / thruster-fuel / thruster-oxidizer）+ 船尾双推进器（y=13..17）
    # 5a) 供水管网（water）：ice-melting (8..10,-7) → thruster-fuel (8..10,-7) → 地下管跨北向弹药带 →
    #     thruster-oxidizer (-8,-6) → 地下管跨西货舱 → 西 HX 北水口 (-4,5) → 经西 HX/南侧 y=10 总管 → 东 HX 南水口 (4,9)
    for x in range(4, 11):
        ents.append(_pmake(data, "pipe", x, -7, N, role="fluid:water"))
    ents.append(_pmake(data, "pipe-to-ground", 3, -7, E, role="fluid:water"))
    ents.append(_pmake(data, "pipe-to-ground", -4, -7, W, role="fluid:water"))
    for x in range(-8, -4):
        ents.append(_pmake(data, "pipe", x, -7, N, role="fluid:water"))
    ents.append(_pmake(data, "pipe", -8, -6, N, role="fluid:water"))
    ents.append(_pmake(data, "pipe-to-ground", -8, -5, N, role="fluid:water"))
    ents.append(_pmake(data, "pipe-to-ground", -8, 0, S, role="fluid:water"))
    for y in range(1, 6):
        ents.append(_pmake(data, "pipe", -8, y, N, role="fluid:water"))
    for x in range(-7, -3):
        ents.append(_pmake(data, "pipe", x, 5, N, role="fluid:water"))
    ents.append(_pmake(data, "pipe", -4, 9, N, role="fluid:water"))
    for x in range(-4, 5):
        ents.append(_pmake(data, "pipe", x, 10, N, role="fluid:water"))
    ents.append(_pmake(data, "pipe", 4, 9, N, role="fluid:water"))

    # 5b) 燃料管网（thruster-fuel，y=11 留空行与 y=10 水管隔离）：
    #     thruster-fuel (10,-11) → 东侧地下管跨机械臂 → x=14 南下 → T2 东口 (5,15) → 经 T2 直通到 T2 西口 (0,13) → y=12 → T1 西口 (-6,13)
    for x in range(10, 15):
        ents.append(_pmake(data, "pipe", x, -11, N, role="fluid:thruster-fuel"))
    ents.append(_pmake(data, "pipe-to-ground", 14, -10, N, role="fluid:thruster-fuel"))
    ents.append(_pmake(data, "pipe-to-ground", 14, -4, S, role="fluid:thruster-fuel"))
    for y in range(-3, 16):
        ents.append(_pmake(data, "pipe", 14, y, N, role="fluid:thruster-fuel"))
    for x in range(5, 14):
        ents.append(_pmake(data, "pipe", x, 15, N, role="fluid:thruster-fuel"))
    ents.append(_pmake(data, "pipe", 0, 13, N, role="fluid:thruster-fuel"))
    for x in range(-6, 1):
        ents.append(_pmake(data, "pipe", x, 12, N, role="fluid:thruster-fuel"))
    ents.append(_pmake(data, "pipe", -6, 13, N, role="fluid:thruster-fuel"))

    # 5c) 氧化剂管网（thruster-oxidizer）：thruster-oxidizer (-12,-6) → x=-12 南下（避开汽轮机 -10..-6）→
    #     T1 西口 (-6,15) → 经 (-6,16) W ↔ (-1,16) E 地下管跨 T1 → (0,16) → T2 西口 (0,15)
    for y in range(-6, 16):
        ents.append(_pmake(data, "pipe", -12, y, N, role="fluid:thruster-oxidizer"))
    for x in range(-11, -5):
        ents.append(_pmake(data, "pipe", x, 15, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", -7, 16, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe-to-ground", -6, 16, W, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe-to-ground", -1, 16, E, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", 0, 16, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", 0, 15, N, role="fluid:thruster-oxidizer"))

    # 5d) 船尾双推进器（y=13..17，x=-5..-2 与 x=1..4，南侧 y>=18 尾焰 100% 净空！）
    ents.append(_pmake(data, "thruster", -5, 13, N))
    ents.append(_pmake(data, "thruster", 1, 13, N))

    hull = _box_tiles(-9, -20, 15, -10) + _box_tiles(-15, -10, 17, 13) + _box_tiles(-12, 13, 15, 18)
    tiles = _finish_tiles(ents, extra_tiles=hull)
    ents.extend(_wire_platform_poles(ents, data, set(tiles)))
    return PlatformLayout(
        name="aquilo_cruiser", tiles=tiles, entities=ents,
        turret_priorities=prios, route_tier="aquilo",
    )


def shattered_dreadnought_platform(data: GameData) -> PlatformLayout:
    """深空无畏舰（太阳系边缘 / 破碎星球 / 钷矿采集）：
    - 舰首绝对前沿 3 座电磁炮塔（3×5，72° 射界前方 100% 净空，仅打巨型小行星）；
    - 中层 3 座火箭炮塔（打大型小行星）+ 内层 4 座机枪炮塔（打中小型小行星）；
    - 完整聚变动力 + 氟酮闭环冷却（经 2.1.24 实机流体口核对）：
      · 6×6 `fusion-reactor` (d=E) 面对面直连东西两侧 5×3 `fusion-generator` (d=W / d=E) 的 `fusion-plasma` 口；
      · 两座发电机外侧 `fluoroketone-hot` 管网汇入南侧 `cryogenic-plant(fluoroketone-cooling)`，冷液 `fluoroketone-cold`
        经北侧 y=11 总管回流反应堆南口，构成全封闭 100 MW 聚变冷却循环；
    - 完整推进剂三联化工厂（`ice-melting` + `thruster-fuel` + `thruster-oxidizer`）独立管网连通船尾 3 座推进器，
      零串液、零尾焰遮挡、零电磁炮 72° 射界侵犯。
    """
    ents: list[Entity] = []
    prios: dict[str, dict[str, object]] = {}

    # 1. 舰首前沿 3 座 3×5 电磁炮塔（y=-25..-21，北方 y<-25 完全空旷，零友伤遮挡！）
    for rx, ix in ((-9, -8), (-1, 0), (6, 7)):
        ents.append(_pmake(data, "railgun-turret", rx, -25, N, ammo=("railgun-ammo", 10), role="defense"))
        prios[f"{rx},-25"] = {"targets": ASTEROID_PRIO_RAILGUN, "ignore_unprioritized": True}
        ents.append(_pmake(data, "inserter", ix, -20, S, role="ammo_feed"))
    for x in range(-8, 0):
        ents.append(_pmake(data, "transport-belt", x, -19, W, role="railgun_belt"))
    for x in range(0, 8):
        ents.append(_pmake(data, "transport-belt", x, -19, E, role="railgun_belt"))
    # 电磁弹直供线（从枢纽北缘 x=0, -1 引上）
    ents.append(_pmake(data, "inserter", 0, -5, S, filter="railgun-ammo"))
    for y in range(-6, -19, -1):
        ents.append(_pmake(data, "transport-belt", 0, y, N, role="railgun_belt"))
    ents.append(_pmake(data, "inserter", -1, -5, S, filter="railgun-ammo"))
    for y in range(-6, -19, -1):
        ents.append(_pmake(data, "transport-belt", -1, y, N, role="railgun_belt"))

    # 2. 中层 3 座火箭炮塔（y=-17..-15，3×3）+ 供弹机械臂（y=-14）+ 火箭带（y=-13）
    for rx, ix in ((-8, -7), (-4, -3), (5, 6)):
        ents.append(_pmake(data, "rocket-turret", rx, -17, N, ammo=("rocket", 50), role="defense"))
        prios[f"{rx},-17"] = {"targets": ASTEROID_PRIO_ROCKET, "ignore_unprioritized": True}
        ents.append(_pmake(data, "inserter", ix, -14, S, role="ammo_feed"))
    for x in range(-7, -2):
        ents.append(_pmake(data, "transport-belt", x, -13, W, role="rocket_belt"))
    for x in range(2, 7):
        ents.append(_pmake(data, "transport-belt", x, -13, E, role="rocket_belt"))
    ents.append(_pmake(data, "inserter", -3, -5, S, filter="rocket"))
    for y in range(-6, -13, -1):
        ents.append(_pmake(data, "transport-belt", -3, y, N, role="rocket_belt"))
    ents.append(_pmake(data, "inserter", 2, -5, S, filter="rocket"))
    for y in range(-6, -13, -1):
        ents.append(_pmake(data, "transport-belt", 2, y, N, role="rocket_belt"))

    # 3. 内层 4 座机枪炮塔（y=-11..-10，2×2）+ 供弹机械臂（y=-9）+ 弹匣带（y=-8）
    for tx, ix in ((-9, -8), (-6, -5), (4, 5), (7, 8)):
        ents.append(_pmake(data, "gun-turret", tx, -11, N, ammo=("uranium-rounds-magazine", 50), role="defense"))
        prios[f"{tx},-11"] = {"targets": ASTEROID_PRIO_GUN, "ignore_unprioritized": False}
        ents.append(_pmake(data, "inserter", ix, -9, S, role="ammo_feed"))
    for x in range(-8, -3):
        ents.append(_pmake(data, "transport-belt", x, -8, W, role="ammo_belt"))
    for x in range(3, 9):
        ents.append(_pmake(data, "transport-belt", x, -8, E, role="ammo_belt"))
    ents.append(_pmake(data, "inserter", -4, -5, S, filter="uranium-rounds-magazine"))
    for y in range(-6, -8, -1):
        ents.append(_pmake(data, "transport-belt", -4, y, N, role="ammo_belt"))
    ents.append(_pmake(data, "inserter", 3, -5, S, filter="uranium-rounds-magazine"))
    for y in range(-6, -8, -1):
        ents.append(_pmake(data, "transport-belt", 3, y, N, role="ammo_belt"))

    # 4. 侧翼三联推进剂/融冰化工厂 + 双扩展货舱
    # 4a) 东翼碳质收集 → thruster-fuel（(9,-10) d=S：水入 (11,-7)/(9,-7)，燃料出 (11,-11)）
    ents.append(_pmake(data, "asteroid-collector", 16, -10, E))           # x=18 悬空
    ents.append(_pmake(data, "inserter", 15, -9, E, filter="carbonic-asteroid-chunk"))
    ents.append(_pmake(data, "crusher", 13, -10, N, recipe="carbonic-asteroid-crushing"))
    ents.append(_pmake(data, "inserter", 12, -9, E, filter="carbon"))
    ents.append(_pmake(data, "chemical-plant", 9, -10, S, recipe="thruster-fuel"))
    # 4b) 东翼氧化物收集 → 冰 → ice-melting（(9,-6) d=S：水出 (11,-7)/(9,-7)）
    ents.append(_pmake(data, "asteroid-collector", 16, -6, E))            # x=18 悬空
    ents.append(_pmake(data, "inserter", 15, -5, E, filter="oxide-asteroid-chunk"))
    ents.append(_pmake(data, "crusher", 13, -6, N, recipe="oxide-asteroid-crushing"))
    ents.append(_pmake(data, "inserter", 12, -5, E, filter="ice"))
    ents.append(_pmake(data, "chemical-plant", 9, -6, S, recipe="ice-melting"))
    # 4c) 西翼金属收集 → 铁矿 → thruster-oxidizer（(-12,-6) d=E：水入 (-9,-6)，氧化剂出 (-13,-6)）
    ents.append(_pmake(data, "asteroid-collector", -17, -10, W))          # x=-17 悬空
    ents.append(_pmake(data, "inserter", -14, -9, W, filter="metallic-asteroid-chunk"))
    ents.append(_pmake(data, "crusher", -13, -10, N, recipe="metallic-asteroid-crushing"))
    ents.append(_pmake(data, "inserter", -12, -7, N, filter="iron-ore"))
    ents.append(_pmake(data, "chemical-plant", -12, -6, E, recipe="thruster-oxidizer"))
    # 4d) 双扩展货舱
    ents.append(_pmake(data, "cargo-bay", -8, -4, N))
    ents.append(_pmake(data, "cargo-bay", 4, -4, N))

    # 5. 聚变动力核心 + 氟酮冷却闭环（y=5..17）：
    # 2.1.24 实机等离子口对齐：reactor d=E 西口 (-3,6)/(-3,9) 东口 (2,6)/(2,9)；
    # 西侧 generator (-8,6) d=W 东口 (-4,6) 与 (-3,6) 面对面直连；东侧 generator (3,6) d=E 西口 (3,6) 与 (2,6) 面对面直连！
    ents.append(_pmake(data, "fusion-reactor", -3, 5, E))                 # x=-3..2, y=5..10
    ents.append(_pmake(data, "inserter", 0, 4, N, filter="fusion-power-cell"))
    ents.append(_pmake(data, "fusion-generator", -8, 6, W))               # x=-8..-4, y=6..8；热氟酮西出 (-9,6)/(-9,8)
    ents.append(_pmake(data, "fusion-generator", 3, 6, E))                # x=3..7, y=6..8；热氟酮东出 (8,6)/(8,8)
    ents.append(_pmake(data, "cryogenic-plant", -3, 12, N, recipe="fluoroketone-cooling"))  # x=-3..1, y=12..16

    # 5a) 冷氟酮回流管网（fluoroketone-cold）：cryogenic-plant 北出 (-3,11)/(-1,11)/(1,11) → reactor 南入 (-2,11)/(1,11)
    for x in range(-3, 2):
        ents.append(_pmake(data, "pipe", x, 11, N, role="fluid:fluoroketone-cold"))

    # 5b) 热氟酮回收管网（fluoroketone-hot）：双发电机外侧 (-9,6..8) & (8,6..8) → 沿 x=-9 / x=8 南下汇入 y=17 → cryogenic-plant 南入
    for y in range(6, 18):
        ents.append(_pmake(data, "pipe", -9, y, N, role="fluid:fluoroketone-hot"))
        ents.append(_pmake(data, "pipe", 8, y, N, role="fluid:fluoroketone-hot"))
    for x in range(-8, 8):
        ents.append(_pmake(data, "pipe", x, 17, N, role="fluid:fluoroketone-hot"))

    # 6. 三张推进剂管网（water / thruster-fuel / thruster-oxidizer）+ 船尾 3 座推进器（y=20..24）
    # 6a) 供水管网（water）：ice-melting (9..11,-7) → thruster-fuel → PTG(4,-7,E)↔PTG(-5,-7,W) 跨全部 6 条北向弹药带 → thruster-oxidizer (-9,-6)
    for x in range(5, 12):
        ents.append(_pmake(data, "pipe", x, -7, N, role="fluid:water"))
    ents.append(_pmake(data, "pipe-to-ground", 4, -7, E, role="fluid:water"))
    ents.append(_pmake(data, "pipe-to-ground", -5, -7, W, role="fluid:water"))
    for x in range(-9, -5):
        ents.append(_pmake(data, "pipe", x, -7, N, role="fluid:water"))
    ents.append(_pmake(data, "pipe", -9, -6, N, role="fluid:water"))

    # 6b) 燃料管网（thruster-fuel，y=18 留空行与 y=17 热氟酮隔离）：
    #     thruster-fuel (11,-11) → 东侧地下管跨机械臂 → x=15 南下 → T3 东口 (9,22) → 经 T3 直通到 T3 西口 (4,20) →
    #     沿 y=19 西连 T2 西口 (-3,20) 与 T1 西口 (-10,20)
    for x in range(11, 16):
        ents.append(_pmake(data, "pipe", x, -11, N, role="fluid:thruster-fuel"))
    ents.append(_pmake(data, "pipe-to-ground", 15, -10, N, role="fluid:thruster-fuel"))
    ents.append(_pmake(data, "pipe-to-ground", 15, -4, S, role="fluid:thruster-fuel"))
    for y in range(-3, 23):
        ents.append(_pmake(data, "pipe", 15, y, N, role="fluid:thruster-fuel"))
    for x in range(9, 15):
        ents.append(_pmake(data, "pipe", x, 22, N, role="fluid:thruster-fuel"))
    ents.append(_pmake(data, "pipe", 4, 20, N, role="fluid:thruster-fuel"))
    for x in range(-10, 5):
        ents.append(_pmake(data, "pipe", x, 19, N, role="fluid:thruster-fuel"))
    ents.append(_pmake(data, "pipe", -3, 20, N, role="fluid:thruster-fuel"))
    ents.append(_pmake(data, "pipe", -10, 20, N, role="fluid:thruster-fuel"))

    # 6c) 氧化剂管网（thruster-oxidizer，y=21 留空行与燃料隔离）：
    #     thruster-oxidizer (-13,-6) → x=-13 南下 → T1 西口 (-10,22) → PTG(-10,23,W)↔PTG(-5,23,E) 跨 T1 →
    #     T2 西口 (-3,22) → PTG(-3,24,W)↔PTG(2,24,E) 跨 T2 → T3 西口 (4,22)
    for y in range(-6, 23):
        ents.append(_pmake(data, "pipe", -13, y, N, role="fluid:thruster-oxidizer"))
    for x in range(-12, -9):
        ents.append(_pmake(data, "pipe", x, 22, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", -11, 23, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe-to-ground", -10, 23, W, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe-to-ground", -5, 23, E, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", -4, 23, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", -3, 23, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", -3, 22, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", -4, 24, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe-to-ground", -3, 24, W, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe-to-ground", 2, 24, E, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", 3, 24, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", 3, 23, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", 4, 23, N, role="fluid:thruster-oxidizer"))
    ents.append(_pmake(data, "pipe", 4, 22, N, role="fluid:thruster-oxidizer"))

    # 6d) 船尾 3 座推进器（y=20..24，x=-9..-6, -2..1, 5..8，y>=25 尾焰 100% 净空！）
    for tx in (-9, -2, 5):
        ents.append(_pmake(data, "thruster", tx, 20, N))

    hull = _box_tiles(-10, -25, 16, -10) + _box_tiles(-16, -10, 18, 20) + _box_tiles(-13, 20, 16, 25)
    tiles = _finish_tiles(ents, extra_tiles=hull)
    ents.extend(_wire_platform_poles(ents, data, set(tiles)))
    return PlatformLayout(
        name="shattered_dreadnought", tiles=tiles, entities=ents,
        turret_priorities=prios, route_tier="deep_space",
    )


LAYOUTS = {
    "basic": basic_platform,
    "science": science_platform,
    "inner_freighter": inner_freighter_platform,
    "aquilo_cruiser": aquilo_cruiser_platform,
    "shattered_dreadnought": shattered_dreadnought_platform,
}


def platform_layout(name: str, data: GameData) -> PlatformLayout:
    if name not in LAYOUTS:
        raise ValueError(f"没有平台布局 {name}（可选：{sorted(LAYOUTS)}）")
    return LAYOUTS[name](data)


def overhang(e: Entity) -> list[Tile]:
    """要悬在太空上的格：小行星收集器朝外的那一排。"""
    if e.name != "asteroid-collector":
        return []
    if e.d == E:
        return [(e.x + e.w - 1, e.y + j) for j in range(e.h)]
    if e.d == W:
        return [(e.x, e.y + j) for j in range(e.h)]
    if e.d == N:
        return [(e.x + i, e.y) for i in range(e.w)]
    return [(e.x + i, e.y + e.h - 1) for i in range(e.w)]


def check_platform(lay: PlatformLayout, data: GameData) -> list[str]:
    """离线全检：不碰枢纽、不重叠、地基连通无洞、供电与电杆连通、机械臂两头有效、推进器尾焰净空、电磁炮 72° 射界净空、炮塔有供弹机械臂。"""
    errs: list[str] = []
    hub = set(_box_tiles(-HUB_HALF, -HUB_HALF, HUB_HALF, HUB_HALF))
    tiles = set(lay.tiles)
    seen: dict[Tile, str] = {}
    for e in lay.entities:
        for t in e.tiles():
            if t in hub:
                errs.append(f"{e.name}@{e.x},{e.y} 压在枢纽上")
            if t in seen:
                errs.append(f"{e.name}@{e.x},{e.y} 和 {seen[t]} 重叠")
            hang = t in overhang(e)
            if hang and t in tiles:
                errs.append(f"{e.name}@{e.x},{e.y} 朝外的 {t} 要悬空，不能铺地基")
            elif not hang and t not in tiles:
                errs.append(f"{e.name}@{e.x},{e.y} 的 {t} 没有地基")
            seen[t] = e.name
    if tiles:
        start = next(iter(tiles))
        todo, got = [start], {start}
        while todo:
            x, y = todo.pop()
            for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if n in tiles and n not in got:
                    got.add(n)
                    todo.append(n)
        if got != tiles:
            errs.append(f"地基没连成一片（{len(tiles) - len(got)} 格是孤岛）")
        hs = holes(tiles)
        if hs:
            errs.append(f"地基里围出了 {len(hs)} 格空洞（游戏不建会围出洞的地基）：{sorted(hs)[:6]}")
    poles = [e for e in lay.entities if e.name in data.poles]
    for e in lay.entities:
        if e.name in data.poles or not (data.is_electric(e.name) or e.name in POWERED):
            continue
        if not any(_covers(p, e, data) for p in poles):
            errs.append(f"{e.name}@{e.x},{e.y} 没电")
    if poles:
        got = {0}
        todo = [0]
        while todo:
            i = todo.pop()
            for j, q in enumerate(poles):
                if j not in got and math.dist(poles[i].center(), q.center()) <= min(
                        data.poles[poles[i].name].wire_distance, data.poles[q.name].wire_distance) + 1e-9:
                    got.add(j)
                    todo.append(j)
        if len(got) != len(poles):
            errs.append("电线杆没连成一张网")
    gens = [e for e in lay.entities if e.name in GENERATORS]
    for e in gens:
        if not any(_covers(p, e, data) for p in poles):
            errs.append(f"{e.name}@{e.x},{e.y} 没接上电线杆")

    at = {t: e for e in lay.entities for t in e.tiles()}
    drop_targets: set[Tile] = set()
    for e in lay.entities:
        if e.name not in INSERTERS:
            continue
        pick, drop = inserter_ends(e)
        drop_targets.add(drop)
        if pick not in at and pick not in hub:
            errs.append(f"{e.name}@{e.x},{e.y} 取料那格 {pick} 是空的")
        if e.role == "dump":
            if drop in tiles or drop in at:
                errs.append(f"{e.name}@{e.x},{e.y} 要往太空扔，放料那格 {drop} 不能有地基/建筑")
        elif drop not in at and drop not in hub:
            errs.append(f"{e.name}@{e.x},{e.y} 放料那格 {drop} 是空的")

    # 推进器南侧尾焰净空检查（y >= e.y + e.h 不可有地基或建筑）
    for e in lay.entities:
        if e.name == "thruster":
            for tx in range(e.x, e.x + e.w):
                if any((tx, ty) in tiles or (tx, ty) in at for ty in range(e.y + e.h, e.y + e.h + 16)):
                    errs.append(f"thruster@{e.x},{e.y} 南侧尾焰列 x={tx} 被地基或建筑遮挡")
                    break

    # 电磁炮塔 72° 前向锥区防友伤检查
    for e in lay.entities:
        if e.name == "railgun-turret":
            for step in range(1, 10):
                sp = step // 2
                if e.d == N:
                    cells = [(e.x + i, e.y - step) for i in range(-sp, e.w + sp)]
                elif e.d == S:
                    cells = [(e.x + i, e.y + e.h - 1 + step) for i in range(-sp, e.w + sp)]
                elif e.d == E:
                    cells = [(e.x + e.w - 1 + step, e.y + j) for j in range(-sp, e.h + sp)]
                else:
                    cells = [(e.x - step, e.y + j) for j in range(-sp, e.h + sp)]
                hit = next((c for c in cells if c in at or c in hub), None)
                if hit is not None:
                    errs.append(f"railgun-turret@{e.x},{e.y} 前方 72° 射界在 {hit} 命中友军建筑")
                    break

    # 武装炮塔供弹检查（每座实弹炮塔必须至少有一个机械臂直接投料）
    for e in lay.entities:
        if e.name in ("gun-turret", "rocket-turret", "railgun-turret"):
            if not any(t in drop_targets for t in e.tiles()):
                errs.append(f"{e.name}@{e.x},{e.y} 没有供弹机械臂")

    return errs


INSERTERS = {"inserter", "fast-inserter", "burner-inserter", "bulk-inserter", "stack-inserter"}
_STEP = {N: (0, -1), E: (1, 0), S: (0, 1), W: (-1, 0)}


def inserter_ends(e: Entity) -> tuple[Tile, Tile]:
    """机械臂 (取料格, 放料格)：朝向是取料一侧（2.1.24 实测）。"""
    dx, dy = _STEP[e.d]
    return (e.x + dx, e.y + dy), (e.x - dx, e.y - dy)


SOLAR_KW_BASE = 60.0
SOLAR_KW_ORBIT = 180.0     # 母星轨道一块太阳能板（300%）
ORBIT_SOLAR_MULT: dict[str, float] = {
    "nauvis": 3.0,
    "vulcanus": 6.0,
    "gleba": 2.0,
    "fulgora": 1.2,
    "aquilo": 0.6,
    "solar-system-edge": 0.01,
}
PLATFORM_KW = {
    "asteroid-collector": 72.0,
    "crusher": 540.0,
    "electric-furnace": 180.0,
    "assembling-machine-3": 375.0,
    "chemical-plant": 210.0,
    "cryogenic-plant": 1500.0,
    "inserter": 14.7,
    "fast-inserter": 58.8,
    "railgun-turret": 1500.0,
    "fusion-reactor": 10000.0,
}


def platform_power(lay: PlatformLayout, location: str = "nauvis") -> tuple[float, float]:
    """(满载耗电 kW, 总发电能力 kW：太阳能 × 轨道光照倍率 + 蒸汽轮机 + 聚变发电机)。"""
    use = sum(PLATFORM_KW.get(e.name, 0.0) for e in lay.entities)
    solar_mult = ORBIT_SOLAR_MULT.get(location.lower(), 3.0)
    gen = (
        SOLAR_KW_BASE * solar_mult * sum(e.name == "solar-panel" for e in lay.entities)
        + 5820.0 * sum(e.name == "steam-turbine" for e in lay.entities)
        + 50000.0 * sum(e.name == "fusion-generator" for e in lay.entities)
    )
    return use, gen


POWERED = {
    "asteroid-collector", "inserter", "fast-inserter", "bulk-inserter", "stack-inserter",
    "crusher", "assembling-machine-3", "electric-furnace", "chemical-plant", "cryogenic-plant",
    "railgun-turret", "laser-turret", "tesla-turret", "fusion-reactor",
}
GENERATORS = {"solar-panel", "accumulator", "steam-turbine", "fusion-generator"}


def _covers(p: Entity, e: Entity, data: GameData) -> bool:
    sd = data.poles[p.name].supply_distance
    cx, cy = p.center()
    return e.x < cx + sd and e.x + e.w > cx - sd and e.y < cy + sd and e.y + e.h > cy - sd


# ---------------------------------------------------------------- 地面补给站

class DepotSpec(BaseModel):
    items: list[str] = Field(min_length=1)
    rates: dict[str, float] = Field(default_factory=dict)
    bars: dict[str, int] = Field(default_factory=dict)
    limits: dict[str, int] = Field(default_factory=dict)
    robots: int = 0
    belt: str = "transport-belt"
    inserter: str = "inserter"
    pole: str = "small-electric-pole"
    chest: str = PROVIDER
    mall: bool = False        # 总线建材街：成品箱给 AI 角色施工取料（普通铁箱，不给机器人）


def build_depot(spec: DepotSpec, data: GameData) -> Layout:
    """地面补给站：挂在总线下面，每种平台物料一条带从顶上进来，机械臂放进被动供货箱。"""
    lay = Layout(name="depot")
    cols = list(spec.items) + ([ROBOT] if spec.robots > 0 else [])
    stock: dict[str, list[int]] = {}
    for i, item in enumerate(cols):
        x = 2 * i
        lay.belt_line(data, spec.belt, [(x, 0), (x, 1)], S, role="in")
        if item == ROBOT and spec.robots > 0:
            lay.place(data, spec.inserter, x, 2, N, gate=(x + 1, 4, "signal-Y", spec.robots))
            lay.place(data, ROBOPORT, x, 3, N)
        else:
            n = spec.limits.get(item)
            lay.place(data, spec.inserter, x, 2, N, gate=(x, 3, item, n) if n else None)
            lay.place(data, spec.chest, x, 3, N, bar=spec.bars.get(item))
            stock[item] = [x, 3]
        lay.ports.append(Port(kind="in", name=item, items=[item], x=x, y=0, d=S, rate=spec.rates.get(item, 0.0)))
    occ = lay.occupancy()
    for x in range(1, 2 * len(cols), 4):
        if (x, 2) not in occ:
            lay.place(data, spec.pole, x, 2, N, role="power")
    if spec.robots > 0:
        rx = 2 * (len(cols) - 1)
        if (rx + 1, 2) not in lay.occupancy():
            lay.place(data, spec.pole, rx + 1, 2, N, role="power")
    width = max(e.x + e.w for e in lay.entities)
    lay.info = {"kind": "depot", "width": width, "items": list(spec.items), "robots": spec.robots}
    if spec.mall:
        lay.info["mall"] = True
        lay.info["stock"] = stock          # 物品 → 成品箱的模块内坐标（建好后加模块原点就是世界坐标）
    return lay


def depot_bars(bill: dict[str, int], extra: float = 1.0) -> dict[str, int]:
    """每个箱子限几格：够装一份清单（extra 倍）就行，至少 1 格。"""
    return {it: max(1, math.ceil(n * extra / STACKS.get(it, 50))) for it, n in bill.items()}


# 2.1.24 原型数据：堆叠数
STACKS = {
    STARTER_PACK: 1, FOUNDATION: 100, "solar-panel": 50, "asteroid-collector": 10, "crusher": 10,
    "inserter": 50, "fast-inserter": 50, "medium-electric-pole": 50, "small-electric-pole": 50,
    "transport-belt": 100, "assembling-machine-3": 50, "accumulator": 50, "cargo-bay": 10, "thruster": 10,
    "electric-furnace": 50, "chemical-plant": 10, "cryogenic-plant": 20, "pipe": 100, "pipe-to-ground": 50,
    "gun-turret": 50, "rocket-turret": 10, "railgun-turret": 10,
    "nuclear-reactor": 10, "heat-exchanger": 50, "steam-turbine": 10, "heat-pipe": 50,
    "fusion-reactor": 1, "fusion-generator": 5,
}

# 2.1.24 原型数据：重量（千克），火箭载重 1000 千克
WEIGHT_KG = {
    STARTER_PACK: 1000, FOUNDATION: 20, "solar-panel": 20, "asteroid-collector": 100, "crusher": 100,
    "inserter": 20, "fast-inserter": 20, "medium-electric-pole": 20, "small-electric-pole": 20,
    "transport-belt": 10, "assembling-machine-3": 40, "accumulator": 20, "cargo-bay": 100, "thruster": 200,
    "electric-furnace": 20, "chemical-plant": 100, "cryogenic-plant": 100, "pipe": 5, "pipe-to-ground": 20,
    "gun-turret": 50, "rocket-turret": 100, "railgun-turret": 500,
    "nuclear-reactor": 1000, "heat-exchanger": 100, "steam-turbine": 100, "heat-pipe": 20,
    "fusion-reactor": 1000, "fusion-generator": 200,
}
ROCKET_KG = 1000


def rockets_for(bill: dict[str, int]) -> int:
    """估算要几枚火箭：起步包单独一枚，其余按重量装。"""
    packs = bill.get(STARTER_PACK, 0)
    rest = sum(WEIGHT_KG.get(it, 50) * n for it, n in bill.items() if it != STARTER_PACK)
    return packs + math.ceil(rest / ROCKET_KG)
