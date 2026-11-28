"""流体连接模型与离线检查：管道、地下管道、抽油机、抽水机、炼油厂、化工厂的接口格，算出流体网络。

游戏里 create_entity 不会阻止两种流体的管子接到一起（新管子只并进其中一张网，另一种流体被挡在外面），
所以模板和送料管线在施工前必须自己保证：每张网只有一种流体、每台机器的流体输入都接上了。

接口坐标都在 2.1.24 实机上测过（阶段八探针，相对机器中心格，朝北时；其他朝向顺时针旋转）：
- 炼油厂（基础炼油配方只剩两个口）：原油入 (1,3)，石油气出 (2,-3)；
- 化工厂：流体原料按配方顺序占 (-1,-2)、(1,-2)（只有一种时两处是同一个口）；流体产物占 (-1,2)、(1,2)；
  例：硫磺的水在 (-1,-2)、石油气在 (1,-2)，接反了机器一滴都拿不到；
- 抽油机出口 (1,-2)；抽水机朝北时出口在正南一格；
- 地下管道朝向 = 地面接口那一侧，地下部分朝反方向延伸，与 10 格内最近的同轴地下管道（朝向相反）配对；
  首尾相接的两对连成一段；相邻两行平行的地下管道互不相连；
- 管道贴着机器没有接口的一面不会相连；
- 泵 1x2：朝向那一格往前出、后面那一格从后面进；泵把管网切成两段；
- **一段管网的外包框长边超过 320 格时，管子本身能灌满，但机器（抽油机、炼油厂、泵）和这段管网之间
  一滴都不交换**。按外包框算、不按管子总长（实测：直管 300 通、340 不通；L 形 310+310 共 621 节通，
  L 形 150+330 不通；盘在 53x41 框里的 613 节蛇形管通）。长管线每隔一段放一台泵（见 pipe_router.with_pumps），
  check_fluids 对外包框长边超过 EXTENT_MAX 的网报 fluid_extent；泵的 status 一直是 working，不能拿来判断。
"""

from __future__ import annotations

import math
from collections import defaultdict

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData
from server.geometry.templates.base import DIRV, E, N, OPPOSITE, S, W, Entity, Issue, Tile, add

PIPE = "pipe"
PTG = "pipe-to-ground"
PTG_REACH = 10                    # 两端格子坐标最多差 10（11 就配不上）
EXTENT_MAX = 300                  # 一段管网外包框长边上限（游戏 320，留余量）
PUMPJACK_KW = 90.0
PUMP = "pump"
PUMP_KW = 30.0
# 会和管道连起来的建筑（不认识接口的那些在检查里一律当“贴着就可能接上”）
FLUID_ENTITIES = {PIPE, PTG, "pumpjack", "offshore-pump", "oil-refinery", "chemical-plant", "storage-tank", "pump",
                  "boiler", "steam-engine", "heat-exchanger", "steam-turbine", "electric-mining-drill",
                  "assembling-machine-2", "assembling-machine-3"}
TANK = "storage-tank"
OIL_RECIPES = {"basic-oil-processing", "advanced-oil-processing", "coal-liquefaction"}
# 炼油厂朝北时的接口（2.1.24 实测）：配方里出现的流体才有口（煤液化重油在 (-1,3)、蒸汽在 (1,3)）
REFINERY_IN = {"water": (-1, 3), "crude-oil": (1, 3), "heavy-oil": (-1, 3), "steam": (1, 3)}
REFINERY_OUT = {"heavy-oil": (-2, -3), "light-oil": (0, -3), "petroleum-gas": (2, -3)}
TANK_POINTS = [(-1, -2), (1, 2), (2, 1), (-2, -1)]   # 储罐四个口（实测），一个盒子
ASM_IN = (0, -2)                                      # 2/3 型组装机流体配方的入口（朝北实测）
ASM_OUT = (0, 2)                                      # 2/3 型组装机流体配方的出口（朝北实测，倒桶等）
CHEM_IN = [(-1, -2), (1, -2)]
CHEM_OUT = [(-1, 2), (1, 2)]
# 锅炉 / 热交换器 / 蒸汽机 / 汽轮机朝北时的接口（2.1.24 原型数据 pipe_connections：相对中心坐标 + 朝向）
BOILER_WATER = [(-1.0, 0.5, W), (1.0, 0.5, E)]
BOILER_STEAM = [(0.0, -0.5, N)]
ENGINE_STEAM = [(0.0, -2.0, N), (0.0, 2.0, S)]
# 电动采矿机朝北时的硫酸接口（2.1.24 实测）：左右和背面三口互通，仅采铀矿等需要流体的矿时启用
DRILL_FLUID = [(-2, 0), (2, 0), (0, 2)]


