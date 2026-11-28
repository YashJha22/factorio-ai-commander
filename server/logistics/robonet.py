"""L6 凸形蜂窝无人机网与补给站指令平台串联物流服务（RoboLogistics）。"""

from __future__ import annotations

import math
from typing import Any

from server.core.utils import CommandError, Tile
from server.geometry.routers.robonet_geom import (
    build_robonet_grid as _build_robonet_grid,
    build_swarm_feeder as _build_swarm_feeder,
    covers,
    linked,
    roboport_chain,
)
from server.geometry.terrain_math import LIQUID_CHARS
from server.logistics.base import (
    LogisticsContext,
    ensure_logistics_context,
    spatial_keepout_boxes,
)
from server.rules.surface_ctx import planet_profile


def _add_clipped_boxes(
    blocked: set[Tile],
    boxes: list[tuple[float, float, float, float]] | list[tuple[int, int, int, int]],
    x0: int,
    y0: int,
    x1: int,
    y1: int,
) -> None:
    for bx0, by0, bx1, by1 in boxes:
        cx0 = max(x0, int(math.floor(bx0)))
        cy0 = max(y0, int(math.floor(by0)))
        cx1 = min(x1, int(math.ceil(bx1)))
        cy1 = min(y1, int(math.ceil(by1)))
        if cx0 < cx1 and cy0 < cy1:
            for y in range(cy0, cy1):
                for x in range(cx0, cx1):
                    blocked.add((x, y))


class RoboLogistics:
    """跨领地无人机物流网构建与补给站连接服务（严禁跨海建凹形大网，强制遵守 C1 与 SpatialRegistry）。"""

    def __init__(self, host: Any) -> None:
        self.c: LogisticsContext = ensure_logistics_context(host)

    def plan_robonet_grid(
        self,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        *,
        spacing: int = 48,
        charging_cluster: int = 2,
        storage_chests: int = 6,
        include_feeder: bool = False,
        logistic_target: int = 200,
        construction_target: int = 100,
        exclude_districts: set[str] | None = None,
    ) -> dict[str, Any]:
        if x1 <= x0 or y1 <= y0:
            raise CommandError(f"无效矩形范围：({x0},{y0})..({x1},{y1})")
        surf = self.c.surface
        prof = planet_profile(surf)

        # 1. 分块感知扫描（外扩 margin 格以捕获矩形边界外侧的玩家建筑，自动 ensure_chunks + 非 Nauvis extended 模式），绝不吞掉桥接异常
        margin = max(2, int(self.c.s_margin()))
        scan_pad = margin + (6 if include_feeder else 0)
        sx0, sy0, sx1, sy1 = x0 - scan_pad, y0 - scan_pad, x1 + scan_pad, y1 + scan_pad
        grid = self.c.scan_grid(sx0, sy0, sx1, sy1)
        blocked: set[Tile] = grid.blocked_tiles(margin)
        liquids: dict[Tile, str] = {}
        for j, row in enumerate(grid.rows):
            wy = grid.y0 + j
            for i, ch in enumerate(row):
                if ch in LIQUID_CHARS or ch == "~":
                    t = (grid.x0 + i, wy)
                    blocked.add(t)
                    if x0 <= t[0] < x1 and y0 <= wy < y1:
                        liquids[t] = ch

        # 2. C1 强制避让玩家 [NO_AI] 禁建区
        _, no_ai = self.c.zones()
        if no_ai:
            _add_clipped_boxes(blocked, no_ai, sx0, sy0, sx1, sy1)

        # 3. 遵守 L3 SpatialRegistry 既有领地、走廊、硬占用与玩家实体边界
        keepouts = spatial_keepout_boxes(
            self.c.store,
            surf,
            exclude_districts=exclude_districts,
        )
        if keepouts:
            _add_clipped_boxes(blocked, keepouts, sx0, sy0, sx1, sy1)

        pole = self.c.tech.best("pole", self.c.data)
        if pole not in self.c.data.poles:
            pole = "medium-electric-pole"
        res = _build_robonet_grid(
            (x0, y0, x1, y1),
            blocked,
            [],
            self.c.data,
            surface=surf,
            liquid_tiles=liquids,
            pole=pole,
            spacing=spacing,
            charging_cluster=charging_cluster,
            storage_chests=storage_chests,
            aquilo_heat=prof.requires_heat,
        )
        rp_positions = [(e.x, e.y) for e in res.layout.entities if e.name == "roboport"]
        warnings = list(res.warnings)
        feeder_lay = None
        if res.ok and include_feeder and rp_positions:
            grid_occ = set(res.layout.occupancy())
            inserter = self.c.tech.best("inserter", self.c.data)
            for rx, ry in rp_positions:
                cand_feeder = _build_swarm_feeder(
                    (int(rx), int(ry)),
                    self.c.data,
                    logistic_target=logistic_target,
                    construction_target=construction_target,
                    inserter=inserter,
                    pole=pole,
                    include_roboport=False,
                    aquilo_heat=prof.requires_heat,
                )
                ftiles = set(cand_feeder.occupancy())
                if not (ftiles & blocked) and not (ftiles & grid_occ):
                    feeder_lay = cand_feeder
                    break
            if feeder_lay is None:
                warnings.append("指令平台下方空间被玩家安全边距/[NO_AI]/障碍物或已有蜂窝设施占用，跳过自动机器人补机")
        return {
            "ok": res.ok,
            "convex": res.convex,
            "surface": surf,
            "roboports": [list(p) for p in rp_positions],
            "liquid_fraction": round(res.liquid_fraction, 4),
            "max_internal_gap": res.max_internal_gap,
            "disconnected_islands": res.disconnected_islands,
            "sub_zones": [
                {
                    "zone_id": sz.zone_id,
                    "bbox": list(sz.bbox),
                    "roboports": sz.roboports,
                    "entities": len(sz.layout.entities),
                }
                for sz in res.sub_zones
            ],
            "warnings": warnings,
            "recommendation": res.recommendation,
            "bom": dict(res.bom),
            "layout": res.layout,
            "feeder_layout": feeder_lay,
        }


__all__ = ["RoboLogistics", "covers", "linked", "roboport_chain"]
