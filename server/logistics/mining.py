"""原料供给：在矿区建采矿场，把矿/煤用传送带送到产线或电站的外部输入口，电线杆沿传送带接回电网。

一个输入口的做法：
- 单一原料（电站的煤口）：一座矿场，一条带直接送到口外那一格；
- 矿 + 煤混合口（石炉冶炼、炼钢）：口外那一格放一节朝口的传送带 M，矿从 M 的一侧、煤从另一侧侧插进来，
  两侧来料、背后没有来料时 M 是直带，两种料各占一条车道，不会互相堵死。

共用煤线：燃料腿先找已建的纯煤带“分接”——在煤带旁放一台电力机械臂，从煤带抓煤放到新支线的第一节上，
支线再铺到口外。不改动任何已建实体，跨步骤、跨计划都能接。每条煤线记容量（矿场产量或分接机械臂吞吐）
和已分出去的量，接之前沿上游一路核对余量；电站煤线不给分接（支线灌满之前机械臂全速抓，会饿死锅炉）。
找不到能接的煤线才新开煤矿，新煤矿按本计划还没送到的燃料总量配采矿机，后面的口都能从它分接。

选址只在离目标最近的几个矿簇里找，采矿机 3x3 本体必须全压在目标矿上，5x5 采矿范围里不能有别的矿。
所有新建实体先离线算好，再整体 check_placement，有冲突就把冲突格封掉重算，最后一次性原子施工。
建过的实体记在 supply.json，后面选址和寻路都会避开（虚影模式下扫地图看不到虚影）。
"""

from __future__ import annotations

import json
import logging
import math
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from pydantic import BaseModel, Field

from server.logistics.base import (
    LogisticsContext,
    LogisticsPlan,
    ensure_logistics_context,
    host_capability,
    is_tile_in_boxes,
    read_store_blob,
    write_store_blob,
)
from server.rules.gamedata import GameData, lua_list
from server.geometry.routers.belt_router import Router, RouteError, SelfCrossError
from server.geometry.templates.base import (BELTS, E, N, OPPOSITE, SPLITTERS, UNDERGROUNDS, W, Entity, Layout, S, Tile, add,
                                   inserter_tiles, make)
from server.geometry.templates.mining import (DRILL_KW, ORIENTATIONS, MineSpec, build_mine, drill_rate, drills_for, left_of,
                                     mining_area, orient, right_of)
from server.geometry.templates.sa_mining import (BIG_DRILL, BIG_DRILL_KW, BigMineSpec, big_drill_rate, big_drills_for,
                                        big_mining_area, build_big_mine)

if TYPE_CHECKING:
    from server.logistics.base import LogisticsHost as Commander

log = logging.getLogger("fai.supply")

FUEL_ITEMS = {"coal", "wood", "solid-fuel"}
SITE_WINDOW = 96          # 每个矿簇里搜索的窗口边长
ROUTE_PADS = (24, 64)     # 寻路范围在起终点外包框上加的边
MAX_EXPAND = 600000
WIDE_PAD = 24             # 外扩范围找不到路时，把挡在中间的禁区整块框进来，再往外加这么多格
WIDE_MAX = 480            # 寻路范围边长上限
EXIT_MIN = 24             # 矿场出口格往外至少要连着这么多格空地，否则送料带出不去
MINE_SITES = 4            # 一条腿换几处矿场重试寻路
TRIED_PAD = 64            # 路线不连通时把失败矿场周围这么多格整片排除，下一处去别的矿区
SPLIT_MIN = 2             # 一处矿场放不下要的台数时，逐级减到不少于这么多台，差额另开矿场并进同一条送料腿
SPLIT_EXTRA = 3           # 差额最多再开几处矿场
CROSS_TRIES = 4           # 钻过总线：离起终点最近的几个穿越列各试一次
CROSS_PICK = 2            # 其中铺通的前几个里取带子最短的
GEO_CELL = 4              # 选址估带长用的粗格边长
GEO_REACH = 640           # 估带长的 BFS 范围：离口最多这么远
TAP_FACTOR = 0.5          # 分接机械臂按理论吞吐的一半算（从带上抓要追物品）
TAP_SOURCES = 60          # 分接候选：离口最近的这么多格煤带
GATE_MIN = 3              # 分接机械臂只在下游那格带上 ≥ 这么多煤时动（单侧堵满一格是 4 个）
MINE_LIFE_H = 8.0         # 新开矿场：采矿范围里的储量至少够满速挖这么多游戏小时，不够就换一处
RESERVE_TRIES = 3         # 储量不够时最多再换几处（都不够就用储量最多的那处）
LOW_LIFE_H = 2.0          # check_mines：一条送料线剩下的储量按当前负荷不够挖这么多游戏小时，就报“快挖空”
GATE_REACH = 8.0          # 电路线够得着的距离（游戏里机械臂/传送带都是 9，留一格余量）
TAP_DETOUR = (1.5, 20)    # 分接点离口不超过 新煤矿距离×1.5+20 才接（新煤矿还要拉一路电线杆）
# 矿场离虫巢（虫巢 / 虫塔）至少这么远，见 README“矿场选址避开虫巢”；默认值来自 Settings.nest_clear（128）。
NEST_CLUSTERS = 6         # 带虫巢约束时多看几个矿簇（最近的几片都挨着虫巢时还有得挑）


# 带子旁边放杆子的候选偏移：先贴边，再隔一格
RING = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1), (1, -1), (-1, 1),
        (2, 0), (-2, 0), (0, 2), (0, -2), (2, 1), (2, -1), (-2, 1), (-2, -1), (1, 2), (-1, 2), (1, -2), (-1, -2)]


class SupplyError(RuntimeError):
    pass


class Feed(BaseModel):
    """一条送料腿上的纯单一物品带：能不能从这里分接、还有多少余量。"""
    tiles: list[Tile] = Field(default_factory=list)   # 可分接的普通传送带格（不含地下带、汇流带、末节）
    cap: float = 0.0                                   # 矿场产量，或分接机械臂吞吐
    load: float = 0.0                                  # 本口自用 + 下游分接出去的
    parent: tuple[str, str] | None = None              # 从哪条腿分接来的 (rec id, 物品)
    tappable: bool = True


class FluidNet(BaseModel):
    """流体管线的管网记录：新开油田/抽水机的那条是根，接上来的支线记 root。"""
    fluid: str
    cap: float = 0.0             # 只在根记录上有意义：油井产量 / 抽水机流量
    load: float = 0.0
    root: str
    tee: list[Tile] = Field(default_factory=list)   # 生产方模块（炼油块、硫酸）的出口外那一格：支线接到这里


class SupplyRec(BaseModel):
    id: str
    items: list[str]
    target: Tile
    d: int
    entities: list[Entity] = Field(default_factory=list)
    job: int | None = None
    mines: list[dict[str, Any]] = Field(default_factory=list)
    feeds: dict[str, Feed] = Field(default_factory=dict)
    fluid: FluidNet | None = None      # 流体管线（fluid_supply.py）


def _box_tiles(box: tuple[int, int, int, int]) -> set[Tile]:
    x0, y0, x1, y1 = box
    return {(x, y) for x in range(x0, x1) for y in range(y0, y1)}


