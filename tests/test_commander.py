"""指挥层（假游戏）：地图冲突自动换槽位、车道被挡直接报错、按计划执行研究/产线、研究未完成时跳过、仪表盘。"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from server.execution.runtime import FactoryRuntime as Commander
from server.core.utils import CommandError
from server.perception.scanner import Grid
from server.core.config import Settings
from server.rules.gamedata import bundled
from server.rules.tech import TechState

D = bundled()


class FakeGame:
    """记录调用；check_placement 对落在 blocked 列区间里的实体报冲突。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.blocked_x: list[tuple[int, int]] = []
        self.blocked_y: tuple[int, int] | None = None
        self.blocked_reason = "player"     # 冲突原因：player / water ...
        self.jobs = 0
        self.research: list[str] = []
        self.no_ai: list[dict[str, Any]] = []
        self.power_nets: list[dict[str, Any]] = [{"satisfaction": 1.0}]
        self.exports: dict[str, Any] = {}
        self.water_y = -100          # y < water_y 是水
        self.boilers = (0, 0)        # (锅炉数, 缺燃料的)
        # 矿区：名字 -> [x0, y0, x1)×[y0, y1)
        self.ores: dict[str, tuple[int, int, int, int]] = {
            "iron-ore": (0, 120, 40, 160), "copper-ore": (60, 120, 100, 160), "coal": (-60, 120, -20, 160)}
        self.extra_ores: list[tuple[str, tuple[int, int, int, int]]] = []   # 同一种矿的其他矿簇
        self.ore_amount = 10_000                            # 每格矿的储量
        self.thin: list[tuple[tuple[int, int, int, int], int]] = []   # 这些框里每格只有这么多矿
        self.occ: dict[tuple[int, int], str] = {}          # 已建实体占的格子 -> 施工标签
        self.built: list[tuple[str, dict[str, Any]]] = []  # (标签, 实体规格)
        self.river: list[tuple[int, int]] = []             # 南北向的河：[a, b) 列全是水（扫描是 ~，压上去报 water）
        self.lakes: list[tuple[int, int, int, int]] = []   # 湖：[x0, x1) × [y0, y1) 是水
        self.filled: set[tuple[int, int]] = set()          # 填过海的格子（不再是水）
        self.cliffs: list[tuple[float, float, float, float]] = []   # 悬崖框 (x0, y0, x1, y1)：扫描是 X，压上去报 cliff
        self.terraform_calls: list[dict[str, Any]] = []
        self.ai_cells: list[dict[str, Any]] = []            # ai_sites 返回的产污染建筑格
        self.enemies: list[dict[str, Any]] = []             # enemy_bases 返回的虫巢
        self.rearm_calls: list[dict[str, Any]] = []

    def is_water(self, x: int, y: int) -> bool:
        if (x, y) in self.filled:
            return False
        return y < self.water_y or any(a <= x < b for a, b in self.river) or any(
            lx0 <= x < lx1 and ly0 <= y < ly1 for lx0, ly0, lx1, ly1 in self.lakes)

    def cliff_at(self, x: int, y: int) -> bool:
        return any(c[0] <= x + 0.5 <= c[2] and c[1] <= y + 0.5 <= c[3] for c in self.cliffs)

    @staticmethod
    def footprint(e: dict[str, Any]) -> list[tuple[int, int]]:
        w, h = D.size_of(e["n"])
        if int(e.get("d", 0)) in (4, 12):
            w, h = h, w
        x0, y0 = math.floor(float(e["x"]) - w / 2 + 0.01), math.floor(float(e["y"]) - h / 2 + 0.01)
        return [(x0 + i, y0 + j) for i in range(w) for j in range(h)]

    def ore_list(self) -> list[tuple[str, tuple[int, int, int, int]]]:
        return list(self.ores.items()) + self.extra_ores

    def ore_at(self, x: int, y: int) -> str | None:
        for name, (x0, y0, x1, y1) in self.ore_list():
            if x0 <= x < x1 and y0 <= y < y1:
                return name
        return None

    def _conflicts(self, ents: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for i, e in enumerate(ents):
            x, y = math.floor(float(e["x"])), math.floor(float(e["y"]))
            hit = any(a <= x < b for a, b in self.blocked_x)
            if self.blocked_y is not None:
                hit = hit and self.blocked_y[0] <= y < self.blocked_y[1]
            if hit:
                out.append({"i": i + 1, "name": e["n"], "x": e["x"], "y": e["y"], "reason": self.blocked_reason,
                            "what": "stone-wall"})
            elif any(self.is_water(tx, ty) and ty >= self.water_y for tx, ty in self.footprint(e)):
                out.append({"i": i + 1, "name": e["n"], "x": e["x"], "y": e["y"], "reason": "water", "what": "water"})
            elif any(self.cliff_at(tx, ty) for tx, ty in self.footprint(e)):
                out.append({"i": i + 1, "name": e["n"], "x": e["x"], "y": e["y"], "reason": "cliff", "what": "cliff"})
        return out

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        self.calls.append((cmd, args))
        if cmd == "check_placement":
            c = self._conflicts(args["entities"])
            return {"preflight": {"conflict": len(c), "ok": len(args["entities"]) - len(c)}, "conflicts": c, "accepted": False}
        if cmd == "build":
            c = self._conflicts(args["entities"])
            if args.get("atomic") is not False:
                assert args.get("atomic") is True
                if c:
                    return {"accepted": False, "reason": "存在冲突", "conflicts": c}
            bad = {q["i"] for q in c}
            # 非原子提交：已经建在原位的同名实体算 exists（补建只建缺的）
            have = {(e["n"], float(e["x"]), float(e["y"])) for _, e in self.built}
            exists = {i + 1 for i, e in enumerate(args["entities"]) if (e["n"], float(e["x"]), float(e["y"])) in have} \
                if args.get("atomic") is False else set()
            self.jobs += 1
            self.last_preflight = {"ok": len(args["entities"]) - len(bad) - len(exists - bad), "exists": len(exists - bad),
                                   "conflict": len(bad)}
            for i, e in enumerate(args["entities"]):
                if i + 1 in bad or i + 1 in exists:
                    continue
                self.built.append((args["label"], e))
                for t in self.footprint(e):
                    self.occ[t] = args["label"]
            return {"accepted": True, "job": self.jobs, "preflight": self.last_preflight}
        if cmd == "deconstruct_ai":
            (x0, y0), (x1, y1) = args["area"]
            keep, n = [], 0
            for lb, e in self.built:
                if any(x0 <= t[0] + 0.5 <= x1 and y0 <= t[1] + 0.5 <= y1 for t in self.footprint(e)):
                    n += 1
                    for t in self.footprint(e):
                        self.occ.pop(t, None)
                else:
                    keep.append((lb, e))
            self.built = keep
            return {"removed": n}
        if cmd == "set_research":
            self.research.append(args["tech"])
            return {"queued": args["tech"]}
        if cmd == "get_state":
            return {"tick": 7200, "research": {"current": "automation"}, "power": {"networks": []}}
        if cmd == "agent_status":
            return {"pos": {"x": 0, "y": 0}}
        if cmd == "power":
            sat = min((n["satisfaction"] for n in self.power_nets), default=0.0)
            return {"satisfaction": sat, "networks": self.power_nets or {},
                    "boilers": self.boilers[0], "boilers_no_fuel": self.boilers[1]}
        if cmd == "export_prototypes":
            return self.exports[args["kind"]]
        if cmd == "scan_water":
            return {"shores": [{"pos": {"x": 0.5, "y": self.water_y + 0.5}, "dist": 100}]}
        if cmd == "scan_area":
            (x0, y0), (x1, y1) = args["area"]

            def ch(x: int, y: int) -> str:
                if (x, y) in self.occ:
                    return "A"
                if self.is_water(x, y):
                    return "~"
                if self.cliff_at(x, y):
                    return "X"
                return "R" if self.ore_at(x, y) else "."
            rows = ["".join(ch(x, y) for x in range(x0, x1)) for y in range(y0, y1)]
            belts = [{"name": e["n"], "x": e["x"], "y": e["y"], "dir": e.get("d", 0), "ug": e.get("u"), "ai": True}
                     for _, e in self.built if "belt" in e["n"] and x0 <= float(e["x"]) < x1 and y0 <= float(e["y"]) < y1]
            return {"x0": x0, "y0": y0, "rows": rows, "belts": belts}
        if cmd == "ai_sites":
            return {"cells": self.ai_cells}
        if cmd == "enemy_bases":
            return {"bases": self.enemies, "evolution": 0.05, "peaceful": False, "expansion": True, "pollution": True,
                    "points": [[e["x"], e["y"]] for e in self.enemies] if args.get("raw") else None}
        if cmd == "turret_status":
            tur = []
            by_type = {"gun": 0, "laser": 0, "flamethrower": 0}
            walls = gates = radars = 0
            for _, e in self.built:
                n = e["n"]
                if n == "gun-turret":
                    by_type["gun"] += 1
                    tur.append({"x": float(e["x"]), "y": float(e["y"]), "name": n, "ammo": (e.get("am") or {}).get("n", 0), "hp": 1})
                elif n == "laser-turret":
                    by_type["laser"] += 1
                    tur.append({"x": float(e["x"]), "y": float(e["y"]), "name": n, "ammo": None, "hp": 1, "powered": True})
                elif n == "flamethrower-turret":
                    by_type["flamethrower"] += 1
                    tur.append({"x": float(e["x"]), "y": float(e["y"]), "name": n, "ammo": None, "hp": 1, "fluid": 100})
                elif n == "stone-wall":
                    walls += 1
                elif n == "gate":
                    gates += 1
                elif n == "radar":
                    radars += 1
            return {
                "turrets": tur, "total": len(tur), "by_type": by_type,
                "walls": walls, "gates": gates, "radars": radars,
                "unpowered_lasers": 0, "unfueled_flamers": 0, "damaged": 0, "damaged_list": [],
                "low": sum(1 for t in tur if t["ammo"] is not None and t["ammo"] < args.get("min", 10)),
                "ghosts": 0, "wall_ghosts": 0, "lost": {}, "kills": 0,
            }
        if cmd == "rearm_turrets":
            self.rearm_calls.append(args)
            return {"mode": args["mode"], "item": args["item"], "inserted": 0, "upgraded": 0}
        if cmd == "repair_defense":
            return {"mode": args["mode"], "damaged": 0, "repaired": 0}
        if cmd == "terrain_detail":
            (x0, y0), (x1, y1) = args["area"]
            cl = [{"x": (c[0] + c[2]) / 2, "y": (c[1] + c[3]) / 2, "box": list(c)} for c in self.cliffs
                  if c[2] > x0 and c[0] < x1 and c[3] > y0 and c[1] < y1]
            return {"water": [], "cliffs": cl, "ghosts": 0, "marked": 0}
        if cmd == "terraform":
            self.terraform_calls.append(args)
            if args["mode"] == "instant":
                for x, y in args["tiles"]:
                    self.filled.add((int(x), int(y)))
                gone = {(float(x), float(y)) for x, y in args["cliffs"]}
                self.cliffs = [c for c in self.cliffs if ((c[0] + c[2]) / 2, (c[1] + c[3]) / 2) not in gone]
            return {"mode": args["mode"], "tiles": len(args["tiles"]), "cliffs": len(args["cliffs"])}
        if cmd == "resource_grid":
            (x0, y0), (x1, y1) = args["area"]
            rows = ["".join(("O" if self.ore_at(x, y) == args["ore"] else "R") if self.ore_at(x, y) else "."
                            for x in range(x0, x1)) for y in range(y0, y1)]
            return {"x0": x0, "y0": y0, "rows": rows}
        if cmd == "resource_entities":
            (x0, y0), (x1, y1) = args["area"]
            out = []
            for y in range(int(y0), int(y1)):
                for x in range(int(x0), int(x1)):
                    name = self.ore_at(x, y)
                    if name is None or (args.get("name") and name != args["name"]):
                        continue
                    amt = next((a for (bx0, by0, bx1, by1), a in self.thin if bx0 <= x < bx1 and by0 <= y < by1),
                               self.ore_amount)
                    if amt > 0:
                        out.append({"name": name, "x": x + 0.5, "y": y + 0.5, "amount": amt})
            return {"entities": out}
        if cmd == "scan_resources":
            c = args["center"]
            out = []
            for name, (bx0, by0, bx1, by1) in self.ore_list():
                if args.get("names") and name not in args["names"]:
                    continue
                cx, cy = (bx0 + bx1) / 2, (by0 + by1) / 2
                out.append({"resource": name, "center": {"x": cx, "y": cy}, "amount": 1e6, "tiles": 1600,
                            "box": [bx0, by0, bx1, by1], "dist": math.dist((cx, cy), (c["x"], c["y"]))})
            out.sort(key=lambda r: r["dist"])
            return {"clusters": out}
        if cmd == "kickstart_fuel":
            return {"fueled": [{"name": e["n"]} for lb, e in self.built if lb == "power" and e["n"] in ("boiler", "burner-inserter")]}
        if cmd == "job_status":
            return {"state": "done"}
        if cmd == "job_resume":
            # 真实 Mod：阻塞/取消的任务重新排队；材料仍不够时角色再次标成 blocked（状态由 job_status 决定）
            return {"id": (args or {}).get("id")}
        if cmd == "ghost_status":
            return {"ghosts": 0, "by_name": {}, "proxies": 0, "proxy_items": {}}
        if cmd == "audit_existing_factory":
            return {"balance": {}}
        if cmd == "read_map_tags":
            return {"taps": [], "zones": [], "no_ai": self.no_ai or {}}
        raise AssertionError(f"未预期的调用 {cmd}")


def make(tmp_path: Path, tech: TechState | None = None) -> tuple[Commander, FakeGame]:
    g = FakeGame()
    s = Settings(state_file=tmp_path / "base_state.json")
    c = Commander(s, g, data=D)
    c.tech = tech or TechState.everything()
    c.live = True
    c.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    return c, g


def test_conflict_moves_to_next_slot(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, ["iron-ore"])
    first_x = c.bm.next_slot_x(width=1)
    g.blocked_x = [(first_x + 2, first_x + 4)]
    g.blocked_y = (c.bm.state.geom.slot_y, 10_000)
    out = c.build_smelting_line("iron-ore", 0.5)
    assert out["ok"], out
    assert out["attempts"] == 2
    assert out["reserved"] and out["x"] >= first_x + 4
    builds = [a for k, a in g.calls if k == "build"]
    assert len(builds) == 1
    # 状态已原子保存到 WorldStore 单一事实源，并记住了保留区
    world_snap = json.loads((tmp_path / "worlds" / "nauvis.world.json").read_text(encoding="utf-8"))
    st = world_snap["district_data"]["bus-main"]["bus_state"]
    assert st["reserved"] and len(st["modules"]) == 1


def test_water_slots_do_not_use_up_attempts(tmp_path: Path) -> None:
    """总线南边一大片水：只撞水的槽位不算进 6 次，一直往东找到能放的地方；撞建筑的仍然 6 次就停。"""
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, ["iron-ore"])
    first_x = c.bm.next_slot_x(width=1)
    g.blocked_x = [(first_x + 2, first_x + 160)]
    g.blocked_y = (c.bm.state.geom.slot_y, 10_000)
    g.blocked_reason = "water"
    out = c.build_smelting_line("iron-ore", 0.5)
    assert out["ok"], out
    assert out["attempts"] > 6 and out["x"] >= first_x + 160

    (tmp_path / "b").mkdir()
    c2, g2 = make(tmp_path / "b")
    c2.init_main_bus(0, 0, ["iron-ore"])
    x2 = c2.bm.next_slot_x(width=1)
    g2.blocked_x = [(x2 + 2, x2 + 160)]
    g2.blocked_y = (c2.bm.state.geom.slot_y, 10_000)
    out2 = c2.build_smelting_line("iron-ore", 0.5)
    assert not out2["ok"] and out2["attempts"] == 6 and "6 个撞上建筑" in out2["reason"]


