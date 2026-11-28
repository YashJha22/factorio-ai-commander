"""Space Age 四大核心特种产线模板 + Aquilo 防冻热管叠加器 + SA 流体网络校验器。

全部流体口偏移均在 Factorio 2.1.24 Space Age 实机原型（prototypes.entity[*].fluidbox_prototypes）核对：
- `foundry`（5×5，朝北 N）：
  - 2× 输入口 S(8)：(-1, 2)→(mx+1, my+5)、(1, 2)→(mx+3, my+5)
  - 2× 输出口 N(0)：(-1, -2)→(mx+1, my-1)、(1, -2)→(mx+3, my-1)
- `electromagnetic-plant`（4×4，朝北 N，全部为 input-output 贯通口）：
  - 输入 0 W(12)：(-1.5, 0.5)→(mx-1, my+2)
  - 输入 1 E(4)：(1.5, -0.5)→(mx+4, my+1)
  - 输出 0 S(8)：(0.5, 1.5)→(mx+2, my+4)
  - 输出 1 N(0)：(-0.5, -1.5)→(mx+1, my-1)
- `biochamber`（3×3，朝北 N；模板内朝南 S 放置，与化工厂对称）：
  - 朝北时 2× 输入口 N(0)：(-1, -1)、(1, -1)；2× 输出口 S(8)：(1, 1)、(-1, 1)
  - 朝南时输入口在南侧 (mx+2, my+3)、(mx, my+3)；输出口在北侧 (mx, my-1)、(mx+2, my-1)
  - 燃烧营养物（fuel_categories=["nutrients"]）→ 内置独立营养物燃料带 + 腐败物优先清理臂（spoil_priority="spoiled-first", filter="spoilage"）
- `cryogenic-plant`（5×5，朝北 N，8 插件槽）：
  - 3× 输入口 S(8)：(-2, 2)→(mx, my+5)、(0, 2)→(mx+2, my+5)、(2, 2)→(mx+4, my+5)
  - 3× 输出口 N(0)：(-2, -2)→(mx, my-1)、(0, -2)→(mx+2, my-1)、(2, -2)→(mx+4, my-1)
  - 支持最多 6 种固体输入（如 quantum-processor）+ 3 流体输入 + 3 流体输出（含冷/热氟酮回路）
"""

from __future__ import annotations

import math
from collections import defaultdict, deque
from typing import Any

from pydantic import BaseModel, Field

from server.rules.gamedata import BEACON, GameData, bundled
from server.geometry.templates.base import (
    DIRV,
    E,
    N,
    OPPOSITE,
    S,
    W,
    Entity,
    Issue,
    Layout,
    Port,
    Tile,
    add,
)
from server.geometry.templates.fluids import (
    FLUID_ENTITIES,
    PIPE,
    PTG,
    PTG_REACH,
    Box,
    FluidReport,
    _float_points,
    fluid_boxes,
    fluid_role,
    ptg_pairs,
)

FOUNDRY = "foundry"
EMP = "electromagnetic-plant"
BIOCHAMBER = "biochamber"
CRYO = "cryogenic-plant"
HEAT_PIPE = "heat-pipe"
HEATING_TOWER = "heating-tower"

# Factorio 2.1.24 实测全实体防冻耗热功率（kW；>0 表示在 Aquilo 会结冰，必须贴热管）
HEATING_KW: dict[str, float] = {
    "transport-belt": 10.0,
    "fast-transport-belt": 10.0,
    "express-transport-belt": 10.0,
    "turbo-transport-belt": 10.0,
    "underground-belt": 50.0,
    "fast-underground-belt": 50.0,
    "express-underground-belt": 50.0,
    "turbo-underground-belt": 200.0,
    "splitter": 40.0,
    "fast-splitter": 40.0,
    "express-splitter": 40.0,
    "turbo-splitter": 40.0,
    "inserter": 30.0,
    "fast-inserter": 30.0,
    "long-handed-inserter": 30.0,
    "burner-inserter": 30.0,
    "bulk-inserter": 50.0,
    "stack-inserter": 50.0,
    "pipe": 1.0,
    "pipe-to-ground": 150.0,
    "pump": 30.0,
    "storage-tank": 100.0,
    "assembling-machine-1": 100.0,
    "assembling-machine-2": 100.0,
    "assembling-machine-3": 100.0,
    "chemical-plant": 100.0,
    "oil-refinery": 100.0,
    "centrifuge": 100.0,
    "foundry": 300.0,
    "electromagnetic-plant": 100.0,
    "biochamber": 100.0,
    "cryogenic-plant": 100.0,
    "recycler": 100.0,
    "agricultural-tower": 100.0,
    "electric-mining-drill": 100.0,
    "big-mining-drill": 200.0,
    "pumpjack": 50.0,
    "steam-engine": 50.0,
    "steam-turbine": 50.0,
    "radar": 300.0,
    "roboport": 300.0,
    "beacon": 400.0,
    "gun-turret": 50.0,
    "laser-turret": 50.0,
    "rocket-turret": 50.0,
    "railgun-turret": 50.0,
    "artillery-turret": 200.0,
}

# 2.1.24 实测 SA 流体机器朝北（N=0）时的流体口定义：(rel_x, rel_y, outward_dir)
FOUNDRY_IN: list[tuple[float, float, int]] = [(-1.0, 2.0, S), (1.0, 2.0, S)]
FOUNDRY_OUT: list[tuple[float, float, int]] = [(-1.0, -2.0, N), (1.0, -2.0, N)]

EMP_IN: list[tuple[float, float, int]] = [(-1.5, 0.5, W), (1.5, -0.5, E)]
EMP_OUT: list[tuple[float, float, int]] = [(0.5, 1.5, S), (-0.5, -1.5, N)]

BIO_IN: list[tuple[float, float, int]] = [(-1.0, -1.0, N), (1.0, -1.0, N)]
BIO_OUT: list[tuple[float, float, int]] = [(1.0, 1.0, S), (-1.0, 1.0, S)]

CRYO_IN: list[tuple[float, float, int]] = [(-2.0, 2.0, S), (0.0, 2.0, S), (2.0, 2.0, S)]
CRYO_OUT: list[tuple[float, float, int]] = [(-2.0, -2.0, N), (0.0, -2.0, N), (2.0, -2.0, N)]

BIG_DRILL_FLUID: list[tuple[float, float, int]] = [
    (-2.0, -1.0, W),
    (2.0, -1.0, E),
    (1.0, 2.0, S),
    (-1.0, 2.0, S),
]

FUSION_REACTOR_IN: list[tuple[float, float, int]] = [
    (-2.5, -1.5, W),
    (-2.5, 1.5, W),
    (2.5, -1.5, E),
    (2.5, 1.5, E),
]
FUSION_REACTOR_OUT: list[tuple[float, float, int]] = [
    (-1.5, 2.5, S),
    (1.5, 2.5, S),
    (-1.5, -2.5, N),
    (1.5, -2.5, N),
]
FUSION_GEN_IN: list[tuple[float, float, int]] = [
    (-1.0, 2.0, S),
    (1.0, 2.0, S),
    (0.0, -2.0, N),
    (-1.0, 0.0, W),
    (1.0, 0.0, E),
    (-1.0, -1.0, W),
    (1.0, -1.0, E),
]
FUSION_GEN_OUT: list[tuple[float, float, int]] = [(-1.0, -2.0, N), (1.0, -2.0, N)]

SA_FLUID_ENTITIES = FLUID_ENTITIES | {
    FOUNDRY,
    EMP,
    BIOCHAMBER,
    CRYO,
    "big-mining-drill",
    "fusion-reactor",
    "fusion-generator",
}


class SAMachineError(ValueError):
    pass


# ---------------------------------------------------------------------------
# SA 流体盒与离线流体检查（精确覆盖全部 Space Age 流体建筑 + 原版流体建筑）
# ---------------------------------------------------------------------------


def sa_fluid_boxes(e: Entity, data: GameData) -> list[Box] | None:
    """支持全部 Space Age 特种机器的流体盒子查询（其余委托 fluids.fluid_boxes）。"""
    if e.name == "chemical-plant" and e.recipe in ("acid-neutralisation", "acid-neutralization") and e.recipe not in data.recipes:
        from server.geometry.templates.fluids import CHEM_IN, CHEM_OUT, _machine_points

        return [
            Box(fluid="sulfuric-acid", kind="in", points=_machine_points(e, CHEM_IN)),
            Box(fluid="steam", kind="out", points=_machine_points(e, CHEM_OUT)),
        ]
    if e.name in FLUID_ENTITIES:
        return fluid_boxes(e, data)
    if e.name == "big-mining-drill":
        if not e.fluid_in:
            return []
        return [Box(fluid=e.fluid_in, kind="in", points=_float_points(e, BIG_DRILL_FLUID))]
    if e.name == "fusion-reactor":
        return [
            Box(fluid="fluoroketone-cold", kind="in", points=_float_points(e, FUSION_REACTOR_IN)),
            Box(fluid="fusion-plasma", kind="out", points=_float_points(e, FUSION_REACTOR_OUT)),
        ]
    if e.name == "fusion-generator":
        return [
            Box(fluid="fusion-plasma", kind="in", points=_float_points(e, FUSION_GEN_IN)),
            Box(fluid="fluoroketone-hot", kind="out", points=_float_points(e, FUSION_GEN_OUT)),
        ]
    port_table: dict[str, tuple[list[tuple[float, float, int]], list[tuple[float, float, int]]]] = {
        FOUNDRY: (FOUNDRY_IN, FOUNDRY_OUT),
        EMP: (EMP_IN, EMP_OUT),
        BIOCHAMBER: (BIO_IN, BIO_OUT),
        CRYO: (CRYO_IN, CRYO_OUT),
    }
    if e.name in port_table:
        if not e.recipe or e.recipe not in data.recipes:
            return []
        r = data.recipes[e.recipe]
        in_ports, out_ports = port_table[e.name]
        fl_in = [a.name for a in r.ingredients if a.type == "fluid"]
        fl_out = [a.name for a in r.products if a.type == "fluid"]
        boxes: list[Box] = []
        for idx, fl in enumerate(fl_in):
            if idx < len(in_ports):
                boxes.append(Box(fluid=fl, kind="in", points=_float_points(e, [in_ports[idx]])))
        for idx, fl in enumerate(fl_out):
            if idx < len(out_ports):
                boxes.append(Box(fluid=fl, kind="out", points=_float_points(e, [out_ports[idx]])))
        return boxes
    return []


