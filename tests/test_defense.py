"""防御工事（server/defense.py）：AI 产线场地就地一圈机枪炮塔，建好就装弹；离虫巢远的不设防；
炮塔不挨着已有建筑、不进总线以后要用的地方；没研究先排科技；墙可选；补弹按模式下发。"""

from __future__ import annotations

from pathlib import Path

from server.operations import defense as dfn
from server.rules.tech import Tech, TechState
from tests.test_commander import D, make


def _setup(tmp_path: Path, tech: TechState | None = None):  # type: ignore[no-untyped-def]
    c, g = make(tmp_path, tech)
    g.power_nets = []
    c.init_main_bus(0, 0, ["iron-ore"])
    assert c.build_smelting_line("iron-ore", 0.5)["ok"]
    # 一片矿场在总线南边 120 格（AI 的产污染建筑），虫巢在它东南 28 格
    g.ai_cells = [{"x0": 10, "y0": 130, "x1": 40, "y1": 150, "n": 12}]
    g.enemies = [{"x": 60, "y": 170, "spawners": 4, "worms": 2}]      # 离场地 28 格：污染云够得着，整圈
    return c, g


def test_ring_of_turrets_around_threatened_site(tmp_path: Path) -> None:
    c, g = _setup(tmp_path)
    brief = c.plan_defense()
    plan = c.plans[brief["id"]]
    steps = [s for s in plan.steps if s.kind == "defense"]
    assert len(steps) == 1
    st = steps[0]
    tur = [tuple(t) for t in st.params["turrets"]]
    # 周长 2*(30+8 + 20+8) = 132 格，每 14 格一座 → 10 座左右，四个角都有
    assert 8 <= len(tur) <= 12, tur
    assert plan.bom[dfn.TURRET] == len(tur)
    item = dfn.ammo_item(c)                  # 全科技时是铀弹匣（已解锁里最好的）
    assert item == "uranium-rounds-magazine"
    assert plan.bom[item] == len(tur) * dfn.AMMO_FILL
    # 都在场地外框外面、离外框不超过 MARGIN + SEARCH + 1，彼此不重叠
    for x, y in tur:
        assert not (10 <= x < 40 and 130 <= y < 150)
        assert 10 - 9 <= x <= 40 + 9 and 130 - 9 <= y <= 150 + 9
    cells = [(x + i, y + j) for x, y in tur for i in range(2) for j in range(2)]
    assert len(cells) == len(set(cells))
    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], res
    built = [e for lb, e in g.built if e["n"] == "gun-turret"]
    assert len(built) == len(tur)
    assert all(e["am"] == {"i": item, "n": dfn.AMMO_FILL} for e in built)
    # 炮塔一格都没压在已建的产线上，也不贴着（离 AI 建筑至少 1 格）
    occ = {t for lb, e in g.built if e["n"] != "gun-turret" for t in g.footprint(e)}
    for e in built:
        for tx, ty in g.footprint(e):
            assert not any((tx + dx, ty + dy) in occ for dx in (-1, 0, 1) for dy in (-1, 0, 1))
    st2 = c.defense_status()
    assert st2["turrets"] == len(tur) and st2["ammo_total"] == len(tur) * dfn.AMMO_FILL


def test_far_from_nests_is_left_alone(tmp_path: Path) -> None:
    c, g = _setup(tmp_path)
    g.enemies = [{"x": 2000, "y": 2000, "spawners": 4, "worms": 0}]
    brief = c.plan_defense(threat_radius=400)
    assert not any(s["kind"] == "defense" for s in brief["steps"])
    assert any("没有虫巢" in w for w in brief["warnings"])


def test_bus_reserved_area_has_no_turrets(tmp_path: Path) -> None:
    """总线模块那片场地：炮塔不进车道带上方 12 行、不进总线东头以后放产线的地方。"""
    c, g = _setup(tmp_path)
    st = c.bm.state
    gm = st.geom
    g.ai_cells = [{"x0": st.x0, "y0": gm.slot_y, "x1": st.end_x, "y1": gm.slot_y + 12, "n": 8}]
    g.enemies = [{"x": st.end_x + 30, "y": gm.slot_y + 40, "spawners": 3, "worms": 0}]
    brief = c.plan_defense()
    plan = c.plans[brief["id"]]
    tur = [tuple(t) for s in plan.steps if s.kind == "defense" for t in s.params["turrets"]]
    assert tur
    top = gm.north_edge(len(st.lanes)) - 12
    for x, y in tur:
        for i in range(2):
            for j in range(2):
                tx, ty = x + i, y + j
                assert not (st.x0 - 2 <= tx and top <= ty < gm.slot_y), (x, y)
                assert not (st.end_x <= tx < st.end_x + 200 and top <= ty < gm.slot_y + 40), (x, y)


