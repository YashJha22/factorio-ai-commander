"""研究中心链：吃多种科技包（太空科技要 6 种）的研究阵列。

总线的输入口一口一种物品，一条带两侧放两种包又要先分侧，所以不在带上混：每种包一条单独的带，
全部喂给第一台研究中心（上边 3 个口、左边 3 个口，最多 6 种），后面的研究中心排成一排，
相邻两台之间一个机械臂把包从前一台递给后一台（研究中心链，游戏原生支持：机械臂会从研究中心取包放进下一台）。

    列 0..2：左边三条带，从顶上进来向南，分别在第 2、3、4 行向东拐，带尾在第 3 列
    列 4：左边三个机械臂（第 2..4 行），从西边带尾拿、放进第一台
    列 5..7：上边三条带（各 1 格，就是输入口），第 1 行三个机械臂往南放进第一台
    第 2..4 行：研究中心 L0 在列 5..7，L1 在列 9..11 ……，相邻两台之间第 3 行一个机械臂（朝西：从西边那台拿）

    输入口全在第 0 行：上边的在列 5..7，左边的在列 2、1、0（依次对应第 2、3、4 行）。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData
from server.geometry.templates.base import E, N, S, W, Layout, Port

LAB = "lab"
X0, Y0 = 5, 2          # 第一台研究中心左上角
MAX_PACKS = 6


class LabChainSpec(BaseModel):
    labs: int = Field(gt=0, le=40)
    packs: list[str] = Field(min_length=1, max_length=MAX_PACKS)
    rates: dict[str, float] = Field(default_factory=dict)    # 每种包要多少（件/秒）
    belt: str = "transport-belt"
    inserter: str = "inserter"
    chain_inserter: str = "fast-inserter"
    pole: str = "small-electric-pole"
    max_cols: int = Field(default=10, ge=2, le=40, description="单排超过该数量时自动折成二维矩阵（缩短总线宽度与传瓶跳数）")


def build_lab_chain(spec: LabChainSpec, data: GameData) -> Layout:
    bad = [p for p in spec.packs if p not in data.lab_inputs]
    if bad:
        raise ValueError(f"研究中心不吃 {bad}")
    lay = Layout(name="lab_chain")
    top = spec.packs[:3]
    left = spec.packs[3:]
    for j, pack in enumerate(top):
        x = X0 + j
        lay.place(data, spec.belt, x, 0, S, role="in")
        lay.place(data, spec.inserter, x, 1, N)                  # 朝北 = 从北边的带上拿，往南放进研究中心
        lay.ports.append(Port(kind="in", name=pack, items=[pack], x=x, y=0, d=S, rate=spec.rates.get(pack, 0.0)))
    for i, pack in enumerate(left):
        col = X0 - 3 - i                                         # 第 2 行用列 2，第 3 行用列 1，第 4 行用列 0
        row = Y0 + i
        lay.belt_line(data, spec.belt, [(col, y) for y in range(0, row)], S, role="in")
        lay.belt_line(data, spec.belt, [(x, row) for x in range(col, X0 - 1)], E, role="in")
        lay.place(data, spec.inserter, X0 - 1, row, W)           # 朝西 = 从西边带尾拿
        lay.ports.append(Port(kind="in", name=pack, items=[pack], x=col, y=0, d=S, rate=spec.rates.get(pack, 0.0)))
    cols = min(spec.labs, spec.max_cols)
    rows_n = (spec.labs + cols - 1) // cols
    for k in range(spec.labs):
        r, c = divmod(k, cols)
        x = X0 + 4 * c
        y = Y0 + 4 * r
        lay.place(data, LAB, x, y, N)
        if r == 0:
            if c > 0:
                lay.place(data, spec.chain_inserter, x - 1, y + 1, W)   # 第 0 排：从西边那台拿、放进这一台
        else:
            lay.place(data, spec.chain_inserter, x + 1, y - 1, N)       # 后续排：直接从正北那台向下递包（大幅减跳数）
    # 供电：第 0 排沿用原杆位，后续每排在行间 (X0 + 4c - 1, y - 1) 补杆覆盖纵臂与下方研究中心
    occ = lay.occupancy()
    want = [(X0 - 1, Y0 - 1), (X0 - 1, Y0 + 3), (X0 + 3, Y0 - 1)]
    want += [(X0 + 4 * c - 1, Y0) for c in range(1, cols)]
    for r in range(1, rows_n):
        y = Y0 + 4 * r
        row_cols = min(cols, spec.labs - r * cols)
        want += [(X0 + 4 * c - 1, y - 1) for c in range(row_cols)]
    for t in want:
        if t not in occ:
            lay.place(data, spec.pole, t[0], t[1], N, role="power")
            occ = lay.occupancy()
    width = max(e.x + e.w for e in lay.entities)
    lay.info = {"kind": "lab_chain", "labs": spec.labs, "packs": list(spec.packs), "width": width,
                "rows": rows_n, "cols": cols}
    return lay