def rot(off: tuple[int, int], d: int) -> tuple[int, int]:
    """朝北时的偏移转到朝向 d（顺时针）。"""
    dx, dy = off
    return {N: (dx, dy), E: (-dy, dx), S: (-dx, -dy), W: (dy, -dx)}[d]


def fluid_role(fluid: str) -> str:
    return f"fluid:{fluid}"


def role_fluid(e: Entity) -> str | None:
    return e.role[6:] if e.role.startswith("fluid:") else None


class Box(BaseModel):
    """实体的一个流体盒子：fluid 为 None 表示由连着的管子决定（普通管道）。"""

    fluid: str | None = None
    kind: str = "pipe"               # pipe / in / out
    points: list[tuple[Tile, Tile]] = Field(default_factory=list)   # (本体格, 接口外那一格)


def center_tile(e: Entity) -> Tile:
    return (e.x + e.w // 2, e.y + e.h // 2)


def _machine_points(e: Entity, offs: list[tuple[int, int]]) -> list[tuple[Tile, Tile]]:
    cx, cy = center_tile(e)
    tiles = set(e.tiles())
    out = []
    for o in offs:
        dx, dy = rot(o, e.d)
        tgt = (cx + dx, cy + dy)
        own = next((add(tgt, d) for d in (N, E, S, W) if add(tgt, d) in tiles), None)
        if own is not None:
            out.append((own, tgt))
    return out


def _float_points(e: Entity, ports: list[tuple[float, float, int]]) -> list[tuple[Tile, Tile]]:
    """原型里的接口（朝北时相对实体中心的坐标 + 朝向），转到实体朝向后得 (本体格, 接口外那一格)。
    偶数边长的实体中心不在格子上，所以用实际中心算，不用 center_tile。"""
    cx, cy = e.x + e.w / 2, e.y + e.h / 2
    out = []
    for px, py, d in ports:
        rx, ry = rot((px, py), e.d)            # type: ignore[arg-type]
        own = (math.floor(cx + rx), math.floor(cy + ry))
        out.append((own, add(own, (d + e.d) % 16)))
    return out


def fluid_boxes(e: Entity, data: GameData) -> list[Box] | None:
    """实体的流体盒子。不是流体建筑返回 []；是流体建筑但不认识接口（锅炉等）返回 None。"""
    if e.name not in FLUID_ENTITIES:
        return []
    f = role_fluid(e)
    if e.name == PIPE:
        return [Box(fluid=f, points=[(e.tile, add(e.tile, d)) for d in (N, E, S, W)])]
    if e.name == PTG:
        return [Box(fluid=f, points=[(e.tile, add(e.tile, e.d))])]
    if e.name == "pumpjack":
        return [Box(fluid=f or "crude-oil", kind="out", points=_machine_points(e, [(1, -2)]))]
    if e.name == PUMP:
        v = DIRV[e.d]
        tiles = sorted(e.tiles(), key=lambda t: t[0] * v[0] + t[1] * v[1])
        back, front = tiles[0], tiles[-1]
        return [Box(fluid=f, kind="out", points=[(front, add(front, e.d))]),
                Box(fluid=f, kind="in", points=[(back, add(back, OPPOSITE[e.d]))])]
    if e.name in ("boiler", "heat-exchanger"):
        return [Box(fluid="water", kind="in", points=_float_points(e, BOILER_WATER)),
                Box(fluid="steam", kind="out", points=_float_points(e, BOILER_STEAM))]
    if e.name in ("steam-engine", "steam-turbine"):
        return [Box(fluid="steam", kind="in", points=_float_points(e, ENGINE_STEAM))]
    if e.name == "electric-mining-drill":
        if not e.fluid_in:
            return []
        return [Box(fluid=e.fluid_in, kind="in", points=_machine_points(e, DRILL_FLUID))]
    if e.name == "offshore-pump":
        return [Box(fluid=f or "water", kind="out", points=[(e.tile, add(e.tile, OPPOSITE[e.d]))])]
    if e.name == "oil-refinery":
        if e.recipe not in OIL_RECIPES or e.recipe not in data.recipes:
            return None
        r = data.recipes[e.recipe]
        ins = [Box(fluid=a.name, kind="in", points=_machine_points(e, [REFINERY_IN[a.name]]))
               for a in r.ingredients if a.type == "fluid"]
        outs = [Box(fluid=a.name, kind="out", points=_machine_points(e, [REFINERY_OUT[a.name]]))
                for a in r.products if a.type == "fluid"]
        return ins + outs
    if e.name == TANK:
        return [Box(fluid=f, points=_machine_points(e, TANK_POINTS))]
    if e.name.startswith("assembling-machine"):
        if not e.recipe or e.recipe not in data.recipes:
            return []
        r = data.recipes[e.recipe]
        boxes_a: list[Box] = []
        fl_in = [a.name for a in r.ingredients if a.type == "fluid"]
        fl_out = [a.name for a in r.products if a.type == "fluid"]
        if fl_in:
            boxes_a.append(Box(fluid=fl_in[0], kind="in", points=_machine_points(e, [ASM_IN])))
        if fl_out:
            boxes_a.append(Box(fluid=fl_out[0], kind="out", points=_machine_points(e, [ASM_OUT])))
        return boxes_a
    if e.name == "chemical-plant":
        if not e.recipe or e.recipe not in data.recipes:
            return None
        r = data.recipes[e.recipe]
        ins = [a.name for a in r.ingredients if a.type == "fluid"]
        outs = [a.name for a in r.products if a.type == "fluid"]
        boxes: list[Box] = []
        for names, offs, kind in ((ins, CHEM_IN, "in"), (outs, CHEM_OUT, "out")):
            if len(names) == 1:
                boxes.append(Box(fluid=names[0], kind=kind, points=_machine_points(e, offs)))
            else:
                for nm, o in zip(names, offs):
                    boxes.append(Box(fluid=nm, kind=kind, points=_machine_points(e, [o])))
        return boxes
    return None


def ptg_pairs(ents: list[Entity]) -> tuple[dict[int, int], list[Issue]]:
    """地下管道配对：沿地下方向找 10 格内最近的同轴地下管道，它必须朝相反方向（即朝地下方向）。"""
    at: dict[Tile, int] = {e.tile: i for i, e in enumerate(ents) if e.name == PTG}
    pairs: dict[int, int] = {}
    issues: list[Issue] = []
    for t, i in at.items():
        e = ents[i]
        u = OPPOSITE[e.d]
        found = None
        for k in range(1, PTG_REACH + 1):
            j = at.get(add(t, u, k))
            if j is None:
                continue
            o = ents[j]
            if o.d not in (e.d, u):
                continue                     # 垂直方向的不影响
            found = j if o.d == u else -1
            break
        if found is None or found < 0:
            issues.append(Issue(kind="ptg_unpaired", at=t, detail="地下管道配不上对" + ("（被挡）" if found == -1 else "")))
        else:
            pairs[i] = found
    return pairs, issues


def ptg_spans(ents: list[Entity]) -> list[tuple[int, int, int, int]]:
    """已配对地下管道的地下段：(轴 0=横/1=竖, 固定坐标, 起, 止)（不含两端）。"""
    pairs, _ = ptg_pairs(ents)
    out = []
    for i, j in pairs.items():
        if i > j and pairs.get(j) == i:
            continue
        a, b = ents[i].tile, ents[j].tile
        if a[1] == b[1]:
            out.append((0, a[1], min(a[0], b[0]), max(a[0], b[0])))
        else:
            out.append((1, a[0], min(a[1], b[1]), max(a[1], b[1])))
    return out


class FluidReport(BaseModel):
    issues: list[Issue] = Field(default_factory=list)
    networks: list[dict[str, object]] = Field(default_factory=list)   # {fluids, size, tiles(样例), machines{名字: 数量}, extent}

    @property
    def ok(self) -> bool:
        return not self.issues


def check_fluids(ents: list[Entity], data: GameData, fed: bool = True) -> FluidReport:
    """算流体网络：混了两种流体、机器流体输入没接上、贴着不认识接口的流体建筑、地下管道配不上，都报出来。"""
    rep = FluidReport()
    occ: dict[Tile, int] = {}
    for i, e in enumerate(ents):
        if e.name in FLUID_ENTITIES:
            for t in e.tiles():
                occ.setdefault(t, i)
    boxes: dict[int, list[Box] | None] = {i: fluid_boxes(e, data) for i, e in enumerate(ents) if e.name in FLUID_ENTITIES}
    parent: dict[tuple[int, int], tuple[int, int]] = {}

    def find(k: tuple[int, int]) -> tuple[int, int]:
        parent.setdefault(k, k)
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    def union(a: tuple[int, int], b: tuple[int, int]) -> None:
        parent[find(a)] = find(b)

    # 接口点：(本体格, 外格) -> (实体, 盒子)
    point_at: dict[tuple[Tile, Tile], tuple[int, int]] = {}
    for i, bs in boxes.items():
        for bi, b in enumerate(bs or []):
            find((i, bi))
            for p in b.points:
                point_at[p] = (i, bi)
    for (own, tgt), key in point_at.items():
        other = point_at.get((tgt, own))
        if other is not None:
            union(key, other)
    pairs, issues = ptg_pairs(ents)
    rep.issues += issues
    for i, j in pairs.items():
        union((i, 0), (j, 0))
    # 不认识接口的流体建筑：旁边有管道就报
    for i, bs in boxes.items():
        if bs is not None:
            continue
        e = ents[i]
        for t in e.tiles():
            for d in (N, E, S, W):
                j = occ.get(add(t, d))
                if j is not None and j != i and ents[j].name in (PIPE, PTG):
                    rep.issues.append(Issue(kind="fluid_unknown_adjacent", at=ents[j].tile,
                                            detail=f"管道贴着接口未知的 {e.name}"))
    comp: dict[tuple[int, int], dict[str, object]] = defaultdict(lambda: {"fluids": set(), "size": 0, "tiles": [],
                                                                          "machines": defaultdict(int)})
    bbox: dict[tuple[int, int], list[int]] = {}
    for i, bs in boxes.items():
        for bi, b in enumerate(bs or []):
            r = find((i, bi))
            c = comp[r]
            bb = bbox.setdefault(r, [10 ** 9, 10 ** 9, -10 ** 9, -10 ** 9])
            for t in ents[i].tiles():       # 机器整个本体都算进去（偏保守）
                bb[0], bb[1], bb[2], bb[3] = min(bb[0], t[0]), min(bb[1], t[1]), max(bb[2], t[0]), max(bb[3], t[1])
            c["size"] = int(c["size"]) + 1  # type: ignore[call-overload]
            if b.fluid:
                c["fluids"].add(b.fluid)  # type: ignore[union-attr]
            if len(c["tiles"]) < 3:  # type: ignore[arg-type]
                c["tiles"].append(ents[i].tile)  # type: ignore[union-attr]
            if ents[i].name not in (PIPE, PTG):
                c["machines"][ents[i].name] += 1  # type: ignore[index]
    for root, c in comp.items():
        fl = sorted(c["fluids"])  # type: ignore[arg-type]
        bb = bbox[root]
        extent = max(bb[2] - bb[0], bb[3] - bb[1]) + 1
        rep.networks.append({"fluids": fl, "size": c["size"], "tiles": c["tiles"],
                             "machines": dict(c["machines"]), "extent": extent})  # type: ignore[call-overload]
        if extent > EXTENT_MAX:
            rep.issues.append(Issue(kind="fluid_extent", at=(bb[0], bb[1]),  # type: ignore[arg-type]
                                    detail=f"一段管网外包框长边 {extent} 格，超过 {EXTENT_MAX}，机器会拿不到流体（要加泵）"))
        if len(fl) > 1:
            rep.issues.append(Issue(kind="fluid_mixed", at=c["tiles"][0], detail=f"一张网里混了 {fl}"))  # type: ignore[index]
    if fed:
        for i, bs in boxes.items():
            for bi, b in enumerate(bs or []):
                if b.kind == "in" and comp[find((i, bi))]["size"] == 1:
                    rep.issues.append(Issue(kind="fluid_unfed", at=ents[i].tile,
                                            detail=f"{ents[i].name}（{ents[i].recipe}）的 {b.fluid} 输入没接管子"))
    return rep


_SA_FLUID_MACHINES = frozenset({
    "foundry", "electromagnetic-plant", "biochamber", "cryogenic-plant",
    "big-mining-drill", "fusion-reactor", "fusion-generator",
})


def fluid_tiles(ents: list[Entity], fluid: str | None) -> tuple[set[Tile], set[Tile]]:
    """(同一种流体的管子/泵格, 其他所有流体建筑格)。fluid 为 None 时全算“其他”。
    机器（炼油厂、化工厂及全部 SA 流体机器）按“其他”算：新管子不贴机器走，只有模板内部的短管接机器口。"""
    own: set[Tile] = set()
    foreign: set[Tile] = set()
    for e in ents:
        if e.name not in FLUID_ENTITIES and e.name not in _SA_FLUID_MACHINES:
            continue
        if e.name in ("electric-mining-drill", "big-mining-drill") and not e.fluid_in:
            continue
        f = role_fluid(e)
        if e.name == "pumpjack":
            f = f or "crude-oil"
        elif e.name == "offshore-pump":
            f = f or "water"
        (own if fluid is not None and f == fluid else foreign).update(e.tiles())
    return own, foreign


def neighbours(tiles: set[Tile]) -> set[Tile]:
    return {(t[0] + dx, t[1] + dy) for t in tiles for dx, dy in DIRV.values()}
