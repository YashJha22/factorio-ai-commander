"""全星球改地形规划（Nauvis / Vulcanus / Fulgora / Gleba / Aquilo / Space Platform）：
总线往东碰上跨不过去的宽湖、岩浆、油海、氨海、可融化冰面、悬崖带时，按星球自动挑选合法覆盖材料并排入计划。

各星球覆盖规则（经 2.1.24 实机验证）：
- Nauvis   : 水格（~）→ `landfill`；悬崖 → `cliff-explosives`
- Vulcanus : 岩浆（L/~）→ `foundation`；悬崖 → `cliff-explosives`
- Fulgora  : 浅/深油海（O/D/~）→ `foundation`（高架铁路桥墩可直接跨越浅油海 O，无需填海）
- Gleba    : 水/湿地（~/W）→ `landfill`；农田湿地 → `artificial-*-soil` / `overgrowth-*-soil`
- Aquilo   : 氨海/碎冰（I/~）→ `ice-platform` 再盖 `concrete`（或 `refined-concrete`）；
             已有可融化冰面（M：`ice-rough`/`ice-smooth`/`ice-platform`）→ 直接盖 `concrete`
             （严禁使用 `stone-brick`，它与 `meltable` 层冲突！）
- Platform : 虚空 → `space-platform-foundation`
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from server.rules.gamedata import lua_list
from server.rules.surface_ctx import canonical_planet, planet_profile


FILL_ITEM = "landfill"
BOOM_ITEM = "cliff-explosives"
FOUNDATION_ITEM = "foundation"
ICE_PLATFORM_ITEM = "ice-platform"
CONCRETE_ITEM = "concrete"
REFINED_CONCRETE_ITEM = "refined-concrete"
SPACE_FOUNDATION_ITEM = "space-platform-foundation"

FILL_MAX = 4000          # 一份计划最多填这么多格（一格一个填海材料 = 50 石头；4000 格 = 20 万石头）
SPAN_MAX = 300           # 一段障碍最宽这么多列（再宽就是在湖上修路了，换原点更划算）
LOOK_MAX = 1500          # 往东最多看这么远
MARGIN = 30              # 预估的总线东延再多看这么多列（槽位撞上别的东西会再往东挪）
SLOT_ROWS = 10           # 产线槽位往南看这么多行（有水 / 悬崖的列产线放不下）
MERGE = 3                # 两段障碍之间不到这么多列就并成一段（放不下“出口 + 入口”，和穿越段同一规则）

LIQUID_CHARS: frozenset[str] = frozenset({"~", "L", "O", "D", "I", "W"})
MELTABLE_CHARS: frozenset[str] = frozenset({"M"})
RAIL_SUPPORT_LIQUID_CHARS: frozenset[str] = frozenset({"O", "I"})
BLOCK_CHARS: frozenset[str] = LIQUID_CHARS | MELTABLE_CHARS | frozenset({"X", "H"})

_TILE_LABELS: dict[str, str] = {
    FILL_ITEM: "填海材料",
    FOUNDATION_ITEM: "地基(foundation)",
    ICE_PLATFORM_ITEM: "冰台(ice-platform)",
    CONCRETE_ITEM: "混凝土(concrete)",
    REFINED_CONCRETE_ITEM: "强化混凝土(refined-concrete)",
    SPACE_FOUNDATION_ITEM: "太空平台地基",
}

_GLEBA_SOILS: dict[tuple[str, bool], str] = {
    ("yumako", False): "artificial-yumako-soil",
    ("yumako", True): "overgrowth-yumako-soil",
    ("jellynut", False): "artificial-jellynut-soil",
    ("jellynut", True): "overgrowth-jellynut-soil",
}


def cover_for_char(ch: str, surface: str = "nauvis", concrete_item: str = CONCRETE_ITEM) -> tuple[str | None, str | None]:
    """按栅格字符与所在星球返回 `(基础填海物品, 二层防融化覆盖物品)`。"""
    if concrete_item == "stone-brick":
        raise ValueError("Aquilo 可融化冰面只能铺 concrete / refined-concrete，stone-brick 与 meltable 层冲突")
    if ch == "L":
        return (FOUNDATION_ITEM, None)
    if ch in ("O", "D"):
        return (FOUNDATION_ITEM, None)
    if ch == "I":
        return (ICE_PLATFORM_ITEM, concrete_item)
    if ch == "M":
        return (None, concrete_item)
    if ch == "W":
        return (FILL_ITEM, None)
    if ch == "~":
        prof = planet_profile(surface)
        fill = prof.fill_tile or FILL_ITEM
        overlay = concrete_item if prof.overlay_tile else None
        return (fill, overlay)
    return (None, None)


def agriculture_soil_for(tile_name: str, overgrowth: bool = False) -> str | None:
    """Gleba 湿地农田土壤选择：按湿地名映射到人工土 / 疯长土，非农田湿地返回 landfill。"""
    t = (tile_name or "").lower()
    if "yumako" in t:
        return _GLEBA_SOILS[("yumako", overgrowth)]
    if "jellynut" in t or "jelly" in t:
        return _GLEBA_SOILS[("jellynut", overgrowth)]
    if t.startswith("wetland-"):
        return FILL_ITEM
    return None


def planet_terrain_plan(
    surface: str,
    grid_tiles: dict[tuple[int, int], str],
    cliffs: list[tuple[float, float]] | None = None,
    *,
    concrete_item: str = CONCRETE_ITEM,
    prefer_elevated_rail: bool = False,
) -> dict[str, Any]:
    """全星球通用区域改地形规划器（支持 5 行星 + 太空平台）。

    - `grid_tiles`: `{(x, y): ch}`，ch 来自 `scan_area(extended=True)`（`~`/`L`/`O`/`D`/`I`/`M`/`W`）
    - `prefer_elevated_rail=True` 时，可放高架桥墩的浅油海(`O`)与氨海(`I`)记为 `rail_support_tiles`、跳过昂贵填海
    - 返回 `bom`、`fill_by_item`、`overlay_tiles`、`rail_support_tiles`、`stages`（可直接传给 Mod `terraform`）。
    """
    if concrete_item == "stone-brick":
        raise ValueError("Aquilo 可融化冰面只能铺 concrete / refined-concrete，不能使用 stone-brick")
    planet = canonical_planet(surface)
    fill_by_item: dict[str, list[tuple[int, int]]] = {}
    overlay_only: list[tuple[int, int]] = []
    two_stage_overlay: list[tuple[int, int]] = []
    rail_support_tiles: list[tuple[int, int]] = []

    for pos, ch in sorted(grid_tiles.items()):
        if prefer_elevated_rail and ch in RAIL_SUPPORT_LIQUID_CHARS:
            rail_support_tiles.append(pos)
            continue
        fill, overlay = cover_for_char(ch, surface, concrete_item=concrete_item)
        if fill:
            fill_by_item.setdefault(fill, []).append(pos)
            if overlay:
                two_stage_overlay.append(pos)
        elif overlay:
            overlay_only.append(pos)

    bom: dict[str, int] = {}
    for item, pts in sorted(fill_by_item.items()):
        if pts:
            bom[item] = bom.get(item, 0) + len(pts)
    total_overlay = len(overlay_only) + len(two_stage_overlay)
    if total_overlay:
        bom[concrete_item] = bom.get(concrete_item, 0) + total_overlay
    cliff_list = list(cliffs or [])
    if cliff_list:
        bom[BOOM_ITEM] = len(cliff_list)

    stages: list[dict[str, Any]] = []
    for item, pts in sorted(fill_by_item.items()):
        st: dict[str, Any] = {"tile_item": item, "tiles": [list(t) for t in pts]}
        if item == ICE_PLATFORM_ITEM:
            st["overlay_item"] = concrete_item
        stages.append(st)
    if overlay_only:
        stages.append({"tile_item": concrete_item, "overlay_item": concrete_item,
                       "overlay_tiles": [list(t) for t in overlay_only], "tiles": []})
    if cliff_list:
        if stages:
            stages[0]["cliffs"] = [list(c) for c in cliff_list]
        else:
            stages.append({"tiles": [], "cliffs": [list(c) for c in cliff_list]})

    return {
        "surface": surface,
        "planet": planet,
        "bom": dict(sorted(bom.items())),
        "fill_by_item": fill_by_item,
        "overlay_tiles": overlay_only,
        "two_stage_tiles": two_stage_overlay,
        "rail_support_tiles": rail_support_tiles,
        "cliffs": cliff_list,
        "stages": stages,
    }


class Span(BaseModel):
    a: int
    b: int                                     # 含两端
    water: list[tuple[int, int]] = Field(default_factory=list)
    meltable: list[tuple[int, int]] = Field(default_factory=list)  # Aquilo 可融化冰面（需铺 concrete）
    cliffs: list[tuple[float, float]] = Field(default_factory=list)
    other: list[tuple[int, int]] = Field(default_factory=list)     # 既不是可填地块也不是悬崖的硬障碍（虫巢、没生成的区块…）
    human: bool = False                        # 压到玩家建筑：不拆
    tile_item: str = FILL_ITEM
    overlay_item: str | None = None
    fill_by_item: dict[str, list[tuple[int, int]]] = Field(default_factory=dict)

    @property
    def width(self) -> int:
        return self.b - self.a + 1


class Survey(BaseModel):
    rows: tuple[int, int]                      # 车道带 + 走廊：[y0, y1)
    x0: int
    x1: int
    span_max: int                              # 地下穿越能跨的最大宽度
    wide: list[Span] = Field(default_factory=list)
    surface: str = "nauvis"
    tile_item: str = FILL_ITEM
    overlay_item: str | None = None

    @property
    def fill(self) -> int:
        return sum(len(s.water) for s in self.wide)

    @property
    def concrete(self) -> int:
        return sum(len(s.meltable) + (len(s.water) if s.overlay_item else 0) for s in self.wide)

    @property
    def booms(self) -> int:
        return sum(len(s.cliffs) for s in self.wide)

    def bom(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for s in self.wide:
            if s.fill_by_item:
                for it, pts in s.fill_by_item.items():
                    if pts:
                        out[it] = out.get(it, 0) + len(pts)
            elif s.water:
                out[s.tile_item] = out.get(s.tile_item, 0) + len(s.water)
            ov = len(s.meltable) + (len(s.water) if s.overlay_item else 0)
            if ov:
                ov_it = s.overlay_item or CONCRETE_ITEM
                out[ov_it] = out.get(ov_it, 0) + ov
            if s.cliffs:
                out[BOOM_ITEM] = out.get(BOOM_ITEM, 0) + len(s.cliffs)
        return dict(sorted(out.items()))

    def problem(self) -> str:
        """跨不过去、也不该填的原因；没有返回空串。"""
        for s in self.wide:
            if s.human:
                return f"x {s.a}..{s.b} 的障碍段里有玩家建筑，不拆，换总线原点"
            if s.other:
                x, y = s.other[0]
                return (f"x {s.a}..{s.b} 的障碍段里有填不平、炸不掉的东西（例 ({x},{y})：虫巢、别的阵营建筑或没生成的区块），"
                        "先清掉或换总线原点")
            if s.width > SPAN_MAX:
                return f"x {s.a}..{s.b} 宽 {s.width} 格的湖 / 悬崖带，超过 {SPAN_MAX} 格，在湖上修路不划算，换总线原点"
        total_tiles = self.fill + sum(len(s.meltable) for s in self.wide)
        if total_tiles > FILL_MAX:
            if self.tile_item == FILL_ITEM:
                return f"要填 {self.fill} 格（{self.fill} 个填海材料 = {self.fill * 50} 石头），超过上限 {FILL_MAX}，换总线原点"
            return f"要改地形 {total_tiles} 格，超过上限 {FILL_MAX}，换总线原点"
        return ""

    def text(self) -> str:
        parts = []
        for s in self.wide:
            what = []
            if s.water:
                if s.tile_item == FILL_ITEM:
                    what.append(f"填 {len(s.water)} 格水")
                else:
                    what.append(f"铺 {len(s.water)} 格 {_TILE_LABELS.get(s.tile_item, s.tile_item)}")
            if s.meltable or (s.water and s.overlay_item):
                ov_n = len(s.meltable) + (len(s.water) if s.overlay_item else 0)
                what.append(f"盖 {ov_n} 格 {s.overlay_item or CONCRETE_ITEM}")
            if s.cliffs:
                what.append(f"炸 {len(s.cliffs)} 处悬崖")
            parts.append(f"x {s.a}..{s.b} 宽 {s.width} 格（{'、'.join(what) or '无'}）")
        return "；".join(parts)


