"""Space Age 大型采矿机阵列模板（5×5 `big-mining-drill`）。

Factorio 2.1.24 实测参数：
- `big-mining-drill`：5×5，速度 2.5，采矿半径 6.49（13×13 覆盖），矿脉消耗倍率 0.5（50% 省矿），
  耗电 300 kW，4 插件槽，支持 `basic-solid` 与 `hard-solid`（Vulcanus `tungsten-ore`）及 Fulgora `scrap`。
- 朝南 S 放置时，出矿落在正南中格 (x+2, y+5)，东西贯通流体口在 (x-1, y+3) 与 (x+5, y+3)，
  相邻两台间隔 1 列（pitch=6），空列 (x+5, 1) 放供电杆、(x+5, 3) 放串联流体管（采铀矿等需流体矿时）。
"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData, bundled
from server.geometry.templates.base import E, N, S, W, Entity, Layout, Port, Tile
from server.geometry.templates.fluids import PIPE, fluid_role
from server.geometry.templates.sa_machines import add_heat_pipes, ensure_connected_power

BIG_DRILL = "big-mining-drill"
BIG_DRILL_KW = 300.0
BIG_DRILL_SPEED = 2.5
BIG_DRILL_RADIUS = 6.49
BIG_DRILL_DRAIN = 0.5
BELT_ROW = 5


class BigMineSpec(BaseModel):
    resource: str
    drills: int = Field(default=2, gt=0, le=32)
    drill: str = BIG_DRILL
    belt: str = "fast-transport-belt"
    pole: str = "medium-electric-pole"
    modules: list[str] = Field(default_factory=list)
    req_fluid: str | None = None
    fluid_amount: float = 10.0
    aquilo_heat: bool = False


def big_drill_rate(resource: str, data: GameData | None = None) -> float:
    """单台大型采矿机每秒出矿速率（不含采矿产能科技加成）。"""
    data = data or bundled()
    m = data.machine_of(BIG_DRILL)
    spd = m.speed if m else BIG_DRILL_SPEED
    res = data.resources.get(resource)
    if res is None:
        return spd
    amount = sum(a for _, n, a in res.products if n == resource) or 1.0
    return spd / max(res.time, 1e-6) * amount


def big_drills_for(resource: str, rate: float, data: GameData | None = None) -> int:
    return max(1, math.ceil(rate / big_drill_rate(resource, data) - 1e-9))


def big_mining_area(e: Entity, data: GameData | None = None) -> list[Tile]:
    """大型采矿机覆盖的 13×13 格子集合。"""
    r = BIG_DRILL_RADIUS
    if data is not None:
        m = data.machine_of(e.name)
        if m and m.mining_radius:
            r = m.mining_radius
    cx, cy = e.center()
    x0, x1 = math.floor(cx - r), math.ceil(cx + r) - 1
    y0, y1 = math.floor(cy - r), math.ceil(cy + r) - 1
    return [(x, y) for y in range(y0, y1 + 1) for x in range(x0, x1 + 1)]


def build_big_mine(spec: BigMineSpec, data: GameData | None = None) -> Layout:
    """一排 5×5 大型采矿机（pitch=6，朝南出矿到 y=5 收集带），兼容硬矿（钨矿）、废料与需流体矿脉。"""
    data = data or bundled()
    res = data.resources.get(spec.resource)
    req_fluid = spec.req_fluid if spec.req_fluid is not None else (res.fluid if res else None)
    fluid_amt = res.fluid_amount if res else spec.fluid_amount

    lay = Layout(name=f"big_mine:{spec.resource}")
    pitch = 6  # 每台 5×5 之间留 1 列空列用于电杆与流体串联管
    for i in range(spec.drills):
        x = 1 + pitch * i
        lay.place(
            data,
            spec.drill,
            x,
            0,
            S,
            role="drill",
            fluid_in=req_fluid,
            modules=list(spec.modules) if spec.modules else None,
        )
        # 空列放供电杆（Aquilo 需流体采矿时移到传送带南侧 y=6，避免与 y=3 流体管把 (x+5,2) 封死成热管孤岛）
        pole_y = 6 if (spec.aquilo_heat and req_fluid) else 1
        lay.place(data, spec.pole, x + 5, pole_y, N, role="power")
        if req_fluid and i + 1 < spec.drills:
            # 朝南 S 时，东西贯通流体口在 y=3 → 用一节管道直接串通相邻大型采矿机
            lay.place(data, PIPE, x + 5, 3, role=fluid_role(req_fluid))

    # 西侧补一根电线杆确保第一台大型采矿机完整覆盖
    lay.place(data, spec.pole, 0, 6 if (spec.aquilo_heat and req_fluid) else 1, N, role="power")

    east = 1 + pitch * (spec.drills - 1) + 2
    lay.belt_line(data, spec.belt, [(x, BELT_ROW) for x in range(east, -1, -1)], W, role="mine")
    rate = spec.drills * big_drill_rate(spec.resource, data)
    lay.ports.append(Port(kind="out", name="out", items=[spec.resource], x=0, y=BELT_ROW, d=W, rate=rate))

    fluid_rate = 0.0
    if req_fluid:
        fluid_rate = rate * (fluid_amt / 10.0)
        lay.place(data, PIPE, 0, 3, role=fluid_role(req_fluid))
        lay.ports.append(
            Port(kind="in", name="fluid", items=[req_fluid], x=0, y=3, d=E, rate=fluid_rate, external=True)
        )

    ensure_connected_power(lay, data, spec.pole)
    if spec.aquilo_heat:
        lay = add_heat_pipes(lay, data)

    lay.info.update(
        {
            "kind": "sa_big_mine",
            "resource": spec.resource,
            "drill": spec.drill,
            "drills": spec.drills,
            "resource_drain": BIG_DRILL_DRAIN,
            "rate": round(rate, 3),
            "power_kw": spec.drills * BIG_DRILL_KW,
            **({"fluid": req_fluid, "fluid_rate": round(fluid_rate, 3)} if req_fluid else {}),
        }
    )
    return lay