def test_turret_research_goes_first(tmp_path: Path) -> None:
    tech = TechState(known=set(D.recipes), enabled=set(D.recipes) - {"gun-turret"})
    tech.techs["gun-turret"] = Tech(name="gun-turret", researched=False, prereqs=[], unlocks=["gun-turret"], count=10,
                                    ingredients={"automation-science-pack": 1}, seconds=10)
    c, g = _setup(tmp_path, tech)
    brief = c.plan_defense()
    assert brief["steps"][0]["kind"] == "research"
    plan = c.plans[brief["id"]]
    assert all(s.status == "waiting_research" for s in plan.steps if s.kind == "defense")
    c.execute_plan(brief["id"], build_mode="instant")
    assert "gun-turret" in g.research
    assert not any(e["n"] == "gun-turret" for _, e in g.built)


def test_walls_optional(tmp_path: Path) -> None:
    c, g = _setup(tmp_path)
    plan = c.plans[c.plan_defense(walls=True)["id"]]
    st = next(s for s in plan.steps if s.kind == "defense")
    assert st.params["walls"] and plan.bom[dfn.WALL] == len(st.params["walls"])
    walls = {tuple(t) for t in st.params["walls"]}
    tur = {(x + i, y + j) for x, y in st.params["turrets"] for i in range(2) for j in range(2)}
    assert not walls & tur


def test_resupply_passes_mode(tmp_path: Path) -> None:
    c, g = _setup(tmp_path)
    c.resupply_turrets(min_ammo=20, fill=50, build_mode="character")
    a = g.rearm_calls[-1]
    assert a["mode"] == "character" and a["min"] == 20 and a["fill"] == 50 and a["item"] == dfn.ammo_item(c)


def test_resupply_rebuilds_lost_turrets(tmp_path: Path) -> None:
    c, g = _setup(tmp_path)
    brief = c.plan_defense()
    c.execute_plan(brief["id"], build_mode="instant")
    n = sum(1 for _, e in g.built if e["n"] == dfn.TURRET)
    # 虫子拆掉两座
    lost = [e for _, e in g.built if e["n"] == dfn.TURRET][:2]
    g.built = [(lb, e) for lb, e in g.built if e not in lost]
    for e in lost:
        for t in g.footprint(e):
            g.occ.pop(t, None)
    out = c.resupply_turrets(build_mode="instant")
    assert out["rebuilt"] >= 2
    assert sum(1 for _, e in g.built if e["n"] == dfn.TURRET) >= n


def test_far_nest_gets_lighter_defense(tmp_path: Path) -> None:
    """离虫巢超过 nest_clear（污染云够不着）：只在朝虫巢那一侧放炮塔、弹药减半——炮塔和弹匣都比整圈少。"""
    c, g = _setup(tmp_path)
    full = c.plans[c.plan_defense()["id"]]
    g.enemies = [{"x": 200, "y": 230, "spawners": 4, "worms": 0}]     # 离场地约 180 格（> 128）
    side = c.plans[c.plan_defense()["id"]]
    fs = next(s for s in full.steps if s.kind == "defense")
    ss = next(s for s in side.steps if s.kind == "defense")
    assert fs.params["tier"] == "整圈" and ss.params["tier"] == "朝虫巢一侧"
    assert len(ss.params["turrets"]) < len(fs.params["turrets"])
    item = dfn.ammo_item(c)
    assert side.bom[item] < full.bom[item]
    assert ss.params["ammo"][1] == dfn.AMMO_FILL // 2
    # 朝东南：炮塔都在场地中心的东边或南边
    for x, y in ss.params["turrets"]:
        assert x + 1 >= 25 or y + 1 >= 140, (x, y)


