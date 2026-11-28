"""出口限速器（令牌桶）：计划最终产物的出口按计划产率放行，上游就不会按机器满速截走共用车道的料。

为什么要：模块按机器产能拿料（台数取整、升级换代都会超出计划），总线取料口又是上游优先；最终产物出口
一直被拿走时（玩家消耗、清带），整条链按机器满速跑，同一条车道上更下游的模块就断料。
2026-11-24 实机对照：钢筋混凝土按 1.0/s 取走时混凝土稳在 2.0/s、下游炼油厂有料；不限量取走时混凝土满速 2.5/s，
石砖被截光、炼油厂停。只给最终产物出口限速就够了：中间产物车道有回压，稳态下全链按计划产率走。

电路（四个实体一个红线网络，2.1.24 实测可用，见 Mod builder.lua 的 B.apply_meter）：
- 出口那格传送带：按脉冲读进入的物品，信号 T > 0 才动；
- 常量组合器：T = inc（每 tick 加的额度）；
- 算术组合器：物品数 × (−s) → T（每进一件扣 s）；
- 判断组合器（输入输出短接当累加器）：T < cap 时原样输出 T，到 cap 清零（出口堵住时不攒额度，不会事后猛冲）。
长期平均放行 inc·60/s 件每秒；放行时桶可以透支，欠的额度后面慢慢补，所以平均产率是精确的。

摆放：判断、算术组合器各占 1x2（朝北），常量组合器 1x1，都放在模块自己的外框里的空格上（不挤占走廊和槽位间隙），
离受控的传送带不超过电路线长度；判断/算术要用电，现有电线杆够不着时在空格上补一根小电线杆。

定额放行（place_quota）：给太空平台补给站这种“要几件”的需求用，按件数放行，不按产率。
令牌桶按产率放行时，清单只要 1 台电炉、按 1 小时配速就是 1 小时才放 1 台；机器却满速做，
出口前的带子攒满（2026-11-24 实机：做了 61 台、55 台堵在出口前）。定额放行把产线里所有机械臂
（进料、出料）接进一个红线网络：判断组合器当计数器，出料机械臂按脉冲读手上的产物累加；
常量组合器给定额 G（signal-G）；每个机械臂的条件是 产物计数 < G。放够 G 件进料和出料一起停，
机器里只剩手上那一两份料（2.1.24 实测：只停出料机械臂的话，电炉组装机还会接着做到机器里攒 16 台才停）。
以后要更多（再建一座平台）由指挥官加定额（Mod 的 quota_add）。
"""

from __future__ import annotations

import math
from collections.abc import Callable

from server.rules.gamedata import GameData
from server.geometry.templates.base import BELTS, UNDERGROUNDS, N, Entity, Layout, MeterCfg, QuotaCfg, Tile, add, make, underground_pairs

DECIDER = "decider-combinator"
ARITH = "arithmetic-combinator"
CONST = "constant-combinator"
COMBINATORS = (DECIDER, ARITH, CONST)
SIGNAL = "signal-T"
WIRE = 9.0           # 2.1.24 实测：传送带、组合器的电路线最远 9 格
S = 600_000          # 每件物品扣的额度；inc = 产率 × S / 60
CAP_ITEMS = 5        # 桶上限（件）


def meter_inc(rate: float) -> int:
    return max(1, round(rate * S / 60))


def meter_rate(inc: int) -> float:
    """限速器实际放行的产率（件/秒）。"""
    return inc * 60 / S


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _box(e: Entity) -> tuple[int, int, int, int]:
    return (e.x, e.y, e.x + e.w, e.y + e.h)


def _covers(p: Entity, box: tuple[int, int, int, int], data: GameData) -> bool:
    sd = data.poles[p.name].supply_distance
    cx, cy = p.center()
    return box[0] < cx + sd and box[2] > cx - sd and box[1] < cy + sd and box[3] > cy - sd