def test_no_ai_zone_is_avoided(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, ["iron-ore"])
    first_x = c.bm.next_slot_x(width=1)
    g.no_ai = [{"box": [first_x + 1, 0, first_x + 3, 200]}]
    out = c.build_smelting_line("iron-ore", 0.5)
    assert out["ok"], out
    assert out["attempts"] >= 2 and out["x"] >= first_x + 3
    built = [e for k, a in g.calls if k == "build" for e in a["entities"]]
    assert not any(first_x + 1 <= float(e["x"]) <= first_x + 3 and 0 <= float(e["y"]) <= 200 for e in built)


def test_lane_row_obstacle_is_fatal(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    g.blocked_x = [(-1000, 1000)]
    g.blocked_y = (-100, 0)
    out = c.build_production_module("iron-gear-wheel", 1.0)
    assert not out["ok"]
    assert "车道" in out["reason"]
    assert not any(k == "build" for k, _ in g.calls)


def test_execute_plan_queues_research_then_waits(tmp_path: Path) -> None:
    from tests.test_planner import tech_state
    c, g = make(tmp_path, tech_state())
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False)
    assert brief["steps"][0]["kind"] == "research"
    res = c.execute_plan(brief["id"])
    assert "automation" in g.research and "logistics" in g.research
    statuses = {r["step"]: r.get("status", "ok" if r.get("ok") else "fail") for r in res["results"]}
    assert any(v == "waiting_research" for v in statuses.values())
    # 研究完成后再执行：产线开始施工
    c.tech = tech_state({"automation", "logistics"})
    res2 = c.execute_plan(brief["id"])
    built = [r for r in res2["results"] if r.get("ok")]
    assert built, res2
    assert any(k == "build" for k, _ in g.calls)


