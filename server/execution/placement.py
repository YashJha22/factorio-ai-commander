"""L8 领地选址与槽位落地服务（PlacementService）：主总线选址、固定边界领地校验、地形穿越段与总线外放置。"""

from __future__ import annotations

import math
from typing import Any

from server.geometry.bus_layout import AddResult, BusError, BusManager, ModuleRec, _key, layout_diff
from server.core.utils import CommandError
from server.execution.types import EAST_LOOK, PORT_AREA, PORT_CLEAR, PORT_REACH, SLOT_BAND, PlaceResult, log
from server.perception.scanner import FREE, GRID_CHUNK, SITE_FREE, Grid
from server.planning.models import TERRAIN_CONFLICTS
from server.rules.gamedata import lua_list
from server.core.rcon_client import BridgeError
from server.geometry.routers.belt_router import RouteError
from server.rules.surface_ctx import canonical_planet
from server.geometry.templates.base import BELTS, OPPOSITE, UNDERGROUNDS, E, Entity, Layout, N, S, Tile, W, add
from server.geometry.templates.bus_tap import GROUP_PITCH, BusGeometryError
from server.operations.terrain_ops import CONCRETE_ITEM, LIQUID_CHARS, MELTABLE_CHARS, fill_now
from server.planning.bus_district import DEFAULT_BUS_HEIGHT, DEFAULT_BUS_NORTH_PAD, DEFAULT_BUS_WIDTH
from server.geometry.upgrade_math import retier
from server.world import entities_to_asset_records

TERRAIN_OBSTACLE_CHARS: frozenset[str] = LIQUID_CHARS | MELTABLE_CHARS | frozenset({"X"})
FULGORA_SITE_TIERS: tuple[tuple[int, int, int], ...] = (
    (160, 20, 60),   # 160x80
    (110, 16, 44),   # 110x60
    (80, 14, 34),    # 80x48
)
FULGORA_PORT_MIN_AREA = 64
MAX_BUS_LENGTH = 1800