def check_sa_fluids(ents: list[Entity], data: GameData, fed: bool = True) -> FluidReport:
    """SA 增强版流体网络校验：识别铸造厂/电磁厂/生物室/低温厂/大型采矿机/聚变反应堆与发电机端口。"""
    rep = FluidReport()
    occ: dict[Tile, int] = {}
    for i, e in enumerate(ents):
        if e.name in SA_FLUID_ENTITIES:
            for t in e.tiles():
                occ.setdefault(t, i)
    boxes: dict[int, list[Box] | None] = {
        i: sa_fluid_boxes(e, data) for i, e in enumerate(ents) if e.name in SA_FLUID_ENTITIES
    }
    parent: dict[tuple[int, int], tuple[int, int]] = {}

    def find(k: tuple[int, int]) -> tuple[int, int]:
        parent.setdefault(k, k)
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    def union(a: tuple[int, int], b: tuple[int, int]) -> None:
        parent[find(a)] = find(b)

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
    for i, bs in boxes.items():
        if bs is not None:
            continue
        e = ents[i]
        for t in e.tiles():
            for d in (N, E, S, W):
                j = occ.get(add(t, d))
                if j is not None and j != i and ents[j].name in (PIPE, PTG):
                    rep.issues.append(
                        Issue(kind="fluid_unknown_adjacent", at=ents[j].tile, detail=f"管道贴着接口未知的 {e.name}")
                    )
    comp: dict[tuple[int, int], dict[str, Any]] = defaultdict(
        lambda: {"fluids": set(), "size": 0, "tiles": [], "machines": defaultdict(int)}
    )
    bbox: dict[tuple[int, int], list[int]] = {}
    for i, bs in boxes.items():
        for bi, b in enumerate(bs or []):
            r = find((i, bi))
            c = comp[r]
            bb = bbox.setdefault(r, [10**9, 10**9, -(10**9), -(10**9)])
            for t in ents[i].tiles():
                bb[0], bb[1] = min(bb[0], t[0]), min(bb[1], t[1])
                bb[2], bb[3] = max(bb[2], t[0]), max(bb[3], t[1])
            c["size"] += 1
            if b.fluid:
                c["fluids"].add(b.fluid)
            if len(c["tiles"]) < 3:
                c["tiles"].append(ents[i].tile)
            if ents[i].name not in (PIPE, PTG):
                c["machines"][ents[i].name] += 1
    for root, c in comp.items():
        fl = sorted(c["fluids"])
        bb = bbox[root]
        extent = max(bb[2] - bb[0], bb[3] - bb[1]) + 1
        rep.networks.append(
            {"fluids": fl, "size": c["size"], "tiles": c["tiles"], "machines": dict(c["machines"]), "extent": extent}
        )
        if extent > 300:
            rep.issues.append(Issue(kind="fluid_extent", at=(bb[0], bb[1]), detail=f"管网外包框 {extent} > 300"))
        if len(fl) > 1:
            rep.issues.append(Issue(kind="fluid_mixed", at=c["tiles"][0], detail=f"一张网里混了 {fl}"))
    if fed:
        for i, bs in boxes.items():
            for bi, b in enumerate(bs or []):
                if b.kind == "in" and comp[find((i, bi))]["size"] == 1:
                    rep.issues.append(
                        Issue(
                            kind="fluid_unfed",
                            at=ents[i].tile,
                            detail=f"{ents[i].name}({ents[i].recipe}) 的 {b.fluid} 输入没接管子",
                        )
                    )
    return rep


# ---------------------------------------------------------------------------
# 通用辅助：配方解析、实测电杆补全、南侧流体总管、Aquilo 热管叠加
# ---------------------------------------------------------------------------


def _recipe_io(
    recipe: str, data: GameData
) -> tuple[list[tuple[str, float]], list[tuple[str, float]], list[tuple[str, float]], list[tuple[str, float]], float]:
    r = data.recipes.get(recipe)
    if r is None:
        raise SAMachineError(f"没有配方 {recipe}")
    so_in = [(a.name, a.amount) for a in r.ingredients if a.type == "item"]
    fl_in = [(a.name, a.amount) for a in r.ingredients if a.type == "fluid"]
    so_out = [(a.name, a.amount) for a in r.products if a.type == "item"]
    fl_out = [(a.name, a.amount) for a in r.products if a.type == "fluid"]
    return so_in, fl_in, so_out, fl_out, r.time


def _check_machine_recipe(machine_name: str, recipe_name: str, data: GameData) -> None:
    """校验配方类别与目标机器兼容（防止如 quantum-processor 误配进低温厂在实机报 status=no_recipe）。"""
    r = data.recipes.get(recipe_name)
    m = data.machine_of(machine_name)
    if r is None or m is None or not r.categories or not m.categories:
        return
    if not (set(r.categories) & set(m.categories)):
        raise SAMachineError(
            f"{machine_name} 不支持配方 {recipe_name}（配方类别 {r.categories}，机器类别 {sorted(m.categories)}）"
        )


def _place_two_lane_entry(
    lay: Layout,
    data: GameData,
    belt: str,
    solids: list[tuple[str, float]],
    x_mid: int,
    y_target: int,
    craft_s: float,
    port_prefix: str,
) -> None:
    """在 y=0 放置 1 或 2 种固体输入口并在 y=1 侧挤合流，再直下到 y_target。"""
    if not solids:
        return
    if len(solids) == 1:
        lay.belt_line(data, belt, [(x_mid, y) for y in range(0, y_target)], S, role="in")
        item, amt = solids[0]
        lay.ports.append(Port(kind="in", name=port_prefix, items=[item], x=x_mid, y=0, d=S, rate=craft_s * amt))
    else:
        lay.place(data, belt, x_mid - 1, 0, S, role="in")
        lay.place(data, belt, x_mid - 1, 1, E, role="in")
        lay.place(data, belt, x_mid + 1, 0, S, role="in")
        lay.place(data, belt, x_mid + 1, 1, W, role="in")
        lay.belt_line(data, belt, [(x_mid, y) for y in range(1, y_target)], S, role="in")
        for (item, amt), px, sfx in ((solids[0], x_mid - 1, "a"), (solids[1], x_mid + 1, "b")):
            lay.ports.append(
                Port(kind="in", name=f"{port_prefix}_{sfx}", items=[item], x=px, y=0, d=S, rate=craft_s * amt)
            )


def _place_north_out_belt(
    lay: Layout,
    data: GameData,
    belt: str,
    ug: str,
    out_x_end: int,
    y_out_belt: int,
    *,
    aq_gate: bool,
) -> None:
    """布置北侧横向输出带（西行至 x=0 再向北出总线）。Aquilo 防冻模式下在 (2, y_out_belt) 留 1 格地下带通道供热管穿入西北区。"""
    if aq_gate and out_x_end >= 3:
        if out_x_end >= 4:
            lay.belt_line(data, belt, [(x, y_out_belt) for x in range(out_x_end, 3, -1)], W, role="out")
        lay.place(data, ug, 3, y_out_belt, W, ug="input", role="out")
        lay.place(data, ug, 1, y_out_belt, W, ug="output", role="out")
    else:
        lay.belt_line(data, belt, [(x, y_out_belt) for x in range(out_x_end, 0, -1)], W, role="out")
    lay.belt_line(data, belt, [(0, y) for y in range(y_out_belt, -1, -1)], N, role="out")


def _route_south_headers(
    lay: Layout,
    data: GameData,
    order: list[str],
    conns: dict[str, list[tuple[int, int]]],
    h0: int,
    x_end: int,
    rates: dict[str, float],
    out_fluids: set[str],
    *,
    aquilo_heat: bool = False,
) -> int:
    """将所有 (x, y_drop) 管口用地下管道接到南侧水平总管（行 h0, h0+step, ...）并在东沿统一落出外部口。"""
    if not order:
        return h0
    step = 2
    if aquilo_heat and len(order) >= 2:
        min_drop = min((y for f in order for _, y in conns[f]), default=h0 - 1)
        if (h0 + 3 * (len(order) - 1) - 1) - min_drop <= PTG_REACH:
            step = 3
    row = {f: h0 + step * i for i, f in enumerate(order)}
    for f in order:
        h = row[f]
        role = fluid_role(f)
        for x, y_drop in conns[f]:
            if y_drop == h - 1:
                lay.place(data, PIPE, x, y_drop, role=role)
            else:
                if (h - 1) - y_drop > PTG_REACH:
                    raise SAMachineError(f"{f} 管口 ({x},{y_drop}) 到总管 y={h} 距离超过地下管道 {PTG_REACH} 格")
                lay.place(data, PTG, x, y_drop, N, role=role)
                lay.place(data, PTG, x, h - 1, S, role=role)
    y_bot = h0 + step * (len(order) - 1) + 1
    max_x_conn = max((x for f in order for x, _ in conns[f]), default=x_end)
    x_start = max(x_end, max_x_conn)
    col = {f: x_start + 2 * (len(order) - 1 - i) for i, f in enumerate(order)}
    for f in order:
        xs = [x for x, _ in conns[f]]
        if not xs:
            continue
        role = fluid_role(f)
        for x in range(min(xs), col[f] + 1):
            lay.place(data, PIPE, x, row[f], role=role)
        for y in range(row[f] + 1, y_bot + 1):
            lay.place(data, PIPE, col[f], y, role=role)
        is_out = f in out_fluids
        lay.ports.append(
            Port(
                kind="out" if is_out else "in",
                name=f,
                items=[f],
                x=col[f],
                y=y_bot,
                d=S if is_out else N,
                external=True,
                rate=rates.get(f, 0.0),
            )
        )
    return y_bot


def ensure_connected_power(lay: Layout, data: GameData, pole: str) -> None:
    """自动补齐未供电实体和断开的电网分量（零碰撞，保证 check_power(lay, data).ok）。"""
    from server.geometry.templates.base import check_power

    pspec = data.poles[pole]
    pw, ph = pspec.size
    sd = pspec.supply_distance
    wire = pspec.wire_distance
    keep_north_y0 = any(not p.external and p.y == 0 for p in lay.ports)

    def can_put(px: int, py: int, occ: dict[Tile, int]) -> bool:
        if keep_north_y0 and py < 0:
            return False
        return all((px + dx, py + dy) not in occ for dx in range(pw) for dy in range(ph))

    def covers_box(px: int, py: int, e: Entity) -> bool:
        cx, cy = px + pw / 2.0, py + ph / 2.0
        return max(e.x, cx - sd) < min(e.x + e.w, cx + sd) and max(e.y, cy - sd) < min(e.y + e.h, cy + sd)

    # 1) 覆盖所有未供电实体
    for _ in range(120):
        rep = check_power(lay, data)
        if not rep.unpowered:
            break
        occ = lay.occupancy()
        unpow_set = set(rep.unpowered)
        targets = [e for e in lay.entities if e.tile in unpow_set and data.is_electric(e.name)]
        if not targets:
            break
        t0 = targets[0]
        existing = [e.center() for e in lay.entities if e.name in data.poles]
        best: tuple[int, float, int, int] | None = None
        r_srch = int(math.ceil(sd)) + 2
        for dy in range(-r_srch, t0.h + r_srch + 1):
            for dx in range(-r_srch, t0.w + r_srch + 1):
                px, py = t0.x + dx, t0.y + dy
                if not can_put(px, py, occ) or not covers_box(px, py, t0):
                    continue
                cov = sum(1 for u in targets if covers_box(px, py, u))
                pc = (px + pw / 2.0, py + ph / 2.0)
                d_near = min((math.hypot(pc[0] - q[0], pc[1] - q[1]) for q in existing), default=0.0)
                # 尽量贴近已有杆子且在导线长度内
                in_wire = 0 if (not existing or d_near <= wire - 0.1) else 1
                score = (in_wire, -cov, round(d_near, 3), py, px)
                if best is None or score < best:
                    best = score
        if best is None:
            break
        _, _, _, py, px = best
        lay.place(data, pole, px, py, N, role="power")

    # 2) 将多个电网分量桥接成单张网
    for _ in range(80):
        rep = check_power(lay, data)
        if rep.components <= 1:
            break
        poles = [e for e in lay.entities if e.name in data.poles]
        parent = list(range(len(poles)))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for i in range(len(poles)):
            ci = poles[i].center()
            for j in range(i + 1, len(poles)):
                cj = poles[j].center()
                r = min(data.poles[poles[i].name].wire_distance, data.poles[poles[j].name].wire_distance)
                if (ci[0] - cj[0]) ** 2 + (ci[1] - cj[1]) ** 2 <= r * r + 1e-9:
                    parent[find(i)] = find(j)
        groups: dict[int, list[int]] = defaultdict(list)
        for i in range(len(poles)):
            groups[find(i)].append(i)
        if len(groups) <= 1:
            break
        # 找最近的一对跨分量电杆
        glist = list(groups.values())
        a_idx, b_idx = min(
            ((i, j) for gi in range(len(glist)) for gj in range(gi + 1, len(glist)) for i in glist[gi] for j in glist[gj]),
            key=lambda ij: math.dist(poles[ij[0]].center(), poles[ij[1]].center()),
        )
        ca, cb = poles[a_idx].center(), poles[b_idx].center()
        dist = math.dist(ca, cb)
        step_r = min(wire, data.poles[poles[a_idx].name].wire_distance) - 0.6
        frac = min(0.5, step_r / max(dist, 1e-6))
        tx = int(round(ca[0] + (cb[0] - ca[0]) * frac - pw / 2.0))
        ty = int(round(ca[1] + (cb[1] - ca[1]) * frac - ph / 2.0))
        occ = lay.occupancy()
        placed = False
        for rad in range(0, 6):
            cands = sorted(
                ((math.dist((tx + dx + pw / 2.0, ty + dy + ph / 2.0), cb), tx + dx, ty + dy)
                 for dx in range(-rad, rad + 1) for dy in range(-rad, rad + 1)),
                key=lambda item: item[0],
            )
            for _, px, py in cands:
                if not can_put(px, py, occ):
                    continue
                pc = (px + pw / 2.0, py + ph / 2.0)
                if math.dist(pc, ca) <= min(wire, data.poles[poles[a_idx].name].wire_distance) - 1e-6:
                    lay.place(data, pole, px, py, N, role="power")
                    placed = True
                    break
            if placed:
                break
        if not placed:
            break


