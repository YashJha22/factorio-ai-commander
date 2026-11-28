"""Factorio 2.1 铁轨几何（含太空时代高架铁路）与 1-2-1 双向货运车站模板（阶段 F + Track C Phase 2）。

所有几何常数均在 Factorio 2.1.24 实机通过 LuaRailEnd.get_rail_extensions("rail")、实时原型审计与实车运行核对：
- 铁轨落在 2×2 偶数格网格上：straight-rail / elevated-straight-rail 左上角 (2k, 2m)、中心 (2k+1, 2m+1)；
- 90° 弯道由 4 节弯轨组成（curved-rail-a + curved-rail-b + curved-rail-b + curved-rail-a；高架版为 elevated-*），
  8 个转向全部严格对称：起点直轨中心 (ox, oy) → 终点直轨中心 (ox ± 14, oy ± 14)，双向可逆；
- 高架铁路（Space Age `elevated-rails`）：
  - `rail-ramp`（2.1.24 实测尺寸 2×16）：占 16 格长度（8 节 2×2 轨格），中心相对起点直轨位移 9 格，
    终点直轨中心相对起点直轨位移 RAMP_DELTA = 18 格（仍保持奇数坐标，正反上下坡严格可逆）；
  - `rail-support`（2.1.24 实测碰撞 3×3，居中于奇数铁轨中心 (cx, cy) 时覆盖 4×4 整数格 [cx-2..cx+1]×[cy-2..cy+1]）：
    collision_mask 不含 water_tile，可直接建在油海浅水（oil-ocean-shallow）、水、沼泽、氨海（ammoniacal-ocean）与碎冰上；
    油海深水（oil-ocean-deep，带 rail_support 层）和熔岩（lava/lava-hot，带 rail 层）需铺 foundation 或单跨飞越（SUPPORT_MAX_SPAN = 24 格中心距）；
- 1-2-1 双向列车（机车 + 2 货厢 + 反向机车）总长 28 格（节距 7 格），停靠在西向车站
  train-stop(sx, sy-2) 时，各车厢中心严格落在 sx+3 / sx+10 / sx+17 / sx+24，
  货厢对齐整数格 [sx+7..sx+12] 与 [sx+14..sx+19]，机械臂与钢箱可直接紧贴装卸。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData
from server.geometry.templates.base import DIRV, E, Entity, Layout, N, OPPOSITE, Port, S, Tile, W, make
from server.geometry.templates.fluids import PIPE, fluid_role

STRAIGHT_RAIL = "straight-rail"
CURVED_A = "curved-rail-a"
CURVED_B = "curved-rail-b"
ELEVATED_STRAIGHT = "elevated-straight-rail"
ELEVATED_CURVED_A = "elevated-curved-rail-a"
ELEVATED_CURVED_B = "elevated-curved-rail-b"
ELEVATED_HALF_DIAG = "elevated-half-diagonal-rail"
RAIL_RAMP = "rail-ramp"
RAIL_SUPPORT = "rail-support"
TRAIN_STOP = "train-stop"
RAIL_SIGNAL = "rail-signal"
RAIL_CHAIN_SIGNAL = "rail-chain-signal"
LOCOMOTIVE = "locomotive"
CARGO_WAGON = "cargo-wagon"
FLUID_WAGON = "fluid-wagon"
PUMP = "pump"
STORAGE_TANK = "storage-tank"
ELEVATED_RAIL_ENTITIES = {
    ELEVATED_STRAIGHT, ELEVATED_CURVED_A, ELEVATED_CURVED_B, ELEVATED_HALF_DIAG,
    RAIL_RAMP, RAIL_SUPPORT,
}
RAIL_ENTITIES = {
    STRAIGHT_RAIL, CURVED_A, CURVED_B, "half-diagonal-rail",
    TRAIN_STOP, RAIL_SIGNAL, RAIL_CHAIN_SIGNAL,
} | ELEVATED_RAIL_ENTITIES
ROLLING_STOCK = {LOCOMOTIVE, CARGO_WAGON, FLUID_WAGON}

# 2.1.24 高架铁路几何常数
RAMP_LEN = 16              # rail-ramp 沿轨长度（16 格 = 8 节 2×2 轨格）
RAMP_WIDTH = 2             # rail-ramp 实测基础轨道宽度 2 格
RAMP_CENTER_OFF = 9        # 坡道实体中心相对起点直轨中心的位移
RAMP_DELTA = 18            # 起点直轨中心 → 终点直轨中心的位移（保持奇数中心坐标）
SUPPORT_MAX_SPAN = 24      # 两座桥墩中心最大直行跨距（引擎上限 28 格，留 4 格安全裕度；桥墩外沿净跨 20 格）
SUPPORT_MIN_STEP = 10      # 开阔水面/浅油海上的最小插墩间距（减少冗余桥墩）
TURN_ARC_SPAN = 20         # 90° 高架弯道折算跨距（确保弯道全程落在桥墩支撑半径内）

# 2.1.24 实机审计核实的液体/特殊地块桥墩兼容性
SUPPORT_BUILDABLE_TILES = frozenset({
    "water", "deepwater", "water-green", "deepwater-green", "water-shallow", "water-mud",
    "gleba-deep-lake", "wetland-blue-slime", "wetland-light-green-slime", "wetland-green-slime",
    "wetland-light-dead-skin", "wetland-dead-skin", "wetland-pink-tentacle", "wetland-red-tentacle",
    "wetland-yumako", "wetland-jellynut",
    "oil-ocean-shallow", "oil-ocean-shallow-2",
    "ammoniacal-ocean", "ammoniacal-ocean-2", "brash-ice",
})
FOUNDATION_REQUIRED_TILES = frozenset({
    "oil-ocean-deep", "oil-ocean-deep-2", "lava", "lava-hot",
})

# Factorio 2.1.24 实机提取的 8 组 90° 弯道表：
# key = (进入方向 d_in, 退出方向 d_out)
# val = (终点直轨中心相对位移 (end_dx, end_dy),
#        [(实体名, 相对中心 dx, 相对中心 dy, 16方向 d, 占用格相对框 (x0, y0, x1, y1)), ...])
# 注意：起点直轨中心 (ox, oy) 必须为奇数坐标 (2k+1, 2m+1)，终点直轨中心 (ox+end_dx, oy+end_dy) 同样为奇数坐标。
TurnPiece = tuple[str, int, int, int, tuple[int, int, int, int]]
TURN_90: dict[tuple[int, int], tuple[tuple[int, int], list[TurnPiece]]] = {
    (E, S): ((14, 14), [
        (CURVED_A, 3, 0, 6, (2, -3, 5, 3)),
        (CURVED_B, 8, 2, 6, (7, 0, 9, 5)),
        (CURVED_B, 12, 6, 0, (10, 3, 13, 9)),
        (CURVED_A, 14, 11, 0, (12, 7, 15, 13)),
    ]),
    (E, N): ((14, -14), [
        (CURVED_A, 3, 0, 4, (2, -3, 5, 3)),
        (CURVED_B, 8, -2, 4, (7, -5, 9, 0)),
        (CURVED_B, 12, -6, 10, (10, -9, 13, -3)),
        (CURVED_A, 14, -11, 10, (12, -13, 15, -7)),
    ]),
    (W, N): ((-14, -14), [
        (CURVED_A, -3, 0, 14, (-5, -3, -2, 3)),
        (CURVED_B, -8, -2, 14, (-9, -5, -7, 0)),
        (CURVED_B, -12, -6, 8, (-13, -9, -10, -3)),
        (CURVED_A, -14, -11, 8, (-15, -13, -12, -7)),
    ]),
    (W, S): ((-14, 14), [
        (CURVED_A, -3, 0, 12, (-5, -3, -2, 3)),
        (CURVED_B, -8, 2, 12, (-9, 0, -7, 5)),
        (CURVED_B, -12, 6, 2, (-13, 3, -10, 9)),
        (CURVED_A, -14, 11, 2, (-15, 7, -12, 13)),
    ]),
    (N, E): ((14, -14), [
        (CURVED_A, 0, -3, 2, (-1, -7, 2, -1)),
        (CURVED_B, 2, -8, 2, (1, -11, 4, -5)),
        (CURVED_B, 6, -12, 12, (5, -14, 7, -9)),
        (CURVED_A, 11, -14, 12, (9, -17, 12, -11)),
    ]),
    (N, W): ((-14, -14), [
        (CURVED_A, 0, -3, 0, (-2, -7, 1, -1)),
        (CURVED_B, -2, -8, 0, (-4, -11, -1, -5)),
        (CURVED_B, -6, -12, 6, (-7, -14, -5, -9)),
        (CURVED_A, -11, -14, 6, (-12, -17, -9, -11)),
    ]),
    (S, W): ((-14, 14), [
        (CURVED_A, 0, 3, 10, (-2, 1, 1, 7)),
        (CURVED_B, -2, 8, 10, (-4, 5, -1, 11)),
        (CURVED_B, -6, 12, 4, (-7, 9, -5, 14)),
        (CURVED_A, -11, 14, 4, (-12, 11, -9, 17)),
    ]),
    (S, E): ((14, 14), [
        (CURVED_A, 0, 3, 8, (-1, 1, 2, 7)),
        (CURVED_B, 2, 8, 8, (1, 5, 4, 11)),
        (CURVED_B, 6, 12, 14, (5, 9, 7, 14)),
        (CURVED_A, 11, 14, 14, (9, 11, 12, 17)),
    ]),
}

_ELEVATED_MAP = {
    STRAIGHT_RAIL: ELEVATED_STRAIGHT,
    CURVED_A: ELEVATED_CURVED_A,
    CURVED_B: ELEVATED_CURVED_B,
}


def rail_entity(name: str, cx: int, cy: int, d: int, role: str = "rail") -> Entity:
    """按铁轨中心 (cx, cy) 构造实体（含地面与高架）：导出 to_spec() 时中心点精确等于 (cx, cy)。"""
    if name in (STRAIGHT_RAIL, ELEVATED_STRAIGHT):
        return Entity(name=name, x=cx - 1, y=cy - 1, w=2, h=2, d=N if d in (N, S) else E, role=role)
    # curved-rail-a/b 与 elevated-curved-rail-a/b：w=4, h=4 保证 x + w/2 == cx, y + h/2 == cy
    return Entity(name=name, x=cx - 2, y=cy - 2, w=4, h=4, d=d, role=role)


def turn_footprint(ox: int, oy: int, d_in: int, d_out: int) -> set[Tile]:
    """从直轨中心 (ox, oy) 做 90° 转向（d_in → d_out）时，4 节弯轨 + 终点直轨占用的全部格子。"""
    (edx, edy), pieces = TURN_90[(d_in, d_out)]
    tiles: set[Tile] = set()
    for _, _, _, _, (x0, y0, x1, y1) in pieces:
        for y in range(oy + y0, oy + y1):
            for x in range(ox + x0, ox + x1):
                tiles.add((x, y))
    ex, ey = ox + edx, oy + edy
    for dy in (-1, 0):
        for dx in (-1, 0):
            tiles.add((ex + dx, ey + dy))
    return tiles


def build_turn(ox: int, oy: int, d_in: int, d_out: int, role: str = "rail",
               elevated: bool = False) -> tuple[list[Entity], tuple[int, int]]:
    """从直轨中心 (ox, oy) 生成 4 节弯轨 + 终点直轨（地面或高架），返回 (实体列表, 终点直轨中心)。"""
    (edx, edy), pieces = TURN_90[(d_in, d_out)]
    ents = [
        rail_entity(_ELEVATED_MAP[name] if elevated else name, ox + dx, oy + dy, d, role=role)
        for name, dx, dy, d, _ in pieces
    ]
    ex, ey = ox + edx, oy + edy
    ents.append(rail_entity(ELEVATED_STRAIGHT if elevated else STRAIGHT_RAIL, ex, ey, d_out, role=role))
    return ents, (ex, ey)


def build_ramp(ox: int, oy: int, d: int, up: bool = True, role: str = "rail") -> tuple[Entity, tuple[int, int]]:
    """从直轨中心 (ox, oy) 沿 d 铺设 rail-ramp（up=True 上高架，up=False 下地面），返回 (坡道实体, 出口直轨中心)。

    几何：起点直轨占 2×2，坡道紧贴其前端占 2×16（或 16×2），中心偏移 9 格，出口直轨中心偏移 18 格（奇数对齐）。
    正反上下坡占完全相同的格子与中心，方向沿上坡朝向（up=True 为 d，up=False 为 OPPOSITE[d]）。
    """
    dx, dy = DIRV[d]
    rcx, rcy = ox + RAMP_CENTER_OFF * dx, oy + RAMP_CENTER_OFF * dy
    w, h = (RAMP_WIDTH, RAMP_LEN) if d in (N, S) else (RAMP_LEN, RAMP_WIDTH)
    ramp_d = d if up else OPPOSITE[d]
    ent = Entity(name=RAIL_RAMP, x=rcx - w // 2, y=rcy - h // 2, w=w, h=h, d=ramp_d, role=role)
    return ent, (ox + RAMP_DELTA * dx, oy + RAMP_DELTA * dy)


def ramp_footprint(ox: int, oy: int, d: int, up: bool = True) -> tuple[set[Tile], set[Tile]]:
    """返回 (坡道本体 2×16 需地面可建的格子, 出口直轨 2×2 格子)。"""
    ent, (ex, ey) = build_ramp(ox, oy, d, up=up)
    body = set(ent.tiles())
    exit_rail = {(ex + ix, ey + iy) for ix in (-1, 0) for iy in (-1, 0)}
    return body, exit_rail


def build_support(cx: int, cy: int, d: int = N, role: str = "rail") -> Entity:
    """在高架轨中心 (cx, cy) 构造桥墩（rail-support）：中心精确等于 (cx, cy)，保守覆盖 4×4 整数格。"""
    return Entity(name=RAIL_SUPPORT, x=cx - 2, y=cy - 2, w=4, h=4, d=N if d in (N, S) else E, role=role)


def support_footprint(cx: int, cy: int) -> set[Tile]:
    """桥墩（3×3 碰撞框居中于奇数坐标 (cx, cy)）覆盖的 4×4 整数格集合。"""
    return {(cx + dx, cy + dy) for dx in (-2, -1, 0, 1) for dy in (-2, -1, 0, 1)}


class StationSpec(BaseModel):
    """1-N-1 双向货运车站规格（默认 1-2-1：2 节货厢，每趟运 4000 矿）。"""

    mode: Literal["load", "unload"]
    item: str
    station: str
    wagons: int = Field(default=2, ge=1, le=2)
    facing: Literal[4, 12] = W          # W(12)：车头朝西停站、从东端驶出；E(4)：车头朝东停站、从西端驶出
    belt: str = "fast-transport-belt"
    inserter: str = "fast-inserter"
    pole: str = "small-electric-pole"
    chest: str = "steel-chest"
    bar: int = Field(default=8, ge=1, le=40)


def _belt_chain(data: GameData, belt: str, pts: list[tuple[int, int, int]], role: str) -> list[Entity]:
    return [make(data, belt, x, y, d, role=role) for x, y, d in pts]


def build_train_station(spec: StationSpec, data: GameData) -> Layout:
    """生成水平向 1-N-1 双向装/卸车站（左上角要求放在偶数格 (2k, 2m) 以对齐 2×2 铁轨网格）。"""
    n_wag = spec.wagons
    n_rails = 13 if n_wag == 1 else 16
    width = n_rails * 2
    height = 11
    splitter = data.splitter_for(spec.belt)
    small_pole = data.poles[spec.pole].supply_distance < 3.0

    ents: list[Entity] = []
    for k in range(n_rails):
        ents.append(rail_entity(STRAIGHT_RAIL, 2 * k + 1, 5, E, role="rail"))
    ents.append(Entity(name=TRAIN_STOP, x=2, y=2, w=2, h=2, d=W,
                       station=spec.station, trains_limit=1, role="station"))

    ins_dir = S if spec.mode == "load" else N
    wagon_xs = [10 + 7 * i for i in range(n_wag)]
    pole_xs: list[int] = []
    for wx0 in wagon_xs:
        skip_x = wx0 + 2 if small_pole else -1
        for x in range(wx0, wx0 + 6):
            if x == skip_x:
                pole_xs.append(x)
                continue
            ents.append(make(data, spec.inserter, x, 6, ins_dir, role="wag_ins"))
            ents.append(make(data, spec.chest, x, 7, N, bar=spec.bar, role="buffer"))
            ents.append(make(data, spec.inserter, x, 8, ins_dir, role="belt_ins"))
        if not small_pole:
            pole_xs.append(wx0 - 1)
    pole_xs.append(wagon_xs[-1] + 6)
    if small_pole:
        for i in range(n_wag - 1):
            pole_xs.append(wagon_xs[i] + 6)
    pole_xs = sorted(set(pole_xs))
    for px in pole_xs:
        ents.append(make(data, spec.pole, px, 7, N, role="power"))

    ports: list[Port] = []
    if n_wag == 1:
        wx0 = wagon_xs[0]
        if spec.mode == "unload":
            pts = [(x, 9, W) for x in range(wx0 + 5, 6, -1)]
            ents += _belt_chain(data, spec.belt, pts, "belt")
            ports.append(Port(kind="out", name="out", items=[spec.item], x=7, y=9, d=W,
                              rate=data.belts[spec.belt].items_per_s, external=True))
        else:
            pts = [(x, 9, E) for x in range(7, wx0 + 6)]
            ents += _belt_chain(data, spec.belt, pts, "belt")
            ports.append(Port(kind="in", name="in", items=[spec.item], x=7, y=9, d=E,
                              rate=data.belts[spec.belt].items_per_s, external=True))
    else:
        w0, w1 = wagon_xs[0], wagon_xs[1]
        if spec.mode == "unload":
            pts = [(x, 9, W) for x in range(w0 + 5, 8, -1)]
            pts += [(x, 9, W) for x in range(w1 + 5, w1 - 1, -1)]
            pts += [(w1 - 1, 9, S)]
            pts += [(x, 10, W) for x in range(w1 - 1, 8, -1)]
            ents += _belt_chain(data, spec.belt, pts, "belt")
            ents.append(make(data, splitter, 8, 9, W, role="balance"))
            ents.append(make(data, spec.belt, 7, 9, W, role="belt"))
            ports.append(Port(kind="out", name="out", items=[spec.item], x=7, y=9, d=W,
                              rate=data.belts[spec.belt].items_per_s, external=True))
        else:
            ents.append(make(data, spec.belt, 7, 9, E, role="belt"))
            ents.append(make(data, splitter, 8, 9, E, role="balance"))
            pts = [(x, 9, E) for x in range(9, w0 + 6)]
            pts += [(x, 10, E) for x in range(9, w1 - 1)]
            pts += [(w1 - 1, 10, N)]
            pts += [(x, 9, E) for x in range(w1 - 1, w1 + 6)]
            ents += _belt_chain(data, spec.belt, pts, "belt")
            ports.append(Port(kind="in", name="in", items=[spec.item], x=7, y=9, d=E,
                              rate=data.belts[spec.belt].items_per_s, external=True))

    rear_cx = 13 + 7 * n_wag
    if spec.mode == "unload":
        for lx in (6, rear_cx):
            ents.append(make(data, spec.chest, lx, 2, N, bar=2, role="fuel_chest"))
            ents.append(make(data, spec.inserter, lx, 3, N, role="fuel_ins"))
        north_poles = [8, 15, 22, rear_cx - 1] if n_wag == 2 else [8, 15, rear_cx - 1]
        for px in sorted(set(north_poles)):
            ents.append(make(data, spec.pole, px, 3, N, role="link" if px == 8 else "power"))
    else:
        ents.append(make(data, spec.pole, pole_xs[0], 3, N, role="link"))

    train_local: list[dict[str, object]] = [
        {"name": LOCOMOTIVE, "cx": 6, "cy": 5, "d": W},
        *[{"name": CARGO_WAGON, "cx": 13 + 7 * i, "cy": 5, "d": E} for i in range(n_wag)],
        {"name": LOCOMOTIVE, "cx": rear_cx, "cy": 5, "d": E},
    ]
    rail_exit = {"cx": width - 1, "cy": 5, "d": E}

    if spec.facing == E:
        height = 12
        rot_d = {N: S, S: N, E: W, W: E}
        rot_ents: list[Entity] = []
        for e in ents:
            nx = width - e.x - e.w
            ny = height - e.y - e.h
            nd = e.d if e.name == STRAIGHT_RAIL else rot_d.get(e.d, e.d)
            rot_ents.append(e.model_copy(update={"x": nx, "y": ny, "d": nd}))
        ents = rot_ents
        ports = [p.model_copy(update={"x": width - 1 - p.x, "y": height - 1 - p.y, "d": rot_d[p.d]}) for p in ports]
        train_local = [
            {"name": c["name"], "cx": width - int(c["cx"]), "cy": height - int(c["cy"]), "d": rot_d[int(c["d"])]}
            for c in train_local
        ]
        rail_exit = {"cx": width - int(rail_exit["cx"]), "cy": height - int(rail_exit["cy"]), "d": W}

    for e in ents:
        if e.name in (STRAIGHT_RAIL, TRAIN_STOP):
            assert e.x % 2 == 0 and e.y % 2 == 0, f"铁轨/车站未对齐偶数格: {e}"

    return Layout(
        name=f"train-{spec.mode}-{spec.item}",
        width=width,
        height=height,
        entities=ents,
        ports=ports,
        info={
            "mode": spec.mode,
            "item": spec.item,
            "station": spec.station,
            "wagons": n_wag,
            "facing": spec.facing,
            "rail_exit": rail_exit,
            "train_local": train_local,
        },
    )


def rolling_stock_entities(station_info: dict[str, object], ox: int, oy: int) -> list[Entity]:
    """按车站世界左上角 (ox, oy)（偶数）生成 Phase 2 列车车厢实体（1-N-1 双向编组）。"""
    out: list[Entity] = []
    for c in station_info["train_local"]:  # type: ignore[index]
        cx, cy = ox + int(c["cx"]), oy + int(c["cy"])
        d = int(c["d"])
        w, h = (6, 2) if d in (E, W) else (2, 6)
        out.append(Entity(name=str(c["name"]), x=cx - w // 2, y=cy - h // 2, w=w, h=h, d=d, role="train"))
    return out


class FluidStationSpec(BaseModel):
    """1-N-1 双向流体车站规格（默认 1-2-1：2 节液罐车厢，每节 2 台泵直连 2 座储液罐）。"""

    mode: Literal["load", "unload"]
    fluid: str
    station: str
    wagons: int = Field(default=2, ge=1, le=2)
    facing: Literal[4, 12] = W          # W(12)：车头朝西停站、从东端驶出；E(4)：车头朝东停站、从西端驶出
    pole: str = "small-electric-pole"
    inserter: str = "fast-inserter"
    chest: str = "steel-chest"


def build_fluid_station(spec: FluidStationSpec, data: GameData) -> Layout:
    """生成水平向 1-N-1 双向流体装/卸车站（左上角要求偶数格对齐 2×2 铁轨网格）。

    几何（facing=W，height=12 偶数以便 180° 旋转保持铁轨偶数对齐）：
    - 铁轨中心 cy=5（占 y=4..5），车站 train-stop 在 (2, 2) 朝西；
    - 液罐车厢 i 占 x ∈ [wx0..wx0+5]（wx0=10+7*i），紧贴南侧 y=6..7 放 2 台 1×2 泵（wx0+1 与 wx0+4），
      装液 d=N（泵入车厢）、卸液 d=S（抽出车厢）；
    - y=8..10 放 2 座 3×3 储液罐（d=N，位于 wx0+1 与 wx0+4），NW 接口直连泵南口，SE 接口直连 y=11 汇流总管；
    - 外部流体口在 (7, 11)（unload 朝 W 输出到 (6, 11)；load 朝 E 从 (6, 11) 接管）；
    - facing=E 整体绕 (width, 12) 中心 180° 旋转，3×3 储液罐 d=N→S 仍与泵及北侧总管精确对齐。
    """
    n_wag = spec.wagons
    n_rails = 13 if n_wag == 1 else 16
    width = n_rails * 2
    height = 12
    frole = fluid_role(spec.fluid)

    ents: list[Entity] = []
    for k in range(n_rails):
        ents.append(rail_entity(STRAIGHT_RAIL, 2 * k + 1, 5, E, role="rail"))
    ents.append(Entity(name=TRAIN_STOP, x=2, y=2, w=2, h=2, d=W,
                       station=spec.station, trains_limit=1, role="station"))

    pump_dir = N if spec.mode == "load" else S
    wagon_xs = [10 + 7 * i for i in range(n_wag)]
    for wx0 in wagon_xs:
        for off in (1, 4):
            px = wx0 + off
            ents.append(make(data, PUMP, px, 6, pump_dir, role=frole))
            ents.append(make(data, STORAGE_TANK, px, 8, N, role=frole))
        ents.append(make(data, spec.pole, wx0 + 2, 7, N, role="power"))

    # 南侧 y=11 汇流总管：串联所有储液罐 SE 接口 (wx0+3, 10) / (wx0+6, 10) 并延伸至外部流体口 (7, 11)
    max_tank_se_x = wagon_xs[-1] + 6
    for x in range(7, max_tank_se_x + 1):
        ents.append(make(data, PIPE, x, 11, N, role=frole))

    ports: list[Port] = []
    rate_cap = 2400.0 * n_wag
    if spec.mode == "unload":
        ports.append(Port(kind="out", name="out", items=[spec.fluid], x=7, y=11, d=W,
                          rate=rate_cap, external=True))
    else:
        ports.append(Port(kind="in", name="in", items=[spec.fluid], x=7, y=11, d=E,
                          rate=rate_cap, external=True))

    rear_cx = 13 + 7 * n_wag
    if spec.mode == "unload":
        for lx in (6, rear_cx):
            ents.append(make(data, spec.chest, lx, 2, N, bar=2, role="fuel_chest"))
            ents.append(make(data, spec.inserter, lx, 3, N, role="fuel_ins"))
        north_poles = [7, 13, 19, rear_cx - 1] if n_wag == 2 else [7, 13, rear_cx - 1]
        for px in sorted(set(north_poles)):
            ents.append(make(data, spec.pole, px, 3, N, role="link" if px == 7 else "power"))
    else:
        ents.append(make(data, spec.pole, wagon_xs[0] + 2, 3, N, role="link"))

    train_local: list[dict[str, object]] = [
        {"name": LOCOMOTIVE, "cx": 6, "cy": 5, "d": W},
        *[{"name": FLUID_WAGON, "cx": 13 + 7 * i, "cy": 5, "d": E} for i in range(n_wag)],
        {"name": LOCOMOTIVE, "cx": rear_cx, "cy": 5, "d": E},
    ]
    rail_exit = {"cx": width - 1, "cy": 5, "d": E}

    if spec.facing == E:
        rot_d = {N: S, S: N, E: W, W: E}
        rot_ents: list[Entity] = []
        for e in ents:
            nx = width - e.x - e.w
            ny = height - e.y - e.h
            nd = e.d if e.name == STRAIGHT_RAIL else rot_d.get(e.d, e.d)
            rot_ents.append(e.model_copy(update={"x": nx, "y": ny, "d": nd}))
        ents = rot_ents
        ports = [p.model_copy(update={"x": width - 1 - p.x, "y": height - 1 - p.y, "d": rot_d[p.d]}) for p in ports]
        train_local = [
            {"name": c["name"], "cx": width - int(c["cx"]), "cy": height - int(c["cy"]), "d": rot_d[int(c["d"])]}
            for c in train_local
        ]
        rail_exit = {"cx": width - int(rail_exit["cx"]), "cy": height - int(rail_exit["cy"]), "d": W}

    for e in ents:
        if e.name in (STRAIGHT_RAIL, TRAIN_STOP):
            assert e.x % 2 == 0 and e.y % 2 == 0, f"流体站铁轨/车站未对齐偶数格: {e}"

    return Layout(
        name=f"fluid-train-{spec.mode}-{spec.fluid}",
        width=width,
        height=height,
        entities=ents,
        ports=ports,
        info={
            "mode": spec.mode,
            "fluid": spec.fluid,
            "item": spec.fluid,
            "is_fluid": True,
            "station": spec.station,
            "wagons": n_wag,
            "facing": spec.facing,
            "rail_exit": rail_exit,
            "train_local": train_local,
        },
    )
