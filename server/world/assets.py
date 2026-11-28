"""L3 资产归属账本（AssetLedger）：追踪 AI 实体与玩家实体归属，强制 C1 安全零破坏不变式。"""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any, Literal

from pydantic import BaseModel, Field

from server.core.utils import Box, CommandError, Tile
from server.rules.gamedata import bundled


class AssetOwnershipError(CommandError):
    """违反 C1 安全零破坏不变式：变更或拆除目标命中了玩家建筑。"""


class AssetRecord(BaseModel):
    """已登记实体的所有权、档位、插件与限速器元数据。"""

    asset_id: str
    name: str
    x: int
    y: int
    w: int = Field(default=1, ge=1)
    h: int = Field(default=1, ge=1)
    owner: Literal["ai", "player"] = "ai"
    district_id: str = ""
    module_id: str = ""
    tier: str = ""
    modules: list[str] = Field(default_factory=list)
    meter_config: dict[str, Any] | None = None
    tap_authorized: bool = False  # 仅玩家显式 [TAP] 标记授权紧邻玩家箱/带的取料接口（仍严禁踩玩家格与 [NO_AI]）

    def tiles(self) -> set[Tile]:
        return {(self.x + dx, self.y + dy) for dx in range(self.w) for dy in range(self.h)}


def entities_to_asset_records(
    entities: Iterable[Any],
    *,
    owner: Literal["ai", "player"] = "ai",
    district_id: str = "",
    module_id: str = "",
    prefix: str = "ai",
    tap_authorized: bool = False,
) -> list[AssetRecord]:
    """将 L4 Entity 或字典规格列表转换为幂等可落盘的 L3 AssetRecord 列表（不导入 L4 模块）。"""
    gd = bundled()
    out: list[AssetRecord] = []
    seen: set[str] = set()
    for ent in entities:
        if isinstance(ent, dict):
            name = str(ent.get("name") or ent.get("n") or "").strip()
            if not name:
                continue
            pos = ent.get("position")
            has_pos_dict = isinstance(pos, dict)
            raw_x = pos.get("x", ent.get("x", 0)) if has_pos_dict else ent.get("x", 0)
            raw_y = pos.get("y", ent.get("y", 0)) if has_pos_dict else ent.get("y", 0)
            raw_w = ent.get("w")
            raw_h = ent.get("h")
            if raw_w and raw_h:
                w = max(1, int(raw_w))
                h = max(1, int(raw_h))
            else:
                sw, sh = gd.size_of(name) if name in gd.sizes else (1, 1)
                raw_d = ent.get("d", ent.get("dir", ent.get("direction", 0)))
                if raw_d in (4, 12, "E", "W") and sw != sh:
                    sw, sh = sh, sw
                w = max(1, int(raw_w)) if raw_w else max(1, int(sw))
                h = max(1, int(raw_h)) if raw_h else max(1, int(sh))
            # 规格字典若传中心坐标（精简 spec 含 "n" 无 "name"，或含 Factorio position 字典），折算回整数左上角
            is_center = ("n" in ent and "name" not in ent) or has_pos_dict
            if is_center:
                x = int(math.floor(float(raw_x) - w / 2.0 + 1e-6))
                y = int(math.floor(float(raw_y) - h / 2.0 + 1e-6))
            else:
                x = int(math.floor(float(raw_x)))
                y = int(math.floor(float(raw_y)))
            mods = [str(m) for m in (ent.get("modules") or ent.get("mo") or []) if m]
            margin_val = ent.get("margin") if "margin" in ent else ent.get("m")
        else:
            name = str(getattr(ent, "name", "") or "").strip()
            if not name:
                continue
            x = int(getattr(ent, "x", 0))
            y = int(getattr(ent, "y", 0))
            w = max(1, int(getattr(ent, "w", 1) or 1))
            h = max(1, int(getattr(ent, "h", 1) or 1))
            mods = [str(m) for m in (getattr(ent, "modules", None) or []) if m]
            margin_val = getattr(ent, "margin", None)
        aid = f"{prefix}:{name}:{x}:{y}"
        if aid in seen:
            continue
        seen.add(aid)
        tap_ok = bool(tap_authorized) or (margin_val is not None and float(margin_val) <= 0.0)
        out.append(
            AssetRecord(
                asset_id=aid,
                name=name,
                x=x,
                y=y,
                w=w,
                h=h,
                owner=owner,
                district_id=district_id,
                module_id=module_id,
                tier=name,
                modules=mods,
                tap_authorized=tap_ok,
            )
        )
    return out