def entity_heating_kw(name: str, data: GameData) -> float:
    """返回实体在 Aquilo 的防冻耗热功率（kW）；0 表示免疫结冰。"""
    m = data.machine_of(name)
    if m is not None and m.heating_energy_w > 0:
        return m.heating_energy_w / 1000.0
    ins = data.inserter_of(name)
    if ins is not None and ins.heating_energy_w > 0:
        return ins.heating_energy_w / 1000.0
    t = data.sa_turrets.get(name)
    if t is not None and t.heating_energy_w > 0:
        return t.heating_energy_w / 1000.0
    return HEATING_KW.get(name, 0.0)


def add_heat_pipes(
    layout: Layout,
    data: GameData | None = None,
    *,
    attach_tower: bool = False,
) -> Layout:
    """Aquilo 防冻叠加器：在现有布局空位铺设一张连通的 `heat-pipe` 网络，
    使每一台 `heating_energy_w > 0` 的建筑都至少有一格四邻接热管（零碰撞、不改原实体）。
    """
    data = data or bundled()
    out = layout.model_copy(deep=True)
    if not out.entities:
        return out

    # 保留所有输入/输出端口外侧格（防止热管挡住传送带口或外部流体管口）
    port_keep: set[Tile] = set()
    for p in out.ports:
        o = p.outside()
        port_keep.add(o)
        if p.external:
            step_d = p.d if p.kind == "out" else OPPOSITE[p.d]
            port_keep.add(add(o, step_d))
    occ: set[Tile] = set(out.occupancy().keys()) | port_keep
    x0, y0, x1, y1 = out.bbox()
    # 若存在 y=0 北向总线端口，严禁在 y<0 放置热管或加热塔，避免 normalize() 把端口整体南移脱离总线沿
    has_north_bus_port = any(not p.external and p.y == 0 for p in out.ports)
    # 留出 3 格外框边距，确保即使端口外留 2 格也不切断外围热管联通环
    bx0, by0, bx1, by1 = x0 - 3, (0 if has_north_bus_port else y0 - 3), x1 + 3, y1 + 3

    def in_bounds(t: Tile) -> bool:
        return bx0 <= t[0] < bx1 and by0 <= t[1] < by1

    # 外围四连通可达空位集合（从外框边缘出发 BFS）：优先在这里放热管，数学保证可连成单张连通热网
    # 有北向总线端口时不从北边 y=0 起搜，防止被端口夹死的北侧孤立口袋误判为外围可达导致热网分裂
    exterior_free: set[Tile] = set()
    q_ext: deque[Tile] = deque()
    seed_ys = (by1 - 1,) if has_north_bus_port else (by0, by1 - 1)
    for x in range(bx0, bx1):
        for y in seed_ys:
            if (x, y) not in occ:
                exterior_free.add((x, y))
                q_ext.append((x, y))
    for y in range(by0, by1):
        for x in (bx0, bx1 - 1):
            if (x, y) not in occ and (x, y) not in exterior_free:
                exterior_free.add((x, y))
                q_ext.append((x, y))
    while q_ext:
        cur = q_ext.popleft()
        for d in (N, E, S, W):
            nb = add(cur, d)
            if in_bounds(nb) and nb not in occ and nb not in exterior_free:
                exterior_free.add(nb)
                q_ext.append(nb)

    existing_heat: set[Tile] = {
        t for e in out.entities if e.name in (HEAT_PIPE, HEATING_TOWER, "nuclear-reactor") for t in e.tiles()
    }
    # 既有热源（加热塔/反应堆/热管）可达的空位也视为可连通区域
    heat_reach: set[Tile] = set(exterior_free)
    q_hr: deque[Tile] = deque()
    for ht in existing_heat:
        for d in (N, E, S, W):
            nb = add(ht, d)
            if in_bounds(nb) and nb not in occ and nb not in heat_reach:
                heat_reach.add(nb)
                q_hr.append(nb)
    while q_hr:
        cur = q_hr.popleft()
        for d in (N, E, S, W):
            nb = add(cur, d)
            if in_bounds(nb) and nb not in occ and nb not in heat_reach:
                heat_reach.add(nb)
                q_hr.append(nb)

    # Factorio 2.1 Aquilo 实测：每节热管温暖自身周围 3×3 范围（含斜角共 8 邻格）
    def warm_halo(e: Entity) -> set[Tile]:
        return {(tx + dx, ty + dy) for tx, ty in e.tiles() for dx in (-1, 0, 1) for dy in (-1, 0, 1)}

    freezing: list[tuple[int, set[Tile]]] = []
    total_heat_kw = 0.0
    for idx, e in enumerate(out.entities):
        hkw = entity_heating_kw(e.name, data)
        if hkw > 0:
            total_heat_kw += hkw
            adj = warm_halo(e)
            if not (adj & existing_heat):
                freezing.append((idx, adj))

    placed_heat: set[Tile] = set(existing_heat)
    new_pipes: set[Tile] = set()
    uncovered = list(freezing)

    # 1) 贪心覆盖所有会结冰的实体：强烈优先选外围连通空位（heat_reach）且尽量不向北突破 y0 或向外扩框
    while uncovered:
        cand_cov: dict[Tile, int] = defaultdict(int)
        for _, adj in uncovered:
            for t in adj:
                if t not in occ and t not in placed_heat and in_bounds(t):
                    cand_cov[t] += 1
        if not cand_cov:
            break
        best_t = max(
            cand_cov,
            key=lambda t: (
                1 if t in heat_reach else 0,
                1 if t[1] >= y0 else 0,
                cand_cov[t],
                1 if (x0 <= t[0] < x1 and y0 <= t[1] < y1) else 0,
                1 if any(add(t, d) in placed_heat for d in (N, E, S, W)) else 0,
                -t[1],
                -t[0],
            ),
        )
        placed_heat.add(best_t)
        new_pipes.add(best_t)
        uncovered = [(idx, adj) for idx, adj in uncovered if best_t not in adj]

    # 2) 用 BFS 将全部热管连成单张四连通热网（先在紧凑外框内寻路避免无谓向 y<y0 扩框，不通再放宽到全边界）
    def heat_components() -> list[set[Tile]]:
        rem = set(placed_heat)
        comps: list[set[Tile]] = []
        while rem:
            s = next(iter(rem))
            comp_s: set[Tile] = {s}
            q: deque[Tile] = deque([s])
            rem.remove(s)
            while q:
                cur = q.popleft()
                for d in (N, E, S, W):
                    nb = add(cur, d)
                    if nb in rem:
                        rem.remove(nb)
                        comp_s.add(nb)
                        q.append(nb)
            comps.append(comp_s)
        return comps

    s_y0 = 0 if has_north_bus_port else y0
    search_boxes = [
        (x0 - 1, s_y0, x1 + 1, y1 + 1),
        (x0 - 2, s_y0, x1 + 2, y1 + 2),
        (bx0, by0, bx1, by1),
    ]
    if has_north_bus_port:
        # 仅当非 Aquilo 布局在北沿存在物理封死口袋、y>=0 范围内确实无法桥接时才作为末级兜底
        search_boxes.append((bx0, y0 - 3, bx1, by1))

    while True:
        comps = heat_components()
        if len(comps) <= 1:
            break
        # 优先把位于外围可达区（heat_reach）内的最大分量作为主干，避免困在死格里的孤立分量提前中断桥接
        comps.sort(key=lambda c: (1 if (c & heat_reach) else 0, len(c)), reverse=True)
        bridged = False
        for sx0, sy0, sx1, sy1 in search_boxes:
            for ci, main_c in enumerate(comps):
                targets_c = set().union(*(comps[j] for j in range(len(comps)) if j != ci))
                prev: dict[Tile, Tile | None] = {}
                q = deque()
                for t in main_c:
                    prev[t] = None
                    q.append(t)
                hit: Tile | None = None
                while q and hit is None:
                    cur = q.popleft()
                    for d in (N, E, S, W):
                        nb = add(cur, d)
                        if nb in prev or not (sx0 <= nb[0] < sx1 and sy0 <= nb[1] < sy1):
                            continue
                        if nb in targets_c:
                            prev[nb] = cur
                            hit = nb
                            break
                        if nb not in occ:
                            prev[nb] = cur
                            q.append(nb)
                if hit is not None:
                    cur = prev[hit]
                    while cur is not None and cur not in main_c:
                        placed_heat.add(cur)
                        new_pipes.add(cur)
                        cur = prev[cur]
                    bridged = True
                    break
            if bridged:
                break
        if not bridged:
            break

    for t in sorted(new_pipes):
        out.place(data, HEAT_PIPE, t[0], t[1], N, role="heat")

    if attach_tower and placed_heat:
        # 在热网外围挑一处不冲突的 3×3 空位贴放加热塔（与现有热管四邻接）
        tower_placed = False
        occ_all = set(out.occupancy().keys()) | port_keep
        for anchor in sorted(placed_heat, key=lambda t: (-t[1], -t[0])):
            for ox, oy in ((1, -1), (1, 0), (1, -2), (-3, -1), (-3, 0), (-1, 1), (0, 1), (-2, 1), (-1, -3), (0, -3)):
                tx, ty = anchor[0] + ox, anchor[1] + oy
                if has_north_bus_port and ty < 0:
                    continue
                tower_tiles = {(tx + dx, ty + dy) for dx in range(3) for dy in range(3)}
                if not (tower_tiles & occ_all) and any(add(tt, d) in placed_heat for tt in tower_tiles for d in (N, E, S, W)):
                    out.place(data, HEATING_TOWER, tx, ty, N, role="heat")
                    placed_heat |= tower_tiles
                    tower_placed = True
                    break
            if tower_placed:
                break

    out.info["heat_pipes"] = len(new_pipes)
    out.info["heating_kw"] = round(total_heat_kw, 1)
    out.info["unheated"] = len(uncovered)
    out.info["heat_components"] = len(heat_components())
    return out


# ---------------------------------------------------------------------------
# 1. Foundry（铸造厂 5×5，朝北 N）
# ---------------------------------------------------------------------------


class FoundrySpec(BaseModel):
    recipe: str
    machines: int = Field(default=1, gt=0, le=32)
    rate: float = Field(default=1.0, gt=0)
    belt: str = "fast-transport-belt"
    inserter: str = "fast-inserter"
    long_inserter: str = "long-handed-inserter"
    pole: str = "medium-electric-pole"
    inserter_stack: int = 1
    modules: list[str] = Field(default_factory=list)
    beacons: bool = False
    beacon_modules: list[str] = Field(default_factory=list)
    aquilo_heat: bool = False