def test_pole_line_avoids_bus_east_extension(tmp_path: Path) -> None:
    """电站/独立模块接总线电网拉的电线杆绝不能落进总线往东延伸的车道带与槽位预留区。"""
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, ["iron-plate"])
    assert c.build_smelting_line("iron-ore", 0.5)["ok"]
    st = c.bm.state
    end = c.bm.next_slot_x()
    b = (st.poles[-1].x, st.poles[-1].y)
    # 模拟电站位于总线东北侧，直线最短路径会穿过总线往东延伸的车道带（x >= end, y <= B）
    a = (end + 30, -30)
    poles = c.pole_line(a, b, "small-electric-pole")
    assert poles
    north = st.geom.north_edge(len(st.lanes)) - 2
    for p in poles:
        assert not (end <= p.x < end + 200 and north <= p.y < st.geom.slot_y + c.slot_height_reserve), p
        assert not (st.x0 <= p.x < end and north <= p.y <= st.geom.B), p


def test_dashboard_under_budget(tmp_path: Path) -> None:
    c, _ = make(tmp_path)
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate"])
    d = c.get_factory_dashboard()
    assert d["t"] == "0h02" and d["bus"]["o"] == [0, 0]


def test_requires_bus(tmp_path: Path) -> None:
    c, _ = make(tmp_path)
    with pytest.raises(CommandError):
        c.build_smelting_line("iron-ore", 1)