def test_laser_and_mixed_turrets_with_power_and_radar(tmp_path: Path) -> None:
    """激光炮塔与机枪+激光混合防线：自动配电线杆连接总线电网、配通电雷达，且 defense_status 不把激光计入 0 弹药。"""
    c, g = _setup(tmp_path)
    brief = c.plan_defense(turret="mixed", walls=True, wall_layers=2, gates=True, radar=True)
    plan = c.plans[brief["id"]]
    st = next(s for s in plan.steps if s.kind == "defense")
    ents = dfn.step_entities(c, st)
    guns = [e for e in ents if e.name == dfn.TURRET]
    lasers = [e for e in ents if e.name == dfn.LASER]
    poles = [e for e in ents if e.name in c.data.poles]
    radars = [e for e in ents if e.name == dfn.RADAR]
    walls = [e for e in ents if e.name == dfn.WALL]
    gates = [e for e in ents if e.name == dfn.GATE]
    assert guns and lasers and poles and radars and walls and gates
    assert len(walls) >= 80, f"双层连续石墙应远大于碎片墙：{len(walls)}"
    # 每座激光炮塔和雷达都落在某根新建或已有电杆的供电范围内
    all_poles = [(e.x, e.y) for e in poles] + [(e.x, e.y) for e in c.bm.full_layout().entities if e.name in c.data.poles]
    pspec = c.data.poles[poles[0].name]
    for e in lasers + radars:
        assert any(dfn._covers(p, pspec, e) for p in all_poles), f"{e.name} at {e.tile} unpowered"
    # 施工后 defense_status 分类统计准确，且 ammo_min 仍为 50（不被无弹药的激光炮塔拉成 0）
    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], res
    ds = c.defense_status()
    assert ds["by_type"]["gun"] == len(guns)
    assert ds["by_type"]["laser"] == len(lasers)
    assert ds["walls"] == len(walls) and ds["gates"] == len(gates) and ds["radars"] == len(radars)
    assert ds["ammo_min"] == dfn.AMMO_FILL


def test_dedupe_prevents_duplicate_turrets(tmp_path: Path) -> None:
    """幂等增量设防：已设防场地再次调用 plan_defense 跳过已被现有炮塔覆盖的点，不会叠双层炮塔。"""
    c, g = _setup(tmp_path)
    p1 = c.plan_defense()
    assert not c.execute_plan(p1["id"], build_mode="instant")["left"]
    p2 = c.plan_defense()
    assert not any(s["kind"] == "defense" for s in p2["steps"]), p2
    assert any("已" in w and "覆盖" in w for w in p2["warnings"])


def test_flamethrower_turrets_and_pipes(tmp_path: Path) -> None:
    """火焰喷射炮塔：在迎敌面布设朝外 2×3/3×2 火焰炮塔，后排管道连通且给出进油口。"""
    c, g = _setup(tmp_path)
    brief = c.plan_defense(turret="gun", flamethrower=True, walls=True)
    plan = c.plans[brief["id"]]
    st = next(s for s in plan.steps if s.kind == "defense")
    ents = dfn.step_entities(c, st)
    flamers = [e for e in ents if e.name == dfn.FLAMER]
    pipes = [e for e in ents if e.name in ("pipe", "pipe-to-ground")]
    assert flamers and pipes
    assert isinstance(st.params.get("flamer_port"), dict) and "at" in st.params["flamer_port"]
    assert plan.bom[dfn.FLAMER] == len(flamers)


def test_maintain_defense_rebuilds_lasers_walls_and_upgrades_ammo(tmp_path: Path) -> None:
    """maintain_defense：支持升级弹匣（upgrade_ammo）、维修受损、以及按原位全量补建激光炮塔/闸门/石墙/雷达。"""
    c, g = _setup(tmp_path)
    p = c.plan_defense(turret="mixed", walls=True, gates=True, radar=True)
    assert not c.execute_plan(p["id"], build_mode="instant")["left"]
    # 模拟虫子拆掉 1 座激光炮塔、2 格墙、1 座雷达
    victims = [
        next(e for _, e in g.built if e["n"] == dfn.LASER),
        next(e for _, e in g.built if e["n"] == dfn.RADAR),
        *[e for _, e in g.built if e["n"] == dfn.WALL][:2],
    ]
    g.built = [(lb, e) for lb, e in g.built if e not in victims]
    for e in victims:
        for t in g.footprint(e):
            g.occ.pop(t, None)
    out = c.maintain_defense(min_ammo=25, fill=60, build_mode="instant", upgrade_ammo=True)
    assert out["rebuilt"] >= 4
    assert g.rearm_calls[-1].get("upgrade_ammo") is True
    assert "repair" in out and out["repair"]["mode"] == "instant"


def test_turret_low_ammo_in_watch_wake_types() -> None:
    from server.core.config import WatchSettings
    ws = WatchSettings()
    assert "turret_low_ammo" in ws.wake_types
    assert "defense_damaged" in ws.wake_types


