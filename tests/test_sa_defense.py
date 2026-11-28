"""太空时代全行星防御测试（Track C Phase 1）：
- Nauvis：tesla-turret（4×4 纯电）、artillery-turret（3×3 内侧重炮 180 格去重）、rocket-turret（防友伤默认普通 rocket）、railgun-turret（3×5 定向 72° 净空）；
- Gleba：孢子站点自动无墙（踩踏者踩墙告警）、默认雷达、特斯拉 + 火箭交替、早期火箭 + 激光/机枪补 15 格盲区；
- Vulcanus：毁灭者领地重叠检测 + plan_demolisher_killbox（领地内自动外推至边界外，支持 railgun 一字阵与高密机枪阵）；
- Fulgora：避雷网贪心集合覆盖 100% 覆盖未保护实体 + 电杆接入电网 + 已覆盖去重；
- Aquilo：加热塔 + 燃料箱/机械臂 + BFS 热管树连通全部冻住建筑（绕开水与建筑）+ 复用已有热源；
- Space Platform：平台小行星防线自动分发；
- 多弹种安全：step_entities 覆写机枪弹匣不污染火箭/电磁/重炮弹药。
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from server.operations import defense as dfn
from server.execution.runtime import FactoryRuntime as Commander
from server.core.config import Settings
from server.geometry.templates.base import E, N, S, W
from tests.test_commander import FakeGame
from tests.test_space_age import D as SA_D, _tech as _sa_tech


class SAFakeGame(FakeGame):
    """支持太空时代实体尺寸与灾害 RPC（demolisher_territories / lightning_coverage / thermal_status）的假游戏。"""

    def __init__(self) -> None:
        super().__init__()
        self.demolishers: list[dict[str, Any]] = []
        self.lightning_attractors: list[dict[str, Any]] = []
        self.lightning_uncovered: list[dict[str, Any]] = []
        self.frozen_entities: list[dict[str, Any]] = []
        self.heat_sources: list[dict[str, Any]] = []
        self.hot_pipes: list[list[int]] = []

    @staticmethod
    def footprint(e: dict[str, Any]) -> list[tuple[int, int]]:
        name = e["n"]
        if name in dfn.SA_DEFENSE_SIZES:
            w, h = dfn.SA_DEFENSE_SIZES[name]
        else:
            w, h = SA_D.size_of(name)
        if int(e.get("d", 0)) in (4, 12):
            w, h = h, w
        x0, y0 = math.floor(float(e["x"]) - w / 2 + 0.01), math.floor(float(e["y"]) - h / 2 + 0.01)
        return [(x0 + i, y0 + j) for i in range(w) for j in range(h)]

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "demolisher_territories":
            self.calls.append((cmd, args))
            return {
                "surface": args.get("surface", "vulcanus"),
                "count": sum(len(t.get("demolishers", [])) for t in self.demolishers),
                "territories": self.demolishers,
                "danger_boxes": [t["bbox"] for t in self.demolishers],
            }
        if cmd == "lightning_coverage":
            self.calls.append((cmd, args))
            total = len(self.lightning_uncovered) + len(self.lightning_attractors)
            return {
                "surface": args.get("surface", "fulgora"),
                "attractors": self.lightning_attractors,
                "total_ai": total,
                "covered": len(self.lightning_attractors),
                "uncovered_count": len(self.lightning_uncovered),
                "uncovered": self.lightning_uncovered,
                "coverage_pct": 100.0 if not self.lightning_uncovered else 0.0,
            }
        if cmd == "thermal_status":
            self.calls.append((cmd, args))
            return {
                "surface": args.get("surface", "aquilo"),
                "total_ai": len(self.frozen_entities) + len(self.heat_sources),
                "frozen_count": len(self.frozen_entities),
                "frozen": self.frozen_entities,
                "heat_sources": self.heat_sources,
                "heat_pipes": len(self.hot_pipes),
                "cold_pipes": 0,
                "hot_pipes": self.hot_pipes,
            }
        if cmd == "turret_status":
            out = super().call(cmd, args)
            # 补充 SA 炮塔到 turret_status
            for _, e in self.built:
                n = e["n"]
                if n in (dfn.TESLA, dfn.ROCKET, dfn.RAILGUN, dfn.ARTILLERY):
                    out["turrets"].append({
                        "x": float(e["x"]), "y": float(e["y"]), "name": n,
                        "ammo": (e.get("am") or {}).get("n") if n != dfn.TESLA else None,
                        "hp": 1, "powered": True,
                    })
                    out["total"] = len(out["turrets"])
            return out
        return super().call(cmd, args)


def _make_sa(tmp_path: Path, surface: str = "nauvis", all_tech: bool = True,
             disable_recipes: set[str] | None = None) -> tuple[Commander, SAFakeGame]:
    g = SAFakeGame()
    s = Settings(state_file=tmp_path / "bus.json", surface=surface)
    c = Commander(s, g, data=SA_D)
    c.live = True
    c.tech = _sa_tech(all_tech)
    if disable_recipes:
        c.tech.enabled -= disable_recipes
    # 放一条最小总线提供电杆锚点
    if surface in ("nauvis", "gleba", "vulcanus", "fulgora", "aquilo"):
        c.init_main_bus(0, 0, ["iron-ore"])
    return c, g


def test_nauvis_tesla_artillery_and_railgun_sizes_and_power(tmp_path: Path) -> None:
    """Nauvis：tesla-turret 4×4 纯电接入电网、artillery-turret 3×3 内侧单座去重、railgun-turret 3×5 定向净空。"""
    c, g = _make_sa(tmp_path, surface="nauvis")
    g.ai_cells = [{"x0": 10, "y0": 130, "x1": 40, "y1": 150, "n": 12}]
    g.enemies = [{"x": 60, "y": 170, "spawners": 4, "worms": 2}]

    # 1) Tesla + Artillery
    plan = dfn.plan_defense(c, "p1", turret="tesla", artillery=True, radar=True)
    st = next(s for s in plan.steps if s.kind == "defense")
    ents = dfn.step_entities(c, st)
    teslas = [e for e in ents if e.name == dfn.TESLA]
    arts = [e for e in ents if e.name == dfn.ARTILLERY]
    poles = [e for e in ents if e.name in c.data.poles]
    assert teslas and all((e.w, e.h) == (4, 4) and e.ammo is None for e in teslas)
    assert len(arts) == 1 and (arts[0].w, arts[0].h) == (3, 3) and arts[0].ammo == ("artillery-shell", dfn.ARTILLERY_AMMO_FILL)
    assert poles
    # 全部实体零碰撞
    all_tiles = [t for e in ents for t in e.tiles()]
    assert len(all_tiles) == len(set(all_tiles))
    # 所有特斯拉炮塔都通电
    all_poles = [(e.x, e.y) for e in poles] + [(e.x, e.y) for e in c.bm.full_layout().entities if e.name in c.data.poles]
    pspec = c.data.poles[poles[0].name]
    for t in teslas:
        assert any(dfn._covers(p, pspec, t) for p in all_poles)
    # 施工后再次规划 artillery=True（dedupe=True）不再重复建重炮
    res = dfn.exec_defense(c, st, "instant")
    assert res["ok"]
    plan2 = dfn.plan_defense(c, "p2", turret="tesla", artillery=True, dedupe=True)
    assert not any(e.name == dfn.ARTILLERY for s in plan2.steps if s.kind == "defense" for e in dfn.step_entities(c, s))

    # 2) Railgun 模式：3×5（或东西 5×3）朝外、带 railgun-ammo、通电、无碰撞
    plan_rg = dfn.plan_defense(c, "p3", turret="railgun", dedupe=False)
    st_rg = next(s for s in plan_rg.steps if s.kind == "defense")
    rg_ents = dfn.step_entities(c, st_rg)
    rgs = [e for e in rg_ents if e.name == dfn.RAILGUN]
    assert rgs
    for e in rgs:
        expected_sz = (3, 5) if e.d in (N, S) else (5, 3)
        assert (e.w, e.h) == expected_sz
        assert e.ammo == ("railgun-ammo", dfn.RAILGUN_AMMO_FILL)
    rg_tiles = [t for e in rg_ents for t in e.tiles()]
    assert len(rg_tiles) == len(set(rg_tiles))


def test_gleba_auto_wall_less_tesla_rocket_and_early_fallback(tmp_path: Path) -> None:
    """Gleba：自动无石墙、默认配雷达、特斯拉+火箭交替（非爆炸火箭防友伤）；早期无特斯拉时火箭+激光补近程盲区。"""
    c, g = _make_sa(tmp_path, surface="gleba")
    g.ai_cells = [{"x0": 10, "y0": 130, "x1": 45, "y1": 155, "n": 14}]
    g.enemies = [{"x": 70, "y": 175, "spawners": 3, "worms": 0, "spiders": 2}]

    plan = dfn.plan_defense(c, "p1")
    st = next(s for s in plan.steps if s.kind == "defense")
    ents = dfn.step_entities(c, st)
    teslas = [e for e in ents if e.name == dfn.TESLA]
    rockets = [e for e in ents if e.name == dfn.ROCKET]
    walls = [e for e in ents if e.name == dfn.WALL]
    radars = [e for e in ents if e.name == dfn.RADAR]

    assert plan.tiers["turret"] == "gleba"
    assert teslas and rockets, "格莱巴全科技应交替布设特斯拉与火箭炮塔"
    assert not walls, "格莱巴默认不建石墙（踩踏者踩碎）"
    assert len(radars) == 1, "格莱巴默认配预警雷达"
    assert all(e.ammo and e.ammo[0] == "rocket" for e in rockets), "默认装普通 rocket 防基地溅射友伤"
    assert all((e.w, e.h) == (3, 3) for e in rockets)
    # 零碰撞
    tiles = [t for e in ents for t in e.tiles()]
    assert len(tiles) == len(set(tiles))

    # 显式传 walls=True 时在格莱巴必须自动禁用石墙并给出踩踏者告警
    plan_w = dfn.plan_defense(c, "p2", walls=True)
    assert any("踩踏者" in w for w in plan_w.warnings)
    st_w = next(s for s in plan_w.steps if s.kind == "defense")
    assert not any(e.name == dfn.WALL for e in dfn.step_entities(c, st_w))

    # 早期格莱巴（未解锁特斯拉）：火箭 + 激光交替覆盖 15 格盲区
    c2, g2 = _make_sa(tmp_path / "early", surface="gleba", disable_recipes={dfn.TESLA})
    g2.ai_cells = g.ai_cells
    g2.enemies = g.enemies
    plan_early = dfn.plan_defense(c2, "p3")
    st_e = next(s for s in plan_early.steps if s.kind == "defense")
    e_ents = dfn.step_entities(c2, st_e)
    assert any(e.name == dfn.ROCKET for e in e_ents)
    assert any(e.name == dfn.LASER for e in e_ents)
    assert not any(e.name == dfn.TESLA for e in e_ents)


def test_vulcanus_demolisher_overlap_and_killboxes(tmp_path: Path) -> None:
    """Vulcanus：检测领地侵入并告警；毁灭者火力阵自动退到边界外，支持 railgun 一字阵与高密机枪阵。"""
    c, g = _make_sa(tmp_path, surface="vulcanus")
    g.ai_cells = [{"x0": 200, "y0": 200, "x1": 230, "y1": 225, "n": 8}]
    g.demolishers = [{
        "id": "t:160:160:288:288",
        "bbox": [160, 160, 288, 288],
        "chunks": [[5, 5], [8, 8]],
        "demolishers": [{"name": "small-demolisher", "x": 220, "y": 210, "hp": 30000, "max_hp": 30000}],
    }]

    # 1) 重叠检测与 plan_defense 告警
    hits = dfn.check_demolisher_overlap(c, (200, 200, 230, 225))
    assert len(hits) == 1
    p_warn = dfn.plan_defense(c, "p1")
    assert any("毁灭者领地" in w for w in p_warn.warnings)

    # 2) Railgun 杀伤阵：目标点在领地内部 (175, 210)，应自动外推到西边界外 x≈152 朝东 E
    kb_rg = dfn.plan_demolisher_killbox(c, "p2", target_pos=(175, 210), tier="railgun", count=5)
    st_rg = next(s for s in kb_rg.steps if s.kind == "defense")
    assert st_rg.params["subtype"] == "demolisher_killbox"
    ents_rg = dfn.step_entities(c, st_rg)
    rgs = [e for e in ents_rg if e.name == dfn.RAILGUN]
    assert len(rgs) == 5
    assert all(e.d == E and e.x + e.w <= 160 for e in rgs), [(e.x, e.y, e.d) for e in rgs]
    assert len([t for e in ents_rg for t in e.tiles()]) == len({t for e in ents_rg for t in e.tiles()})
    res_rg = dfn.exec_defense(c, st_rg, "instant")
    assert res_rg["ok"] and "毁灭者火力阵" in st_rg.note

    # 3) 早期火山星机枪高密杀伤阵：24 座零碰撞机枪炮塔
    kb_gun = dfn.plan_demolisher_killbox(c, "p3", target_pos=(220, 170), tier="gun", count=24)
    st_gun = next(s for s in kb_gun.steps if s.kind == "defense")
    ents_gun = dfn.step_entities(c, st_gun)
    guns = [e for e in ents_gun if e.name == dfn.TURRET]
    assert len(guns) == 24
    assert all(e.y + e.h <= 160 for e in guns), "应在北边界外侧"
    assert len([t for e in ents_gun for t in e.tiles()]) == len({t for e in ents_gun for t in e.tiles()})


def test_fulgora_lightning_greedy_100pct_coverage_and_dedupe(tmp_path: Path) -> None:
    """Fulgora：避雷网贪心覆盖全部未保护设施（100% 覆盖）、接入电杆，已全覆盖时去重为 0 步。"""
    c, g = _make_sa(tmp_path, surface="fulgora")
    g.ai_cells = [{"x0": 20, "y0": 130, "x1": 90, "y1": 165, "n": 25}]
    g.lightning_uncovered = [
        {"x": 22.5, "y": 132.5, "name": "electromagnetic-plant"},
        {"x": 55.5, "y": 148.5, "name": "recycler"},
        {"x": 88.5, "y": 163.5, "name": "accumulator"},
    ]

    plan = dfn.plan_defense(c, "p1")
    assert plan.tiers["mode"] == "lightning"
    assert plan.tiers["attractor"] == dfn.LIGHTNING_COLLECTOR
    st = next(s for s in plan.steps if s.kind == "defense")
    ents = dfn.step_entities(c, st)
    colls = [e for e in ents if e.name == dfn.LIGHTNING_COLLECTOR]
    poles = [e for e in ents if e.name in c.data.poles]
    assert colls and poles
    assert all((e.w, e.h) == (2, 2) for e in colls)
    # 零碰撞
    tiles = [t for e in ents for t in e.tiles()]
    assert len(tiles) == len(set(tiles))
    # 100% 覆盖全部未保护实体与场地四角
    check_pts = [(u["x"], u["y"]) for u in g.lightning_uncovered] + [(20, 130), (90, 130), (20, 165), (90, 165)]
    for px, py in check_pts:
        assert any(math.hypot(px - e.center()[0], py - e.center()[1]) <= dfn.LIGHTNING_COLLECTOR_RANGE for e in colls), (px, py)
    # 施工后模拟全部覆盖，再次规划应跳过
    res = dfn.exec_defense(c, st, "instant")
    assert res["ok"] and "避雷装置" in st.note
    g.lightning_attractors = [{"x": e.center()[0], "y": e.center()[1], "name": e.name, "range": dfn.LIGHTNING_COLLECTOR_RANGE} for e in colls]
    g.lightning_uncovered = []
    plan2 = dfn.plan_defense(c, "p2", dedupe=True)
    assert not any(s.kind == "defense" for s in plan2.steps)
    assert any("100%" in w for w in plan2.warnings)


def test_aquilo_thermal_bfs_heat_pipes_and_tower(tmp_path: Path) -> None:
    """Aquilo：自动建加热塔 + 燃料补给 + 连通 BFS 热管树触达每个冻住实体并绕开水域。"""
    c, g = _make_sa(tmp_path, surface="aquilo")
    # 模拟 4 台冻住的建筑分布在同一片区域，中间插一片小氨海湖迫使热管绕路
    g.lakes = [(34, 138, 38, 144)]
    g.frozen_entities = [
        {"x": 25.5, "y": 140.5, "name": "cryogenic-plant"},
        {"x": 31.5, "y": 140.5, "name": "pipe"},
        {"x": 42.5, "y": 140.5, "name": "chemical-plant"},
        {"x": 42.5, "y": 150.5, "name": "inserter"},
    ]
    for f in g.frozen_entities:
        g.occ[(int(f["x"]), int(f["y"]))] = "frozen-ent"

    plan = dfn.plan_defense(c, "p1")
    assert plan.tiers["mode"] == "thermal"
    st = next(s for s in plan.steps if s.kind == "defense")
    ents = dfn.step_entities(c, st)
    towers = [e for e in ents if e.name == dfn.HEATING_TOWER]
    pipes = [e for e in ents if e.name == dfn.HEAT_PIPE]
    assert len(towers) >= 1 and len(pipes) >= 4
    assert all((t.w, t.h) == (3, 3) for t in towers)
    # 零碰撞、不压水域、不压冻住实体
    all_tiles = [t for e in ents for t in e.tiles()]
    assert len(all_tiles) == len(set(all_tiles))
    for tx, ty in all_tiles:
        assert not g.is_water(tx, ty)
        assert (tx, ty) not in g.occ
    # 每个冻住建筑（按真实占地盒）都在某个热管/加热塔的外沿 1 格加热半径内
    hot_tiles = {t for e in towers + pipes for t in e.tiles()}
    for f in g.frozen_entities:
        tw, th = dfn._size_of(c, f["name"])
        tx0 = int(math.floor(float(f["x"]) - tw / 2 + 0.01))
        ty0 = int(math.floor(float(f["y"]) - th / 2 + 0.01))
        assert any(
            (tx, ty) in hot_tiles
            for tx in range(tx0 - 1, tx0 + tw + 1)
            for ty in range(ty0 - 1, ty0 + th + 1)
        ), (f["name"], tx0, ty0, tw, th)
    # 所有热管构成连通图并连接到加热塔
    tower_adj = {(tx + dx, ty + dy) for t in towers for tx, ty in t.tiles() for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))}
    pipe_set = {p.tile for p in pipes}
    starts = pipe_set & tower_adj
    assert starts
    seen = set(starts)
    stack = list(starts)
    while stack:
        cx, cy = stack.pop()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nb = (cx + dx, cy + dy)
            if nb in pipe_set and nb not in seen:
                seen.add(nb)
                stack.append(nb)
    assert seen == pipe_set, "热管必须全部连通回加热塔"
    res = dfn.exec_defense(c, st, "instant")
    assert res["ok"] and "加热塔" in st.note


def test_platform_defense_and_multi_ammo_preservation(tmp_path: Path) -> None:
    """Space Platform 自动分发 + 多弹种 step_entities 覆写机枪弹匣时不串改火箭/电磁/重炮弹药。"""
    c, g = _make_sa(tmp_path, surface="platform-1")
    plan = dfn.plan_defense(c, "p1")
    assert plan.tiers["mode"] == "platform"
    st = next(s for s in plan.steps if s.kind == "defense")
    ents = dfn.step_entities(c, st)
    assert any(e.name == dfn.RAILGUN for e in ents)
    assert any(e.name == dfn.ROCKET for e in ents)
    assert any(e.name == dfn.TURRET for e in ents)

    # 覆写机枪弹匣为 piercing-rounds-magazine 时，火箭/电磁弹药保持原样
    ents_ov = dfn.step_entities(c, st, fill_override=80, ammo_override="piercing-rounds-magazine")
    for e in ents_ov:
        if e.name == dfn.TURRET:
            assert e.ammo == ("piercing-rounds-magazine", 80)
        elif e.name == dfn.ROCKET:
            assert e.ammo == ("rocket", dfn.ROCKET_AMMO_FILL)
        elif e.name == dfn.RAILGUN:
            assert e.ammo == ("railgun-ammo", dfn.RAILGUN_AMMO_FILL)

    # ammo_for_turret 校验
    assert dfn.ammo_for_turret(c, dfn.TESLA) is None
    assert dfn.ammo_for_turret(c, dfn.ROCKET) == ("rocket", dfn.ROCKET_AMMO_FILL)
    assert dfn.ammo_for_turret(c, dfn.ROCKET, allow_explosive=True) == ("explosive-rocket", dfn.ROCKET_AMMO_FILL)
    assert dfn.ammo_for_turret(c, dfn.RAILGUN) == ("railgun-ammo", dfn.RAILGUN_AMMO_FILL)
    assert dfn.ammo_for_turret(c, dfn.ARTILLERY) == ("artillery-shell", dfn.ARTILLERY_AMMO_FILL)


def test_aquilo_thermal_5x5_full_footprint_and_no_bus_pole_anchor(tmp_path: Path) -> None:
    """回归（Track F）：
    1) Aquilo 5×5 cryogenic-plant 全部 25 格被占时，热管路由到建筑外沿 1 格而非死在中心 3×3 内；
    2) 无主总线（c.bm is None）时，plan_defense 能使用 ai_sites 返回的 poles 作为电网锚点给特斯拉炮塔供电。
    """
    # 1) 5×5 cryogenic-plant 全占地阻挡，带 box 字段
    c, g = _make_sa(tmp_path / "aq", surface="aquilo")
    g.frozen_entities = [
        {"x": 26.5, "y": 140.5, "name": "cryogenic-plant", "box": [24, 138, 29, 143]},
    ]
    for tx in range(24, 29):
        for ty in range(138, 143):
            g.occ[(tx, ty)] = "cryogenic-plant"

    plan = dfn.plan_defense(c, "p1")
    st = next(s for s in plan.steps if s.kind == "defense")
    ents = dfn.step_entities(c, st)
    towers = [e for e in ents if e.name == dfn.HEATING_TOWER]
    pipes = [e for e in ents if e.name == dfn.HEAT_PIPE]
    assert towers and pipes
    hot_tiles = {t for e in towers + pipes for t in e.tiles()}
    # 绝不压进 5×5 内部，且至少有一格热管/加热塔落在外沿 1 格环形 [23..29]×[137..143]
    interior = {(tx, ty) for tx in range(24, 29) for ty in range(138, 143)}
    assert not (hot_tiles & interior)
    ring = {(tx, ty) for tx in range(23, 30) for ty in range(137, 144)} - interior
    assert hot_tiles & ring

    # 2) 无主总线（c.bm is None），依赖 ai_sites 返回的 poles 锚点给 Nauvis 特斯拉炮塔接电
    g2 = SAFakeGame()
    orig_call = g2.call

    def _call_with_poles(cmd: str, args: dict[str, Any] | None = None) -> Any:
        out = orig_call(cmd, args)
        if cmd == "ai_sites":
            out["poles"] = [[20, 140]]
        return out

    g2.call = _call_with_poles  # type: ignore[method-assign]
    g2.ai_cells = [{"x0": 15, "y0": 135, "x1": 35, "y1": 150, "n": 8}]
    g2.enemies = [{"x": 80, "y": 140, "spawners": 2, "worms": 0}]
    c2 = Commander(Settings(state_file=tmp_path / "nobus" / "bus.json", surface="nauvis"), g2, data=SA_D)
    c2.live = True
    c2.tech = _sa_tech(True)
    assert c2.bm is None

    p_nb = dfn.plan_defense(c2, "p1", turret="tesla")
    st_nb = next(s for s in p_nb.steps if s.kind == "defense")
    nb_ents = dfn.step_entities(c2, st_nb)
    nb_teslas = [e for e in nb_ents if e.name == dfn.TESLA]
    nb_poles = [e for e in nb_ents if e.name in c2.data.poles]
    assert nb_teslas and nb_poles
    pspec = c2.data.poles[nb_poles[0].name]
    all_poles = [(20, 140)] + [(e.x, e.y) for e in nb_poles]
    assert all(any(dfn._covers(p, pspec, t) for p in all_poles) for t in nb_teslas)


def test_aquilo_heating_tower_midpoint_ports_only_and_half_coord_existing_source(tmp_path: Path) -> None:
    """回归（Track I）：
    1) 新建 3×3 heating-tower 的热管根节点必须严格落在 4 个边正中热口 (tx+1,ty-1)/(tx+1,ty+3)/(tx-1,ty+1)/(tx+3,ty+1)，绝不接四角；
    2) 已有 heating-tower 位于 .5 坐标（如 tx=20 → x=21.5、tx=21 → x=22.5，规避 Python round 银行家舍入 +1 偏移）时，
       直接从真实正中热口接出连通热管（无 1 格断口、不重复建塔）；
    3) 已有 5×5 nuclear-reactor 仅从 12 个真实边热口引出热管。
    """
    # 1) 新建加热塔：核对所有与加热塔相接的热管根全部落在 4 个正中热口上（含 BFS 连通回正中热口）
    c1, g1 = _make_sa(tmp_path / "new_ht", surface="aquilo")
    g1.frozen_entities = [
        {"x": 20.5, "y": 140.5, "name": "pipe", "box": [20, 140, 21, 141]},
        {"x": 28.5, "y": 144.5, "name": "pipe", "box": [28, 144, 29, 145]},
    ]
    for f in g1.frozen_entities:
        g1.occ[(int(f["x"]), int(f["y"]))] = "pipe"
    p1 = dfn.plan_defense(c1, "p1")
    st1 = next(s for s in p1.steps if s.kind == "defense")
    ents1 = dfn.step_entities(c1, st1)
    towers1 = [e for e in ents1 if e.name == dfn.HEATING_TOWER]
    pipes1 = [e for e in ents1 if e.name == dfn.HEAT_PIPE]
    assert len(towers1) == 1 and pipes1
    t = towers1[0]
    true_mids = {(t.x + 1, t.y - 1), (t.x + 1, t.y + 3), (t.x - 1, t.y + 1), (t.x + 3, t.y + 1)}
    all_adj = {(tx + dx, ty + dy) for tx, ty in t.tiles() for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))} - set(t.tiles())
    pipe_set1 = {p.tile for p in pipes1}
    roots1 = pipe_set1 & true_mids
    assert roots1, "新建加热塔至少要从 1 个真实正中热口引出热管"
    # 所有热管必须通过正中热口连通回加热塔（绝不能只靠角格虚连）
    seen1 = set(roots1)
    q1 = list(roots1)
    while q1:
        cx, cy = q1.pop()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nb = (cx + dx, cy + dy)
            if nb in pipe_set1 and nb not in seen1:
                seen1.add(nb)
                q1.append(nb)
    assert seen1 == pipe_set1, f"存在未连到正中热口的孤立热管：{pipe_set1 - seen1}（所有相邻={pipe_set1 & all_adj}）"

    # 2) 已有加热塔在偶数/奇数 .5 坐标（tx=20 → center 21.5，Python round(21.5)=22 曾右偏 +1）
    for tx, ty in ((20, 140), (21, 141)):
        c2, g2 = _make_sa(tmp_path / f"exist_{tx}", surface="aquilo")
        # 已有加热塔占 [tx..tx+2]×[ty..ty+2]，中心 (tx+1.5, ty+1.5)
        for ix in range(3):
            for iy in range(3):
                g2.occ[(tx + ix, ty + iy)] = "heating-tower"
        g2.heat_sources = [{"x": tx + 1.5, "y": ty + 1.5, "name": "heating-tower", "temp": 800, "fuel": 20}]
        # 冻住管道在正北 5 格外，强制从北正中热口 (tx+1, ty-1) 引管
        fx, fy = tx + 1, ty - 6
        g2.occ[(fx, fy)] = "pipe"
        g2.frozen_entities = [{"x": fx + 0.5, "y": fy + 0.5, "name": "pipe", "box": [fx, fy, fx + 1, fy + 1]}]

        p2 = dfn.plan_defense(c2, "p1")
        st2 = next(s for s in p2.steps if s.kind == "defense")
        ents2 = dfn.step_entities(c2, st2)
        assert not any(e.name == dfn.HEATING_TOWER for e in ents2), "应直接复用已有加热塔，不重复建塔"
        pipe_set2 = {e.tile for e in ents2 if e.name == dfn.HEAT_PIPE}
        true_mids2 = {(tx + 1, ty - 1), (tx + 1, ty + 3), (tx - 1, ty + 1), (tx + 3, ty + 1)}
        # 必须从北正中热口 (tx+1, ty-1) 实打实落第一根热管，无 1 格断口
        assert (tx + 1, ty - 1) in pipe_set2, f"tx={tx} 应命中北正中热口 {(tx + 1, ty - 1)}，实际={sorted(pipe_set2)}"
        assert pipe_set2 & true_mids2
        # 全程无重叠且连通到 (fx, fy) 外沿
        assert not (pipe_set2 & set(g2.occ))
        assert (tx + 1, ty - 5) in pipe_set2

    # 3) 已有 5×5 nuclear-reactor（tx=20, ty=140，中心 22.5, 142.5）仅从 12 个真实边热口引管
    c3, g3 = _make_sa(tmp_path / "exist_nuc", surface="aquilo")
    for ix in range(5):
        for iy in range(5):
            g3.occ[(20 + ix, 140 + iy)] = "nuclear-reactor"
    g3.heat_sources = [{"x": 22.5, "y": 142.5, "name": "nuclear-reactor", "temp": 800, "fuel": 5}]
    # 冻住管道在西侧偏北 (17, 140)，正好对准核反应堆西上热口 (19, 140)
    g3.occ[(17, 140)] = "pipe"
    g3.frozen_entities = [{"x": 17.5, "y": 140.5, "name": "pipe", "box": [17, 140, 18, 141]}]
    p3 = dfn.plan_defense(c3, "p1")
    st3 = next(s for s in p3.steps if s.kind == "defense")
    ents3 = dfn.step_entities(c3, st3)
    assert not any(e.name == dfn.HEATING_TOWER for e in ents3)
    pipe_set3 = {e.tile for e in ents3 if e.name == dfn.HEAT_PIPE}
    nuc_ports = (
        {(22 + d, 142 + s) for s in (-3, 3) for d in (-2, 0, 2)}
        | {(22 + s, 142 + d) for s in (-3, 3) for d in (-2, 0, 2)}
    )
    assert pipe_set3 & nuc_ports, f"核反应堆热管应接在 12 个真实边热口上，实际={sorted(pipe_set3)}"


def test_aquilo_large_fusion_reactor_and_rocket_silo_thermal_with_fuel_feed(tmp_path: Path) -> None:
    """回归：Aquilo 6×6 fusion-reactor + 9×9 rocket-silo（即使未给 box 也按真实尺寸算外围）热管触达双建筑 + 燃料机械臂朝向正确。"""
    c, g = _make_sa(tmp_path / "aq_big", surface="aquilo")
    # 6×6 fusion-reactor 占 [20..25]×[135..140]，中心 (23.0, 138.0)
    # 9×9 rocket-silo 占 [28..36]×[135..143]，中心 (32.5, 139.5)
    for tx in range(20, 26):
        for ty in range(135, 141):
            g.occ[(tx, ty)] = "fusion-reactor"
    for tx in range(28, 37):
        for ty in range(135, 144):
            g.occ[(tx, ty)] = "rocket-silo"
    g.frozen_entities = [
        {"x": 23.0, "y": 138.0, "name": "fusion-reactor"},
        {"x": 32.5, "y": 139.5, "name": "rocket-silo"},
    ]
    plan = dfn.plan_defense(c, "p1")
    st = next(s for s in plan.steps if s.kind == "defense")
    ents = dfn.step_entities(c, st)
    towers = [e for e in ents if e.name == dfn.HEATING_TOWER]
    pipes = [e for e in ents if e.name == dfn.HEAT_PIPE]
    chests = [e for e in ents if e.name == "steel-chest"]
    ins = [e for e in ents if e.name in c.data.inserters]
    assert towers and pipes and chests and ins
    # 零碰撞、不压建筑内部
    all_tiles = [t for e in ents for t in e.tiles()]
    assert len(all_tiles) == len(set(all_tiles))
    assert not (set(all_tiles) & set(g.occ))
    # 燃料机械臂从箱子抓、放进加热塔（d 指向取料格，OPPOSITE[d] 指向放料格）
    from server.geometry.templates.base import DIRV, OPPOSITE
    tower_tiles = {t for tw in towers for t in tw.tiles()}
    chest_tiles = {ch.tile for ch in chests}
    for ie in ins:
        dx, dy = DIRV[ie.d]
        odx, ody = DIRV[OPPOSITE[ie.d]]
        assert (ie.x + dx, ie.y + dy) in chest_tiles
        assert (ie.x + odx, ie.y + ody) in tower_tiles
    # 热管/加热塔触达两座大型建筑各自的外围 1 格
    hot_tiles = {t for e in towers + pipes for t in e.tiles()}
    for bx0, by0, bx1, by1 in ((20, 135, 26, 141), (28, 135, 37, 144)):
        ring = {(x, y) for x in range(bx0 - 1, bx1 + 1) for y in range(by0 - 1, by1 + 1)} - {
            (x, y) for x in range(bx0, bx1) for y in range(by0, by1)
        }
        assert hot_tiles & ring, (bx0, by0, bx1, by1)


def test_gleba_maintain_defense_multi_ammo_items_by_turret_no_explosive(tmp_path: Path) -> None:
    """回归：Gleba/SA 维护补弹自动传 items_by_turret 覆盖 rocket/railgun/artillery，且火箭绝不误升 explosive-rocket。"""
    c, g = _make_sa(tmp_path / "gleba_rearm", surface="gleba")
    c.refresh_game_data = lambda: {}  # type: ignore[method-assign]
    assert "explosive-rocket" in c.tech.enabled
    c.maintain_defense(min_ammo=20, fill=50, build_mode="instant", rebuild=False, repair=False)
    rearm_args = g.rearm_calls[-1]
    ibt = rearm_args.get("items_by_turret") or {}
    assert ibt[dfn.TURRET]["item"] == "uranium-rounds-magazine"
    assert ibt[dfn.ROCKET]["item"] == "rocket", "基地防线默认绝不自动装爆炸火箭防友伤"
    assert ibt[dfn.RAILGUN]["item"] == "railgun-ammo"
    assert ibt[dfn.ARTILLERY]["item"] == "artillery-shell"


def test_vulcanus_demolisher_killbox_tesla_and_artillery_tiers(tmp_path: Path) -> None:
    """回归：火山星 plan_demolisher_killbox 支持全部 4 档（含 tesla 4×4 电网阵 与 artillery 3×3 远距重炮阵）。"""
    c, g = _make_sa(tmp_path / "vulc_kb", surface="vulcanus")
    g.demolishers = [{
        "id": "t:160:160:288:288",
        "bbox": [160, 160, 288, 288],
        "center": [224, 224],
        "demolishers": [{"name": "medium-demolisher", "x": 220, "y": 210, "hp": 100000, "max_hp": 100000}],
    }]

    # 1) Tesla 杀伤阵：6 座 4×4 特斯拉 + 电杆，自动外推至西界外 x <= 160
    p_ts = dfn.plan_demolisher_killbox(c, "p_ts", target_pos=(175, 210), tier="tesla", count=6)
    st_ts = next(s for s in p_ts.steps if s.kind == "defense")
    ents_ts = dfn.step_entities(c, st_ts)
    teslas = [e for e in ents_ts if e.name == dfn.TESLA]
    poles_ts = [e for e in ents_ts if e.name in c.data.poles]
    assert len(teslas) == 6 and all((e.w, e.h) == (4, 4) for e in teslas)
    assert all(e.x + e.w <= 160 for e in teslas)
    assert poles_ts
    tiles_ts = [t for e in ents_ts for t in e.tiles()]
    assert len(tiles_ts) == len(set(tiles_ts))

    # 2) Artillery 重炮阵：4 座 3×3 重炮配 artillery-shell，外推至边界外至少 32 格（避开 min_range=32）
    p_ar = dfn.plan_demolisher_killbox(c, "p_ar", target_pos=(175, 210), tier="artillery", count=4)
    st_ar = next(s for s in p_ar.steps if s.kind == "defense")
    ents_ar = dfn.step_entities(c, st_ar)
    arts = [e for e in ents_ar if e.name == dfn.ARTILLERY]
    assert len(arts) == 4 and all((e.w, e.h) == (3, 3) and e.ammo == ("artillery-shell", dfn.ARTILLERY_AMMO_FILL) for e in arts)
    assert all(e.x + e.w <= 160 - 30 for e in arts), [(e.x, e.y) for e in arts]
    tiles_ar = [t for e in ents_ar for t in e.tiles()]
    assert len(tiles_ar) == len(set(tiles_ar))