def test_grid_blocked_margin() -> None:
    g = Grid(0, 0, 10, 10)
    g.put_chunk(0, 0, [".........."] * 4 + ["....H....."] + [".........."] * 5)
    b = g.blocked_tiles(2)
    assert (2, 2) in b and (6, 6) in b and (7, 4) not in b and (1, 4) not in b


def test_power_built_first_is_linked_after_bus_poles(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False)
    assert brief["steps"][0]["kind"] == "power"
    res = c.execute_plan(brief["id"])
    labels = [a["label"] for k, a in g.calls if k == "build"]
    assert labels[0] == "power" and "power-link" in labels, labels
    assert labels.index("power-link") > 1          # 产线建好之后才接
    step = c.plans[brief["id"]].steps[0]
    assert step.params["_linked"] is True and step.status == "submitted"
    pump = next(a for k, a in g.calls if k == "build" and a["label"] == "power")["entities"][0]
    assert pump["n"] == "offshore-pump" and float(pump["y"]) < g.water_y + 1
    assert not res["left"], res


def test_unfueled_boilers_do_not_add_power(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, [])
    g.power_nets = [{"satisfaction": 0.0}]
    g.boilers = (2, 0)
    assert c.plan_production("automation-science-pack", 0.5, reuse=False)["steps"][0]["kind"] == "power"
    g.boilers = (2, 2)
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False)
    assert all(s["kind"] != "power" for s in brief["steps"])
    assert any("缺燃料" in w for w in brief["warnings"]), brief["warnings"]


