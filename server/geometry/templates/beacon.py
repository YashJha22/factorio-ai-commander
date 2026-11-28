"""插件塔（阶段 D3）：覆盖判定、单机合成效果计算，以及给已建 AI 产线就地补摆插件塔。

2.1.24 原型实测（Windows 测试服探针确认）：
- 插件塔 3×3，恒定耗电 480 kW，2 个插件槽，只收速度 / 节能插件（不收产能、品质）；
- 作用范围往四周外扩 3 格（9×9 框：[bx-3, bx+6) × [by-3, by+6)），与 3×3 机器之间最多隔 2 格空地；
- 传递效率 1.5 × profile[n]（n 是同时盖住这台机器的插件塔座数，profile ≈ 1/√n：1 座 1.5×、2 座各 1.06065× 合计 2.1213×、
  4 座各 0.75× 合计 3.0×）；
- 没有插件槽的机器（assembling-machine-1、石炉、钢炉）不吃插件塔加成。
"""

from __future__ import annotations


from server.rules.gamedata import BEACON, BEACON_KW, BEACON_REACH, BEACON_SLOTS, Effect, GameData
from server.geometry.templates.base import N, POLES, Entity, Tile, make



def beacon_covers(bx: int, by: int, ent: Entity) -> bool:
    """左上角在 (bx, by) 的 3×3 插件塔能不能盖住实体 ent（9×9 范围正面积重叠）。"""
    return (ent.x < bx + 3 + BEACON_REACH and ent.x + ent.w > bx - BEACON_REACH
            and ent.y < by + 3 + BEACON_REACH and ent.y + ent.h > by - BEACON_REACH)


def beacons_covering(ent: Entity, beacons: list[Entity], data: GameData) -> list[list[str]]:
    """盖住 ent 的所有有效插件塔的插件列表。ent 不吃插件塔时返回 []。"""
    if data.machine_of(ent.name) is None or not data.can_beacon(ent.name):
        return []
    out: list[list[str]] = []
    for b in beacons:
        if b.name == BEACON and b.modules and beacon_covers(b.x, b.y, ent):
            out.append([m for m in b.modules if m])
    return [ms for ms in out if ms]


def entity_effect(ent: Entity, beacons: list[Entity], data: GameData) -> Effect:
    """布局内单台机器算上自身插件和周围插件塔后的合计效果。"""
    bmods = beacons_covering(ent, beacons, data)
    return data.effect(ent.modules, ent.name if data.machine_of(ent.name) is not None else None, ent.recipe or ent.smelts,
                       beacon_modules=bmods or None, beacons=len(bmods))


def _pole_covers(pole: Entity, box: tuple[int, int, int, int], data: GameData) -> bool:
    sd = data.poles[pole.name].supply_distance
    cx, cy = pole.center()
    return box[0] < cx + sd and box[2] > cx - sd and box[1] < cy + sd and box[3] > cy - sd


def _wire_ok(a: Entity, b: Entity, data: GameData) -> bool:
    reach = min(data.poles[a.name].wire_distance, data.poles[b.name].wire_distance)
    ax, ay = a.center()
    bx, by = b.center()
    return (ax - bx) ** 2 + (ay - by) ** 2 <= reach * reach + 1e-9