def build_foundry_row(spec: FoundrySpec, data: GameData | None = None) -> Layout:
    """5×5 铸造厂产线：支持 0~4 固体输入 + 0~2 流体输入（南口）+ 0~2 流体输出（北口回南总管）+ 0~1 固体输出。"""
    data = data or bundled()
    so_in, fl_in, so_out, fl_out, rtime = _recipe_io(spec.recipe, data)
    _check_machine_recipe(FOUNDRY, spec.recipe, data)
    if len(so_in) > 4:
        raise SAMachineError(f"{spec.recipe} 需要 {len(so_in)} 种固体输入，铸造厂模板最多 4 种")
    if len(fl_in) > 2 or len(fl_out) > 2:
        raise SAMachineError(f"{spec.recipe} 流体口超限（in={len(fl_in)}, out={len(fl_out)}，铸造厂最多 2 入 2 出）")

    lay = Layout(name=f"foundry:{spec.recipe}")
    belt = spec.belt
    ug = data.underground_for(belt)
    n = spec.machines
    aq = bool(spec.aquilo_heat)
    solids1, solids2 = so_in[:2], so_in[2:4]
    use_b = bool(spec.beacons and spec.beacon_modules and not solids2)

    # 动态步距与紧致坐标系：按实际流体输出口与固体通道数裁剪死列/死行
    pitch = 7 if (aq or len(fl_out) >= 2) else (6 if len(fl_out) == 1 else 5)
    if aq:
        mx0 = 4
        x_entry = 3 if so_out else 2
    elif len(solids1) == 2:
        x_entry = 2 if so_out else 1
        mx0 = (3 if fl_out else 2) if so_out else (2 if fl_out else 1)
    elif len(solids1) == 1:
        x_entry = 1 if so_out else 0
        mx0 = (2 if fl_out else 1) if so_out else (1 if fl_out else 0)
    else:
        x_entry = 0
        mx0 = (2 if fl_out else 1) if so_out else (1 if fl_out else 0)
    mxs = [mx0 + pitch * k for k in range(n)]
    last_mx = mxs[-1]

    # 动态北侧高度：仅在存在固体进/出带与北侧流体输出时分配对应行
    if not solids1 and not so_out:
        y_in_belt = y_out_belt = -1
        y_in_ins = y_out_ins = -1
        in_is_long = out_is_long = False
        my = (2 if aq else 1) if fl_out else (1 if aq else 0)
    elif not solids1 and so_out and not fl_out and not aq:
        y_in_belt = y_in_ins = -1
        y_out_belt, y_out_ins = 1, 2
        in_is_long, out_is_long = False, False
        my = 3
    elif solids1 and not so_out and not fl_out and not aq:
        y_out_belt = y_out_ins = -1
        y_in_belt = 1 if len(solids1) == 1 else 2
        y_in_ins = y_in_belt + 1
        in_is_long, out_is_long = False, False
        my = y_in_ins + 1
    elif len(solids1) == 1 and so_out and not aq:
        y_in_belt, y_out_belt = 1, 2
        y_in_ins = 3
        in_is_long = True
        if fl_out:
            y_out_ins, out_is_long, my = 4, True, 5
        else:
            y_out_ins, out_is_long, my = 3, False, 4
    elif len(solids1) == 2 and so_out and not fl_out and not aq:
        y_in_belt, y_out_belt = 2, 3
        y_in_ins, in_is_long = 4, True
        y_out_ins, out_is_long = 4, False
        my = 5
    else:
        y_in_belt, y_out_belt = 2, 3
        y_in_ins, in_is_long = 4, True
        y_out_ins, out_is_long = 5, True
        my = 6

    ef = data.effect(
        spec.modules or None,
        FOUNDRY,
        spec.recipe,
        beacon_modules=spec.beacon_modules if (spec.beacons and spec.beacon_modules) else None,
        beacons=1 if (spec.beacons and spec.beacon_modules) else 0,
    )
    m_obj = data.machine_of(FOUNDRY)
    spd = m_obj.speed if m_obj else 4.0
    crafts_per_m = spd * ef.speed_mult / rtime
    craft_s = min(spec.rate / max((so_out[0][1] if so_out else fl_out[0][1]) * ef.out_mult, 1e-9), n * crafts_per_m)

    # 1) 顶部固体带：仅按需布置输入带与输出带
    if so_out:
        out_x_end = last_mx + (3 if aq else 2)
        _place_north_out_belt(lay, data, belt, ug, out_x_end, y_out_belt, aq_gate=bool(aq and solids1 and x_entry >= 3))
        lay.ports.append(
            Port(kind="out", name="out", items=[so_out[0][0]], x=0, y=0, d=N, rate=craft_s * so_out[0][1] * ef.out_mult)
        )
    if solids1:
        _place_two_lane_entry(lay, data, belt, solids1, x_entry, y_in_belt, craft_s, "in")
        lay.belt_line(data, belt, [(x, y_in_belt) for x in range(x_entry, last_mx + 5)], E, role="in")

    y_drop = my + 5
    y_s2 = (my + 7) if aq else (my + 6)
    x_s2 = last_mx + (7 if (aq or len(fl_out) >= 2) else (5 if len(solids2) == 1 else 6))
    if solids2:
        if y_in_belt >= 0 and my >= 5:
            _place_two_lane_entry(lay, data, belt, solids2, x_s2, 4, craft_s, "in2")
            y_ug_out = min(my + 4, 9)
            lay.place(data, ug, x_s2, 4, S, ug="input", role="in")
            lay.place(data, ug, x_s2, y_ug_out, S, ug="output", role="in")
            lay.belt_line(data, belt, [(x_s2, y) for y in range(y_ug_out + 1, y_s2)], S, role="in")
        else:
            _place_two_lane_entry(lay, data, belt, solids2, x_s2, y_s2, craft_s, "in2")
        lay.belt_line(data, belt, [(x, y_s2) for x in range(x_s2, mxs[0] - 1, -1)], W, role="in")

    # 2) 铸造厂本体、机械臂、流体支管、可选插件塔
    conns: dict[str, list[tuple[int, int]]] = {f: [] for f, _ in fl_in}
    for f, _ in fl_out:
        conns.setdefault(f, [])
    rates: dict[str, float] = {f: craft_s * a for f, a in fl_in}
    for f, a in fl_out:
        rates[f] = craft_s * a * ef.out_mult

    need_south_pole = bool(aq or solids2 or use_b)
    for mx in mxs:
        lay.place(
            data,
            FOUNDRY,
            mx,
            my,
            N,
            recipe=spec.recipe,
            modules=list(spec.modules) if spec.modules else None,
            role="sa-foundry",
        )
        if solids1:
            ins_in = spec.long_inserter if in_is_long else spec.inserter
            lay.place(data, ins_in, mx, y_in_ins, N, role="in")
            lay.place(data, ins_in, mx + 4, y_in_ins, N, role="in")
        if so_out:
            ins_out = spec.long_inserter if out_is_long else spec.inserter
            lay.place(data, ins_out, mx + 2, y_out_ins, S, role="out")
        if solids2:
            ins_s2 = spec.long_inserter if aq else spec.inserter
            lay.place(data, ins_s2, mx, y_drop, S, role="in")
            lay.place(data, ins_s2, mx + 4, y_drop, S, role="in")
        if use_b:
            # 插件塔 3×3 放 (mx+1, my+6..my+8)，南侧流体输入口用 PTG 从 y_drop 钻到 my+9 跨过插件塔
            lay.place(data, BEACON, mx + 1, my + 6, N, modules=list(spec.beacon_modules), role="beacon")
        # 南侧流体输入口：(mx+1, y_drop) 与 (mx+3, y_drop)
        if len(fl_in) >= 1:
            conns[fl_in[0][0]].append((mx + 1, y_drop))
        if len(fl_in) >= 2:
            conns[fl_in[1][0]].append((mx + 3, y_drop))
        # 北侧流体输出口：fl_out[0] 在 (mx+1, my-1) 折西沿空列 mx-1 南下；Aquilo 下改用 PTG 留通 y=my+1..my+3 供热管绕行
        if len(fl_out) >= 1:
            r0 = fluid_role(fl_out[0][0])
            lay.place(data, PIPE, mx + 1, my - 1, role=r0)
            lay.place(data, PIPE, mx, my - 1, role=r0)
            if aq:
                lay.place(data, PIPE, mx - 1, my - 1, role=r0)
                lay.place(data, PTG, mx - 1, my, N, role=r0)
                lay.place(data, PTG, mx - 1, my + 4, S, role=r0)
            else:
                for y in range(my - 1, y_drop):
                    lay.place(data, PIPE, mx - 1, y, role=r0)
            conns[fl_out[0][0]].append((mx - 1, y_drop))
        if len(fl_out) >= 2:
            r1 = fluid_role(fl_out[1][0])
            lay.place(data, PIPE, mx + 3, my - 1, role=r1)
            lay.place(data, PIPE, mx + 4, my - 1, role=r1)
            if aq:
                lay.place(data, PIPE, mx + 5, my - 1, role=r1)
                lay.place(data, PTG, mx + 5, my, N, role=r1)
                lay.place(data, PTG, mx + 5, my + 4, S, role=r1)
            else:
                for y in range(my - 1, y_drop):
                    lay.place(data, PIPE, mx + 5, y, role=r1)
            conns[fl_out[1][0]].append((mx + 5, y_drop))
        # 电线杆：Aquilo 模式下放间隙列 (mx+5, my+2) 覆盖 y=4..5 机械臂与铸造厂，同时 y=my+1..my+3 可绕过电杆连通
        if aq:
            if (mx + 2, 1) not in lay.occupancy():
                lay.place(data, spec.pole, mx + 2, 1, N, role="power")
            if (mx + 5, my + 2) not in lay.occupancy():
                lay.place(data, spec.pole, mx + 5, my + 2, N, role="power")
            if (mx + 2, y_drop) not in lay.occupancy():
                lay.place(data, spec.pole, mx + 2, y_drop, N, role="power")
        else:
            occ_now = lay.occupancy()
            pole_cands = (
                ((mx + 1, 0), (mx + 2, 0), (mx + 1, my - 1))
                if (my == 3 and not solids1 and so_out)
                else ((mx + 1, my - 1), (mx + 2, my - 2), (mx + 2, my - 1))
            )
            for px, py in pole_cands:
                if py >= 0 and (px, py) not in occ_now:
                    lay.place(data, spec.pole, px, py, N, role="power")
                    break
            if need_south_pole and (mx + 2, y_drop) not in lay.occupancy():
                lay.place(data, spec.pole, mx + 2, y_drop, N, role="power")
    if aq and (mxs[0] - 2, my + 2) not in lay.occupancy():
        lay.place(data, spec.pole, mxs[0] - 2, my + 2, N, role="power")

    # 3) 南侧流体总管（0 流体口时完全跳过，不占任何南侧高度）
    order = [f for f, _ in fl_in] + [f for f, _ in fl_out if f not in {x for x, _ in fl_in}]
    if use_b:
        h0 = my + 10
    elif solids2:
        h0 = (my + 10) if aq else (my + 8)
    elif aq:
        h0 = (my + 8) if (n >= 2 or len(order) >= 2) else (my + 7)
    else:
        h0 = my + 6
    x_f_end = (x_s2 + (2 if aq else 1)) if solids2 else (last_mx + (6 if (aq or len(fl_out) >= 2) else 5))
    _route_south_headers(lay, data, order, conns, h0, x_f_end, rates, {f for f, _ in fl_out}, aquilo_heat=spec.aquilo_heat)

    ensure_connected_power(lay, data, spec.pole)
    if spec.aquilo_heat:
        lay = add_heat_pipes(lay, data)

    w, h = lay.size()
    lay.info.update(
        {
            "kind": "sa_foundry",
            "recipe": spec.recipe,
            "machine": FOUNDRY,
            "machines": n,
            "rate": craft_s * (so_out[0][1] if so_out else fl_out[0][1]) * ef.out_mult,
            "width": w,
            "height": h,
        }
    )
    return lay


# ---------------------------------------------------------------------------
# 2. Electromagnetic Plant（电磁厂 4×4，朝北 N）
# ---------------------------------------------------------------------------


