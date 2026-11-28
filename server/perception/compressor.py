"""把全图状态压成 500 Token 以内的极简 JSON 仪表盘。

原则：
- 键名和值都用 ASCII 短写（中文更费 Token），数值取整或保留 1~2 位；
- 先放最要紧的（科技、电力、任务、事件、总线），产能和角色排后；
- 超预算时按固定顺序逐项截断（确定性），最后一定不超过预算。

Token 估算偏保守：ASCII 每 3 个字符算 1 个，非 ASCII 每个字符算 2 个。
"""

from __future__ import annotations

import json
import math
from typing import Any

from pydantic import BaseModel, Field



def estimate_tokens(obj: Any) -> int:
    s = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    ascii_n = sum(1 for ch in s if ord(ch) < 128)
    return math.ceil(ascii_n / 3) + 2 * (len(s) - ascii_n)


def _short(item: str) -> str:
    """常见物品缩写，其余原样。"""
    return SHORT.get(item, item)


SHORT: dict[str, str] = {
    "iron-plate": "fe", "copper-plate": "cu", "steel-plate": "steel", "stone-brick": "brick",
    "iron-gear-wheel": "gear", "electronic-circuit": "gc", "advanced-circuit": "rc", "processing-unit": "bc",
    "copper-cable": "cable", "automation-science-pack": "red", "logistic-science-pack": "green",
    "military-science-pack": "mil", "chemical-science-pack": "blue", "production-science-pack": "purple",
    "utility-science-pack": "yellow", "space-science-pack": "space",
    "metallurgic-science-pack": "meta", "electromagnetic-science-pack": "em",
    "agricultural-science-pack": "agri", "cryogenic-science-pack": "cryo",
    "promethium-science-pack": "prom",
    "tungsten-plate": "W", "tungsten-carbide": "WC", "holmium-plate": "Ho",
    "tungsten-ore": "W-ore", "holmium-ore": "Ho-ore", "calcite": "calc",
    "superconductor": "sc", "supercapacitor": "scap", "bioflux": "bf",
    "carbon-fiber": "cf", "lithium-plate": "Li", "quantum-processor": "qp",
    "spoilage": "spoil", "nutrients": "nut", "biter-egg": "b-egg", "pentapod-egg": "p-egg",
    "plastic-bar": "plastic", "iron-ore": "fe-ore", "copper-ore": "cu-ore",
    "transport-belt": "belt", "turbo-transport-belt": "t-belt",
    "inserter": "ins", "stack-inserter": "s-ins",
    "foundry": "fnd", "electromagnetic-plant": "emp", "biochamber": "bio",
    "cryogenic-plant": "cryo-p", "big-mining-drill": "bmd", "agricultural-tower": "ag",
    "tesla-turret": "tesla", "rocket-turret": "rkt-t", "railgun-turret": "rg-t",
    "heating-tower": "ht", "fusion-reactor": "f-rx", "fusion-generator": "f-gen",
    "lightning-collector": "l-col", "space-platform-foundation": "spf",
    "ice-platform": "ice-p", "foundation": "found",
}


class DashInput(BaseModel):
    """压缩器的输入：Mod get_state 的原始返回 + 总线状态 + 事件监听器摘要 + 计划摘要。"""

    state: dict[str, Any]
    bus: Any = None
    events: dict[str, Any] = Field(default_factory=dict)     # {"pending": n, "wake": [...类型]}
    plans: list[dict[str, Any]] = Field(default_factory=list)  # [{"id","product","done","total","next"}]


def _game_time(tick: int) -> str:
    m = tick // 3600
    return f"{m // 60}h{m % 60:02d}"


