"""主总线管理：车道分配、南侧槽位、取料口/汇入口、走廊自动布线、供电主干、持久化与增量差异。

总线从原点 (x0, B) 向东延伸，B 是总线南沿所在行（几何细节见 templates/bus_tap.py）。
产线只放在南侧：第 i 个槽位的左上角是 (slot_x, B + corridor)，相邻槽位之间留 slot_gap 格走廊；北侧不放东西。

状态（BusState）只记录“意图”：车道、取料口、汇入口、各产线与走廊路线的实体、电线杆、总线末端。
完整布局每次都从状态确定性地重新生成；加一个产线时比较前后两份布局，得到需要新增和拆除的实体
（拆除只会发生在 AI 自己铺的总线传送带上，比如内侧车道为新取料口开窗口时，地面传送带换成地下带）。
状态存进 base_state.json，服务端重启后可以原样恢复。
"""

from __future__ import annotations

import json
import math

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData, bundled
from server.geometry.routers.belt_router import RouteError, RouteResult, route_with_retry
from server.geometry.templates.base import (BELTS, UNDERGROUNDS, E, Entity, Issue, Layout, N, Port, PowerReport, S, Tile,
                                   add, check_power, make, simulate_flow, underground_pairs)
from server.geometry.templates.fluids import FLUID_ENTITIES, check_fluids
from server.geometry.templates.meter import meter_rate, place_meter, place_quota
from server.geometry.templates.bus_tap import (CROSS_STUB_GROUPS, GROUP, GROUP_PITCH, STUB, BusGeom, BusGeometryError, Structure,
                                      cross_entities, feed_structure, lane_entities, pipe_cross_entities, tap_structure)

SEARCH_SPAN = 16          # 取料口/汇入口在端口左右多少列内找位置


class BusError(RuntimeError):
    """总线放不下这个产线（没有可行的取料口/汇入口/路线，或最终校验不通过）。"""


class Lane(BaseModel):
    index: int
    item: str
    fc: int                       # 车道起始列
    from_west: bool = False       # 外部从总线西端送料（init 时声明的车道）
    supply: float = 0.0           # 已知供给速率（物品/秒）
    demand: float = 0.0           # 已接的取料口需求速率
    # 专用车道（自给块）：只接产出它的产线和它唯一的消费者，铺到消费者的取料口为止，不给别的产线取料。
    # 车道短、末端堵住，消费者不要时生产方自然停（有回压）。None 是公用车道，铺到总线尽头
    key: str | None = None
    # 计划的最终产物车道：一直铺到总线尽头（下游是研究中心/玩家，不截短）
    to_end: bool = False
    # 定额车道：汇入的产线按件数放行（templates/meter.py place_quota），只给按件数要货的补给站用，
    # 按产率规划的产线不从这里拿（放够定额就不再有货）
    quota: bool = False


class TapRec(BaseModel):
    lane: int
    x: int
    module: str
    port: str
    rate: float = 0.0


class FeedRec(BaseModel):
    lane: int
    c: int
    module: str
    port: str
    rate: float = 0.0


class ModuleRec(BaseModel):
    id: str
    name: str
    kind: str = ""
    x: int
    y: int
    width: int
    height: int
    entities: list[Entity]
    ports: list[Port]
    external: list[str] = Field(default_factory=list)   # 没接到总线、需要外部供料/取料的端口名
    warnings: list[str] = Field(default_factory=list)
    info: dict[str, object] = Field(default_factory=dict)


class RouteRec(BaseModel):
    module: str
    port: str
    entities: list[Entity]


class CrossRec(BaseModel):
    """送料带或管道从北向南钻过总线的穿越口（实体由采矿/流体送料施工，这里登记好让总线以后避开）。"""

    id: str
    col: int
    groups: int                   # 建穿越口时的车道组数；以后新加的组在第 col 列开窗口
    entities: list[Entity]
    top: Tile                     # 北侧送料带/管道接入格
    exit: Tile                    # 南侧送料带/管道接出格
    anchor: Tile                  # 北端电线杆，北侧送料带/管线的杆子接到它上面
    fluid: str | None = None      # None 为传送带穿越口；非空为对应流体管线穿越口


class BusState(BaseModel):
    version: int = 1
    x0: int
    B: int
    corridor: int = 6
    slot_gap: int = 4
    belt: str = "transport-belt"
    pole: str = "small-electric-pole"
    end_x: int
    lanes: list[Lane] = Field(default_factory=list)
    taps: list[TapRec] = Field(default_factory=list)
    feeds: list[FeedRec] = Field(default_factory=list)
    modules: list[ModuleRec] = Field(default_factory=list)
    # 不占总线槽位的模块（炼油块：只有流体口，没有传送带接口），建在总线外的空地上，电线杆串接回总线电网
    detached: list[ModuleRec] = Field(default_factory=list)
    routes: list[RouteRec] = Field(default_factory=list)
    poles: list[Entity] = Field(default_factory=list)
    crossings: list[CrossRec] = Field(default_factory=list)
    # 地图上不能建的列区间 [a, b)（水、悬崖、玩家建筑等），槽位会跳过
    reserved: list[tuple[int, int]] = Field(default_factory=list)
    # 地下穿越段：所有车道在 [a, b] 列钻地下带（a-1 入地、b+1 出地），跨过车道行和走廊上的窄水面、悬崖带；
    # 这几列不放取料口、汇入口和走廊电线杆，槽位也让开（commander.place_module 遇到车道行的地形冲突时加）
    gaps: list[tuple[int, int]] = Field(default_factory=list)
    # 在位升级换名表：意图里的名字 → 游戏里现在的名字（生成布局时统一换，几何仍按 belt 算；见 upgrade.py）
    tier_map: dict[str, str] = Field(default_factory=dict)
    # 公用车道也铺到最东的取料口/汇入口为止（回压：消费者都满了上游就停，不往总线尽头灌缓冲；以后有新的取料口
    # 在东边再往东延）。计划的最终产物车道（to_end）仍铺到总线末端。老存档没有这个字段，车道照旧铺到尽头
    trim_shared: bool = False
    # 计划最终产物（to_end）的出口装限速器，按计划产率放行（templates/meter.py）。老存档读进来也是 True：
    # 只影响以后新加的产线，已建产线要用 add_meters 补装
    meter_out: bool = True
    # 穿越口北端默认预留的额外车道组数（默认 +3 组 = 12 条车道 = 18 格北向净空，防止后续加车道撞上北侧送料带）
    cross_stub_groups: int = CROSS_STUB_GROUPS

    @property
    def belt_now(self) -> str:
        """游戏里现在铺的带级（升级后比几何用的 belt 高）。"""
        return self.tier_map.get(self.belt, self.belt)

    @property
    def geom(self) -> BusGeom:
        return BusGeom(x0=self.x0, B=self.B, corridor=self.corridor, belt=self.belt)

    def lane_of(self, item: str) -> Lane | None:
        """item 的第一条公用车道。"""
        return next((ln for ln in self.lanes if ln.item == item and not ln.key), None)

    def lanes_of(self, item: str, key: str | None = None) -> list[Lane]:
        """item 的公用车道；给了 key 时是这个键的专用车道。"""
        return [ln for ln in self.lanes if ln.item == item and ln.key == key]

    def lane_by_ref(self, ref: dict[str, object] | None, item: str) -> Lane | None:
        """规划器记的车道引用：{"lane": 编号} 或 {"module": 开出这条车道的产线编号}。"""
        if not ref:
            return None
        if "lane" in ref:
            return next((ln for ln in self.lanes if ln.index == ref["lane"] and ln.item == item and not ln.key), None)
        mid = ref.get("module")
        for ln in self.lanes:
            if ln.item == item and not ln.key and any(f.lane == ln.index and f.module == mid and f.c == ln.fc
                                                      for f in self.feeds):
                return ln
        return None

    def trimmed(self, ln: Lane) -> bool:
        """这条车道铺到最东的取料口/汇入口为止（专用车道；trim_shared 时除最终产物以外的公用车道）。"""
        return bool(ln.key) or (self.trim_shared and not ln.to_end)

    def key_end(self, ln: Lane) -> int:
        """截短的车道最东头的取料口/汇入口列（不含为别的结构让出的窗口）；铺到尽头的车道返回总线末端。"""
        if not self.trimmed(ln):
            return self.end_x
        return max([ln.fc] + [t.x for t in self.taps if t.lane == ln.index]
                   + [f.c for f in self.feeds if f.lane == ln.index])

    def merged(self, ln: Lane) -> float:
        """侧挤进这条车道的量（车道起点之后的汇入口）：侧挤只进南侧，起点的汇入口和西端来料两侧都有。"""
        return sum(f.rate for f in self.feeds if f.lane == ln.index and f.c != ln.fc)

    def south_load(self, ln: Lane) -> float:
        """南侧（侧挤那一侧）的负载估计：起点来料按两侧各半算，加上所有侧挤进来的。"""
        m = self.merged(ln)
        return max(0.0, ln.supply - m) / 2 + m

    def module(self, mid: str) -> ModuleRec:
        for m in self.modules + self.detached:
            if m.id == mid:
                return m
        raise KeyError(mid)