class EmpSpec(BaseModel):
    recipe: str
    machines: int = Field(default=1, gt=0, le=32)
    rate: float = Field(default=1.0, gt=0)
    belt: str = "fast-transport-belt"
    inserter: str = "fast-inserter"
    long_inserter: str = "long-handed-inserter"
    pole: str = "medium-electric-pole"
    inserter_stack: int = 1
    modules: list[str] = Field(default_factory=list)
    beacons: bool = False
    beacon_modules: list[str] = Field(default_factory=list)
    aquilo_heat: bool = False


def build_emp_row(spec: EmpSpec, data: GameData | None = None) -> Layout:
    """4×4 电磁厂产线：支持 0~6 固体输入（含 quantum-processor）与精确贯通流体口（W/E/S/N）。"""
    data = data or bundled()
    so_in, fl_in, so_out, fl_out, rtime = _recipe_io(spec.recipe, data)
    _check_machine_recipe(EMP, spec.recipe, data)
    if len(so_in) > 6:
        raise SAMachineError(f"{spec.recipe} 需要 {len(so_in)} 种固体输入，电磁厂模板最多 6 种")
    if len(fl_in) > 2 or len(fl_out) > 2:
        raise SAMachineError(f"{spec.recipe} 流体口超限（电磁厂最多 2 入 2 出）")

    lay = Layout(name=f"emp:{spec.recipe}")
    belt = spec.belt
    ug = data.underground_for(belt)
    n = spec.machines
    aq = bool(spec.aquilo_heat)
    solids1, solids2, solids3 = so_in[:2], so_in[2:4], so_in[4:6]
    use_b = bool(spec.beacons and spec.beacon_modules and not solids2 and not solids3)

    # 动态步距：0 流体输入时 4×4 电磁厂紧贴（pitch=4），1 流体输入仅占西列（pitch=5），2 流体输入隔开防混液（pitch=7）
    pitch = 7 if (aq or len(fl_in) >= 2) else (5 if len(fl_in) == 1 else 4)
    if aq:
        mx0 = 4
        x_entry = 3 if so_out else 2
    elif len(solids1) == 2:
        x_entry = 2 if so_out else 1
        mx0 = 2 if so_out else (1 if fl_in else 1)
    elif len(solids1) == 1:
        x_entry = 1 if so_out else 0
        mx0 = (2 if fl_in else 1) if so_out else (1 if fl_in else 0)
    else:
        x_entry = 0
        mx0 = (2 if fl_in else 1) if so_out else (1 if fl_in else 0)
    mxs = [mx0 + pitch * k for k in range(n)]
    last_mx = mxs[-1]

    # 动态北侧高度：按实际固体进/出带与北侧第 2 流体输出口决定 my
    if not aq and len(fl_out) < 2:
        if not solids1 and not so_out:
            y_in_belt = y_out_belt = y_in_ins = y_out_ins = -1
            in_is_long = out_is_long = False
            my = 0
        elif not solids1 and so_out:
            y_in_belt = y_in_ins = -1
            y_out_belt, y_out_ins = 1, 2
            in_is_long, out_is_long = False, False
            my = 3
        elif solids1 and not so_out:
            y_out_belt = y_out_ins = -1
            y_in_belt = 1 if len(solids1) == 1 else 2
            y_in_ins = y_in_belt + 1
            in_is_long, out_is_long = False, False
            my = y_in_ins + 1
        elif len(solids1) == 1:
            y_in_belt, y_out_belt = 1, 2
            y_in_ins, in_is_long = 3, True
            y_out_ins, out_is_long = 3, False
            my = 4
        else:
            y_in_belt, y_out_belt = 2, 3
            y_in_ins, in_is_long = 4, True
            y_out_ins, out_is_long = 4, False
            my = 5
    else:
        y_in_belt, y_out_belt = 2, 3
        y_in_ins, in_is_long = 4, True
        y_out_ins, out_is_long = 5, True
        my = 6

    ef = data.effect(
        spec.modules or None,
        EMP,
        spec.recipe,
        beacon_modules=spec.beacon_modules if (spec.beacons and spec.beacon_modules) else None,
        beacons=1 if (spec.beacons and spec.beacon_modules) else 0,
    )
    m_obj = data.machine_of(EMP)
    spd = m_obj.speed if m_obj else 2.0
    crafts_per_m = spd * ef.speed_mult / rtime
    main_out_amt = so_out[0][1] if so_out else fl_out[0][1]
    craft_s = min(spec.rate / max(main_out_amt * ef.out_mult, 1e-9), n * crafts_per_m)

    if so_out:
        out_x_end = last_mx + (3 if aq else 2)
        _place_north_out_belt(lay, data, belt, ug, out_x_end, y_out_belt, aq_gate=bool(aq and solids1 and x_entry >= 3))
        lay.ports.append(
            Port(kind="out", name="out", items=[so_out[0][0]], x=0, y=0, d=N, rate=craft_s * so_out[0][1] * ef.out_mult)
        )
    if solids1:
        _place_two_lane_entry(lay, data, belt, solids1, x_entry, y_in_belt, craft_s, "in")
        lay.belt_line(data, belt, [(x, y_in_belt) for x in range(x_entry, last_mx + 4)], E, role="in")

    east_pipe = 1 if len(fl_in) >= 2 else 0
    x_s2 = last_mx + (7 if aq else (4 + east_pipe + (1 if len(solids2) == 2 else 0)))
    y_drop = my + 4
    y_s2 = (my + 6) if aq else (my + 5)
    y_s3 = (my + 7) if aq else (my + 6)
    if solids2:
        if aq:
            _place_two_lane_entry(lay, data, belt, solids2, x_s2, 4, craft_s, "in2")
            lay.place(data, ug, x_s2, 4, S, ug="input", role="in")
            lay.place(data, ug, x_s2, my + 3, S, ug="output", role="in")
            lay.belt_line(data, belt, [(x_s2, y) for y in range(my + 4, y_s2)], S, role="in")
        else:
            _place_two_lane_entry(lay, data, belt, solids2, x_s2, y_s2, craft_s, "in2")
        lay.belt_line(data, belt, [(x, y_s2) for x in range(x_s2, mxs[0] - 1, -1)], W, role="in")
    x_s3 = x_s2 + (4 if aq else (3 if (len(solids2) == 2 or len(solids3) == 2) else 1))
    if solids3:
        _place_two_lane_entry(lay, data, belt, solids3, x_s3, y_s3, craft_s, "in3")
        lay.belt_line(data, belt, [(x, y_s3) for x in range(x_s3, mxs[0] + 2, -1)], W, role="in")

    conns: dict[str, list[tuple[int, int]]] = {f: [] for f, _ in fl_in}
    for f, _ in fl_out:
        conns.setdefault(f, [])
    rates: dict[str, float] = {f: craft_s * a for f, a in fl_in}
    for f, a in fl_out:
        rates[f] = craft_s * a * ef.out_mult

    top_out_xs: list[int] = []
    need_south_pole = bool(solids2 or solids3 or use_b)
    for mx in mxs:
        lay.place(
            data,
            EMP,
            mx,
            my,
            N,
            recipe=spec.recipe,
            modules=list(spec.modules) if spec.modules else None,
            role="sa-emp",
        )
        if solids1:
            ins_in = spec.long_inserter if in_is_long else spec.inserter
            lay.place(data, ins_in, mx, y_in_ins, N, role="in")
            lay.place(data, ins_in, mx + (1 if aq else 3), y_in_ins, N, role="in")
        if so_out:
            ins_out = spec.long_inserter if out_is_long else spec.inserter
            # Aquilo 模式下放 (mx+3, 5) 与 (mx,4)/(mx+1,4) 错开，避免斜向封死 y=4..5 热管走廊
            lay.place(data, ins_out, mx + (3 if aq else 2), y_out_ins, S, role="out")
        if solids2:
            if aq:
                # 长臂放 (mx, my+4) 抓 y_s2 第二条带 → 放进 EM 厂，留通 y=my+5 热管走廊
                lay.place(data, spec.long_inserter, mx, y_drop, S, role="in")
                if not solids3:
                    lay.place(data, spec.long_inserter, mx + 3, y_drop, S, role="in")
            else:
                lay.place(data, spec.inserter, mx, y_drop, S, role="in")
                if not solids3:
                    lay.place(data, spec.inserter, mx + 3, y_drop, S, role="in")
        if solids3:
            # Aquilo 模式下长臂放 (mx+3, my+5) 抓 y_s3 第三条带 → 放进 EM 厂
            lay.place(data, spec.long_inserter, mx + 3, (my + 5) if aq else y_drop, S, role="in")
        if use_b:
            lay.place(data, BEACON, mx, my + 5, N, modules=list(spec.beacon_modules), role="beacon")
        # 流体输入 0：西侧 (-1.5, 0.5) → (mx-1, my+2)，南下到 y_drop
        if len(fl_in) >= 1:
            r0 = fluid_role(fl_in[0][0])
            lay.place(data, PIPE, mx - 1, my + 2, role=r0)
            lay.place(data, PIPE, mx - 1, my + 3, role=r0)
            conns[fl_in[0][0]].append((mx - 1, y_drop))
        # 流体输入 1：东侧 (1.5, -0.5) → (mx+4, my+1)，南下到 y_drop
        if len(fl_in) >= 2:
            r1 = fluid_role(fl_in[1][0])
            lay.place(data, PIPE, mx + 4, my + 1, role=r1)
            lay.place(data, PIPE, mx + 4, my + 2, role=r1)
            lay.place(data, PIPE, mx + 4, my + 3, role=r1)
            conns[fl_in[1][0]].append((mx + 4, y_drop))
        # 流体输出 0：南侧 (0.5, 1.5) → (mx+2, y_drop)
        if len(fl_out) >= 1:
            conns[fl_out[0][0]].append((mx + 2, y_drop))
        # 流体输出 1：北侧 (-0.5, -1.5) → (mx+1, my-1) 地下管钻北到 y=1 顶部总管
        if len(fl_out) >= 2:
            r3 = fluid_role(fl_out[1][0])
            lay.place(data, PTG, mx + 1, my - 1, S, role=r3)
            lay.place(data, PTG, mx + 1, 1, N, role=r3)
            top_out_xs.append(mx + 1)
        if aq:
            # Aquilo 模式：电杆避开 y=4 与 y=10 热管走廊，北杆放 (mx+2,1)，东杆放空列 (mx+5, 7)
            pole_y_top = 0 if len(fl_out) >= 2 else 1
            if (mx + 2, pole_y_top) not in lay.occupancy():
                lay.place(data, spec.pole, mx + 2, pole_y_top, N, role="power")
            lay.place(data, spec.pole, mx + 5, my + 1, N, role="power")
        else:
            occ_now = lay.occupancy()
            for px, py in ((mx + 1, my - 1), (mx + 1, my - 2)):
                if py >= 0 and (px, py) not in occ_now:
                    lay.place(data, spec.pole, px, py, N, role="power")
                    break
            if need_south_pole and (mx + 1, y_drop) not in lay.occupancy():
                lay.place(data, spec.pole, mx + 1, y_drop, N, role="power")
    if aq:
        lay.place(data, spec.pole, mxs[0] - 2, my + 1, N, role="power")

    top_out_name = fl_out[1][0] if len(fl_out) >= 2 else None
    south_order = [f for f, _ in fl_in]
    for f, _ in fl_out:
        if f != top_out_name and f not in south_order:
            south_order.append(f)
    if aq:
        h0 = my + (10 if (use_b or solids3) else (9 if solids2 else (7 if (n >= 2 or len(south_order) >= 2) else 6)))
    else:
        h0 = my + (9 if use_b else (8 if solids3 else (7 if solids2 else 5)))
    x_f_end = (
        (x_s3 + (2 if aq else 1))
        if solids3
        else ((x_s2 + (2 if aq else 1)) if solids2 else (last_mx + (6 if aq else (5 if east_pipe else 4))))
    )
    y_bot = _route_south_headers(lay, data, south_order, conns, h0, x_f_end, rates, {f for f, _ in fl_out}, aquilo_heat=spec.aquilo_heat)

    if top_out_name is not None and top_out_xs:
        r_top = fluid_role(top_out_name)
        col_top = x_f_end + 2 * len(south_order) + 2
        for x in range(min(top_out_xs), col_top + 1):
            if (x, 1) not in lay.occupancy():
                lay.place(data, PIPE, x, 1, role=r_top)
        for y in range(2, y_bot + 1):
            lay.place(data, PIPE, col_top, y, role=r_top)
        lay.ports.append(
            Port(
                kind="out",
                name=top_out_name,
                items=[top_out_name],
                x=col_top,
                y=y_bot,
                d=S,
                external=True,
                rate=rates.get(top_out_name, 0.0),
            )
        )

    ensure_connected_power(lay, data, spec.pole)
    if spec.aquilo_heat:
        lay = add_heat_pipes(lay, data)

    w, h = lay.size()
    lay.info.update(
        {
            "kind": "sa_emp",
            "recipe": spec.recipe,
            "machine": EMP,
            "machines": n,
            "rate": craft_s * main_out_amt * ef.out_mult,
            "width": w,
            "height": h,
        }
    )
    return lay