def test_auto_turret_mode_uses_power_headroom_and_laser_tech(tmp_path: Path) -> None:
    """turret='auto'：解锁激光且电网余量 ≥ 2 MW 选 mixed；余量不足或未解锁激光退回 gun。"""
    c, g = _setup(tmp_path)
    budget: dict[str, object] = {"generators": {"steam-engine": {"n": 4, "w": 4 * 9e5}}, "boilers": 2, "use_w": 2.5e6}
    orig = g.call

    def call(cmd: str, args: dict[str, object] | None = None) -> object:
        if cmd == "power_budget":
            return budget
        return orig(cmd, args)  # type: ignore[arg-type]

    g.call = call  # type: ignore[method-assign]
    # 余量 3.6*0.95 - 2.5 = 0.92 MW < 2 MW → 退回 gun
    low_b = c.plan_defense(turret="auto")
    assert low_b["tiers"]["turret"] == "gun"
    low_ents = dfn.step_entities(c, next(s for s in c.plans[low_b["id"]].steps if s.kind == "defense"))
    assert all(e.name == dfn.TURRET for e in low_ents)

    # 扩容至 20 台蒸汽机（18 MW，余量 15.1 MW ≥ 2 MW）→ 选 mixed（机枪 + 激光 + 电杆）
    budget["generators"] = {"steam-engine": {"n": 20, "w": 20 * 9e5}}
    budget["boilers"] = 10
    budget["use_w"] = 2.0e6
    hi_b = c.plan_defense(turret="auto")
    assert hi_b["tiers"]["turret"] == "mixed"
    hi_ents = dfn.step_entities(c, next(s for s in c.plans[hi_b["id"]].steps if s.kind == "defense"))
    assert any(e.name == dfn.TURRET for e in hi_ents)
    assert any(e.name == dfn.LASER for e in hi_ents)
    assert any(e.name in c.data.poles for e in hi_ents)

    # 电网余量充足但未解锁激光炮塔科技 → 仍退回 gun
    c.tech = TechState(known=set(D.recipes), enabled=set(D.recipes) - {dfn.LASER})
    no_laser_b = c.plan_defense(turret="auto")
    assert no_laser_b["tiers"]["turret"] == "gun"


def test_double_wall_layers_with_aligned_gates_and_no_collisions(tmp_path: Path) -> None:
    """wall_layers=2 + gates=True：四面双层连续石墙、内外层闸门严格对齐与正确朝向、全实体零碰撞。"""
    from server.geometry.templates.base import E, N

    c, g = _setup(tmp_path)
    brief = c.plan_defense(turret="gun", walls=True, wall_layers=2, gates=True)
    plan = c.plans[brief["id"]]
    st = next(s for s in plan.steps if s.kind == "defense")
    ents = dfn.step_entities(c, st)
    walls = [e for e in ents if e.name == dfn.WALL]
    gates = [e for e in ents if e.name == dfn.GATE]
    assert walls and gates

    # 所有实体占地零重叠
    all_tiles = [t for e in ents for t in e.tiles()]
    assert len(all_tiles) == len(set(all_tiles)), "防线实体存在格子碰撞"

    # 场地 (10,130)–(40,150)，MARGIN=4 → 周长 x∈[6,44], y∈[126,154]，base_out=3
    # 北墙双层 y=123（内）与 y=122（外），南墙 y=158（内）与 y=159（外）
    # 西墙 x=3（内）与 x=2（外），东墙 x=48（内）与 x=49（外）
    wall_or_gate = {(e.x, e.y) for e in walls + gates}
    for y_in, y_out in ((123, 122), (158, 159)):
        assert sum(1 for x in range(3, 49) if (x, y_in) in wall_or_gate) >= 40
        assert sum(1 for x in range(3, 49) if (x, y_out) in wall_or_gate) >= 40
    for x_in, x_out in ((3, 2), (48, 49)):
        assert sum(1 for y in range(123, 159) if (x_in, y) in wall_or_gate) >= 30
        assert sum(1 for y in range(123, 159) if (x_out, y) in wall_or_gate) >= 30

    # 闸门在内外两层严格对齐且朝向正确（水平墙朝东 E，竖直墙朝北 N）
    gate_map = {(e.x, e.y): e.d for e in gates}
    horiz_in = [(x, y) for (x, y), d in gate_map.items() if y in (123, 158)]
    vert_in = [(x, y) for (x, y), d in gate_map.items() if x in (3, 48)]
    assert horiz_in and vert_in
    for x, y in horiz_in:
        assert gate_map[(x, y)] == E
        y_out = 122 if y == 123 else 159
        assert gate_map.get((x, y_out)) == E, f"水平双层闸门未对齐: {(x, y)} -> {(x, y_out)}"
    for x, y in vert_in:
        assert gate_map[(x, y)] == N
        x_out = 2 if x == 3 else 49
        assert gate_map.get((x_out, y)) == N, f"竖直双层闸门未对齐: {(x, y)} -> {(x_out, y)}"


