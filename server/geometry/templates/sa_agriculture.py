"""Gleba 农业塔种植园模板（3×3 `agricultural-tower`，7×7 地块网格 + 种子回喂 + 腐败清理）。

Factorio 2.1.24 实测参数：
- `agricultural-tower`：3×3，耗电 100 kW，Aquilo 防冻 100 kW，工作气压 1000..2000（Nauvis / Gleba）。
- `radius = 3` → 周围 7×7 个 3×3 地块（21×21 格，去掉中心塔共 47 块种植地），
  种植 `yumako-tree`（产出 50 `yumako`，生长期 300s）或 `jellystem`（产出 50 `jellynut`，生长期 300s），
  满地块单塔理论产出 ≈ 47 × 50 / 300 = 7.83 果实/秒（按保守利用率 60% 估算约 4.7 果实/秒）。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData, bundled
from server.geometry.templates.base import E, N, S, W, Layout, Port
from server.geometry.templates.sa_machines import add_heat_pipes, ensure_connected_power

AG_TOWER = "agricultural-tower"
AG_TOWER_KW = 100.0
PLOTS_PER_TOWER = 47
FRUIT_PER_HARVEST = 50.0
GROWTH_S = 300.0

CROP_META: dict[str, dict[str, str]] = {
    "yumako": {
        "fruit": "yumako",
        "seed": "yumako-seed",
        "plant": "yumako-tree",
        "soil": "artificial-yumako-soil",
        "overgrowth": "overgrowth-yumako-soil",
    },
    "jellynut": {
        "fruit": "jellynut",
        "seed": "jellynut-seed",
        "plant": "jellystem",
        "soil": "artificial-jellynut-soil",
        "overgrowth": "overgrowth-jellynut-soil",
    },
    "wood": {
        "fruit": "wood",
        "seed": "tree-seed",
        "plant": "tree-plant",
        "soil": "landfill",
        "overgrowth": "landfill",
    },
}


class AgFarmSpec(BaseModel):
    crop: Literal["yumako", "jellynut", "wood"] = "yumako"
    towers: int = Field(default=2, gt=0, le=16)
    belt: str = "fast-transport-belt"
    inserter: str = "fast-inserter"
    pole: str = "big-electric-pole"
    compact: bool = False          # True 时用 9 格紧凑间距（测试/小块土壤），默认 21 格无重叠全覆盖
    aquilo_heat: bool = False


def ag_tower_rate(crop: str = "yumako", utilization: float = 0.6) -> float:
    """单座农业塔保守果实产出速率（件/秒）。"""
    per_harvest = 4.0 if crop == "wood" else FRUIT_PER_HARVEST
    growth = 600.0 if crop == "wood" else GROWTH_S
    return PLOTS_PER_TOWER * utilization * per_harvest / growth


def build_ag_farm(spec: AgFarmSpec, data: GameData | None = None) -> Layout:
    """构建 Gleba 农业塔种植线：种子输入带 + 果实收集带 + 腐败物优先清理带 + 全程连通电网。"""
    data = data or bundled()
    meta = CROP_META[spec.crop]
    fruit = meta["fruit"]
    seed = meta["seed"]

    lay = Layout(name=f"ag_farm:{spec.crop}")
    belt = spec.belt
    pitch = 9 if spec.compact else 21
    txs = [3 + pitch * k for k in range(spec.towers)]
    last_tx = txs[-1]
    ty = 3  # 农业塔 3×3 占 y=3..5

    fruit_rate = spec.towers * ag_tower_rate(spec.crop)
    seed_rate = fruit_rate / (4.0 if spec.crop == "wood" else FRUIT_PER_HARVEST) * 1.1

    # 1) 北侧种子输入带（y=1 东行，(1,0) 入口，种子由本地果泥/果浆加工回喂，不上总线）
    lay.place(data, belt, 1, 0, S, role="in")
    lay.belt_line(data, belt, [(x, 1) for x in range(1, last_tx + 2)], E, role="in")
    lay.ports.append(
        Port(kind="in", name="in_seed", items=[seed], x=1, y=0, d=S, external=True, rate=round(seed_rate, 3))
    )

    # 2) 南侧果实收集带（y=7 西行至 x=0 北出）+ 腐败清理带（y=9 东行外部排污口）
    lay.belt_line(data, belt, [(x, 7) for x in range(last_tx + 2, 0, -1)], W, role="out")
    lay.belt_line(data, belt, [(0, y) for y in range(7, -1, -1)], N, role="out")
    lay.ports.append(Port(kind="out", name="out", items=[fruit], x=0, y=0, d=N, rate=round(fruit_rate, 3)))

    spoil_end_x = last_tx + 5
    lay.belt_line(data, belt, [(x, 9) for x in range(txs[0] + 4, spoil_end_x + 1)], E, role="spoilage")
    lay.ports.append(
        Port(kind="out", name="out_spoilage", items=["spoilage"], x=spoil_end_x, y=9, d=E, external=True, rate=0.2)
    )

    # 3) 农业塔本体、种子进料臂、果实出料臂、腐败清理臂及跨距供电杆
    # 农业塔附近用中电杆供电，间距 21 格时中间用大电杆/中电杆桥接
    local_pole = "medium-electric-pole" if "medium-electric-pole" in data.poles else spec.pole
    bridge_pole = spec.pole if spec.pole in data.poles else local_pole
    for idx, tx in enumerate(txs):
        lay.place(data, AG_TOWER, tx, ty, N, smelts=fruit, role="ag-tower")
        # 北侧种子进料臂：(tx+1, 2) 朝北抓 y=1 种子带放进塔内
        lay.place(data, spec.inserter, tx + 1, 2, N, filter=seed, role="in")
        # 南侧果实出料臂：(tx+1, 6) 朝北从塔内抓果实放到 y=7 果实带
        lay.place(data, spec.inserter, tx + 1, 6, N, filter=fruit, role="out")
        # 东侧腐败清理臂：(tx+3, 5) 朝西抓腐败物到 (tx+4, 5) 地下带钻过 y=7 果实带落入 y=9 腐败带
        lay.place(
            data,
            spec.inserter,
            tx + 3,
            5,
            W,
            filter="spoilage",
            spoil_priority="spoiled-first",
            role="spoilage",
        )
        ug = data.underground_for(belt)
        lay.place(data, belt, tx + 4, 5, S, role="spoilage")
        lay.place(data, ug, tx + 4, 6, S, ug="input", role="spoilage")
        lay.place(data, ug, tx + 4, 8, S, ug="output", role="spoilage")
        # 塔旁供电杆（覆盖 3×3 塔及北/南/东三台机械臂）
        lay.place(data, local_pole, tx + 3, 2, N, role="power")
        lay.place(data, local_pole, tx + 3, 6, N, role="power")
        # 若间距大于导线长度，在相邻两塔中间放一根桥接大电杆（完全位于腐败带南侧 y=10）
        if idx + 1 < len(txs):
            mid_x = (tx + txs[idx + 1]) // 2
            lay.place(data, bridge_pole, mid_x, 10, N, role="power")

    ensure_connected_power(lay, data, local_pole)
    if spec.aquilo_heat:
        lay = add_heat_pipes(lay, data)

    w, h = lay.size()
    lay.info.update(
        {
            "kind": "sa_ag_farm",
            "crop": spec.crop,
            "fruit": fruit,
            "seed": seed,
            "soil_tile": meta["soil"],
            "overgrowth_tile": meta["overgrowth"],
            "towers": spec.towers,
            "plots": spec.towers * PLOTS_PER_TOWER,
            "rate": round(fruit_rate, 3),
            "power_kw": spec.towers * AG_TOWER_KW,
            "width": w,
            "height": h,
        }
    )
    return lay