# ---------------------------------------------------------------------------
# 3. Biochamber（生物室 3×3，朝南 S，含独立营养物带 + 腐败清理臂 + 可选卵安全焚烧炉）
# ---------------------------------------------------------------------------


class BiochamberSpec(BaseModel):
    recipe: str
    machines: int = Field(default=1, gt=0, le=32)
    rate: float = Field(default=1.0, gt=0)
    target: str | None = None         # 多固体产物配方（如 yumako-processing）时指定主出口物品
    belt: str = "fast-transport-belt"
    inserter: str = "fast-inserter"
    long_inserter: str = "long-handed-inserter"
    pole: str = "medium-electric-pole"
    inserter_stack: int = 1
    modules: list[str] = Field(default_factory=list)
    beacons: bool = False
    beacon_modules: list[str] = Field(default_factory=list)
    egg_burner: bool = False          # 末端加装加热塔销毁多余腐败物/虫卵，防止孵化
    aquilo_heat: bool = False


def build_biochamber_row(spec: BiochamberSpec, data: GameData | None = None) -> Layout:
    """3×3 生物室产线：独立营养物（nutrients）燃料带 + 腐败物优先抽离臂（spoiled-first, filter=spoilage）+ 流体口。"""
    data = data or bundled()
    so_in, fl_in, so_out, fl_out, rtime = _recipe_io(spec.recipe, data)
    _check_machine_recipe(BIOCHAMBER, spec.recipe, data)
    if len(so_in) > 2:
        raise SAMachineError(f"{spec.recipe} 需要 {len(so_in)} 种固体输入，生物室模板最多 2 种")
    if len(fl_in) > 2 or len(fl_out) > 2:
        raise SAMachineError(f"{spec.recipe} 流体口超限（生物室最多 2 入 2 出）")

    # 多固体产物（如 yumako-processing 出 yumako-seed + yumako-mash）：主出口走指定目标，副产物走腐败/副产清理带
    main_so = next(((nm, a) for nm, a in so_out if nm == spec.target), so_out[0]) if so_out else None
    by_so = [nm for nm, _ in so_out if main_so is not None and nm != main_so[0]]

    lay = Layout(name=f"biochamber:{spec.recipe}")
    belt = spec.belt
    ug = data.underground_for(belt)
    n = spec.machines
    aq = bool(spec.aquilo_heat)
    direct_purge = (n == 1 and not aq)

    # 动态步距与紧致坐标系：无流体输出时省去 mx-1 管列（pitch=5）；单台时清理臂直接入箱/焚烧塔，免去水平腐败带
    pitch = 6 if (aq or fl_out) else 5
    if aq:
        mx0 = 4
        x_entry = 3 if main_so is not None else 2
    elif len(so_in) == 2:
        x_entry = 2 if main_so is not None else 1
        mx0 = (3 if fl_out else 2) if main_so is not None else (2 if fl_out else 1)
    elif len(so_in) == 1:
        x_entry = 1 if main_so is not None else 0
        mx0 = (2 if fl_out else 1) if main_so is not None else (1 if fl_out else 0)
    else:
        x_entry = 0
        mx0 = (2 if fl_out else 1) if main_so is not None else (1 if fl_out else 0)
    mxs = [mx0 + pitch * k for k in range(n)]
    last_mx = mxs[-1]

    if aq:
        y_in_belt, y_out_belt = 2, 3
        y_in_ins, in_is_long = 4, True
        y_out_ins, out_is_long = 5, True
        my = 6
    elif len(fl_out) >= 2:
        y_in_belt, y_out_belt = 2, 3
        y_in_ins, in_is_long = 4, True
        y_out_ins, out_is_long = 4, False
        my = 5
    elif not so_in and main_so is None:
        y_in_belt = y_out_belt = y_in_ins = y_out_ins = -1
        in_is_long = out_is_long = False
        my = 1 if fl_out else 0
    elif not so_in and main_so is not None:
        y_in_belt = y_in_ins = -1
        y_out_belt, y_out_ins = 1, 2
        in_is_long, out_is_long = False, False
        my = 3
    elif so_in and main_so is None:
        y_out_belt = y_out_ins = -1
        y_in_belt = 1 if len(so_in) == 1 else 2
        y_in_ins = y_in_belt + 1
        in_is_long, out_is_long = False, False
        my = y_in_ins + 1
    elif len(so_in) == 1:
        y_in_belt, y_out_belt = 1, 2
        y_in_ins, in_is_long = 3, True
        y_out_ins, out_is_long = 3, False
        my = 4
    else:
        y_in_belt, y_out_belt = 2, 3
        y_in_ins, in_is_long = 4, True
        y_out_ins, out_is_long = 4, False
        my = 5

    ef = data.effect(
        spec.modules or None,
        BIOCHAMBER,
        spec.recipe,
        beacon_modules=spec.beacon_modules if (spec.beacons and spec.beacon_modules) else None,
        beacons=1 if (spec.beacons and spec.beacon_modules) else 0,
    )
    m_obj = data.machine_of(BIOCHAMBER)
    spd = m_obj.speed if m_obj else 2.0
    crafts_per_m = spd * ef.speed_mult / rtime
    main_out_amt = main_so[1] if main_so else fl_out[0][1]
    craft_s = min(spec.rate / max(main_out_amt * ef.out_mult, 1e-9), n * crafts_per_m)
    # 生物室每台 500 kW，营养物 2 MJ/个 → 每台约 0.25 营养物/秒
    nutrients_rate = n * 0.25 * ef.power_mult

    # 1) 北侧固体带：仅按需布置输入与输出
    if main_so is not None:
        _place_north_out_belt(lay, data, belt, ug, last_mx + 2, y_out_belt, aq_gate=bool(aq and so_in and x_entry >= 3))
        lay.ports.append(
            Port(kind="out", name="out", items=[main_so[0]], x=0, y=0, d=N, rate=craft_s * main_so[1] * ef.out_mult)
        )
    if so_in:
        _place_two_lane_entry(lay, data, belt, so_in, x_entry, y_in_belt, craft_s, "in")
        lay.belt_line(data, belt, [(x, y_in_belt) for x in range(x_entry, last_mx + 2)], E, role="in")

    # 2) 南侧：腐败清理（单台直排入箱/加热塔；多台汇流至紧凑腐败带）与营养物燃料带
    y_out_row = my - 1
    y_in_row = my + 3
    if direct_purge:
        y_spoil = -1
        y_nut = my + 4
        if spec.egg_burner:
            lay.place(data, HEATING_TOWER, last_mx + 4, my, N, role="spoilage")
            x_nut = last_mx + 7
        else:
            lay.place(data, "steel-chest", last_mx + 4, my + 1, N, role="spoilage")
            x_nut = last_mx + 5
    else:
        y_spoil = (my + 8) if aq else (my + 4)
        y_nut = my + 5
        x_spoil_end = last_mx + 4
        lay.belt_line(data, belt, [(x, y_spoil) for x in range(mxs[0] + 4, x_spoil_end + 1)], E, role="spoilage")
        if spec.egg_burner:
            lay.place(data, spec.inserter, x_spoil_end + 1, y_spoil, W, role="spoilage")
            lay.place(data, HEATING_TOWER, x_spoil_end + 2, y_spoil - (1 if aq else 2), N, role="spoilage")
            x_nut = x_spoil_end + (6 if aq else 5)
        else:
            lay.place(data, spec.inserter, x_spoil_end + 1, y_spoil, W, role="spoilage")
            lay.place(data, "steel-chest", x_spoil_end + 2, y_spoil, N, role="spoilage")
            x_nut = x_spoil_end + (4 if aq else 3)

    # 营养物进料竖带沿 x_nut 从 y=0 下到 y_nut，向西喂全部生物室
    lay.belt_line(data, belt, [(x_nut, y) for y in range(0, y_nut)], S, role="fuel")
    lay.belt_line(data, belt, [(x, y_nut) for x in range(x_nut, mxs[0], -1)], W, role="fuel")
    lay.ports.append(Port(kind="in", name="in_nutrients", items=["nutrients"], x=x_nut, y=0, d=S, rate=nutrients_rate))

    # 3) 生物室本体、原料/产物/营养物/腐败清理机械臂与流体支管
    conns: dict[str, list[tuple[int, int]]] = {f: [] for f, _ in fl_in}
    for f, _ in fl_out:
        conns.setdefault(f, [])
    rates: dict[str, float] = {f: craft_s * a for f, a in fl_in}
    for f, a in fl_out:
        rates[f] = craft_s * a * ef.out_mult

    bio_top_xs: list[int] = []
    for mx in mxs:
        lay.place(
            data,
            BIOCHAMBER,
            mx,
            my,
            S,
            recipe=spec.recipe,
            modules=list(spec.modules) if spec.modules else None,
            role="sa-biochamber",
        )
        if so_in:
            ins_in = spec.long_inserter if in_is_long else spec.inserter
            lay.place(data, ins_in, mx + 1, y_in_ins, N, role="in")
        if main_so is not None:
            ins_out = spec.long_inserter if out_is_long else spec.inserter
            lay.place(
                data,
                ins_out,
                mx + 2,
                y_out_ins,
                S,
                filter=main_so[0],
                role="out",
            )
        # 营养物机械臂：直排单台模式紧邻 y_nut=my+4 用普通臂；多台/Aquilo 用长臂跨过腐败带/热管走廊
        fuel_ins = spec.inserter if direct_purge else spec.long_inserter
        lay.place(data, fuel_ins, mx + 1, y_in_row, S, role="fuel")
        # 腐败物与副产物清理臂：在生物室东侧 (mx+3, my+1) 朝西抓出 spoilage（及多余副产物如种子）
        purge_filters = list(dict.fromkeys(["spoilage", *by_so]))
        lay.place(
            data,
            spec.inserter,
            mx + 3,
            my + 1,
            W,
            filter="spoilage" if len(purge_filters) == 1 else None,
            filters=purge_filters if len(purge_filters) > 1 else None,
            spoil_priority="spoiled-first",
            role="spoilage",
        )
        if not direct_purge:
            if aq:
                # 地下带跨过营养物带直达腐败带，y=my+4 全程留通热管
                lay.place(data, belt, mx + 4, my + 1, S, role="spoilage")
                lay.place(data, ug, mx + 4, my + 2, S, ug="input", role="spoilage")
                lay.place(data, ug, mx + 4, y_spoil - 1, S, ug="output", role="spoilage")
            else:
                lay.belt_line(data, belt, [(mx + 4, y) for y in range(my + 1, y_spoil)], S, role="spoilage")
        # 生物室朝南 S：流体输入 0 在 (mx+2, y_in_row)，输入 1 在 (mx, y_in_row)；输出 0 在 (mx, y_out_row)，输出 1 在 (mx+2, y_out_row)
        if len(fl_in) >= 1:
            conns[fl_in[0][0]].append((mx + 2, y_in_row))
        if len(fl_in) >= 2:
            conns[fl_in[1][0]].append((mx, y_in_row))
        if len(fl_out) >= 1:
            r0 = fluid_role(fl_out[0][0])
            lay.place(data, PIPE, mx, y_out_row, role=r0)
            if aq:
                lay.place(data, PIPE, mx - 1, y_out_row, role=r0)
                lay.place(data, PTG, mx - 1, my, N, role=r0)
                lay.place(data, PTG, mx - 1, my + 2, S, role=r0)
            else:
                for y in range(y_out_row, y_in_row):
                    lay.place(data, PIPE, mx - 1, y, role=r0)
            conns[fl_out[0][0]].append((mx - 1, y_in_row))
        if len(fl_out) >= 2:
            r1 = fluid_role(fl_out[1][0])
            lay.place(data, PTG, mx + 2, y_out_row, S, role=r1)
            lay.place(data, PTG, mx + 2, 1, N, role=r1)
            bio_top_xs.append(mx + 2)
        # 普通模式电杆放 (mx+3, my) 靠近北侧总线杆线（距离 ≤ 6 格），确保 BusManager 单张电网连通
        lay.place(data, spec.pole, mx + 3, my + 2 if aq else my, N, role="power")

    bio_top_name = fl_out[1][0] if len(fl_out) >= 2 else None
    south_order = [f for f, _ in fl_in]
    for f, _ in fl_out:
        if f != bio_top_name and f not in south_order:
            south_order.append(f)
    h0 = (my + 10) if aq else (y_nut + 2)
    x_f_end = x_nut + (2 if aq else 1)
    y_bot = _route_south_headers(lay, data, south_order, conns, h0, x_f_end, rates, {f for f, _ in fl_out}, aquilo_heat=spec.aquilo_heat)
    if bio_top_name is not None and bio_top_xs:
        r_top = fluid_role(bio_top_name)
        col_top = x_f_end + 2 * len(south_order) + 2
        for x in range(min(bio_top_xs), col_top + 1):
            if (x, 1) not in lay.occupancy():
                lay.place(data, PIPE, x, 1, role=r_top)
        for y in range(2, y_bot + 1):
            lay.place(data, PIPE, col_top, y, role=r_top)
        lay.ports.append(
            Port(
                kind="out",
                name=bio_top_name,
                items=[bio_top_name],
                x=col_top,
                y=y_bot,
                d=S,
                external=True,
                rate=rates.get(bio_top_name, 0.0),
            )
        )

    ensure_connected_power(lay, data, spec.pole)
    if spec.aquilo_heat:
        lay = add_heat_pipes(lay, data)

    w, h = lay.size()
    lay.info.update(
        {
            "kind": "sa_biochamber",
            "recipe": spec.recipe,
            "machine": BIOCHAMBER,
            "machines": n,
            "rate": craft_s * main_out_amt * ef.out_mult,
            "nutrients_rate": round(nutrients_rate, 3),
            "egg_burner": spec.egg_burner,
            "width": w,
            "height": h,
        }
    )
    return lay