def test_flamethrower_orientation_manifold_and_oil_hookup(tmp_path: Path) -> None:
    """flamethrower=True：朝向虫巢、后排管道/地下管与进油口匹配，施工时优先接轻油再回退原油管网。"""
    from server.geometry.templates.base import E, N, S, W

    c, g = _setup(tmp_path)
    # 虫巢在正南 → 火焰炮塔朝南（S），后排管在 y=row_y（北侧），地下管朝西/东成对衔接
    g.enemies = [{"x": 25, "y": 190, "spawners": 4, "worms": 2}]
    brief = c.plan_defense(turret="gun", flamethrower=True, walls=True)
    plan = c.plans[brief["id"]]
    st = next(s for s in plan.steps if s.kind == "defense")
    ents = dfn.step_entities(c, st)
    all_tiles = [t for e in ents for t in e.tiles()]
    assert len(all_tiles) == len(set(all_tiles)), "火焰炮塔防线实体存在碰撞"

    flamers = sorted([e for e in ents if e.name == dfn.FLAMER], key=lambda e: e.x)
    pipes = [e for e in ents if e.name in ("pipe", "pipe-to-ground")]
    assert len(flamers) >= 2 and pipes
    assert all(e.d == S and (e.w, e.h) == (2, 3) for e in flamers)
    pipe_y = flamers[0].y
    assert all(p.y == pipe_y for p in pipes), pipes
    # 相邻火焰炮塔由成对地下管道（W/E 相对）衔接，最西端带进油管道且 flamer_port 紧贴其外侧
    ptgs = [p for p in pipes if p.name == "pipe-to-ground"]
    assert len(ptgs) == 2 * (len(flamers) - 1)
    for idx, (fa, fb) in enumerate(zip(flamers, flamers[1:])):
        p_left = next(p for p in ptgs if p.x == fa.x + 2 and p.y == pipe_y)
        p_right = next(p for p in ptgs if p.x == fb.x - 1 and p.y == pipe_y)
        assert p_left.d == W and p_right.d == E, (idx, p_left, p_right)
    intake = next(p for p in pipes if p.name == "pipe" and p.x == flamers[0].x - 1 and p.y == pipe_y)
    fport = st.params["flamer_port"]
    assert fport["at"] == [intake.x - 1, pipe_y] and fport["rate"] == round(len(flamers) * 3.0, 2)

    # 虫巢在正北 → 火焰炮塔朝北（N），后排管在 y=row_y+2（南侧）
    g.enemies = [{"x": 25, "y": 90, "spawners": 4, "worms": 2}]
    brief_n = c.plan_defense(turret="gun", flamethrower=True, walls=True, dedupe=False)
    st_n = next(s for s in c.plans[brief_n["id"]].steps if s.kind == "defense")
    ents_n = dfn.step_entities(c, st_n)
    flamers_n = [e for e in ents_n if e.name == dfn.FLAMER]
    pipes_n = [e for e in ents_n if e.name in ("pipe", "pipe-to-ground")]
    assert flamers_n and all(e.d == N for e in flamers_n)
    assert all(p.y == flamers_n[0].y + 2 for p in pipes_n)

    # 验证施工时 FluidSupplier 接油：已有轻油产线时优先接入轻油管网
    c.fluids.register_producer("prod:ref-1:light", "light-oil", (-10, 150), 20.0)
    fluid_calls: list[tuple[str, tuple[int, int], float]] = []

    def fake_supply(sid: str, fluid: str, target: tuple[int, int], rate: float, anchors: list[tuple[int, int]],
                    mode: str, pole: str, **kw: object) -> dict[str, object]:
        fluid_calls.append((fluid, target, rate))
        return {"ok": True, "id": sid, "source": "tee"}

    c.fluids.supply = fake_supply  # type: ignore[method-assign]
    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], res
    assert fluid_calls == [("light-oil", tuple(fport["at"]), fport["rate"])]
    assert "火焰炮塔已接入 light-oil 管网" in st.note


def test_dedupe_skips_covered_site_and_defends_new_expansion(tmp_path: Path) -> None:
    """dedupe=True：已设防场地二次规划返回 0 防御步骤；新增第二片场地时仅给新场地设防。"""
    c, g = _setup(tmp_path)
    p1 = c.plan_defense(dedupe=True)
    assert not c.execute_plan(p1["id"], build_mode="instant")["left"]

    # 原场地再规划：dedupe=True 跳过，dedupe=False 仍出步骤
    p2 = c.plan_defense(dedupe=True)
    assert not [s for s in p2["steps"] if s["kind"] == "defense"]
    p2_raw = c.plan_defense(dedupe=False)
    assert len([s for s in p2_raw["steps"] if s["kind"] == "defense"]) == 1

    # 基地向西扩建一片新场地并受新虫巢威胁：dedupe=True 仅给新场地生成 1 步防御
    g.ai_cells.append({"x0": -160, "y0": 130, "x1": -130, "y1": 150, "n": 10})
    g.enemies.append({"x": -180, "y": 170, "spawners": 3, "worms": 1})
    p3 = c.plan_defense(dedupe=True)
    def_steps = [s for s in c.plans[p3["id"]].steps if s.kind == "defense"]
    assert len(def_steps) == 1
    assert def_steps[0].params["site"][0] == -160


