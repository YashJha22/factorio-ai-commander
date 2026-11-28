"""燃烧时代模板（burner.py）、纯地面黄带路由与真·零开局原料/手搓顺序测试。"""

from __future__ import annotations

from server.execution.bootstrap import craft_order, layout_bom, raw_material_cost
from server.rules.gamedata import bundled
from server.geometry.routers.belt_router import Router
from server.geometry.templates.base import E, Layout, N, S, W, add, check_power, make
from server.geometry.templates.burner import (
    build_burner_chest_row,
    build_burner_coal_loop,
    build_burner_coal_mine,
    build_burner_smelt_row,
    build_starter_labs,
    build_starter_mall,
    burner_drill_drop,
    rotate_burner_layout,
)


def test_burner_coal_loop_self_feeding_geometry() -> None:
    d = bundled()
    for n in (2, 4, 6):
        lay = build_burner_coal_loop(n, d)
        assert not lay.collisions()
        drills = [e for e in lay.entities if e.name == "burner-mining-drill"]
        assert len(drills) == n
        tile_owner = {t: e for e in drills for t in e.tiles()}
        # 每台热矿机的出矿格都精准落入另一台热矿机的 2×2 机身内（互插自供燃料）
        for e in drills:
            drop = burner_drill_drop(e.x, e.y, e.d)
            assert drop in tile_owner and tile_owner[drop] is not e


def test_burner_smelt_row_and_rotations_preserve_direct_insertion() -> None:
    d = bundled()
    base = build_burner_smelt_row(4, "iron-ore", d)
    for k in range(4):
        lay = rotate_burner_layout(base, k)
        assert not lay.collisions()
        drills = [e for e in lay.entities if e.name == "burner-mining-drill"]
        furnaces = [e for e in lay.entities if e.name == "stone-furnace"]
        assert len(drills) == 4 and len(furnaces) == 4
        ftiles = {t for f in furnaces for t in f.tiles()}
        for dr in drills:
            assert burner_drill_drop(dr.x, dr.y, dr.d) in ftiles


def test_burner_chest_row_drops_into_chest() -> None:
    d = bundled()
    base = build_burner_chest_row(2, "stone", "wooden-chest", d)
    for k in range(4):
        lay = rotate_burner_layout(base, k)
        assert not lay.collisions()
        drills = [e for e in lay.entities if e.name == "burner-mining-drill"]
        chests = {e.tile for e in lay.entities if e.name == "wooden-chest"}
        for dr in drills:
            assert burner_drill_drop(dr.x, dr.y, dr.d) in chests


def test_burner_coal_mine_self_fueling_and_rotations() -> None:
    d = bundled()
    base = build_burner_coal_mine(4, "transport-belt", d)
    for k in range(4):
        lay = rotate_burner_layout(base, k)
        assert not lay.collisions()
        drills = [e for e in lay.entities if e.name == "burner-mining-drill"]
        belts = {e.tile: e for e in lay.entities if e.name == "transport-belt"}
        inserters = [e for e in lay.entities if e.name == "burner-inserter"]
        assert len(drills) == 4 and len(inserters) == 4
        drill_tiles = {t for dr in drills for t in dr.tiles()}
        # 每台热矿机都把煤直接出在黄带上
        for dr in drills:
            assert burner_drill_drop(dr.x, dr.y, dr.d) in belts
        # 每个烧煤机械臂都从主煤带取煤，并直接塞回对应热矿机
        for ins in inserters:
            pick = add(ins.tile, ins.d)
            drop = add(ins.tile, (ins.d + 8) % 16)
            assert pick in belts
            assert drop in drill_tiles
        assert len(lay.ports) == 1 and lay.ports[0].kind == "out" and lay.ports[0].items == ["coal"]


def test_starter_labs_and_mall_powered_and_collision_free() -> None:
    d = bundled()
    labs = build_starter_labs(2, data=d)
    assert not labs.collisions()
    assert check_power(labs, d).ok

    mall = build_starter_mall(["iron-gear-wheel", "copper-cable"], data=d)
    assert not mall.collisions()
    assert check_power(mall, d).ok
    assert len([e for e in mall.entities if e.name == "assembling-machine-1"]) == 2


def test_router_without_undergrounds_routes_pure_surface_belt() -> None:
    d = bundled()
    # 中间立一堵 3 格高墙，禁用地下带后必须绕行且 0 地下带
    wall = Layout(entities=[make(d, "stone-furnace", 5, y, N) for y in (0, 2)])
    res = Router(d, "transport-belt", wall, (0, -6, 12, 10), allow_underground=False).route((1, 2), E, (10, 2), E)
    assert res.undergrounds == 0
    assert res.belts > 9
    assert all(e.name == "transport-belt" for e in res.entities)


def test_raw_material_cost_and_craft_order() -> None:
    d = bundled()
    want = {"steam-engine": 2, "boiler": 1, "offshore-pump": 1, "pipe": 10, "stone-furnace": 2}
    raw = raw_material_cost(want, d)
    # boiler=1 (4 pipe + 1 furnace = 4 iron + 5 stone)
    # steam-engine=2 (20 iron + 16 gears(32 iron) + 10 pipe(10 iron) = 62 iron)
    # offshore-pump=1 (2 gears(4 iron) + 3 pipe(3 iron) = 7 iron)
    # pipe=10 (10 iron), stone-furnace=2 (10 stone)
    assert raw["iron-plate"] == 4 + 62 + 7 + 10
    assert raw["stone"] == 5 + 10

    # 已有部分原料和成品时正确扣减
    raw2 = raw_material_cost(want, d, have={"steam-engine": 1, "iron-plate": 20, "stone": 5})
    assert raw2["iron-plate"] == (4 + 31 + 7 + 10) - 20
    assert raw2["stone"] == 10

    # 手搓顺序：复合建筑（steam-engine/boiler/offshore-pump）一定排在它们会消耗的基础件（pipe/stone-furnace）之前
    order = [k for k, _ in craft_order(want, d)]
    assert order.index("steam-engine") < order.index("pipe")
    assert order.index("boiler") < order.index("pipe")
    assert order.index("boiler") < order.index("stone-furnace")
    assert order.index("offshore-pump") < order.index("pipe")


def test_slot_height_reserve_expands_only_for_tall_pending_modules(tmp_path) -> None:
    """常规计划保持 45 格南沿（不挤占总线外炼油/核电），含折行高模块（如 6/s AM2 红瓶 52 格高）时自动扩至 max_h+4。"""
    from server.execution.runtime import FactoryRuntime as Commander
    from server.core.config import Settings
    from server.planning import PlanContext, make_plan
    from server.rules.tech import TechState

    class _DummyBridge:
        def call(self, cmd: str, args=None):
            return {}

    d = bundled()
    c = Commander(Settings(state_file=tmp_path / "state.json"), _DummyBridge(), data=d)
    assert c.slot_height_reserve == 45
    t_am2 = TechState(enabled={
        "assembling-machine-2", "fast-transport-belt", "fast-underground-belt", "fast-splitter",
        "fast-inserter", "long-handed-inserter", "steel-furnace", "small-electric-pole",
        "iron-plate", "copper-plate", "iron-gear-wheel", "automation-science-pack",
    })
    plan_small = make_plan(PlanContext(data=d, tech=t_am2, power_ok=True), "automation-science-pack", 0.5)
    c._running = plan_small
    assert c.slot_height_reserve == 45
    plan_tall = make_plan(PlanContext(data=d, tech=t_am2, power_ok=True), "automation-science-pack", 6.0)
    c._running = plan_tall
    assert 56 <= c.slot_height_reserve <= 68