class BusReport(BaseModel):
    collisions: list[tuple[Tile, str, str]] = Field(default_factory=list)
    issues: list[Issue] = Field(default_factory=list)
    power: PowerReport = Field(default_factory=PowerReport)
    lane_items: dict[str, list[str]] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.collisions and not self.issues and self.power.ok


class Diff(BaseModel):
    add: list[Entity] = Field(default_factory=list)
    remove: list[Entity] = Field(default_factory=list)


class AddResult(BaseModel):
    module: ModuleRec
    diff: Diff
    report: BusReport
    taps: list[TapRec]
    feeds: list[FeedRec]
    new_lanes: list[Lane]
    warnings: list[str]


def _key(e: Entity) -> tuple[object, ...]:
    return (e.name, e.x, e.y, e.d, e.ug, e.recipe, e.in_prio, e.out_prio, e.filter)


def layout_diff(before: Layout, after: Layout) -> Diff:
    old = {_key(e): e for e in before.entities}
    new = {_key(e): e for e in after.entities}
    return Diff(add=[e for k, e in new.items() if k not in old], remove=[e for k, e in old.items() if k not in new])


def fix_module_gates(st: BusState) -> list[tuple[str, Tile]]:
    """老存档迁移：Entity.moved 以前不平移电路条件读的那一格，模块里的条件格还是模块内坐标。
    条件格没落在本模块的储罐/传送带上、加上模块左上角后落上了的，就平移过去。返回改了的（模块, 实体格）。"""
    fixed: list[tuple[str, Tile]] = []
    for m in st.modules + st.detached:
        src = {t for e in m.entities if e.name == "storage-tank" or e.name in BELTS for t in e.tiles()}
        for i, e in enumerate(m.entities):
            if e.gate is None:
                continue
            gx, gy, item, n = e.gate
            if (gx, gy) not in src and (gx + m.x, gy + m.y) in src:
                m.entities[i] = e.model_copy(update={"gate": (gx + m.x, gy + m.y, item, n)})
                fixed.append((m.id, e.tile))
    return fixed


def normalize(lay: Layout) -> Layout:
    """把布局平移到左上角 (0, 0)（端口也算进包围盒）。"""
    x0, y0, _, _ = lay.bbox()
    for p in lay.ports:
        x0, y0 = min(x0, p.x), min(y0, p.y)
    return lay.moved(-x0, -y0) if (x0, y0) != (0, 0) else lay