# ---------------------------------------------------------------------------
# 4. Cryogenic Plant（低温厂 5×5，朝北 N，3 入 3 出流体口，8 插件槽，支持 6 固体输入）
# ---------------------------------------------------------------------------


class CryoSpec(BaseModel):
    recipe: str
    machines: int = Field(default=1, gt=0, le=32)
    rate: float = Field(default=1.0, gt=0)
    belt: str = "fast-transport-belt"
    inserter: str = "fast-inserter"
    long_inserter: str = "long-handed-inserter"
    pole: str = "medium-electric-pole"
    inserter_stack: int = 1
    modules: list[str] = Field(default_factory=list)
    beacons: bool = False
    beacon_modules: list[str] = Field(default_factory=list)
    aquilo_heat: bool = True         # 低温厂常驻 Aquilo，默认自动加防冻热管（可设 False 关闭）


def build_cryogenic_row(spec: CryoSpec, data: GameData | None = None) -> Layout:
    """5×5 低温厂产线：支持 0~6 固体输入 + 0~3 流体输入 + 0~3 流体输出 + Aquilo 热管。"""
    data = data or bundled()
    so_in, fl_in, so_out, fl_out, rtime = _recipe_io(spec.recipe, data)
    _check_machine_recipe(CRYO, spec.recipe, data)
    if len(so_in) > 6:
        raise SAMachineError(f"{spec.recipe} 需要 {len(so_in)} 种固体输入，低温厂模板最多 6 种")
    if len(fl_in) > 3 or len(fl_out) > 3:
        raise SAMachineError(f"{spec.recipe} 流体口超限（低温厂最多 3 入 3 出）")

    lay = Layout(name=f"cryo:{spec.recipe}")
    belt = spec.belt
    ug = data.underground_for(belt)
    n = spec.machines
    aq = bool(spec.aquilo_heat)
    solids1, solids2, solids3 = so_in[:2], so_in[2:4], so_in[4:6]
    use_b = bool(spec.beacons and spec.beacon_modules and not solids2 and not solids3)

    # 动态步距与左边界：Aquilo 多机满配留 2 列间隙（pitch=8）确保全长单连通热网；单机与非 Aquilo 紧致排布
    aq_wide = bool(aq and n >= 2 and solids1 and so_out)
    pole_east_dx = 6 if (len(fl_out) >= 3 or aq_wide) else 5
    pitch = 8 if (len(fl_out) >= 3 or aq_wide) else (7 if (fl_out or aq) else 5)
    if not solids1 and not so_out:
        x_entry = 0
        mx0 = 2 if fl_out else (1 if aq else 0)
    elif not so_out and len(solids1) == 1:
        x_entry = 1 if fl_out else 0
        mx0 = 2 if fl_out else (1 if aq else 0)
    elif not solids1 and so_out:
        x_entry = 0
        mx0 = 2 if fl_out else 1
    elif len(solids1) == 1 and so_out:
        x_entry = 1
        mx0 = 3 if (aq or fl_out) else 2
    else:
        x_entry = 3 if so_out else 2
        mx0 = 4 if (so_out and fl_out) else (3 if (so_out or fl_out) else 2)
    mxs = [mx0 + pitch * k for k in range(n)]
    last_mx = mxs[-1]

    # 动态北侧高度：按固体输入/输出与北侧第 2 流体口精简顶行
    if len(fl_out) < 2 and not solids1 and not so_out:
        y_in_belt = y_out_belt = y_in_ins = y_out_ins = -1
        my = 2 if fl_out else (1 if aq else 0)
    elif len(fl_out) < 2 and len(solids1) == 1 and not so_out:
        y_in_belt, y_in_ins = 1, 3
        y_out_belt = y_out_ins = -1
        my = 4
    elif len(fl_out) < 2 and len(solids1) == 2 and not so_out:
        y_in_belt, y_in_ins = 2, 4
        y_out_belt = y_out_ins = -1
        my = 5
    elif len(fl_out) < 2 and not solids1 and so_out:
        y_in_belt = y_in_ins = -1
        y_out_belt, y_out_ins = 1, 3
        my = 4
    elif len(fl_out) < 2 and len(solids1) == 1 and so_out and not aq:
        y_in_belt, y_out_belt = 1, 2
        y_in_ins, y_out_ins = 3, 4
        my = 5
    else:
        y_in_belt, y_out_belt = 2, 3
        y_in_ins, y_out_ins = 4, 5
        my = 6

    ef = data.effect(
        spec.modules or None,
        CRYO,
        spec.recipe,
        beacon_modules=spec.beacon_modules if (spec.beacons and spec.beacon_modules) else None,
        beacons=1 if (spec.beacons and spec.beacon_modules) else 0,
    )
    m_obj = data.machine_of(CRYO)
    spd = m_obj.speed if m_obj else 2.0
    crafts_per_m = spd * ef.speed_mult / rtime
    main_out_amt = so_out[0][1] if so_out else fl_out[0][1]
    craft_s = min(spec.rate / max(main_out_amt * ef.out_mult, 1e-9), n * crafts_per_m)

    # 1) 北侧固体带：仅按需布置输入与输出
    if so_out:
        out_dx = 3 if len(fl_out) >= 3 else 4
        _place_north_out_belt(
            lay, data, belt, ug, last_mx + out_dx, y_out_belt, aq_gate=bool(aq and solids1 and x_entry >= 3)
        )
        lay.ports.append(
            Port(kind="out", name="out", items=[so_out[0][0]], x=0, y=0, d=N, rate=craft_s * so_out[0][1] * ef.out_mult)
        )
    if solids1:
        _place_two_lane_entry(lay, data, belt, solids1, x_entry, y_in_belt, craft_s, "in")
        lay.belt_line(data, belt, [(x, y_in_belt) for x in range(x_entry, last_mx + 3)], E, role="in")

    # 南侧固体带 2 与 3（Aquilo 双南带时在 y=my+6 留通全长热管走廊，避免 5×5 与双带夹死结冰格）
    y_drop = my + 5
    aq_dual_south = bool(aq and solids2 and solids3)
    y_s2 = (my + 7) if aq_dual_south else (my + 6)
    y_s3 = (my + 8) if aq_dual_south else (my + 7)
    x_s2 = last_mx + pole_east_dx + (2 if len(solids2) == 2 else 1)
    if solids2:
        if my >= 5:
            _place_two_lane_entry(lay, data, belt, solids2, x_s2, 4, craft_s, "in2")
            y_ug_out = min(my + 4, 9)
            lay.place(data, ug, x_s2, 4, S, ug="input", role="in")
            lay.place(data, ug, x_s2, y_ug_out, S, ug="output", role="in")
            lay.belt_line(data, belt, [(x_s2, y) for y in range(y_ug_out + 1, y_s2)], S, role="in")
        else:
            _place_two_lane_entry(lay, data, belt, solids2, x_s2, y_s2, craft_s, "in2")
        lay.belt_line(data, belt, [(x, y_s2) for x in range(x_s2, mxs[0], -1)], W, role="in")
    x_s3 = x_s2 + (4 if (aq and (len(solids2) == 2 or len(solids3) == 2)) else (3 if (len(solids2) == 2 or len(solids3) == 2) else 2))
    if solids3:
        _place_two_lane_entry(lay, data, belt, solids3, x_s3, y_s3, craft_s, "in3")
        lay.belt_line(data, belt, [(x, y_s3) for x in range(x_s3, mxs[0] + 2, -1)], W, role="in")

    # 2) 低温厂本体、机械臂、3 入 3 出流体端口
    conns: dict[str, list[tuple[int, int]]] = {f: [] for f, _ in fl_in}
    for f, _ in fl_out:
        conns.setdefault(f, [])
    rates: dict[str, float] = {f: craft_s * a for f, a in fl_in}
    for f, a in fl_out:
        rates[f] = craft_s * a * ef.out_mult

    # 若有第 2 个流体输出（fl_out[1]，正北中口 mx+2, my-1），走顶部 y=1 总管向东再南下
    mid_out_xs: list[int] = []
    for mx in mxs:
        lay.place(
            data,
            CRYO,
            mx,
            my,
            N,
            recipe=spec.recipe,
            modules=list(spec.modules) if spec.modules else None,
            role="sa-cryo",
        )
        if solids1:
            lay.place(data, spec.long_inserter, mx + 2, y_in_ins, N, role="in")
        if so_out:
            out_x = (mx + 3) if len(fl_out) >= 3 else (mx + 4)
            lay.place(data, spec.long_inserter, out_x, y_out_ins, S, role="out")
        if solids2:
            if aq_dual_south:
                lay.place(data, spec.long_inserter, mx + 1, y_drop, S, role="in")
            else:
                lay.place(data, spec.inserter, mx + 1, y_drop, S, role="in")
        if solids3:
            lay.place(data, spec.long_inserter, mx + 3, (my + 6) if aq_dual_south else y_drop, S, role="in")
        if use_b:
            lay.place(data, BEACON, mx + 1, my + 6, N, modules=list(spec.beacon_modules), role="beacon")
        # 南侧 3 个流体输入口：(mx, y_drop)、(mx+2, y_drop)、(mx+4, y_drop)
        if len(fl_in) >= 1:
            conns[fl_in[0][0]].append((mx, y_drop))
        if len(fl_in) >= 2:
            conns[fl_in[1][0]].append((mx + 2, y_drop))
        if len(fl_in) >= 3:
            conns[fl_in[2][0]].append((mx + 4, y_drop))
        # 北侧 3 个流体输出口：
        # out[0] (mx, my-1) → 折西沿 mx-1 用地下管道南下到 my+4，留出东西走廊供 Aquilo 热管连通
        if len(fl_out) >= 1:
            r0 = fluid_role(fl_out[0][0])
            lay.place(data, PIPE, mx, my - 1, role=r0)
            lay.place(data, PIPE, mx - 1, my - 1, role=r0)
            lay.place(data, PTG, mx - 1, my, N, role=r0)
            lay.place(data, PTG, mx - 1, my + 4, S, role=r0)
            conns[fl_out[0][0]].append((mx - 1, y_drop))
        # out[1] (mx+2, my-1) → PTG 朝南钻北到 y=1 顶部总管
        if len(fl_out) >= 2:
            r1 = fluid_role(fl_out[1][0])
            lay.place(data, PTG, mx + 2, my - 1, S, role=r1)
            lay.place(data, PTG, mx + 2, 1, N, role=r1)
            mid_out_xs.append(mx + 2)
        # out[2] (mx+4, my-1) → 折东沿 mx+5 用地下管道南下到 my+4，留出热管走廊
        if len(fl_out) >= 3:
            r2 = fluid_role(fl_out[2][0])
            lay.place(data, PIPE, mx + 4, my - 1, role=r2)
            lay.place(data, PIPE, mx + 5, my - 1, role=r2)
            lay.place(data, PTG, mx + 5, my, N, role=r2)
            lay.place(data, PTG, mx + 5, my + 4, S, role=r2)
            conns[fl_out[2][0]].append((mx + 5, y_drop))
        # 电线杆：北杆放 (mx+3, pole_y_top)；Aquilo 宽间隙列在 (mx+6, my+1) 补杆覆盖北出臂；南杆避开 y_drop 走廊
        pole_y_top = 0 if (len(fl_out) >= 2 or my <= 4) else 1
        if (mx + 3, pole_y_top) not in lay.occupancy():
            lay.place(data, spec.pole, mx + 3, pole_y_top, N, role="power")
        if aq_wide and (mx + pole_east_dx, my + 1) not in lay.occupancy():
            lay.place(data, spec.pole, mx + pole_east_dx, my + 1, N, role="power")
        if aq and use_b:
            # Aquilo+插件塔下南杆放插件塔东侧 (mx+4, my+6)，留通 (mx+3, y_drop) 给热管直达中口 PTG (mx+2, y_drop)
            if (mx + 4, my + 6) not in lay.occupancy():
                lay.place(data, spec.pole, mx + 4, my + 6, N, role="power")
        else:
            south_pole_y = (y_s3 + 1) if solids3 else ((y_s2 + 1) if (aq and solids2) else y_drop)
            if (mx + 3, south_pole_y) not in lay.occupancy():
                lay.place(data, spec.pole, mx + 3, south_pole_y, N, role="power")
    if mxs[0] >= 2 and len(mxs) >= 2:
        if (mxs[0] - 2, my + 1) not in lay.occupancy():
            lay.place(data, spec.pole, mxs[0] - 2, my + 1, N, role="power")

    # 南侧总管（不含走北总管的 fl_out[1]）
    mid_out_name = fl_out[1][0] if len(fl_out) >= 2 else None
    south_order = [f for f, _ in fl_in]
    for f, _ in fl_out:
        if f != mid_out_name and f not in south_order:
            south_order.append(f)
    if aq_dual_south:
        h0 = my + 11
    elif use_b or solids3:
        h0 = my + (10 if aq else 9)
    elif solids2:
        h0 = my + (9 if aq else 8)
    else:
        h0 = my + (8 if (aq and n >= 2) else (7 if aq else 6))
    x_f_end = (x_s3 + 2) if solids3 else ((x_s2 + 2) if solids2 else (last_mx + pole_east_dx + 1))
    y_bot = _route_south_headers(lay, data, south_order, conns, h0, x_f_end, rates, {f for f, _ in fl_out}, aquilo_heat=spec.aquilo_heat)

    if mid_out_name is not None and mid_out_xs:
        r_mid = fluid_role(mid_out_name)
        col_mid = x_f_end + 2 * len(south_order) + 2
        for x in range(min(mid_out_xs), col_mid + 1):
            if (x, 1) not in lay.occupancy():
                lay.place(data, PIPE, x, 1, role=r_mid)
        for y in range(2, y_bot + 1):
            lay.place(data, PIPE, col_mid, y, role=r_mid)
        lay.ports.append(
            Port(
                kind="out",
                name=mid_out_name,
                items=[mid_out_name],
                x=col_mid,
                y=y_bot,
                d=S,
                external=True,
                rate=rates.get(mid_out_name, 0.0),
            )
        )

    ensure_connected_power(lay, data, spec.pole)
    if spec.aquilo_heat:
        lay = add_heat_pipes(lay, data)

    w, h = lay.size()
    lay.info.update(
        {
            "kind": "sa_cryo",
            "recipe": spec.recipe,
            "machine": CRYO,
            "machines": n,
            "rate": craft_s * main_out_amt * ef.out_mult,
            "width": w,
            "height": h,
        }
    )
    return lay


