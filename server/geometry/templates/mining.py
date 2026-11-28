"""采矿场：一排电动采矿机单侧出矿到一条收集带，矿只落在靠采矿机那一侧的车道上。

本地坐标（朝向 0：采矿机在北、带子向西流）：
    第 0..2 行：采矿机（3x3，朝南出矿），第 0、2、4… 台后面空一列放电线杆（第 1 行），
              一根杆子左右各贴一台，正好覆盖；
    第 3 行：收集带，从最东边那台采矿机的出矿列一路向西到 x=0；
    出口在 (0, 3)，物品流向 (-1, 3)。
小电线杆供电半径 2.5：放在空列中间，左右两台采矿机都覆盖到；杆距 7 格，不超过导线长度 7.5。

orient(lay, k, flip) 把本地布局旋转 k 个 90°（顺时针）并可左右镜像，选址时 8 个朝向都试。
采矿机的采矿范围 5x5（半径 2.49）里只能有目标矿，混进别的矿会一起采上带。
"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData, bundled
from server.geometry.templates.base import E, N, S, W, Entity, Layout, Port, Tile
from server.geometry.templates.fluids import PIPE, fluid_role

DRILL_KW = {"electric-mining-drill": 90.0}   # 导出数据里没有采矿机功率，取原版值
BELT_ROW = 3


class MineSpec(BaseModel):
    resource: str
    drills: int = Field(gt=0)
    drill: str = "electric-mining-drill"
    belt: str = "transport-belt"
    pole: str = "small-electric-pole"


def drill_rate(resource: str, drill: str = "electric-mining-drill", data: GameData | None = None) -> float:
    """单台采矿机每秒出矿（不算采矿产能加成，偏保守）。"""
    data = data or bundled()
    res = data.resources[resource]
    amount = sum(a for _, n, a in res.products if n == resource) or 1.0
    m = data.machine_of(drill)
    if m is None:
        raise KeyError(drill)
    return m.speed / res.time * amount


def drills_for(resource: str, rate: float, drill: str = "electric-mining-drill", data: GameData | None = None) -> int:
    return max(1, math.ceil(rate / drill_rate(resource, drill, data) - 1e-9))


def drill_x(i: int) -> int:
    """第 i 台采矿机左上角的 x：第 0、2、4… 台后面空一列。"""
    return 1 + 3 * i + (i + 1) // 2


def build_mine(spec: MineSpec, data: GameData | None = None) -> Layout:
    data = data or bundled()
    m = data.machine_of(spec.drill)
    if m is None or m.energy != "electric":
        raise ValueError("采矿场模板只支持电动采矿机")
    res = data.resources[spec.resource]
    req_fluid = res.fluid
    lay = Layout(name=f"mine:{spec.resource}")
    for i in range(spec.drills):
        x = drill_x(i)
        lay.place(data, spec.drill, x, 0, S, role="drill", fluid_in=req_fluid)
        if i % 2 == 0:
            if req_fluid:
                # 铀矿等需流体采矿机：电线杆挪到第 0 行，第 1 行空列放一节管道串联相邻两台采矿机的侧向流体口
                lay.place(data, spec.pole, x + 3, 0, role="power")
                if i + 1 < spec.drills:
                    lay.place(data, PIPE, x + 3, 1, role=fluid_role(req_fluid))
            else:
                lay.place(data, spec.pole, x + 3, 1, role="power")
    east = drill_x(spec.drills - 1) + 1
    lay.belt_line(data, spec.belt, [(x, BELT_ROW) for x in range(east, -1, -1)], W, role="mine")
    rate = spec.drills * drill_rate(spec.resource, spec.drill, data)
    lay.ports.append(Port(kind="out", name="out", items=[spec.resource], x=0, y=BELT_ROW, d=W, rate=rate))
    fluid_rate = 0.0
    if req_fluid:
        fluid_rate = rate * (res.fluid_amount / 10.0)
        # 入口短管放在最西采矿机西侧 (0,1)，外部管线从 (-1,1) 接上来，不贴采矿机本体
        lay.place(data, PIPE, 0, 1, role=fluid_role(req_fluid))
        lay.ports.append(Port(kind="in", name="fluid", items=[req_fluid], x=0, y=1, d=E, rate=fluid_rate,
                              external=True))
    lay.info = {"kind": "mine", "resource": spec.resource, "drills": spec.drills, "rate": rate,
                "power_kw": spec.drills * DRILL_KW.get(spec.drill, 0.0),
                **({"fluid": req_fluid, "fluid_rate": fluid_rate} if req_fluid else {})}
    return lay


def mining_area(e: Entity, data: GameData) -> list[Tile]:
    """采矿机覆盖的格子（以实体中心为圆心、边长 2r 的正方形）。"""
    m = data.machine_of(e.name)
    r = (m.mining_radius if m is not None else 0.0) or 0.0
    cx, cy = e.center()
    x0, x1 = math.floor(cx - r), math.ceil(cx + r) - 1
    y0, y1 = math.floor(cy - r), math.ceil(cy + r) - 1
    return [(x, y) for y in range(y0, y1 + 1) for x in range(x0, x1 + 1)]


# ---- 朝向变换 ----

def _rot_dir(d: int, k: int, flip: bool) -> int:
    if flip and d in (E, W):
        d = W if d == E else E
    return (d + 4 * k) % 16


def _rot_pt(x: float, y: float, k: int, flip: bool) -> tuple[float, float]:
    if flip:
        x = -x
    for _ in range(k % 4):
        x, y = -y, x          # 顺时针 90°（y 轴朝下）
    return x, y


def _rot_rect(x: int, y: int, w: int, h: int, k: int, flip: bool) -> tuple[int, int, int, int]:
    pts = [_rot_pt(px, py, k, flip) for px, py in ((x, y), (x + w, y), (x, y + h), (x + w, y + h))]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return int(min(xs)), int(min(ys)), int(max(xs) - min(xs)), int(max(ys) - min(ys))


def orient(lay: Layout, k: int, flip: bool = False) -> Layout:
    """旋转 k×90°（顺时针）并可先左右镜像。实体包围盒、朝向、端口一起变换。"""
    out = Layout(name=lay.name, warnings=list(lay.warnings), info=dict(lay.info))
    for e in lay.entities:
        x, y, w, h = _rot_rect(e.x, e.y, e.w, e.h, k, flip)
        d = e.d if (e.role == "power" or e.name == PIPE) else _rot_dir(e.d, k, flip)      # 电线杆和普通管道没有朝向
        out.entities.append(e.model_copy(update={"x": x, "y": y, "w": w, "h": h, "d": d}))
    for p in lay.ports:
        x, y, _, _ = _rot_rect(p.x, p.y, 1, 1, k, flip)
        out.ports.append(p.model_copy(update={"x": x, "y": y, "d": _rot_dir(p.d, k, flip)}))
    return out


ORIENTATIONS: list[tuple[int, bool]] = [(k, f) for k in range(4) for f in (False, True)]


def left_of(d: int) -> int:
    return (d - 4) % 16


def right_of(d: int) -> int:
    return (d + 4) % 16
