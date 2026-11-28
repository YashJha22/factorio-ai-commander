"""总线车道的实测余量：账面余量（计划供给 − 已接取料口的计划需求）在大工厂里会虚高——
产线按整台机器建、产能比计划大，下游没回压时（灌新延长的车道、出口没限速、装了插件）就满速取料，
账面上还有余量的车道其实早被西边的消费者吃光，东头新建的产线拿不到料。

实测办法：车道上的料全部来自汇入它的产线模块（FeedRec）。对这些模块里做这种物品的机器隔几秒采样几次状态，
出料堵住的那部分产能就是下游没拿走的量，也就是还能分出去的真余量；一直在满速干活说明产多少被吃多少，
真余量为 0；缺料说明供给本身不够。规划时每条车道的余量取 min(账面, 实测)。

测不了的车道保持账面：专用车道（规划器本来就不拿）、有外部来料的（西端送料、玩家 TAP）、
供料模块里找不到做这种物品的机器的（原矿直通车道）。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


EPS = 1e-6
CLASSES = ("w", "b", "s", "o")
NAMES = {"w": "满速干活", "b": "出料堵", "s": "缺料", "o": "其他"}


class LaneReal(BaseModel):
    index: int
    item: str
    book: float                       # 账面余量 = 供给 − 需求（≥ 0）
    spare: float | None = None        # 实测余量；None 表示测不了，按账面
    cap: float = 0.0                  # 供料机器的总产能（件/秒，按汇入比例分到这条车道）
    share: dict[str, float] = Field(default_factory=dict)   # 产能按状态的占比
    why: str = ""                     # 测不了的原因

    @property
    def used(self) -> float:
        """规划时用的余量。"""
        return self.book if self.spare is None else min(self.book, self.spare)

    def brief(self) -> dict[str, Any]:
        out: dict[str, Any] = {"lane": self.index, "item": self.item, "book": round(self.book, 3)}
        if self.spare is None:
            out["unmeasured"] = self.why
        else:
            out.update({"measured": round(self.spare, 3), "cap": round(self.cap, 3),
                        "status": {NAMES[k]: round(v, 2) for k, v in self.share.items() if v > 0.005}})
        return out


def _has_void_loop(m: Any) -> bool:
    """回收分拣枢纽带溢流销毁回路时，主回收机永不触发 full_output 且内嵌 void-recycler 会污染采样。"""
    if m is None:
        return False
    if int(m.info.get("void_recyclers") or 0) > 0:
        return True
    return any(e.role == "void-recycler" for e in m.entities)


def feed_boxes(state: Any) -> dict[str, tuple[float, float, float, float]]:
    """要采样的模块外框：所有汇入公用车道的产线模块（跳过带溢流销毁回路的回收枢纽，纯回收模块仅框住工作回收机）。"""
    mods = {m.id: m for m in state.modules}
    out: dict[str, tuple[float, float, float, float]] = {}
    keyed = {ln.index for ln in state.lanes if ln.key}
    for f in state.feeds:
        m = mods.get(f.module)
        if m is None or f.lane in keyed or _has_void_loop(m):
            continue
        if m.kind == "sa_scrap_recycler" or m.info.get("kind") == "sa_scrap_recycler":
            recs = [e for e in m.entities if e.role == "scrap-recycler"]
            if recs:
                out[m.id] = (
                    float(min(e.x for e in recs)),
                    float(min(e.y for e in recs)),
                    float(max(e.x + e.w for e in recs)),
                    float(max(e.y + e.h for e in recs)),
                )
                continue
        out[m.id] = (float(m.x), float(m.y), float(m.x + m.width), float(m.y + m.height))
    return out


def average(samples: list[dict[str, dict[str, dict[str, float]]]]) -> dict[str, dict[str, dict[str, float]]]:
    """多次采样（每次：模块 → 物品 → {cap, w, b, s, o}）取平均。某次没测到的模块/物品按 0 计。"""
    out: dict[str, dict[str, dict[str, float]]] = {}
    if not samples:
        return out
    n = len(samples)
    for smp in samples:
        for mid, items in smp.items():
            for it, v in items.items():
                acc = out.setdefault(mid, {}).setdefault(it, {"cap": 0.0, **{k: 0.0 for k in CLASSES}})
                for k in ("cap", *CLASSES):
                    acc[k] += float(v.get(k) or 0.0) / n
    return out


def lane_real(state: Any, flow: dict[str, dict[str, dict[str, float]]]) -> dict[int, LaneReal]:
    """每条公用车道的账面余量和实测余量。flow 是 average() 的结果。"""
    out: dict[int, LaneReal] = {}
    by_idx = {ln.index: ln for ln in state.lanes}
    mods = {m.id: m for m in state.modules}
    for ln in state.lanes:
        if ln.key:
            continue
        r = LaneReal(index=ln.index, item=ln.item, book=max(0.0, ln.supply - ln.demand))
        out[ln.index] = r
        feeds = [f for f in state.feeds if f.lane == ln.index]
        ext = ln.supply - sum(f.rate for f in feeds)
        if not feeds:
            r.why = "没有汇入的产线（外部来料）"
            continue
        if ext > 1e-3:
            r.why = f"有 {ext:.3g}/s 外部来料测不了"
            continue
        cap = 0.0
        acc = {k: 0.0 for k in CLASSES}
        bad = ""
        dead: list[str] = []
        for f in feeds:
            if _has_void_loop(mods.get(f.module)):
                bad = f"产线 {f.module} 带溢流销毁回路，按账面余量计"
                break
            v = flow.get(f.module, {}).get(ln.item)
            if not v or v.get("cap", 0.0) <= EPS:
                # 账本里有这条产线、游戏里找不到出料的机器（没建成 / 被拆 / 炉子从没开过工）：它对这条车道的供给是 0，
                # 不是“测不了”（实机 2026-11-28：主总线 48 座冶炼炉全是没燃料，按账面 15/s 规划，绿瓶区一块铁板都没有）
                dead.append(f.module)
                continue
            # 同一模块把同一物品汇进几条车道时按计划汇入速率分
            same = [g for g in state.feeds if g.module == f.module and g.lane in by_idx
                    and by_idx[g.lane].item == ln.item and not by_idx[g.lane].key]
            tot = sum(g.rate for g in same)
            k = f.rate / tot if tot > EPS else 1.0 / max(1, len(same))
            cap += v["cap"] * k
            for c in CLASSES:
                acc[c] += v.get(c, 0.0) * k
        if bad:
            r.why = bad
            continue
        if dead:
            r.why = f"产线 {'、'.join(dead)} 里没找到做 {ln.item} 的机器，按 0 供给计"
        r.cap = cap
        r.share = {c: acc[c] / cap for c in CLASSES} if cap > EPS else {}
        r.spare = acc["b"]
    return out


def lane_notes(real: dict[int, LaneReal], tol: float = 0.05) -> list[str]:
    """实测余量明显小于账面的车道（差 ≥ tol/s 或账面的 20%），给规划的提醒。"""
    out: list[str] = []
    for r in sorted(real.values(), key=lambda r: r.index):
        if r.spare is None or r.book - r.spare < max(1e-3, min(tol, r.book * 0.2)):
            continue
        st = "，".join(f"{NAMES[k]} {v:.0%}" for k, v in r.share.items() if v > 0.005)
        why = f"供料产能 {r.cap:.3g}/s：{st}" if r.cap > EPS else (r.why or "没有在出料的机器")
        out.append(f"车道 {r.index}（{r.item}）账面余量 {r.book:.3g}/s，实测 {r.spare:.3g}/s（{why}），按实测配料")
    return out