def _lua(v: list[Any]) -> Any:
    """Lua table_to_json 把空数组编成 {}。"""
    return v if v else {}


def test_refresh_from_export_shaped_data(tmp_path: Path) -> None:
    from tests.test_planner import BASIC, TECHS
    c, g = make(tmp_path)
    del c.refresh_game_data          # 用真的读取逻辑
    c.live = False
    researched = {"automation", "logistics", "logistic-science-pack", "steel-processing", "automation-2",
                  "fast-inserter"}
    enabled = set(BASIC) | {u for t in TECHS if t.name in researched for u in t.unlocks}
    g.exports = {
        "recipes": {n: {"t": r.time, "i": _lua([[a.type, a.name, a.amount] for a in r.ingredients]),
                        "p": _lua([[a.type, a.name, a.amount] for a in r.products]),
                        "c": _lua(list(r.categories)), "e": n in enabled}
                    for n, r in D.recipes.items()},
        "machines": {"assembling-machine-2": {"type": "assembling-machine", "speed": 1.5, "cats": {}, "size": [3, 3]}},
        "logistics": {"belts": {"transport-belt": {"speed": 0.03125, "items_per_s": 15}}, "undergrounds": {},
                      "inserters": {}, "poles": {}},
        "technologies": {t.name: {"r": t.name in researched, "p": _lua(sorted(t.prereqs)), "u": _lua(t.unlocks),
                                  "n": t.count, "i": _lua([[k, v] for k, v in t.ingredients.items()]),
                                  "s": t.seconds, "lv": 1, **({"tr": t.trigger} if t.trigger else {})}
                         for t in TECHS},
    }
    info = c.refresh_game_data()
    assert info["researched"] == len(researched)
    assert c.data.machines["assembling-machine-2"].speed == 1.5        # 改速度的 Mod
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False)
    assert brief["tiers"]["assembler"] == "assembling-machine-2"
    assert brief["tiers"]["inserter"] == "fast-inserter"
    assert all(s["kind"] != "research" for s in brief["steps"])
    up = c.upgrade_research(apply=True)
    assert "logistics-2" in up["queued"] and "advanced-material-processing" in up["queued"]