class AssetLedgerState(BaseModel):
    """单一表面的资产归属状态。"""

    assets: dict[str, AssetRecord] = Field(default_factory=dict)
    player_tiles: list[tuple[int, int]] = Field(default_factory=list)


class AssetLedger:
    """资产归属查询与 AI 所有权不变式校验器。"""

    def __init__(self, state: AssetLedgerState) -> None:
        self.state = state

    def is_ai_owned(self, asset_id: str) -> bool:
        rec = self.state.assets.get(asset_id)
        return rec is not None and rec.owner == "ai"

    def ai_asset_ids_at_tiles(self, tiles: Iterable[Tile]) -> list[str]:
        """按占用格反查所有重叠资产 ID（含玩家资产，便于提交 mutate_asset_ids 时由不变式精准拦截）。"""
        wanted = set(tiles)
        if not wanted:
            return []
        hits: list[str] = []
        for aid, rec in self.state.assets.items():
            if rec.tiles() & wanted:
                hits.append(aid)
        return hits

    def player_tile_set(self) -> set[Tile]:
        out = set(self.state.player_tiles)
        for rec in self.state.assets.values():
            if rec.owner == "player":
                out |= rec.tiles()
        return out

    def assert_ai_ownership_only(
        self,
        *,
        target_asset_ids: Iterable[str] = (),
        target_tiles: Iterable[Tile] = (),
        extra_human_tiles: Iterable[Tile] = (),
        no_ai_boxes: Iterable[Box] = (),
        human_margin: int = 2,
        tap_authorized_tiles: Iterable[Tile] = (),
    ) -> None:
        """不变式四（C1）：任何拆除、覆盖、原地升级或新建 AI 实体目标绝不得命中玩家实体、侵犯 human_margin >= 2 或侵入 [NO_AI]。"""
        for aid in target_asset_ids:
            rec = self.state.assets.get(aid)
            if rec is not None and rec.owner != "ai":
                raise AssetOwnershipError(
                    f"禁止修改或拆除玩家资产 {aid}（{rec.name} @ ({rec.x},{rec.y})，owner={rec.owner}）"
                )
        tiles_list = list(target_tiles)
        no_ai_list = list(no_ai_boxes)
        if no_ai_list and tiles_list:
            for t in tiles_list:
                for nb in no_ai_list:
                    if nb.contains_tile(t):
                        raise AssetOwnershipError(
                            f"禁止在 [NO_AI] 禁区 {nb.as_tuple()} 内放置或变更 AI 资产（目标格 {t}）"
                        )
        ptiles = self.player_tile_set() | set(extra_human_tiles)
        if not ptiles:
            return
        tap_set = set(tap_authorized_tiles)
        margin = max(2, int(human_margin))
        for t in tiles_list:
            if t in ptiles:
                raise AssetOwnershipError(f"禁止变更或覆盖玩家建筑占用格 {t}")
            if t in tap_set:
                continue
            tx, ty = t
            for hx, hy in ptiles:
                if abs(tx - hx) <= margin and abs(ty - hy) <= margin:
                    raise AssetOwnershipError(
                        f"禁止在玩家建筑 ({hx},{hy}) 安全边距 {margin} 格内放置或变更 AI 资产（目标格 {t}）"
                    )
