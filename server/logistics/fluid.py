"""流体送料：给化工产线的原油口、水口铺管线。

- 先找已建的同种流体管网（原油田、抽水机的管线）还有余量的，从离口最近的普通管道旁边接一根支线过来；
- 没有就新开：原油按“本口 + 本计划其他还没送到的原油口”的总量 ×1.2 在最近的油田挑油井放抽油机
  （每口井产量 = 储量/300000 × 10/秒），主管线从口铺到第一台抽油机，其他抽油机各接一根支线到主管线；
  水在最近的岸边放抽水机（1200/秒，不用电）；
- 管线由 pipe_router 寻路：长距离是地下管道串，不贴别的流体网；抽油机旁各放一根电线杆，
  沿管线一路接回产线的电网；
- 施工前把“已有世界 + 新管线”整体跑一遍流体检查（混流、没接上、地下管道配不上），新出现问题就不建；
- 建过的管线记在 supply.json（和采矿送料同一份），后面的送料带、管线、电线杆选址都会避开。
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from server.rules.gamedata import GameData, lua_list
from server.geometry.routers.pipe_router import PipeRouteError, PipeRouter, densify
from server.logistics.base import (
    LogisticsContext,
    ensure_logistics_context,
    host_capability,
    is_tile_in_boxes,
)
from server.logistics.mining import RING, FluidNet, Supplier, SupplyError, SupplyRec
from server.rules.surface_ctx import canonical_planet, planet_profile
from server.geometry.templates.base import OPPOSITE, E, Entity, N, S, Tile, W, add, make
from server.geometry.templates.fluids import (FLUID_ENTITIES, PIPE, PTG, PUMP, PUMP_KW, PUMPJACK_KW, check_fluids, fluid_role, fluid_tiles,
                                     neighbours, ptg_pairs, ptg_spans, rot)
from server.geometry.templates.sa_machines import SA_FLUID_ENTITIES, check_sa_fluids

if TYPE_CHECKING:
    from server.logistics.base import LogisticsHost as Commander
    from server.logistics.mining import Supplier

CRUDE = "crude-oil"
WATER = "water"
# Space Age 抽油机可采集的流体资源（液体/气体喷口）：流体名 -> 地图资源实体名
VENT_RESOURCE: dict[str, str] = {
    CRUDE: CRUDE,
    "sulfuric-acid": "sulfuric-acid-geyser",
    "lithium-brine": "lithium-brine",
    "fluorine": "fluorine-vent",
}
# 各行星可直接通过 offshore-pump 抽取的近海流体
OFFSHORE_FLUIDS: set[str] = {WATER, "lava", "ammoniacal-solution"}
WELL_FULL = 300000.0          # 储量 300000 = 100% = 10 原油/秒
WELL_RATE = 10.0
PUMP_WATER = 1200.0
MARGIN = 1.2
ROUTE_PAD = (24, 64, 160)   # 最后一档绕湖：油田常隔着大湖，要绕湖头走
# 每档外框的寻路展开上限：外框越大上限越高。油田在总线另一头时要绕过总线西端走四五百格，
# 40 万步不够（太空时代新图实测：250 万步、约 45 秒找到）
ROUTE_BUDGET = (400_000, 800_000, 2_500_000)
OIL_RING = 768          # 近处没有原油时，外圈扫描点离口的距离
GEN_CHUNKS = 10         # 近处油井都不能用时，先生成口周围这么多区块半径（32 格一块）再找
PUMP_SPAN = 200         # 两台泵之间最多多少格（一段管网超过约 320 格机器就拿不到流体，留余量给支线和模块内的管子）
FIRST_CRUDE = 160       # 油田那头第一段：抽油机支线也在这一段里
FIRST_WATER = 200
FIRST_TEE = 60          # 接已有管网：接上的那段原来就可能有 200 多格
TEE_FIRSTS = (FIRST_TEE, 12)  # 接上后那段管网太大时，把支管上的泵挪到紧挨接口处再试一次
TEE_GOALS = 600               # 接已有管网时最多取离口最近的这么多格当终点
WATER_TRIES = 4
FREE = {".", "R", "T"}       # 与 commander.FREE 一致（避免循环导入）


# 管网余量判断的容差：各口的速率存档时四舍五入到 3 位小数，几个分接口加起来会比生产方设计产量多出零点零几
CAP_SLACK = 1e-3

class FluidSupplier:
    @property
    def data(self) -> GameData:
        """总是用指挥官当前的游戏数据（refresh_game_data 会换成游戏里导出的，构造时拷一份会一直停在内置数据）。"""
        return self.c.data

    def __init__(self, cmd: Any, supplier: Supplier) -> None:
        self.c: LogisticsContext = ensure_logistics_context(cmd)
        self.sup = supplier

    # ---- 世界 ----

    def world_entities(self) -> list[Entity]:
        """公开接口：返回当前表面已建物流实体与当前激活总线实体合集。"""
        return list(self.sup.built_entities()) + self.c.bus_entities()

    def _world(self) -> list[Entity]:
        return self.world_entities()

    def nets(self, fluid: str) -> list[SupplyRec]:
        return [r for r in self.sup.recs.values() if r.fluid and r.fluid.fluid == fluid and r.fluid.root == r.id]

    def _port_stubs(self, fluid: str) -> set[Tile]:
        """各模块别种流体的外部口：口外两格当成那种流体的管子，后铺的管线才不会贴上去把口堵死
        （同一模块的水口先接、石油气口要等炼油块建好才接，中间隔着别的管线）。"""
        out: set[Tile] = set()
        st = self.c.bus_state()
        if st is None:
            return out
        for m in st.modules + st.detached:
            for p in m.ports:
                if p.name not in m.external or not p.items or p.items[0] == fluid or not self.data.is_fluid(p.items[0]):
                    continue
                o = p.outside()
                out |= {o, (2 * o[0] - p.x, 2 * o[1] - p.y)}
        return out

    def _module_boxes(self) -> list[tuple[int, int, int, int]]:
        st = self.c.bus_state()
        if st is None:
            return []
        return [(m.x - 1, m.y - 1, m.x + m.width + 1, m.y + m.height + 1) for m in st.modules + st.detached]

    def _router(self, fluid: str, box: tuple[int, int, int, int], world: list[Entity], planned: list[Entity],
                avoid: set[Tile], ends: set[Tile] = frozenset()) -> PipeRouter:  # type: ignore[assignment]
        x0, y0, x1, y1 = box
        g = self.c.scan_grid(x0, y0, x1, y1)
        blocked = g.blocked_tiles(self.c.s_margin()) | self.sup.forbidden_tiles(box, ports=False) | avoid
        known: set[Tile] = set()
        for e in world + planned:
            known.update(e.tiles())
        blocked |= known
        for bx0, by0, bx1, by1 in self._module_boxes():
            if bx0 < x1 and x0 < bx1 and by0 < y1 and y0 < by1:
                blocked |= {(x, y) for x in range(max(bx0, x0), min(bx1, x1)) for y in range(max(by0, y0), min(by1, y1))
                            if (x, y) not in ends}      # 模块外围留一圈，但端口外那一格就是管线起点
        _, foreign = fluid_tiles(world + planned, fluid)
        foreign |= self._port_stubs(fluid)
        # 地图上看得见、记录里没有的 AI 建筑（电站等）：不知道是什么，按别的流体网算
        for j, row in enumerate(g.rows):
            for i, ch in enumerate(row):
                t = (x0 + i, y0 + j)
                if ch == "A" and t not in known:
                    foreign.add(t)
        allp = [e for e in world + planned if e.name == PTG]
        return PipeRouter(self.data, fluid, (x0, y0, x1 - 1, y1 - 1), blocked, neighbours(foreign),
                          ptg_spans(allp), {e.tile: (0 if e.d in (4, 12) else 1) for e in allp})

    def _route(self, fluid: str, start: Tile, goals: set[Tile], world: list[Entity], planned: list[Entity],
               avoid: set[Tile], first: int | None = None) -> list[Entity]:
        pts = [start] + list(goals)
        occ = {t for e in world + planned if e.name in SA_FLUID_ENTITIES for t in e.tiles()}
        back = [d for d in (N, E, S, W) if add(start, OPPOSITE[d]) in occ]
        start_d = back[0] if len(back) == 1 else None       # 起点背后是口：走不出去时可以直接钻地下
        err = ""
        boxes_and_budgets: list[tuple[tuple[int, int, int, int], int]] = []
        for pad, budget in zip(ROUTE_PAD, ROUTE_BUDGET):
            box = (min(p[0] for p in pts) - pad, min(p[1] for p in pts) - pad,
                   max(p[0] for p in pts) + pad + 1, max(p[1] for p in pts) + pad + 1)
            boxes_and_budgets.append((box, budget))
        # 若固定边界领地挡在起终点之间且宽度超出默认外扩范围，额外增加一档包含领地外缘的绕行框
        bx0, by0, bx1, by1 = boxes_and_budgets[-1][0]
        wx0, wy0, wx1, wy1 = bx0, by0, bx1, by1
        for k in self.sup.keepout():
            if k[0] < wx1 and wx0 < k[2] and k[1] < wy1 and wy0 < k[3]:
                wx0, wy0 = min(wx0, k[0] - 24), min(wy0, k[1] - 24)
                wx1, wy1 = max(wx1, k[2] + 24), max(wy1, k[3] + 24)
        cx = (min(p[0] for p in pts) + max(p[0] for p in pts)) // 2
        cy = (min(p[1] for p in pts) + max(p[1] for p in pts)) // 2
        wide = (max(wx0, cx - 240), max(wy0, cy - 240), min(wx1, cx + 240), min(wy1, cy + 240))
        if wide != boxes_and_budgets[-1][0]:
            boxes_and_budgets.append((wide, ROUTE_BUDGET[-1]))
        for box, budget in boxes_and_budgets:
            extra: set[Tile] = set()
            for _ in range(6):
                try:
                    router = self._router(fluid, box, world, planned, avoid | extra, set(pts))
                    path = router.route(start, goals, max_expand=budget, start_d=start_d)
                    bad = self._self_issues(path)
                    if not bad:
                        return router.with_pumps(path, first, PUMP_SPAN)
                except PipeRouteError as ex:
                    err = str(ex)
                    break
                extra |= bad
        raise SupplyError(f"{fluid} 管线 {start} 找不到路线：{err[:160]}")

    def is_offshore_fluid(self, fluid: str) -> bool:
        """当前表面是否可用 offshore-pump 直接抽取该流体（严格按行星档案：Nauvis/Gleba 水、Vulcanus 熔岩、Fulgora 重油、Aquilo 氨溶液）。"""
        prof = planet_profile(self.c.surface)
        return prof.offshore_fluid == fluid

    def _is_offshore_fluid(self, fluid: str) -> bool:
        return self.is_offshore_fluid(fluid)

    def vent_resource(self, fluid: str) -> str | None:
        """当前表面是否可用抽油机（pumpjack）直接采集该流体喷口/气泉，返回地图资源原型名。"""
        if fluid == CRUDE:
            return CRUDE
        if fluid == "sulfuric-acid":
            return "sulfuric-acid-geyser" if planet_profile(self.c.surface).name == "vulcanus" else None
        return VENT_RESOURCE.get(fluid)

    def _vent_resource(self, fluid: str) -> str | None:
        return self.vent_resource(fluid)

    def _check_fluid_net(self, ents: list[Entity], fed: bool = True):
        sa_present = any(e.name in SA_FLUID_ENTITIES and e.name not in FLUID_ENTITIES for e in ents)
        if sa_present:
            return check_sa_fluids([e for e in ents if e.name in SA_FLUID_ENTITIES], self.data, fed=fed)
        return check_fluids([e for e in ents if e.name in FLUID_ENTITIES], self.data, fed=fed)

    def _extent_issues(self, world: list[Entity], path: list[Entity]) -> list[str]:
        """加上 path 后新出现的“管网太大”问题。"""
        before = {i.at for i in self._check_fluid_net(world, fed=False).issues if i.kind == "fluid_extent"}
        after = self._check_fluid_net(world + path, fed=False).issues
        return [i.detail for i in after if i.kind == "fluid_extent" and i.at not in before]

    @staticmethod
    def _self_issues(path: list[Entity]) -> set[Tile]:
        """路线自己和自己打架：同一格两个实体、地下管道配错。返回要封掉的格子。"""
        seen: dict[Tile, int] = {}
        bad: set[Tile] = set()
        for e in path:
            if e.tile in seen:
                bad.add(e.tile)
            seen[e.tile] = 1
        _, issues = ptg_pairs(path)
        bad |= {i.at for i in issues if i.at is not None}
        return bad

    # ---- 油田 / 气泉 / 卤水喷口 ----

    def oil_clusters(self, near: Tile, resource: str = CRUDE) -> list[dict[str, Any]]:
        """流体井簇（原油/硫酸间歇泉/锂卤水/氟气口），按离 near 的直线距离排序。近处没有就在外圈 8 点再扫。"""
        found = self.sup.clusters(resource, near)
        if not found:
            for k in range(8):
                a = k * math.pi / 4
                found += self.sup.clusters(resource, (round(near[0] + OIL_RING * math.cos(a)),
                                                      round(near[1] + OIL_RING * math.sin(a))))
        out, seen = [], set()
        for cl in found:
            key = tuple(int(v) for v in cl["box"])
            if key in seen:
                continue
            seen.add(key)
            cl = {**cl, "dist": math.dist((float(cl["center"]["x"]), float(cl["center"]["y"])), near)}
            out.append(cl)
        out.sort(key=lambda c: c["dist"])
        return out

    def _well_walls(self) -> list[tuple[int, int, int, int]]:
        """抽油机不能放的大块：固定边界领地禁区（keepout）和 [NO_AI]。"""
        walls = [tuple(int(v) for v in k) for k in self.sup.keepout()]
        _, no_ai = self.c.zones()
        walls += [(math.floor(b[0]), math.floor(b[1]), math.ceil(b[2]), math.ceil(b[3])) for b in no_ai]
        return walls  # type: ignore[return-value]

    def wells(self, near: Tile, resource: str = CRUDE) -> list[dict[str, Any]]:
        """离 near 最近、有能用流体井的 3 片井田里的井（抽油机 3x3 落在禁区里的井不要）。"""
        out = self._wells(near, resource=resource)
        if not out:
            r = self.c.bridge.call("generate_chunks", {"center": {"x": near[0], "y": near[1]}, "chunks": GEN_CHUNKS,
                                                       "surface": self.c.surface}) or {}
            if int(r.get("missing") or 0) > 0:
                out = self._wells(near, resource=resource)
        return out

    def _hazard_info(self, target: Tile, radius: float) -> tuple[float, list[tuple[float, float]],
                                                                  list[tuple[float, float, float, float]]]:
        """返回 (nest_clear, 敌对虫巢点列表, Vulcanus 毁灭者危险框列表)。"""
        clear = float(getattr(self.c.s, "nest_clear", 0) or 0)
        nests: list[tuple[float, float]] = []
        if clear > 0 and hasattr(self.sup, "enemy_nests"):
            try:
                nests = self.sup.enemy_nests(target, radius + clear + 64)
            except Exception:  # noqa: BLE001
                nests = []
        demo_boxes: list[tuple[float, float, float, float]] = []
        if canonical_planet(self.c.surface) == "vulcanus":
            try:
                for bb in self.c.demolisher_boxes(center=(float(target[0]), float(target[1])), radius=radius + 128):
                    if isinstance(bb, (list, tuple)) and len(bb) == 4:
                        demo_boxes.append((float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])))
            except Exception:  # noqa: BLE001
                pass
        return clear, nests, demo_boxes

    @staticmethod
    def _point_safe(x: float, y: float, clear: float, nests: list[tuple[float, float]],
                    demo_boxes: list[tuple[float, float, float, float]], pad: float = 0.0) -> tuple[bool, float]:
        """返回 (是否安全, 到最近虫巢的距离)。在毁灭者危险框内或离虫巢不到 clear 都算不安全。"""
        in_demo = any(x + pad >= d[0] - 16 and x - pad <= d[2] + 16 and y + pad >= d[1] - 16 and y - pad <= d[3] + 16
                      for d in demo_boxes)
        nd = min((math.hypot(x - nx, y - ny) for nx, ny in nests), default=math.inf) if nests else math.inf
        return (not in_demo) and (nd >= clear), nd

    def _wells(self, near: Tile, resource: str = CRUDE) -> list[dict[str, Any]]:
        walls = self._well_walls()
        clear = float(getattr(self.c.s, "nest_clear", 0) or 0)
        max_clusters = 6 if clear > 0 else 3

        def ok(x: int, y: int) -> bool:
            return not any(b[0] <= x + 1 and x - 1 < b[2] and b[1] <= y + 1 and y - 1 < b[3] for b in walls)
        out: list[dict[str, Any]] = []
        seen: set[Tile] = set()
        used = 0
        for cl in self.oil_clusters(near, resource=resource):
            if used >= max_clusters:
                break
            bx0, by0, bx1, by1 = (int(v) for v in cl["box"])
            r = self.c.bridge.call("resource_entities", {"area": [[bx0 - 4, by0 - 4], [bx1 + 4, by1 + 4]], "name": resource,
                                                         "surface": self.c.surface}) or {}
            got = 0
            for w in lua_list(r.get("entities")):
                x, y = math.floor(float(w["x"])), math.floor(float(w["y"]))
                if (x, y) in seen or not ok(x, y):
                    continue
                seen.add((x, y))
                out.append({"x": x, "y": y, "amount": float(w["amount"])})
                got += 1
            used += 1 if got else 0
        return out

    def pick_pumpjacks(self, target: Tile, need: float, avoid: set[Tile],
                       fluid: str = CRUDE, resource: str = CRUDE) -> tuple[list[tuple[Entity, Tile, float]], float]:
        """挑流体井放抽油机：[(抽油机, 出口格, 产量)], 总产量。优先避开虫巢/毁灭者领地，离口近的井优先，3x3 互不重叠、出口格空着。"""
        ws = self.wells(target, resource=resource)
        if not ws:
            raise SupplyError(f"{OIL_RING + 512} 格内没有能放抽油机的 {resource} 井（禁区外）")
        max_d = max(math.dist((w["x"], w["y"]), target) for w in ws)
        clear, nests, demo_boxes = self._hazard_info(target, max(256.0, max_d))
        safe_ws: list[dict[str, Any]] = []
        unsafe_ws: list[tuple[float, dict[str, Any]]] = []
        for w in ws:
            ok_h, nd = self._point_safe(w["x"], w["y"], clear, nests, demo_boxes, pad=1.5)
            if ok_h:
                safe_ws.append(w)
            else:
                unsafe_ws.append((nd, w))
        safe_ws.sort(key=lambda w: math.dist((w["x"], w["y"]), target))
        unsafe_ws.sort(key=lambda pair: (-pair[0], math.dist((pair[1]["x"], pair[1]["y"]), target)))

        taken: set[Tile] = set()
        outs: set[Tile] = set()
        chosen: list[tuple[Entity, Tile, float]] = []
        total = 0.0

        def try_batch(batch: list[dict[str, Any]]) -> None:
            nonlocal total
            if not batch or total >= need - 1e-9:
                return
            sub = batch[:40]
            xs, ys = [w["x"] for w in sub], [w["y"] for w in sub]
            box = (min(xs) - 6, min(ys) - 6, max(xs) + 7, max(ys) + 7)
            g = self.c.scan_grid(*box)
            bad = g.blocked_tiles(self.c.s_margin()) | self.sup.forbidden_tiles(box) | avoid
            for w in sub:
                cx, cy = w["x"], w["y"]
                foot = {(cx + dx, cy + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)}
                if foot & (taken | outs) or foot & bad:
                    continue
                best = None
                for d in (0, 4, 8, 12):
                    ox, oy = rot((1, -2), d)
                    o = (cx + ox, cy + oy)
                    if o in bad or o in taken or o in outs or o in foot:
                        continue
                    score = math.dist(o, target)
                    if best is None or score < best[0]:
                        best = (score, d, o)
                if best is None:
                    continue
                _, d, o = best
                y = max(2.0, WELL_RATE * w["amount"] / WELL_FULL)
                chosen.append((make(self.data, "pumpjack", cx - 1, cy - 1, d, role=fluid_role(fluid)), o, y))
                taken.update(foot)
                outs.add(o)
                total += y
                if total >= need - 1e-9:
                    break

        # 安全油井优先（按离口最近排序）；只有安全油井产量不够或放不下时才退回不安全油井（按离虫巢最远优先）
        try_batch(safe_ws)
        if total < need - 1e-9 and unsafe_ws:
            try_batch([w for _, w in unsafe_ws])
        if not chosen:
            raise SupplyError(f"{resource} 井上放不下抽油机（地形或建筑挡着）")
        return chosen, total

    # ---- 近海流体（水 / 熔岩 / 重油海 / 氨溶液） ----

    def _shores(self, target: Tile, fluid: str = WATER) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """(256 格内的对应流体岸线, 其中和 target 在总线同一边的)。非水近海流体（lava/heavy-oil/ammoniacal-solution）走 scan_fluid_shores。"""
        if fluid == WATER:
            raw = self.c.bridge.call("scan_water", {"center": {"x": target[0], "y": target[1]}, "radius": 256, "limit": 40,
                                                    "surface": self.c.surface}) or {}
            shores = lua_list(raw.get("shores"))
        else:
            raw = self.c.bridge.call("scan_fluid_shores", {
                "center": {"x": target[0], "y": target[1]}, "radius": 256, "limit": 40,
                "fluid": fluid, "surface": self.c.surface,
            }) or {}
            shores = [sh for sh in lua_list(raw.get("shores")) if sh.get("fluid") in (None, fluid)]
        return shores, [sh for sh in shores if not self._across_bus(target, (sh["pos"]["x"], sh["pos"]["y"]))]

    def pump_sites(self, target: Tile, fluid: str = WATER) -> list[tuple[Entity, Tile]]:
        shores, near = self._shores(target, fluid=fluid)
        if not near:
            # 和油井一样：新地图这一边的区块可能还没生成（扫出来是 out-of-map），生成一圈再找
            r = self.c.bridge.call("generate_chunks", {"center": {"x": target[0], "y": target[1]}, "chunks": GEN_CHUNKS,
                                                       "surface": self.c.surface}) or {}
            if int(r.get("missing") or 0) > 0:
                shores, near = self._shores(target, fluid=fluid)
        if not shores:
            raise SupplyError(f"附近 256 格内没有 {fluid} 岸线")
        # 固定边界领地允许沿外缘走廊绕行到对侧岸线（绝不往领地内部开穿越孔）
        far = [sh for sh in shores if sh not in near]
        _, no_ai = self.c.zones()
        clear, nests, demo_boxes = self._hazard_info(target, 256.0)
        has_hazards = bool(nests or demo_boxes)

        def shore_maybe_safe(sh: dict[str, Any]) -> bool:
            if not has_hazards:
                return True
            sx, sy = float(sh["pos"]["x"]), float(sh["pos"]["y"])
            # 岸线扫描窗口半径 12 格：放宽 12 格预筛，精确逐格在 scan_group 内判定
            in_demo = any(sx + 12 >= d[0] - 16 and sx - 12 <= d[2] + 16 and sy + 12 >= d[1] - 16 and sy - 12 <= d[3] + 16
                          for d in demo_boxes)
            if in_demo:
                # 仅当整个 ±12 窗口都落在危险框内才预筛排除
                all_in = any(sx - 12 >= d[0] - 16 and sx + 12 <= d[2] + 16 and sy - 12 >= d[1] - 16 and sy + 12 <= d[3] + 16
                             for d in demo_boxes)
                if all_in:
                    return False
            nd = min((math.hypot(sx - nx, sy - ny) for nx, ny in nests), default=math.inf) if nests else math.inf
            return nd >= clear - 14.0

        def scan_group(group: list[dict[str, Any]], require_safe: bool | None = None) -> list[tuple[Entity, Tile]]:
            sites: list[tuple[tuple[float, float], Entity, Tile]] = []
            picked: list[tuple[int, int]] = []
            for sh in group:
                sx, sy = int(math.floor(sh["pos"]["x"])), int(math.floor(sh["pos"]["y"]))
                if any(math.dist((sx, sy), q) < 12 for q in picked):
                    continue
                if len(picked) >= 6:
                    break
                picked.append((sx, sy))
                g = self.c.scan_grid(sx - 12, sy - 12, sx + 13, sy + 13)
                forb = self.sup.forbidden_tiles((sx - 12, sy - 12, sx + 13, sy + 13))
                for dy in range(-11, 12):
                    for dx in range(-11, 12):
                        p = (sx + dx, sy + dy)
                        if g.at(p) not in FREE or p in forb or is_tile_in_boxes(p, no_ai):
                            continue
                        is_safe, nd = self._point_safe(p[0], p[1], clear, nests, demo_boxes, pad=1.0)
                        if require_safe is True and not is_safe:
                            continue
                        if require_safe is False and is_safe:
                            continue
                        for d in (0, 4, 8, 12):
                            o = add(p, OPPOSITE[d])
                            # 2.1.24 规则：正前方一格和它左右两格都是流体海（只看一格会选到窄湾边上，游戏拒绝施工）
                            if self.c.pump_ok(g, p, d) and g.at(o) in FREE and o not in forb:
                                key = (0.0, math.dist(o, target)) if is_safe else (-nd, math.dist(o, target))
                                sites.append((key, make(self.data, "offshore-pump", p[0], p[1], d,
                                                        role=fluid_role(fluid)), o))
            sites.sort(key=lambda s: s[0])
            out_g: list[tuple[Entity, Tile]] = []
            used: set[Tile] = set()
            for _, e, o in sites:
                # 同一段岸边只留一个候选，候选之间至少隔 16 格
                if any(math.dist(o, u) < 16 for u in used):
                    continue
                used.add(o)
                out_g.append((e, o))
                if len(out_g) >= WATER_TRIES:
                    break
            return out_g

        # 严格优先安全岸线（safe_near → safe_far → unsafe_near → unsafe_far）：
        # 同侧有安全水源时直接返回，绝不混入总线对侧岸线；仅当同侧无安全水源时才沿领地外缘绕行取对侧安全水源！
        near_safe_sh = [sh for sh in near if shore_maybe_safe(sh)]
        safe_near = scan_group(near_safe_sh, require_safe=True)
        if safe_near:
            return safe_near
        far_safe_sh = [sh for sh in far if shore_maybe_safe(sh)]
        safe_far = scan_group(far_safe_sh, require_safe=True)
        unsafe_near = scan_group(near, require_safe=False) if has_hazards else []
        unsafe_far = scan_group(far, require_safe=False) if has_hazards else []
        out = safe_far + unsafe_near + unsafe_far
        if not out:
            raise SupplyError("岸边没有能放抽水机的位置")
        return out

    def _across_bus(self, a: Tile, b: tuple[float, float]) -> bool:
        """a、b 是不是在当前固定边界总线领地的南北两侧（只读 L3 SpatialRegistry）。"""
        snap = self.c.snapshot()
        if snap is None:
            return False
        lease = snap.spatial.districts.get(self.c.active_district_id)
        if lease is None or lease.kind != "bus":
            return False
        bx = lease.bounds
        st = self.c.bus_state()
        south = st.geom.slot_y if st is not None else bx.y1
        north = st.geom.north_edge(len(st.lanes)) if st is not None else bx.y0
        x0, x1 = bx.x0 - 12, bx.x1 + 12
        side = lambda t: -1 if t[1] < north else (1 if t[1] >= south else 0)  # noqa: E731
        return side(a) * side(b) < 0 and x0 <= b[0] <= x1

    def route_leg(self, fluid: str, start: Tile, goals: set[Tile], world: list[Entity], planned: list[Entity],
                  avoid: set[Tile], first: int | None, cid: str) -> tuple[list[Entity], None]:
        """管线寻路：严禁向固定边界领地内部开穿越孔，统一走外部管线走廊绕行。"""
        return self._route(fluid, start, goals, world, planned, avoid, first), None

    def _route_leg(self, fluid: str, start: Tile, goals: set[Tile], world: list[Entity], planned: list[Entity],
                   avoid: set[Tile], first: int | None, cid: str) -> tuple[list[Entity], None]:
        return self.route_leg(fluid, start, goals, world, planned, avoid, first, cid)

    # ---- 主流程 ----

    def _tee_goals(self, root: SupplyRec, target: Tile, extra: list[Entity] = ()) -> set[Tile]:  # type: ignore[assignment]
        ents = [e for r in self.sup.recs.values() if r.fluid and r.fluid.root == root.id for e in r.entities] + list(extra)
        pipes = [e.tile for e in ents if e.name == PIPE]
        pipes.sort(key=lambda t: math.dist(t, target))
        tee = {tuple(t) for t in (root.fluid.tee if root.fluid else [])}
        return (neighbours(set(pipes[:TEE_GOALS])) | tee) - set(pipes)   # type: ignore[arg-type]

    def register_producer(self, rid: str, fluid: str, at: Tile, cap: float) -> None:
        """生产方模块（炼油块、硫酸模块）建好后登记它的出口管网：cap 是设计产率，消耗方的分接支线从 at 接入。"""
        if rid in self.sup.recs:
            return
        self.sup.recs[rid] = SupplyRec(id=rid, items=[fluid], target=at, d=0,
                                       fluid=FluidNet(fluid=fluid, cap=cap, load=0.0, root=rid, tee=[at]))
        self.sup.save()

    def _plan(self, sid: str, fluid: str, target: Tile, rate: float, reserve: float, anchors: list[Tile], pole: str,
              world: list[Entity], avoid: set[Tile], allow_expand: bool = True) -> tuple[list[Entity], dict[str, Any]]:
        # 1) 接已有管网（抽油机井田网余量不够时先在同一井田补抽油机；allow_expand=False 如火焰炮塔突发负载直接分接已有油网不外扩新抽油机）
        errs: list[str] = []
        vent_res = self._vent_resource(fluid)
        for root in sorted(self.nets(fluid), key=lambda r: math.dist(r.target, target)):
            net = root.fluid
            assert net is not None
            extra: list[Entity] = []
            added = 0.0
            if allow_expand and net.cap - net.load < rate * (1 - CAP_SLACK) - CAP_SLACK:
                if vent_res is None or not any(e.name == "pumpjack" for e in root.entities):
                    errs.append(f"{root.id} 余量 {net.cap - net.load:.3f}/s 不够（要 {rate:.3f}/s）")
                    continue
                need = (rate + reserve - (net.cap - net.load)) * MARGIN
                try:
                    extra, added = self._more_pumpjacks(root, need, world, avoid, pole, fluid=fluid, resource=vent_res)
                except SupplyError as ex:
                    errs.append(f"{root.id} 余量 {net.cap - net.load:.1f}/s 不够，补抽油机失败：{ex}")
                    continue
                if net.cap + added - net.load < rate * (1 - CAP_SLACK) - CAP_SLACK:
                    errs.append(f"{root.id} 补了 {added:.1f}/s 仍不够")
                    continue
            path = None
            for first in TEE_FIRSTS:
                try:
                    cand, _ = self._route_leg(fluid, target, self._tee_goals(root, target, extra), world, extra, avoid,
                                              first, f"pipe:{sid}")
                except SupplyError as ex:
                    errs.append(str(ex))
                    continue
                # 支管接上的那段管网：外包框长边不能超限（多条支管接同一段会越接越大，整段机器一起断流）
                long = self._extent_issues(world, extra + cand)
                if long:
                    errs.append(f"接 {root.id}：{long[0]}")
                    continue
                path = cand
                break
            if path is None:
                continue
            taken = {t for e in world + extra + path for t in e.tiles()}
            pp = self._pump_poles(path, anchors, pole, taken, avoid)
            info: dict[str, Any] = {"source": "tee", "root": root.id, "path": path,
                                    "poles": len(pp) + sum(1 for e in extra if e.name == pole)}
            if added:
                info["added_cap"] = added
                info["pumpjacks"] = sum(1 for e in extra if e.name == "pumpjack")
            return extra + path + pp, info
        # 2) 新开（抽油机喷口 / 近海流体岸线）
        if vent_res is not None:
            pjs, total = self.pick_pumpjacks(target, (rate + reserve) * MARGIN, avoid, fluid=fluid, resource=vent_res)
            planned: list[Entity] = [p for p, _, _ in pjs]
            main, _ = self._route_leg(fluid, target, {pjs[0][1]}, world, planned, avoid, FIRST_CRUDE, f"pipe:{sid}")
            planned += main
            branches: list[list[Entity]] = []
            for pj, o, _ in pjs[1:]:
                goals = neighbours({e.tile for e in planned if e.name == PIPE}) - {e.tile for e in planned}
                br = self._route(fluid, o, goals, world, planned, avoid)
                planned += br
                branches.append(br)
            # 电线杆：每台抽油机旁一根，沿主管线接回产线电网
            taken = {t for e in world + planned for t in e.tiles()}
            pj_poles: list[Entity] = []
            for pj, _, _ in pjs:
                spot = next((t for t in self._ring(pj) if t not in taken and t not in avoid), None)
                if spot is None:
                    raise SupplyError(f"抽油机 {pj.tile} 旁边放不下电线杆")
                pj_poles.append(make(self.data, pole, spot[0], spot[1], role="power"))
                taken.add(spot)
            planned += pj_poles
            poles = self.sup.poles_along(densify(main[::-1]), [pj_poles[0].tile], anchors, pole, taken)
            taken |= {e.tile for e in poles}
            for k, br in enumerate(branches):
                near = anchors + [e.tile for e in poles + pj_poles[:k + 1]]
                ps = self.sup.poles_along(densify(br), [pj_poles[k + 1].tile], near, pole, taken)
                poles += ps
                taken |= {e.tile for e in ps}
            pp = self._pump_poles(main, anchors + [e.tile for e in poles + pj_poles], pole, taken, avoid)
            planned += poles + pp
            return planned, {"source": "oil" if fluid == CRUDE else f"vent:{fluid}", "cap": total, "pumpjacks": len(pjs), "path": main,
                             "poles": len(poles) + len(pj_poles) + len(pp)}
        if self._is_offshore_fluid(fluid):
            last = ""
            for pump, o in self.pump_sites(target, fluid=fluid):
                try:
                    path, _ = self._route_leg(fluid, target, {o}, world, [pump], avoid, FIRST_WATER, f"pipe:{sid}")
                    taken = {t for e in world + [pump] + path for t in e.tiles()}
                    pp = self._pump_poles(path, anchors, pole, taken, avoid)
                except SupplyError as ex:
                    last = str(ex)
                    continue
                return [pump] + path + pp, {"source": "water" if fluid == WATER else f"offshore:{fluid}",
                                            "cap": PUMP_WATER, "path": path, "poles": len(pp)}
            raise SupplyError(f"几处 {fluid} 岸边都铺不过来：{last}" + (f"；{'；'.join(errs)}" if errs else ""))
        raise SupplyError(f"{fluid} 没有能分接的管网（{'；'.join(errs) or '还没有建它的生产方'}）：先建对应流体生产模块")

    def _more_pumpjacks(self, root: SupplyRec, need: float, world: list[Entity], avoid: set[Tile],
                        pole: str, fluid: str = CRUDE, resource: str = CRUDE) -> tuple[list[Entity], float]:
        """流体根网余量不够：在它的抽油机附近的井再放抽油机，各拉一根支线接回这张网的管子，杆子接到已有的抽油机杆子上。"""
        pjs = [e for r in self.sup.recs.values() if r.fluid and r.fluid.root == root.id for e in r.entities
               if e.name == "pumpjack"]
        cx = sum(e.x for e in pjs) / len(pjs) + 1
        cy = sum(e.y for e in pjs) / len(pjs) + 1
        taken_now = {t for e in world for t in e.tiles()}
        chosen, total = self.pick_pumpjacks((round(cx), round(cy)), need, avoid | taken_now, fluid=fluid, resource=resource)
        planned: list[Entity] = []
        branches: list[list[Entity]] = []
        for pj, o, _ in chosen:
            planned.append(pj)
            goals = self._tee_goals(root, o, planned)
            br = self._route(fluid, o, goals, world, planned, avoid)
            planned += br
            branches.append(br)
        taken = {t for e in world + planned for t in e.tiles()}
        near = [e.tile for r in self.sup.recs.values() if r.fluid and r.fluid.root == root.id for e in r.entities
                if e.name in self.data.poles]
        poles: list[Entity] = []
        for (pj, _, _), br in zip(chosen, branches):
            spot = next((t for t in self._ring(pj) if t not in taken and t not in avoid), None)
            if spot is None:
                raise SupplyError(f"抽油机 {pj.tile} 旁边放不下电线杆")
            pe = make(self.data, pole, spot[0], spot[1], role="power")
            taken.add(spot)
            ps = self.sup.poles_along(densify(br), [spot], near, pole, taken)
            taken |= {e.tile for e in ps}
            poles += [pe] + ps
            near += [spot] + [e.tile for e in ps]
        return planned + poles, total

    def pump_poles(self, path: list[Entity], anchors: list[Tile], pole: str, taken: set[Tile],
                   avoid: set[Tile]) -> list[Entity]:
        """管线上每台泵旁边一根杆子，再沿管线往产线方向放杆子直到接上已有的杆子（先接离产线近的泵）。"""
        return self._pump_poles(path, anchors, pole, taken, avoid)

    def _pump_poles(self, path: list[Entity], anchors: list[Tile], pole: str, taken: set[Tile],
                    avoid: set[Tile]) -> list[Entity]:
        """管线上每台泵旁边一根杆子，再沿管线往产线方向放杆子直到接上已有的杆子（先接离产线近的泵）。"""
        out: list[Entity] = []
        near = list(anchors)
        for i, p in enumerate(path):
            if p.name != PUMP:
                continue
            spot = next((t for t in self._ring(p) if t not in taken and t not in avoid), None)
            if spot is None:
                raise SupplyError(f"泵 {p.tile} 旁边放不下电线杆")
            out.append(make(self.data, pole, spot[0], spot[1], role="power"))
            taken.add(spot)
            ps = self.sup.poles_along(densify(path[:i + 1])[::-1], [spot], near, pole, taken)
            taken |= {e.tile for e in ps}
            out += ps
            near += [spot] + [e.tile for e in ps]
        return out

    def _ring(self, pj: Entity) -> list[Tile]:
        out = []
        for t in pj.tiles():
            for off in RING[:4]:
                q = (t[0] + off[0], t[1] + off[1])
                if q not in set(pj.tiles()) and q not in out:
                    out.append(q)
        return out

    def supply(self, sid: str, fluid: str, target: Tile, rate: float, anchors: list[Tile], mode: str, pole: str,
               reserve: float = 0.0, attempts: int = 3, extra_world: list[Entity] = (),
               allow_expand: bool = True) -> dict[str, Any]:
        if sid in self.sup.recs:
            return {"ok": True, "id": sid, "skipped": "已建过"}
        avoid: set[Tile] = set()
        last = ""
        for attempt in range(attempts):
            world = self._world() + list(extra_world)
            try:
                planned, info = self._plan(sid, fluid, target, rate, reserve, anchors, pole, world, avoid,
                                           allow_expand=allow_expand)
            except SupplyError as ex:
                return {"ok": False, "id": sid, "reason": str(ex), "attempt": attempt + 1}
            # 整体流体检查：只看新出现的问题（支持全部 Space Age 特种机器流体口）
            before = {(i.kind, i.at) for i in self._check_fluid_net(world).issues}
            after = self._check_fluid_net(world + planned)
            new = [i for i in after.issues if (i.kind, i.at) not in before]
            if new:
                return {"ok": False, "id": sid, "reason": f"管线流体检查不过：{[i.detail for i in new[:3]]}"}
            specs = self.c.to_specs(planned)
            pre = self.c.bridge.call("check_placement", {"entities": specs, "mode": mode,
                                                        "surface": self.c.surface}) or {}
            conflicts = lua_list(pre.get("conflicts"))
            if not conflicts and int((pre.get("preflight") or {}).get("conflict", 0)) == 0:
                sub = self.c.bridge.call("build", {"entities": specs, "mode": mode,
                                                   "label": f"fluid:{sid}", "atomic": True,
                                                   "surface": self.c.surface}) or {}
                if not sub.get("accepted"):
                    return {"ok": False, "id": sid, "reason": f"游戏拒绝施工：{sub.get('reason')}"}
                cap = host_capability(self.c, mode)
                if not cap.requires_walkable_corridor and sub.get("job") is not None:
                    self.c.wait_job(int(sub["job"]))
                if info["source"] == "tee":
                    root = self.sup.recs[info["root"]]
                    assert root.fluid is not None
                    root.fluid.load += rate
                    root.fluid.cap += float(info.get("added_cap", 0.0))
                    net = FluidNet(fluid=fluid, load=rate, root=root.id)
                else:
                    net = FluidNet(fluid=fluid, cap=float(info["cap"]), load=rate, root=sid)
                self.sup.recs[sid] = SupplyRec(id=sid, items=[fluid], target=target, d=0, entities=list(planned),
                                               job=sub.get("job"), fluid=net)
                cor_ents = [e for e in planned if e.name in (PIPE, PTG, PUMP)]
                self.c.commit_logistics_artifacts(
                    description=f"fluid_supply:{sid}",
                    corridor_id=f"cor:pipe:{sid}",
                    corridor_kind="pipe_trunk",
                    corridor_entities=cor_ents,
                    port_kind="fluid",
                    port_resources=[fluid],
                    port_target=target,
                    connector_id=f"cor:pipe:{sid}",
                    built_entities=planned,
                    module_id=sid,
                    district_data_updates={
                        self.sup.store_key(): {k: v.model_dump(mode="json") for k, v in self.sup.recs.items()}
                    },
                )
                path = info["path"]
                res = {"ok": True, "id": sid, "job": sub.get("job"), "source": info["source"],
                       "entities": len(planned), "pipes": sum(1 for e in path if e.name == PIPE),
                       "ptg": sum(1 for e in path if e.name == PTG),
                       "pumps": sum(1 for e in planned if e.name == PUMP),
                       "power_kw": PUMPJACK_KW * sum(1 for e in planned if e.name == "pumpjack")
                       + PUMP_KW * sum(1 for e in planned if e.name == PUMP),
                       "missing": sub.get("missing") or None}
                for k in ("root", "cap", "pumpjacks", "poles", "added_cap"):
                    if k in info:
                        res[k] = round(info[k], 2) if isinstance(info[k], float) else info[k]
                return res
            for cf in conflicts:
                if "x" in cf and "y" in cf:
                    cx, cy = math.floor(float(cf["x"])), math.floor(float(cf["y"]))
                    avoid |= {(cx + dx, cy + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)}
            last = f"冲突 {len(conflicts)} 处，例 {[(c.get('what') or c.get('name'), c.get('x'), c.get('y'), c.get('reason')) for c in conflicts[:3]]}"
        return {"ok": False, "id": sid, "reason": f"连续 {attempts} 次预检都有冲突：{last}"}

    def connect_unconnected_ports(
        self,
        *,
        district_id: str | None = None,
        fluid: str | None = None,
        mode: str | None = None,
        pole: str | None = None,
    ) -> dict[str, Any]:
        """直接读取 L3 SpatialRegistry 未接通流体 ExternalPort 并铺设管线连通，自动落盘 CorridorLease 与 connect_ports。"""
        did = district_id or self.c.active_district_id
        if did != self.c.active_district_id:
            scoped_ctx = self.c.with_district(did)
            scoped_sup = Supplier(scoped_ctx)
            scoped_fl = FluidSupplier(scoped_ctx, scoped_sup)
            return scoped_fl.connect_unconnected_ports(
                district_id=did,
                fluid=fluid,
                mode=mode,
                pole=pole,
            )
        cap = host_capability(self.c, mode)
        eff_mode = cap.build_mode
        ports = self.c.get_unconnected_ports(district_id=did, kind="fluid", flow="in", resource=fluid)
        use_pole = pole or self.c.tech.best("pole", self.data)
        anchors = self.c.bus_poles(did)
        connected: list[dict[str, Any]] = []
        for port in ports:
            sid = f"port:{port.port_id}"
            res = self.supply(
                sid,
                port.resource,
                port.tile,
                float(port.rate or 10.0),
                anchors,
                eff_mode,
                use_pole,
            )
            connected.append({"port_id": port.port_id, **res})
        return {
            "ok": all(r.get("ok") for r in connected),
            "district_id": did,
            "connected": connected,
        }

FluidLogistics = FluidSupplier