def test_maintain_defense_character_mode_rebuild_repair_upgrade(tmp_path: Path) -> None:
    """character 模式 maintain_defense：顺序下发升级弹匣补弹、全量战损补建、以及受损维修。"""
    c, g = _setup(tmp_path)
    p = c.plan_defense(turret="mixed", walls=True, gates=True)
    assert not c.execute_plan(p["id"], build_mode="instant")["left"]

    # 模拟战损：拆掉 1 座机枪炮塔、1 座激光炮塔、2 格石墙
    victims = [
        next(e for _, e in g.built if e["n"] == dfn.TURRET),
        next(e for _, e in g.built if e["n"] == dfn.LASER),
        *[e for _, e in g.built if e["n"] == dfn.WALL][:2],
    ]
    g.built = [(lb, e) for lb, e in g.built if e not in victims]
    for e in victims:
        for t in g.footprint(e):
            g.occ.pop(t, None)

    g.calls.clear()
    out = c.maintain_defense(min_ammo=25, fill=60, build_mode="character", rebuild=True, repair=True, upgrade_ammo=True)
    cmds = [cmd for cmd, _ in g.calls]
    assert cmds == ["rearm_turrets", "build", "repair_defense"], cmds

    rearm_args = g.rearm_calls[-1]
    assert rearm_args["mode"] == "character" and rearm_args["upgrade_ammo"] is True
    assert rearm_args["min"] == 25 and rearm_args["fill"] == 60
    assert rearm_args["item"] == dfn.ammo_item(c) and rearm_args["agent"] == c.s.agent_id

    build_args = next(a for cmd, a in g.calls if cmd == "build")
    assert build_args["mode"] == "character" and build_args["label"] == "defense-rebuild" and build_args["atomic"] is False
    turret_specs = [e for e in build_args["entities"] if e["n"] == dfn.TURRET]
    assert turret_specs and all(e["am"] == {"i": dfn.ammo_item(c), "n": 60} for e in turret_specs)
    assert out["rebuilt"] >= 4 and out["rebuild_job"] is not None

    repair_args = next(a for cmd, a in g.calls if cmd == "repair_defense")
    assert repair_args["mode"] == "character" and repair_args["all"] is False and repair_args["agent"] == c.s.agent_id
    assert out["repair"]["mode"] == "character"

    # rebuild=False, repair=False 时只补弹，不发 build 和 repair_defense
    g.calls.clear()
    out2 = c.maintain_defense(build_mode="character", rebuild=False, repair=False, upgrade_ammo=False)
    assert [cmd for cmd, _ in g.calls] == ["rearm_turrets"]
    assert "rebuilt" not in out2 and "repair" not in out2


def test_exec_defense_real_flamethrower_oil_hookup(tmp_path: Path) -> None:
    """真实 FakeGame（不 mock FluidSupplier）：施工火焰炮塔后 extra_world 识别同流体进油管并自动接通原油管网。"""
    from server.geometry.templates.fluids import FLUID_ENTITIES, check_fluids, fluid_role

    c, g = _setup(tmp_path)
    g.enemies = [{"x": 25, "y": 190, "spawners": 4, "worms": 2}]
    # 在防线西南侧（避开 coal (-60,120,-20,160)）放置一口高产原油井（450,000 储量 = 15/s，够 3 座火焰炮塔 9/s × 1.2）
    g.ores["crude-oil"] = (-35, 180, -34, 181)
    g.ore_amount = 450_000
    orig = g.call
    g.call = lambda cmd, args=None: {"missing": 0} if cmd == "generate_chunks" else orig(cmd, args)  # type: ignore[method-assign]

    brief = c.plan_defense(turret="gun", flamethrower=True, walls=True)
    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], res
    st = next(s for s in c.plans[brief["id"]].steps if s.kind == "defense")
    assert "火焰炮塔已接入 crude-oil 管网" in st.note, (st.note, st.warnings)
    assert not st.warnings, st.warnings
    assert any(lb.startswith("fluid:defense:") and e["n"] == "pumpjack" for lb, e in g.built)

    # 离线流体校验：防线母管 + 原油支线无配对/混流错误
    def_ents = [
        e.model_copy(update={"role": fluid_role("crude-oil")}) if e.role == "defense-pipe" else e
        for e in dfn.step_entities(c, st)
    ]
    oil_rec = next(r for k, r in c.supplier.recs.items() if k.startswith("defense:"))
    fl_ents = [e for e in def_ents + oil_rec.entities if e.name in FLUID_ENTITIES]
    rep = check_fluids(fl_ents, D, fed=False)
    assert not rep.issues, rep.issues


