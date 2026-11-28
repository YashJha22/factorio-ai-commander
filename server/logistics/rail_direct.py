"""火车采矿送料（阶段 F + Track C 高架铁路多行星适配）：从远矿（最远 2048 格）用 1-N-1 双向列车运矿回总线。

支持全地形与太空时代行星：
- Nauvis / Gleba：常规地面 2.1 铁轨优先，遇宽湖/悬崖带且已研究 elevated-rail 时自动切高架飞越；
- Fulgora：废料岛（scrap）之间直接用高架铁路（rail-ramp + rail-support 落在浅油海 oil-ocean-shallow + elevated-rail）跨岛连通，
  并自动选用火箭燃料/固体燃料（无煤）；跨长油海超出大型电杆跨度时优雅降级提示远程岛用避雷网本地供电；
- Vulcanus：远距钨矿/方解石跨熔岩河自动走高架铁路（必要时垫 foundation），并调用 defense.check_demolisher_overlap 避开/警告毁灭者领地。
"""

from __future__ import annotations

import json
import logging
import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from server.logistics.base import (
    LogisticsContext,
    ensure_logistics_context,
    host_capability,
    read_store_blob,
    register_deferred_hook,
    write_store_blob,
)
from server.rules.surface_ctx import canonical_planet
from server.world.plans import DeferredHook
from server.geometry.routers.rail_router import (
    RailRouteError,
    TileTerrain,
    place_track_signals,
    poles_along_rail_checked,
    route_rail,
)
from server.logistics.fluid import FIRST_WATER, FluidSupplier
from server.logistics.mining import Supplier, SupplyError, lua_list
from server.geometry.templates.base import E, Entity, Layout, N, OPPOSITE, S, Tile, W
from server.geometry.templates.rail import (
    CARGO_WAGON,
    FLUID_WAGON,
    LOCOMOTIVE,
    RAIL_RAMP,
    STRAIGHT_RAIL,
    FluidStationSpec,
    StationSpec,
    build_fluid_station,
    build_train_station,
    rolling_stock_entities,
)

if TYPE_CHECKING:
    from server.logistics.base import LogisticsHost as Commander

log = logging.getLogger("fai.rail")

RAIL_MAX_RADIUS = 2048
RAIL_TECHS = ("railway", "automated-rail-transportation")
ELEVATED_TECH = "elevated-rail"
FOUNDATION_TECH = "foundation"
CHUNK_SCAN = 128


class RailLineRec(BaseModel):
    id: str
    item: str
    load_station: str
    unload_station: str
    load_at: tuple[int, int]
    unload_at: tuple[int, int]
    wagons: int = 2
    entities: list[Entity] = Field(default_factory=list)
    train_pos: tuple[float, float] | None = None
    mine_sid: str = ""
    length_tiles: int = 0
    turns: int = 0
    elevated: bool = False
    ramps: int = 0
    supports: int = 0
    foundation_tiles: int = 0
    fluid_ports: list[dict[str, Any]] = Field(default_factory=list)
    is_fluid: bool = False
    signals: int = 0
    fuel_item: str = "coal"
    pending_schedule: list[dict[str, Any]] = Field(default_factory=list)
    train_activated: bool = True
    pending_mode: str = ""