class PlacementService:
    def __init__(self, rt: Any) -> None:
        self.rt = rt

    """主总线选址、模块落地、进料口地形连通校验、总线地下穿越段、穿越口北移与总线外放置。"""

    def _aquilo_concrete_item(self) -> str | None:
        """在 Aquilo 且已解锁混凝土时返回合法铺地物品（concrete / refined-concrete，严禁 stone-brick）；否则返回 None。"""
        if canonical_planet(self.rt.s.surface) != "aquilo":
            return None
        for it in (CONCRETE_ITEM, "refined-concrete"):
            if self.rt.tech.recipe_enabled(it):
                return it
        if self.rt.tech.researched("concrete"):
            return CONCRETE_ITEM
        return None

    def aquilo_pre_pave_plan(
        self,
        origin_x: int,
        origin_y: int,
        width: int = 160,
        north: int = 20,
        south: int = 60,
        grid: Grid | None = None,
    ) -> dict[str, Any] | None:
        """收集 Aquilo 选址范围内的可融化冰面(M)格清单，并生成 concrete 预铺指导（严禁 stone-brick）。"""
        if canonical_planet(self.rt.s.surface) != "aquilo":
            return None
        concrete_item = self._aquilo_concrete_item() or CONCRETE_ITEM
        if concrete_item == "stone-brick":
            concrete_item = CONCRETE_ITEM
        x0, y0 = int(origin_x), int(origin_y) - int(north)
        x1, y1 = int(origin_x) + int(width), int(origin_y) + int(south)
        g = grid
        if g is None or x0 < g.x0 or y0 < g.y0 or x1 > g.x1 or y1 > g.y1:
            g = self.rt.scan_grid(x0, y0, x1, y1)
        m_tiles: list[list[int]] = []
        for y in range(y0, y1):
            for x in range(x0, x1):
                if g.at((x, y)) in MELTABLE_CHARS:
                    m_tiles.append([x, y])
        if not m_tiles:
            return None
        return {
            "tile_item": concrete_item,
            "meltable_count": len(m_tiles),
            "tiles": m_tiles,
            "area": [x0, y0, x1, y1],
            "guidance": (
                f"Aquilo 选址 ({origin_x},{origin_y}) 含 {len(m_tiles)} 格可融化冰面(M)，"
                f"施工前请先预铺 {concrete_item}（可调用 pave_terrain({x0}, {y0}, {x1}, {y1}, "
                f"tile_item={concrete_item!r})；严禁使用 stone-brick）"
            ),
        }

    def _island_areas(
        self,
        g: Grid,
        no_ai: list[tuple[float, float, float, float]],
        extra_keepout: list[tuple[int, int, int, int]],
        allow_meltable: bool = False,
    ) -> tuple[list[int], list[int], int]:
        """计算网格内每格所属连续干燥高地岛的连通面积（4 邻接 BFS），返回 (comp_id, comp_size, width)。"""
        h = len(g.rows)
        w = len(g.rows[0]) if h else 0
        if not h or not w:
            return [], [], 0
        dry_chars = (FREE | MELTABLE_CHARS) if allow_meltable else FREE
        x0, y0 = g.x0, g.y0
        dry = bytearray(h * w)
        for j in range(h):
            row = g.rows[j]
            base = j * w
            wy = y0 + j
            for i in range(w):
                if row[i] in dry_chars:
                    wx = x0 + i
                    if (not no_ai or not self.rt._in_boxes((wx, wy), no_ai)) and not any(
                        k[0] <= wx < k[2] and k[1] <= wy < k[3] for k in extra_keepout
                    ):
                        dry[base + i] = 1
        comp_id = [-1] * (h * w)
        comp_size: list[int] = []
        for start in range(h * w):
            if not dry[start] or comp_id[start] != -1:
                continue
            cid = len(comp_size)
            comp_id[start] = cid
            stack = [start]
            cnt = 0
            while stack:
                idx = stack.pop()
                cnt += 1
                j, i = divmod(idx, w)
                if i > 0:
                    nb = idx - 1
                    if dry[nb] and comp_id[nb] == -1:
                        comp_id[nb] = cid
                        stack.append(nb)
                if i + 1 < w:
                    nb = idx + 1
                    if dry[nb] and comp_id[nb] == -1:
                        comp_id[nb] = cid
                        stack.append(nb)
                if j > 0:
                    nb = idx - w
                    if dry[nb] and comp_id[nb] == -1:
                        comp_id[nb] = cid
                        stack.append(nb)
                if j + 1 < h:
                    nb = idx + w
                    if dry[nb] and comp_id[nb] == -1:
                        comp_id[nb] = cid
                        stack.append(nb)
            comp_size.append(cnt)
        return comp_id, comp_size, w

    def _other_bus_boxes(self) -> list[tuple[int, int, int, int]]:
        fn = getattr(self.rt, "_other_bus_keepout", None)
        return list(fn()) if callable(fn) else []

    def find_bus_site(
        self,
        center: tuple[float, float] | None = None,
        width: int = 160,
        north: int = 20,
        south: int = 60,
        searches: tuple[int, ...] = (256, 512, 1024),
        *,
        extra_keepout: list[tuple[int, int, int, int]] | None = None,
    ) -> tuple[int, int]:
        """在中心附近找一块 width×(north+south) 的空地（不压矿、不碰水/熔岩/油海/氨海/悬崖/建筑），返回总线原点 (x0, B)。
        - Fulgora：按 (160,80) → (110,60) → (80,48) 阶梯降级选出最大连续干燥高地主岛；
        - Aquilo：若纯干地放不下且已解锁 concrete，允许可融化冰面(M)参与选址并生成 concrete 预铺清单（严禁 stone-brick）。"""
        cx, cy = center or self.rt._center()
        _, no_ai = self.rt._zones()
        keepout = list(extra_keepout) if extra_keepout is not None else self._other_bus_boxes()
        self.rt._last_site_pave: dict[str, Any] | None = None
        planet = canonical_planet(self.rt.s.surface)
        grid_cache: dict[int, Grid] = {}
        island_cache: dict[tuple[int, bool], tuple[list[int], list[int], int]] = {}

        def get_grid(search: int) -> Grid:
            g = grid_cache.get(search)
            if g is None:
                self.ensure_chunks(cx - search / 2, cy - search / 2, cx + search / 2, cy + search / 2)
                x0, y0 = int(cx) - search // 2, int(cy) - search // 2
                g = self.rt.scan_grid(x0, y0, x0 + search, y0 + search)
                grid_cache[search] = g
            return g

        def get_islands(search: int, allow_m: bool) -> tuple[list[int], list[int], int]:
            key = (search, allow_m)
            res = island_cache.get(key)
            if res is None:
                res = self._island_areas(get_grid(search), no_ai, keepout, allow_meltable=allow_m)
                island_cache[key] = res
            return res

        def build_tiers() -> list[tuple[int, int, int]]:
            tiers = [(width, north, south)]
            for tw, tn, ts in FULGORA_SITE_TIERS:
                if (tw, tn, ts) != (width, north, south) and tw <= width and tn + ts <= north + south:
                    tiers.append((tw, tn, ts))
            return tiers

        if planet == "fulgora":
            tiers = build_tiers()
            for tw, tn, ts in tiers:
                # 若外层已扫描过大视野（例如前一级未找到），优先看最大已缓存视野以挑出真正的最大高地岛
                scan_order = [max(grid_cache)] + [s for s in searches if s not in grid_cache] if grid_cache else list(searches)
                for search in scan_order:
                    g = get_grid(search)
                    isl = get_islands(search, False)
                    cands = self._site_in(
                        cx, cy, tw, tn, ts, search, no_ai, many=True,
                        extra_keepout=keepout, grid=g, island_areas=isl,
                    )
                    if cands:
                        max_area = max(a for a, _, _, _ in cands)
                        top_island = [(d, bx, by) for a, d, bx, by in cands if a >= max_area * 0.98]
                        return self._pick_by_east_run(top_island, tn)
            raise CommandError(
                f"Fulgora 中心 {int(cx)},{int(cy)} 附近 {searches[-1]} 格内找不到足够大的连续干燥高地岛"
                f"（已依次尝试 {[(tw, tn + ts) for tw, tn, ts in tiers]}），请指定原点或放 [AI_ZONE] 标记"
            )

        if planet == "aquilo":
            # 1) 优先纯干地 / 已铺混凝土地块
            for search in searches:
                g = get_grid(search)
                cands = self._site_in(
                    cx, cy, width, north, south, search, no_ai, many=True,
                    extra_keepout=keepout, grid=g,
                )
                if cands:
                    return self._pick_by_east_run(cands, north)
            # 2) 已解锁 concrete 时允许可融化冰面(M)参与选址，并记录 concrete 预铺清单（严禁 stone-brick）
            concrete_item = self._aquilo_concrete_item()
            if concrete_item is None:
                raise CommandError(
                    f"Aquilo 中心 {int(cx)},{int(cy)} 附近 {searches[-1]} 格内找不到 {width}×{north + south} 的非冰面空地；"
                    "可融化冰面(M)建厂需先解锁 concrete 科技预铺混凝土（严禁使用 stone-brick）"
                )
            tiers = build_tiers()
            for tw, tn, ts in tiers:
                scan_order = [max(grid_cache)] + [s for s in searches if s not in grid_cache] if grid_cache else list(searches)
                for search in scan_order:
                    g = get_grid(search)
                    cands = self._site_in(
                        cx, cy, tw, tn, ts, search, no_ai, many=True,
                        allow_meltable=True, extra_keepout=keepout, grid=g,
                    )
                    if cands:
                        bx, by = self._pick_by_east_run(cands, tn, allow_meltable=True)
                        self.rt._last_site_pave = self.aquilo_pre_pave_plan(bx, by, tw, tn, ts, grid=g)
                        return bx, by
            raise CommandError(
                f"Aquilo 中心 {int(cx)},{int(cy)} 附近 {searches[-1]} 格内找不到可用的干地或可融化冰面(M)建地，"
                "请先用 pave_terrain 铺设 ice-platform + concrete 或指定原点"
            )

        for search in searches:
            g = get_grid(search)
            cands = self._site_in(
                cx, cy, width, north, south, search, no_ai, many=True,
                extra_keepout=keepout, grid=g,
            )
            if cands:
                return self._pick_by_east_run(cands, north)
        raise CommandError(f"中心 {int(cx)},{int(cy)} 附近 {searches[-1]} 格方块内找不到 {width}×{north + south} 的空地，"
                           f"请指定原点或放 [AI_ZONE] 标记")

    def ensure_chunks(self, x0: float, y0: float, x1: float, y1: float) -> int:
        """让游戏生成这个框里还没生成的区块（选址、总线往东延伸、地下穿越段扫描之前）。返回补生成的区块数。
        没生成的区块扫描时是硬障碍，放东西时游戏只报 blocked（2.1.24 实机：总线原点附近往东几十格就是没生成的区块）。"""
        r = min(16, int(math.ceil((y1 - y0) / 64)) + 1)     # 以中心为圆心、半径 r 个区块的方块
        cy = (y0 + y1) / 2
        step = (2 * r - 1) * 32
        n = 0
        cx = x0 + r * 32 - 32
        while True:
            try:
                res = self.rt.bridge.call("generate_chunks", {"center": {"x": cx, "y": cy}, "chunks": r,
                                                           "surface": self.rt.s.surface}) or {}
            except Exception as ex:  # noqa: BLE001 - 老 Mod / 测试替身没有这个命令：照旧
                log.debug("generate_chunks 失败：%s", ex)
                return n
            n += int(res.get("missing") or 0)
            if cx + r * 32 >= x1:
                return n
            cx += step

    def east_run(self, bx: int, by: int, north: int = 20, length: int = EAST_LOOK, *,
                 allow_meltable: bool = False) -> int:
        """总线原点 (bx, by) 往东 length 格内，车道带（往北 north 行）和走廊上第一段跨不过去的障碍
        （水/岩浆/油海/氨海/湿地/可融化冰面/悬崖、玩家建筑或其他总线区，宽度超过地下穿越段最大跨度）离原点多远。"""
        belt = self.rt.tech.best("belt", self.rt.data)
        ug = self.rt.data.underground_for(belt)
        pole = self.rt.tech.best("pole", self.rt.data)
        span = min(self.rt.data.undergrounds[ug].max_distance - 1, int(self.rt.data.poles[pole].wire_distance - 1.5))
        y0, y1 = by - north, by + 6
        g = self.rt.scan_grid(bx, y0, bx + length, y1)
        obs_chars = (LIQUID_CHARS | frozenset({"X"})) if allow_meltable else TERRAIN_OBSTACLE_CHARS
        other_ko = self._other_bus_boxes()
        run = 0
        width = 0
        for x in range(bx, bx + length):
            if any(k[0] <= x < k[2] and k[1] < y1 and y0 < k[3] for k in other_ko):
                return run
            col = [g.at((x, y)) for y in range(y0, y1)]
            if "H" in col:
                return run           # 玩家的建筑：不钻、不拆
            if any(ch in obs_chars for ch in col):
                width += 1
                if width > span:
                    return run
            else:
                run = x - bx + 1
                width = 0
        return length

    def _pick_by_east_run(self, cands: list[tuple[float, int, int]], north: int, k: int = 6, *,
                          allow_meltable: bool = False) -> tuple[int, int]:
        """离中心最近的几个候选原点（彼此至少隔 40 格）里，挑往东能走最远的（一样远挑近的）。"""
        picked: list[tuple[float, int, int]] = []
        for d, bx, by in cands:
            if all(abs(bx - px) + abs(by - py) >= 40 for _, px, py in picked):
                picked.append((d, bx, by))
            if len(picked) >= k:
                break
        scored = [(-self.east_run(bx, by, north, allow_meltable=allow_meltable), d, bx, by) for d, bx, by in picked]
        scored.sort()
        run, _, bx, by = scored[0]
        log.info("总线原点候选 %s，选 (%d,%d)，往东 %d 格内没有跨不过去的障碍",
                 [(bx_, by_, -r) for r, _, bx_, by_ in scored], bx, by, -run)
        return bx, by

    def _site_in(
        self,
        cx: float,
        cy: float,
        width: int,
        north: int,
        south: int,
        search: int,
        no_ai: list[tuple[float, float, float, float]],
        many: bool = False,
        *,
        allow_meltable: bool = False,
        extra_keepout: list[tuple[int, int, int, int]] | None = None,
        grid: Grid | None = None,
        island_areas: tuple[list[int], list[int], int] | None = None,
    ) -> Any:
        x0, y0 = int(cx) - search // 2, int(cy) - search // 2
        g = grid if grid is not None else self.rt.scan_grid(x0, y0, x0 + search, y0 + search)
        x0, y0 = g.x0, g.y0
        h = len(g.rows)
        w = len(g.rows[0]) if h else 0
        free_chars = (SITE_FREE | MELTABLE_CHARS) if allow_meltable else SITE_FREE
        ko = extra_keepout or []
        # 二维前缀和统计坏格
        pre = [[0] * (w + 1) for _ in range(h + 1)]
        for j in range(h):
            acc = 0
            row = g.rows[j]
            wy = y0 + j
            for i in range(w):
                wx = x0 + i
                ok = (
                    row[i] in free_chars
                    and (not no_ai or not self.rt._in_boxes((wx, wy), no_ai))
                    and not any(k[0] <= wx < k[2] and k[1] <= wy < k[3] for k in ko)
                )
                acc += 0 if ok else 1
                pre[j + 1][i + 1] = pre[j][i + 1] + acc
        H = north + south
        best: tuple[float, int, int] | None = None
        all_plain: list[tuple[float, int, int]] = []
        all_isl: list[tuple[int, float, int, int]] = []
        for j in range(0, h - H + 1, 2):
            for i in range(0, w - width + 1, 2):
                bad = pre[j + H][i + width] - pre[j][i + width] - pre[j + H][i] + pre[j][i]
                if bad:
                    continue
                bx, by = x0 + i, y0 + j + north
                d = math.hypot(bx + width / 2 - cx, by - cy)
                if island_areas is not None:
                    comp_id, comp_size, gw = island_areas
                    ci = comp_id[(j + north) * gw + (i + width // 2)]
                    area = comp_size[ci] if ci >= 0 else 0
                    all_isl.append((area, d, bx, by))
                else:
                    all_plain.append((d, bx, by))
                if best is None or d < best[0]:
                    best = (d, bx, by)
        if many:
            if island_areas is not None:
                all_isl.sort(key=lambda t: (-t[0], t[1], t[2], t[3]))
                return all_isl
            return sorted(all_plain)
        if best is None:
            return None
        return best[1], best[2]

    def init_main_bus(self, origin_x: int | None = None, origin_y: int | None = None,
                      initial_lanes: list[str] | None = None, supply: dict[str, float] | None = None,
                      belt: str | None = None) -> dict[str, Any]:
        """初始化主总线。原点为空时自动选址；initial_lanes 是从西端外部送料的车道。"""
        if self.rt.bm is not None and self.rt.bm.state.modules:
            raise CommandError("主总线已存在且已有产线；如需新工业区请调用 world_context(action='create_district')")
        self.rt._ensure_live()
        self.rt._last_site_pave = None
        if origin_x is None or origin_y is None:
            zones, _ = self.rt._zones()
            center = None
            if zones:
                l, u, r, b = zones[0]
                center = ((l + r) / 2, (u + b) / 2)
            origin_x, origin_y = self.find_bus_site(center)
        else:
            ox, oy = int(origin_x), int(origin_y)
            other_ko = self._other_bus_boxes()
            from server.planning.bus_district import bus_bounds_for_origin
            cand_box = bus_bounds_for_origin(ox, oy).as_tuple()
            for k in other_ko:
                if cand_box[0] < k[2] and k[0] < cand_box[2] and cand_box[1] < k[3] and k[1] < cand_box[3]:
                    raise CommandError(
                        f"指定原点 ({ox},{oy}) 与同表面已有工业区总线的固定边界 {list(k)} 重叠；"
                        "请换一个坐标或留空 origin_x/origin_y 让系统自动选址"
                    )
            origin_x, origin_y = ox, oy
        belt = belt or self.rt.tech.best("belt", self.rt.data)
        self.rt.bm = BusManager.create(int(origin_x), int(origin_y), initial_lanes or [], belt=belt,
                                    pole=self.rt.tech.best("pole", self.rt.data), supply=supply, data=self.rt.data,
                                    trim_shared=True)
        self.rt._save()
        g = self.rt.bm.state.geom
        out: dict[str, Any] = {
            "origin": [self.rt.bm.state.x0, self.rt.bm.state.B], "belt": belt, "lanes": initial_lanes or [],
            "slot_y": g.slot_y, "north_edge": g.north_edge(max(1, len(self.rt.bm.state.lanes))),
        }
        pre_pave = self.rt._last_site_pave
        if pre_pave is None and canonical_planet(self.rt.s.surface) == "aquilo":
            pre_pave = self.aquilo_pre_pave_plan(int(origin_x), int(origin_y))
        if pre_pave is not None:
            out["pre_pave"] = pre_pave
            out["warnings"] = [pre_pave["guidance"]]
        return out

    # ------------------------------------------------------------------ 落地

    @property
    def tier_map(self) -> dict[str, str]:
        return self.rt.bm.state.tier_map if self.rt.bm is not None else {}

    def _specs(self, ents: list[Entity]) -> list[dict[str, object]]:
        """发给游戏的实体规格：按在位升级换名表换成现在的档位（升级过以后新建的也用新档）。"""
        return [e.to_spec() for e in retier(ents, self.tier_map)]

    def _wait_job(self, job: int, timeout_s: float = 30.0) -> dict[str, Any]:
        import time
        t0 = time.monotonic()
        st: dict[str, Any] = {}
        while time.monotonic() - t0 < timeout_s:
            try:
                st = self.rt.bridge.call("job_status", {"id": job}) or {}
            except BridgeError as ex:
                if "找不到任务" in str(ex):
                    # Mod 只留最近的任务：早就建完、被清理掉的任务（重做某一步时等它的老任务）当作已结束
                    return {"state": "gone", "id": job}
                raise
            if st.get("state") != "running":
                break
            time.sleep(0.3)
        return st

    def _find_crossing_supply_rec(self, cr_id: str, old_cr: Any) -> Any:
        """查找拥有该穿越口的 AI 送料记录（采矿带或流体管线）；纯离线测试无外部送料记录时返回 None。"""
        old_top = tuple(old_cr.top)
        cr_keys = {_key(e) for e in old_cr.entities}
        for rid, rec in self.rt.supplier.recs.items():
            if cr_id in (rid, f"pipe:{rid}", f"railpipe:{rid}") or cr_id.startswith(f"{rid}:"):
                return rec
        for rec in self.rt.supplier.recs.values():
            if any(e.tile == old_top or _key(e) in cr_keys for e in rec.entities):
                return rec
        return None

    def _route_relocated_pipe(
        self,
        fluid: str,
        start: Tile,
        goals: set[Tile],
        world: list[Entity],
        planned: list[Entity],
        avoid: set[Tile],
        allow_tiles: set[Tile],
    ) -> list[Entity]:
        """穿越口北移重连流体管线：允许复用即将原位拆除的 AI 旧格（绝不放行玩家格或硬地形障碍）。"""
        from server.logistics.fluid import PUMP_SPAN, ROUTE_BUDGET, ROUTE_PAD
        from server.geometry.routers.pipe_router import PipeRouteError, PipeRouter
        from server.geometry.templates.fluids import PTG, fluid_tiles, neighbours, ptg_spans
        from server.geometry.templates.sa_machines import SA_FLUID_ENTITIES

        if not goals:
            raise CommandError(f"{fluid} 北移重连没有可用目标格")
        pts = [start] + list(goals)
        occ_f = {t for e in world + planned if e.name in SA_FLUID_ENTITIES for t in e.tiles()}
        back = [d for d in (N, E, S, W) if add(start, OPPOSITE[d]) in occ_f]
        start_d = back[0] if len(back) == 1 else None
        err = ""
        known = {t for e in world + planned for t in e.tiles()}
        _, foreign_base = fluid_tiles(world + planned, fluid)
        foreign_base |= self.rt.fluids._port_stubs(fluid)
        allp = [e for e in world + planned if e.name == PTG]
        spans = ptg_spans(allp)
        ptg_axes = {e.tile: (0 if e.d in (E, W) else 1) for e in allp}
        mod_boxes = self.rt.fluids._module_boxes()
        ends = set(pts)
        margin = self.rt.s_margin()

        for pad, budget in zip(ROUTE_PAD[:2], ROUTE_BUDGET[:2]):
            box = (
                min(p[0] for p in pts) - pad,
                min(p[1] for p in pts) - pad,
                max(p[0] for p in pts) + pad + 1,
                max(p[1] for p in pts) + pad + 1,
            )
            x0, y0, x1, y1 = box
            g = self.rt.scan_grid(x0, y0, x1, y1)
            humans_local = g.human_tiles()
            human_margin_tiles = {
                (hx + dx, hy + dy)
                for hx, hy in humans_local
                for dy in range(-margin, margin + 1)
                for dx in range(-margin, margin + 1)
            }
            safe_allow = {
                t for t in allow_tiles
                if g.at(t) not in ("H", "?")
                and g.at(t) not in TERRAIN_OBSTACLE_CHARS
                and t not in human_margin_tiles
            }
            # 老存档穿越口北移在总线自身固定北界以内重布线：排除本领地自身北界占位，仍严守 [NO_AI]、其他领地、既有供给实体与 band_avoid
            _, no_ai_reloc = self.rt._zones()
            other_ko_reloc = self._other_bus_boxes()
            forb_reloc: set[Tile] = set()
            for nb in no_ai_reloc:
                bx0_, by0_ = max(x0, math.floor(nb[0])), max(y0, math.floor(nb[1]))
                bx1_, by1_ = min(x1, math.ceil(nb[2])), min(y1, math.ceil(nb[3]))
                if bx0_ < bx1_ and by0_ < by1_:
                    forb_reloc |= {(x, y) for x in range(bx0_, bx1_) for y in range(by0_, by1_)}
            for ok_b in other_ko_reloc:
                bx0_, by0_ = max(x0, ok_b[0]), max(y0, ok_b[1])
                bx1_, by1_ = min(x1, ok_b[2]), min(y1, ok_b[3])
                if bx0_ < bx1_ and by0_ < by1_:
                    forb_reloc |= {(x, y) for x in range(bx0_, bx1_) for y in range(by0_, by1_)}
            for ent_s in self.rt.supplier.built_entities():
                for t_s in ent_s.tiles():
                    if x0 <= t_s[0] < x1 and y0 <= t_s[1] < y1 and t_s not in safe_allow:
                        forb_reloc.add(t_s)
            for t_p in self.rt.logistics_ctx.power_tiles:
                if x0 <= t_p[0] < x1 and y0 <= t_p[1] < y1:
                    forb_reloc.add(t_p)
            blocked_base = (
                (g.blocked_tiles(margin) - safe_allow)
                | forb_reloc
                | avoid
                | known
            )
            for bx0, by0, bx1, by1 in mod_boxes:
                if bx0 < x1 and x0 < bx1 and by0 < y1 and y0 < by1:
                    blocked_base |= {
                        (x, y)
                        for x in range(max(bx0, x0), min(bx1, x1))
                        for y in range(max(by0, y0), min(by1, y1))
                        if (x, y) not in ends
                    }
            foreign = set(foreign_base)
            for j, row in enumerate(g.rows):
                for i, ch in enumerate(row):
                    t = (x0 + i, y0 + j)
                    if ch == "A" and t not in known and t not in safe_allow:
                        foreign.add(t)
            near_foreign = neighbours(foreign)
            extra: set[Tile] = set()
            for _ in range(6):
                try:
                    router = PipeRouter(
                        self.rt.data, fluid, (x0, y0, x1 - 1, y1 - 1),
                        blocked_base | extra, near_foreign, spans, ptg_axes,
                    )
                    path = router.route(start, goals, max_expand=budget, start_d=start_d)
                    bad = self.rt.fluids._self_issues(path)
                    if not bad:
                        return router.with_pumps(path, None, PUMP_SPAN)
                except PipeRouteError as ex:
                    err = str(ex)
                    break
                extra |= bad
        raise CommandError(f"{fluid} 管线 {start} 找不到北移重连路线：{err[:160]}")

    def _extend_crossing_north(self, col: int, new_stub: int, mode: str = "instant") -> dict[str, Any]:
        """在总线向北增加新车道组前，安全将第 col 列老存档短穿越口及 AI 自身北侧送料段向北延伸：
        1) 离线规划加长直带 + 组间电杆 + 绕开新车道带的 AI 北侧送料段；
        2) 全量核对玩家建筑/地形冲突（绝不触碰或拆除任何玩家实体），失败时零改动回滚；
        3) 预检通过后按最小 diff 原位拆除旧 AI 段并原子建造新段，写回总线与 supply.json。"""
        bm = self.rt._need_bus()
        old_cr = next((cr for cr in bm.state.crossings if cr.col == col), None)
        if old_cr is None:
            return {"ok": False, "reason": f"第 {col} 列没有已登记的穿越口"}
        ext_plan = bm.plan_extend_crossing(col, new_stub)
        if ext_plan is None:
            return {"ok": False, "reason": f"第 {col} 列穿越口无法向北延伸到 {new_stub} 格（几何或电杆冲突）"}
        new_cr, added_cross = ext_plan
        if not added_cross:
            return {"ok": True, "col": col, "skipped": "净空已足够", "old_top": list(old_cr.top), "new_top": list(new_cr.top)}

        # 先检查新穿越口实体格本身是否踩到玩家建筑、禁区或地形障碍
        _, no_ai = self.rt._zones()
        other_ko = self._other_bus_boxes()
        add_tiles = {t for e in added_cross for t in e.tiles()}
        xs = [t[0] for t in add_tiles]
        ys = [t[1] for t in add_tiles]
        margin = self.rt.s_margin()
        g_chk = self.rt.scan_grid(min(xs) - margin - 2, min(ys) - margin - 2, max(xs) + margin + 3, max(ys) + margin + 3)
        for t in sorted(add_tiles):
            ch = g_chk.at(t)
            if ch == "H" or ch in TERRAIN_OBSTACLE_CHARS or ch == "?":
                return {"ok": False, "reason": f"穿越口第 {col} 列北侧格 {t} 有障碍({ch})，无法北移"}
            if self.rt._in_boxes(t, no_ai) or any(k[0] <= t[0] < k[2] and k[1] <= t[1] < k[3] for k in other_ko):
                return {"ok": False, "reason": f"穿越口第 {col} 列北侧格 {t} 落入 [NO_AI] 或其他工业区禁区"}
        # 玩家建筑保护边距也必须避开（不碰玩家建筑）
        humans = {(x, y) for y in range(g_chk.y0, g_chk.y1) for x in range(g_chk.x0, g_chk.x1) if g_chk.at((x, y)) == "H"}
        for hx, hy in humans:
            if any(abs(t[0] - hx) <= margin and abs(t[1] - hy) <= margin for t in add_tiles):
                return {"ok": False, "reason": f"穿越口第 {col} 列北侧紧邻玩家建筑 ({hx},{hy})，禁止北移"}

        rec = self._find_crossing_supply_rec(old_cr.id, old_cr)
        old_cr_keys = {_key(e) for e in old_cr.entities}
        had_cr_in_rec = rec is not None and any(_key(e) in old_cr_keys for e in rec.entities)
        remove_leg: list[Entity] = []
        remove_poles: list[Entity] = []
        new_leg: list[Entity] = []
        new_poles: list[Entity] = []
        orig_rec_entities: list[Entity] | None = None

        if rec is not None:
            orig_rec_entities = list(rec.entities)
            non_cr = [e for e in rec.entities if _key(e) not in old_cr_keys]
            if old_cr.fluid is None:
                # 沿传送带/地下带逆向追踪进入 old_cr.top 的 AI 北侧送料腿
                leg_pool = [
                    e for e in non_cr
                    if (e.name in BELTS or e.name in UNDERGROUNDS)
                    and e.role not in ("mine", "drill", "merge", "bus-cross", "tap")
                ]
                by_tile = {e.tile: e for e in leg_pool}
                ug_in_for_out: dict[Tile, Tile] = {}
                for e in leg_pool:
                    if e.name in UNDERGROUNDS and e.ug == "input":
                        reach = self.rt.data.undergrounds[e.name].max_distance
                        for step_k in range(1, reach + 1):
                            nt = add(e.tile, e.d, step_k)
                            oe = by_tile.get(nt)
                            if oe is not None and oe.name == e.name and oe.d == e.d and oe.ug == "output":
                                ug_in_for_out[nt] = e.tile
                                break
                chain: list[Entity] = []
                cur = tuple(old_cr.top)
                seen_t: set[Tile] = set()
                while cur in by_tile and cur not in seen_t:
                    ent = by_tile[cur]
                    seen_t.add(cur)
                    chain.append(ent)
                    if ent.name in UNDERGROUNDS and ent.ug == "output" and cur in ug_in_for_out:
                        cur = ug_in_for_out[cur]
                        continue
                    prev = next(
                        (t for t, pe in by_tile.items()
                         if t not in seen_t and not (pe.name in UNDERGROUNDS and pe.ug == "input")
                         and add(t, pe.d) == cur),
                        None,
                    )
                    if prev is None:
                        break
                    cur = prev
                if chain:
                    safe_y = new_cr.top[1] - 2
                    cut_idx: int | None = None
                    for i, ent in enumerate(chain):
                        if ent.name in BELTS and ent.y <= safe_y and all(c_e.y <= new_cr.top[1] - 1 for c_e in chain[i:]):
                            cut_idx = i
                            break
                    if cut_idx is not None:
                        remove_leg = chain[:cut_idx]
                        keep_ent = chain[cut_idx]
                        rejoin_start = add(keep_ent.tile, keep_ent.d)
                        rejoin_d_in = keep_ent.d
                    else:
                        remove_leg = list(chain)
                        first_ent = chain[-1]
                        rejoin_start = first_ent.tile
                        mine_in = next(
                            (e.d for e in non_cr if e.role == "mine" and e.name in BELTS
                             and add(e.tile, e.d) == rejoin_start),
                            None,
                        )
                        rejoin_d_in = mine_in if mine_in is not None else first_ent.d
                    # 落在待扩张车道行带内的 AI 自建电线杆也一并北移重接
                    band_y0, band_y1 = new_cr.top[1] + 1, old_cr.top[1]
                    remove_poles = [
                        e for e in non_cr
                        if e.name in self.rt.data.poles and band_y0 <= e.y <= band_y1
                        and not any(m_e.role == "drill" and abs(m_e.x - e.x) <= 4 and abs(m_e.y - e.y) <= 4 for m_e in non_cr)
                    ]
                    rem_keys = {_key(e) for e in remove_leg + remove_poles}
                    rem_tiles = {t for e in remove_leg + remove_poles for t in e.tiles()}
                    # 临时从 rec.entities 移除待拆旧腿，规划新北段（失败时原样恢复）
                    rec.entities = [e for e in rec.entities if _key(e) not in rem_keys]
                    try:
                        band_x0 = min(rejoin_start[0], col, bm.state.x0) - 20
                        band_x1 = max(rejoin_start[0], col, bm.next_slot_x()) + 20
                        band_avoid = {
                            (x, y)
                            for x in range(band_x0, band_x1 + 1)
                            for y in range(band_y0, band_y1 + 1)
                        }
                        # 保留穿越口自身列以外的车道扩张带作为禁区，逼迫新腿严格走 new_cr.top 以北
                        band_avoid -= {t for e in new_cr.entities for t in e.tiles()}
                        belt_name = next((e.name for e in remove_leg if e.name in BELTS), bm.state.belt_now)
                        # 老存档穿越口北移在总线自身固定北界以内重布线：放行 new_cr.top 以北的本领地北向预留带（仍受人类边距/[NO_AI]/band_avoid 硬约束）
                        reloc_allow = set(rem_tiles)
                        snap_reloc = self.rt.store.snapshot(self.rt.s.surface) if hasattr(self.rt, "store") else None
                        lease_reloc = (
                            snap_reloc.spatial.districts.get(self.rt.active_district_id)
                            if snap_reloc is not None
                            else None
                        )
                        if lease_reloc is not None:
                            rb = lease_reloc.bounds
                            rx0, rx1 = max(rb.x0, band_x0), min(rb.x1, band_x1 + 1)
                            ry0, ry1 = rb.y0, min(rb.y1, new_cr.top[1] + 1)
                            for ry in range(ry0, ry1):
                                for rx in range(rx0, rx1):
                                    t_r = (rx, ry)
                                    if t_r not in band_avoid and not any(
                                        k[0] <= rx < k[2] and k[1] <= ry < k[3] for k in other_ko
                                    ):
                                        reloc_allow.add(t_r)
                        new_leg = self.rt.supplier.route(
                            belt_name, rejoin_start, rejoin_d_in, tuple(new_cr.top), S,
                            list(new_cr.entities), band_avoid, wide=False, allow_tiles=reloc_allow,
                        )
                        if remove_poles:
                            keep_poles = [e.tile for e in rec.entities if e.name in self.rt.data.poles]
                            taken_p = {t for e in rec.entities + new_cr.entities + new_leg for t in e.tiles()} | band_avoid
                            if keep_poles and new_leg:
                                try:
                                    new_poles = self.rt.supplier.poles_along(
                                        new_leg, [tuple(new_cr.anchor)], keep_poles, bm.state.pole, taken_p,
                                    )
                                except Exception:  # noqa: BLE001 - 新北端杆已可能直连现网
                                    new_poles = []
                    except Exception as ex:  # noqa: BLE001
                        rec.entities = orig_rec_entities
                        return {"ok": False, "reason": f"北侧送料腿重布线失败：{ex}"}
                else:
                    # 无追踪到的北侧送料链时，确认新穿越口与旧送料实体无碰撞
                    new_cr_tiles = {t for e in new_cr.entities for t in e.tiles()}
                    if any(t in new_cr_tiles for e in non_cr for t in e.tiles()):
                        rec.entities = orig_rec_entities
                        return {"ok": False, "reason": f"第 {col} 列北移新穿越口与既有送料实体碰撞"}
            else:
                # 流体管线穿越口北移：识别扩张带内管道/地下管道/泵/电杆，成对移除跨界地下管道并在 new_cr.top 以北重连校验
                from server.geometry.routers.pipe_router import densify
                from server.geometry.templates.fluids import PIPE, PTG, PUMP, fluid_boxes, ptg_pairs

                band_y0, band_y1 = new_cr.top[1] + 1, old_cr.top[1]
                bus_x0 = min(bm.state.x0, col) - 12
                bus_x1 = max(bm.state.end_x, bm.next_slot_x(), col) + 24
                conduits = [e for e in non_cr if e.name in (PIPE, PTG, PUMP)]
                # 不可搬迁的流体生产源（抽油机/抽水机）若直接被新穿越口或扩张带覆盖则拒绝北移
                fixed_sources = [e for e in non_cr if e.name in ("pumpjack", "offshore-pump")]
                new_cr_tiles = {t for e in new_cr.entities for t in e.tiles()}
                if any(
                    t in new_cr_tiles or (band_y0 <= t[1] <= band_y1 and bus_x0 <= t[0] <= bus_x1)
                    for e in fixed_sources for t in e.tiles()
                ):
                    rec.entities = orig_rec_entities
                    return {"ok": False, "reason": f"第 {col} 列扩张带内有抽油机/抽水机，无法安全北移"}

                pairs_map, _ = ptg_pairs(conduits)
                sym_pairs: dict[int, int] = {}
                for ia, ib in pairs_map.items():
                    sym_pairs[ia] = ib
                    sym_pairs[ib] = ia

                rem_idx: set[int] = set()
                for idx_c, e in enumerate(conduits):
                    tiles_e = list(e.tiles())
                    if any(band_y0 <= ty <= band_y1 and bus_x0 <= tx <= bus_x1 for tx, ty in tiles_e):
                        rem_idx.add(idx_c)
                    elif tuple(new_cr.top) in tiles_e and e.name != PIPE:
                        # new_cr.top 格上不能留 PTG/泵，需移除重接
                        rem_idx.add(idx_c)
                # 闭包：地下管道成对移除，杜绝遗留孤立半对 PTG
                changed_p = True
                while changed_p:
                    changed_p = False
                    for idx_c in list(rem_idx):
                        partner = sym_pairs.get(idx_c)
                        if partner is not None and partner not in rem_idx:
                            rem_idx.add(partner)
                            changed_p = True

                remove_leg = [conduits[i] for i in sorted(rem_idx)]
                remove_poles = [
                    e for e in non_cr
                    if e.name in self.rt.data.poles
                    and band_y0 <= e.y <= band_y1
                    and bus_x0 <= e.x <= bus_x1
                    and not any(
                        abs(src.x - e.x) <= 4 and abs(src.y - e.y) <= 4
                        for src in fixed_sources
                    )
                ]
                rem_keys = {_key(e) for e in remove_leg + remove_poles}
                rem_tiles = {t for e in remove_leg + remove_poles for t in e.tiles()}
                world_before = list(self.rt.fluids._world())
                before_fl_issues = {(i.kind, i.at) for i in self.rt.fluids._check_fluid_net(world_before, fed=False).issues}

                rec.entities = [e for e in rec.entities if _key(e) not in rem_keys]
                try:
                    kept_non_cr = [e for e in non_cr if _key(e) not in rem_keys]
                    kept_north = [
                        e for e in kept_non_cr
                        if e.name in (PIPE, PTG, PUMP, "pumpjack", "offshore-pump")
                        and any(ty <= new_cr.top[1] for _, ty in e.tiles())
                    ]
                    band_avoid = {
                        (x, y)
                        for x in range(bus_x0, bus_x1 + 1)
                        for y in range(band_y0, band_y1 + 1)
                    } - new_cr_tiles

                    world_now = [e for e in self.rt.fluids._world() if _key(e) not in old_cr_keys and _key(e) not in rem_keys]
                    world_now_tiles = {t for e in world_now + list(new_cr.entities) for t in e.tiles()}

                    def _fluid_connected_indices(pool: list[Entity], seed_count: int) -> set[int]:
                        """从 pool[:seed_count]（新穿越口流体实体）出发，按管道/地下管道/泵/接口邻接 BFS 求连通集合。"""
                        pmap, _ = ptg_pairs(pool)
                        adj: dict[int, set[int]] = {i: set() for i in range(len(pool))}
                        for ia, ib in pmap.items():
                            adj[ia].add(ib)
                            adj[ib].add(ia)
                        port_owner: dict[tuple[Tile, Tile], list[int]] = {}
                        for i, ent in enumerate(pool):
                            for bx in fluid_boxes(ent, self.rt.data) or []:
                                for own, tgt in bx.points:
                                    port_owner.setdefault((own, tgt), []).append(i)
                        for (own, tgt), owners in port_owner.items():
                            rev = port_owner.get((tgt, own))
                            if rev:
                                for i in owners:
                                    for j in rev:
                                        if i != j:
                                            adj[i].add(j)
                                            adj[j].add(i)
                        seen_i = set(range(seed_count))
                        stk = list(seen_i)
                        while stk:
                            u = stk.pop()
                            for v in adj[u]:
                                if v not in seen_i:
                                    seen_i.add(v)
                                    stk.append(v)
                        return seen_i

                    new_cr_fluid = [e for e in new_cr.entities if e.name in (PIPE, PTG, PUMP)]
                    top_pipe_kept = any(e.name == PIPE and e.tile == tuple(new_cr.top) for e in kept_north)

                    def _open_ports_of(ents: list[Entity], occ_t: set[Tile]) -> set[Tile]:
                        out_g: set[Tile] = set()
                        for ent in ents:
                            for bx in fluid_boxes(ent, self.rt.data) or []:
                                for _, tgt in bx.points:
                                    if tgt[1] <= new_cr.top[1] and tgt not in occ_t and tgt not in band_avoid:
                                        out_g.add(tgt)
                        return out_g

                    cur_occ = set(world_now_tiles)
                    if kept_north and not top_pipe_kept:
                        goal_tiles = _open_ports_of(kept_north, cur_occ)
                        if not goal_tiles:
                            raise CommandError("扩张带以北没有可接入的流体管口")
                        seg0 = self._route_relocated_pipe(
                            old_cr.fluid, tuple(new_cr.top), goal_tiles,
                            world_now, list(new_cr.entities), band_avoid, rem_tiles,
                        )
                        new_leg.extend(seg0)
                        cur_occ |= {t for e in seg0 for t in e.tiles()}

                    # 核对是否仍有因拆除横管而失联的北侧分支（例如双抽油机支管在扩张带汇入），逐支在带北重连
                    for _ in range(4):
                        if not kept_north:
                            break
                        pool = new_cr_fluid + list(new_leg) + kept_north
                        reached = _fluid_connected_indices(pool, len(new_cr_fluid))
                        base_off = len(new_cr_fluid) + len(new_leg)
                        unreached = [kept_north[k] for k in range(len(kept_north)) if (base_off + k) not in reached]
                        if not unreached:
                            break
                        u_goals = _open_ports_of(unreached, cur_occ)
                        reached_north = [
                            pool[i] for i in reached
                            if pool[i].name == PIPE and pool[i].y <= new_cr.top[1]
                        ]
                        starts = sorted(
                            _open_ports_of(reached_north, cur_occ),
                            key=lambda t: (abs(t[0] - col) + abs(t[1] - new_cr.top[1])),
                        )
                        if not u_goals or not starts:
                            raise CommandError("北移后存在无法重连的失联北侧管段")
                        reconn: list[Entity] | None = None
                        for st_t in starts[:4]:
                            try:
                                reconn = self._route_relocated_pipe(
                                    old_cr.fluid, st_t, u_goals,
                                    world_now, list(new_cr.entities) + list(new_leg), band_avoid, rem_tiles,
                                )
                                break
                            except CommandError:
                                continue
                        if reconn is None:
                            raise CommandError("北移后分支流体管段无法重连")
                        new_leg.extend(reconn)
                        cur_occ |= {t for e in reconn for t in e.tiles()}

                    if kept_north:
                        pool_chk = new_cr_fluid + list(new_leg) + kept_north
                        reached_chk = _fluid_connected_indices(pool_chk, len(new_cr_fluid))
                        base_off = len(new_cr_fluid) + len(new_leg)
                        if any((base_off + k) not in reached_chk for k in range(len(kept_north))):
                            raise CommandError("北移后仍有北侧流体管段未接入穿越口")

                    # 泵与电线杆北移补电（即便 new_leg 为空、直管直连时也重连扩张带内拆除的电线杆）
                    keep_poles = [e.tile for e in kept_non_cr if e.name in self.rt.data.poles]
                    bus_poles = [tuple(new_cr.anchor)] + [e.tile for e in bm.state.poles]
                    taken_p = world_now_tiles | {t for e in new_leg for t in e.tiles()} | band_avoid
                    if new_leg and any(e.name == PUMP for e in new_leg):
                        pp = self.rt.fluids._pump_poles(
                            new_leg, bus_poles + keep_poles, bm.state.pole, taken_p, band_avoid,
                        )
                        new_poles.extend(pp)
                        taken_p |= {e.tile for e in pp}
                    if remove_poles and keep_poles:
                        pole_guide = densify(new_leg) if new_leg else [e for e in new_cr.entities if e.name == PIPE]
                        if pole_guide:
                            try:
                                ps = self.rt.supplier.poles_along(
                                    pole_guide, [tuple(new_cr.anchor)], keep_poles, bm.state.pole, taken_p,
                                )
                                new_poles.extend(ps)
                            except Exception:  # noqa: BLE001 - 新北端杆可能已直连保留电杆
                                pass

                    # 离线全量核对重连后的流体网络与零碰撞
                    world_after = world_now + list(new_cr.entities) + list(new_leg) + list(new_poles)
                    after_fl = self.rt.fluids._check_fluid_net(world_after, fed=False)
                    new_fl_issues = [i for i in after_fl.issues if (i.kind, i.at) not in before_fl_issues]
                    if new_fl_issues:
                        raise CommandError(f"流体网络校验不通过：{[i.detail for i in new_fl_issues[:3]]}")
                    cols_after = Layout(entities=world_after).collisions()
                    if cols_after:
                        raise CommandError(f"北移后存在实体碰撞：{cols_after[:3]}")
                except Exception as ex:  # noqa: BLE001
                    rec.entities = orig_rec_entities
                    return {"ok": False, "reason": f"北侧流体管线重布线失败：{ex}"}

        before_ents = list(old_cr.entities) + list(remove_leg) + list(remove_poles)
        after_ents = list(new_cr.entities) + list(new_leg) + list(new_poles)
        diff = layout_diff(Layout(entities=before_ents), Layout(entities=after_ents))
        removed_tiles = {t for e in diff.remove for t in e.tiles()}
        check = [e for e in diff.add if not (set(e.tiles()) & removed_tiles)]
        if check:
            xs_ = [e.x for e in check] + [e.x + e.w for e in check]
            ys_ = [e.y for e in check] + [e.y + e.h for e in check]
            self.ensure_chunks(min(xs_) - 16, min(ys_) - 16, max(xs_) + 16, max(ys_) + 16)
            pre = self.rt.bridge.call("check_placement", {"entities": self._specs(check), "mode": mode,
                                                       "surface": self.rt.s.surface}) or {}
            conflicts = lua_list(pre.get("conflicts"))
            if conflicts or int((pre.get("preflight") or {}).get("conflict", 0)) > 0:
                if rec is not None and orig_rec_entities is not None:
                    rec.entities = orig_rec_entities
                return {
                    "ok": False,
                    "reason": f"北移预检冲突 {len(conflicts)} 处，例 {[(c.get('name'), c.get('x'), c.get('y'), c.get('reason')) for c in conflicts[:3]]}",
                }
        if diff.add or diff.remove:
            if mode == "character" and diff.remove:
                rem_boxes = [[[e.x + 0.1, e.y + 0.1], [e.x + e.w - 0.1, e.y + e.h - 0.1]] for e in diff.remove]
                sub = self.rt.bridge.call("build", {"entities": self._specs(diff.add), "mode": mode,
                                                 "label": f"cross-extend:{col}", "atomic": True,
                                                 "remove_ai": rem_boxes, "surface": self.rt.s.surface}) or {}
            else:
                for e in diff.remove:
                    self.rt.bridge.call("deconstruct_ai", {
                        "area": [[e.x + 0.1, e.y + 0.1], [e.x + e.w - 0.1, e.y + e.h - 0.1]],
                        "mode": "instant", "surface": self.rt.s.surface,
                    })
                sub = (self.rt.bridge.call("build", {"entities": self._specs(diff.add), "mode": mode,
                                                  "label": f"cross-extend:{col}", "atomic": True,
                                                  "surface": self.rt.s.surface}) or {}) if diff.add else {"accepted": True}
            if not sub.get("accepted"):
                if rec is not None and orig_rec_entities is not None:
                    rec.entities = orig_rec_entities
                return {"ok": False, "reason": f"游戏拒绝北移施工：{sub.get('reason')}"}
            if mode in ("instant", "ghost") and sub.get("job") is not None:
                self._wait_job(int(sub["job"]))

        bm.update_crossing(new_cr)
        if rec is not None:
            # 替换 rec.entities 中的旧穿越口与旧北腿；流体管线 rec 原本剥离了穿越口实体，绝不重复写入防 world 重复
            keep_base = [e for e in rec.entities if _key(e) not in old_cr_keys]
            if old_cr.fluid is None or had_cr_in_rec:
                rec.entities = keep_base + list(new_cr.entities) + list(new_leg) + list(new_poles)
            else:
                rec.entities = keep_base + list(new_leg) + list(new_poles)
            if old_cr.fluid is None:
                rem_tile_set = {t for e in remove_leg for t in e.tiles()}
                add_belt_tiles = [e.tile for e in new_leg if e.name in BELTS]
                for feed in rec.feeds.values():
                    feed.tiles = [t for t in feed.tiles if tuple(t) not in rem_tile_set] + add_belt_tiles
            self.rt.supplier.save()
        rem_asset_ids = (
            self.rt.store.snapshot(self.rt.s.surface).asset_ledger().ai_asset_ids_at_tiles(removed_tiles)
            if removed_tiles and hasattr(self.rt, "store")
            else []
        )
        add_assets = entities_to_asset_records(
            diff.add,
            owner="ai",
            district_id=self.rt.active_district_id,
            module_id=f"cross:{col}",
        )
        self.rt._save(
            upsert_assets=add_assets,
            remove_assets=rem_asset_ids,
            mutate_asset_ids=rem_asset_ids,
        )
        log.info("穿越口第 %d 列已安全北移：%s -> %s（拆 %d / 建 %d）",
                 col, list(old_cr.top), list(new_cr.top), len(diff.remove), len(diff.add))
        return {
            "ok": True,
            "col": col,
            "old_top": list(old_cr.top),
            "new_top": list(new_cr.top),
            "removed": len(diff.remove),
            "added": len(diff.add),
        }

    def _ensure_crossing_clearance(self, target_state: Any = None, extra_lanes: int = 0,
                                   mode: str = "instant") -> tuple[bool, str]:
        """检查总线即将到达的车道数是否会撞上老穿越口北端；如有缺口，先安全北移 AI 穿越口与北段送料带。
        若当前正在执行多步计划（lane_reserve > 0），一次性将北端伸出 Supplier.keepout()[2] 以北，避免重布线被自身禁区挡死。"""
        bm = self.rt._need_bus()
        st_ref = target_state or bm.state
        shortfalls = bm.crossing_stub_shortfalls(st_ref, extra_lanes=extra_lanes)
        lres = int(getattr(self.rt, "lane_reserve", 0) or 0)
        ko_north = st_ref.geom.north_edge(len(st_ref.lanes) + lres) - 2 if lres > 0 else None
        for sf in shortfalls:
            target_stub = int(sf["target_stub"])
            if ko_north is not None:
                top_ug_y = st_ref.geom.B - GROUP_PITCH * (int(sf["groups"]) - 1) - 5
                # 保证 new_cr.top[1] = top_ug_y - stub - 1 <= ko_north - 2，给北侧重布线留出禁区外净空
                need_for_ko = top_ug_y - (ko_north - 2) - 1
                if need_for_ko > target_stub:
                    target_stub = -(-need_for_ko // GROUP_PITCH) * GROUP_PITCH
            res = self._extend_crossing_north(int(sf["col"]), target_stub, mode=mode)
            if not res.get("ok"):
                return False, (
                    f"第 {sf['col']} 列穿越口北端净空不足（当前 {sf['cur_stub']} 格，需至少 {sf['need_stub']} 格），"
                    f"且无法安全北移：{res.get('reason')}；建议调用 create_bus(...) 开辟新工业区"
                )
        return True, ""

    def place_module(self, lay: Layout, module_id: str, kind: str, mode: str | None = None,
                     attempts: int = 6, terrain_attempts: int = 30) -> PlaceResult:
        """把模板放进总线槽位并在游戏里施工。地图冲突就跳到下一个槽位。

        只撞上地形（水、悬崖）的槽位不计入 attempts：总线南边是一片湖时要一直往东越过去，最多试 terrain_attempts 个槽位。"""
        bm = self.rt._need_bus()
        mode = self.rt._mode(mode)
        reserved: list[tuple[int, int]] = []
        last = ""
        _, no_ai = self.rt._zones()
        other_ko = self._other_bus_boxes()
        hard = 0
        bridged = 0
        extended_cross = 0
        chunks_done = False
        overflow_allocated = False
        overflow_notice: list[str] = []
        strict_bounds = bool(getattr(self.rt, "strict_district_bounds", True))
        auto_overflow = bool(getattr(self.rt, "auto_overflow_district", True))
        lay_work = lay
        for k in range(1, terrain_attempts + 1):
            if hard >= attempts:
                break
            trial = BusManager(bm.state.model_copy(deep=True), self.rt.data)
            added_west_lanes = False
            try:
                # 跨领地溢出后若当前新总线缺少某条非外部进料车道，但同表面其他领地已有该物品车道，
                # 则在当前领地自动开设西侧 ExternalPort 进料车道（from_west=True），避免退化成北向走廊假外部口
                missing_bus_in = list(
                    dict.fromkeys(
                        p.items[0]
                        for p in lay_work.ports
                        if p.kind == "in"
                        and not p.external
                        and len(p.items) == 1
                        and not trial.state.lanes_of(p.items[0])
                    )
                )
                if missing_bus_in and hasattr(self.rt, "store"):
                    snap_cur = self.rt.store.snapshot(self.rt.s.surface)
                    other_bus_items: set[str] = set()
                    for odid, blob in snap_cur.district_data.items():
                        if odid == self.rt.active_district_id or not isinstance(blob, dict):
                            continue
                        bst = blob.get("bus_state")
                        if isinstance(bst, dict):
                            for ln_raw in bst.get("lanes") or []:
                                if isinstance(ln_raw, dict) and ln_raw.get("item"):
                                    other_bus_items.add(str(ln_raw["item"]))
                    cap_now = trial.lane_cap(trial.state)
                    for it_m in missing_bus_in:
                        if it_m in other_bus_items:
                            trial.add_lane(it_m, supply=cap_now)
                            added_west_lanes = True
                if added_west_lanes and lay_work.info.get("tap_from"):
                    local_mids = {m.id for m in trial.state.modules}
                    tf_raw = lay_work.info.get("tap_from") or {}
                    if isinstance(tf_raw, dict):
                        stale_keys = [
                            item_k
                            for item_k, ref_v in tf_raw.items()
                            if isinstance(ref_v, dict) and ref_v.get("module") and ref_v.get("module") not in local_mids
                        ]
                        if stale_keys:
                            lay_work = lay_work.model_copy(deep=True)
                            tf_copy = dict(lay_work.info.get("tap_from") or {})
                            for sk in stale_keys:
                                tf_copy.pop(sk, None)
                            if tf_copy:
                                lay_work.info["tap_from"] = tf_copy
                            else:
                                lay_work.info.pop("tap_from", None)
                res: AddResult = trial.add_module(lay_work, module_id, kind)
                if added_west_lanes:
                    res = res.model_copy(
                        update={
                            "diff": layout_diff(bm.full_layout(), trial.full_layout()),
                            "new_lanes": list(trial.state.lanes[len(bm.state.lanes):]),
                        }
                    )
            except (BusError, BusGeometryError, RouteError) as ex:
                return PlaceResult(ok=False, module=module_id, attempts=k, reserved=reserved, reason=f"离线布置失败：{ex}")
            # 固定边界领地校验（strict_district_bounds / auto_overflow_district 模式在施工前拦截或自动开辟新领地）
            if (strict_bounds or auto_overflow) and hasattr(self.rt, "bus_compiler"):
                bounds, ov = self.rt.bus_compiler.check_bounds(self.rt.s.surface, self.rt.active_district_id, trial)
                if ov:
                    if auto_overflow and not overflow_allocated and hasattr(self.rt, "allocate_overflow_district"):
                        old_did = self.rt.active_district_id
                        needed_lanes = list(
                            dict.fromkeys(
                                it
                                for p in lay_work.ports
                                if p.kind == "in" and not p.external
                                for it in p.items
                            )
                        )
                        need_w = max(DEFAULT_BUS_WIDTH, int(res.module.width) + 32)
                        need_h = max(
                            DEFAULT_BUS_HEIGHT,
                            DEFAULT_BUS_NORTH_PAD + int(trial.state.geom.slot_y - trial.state.B) + int(res.module.height) + 6,
                        )
                        new_dist = self.rt.allocate_overflow_district(
                            belt=bm.state.belt_now,
                            initial_lanes=needed_lanes or None,
                            width=need_w,
                            height=need_h,
                        )
                        bm = self.rt._need_bus()
                        other_ko = self._other_bus_boxes()
                        overflow_allocated = True
                        chunks_done = False
                        # 清除指向旧领地模块 ID 的跨区车道引用，让新领地直接从导出的西侧 ExternalPort 车道取料
                        if lay_work.info.get("tap_from") or lay_work.info.get("feed_to"):
                            lay_work = lay_work.model_copy(deep=True)
                            lay_work.info.pop("tap_from", None)
                            lay_work.info.pop("feed_to", None)
                        notice = (
                            f"原总线领地 {old_did} 固定边界 {list(bounds.as_tuple())} 已满，"
                            f"已自动开辟并切换至新领地 {new_dist['district_id']}（bounds={new_dist['bounds']}）"
                        )
                        if needed_lanes:
                            notice += (f"；新领地的 {needed_lanes} 车道是西端外部来料，目前没有任何东西往里送，"
                                       "产线建好也不会运转：建好后调 plan_logistics(kind='supply_ports', spec={'plan_id': 本计划}) "
                                       "会从别的领地同物品车道东端拉带接到车道头；接不上再用 "
                                       "plan_factory(goal_type='smelting', spec={'resource': 板子}) 在车道头补冶炼")
                        overflow_notice.append(notice)
                        continue
                    return PlaceResult(
                        ok=False,
                        module=module_id,
                        attempts=k,
                        reserved=reserved,
                        reason=(
                            f"模块 {module_id} 超出总线领地 {self.rt.active_district_id} 固定边界 "
                            f"{list(bounds.as_tuple())}，请调用 allocate_overflow_district() 或 create_bus(...) 开辟新领地"
                        ),
                    )
            # 检查总线长度上限：超过 1800 格提示开辟独立新工业区
            bus_len = max(trial.state.end_x, res.module.x + res.module.width) - trial.state.x0
            if bus_len > MAX_BUS_LENGTH:
                return PlaceResult(
                    ok=False, module=module_id, attempts=k, reserved=reserved,
                    reason=(
                        f"当前总线长度将达 {bus_len} 格（超过上限 {MAX_BUS_LENGTH} 格），"
                        "继续向东延伸会导致运距过长与拥堵；建议调用 create_bus('zone-2') 开辟新工业区"
                    ),
                )
            # 若本次新增车道组超出老穿越口北端净空，先安全北移 AI 穿越口与北段送料带再重试
            if bm.crossing_stub_shortfalls(trial.state) and extended_cross < 4:
                ok_ext, why_ext = self._ensure_crossing_clearance(trial.state, mode=mode)
                if not ok_ext:
                    return PlaceResult(ok=False, module=module_id, attempts=k, reserved=reserved, reason=why_ext)
                extended_cross += 1
                continue
            removed_tiles = {t for e in res.diff.remove for t in e.tiles()}
            check = [e for e in res.diff.add if not set(e.tiles()) & removed_tiles]
            if check and not chunks_done:
                # 新加的实体所在的区块先生成出来（没生成的区块游戏只报 blocked）
                xs_ = [e.x for e in check] + [e.x + e.w for e in check]
                ys_ = [e.y for e in check] + [e.y + e.h for e in check]
                self.ensure_chunks(min(xs_) - 32, min(ys_) - 32, max(xs_) + 32, max(ys_) + 32)
                chunks_done = True
            pre = self.rt.bridge.call("check_placement", {"entities": self._specs(check), "mode": mode,
                                                       "surface": self.rt.s.surface}) or {}
            conflicts = lua_list(pre.get("conflicts")) + self._port_terrain(res.module)
            for e in check:
                if any(self.rt._in_boxes(t, no_ai) for t in e.tiles()):
                    cx, cy = e.center()
                    conflicts.append({"name": e.name, "x": cx, "y": cy, "reason": "no_ai_zone", "what": "[NO_AI]"})
                elif other_ko and any(k_[0] <= t[0] < k_[2] and k_[1] <= t[1] < k_[3] for t in e.tiles() for k_ in other_ko):
                    cx, cy = e.center()
                    conflicts.append({"name": e.name, "x": cx, "y": cy, "reason": "other_bus", "what": "其他工业区总线"})
            if not conflicts and int((pre.get("preflight") or {}).get("conflict", 0)) == 0:
                if mode == "character" and res.diff.remove:
                    # 拟真角色模式不作弊瞬拆：把待替换的 AI 旧带交给角色先亲手挖回背包，再放分流器/地下带
                    rem_boxes = [[[e.x + 0.1, e.y + 0.1], [e.x + e.w - 0.1, e.y + e.h - 0.1]] for e in res.diff.remove]
                    sub = self.rt.bridge.call("build", {"entities": self._specs(res.diff.add), "mode": mode,
                                                     "label": module_id, "atomic": True, "remove_ai": rem_boxes,
                                                     "surface": self.rt.s.surface}) or {}
                else:
                    for e in res.diff.remove:
                        x0, y0 = e.x, e.y
                        self.rt.bridge.call("deconstruct_ai", {"area": [[x0 + 0.1, y0 + 0.1], [x0 + e.w - 0.1, y0 + e.h - 0.1]],
                                                            "mode": "instant", "surface": self.rt.s.surface})
                    sub = self.rt.bridge.call("build", {"entities": self._specs(res.diff.add), "mode": mode,
                                                     "label": module_id, "atomic": True, "surface": self.rt.s.surface}) or {}
                if not sub.get("accepted"):
                    return PlaceResult(ok=False, module=module_id, attempts=k, reserved=reserved,
                                       reason=f"游戏拒绝施工：{sub.get('reason')} {lua_list(sub.get('conflicts'))[:3]}")
                if mode in ("instant", "ghost") and sub.get("job") is not None:
                    self._wait_job(int(sub["job"]))
                self.rt.bm = trial
                rem_ids = (
                    self.rt.store.snapshot(self.rt.s.surface).asset_ledger().ai_asset_ids_at_tiles(removed_tiles)
                    if removed_tiles and hasattr(self.rt, "store")
                    else []
                )
                add_assets = entities_to_asset_records(
                    res.diff.add,
                    owner="ai",
                    district_id=self.rt.active_district_id,
                    module_id=module_id,
                )
                self.rt._save(
                    strict_bounds=strict_bounds,
                    upsert_assets=add_assets,
                    remove_assets=rem_ids,
                    mutate_asset_ids=rem_ids,
                )
                m = res.module
                warns = list(overflow_notice) + list(res.warnings[:6])
                ov_hit = next(
                    (ov for ov in getattr(self.rt, "_last_bounds_overflow", ()) if ov.get("module_id") == module_id),
                    None,
                )
                if ov_hit is not None:
                    warns.append(
                        f"模块 {module_id} 超出总线领地 {self.rt.active_district_id} 固定边界 {ov_hit['bounds']}，"
                        "建议调用 allocate_overflow_district() 或 world_context(action='create_district') 开辟新领地"
                    )
                return PlaceResult(ok=True, module=module_id, x=m.x, job=sub.get("job"), entities=len(res.diff.add),
                                   removed=len(res.diff.remove), attempts=k, reserved=reserved,
                                   external=[{"port": p.name, "items": p.items, "at": list(p.outside()), "rate": round(p.rate, 3),
                                              "d": p.d, "split": {k: round(v, 4) for k, v in p.split.items()}}
                                             for p in m.ports if p.name in m.external],
                                   warnings=warns, missing=sub.get("missing") or None)
            # 冲突：落在车道行（总线本身往东延伸的地方）就没法靠换槽位解决
            xs = [int(math.floor(float(c["x"]))) for c in conflicts if "x" in c]
            ys = [int(math.floor(float(c["y"]))) for c in conflicts if "y" in c]
            g = trial.state.geom
            m = res.module
            last = f"冲突 {len(conflicts)} 处，例 {[(c.get('what') or c.get('name'), c.get('x'), c.get('y'), c.get('reason')) for c in conflicts[:3]]}"
            # 车道行、走廊行（电线杆）上的水 / 岩浆 / 油海 / 氨海 / 冰面 / 悬崖：窄的话钻地下跨过去，重试同一个槽位
            lane_hits = [c for c in conflicts if "y" in c and int(math.floor(float(c["y"]))) < g.slot_y]
            if lane_hits and all(c.get("reason") in TERRAIN_CONFLICTS for c in lane_hits) and bridged < 4:
                ok, why = self._bridge_gaps(bm, trial, [int(math.floor(float(c["x"]))) for c in lane_hits if "x" in c], mode)
                if ok:
                    bridged += 1
                    continue
                if why:
                    return PlaceResult(ok=False, module=module_id, attempts=k, reserved=reserved,
                                       reason=f"总线往东延伸的路上：{why}")
            if any(y < g.B for y in ys):
                hit_building = any(
                    c.get("reason") not in TERRAIN_CONFLICTS
                    for c in conflicts if "y" in c and int(math.floor(float(c["y"]))) < g.B
                )
                hint = "；建议调用 create_bus(...) 在空旷区域开辟新工业区" if hit_building else ""
                return PlaceResult(ok=False, module=module_id, attempts=k, reserved=reserved,
                                   reason=f"总线车道往东/北延伸的路上有障碍（{last}），请清理或换总线原点{hint}")
            a = min(min(xs), m.x) if xs else m.x
            b = max(max(xs) + 1, m.x + m.width) if xs else m.x + m.width
            bm.reserve(a, b)
            reserved.append((a, b))
            if not conflicts or any(c.get("reason") not in TERRAIN_CONFLICTS for c in conflicts):
                hard += 1
        hint = "；东向槽位已被玩家建筑/其他工业区挡住，建议调用 create_bus(...) 开辟新工业区" if hard >= attempts else ""
        return PlaceResult(ok=False, module=module_id, attempts=len(reserved), reserved=reserved,
                           reason=f"连续 {len(reserved)} 个槽位都有冲突（其中 {hard} 个撞上建筑）：{last}{hint}")

    def _port_terrain(self, m: ModuleRec) -> list[dict[str, Any]]:
        """模块的外部进料口（矿、燃料、流体由送料带 / 管线从外面接进来）接不出去的，当成地形冲突报出来（换下一个槽位）：
        口外 PORT_CLEAR 格有水/岩浆/油海/氨海/湿地/冰面/悬崖；或者从口外沿陆地走（不穿总线车道和走廊、不穿模块自己），
        走不到口外 PORT_REACH 格的范围边上（被湖和总线围住的口袋地），或者能走到的陆地不到那半个范围的 PORT_AREA。
        Fulgora 高地岛天然四面环油海，只要口外畅通且本岛可布线面积 >= FULGORA_PORT_MIN_AREA，不误判为口袋地。"""
        if self.rt.bm is None:
            return []
        g0 = self.rt.bm.state.geom
        ports = [
            p
            for p in m.ports
            if p.kind == "in" and p.name in m.external and (p.external or p.outside()[1] >= g0.slot_y)
        ]
        if not ports:
            return []
        R = PORT_REACH
        planet = canonical_planet(self.rt.s.surface)
        own = {(x, y) for x in range(m.x, m.x + m.width) for y in range(m.y, m.y + m.height)}
        kx0 = m.x + m.width + self.rt.bm.state.slot_gap
        kx1 = kx0 + max(200, int(self.rt.slot_reserve) + 60)
        ky1 = g0.slot_y + self.rt.slot_height_reserve

        def reserved(t: Tile) -> bool:
            return kx0 <= t[0] < kx1 and t[1] < ky1
        out: list[dict[str, Any]] = []
        os_ = [p.outside() for p in ports]
        g = self.rt.scan_grid(min(o[0] for o in os_) - R, min(o[1] for o in os_) - R,
                           max(o[0] for o in os_) + R + 1, max(o[1] for o in os_) + R + 1)
        ai_belts = {(int(math.floor(float(b["x"]))), int(math.floor(float(b["y"])))) for b in g.belts if b.get("ai")}
        for p in ports:
            o = p.outside()
            bad = next((t for t in (add(o, OPPOSITE[p.d], k) for k in range(PORT_CLEAR))
                        if g.at(t) in TERRAIN_OBSTACLE_CHARS), None)
            if bad is None:
                seen = {o}
                todo = [o]
                escaped = False
                while todo:
                    t = todo.pop()
                    for d in (N, E, S, W):
                        u = add(t, d)
                        if u in seen or u in own or u[1] < g0.slot_y or reserved(u):
                            continue
                        if abs(u[0] - o[0]) >= R or abs(u[1] - o[1]) >= R:
                            escaped = True
                            continue
                        if g.at(u) not in FREE and u not in ai_belts:
                            continue
                        seen.add(u)
                        todo.append(u)
                if planet == "fulgora":
                    if not escaped and len(seen) < FULGORA_PORT_MIN_AREA:
                        bad = o
                else:
                    if not escaped or len(seen) < PORT_AREA * (2 * R + 1) * R:
                        bad = o
            if bad is not None:
                out.append({"name": f"port:{p.name}", "x": bad[0] + 0.5, "y": bad[1] + 0.5,
                            "reason": "water", "what": "进料口接不出去（湖 / 液海 / 冰面 / 悬崖围住）"})
        return out

    def _bridge_gaps(self, bm: BusManager, trial: BusManager, hit_xs: list[int], mode: str = "instant") -> tuple[bool, str]:
        """总线往东延伸撞上车道行 / 走廊里的水/岩浆/油海/氨海/湿地/冰面/悬崖：扫描车道带（含正在执行的计划还要加的车道行）
        和走廊，连续障碍列宽度不超过地下带最大跨度的，记成地下穿越段；太宽时自动尝试 fill_now 或返回原因。"""
        st = bm.state
        g = st.geom
        ug = self.rt.data.underground_for(g.belt)
        ug_span = self.rt.data.undergrounds[ug].max_distance - 1
        wire = self.rt.data.poles[st.pole].wire_distance
        span = min(ug_span, int(wire - 1.5))
        y0 = g.north_edge(len(st.lanes) + self.rt.lane_reserve + 1) - 1
        y1 = g.slot_y                       # 不含槽位行：槽位撞地形本来就会跳过
        x0 = max(st.x0 + 2, min([st.end_x - 2] + hit_xs) - span - 3)
        x1 = max(trial.state.end_x, max((m.x + m.width for m in trial.state.modules), default=x0)) + span + 4
        grid = self.rt.scan_grid(x0, y0, x1, y1)
        blocked = [x for x in range(x0, x1) if any(grid.at((x, y)) in TERRAIN_OBSTACLE_CHARS for y in range(y0, y1))]
        if not blocked:
            return False, ""
        spans: list[list[int]] = []
        for x in blocked:
            if spans and x <= spans[-1][1] + 3:      # 两段之间放不下“出口 + 入口”就并成一段
                spans[-1][1] = x
            else:
                spans.append([x, x])
        have = {tuple(t) for t in st.gaps}
        new: list[tuple[int, int]] = []
        filled = False
        for a, b in spans:
            if (a, b) in have:
                continue
            if b - a + 1 > span:
                # 计划没预估到的宽段（产线跳过的槽位比预估多，总线延得更远）：材料科技研究了就当场改地形
                ok, why = fill_now(
                    self.rt.operations_context(),
                    a,
                    b,
                    y0,
                    y1,
                    mode,
                    running_plan=self.rt._running,
                    terrain_log=self.rt.terrain_log,
                )
                if ok:
                    filled = True
                    continue
                return False, (why + "；" if why else "") + (f"x {a}..{b} 有一段宽 {b - a + 1} 格的水面 / 悬崖横在车道上，超过最大跨度 {span} 格"
                               f"（{ug} 最多跨 {ug_span} 格，走廊 {st.pole} 导线 {wire:g} 格）；"
                               "要先填平（填海材料 / 悬崖炸药）或换总线原点；重新规划时计划会自动加改地形步骤")
            if any(a - 1 <= x <= b + 1 for x in [t.x for t in st.taps] + [f.c for f in st.feeds]):
                return False, f"x {a}..{b} 的水面 / 悬崖压到了已有的取料口或汇入口"
            new.append((a, b))
        if not new:
            return filled, ""
        for a, b in new:
            st.gaps.append((a, b))
            bm.reserve(a - 1, b + 2)
        self.rt._save()
        log.info("总线地下穿越段：%s（最大跨度 %d）", new, span)
        return True, ""

    def _free_rects(self, cx: float, cy: float, w: int, h: int, search: int,
                    keep_out: list[tuple[int, int, int, int]],
                    occupied: set[Tile] | None = None) -> list[tuple[float, int, int]]:
        """边长 search 的方块里所有 w×h 空地（不压矿、不碰水/悬崖/建筑/禁区），按离 (cx, cy) 由近到远。
        occupied：账本里已规划、游戏里可能还没建出来的格子（角色施工要走过去慢慢建，地图扫描看不到）。"""
        occ = occupied or set()
        _, no_ai = self.rt._zones()
        x0, y0 = int(cx) - search // 2, int(cy) - search // 2
        g = self.rt.scan_grid(x0, y0, x0 + search, y0 + search)
        H = len(g.rows)
        W = len(g.rows[0]) if H else 0

        def bad(t: Tile) -> bool:
            return (t in occ or self.rt._in_boxes(t, no_ai)
                    or any(k[0] <= t[0] < k[2] and k[1] <= t[1] < k[3] for k in keep_out))
        pre = [[0] * (W + 1) for _ in range(H + 1)]
        for j in range(H):
            acc = 0
            for i in range(W):
                acc += 0 if g.rows[j][i] in SITE_FREE and not bad((x0 + i, y0 + j)) else 1
                pre[j + 1][i + 1] = pre[j][i + 1] + acc
        out: list[tuple[float, int, int]] = []
        for j in range(0, H - h + 1, 2):
            for i in range(0, W - w + 1, 2):
                if pre[j + h][i + w] - pre[j][i + w] - pre[j + h][i] + pre[j][i]:
                    continue
                out.append((math.hypot(x0 + i + w / 2 - cx, y0 + j + h / 2 - cy), x0 + i, y0 + j))
        out.sort()
        return out

    def place_detached(self, lay: Layout, module_id: str, kind: str, mode: str | None = None,
                       pad: int = 4, tries: int = 8, near: tuple[float, float] | None = None) -> PlaceResult:
        """不接总线的模块（炼油块）：在总线南侧、槽位带以外找空地放下，再拉一串电线杆接回总线电网。

        槽位带（车道最北行往北 4 格到槽位行往南 SLOT_BAND 格、总线原点以东）留给以后的总线产线，不占。"""
        bm = self.rt._need_bus()
        mode = self.rt._mode(mode)
        from server.geometry.bus_layout import normalize
        mod = normalize(lay)
        w, h = mod.size()
        for p in mod.ports:
            w, h = max(w, p.x + 1), max(h, p.y + 1)
        st = bm.state
        g = st.geom
        north = g.north_edge(max(1, len(st.lanes))) - 4
        band_h = max(SLOT_BAND, self.rt.slot_height_reserve if self.rt._running is not None and self.rt.slot_height_reserve > 45 else SLOT_BAND)
        band = (st.x0 - 8, north, 1 << 20, g.slot_y + band_h)
        # 靠近正在执行的计划已经建好的产线（炼油块的石油气/润滑油要接到它们那里）；总线很长时全线平均会落在半路上，
        # 管线上千格放不下泵（2026-11-24 实机：总线 2000 格，炼油块落在 x≈1000，消费者在 x≈2000）
        run = self.rt._running
        mine_ids = {s.module_id for s in run.steps if s.module_id} if run is not None else set()
        mods = [m for m in st.modules if m.id in mine_ids] or st.modules[-8:] or st.detached
        cx = sum(m.x + m.width / 2 for m in mods) / len(mods) if mods else float(st.x0)
        cy = float(g.slot_y + band_h + h / 2 + pad + 2)
        if near is not None:      # 调用方指定落点（车道头供料：放在总线西端外）
            cx, cy = float(near[0]) - w / 2, float(near[1]) + h / 2
        pole = self.rt.tech.best("pole", self.rt.data)
        targets = [e for e in bm.full_layout().entities if e.name in self.rt.data.poles]
        if not targets:
            return PlaceResult(ok=False, module=module_id, reason="总线还没有电线杆，总线外的模块接不上电")
        # 已规划的总线实体（含外放模块）和送料带：角色施工模式下可能还没建出来，地图扫描看不到，选址要避开
        # （实机 2026-11-27：连补铁、铜两座车道头冶炼，铜的 8 个候选位全压在刚规划的铁冶炼上）
        planned_tiles = {t for e in bm.full_layout().entities for t in e.tiles()}
        planned_tiles |= {t for e in self.rt.supplier.built_entities() for t in e.tiles()}
        last = ""
        n = 0
        for search in (256, 512):
            for _, rx, ry in self._free_rects(cx, cy, w + 2 * pad, h + 2 * pad, search, [band] + self._other_bus_boxes(),
                                              occupied=planned_tiles):
                if n >= tries:
                    break
                n += 1
                x, y = rx + pad, ry + pad
                moved = mod.moved(x, y)
                src = [e for e in moved.entities if e.name in self.rt.data.poles and e.role == "link"] or \
                    [e for e in moved.entities if e.name in self.rt.data.poles]
                spine_set = {e.tile for e in st.poles}
                pairs_all = sorted(((abs(p.x - q.x) + abs(p.y - q.y), p, q) for p in src for q in targets),
                                   key=lambda t: t[0])
                cand_pairs: list[tuple[Entity, Entity]] = []
                seen_pb: list[Tile] = []

                def _add_pair(p: Entity, q: Entity) -> None:
                    if q.tile in seen_pb:
                        return
                    seen_pb.append(q.tile)
                    cand_pairs.append((p, q))

                if pairs_all:
                    _add_pair(pairs_all[0][1], pairs_all[0][2])
                for _, p, q in pairs_all:
                    if q.w == 1:
                        _add_pair(p, q)
                        break
                for _, p, q in pairs_all:
                    if q.tile in spine_set:
                        _add_pair(p, q)
                        break
                for _, p, q in pairs_all:
                    if len(cand_pairs) >= 5:
                        break
                    if all(math.dist(q.tile, s) >= 16 for s in seen_pb):
                        _add_pair(p, q)

                keep = {t for e in moved.entities for t in e.tiles()} | {p.outside() for p in moved.ports}
                poles: list[Entity] | None = None
                for pa, pb in cand_pairs:
                    a, b = (pa.x, pa.y), (pb.x, pb.y)
                    # 两根杆之间的导线按两者里短的算：变电站（18 格）接小电线杆（7.5 格）只有 7.5 格
                    wire = min(self.rt.data.poles[pa.name].wire_distance, self.rt.data.poles[pb.name].wire_distance)
                    if max(pa.w, pb.w) > 1:
                        wire -= 0.75     # 选路按左上角那一格算，2×2 杆子（变电站）的中心还要偏半格
                    try:
                        poles = [e.model_copy(update={"role": "power"})
                                 for e in self.rt.pole_line(a, b, pole, avoid=keep, wire=wire)]
                        break
                    except CommandError as ex:
                        last = str(ex)
                if poles is None:
                    continue
                trial = BusManager(st.model_copy(deep=True), self.rt.data)
                try:
                    res = trial.add_detached(lay, module_id, kind, x, y, poles)
                except (BusError, BusGeometryError) as ex:
                    last = f"离线校验：{ex}"
                    continue
                pre = self.rt.bridge.call("check_placement", {"entities": self._specs(res.diff.add), "mode": mode,
                                                           "surface": self.rt.s.surface}) or {}
                conflicts = lua_list(pre.get("conflicts"))
                if conflicts or int((pre.get("preflight") or {}).get("conflict", 0)):
                    last = f"冲突 {len(conflicts)} 处，例 {[(c.get('what') or c.get('name'), c.get('x'), c.get('y'), c.get('reason')) for c in conflicts[:3]]}"
                    continue
                sub = self.rt.bridge.call("build", {"entities": self._specs(res.diff.add), "mode": mode, "label": module_id,
                                                 "atomic": True, "surface": self.rt.s.surface}) or {}
                if not sub.get("accepted"):
                    last = f"游戏拒绝施工：{sub.get('reason')}"
                    continue
                if mode in ("instant", "ghost") and sub.get("job") is not None:
                    self._wait_job(int(sub["job"]))
                self.rt.bm = trial
                add_assets = entities_to_asset_records(
                    res.diff.add,
                    owner="ai",
                    district_id=self.rt.active_district_id,
                    module_id=module_id,
                )
                self.rt._save(upsert_assets=add_assets)
                m = res.module
                return PlaceResult(ok=True, module=module_id, x=m.x, job=sub.get("job"), entities=len(res.diff.add),
                                   attempts=n,
                                   external=[{"port": p.name, "items": p.items, "at": list(p.outside()), "rate": round(p.rate, 3),
                                              "d": p.d, "split": {k: round(v, 4) for k, v in p.split.items()}}
                                             for p in m.ports],
                                   warnings=[f"建在总线外 ({x},{y})，{len(poles)} 根电线杆接回总线电网"] + res.warnings[:5],
                                   missing=sub.get("missing") or None)
            if n >= tries:
                break
        return PlaceResult(ok=False, module=module_id, attempts=n,
                           reason=f"总线外试了 {n} 处空地都放不下：{last or '附近没有足够大的空地'}")
