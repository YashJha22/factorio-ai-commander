"""布局基础：实体模型、碰撞检查、传送带/机械臂物料流模拟、供电检查、ASCII 预览。

坐标约定：
- 布局内部一律用整数格子坐标，实体记左上角格子 (x, y) 与旋转后的宽高 (w, h)；
  y 向南增大，与游戏一致。只有导出给 Mod 时才换成中心点坐标。
- 方向用游戏的 16 方向枚举：北 0、东 4、南 8、西 12。

以下语义都在 2.1.24 实机上测过（阶段二探针）：
- 机械臂的方向指向“取料”一侧：朝北的机械臂从 (x, y-1) 取、放到 (x, y+1)；长臂伸两格。
- 地下传送带入口和出口的方向都等于物流方向；黄色地下带两端之间最多隔 4 格。
- 朝东的分流器占 (x, y) 与 (x, y+1) 两格；输出优先 "left" 走北侧，"right" 走南侧。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator
from typing import Literal

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData

N, E, S, W = 0, 4, 8, 12
DIRV: dict[int, tuple[int, int]] = {N: (0, -1), E: (1, 0), S: (0, 1), W: (-1, 0)}
OPPOSITE = {N: S, S: N, E: W, W: E}
ARROW = {N: "^", E: ">", S: "v", W: "<"}

BELTS = {"transport-belt", "fast-transport-belt", "express-transport-belt", "turbo-transport-belt"}
UNDERGROUNDS = {"underground-belt", "fast-underground-belt", "express-underground-belt", "turbo-underground-belt"}
SPLITTERS = {"splitter", "fast-splitter", "express-splitter", "turbo-splitter"}
INSERTERS = {"burner-inserter", "inserter", "long-handed-inserter", "fast-inserter", "bulk-inserter", "stack-inserter"}
POLES = {"small-electric-pole", "medium-electric-pole", "big-electric-pole", "substation"}
LOGISTIC_CHESTS = {
    "requester-chest",
    "passive-provider-chest",
    "active-provider-chest",
    "storage-chest",
    "buffer-chest",
}
CHESTS = {"wooden-chest", "iron-chest", "steel-chest", "infinity-chest"} | LOGISTIC_CHESTS
MACHINE_TYPES = {"assembling-machine", "furnace", "lab", "rocket-silo", "agricultural-tower", "captive-biter-spawner"}
SA_MACHINES = {
    "agricultural-tower", "captive-biter-spawner", "foundry", "electromagnetic-plant",
    "cryogenic-plant", "biochamber", "recycler", "crusher", "biolab", "big-mining-drill",
}
SA_CRAFTING_MACHINES = SA_MACHINES - {"big-mining-drill"}

Tile = tuple[int, int]


def add(t: Tile, d: int, k: int = 1) -> Tile:
    dx, dy = DIRV[d]
    return (t[0] + dx * k, t[1] + dy * k)


class MeterCfg(BaseModel):
    """出口限速器（令牌桶）的配置，挂在判断组合器上；坐标都是实体中心点（见 templates/meter.py）。"""

    item: str
    inc: int                     # 每 tick 加的额度
    s: int                       # 每件物品扣的额度
    cap: int                     # 桶上限：到这里清零（出口堵住时不攒额度）
    belt: tuple[float, float]    # 读数并受控的那格传送带
    const: tuple[float, float]   # 常量组合器
    mul: tuple[float, float]     # 算术组合器

    def moved(self, dx: int, dy: int) -> MeterCfg:
        return self.model_copy(update={k: (getattr(self, k)[0] + dx, getattr(self, k)[1] + dy)
                                       for k in ("belt", "const", "mul")})


class QuotaCfg(BaseModel):
    """定额放行（templates/meter.py place_quota）的配置，挂在判断组合器上；坐标都是实体中心点。
    产线里所有机械臂接一个红线网络：判断组合器当计数器（出料机械臂按脉冲读手上的产物，累加），
    常量组合器给定额 G，每个机械臂的条件是 产物计数 < G。"""

    item: str
    grant: int                                   # 初始定额（件）
    const: tuple[float, float]                   # 常量组合器
    gates: list[tuple[float, float]]             # 受控的机械臂（进料和出料都在内）
    reads: list[tuple[float, float]]             # 其中读手上产物（脉冲）的出料机械臂
    wires: list[tuple[tuple[float, float], tuple[float, float]]]   # 红线：两头的实体中心点

    def moved(self, dx: int, dy: int) -> QuotaCfg:
        def mv(p: tuple[float, float]) -> tuple[float, float]:
            return (p[0] + dx, p[1] + dy)
        return self.model_copy(update={"const": mv(self.const), "gates": [mv(p) for p in self.gates],
                                       "reads": [mv(p) for p in self.reads],
                                       "wires": [(mv(a), mv(b)) for a, b in self.wires]})


class Entity(BaseModel):
    name: str
    x: int
    y: int
    w: int = 1
    h: int = 1
    d: int = N
    recipe: str | None = None          # 组装机配方（会发给 Mod）
    smelts: str | None = None          # 熔炉预期产物（只用于离线检查，熔炉在游戏里按原料自动选配方）
    ug: Literal["input", "output"] | None = None
    in_prio: Literal["left", "right"] | None = None
    out_prio: Literal["left", "right"] | None = None
    filter: str | None = None
    margin: float | None = None
    # 电路启用条件（机械臂）：连红线到 (x, y) 格的传送带，带子持续读取，item 数量 ≥ n 才动
    gate: tuple[int, int, str, int] | None = None
    modules: list[str] | None = None    # 插件（按槽位顺序）
    meter: MeterCfg | None = None       # 出口限速器（只在判断组合器上）
    quota: QuotaCfg | None = None       # 定额放行（只在判断组合器上）
    bar: int | None = None              # 箱子限几格（满了机械臂就放不进，带子回压）
    ammo: tuple[str, int] | None = None   # 炮塔建好就装的弹药 (物品, 件数)
    fluid_in: str | None = None         # 需要流体的采矿机（如铀矿 sulfuric-acid，只用于离线流体检查，不发给 Mod）
    station: str | None = None          # 火车站名（backer_name）
    trains_limit: int | None = None     # 火车站列车数上限
    auto_launch: bool = False           # 原版发射井自动发卫星（send_to_orbit_automatically）
    spoil_priority: str | None = None   # 机械臂腐败优先级（"spoiled-first" / "fresh-first"）
    filters: list[str] | None = None    # 机械臂多物品过滤（Space Age / 2.1）
    quality: str | None = None          # 品质（Space Age，默认 None 不发送）
    priority_targets: list[str] | None = None   # 炮塔优先目标列表（太空平台小行星 / Gleba 巨步者）
    ignore_unprioritized: bool = False          # 炮塔是否忽略非优先目标
    # 2.1 物流网与通用电路扩展（Stage 2~4 共享契约）
    req: dict[str, int] | None = None           # 蓝箱/绿箱 2.1 logistic_sections 请求表 {item: count}
    trash_unreq: bool = False                   # 蓝箱自动清理未请求物品/腐败物 (trash_not_requested)
    lcond: tuple[str, str, int] | None = None   # 机械臂无线物流网启用条件 (item, comparator, count)
    circuit_limit: tuple[int, int, str, int] | None = None  # 电路限位 (src_x, src_y, signal, threshold)
    circuit: dict[str, object] | None = None    # 扩展电路/连线配置（站台动态限车、指令平台机器人统计、组合器算式等）
    role: str = ""

    def tiles(self) -> Iterator[Tile]:
        for dy in range(self.h):
            for dx in range(self.w):
                yield (self.x + dx, self.y + dy)

    @property
    def tile(self) -> Tile:
        return (self.x, self.y)

    def center(self) -> tuple[float, float]:
        return (self.x + self.w / 2, self.y + self.h / 2)

    def moved(self, dx: int, dy: int) -> Entity:
        upd: dict[str, object] = {"x": self.x + dx, "y": self.y + dy}
        if self.gate is not None:                     # 电路条件读的那一格跟着平移
            gx, gy, item, n = self.gate
            upd["gate"] = (gx + dx, gy + dy, item, n)
        if self.circuit_limit is not None:
            cx, cy, sig, val = self.circuit_limit
            upd["circuit_limit"] = (cx + dx, cy + dy, sig, val)
        if self.circuit is not None:
            cc = dict(self.circuit)
            if isinstance(cc.get("wires"), list):
                shifted_wires = []
                for pt in cc["wires"]:
                    if isinstance(pt, (list, tuple)) and len(pt) == 2:
                        shifted_wires.append([pt[0] + dx, pt[1] + dy])
                    else:
                        shifted_wires.append(pt)
                cc["wires"] = shifted_wires
            if isinstance(cc.get("src"), (list, tuple)) and len(cc["src"]) == 2:
                cc["src"] = [cc["src"][0] + dx, cc["src"][1] + dy]
            upd["circuit"] = cc
        if self.meter is not None:
            upd["meter"] = self.meter.moved(dx, dy)
        if self.quota is not None:
            upd["quota"] = self.quota.moved(dx, dy)
        return self.model_copy(update=upd)

    def to_spec(self) -> dict[str, object]:
        cx, cy = self.center()
        spec: dict[str, object] = {"n": self.name, "x": cx, "y": cy, "d": self.d}
        if self.recipe:
            spec["r"] = self.recipe
        if self.ug:
            spec["u"] = self.ug
        if self.in_prio:
            spec["ip"] = self.in_prio
        if self.out_prio:
            spec["op"] = self.out_prio
        if self.filter:
            spec["f"] = self.filter
        if self.margin is not None:
            spec["m"] = self.margin
        if self.gate is not None:
            gx, gy, item, n = self.gate
            spec["g"] = [gx + 0.5, gy + 0.5, item, n]
        if self.modules:
            spec["mo"] = list(self.modules)
        if self.bar is not None:
            spec["bar"] = self.bar
        if self.ammo is not None:
            spec["am"] = {"i": self.ammo[0], "n": int(self.ammo[1])}
        if self.meter is not None:
            m = self.meter
            spec["mt"] = {"i": m.item, "inc": m.inc, "s": m.s, "cap": m.cap,
                          "b": list(m.belt), "c": list(m.const), "a": list(m.mul)}
        if self.quota is not None:
            q = self.quota
            spec["qt"] = {"i": q.item, "g": q.grant, "c": list(q.const), "gates": [list(p) for p in q.gates],
                          "reads": [list(p) for p in q.reads], "w": [[list(a), list(b)] for a, b in q.wires]}
        if self.station:
            spec["st"] = self.station
        if self.trains_limit is not None:
            spec["tl"] = int(self.trains_limit)
        if self.auto_launch:
            spec["al"] = True
        if self.spoil_priority is not None:
            spec["sp"] = self.spoil_priority
        if self.filters is not None:
            spec["fs"] = list(self.filters)
        if self.quality is not None:
            spec["q"] = self.quality
        if self.priority_targets:
            spec["pt"] = list(self.priority_targets)
        if self.ignore_unprioritized:
            spec["iu"] = True
        if self.req:
            spec["rq"] = {str(k): int(v) for k, v in self.req.items()}
        if self.trash_unreq:
            spec["tu"] = True
        if self.lcond is not None:
            spec["lc"] = [str(self.lcond[0]), str(self.lcond[1]), int(self.lcond[2])]
        if self.circuit_limit is not None:
            clx, cly, sig, val = self.circuit_limit
            spec["cl"] = [clx + 0.5, cly + 0.5, str(sig), int(val)]
        if self.circuit:
            cc_out: dict[str, object] = dict(self.circuit)
            if isinstance(cc_out.get("wires"), list):
                wires_out = []
                for pt in cc_out["wires"]:
                    if isinstance(pt, (list, tuple)) and len(pt) == 2:
                        wx, wy = pt
                        wires_out.append([wx + 0.5 if isinstance(wx, int) else wx,
                                          wy + 0.5 if isinstance(wy, int) else wy])
                    else:
                        wires_out.append(pt)
                cc_out["wires"] = wires_out
            if isinstance(cc_out.get("src"), (list, tuple)) and len(cc_out["src"]) == 2:
                sx, sy = cc_out["src"]
                cc_out["src"] = [sx + 0.5 if isinstance(sx, int) else sx,
                                 sy + 0.5 if isinstance(sy, int) else sy]
            spec["cc"] = cc_out
        return spec


def make(data: GameData, name: str, x: int, y: int, d: int = N, **kw: object) -> Entity:
    """按游戏数据的尺寸造实体；东西朝向时宽高互换（分流器 2x1、锅炉 3x2、蒸汽机 3x5）。"""
    w, h = data.size_of(name)
    if d in (E, W):
        w, h = h, w
    return Entity(name=name, x=x, y=y, w=w, h=h, d=d, **kw)  # type: ignore[arg-type]


class Port(BaseModel):
    """布局与外界的接口。

    输入口：(x, y) 是布局里第一格传送带，物品要从 (x, y) 的反方向一格送进来。
    输出口：(x, y) 是布局里最后一格传送带，物品沿 d 方向流出到 (x, y)+d。
    """

    kind: Literal["in", "out"]
    items: list[str]
    x: int
    y: int
    d: int
    rate: float = 0.0
    name: str = ""
    split: dict[str, float] = Field(default_factory=dict)   # 混合口里各物品的速率（矿 + 煤）
    external: bool = False   # 输入口由外部（采矿送料）供料：总线上有同名车道也不从总线取

    def moved(self, dx: int, dy: int) -> Port:
        return self.model_copy(update={"x": self.x + dx, "y": self.y + dy})

    @property
    def tile(self) -> Tile:
        return (self.x, self.y)

    def outside(self) -> Tile:
        """输入口：外面送料的那一格；输出口：物品流出去的那一格。"""
        return add(self.tile, OPPOSITE[self.d]) if self.kind == "in" else add(self.tile, self.d)


class Layout(BaseModel):
    name: str = ""
    entities: list[Entity] = Field(default_factory=list)
    ports: list[Port] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    info: dict[str, object] = Field(default_factory=dict)

    # ---- 编辑 ----

    def add(self, e: Entity) -> Entity:
        self.entities.append(e)
        return e

    def place(self, data: GameData, name: str, x: int, y: int, d: int = N, **kw: object) -> Entity:
        return self.add(make(data, name, x, y, d, **kw))

    def belt_line(self, data: GameData, belt: str, tiles: Iterable[Tile], d: int, role: str = "") -> None:
        for (x, y) in tiles:
            self.place(data, belt, x, y, d, role=role)

    def merge(self, other: Layout, dx: int = 0, dy: int = 0, with_ports: bool = True) -> None:
        self.entities.extend(e.moved(dx, dy) for e in other.entities)
        if with_ports:
            self.ports.extend(p.moved(dx, dy) for p in other.ports)
        self.warnings.extend(other.warnings)

    def moved(self, dx: int, dy: int) -> Layout:
        out = Layout(name=self.name, warnings=list(self.warnings), info=dict(self.info))
        out.merge(self, dx, dy)
        out.warnings = list(self.warnings)
        return out

    def rotated(self, k: int) -> Layout:
        """整体顺时针转 k 个 90°（绕格子原点）：格 (x, y) → (-y-1, x)，方向 +4。

        刚体旋转，机械臂取放、地下带配对、分流器左右优先、锅炉/蒸汽机的管口相对关系都不变；
        东西朝向的实体宽高互换，和 make() 的约定一致。
        """
        k %= 4
        if k == 0:
            return self.model_copy(deep=True)
        out = self
        for _ in range(k):
            ents = []
            for e in out.entities:
                upd: dict[str, object] = {"x": -(e.y + e.h), "y": e.x, "w": e.h, "h": e.w, "d": (e.d + 4) % 16}
                if e.gate is not None:
                    gx, gy, item, n = e.gate
                    upd["gate"] = (-gy - 1, gx, item, n)
                if e.circuit_limit is not None:
                    clx, cly, sig, val = e.circuit_limit
                    upd["circuit_limit"] = (-cly - 1, clx, sig, val)
                if e.circuit is not None:
                    cc = dict(e.circuit)
                    if isinstance(cc.get("wires"), list):
                        rot_wires = []
                        for pt in cc["wires"]:
                            if isinstance(pt, (list, tuple)) and len(pt) == 2 and all(isinstance(v, int) for v in pt):
                                rot_wires.append([-pt[1] - 1, pt[0]])
                            else:
                                rot_wires.append(pt)
                        cc["wires"] = rot_wires
                    if isinstance(cc.get("src"), (list, tuple)) and len(cc["src"]) == 2 and all(isinstance(v, int) for v in cc["src"]):
                        cc["src"] = [-cc["src"][1] - 1, cc["src"][0]]
                    upd["circuit"] = cc
                if e.meter is not None or e.quota is not None:
                    raise ValueError("出口限速器是接总线后才加的，布局不能再旋转")
                ents.append(e.model_copy(update=upd))
            ports = [p.model_copy(update={"x": -p.y - 1, "y": p.x, "d": (p.d + 4) % 16}) for p in out.ports]
            out = Layout(name=out.name, entities=ents, ports=ports, warnings=list(out.warnings), info=dict(out.info))
        out.info["turn"] = k
        return out

    # ---- 查询 ----

    def bbox(self) -> tuple[int, int, int, int]:
        """(x0, y0, x1, y1)，右下角不含。空布局返回全 0。"""
        if not self.entities:
            return (0, 0, 0, 0)
        xs0 = min(e.x for e in self.entities)
        ys0 = min(e.y for e in self.entities)
        xs1 = max(e.x + e.w for e in self.entities)
        ys1 = max(e.y + e.h for e in self.entities)
        return (xs0, ys0, xs1, ys1)

    def size(self) -> tuple[int, int]:
        x0, y0, x1, y1 = self.bbox()
        return (x1 - x0, y1 - y0)

    def occupancy(self) -> dict[Tile, int]:
        occ: dict[Tile, int] = {}
        for i, e in enumerate(self.entities):
            for t in e.tiles():
                occ.setdefault(t, i)
        return occ

    def collisions(self) -> list[tuple[Tile, int, int]]:
        """包围盒重叠：同一格被两个实体占用。返回 (格子, 实体 a, 实体 b)。"""
        seen: dict[Tile, int] = {}
        out: list[tuple[Tile, int, int]] = []
        for i, e in enumerate(self.entities):
            for t in e.tiles():
                if t in seen:
                    out.append((t, seen[t], i))
                else:
                    seen[t] = i
        return out

    def count(self) -> dict[str, int]:
        c: dict[str, int] = defaultdict(int)
        for e in self.entities:
            c[e.name] += 1
        return dict(sorted(c.items()))

    def specs(self) -> list[dict[str, object]]:
        return [e.to_spec() for e in self.entities]

    def ascii(self, legend: bool = True, area: tuple[int, int, int, int] | None = None) -> str:
        return render_ascii(self, legend, area)


# ---------------------------------------------------------------------------
# ASCII 预览
# ---------------------------------------------------------------------------

MACHINE_CHAR = {
    "assembling-machine-1": "A", "assembling-machine-2": "A", "assembling-machine-3": "A",
    "stone-furnace": "F", "steel-furnace": "F", "electric-furnace": "F", "lab": "L",
    "boiler": "B", "steam-engine": "G", "offshore-pump": "P", "chemical-plant": "C", "oil-refinery": "R",
    "storage-tank": "T", "radar": "Q", "electric-mining-drill": "M", "burner-mining-drill": "M", "beacon": "K",
    "nuclear-reactor": "N", "heat-exchanger": "H", "steam-turbine": "G", "centrifuge": "C",
    # Space Age 建筑
    "foundry": "D", "electromagnetic-plant": "E", "cryogenic-plant": "Y", "biochamber": "O",
    "recycler": "X", "crusher": "U", "biolab": "L", "big-mining-drill": "M",
    "agricultural-tower": "T", "captive-biter-spawner": "W",
    "heating-tower": "H", "fusion-reactor": "N", "fusion-generator": "G",
    "lightning-rod": "Z", "lightning-collector": "Z",
    "roboport": "P",
}
SMALL_CHAR = {
    "inserter": "i", "fast-inserter": "f", "long-handed-inserter": "l", "burner-inserter": "b",
    "bulk-inserter": "k", "stack-inserter": "s",
    "small-electric-pole": "+", "medium-electric-pole": "+", "big-electric-pole": "#", "substation": "#",
    "wooden-chest": "c", "iron-chest": "c", "steel-chest": "c", "infinity-chest": "$",
    "requester-chest": "r", "passive-provider-chest": "p", "active-provider-chest": "a",
    "storage-chest": "y", "buffer-chest": "g",
    "pipe": "=", "pipe-to-ground": "%", "heat-pipe": "h",
}


def _recipe_code(name: str) -> str:
    codes = {
        "iron-gear-wheel": "g", "copper-cable": "w", "electronic-circuit": "e", "automation-science-pack": "r",
        "logistic-science-pack": "s", "inserter": "i", "transport-belt": "t", "iron-plate": "I", "copper-plate": "C",
        "steel-plate": "S", "stone-brick": "B",
    }
    return codes.get(name, name[0])


def render_ascii(lay: Layout, legend: bool = True, area: tuple[int, int, int, int] | None = None) -> str:
    x0, y0, x1, y1 = area or lay.bbox()
    for p in lay.ports:
        if area is None:
            x0, y0 = min(x0, p.x), min(y0, p.y)
            x1, y1 = max(x1, p.x + 1), max(y1, p.y + 1)
    grid = [["." for _ in range(x1 - x0)] for _ in range(y1 - y0)]

    def put(t: Tile, ch: str) -> None:
        if x0 <= t[0] < x1 and y0 <= t[1] < y1:
            grid[t[1] - y0][t[0] - x0] = ch

    used: dict[str, str] = {}
    for e in lay.entities:
        if e.name in BELTS:
            put(e.tile, ARROW[e.d])
        elif e.name in UNDERGROUNDS:
            ch = "D" if e.ug == "input" else "U"
            put(e.tile, ch)
            used[ch] = "地下带入口" if ch == "D" else "地下带出口"
        elif e.name in SPLITTERS:
            for t in e.tiles():
                put(t, "S")
            used["S"] = "分流器"
        elif e.name in SMALL_CHAR:
            for t in e.tiles():
                put(t, SMALL_CHAR[e.name])
            used[SMALL_CHAR[e.name]] = e.name
        else:
            ch = MACHINE_CHAR.get(e.name, "?")
            for t in e.tiles():
                put(t, ch)
            used[ch] = e.name
            r = e.recipe or e.smelts
            if r and e.w >= 2 and e.h >= 2:
                code = _recipe_code(r)
                put((e.x + e.w // 2, e.y + e.h // 2) if e.w == 3 else (e.x, e.y), code)
                used[f"{ch}:{code}"] = r
    lines = ["".join(r) for r in grid]
    if legend:
        lines.append("")
        lines.append("图例: ^>v< 传送带 | " + " | ".join(f"{k} {v}" for k, v in sorted(used.items())))
        lines.append(f"范围: x {x0}..{x1 - 1}, y {y0}..{y1 - 1}（{x1 - x0}x{y1 - y0}）")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 离线检查：地下带配对、物料流、机械臂、供电
# ---------------------------------------------------------------------------


class Issue(BaseModel):
    kind: str
    at: Tile | None = None
    detail: str = ""


class FlowReport(BaseModel):
    issues: list[Issue] = Field(default_factory=list)
    port_items: dict[str, list[str]] = Field(default_factory=dict)   # 输出口实际流出的物品
    machines_ok: int = 0
    machines_total: int = 0
    belt_items: dict[str, list[str]] = Field(default_factory=dict)   # "x,y" -> 物品（调试用）

    @property
    def ok(self) -> bool:
        return not self.issues


def _axis(d: int) -> int:
    return 0 if d in (E, W) else 1


def underground_pairs(lay: Layout, data: GameData) -> tuple[dict[int, int], list[Issue]]:
    """按游戏规则给地下带配对：入口沿方向找最近的同名地下带，必须是同向出口。

    途中遇到同名、同轴的其他地下带一律判为冲突（游戏里会被它截走或配错），模板必须避开。
    """
    ug_at: dict[Tile, int] = {}
    for i, e in enumerate(lay.entities):
        if e.name in UNDERGROUNDS:
            ug_at[e.tile] = i
    pairs: dict[int, int] = {}
    issues: list[Issue] = []
    paired_out: set[int] = set()
    for t, i in ug_at.items():
        e = lay.entities[i]
        if e.ug != "input":
            continue
        reach = data.undergrounds[e.name].max_distance
        found = None
        for k in range(1, reach + 1):
            j = ug_at.get(add(t, e.d, k))
            if j is None:
                continue
            o = lay.entities[j]
            if o.name != e.name or _axis(o.d) != _axis(e.d):
                continue
            if o.ug == "output" and o.d == e.d:
                found = j
            else:
                issues.append(Issue(kind="underground_blocked", at=t, detail=f"入口被 {o.tile} 的同名地下带挡住"))
                found = -1
            break
        if found is None:
            issues.append(Issue(kind="underground_unpaired", at=t, detail=f"{reach} 格内没有出口"))
        elif found >= 0:
            if found in paired_out:
                issues.append(Issue(kind="underground_shared", at=t, detail="两个入口配到同一个出口"))
            pairs[i] = found
            paired_out.add(found)
    for t, i in ug_at.items():
        if lay.entities[i].ug == "output" and i not in paired_out:
            issues.append(Issue(kind="underground_unpaired", at=t, detail="出口没有入口"))
    return pairs, issues


def inserter_tiles(e: Entity, data: GameData) -> tuple[Tile, Tile]:
    """(取料格, 放料格)。方向指向取料一侧。"""
    ins = data.inserter_of(e.name)
    reach = ins.reach if ins is not None else 1
    return add(e.tile, e.d, reach), add(e.tile, OPPOSITE[e.d], reach)


def machine_needs(e: Entity, data: GameData) -> tuple[set[str], set[str]]:
    """(需要的原料, 产出)。烧燃料的机器额外需要煤（生物室需要营养物）；核反应堆吃铀燃料棒出枯竭燃料棒。"""
    if e.name in ("lab", "biolab"):
        return set(), set()
    if e.name == "nuclear-reactor":
        return {"uranium-fuel-cell"}, {"depleted-uranium-fuel-cell"}
    if e.name == "fusion-reactor":
        return {"fusion-power-cell"}, set()
    if e.name == "agricultural-tower":
        crop = e.smelts or "yumako"
        seed = {"yumako": "yumako-seed", "jellynut": "jellynut-seed", "wood": "tree-seed"}.get(crop, "yumako-seed")
        return {seed}, {crop, "spoilage"}
    if e.name == "recycler" and not e.recipe and e.smelts and e.smelts in data.recipes:
        # Factorio 2.1 回收机二次逆向拆解：吃成品，返回原配方固体原料
        r = data.recipes[e.smelts]
        return {e.smelts}, {a.name for a in r.ingredients if a.type == "item"}
    rname = e.recipe or e.smelts
    if not rname:
        return set(), set()
    r = data.recipes[rname]
    need = {a.name for a in r.ingredients if a.type == "item"}
    if e.name == "rocket-silo" and e.auto_launch:
        need.add("satellite")
    m = data.machine_of(e.name)
    if m and m.energy == "burner":
        if "nutrients" in m.fuel_categories:
            need.add("nutrients")
        elif "food" in m.fuel_categories:
            need.add("bioflux")
        else:
            need.add("coal")
    return need, {a.name for a in r.products if a.type == "item"}


def _splitter_left(e: Entity) -> Tile:
    """分流器按朝向看左手边的那一格（和 2.1.24 游戏一致：朝北西格、朝东北格、朝南东格、朝西南格）。"""
    if e.d == N:
        return (e.x, e.y)
    if e.d == S:
        return (e.x + 1, e.y)
    if e.d == E:
        return (e.x, e.y)
    return (e.x, e.y + 1)


def simulate_flow(lay: Layout, data: GameData, external: dict[str, list[str]] | None = None) -> FlowReport:
    """离线物料流：从输入口出发，沿传送带、地下带、分流器、机械臂、机器传播物品集合，直到不再变化。

    只看“哪些物品能到哪里”，不算速率。查出：机器缺原料、机械臂取放格为空、输出口没东西或混入杂物。
    external: 额外的外部物品来源 {"x,y": [物品]}，用于把总线接口当作已知来源。
    """
    rep = FlowReport()
    occ = lay.occupancy()
    ents = lay.entities
    pairs, ug_issues = underground_pairs(lay, data)
    rep.issues.extend(ug_issues)

    def ent_at(t: Tile) -> Entity | None:
        i = occ.get(t)
        return ents[i] if i is not None else None

    belt_like = BELTS | UNDERGROUNDS | SPLITTERS
    items: dict[Tile, set[str]] = defaultdict(set)
    mach_in: dict[int, set[str]] = defaultdict(set)
    out_ports = {p.outside(): p for p in lay.ports if p.kind == "out"}
    port_got: dict[str, set[str]] = defaultdict(set)

    def accepts(src: Tile, d: int, dst: Tile) -> bool:
        """从 src 沿方向 d 推到 dst，dst 能不能接住。"""
        e = ent_at(dst)
        if e is None or e.name not in belt_like:
            return False
        if e.name in BELTS:
            return e.d != OPPOSITE[d]
        if e.name in UNDERGROUNDS:
            if e.ug == "input":
                return e.d != OPPOSITE[d]
            return e.d != d and e.d != OPPOSITE[d]  # 出口只能从侧面挤上去
        return e.d == d  # 分流器只能从背后进

    def outputs_of(t: Tile) -> list[Tile]:
        e = ent_at(t)
        if e is None:
            return []
        if e.name in BELTS:
            return [add(t, e.d)]
        if e.name in UNDERGROUNDS:
            if e.ug == "input":
                j = pairs.get(occ[t])
                return [ents[j].tile] if j is not None else []
            return [add(t, e.d)]
        if e.name in SPLITTERS:
            return [add(tt, e.d) for tt in e.tiles()]
        return []

    queue: list[Tile] = []
    for p in lay.ports:
        if p.kind == "in":
            items[p.tile] |= set(p.items)
            queue.append(p.tile)
    for key, its in (external or {}).items():
        x, y = (int(v) for v in key.split(","))
        items[(x, y)] |= set(its)
        queue.append((x, y))
    # 蓝箱/绿箱物流请求自动作为离线物料流来源，便于校验 Bot 单元与商业街
    for e in ents:
        if e.req and e.name in LOGISTIC_CHESTS:
            items[e.tile] |= set(e.req.keys())
            queue.append(e.tile)

    inserters = [(i, e) for i, e in enumerate(ents) if e.name in INSERTERS]
    machines = {i: e for i, e in enumerate(ents)
                if ((m := data.machine_of(e.name)) is not None and m.type in MACHINE_TYPES)
                or e.name in ("lab", "biolab", "nuclear-reactor")
                or (e.name in SA_CRAFTING_MACHINES and bool(e.recipe or e.smelts))}

    changed = True
    while changed:
        changed = False
        # 传送带传播
        while queue:
            t = queue.pop()
            e = ent_at(t)
            if e is None:
                continue
            src_items = items[t]
            # 分流器两格共享物品；带 filter + out_prio 时过滤物品只从优先侧出、其余只从另一侧出
            if e.name in SPLITTERS:
                for tt in e.tiles():
                    if not src_items <= items[tt]:
                        items[tt] |= src_items
                        queue.append(tt)
                left_t = _splitter_left(e)
                filt_t = (left_t if e.out_prio == "left" else next(tt for tt in e.tiles() if tt != left_t)) \
                    if (e.filter and e.out_prio in ("left", "right")) else None
                for tt in e.tiles():
                    nt = add(tt, e.d)
                    push = src_items
                    if filt_t is not None and e.filter:
                        push = (src_items & {e.filter}) if tt == filt_t else (src_items - {e.filter})
                    if not push:
                        continue
                    ok = accepts(tt, e.d, nt)
                    if nt in out_ports and ent_at(nt) is None:
                        port_got[out_ports[nt].name or f"{nt}"] |= push
                    if ok and not push <= items[nt]:
                        items[nt] |= push
                        queue.append(nt)
                continue
            for nt in outputs_of(t):
                d = e.d
                if e.name in UNDERGROUNDS and e.ug == "input":
                    ok = True  # 地下配对已查过
                else:
                    ok = accepts(t, d, nt)
                if nt in out_ports and ent_at(nt) is None:
                    port_got[out_ports[nt].name or f"{nt}"] |= src_items
                if ok and not src_items <= items[nt]:
                    items[nt] |= src_items
                    queue.append(nt)
        # 机械臂与机器
        for _, ins in inserters:
            pick, drop = inserter_tiles(ins, data)
            pe, de = ent_at(pick), ent_at(drop)
            if pe is None or de is None:
                continue
            if pe.name in belt_like or pe.name in CHESTS:
                avail = items[pick]
            elif occ[pick] in machines and pe.name in ("lab", "biolab"):
                avail = set(mach_in[occ[pick]])          # 研究中心链：机械臂把前一台的包递给下一台
            elif occ[pick] in machines:
                avail = machine_needs(pe, data)[1] if machine_needs(pe, data)[0] <= mach_in[occ[pick]] else set()
            else:
                avail = set()
            if ins.filters:
                avail = avail & set(ins.filters)
            elif ins.filter:
                avail = avail & {ins.filter}
            if not avail:
                continue
            di = occ[drop]
            if di in machines:
                need = machine_needs(de, data)[0] if de.name not in ("lab", "biolab") else set(data.lab_inputs)
                got = avail & need
                if not got <= mach_in[di]:
                    mach_in[di] |= got
                    changed = True
            elif de.name in belt_like or de.name in CHESTS:
                if not avail <= items[drop]:
                    items[drop] |= avail
                    queue.append(drop)
                    changed = True
        # 回收机前口直落：无需出料机械臂，直接将拆解产物吐到朝向正前方的传送带/箱子格
        for mi, m in machines.items():
            if m.name != "recycler":
                continue
            need, out_items = machine_needs(m, data)
            if not out_items or not need <= mach_in[mi]:
                continue
            if m.d == S:
                mouths = [(m.x, m.y + m.h), (m.x + m.w - 1, m.y + m.h)]
            elif m.d == N:
                mouths = [(m.x, m.y - 1), (m.x + m.w - 1, m.y - 1)]
            elif m.d == E:
                mouths = [(m.x + m.w, m.y), (m.x + m.w, m.y + m.h - 1)]
            else:
                mouths = [(m.x - 1, m.y), (m.x - 1, m.y + m.h - 1)]
            for mt in mouths:
                me = ent_at(mt)
                if me is not None and (me.name in belt_like or me.name in CHESTS):
                    if not out_items <= items[mt]:
                        items[mt] |= out_items
                        queue.append(mt)
                        changed = True
                    break

    # 结论
    for _, ins in inserters:
        pick, drop = inserter_tiles(ins, data)
        if ent_at(pick) is None:
            rep.issues.append(Issue(kind="inserter_pick_empty", at=ins.tile, detail=f"取料格 {pick} 没有东西"))
        if ent_at(drop) is None:
            rep.issues.append(Issue(kind="inserter_drop_empty", at=ins.tile, detail=f"放料格 {drop} 没有东西"))
    for i, m in machines.items():
        if m.name in ("lab", "biolab"):
            rep.machines_total += 1
            if mach_in[i]:
                rep.machines_ok += 1
            else:
                rep.issues.append(Issue(kind="machine_starved", at=m.tile, detail="研究中心收不到科技包"))
            continue
        need, _ = machine_needs(m, data)
        rep.machines_total += 1
        if need <= mach_in[i]:
            rep.machines_ok += 1
        else:
            rep.issues.append(Issue(kind="machine_starved", at=m.tile,
                                    detail=f"{m.recipe or m.smelts} 缺 {sorted(need - mach_in[i])}"))
    for p in lay.ports:
        if p.kind != "out" or (p.external and all(data.is_fluid(i) for i in p.items)):
            continue
        got = port_got.get(p.name or f"{p.outside()}", set())
        rep.port_items[p.name] = sorted(got)
        if not set(p.items) <= got:
            rep.issues.append(Issue(kind="port_missing", at=p.tile, detail=f"输出口 {p.name} 应出 {p.items}，实际 {sorted(got)}"))
        extra = got - set(p.items)
        if extra:
            rep.issues.append(Issue(kind="port_polluted", at=p.tile, detail=f"输出口 {p.name} 混入 {sorted(extra)}"))
    rep.belt_items = {f"{t[0]},{t[1]}": sorted(v) for t, v in items.items() if v}
    return rep


class PowerReport(BaseModel):
    unpowered: list[Tile] = Field(default_factory=list)
    poles: int = 0
    components: int = 0

    @property
    def ok(self) -> bool:
        return not self.unpowered and self.components <= 1


def check_power(lay: Layout, data: GameData, extra_poles: list[Entity] | None = None) -> PowerReport:
    """供电：每个用电实体的格子盒与某根电线杆的供电范围有正面积重叠；所有电线杆连成一张网。

    电线杆供电范围边界都落在整数格线上（1x1 杆中心 x.5 ± 2.5/3.5，2x2 杆中心整数 ± 2/9），
    所以用格子盒判断与游戏用碰撞盒判断结果一致。
    """
    poles = [e for e in lay.entities if e.name in POLES] + list(extra_poles or [])
    rep = PowerReport(poles=len(poles))
    areas = []
    for p in poles:
        cx, cy = p.center()
        s = data.poles[p.name].supply_distance
        areas.append((cx - s, cy - s, cx + s, cy + s))
    for e in lay.entities:
        if not data.is_electric(e.name):
            continue
        ex0, ey0, ex1, ey1 = e.x, e.y, e.x + e.w, e.y + e.h
        if not any(max(ex0, a[0]) < min(ex1, a[2]) and max(ey0, a[1]) < min(ey1, a[3]) for a in areas):
            rep.unpowered.append(e.tile)
    # 连通分量
    parent = list(range(len(poles)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(poles)):
        ci = poles[i].center()
        for j in range(i + 1, len(poles)):
            cj = poles[j].center()
            reach = min(data.poles[poles[i].name].wire_distance, data.poles[poles[j].name].wire_distance)
            if (ci[0] - cj[0]) ** 2 + (ci[1] - cj[1]) ** 2 <= reach * reach + 1e-9:
                parent[find(i)] = find(j)
    rep.components = len({find(i) for i in range(len(poles))}) if poles else 0
    return rep


def place_poles_along(lay: Layout, data: GameData, tiles: list[Tile], pole: str = "small-electric-pole",
                      max_gap: float | None = None) -> list[Entity]:
    """在候选格子里按顺序挑空位放电线杆，相邻两根距离不超过电线长度。用于走廊/总线供电主干。"""
    occ = lay.occupancy()
    reach = max_gap or data.poles[pole].wire_distance
    placed: list[Entity] = []
    free = [t for t in tiles if t not in occ]
    last: Tile | None = None
    for k, t in enumerate(free):
        if last is None:
            placed.append(lay.place(data, pole, t[0], t[1], role="power"))
            last = t
            continue
        nxt = free[k + 1] if k + 1 < len(free) else None
        dist_next = ((nxt[0] - last[0]) ** 2 + (nxt[1] - last[1]) ** 2) ** 0.5 if nxt else None
        if dist_next is None or dist_next > reach:
            placed.append(lay.place(data, pole, t[0], t[1], role="power"))
            last = t
    return placed
