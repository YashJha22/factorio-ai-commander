"""原矿上总线：一列向北的传送带，底部接采矿送料，顶部汇入总线成为一条车道。

给组装机配方直接吃原矿/煤用（手雷要煤、铁轨要石头）。冶炼产线的矿另走自己的送料口，不经过这里。

列：0 传送带（向北）| 1 电线杆（采矿送料拉回电网的锚点）。高 HEIGHT 行。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData, bundled
from server.geometry.templates.base import N, S, Layout, Port

HEIGHT = 4


class RawLaneSpec(BaseModel):
    item: str
    rate: float = Field(gt=0)
    belt: str = "transport-belt"
    pole: str = "small-electric-pole"


def build_raw_lane(spec: RawLaneSpec, data: GameData | None = None) -> Layout:
    data = data or bundled()
    lay = Layout(name=f"raw:{spec.item}")
    lay.belt_line(data, spec.belt, [(0, y) for y in range(HEIGHT - 1, -1, -1)], N, role="feed")
    lay.place(data, spec.pole, 1, 1, role="power")
    lay.ports.append(Port(kind="in", name="in", items=[spec.item], x=0, y=HEIGHT - 1, d=N, rate=spec.rate,
                          external=True))
    lay.ports.append(Port(kind="out", name="out", items=[spec.item], x=0, y=0, d=N, rate=spec.rate))
    cap = data.belts[spec.belt].items_per_s
    if spec.rate > cap + 1e-9:
        lay.warnings.append(f"{spec.item} 需要 {spec.rate:g}/s，超过一条 {spec.belt}（{cap:g}/s）")
    lay.info = {"kind": "raw_lane", "item": spec.item, "rate": spec.rate, "width": 2}
    return lay


class BusExportSpec(BaseModel):
    """总线向外取料口：build_raw_lane 的镜像，从总线取一条物品车道向南送出，供总线外模块（如核电站燃料）接送料带。"""

    item: str
    rate: float = Field(gt=0)
    belt: str = "transport-belt"
    pole: str = "small-electric-pole"


def build_bus_export(spec: BusExportSpec, data: GameData | None = None) -> Layout:
    data = data or bundled()
    lay = Layout(name=f"export:{spec.item}")
    lay.belt_line(data, spec.belt, [(0, y) for y in range(HEIGHT)], S, role="export")
    lay.place(data, spec.pole, 1, 1, role="power")
    lay.ports.append(Port(kind="in", name="in", items=[spec.item], x=0, y=0, d=S, rate=spec.rate))
    lay.ports.append(Port(kind="out", name="out", items=[spec.item], x=0, y=HEIGHT - 1, d=S, rate=spec.rate,
                          external=True))
    lay.info = {"kind": "bus_export", "item": spec.item, "rate": spec.rate, "width": 2}
    return lay