class BusManager:
    def __init__(self, state: BusState, data: GameData | None = None) -> None:
        self.state = state
        self.data = data or bundled()

    # ---- 创建与持久化 ----

    @classmethod
    def create(cls, x0: int, B: int, items: list[str] | None = None, belt: str = "transport-belt",
               corridor: int = 6, slot_gap: int = 4, pole: str = "small-electric-pole",
               supply: dict[str, float] | None = None, data: GameData | None = None,
               trim_shared: bool = False) -> BusManager:
        """初始化主总线。items 是从总线西端外部送进来的车道（例如别处的铜板），可以为空。
        trim_shared：公用车道铺到最东的取料口为止（指挥官新建总线时打开）。"""
        if corridor < 4:
            raise ValueError("走廊至少 4 行（3 行可布线）")
        st = BusState(x0=x0, B=B, corridor=corridor, slot_gap=slot_gap, belt=belt, pole=pole, end_x=x0 + 1,
                      trim_shared=trim_shared)
        for i, it in enumerate(items or []):
            st.lanes.append(Lane(index=i, item=it, fc=x0, from_west=True, supply=(supply or {}).get(it, 0.0)))
        return cls(st, data)

    @classmethod
    def from_json(cls, raw: str, data: GameData | None = None) -> BusManager:
        """L4 纯内存反序列化（严禁磁盘 I/O；持久化由 L3 WorldStore 统一负责）。"""
        st = BusState.model_validate_json(raw)
        fix_module_gates(st)
        return cls(st, data)

    def to_json(self) -> str:
        """L4 纯内存序列化（严禁磁盘 I/O）。"""
        return json.dumps(self.state.model_dump(mode="json"), ensure_ascii=False, indent=1)

    # ---- 生成 ----

    def _structures(self, st: BusState) -> list[Structure]:
        g, d = st.geom, self.data
        out = [tap_structure(g, d, t.lane, t.x) for t in st.taps]
        out += [feed_structure(g, d, f.lane, f.c) for f in st.feeds]
        return out

    def _end(self, st: BusState, structs: list[Structure]) -> int:
        end = st.end_x
        for s in structs:
            end = max(end, s.col + 2)
        for cr in st.crossings:
            end = max(end, cr.col + 1)
        return end

    def bus_entities(self, st: BusState | None = None, full: bool = False) -> list[Entity]:
        """车道 + 取料口 + 汇入口。几何不成立时抛 BusGeometryError。
        full：公用车道一律按铺到尽头生成（放结构时用它检查：截短的车道以后往东延，不会被这期间放的结构挡住）。"""
        st = st or self.state
        g, d = st.geom, self.data
        structs = self._structures(st)
        end = self._end(st, structs)
        wins: dict[int, list[tuple[int, int]]] = {}
        for s in structs:
            for w in s.windows:
                wins.setdefault(w.lane, []).append((w.a, w.b))
        # 穿越口之后新加的车道组：在穿越列开窗口，让北端直带从地面过
        for cr in st.crossings:
            for ln in st.lanes:
                if ln.index // GROUP >= cr.groups and ln.fc <= cr.col:
                    wins.setdefault(ln.index, []).append((cr.col, cr.col))
        ents: list[Entity] = []
        for ln in st.lanes:
            spl = [t.x for t in st.taps if t.lane == ln.index]
            lend, lwins = end, wins.get(ln.index, [])
            # 地下穿越段：车道从它西边开始的才钻（车道起点不会落在穿越段里，汇入口不放那几列）
            lwins = lwins + [(a, b) for a, b in st.gaps if ln.fc < a - 1 and b + 1 <= end]
            if ln.key or (st.trimmed(ln) and not full):
                # 专用车道（trim_shared 时公用车道也是）铺到最后一个取料口为止（分流器朝总线那一路堵住，全进支路）；
                # 末端以东的窗口不用开（这一行空着，别的支路从地面过），末端压在窗口里就把车道延到窗口出口
                lend = st.key_end(ln)
                keep: list[tuple[int, int]] = []
                for a, b in sorted(lwins):
                    if a - 1 <= lend:
                        keep.append((a, b))
                        lend = max(lend, b + 1)
                lwins = keep
            lane_ents = lane_entities(g, d, ln.index, ln.fc, lend, lwins, spl, ln.from_west)
            belts_at = {e.x for e in lane_ents if e.name in BELTS}
            for f in st.feeds:
                if f.lane == ln.index and f.c != ln.fc and f.c not in belts_at:
                    raise BusGeometryError(f"车道 {ln.index} 第 {f.c} 列不是普通传送带，不能从侧面汇入")
            if not ln.from_west and not any(f.lane == ln.index and f.c == ln.fc for f in st.feeds):
                raise BusGeometryError(f"车道 {ln.index} 没有起点汇入口")
            ents += lane_ents
        for s in structs:
            ents += s.entities
        return ents

    def full_layout(self, st: BusState | None = None, full: bool = False) -> Layout:
        st = st or self.state
        lay = Layout(name="base")
        lay.entities = self.bus_entities(st, full)
        for m in st.modules + st.detached:
            lay.entities += m.entities
        for r in st.routes:
            lay.entities += r.entities
        lay.entities += st.poles
        for cr in st.crossings:
            lay.entities += cr.entities
        for ln in st.lanes:
            if ln.from_west:
                lay.ports.append(Port(kind="in", name=f"lane{ln.index}", items=[ln.item], x=ln.fc,
                                      y=st.geom.lane_row(ln.index), d=E, rate=ln.supply))
        for m in st.modules + st.detached:
            # 端口名只在模块内唯一：校验按端口名汇总物品，两个外放冶炼的 out 会被当成同一个口“混入”对方产物
            # （实机 2026-11-27：连补铁、铜两座车道头冶炼，第二座报“输出口 out 混入 iron-plate”）
            lay.ports += [p.model_copy(update={"name": f"{m.id}:{p.name}"}) for p in m.ports if p.name in m.external]
        if st.tier_map:
            tm = st.tier_map
            lay.entities = [e.model_copy(update={"name": tm[e.name]}) if e.name in tm else e for e in lay.entities]
        return lay

    # ---- 校验 ----

    def validate(self, st: BusState | None = None) -> BusReport:
        st = st or self.state
        rep = BusReport()
        try:
            lay = self.full_layout(st)
        except BusGeometryError as ex:
            rep.issues.append(Issue(kind="bus_geometry", detail=str(ex)))
            return rep
        for t, a, b in lay.collisions():
            rep.collisions.append((t, lay.entities[a].name, lay.entities[b].name))
        flow = simulate_flow(lay, self.data)
        rep.issues += flow.issues
        from server.geometry.templates.sa_machines import SA_FLUID_ENTITIES, check_sa_fluids
        if any(e.name in (SA_FLUID_ENTITIES - FLUID_ENTITIES) for e in lay.entities):
            rep.issues += check_sa_fluids([e for e in lay.entities if e.name in SA_FLUID_ENTITIES], self.data).issues
        elif any(e.name in FLUID_ENTITIES for e in lay.entities):
            rep.issues += check_fluids([e for e in lay.entities if e.name in FLUID_ENTITIES], self.data).issues
        # 补给站连发射井的指令平台链（role=robonet，见 commander.connect_depot）走总线外、由采矿送料等现有电线杆供电，
        # 总线状态里看不到那些杆子：不算进供电检查（碰撞照样查）
        rep.power = check_power(lay.model_copy(update={"entities": [e for e in lay.entities if e.role != "robonet"]}),
                                self.data)
        g = st.geom
        for ln in st.lanes:
            y = g.lane_row(ln.index)
            seen: set[str] = set()
            for e in lay.entities:
                if e.y == y and e.role == "bus-lane":
                    seen |= set(flow.belt_items.get(f"{e.x},{e.y}", []))
            rep.lane_items[f"{ln.index}:{ln.item}"] = sorted(seen)
            if seen - {ln.item}:
                rep.issues.append(Issue(kind="lane_polluted", at=(ln.fc, y), detail=f"车道 {ln.index} 混入 {sorted(seen - {ln.item})}"))
            if ln.supply and ln.demand > ln.supply + 1e-9:
                rep.warnings.append(f"车道 {ln.index}（{ln.item}）需求 {ln.demand:g}/s 超过供给 {ln.supply:g}/s")
            belt = st.belt_now
            cap = self.data.belts[belt].items_per_s
            if ln.supply > cap + 1e-9:
                rep.warnings.append(f"车道 {ln.index}（{ln.item}）供给 {ln.supply:g}/s 超过一条 {belt}（{cap:g}/s）")
            elif st.south_load(ln) > cap / 2 + 1e-9:
                rep.warnings.append(f"车道 {ln.index}（{ln.item}）侧挤进南侧的约 {st.south_load(ln):.3g}/s，"
                                    f"超过半条 {belt}（{cap / 2:g}/s），会堵汇入口")
        return rep

    # ---- 加产线 ----

    def next_slot_x(self, st: BusState | None = None, width: int = 1) -> int:
        """下一个槽位的起始列：排在已有产线之后，并跳过地图上被保留的列区间。"""
        st = st or self.state
        x = st.x0 + 4 if not st.modules else max(m.x + m.width for m in st.modules) + st.slot_gap
        moved = True
        while moved:
            moved = False
            for a, b in sorted(st.reserved):
                if x < b + st.slot_gap and a - st.slot_gap < x + width:
                    x = b + st.slot_gap
                    moved = True
        return x

    def reserve(self, a: int, b: int) -> None:
        """把 [a, b) 列标成不能建产线（地图障碍）。"""
        if b <= a:
            raise ValueError("保留区间为空")
        self.state.reserved.append((a, b))

    def add_lane(self, item: str, supply: float) -> Lane:
        """新增一条从总线西端外部送料的车道（如接入玩家现有产线），已有同名车道时只累加供给。"""
        lane = self.state.lane_of(item)
        if lane is not None:
            lane.supply += supply
            return lane
        st = self.state.model_copy(deep=True)
        lane = Lane(index=len(st.lanes), item=item, fc=st.x0, from_west=True, supply=supply)
        st.lanes.append(lane)
        rep = self.validate(st)
        if not rep.ok:
            raise BusError(f"新增车道 {item} 后校验不通过：{[i.detail for i in rep.issues[:3]]} {rep.collisions[:3]}")
        self.state = st
        return lane

    def add_module(self, module: Layout, module_id: str | None = None, kind: str = "",
                   x: int | None = None) -> AddResult:
        """把一个产线模板放进下一个南侧槽位（或指定列 x），接好总线并校验。失败时状态不变。
        输入口挨得近时，先接的口的路线会把夹在中间的口围死（穿甲霰弹：外侧铜、铁两口先接，中间的钢接不进去），
        接不上就换顺序再试：内侧的口先接、从西往东、从东往西。"""
        n_in = sum(1 for p in module.ports if p.kind == "in")
        first: BusError | None = None
        for order in range(4 if n_in >= 3 else 1):
            try:
                return self._add_module_once(module, module_id, kind, x, order)
            except BusError as ex:
                if first is None:
                    first = ex
                if "找不到可行的取料口" not in str(ex):
                    break
        assert first is not None
        raise first

    @staticmethod
    def _in_order(ports: list[Port], order: int) -> list[Port]:
        ins = [p for p in ports if p.kind == "in"]
        if order == 0 or not ins:
            return ins
        if order == 1:
            mid = sum(p.x for p in ins) / len(ins)
            return sorted(ins, key=lambda p: (abs(p.x - mid), p.x))
        return sorted(ins, key=lambda p: p.x, reverse=order == 3)

    def _add_module_once(self, module: Layout, module_id: str | None, kind: str, x: int | None,
                         order: int) -> AddResult:
        st = self.state.model_copy(deep=True)
        mod = normalize(module)
        w, h = mod.size()
        for p in mod.ports:
            w = max(w, p.x + 1)
        sx, sy = (x if x is not None else self.next_slot_x(st, w)), st.geom.slot_y
        # 2.1.24 实机：cargo-landing-pad 按 2×2 偶格对齐（building_grid_bit_shift=2），奇坐标会被游戏静默偏 1 格导致脱离取料臂
        pad_idx = next((i for i, e in enumerate(mod.entities) if e.name == "cargo-landing-pad"), None)
        if pad_idx is not None:
            pad_e = mod.entities[pad_idx]
            if (sx + pad_e.x) % 2 != 0:
                sx += 1
            if (sy + pad_e.y) % 2 != 0:
                mod.entities[pad_idx] = pad_e.model_copy(update={"y": pad_e.y + 1})
                h = max(h, pad_e.y + 1 + pad_e.h)
        placed = mod.moved(sx, sy)
        mid = module_id or f"m{len(st.modules) + 1}"
        if any(m.id == mid for m in st.modules):
            raise BusError(f"产线编号 {mid} 已存在")
        rec = ModuleRec(id=mid, name=mod.name, kind=kind or str(mod.info.get("kind", "")), x=sx, y=sy, width=w,
                        height=h, entities=placed.entities, ports=placed.ports, warnings=list(mod.warnings),
                        info={k: v for k, v in mod.info.items() if k != "spec"})
        st.modules.append(rec)
        before = self.full_layout()
        lanes_before = len(st.lanes)
        taps0, feeds0 = len(st.taps), len(st.feeds)
        warnings: list[str] = []
        pending = [p.outside() for p in placed.ports]
        cap = self.lane_cap(st)
        tap_keys: dict[str, str] = dict(mod.info.get("tap_keys") or {})   # type: ignore[call-overload]
        tap_from: dict[str, dict[str, object]] = dict(mod.info.get("tap_from") or {})   # type: ignore[call-overload]
        lane_key = mod.info.get("lane_key")
        feed_to = st.lane_by_ref(mod.info.get("feed_to"), next((p.items[0] for p in mod.ports if p.kind == "out"
                                                                 and len(p.items) == 1), ""))  # type: ignore[arg-type]
        for p in self._in_order(placed.ports, order):
            lanes = (st.lanes_of(p.items[0], tap_keys.get(p.items[0]))
                     if len(p.items) == 1 and not p.external else [])
            if not lanes:
                rec.external.append(p.name)
                warnings.append(f"输入口 {p.name}（{'+'.join(p.items)}）总线上没有，需外部供料，位置 {p.outside()}")
                continue
            if p.rate > cap + 1e-9:
                warnings.append(f"输入口 {p.name}（{p.items[0]}）要 {p.rate:g}/s，超过一条 {st.belt_now}（{cap:g}/s）")
            pref = st.lane_by_ref(tap_from.get(p.items[0]), p.items[0])
            if not (pref is not None and pref.quota) and (kind or mod.info.get("kind")) != "depot":
                # 定额车道只给按件数要货的补给站（或规划器指定的）：放够定额就没货了
                lanes = [ln for ln in lanes if not ln.quota] or lanes
            lane = self._connect_tap_any(st, rec, p, lanes, [t for t in pending if t != p.outside()], pref)
            if lane.supply and lane.supply - lane.demand < p.rate - 1e-9:
                warnings.append(f"输入口 {p.name} 接在车道 {lane.index}（{lane.item}），余量 "
                                f"{max(0.0, lane.supply - lane.demand):g}/s 不够 {p.rate:g}/s")
            lane.demand += p.rate
        bus_outs = [p for p in placed.ports if p.kind == "out" and not p.external and len(p.items) == 1]
        want_quota = (
            mod.info.get("quota") is not None
            and not mod.info.get("no_meter")
            and len(bus_outs) == 1
        )
        for p in placed.ports:
            if p.kind != "out":
                continue
            if p.external:
                rec.external.append(p.name)          # 流体产物口：由送料管线从这里分接，不上总线
                continue
            if len(p.items) != 1:
                rec.external.append(p.name)
                warnings.append(f"输出口 {p.name} 有多种产物 {p.items}，没有接入总线")
                continue
            item_key = str(lane_key) if (lane_key and str(lane_key).endswith(f":{p.items[0]}")) else None
            item_feed = feed_to if (feed_to is not None and feed_to.item == p.items[0]) else None
            self._connect_feed(st, rec, p, [t for t in pending if t != p.outside()],
                               item_key, item_feed, bool(mod.info.get("to_end")),
                               quota=want_quota)
        quota_done: set[str] = set()
        if mod.info.get("quota") is not None and not mod.info.get("no_meter"):
            # 按件数要货的产线（补给站的平台物料）：仅单输出模块装定额放行；装不上退回按产率限速
            if len(bus_outs) == 1:
                p = bus_outs[0]
                w = self.add_quota(st, rec, p, int(mod.info["quota"]))
                if w:
                    warnings.append(w)
                    rec.info = {k: v for k, v in rec.info.items() if k != "quota"}
                else:
                    quota_done.add(p.name)
            else:
                warnings.append(f"{rec.id} 有 {len(bus_outs)} 个总线输出口，不支持单一定额放行，已跳过")
                rec.info = {k: v for k, v in rec.info.items() if k != "quota"}
        if st.meter_out and not quota_done and not mod.info.get("no_meter") and (
            mod.info.get("to_end") or mod.info.get("meter_rate") or mod.info.get("meter_rates")
        ):
            # 计划最终产物，和产能远超计划的中间产物（规划器写了 meter_rate）：出口按计划产率放行
            meter_rates_map = mod.info.get("meter_rates")
            if isinstance(meter_rates_map, dict):
                for p in bus_outs:
                    r_item = float(meter_rates_map.get(p.items[0]) or 0.0)
                    if r_item > 0:
                        w = self.add_meter(st, rec, p, rate=r_item)
                        if w:
                            warnings.append(w)
            elif len(bus_outs) == 1:
                w = self.add_meter(st, rec, bus_outs[0])
                if w:
                    warnings.append(w)
            elif rec.info.get("kind") != "sa_scrap_recycler":
                # 多输出普通产线：只对明确匹配 product 的主出口按标量 meter_rate 限速，不误掐其余副产物口
                target_prod = mod.info.get("product")
                for p in bus_outs:
                    if target_prod and p.items[0] == target_prod:
                        w = self.add_meter(st, rec, p)
                        if w:
                            warnings.append(w)
        self._extend_spine(st)
        rep = self.validate(st)
        if not rep.ok:
            raise BusError(f"加入 {mid} 后校验不通过：碰撞 {rep.collisions[:3]}，问题 {[i.detail for i in rep.issues[:5]]}，"
                           f"未供电 {rep.power.unpowered[:5]}，电网分量 {rep.power.components}")
        after = self.full_layout(st)
        st.end_x = self._end(st, self._structures(st))
        diff = layout_diff(before, after)
        self.state = st
        return AddResult(module=rec, diff=diff, report=rep, taps=st.taps[taps0:], feeds=st.feeds[feeds0:],
                         new_lanes=st.lanes[lanes_before:], warnings=warnings + rec.warnings + rep.warnings)

    def quota_inserters(self, rec: ModuleRec, item: str) -> tuple[list[Entity], list[Entity]]:
        """模块里定额放行要管的机械臂：(全部机械臂, 其中把 item 从机器放上传送带的出料机械臂)。
        已经带电路条件的（gate）和别的用途的不算。"""
        ins = [e for e in rec.entities if self.data.inserter_of(e.name) is not None and e.gate is None and e.role != "meter"]
        at = {t: e for e in rec.entities for t in e.tiles()}
        belts = set(self.data.belts)
        reads: list[Entity] = []
        for e in ins:
            ins_spec = self.data.inserter_of(e.name)
            assert ins_spec is not None
            r = ins_spec.reach
            pick, drop = add(e.tile, e.d, r), add(e.tile, e.d, -r)
            m, b = at.get(pick), at.get(drop)
            if m is None or b is None or b.name not in belts:
                continue
            rcp = self.data.recipes.get(m.recipe) if m.recipe else None
            if m.smelts == item or (rcp is not None and any(pr.name == item for pr in rcp.products)):
                reads.append(e)
        return ins, reads

    def add_quota(self, st: BusState, rec: ModuleRec, p: Port, grant: int) -> str | None:
        """给 rec 装定额放行（templates/meter.py place_quota），放 grant 件。车道记成定额车道，
        汇入口账面供给按计划产率记（info 里的 meter_rate；没有就不改）。装不上返回原因。"""
        fr = next((f for f in st.feeds if f.module == rec.id and f.port == p.name), None)
        if fr is None:
            return f"{rec.id} 的 {p.name} 口没接上总线，没装定额放行"
        item = p.items[0]
        gates, reads = self.quota_inserters(rec, item)
        if not reads:
            return f"{rec.id} 里没找到把 {item} 放上带子的机械臂，没装定额放行"
        lay = self.full_layout(st)
        at = {t: e for e in lay.entities for t in e.tiles()}
        poles = [e for e in lay.entities if e.name in self.data.poles]
        boxes = [(rec.x, rec.y, rec.x + rec.width, rec.y + rec.height)]
        gx0 = rec.x - st.slot_gap + 1
        if gx0 < rec.x and not any(a < rec.x and gx0 < b for a, b in st.reserved):
            boxes.append((gx0, rec.y, rec.x + rec.width, rec.y + rec.height))
        ex0 = rec.x + rec.width
        ex1 = ex0 + st.slot_gap - 1
        if (
            ex1 > ex0
            and not any(a < ex1 and ex0 < b for a, b in st.reserved)
            and not any(m is not rec and m.x < ex1 + 1 and ex0 < m.x + m.width for m in st.modules)
        ):
            boxes.append((rec.x, rec.y, ex1, rec.y + rec.height))
        ents = None
        for box in boxes:
            ents = place_quota(self.data, set(at), poles, gates, reads, item, grant, box, st.pole)
            if ents is not None:
                break
        if ents is None:
            return f"{rec.id} 里摆不下定额放行的组合器（或机械臂之间电路线连不通），改按产率限速"
        rec.entities = rec.entities + ents
        max_x_used = max(e.x + e.w for e in ents)
        if max_x_used > rec.x + rec.width:
            rec.width = max_x_used - rec.x
        rec.info = dict(rec.info) | {"quota": {"port": p.name, "item": item, "grant": grant,
                                               "const": list(ents[1].center())}}
        ln = next((x for x in st.lanes if x.index == fr.lane), None)
        mr = float(rec.info.get("meter_rate") or 0)
        if ln is not None:
            if mr > 0 and fr.rate > mr:
                ln.supply = max(0.0, ln.supply - (fr.rate - mr))
            if all(f.module == rec.id or f.lane != ln.index for f in st.feeds) and not ln.from_west:
                ln.quota = True
        if mr > 0 and fr.rate > mr:
            fr.rate = mr
        return None

    def add_meter(self, st: BusState, rec: ModuleRec, p: Port, extra_occ: set[Tile] | None = None,
                  rate: float | None = None) -> str | None:
        """给 rec 的输出口 p 装限速器（实体并进 rec.entities，配置记进 rec.info["meter"]），按计划产率放行。
        受控的传送带是出口外第一格（走线首格，只走这一个口的货）；不是普通传送带时退回出口格本身。
        摆不下返回提醒，产线照常接入。extra_occ 是总线状态以外也不能占的格子（补装时的采矿送料、流体管线、游戏里的障碍）。"""
        fr = next((f for f in st.feeds if f.module == rec.id and f.port == p.name), None)
        if fr is None:
            return None
        # 放行产率：计划产率（规划器写进 info；模块按整台机器做，汇入口登记的是模块产能，可能远大于计划）
        bus_out_n = sum(1 for q in rec.ports if q.kind == "out" and not q.external and len(q.items) == 1)
        if rate is None:
            mr_map = rec.info.get("meter_rates")
            if isinstance(mr_map, dict) and p.items[0] in mr_map:
                rate = float(mr_map[p.items[0]] or 0)
            elif bus_out_n <= 1 or rec.info.get("product") == p.items[0]:
                rate = float(rec.info.get("meter_rate") or 0) or fr.rate   # type: ignore[arg-type]
            else:
                rate = fr.rate
        if rate <= 0:
            return None
        lay = self.full_layout(st)
        at = {t: e for e in lay.entities for t in e.tiles()}
        belts = set(self.data.belts)
        gate = next((t for t in (add(p.tile, p.d), p.tile) if t in at and at[t].name in belts), None)
        if gate is None:
            return f"{rec.id} 出口外没有普通传送带，没装限速器，出口按机器产能出货"
        poles = [e for e in lay.entities if e.name in self.data.poles]
        occ = set(at) | (extra_occ or set())
        # 先在模块外框里找；排得太密（电路板直插）就用西侧槽位空隙里靠模块的几列（最西一列留给穿越口）；
        # 若出口贴在东边（如折行炼钢）再尝试东侧槽位空隙，确保不与后续模块或保留区冲突。
        boxes = [(rec.x, rec.y, rec.x + rec.width, rec.y + rec.height)]
        gx0 = rec.x - st.slot_gap + 1
        if gx0 < rec.x and not any(a < rec.x and gx0 < b for a, b in st.reserved):
            boxes.append((gx0, rec.y, rec.x + rec.width, rec.y + rec.height))
        ex0 = rec.x + rec.width
        ex1 = ex0 + st.slot_gap - 1
        if (
            ex1 > ex0
            and not any(a < ex1 and ex0 < b for a, b in st.reserved)
            and not any(m is not rec and m.x < ex1 + 1 and ex0 < m.x + m.width for m in st.modules)
        ):
            boxes.append((rec.x, rec.y, ex1, rec.y + rec.height))
        ents = None
        for box in boxes:
            ents = place_meter(self.data, occ, poles, gate, p.items[0], rate, box, st.pole)
            if ents is not None:
                break
        if ents is None:
            return f"{rec.id} 模块里和两侧空隙里都没有空位放出口限速器，出口按机器产能出货"
        rec.entities = rec.entities + ents
        max_x_used = max(e.x + e.w for e in ents)
        if max_x_used > rec.x + rec.width:
            rec.width = max_x_used - rec.x
        cfg = ents[0].meter
        assert cfg is not None
        mr = meter_rate(cfg.inc)
        entry = {"port": p.name, "rate": mr, "belt": list(gate)}
        info_new = dict(rec.info)
        info_new["meter"] = entry
        if bus_out_n > 1 or "meters" in info_new:
            meters = dict(info_new.get("meters") or {})
            if isinstance(rec.info.get("meter"), dict) and rec.info["meter"].get("port") not in meters:
                prev_m = rec.info["meter"]
                meters[str(prev_m["port"])] = prev_m
            meters[p.name] = entry
            info_new["meters"] = meters
        rec.info = info_new
        if fr.rate > mr:
            # 车道账面供给按限速后的产率记（汇入口原来登记的是模块产能）
            ln = next((x for x in st.lanes if x.index == fr.lane), None)
            if ln is not None:
                ln.supply = max(0.0, ln.supply - (fr.rate - mr))
            fr.rate = mr
        return None

    def add_detached(self, module: Layout, module_id: str, kind: str, x: int, y: int,
                     extra: list[Entity] | None = None) -> AddResult:
        """把不接总线的模块（端口全是外部口）放在 (x, y) 左上角；extra 是接回总线电网的电线杆，记进这个模块。
        不占槽位、不动车道。校验不过时状态不变。"""
        st = self.state.model_copy(deep=True)
        mod = normalize(module)
        w, h = mod.size()
        for p in mod.ports:
            w, h = max(w, p.x + 1), max(h, p.y + 1)
        placed = mod.moved(x, y)
        if any(m.id == module_id for m in st.modules + st.detached):
            raise BusError(f"产线编号 {module_id} 已存在")
        rec = ModuleRec(id=module_id, name=mod.name, kind=kind or str(mod.info.get("kind", "")), x=x, y=y, width=w,
                        height=h, entities=placed.entities + list(extra or []), ports=placed.ports,
                        external=[p.name for p in placed.ports], warnings=list(mod.warnings),
                        info={k: v for k, v in mod.info.items() if k != "spec"} | {"detached": True})
        before = self.full_layout()
        st.detached.append(rec)
        rep = self.validate(st)
        if not rep.ok:
            raise BusError(f"总线外放 {module_id} 校验不通过：碰撞 {rep.collisions[:3]}，问题 {[i.detail for i in rep.issues[:5]]}，"
                           f"未供电 {rep.power.unpowered[:5]}，电网分量 {rep.power.components}")
        diff = layout_diff(before, self.full_layout(st))
        self.state = st
        return AddResult(module=rec, diff=diff, report=rep, taps=[], feeds=[], new_lanes=[], warnings=list(rec.warnings))

    # ---- 取料口 / 汇入口 ----

    def _route_bounds(self, st: BusState, a: int, b: int) -> tuple[int, int, int, int]:
        r0, r1 = st.geom.corridor_rows()
        return (min(a, b) - SEARCH_SPAN, r0, max(a, b) + SEARCH_SPAN, r1)

    def _conflicts(self, base: Layout, res: RouteResult) -> list[Tile]:
        """把路线放进布局后新出现的碰撞与地下带问题所在的路线格子。"""
        lay = Layout(entities=base.entities + res.entities)
        n0 = len(base.entities)
        bad: list[Tile] = [t for t, a, b in lay.collisions() if a >= n0 or b >= n0]
        _, issues_before = underground_pairs(base, self.data)
        _, issues = underground_pairs(lay, self.data)
        old = {(i.kind, i.at) for i in issues_before}
        route_tiles = {e.tile for e in res.entities}
        for i in issues:
            if (i.kind, i.at) in old or i.at is None:
                continue
            if i.at in route_tiles:
                bad.append(i.at)
            else:
                bad += [e.tile for e in res.entities if e.name in UNDERGROUNDS and (e.x == i.at[0] or e.y == i.at[1])]
        return bad

    def _try_structure(self, st: BusState) -> Layout | None:
        """放结构前的检查，按公用车道铺到尽头的布局查（截短的车道以后要能往东延）；截短后的几何也要成立。"""
        try:
            lay = self.full_layout(st, full=True)
            if st.trim_shared:
                self.full_layout(st)
        except BusGeometryError:
            return None
        if lay.collisions():
            return None
        _, issues = underground_pairs(lay, self.data)
        return None if issues else lay

    def _route(self, st: BusState, base: Layout, s: Structure, start: Tile, d_in: int, goal: Tile, goal_dir: int,
               reserved: list[Tile]) -> RouteResult | None:
        try:
            return route_with_retry(self.data, st.belt, base, self._route_bounds(st, start[0], goal[0]), start, d_in,
                                    goal, goal_dir, blocked=reserved, validate=lambda r: self._conflicts(base, r))
        except RouteError:
            return None

    def lane_cap(self, st: BusState | None = None) -> float:
        """一条车道的容量：游戏里现在铺的带级（升级后按新档算）。"""
        st = st or self.state
        return self.data.belts[st.belt_now].items_per_s

    @staticmethod
    def _spare(ln: Lane) -> float:
        # 供给未知（0，玩家从西端送料的车道）按不限量算：只有一条这样的车道时行为和以前一样
        return math.inf if not ln.supply else ln.supply - ln.demand

    def _connect_tap_any(self, st: BusState, rec: ModuleRec, p: Port, lanes: list[Lane],
                         reserved: list[Tile], pref: Lane | None = None) -> Lane:
        """同一物品有几条车道时：规划器指定的那条余量够就先试它；再试余量够的（余量多的优先），再试其余的；
        离得太远接不上就换下一条。"""
        order = sorted(lanes, key=lambda ln: (self._spare(ln) < p.rate - 1e-9, -self._spare(ln), ln.index))
        if pref is not None and pref in order and self._spare(pref) >= p.rate - 1e-9:
            order = [pref] + [ln for ln in order if ln is not pref]
        last: BusError | None = None
        for ln in order:
            try:
                self._connect_tap(st, rec, p, ln, reserved)
                return ln
            except BusError as ex:
                last = ex
        assert last is not None
        raise last

    def _connect_tap(self, st: BusState, rec: ModuleRec, p: Port, lane: Lane, reserved: list[Tile]) -> None:
        px = p.x
        lo = lane.fc + 1 if lane.from_west else lane.fc + 2
        cands = [X for X in range(px - 1 - SEARCH_SPAN, px - 1 + SEARCH_SPAN + 1) if X >= lo]
        cands.sort(key=lambda X: (abs(X + 1 - px), X + 1 > px))
        for X in cands:
            tap = TapRec(lane=lane.index, x=X, module=rec.id, port=p.name, rate=p.rate)
            st.taps.append(tap)
            base = self._try_structure(st)
            if base is not None:
                s = tap_structure(st.geom, self.data, lane.index, X)
                res = self._route(st, base, s, s.corridor_tile, S, p.outside(), S, reserved)
                if res is not None:
                    st.routes.append(RouteRec(module=rec.id, port=p.name, entities=res.entities))
                    return
            st.taps.pop()
        raise BusError(f"产线 {rec.id} 的输入口 {p.name}（{p.items[0]}）在第 {px} 列附近找不到可行的取料口和路线")

    def _connect_feed(self, st: BusState, rec: ModuleRec, p: Port, reserved: list[Tile],
                      key: str | None = None, pref: Lane | None = None, to_end: bool = False,
                      quota: bool = False) -> None:
        item = p.items[0]
        px = p.x
        cap = self.lane_cap(st)
        # 并进同物品的车道：并完不超过一条带、而且南侧不超过半条带的才并（侧挤只进南侧：起点来料按两侧各半，
        # 加上以前侧挤进来的和这一次），余量多的优先；都放不下就开新车道（同一物品多条带）
        fits = [ln for ln in st.lanes_of(item, key)
                if ln.supply + p.rate <= cap + 1e-9 and st.south_load(ln) + p.rate <= cap / 2 + 1e-9]
        # 定额产线另开车道（车道上只有它的货）；别的产线不并进定额车道
        fits = [] if quota else [ln for ln in fits if not ln.quota]
        fits.sort(key=lambda ln: (-self._spare(ln), ln.index))
        if pref is not None and pref in fits:
            fits = [pref] + [ln for ln in fits if ln is not pref]
        cands = list(range(px - SEARCH_SPAN, px + SEARCH_SPAN + 1))
        cands.sort(key=lambda c: (abs(c - px), c > px))
        attempts: list[tuple[Lane | None, int]] = []
        for lane in fits:
            attempts += [(lane, c) for c in cands if c > lane.fc]
        attempts += [(None, c) for c in cands if c >= st.x0 + 2]
        for ln, c in attempts:
            new_lane: Lane | None = None
            if ln is None:
                new_lane = Lane(index=len(st.lanes), item=item, fc=c, supply=p.rate, key=key)
                st.lanes.append(new_lane)
                target = new_lane
            else:
                target = ln
            feed = FeedRec(lane=target.index, c=c, module=rec.id, port=p.name, rate=p.rate)
            st.feeds.append(feed)
            base = self._try_structure(st)
            if base is not None:
                s = feed_structure(st.geom, self.data, target.index, c)
                res = self._route(st, base, s, p.outside(), N, s.corridor_tile, N, reserved)
                if res is not None:
                    st.routes.append(RouteRec(module=rec.id, port=p.name, entities=res.entities))
                    if ln is not None:
                        ln.supply += p.rate
                    target.to_end = target.to_end or to_end
                    return
            st.feeds.pop()
            if new_lane is not None:
                st.lanes.pop()
        raise BusError(f"产线 {rec.id} 的输出口 {p.name}（{item}）找不到可行的汇入口和路线")

    # ---- 穿越口 ----

    def default_cross_stub(self, st: BusState | None = None) -> int:
        """穿越口北端默认直带净空行数：cross_stub_groups × GROUP_PITCH（默认 3 × 6 = 18 格 = 12 条新车道）。"""
        st = st or self.state
        return max(1, int(st.cross_stub_groups)) * GROUP_PITCH

    def cross_candidates(self, st: BusState | None = None) -> list[int]:
        """可以开穿越口的列：已建产线之间的槽位空隙 + 总线原点西侧服务列（以后的产线只往东排，不会占到）。
        总线尚未建立任何车道时无法构造穿越口，直接返回空列表。"""
        st = st or self.state
        if not st.lanes:
            return []
        mods = sorted(st.modules, key=lambda m: m.x)
        used = {cr.col for cr in st.crossings}
        used |= {t.x for t in st.taps} | {t.x + 1 for t in st.taps} | {f.c for f in st.feeds}

        def ok(c: int) -> bool:
            return (
                c not in used
                and not any(r0 <= c < r1 for r0, r1 in st.reserved)
                and not any(a - 1 <= c <= b + 1 for a, b in st.gaps)
            )

        out: list[int] = []
        for a, b in zip(mods, mods[1:]):
            for c in range(a.x + a.width, b.x):
                if ok(c):
                    out.append(c)
        # 西侧服务列：总线原点 x0+1 到首个模块左沿之间（未来模块只向东排，永不占用西侧服务列）
        first_x = mods[0].x if mods else self.next_slot_x(st, 1)
        for c in range(st.x0 + 1, first_x):
            if ok(c) and c not in out:
                out.append(c)
        return out

    def crossing_stub_shortfalls(self, st: BusState | None = None, extra_lanes: int = 0) -> list[dict[str, object]]:
        """检测已有穿越口（含老存档短 stub）在当前车道数 + extra_lanes 下是否北端净空不足。
        返回所有缺口记录（含 cur_stub、need_stub、target_stub 与坐标），供指挥官在加新车道组前先安全北移。"""
        st = st or self.state
        total_lanes = len(st.lanes) + max(0, int(extra_lanes))
        if total_lanes <= 0 or not st.crossings:
            return []
        max_group = (total_lanes - 1) // GROUP
        B = st.geom.B
        headroom = max(1, int(st.cross_stub_groups))
        shortfalls: list[dict[str, object]] = []
        for cr in st.crossings:
            if max_group < cr.groups:
                continue
            top_ug_y = B - GROUP_PITCH * (cr.groups - 1) - 5
            cur_stub = top_ug_y - (cr.top[1] + 1)
            min_groups_above = max_group - cr.groups + 1
            need_stub = min_groups_above * GROUP_PITCH
            if cur_stub < need_stub:
                target_groups_above = min_groups_above + max(0, headroom - 1)
                target_stub = max(need_stub, target_groups_above * GROUP_PITCH)
                need_top_y = top_ug_y - need_stub - 1
                target_top_y = top_ug_y - target_stub - 1
                shortfalls.append({
                    "id": cr.id,
                    "col": cr.col,
                    "fluid": cr.fluid,
                    "groups": cr.groups,
                    "max_group": max_group,
                    "cur_stub": cur_stub,
                    "need_stub": need_stub,
                    "target_stub": target_stub,
                    "deficit": need_stub - cur_stub,
                    "cur_top": list(cr.top),
                    "need_top": [cr.col, need_top_y],
                    "target_top": [cr.col, target_top_y],
                })
        return shortfalls

    def plan_extend_crossing(self, col: int, new_stub: int) -> tuple[CrossRec, list[Entity]] | None:
        """离线规划将第 col 列已有穿越口北端直带与组间电杆向北延伸到 new_stub 行，不改状态。
        返回 (更新后的 CrossRec, 需新增的穿越口实体) 或冲突时返回 None。"""
        idx = next((i for i, cr in enumerate(self.state.crossings) if cr.col == col), None)
        if idx is None:
            return None
        old_cr = self.state.crossings[idx]
        st = self.state.model_copy(deep=True)
        g = st.geom
        B = g.B
        top_ug_y = B - GROUP_PITCH * (old_cr.groups - 1) - 5
        cur_stub = top_ug_y - (old_cr.top[1] + 1)
        if new_stub <= cur_stub:
            return old_cr, []
        new_top_y = top_ug_y - new_stub - 1
        if old_cr.fluid is None:
            added_line = [make(self.data, g.belt, col, y, S, role="bus-cross")
                          for y in range(new_top_y + 1, old_cr.top[1] + 1)]
        else:
            from server.geometry.templates.fluids import PIPE, fluid_role
            role = fluid_role(old_cr.fluid)
            added_line = [make(self.data, PIPE, col, y, role=role)
                          for y in range(new_top_y + 1, old_cr.top[1] + 1)]
        more = -(-(new_stub - GROUP_PITCH) // GROUP_PITCH) if new_stub > GROUP_PITCH else 0
        have_poles = {e.tile for e in old_cr.entities if e.name in self.data.poles}
        reach = self.data.poles[st.pole].wire_distance - 1e-9
        pc_cands = [old_cr.anchor[0]] + [p for p in (col + 1, col - 1, col + 2, col - 2) if p != old_cr.anchor[0]]
        for pc in pc_cands:
            want_poles = [(pc, B - GROUP_PITCH * gg - 5) for gg in range(old_cr.groups + 1 + more)]
            new_pole_tiles = [t for t in want_poles if t not in have_poles and t[1] < old_cr.anchor[1]]
            if new_pole_tiles and math.dist(new_pole_tiles[0], old_cr.anchor) > reach:
                continue
            added_poles = [make(self.data, st.pole, t[0], t[1], role="power") for t in new_pole_tiles]
            added = added_line + added_poles
            new_anchor = new_pole_tiles[-1] if new_pole_tiles else old_cr.anchor
            new_cr = old_cr.model_copy(update={
                "entities": list(old_cr.entities) + added,
                "top": (col, new_top_y),
                "anchor": new_anchor,
            })
            st.crossings[idx] = new_cr
            trial_lay = self._try_structure(st)
            if trial_lay is None:
                continue
            if old_cr.fluid is not None:
                from server.geometry.templates.sa_machines import SA_FLUID_ENTITIES, check_sa_fluids
                if any(e.name in (SA_FLUID_ENTITIES - FLUID_ENTITIES) for e in trial_lay.entities):
                    fl = check_sa_fluids([e for e in trial_lay.entities if e.name in SA_FLUID_ENTITIES], self.data, fed=False)
                else:
                    fl = check_fluids([e for e in trial_lay.entities if e.name in FLUID_ENTITIES], self.data, fed=False)
                if fl.issues:
                    continue
            return new_cr, added
        return None

    def update_crossing(self, rec: CrossRec) -> None:
        """更新已登记穿越口记录（例如北端直带与电杆向北延伸后写回状态）。"""
        for i, cr in enumerate(self.state.crossings):
            if cr.col == rec.col:
                self.state.crossings[i] = rec
                return
        raise BusError(f"第 {rec.col} 列没有已登记的穿越口")

    def plan_crossing(self, c: int, cid: str, stub: int | None = None) -> CrossRec | None:
        """在第 c 列试排一个穿越口（地下带 + 组间空行里的一串电线杆），和现有总线不冲突就返回，不改状态。
        stub：北端直带节数（默认 cross_stub_groups × GROUP_PITCH = 18 格）。"""
        st = self.state.model_copy(deep=True)
        if not st.lanes or any(cr.col == c for cr in st.crossings):
            return None
        g = st.geom
        groups = (len(st.lanes) - 1) // GROUP + 1
        use_stub = self.default_cross_stub(st) if stub is None else int(stub)
        try:
            belts, top, exit_ = cross_entities(g, self.data, c, groups, use_stub)
        except BusGeometryError:
            return None
        try:
            lay = self.full_layout(st, full=True)
        except BusGeometryError:
            return None
        occ = set(lay.occupancy()) | {t for e in belts for t in e.tiles()}
        reach = self.data.poles[st.pole].wire_distance - 1e-9
        spine = [(e.x, e.y) for e in st.poles]
        r0, r1 = g.corridor_rows()
        B = g.B
        # 北端直带加长了几组的行数：杆子也按以后那几组的组间空行往北多放几根，北端那根落在直带顶端以北
        more = -(-(use_stub - GROUP_PITCH) // GROUP_PITCH) if use_stub > GROUP_PITCH else 0
        for pc in (c + 1, c - 1, c + 2, c - 2):
            # 组北侧空行各一根（间距 6），北端再一根；最南一根要接到走廊里的供电主干
            chain = [(pc, B - GROUP_PITCH * gg - 5) for gg in range(groups + 1 + more)]
            if any(t in occ for t in chain):
                continue
            low = chain[0]
            link: list[Tile] = []
            if spine and not any(math.dist(low, p) <= reach for p in spine):
                cands = [(x, r) for x in range(c - 4, c + 5) for r in range(r0, r1 + 1)
                         if (x, r) not in occ and math.dist(low, (x, r)) <= reach
                         and any(math.dist((x, r), p) <= reach for p in spine)]
                if not cands:
                    continue
                link = [min(cands, key=lambda t: (math.dist(low, t), t))]
            poles = [make(self.data, st.pole, t[0], t[1], role="power") for t in chain + link]
            rec = CrossRec(id=cid, col=c, groups=groups, entities=belts + poles, top=top, exit=exit_, anchor=chain[-1])
            st.crossings.append(rec)
            if self._try_structure(st) is None:
                st.crossings.pop()
                continue
            return rec
        return None

    def plan_pipe_crossing(self, c: int, cid: str, fluid: str, stub: int | None = None) -> CrossRec | None:
        """在第 c 列试排一个流体管线穿越口（地下管道 + 组间空行电线杆），避免相邻异种流体混流。"""
        st = self.state.model_copy(deep=True)
        if not st.lanes or any(cr.col == c for cr in st.crossings):
            return None
        if any(abs(cr.col - c) <= 1 and cr.fluid and cr.fluid != fluid for cr in st.crossings):
            return None
        g = st.geom
        groups = (len(st.lanes) - 1) // GROUP + 1
        use_stub = self.default_cross_stub(st) if stub is None else int(stub)
        try:
            pipes, top, exit_ = pipe_cross_entities(g, self.data, c, groups, fluid, use_stub)
        except BusGeometryError:
            return None
        try:
            lay = self.full_layout(st, full=True)
        except BusGeometryError:
            return None
        occ = set(lay.occupancy()) | {t for e in pipes for t in e.tiles()}
        reach = self.data.poles[st.pole].wire_distance - 1e-9
        spine = [(e.x, e.y) for e in st.poles]
        r0, r1 = g.corridor_rows()
        B = g.B
        more = -(-(use_stub - GROUP_PITCH) // GROUP_PITCH) if use_stub > GROUP_PITCH else 0
        for pc in (c + 1, c - 1, c + 2, c - 2):
            chain = [(pc, B - GROUP_PITCH * gg - 5) for gg in range(groups + 1 + more)]
            if any(t in occ for t in chain):
                continue
            low = chain[0]
            link: list[Tile] = []
            if spine and not any(math.dist(low, p) <= reach for p in spine):
                cands = [(x, r) for x in range(c - 4, c + 5) for r in range(r0, r1 + 1)
                         if (x, r) not in occ and math.dist(low, (x, r)) <= reach
                         and any(math.dist((x, r), p) <= reach for p in spine)]
                if not cands:
                    continue
                link = [min(cands, key=lambda t: (math.dist(low, t), t))]
            poles = [make(self.data, st.pole, t[0], t[1], role="power") for t in chain + link]
            rec = CrossRec(id=cid, col=c, groups=groups, entities=pipes + poles, top=top, exit=exit_,
                           anchor=chain[-1], fluid=fluid)
            st.crossings.append(rec)
            trial_lay = self._try_structure(st)
            if trial_lay is None:
                st.crossings.pop()
                continue
            from server.geometry.templates.sa_machines import SA_FLUID_ENTITIES, check_sa_fluids
            if any(e.name in (SA_FLUID_ENTITIES - FLUID_ENTITIES) for e in trial_lay.entities):
                fl = check_sa_fluids([e for e in trial_lay.entities if e.name in SA_FLUID_ENTITIES], self.data, fed=False)
            else:
                fl = check_fluids([e for e in trial_lay.entities if e.name in FLUID_ENTITIES], self.data, fed=False)
            if fl.issues:
                st.crossings.pop()
                continue
            return rec
        return None

    def commit_crossing(self, rec: CrossRec) -> None:
        """穿越口建好了：登记进总线状态。"""
        if any(cr.col == rec.col for cr in self.state.crossings):
            raise BusError(f"第 {rec.col} 列已经有穿越口")
        self.state.crossings.append(rec)

    # ---- 供电主干 ----

    def _extend_spine(self, st: BusState) -> None:
        """沿走廊补电线杆：相邻杆不超过电线长度，并保证每个产线的电网接到主干上。已有的杆不动。"""
        d = self.data
        if not st.modules:
            return
        lay = self.full_layout(st, full=True)
        occ = set(lay.occupancy())
        r0, r1 = st.geom.corridor_rows()
        mid = (r0 + r1) // 2
        rows = sorted(range(r0, r1 + 1), key=lambda r: (abs(r - mid), r))
        reach = d.poles[st.pole].wire_distance
        x_lo = min(m.x for m in st.modules)
        x_hi = max(m.x + m.width - 1 for m in st.modules)
        have = {(e.x, e.y) for e in st.poles}
        stations: list[tuple[Tile, bool]] = []     # (格子, 是否已有)
        hole = {x for a, b in st.gaps for x in range(a, b + 1)}
        for x in range(x_lo, x_hi + 1):
            if x in hole:
                continue          # 地下穿越段下面是水 / 悬崖，杆子跨过去（入出口两列之间不超过地下带跨度 + 2 格）
            mine = [t for t in have if t[0] == x]
            if mine:
                stations.append((mine[0], True))
                continue
            free = next(((x, r) for r in rows if (x, r) not in occ), None)
            if free is not None:
                stations.append((free, False))

        def dist(a: Tile, b: Tile) -> float:
            return math.hypot(a[0] - b[0], a[1] - b[1])

        last: Tile | None = None
        for i, (t, exists) in enumerate(stations):
            if exists:
                last = t
                continue
            nxt = stations[i + 1][0] if i + 1 < len(stations) else None
            if last is None or nxt is None or dist(last, nxt) > reach - 1e-9:
                st.poles.append(make(d, st.pole, t[0], t[1], role="power"))
                occ.add(t)
                last = t
        # 产线电网接入：每个产线至少一根杆与主干相连，否则在走廊里离它最近的空位补一根
        for m in st.modules:
            mpoles = [e for e in m.entities if e.name in d.poles]
            if not mpoles:
                continue
            spine = [(e.x, e.y) for e in st.poles]
            if any(dist((a.x, a.y), b) <= min(reach, d.poles[a.name].wire_distance) for a in mpoles for b in spine):
                continue
            top = min(mpoles, key=lambda e: e.y)
            for cand in sorted(((x, r) for x in range(top.x - 3, top.x + 4) for r in range(r0, r1 + 1)),
                               key=lambda t: dist(t, (top.x, top.y))):
                if cand in occ:
                    continue
                if dist(cand, (top.x, top.y)) <= reach and any(dist(cand, b) <= reach for b in spine):
                    st.poles.append(make(d, st.pole, cand[0], cand[1], role="power"))
                    occ.add(cand)
                    break