class RailSupplier:
    """管理 AI 建成的点对点矿区货运铁路线（含高架跨海/跨熔岩线）。"""

    def __init__(
        self,
        commander: Any,
        *,
        supplier: Supplier | None = None,
        fluids: FluidSupplier | None = None,
    ) -> None:
        self.c: LogisticsContext = ensure_logistics_context(commander)
        self.sup: Supplier = supplier if supplier is not None else Supplier(self.c)
        self.fl: FluidSupplier = fluids if fluids is not None else FluidSupplier(self.c, self.sup)
        self.recs: dict[str, RailLineRec] = {}
        self._load()

    @property
    def data(self):
        return self.c.data

    def _store_key(self) -> str:
        return f"_logistics_rail_direct:{self.c.active_district_id}"

    def _load(self) -> None:
        store = self.c.store
        if store is not None:
            raw = read_store_blob(store, self.c.surface, self._store_key())
            recs: dict[str, RailLineRec] = {}
            for k, v in raw.items():
                if not isinstance(v, dict):
                    continue
                try:
                    recs[k] = RailLineRec.model_validate(v)
                except Exception as ex:  # noqa: BLE001
                    log.warning("跳过无法解析的点对点铁路记录 %s：%s", k, ex)
            self.recs = recs
            return
        self.recs = {}

    def save(self) -> None:
        store = self.c.store
        if store is not None:
            write_store_blob(
                store,
                self.c.surface,
                self._store_key(),
                {k: v.model_dump(mode="json") for k, v in self.recs.items()},
                description="save_rail_direct",
            )

    def built_entities(self) -> list[Entity]:
        return [e for r in self.recs.values() for e in r.entities]

    # ------------------------------------------------------------------ 辅助

    def _rail_pole(self) -> str:
        """车站共用的 1×1 电线杆：优先中型电线杆（导线 9 格、供电 7×7），否则小杆。"""
        if "medium-electric-pole" in self.data.poles and self.c.tech.recipe_enabled("medium-electric-pole"):
            return "medium-electric-pole"
        return self.c.tech.best("pole", self.data)

    def _track_pole(self, elevated: bool) -> str:
        """沿轨拉线电杆：高架/跨海线优先大杆（导线 32 格可跨窄海峡/熔岩河），否则沿用车站电杆。"""
        if elevated and "big-electric-pole" in self.data.poles and self.c.tech.recipe_enabled("big-electric-pole"):
            return "big-electric-pole"
        return self._rail_pole()

    def _default_fuel(self, fuel: str | None) -> str:
        """按星球挑选机车燃料：福尔戈拉/阿奎罗无煤，自动选火箭燃料/固体燃料。"""
        if fuel and fuel != "auto":
            return fuel
        surf = str(getattr(self.c.s, "surface", "nauvis") or "nauvis").lower()
        if surf in ("fulgora", "aquilo"):
            for cand in ("rocket-fuel", "solid-fuel"):
                if self.c.tech.recipe_enabled(cand) and cand in self.data.recipes:
                    return cand
            return "solid-fuel"
        return "coal"

    def _has_elevated_tech(self) -> bool:
        return bool(
            self.c.tech.researched(ELEVATED_TECH)
            and (RAIL_RAMP in self.data.recipes or self.c.tech.recipe_enabled(RAIL_RAMP))
        )

    def _wait_job(self, job_id: int | None, timeout_s: float = 20.0) -> dict[str, Any]:
        if job_id is None:
            return {"state": "done"}
        deadline = time.monotonic() + timeout_s
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            try:
                st = self.c.bridge.call("job_status", {"id": job_id}) or {}
            except Exception:  # noqa: BLE001
                return {"state": "done"}
            last = st
            if st.get("state") in ("done", "failed", "blocked", "cancelled"):
                return st
            time.sleep(0.15)
        return last

    def _pick_clusters(self, resource: str, near: Tile, max_radius: int, min_dist: float = 0.0) -> list[dict[str, Any]]:
        """在 max_radius 格内挑选候选矿簇：避虫巢、避火山星活跃毁灭者领地、优先储量充足与总线同侧。"""
        res = self.c.bridge.call("scan_resources", {
            "center": {"x": near[0], "y": near[1]},
            "radius": max_radius,
            "names": [resource],
            "limit": 16,
            "surface": self.c.surface,
        }) or {}
        clusters = [c for c in lua_list(res.get("clusters")) if c.get("resource") == resource]
        if not clusters:
            raise SupplyError(f"{max_radius} 格内找不到 {resource} 矿")
        ko = self.sup.keepout()
        active_ko = ko[:3] if len(ko) > 3 else ko
        min_south = max((b[3] for b in active_ko), default=near[1])
        usable: list[dict[str, Any]] = []
        for c in clusters:
            cx, cy = float(c["center"]["x"]), float(c["center"]["y"])
            if any(k[0] <= cx <= k[2] and k[1] <= cy <= k[3] for k in ko):
                continue
            if min_dist > 0 and float(c.get("dist", 0)) < min_dist:
                continue
            usable.append(c)
        if not usable:
            if min_dist > 0:
                raise SupplyError(f"{min_dist:.0f}..{max_radius} 格内找不到 {resource} 矿")
            usable = clusters
        clear = float(getattr(self.c.s, "nest_clear", 0) or 0)
        nests = self.sup.enemy_nests(near, max_radius + clear + 64) if clear > 0 else []

        demo_boxes: list[tuple[float, float, float, float]] = self._demolisher_boxes(near, max_radius + 128)

        def in_demo(bx: tuple[float, float, float, float]) -> bool:
            return any(bx[0] - 16 <= d[2] and d[0] <= bx[2] + 16 and bx[1] - 16 <= d[3] and d[1] <= bx[3] + 16
                       for d in demo_boxes)

        def score(c: dict[str, Any]) -> tuple[int, int, float]:
            bx = tuple(float(v) for v in c["box"])
            nd = self.sup.nest_dist(bx, nests) if nests else math.inf
            warn = 1 if nd < clear else 0
            demo_pen = 4 if (demo_boxes and in_demo(bx)) else 0
            thin = 1 if int(c.get("amount", 0)) < 50000 else 0
            north_side = 1 if float(c["center"]["y"]) < min_south - 20 else 0
            return (demo_pen + warn * 2 + thin, north_side, float(c.get("dist", 0)))

        usable.sort(key=score)
        return usable

    def _pick_fluid_sources(self, fluid: str, near: Tile, max_radius: int,
                            min_dist: float = 0.0) -> tuple[list[dict[str, Any]], str]:
        """在 max_radius 格内挑选远程流体源：油井/喷口走 scan_resources，近海流体走 scan_water / scan_fluid_shores。"""
        vent_res = self.fl.vent_resource(fluid)
        if vent_res is not None:
            return self._pick_clusters(vent_res, near, max_radius, min_dist=min_dist), "vent"
        is_offshore = self.fl.is_offshore_fluid(fluid) or fluid in (
            "water", "lava", "heavy-oil", "ammoniacal-solution",
        )
        if not is_offshore:
            raise SupplyError(f"流体 {fluid} 不能直接野外采集，无法建远距流体铁路线")
        if fluid == "water":
            raw = self.c.bridge.call("scan_water", {
                "center": {"x": near[0], "y": near[1]},
                "radius": max_radius,
                "limit": 24,
                "surface": self.c.surface,
            }) or {}
            shores = lua_list(raw.get("shores"))
        else:
            raw = self.c.bridge.call("scan_fluid_shores", {
                "center": {"x": near[0], "y": near[1]},
                "radius": max_radius,
                "limit": 24,
                "fluid": fluid,
                "surface": self.c.surface,
            }) or {}
            shores = [sh for sh in lua_list(raw.get("shores")) if sh.get("fluid") in (None, fluid)]
        ko = self.sup.keepout()
        cands: list[dict[str, Any]] = []
        for sh in shores:
            pos = sh.get("pos") or {}
            if "x" not in pos or "y" not in pos:
                continue
            sx, sy = float(pos["x"]), float(pos["y"])
            dist = float(sh.get("dist", math.hypot(sx - near[0], sy - near[1])))
            if dist > max_radius + 32:
                continue
            if min_dist > 0 and dist < min_dist:
                continue
            if any(k[0] <= sx <= k[2] and k[1] <= sy <= k[3] for k in ko):
                continue
            ix, iy = round(sx), round(sy)
            cands.append({
                "resource": fluid,
                "center": {"x": sx, "y": sy},
                "box": [ix - 4, iy - 4, ix + 4, iy + 4],
                "dist": dist,
                "amount": 1_000_000,
                "shore": True,
            })
        if not cands:
            raise SupplyError(f"{max_radius} 格内找不到 {fluid} 岸线")
        cands.sort(key=lambda c: float(c["dist"]))
        return cands, "offshore"

    def _find_station_site(self, lay: Layout, anchor: Tile, mode: str, avoid_boxes: list[tuple[int, int, int, int]],
                           avoid_tiles: set[Tile], max_ring: int = 96, step: int = 4) -> tuple[int, int]:
        """在 anchor 附近找一块偶数格对齐 (2k, 2m) 的空地放置车站，且保证铁轨出口前畅通。"""
        bx0, by0, bx1, by1 = lay.bbox()
        w, h = bx1 - bx0, by1 - by0
        ax, ay = (anchor[0] // 2) * 2, (anchor[1] // 2) * 2
        re = lay.info["rail_exit"]
        exit_dx, exit_dy, exit_d = int(re["cx"]), int(re["cy"]), int(re["d"])
        ex_vx, ex_vy = (1, 0) if exit_d == E else (-1, 0)

        cands: list[tuple[float, int, int]] = []
        for dy in range(-max_ring, max_ring + 1, step):
            for dx in range(-max_ring, max_ring + 1, step):
                ox, oy = ax + dx, ay + dy
                if ox % 2 != 0 or oy % 2 != 0:
                    continue
                if any(not (ox + bx1 <= b[0] or ox + bx0 >= b[2] or oy + by1 <= b[1] or oy + by0 >= b[3])
                       for b in avoid_boxes):
                    continue
                cands.append((math.hypot(ox + (bx0 + bx1) / 2 - anchor[0], oy + (by0 + by1) / 2 - anchor[1]), ox, oy))
        cands.sort()
        if not cands:
            raise SupplyError(f"{anchor} 周围 {max_ring} 格内找不到空地放车站")

        xs = [c[1] for c in cands[:600]]
        ys = [c[2] for c in cands[:600]]
        sx0, sy0 = min(xs) + bx0 - 18, min(ys) + by0 - 6
        sx1, sy1 = max(xs) + bx1 + 18, max(ys) + by1 + 6
        g = self.c.scan_grid(sx0, sy0, sx1, sy1)
        forb = self.sup.forbidden_tiles((sx0, sy0, sx1, sy1)) | avoid_tiles
        margin = self.c.s_margin()
        blocked = g.blocked_tiles(margin) | forb

        checked = 0
        for _, ox, oy in cands[:600]:
            ok = True
            for y in range(oy + by0, oy + by1):
                for x in range(ox + bx0, ox + bx1):
                    if (x, y) in blocked:
                        ok = False
                        break
                if not ok:
                    break
            if not ok:
                continue
            ecx, ecy = ox + exit_dx, oy + exit_dy
            for k in range(1, 11):
                rx, ry = ecx + 2 * k * ex_vx, ecy + 2 * k * ex_vy
                if any((rx + dx, ry + dy) in blocked for dx in (-1, 0) for dy in (-3, -1, 0, 2)):
                    ok = False
                    break
            if not ok:
                continue
            p = lay.ports[0]
            po = (ox + p.outside()[0], oy + p.outside()[1])
            po2 = (ox + 2 * p.outside()[0] - p.x, oy + 2 * p.outside()[1] - p.y)
            if po in blocked or po2 in blocked:
                continue
            moved = lay.moved(ox, oy)
            checked += 1
            pre = self.c.bridge.call("check_placement", {
                "entities": self.c.to_specs(moved.entities),
                "mode": mode,
                "surface": self.c.surface,
            }) or {}
            if int((pre.get("preflight") or {}).get("conflict", 0)) == 0:
                return (ox, oy)
            if checked >= 20:
                break
        raise SupplyError(f"{anchor} 附近试了 {checked} 处空地都放不下火车站（地形/建筑/矿区冲突）")

    def _make_lazy_blocker(self, extra_blocked: set[Tile], box: tuple[int, int, int, int],
                           allow_meltable: bool = False):
        """按 128×128 分块懒加载扫描地图障碍，让上千格的铁轨 A* 寻路既准又快。
        allow_meltable=True 时放行 Aquilo 可融化冰面 'M'（2.1.24 实测铁轨无 meltable 碰撞层）。"""
        margin = self.c.s_margin()
        ko = self.sup.keepout()
        _, no_ai = self.c.zones()
        static_obs = {t for e in self.sup.built_entities() for t in e.tiles()} | extra_blocked
        static_obs |= {t for e in self.c.bus_entities() for t in e.tiles()}
        chunks: dict[tuple[int, int], set[Tile]] = {}

        def get_chunk(cx: int, cy: int) -> set[Tile]:
            blk = chunks.get((cx, cy))
            if blk is not None:
                return blk
            x0, y0 = cx * CHUNK_SCAN, cy * CHUNK_SCAN
            x1, y1 = x0 + CHUNK_SCAN, y0 + CHUNK_SCAN
            g = self.c.scan_grid(x0, y0, x1, y1)
            blk = g.blocked_tiles(margin)
            if allow_meltable:
                blk = {t for t in blk if g.at(t) != "M"}
            chunks[(cx, cy)] = blk
            return blk

        def is_blocked(t: Tile) -> bool:
            x, y = t
            if t in static_obs:
                return True
            if any(k[0] <= x < k[2] and k[1] <= y < k[3] for k in ko):
                return True
            if any(b[0] <= x + 0.5 <= b[2] and b[1] <= y + 0.5 <= b[3] for b in no_ai):
                return True
            cx, cy = x // CHUNK_SCAN, y // CHUNK_SCAN
            return t in get_chunk(cx, cy)

        return is_blocked

    def _make_lazy_terrain(self, extra_blocked: set[Tile], allow_foundation: bool = False):
        """按 128×128 分块懒加载生成 4 级高架地形分类器 + foundation 可填判别函数。

        依据 2.1.24 实机审计的碰撞层规则：
        - nauvis / gleba / aquilo：'~'（水/湿地/氨海/碎冰）均允许直接立 rail-support（SUPPORT_ONLY）；
        - fulgora：'~' 浅油海为 SUPPORT_ONLY（深油海在无精细瓦片图时仍允许按 foundation_ok 回退）；
        - vulcanus：'~'（lava / lava-hot）为 SPAN_ONLY（不可直接立墩，开 allow_foundation 时可垫 foundation）；
        - 'X'（悬崖）、'A'（AI 建筑）为 SPAN_ONLY；'H'（及保护边距）、[NO_AI]、总线禁区为 FORBIDDEN。
        """
        margin = self.c.s_margin()
        ko = self.sup.keepout()
        _, no_ai = self.c.zones()
        static_obs = {t for e in self.sup.built_entities() for t in e.tiles()} | extra_blocked
        static_obs |= {t for e in self.c.bus_entities() for t in e.tiles()}
        surf = self.c.surface.lower()
        water_is_support = surf in ("nauvis", "gleba", "fulgora", "aquilo")
        has_found = bool(
            allow_foundation
            and (self.c.tech.researched(FOUNDATION_TECH) or self.c.tech.recipe_enabled("foundation"))
        )
        chunks: dict[tuple[int, int], tuple[Any, set[Tile]]] = {}

        def get_chunk(cx: int, cy: int) -> tuple[Any, set[Tile]]:
            hit = chunks.get((cx, cy))
            if hit is not None:
                return hit
            x0, y0 = cx * CHUNK_SCAN, cy * CHUNK_SCAN
            x1, y1 = x0 + CHUNK_SCAN, y0 + CHUNK_SCAN
            # 优先使用 extended=True 区分福尔戈拉浅油海 'O' 与深油海 'D'、火山星岩浆 'L'、阿奎罗冰面 'M'/'I'
            from server.perception.scanner import Grid
            self.c.ensure_chunks(x0, y0, x1, y1)
            g = Grid(x0, y0, x1, y1)
            for gy in range(y0, y1, 64):
                for gx in range(x0, x1, 64):
                    ex, ey = min(x1, gx + 64), min(y1, gy + 64)
                    r = self.c.bridge.call("scan_area", {
                        "area": [[gx, gy], [ex, ey]], "surface": self.c.surface, "extended": True,
                    }) or {}
                    g.put_chunk(int(r.get("x0", gx)), int(r.get("y0", gy)), lua_list(r.get("rows")))
            humans = g.human_tiles()
            if humans:
                self.c.sync_observed_human_tiles(humans)
            human_halo: set[Tile] = set()
            for hx, hy in humans:
                for dx in range(-margin, margin + 1):
                    for dy in range(-margin, margin + 1):
                        human_halo.add((hx + dx, hy + dy))
            chunks[(cx, cy)] = (g, human_halo)
            return g, human_halo

        def tile_terrain(t: Tile) -> TileTerrain:
            x, y = t
            if any(k[0] <= x < k[2] and k[1] <= y < k[3] for k in ko):
                return TileTerrain.FORBIDDEN
            if any(b[0] <= x + 0.5 <= b[2] and b[1] <= y + 0.5 <= b[3] for b in no_ai):
                return TileTerrain.FORBIDDEN
            g, halo = get_chunk(x // CHUNK_SCAN, y // CHUNK_SCAN)
            if t in halo:
                return TileTerrain.FORBIDDEN
            ch = g.at(t)
            if ch == "?":
                return TileTerrain.FORBIDDEN
            if t in static_obs or ch in ("A", "X", "D", "L"):
                return TileTerrain.SPAN_ONLY
            if ch in ("O", "W", "I"):
                return TileTerrain.SUPPORT_ONLY
            if ch == "~":
                return TileTerrain.SUPPORT_ONLY if water_is_support else TileTerrain.SPAN_ONLY
            return TileTerrain.GROUND  # 含 Aquilo 'M'（2.1.24 实测 rail/ramp/support 碰撞层不含 meltable，可直接建在冰面）

        def foundation_ok(t: Tile) -> bool:
            if not has_found:
                return False
            g, halo = get_chunk(t[0] // CHUNK_SCAN, t[1] // CHUNK_SCAN)
            if t in halo:
                return False
            return g.at(t) in ("~", "D", "L")

        return tile_terrain, (foundation_ok if has_found else None)

    # ------------------------------------------------------------------ 主流程

    def supply(self, sid: str, item: str, target: Tile, target_d: int, rate: float,
               anchors: list[Tile], mode: str, belt: str, drill: str = "electric-mining-drill",
               max_radius: int = RAIL_MAX_RADIUS, wagons: int = 2,
               min_dist: float = 0.0, fuel: str = "auto",
               extra_avoid: set[Tile] | None = None,
               elevated: str = "auto", allow_foundation: bool = False,
               signals: bool = False) -> dict[str, Any]:
        """用 1-N-1 双向货运/液罐列车把远矿或远距流体 item 运到总线目标口 target（支持地面/高架与可选信号灯）。"""
        if sid in self.recs:
            r = self.recs[sid]
            return {"ok": True, "id": sid, "skipped": "已建过", "load_station": r.load_station,
                    "unload_station": r.unload_station, "is_fluid": r.is_fluid}
        is_fluid = self.data.is_fluid(item)
        if not is_fluid:
            raw = self.data.raw_resources_for_surface(self.c.surface)
            if item not in raw:
                raise SupplyError(f"火车采矿只支持原矿/煤/废料或可采集流体，{item} 不行")
        missing_techs = [t for t in RAIL_TECHS if not self.c.tech.researched(t)]
        if is_fluid and "fluid-wagon" in self.c.tech.techs and not self.c.tech.researched("fluid-wagon"):
            missing_techs.append("fluid-wagon")
        if missing_techs:
            raise SupplyError(f"还没研究铁路科技：{', '.join(missing_techs)}")
        if elevated not in ("auto", "always", "never"):
            raise SupplyError(f"elevated 只能是 auto / always / never，不能是 {elevated!r}")
        if elevated == "always" and not self._has_elevated_tech():
            raise SupplyError("elevated='always' 需要先研究 elevated-rail 科技")

        pole = self._rail_pole()
        use_fuel = self._default_fuel(fuel)
        inserter = self.c.tech.best("inserter", self.data)
        if inserter == "inserter" and self.c.tech.recipe_enabled("fast-inserter"):
            inserter = "fast-inserter"

        surf = self.c.surface.lower()
        can_elev = elevated != "never" and self._has_elevated_tech()
        prefer_elev = elevated == "always" or (elevated == "auto" and can_elev and surf in ("fulgora", "vulcanus", "aquilo"))

        if is_fluid:
            clusters, _ = self._pick_fluid_sources(item, target, max_radius, min_dist=min_dist)
        else:
            clusters = self._pick_clusters(item, target, max_radius, min_dist=min_dist)
        idx = len(self.recs) + 1
        load_name = f"FAI-{item}-装-{idx}"
        unload_name = f"FAI-{item}-卸-{idx}"
        ko_boxes = [tuple(int(v) for v in k) for k in self.sup.keepout()]
        active_ko = ko_boxes[:3] if len(ko_boxes) > 3 else ko_boxes
        min_south = max((b[3] + 8 for b in active_ko), default=target[1] + 28)

        def _make_station(st_mode: str, st_name: str, st_facing: int) -> Layout:
            if is_fluid:
                return build_fluid_station(FluidStationSpec(
                    mode=st_mode, fluid=item, station=st_name, wagons=wagons,  # type: ignore[arg-type]
                    facing=st_facing, pole=pole, inserter=inserter,            # type: ignore[arg-type]
                ), self.data)
            return build_train_station(StationSpec(
                mode=st_mode, item=item, station=st_name, wagons=wagons,       # type: ignore[arg-type]
                facing=st_facing, belt=belt, inserter=inserter, pole=pole,     # type: ignore[arg-type]
            ), self.data)

        chosen = None
        last_err = ""
        for cluster in clusters[:3]:
            ore_cx, ore_cy = round(float(cluster["center"]["x"])), round(float(cluster["center"]["y"]))
            ore_box = tuple(int(v) for v in cluster["box"])
            ore_east = ore_cx >= target[0]
            unload_facing: int = W if ore_east else E
            unload_lay = _make_station("unload", unload_name, unload_facing)
            step_x = 180 if ore_east else -180
            unload_anchors = [
                (target[0], max(target[1] + 28, min_south)),
                (target[0] + step_x, max(target[1] + 28, min_south)),
                (target[0], max(target[1] + 28, min_south) + 200),
                (target[0] + step_x, max(target[1] + 28, min_south) + 200),
            ]
            tried_u: list[tuple[int, int]] = []
            for unload_anchor in unload_anchors:
                try:
                    ux, uy = self._find_station_site(unload_lay, unload_anchor, mode, ko_boxes, set(),
                                                     max_ring=140, step=6)
                except SupplyError as ex:
                    last_err = str(ex)
                    continue
                if any(math.hypot(ux - px, uy - py) < 40 for px, py in tried_u):
                    continue
                tried_u.append((ux, uy))
                unload_world = unload_lay.moved(ux, uy)
                unload_tiles = {t for e in unload_world.entities for t in e.tiles()}
                u_re = unload_lay.info["rail_exit"]
                start_c = (ux + int(u_re["cx"]), uy + int(u_re["cy"]))
                start_d = int(u_re["d"])

                ox0, oy0, ox1, oy1 = ore_box
                ore_avoid = [(ox0 - 2, oy0 - 2, ox1 + 2, oy1 + 2)]
                u_rail_y = uy + int(u_re["cy"])

                primary_lf: int = E if ore_east else W
                for load_facing in (primary_lf, OPPOSITE[primary_lf]):
                    load_lay = _make_station("load", load_name, load_facing)
                    side_x = (ox0 - load_lay.size()[0] - 8) if load_facing == E else (ox1 + 8)
                    load_anchor = (side_x, ore_cy)
                    if 0 < abs((ore_cy + int(load_lay.info["rail_exit"]["cy"])) - u_rail_y) < 30:
                        load_anchor = (side_x, u_rail_y - int(load_lay.info["rail_exit"]["cy"]))
                    try:
                        lx, ly = self._find_station_site(load_lay, load_anchor, mode, ko_boxes + ore_avoid,
                                                         unload_tiles, max_ring=110, step=4)
                    except SupplyError as ex:
                        last_err = str(ex)
                        continue
                    load_world = load_lay.moved(lx, ly)
                    load_tiles = {t for e in load_world.entities for t in e.tiles()}
                    l_re = load_lay.info["rail_exit"]
                    goal_c = (lx + int(l_re["cx"]), ly + int(l_re["cy"]))
                    goal_d = OPPOSITE[int(l_re["d"])]

                    pad = 128
                    rbox = (
                        min(start_c[0], goal_c[0]) - pad,
                        min(start_c[1], goal_c[1]) - pad,
                        max(start_c[0], goal_c[0]) + pad,
                        max(start_c[1], goal_c[1]) + pad,
                    )
                    start_end_tiles = {(start_c[0] + dx, start_c[1] + dy) for dx in (-1, 0) for dy in (-1, 0)}
                    goal_end_tiles = {(goal_c[0] + dx, goal_c[1] + dy) for dx in (-1, 0) for dy in (-1, 0)}
                    station_obs = (unload_tiles | load_tiles) - start_end_tiles - goal_end_tiles
                    blocker = self._make_lazy_blocker(station_obs, rbox)
                    rail_blocker = self._make_lazy_blocker(station_obs, rbox, allow_meltable=True) if surf == "aquilo" else blocker

                    rpath = None
                    if not prefer_elev:
                        try:
                            rpath = route_rail(start_c, start_d, goal_c, goal_d, rail_blocker, rbox)
                        except RailRouteError as ex:
                            last_err = f"地面铁轨寻路失败：{ex}"
                    if rpath is None and can_elev:
                        t_fn, f_fn = self._make_lazy_terrain(station_obs, allow_foundation=allow_foundation)
                        try:
                            rpath = route_rail(
                                start_c, start_d, goal_c, goal_d, blocker, rbox,
                                allow_elevated=True, tile_terrain=t_fn, foundation_ok=f_fn,
                            )
                        except RailRouteError as ex:
                            last_err = f"高架铁轨寻路失败：{ex}"
                    if rpath is not None:
                        chosen = (cluster, unload_lay, unload_world, ux, uy, unload_tiles,
                                  load_lay, load_world, lx, ly, load_tiles, rpath, blocker)
                        break
                if chosen is not None:
                    break
            if chosen is not None:
                break
        if chosen is None:
            raise SupplyError(last_err or "找不到可铺设铁轨的车站与路线")
        (cluster, unload_lay, unload_world, ux, uy, unload_tiles,
         load_lay, load_world, lx, ly, load_tiles, rpath, blocker) = chosen

        warnings: list[str] = []
        if canonical_planet(surf) == "vulcanus":
            cbox = tuple(float(v) for v in cluster["box"])
            cx = (cbox[0] + cbox[2]) / 2.0
            cy = (cbox[1] + cbox[3]) / 2.0
            half = max(cbox[2] - cbox[0], cbox[3] - cbox[1]) / 2.0
            dboxes = self._demolisher_boxes((cx, cy), half + 16.0 + 256.0)
            if any(
                cbox[0] - 16.0 <= d[2] and d[0] <= cbox[2] + 16.0 and cbox[1] - 16.0 <= d[3] and d[1] <= cbox[3] + 16.0
                for d in dboxes
            ):
                warnings.append("告警：所选火山星远矿落入活跃毁灭者领地，施工前请先用 plan_demolisher_killbox 清理")

        # 6. 沿铁轨布电杆（高架线优先大电杆跨海峡）+ 卸货站接回总线电网 + 卸货站出料带/管线接到目标输入口
        is_elev = rpath.elevated_pieces > 0
        rail_tiles = {t for e in rpath.rails for t in e.tiles()}
        u_poles = [e.tile for e in unload_world.entities if e.name in self.data.poles]
        l_poles = [e.tile for e in load_world.entities if e.name in self.data.poles]
        u_port = unload_world.ports[0]
        l_port = load_world.ports[0]
        port_keep = {u_port.outside(), l_port.outside(), target}
        track_pole = self._track_pole(is_elev)

        def pole_blocked(t: Tile) -> bool:
            return (
                t in rail_tiles or t in unload_tiles or t in load_tiles
                or t in port_keep or (extra_avoid is not None and t in extra_avoid)
                or blocker(t)
            )

        track_poles, track_power_ok = poles_along_rail_checked(
            rpath.centers, u_poles, l_poles, track_pole, self.data, pole_blocked,
        )
        if not track_power_ok:
            if is_elev:
                warnings.append("跨海/跨熔岩高架段超出电杆拉线跨度，远程装货站需本地独立供电（如福尔戈拉避雷网+蓄电池）")
            else:
                warnings.append("沿轨电杆被水域/冰面截断无法贯通，远程装货站需本地独立供电（如阿奎罗本地加热塔/聚变电站）")

        bus_poles = list(anchors) + self.c.bus_poles()
        link_poles: list[Entity] = []
        if bus_poles and u_poles:
            a, b = min(((p, q) for p in u_poles for q in bus_poles), key=lambda pq: math.dist(pq[0], pq[1]))
            wire = min(self.data.poles[pole].wire_distance,
                       self.data.poles[self.c.tech.best("pole", self.data)].wire_distance)
            link_poles = self.c.pole_line(
                a, b, pole, avoid=unload_tiles | rail_tiles | port_keep | (extra_avoid or set()),
                margin=48, wire=wire,
            )

        planned_infra = unload_world.entities + load_world.entities + rpath.rails + track_poles + link_poles
        infra_tiles = {t for e in planned_infra for t in e.tiles()} | (extra_avoid or set())
        if is_fluid:
            world_now = self.fl.world_entities()
            u_pipe, _ = self.fl.route_leg(
                item, u_port.outside(), {target}, world_now, planned_infra,
                (extra_avoid or set()) - {u_port.outside(), target},
                FIRST_WATER, f"railpipe:{sid}",
            )
            pipe_taken = {t for e in world_now + planned_infra + u_pipe for t in e.tiles()} | port_keep
            u_pipe_poles = self.fl.pump_poles(
                u_pipe, u_poles + bus_poles, pole, pipe_taken, (extra_avoid or set()),
            )
            u_conn = u_pipe + u_pipe_poles
        else:
            u_conn = self.sup.route(belt, u_port.outside(), u_port.d, target, target_d, planned_infra,
                                    infra_tiles - {u_port.outside(), target})

        # 6.2 可选地面直轨成对双向信号灯
        track_signals: list[Entity] = []
        if signals:
            if self.c.tech.recipe_enabled("rail-signal"):
                sig_occ = {t for e in planned_infra + u_conn for t in e.tiles()} | (extra_avoid or set()) | port_keep
                cand_sig_tiles: set[Tile] = set()
                for e in rpath.rails:
                    if e.name != STRAIGHT_RAIL:
                        continue
                    rcx, rcy = e.x + 1, e.y + 1
                    if e.d in (E, W):
                        cand_sig_tiles.add((rcx, rcy + 1))
                        cand_sig_tiles.add((rcx, rcy - 2))
                    else:
                        cand_sig_tiles.add((rcx + 1, rcy))
                        cand_sig_tiles.add((rcx - 2, rcy))
                for ct in cand_sig_tiles:
                    if ct not in sig_occ and blocker(ct):
                        sig_occ.add(ct)
                track_signals = place_track_signals(rpath, self.data, sig_occ)
            else:
                warnings.append("rail-signal 尚未解锁，本次已跳过沿轨自动信号灯布设")

        phase1 = planned_infra + u_conn + track_signals

        cap = host_capability(self.c, mode)
        # 6.5 若高架桥墩需要 foundation 垫基，先铺垫基地块（匹配 terrain.lua 的 tile_item 键）
        if rpath.foundation_tiles:
            tf = self.c.bridge.call("terraform", {
                "tiles": [list(t) for t in rpath.foundation_tiles],
                "cliffs": [],
                "tile_item": "foundation",
                "mode": mode,
                "agent": self.c.s.agent_id,
                "surface": self.c.surface,
            }) or {}
            if tf.get("ok") is False or tf.get("accepted") is False:
                raise SupplyError(f"高架桥墩铺设 foundation 失败：{tf.get('reason') or tf}")
            if cap.requires_walkable_corridor and tf.get("queued"):
                return {
                    "ok": False,
                    "pending_terraform": True,
                    "reason": "高架桥墩 foundation 铺地任务已下发给 AI 角色，待角色铺完后再次调用完成建轨",
                    "foundation_tiles": len(rpath.foundation_tiles),
                    "terraform": tf,
                }

        # 7. 提交 Phase 1（车站 + 铁轨/高架 + 信号灯 + 电杆 + 卸货送料带/管线）
        specs1 = self.c.to_specs(phase1)
        pre = self.c.bridge.call("check_placement", {
            "entities": specs1,
            "mode": mode,
            "surface": self.c.surface,
        }) or {}
        conflicts = lua_list(pre.get("conflicts"))
        if conflicts or int((pre.get("preflight") or {}).get("conflict", 0)) > 0:
            ex3 = [(c.get("name"), c.get("x"), c.get("y"), c.get("reason")) for c in conflicts[:3]]
            raise SupplyError(f"铁路 Phase 1 预检冲突 {len(conflicts)} 处：{ex3}")

        sub1 = self.c.bridge.call("build", {
            "entities": specs1,
            "mode": mode,
            "label": f"rail:{sid}",
            "atomic": True,
            "surface": self.c.surface,
        }) or {}
        if not sub1.get("accepted"):
            raise SupplyError(f"游戏拒绝建铁路：{sub1.get('reason')}")
        job1 = sub1.get("job")

        rec = RailLineRec(
            id=sid,
            item=item,
            load_station=load_name,
            unload_station=unload_name,
            load_at=(lx, ly),
            unload_at=(ux, uy),
            wagons=wagons,
            entities=phase1,
            length_tiles=rpath.length_tiles,
            turns=rpath.turns,
            elevated=is_elev,
            ramps=rpath.ramps,
            supports=rpath.supports,
            foundation_tiles=len(rpath.foundation_tiles),
            is_fluid=is_fluid,
            signals=len(track_signals),
            fuel_item=use_fuel,
        )
        self.recs[sid] = rec
        self.c.commit_logistics_artifacts(
            description=f"rail_direct:{sid}",
            corridor_id=f"cor:rail:{sid}",
            corridor_kind="rail_trunk",
            corridor_entities=rpath.rails,
            port_kind="fluid" if is_fluid else "belt",
            port_resources=[item],
            port_target=target,
            connector_id=f"cor:rail:{sid}",
            built_entities=phase1,
            module_id=sid,
            district_data_updates={
                self._store_key(): {k: v.model_dump(mode="json") for k, v in self.recs.items()}
            },
        )

        if not cap.requires_walkable_corridor:
            st1 = self._wait_job(job1, timeout_s=30.0)
            if st1.get("state") not in ("done", None):
                raise SupplyError(f"铁路 Phase 1 施工未完成：{st1.get('state')}")

        # 8. 在远源建采矿机或抽油机/抽水机并接入装货站输入口
        mine_sid = f"{sid}:mine"
        if is_fluid:
            stashed: dict[str, Any] = {}
            stashed_ents: list[Entity] = []
            for rk, rv in list(self.sup.recs.items()):
                if rv.fluid and rv.fluid.fluid == item and math.dist(rv.target, l_port.outside()) > 256:
                    stashed[rk] = self.sup.recs.pop(rk)
                    stashed_ents.extend(rv.entities)
            try:
                mine_res = self.fl.supply(
                    mine_sid, item, l_port.outside(), rate, l_poles, mode, pole,
                    extra_world=stashed_ents,
                )
            finally:
                if stashed:
                    self.sup.recs.update(stashed)
                    self.sup.save()
            if not mine_res.get("ok"):
                raise SupplyError(f"远距流体装货站取液管线失败：{mine_res.get('reason')}")
        else:
            mine_res = self.sup.supply(
                mine_sid, [item], l_port.outside(), l_port.d, rate, None,
                l_poles, mode, belt, pole, drill=drill, tappable=False, share=False,
            )
            if not mine_res.get("ok"):
                raise SupplyError(f"远矿装货站采矿送料失败：{mine_res.get('reason')}")
        rec.mine_sid = mine_sid
        rec.fluid_ports = list(mine_res.get("fluid_ports") or [])

        # 9. Phase 2：在卸货站轨道上放置 1-N-1 列车车厢（货运或液罐车厢）
        stock = rolling_stock_entities(unload_lay.info, ux, uy)
        sub2 = self.c.bridge.call("build", {
            "entities": self.c.to_specs(stock),
            "mode": mode,
            "label": f"train:{sid}",
            "atomic": True,
            "surface": self.c.surface,
        }) or {}
        if not sub2.get("accepted"):
            raise SupplyError(f"游戏拒绝放列车车厢：{sub2.get('reason')}")
        job2 = sub2.get("job")
        front_pos = stock[0].center()
        rec.train_pos = front_pos

        # 10. 时刻表配置：instant 立即激活；ghost / character 尝试即刻激活，未建成则持久挂起待 activate_trains 激活
        train_info: dict[str, Any] = {}
        schedule = [
            {
                "station": load_name,
                "wait_conditions": [
                    {"type": "full", "compare_type": "and"},
                    {"type": "inactivity", "compare_type": "or", "ticks": 300},
                ],
            },
            {
                "station": unload_name,
                "wait_conditions": [
                    {"type": "empty", "compare_type": "and"},
                    {"type": "inactivity", "compare_type": "or", "ticks": 300},
                ],
            },
        ]
        if cap.can_spawn_rolling_stock_directly:
            self._wait_job(job2, timeout_s=15.0)
            train_info = self.c.bridge.call("setup_train", {
                "pos": [front_pos[0], front_pos[1]],
                "records": schedule,
                "fuel_item": use_fuel,
                "fuel_count": 150,
                "insert_fuel": True,
                "request_fuel": False,
                "auto": True,
                "surface": self.c.surface,
            }) or {}
            if not train_info.get("ok"):
                raise SupplyError(f"列车时刻表配置失败：{train_info.get('reason')}")
            rec.train_activated = True
            rec.pending_schedule = []
            rec.pending_mode = ""
        else:
            rec.pending_schedule = schedule
            rec.train_activated = False
            rec.pending_mode = mode
            try:
                try_res = self.c.bridge.call("setup_train", {
                    "pos": [front_pos[0], front_pos[1]],
                    "records": schedule,
                    "fuel_item": use_fuel,
                    "fuel_count": 150,
                    "insert_fuel": False,
                    "request_fuel": (not cap.can_spawn_rolling_stock_directly and not cap.requires_walkable_corridor),
                    "auto": True,
                    "surface": self.c.surface,
                }) or {}
            except Exception:  # noqa: BLE001
                try_res = {}
            if try_res.get("ok"):
                if cap.requires_walkable_corridor:
                    self._dispatch_character_refuel(front_pos, use_fuel)
                rec.train_activated = True
                rec.pending_schedule = []
                rec.pending_mode = ""
                train_info = {**try_res, "activated": True, "mode": mode}
            else:
                hook = DeferredHook(
                    hook_id=f"rail_direct:{sid}:spawn_train",
                    on="station_built",
                    action="spawn_train_and_schedule",
                    params={"line_id": sid, "kind": "direct", "mode": mode},
                )
                register_deferred_hook(self.c.store, self.c.surface, hook)
                train_info = {
                    "pending_mode": mode,
                    "activated": False,
                    "schedule": [load_name, unload_name],
                    "deferred_hook": hook.hook_id,
                    "hint": "已注册 DeferredHook(station_built -> spawn_train_and_schedule)，车厢建完后自动激活（也可调 activate_trains）",
                }

        self.save()
        return {
            "ok": True,
            "id": sid,
            "item": item,
            "is_fluid": is_fluid,
            "transport": "elevated-rail" if is_elev else "rail",
            "load_station": load_name,
            "unload_station": unload_name,
            "load_at": [lx, ly],
            "unload_at": [ux, uy],
            "ore_dist": round(float(cluster.get("dist", 0)), 1),
            "rail_length": rpath.length_tiles,
            "rail_turns": rpath.turns,
            "rail_pieces": len(rpath.rails),
            "signals": len(track_signals),
            "elevated_pieces": rpath.elevated_pieces,
            "ramps": rpath.ramps,
            "supports": rpath.supports,
            "foundation_tiles": len(rpath.foundation_tiles),
            "track_poles": len(track_poles),
            "link_poles": len(link_poles),
            "unload_belts": 0 if is_fluid else len(u_conn),
            **({"unload_pipes": len(u_conn)} if is_fluid else {}),
            "mine": mine_res,
            "train": train_info,
            "job_infra": job1,
            "job_train": job2,
            **({"warnings": warnings} if warnings else {}),
            **({"fluid_ports": rec.fluid_ports} if rec.fluid_ports else {}),
        }

    def _demolisher_boxes(
        self,
        center: tuple[float, float],
        radius: float,
    ) -> list[tuple[float, float, float, float]]:
        return self.c.demolisher_boxes(center=center, radius=radius)

    def _dispatch_character_refuel(self, pos: tuple[float, float], fuel_item: str) -> dict[str, Any]:
        """character 模式下零作弊派 AI 工程师从背包/材料箱取燃料给机车加油（无角色时不报错）。"""
        try:
            self.c.dispatch_agent_command("supply", {"items": {fuel_item: 100}})
            res = self.c.dispatch_agent_command("refuel", {
                "position": {"x": pos[0], "y": pos[1]},
                "radius": 36,
                "min": 50,
                "amount": 50,
                "fuel": fuel_item,
                "entity_names": [LOCOMOTIVE],
            })
            return {"ok": True, "fuel": fuel_item, "agent": res}
        except Exception as ex:  # noqa: BLE001
            log.debug("character 模式机车自动补燃料跳过：%s", ex)
            return {"ok": False, "reason": str(ex)}

    def activate_pending_trains(self, build_mode: str | None = None) -> dict[str, Any]:
        """遍历全部尚未激活的铁路线（ghost / character 延迟激活）：写时刻表、补燃料请求或派角色加油并切自动运行。"""
        activated: list[dict[str, Any]] = []
        pending: list[dict[str, Any]] = []
        changed = False
        for rec in self.recs.values():
            if rec.train_activated or not rec.train_pos or not rec.pending_schedule:
                continue
            cap = host_capability(self.c, build_mode or rec.pending_mode or None)
            mode = cap.build_mode
            fuel_item = rec.fuel_item or self._default_fuel("auto")
            res = self.c.bridge.call("setup_train", {
                "pos": [rec.train_pos[0], rec.train_pos[1]],
                "records": rec.pending_schedule,
                "fuel_item": fuel_item,
                "fuel_count": 150,
                "insert_fuel": cap.can_spawn_rolling_stock_directly,
                "request_fuel": (not cap.can_spawn_rolling_stock_directly and not cap.requires_walkable_corridor),
                "auto": True,
                "surface": self.c.surface,
            }) or {}
            if res.get("ok"):
                entry: dict[str, Any] = {
                    "id": rec.id,
                    "item": rec.item,
                    "is_fluid": rec.is_fluid,
                    "mode": mode,
                    "fuel_item": fuel_item,
                    "train": res,
                }
                if cap.requires_walkable_corridor:
                    entry["refuel"] = self._dispatch_character_refuel(rec.train_pos, fuel_item)
                rec.train_activated = True
                rec.pending_mode = ""
                changed = True
                activated.append(entry)
            else:
                pending.append({
                    "id": rec.id,
                    "item": rec.item,
                    "is_fluid": rec.is_fluid,
                    "mode": mode,
                    "reason": res.get("reason") or "机车尚未建成或仍为虚影",
                })
        if changed:
            self.save()
        return {
            "ok": True,
            "activated": activated,
            "pending": pending,
            "activated_count": len(activated),
            "pending_count": len(pending),
        }

DirectRailLogistics = RailSupplier
