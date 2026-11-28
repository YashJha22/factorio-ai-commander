"""布局：在主总线南侧连续放 4 个产线（冶炼 -> 绿板 -> 红瓶 -> 绿瓶），全部实体包围盒 0 重叠，
并核对物料流、车道纯净、供电、地下带配对、持久化与增量差异。运行 `pytest -s` 可看到 ASCII 布局图。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.geometry.bus_layout import BusManager, layout_diff
from server.rules.gamedata import bundled
from server.geometry.routers.belt_router import Router, RouteError
from server.geometry.templates.assembler_array import build_assembler_module
from server.geometry.templates.base import BELTS, UNDERGROUNDS, E, Entity, Layout, N, S, W, check_power, simulate_flow, underground_pairs
from server.geometry.templates.bus_tap import BusGeom, BusGeometryError, lane_entities, merge_windows
from server.geometry.templates.direct_insertion import GreenCircuitSpec, SteelSpec, build_green_circuit, build_steel
from server.geometry.templates.smelting import SmeltingSpec, build_smelting, extend_smelting, furnaces_for
from server.geometry.templates.utilities import LabSpec, SteamSpec, build_lab_array, build_steam_power

D = bundled()


def bbox_overlaps(ents: list[Entity]) -> list[tuple[Entity, Entity]]:
    """按实体包围盒 [x, x+w) × [y, y+h) 两两判重叠（扫描线），与按格子判重是两套独立实现。"""
    items = sorted(ents, key=lambda e: e.x)
    out: list[tuple[Entity, Entity]] = []
    active: list[Entity] = []
    for e in items:
        active = [a for a in active if a.x + a.w > e.x]
        for a in active:
            if a.y < e.y + e.h and e.y < a.y + a.h:
                out.append((a, e))
        active.append(e)
    return out


def four_modules(gc_machines: int = 2) -> tuple[BusManager, dict[str, Layout]]:
    bm = BusManager.create(0, 0, ["copper-plate"], supply={"copper-plate": 15.0}, data=D)
    mods = {
        "iron": build_smelting(SmeltingSpec(product="iron-plate", furnaces=furnaces_for("iron-plate", 15)), D),
        "gc": build_green_circuit(GreenCircuitSpec(circuit_machines=gc_machines), D),
        "red": build_assembler_module("automation-science-pack", 1.5, ["iron-plate", "copper-plate"],
                                      "assembling-machine-1", data=D)[0],
        "green": build_assembler_module("logistic-science-pack", 1.5, ["iron-plate", "electronic-circuit"],
                                        "assembling-machine-2", data=D)[0],
    }
    for mid, lay in mods.items():
        bm.add_module(lay, mid)
    return bm, mods


@pytest.fixture(scope="module")
def base() -> tuple[BusManager, dict[str, Layout]]:
    return four_modules()


def test_four_modules_zero_overlap(base: tuple[BusManager, dict[str, Layout]]) -> None:
    bm, _ = base
    full = bm.full_layout()
    assert len(bm.state.modules) == 4
    assert full.collisions() == []
    assert bbox_overlaps(full.entities) == []
    # 每个产线都在总线南侧、走廊之下，北侧没有任何东西
    north = bm.state.geom.north_edge(len(bm.state.lanes))
    assert min(e.y for e in full.entities) >= north - 1
    for m in bm.state.modules:
        assert m.y == bm.state.geom.slot_y
    xs = sorted((m.x, m.x + m.width) for m in bm.state.modules)
    for (a0, a1), (b0, _) in zip(xs, xs[1:]):
        assert b0 - a1 >= bm.state.slot_gap


def test_four_modules_with_15_per_s_circuit_line_zero_overlap() -> None:
    """绿板按 15/s 满配（10 电路机 + 15 铜线机）上总线，同样 0 重叠；吞吐不足和铁带超订只作为警告上报。"""
    bm, mods = four_modules(gc_machines=10)
    full = bm.full_layout()
    assert full.collisions() == []
    assert bbox_overlaps(full.entities) == []
    assert bm.validate().ok
    assert mods["gc"].info["nominal_rate"] == pytest.approx(15)
    assert any("8.40/s" in w for w in mods["gc"].warnings)
    assert min(e.y for e in full.entities) >= bm.state.geom.north_edge(len(bm.state.lanes)) - 1


def test_four_modules_flow_power_and_lanes(base: tuple[BusManager, dict[str, Layout]]) -> None:
    bm, _ = base
    rep = bm.validate()
    assert rep.ok, rep
    assert rep.issues == []
    assert rep.power.unpowered == [] and rep.power.components == 1
    items = {k.split(":", 1)[1]: v for k, v in rep.lane_items.items()}
    assert items == {
        "copper-plate": ["copper-plate"], "iron-plate": ["iron-plate"], "electronic-circuit": ["electronic-circuit"],
        "automation-science-pack": ["automation-science-pack"], "logistic-science-pack": ["logistic-science-pack"],
    }
    # 第 5 条车道进入第二组：组间空 2 行
    g = bm.state.geom
    assert g.lane_row(3) - g.lane_row(4) == 3
    flow = simulate_flow(bm.full_layout(), D)
    assert flow.machines_ok == flow.machines_total


def test_full_layout_undergrounds_pair(base: tuple[BusManager, dict[str, Layout]]) -> None:
    bm, _ = base
    pairs, issues = underground_pairs(bm.full_layout(), D)
    assert issues == []
    assert len(pairs) > 0


def test_print_ascii_one_module(base: tuple[BusManager, dict[str, Layout]]) -> None:
    bm, mods = base
    red = mods["red"]
    text = red.ascii()
    print("\n=== 红瓶 1.5/s 产线（组装机 1 型）===")
    print(text)
    full = bm.full_layout()
    m = bm.state.module("gc")
    g = bm.state.geom
    area = (m.x - 6, g.north_edge(len(bm.state.lanes)) - 1, m.x + m.width + 2, m.y + m.height)
    print("\n=== 绿板直插产线接入总线（含分流取料口、汇入口、走廊路线）===")
    print(full.ascii(area=area))
    assert "A" in text and "+" in text


def test_save_load_roundtrip(base: tuple[BusManager, dict[str, Layout]], tmp_path: Path) -> None:
    bm, _ = base
    p = tmp_path / "base_state.json"
    p.write_text(bm.to_json(), encoding="utf-8")
    bm2 = BusManager.from_json(p.read_text(encoding="utf-8"), D)
    assert [e.to_spec() for e in bm2.full_layout().entities] == [e.to_spec() for e in bm.full_layout().entities]


def test_incremental_diff_only_adds_new_module() -> None:
    bm = BusManager.create(0, 0, ["copper-plate"], data=D)
    bm.add_module(build_smelting(SmeltingSpec(product="iron-plate", furnaces=8), D), "iron")
    before = bm.full_layout()
    res = bm.add_module(build_green_circuit(GreenCircuitSpec(circuit_machines=2), D), "gc")
    after = bm.full_layout()
    d = layout_diff(before, after)
    assert len(d.add) == len(res.diff.add) and len(d.remove) == len(res.diff.remove)
    keep = {(e.name, e.x, e.y) for e in after.entities}
    assert all((e.name, e.x, e.y) not in keep or e.role == "bus-lane" for e in res.diff.remove)
    # 被拆的只能是 AI 自己铺的总线传送带（开窗口时换成地下带）
    assert all(e.role == "bus-lane" for e in res.diff.remove)


def test_failed_add_leaves_state_unchanged() -> None:
    bm = BusManager.create(0, 0, ["copper-plate"], data=D)
    snap = bm.state.model_dump_json()
    bad = Layout(name="bad", entities=[Entity(name="assembling-machine-1", x=0, y=0, w=3, h=3)])
    bad.entities.append(Entity(name="assembling-machine-1", x=1, y=1, w=3, h=3))   # 自身重叠
    with pytest.raises(Exception):
        bm.add_module(bad, "bad")
    assert bm.state.model_dump_json() == snap


# ---------------------------------------------------------------------------
# 单个模板
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lay", [
    build_smelting(SmeltingSpec(product="iron-plate", furnaces=48), D),
    build_smelting(SmeltingSpec(product="copper-plate", furnaces=7, furnace="steel-furnace"), D),
    build_smelting(SmeltingSpec(product="iron-plate", furnaces=10, furnace="electric-furnace"), D),
    build_green_circuit(GreenCircuitSpec(circuit_machines=4), D),
    build_steel(SteelSpec(pairs=5), D),
    build_assembler_module("automation-science-pack", 1.5, ["iron-plate", "copper-plate"], 0.5, data=D)[0],
    build_assembler_module("logistic-science-pack", 1.5, ["iron-plate", "electronic-circuit"], 0.75, data=D)[0],
    build_assembler_module("electronic-circuit", 3, ["iron-plate", "copper-plate"], 0.75, data=D)[0],
    build_lab_array(LabSpec(labs=10), D),
], ids=["iron48", "copper7-steel", "iron10-electric", "gc4", "steel5", "red", "green", "gc-chain", "labs10"])
def test_template_self_consistent(lay: Layout) -> None:
    assert lay.collisions() == []
    assert bbox_overlaps(lay.entities) == []
    flow = simulate_flow(lay, D)
    assert flow.ok, flow.issues[:5]
    pw = check_power(lay, D)
    assert pw.ok, pw


@pytest.mark.parametrize("n", [1, 2, 3, 7, 20])
def test_steam_power_ratio_and_layout(n: int) -> None:
    lay = build_steam_power(SteamSpec(boilers=n), D)
    c = lay.count()
    assert c["boiler"] == n and c["steam-engine"] == 2 * n and c["offshore-pump"] == 1
    assert lay.collisions() == []
    pw = check_power(lay, D)
    assert pw.ok
    assert lay.info["max_mw"] == pytest.approx(n * 1.8)


def test_steam_power_rejects_more_than_one_pump_can_feed() -> None:
    with pytest.raises(ValueError):
        build_steam_power(SteamSpec(boilers=21), D)


def test_extend_smelting_keeps_old_entities() -> None:
    after, delta = extend_smelting(SmeltingSpec(product="iron-plate", furnaces=10), 6, D)
    assert after.collisions() == []
    assert after.info["furnaces"] == 16
    assert all(e.y >= 10 for e in delta.entities if e.name == "stone-furnace")


# ---------------------------------------------------------------------------
# 总线几何与自动布线
# ---------------------------------------------------------------------------


def test_merge_windows() -> None:
    assert merge_windows([(10, 11), (13, 13)], 4) == [(10, 13)]        # 间隔 1 格放不下出口+入口，合并
    assert merge_windows([(10, 11), (14, 14)], 4) == [(10, 11), (14, 14)]
    with pytest.raises(BusGeometryError):
        merge_windows([(10, 11), (12, 14)], 4)                           # 合并后 5 格超过黄带地下最大间隔


def test_lane_rejects_splitter_in_window() -> None:
    g = BusGeom(x0=0, B=0)
    with pytest.raises(BusGeometryError):
        lane_entities(g, D, 0, 0, 30, [(10, 11)], [12], True)


def test_router_prefers_underground_over_detour() -> None:
    lay = Layout()
    lay.belt_line(D, "transport-belt", [(5, y) for y in range(0, 6)], S)
    res = Router(D, "transport-belt", lay, (0, 0, 10, 5)).route((0, 2), E, (10, 2), E)
    assert res.undergrounds == 1
    assert all(e.y == 2 for e in res.entities)
    out = Layout(entities=lay.entities + res.entities)
    assert out.collisions() == [] and underground_pairs(out, D)[1] == []
    flow = simulate_flow(Layout(entities=out.entities, ports=[]), D, external={"0,2": ["iron-plate"]})
    assert "iron-plate" in flow.belt_items["10,2"]
    assert "iron-plate" not in flow.belt_items.get("5,5", [])          # 没有并进被跨过的传送带


def test_router_does_not_step_on_inflow_or_inserter_tiles() -> None:
    lay = Layout()
    lay.place(D, "transport-belt", 3, 1, S)          # 往 (3,2) 送料
    lay.place(D, "inserter", 6, 3, N)                 # 取 (6,2)、放 (6,4)
    res = Router(D, "transport-belt", lay, (0, 0, 9, 4)).route((0, 2), E, (9, 2), E)
    tiles = {e.tile for e in res.entities if e.name in BELTS}
    assert (3, 2) not in tiles and (6, 2) not in tiles


def test_router_respects_existing_underground_spans() -> None:
    lay = Layout()
    lay.place(D, "underground-belt", 0, 2, E, ug="input")
    lay.place(D, "underground-belt", 5, 2, E, ug="output")
    lay.place(D, "stone-furnace", 2, 1)               # 挡住第 2 行的 2、3 列
    # 新地下带两端 (1,2)/(4,2) 都会落在已有同名同轴地下带区间 (0..5) 里，游戏会配错对，只能绕地面
    res = Router(D, "transport-belt", lay, (1, 0, 4, 4)).route((1, 2), E, (4, 2), E)
    assert res.undergrounds == 0
    assert any(e.y != 2 for e in res.entities)
    out = Layout(entities=lay.entities + res.entities)
    assert underground_pairs(out, D)[1] == []


def test_router_unreachable_raises() -> None:
    lay = Layout()
    for y in range(0, 3):
        lay.place(D, "stone-furnace", 4, y * 2)
        lay.place(D, "stone-furnace", 6, y * 2)
        lay.place(D, "stone-furnace", 8, y * 2)
    with pytest.raises(RouteError):
        Router(D, "transport-belt", lay, (0, 0, 12, 5)).route((0, 2), E, (12, 2), E)


def test_router_enclosed_goal_fails_fast_without_search() -> None:
    """终点被比地下带跨度还厚的墙围住：宽松连通检查直接判不连通，不做 A* 展开。"""
    goal = (150, 100)
    wall = {(goal[0] + dx, goal[1] + dy) for dx in range(-9, 10) for dy in range(-9, 10)
            if max(abs(dx), abs(dy)) >= 3}
    r = Router(D, "transport-belt", Layout(), (0, 0, 199, 199), blocked=wall)
    assert not r.connected((0, 0), goal)
    with pytest.raises(RouteError, match="不连通"):
        r.route((0, 0), E, goal, E)
    # 墙薄到地下带能跨过去就算连通，路线也找得到
    thin = {(goal[0] + dx, goal[1] + dy) for dx in range(-4, 5) for dy in range(-4, 5) if max(abs(dx), abs(dy)) == 4}
    r2 = Router(D, "transport-belt", Layout(), (0, 0, 199, 199), blocked=thin)
    assert r2.connected((0, 0), goal)
    assert r2.route((140, 100), E, goal, E).undergrounds >= 1


def test_bus_tap_on_outer_group_crosses_inner_group() -> None:
    """第二组车道（第 5 条）上的取料口要用竖向地下带钻过第一组。"""
    items = ["copper-plate", "iron-plate", "stone", "coal", "iron-gear-wheel"]
    bm = BusManager.create(0, 0, items, data=D)
    red = build_assembler_module("automation-science-pack", 1.0, ["copper-plate", "iron-gear-wheel"], 0.5, data=D)[0]
    res = bm.add_module(red, "red")
    assert res.report.ok, res.report
    assert sorted(t.lane for t in res.taps) == [0, 4]
    full = bm.full_layout()
    assert full.collisions() == [] and bbox_overlaps(full.entities) == []
    tap = next(t for t in res.taps if t.lane == 4)
    col = tap.x + 1
    vertical = sorted(e.y for e in full.entities if e.name in UNDERGROUNDS and e.x == col and e.d == S)
    assert vertical == [-5, 0]                       # 入口在第一组北侧空行下沿，出口在总线南沿
    assert not [e for e in full.entities if e.name in UNDERGROUNDS and e.d == W]


@pytest.mark.parametrize("pole", ["big-electric-pole", "substation"])
def test_direct_insertion_2x2_pole_fallback_zero_collisions(pole: str) -> None:
    """直插模板遇到 2×2 大电杆/变电站时自动改用 1×1 电杆，避免静默生成碰撞布局。"""
    for lay in (
        build_green_circuit(GreenCircuitSpec(circuit_machines=8, pole=pole), D),
        build_green_circuit(GreenCircuitSpec(circuit_machines=16, pole=pole), D),
        build_steel(SteelSpec(pairs=8, furnace="steel-furnace", pole=pole), D),
        build_steel(SteelSpec(pairs=10, furnace="electric-furnace", pole=pole), D),
    ):
        assert lay.collisions() == []
        assert bbox_overlaps(lay.entities) == []
        assert check_power(lay, D).ok
        assert simulate_flow(lay, D).ok