def place_meter(data: GameData, occ: set[Tile], poles: list[Entity], belt: Tile, item: str, rate: float,
                box: tuple[int, int, int, int], pole: str) -> list[Entity] | None:
    """在 box = [x0, x1) × [y0, y1) 里的空格（不在 occ 里）摆一套限速器，受控传送带在 belt 格。

    返回 [判断, 算术, 常量(, 补的电线杆)]，判断组合器上挂 MeterCfg；摆不下返回 None。
    poles 是现有电线杆（判断供电和补杆能不能接上）。"""
    x0, y0, x1, y1 = box

    def free(t: Tile) -> bool:
        return x0 <= t[0] < x1 and y0 <= t[1] < y1 and t not in occ

    bc = (belt[0] + 0.5, belt[1] + 0.5)
    cands = sorted(((x, y) for x in range(x0, x1) for y in range(y0, y1 - 1) if free((x, y)) and free((x, y + 1))),
                   key=lambda t: (_dist(bc, (t[0] + 0.5, t[1] + 1.0)), t))
    spec = data.poles[pole]
    for dx, dy in cands:
        if _dist(bc, (dx + 0.5, dy + 1.0)) > WIRE:
            break
        used = {(dx, dy), (dx, dy + 1)}
        for ax, ay in ((dx + 1, dy), (dx - 1, dy), (dx, dy + 2), (dx, dy - 2)):
            at = {(ax, ay), (ax, ay + 1)}
            if any(not free(t) or t in used for t in at):
                continue
            u2 = used | at
            acen = (ax + 0.5, ay + 1.0)
            cs = sorted(((x, y) for x in range(min(dx, ax) - 1, max(dx, ax) + 2)
                         for y in range(min(dy, ay) - 1, max(dy, ay) + 3) if free((x, y)) and (x, y) not in u2),
                        key=lambda t: (_dist((t[0] + 0.5, t[1] + 0.5), acen), t))
            if not cs:
                continue
            c = cs[0]
            d_ent = make(data, DECIDER, dx, dy, N, role="meter")
            a_ent = make(data, ARITH, ax, ay, N, role="meter")
            c_ent = make(data, CONST, c[0], c[1], N, role="meter")
            need = [_box(e) for e in (d_ent, a_ent) if not any(_covers(p, _box(e), data) for p in poles)]
            extra: list[Entity] = []
            if need:
                taken = u2 | {c}
                pc = sorted(((x, y) for x in range(x0, x1) for y in range(y0, y1)
                             if free((x, y)) and (x, y) not in taken),
                            key=lambda t: (_dist((t[0] + 0.5, t[1] + 0.5), (dx + 0.5, dy + 1.0)), t))
                for t in pc:
                    p = make(data, pole, t[0], t[1], N, role="meter")
                    if not all(_covers(p, b, data) for b in need):
                        continue
                    pcen = p.center()
                    if any(_dist(pcen, q.center()) <= min(spec.wire_distance, data.poles[q.name].wire_distance) + 1e-9
                           for q in poles):
                        extra = [p]
                        break
                if not extra:
                    continue
            cfg = MeterCfg(item=item, inc=meter_inc(rate), s=S, cap=CAP_ITEMS * S, belt=bc,
                           const=c_ent.center(), mul=a_ent.center())
            return [d_ent.model_copy(update={"meter": cfg}), a_ent, c_ent] + extra
    return None


def _pole_for(data: GameData, free: Callable[[Tile], bool], box: tuple[int, int, int, int], taken: set[Tile],
              need: list[tuple[int, int, int, int]], near: tuple[float, float], poles: list[Entity],
              pole: str) -> list[Entity] | None:
    """need 里的外框（要用电的组合器）没有现有电线杆覆盖时，在 box 的空格上补一根能接上现有电网的电线杆。
    都已覆盖返回 []；补不上返回 None。"""
    need = [b for b in need if not any(_covers(p, b, data) for p in poles)]
    if not need:
        return []
    spec = data.poles[pole]
    x0, y0, x1, y1 = box
    pc = sorted(((x, y) for x in range(x0, x1) for y in range(y0, y1) if free((x, y)) and (x, y) not in taken),
                key=lambda t: (_dist((t[0] + 0.5, t[1] + 0.5), near), t))
    for t in pc:
        p = make(data, pole, t[0], t[1], N, role="meter")
        if not all(_covers(p, b, data) for b in need):
            continue
        pcen = p.center()
        if any(_dist(pcen, q.center()) <= min(spec.wire_distance, data.poles[q.name].wire_distance) + 1e-9
               for q in poles):
            return [p]
    return None


def _tree(nodes: list[tuple[float, float]], root: int) -> list[tuple[int, int]] | None:
    """电路线够得着（中心距 ≤ WIRE）的节点连成一棵树（从 root 广度优先）；连不通返回 None。"""
    seen = {root}
    edges: list[tuple[int, int]] = []
    queue = [root]
    while queue:
        a = queue.pop(0)
        near = sorted((b for b in range(len(nodes)) if b not in seen and _dist(nodes[a], nodes[b]) <= WIRE),
                      key=lambda b: _dist(nodes[a], nodes[b]))
        for b in near:
            if b in seen:
                continue
            seen.add(b)
            edges.append((a, b))
            queue.append(b)
    return edges if len(seen) == len(nodes) else None