def test_tier_arguments(tmp_path: Path) -> None:
    c, _ = make(tmp_path)
    assert c._tier("assembler", 0.75) == "assembling-machine-2"
    assert c._tier("assembler", "1.25") == "assembling-machine-3"
    assert c._tier("belt", 30) == "fast-transport-belt"
    with pytest.raises(CommandError):
        c._tier("assembler", 0.9)


def test_power_added_when_grid_has_no_headroom(tmp_path: Path) -> None:
    """电网满足率够、但发电机组余量带不动新产线：按差额加电站（太空时代实机：红瓶电站够用，蓝瓶计划没加电站、全线缺电）。"""
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, [])
    g.power_nets = [{"satisfaction": 1.0}]
    budget: dict[str, Any] = {"generators": {"steam-engine": {"n": 4, "w": 4 * 9e5}}, "boilers": 2, "use_w": 3.3e6}
    base = g.call

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "power_budget":
            return budget
        if cmd == "power_flow":
            return {"networks": [{"production_w": 2e6}]}
        return base(cmd, args)
    g.call = call  # type: ignore[method-assign]
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False)
    assert brief["steps"][0]["kind"] == "power", [s["kind"] for s in brief["steps"]]
    assert any("余量" in w for w in brief["warnings"]), brief["warnings"]
    small = c.plans[brief["id"]].steps[0].title
    # 已经超载（满足率也低）：连旧缺口一起补，电站比只按新线配的大
    budget["use_w"] = 10e6
    g.power_nets = [{"satisfaction": 0.3}]
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False)
    assert brief["steps"][0]["kind"] == "power"
    assert any("超载约 6.6 MW" in w for w in brief["warnings"]), brief["warnings"]
    assert c.plans[brief["id"]].steps[0].params["boilers"] > 1, (small, brief["steps"][0])
    # 满足率低、读出来的余量却很大（没接上的电站也算在里面）：照样按新线全部耗电加电站
    budget["use_w"] = 0.0
    budget["generators"] = {"steam-engine": {"n": 40, "w": 40 * 9e5}}
    budget["boilers"] = 20
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False)
    assert brief["steps"][0]["kind"] == "power"
    assert any("满足率不到 90%" in w for w in brief["warnings"]), brief["warnings"]
    g.power_nets = [{"satisfaction": 1.0}]
    # 余量足够：不加电站
    budget["use_w"] = 0.0
    budget["generators"] = {"steam-engine": {"n": 40, "w": 40 * 9e5}}
    budget["boilers"] = 20
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False)
    assert all(s["kind"] != "power" for s in brief["steps"])