def test_flamethrower_multihop_ptg_manifold_connects_wide_and_east_sites(tmp_path: Path) -> None:
    """火焰炮塔间距超过单段地下管上限（> 10 格）时，多跳 PTG + 管道端到端串联全部炮塔且零配对错误。"""
    from server.geometry.templates.base import add
    from server.geometry.templates.fluids import PIPE, PTG, ptg_pairs

    def assert_manifold_connected(ents: list[object], axis: str) -> None:
        from server.geometry.templates.base import Entity
        el: list[Entity] = ents  # type: ignore[assignment]
        flamers = [e for e in el if e.name == dfn.FLAMER]
        pipes = [e for e in el if e.name in (PIPE, PTG)]
        assert len(flamers) >= 2 and pipes
        all_tiles = [t for e in el for t in e.tiles()]
        assert len(all_tiles) == len(set(all_tiles)), "防线实体存在碰撞"

        pairs, issues = ptg_pairs(pipes)
        assert not issues, issues

        # 建无向连通图：相邻管道/PTG 地上口互通，成对 PTG 地下互通，火焰炮塔两后排口互通
        adj: dict[tuple[int, int], set[tuple[int, int]]] = {}

        def link(u: tuple[int, int], v: tuple[int, int]) -> None:
            adj.setdefault(u, set()).add(v)
            adj.setdefault(v, set()).add(u)

        pipe_set = {e.tile for e in pipes}
        for i, p in enumerate(pipes):
            if p.name == PIPE:
                for d in (0, 4, 8, 12):
                    nb = add(p.tile, d)
                    if nb in pipe_set:
                        link(p.tile, nb)
            else:
                nb = add(p.tile, p.d)
                link(p.tile, nb)
                if i in pairs:
                    link(p.tile, pipes[pairs[i]].tile)
        # 每座火焰炮塔自身两后排口连通，且向外连接对应端口格
        fl_nodes: list[tuple[int, int]] = []
        for f in flamers:
            if axis == "h":
                py = f.y if f.d == 8 else f.y + 2
                a, b = (f.x, py), (f.x + 1, py)
                link(a, b)
                link(a, (f.x - 1, py))
                link(b, (f.x + 2, py))
            else:
                px = f.x if f.d == 4 else f.x + 2
                a, b = (px, f.y), (px, f.y + 1)
                link(a, b)
                link(a, (px, f.y - 1))
                link(b, (px, f.y + 2))
            fl_nodes.append(a)

        # 从第一座火焰炮塔出发 BFS 必须能到达全部火焰炮塔
        seen = {fl_nodes[0]}
        stack = [fl_nodes[0]]
        while stack:
            cur = stack.pop()
            for nb in adj.get(cur, ()):
                if nb not in seen:
                    seen.add(nb)
                    stack.append(nb)
        for fn in fl_nodes:
            assert fn in seen, f"火焰炮塔 {fn} 与母管断开（flamers={[(f.x, f.y) for f in flamers]}, pipes={[(p.name, p.x, p.y, p.d) for p in pipes]}）"

    # 1) 宽场地（60×20）正南迎敌：相邻火焰炮塔跨度 > 10 格，需多跳 PTG
    c, g = _setup(tmp_path)
    g.ai_cells = [{"x0": 0, "y0": 130, "x1": 60, "y1": 150, "n": 20}]
    g.enemies = [{"x": 30, "y": 190, "spawners": 4, "worms": 2}]
    b_wide = c.plan_defense(turret="gun", flamethrower=True, walls=True)
    st_w = next(s for s in c.plans[b_wide["id"]].steps if s.kind == "defense")
    ents_w = dfn.step_entities(c, st_w)
    flamers_w = sorted([e for e in ents_w if e.name == dfn.FLAMER], key=lambda e: e.x)
    assert max(b.x - a.x - 3 for a, b in zip(flamers_w, flamers_w[1:])) >= 11
    assert_manifold_connected(ents_w, "h")

    # 2) 默认 30×20 场地正东迎敌（跨度 11 格，穿过东侧机枪炮塔光晕）
    g.ai_cells = [{"x0": 10, "y0": 130, "x1": 40, "y1": 150, "n": 12}]
    g.enemies = [{"x": 80, "y": 140, "spawners": 4, "worms": 2}]
    b_east = c.plan_defense(turret="gun", flamethrower=True, walls=True, dedupe=False)
    st_e = next(s for s in c.plans[b_east["id"]].steps if s.kind == "defense")
    assert_manifold_connected(dfn.step_entities(c, st_e), "v")


