"""L3 空间租约注册表（SpatialRegistry）：固定边界领地（DistrictLease）、公共走廊（CorridorLease）与对外端口（ExternalPort）。

彻底终结「总线无限东延 + 矿带事后打穿越孔 + 临时 slot_height_reserve 猜禁区」：
- L5 规划器一次性申请固定矩形 `DistrictLease` 并导出 `ExternalPort`；
- L6 物流与 L7 防线只读 `SpatialRegistry.query_obstacles()` 与 `get_unconnected_ports()`，绝不侵入未授权领地内部。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Literal

from pydantic import BaseModel, Field

from server.core.utils import Box, CommandError, Tile


class SpatialInvariantError(CommandError):
    """违反空间零碰撞 / human_margin / [NO_AI] / 领地边界不变式。"""


class ExternalPort(BaseModel):
    """领地对外唯一物流/能源接口契约。"""

    port_id: str                                                        # 如 "dist:bus-1:in:iron-ore:0"
    district_id: str
    kind: Literal["belt", "fluid", "rail", "power", "roboport"]
    direction: Literal["N", "S", "E", "W"]
    flow: Literal["in", "out", "bi"]
    resource: str                                                       # 物品/流体名或 "power" / "logistic"
    rate: float = 0.0                                                   # 合同速率（/s 或 MW）
    tile: tuple[int, int]                                               # 紧邻领地边界外侧的标准接驳格
    edge: Literal["N", "S", "E", "W"]                                   # 位于领地哪一条外边
    connected_by: str | None = None                                     # 接入此端口的外部物流 ID
    metadata: dict[str, Any] = Field(default_factory=dict)              # 模块/车道映射元数据（如 module_id / internal_tile）


class DistrictLease(BaseModel):
    """固定边界领地租约：申请即锁定外包边界，内部模块绝不越界。"""

    district_id: str                                                    # 如 "bus-main", "mall-1", "refinery-1", "quality-1"
    kind: Literal[
        "bus", "bot_cell", "mall", "quality", "power",
        "refinery", "nuclear", "rail_yard", "defense", "starter",
    ]
    bounds: Box                                                         # 锁定外包矩形 [x0, x1) × [y0, y1)
    ports: list[ExternalPort] = Field(default_factory=list)             # 唯一对外契约
    allow_internal_traversal: bool = False                              # 默认严禁外部管线/矿带穿越领地
    metadata: dict[str, Any] = Field(default_factory=dict)


class CorridorLease(BaseModel):
    """跨领地公共物流/能源干线走廊租约。"""

    corridor_id: str
    kind: Literal["rail_trunk", "belt_trunk", "pipe_trunk", "power_trunk"]
    boxes: list[Box] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SpatialRegistryState(BaseModel):
    """单一表面空间注册表的持久化状态。"""

    districts: dict[str, DistrictLease] = Field(default_factory=dict)
    corridors: dict[str, CorridorLease] = Field(default_factory=dict)
    hard_occupancy: list[Box] = Field(default_factory=list)
    no_ai_boxes: list[Box] = Field(default_factory=list)
    human_tiles: list[tuple[int, int]] = Field(default_factory=list)
    human_margin: int = Field(default=2, ge=2)


def _port_on_exterior_edge(bounds: Box, port: ExternalPort) -> bool:
    """校验 ExternalPort.tile 严格位于领地外包矩形之外，且紧贴 port.edge 声明的外边。"""
    px, py = port.tile
    if bounds.contains_tile((px, py)):
        return False
    if port.edge == "N":
        return py == bounds.y0 - 1 and bounds.x0 <= px < bounds.x1
    if port.edge == "S":
        return py == bounds.y1 and bounds.x0 <= px < bounds.x1
    if port.edge == "W":
        return px == bounds.x0 - 1 and bounds.y0 <= py < bounds.y1
    if port.edge == "E":
        return px == bounds.x1 and bounds.y0 <= py < bounds.y1
    return False


class SpatialRegistry:
    """只读查询与不变式校验视图（变更必须经由 WorldStore.commit 事务）。"""

    def __init__(self, state: SpatialRegistryState, *, extra_human_tiles: Iterable[Tile] = ()) -> None:
        self.state = state
        self._extra_human_tiles: frozenset[Tile] = frozenset(extra_human_tiles)

    def _all_human_tiles(self, extra: Iterable[Tile] = ()) -> set[Tile]:
        return set(self.state.human_tiles) | set(self._extra_human_tiles) | set(extra)

    def query_obstacles(
        self,
        search_box: Box | None = None,
        *,
        exclude_districts: set[str] | None = None,
        ignore_corridors: set[str] | None = None,
        include_traversable: bool = False,
        include_player_margin: bool = True,
    ) -> list[Box]:
        """返回与 search_box 相交的全部空间障碍框（领地禁区、走廊、硬占用、[NO_AI]、玩家实体安全框）。"""
        ex_d = exclude_districts or set()
        ex_c = ignore_corridors or set()
        margin = max(2, self.state.human_margin)
        out: list[Box] = []

        def _push(box: Box) -> None:
            if search_box is None or box.overlaps(search_box):
                out.append(box)

        for did, lease in self.state.districts.items():
            if did in ex_d:
                continue
            if lease.allow_internal_traversal and not include_traversable:
                continue
            _push(lease.bounds)
        for cid, cor in self.state.corridors.items():
            if cid in ex_c:
                continue
            for b in cor.boxes:
                _push(b)
        for b in self.state.hard_occupancy:
            _push(b)
        for b in self.state.no_ai_boxes:
            _push(b)
        if include_player_margin:
            for hx, hy in self._all_human_tiles():
                _push(Box(x0=hx - margin, y0=hy - margin, x1=hx + margin + 1, y1=hy + margin + 1))
        return out

    def get_ports(
        self,
        *,
        district_id: str | None = None,
        kind: str | None = None,
        flow: str | None = None,
        resource: str | None = None,
    ) -> list[ExternalPort]:
        out: list[ExternalPort] = []
        for did, lease in self.state.districts.items():
            if district_id is not None and did != district_id:
                continue
            for p in lease.ports:
                if kind is not None and p.kind != kind:
                    continue
                if flow is not None and p.flow != flow:
                    continue
                if resource is not None and p.resource != resource:
                    continue
                out.append(p)
        return out

    def get_unconnected_ports(
        self,
        *,
        kind: str | None = None,
        flow: str | None = None,
        resource: str | None = None,
        district_id: str | None = None,
    ) -> list[ExternalPort]:
        return [
            p
            for p in self.get_ports(district_id=district_id, kind=kind, flow=flow, resource=resource)
            if not p.connected_by
        ]

    def find_free_box(
        self,
        width: int,
        height: int,
        anchor: tuple[int, int] = (0, 0),
        *,
        step: int = 16,
        max_rings: int = 40,
        pad: int = 6,
    ) -> Box | None:
        """围绕 anchor 全二维环形螺旋搜索一块不与任何已有领地/走廊/硬占用/[NO_AI]/玩家安全框重叠的固定矩形。"""
        if width <= 0 or height <= 0:
            raise ValueError(f"find_free_box 宽高必须为正整数，收到 {width}×{height}")
        if step <= 0:
            raise ValueError(f"find_free_box 步长必须为正整数，收到 {step}")
        obstacles = self.query_obstacles(include_traversable=True)
        ax, ay = int(anchor[0]), int(anchor[1])

        def _ok(cand: Box) -> bool:
            padded = cand.expanded(pad)
            return not any(padded.overlaps(ob) for ob in obstacles)

        first = Box(x0=ax, y0=ay, x1=ax + width, y1=ay + height)
        if _ok(first):
            return first

        for ring in range(1, max_rings + 1):
            ring_pts: list[tuple[int, int]] = []
            for ix in range(-ring, ring + 1):
                ring_pts.append((ix, -ring))
                ring_pts.append((ix, ring))
            for iy in range(-ring + 1, ring):
                ring_pts.append((ring, iy))
                ring_pts.append((-ring, iy))
            # 优先尝试更近的坐标（先四向正轴、再近轴、最后四角）
            ring_pts.sort(key=lambda pt: (pt[0] * pt[0] + pt[1] * pt[1], abs(pt[1]), abs(pt[0]), -pt[0], -pt[1]))
            for ix, iy in ring_pts:
                dx, dy = ix * step, iy * step
                cand = Box(x0=ax + dx, y0=ay + dy, x1=ax + dx + width, y1=ay + dy + height)
                if _ok(cand):
                    return cand
        return None

    def assert_no_overlap(
        self,
        *,
        extra_human_tiles: Iterable[Tile] = (),
        extra_no_ai: Iterable[Box] = (),
        human_margin: int | None = None,
        check_districts: set[str] | None = None,
        check_corridors: set[str] | None = None,
    ) -> None:
        """不变式一：领地零碰撞、端口外缘合法唯一、走廊零越界/零碰撞、严禁侵入硬占用/[NO_AI]/玩家安全边距。

        当传入 `check_districts` / `check_corridors`（例如事务增量校验）时，仅对新增或变更边界的领地/走廊
        校验观测性障碍（`hard_occupancy`、`no_ai_boxes`、`human_tiles`），避免玩家后续走入旧领地同步观测时
        锁死无关提交；同时领地间、走廊间、走廊侵入领地与端口合法性始终全量强制校验。
        """
        margin = max(2, self.state.human_margin if human_margin is None else human_margin)
        districts = list(self.state.districts.values())
        corridors = list(self.state.corridors.items())

        # 1. 领地间零重叠 + 领地尺寸合法 + 端口归属/唯一性/严格外缘校验
        seen_port_ids: set[str] = set()
        for i, da in enumerate(districts):
            if da.bounds.width <= 0 or da.bounds.height <= 0:
                raise SpatialInvariantError(f"领地 {da.district_id} 边界无效：{da.bounds.as_tuple()}")
            for db in districts[i + 1 :]:
                if da.bounds.overlaps(db.bounds):
                    raise SpatialInvariantError(
                        f"领地重叠：{da.district_id} {da.bounds.as_tuple()} 与 {db.district_id} {db.bounds.as_tuple()} 相交"
                    )
            for p in da.ports:
                if p.district_id != da.district_id:
                    raise SpatialInvariantError(
                        f"外部端口 {p.port_id} 归属不一致：声明 {p.district_id} != 宿主领地 {da.district_id}"
                    )
                if p.port_id in seen_port_ids:
                    raise SpatialInvariantError(f"外部端口 ID 重复：{p.port_id}")
                seen_port_ids.add(p.port_id)
                if not _port_on_exterior_edge(da.bounds, p):
                    raise SpatialInvariantError(
                        f"外部端口 {p.port_id} 坐标 {p.tile} 未落在领地 {da.district_id} {da.bounds.as_tuple()} 的外边 {p.edge} 外侧紧邻格"
                    )

        # 2. 走廊尺寸合法、严禁侵入不可穿越领地、不同走廊间零重叠
        for i, (cid, cor) in enumerate(corridors):
            for cb in cor.boxes:
                if cb.width <= 0 or cb.height <= 0:
                    raise SpatialInvariantError(f"走廊 {cid} 矩形无效：{cb.as_tuple()}")
                for d in districts:
                    if not d.allow_internal_traversal and cb.overlaps(d.bounds):
                        raise SpatialInvariantError(
                            f"外部走廊 {cid} 侵入了禁止穿越的领地 {d.district_id} {d.bounds.as_tuple()}"
                        )
            for cid2, cor2 in corridors[i + 1 :]:
                for cb1 in cor.boxes:
                    for cb2 in cor2.boxes:
                        if cb1.overlaps(cb2):
                            raise SpatialInvariantError(
                                f"走廊重叠：{cid} {cb1.as_tuple()} 与 {cid2} {cb2.as_tuple()} 相交"
                            )

        # 3. 观测性障碍校验范围（默认全量；增量事务只对新/变更边界的领地与走廊强检）
        d_to_check = districts if check_districts is None else [d for d in districts if d.district_id in check_districts]
        c_to_check = corridors if check_corridors is None else [(cid, cor) for cid, cor in corridors if cid in check_corridors]

        # 3a. 严禁侵入硬占用（hard_occupancy）
        if self.state.hard_occupancy:
            for d in d_to_check:
                for hb in self.state.hard_occupancy:
                    if d.bounds.overlaps(hb):
                        raise SpatialInvariantError(
                            f"领地 {d.district_id} {d.bounds.as_tuple()} 与硬占用区域 {hb.as_tuple()} 重叠"
                        )
            for cid, cor in c_to_check:
                for cb in cor.boxes:
                    for hb in self.state.hard_occupancy:
                        if cb.overlaps(hb):
                            raise SpatialInvariantError(
                                f"走廊 {cid} {cb.as_tuple()} 与硬占用区域 {hb.as_tuple()} 重叠"
                            )

        # 3b. 严禁侵入 [NO_AI]
        no_ai = list(self.state.no_ai_boxes) + list(extra_no_ai)
        if no_ai:
            for d in d_to_check:
                for nb in no_ai:
                    if d.bounds.overlaps(nb):
                        raise SpatialInvariantError(
                            f"领地 {d.district_id} {d.bounds.as_tuple()} 侵入 [NO_AI] 禁区 {nb.as_tuple()}"
                        )
            for cid, cor in c_to_check:
                for cb in cor.boxes:
                    for nb in no_ai:
                        if cb.overlaps(nb):
                            raise SpatialInvariantError(
                                f"走廊 {cid} {cb.as_tuple()} 侵入 [NO_AI] 禁区 {nb.as_tuple()}"
                            )

        # 3c. 严禁侵犯玩家实体及 human_margin >= 2
        humans = self._all_human_tiles(extra_human_tiles)
        if humans:
            for hx, hy in humans:
                hbox = Box(x0=hx - margin, y0=hy - margin, x1=hx + margin + 1, y1=hy + margin + 1)
                for d in d_to_check:
                    if d.bounds.overlaps(hbox):
                        raise SpatialInvariantError(
                            f"领地 {d.district_id} {d.bounds.as_tuple()} 侵犯玩家建筑 ({hx},{hy}) 安全边距 {margin} 格"
                        )
                for cid, cor in c_to_check:
                    for cb in cor.boxes:
                        if cb.overlaps(hbox):
                            raise SpatialInvariantError(
                                f"走廊 {cid} {cb.as_tuple()} 侵犯玩家建筑 ({hx},{hy}) 安全边距 {margin} 格"
                            )