def build_dashboard(inp: DashInput, budget: int = 500) -> dict[str, Any]:
    st = inp.state
    d: dict[str, Any] = {"t": _game_time(int(st.get("tick", 0)))}
    if st.get("surface") and str(st.get("surface")) != "nauvis":
        d["surf"] = str(st["surface"])
    if st.get("players") is not None:
        d["pl"] = st["players"]

    res = st.get("research") or {}
    r: dict[str, Any] = {}
    if res.get("current"):
        r["cur"] = res["current"]
        if res.get("progress") is not None:
            r["pct"] = round(float(res["progress"]) * 100)
    q = res.get("queue") or []
    if isinstance(q, list) and q:
        r["q"] = q[:3]
    if res.get("researched") is not None:
        r["n"] = res["researched"]
    d["res"] = r or "idle"

    pw = st.get("power") or {}
    nets = pw.get("networks") or []
    if isinstance(nets, list) and nets:
        d["pwr"] = {"sat": round(float(pw.get("satisfaction", 1)) * 100), "nets": len(nets),
                    "low": sum(1 for n in nets if float(n.get("satisfaction", 1)) < 0.85)}
    else:
        d["pwr"] = "none"

    jobs = st.get("jobs") or []
    if isinstance(jobs, list) and jobs:
        jl = []
        for j in jobs[-6:]:
            c = j.get("counts") or {}
            done = int(c.get("done", 0)) + int(c.get("exists", 0))
            row: list[Any] = [j.get("id"), j.get("state"), f"{done}/{j.get('total', 0)}"]
            miss = j.get("missing")
            if isinstance(miss, dict) and miss:
                row.append({_short(k): v for k, v in sorted(miss.items(), key=lambda kv: -kv[1])[:3]})
            jl.append(row)
        d["jobs"] = jl

    ev = inp.events
    if ev:
        d["ev"] = {"n": ev.get("pending", 0), **({"wake": ev["wake"][:4]} if ev.get("wake") else {})}

    if inp.plans:
        d["plans"] = [[p["id"], _short(p["product"]), f"{p.get('done', 0)}/{p.get('total', 0)}", p.get("next")]
                      for p in inp.plans[-5:]]

    bus = inp.bus
    if bus is not None:
        sat = {b.get("id"): b for b in (st.get("belts") or []) if isinstance(b, dict)}
        lanes = []
        for ln in bus.lanes:
            row = [_short(ln.item), round(ln.supply, 1), round(ln.demand, 1)]
            b = sat.get(f"lane{ln.index}")
            if b is not None:
                row.append(round(float(b.get("saturation", 0)) * 100))
            lanes.append(row)
        d["bus"] = {"o": [bus.x0, bus.B], "lanes": lanes, "slots": len(bus.modules),
                    "next_x": (max((m.x + m.width for m in bus.modules), default=bus.x0) + bus.slot_gap)}

    prod = st.get("production") or {}
    if isinstance(prod, dict) and prod:
        d["prod"] = {_short(k): [round(float(v.get("made", 0))), round(float(v.get("used", 0)))]
                     for k, v in prod.items() if isinstance(v, dict)}

    ags = st.get("agents") or []
    if isinstance(ags, list) and ags:
        cur_surf = str(st.get("surface") or "nauvis")
        al = []
        for a in ags[:3]:
            p = a.get("pos") or {}
            row = [a.get("id"), a.get("state"), a.get("task"), [round(float(p.get("x", 0))), round(float(p.get("y", 0)))]]
            if a.get("health") is not None and float(a["health"]) < 1:
                row.append(round(float(a["health"]) * 100))
            if a.get("surface") and str(a["surface"]) != cur_surf:
                row.append(str(a["surface"]))
            al.append(row)
        d["ag"] = al
    return fit_budget(d, budget)


# 超预算时依次截断的顺序：(键, 动作)
_TRIM_ORDER: list[tuple[str, str]] = [
    ("prod", "halve"), ("ag", "first"), ("bus", "lanes_halve"), ("jobs", "halve"), ("plans", "first"),
    ("res", "queue1"), ("prod", "drop"), ("bus", "lanes_drop"), ("jobs", "first"), ("ag", "drop"),
    ("plans", "drop"), ("ev", "nowake"), ("jobs", "drop"), ("bus", "drop"),
]


def fit_budget(d: dict[str, Any], budget: int) -> dict[str, Any]:
    d = json.loads(json.dumps(d))
    for key, act in _TRIM_ORDER:
        if estimate_tokens(d) <= budget:
            break
        if key not in d:
            continue
        v = d[key]
        if act == "halve" and isinstance(v, (list, dict)) and len(v) > 1:
            d[key] = v[: len(v) // 2] if isinstance(v, list) else dict(list(v.items())[: len(v) // 2])
            d["trim"] = 1
        elif act == "first" and isinstance(v, list) and len(v) > 1:
            d[key] = v[:1]
            d["trim"] = 1
        elif act == "queue1" and isinstance(v, dict) and isinstance(v.get("q"), list):
            v["q"] = v["q"][:1]
        elif act == "lanes_halve" and isinstance(v, dict) and len(v.get("lanes", [])) > 2:
            v["lanes"] = v["lanes"][: len(v["lanes"]) // 2]
            d["trim"] = 1
        elif act == "lanes_drop" and isinstance(v, dict):
            v["lanes"] = len(v.get("lanes", []))
            d["trim"] = 1
        elif act == "nowake" and isinstance(v, dict):
            v.pop("wake", None)
        elif act == "drop":
            d.pop(key)
            d["trim"] = 1
    if estimate_tokens(d) > budget:
        keep = {k: d[k] for k in ("t", "surf", "res", "pwr", "ev") if k in d}
        keep["trim"] = 1
        if estimate_tokens(keep) > budget:
            keep = {k: d[k] for k in ("t", "surf") if k in d}
            keep["trim"] = 1
        d = keep
    return d


def lane_sample_positions(bus: Any, per_lane: int = 6) -> list[dict[str, Any]]:
    """每条车道在末端前取几格传送带位置，给 Mod 的 belt_saturation 采样。"""
    g = bus.geom
    out = []
    for ln in bus.lanes:
        end = bus.key_end(ln) if ln.key else bus.end_x
        y = g.lane_row(ln.index)
        xs = list(range(max(ln.fc, end - per_lane - 1), end - 1))
        out.append({"id": f"lane{ln.index}", "positions": [{"x": x + 0.5, "y": y + 0.5} for x in xs]})
    return out
