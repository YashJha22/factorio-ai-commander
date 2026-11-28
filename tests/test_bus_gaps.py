"""总线车道过窄河 / 悬崖带（地下穿越段，commander._bridge_gaps）：车道行撞上不超过地下带跨度的水面时，
所有车道在那几列钻地下带跨过去，那几列不放杆子、取料口和模块；太宽就报出宽几格、最大能跨几格。"""

from __future__ import annotations

from pathlib import Path

from server.geometry.templates.base import BELTS, UNDERGROUNDS
from tests.test_commander import D, make


def _river_ahead(c, width: int) -> tuple[int, int]:  # type: ignore[no-untyped-def]
    a = c.bm.next_slot_x() + 6
    return a, a + width


def test_lanes_tunnel_under_narrow_river(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    assert c.build_smelting_line("iron-ore", 0.5)["ok"]
    a, b = _river_ahead(c, 3)
    g.river = [(a, b)]
    # 河东边的齿轮产线从河西的铁板车道取料：铁板车道要跨河
    out = c.build_production_module("iron-gear-wheel", 0.5)
    assert out["ok"], out.get("reason")
    st = c.bm.state
    assert st.gaps == [(a, b - 1)]
    assert out["x"] > b
    lay = c.bm.full_layout()
    hole = set(range(a, b))
    # 车道在河上一格也没有，入口在河西一列、出口在河东一列
    for e in lay.entities:
        if e.y < st.geom.slot_y:
            assert not (set(x for x, _ in e.tiles()) & hole), (e.name, e.x, e.y)
    lanes = [e for e in lay.entities if e.role == "bus-lane"]
    ins = {(e.x, e.y) for e in lanes if e.name in UNDERGROUNDS and e.ug == "input"}
    outs = {(e.x, e.y) for e in lanes if e.name in UNDERGROUNDS and e.ug == "output"}
    for ln in st.lanes:
        y = st.geom.lane_row(ln.index)
        if ln.fc < a - 1 and any(e.x > b and e.y == y for e in lanes):
            assert (a - 1, y) in ins and (b, y) in outs
    assert not any(e.name in BELTS and e.x in hole for e in lanes)
    assert c.bm.validate().ok
    # 游戏里施工的实体也没有落进河里
    assert not any(a <= tx < b for _, e in g.built for tx, ty in g.footprint(e) if ty < st.geom.slot_y)


def test_wide_river_reports_width(tmp_path: Path) -> None:
    """没研究填海材料：报出宽几格、最大能跨几格、要先研究什么（研究了就当场填，见 test_terrain）。"""
    from server.rules.tech import TechState
    c, g = make(tmp_path, TechState(known=set(D.recipes), enabled=set(D.recipes) - {"landfill"}))
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    assert c.build_smelting_line("iron-ore", 0.5)["ok"]
    a, b = _river_ahead(c, 7)              # 小电线杆导线 7.5 格：最多跨 6 格
    g.river = [(a, b)]
    out = c.build_production_module("iron-gear-wheel", 0.5)
    assert not out["ok"]
    assert "宽 7 格" in out["reason"] and "最大跨度 6 格" in out["reason"], out["reason"]
    assert "landfill" in out["reason"]
    assert not c.bm.state.gaps


def test_site_prefers_long_east_run(tmp_path: Path) -> None:
    """选总线原点：往东第一段跨不过去的障碍越远越好；窄河不算挡路。"""
    c, g = make(tmp_path)
    g.river = [(50, 59)]                  # 9 格宽：小电线杆走廊最多跨 6 格
    assert c.east_run(0, 0) == 50
    assert c.east_run(100, 0) == 600
    g.river = [(50, 53)]                  # 3 格宽：能钻过去
    assert c.east_run(0, 0) == 600
    g.river = [(50, 59)]
    assert c._pick_by_east_run([(1.0, 0, 0), (2.0, 100, 0)], 20) == (100, 0)
    assert c._pick_by_east_run([(1.0, 200, 0), (2.0, 100, 0)], 20) == (200, 0)     # 一样远挑近的


def test_ensure_chunks_covers_box(tmp_path: Path) -> None:
    """往东一长条：按区块半径分几次请求生成，整条都覆盖到。"""
    c, g = make(tmp_path)
    seen: list[tuple[float, float, int]] = []
    orig = g.call

    def call(cmd: str, args=None):  # type: ignore[no-untyped-def]
        if cmd == "generate_chunks":
            seen.append((args["center"]["x"], args["center"]["y"], args["chunks"]))
            return {"missing": 1}
        return orig(cmd, args)

    g.call = call                                # type: ignore[method-assign]
    n = c.ensure_chunks(0, -40, 2000, 10)
    assert n == len(seen) >= 2
    for x in range(0, 2000, 7):
        for y in (-40, 9):
            assert any(cx - r * 32 <= x < cx + r * 32 and cy - r * 32 <= y < cy + r * 32 for cx, cy, r in seen), (x, y)


def test_module_port_must_face_land(tmp_path: Path) -> None:
    """模块自己在陆地上、外部进矿口外面是湖：换下一个槽位（实机：冶炼模块进矿口正对湖面，送料带接不进去）。"""
    from server.geometry.bus_layout import BusManager
    from server.planning import module_layout  # noqa: F401
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    from server.geometry.templates.smelting import SmeltingSpec, build_smelting
    lay = build_smelting(SmeltingSpec(product="iron-plate", furnaces=4, furnace="stone-furnace",
                                      belt=c.bm.state.geom.belt, inserter="inserter",
                                      pole=c.bm.state.pole), D)
    trial = BusManager(c.bm.state.model_copy(deep=True), D)
    first = trial.add_module(lay, "probe", "smelting").module
    outs = [p.outside() for p in first.ports if p.kind == "in" and p.name in first.external]
    assert outs
    # 只在进矿口外面两格开始放一片湖：模块本身不碰水
    ys = max(t[1] for t in outs) + 2
    g.lakes = [(first.x - 4, ys, first.x + first.width + 4, ys + 30)]
    assert not any(ys <= ty for e in first.entities for _, ty in e.tiles())
    out = c.place_module(lay, "iron-1", "smelting", "instant")
    assert out.ok, out.reason
    assert out.x != first.x
    m = c.bm.state.module("iron-1")
    for p in m.ports:
        if p.kind == "in" and p.name in m.external:
            x, y = p.outside()
            assert not any(lx0 <= x < lx1 and ly0 <= y + k < ly1 for lx0, ly0, lx1, ly1 in g.lakes for k in range(3))


def test_module_port_in_lake_pocket(tmp_path: Path) -> None:
    """进矿口外面几格是陆地、再往外被湖围住（口袋地）：也换槽位。"""
    from server.geometry.bus_layout import BusManager
    from server.geometry.templates.smelting import SmeltingSpec, build_smelting
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    lay = build_smelting(SmeltingSpec(product="iron-plate", furnaces=4, furnace="stone-furnace",
                                      belt=c.bm.state.geom.belt, inserter="inserter", pole=c.bm.state.pole), D)
    first = BusManager(c.bm.state.model_copy(deep=True), D).add_module(lay, "probe", "smelting").module
    bottom = max(y for e in first.entities for _, y in e.tiles())
    x0, x1 = first.x - 10, first.x + first.width + 10
    # 模块南边 6 格开始是一大片湖，东西两侧的湖一直接到槽位行：模块底下那块陆地被围住
    g.lakes = [(x0 - 60, bottom + 6, x1 + 60, bottom + 80),
               (x0 - 60, c.bm.state.geom.slot_y, x0, bottom + 6), (x1, c.bm.state.geom.slot_y, x1 + 60, bottom + 6)]
    out = c.place_module(lay, "iron-1", "smelting", "instant")
    assert out.ok, out.reason
    assert out.x >= x1 + 60 or out.x + first.width <= x0 - 60, out.x


def test_module_port_on_narrow_shore_strip(tmp_path: Path) -> None:
    """进矿口外面是湖岸和总线之间一条 4 格宽、一直往东的窄带（走得出去但只够走一条带）：也换槽位。"""
    from server.geometry.bus_layout import BusManager
    from server.geometry.templates.smelting import SmeltingSpec, build_smelting
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    lay = build_smelting(SmeltingSpec(product="iron-plate", furnaces=4, furnace="stone-furnace",
                                      belt=c.bm.state.geom.belt, inserter="inserter", pole=c.bm.state.pole), D)
    first = BusManager(c.bm.state.model_copy(deep=True), D).add_module(lay, "probe", "smelting").module
    bottom = max(y for e in first.entities for _, y in e.tiles())
    from server.execution.types import PORT_REACH
    east = first.x + 150
    g.lakes = [(first.x - 200, bottom + 5, east, bottom + 200)]
    out = c.place_module(lay, "iron-1", "smelting", "instant")
    assert out.ok, out.reason
    # 窄带上的槽位都不要；离湖东头不到 PORT_REACH 格、能摸到开阔地的才接受
    assert out.x + first.width + PORT_REACH >= east, out.x
    assert out.x > first.x + 60


def test_new_bus_without_generator_gets_power_plant(tmp_path: Path) -> None:
    """全图发电够（别处的电站），但总线自己的电网没接到发电机：计划照样配电站（实机：同一张图另开一条总线，
    产线全是“无电力”）；总线电网发过电：不配。"""
    from typing import Any
    c, g = make(tmp_path)
    g.power_nets = [{"satisfaction": 1.0}]
    budget: dict[str, Any] = {"generators": {"steam-engine": {"n": 40, "w": 40 * 9e5}}, "boilers": 20, "use_w": 1e6}
    state = {"at": {"missing": True}}
    base = g.call

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "power_budget":
            return budget
        if cmd == "power_flow":
            return {"networks": [{"production_w": 2e6}], "at": state["at"]}
        return base(cmd, args)

    g.call = call                                # type: ignore[method-assign]
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("iron-gear-wheel", 0.5, reuse=False, mine=False)
    assert brief["steps"][0]["kind"] == "power"
    assert any("总线的电网还没接到" in w for w in brief["warnings"])
    state["at"] = {"id": 3, "produced": True}
    from server.geometry.bus_layout import BusManager  # noqa: F401
    from server.geometry.templates.base import make as mk
    c.bm.state.poles.append(mk(D, "small-electric-pole", 1, 3))
    brief = c.plan_production("iron-gear-wheel", 0.5, reuse=False, mine=False)
    assert not any(s["kind"] == "power" for s in brief["steps"])


def test_side_port_on_open_land_is_ok(tmp_path: Path) -> None:
    """口开在模块东侧、比模块底边高（实机：单排炉子的冶炼模块 in_b 在东侧）：开阔地上不能判成接不出去。"""
    from server.geometry.bus_layout import BusManager
    from server.geometry.templates.base import W as WEST
    from server.geometry.templates.base import Port
    from server.geometry.templates.smelting import SmeltingSpec, build_smelting
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    lay = build_smelting(SmeltingSpec(product="iron-plate", furnaces=4, furnace="stone-furnace",
                                      belt=c.bm.state.geom.belt, inserter="inserter", pole=c.bm.state.pole), D)
    m = BusManager(c.bm.state.model_copy(deep=True), D).add_module(lay, "probe", "smelting").module
    side = Port(kind="in", items=["iron-ore"], x=m.x + m.width - 1, y=m.y + 1, d=WEST,
                name="side")
    m2 = m.model_copy(update={"ports": [side], "external": ["side"]})
    assert side.outside()[1] < m.y + m.height
    assert c._port_terrain(m2) == []