def test_pole_line_goes_around_lake(tmp_path: Path) -> None:
    """电站和总线隔着一片湖：电线杆绕过去，每跳不超过导线长度（原来沿 L 形直线走，湖里找不到落点就抛异常）。"""
    c, g = make(tmp_path)
    g.water_y = -10_000
    lake = {(x, y) for x in range(-12, 13) for y in range(-6, 7)}
    for t in lake:
        g.occ[t] = "lake"
    a, b = (0, -20), (0, 20)
    poles = c.pole_line(a, b, "small-electric-pole")
    wire = D.poles["small-electric-pole"].wire_distance
    pts = [a] + [(p.x, p.y) for p in poles]
    assert not {(p.x, p.y) for p in poles} & lake
    assert all(math.dist(p, q) <= wire for p, q in zip(pts, pts[1:])), pts
    assert math.dist(pts[-1], b) <= wire
    # 外扩范围只有 8 格时湖横贯整个搜索框（13 行宽，超过导线长度）：报 CommandError，不是死循环
    with pytest.raises(CommandError):
        c.pole_line(a, b, "small-electric-pole", margin=8)


def test_mcp_defense_and_execute_plan_signature_parity() -> None:
    """MCP 防御、角色控制与 execute_plan 原语工具与唯一 ToolRegistry 保持 100% 同源对齐。"""
    import inspect
    from server.interface import DEFAULT_REGISTRY
    from server.interface import mcp_server as ms

    mcp = ms.build_server()
    tools = mcp._tool_manager._tools
    for name in ("plan_defense", "execute_plan", "manage_engineers"):
        assert name in tools, f"MCP 缺少原语工具 {name}"
        tdef = DEFAULT_REGISTRY.get(name)
        tsig = inspect.signature(tools[name].fn)
        assert list(tsig.parameters.keys()) == list(tdef.input_model.model_fields.keys())