def test_dedupe_full_mixed_walls_radar_flamethrower_zero_duplicates(tmp_path: Path) -> None:
    """全配置防线（mixed + walls + radar + flamethrower）施工后再调 plan_defense(dedupe=True)：0 重复步骤与 0 BOM。"""
    c, g = _setup(tmp_path)
    orig = g.call
    g.call = lambda cmd, args=None: {"missing": 0} if cmd == "generate_chunks" else orig(cmd, args)  # type: ignore[method-assign]
    p1 = c.plan_defense(turret="mixed", walls=True, radar=True, flamethrower=True, dedupe=True)
    assert any(s["kind"] == "defense" for s in p1["steps"])
    assert not c.execute_plan(p1["id"], build_mode="instant")["left"]
    ds = c.defense_status()
    assert ds["by_type"]["gun"] > 0 and ds["by_type"]["laser"] > 0 and ds["by_type"]["flamethrower"] > 0
    assert ds["walls"] > 0 and ds["radars"] >= 1

    p2 = c.plan_defense(turret="mixed", walls=True, radar=True, flamethrower=True, dedupe=True)
    assert not [s for s in p2["steps"] if s["kind"] == "defense"], p2
    assert not p2["bom"], p2["bom"]
    assert any("覆盖" in w for w in p2["warnings"]), p2["warnings"]


def test_flamer_port_alts_fallback_avoids_foreign_fluid(tmp_path: Path) -> None:
    """主进油口（at）贴着异种流体（如水管道）时，exec_defense 自动回退到备用口 flamer_port['alts'][0] 并接通原油。"""
    from server.logistics.mining import FluidNet, SupplyRec
    from server.geometry.templates.base import N, make as mk
    from server.geometry.templates.fluids import FLUID_ENTITIES, PIPE, check_fluids, fluid_role

    c, g = _setup(tmp_path)
    g.enemies = [{"x": 25, "y": 190, "spawners": 4, "worms": 2}]
    g.ores["crude-oil"] = (-35, 180, -34, 181)
    g.ore_amount = 450_000
    orig = g.call
    g.call = lambda cmd, args=None: {"missing": 0} if cmd == "generate_chunks" else orig(cmd, args)  # type: ignore[method-assign]

    brief = c.plan_defense(turret="gun", flamethrower=True, walls=True)
    st = next(s for s in c.plans[brief["id"]].steps if s.kind == "defense")
    fport = st.params["flamer_port"]
    assert fport.get("at") and fport.get("alts"), fport
    primary = (int(fport["at"][0]), int(fport["at"][1]))
    alt0 = (int(fport["alts"][0][0]), int(fport["alts"][0][1]))

    # 在主进油口正南 1 格放一节已登记的水管道：紧贴 primary（导致 primary 落入原油寻路的 near_foreign），但远离 alt0 与母管
    blocker = (primary[0], primary[1] + 1)
    water_pipe = mk(D, PIPE, blocker[0], blocker[1], N, role=fluid_role("water"))
    c.supplier.recs["water:blocker"] = SupplyRec(
        id="water:blocker", items=["water"], target=blocker, d=N,
        entities=[water_pipe], fluid=FluidNet(fluid="water", cap=100.0, load=0.0, root="water:blocker"),
    )
    g.occ[blocker] = "water:blocker"

    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], res
    assert "火焰炮塔已接入 crude-oil 管网" in st.note, (st.note, st.warnings)
    assert not st.warnings, st.warnings
    assert f"defense:{st.id}:crude-oil" not in c.supplier.recs
    alt_sid = f"defense:{st.id}:crude-oil:alt1"
    assert alt_sid in c.supplier.recs and c.supplier.recs[alt_sid].target == alt0

    # 离线流体校验：防线母管 + 原油支线 + 异种水管道均无混流/配对问题
    def_ents = [
        e.model_copy(update={"role": fluid_role("crude-oil")}) if e.role == "defense-pipe" else e
        for e in dfn.step_entities(c, st)
    ]
    fl_ents = [e for e in def_ents + [water_pipe] + c.supplier.recs[alt_sid].entities if e.name in FLUID_ENTITIES]
    rep = check_fluids(fl_ents, D, fed=False)
    assert not rep.issues, rep.issues