# ---------------------------------------------------------------------------
# 5. 纯固体→流体化工厂行（如 ice-melting: ice → water，用于 Fulgora/Aquilo 制水）
# ---------------------------------------------------------------------------


class ChemFluidSpec(BaseModel):
    recipe: str
    machines: int = Field(default=1, gt=0, le=32)
    rate: float = Field(default=1.0, gt=0)
    belt: str = "fast-transport-belt"
    inserter: str = "fast-inserter"
    pole: str = "medium-electric-pole"
    modules: list[str] = Field(default_factory=list)
    aquilo_heat: bool = False


def build_chem_fluid_row(spec: ChemFluidSpec, data: GameData | None = None) -> Layout:
    """3×3 化工厂（纯固体→流体，如 ice-melting）产线：北侧固体进带 + 南侧流体输出总管。"""
    data = data or bundled()
    so_in, fl_in, so_out, fl_out, rtime = _recipe_io(spec.recipe, data)
    _check_machine_recipe("chemical-plant", spec.recipe, data)
    if len(so_in) > 2 or len(fl_in) > 2 or len(fl_out) != 1 or so_out:
        raise SAMachineError(f"{spec.recipe} 不符合纯固体→单流体化工厂模板")
    lay = Layout(name=f"chem_fluid:{spec.recipe}")
    belt = spec.belt
    n = spec.machines
    aq = bool(spec.aquilo_heat)
    pitch = 4 if not fl_in else (5 if len(fl_in) == 1 else 6)
    aq_long_in = bool(aq and fl_in and so_in)
    if not so_in:
        x_entry = 0
        mx0 = (2 if aq else 1) if fl_in else (1 if aq else 0)
        y_in_belt = -1
        my = (4 if (aq and fl_in) else (1 if fl_in else 0))
    elif len(so_in) == 1:
        x_entry = 1 if (fl_in or aq) else 0
        mx0 = (2 if aq else 1) if fl_in else (1 if aq else 0)
        my = 4 if aq_long_in else 3
        y_in_belt = 1
    else:
        x_entry = 2 if (fl_in or aq) else 1
        mx0 = 2
        y_in_belt = 2
        my = 5 if aq_long_in else 4
    mxs = [mx0 + pitch * k for k in range(n)]
    last_mx = mxs[-1]

    ef = data.effect(spec.modules or None, "chemical-plant", spec.recipe)
    m_obj = data.machine_of("chemical-plant")
    spd = m_obj.speed if m_obj else 1.0
    craft_s = min(spec.rate / max(fl_out[0][1] * ef.out_mult, 1e-9), n * spd * ef.speed_mult / rtime)

    if so_in:
        _place_two_lane_entry(lay, data, belt, so_in, x_entry, y_in_belt, craft_s, "in")
        lay.belt_line(data, belt, [(x, y_in_belt) for x in range(x_entry, last_mx + 2)], E, role="in")

    conns: dict[str, list[tuple[int, int]]] = {fl_out[0][0]: []}
    for f, _ in fl_in:
        conns.setdefault(f, [])
    rates = {fl_out[0][0]: craft_s * fl_out[0][1] * ef.out_mult}
    for f, a in fl_in:
        rates[f] = craft_s * a

    pole_dx = 4 if len(fl_in) == 2 else 3
    y_drop = my + 3
    for mx in mxs:
        lay.place(
            data,
            "chemical-plant",
            mx,
            my,
            N,
            recipe=spec.recipe,
            modules=list(spec.modules) if spec.modules else None,
            role="chem-fluid",
        )
        if so_in:
            # Aquilo + 流体输入时用长臂跨过 y=my-2 热管走廊，确保 (mx, my-1) 流体管不致 8 邻全封
            in_ins = "long-handed-inserter" if aq_long_in else spec.inserter
            lay.place(data, in_ins, mx + 1, my - 1, N, role="in")
        conns[fl_out[0][0]].append((mx, y_drop))
        if len(fl_in) >= 1:
            r0 = fluid_role(fl_in[0][0])
            lay.place(data, PIPE, mx, my - 1, role=r0)
            lay.place(data, PIPE, mx - 1, my - 1, role=r0)
            for y in range(my, y_drop):
                lay.place(data, PIPE, mx - 1, y, role=r0)
            conns[fl_in[0][0]].append((mx - 1, y_drop))
        if len(fl_in) >= 2:
            r1 = fluid_role(fl_in[1][0])
            lay.place(data, PIPE, mx + 2, my - 1, role=r1)
            lay.place(data, PIPE, mx + 3, my - 1, role=r1)
            for y in range(my, y_drop):
                lay.place(data, PIPE, mx + 3, y, role=r1)
            conns[fl_in[1][0]].append((mx + 3, y_drop))
        if aq:
            # Aquilo 模式：电杆放北侧空位，留通西侧 x=0 与间隙列连续热管走廊
            pole_y = 0 if my <= 2 else 1
            if (mx + pole_dx, pole_y) not in lay.occupancy():
                lay.place(data, spec.pole, mx + pole_dx, pole_y, N, role="power")
        else:
            lay.place(data, spec.pole, mx + pole_dx, my + 1, N, role="power")
    if aq and n >= 2 and mxs[0] >= 1:
        pole_y = 0 if my <= 2 else 1
        if (mxs[0] - 1, pole_y) not in lay.occupancy():
            lay.place(data, spec.pole, mxs[0] - 1, pole_y, N, role="power")

    order = [f for f, _ in fl_in] + [f for f, _ in fl_out if f not in {x for x, _ in fl_in}]
    h0 = (my + 6) if (aq and (n >= 2 or len(order) >= 2)) else (my + 4)
    x_f_end = last_mx + (pole_dx if (not aq or (n == 1 and len(order) == 1)) else (pole_dx + 1))
    _route_south_headers(lay, data, order, conns, h0, x_f_end, rates, {fl_out[0][0]}, aquilo_heat=spec.aquilo_heat)
    ensure_connected_power(lay, data, spec.pole)
    if spec.aquilo_heat:
        lay = add_heat_pipes(lay, data)

    w, h = lay.size()
    lay.info.update(
        {
            "kind": "sa_chem_fluid",
            "recipe": spec.recipe,
            "machine": "chemical-plant",
            "machines": n,
            "rate": craft_s * fl_out[0][1] * ef.out_mult,
            "width": w,
            "height": h,
        }
    )
    return lay