def test_pole_line_inside_non_active_starter_district(tmp_path: Path) -> None:
    """总线建好后激活领地是 bus-main：在开荒区 starter 内部、或从 starter 往外拉杆，
    starter 领地本身不能当障碍把两端围死（2026-11-27 实机第 3 局：相距 9 格也报连不到）。"""
    from server.core.utils import Box
    from server.world import DistrictLease, WorldTransaction

    c, g = make(tmp_path)
    c.init_main_bus(200, 0, ["iron-plate"])
    c.store.commit(WorldTransaction(
        description="starter",
        lease_districts=[DistrictLease(district_id="starter", kind="starter",
                                       bounds=Box(x0=-49, y0=28, x1=-1, y1=76), ports=[],
                                       allow_internal_traversal=False)],
    ), surface=c.s.surface)
    assert c.active_district_id != "starter"
    wire = D.poles["small-electric-pole"].wire_distance
    a, b = (-24, 65), (-21, 74)
    poles = c.pole_line(a, b, "small-electric-pole")
    pts = [a] + [(p.x, p.y) for p in poles]
    assert all(math.dist(p, q) <= wire for p, q in zip(pts, pts[1:]))
    assert math.dist(pts[-1], b) <= wire
    # 不相干的第三方领地仍然是障碍：杆子不会落进去
    c.store.commit(WorldTransaction(
        description="other",
        lease_districts=[DistrictLease(district_id="mall-x", kind="mall",
                                       bounds=Box(x0=-30, y0=-20, x1=-10, y1=0), ports=[],
                                       allow_internal_traversal=False)],
    ), surface=c.s.surface)
    out = c.pole_line((-40, 30), (-40, -40), "small-electric-pole")
    assert not any(-30 <= p.x < -10 and -20 <= p.y < 0 for p in out)


def test_link_power_grids_wires_starved_net_to_powered_net(tmp_path: Path) -> None:
    """有机器缺电、自己没有可用电源的孤立电网：从离有电源的网最近的一对杆之间拉杆接通（2026-11-27 实机：两网隔 20 格）。"""
    c, g = make(tmp_path)
    orig = g.call
    built: list[dict[str, Any]] = []
    nets = [
        {"id": 1, "poles": [[-31, 61], [-25, 70]], "gen_ready": 8, "gen_total": 8, "consumers": 0, "starved": 0},
        {"id": 5, "poles": [[-51, 62], [-80, 40]], "gen_ready": 0, "gen_total": 16, "consumers": 22, "starved": 22},
        {"id": 7, "poles": [[300, 300]], "gen_ready": 0, "gen_total": 0, "consumers": 3, "starved": 3},
    ]

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "pole_networks":
            return {"networks": nets}
        if cmd == "build":
            built.append(args or {})
            return {"accepted": True, "job": 99}
        return orig(cmd, args)

    g.call = call  # type: ignore[method-assign]
    dry = c.link_power_grids(dry_run=True, max_gap=128)
    by_from = {ln["from_net"]: ln for ln in dry["links"]}
    assert by_from[5]["to_net"] == 1 and by_from[5]["gap"] == 20.0 and by_from[5]["poles"] >= 2
    assert "skipped" in by_from[7]  # 距离超过 max_gap 不拉杆
    assert not built

    out = c.link_power_grids(build_mode="instant", max_gap=128)
    link = next(ln for ln in out["links"] if ln["from_net"] == 5)
    assert link["accepted"] and len(built) == 1 and built[0]["label"] == "grid-link"
    wire = D.poles["small-electric-pole"].wire_distance
    pts = [(-51, 62)] + [(e["x"], e["y"]) for e in built[0]["entities"]] + [(-31, 61)]
    assert all(math.dist(p, q) <= wire + 1 for p, q in zip(pts, pts[1:])), pts

    nets[1]["gen_ready"] = 4  # 网 5 有了电源：只剩太远被跳过的网 7，不施工
    built.clear()
    res = c.link_power_grids()
    assert [ln["from_net"] for ln in res["links"]] == [7] and "skipped" in res["links"][0] and not built