def place_quota(data: GameData, occ: set[Tile], poles: list[Entity], gates: list[Entity], reads: list[Entity],
                item: str, grant: int, box: tuple[int, int, int, int], pole: str) -> list[Entity] | None:
    """在 box 里的空格摆定额放行的判断组合器（1x2）和常量组合器，所有 gates（机械臂）用红线连成一张网。
    reads 是 gates 里把产物放上带子的出料机械臂（读手上的产物计数）。
    返回 [判断(挂 QuotaCfg), 常量(, 补的电线杆)]；连不通或摆不下返回 None。"""
    if not gates or not reads:
        return None
    x0, y0, x1, y1 = box

    def free(t: Tile) -> bool:
        return x0 <= t[0] < x1 and y0 <= t[1] < y1 and t not in occ

    gc = [g.center() for g in gates]
    rc = [r.center() for r in reads]
    # 判断组合器离出料机械臂越近越好（计数脉冲的线最短）
    cands = sorted(((x, y) for x in range(x0, x1) for y in range(y0, y1 - 1) if free((x, y)) and free((x, y + 1))),
                   key=lambda t: (min(_dist((t[0] + 0.5, t[1] + 1.0), r) for r in rc), t))
    for dx, dy in cands:
        dcen = (dx + 0.5, dy + 1.0)
        if min(_dist(dcen, g) for g in gc) > WIRE:
            continue
        used = {(dx, dy), (dx, dy + 1)}
        cs = sorted(((x, y) for x in range(dx - 2, dx + 3) for y in range(dy - 2, dy + 4)
                     if free((x, y)) and (x, y) not in used),
                    key=lambda t: (_dist((t[0] + 0.5, t[1] + 0.5), dcen), t))
        if not cs:
            continue
        c = cs[0]
        ccen = (c[0] + 0.5, c[1] + 0.5)
        nodes = [dcen, ccen] + gc
        edges = _tree(nodes, 0)
        if edges is None:
            continue
        d_ent = make(data, DECIDER, dx, dy, N, role="meter")
        c_ent = make(data, CONST, c[0], c[1], N, role="meter")
        extra = _pole_for(data, free, box, used | {c}, [_box(d_ent)], dcen, poles, pole)
        if extra is None:
            continue
        cfg = QuotaCfg(item=item, grant=max(0, int(grant)), const=ccen, gates=gc, reads=rc,
                       wires=[(nodes[a], nodes[b]) for a, b in edges])
        return [d_ent.model_copy(update={"quota": cfg}), c_ent] + extra
    return None


LANE_TILE_ITEMS = 8      # 一格直传送带两侧共能停 8 件（2.1.24 每侧 4 件，各档传送带一样）


def belt_trap(lay: Layout, item: str, data: GameData) -> int:
    """模块里送 item 的输入带在最后一个取料格之后还有几格（带子在那里到头）× 每格件数：这些格子上的货机械臂够不着。
    按产率供料时带子是满的看不出来；按件数刚好放够时，最后几件停在死角里，消费者永远差这几件
    （2026-11-24 实机：起步包要 60 块地基，放了 60 块，4 块停在机械臂够不着的末端格）。"""
    at: dict[Tile, Entity] = {}
    for e in lay.entities:
        for t in e.tiles():
            at[t] = e
    pairs, _ = underground_pairs(lay, data)
    idx = {id(e): i for i, e in enumerate(lay.entities)}
    picks: set[Tile] = set()
    for e in lay.entities:
        ins_spec = data.inserter_of(e.name)
        if ins_spec is not None:
            picks.add(add(e.tile, e.d, ins_spec.reach))
    worst = 0
    for p in lay.ports:
        if p.kind != "in" or p.items != [item]:
            continue
        seq: list[Tile] = []
        t: Tile | None = p.tile
        seen: set[Tile] = set()
        while t is not None and t not in seen:
            e = at.get(t)
            if e is None or (e.name not in BELTS and e.name not in UNDERGROUNDS):
                break
            seen.add(t)
            seq.append(t)
            if e.name in UNDERGROUNDS and e.ug == "input":
                j = pairs.get(idx[id(e)])
                t = lay.entities[j].tile if j is not None else None
                continue
            nxt = add(t, e.d)
            ne = at.get(nxt)
            # 侧挤进别的带、拐进别的方向都接着走；对面朝回来的带停
            if ne is None or (ne.name in BELTS and add(nxt, ne.d) == t):
                break
            t = nxt
        last = max((i for i, x in enumerate(seq) if x in picks), default=None)
        if last is not None:
            worst = max(worst, (len(seq) - 1 - last) * LANE_TILE_ITEMS)
    return worst
