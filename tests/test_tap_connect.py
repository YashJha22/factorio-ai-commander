"""Stage 1 单元测试：玩家 [TAP:物品] 零破坏自动接线（带尾续接、箱旁机械臂拉带、局部放宽 human_margin、围死/超 400 格优雅降级）。"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from server.execution.runtime import FactoryRuntime as Commander
from server.core.config import Settings
from server.geometry.templates.base import E, INSERTERS, Layout, Tile, W, add, inserter_tiles, simulate_flow
from tests.test_commander import D, FakeGame


class TapFakeGame(FakeGame):
    """带真实玩家建筑('H')、玩家传送带、玩家箱子与 human_margin 守卫的假游戏：
    - 任何待建实体踩到玩家格('H') 一律拒绝（零破坏红线）；
    - 未显式传 m=0 的实体距玩家格 Chebyshev <= 2 时报 human_too_close（模拟 builder.lua 保护边距）。"""

    def __init__(self) -> None:
        super().__init__()
        self.water_y = -2000
        self.taps: list[dict[str, Any]] = []
        self.balance: dict[str, dict[str, float]] = {}
        self.human_tiles: set[Tile] = set()
        self.player_belts: list[dict[str, Any]] = []
        self.supply_points: list[dict[str, Any]] = []
        self.deconstruct_calls: list[dict[str, Any]] = []

    def _conflicts(self, ents: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = super()._conflicts(ents)
        for i, e in enumerate(ents):
            fp = self.footprint(e)
            if any(t in self.human_tiles for t in fp):
                out.append({"i": i + 1, "name": e["n"], "x": e["x"], "y": e["y"],
                            "reason": "player_entity", "what": "player-entity"})
                continue
            margin = 2.0 if e.get("m") is None else float(e["m"])
            if margin > 0:
                m_int = int(math.ceil(margin))
                if any(
                    (tx + dx, ty + dy) in self.human_tiles
                    for tx, ty in fp
                    for dx in range(-m_int, m_int + 1)
                    for dy in range(-m_int, m_int + 1)
                ):
                    out.append({"i": i + 1, "name": e["n"], "x": e["x"], "y": e["y"],
                                "reason": "human_too_close", "what": "player-margin"})
        return out

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "read_map_tags":
            self.calls.append((cmd, args))
            return {"taps": list(self.taps), "zones": [], "no_ai": self.no_ai or {}}
        if cmd == "audit_existing_factory":
            self.calls.append((cmd, args))
            return {"balance": dict(self.balance)}
        if cmd == "find_supply_points":
            self.calls.append((cmd, args))
            want = args.get("item")
            pts = [p for p in self.supply_points if not want or p.get("item") == want]
            return {"points": pts, "total": len(pts), "tagged_taps": list(self.taps)}
        if cmd == "deconstruct_ai":
            self.deconstruct_calls.append(args)
            return super().call(cmd, args)
        if cmd == "scan_area":
            self.calls.append((cmd, args))
            (x0, y0), (x1, y1) = args["area"]

            def ch(x: int, y: int) -> str:
                if (x, y) in self.human_tiles:
                    return "H"
                if (x, y) in self.occ:
                    return "A"
                if self.is_water(x, y):
                    return "~"
                if self.cliff_at(x, y):
                    return "X"
                return "R" if self.ore_at(x, y) else "."

            rows = ["".join(ch(x, y) for x in range(x0, x1)) for y in range(y0, y1)]
            belts = [
                {"name": e["n"], "x": e["x"], "y": e["y"], "dir": e.get("d", 0), "ug": e.get("u"), "ai": True}
                for _, e in self.built
                if "belt" in e["n"] and x0 <= float(e["x"]) < x1 and y0 <= float(e["y"]) < y1
            ]
            for pb in self.player_belts:
                if x0 <= float(pb["x"]) < x1 and y0 <= float(pb["y"]) < y1:
                    belts.append(dict(pb))
            return {"x0": x0, "y0": y0, "rows": rows, "belts": belts}
        return super().call(cmd, args)


def _make_tap_cmd(tmp_path: Path) -> tuple[Commander, TapFakeGame]:
    g = TapFakeGame()
    c = Commander(Settings(state_file=tmp_path / "base_state.json"), g, data=D)
    c.live = True
    c.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    return c, g


def test_reusable_supply_preserves_tap_pos_and_belt_tail_zero_destruction_connect(tmp_path: Path) -> None:
    """玩家带尾打 [TAP:iron-plate]：
    - _reusable_supply() 保留精确 tap_pos 并附着到 external_lane；
    - 执行时仅从带尾正前方空地无损拉带接入总线西端口，局部 1~2 格放宽 human_margin（m=0.0），
      其余沿途不放宽，零拆改、零覆盖任何玩家格('H')，且离线物料流打通到下游组装机。"""
    c, g = _make_tap_cmd(tmp_path)
    c.init_main_bus(0, 0, [])

    # 玩家铁板带向东延伸到 (-25, -1)，上下西三侧皆为玩家工厂建筑('H')，仅带尾正前方 (-24, -1) 向东空出
    for x in range(-32, -24):
        g.human_tiles.add((x, -1))
        g.human_tiles.add((x, -2))
        g.human_tiles.add((x, 0))
    g.player_belts.append({
        "name": "transport-belt", "x": -24.5, "y": -0.5, "dir": E,
        "items": {"iron-plate": 4}, "ai": False,
    })
    g.taps = [{"item": "iron-plate", "pos": {"x": -24.5, "y": -0.5}}]
    g.balance = {"iron-plate": {"net": 12.0}}

    reuse_map, notes = c._reusable_supply()
    assert reuse_map == {"iron-plate": 12.0}
    assert c._tap_positions["iron-plate"] == (-24.5, -0.5)
    assert any("TAP" in n for n in notes)

    brief = c.plan_production("iron-gear-wheel", 1.0, reuse=True, mine=False)
    plan = c.plans[brief["id"]]
    ext_step = next(s for s in plan.steps if s.kind == "external_lane")
    assert ext_step.params["tap_pos"] == [-24.5, -0.5]

    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], res
    ext_res = next(r for r in res["results"] if r["step"] == ext_step.id)
    assert ext_res["ok"] is True
    tap = ext_res["tap"]
    assert tap["connected"] is True and tap["kind"] == "belt_tail", tap
    assert tap["start"] == [-24, -1]
    assert tap["west_port"] == [-1, -1]

    # 零破坏校验：绝不调用 deconstruct_ai 动玩家实体，也绝无任何实体落入玩家格
    assert not g.deconstruct_calls
    for _, ent in g.built:
        assert not (set(g.footprint(ent)) & g.human_tiles), f"踩到玩家格：{ent}"

    # 仅局部接口格放宽 margin=0.0，远离玩家带的中间段不设 m
    tap_built = [e for lb, e in g.built if lb.startswith("tap:")]
    assert tap_built
    assert any(e.get("m") == 0.0 and float(e["x"]) < -20 for e in tap_built)
    assert any("m" not in e and -15 < float(e["x"]) < -3 for e in tap_built)

    # 离线物料流验证：从 (-24, -1) 供铁板，经自动接出的送料带直达总线与齿轮产线
    tap_rec = next(r for k, r in c.supplier.recs.items() if k.startswith("tap:"))
    combined = Layout(entities=c.bm.full_layout().entities + tap_rec.entities)
    assert not combined.collisions()
    flow = simulate_flow(combined, D, external={"-24,-1": ["iron-plate"]})
    assert flow.ok, flow.issues
    assert flow.machines_ok == flow.machines_total > 0


def test_player_chest_tap_auto_connects_with_inserter_zero_destruction(tmp_path: Path) -> None:
    """玩家箱子打 [TAP:copper-plate]：在箱旁空地放取料机械臂（朝向箱子，margin=0）+ 起步带零破坏接入总线西端。"""
    c, g = _make_tap_cmd(tmp_path)
    c.init_main_bus(0, 0, [])

    # 玩家箱子在 (-20, -1)，西侧贴着玩家建筑
    g.human_tiles |= {(-20, -1), (-21, -1), (-21, -2), (-21, 0)}
    g.supply_points.append({"item": "copper-plate", "kind": "chest", "pos": {"x": -19.5, "y": -0.5}})
    g.taps = [{"item": "copper-plate", "pos": {"x": -19.5, "y": -0.5}}]
    g.balance = {"copper-plate": {"net": 8.0}}

    brief = c.plan_production("copper-cable", 1.0, reuse=True, mine=False)
    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], res

    ext_step = next(s for s in c.plans[brief["id"]].steps if s.kind == "external_lane")
    ext_res = next(r for r in res["results"] if r["step"] == ext_step.id)
    assert ext_res["tap"]["connected"] is True and ext_res["tap"]["kind"] == "chest", ext_res

    tap_rec = next(r for k, r in c.supplier.recs.items() if k.startswith("tap:"))
    ins = [e for e in tap_rec.entities if e.name in INSERTERS]
    assert len(ins) == 1
    pick, drop = inserter_tiles(ins[0], D)
    assert pick == (-20, -1) and drop not in g.human_tiles
    assert ins[0].margin == 0.0
    assert ins[0].d == W  # 东侧 (-19, -1) 的机械臂朝西取 (-20, -1) 的箱子
    assert not g.deconstruct_calls
    for _, ent in g.built:
        assert not (set(g.footprint(ent)) & g.human_tiles)


def test_player_tap_walled_off_and_too_far_gracefully_degrade(tmp_path: Path) -> None:
    """1) 玩家箱子被墙完全围死 -> 优雅降级保留总线西端口并说明原因，零破坏；
    2) [TAP] 距离超 400 格 -> 优雅降级保留总线西端口并说明原因，不拉超长带。"""
    # Case 1: 围死（3×3 墙圈包围玩家箱子 (-20, -1)）
    c1, g1 = _make_tap_cmd(tmp_path / "walled")
    c1.init_main_bus(0, 0, [])
    for dx in range(-2, 3):
        for dy in range(-2, 3):
            if dx == 0 and dy == 0:
                g1.human_tiles.add((-20, -1))
            elif max(abs(dx), abs(dy)) in (1, 2):
                g1.human_tiles.add((-20 + dx, -1 + dy))
    g1.taps = [{"item": "iron-plate", "pos": {"x": -19.5, "y": -0.5}}]
    g1.balance = {"iron-plate": {"net": 10.0}}

    brief1 = c1.plan_production("iron-gear-wheel", 0.5, reuse=True, mine=False)
    res1 = c1.execute_plan(brief1["id"], build_mode="instant")
    assert not res1["left"], res1
    ext1 = next(r for r in res1["results"] if "tap" in r)
    assert ext1["ok"] is True
    assert ext1["tap"]["connected"] is False
    assert "围死" in ext1["tap"]["reason"] or "空地" in ext1["tap"]["reason"], ext1["tap"]
    assert not g1.deconstruct_calls
    assert not any(lb.startswith("tap:") for lb, _ in g1.built)
    assert c1.bm.state.lane_of("iron-plate") is not None

    # Case 2: 超过 400 格
    c2, g2 = _make_tap_cmd(tmp_path / "far")
    c2.init_main_bus(0, 0, [])
    g2.human_tiles.add((-450, -1))
    g2.player_belts.append({
        "name": "transport-belt", "x": -449.5, "y": -0.5, "dir": E,
        "items": {"iron-plate": 4}, "ai": False,
    })
    g2.taps = [{"item": "iron-plate", "pos": {"x": -449.5, "y": -0.5}}]
    g2.balance = {"iron-plate": {"net": 10.0}}

    brief2 = c2.plan_production("iron-gear-wheel", 0.5, reuse=True, mine=False)
    res2 = c2.execute_plan(brief2["id"], build_mode="instant")
    assert not res2["left"], res2
    ext2 = next(r for r in res2["results"] if "tap" in r)
    assert ext2["ok"] is True
    assert ext2["tap"]["connected"] is False
    assert ext2["tap"]["dist"] > 400
    assert "400" in ext2["tap"]["reason"], ext2["tap"]
    assert not any(lb.startswith("tap:") for lb, _ in g2.built)


def test_player_tap_3x3_wall_no_false_grab_and_wrong_item_belt_rejected(tmp_path: Path) -> None:
    """回归：
    1) 1 格厚 3×3 围墙包住玩家箱子 -> 绝不误把外墙格当箱子放机械臂，优雅降级；
    2) [TAP:iron-plate] 下若玩家带明确运着 copper-plate -> 绝不接入污染铁板车道。"""
    # Case 1: 1-tile-thick 3x3 wall around (-20, -1)
    c1, g1 = _make_tap_cmd(tmp_path / "wall3x3")
    c1.init_main_bus(0, 0, [])
    for dx in range(-1, 2):
        for dy in range(-1, 2):
            g1.human_tiles.add((-20 + dx, -1 + dy))
    g1.taps = [{"item": "iron-plate", "pos": {"x": -19.5, "y": -0.5}}]
    g1.balance = {"iron-plate": {"net": 10.0}}
    b1 = c1.plan_production("iron-gear-wheel", 0.5, reuse=True, mine=False)
    r1 = c1.execute_plan(b1["id"], build_mode="instant")
    ext1 = next(r for r in r1["results"] if "tap" in r)
    assert ext1["tap"]["connected"] is False, ext1["tap"]
    assert not any(lb.startswith("tap:") for lb, _ in g1.built)

    # Case 2: Wrong-item belt under [TAP:iron-plate]
    c2, g2 = _make_tap_cmd(tmp_path / "wrong_item")
    c2.init_main_bus(0, 0, [])
    g2.human_tiles.add((-25, -1))
    g2.player_belts.append({
        "name": "transport-belt", "x": -24.5, "y": -0.5, "dir": E,
        "items": {"copper-plate": 8}, "ai": False,
    })
    g2.taps = [{"item": "iron-plate", "pos": {"x": -24.5, "y": -0.5}}]
    g2.balance = {"iron-plate": {"net": 10.0}}
    b2 = c2.plan_production("iron-gear-wheel", 0.5, reuse=True, mine=False)
    r2 = c2.execute_plan(b2["id"], build_mode="instant")
    ext2 = next(r for r in r2["results"] if "tap" in r)
    assert ext2["tap"]["connected"] is False, ext2["tap"]
    assert not any(lb.startswith("tap:") for lb, _ in g2.built)


def test_player_tap_sequential_multi_lanes_splitter_far_chest_and_character_mode(tmp_path: Path) -> None:
    """回归：
    1) 4 条北侧 [TAP] 顺序接入西端车道 0..3 不自堵，0 碰撞；
    2) 离世界原点 >200 格的玩家箱子透传 center 给 find_supply_points 成功接入；
    3) 玩家分流器（1×2 朝东）正确识别双格并无损接出；
    4) character 模式下零 remove_ai、零 deconstruct_ai 且仅局部接口 m=0.0。"""
    from server.planning import Plan, PlanStep

    # 1) 4 sequential north TAPs into lanes 0..3
    c1, g1 = _make_tap_cmd(tmp_path / "seq4")
    c1.init_main_bus(0, 0, [])
    items = ["iron-plate", "copper-plate", "steel-plate", "electronic-circuit"]
    steps = []
    for idx, it in enumerate(items):
        px, py = -20 - idx * 4, -15
        g1.human_tiles.add((px, py))
        g1.player_belts.append({
            "name": "transport-belt", "x": px + 0.5, "y": py + 0.5, "dir": E,
            "items": {it: 4}, "ai": False,
        })
        steps.append(PlanStep(id=f"e{idx}", kind="external_lane", title=it, item=it,
                              params={"item": it, "rate": 5.0, "tap_pos": [px + 0.5, py + 0.5]}))
    c1.plans["p4"] = Plan(id="p4", product="test", rate=1.0, tiers={}, steps=steps)
    r1 = c1.execute_plan("p4", build_mode="instant")
    assert all(r["tap"]["connected"] for r in r1["results"]), r1["results"]
    comb = Layout(entities=c1.bm.full_layout().entities + c1.supplier.built_entities())
    assert not comb.collisions()

    # 2) Far chest (>200 tiles from 0,0) passes center to find_supply_points
    c2, g2 = _make_tap_cmd(tmp_path / "far_chest")
    c2.init_main_bus(300, 0, [])
    g2.human_tiles.add((275, -1))
    g2.supply_points.append({"item": "copper-plate", "kind": "chest", "pos": {"x": 275.5, "y": -0.5}})
    st2 = PlanStep(id="ec", kind="external_lane", title="cu", item="copper-plate",
                   params={"item": "copper-plate", "rate": 5.0, "tap_pos": [275.5, -0.5]})
    c2.plans["p2"] = Plan(id="p2", product="copper-plate", rate=5.0, tiers={}, steps=[st2])
    r2 = c2.execute_plan("p2", build_mode="instant")
    assert r2["results"][0]["tap"]["connected"] is True
    fsp_calls = [a for cmd, a in g2.calls if cmd == "find_supply_points"]
    assert fsp_calls and "center" in fsp_calls[-1] and abs(fsp_calls[-1]["center"]["x"] - 275.5) < 1.0

    # 3) Player splitter (1x2 facing E at (-25, -2) & (-25, -1), center (-24.5, -1.0)) + character mode
    c3, g3 = _make_tap_cmd(tmp_path / "splitter_char")
    c3.init_main_bus(0, 0, [])
    g3.human_tiles |= {(-25, -2), (-25, -1)}
    g3.player_belts.append({
        "name": "splitter", "x": -24.5, "y": -1.0, "dir": E,
        "items": {"iron-plate": 8}, "ai": False,
    })
    st3 = PlanStep(id="es", kind="external_lane", title="fe", item="iron-plate",
                   params={"item": "iron-plate", "rate": 5.0, "tap_pos": [-24.5, -1.0]})
    c3.plans["p3"] = Plan(id="p3", product="iron-plate", rate=5.0, tiers={}, steps=[st3])
    r3 = c3.execute_plan("p3", build_mode="character")
    assert r3["results"][0]["tap"]["connected"] is True, r3["results"][0]
    assert not g3.deconstruct_calls
    build_calls = [a for cmd, a in g3.calls if cmd == "build"]
    assert build_calls and "remove_ai" not in build_calls[-1]
    for _, ent in g3.built:
        assert not (set(g3.footprint(ent)) & g3.human_tiles)

