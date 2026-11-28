"""Stage 1 单元测试：单星多工业区 / 多总线（surface_ctx / list_buses / create_bus / switch_bus / 跨区 keepout / 超长与撞玩家引导）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.execution.runtime import FactoryRuntime as Commander
from server.core.utils import CommandError
from server.core.config import Settings
from server.rules.surface_ctx import (
    DEFAULT_BUS_ID,
    bus_state_dir,
    bus_state_file,
    discover_buses,
    sanitize_bus_id,
)
from server.geometry.templates.smelting import SmeltingSpec, build_smelting
from tests.test_commander import D, FakeGame, make


def test_bus_state_paths_legacy_compat_and_discovery(tmp_path: Path) -> None:
    root = tmp_path / "base_state.json"

    # main 总线路径 100% 沿用老路径（零迁移成本）
    assert bus_state_dir(root, "nauvis") == tmp_path
    assert bus_state_dir(root, "nauvis", "main") == tmp_path
    assert bus_state_dir(root, "nauvis", "") == tmp_path
    assert bus_state_file(root, "nauvis", "main") == root
    assert bus_state_dir(root, "vulcanus", "main") == tmp_path / "planets" / "vulcanus"
    assert bus_state_file(root, "vulcanus", "main") == tmp_path / "planets" / "vulcanus" / "base_state.json"

    # 命名总线落入 <surface_dir>/buses/<bus_id>/base_state.json
    assert bus_state_dir(root, "nauvis", "smelt-east") == tmp_path / "buses" / "smelt-east"
    assert bus_state_file(root, "nauvis", "smelt-east") == tmp_path / "buses" / "smelt-east" / "base_state.json"
    assert bus_state_file(root, "fulgora", "scrap-2") == (
        tmp_path / "planets" / "fulgora" / "buses" / "scrap-2" / "base_state.json"
    )

    assert sanitize_bus_id("MAIN") == DEFAULT_BUS_ID
    assert sanitize_bus_id("  zone/2  ") == "zone_2"
    with pytest.raises(ValueError):
        sanitize_bus_id("///...")

    # discover_buses：空目录返回 []；写入 main 与命名总线后按 main 优先 + 字典序发现
    assert discover_buses(root, "nauvis") == []
    root.write_text("{}", encoding="utf-8")
    (tmp_path / "buses" / "z-zone").mkdir(parents=True)
    (tmp_path / "buses" / "z-zone" / "base_state.json").write_text("{}", encoding="utf-8")
    (tmp_path / "buses" / "a-zone").mkdir(parents=True)
    (tmp_path / "buses" / "a-zone" / "base_state.json").write_text("{}", encoding="utf-8")
    (tmp_path / "buses" / "empty-dir").mkdir(parents=True)  # 无 base_state.json 不计入
    assert discover_buses(root, "nauvis") == ["main", "a-zone", "z-zone"]


def test_create_list_switch_bus_persistence_and_keepout_zero_collision(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.water_y = -2000
    g.ores = {
        "iron-ore": (500, 500, 540, 540),
        "copper-ore": (600, 500, 640, 540),
        "coal": (700, 500, 740, 540),
    }

    # 1) 初始化 main 总线并建一条铁冶炼
    init_m = c.init_main_bus(0, 0, ["iron-ore"])
    assert init_m["origin"] == [0, 0]
    assert c.build_smelting_line("iron-ore", 0.5)["ok"]
    assert (tmp_path / "worlds" / "nauvis.world.json").exists()
    main_tiles = {t for e in c.bm.full_layout().entities for t in e.tiles()}
    main_ko = [c.store.snapshot("nauvis").spatial.districts["bus-main"].bounds.as_tuple()]

    # 2) create_bus 自动避开 main 的固定边界选址并切过去，统一原子持久化到 worlds/nauvis.world.json
    created = c.create_bus("zone-2", initial_lanes=["copper-ore"])
    assert created["bus_id"] == "zone-2"
    assert c.active_bus_id == "zone-2"
    assert Path(created["state_file"]) == tmp_path / "worlds" / "nauvis.world.json"
    assert Path(created["state_file"]).exists()
    ox2, oy2 = created["origin"]
    # 新总线主体框不能与 main 的防撞禁区重叠
    for kx0, ky0, kx1, ky1 in main_ko:
        assert not (ox2 < kx1 and kx0 < ox2 + 160 and (oy2 - 20) < ky1 and ky0 < (oy2 + 60)), (
            f"zone-2 ({ox2},{oy2}) 与 main keepout {(kx0, ky0, kx1, ky1)} 重叠"
        )

    assert c.build_smelting_line("copper-ore", 0.5)["ok"]
    z2_tiles = {t for e in c.bm.full_layout().entities for t in e.tiles()}
    assert not (main_tiles & z2_tiles), "两条总线的实体格发生碰撞"
    # Supplier.keepout() 包含同表面另一条总线的防撞禁区
    z2_sup_ko = c.supplier.keepout()
    assert any(k == main_ko[0] for k in z2_sup_ko), z2_sup_ko

    # 3) list_buses & switch_bus 状态隔离与往返切换
    listed = c.list_buses()
    assert listed["active"] == "zone-2"
    by_id = {b["bus_id"]: b for b in listed["buses"]}
    assert set(by_id) == {"main", "zone-2"}
    assert by_id["zone-2"]["active"] is True and by_id["main"]["active"] is False
    assert by_id["main"]["modules"] == 1 and by_id["zone-2"]["modules"] == 1

    sw_main = c.switch_bus("main")
    assert sw_main["bus_id"] == "main" and sw_main["previous"] == "zone-2"
    assert sw_main["origin"] == [0, 0] and sw_main["modules"] == 1
    assert c.bm.state.lane_of("iron-plate") is not None
    assert c.bm.state.lane_of("copper-plate") is None

    # 4) 重启 Commander 从磁盘完整发现并加载多总线
    c2 = Commander(Settings(state_file=tmp_path / "base_state.json"), g, data=D)
    c2.live = True
    c2.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    listed2 = c2.list_buses()
    assert {b["bus_id"] for b in listed2["buses"]} == {"main", "zone-2"}
    sw_z2 = c2.switch_bus("zone-2")
    assert sw_z2["origin"] == [ox2, oy2] and sw_z2["modules"] == 1
    assert c2.bm.state.lane_of("copper-plate") is not None


def test_create_bus_validation_and_surface_isolation(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    g.water_y = -2000
    c.init_main_bus(0, 0, ["iron-plate"])

    # 禁止重叠坐标、重名、空名、切换不存在总线，且失败后不破坏当前激活总线
    with pytest.raises(CommandError, match="重叠"):
        c.create_bus("bad-overlap", origin_x=20, origin_y=10)
    assert c.active_bus_id == "main"

    with pytest.raises(CommandError, match="已存在"):
        c.create_bus("main", origin_x=300, origin_y=300)

    with pytest.raises(CommandError):
        c.create_bus("")

    with pytest.raises(CommandError, match="不存在"):
        c.switch_bus("ghost-zone")

    # 多星球切换时每星独立维护各自的多总线列表与当前激活总线
    c.create_bus("east-zone", origin_x=300, origin_y=0)
    assert c.active_bus_id == "east-zone"
    c.switch_surface("vulcanus")
    assert c.active_bus_id == "main"
    assert c.list_buses()["buses"] == [
        {**c.list_buses()["buses"][0], "bus_id": "main", "exists": False}
    ]
    c.create_bus("foundry-hub", origin_x=0, origin_y=0)
    assert c.active_bus_id == "foundry-hub"
    assert (tmp_path / "worlds" / "vulcanus.world.json").exists()

    # 切回 nauvis 自动恢复 east-zone
    sw_back = c.switch_surface("nauvis")
    assert sw_back["bus_id"] == "east-zone"
    assert c.bm is not None and c.bm.state.x0 == 300


def test_bus_growth_player_obstacle_and_length_limit_suggest_create_bus(tmp_path: Path) -> None:
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})

    # 1) 车道行向东/北撞玩家建筑 -> 返回清晰 create_bus 引导
    g.blocked_x = [(-1000, 1000)]
    g.blocked_y = (-100, 0)
    out_north = c.build_production_module("iron-gear-wheel", 0.5)
    assert not out_north["ok"]
    assert "create_bus" in out_north["reason"], out_north["reason"]

    # 2) 东向槽位连续被玩家建筑挡死 -> 返回清晰 create_bus 引导
    g.blocked_x = [(0, 400)]
    g.blocked_y = (c.bm.state.geom.slot_y, 10_000)
    g.blocked_reason = "player"
    out_east = c.build_production_module("iron-gear-wheel", 0.5)
    assert not out_east["ok"]
    assert "create_bus" in out_east["reason"], out_east["reason"]

    # 3) 总线长度超 1800 格 -> 直接拦截并建议 create_bus
    g.blocked_x = []
    g.blocked_y = None
    c.bm.state.end_x = c.bm.state.x0 + 1805
    lay = build_smelting(SmeltingSpec(product="iron-plate", furnaces=2, belt="transport-belt"), D)
    res_len = c.place_module(lay, "smelt-too-far", "smelting", "instant")
    assert not res_len.ok
    assert "1800" in res_len.reason and "create_bus" in res_len.reason, res_len.reason


def test_place_module_blocks_growing_into_other_bus_keepout(tmp_path: Path) -> None:
    """main 总线向东延伸接近同星 zone-2 时：
    1) 关闭固定领地自动溢出时，_other_bus_keepout 精准拦截避免跨区碰撞；
    2) 默认公理设计模式（strict_district_bounds=True, auto_overflow_district=True）下自动在无重叠区域开辟 bus-2 落地，与 main 及 zone-2 均零碰撞。"""
    c, g = make(tmp_path / "optout")
    c.strict_district_bounds = False
    c.auto_overflow_district = False
    g.water_y = -2000
    c.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    # 在东边 x=260 处新建独立工业区 zone-2（合法，不与 main 固定边界 [−12..228) 重叠）
    c.create_bus("zone-2", origin_x=260, origin_y=0, initial_lanes=["copper-plate"])
    c.switch_bus("main")

    # 人为将 main 下一个槽位推进到接近 zone-2 西沿 keepout (260 - 12 = 248)
    c.bm.reserve(10, 242)
    lay = build_smelting(SmeltingSpec(product="iron-plate", furnaces=2, belt="transport-belt"), D)
    res = c.place_module(lay, "hit-zone2", "smelting", "instant")
    assert not res.ok
    assert "create_bus" in res.reason or "其他工业区" in res.reason, res.reason

    # 默认固定边界 + 自动溢出开辟模式：自动开辟无碰撞 bus-2，不侵占 zone-2
    c2, g2 = make(tmp_path / "default_auto")
    g2.water_y = -2000
    c2.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    c2.create_bus("zone-2", origin_x=260, origin_y=0, initial_lanes=["copper-plate"])
    c2.switch_bus("main")
    c2.bm.reserve(10, 242)
    res2 = c2.place_module(lay, "overflow-safe", "smelting", "instant")
    assert res2.ok, res2
    assert c2.active_district_id == "bus-2"
    snap2 = c2.store.snapshot("nauvis")
    b_main = snap2.spatial.districts["bus-main"].bounds
    b_z2 = snap2.spatial.districts["bus-zone-2"].bounds
    b_ov = snap2.spatial.districts["bus-2"].bounds
    assert not b_ov.overlaps(b_main)
    assert not b_ov.overlaps(b_z2)


def test_multi_bus_symmetric_keepout_stale_pave_and_planet_status(tmp_path: Path) -> None:
    """回归：
    1) create_bus 对称防撞校验：不能在已有总线西侧 ~100 格建区反过来堵死 main；
    2) Aquilo 的 _last_site_pave 绝不泄漏到 Nauvis create_bus；
    3) 无效 belt 在修改激活状态前被拒绝；
    4) planet_status 正确识别仅有命名总线（无 main）的星球；
    5) init_main_bus 显式坐标同样拦截与已有命名总线的重叠。"""
    c, g = make(tmp_path)
    g.water_y = -2000
    c.init_main_bus(200, 0, ["iron-plate"])

    # 1) 在 main(200,0) 西侧 100 格建区 -> 新区 keepout [88..260) 会吞掉 main -> 必须拦截
    with pytest.raises(CommandError, match="重叠"):
        c.create_bus("west-brick", origin_x=100, origin_y=0)
    assert c.active_bus_id == "main"
    assert c.build_smelting_line("iron-ore", 0.5)["ok"]

    # 2) 无效 belt 失败不破坏当前 active_bus_id
    with pytest.raises(CommandError, match="传送带"):
        c.create_bus("bad-belt", origin_x=500, origin_y=0, belt="not-a-belt")
    assert c.active_bus_id == "main"

    # 3) 残留的 Aquilo _last_site_pave 不得泄漏到 Nauvis create_bus
    c._last_site_pave = {"tile_item": "concrete", "meltable_count": 5, "tiles": [[0, 0]], "guidance": "stale"}
    z2 = c.create_bus("east-clean", origin_x=500, origin_y=0)
    assert "pre_pave" not in z2 and "warnings" not in z2

    # 4) Vulcanus 仅建命名总线（无 main），切回 Nauvis 后 planet_status("vulcanus")["has_bus"] 为 True
    c.switch_surface("vulcanus")
    c.create_bus("foundry-only", origin_x=0, origin_y=0)
    # 5) 切回 vulcanus 的 main（尚未初始化）并用重叠坐标调用 init_main_bus -> 被拦截
    c.switch_bus("main")
    with pytest.raises(CommandError, match="重叠"):
        c.init_main_bus(origin_x=50, origin_y=0)
    c.switch_surface("nauvis")
    ps = c.planet_status("vulcanus")
    assert ps["has_bus"] is True