class Supplier:
    @property
    def data(self) -> GameData:
        """总是用当前感知引擎的游戏数据（refresh_game_data 热同步后自动生效）。"""
        return self.c.data

    def __init__(self, cmd: Any) -> None:
        self.c: LogisticsContext = ensure_logistics_context(cmd)
        self.recs: dict[str, SupplyRec] = {}
        self.notes: list[str] = []          # 选址时的提醒（矿场离虫巢太近等），调用方取走后清空
        self._load()

    # ---- 持久化（统一存入 L3 WorldStore，零散落 supply.json）----

    def store_key(self) -> str:
        return f"_logistics_supply:{self.c.active_district_id}"

    def _store_key(self) -> str:
        return self.store_key()

    def _load(self) -> None:
        store = self.c.store
        if store is not None:
            raw = read_store_blob(store, self.c.surface, self.store_key())
            recs: dict[str, SupplyRec] = {}
            for k, v in raw.items():
                try:
                    recs[k] = SupplyRec.model_validate(v)
                except Exception as ex:  # noqa: BLE001
                    log.warning("跳过无法解析的采矿物流记录 %s：%s", k, ex)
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
                description="save_mining_supply",
            )

    def built_entities(self) -> list[Entity]:
        out = [e for r in self.recs.values() for e in r.entities]
        store = self.c.store
        if store is not None:
            raw_rail = read_store_blob(store, self.c.surface, f"_logistics_rail_direct:{self.c.active_district_id}")
            for rrec in raw_rail.values():
                if isinstance(rrec, dict):
                    for ed in rrec.get("entities") or []:
                        try:
                            out.append(Entity.model_validate(ed))
                        except Exception:  # noqa: BLE001
                            continue
        return out

    # ---- 禁区（严格只读 L3 SpatialRegistry 固定边界与走廊租约，零 L8 瞬态猜测）----

    def _keepout_boxes(self, *, include_player_margin: bool = True) -> list[tuple[int, int, int, int]]:
        """只读 L3 SpatialRegistry 固定边界领地与外部走廊禁区（绝不读取 L8 slot_reserve / lane_reserve）。"""
        snap = self.c.snapshot()
        if snap is None:
            return []
        did = self.c.active_district_id
        # 路由主禁区：其他领地、铁路干线走廊、硬占用、[NO_AI]、玩家安全边距（薄 1 格传送带/管线走廊由 obstacles 允许地下带穿越）
        ignore_thin = {
            cid for cid, cor in snap.spatial.corridors.items() if cor.kind in ("belt_trunk", "pipe_trunk")
        }
        other_ko = [
            b.as_tuple()
            for b in snap.spatial_registry().query_obstacles(
                exclude_districts={did},
                ignore_corridors=ignore_thin,
                include_traversable=False,
                include_player_margin=include_player_margin,
            )
        ]
        lease = snap.spatial.districts.get(did)
        if lease is None:
            return other_ko
        st = self.c.bus_state(did)
        if lease.kind != "bus" or st is None:
            return [lease.bounds.as_tuple()] + other_ko
        from server.geometry.bus_layout import BusManager

        b = lease.bounds
        g = st.geom
        end = BusManager(st, self.data).next_slot_x()
        east_x1 = max(end + 1, b.x1)
        return [
            (end, b.y0, east_x1, b.y1),                      # 东侧固定领地内未来槽位预留区
            (b.x0, b.y0, st.x0 + 1, g.B + 1),                # 西端外部进料口区
            (st.x0, b.y0, max(st.x0 + 1, end), g.slot_y),    # 固定领地内车道带与走廊
        ] + other_ko

    def keepout(self) -> list[tuple[int, int, int, int]]:
        """只读 L3 SpatialRegistry 固定边界领地与外部走廊禁区（保持无参签名兼容）。"""
        return self._keepout_boxes(include_player_margin=True)

    def _bus_segment(self) -> tuple[int, int, int, int] | None:
        """keepout() 里“已有段的车道与走廊”那一块。"""
        if self.c.bus_state() is None:
            return None
        ko = self.keepout()
        return tuple(int(v) for v in ko[2]) if len(ko) >= 3 else None  # type: ignore[return-value]

    def port_reserve(self) -> set[Tile]:
        """各模块流体外部口外的两格：管线从这里出来，采矿场、送料带和电线杆不能占。"""
        st = self.c.bus_state()
        out: set[Tile] = set()
        if st is not None:
            for m in st.modules + st.detached:
                for p in m.ports:
                    if p.name in m.external and p.items and self.data.is_fluid(p.items[0]):
                        o = p.outside()
                        out |= {o, (2 * o[0] - p.x, 2 * o[1] - p.y)}
        for r in self.recs.values():
            for mn in r.mines:
                fp = mn.get("fluid_port")
                if isinstance(fp, dict) and fp.get("at"):
                    o = (int(fp["at"][0]), int(fp["at"][1]))
                    out |= {o, add(o, OPPOSITE[int(fp.get("d", 0))])}
        return out

    def forbidden_tiles(self, box: tuple[int, int, int, int], ports: bool = True,
                        ignore_west_keepout: bool = False, *, include_player_margin: bool = True) -> set[Tile]:
        """公开接口：供同层 L6 物流服务查询固定领地与走廊禁区格集合。"""
        return self._forbidden(box, ports=ports, ignore_west_keepout=ignore_west_keepout,
                               include_player_margin=include_player_margin)

    def _forbidden(self, box: tuple[int, int, int, int], ports: bool = True,
                   ignore_west_keepout: bool = False, *, include_player_margin: bool = True) -> set[Tile]:
        """box 范围内：禁区、[NO_AI]、已建的供给实体；ports 时加上流体口外两格（流体寻路自己处理口，不加）。"""
        x0, y0, x1, y1 = box
        out: set[Tile] = set()
        if ports:
            out |= {t for t in self.port_reserve() if x0 <= t[0] < x1 and y0 <= t[1] < y1}
        has_bus = self.c.bus_state() is not None
        ko = self.keepout() if include_player_margin else self._keepout_boxes(include_player_margin=False)
        for idx, k in enumerate(ko):
            if ignore_west_keepout and has_bus and idx == 1:
                continue
            kx0, ky0, kx1, ky1 = max(k[0], x0), max(k[1], y0), min(k[2], x1), min(k[3], y1)
            if kx0 < kx1 and ky0 < ky1:
                out |= _box_tiles((kx0, ky0, kx1, ky1))
        _, no_ai = self.c.zones()
        for b in no_ai:
            bx0, by0 = max(x0, math.floor(b[0])), max(y0, math.floor(b[1]))
            bx1, by1 = min(x1, math.ceil(b[2])), min(y1, math.ceil(b[3]))
            if bx0 < bx1 and by0 < by1:
                out |= _box_tiles((bx0, by0, bx1, by1))
        for e in self.built_entities():
            out.update(e.tiles())
        for t in self.c.power_tiles:
            if x0 <= t[0] < x1 and y0 <= t[1] < y1:
                out.add(t)
        return out

    # ---- 选址 ----

    def _resource_rows(self, box: tuple[int, int, int, int], ore: str) -> dict[Tile, str]:
        x0, y0, x1, y1 = box
        r = self.c.bridge.call("resource_grid", {"area": [[x0, y0], [x1, y1]], "ore": ore,
                                                 "surface": self.c.surface}) or {}
        rx0, ry0 = int(r.get("x0", x0)), int(r.get("y0", y0))
        out: dict[Tile, str] = {}
        for j, row in enumerate(lua_list(r.get("rows"))):
            for i, ch in enumerate(row):
                if ch != ".":
                    out[(rx0 + i, ry0 + j)] = ch
        return out

    def clusters(self, resource: str, near: Tile, radius: int = 512) -> list[dict[str, Any]]:
        res = self.c.bridge.call("scan_resources", {"center": {"x": near[0], "y": near[1]}, "radius": radius,
                                                    "names": [resource], "limit": 8, "surface": self.c.surface}) or {}
        return [c for c in lua_list(res.get("clusters")) if c.get("resource") == resource]

    def _belt_estimator(self, goal: Tile, boxes: list[tuple[int, int, int, int]]) -> Callable[[Tile], int]:
        """估从某格铺带到 goal 要多长：粗格 BFS 绕开禁区（总线车道与走廊、往东的产线槽位、[NO_AI]）。

        直线距离看不见总线这堵墙：总线另一侧的矿直线近，带子却要绕总线一头走几百格。
        BFS 只看禁区，不看地形和已建实体（这些寻路时再绕，地下带也能钻）。走不到的格按直线距离 + 10 万。"""
        walls = [tuple(int(v) for v in k) for k in self.keepout()]
        _, no_ai = self.c.zones()
        walls += [(math.floor(b[0]), math.floor(b[1]), math.ceil(b[2]), math.ceil(b[3])) for b in no_ai]

        def manhattan(t: Tile) -> int:
            return abs(t[0] - goal[0]) + abs(t[1] - goal[1])
        if not walls:
            return manhattan
        C = GEO_CELL
        pad = WIDE_PAD + 2 * C
        xs = [goal[0]] + [v for b in list(boxes) + walls for v in (b[0], b[2])]
        ys = [goal[1]] + [v for b in list(boxes) + walls for v in (b[1], b[3])]
        x0 = max(min(xs) - pad, goal[0] - GEO_REACH)
        y0 = max(min(ys) - pad, goal[1] - GEO_REACH)
        nx = (min(max(xs) + pad, goal[0] + GEO_REACH) - x0) // C + 1
        ny = (min(max(ys) + pad, goal[1] + GEO_REACH) - y0) // C + 1

        # 固定边界领地严禁外部矿带穿孔：估带长按绕领地外缘的真实走廊距离计算
        def blocked(i: int, j: int) -> bool:
            cx, cy = x0 + i * C + C // 2, y0 + j * C + C // 2
            return any(w[0] <= cx < w[2] and w[1] <= cy < w[3] for w in walls)
        gi, gj = (goal[0] - x0) // C, (goal[1] - y0) // C
        dist: dict[tuple[int, int], int] = {(gi, gj): 0}
        todo = deque([(gi, gj)])
        while todo:
            i, j = todo.popleft()
            d = dist[(i, j)] + 1
            for n in ((i + 1, j), (i - 1, j), (i, j + 1), (i, j - 1)):
                if n not in dist and 0 <= n[0] < nx and 0 <= n[1] < ny and not blocked(*n):
                    dist[n] = d
                    todo.append(n)

        def est(t: Tile) -> int:
            i, j = (t[0] - x0) // C, (t[1] - y0) // C
            best = None
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    d = dist.get((i + di, j + dj))
                    if d is None:
                        continue
                    cx, cy = x0 + (i + di) * C + C // 2, y0 + (j + dj) * C + C // 2
                    v = d * C + abs(t[0] - cx) + abs(t[1] - cy)
                    if best is None or v < best:
                        best = v
            return best if best is not None else manhattan(t) + 100000
        return est

    def note_nest(self, item: str, mine: Layout) -> None:
        """选出的矿场离虫巢不到 nest_clear 或落入火山星毁灭者领地时，记一条提醒。"""
        at = mine.ports[0].outside()
        if mine.info.get("demolisher_warn"):
            self.notes.append(
                f"{item} 矿：附近可用矿脉均落入火山星活跃毁灭者领地 {list(at)}，切勿直接扩建，"
                "请先调用 plan_demolisher_killbox 在领地边界外清除毁灭者"
            )
        if mine.info.get("nest_warn"):
            clear = int(getattr(self.c.s, "nest_clear", 0) or 0)
            self.notes.append(f"{item} 矿：附近能用的矿离虫巢都不到 {clear} 格，退而选了离虫巢最远的一处 {list(at)}"
                              f"（离最近的虫巢 {mine.info.get('nest_dist')} 格），会持续挨打：建议设防（plan_defense）")

    def pop_notes(self) -> list[str]:
        out, self.notes = self.notes, []
        return out

    def _demolisher_boxes(self, near: Tile, radius: float) -> list[tuple[float, float, float, float]]:
        """火山星活跃毁灭者领地包围框列表（严格单向调用 L2 PerceptionEngine，零向上导入 L7）。"""
        return self.c.demolisher_boxes(center=(float(near[0]), float(near[1])), radius=radius)

    @staticmethod
    def _in_danger_boxes(
        box: tuple[float, float, float, float],
        danger: list[tuple[float, float, float, float]],
        pad: float = 8.0,
    ) -> bool:
        return any(
            box[0] - pad <= d[2] and d[0] <= box[2] + pad and box[1] - pad <= d[3] and d[1] <= box[3] + pad
            for d in danger
        )

    def enemy_nests(self, near: Tile, radius: float) -> list[tuple[float, float]]:
        """公开接口：供同层 L6 物流服务查询指定半径内敌对虫巢坐标。"""
        return self._nests(near, radius)

    def _nests(self, near: Tile, radius: float) -> list[tuple[float, float]]:
        """near 周围 radius 以内的虫巢、虫塔位置（Mod 0.1.17 enemy_bases raw）。老 Mod 没有这个命令时返回空（不约束）。"""
        try:
            r = self.c.bridge.call("enemy_bases", {"center": [near[0], near[1]], "radius": radius, "raw": True,
                                                   "surface": self.c.surface}) or {}
        except Exception as ex:  # noqa: BLE001
            log.debug("enemy_bases 失败：%s", ex)
            return []
        return [(float(p[0]), float(p[1])) for p in lua_list(r.get("points"))]

    @staticmethod
    def nest_dist(box: tuple[float, float, float, float], nests: list[tuple[float, float]]) -> float:
        """外框到最近虫巢的距离（框内为 0）；没有虫巢返回无穷大。"""
        best = math.inf
        for x, y in nests:
            dx = max(box[0] - x, 0.0, x - box[2])
            dy = max(box[1] - y, 0.0, y - box[3])
            d = math.hypot(dx, dy)
            if d < best:
                best = d
        return best

    def _fit_mine(self, spec: MineSpec, near: Tile, avoid: set[Tile]) -> Layout:
        """find_mine；一处放不下 spec.drills 台（采矿机一字排开，要一整条够长的矿带）时，
        台数按约 2/3 逐级减到 SPLIT_MIN，每档都找一处，取“估算带长 ÷ 台数”最小的那处
        （台数多但在总线另一侧的远矿不一定划算，差额由调用方就近再开矿补）。info["drills"]、info["rate"] 是实际值。"""
        try:
            return self.find_mine(spec, near, avoid)
        except SupplyError as ex:
            if spec.drills <= SPLIT_MIN or "放不下" not in str(ex):
                raise
            first = ex
        cands: list[Layout] = []
        n = spec.drills
        while n > SPLIT_MIN:
            n = max(SPLIT_MIN, (2 * n) // 3)
            try:
                cands.append(self.find_mine(spec.model_copy(update={"drills": n}), near, avoid))
            except SupplyError as ex:
                if "放不下" not in str(ex):
                    raise
        if not cands:
            raise first
        return min(cands, key=lambda m: (bool(m.info.get("demolisher_warn")), bool(m.info.get("nest_warn")),
                                         float(m.info["site_score"]) / int(m.info["drills"]), -int(m.info["drills"])))

    def _drill_for(self, resource: str, drill: str) -> str:
        """硬矿（如 Vulcanus 钨矿 hard-solid）强制升级到 5×5 大型采矿机（big-mining-drill）。"""
        res = self.data.resources.get(resource)
        if res is not None and res.category == "hard-solid":
            return BIG_DRILL
        return drill

    def _drill_rate(self, resource: str, drill: str) -> float:
        if drill == BIG_DRILL:
            return big_drill_rate(resource, self.data)
        return drill_rate(resource, drill, self.data)

    def _drills_for(self, resource: str, rate: float, drill: str) -> int:
        if drill == BIG_DRILL:
            return big_drills_for(resource, rate, self.data)
        return drills_for(resource, rate, drill, self.data)

    def _mining_area(self, e: Entity) -> list[Tile]:
        if e.name == BIG_DRILL:
            return big_mining_area(e, self.data)
        return mining_area(e, self.data)

    def _build_mine(self, spec: MineSpec) -> Layout:
        if spec.drill == BIG_DRILL:
            return build_big_mine(
                BigMineSpec(resource=spec.resource, drills=spec.drills, drill=BIG_DRILL, belt=spec.belt, pole=spec.pole),
                self.data,
            )
        return build_mine(spec, self.data)

    def find_mine(self, spec: MineSpec, near: Tile, avoid: set[Tile]) -> Layout:
        """_find_mine_once 选出的矿场再看储量：采矿范围里的矿不够满速挖 MINE_LIFE_H 小时，
        把这几台采矿机的采矿范围封掉换一处（最多 RESERVE_TRIES 次），都不够就用储量最多的那处。
        矿簇边上只有薄薄一层矿的格子形状上放得下，几小时就挖空，挂在它下面的整条分接煤链会跟着断。
        info["reserve"] 是采矿范围里的储量。"""
        need = spec.drills * self._drill_rate(spec.resource, spec.drill) * MINE_LIFE_H * 3600
        best: Layout | None = None
        skip: set[Tile] = set()
        seen_boxes: list[tuple[int, int, int, int]] = []
        # 先在同一矿簇里换几处；还不够就把试过的矿簇整块封掉，换别的矿簇再试一次
        for k in range(RESERVE_TRIES + 2):
            if k == RESERVE_TRIES + 1:
                if not seen_boxes:
                    break
                skip = skip | {t for b in seen_boxes for t in _box_tiles(b)}
            try:
                m = self._find_mine_once(spec, near, avoid | skip)
            except SupplyError:
                if best is None:
                    raise
                break
            drills = [e for e in m.entities if e.role == "drill"]
            m.info["reserve"] = self.ore_amount(drills, spec.resource)
            # 毁灭者领地外与离虫巢够远的优先，其次比储量
            if best is None or (bool(best.info.get("demolisher_warn")), bool(best.info.get("nest_warn")), -int(best.info["reserve"])) > \
                    (bool(m.info.get("demolisher_warn")), bool(m.info.get("nest_warn")), -int(m.info["reserve"])):
                best = m
            if int(m.info["reserve"]) >= need and not m.info.get("nest_warn") and not m.info.get("demolisher_warn"):
                return m
            skip |= {t for e in drills for t in self._mining_area(e)}
            box = m.info.get("cluster_box")
            if box is not None and tuple(box) not in seen_boxes:
                seen_boxes.append(tuple(box))
        assert best is not None
        return best

    def _find_mine_once(self, spec: MineSpec, near: Tile, avoid: set[Tile], _gen_tried: bool = False) -> Layout:
        """在 spec 的矿簇里找一处送料带最短（按绕开禁区估的带长）的位置，返回世界坐标布局。"""
        from server.perception.scanner import FREE
        base = self._build_mine(spec)
        shapes = [orient(base, k, f) for k, f in ORIENTATIONS]
        clear = float(getattr(self.c.s, "nest_clear", 0) or 0)
        nests = self._nests(near, 512 + clear + SITE_WINDOW) if clear > 0 else []
        demo_boxes = self._demolisher_boxes(near, 512 + SITE_WINDOW)
        lim = max(NEST_CLUSTERS, 8) if _gen_tried else (NEST_CLUSTERS if (nests or demo_boxes) else 4)
        cl = self.clusters(spec.resource, near)[:lim]
        if not cl:
            if not _gen_tried and self.c.ensure_chunks(near[0] - 448, near[1] - 448, near[0] + 448, near[1] + 448) > 0:
                return self._find_mine_once(spec, near, avoid, _gen_tried=True)
            raise SupplyError(f"512 格内找不到 {spec.resource} 矿")
        est = self._belt_estimator(near, [tuple(int(v) for v in c["box"]) for c in cl])
        # 每个矿簇：估带长最短的那一点（窗口中心）和它的估值；安全矿簇（不在毁灭者领地内）优先于毁灭者领地内矿簇
        order = []
        for c in cl:
            bx0, by0, bx1, by1 = (int(v) for v in c["box"])
            pts = [(min(max(near[0], bx0), bx1), min(max(near[1], by0), by1))]
            pts += [(x, y) for x in range(bx0, bx1 + 1, GEO_CELL) for y in range(by0, by1 + 1, GEO_CELL)]
            p = min(pts, key=est)
            c_demo = 1 if (demo_boxes and self._in_danger_boxes((bx0, by0, bx1, by1), demo_boxes)) else 0
            order.append((c_demo, est(p), p, c))
        order.sort(key=lambda o: (o[0], o[1]))
        tried = []
        best: tuple[int, Layout, int, list[int]] | None = None
        # 离虫巢都不到 clear 或全落入毁灭者领地时退而求其次：优先领地外、再离虫巢最远、再比带长
        far: tuple[int, float, int, Layout, list[int], bool] | None = None
        best_nd = math.inf
        for c_demo, lb, (px, py), c in order:
            if best is not None and (c_demo > 0 or lb >= best[0]):
                break
            bx0, by0, bx1, by1 = (int(v) for v in c["box"])
            h = SITE_WINDOW // 2
            wx0, wy0 = max(bx0 - 6, px - h), max(by0 - 6, py - h)
            wx1, wy1 = min(bx1 + 6, px + h), min(by1 + 6, py + h)
            ore = self._resource_rows((wx0, wy0, wx1, wy1), spec.resource)
            target = {t for t, ch in ore.items() if ch == "O"}
            if not target:
                continue
            g = self.c.scan_grid(wx0, wy0, wx1, wy1)
            bad = self._forbidden((wx0, wy0, wx1, wy1)) | avoid
            margin = self.c.s_margin()
            humans = {(x, y) for y in range(wy0, wy1) for x in range(wx0, wx1) if g.at((x, y)) == "H"}
            for hx, hy in humans:
                bad |= {(hx + dx, hy + dy) for dx in range(-margin, margin + 1) for dy in range(-margin, margin + 1)}

            def ok_tile(t: Tile) -> bool:
                return g.at(t) in FREE and t not in bad

            near_nests = [q for q in nests if wx0 - clear - 8 <= q[0] <= wx1 + clear + 8
                          and wy0 - clear - 8 <= q[1] <= wy1 + clear + 8]

            found = False
            for shp in shapes:
                drills = [e for e in shp.entities if e.role == "drill"]
                rel_body = [list(e.tiles()) for e in drills]
                rel_area = [self._mining_area(e) for e in drills]
                rel_other = [t for e in shp.entities if e.role != "drill" for t in e.tiles()]
                port = next(p for p in shp.ports if p.kind == "out")
                fport = next((p for p in shp.ports if p.kind == "in" and p.external), None)
                rel_start = port.outside()
                rel_f = (fport.outside(), add(fport.outside(), OPPOSITE[fport.d])) if fport is not None else None
                sx0, sy0, sx1, sy1 = shp.bbox()
                for oy in range(wy0 - sy0, wy1 - sy1 + 1):
                    for ox in range(wx0 - sx0, wx1 - sx1 + 1):
                        if not all((x + ox, y + oy) in target for body in rel_body for x, y in body):
                            continue
                        if any(ore.get((x + ox, y + oy)) == "R" for area in rel_area for x, y in area):
                            continue
                        if not all(ok_tile((x + ox, y + oy)) for body in rel_body for x, y in body):
                            continue
                        if not all(ok_tile((x + ox, y + oy)) for x, y in rel_other):
                            continue
                        st = (rel_start[0] + ox, rel_start[1] + oy)
                        if not ok_tile(st):
                            continue
                        if rel_f is not None and not all(ok_tile((fx + ox, fy + oy)) for fx, fy in rel_f):
                            continue
                        score = est(st)
                        nd = math.inf
                        in_demo = False
                        if near_nests or demo_boxes:
                            bxs = [x + ox for body in rel_body for x, _ in body]
                            bys = [y + oy for body in rel_body for _, y in body]
                            dbox = (min(bxs), min(bys), max(bxs) + 1, max(bys) + 1)
                            if near_nests:
                                nd = self.nest_dist(dbox, near_nests)
                            if demo_boxes:
                                in_demo = self._in_danger_boxes(dbox, demo_boxes)
                        ok_nest = nd >= clear
                        ok_safe = ok_nest and not in_demo
                        if ok_safe:
                            if best is not None and score >= best[0]:
                                continue
                        else:
                            cand_key = (0 if not in_demo else -1, nd, -score)
                            if far is not None and cand_key <= (far[0], far[1], -far[2]):
                                continue
                        own = {(x + ox, y + oy) for body in rel_body for x, y in body} | \
                              {(x + ox, y + oy) for x, y in rel_other}
                        if not self._has_exit(st, own, ok_tile, (wx0, wy0, wx1, wy1)):
                            continue
                        if not ok_safe:
                            far = (0 if not in_demo else -1, nd, score, shp.moved(ox, oy), [bx0, by0, bx1, by1], in_demo)
                            continue
                        best = (score, shp.moved(ox, oy), score, [bx0, by0, bx1, by1])
                        best_nd = nd
                        found = True
            if not found:
                tried.append(f"{c['center']}")
        if best is not None:
            best[1].info["site_score"] = best[2]
            best[1].info["cluster_box"] = best[3]
            if nests:
                # 报出离最近虫巢多远（选址时只看了窗口附近的虫巢，这里按全部算）
                drills = [e for e in best[1].entities if e.role == "drill"]
                best_nd = self.nest_dist((min(e.x for e in drills), min(e.y for e in drills),
                                          max(e.x + e.w for e in drills), max(e.y + e.h for e in drills)), nests)
            best[1].info["nest_dist"] = None if best_nd == math.inf else round(best_nd)
            return best[1]
        if far is not None:
            _, f_nd, f_score, m, f_box, f_demo = far
            m.info["site_score"] = f_score
            m.info["cluster_box"] = f_box
            m.info["nest_dist"] = None if f_nd == math.inf else round(f_nd)
            if f_nd < clear:
                m.info["nest_warn"] = True
            if f_demo:
                m.info["demolisher_warn"] = True
            return m
        if not _gen_tried and self.c.ensure_chunks(near[0] - 448, near[1] - 448, near[0] + 448, near[1] + 448) > 0:
            return self._find_mine_once(spec, near, avoid, _gen_tried=True)
        raise SupplyError(f"{spec.resource} 矿簇 {tried or '(无)'} 里放不下 {spec.drills} 台采矿机的矿场（地形/别的矿/建筑）")

    @staticmethod
    def _has_exit(start: Tile, own: set[Tile], ok_tile: Any, window: tuple[int, int, int, int]) -> bool:
        """出口格往外（不穿过矿场自己）至少连着 EXIT_MIN 格空地，或者能走到搜索窗口边上。"""
        wx0, wy0, wx1, wy1 = window
        seen = {start}
        todo = [start]
        while todo:
            x, y = todo.pop()
            if len(seen) >= EXIT_MIN or not (wx0 < x < wx1 - 1 and wy0 < y < wy1 - 1):
                return True
            for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if n not in seen and n not in own and ok_tile(n):
                    seen.add(n)
                    todo.append(n)
        return False

    # ---- 寻路 ----

    def _obstacles(self, g: Any, planned: list[Entity]) -> list[Entity]:
        out: list[Entity] = list(planned) + self.built_entities() + self.c.bus_entities()
        for b in getattr(g, "belts", []):
            name = b.get("name")
            if name not in BELTS and name not in UNDERGROUNDS:
                continue
            try:
                out.append(make(self.data, name, math.floor(float(b["x"])), math.floor(float(b["y"])), int(b.get("dir", 0)),
                                ug=b.get("ug")))
            except (KeyError, ValueError):
                continue
        return out

    def _route_boxes(self, start: Tile, goal: Tile) -> list[tuple[int, int, int, int]]:
        """起终点外包框依次外扩 ROUTE_PADS；最后再试一个把挡在中间的禁区（总线及其走廊）整块框进来的范围，
        否则只能绕总线一头过去的路线会落在范围外（起点往东挪两格就找不到）。"""
        boxes = [(min(start[0], goal[0]) - pad, min(start[1], goal[1]) - pad,
                  max(start[0], goal[0]) + pad + 1, max(start[1], goal[1]) + pad + 1) for pad in ROUTE_PADS]
        x0, y0, x1, y1 = boxes[-1]
        for k in self.keepout():
            if k[0] < x1 and x0 < k[2] and k[1] < y1 and y0 < k[3]:
                x0, y0, x1, y1 = min(x0, k[0] - WIDE_PAD), min(y0, k[1] - WIDE_PAD), max(x1, k[2] + WIDE_PAD), max(y1, k[3] + WIDE_PAD)
        # 太大就以起终点中点为中心截到 WIDE_MAX
        cx, cy = (start[0] + goal[0]) // 2, (start[1] + goal[1]) // 2
        h = WIDE_MAX // 2
        wide = (max(x0, cx - h), max(y0, cy - h), min(x1, cx + h), min(y1, cy + h))
        if wide != boxes[-1]:
            boxes.append(wide)
        return boxes

    def route(self, belt: str, start: Tile, d_in: int, goal: Tile, goal_dir: int, planned: list[Entity],
              avoid: set[Tile], wide: bool = True, narrow: bool = True, *,
              relax_tiles: set[Tile] | None = None, ignore_west_keepout: bool = False,
              allow_tiles: set[Tile] | None = None) -> list[Entity]:
        """wide=False：只试 ROUTE_PADS 两档，不绕总线一头（分接带绕远了不如新开煤矿）；narrow=False：只试绕总线那一档。
        relax_tiles：仅在局部接口格放宽人类建筑软边距（绝不覆盖硬障碍或玩家实体本身）。
        allow_tiles：仅放行即将原位拆除的 AI 自建旧格（用于穿越口北移重布线）。"""
        reason = "没有可试的寻路范围"
        boxes = self._route_boxes(start, goal)
        use = (boxes[:len(ROUTE_PADS)] if narrow else []) + (boxes[len(ROUTE_PADS):] if wide else [])
        for box in use:
            g = self.c.scan_grid(*box)
            margin = self.c.s_margin()
            snap = self.c.snapshot()
            stored_humans: set[Tile] = set()
            if snap is not None:
                bx0, by0, bx1, by1 = box
                for hx, hy in snap.asset_ledger().player_tile_set():
                    if bx0 - margin <= hx < bx1 + margin and by0 - margin <= hy < by1 + margin:
                        stored_humans.add((hx, hy))
            if relax_tiles:
                hard = g.blocked_tiles(0) | stored_humans
                safe_relax = {t for t in relax_tiles if t not in hard}
                stored_margin: set[Tile] = set()
                for hx, hy in stored_humans:
                    for dy in range(-margin, margin + 1):
                        for dx in range(-margin, margin + 1):
                            stored_margin.add((hx + dx, hy + dy))
                base_blk = (g.blocked_tiles(margin) | stored_margin) - safe_relax
                forb = self._forbidden(
                    box, ignore_west_keepout=ignore_west_keepout, include_player_margin=False
                )
            else:
                base_blk = g.blocked_tiles(margin)
                forb = self._forbidden(box, ignore_west_keepout=ignore_west_keepout)
            if allow_tiles:
                all_humans = g.human_tiles() | stored_humans
                human_blk = {
                    (hx + dx, hy + dy)
                    for hx, hy in all_humans
                    for dy in range(-margin, margin + 1)
                    for dx in range(-margin, margin + 1)
                }
                _, no_ai_boxes = self.c.zones()
                safe_allow = {
                    t for t in allow_tiles
                    if g.at(t) not in ("H", "~", "L", "O", "D", "I", "W", "M", "X", "?")
                    and t not in human_blk
                    and not is_tile_in_boxes(t, no_ai_boxes)
                }
                blocked = ((base_blk | forb) - safe_allow) | avoid
            else:
                blocked = base_blk | forb | avoid
            blocked -= {start, goal}
            obstacles = self._obstacles(g, planned)
            if allow_tiles:
                obstacles = [e for e in obstacles if e.tile not in allow_tiles]
            bounds = (box[0], box[1], box[2] - 1, box[3] - 1)
            extra: set[Tile] = set()
            for _ in range(6):
                try:
                    res = Router(self.data, belt, obstacles, bounds, blocked | extra).route(
                        start, d_in, goal, goal_dir, max_expand=MAX_EXPAND)
                    return res.entities
                except SelfCrossError as ex:
                    extra.add(ex.tile)
                except RouteError as ex:
                    reason = str(ex)
                    break
        raise SupplyError(f"送料带 {start} → {goal} 找不到路线：{reason[:160]}")

    def route_smart(
        self,
        belt: str,
        start: Tile,
        d_in: int,
        goal: Tile,
        goal_dir: int,
        planned: list[Entity] | None = None,
        avoid: set[Tile] | None = None,
        *,
        relax_tiles: set[Tile] | None = None,
        allow_cross: bool = False,
        cid: str = "smart",
        ignore_west_keepout: bool = False,
    ) -> tuple[list[Entity], None]:
        """智能送料寻路：严格遵守固定边界领地不穿越约束（allow_internal_traversal=False），依次尝试近距直连与绕领地外缘走廊。"""
        planned_list = list(planned or [])
        avoid_set = set(avoid or set())
        errs: list[str] = []
        try:
            path = self.route(belt, start, d_in, goal, goal_dir, planned_list, avoid_set, wide=False,
                              relax_tiles=relax_tiles, ignore_west_keepout=ignore_west_keepout)
            return path, None
        except SupplyError as ex:
            errs.append(str(ex))
        try:
            path = self.route(belt, start, d_in, goal, goal_dir, planned_list, avoid_set, narrow=False,
                              relax_tiles=relax_tiles, ignore_west_keepout=ignore_west_keepout)
            return path, None
        except SupplyError as ex:
            if "没有可试的寻路范围" not in str(ex):
                errs.append(f"绕领地外缘：{ex}")
        raise SupplyError("；".join(errs) or f"送料带 {start} → {goal} 找不到路线")

    def _mine_leg(self, belt: str, start: Tile, d_in: int, goal: Tile, goal_dir: int, planned: list[Entity],
                  avoid: set[Tile], cid: str) -> tuple[list[Entity], None, list[Entity]]:
        """矿场出口到口外：严禁往固定边界领地内部打穿越孔，优先近距直连、受阻时沿固定边界外缘绕行。"""
        errs: list[str] = []
        try:
            path = self.route(belt, start, d_in, goal, goal_dir, planned, avoid, wide=False)
            return path, None, path
        except SupplyError as ex:
            errs.append(str(ex))
        try:
            path = self.route(belt, start, d_in, goal, goal_dir, planned, avoid, narrow=False)
            return path, None, path
        except SupplyError as ex:
            if "没有可试的寻路范围" not in str(ex):
                errs.append(f"绕领地外缘：{ex}")
        raise SupplyError("；".join(errs))

    # ---- 电线杆 ----

    def poles_along(self, path: list[Entity], start_poles: list[Tile], anchors: list[Tile], pole: str,
                    taken: set[Tile], box_pad: int = 4) -> list[Entity]:
        """从矿场的杆子出发，沿送料带每隔不超过导线长度在带子旁边放一根，直到能连上 anchors 里的杆子。"""
        wire = self.data.poles[pole].wire_distance
        if not start_poles:
            return []
        tiles = [e.tile for e in path]
        xs = [t[0] for t in tiles + start_poles + anchors]
        ys = [t[1] for t in tiles + start_poles + anchors]
        bm_tiles: set[Tile] = {t for e in self.c.bus_entities() for t in e.tiles()}

        def load_box(pad: int) -> tuple[tuple[int, int, int, int], set[Tile]]:
            b = (min(xs) - pad, min(ys) - pad, max(xs) + pad + 1, max(ys) + pad + 1)
            g = self.c.scan_grid(*b)
            blk = g.blocked_tiles(self.c.s_margin()) | self._forbidden(b) | taken | bm_tiles
            return b, blk

        box, bad = load_box(box_pad)

        def near_anchor(t: Tile) -> bool:
            return any(math.dist(t, a) <= wire - 0.3 for a in anchors)

        last = min(start_poles, key=lambda p: math.dist(p, tiles[0]) if tiles else 0)
        out: list[Entity] = []

        def hop_to(targets: list[Tile]) -> list[Tile] | None:
            h = self._pole_hops(last, targets, bad, wire, box)
            if h is not None:
                return h
            box2, bad2 = load_box(max(box_pad + 12, 16))
            bad2 |= {e.tile for e in out}
            return self._pole_hops(last, targets, bad2, wire, box2)

        if near_anchor(last):
            return out
        i = 0
        while i < len(tiles):
            if len(out) > len(tiles) + 50:
                raise SupplyError("沿送料带放电线杆没有进展")
            # 走到离上一根杆子快超过导线长度的地方，在带子两侧找空格
            j = i
            while j + 1 < len(tiles) and math.dist(last, tiles[j + 1]) <= wire - 1.5:
                j += 1
            placed = False
            for k in range(j, i - 1, -1):
                tx, ty = tiles[k]
                for off in RING:
                    t = (tx + off[0], ty + off[1])
                    if t in bad or math.dist(last, t) > wire - 0.3:
                        continue
                    out.append(make(self.data, pole, t[0], t[1], role="power"))
                    bad.add(t)
                    last = t
                    placed = True
                    break
                if placed:
                    i = k + 1
                    break
            if not placed:
                # 带子两边都占满了：在导线够得着的范围里挑离前方带子最近的空格
                ahead = tiles[min(j + 3, len(tiles) - 1)]
                r = int(math.floor(wire))
                cands = [(last[0] + dx, last[1] + dy) for dx in range(-r, r + 1) for dy in range(-r, r + 1)]
                cands = [t for t in cands if t not in bad and math.dist(last, t) <= wire - 0.3
                         and math.dist(t, ahead) < math.dist(last, ahead) - 0.5]
                if not cands:
                    # 贪心沿带遇到密集障碍（人类建筑安全边、交叉带、总线区等）：直接回退 BFS 跨障连网或绕过障碍段
                    if anchors:
                        hops = hop_to(anchors)
                        if hops is not None:
                            for ht in hops:
                                out.append(make(self.data, pole, ht[0], ht[1], role="power"))
                                bad.add(ht)
                            return out
                    rest_tiles = tiles[min(j + 1, len(tiles) - 1):]
                    hops_belt = hop_to(rest_tiles) if rest_tiles else None
                    if hops_belt is not None:
                        for ht in hops_belt:
                            out.append(make(self.data, pole, ht[0], ht[1], role="power"))
                            bad.add(ht)
                            last = ht
                            if near_anchor(last):
                                return out
                        if j + 1 < len(tiles):
                            i = max(j + 1, min(range(len(tiles)), key=lambda q: math.dist(tiles[q], last) - q * 1e-6))
                            continue
                        break
                    raise SupplyError(f"送料带 {tiles[i]} 附近放不下电线杆")
                t = min(cands, key=lambda q: math.dist(q, ahead))
                out.append(make(self.data, pole, t[0], t[1], role="power"))
                bad.add(t)
                last = t
                i = min(range(len(tiles)), key=lambda q: math.dist(tiles[q], t) - q * 1e-6)
                i = max(i, 0)
            if near_anchor(last):
                return out
        # 带子走完还够不着：按“跳数最少”搜一串杆子，接到任意一根锚点杆子上
        if not anchors:
            return out
        hops = hop_to(anchors)
        if hops is None:
            a = min(anchors, key=lambda p: math.dist(p, last))
            raise SupplyError(f"电线杆从 {last} 接不到电网杆子 {a}")
        for t in hops:
            out.append(make(self.data, pole, t[0], t[1], role="power"))
            bad.add(t)
        return out

    @staticmethod
    def _pole_hops(start: Tile, anchors: list[Tile], bad: set[Tile], wire: float,
                   box: tuple[int, int, int, int], limit: int = 40000) -> list[Tile] | None:
        """广度优先：每一跳不超过导线长度、落在空格上，直到落进某根锚点杆子的导线范围。返回新杆子位置。"""
        reach = wire - 0.3
        r = int(math.floor(reach))
        offs = [(dx, dy) for dx in range(-r, r + 1) for dy in range(-r, r + 1)
                if (dx or dy) and math.hypot(dx, dy) <= reach]
        offs.sort(key=lambda o: -math.hypot(*o))           # 先试远的，杆子少
        zone = {(a[0] + dx, a[1] + dy) for a in anchors for dx, dy in offs} | set(anchors)
        if start in zone:
            return []
        x0, y0, x1, y1 = box[0], box[1], box[2] - 1, box[3] - 1      # 只在扫描过的范围里找（范围外占用未知）
        prev: dict[Tile, Tile | None] = {start: None}
        frontier = [start]
        seen = 0
        while frontier and seen < limit:
            nxt: list[Tile] = []
            for cur in frontier:
                for dx, dy in offs:
                    t = (cur[0] + dx, cur[1] + dy)
                    if t in prev or t in bad or not (x0 <= t[0] <= x1 and y0 <= t[1] <= y1):
                        continue
                    prev[t] = cur
                    seen += 1
                    if t in zone:
                        path: list[Tile] = []
                        q: Tile | None = t
                        while q is not None and q != start:
                            path.append(q)
                            q = prev[q]
                        return path[::-1]
                    nxt.append(t)
            frontier = nxt
        return None

    # ---- 共用煤线：分接 ----

    def _feed_tiles(self, belts: list[Entity]) -> list[Tile]:
        """可分接的格子：普通传送带，去掉最后一节（流进口或汇流带）。"""
        tiles = [e.tile for e in belts if e.name in BELTS]
        return tiles[:-1]

    def _feed(self, key: tuple[str, str]) -> Feed | None:
        rec = self.recs.get(key[0])
        return rec.feeds.get(key[1]) if rec else None

    def _chain_ok(self, key: tuple[str, str], need: float) -> bool:
        """从 key 这条腿再分出 need：它和上游每一级都要有余量。"""
        seen: set[tuple[str, str]] = set()
        cur: tuple[str, str] | None = key
        while cur is not None and cur not in seen:
            seen.add(cur)
            f = self._feed(cur)
            if f is None or f.load + need > f.cap + 1e-9:
                return False
            cur = f.parent
        return True

    def _add_load(self, key: tuple[str, str], need: float) -> None:
        seen: set[tuple[str, str]] = set()
        cur: tuple[str, str] | None = key
        while cur is not None and cur not in seen:
            seen.add(cur)
            f = self._feed(cur)
            if f is None:
                return
            f.load += need
            cur = f.parent

    def tap_cap(self, inserter: str) -> float:
        spec = self.data.inserter_of(inserter)
        if spec is None or not spec.electric or spec.reach != 1:
            return 0.0
        return spec.items_per_s() * TAP_FACTOR

    def _gate_tile(self, src: Tile, ins: Tile, planned: list[Entity]) -> Tile:
        """分接机械臂看的那格带：从取料格顺着带子往下游走，电线够得着的最远一格普通传送带。

        这格堵满了，说明它下游一直到主人的口都满了，主人吃饱了才轮到分接（每一级分接都这样，优先级沿链传下去）。
        走不到就看取料格自己。
        """
        belts: dict[Tile, Entity] = {}
        for e in self.built_entities() + planned:
            if e.name in BELTS or e.name in UNDERGROUNDS:
                belts[e.tile] = e
        best, cur, seen = src, src, {src}
        for _ in range(4 * int(GATE_REACH) + 8):
            e = belts.get(cur)
            if e is None:
                break
            nxt = add(cur, e.d)
            if e.name in UNDERGROUNDS and e.ug == "input":
                ug = self.data.undergrounds.get(e.name)
                reach = ug.max_distance if ug else 5
                for k in range(1, reach + 2):
                    t = add(cur, e.d, k)
                    o = belts.get(t)
                    if o is not None and o.name == e.name and o.ug == "output":
                        nxt = add(t, e.d)
                        break
                else:
                    break
            if nxt in seen or nxt not in belts:
                break
            seen.add(nxt)
            cur = nxt
            if belts[cur].name in BELTS and math.dist(cur, ins) <= GATE_REACH:
                best = cur
        return best

    def _powered_poles(self, anchors: list[Tile]) -> list[Tile]:
        out = [e.tile for e in self.built_entities() if e.name in self.data.poles] + list(anchors)
        out += self.c.bus_poles()
        return out

    def _chain_built(self, key: tuple[str, str], cache: dict[str, bool]) -> bool:
        """分接源头及其上游分接链的施工任务都已完工（带上真的有料在流）才能接。
        2026-11-27 实机第 5 局：新送料腿的煤从一条还卡在 376/691 的送料腿上分接，一块煤都没有，93 座石炉断燃料。"""
        seen: set[str] = set()
        cur: tuple[str, str] | None = key
        while cur is not None and cur[0] not in seen:
            rid, item = cur
            seen.add(rid)
            if rid not in cache:
                rec = self.recs.get(rid)
                ok = True
                if rec is not None and rec.job is not None:
                    try:
                        st = self.c.bridge.call("job_status", {"id": int(rec.job)}) or {}
                        ok = str(st.get("state") or "done") in ("done", "done_with_conflicts")
                    except Exception:  # noqa: BLE001 - 老任务被回收查不到：当作早已完工
                        ok = True
                cache[rid] = ok
            if not cache[rid]:
                return False
            rec = self.recs.get(rid)
            f = rec.feeds.get(item) if rec is not None else None
            cur = tuple(f.parent) if f is not None and f.parent else None  # type: ignore[assignment]
        return True

    def _plan_tap(self, item: str, need: float, goal: Tile, gdir: int, planned: list[Entity], taken: set[Tile],
                  belt: str, pole: str, inserter: str, anchors: list[Tile]) -> dict[str, Any] | None:
        """找一处已建煤带分接：返回 {path, extra(机械臂+电线杆), src, at, belts, poles}，接不了返回 None。"""
        cap = self.tap_cap(inserter)
        if need <= 0 or need > cap:
            return None
        sources: list[tuple[int, tuple[str, str], Tile]] = []
        built_cache: dict[str, bool] = {}
        for rid, rec in self.recs.items():
            f = rec.feeds.get(item)
            if f is None or not f.tappable or not self._chain_ok((rid, item), need):
                continue
            if not self._chain_built((rid, item), built_cache):
                continue
            for t in f.tiles:
                t = (int(t[0]), int(t[1]))
                sources.append((abs(t[0] - goal[0]) + abs(t[1] - goal[1]), (rid, item), t))
        if not sources:
            return None
        sources.sort()
        sources = sources[:TAP_SOURCES]
        # 新煤矿大概多远：分接点比它远太多就不接
        cl = self.clusters(item, goal)
        if cl:
            mine_d = min(math.dist(goal, (min(max(goal[0], c["box"][0]), c["box"][2]),
                                          min(max(goal[1], c["box"][1]), c["box"][3]))) for c in cl)
            limit = mine_d * TAP_DETOUR[0] + TAP_DETOUR[1]
            sources = [s for s in sources if s[0] <= limit]
            if not sources:
                return None
        xs = [t[0] for _, _, t in sources]
        ys = [t[1] for _, _, t in sources]
        wire = self.data.poles[pole].wire_distance
        pad = int(wire) * 3
        box = (min(xs) - pad, min(ys) - pad, max(xs) + pad + 1, max(ys) + pad + 1)
        g = self.c.scan_grid(*box)
        obs = self._obstacles(g, planned)
        occ = {t for e in obs for t in e.tiles()}
        inflow: set[Tile] = set()
        pickdrop: set[Tile] = set()
        for e in obs:
            if e.name in BELTS or (e.name in UNDERGROUNDS and e.ug == "output"):
                inflow.add(add(e.tile, e.d))
            elif e.name in SPLITTERS:
                inflow |= {add(t, e.d) for t in e.tiles()}
            elif e.name in self.data.inserters:
                pickdrop |= set(inserter_tiles(e, self.data))
        bad = g.blocked_tiles(self.c.s_margin()) | self._forbidden(box) | taken | occ
        x0, y0, x1, y1 = box
        inside = lambda t: x0 <= t[0] < x1 and y0 <= t[1] < y1     # noqa: E731
        sd = int(math.floor(self.data.poles[pole].supply_distance))
        powered = [p for p in self._powered_poles(anchors) if inside(p)]

        def covered(t: Tile) -> bool:
            return any(abs(t[0] - p[0]) <= sd and abs(t[1] - p[1]) <= sd for p in powered)

        cands: list[tuple[float, tuple[str, str], Tile, Tile, int, list[Tile]]] = []
        for dist, key, src in sources:
            for dd in (0, 4, 8, 12):
                ins = add(src, dd)
                drop = add(ins, dd)
                if not (inside(ins) and inside(drop)) or ins in bad or drop in bad:
                    continue
                if drop in inflow or drop in pickdrop or ins in pickdrop:
                    continue
                poles: list[Tile] = []
                if not covered(ins):
                    best: list[Tile] | None = None
                    for off in RING[:8]:
                        pt = (ins[0] + off[0], ins[1] + off[1])
                        if pt in bad or pt in (ins, drop) or not inside(pt) or pt in pickdrop:
                            continue
                        hops = self._pole_hops(pt, powered, bad | {ins, drop}, wire, box, limit=8000)
                        if hops is not None and (best is None or len(hops) + 1 < len(best)):
                            best = [pt] + hops
                    if best is None:
                        continue
                    poles = best
                score = abs(drop[0] - goal[0]) + abs(drop[1] - goal[1]) + 4 * len(poles)
                cands.append((score, key, src, ins, dd, poles))
            if len(cands) >= 40:
                break
        cands.sort(key=lambda c: c[0])
        for score, key, src, ins, dd, poles in cands[:4]:
            drop = add(ins, dd)
            avoid = taken | {ins} | set(poles)
            try:
                path = self.route(belt, drop, dd, goal, gdir, planned, avoid, wide=False)
            except SupplyError:
                continue
            gt = self._gate_tile(src, ins, planned)
            extra = [make(self.data, inserter, ins[0], ins[1], OPPOSITE[dd], role="tap",
                          gate=(gt[0], gt[1], item, GATE_MIN))]
            extra += [make(self.data, pole, t[0], t[1], role="power") for t in poles]
            return {"path": path, "extra": extra, "src": key, "at": list(src), "belts": len(path),
                    "poles": len(poles), "gate": list(gt)}
        return None

    # ---- 主流程 ----

    def supply(self, sid: str, items: list[str], target: Tile, d: int, rate: float, split: dict[str, float] | None,
               anchors: list[Tile], mode: str, belt: str, pole: str, drill: str = "electric-mining-drill",
               attempts: int = 3, inserter: str = "inserter", reserve: dict[str, float] | None = None,
               tappable: bool = True, share: bool = True, keep_free: set[Tile] | None = None) -> dict[str, Any]:
        """给一个输入口送料。target 是口外那一格（送料带最后一节放这里，朝 d 流进口）。
        keep_free：寻路要让开的格子（附近别的还没接料的进料口：口外一格和混合口两侧的侧插位）。

        燃料腿先试着从已建煤线分接（share）；新开的燃料矿按 自用 + reserve 配采矿机，留给后面的口分接。
        tappable=False（电站）：这条线不给别人分接。
        """
        if sid in self.recs:
            return {"ok": True, "id": sid, "skipped": "已建过"}
        raw = self.data.raw_resources()
        bad_items = [i for i in items if i not in raw]
        if bad_items or not items or len(items) > 2:
            raise SupplyError(f"只能从矿区直送原矿/煤，{items} 不行")
        split = split or {}
        legs: list[tuple[str, Tile, int, float]] = []
        planned_base: list[Entity] = []
        if len(items) == 1:
            legs.append((items[0], target, d, split.get(items[0], rate)))
        else:
            # 混合口：口外一格放朝口的直带，两侧各侧插一种料（矿在左、煤/第二种在右）
            ore = next((i for i in items if i not in FUEL_ITEMS), items[0])
            other = next(i for i in items if i != ore)
            planned_base.append(make(self.data, belt, target[0], target[1], d, role="merge"))
            legs.append((ore, add(target, left_of(d)), right_of(d), split.get(ore, rate)))
            legs.append((other, add(target, right_of(d)), left_of(d), split.get(other, rate * 0.1)))
        # 先接的口的送料带不能从后接的口的侧插位上过（实机 2026-11-28 三次“终点不能放传送带”：
        # in_a 的带子压了紧挨着的 in_b 的侧插格）
        avoid: set[Tile] = set(keep_free or ()) - {target} - {g for _, g, _, _ in legs}
        last_err = ""
        for attempt in range(attempts):
            planned = list(planned_base)
            mines: list[dict[str, Any]] = []
            power_poles: list[Entity] = []
            leg_paths: list[tuple[Layout, list[Entity]]] = []
            leg_mines: list[tuple[str, Layout]] = []
            leg_goals = {g for _, g, _, _ in legs}
            feeds: dict[str, Feed] = {}
            short: dict[str, float] = {}          # 矿场放不下要的台数时还差的产量（/s）
            taps: list[tuple[tuple[str, str], float]] = []
            tap_poles: list[Entity] = []      # 分接机械臂的杆子（已在 planned 里，也能当锚点）
            try:
                for item, goal, gdir, r in legs:
                    taken = {t for e in planned for t in e.tiles()} | avoid | (leg_goals - {goal})
                    tap = None
                    if share and item in FUEL_ITEMS:
                        tap = self._plan_tap(item, r, goal, gdir, planned, taken, belt, pole, inserter, anchors)
                    if tap is not None:
                        planned += tap["path"] + tap["extra"]
                        tap_poles += [e for e in tap["extra"] if e.role == "power"]
                        feeds[item] = Feed(tiles=self._feed_tiles(tap["path"]), cap=self.tap_cap(inserter), load=r,
                                           parent=tap["src"], tappable=tappable)
                        taps.append((tap["src"], r))
                        mines.append({"item": item, "tap": tap["src"][0], "at": tap["at"], "belts": tap["belts"],
                                      "poles": tap["poles"], "gate": tap["gate"]})
                        continue
                    extra_r = (reserve or {}).get(item, 0.0) if item in FUEL_ITEMS and tappable else 0.0
                    use_drill = self._drill_for(item, drill)
                    n = self._drills_for(item, r + extra_r, use_drill)
                    spec = MineSpec(resource=item, drills=n, drill=use_drill, belt=belt, pole=pole)
                    tried: set[Tile] = set()
                    for site in range(MINE_SITES):
                        mine = self._fit_mine(spec, goal, taken | tried)
                        port = next(p for p in mine.ports if p.kind == "out")
                        fport = next((p for p in mine.ports if p.kind == "in" and p.external), None)
                        here = planned + mine.entities
                        f_keep = {fport.outside(), add(fport.outside(), OPPOSITE[fport.d])} if fport else set()
                        taken2 = {t for e in here for t in e.tiles()} | avoid | (leg_goals - {goal}) | f_keep
                        try:
                            path, _, power_path = self._mine_leg(belt, port.outside(), port.d, goal, gdir, here,
                                                                 taken2, f"{sid}:{item}")
                            break
                        except SupplyError as ex:
                            # 这处矿场的带子出不去：换下一处。路线不连通（隔着湖、被围住）时同一片矿的旁边多半一样，
                            # 把周围 TRIED_PAD 格整片封掉，下一处去别的矿区（2.1.24 实机：西边铁矿隔着大湖，三次都挑在
                            # 同一片矿上；东边沿湖岸其实走得通）
                            if site == MINE_SITES - 1:
                                raise
                            tried |= {t for e in mine.entities for t in e.tiles()} | {port.outside()}
                            if "不连通" in str(ex):
                                ox, oy = port.outside()
                                tried |= {(x, y) for x in range(ox - TRIED_PAD, ox + TRIED_PAD + 1)
                                          for y in range(oy - TRIED_PAD, oy + TRIED_PAD + 1)}
                    planned += mine.entities
                    planned += path
                    if int(mine.info["drills"]) < n:
                        # 一处放不下：先建放得下的台数，差额建成后另开矿场并进这条腿
                        short[item] = r + extra_r - float(mine.info["rate"])
                        n = int(mine.info["drills"])
                    leg_paths.append((mine, power_path))
                    feeds[item] = Feed(tiles=self._feed_tiles([e for e in mine.entities if e.role == "mine"] + path),
                                       cap=float(mine.info["rate"]), load=r, tappable=tappable)
                    leg_mines.append((item, mine))
                    rec_m: dict[str, Any] = {"item": item, "drills": n, "at": list(port.outside()),
                                             "rate": round(mine.info["rate"], 3),
                                             "belts": sum(1 for e in path if e.name in BELTS or e.name in UNDERGROUNDS),
                                             "nest": mine.info.get("nest_dist")}
                    if fport is not None:
                        rec_m["fluid_port"] = {"port": fport.name, "items": list(fport.items),
                                               "at": list(fport.outside()), "d": fport.d,
                                               "rate": round(fport.rate, 3)}
                        avoid |= f_keep
                    mines.append(rec_m)
                taken = {t for e in planned for t in e.tiles()} | avoid
                for k, (mine, path) in enumerate(leg_paths):
                    mpoles = [e.tile for e in mine.entities if e.name in self.data.poles]
                    # 已建的送料线杆子也已接入电网，离口不远的也算锚点
                    built = [e.tile for r in self.recs.values() for e in r.entities
                             if e.name in self.data.poles and math.dist(e.tile, target) <= 48]
                    near = anchors + built + [e.tile for e in power_poles + tap_poles]
                    if k > 0:
                        # 第二条腿可以先接到第一条腿的矿场杆子上
                        near += [e.tile for m, _ in leg_paths[:k] for e in m.entities if e.name in self.data.poles]
                    ps = self.poles_along(path, mpoles, near, pole, taken)
                    power_poles += ps
                    taken |= {e.tile for e in ps}
                planned += power_poles
            except SupplyError as ex:
                return {"ok": False, "id": sid, "reason": str(ex), "attempt": attempt + 1}
            specs = self.c.to_specs(planned)
            pre = self.c.bridge.call("check_placement", {"entities": specs, "mode": mode,
                                                        "surface": self.c.surface}) or {}
            conflicts = lua_list(pre.get("conflicts"))
            if not conflicts and int((pre.get("preflight") or {}).get("conflict", 0)) == 0:
                sub = self.c.bridge.call("build", {"entities": specs, "mode": mode,
                                                   "label": f"supply:{sid}", "atomic": True,
                                                   "surface": self.c.surface}) or {}
                if not sub.get("accepted"):
                    return {"ok": False, "id": sid, "reason": f"游戏拒绝施工：{sub.get('reason')}"}
                cap = host_capability(self.c, mode)
                if not cap.requires_walkable_corridor and sub.get("job") is not None:
                    self.c.wait_job(int(sub["job"]))
                for it, mn in leg_mines:
                    self.note_nest(it, mn)
                self.recs[sid] = SupplyRec(id=sid, items=items, target=target, d=d, entities=planned,
                                           job=sub.get("job"), mines=mines, feeds=feeds)
                for key, r in taps:
                    self._add_load(key, r)
                # 施工任务已下发就立即落盘：等计划跑完才存的话，中途进程被杀（重启 agent）记录就丢了，
                # 下次会把已经有送料的口当成没送料、重复建一遍（2026-11-27 实机第 5 局 supply_ports 重复补 s9/s10）
                self.save()
                cor_ents = [e for e in planned if e.name in BELTS or e.name in UNDERGROUNDS]
                self.c.commit_logistics_artifacts(
                    description=f"mining_supply:{sid}",
                    corridor_id=f"cor:belt:{sid}",
                    corridor_kind="belt_trunk",
                    corridor_entities=cor_ents,
                    port_kind="belt",
                    port_resources=items,
                    port_target=target,
                    connector_id=f"cor:belt:{sid}",
                    built_entities=planned,
                    module_id=sid,
                    district_data_updates={
                        self._store_key(): {k: v.model_dump(mode="json") for k, v in self.recs.items()}
                    },
                )
                kw = sum((BIG_DRILL_KW if m_e.name == BIG_DRILL else DRILL_KW.get(m_e.name, 0.0)) for m_e in planned)
                fluid_ports = [m["fluid_port"] for m in mines if isinstance(m.get("fluid_port"), dict)]
                out = {"ok": True, "id": sid, "job": sub.get("job"), "entities": len(planned), "mines": mines,
                       "poles": len(power_poles) + len(tap_poles), "power_kw": kw, "missing": sub.get("missing") or None}
                for item, need in short.items():
                    out.update(self._make_up(sid, item, need, anchors, mode, belt, pole, drill, mines, fluid_ports))
                if fluid_ports:
                    out["fluid_ports"] = fluid_ports
                return out
            for cf in conflicts:
                if "x" in cf and "y" in cf:
                    cx, cy = math.floor(float(cf["x"])), math.floor(float(cf["y"]))
                    avoid |= {(cx + dx, cy + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)}
            last_err = f"冲突 {len(conflicts)} 处，例 {[(c.get('what') or c.get('name'), c.get('x'), c.get('y'), c.get('reason')) for c in conflicts[:3]]}"
        return {"ok": False, "id": sid, "reason": f"连续 {attempts} 次预检都有冲突：{last_err}"}

    def _make_up(self, sid: str, item: str, need: float, anchors: list[Tile], mode: str, belt: str, pole: str,
                 drill: str, mines: list[dict[str, Any]],
                 fluid_ports: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """主矿场放不下要的台数：差额就近另开矿场并进同一条送料腿（和挖空补矿同一套），最多 SPLIT_EXTRA 处。
        补不齐只告警，送料线照样能用（少挖一些）。"""
        warns: list[str] = []
        for _ in range(SPLIT_EXTRA):
            if need <= 1e-6:
                break
            r = self.extend(sid, item, anchors, mode, belt, pole, drill, rate=need, add=True)
            if not r.get("ok"):
                warns.append(f"{item} 主矿场放不下全部采矿机，补开矿场失败（还差 {need:.2f}/s）：{r.get('reason')}")
                break
            need -= float(r["rate"])
            mrec: dict[str, Any] = {"item": item, "drills": r["drills"], "rate": r["rate"], "joins": r["joins"],
                                    "extends": True}
            if isinstance(r.get("fluid_port"), dict):
                mrec["fluid_port"] = r["fluid_port"]
                if fluid_ports is not None:
                    fluid_ports.append(r["fluid_port"])
            mines.append(mrec)
        else:
            if need > 1e-6:
                warns.append(f"{item} 开了 {SPLIT_EXTRA} 处补充矿场还差 {need:.2f}/s")
        return {"warnings": warns} if warns else {}

    # ---- 矿挖空了 ----

    def _legs(self, rec: SupplyRec) -> list[tuple[str, list[Entity]]]:
        """这条送料线的每处矿场：(物品, 采矿机)。采矿机在 entities 里按建的先后排，mines 里带 drills 的条目同序。"""
        drills = [e for e in rec.entities if e.role == "drill"]
        out: list[tuple[str, list[Entity]]] = []
        k = 0
        for m in rec.mines:
            n = int(m.get("drills") or 0)
            if n <= 0:
                continue
            out.append((str(m["item"]), drills[k:k + n]))
            k += n
        return out

    def ore_left(self, drills: list[Entity], item: str) -> int:
        """这几台采矿机采矿范围里还剩多少格 item 矿（格数，不是储量）。"""
        area = {t for e in drills for t in self._mining_area(e)}
        if not area:
            return 0
        xs, ys = [t[0] for t in area], [t[1] for t in area]
        rows = self._resource_rows((min(xs), min(ys), max(xs) + 1, max(ys) + 1), item)
        return sum(1 for t in area if rows.get(t) == "O")

    def ore_amount(self, drills: list[Entity], item: str) -> int:
        """这几台采矿机采矿范围里 item 矿的储量（各格 amount 之和，重叠的格只算一次）。"""
        area = {t for e in drills for t in self._mining_area(e)}
        if not area:
            return 0
        xs, ys = [t[0] for t in area], [t[1] for t in area]
        r = self.c.bridge.call("resource_entities", {"area": [[min(xs), min(ys)], [max(xs) + 1, max(ys) + 1]],
                                                      "name": item, "limit": 2000, "surface": self.c.surface}) or {}
        seen: set[Tile] = set()
        total = 0
        for e in lua_list(r.get("entities")):
            t = (math.floor(float(e["x"])), math.floor(float(e["y"])))
            if t in area and t not in seen:
                seen.add(t)
                total += int(e.get("amount") or 0)
        return total

    def running_low(self) -> list[dict[str, Any]]:
        """自己开矿的送料线（不是分接来的）：各处矿场剩下的储量按当前负荷不够挖 LOW_LIFE_H 小时、但还没挖空。
        分接链的根挖空时，下游所有分接口都断，所以要提前补。"""
        out: list[dict[str, Any]] = []
        for sid, rec in self.recs.items():
            if rec.fluid is not None:
                continue
            per: dict[str, int] = {}
            for item, drills in self._legs(rec):
                per[item] = per.get(item, 0) + self.ore_amount(drills, item)
            for item, left in per.items():
                feed = rec.feeds.get(item)
                if feed is None or feed.parent is not None or left <= 0:
                    continue
                use = min(feed.load, feed.cap) if feed.cap > 0 else feed.load
                if use <= 0:
                    continue
                hours = left / use / 3600
                if hours < LOW_LIFE_H:
                    out.append({"id": sid, "item": item, "left": left, "rate": round(use, 4), "hours": round(hours, 2)})
        return out

    def depleted(self) -> list[dict[str, Any]]:
        """每条送料线、每种矿：原矿场和后来并进来的矿场采矿范围里都没有这种矿了，就算挖空。"""
        out: list[dict[str, Any]] = []
        for sid, rec in self.recs.items():
            if rec.fluid is not None:
                continue
            per: dict[str, list[int]] = {}
            for item, drills in self._legs(rec):
                per.setdefault(item, []).append(self.ore_left(drills, item))
            for item, left in per.items():
                feed = rec.feeds.get(item)
                if feed is not None and feed.parent is None and not any(left):
                    out.append({"id": sid, "item": item, "legs": len(left), "rate": round(feed.load, 4)})
        return out

    def _join_goals(self, rec: SupplyRec, item: str) -> list[tuple[Tile, int]]:
        """新矿场的带子能并进旧送料腿的位置：(新带最后一节的格子, 它的朝向)。
        直带的两侧侧插（直带后面一节同向，侧插不会把它掰成弯道），或者矿场集料带最前面那节的正后方。"""
        feed = rec.feeds[item]
        own = set(feed.tiles)
        belts = {e.tile: e for e in rec.entities if e.name in BELTS}
        taken = {t for e in self.built_entities() for t in e.tiles()}
        out: list[tuple[Tile, int]] = []
        for t in feed.tiles:
            e = belts.get(t)
            if e is None:
                continue
            back = add(t, OPPOSITE[e.d])
            b = belts.get(back)
            if b is not None and back in own and b.d == e.d:
                for side in (left_of(e.d), right_of(e.d)):
                    n = add(t, side)
                    if n not in taken:
                        out.append((n, OPPOSITE[side]))
            elif b is None and back not in taken:
                out.append((back, e.d))
        return out

    def extend(self, sid: str, item: str, anchors: list[Tile], mode: str, belt: str, pole: str,
               drill: str = "electric-mining-drill", rate: float | None = None, attempts: int = 3,
               goal_tries: int = 4, add: bool = False) -> dict[str, Any]:
        """sid 这条送料线的 item 矿挖空了：就近新开一处同种矿，送料带并进原来那条送料腿（侧插或接在集料带后面）。
        旧采矿机、旧带子、旧杆子都不拆，口和下游一点不动；新实体记进同一条记录。
        add=True：旧矿场没挖空（主矿场放不下全部采矿机时补差额），送料腿产能加上新矿场的。
        一处放不下要的台数就放能放下的最多台数（返回的 rate 是实际值）。"""
        rec = self.recs.get(sid)
        feed = rec.feeds.get(item) if rec else None
        if rec is None or feed is None:
            raise SupplyError(f"{sid} 没有 {item} 送料腿")
        if feed.parent is not None:
            raise SupplyError(f"{sid} 的 {item} 是从别的线分接来的，要修上游那条")
        need = float(rate if rate is not None else feed.load)
        use_drill = self._drill_for(item, drill)
        n = self._drills_for(item, need, use_drill)
        spec = MineSpec(resource=item, drills=n, drill=use_drill, belt=belt, pole=pole)
        goals = self._join_goals(rec, item)
        if goals:
            gx, gy = [g[0][0] for g in goals], [g[0][1] for g in goals]
            fb = self._forbidden((min(gx), min(gy), max(gx) + 1, max(gy) + 1))
            goals = [g for g in goals if g[0] not in fb]
        if not goals:
            raise SupplyError(f"{sid} 的 {item} 送料腿旁边没有空格可以并进去")
        goal_tiles = {g for g, _ in goals}
        avoid: set[Tile] = set()
        last_err = ""
        for attempt in range(attempts):
            tried: set[Tile] = set()
            chosen = None
            errs: list[str] = []
            try:
                own = {t for e in self.built_entities() for t in e.tiles()}
                for site in range(MINE_SITES):
                    mine = self._fit_mine(spec, rec.target, avoid | tried | own)
                    port = next(p for p in mine.ports if p.kind == "out")
                    fport = next((p for p in mine.ports if p.kind == "in" and p.external), None)
                    f_keep = ({fport.outside(), (2 * fport.outside()[0] - fport.x, 2 * fport.outside()[1] - fport.y)}
                              if fport else set())
                    st = port.outside()
                    near = sorted([g for g in goals if g[0] not in avoid], key=lambda g: abs(g[0][0] - st[0]) + abs(g[0][1] - st[1]))[:goal_tries]
                    mt = {t for e in mine.entities for t in e.tiles()}
                    for goal, gdir in near:
                        try:
                            leg = self._mine_leg(belt, st, port.d, goal, gdir, mine.entities,
                                                 mt | avoid | f_keep | (goal_tiles - {goal}), f"{sid}:{item}+")
                            chosen = (mine, goal, leg, fport, f_keep)
                            break
                        except SupplyError as ex:
                            errs.append(str(ex)[:120])
                    if chosen is not None:
                        break
                    tried |= mt | {st}
                if chosen is None:
                    raise SupplyError(f"{MINE_SITES} 处新矿场都接不回旧送料腿：{'；'.join(errs[:3])}")
                mine, goal, (path, _, power_path), fport, f_keep = chosen
                planned = mine.entities + path
                taken = {t for e in planned for t in e.tiles()} | avoid | f_keep
                mpoles = [e.tile for e in mine.entities if e.name in self.data.poles]
                built = [e.tile for r in self.recs.values() for e in r.entities
                         if e.name in self.data.poles and (math.dist(e.tile, goal) <= 48 or math.dist(e.tile, st) <= 48)]
                poles = self.poles_along(power_path, mpoles, anchors + built, pole, taken)
                planned += poles
            except SupplyError as ex:
                return {"ok": False, "id": sid, "item": item, "reason": str(ex), "attempt": attempt + 1}
            specs = self.c.to_specs(planned)
            pre = self.c.bridge.call("check_placement", {"entities": specs, "mode": mode,
                                                        "surface": self.c.surface}) or {}
            conflicts = lua_list(pre.get("conflicts"))
            if not conflicts and int((pre.get("preflight") or {}).get("conflict", 0)) == 0:
                sub = self.c.bridge.call("build", {"entities": specs, "mode": mode,
                                                   "label": f"resupply:{sid}:{item}", "atomic": True,
                                                   "surface": self.c.surface}) or {}
                if not sub.get("accepted"):
                    return {"ok": False, "id": sid, "item": item, "reason": f"游戏拒绝施工：{sub.get('reason')}"}
                rec.entities += planned
                rate_new = round(float(mine.info["rate"]), 3)
                n = int(mine.info["drills"])
                self.note_nest(item, mine)
                rec_m: dict[str, Any] = {"item": item, "drills": n, "at": list(st), "rate": rate_new, "joins": list(goal),
                                         "belts": sum(1 for e in path if e.name in BELTS or e.name in UNDERGROUNDS),
                                         "extends": True, "nest": mine.info.get("nest_dist")}
                if fport is not None:
                    rec_m["fluid_port"] = {"port": fport.name, "items": list(fport.items),
                                           "at": list(fport.outside()), "d": fport.d, "rate": round(fport.rate, 3)}
                rec.mines.append(rec_m)
                feed.cap = feed.cap + float(mine.info["rate"]) if add else float(mine.info["rate"])
                feed.tiles += self._feed_tiles([e for e in mine.entities if e.role == "mine"] + path)
                cor_ents = [e for e in planned if e.name in BELTS or e.name in UNDERGROUNDS]
                self.c.commit_logistics_artifacts(
                    description=f"mining_extend:{sid}:{item}",
                    corridor_id=f"cor:belt:{sid}:ext:{len(rec.mines)}",
                    corridor_kind="belt_trunk",
                    corridor_entities=cor_ents,
                    built_entities=planned,
                    module_id=sid,
                    district_data_updates={
                        self._store_key(): {k: v.model_dump(mode="json") for k, v in self.recs.items()}
                    },
                )
                return {"ok": True, "id": sid, "item": item, "job": sub.get("job"), "drills": n, "rate": rate_new,
                        "joins": list(goal), "entities": len(planned), "poles": len(poles),
                        "missing": sub.get("missing") or None,
                        **({"fluid_port": rec_m["fluid_port"]} if "fluid_port" in rec_m else {})}
            for cf in conflicts:
                if "x" in cf and "y" in cf:
                    cx, cy = math.floor(float(cf["x"])), math.floor(float(cf["y"]))
                    avoid |= {(cx + dx, cy + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)}
            last_err = f"冲突 {len(conflicts)} 处，例 {[(c.get('what') or c.get('name'), c.get('x'), c.get('y'), c.get('reason')) for c in conflicts[:3]]}"
        return {"ok": False, "id": sid, "item": item, "reason": f"连续 {attempts} 次预检都有冲突：{last_err}"}

    def connect_unconnected_ports(
        self,
        *,
        district_id: str | None = None,
        resource: str | None = None,
        mode: str | None = None,
        belt: str | None = None,
        pole: str | None = None,
        drill: str = "electric-mining-drill",
    ) -> dict[str, Any]:
        """直接读取 L3 SpatialRegistry 未接通固体 ExternalPort 并用采矿送料连通，自动落盘 CorridorLease 与 connect_ports。"""
        did = district_id or self.c.active_district_id
        if did != self.c.active_district_id:
            scoped = Supplier(self.c.with_district(did))
            return scoped.connect_unconnected_ports(
                district_id=did,
                resource=resource,
                mode=mode,
                belt=belt,
                pole=pole,
                drill=drill,
            )
        cap = host_capability(self.c, mode)
        eff_mode = cap.build_mode
        ports = self.c.get_unconnected_ports(district_id=did, kind="belt", flow="in", resource=resource)
        raw = self.data.raw_resources()
        dir_lookup = {"N": N, "E": E, "S": S, "W": W}
        st = self.c.bus_state(did)
        use_belt = belt or (st.belt_now if st is not None else self.c.tech.best("belt", self.data))
        use_pole = pole or self.c.tech.best("pole", self.data)
        anchors = self.c.bus_poles(did)
        connected: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for port in ports:
            items = [str(it) for it in (port.metadata.get("items") or [port.resource])]
            if not items or any(it not in raw for it in items):
                skipped.append({"port_id": port.port_id, "reason": f"非原矿端口：{items}"})
                continue
            sid = f"port:{port.port_id}"
            res = self.supply(
                sid,
                items,
                port.tile,
                dir_lookup.get(port.direction, N),
                float(port.rate or 15.0),
                None,
                anchors,
                eff_mode,
                use_belt,
                use_pole,
                drill=drill,
            )
            connected.append({"port_id": port.port_id, **res})
        return {
            "ok": all(r.get("ok") for r in connected),
            "district_id": did,
            "connected": connected,
            "skipped": skipped,
        }

MiningLogistics = Supplier
