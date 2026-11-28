"""货运着陆台（E3）：挂在总线下面，着陆台向轨道上的平台要货（物流请求，从母星轨道进口），
货运舱把货落进着陆台；一个机械臂把货放到传送带上，向北汇入总线成一条车道。

2.1.24 实测：着陆台的物流区第一节设 {物品, min, import_from=母星} 后，停在这颗星轨道上的平台
（暂停、没有航线也行）就把枢纽里的这种物品用货运舱扔下来，直到着陆台里够 min 件；
平台枢纽请求列表里的物品不会给（施工残留的请求也算）。一颗星只能有一个着陆台。

    列 0：(0,4)→(0,0) 向北的传送带，(0,0) 是输出口
    列 1：(1,4) 机械臂从东边的着陆台拿、往西放到带上（只拿这一种物品），(1,3) 小电线杆
    列 2..9、行 1..8：着陆台 8x8
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData
from server.geometry.templates.base import E, N, Layout, Port

PAD = "cargo-landing-pad"
PAD_MIN = 400          # 着陆台里保持多少件（不够就向轨道要）


class LandingSpec(BaseModel):
    item: str
    rate: float = Field(gt=0)
    belt: str = "transport-belt"
    inserter: str = "inserter"
    pole: str = "small-electric-pole"


def build_landing(spec: LandingSpec, data: GameData) -> Layout:
    lay = Layout(name=f"landing:{spec.item}")
    lay.belt_line(data, spec.belt, [(0, y) for y in range(4, -1, -1)], N, role="out")
    lay.place(data, spec.inserter, 1, 4, E, filter=spec.item)
    lay.place(data, spec.pole, 1, 3, N, role="power")
    lay.place(data, PAD, 2, 1, N, role="pad")
    lay.ports.append(Port(kind="out", name="out", items=[spec.item], x=0, y=0, d=N, rate=spec.rate))
    lay.info = {"kind": "landing", "item": spec.item, "rate": spec.rate, "width": 10}
    return lay
