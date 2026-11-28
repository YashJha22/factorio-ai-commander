"""太空时代高架铁路与星际武装太空平台单元测试（Track C Phase 2）：
- 2.1.24 实测高架几何：rail-ramp（2×16，RAMP_DELTA=18，正反可逆）、rail-support（3×3 碰撞覆盖 4×4 整数格）、高架 TURN_90；
- 3D 高架 A* 寻路：
  - 福尔戈拉 100 格浅油海（oil-ocean-shallow, SUPPORT_ONLY）直接立墩跨岛；
  - 福尔戈拉 14 格深油海 / 火山星 16 格熔岩河（SPAN_ONLY）无地基单跨飞越；
  - 火山星 44 格宽熔岩河开 foundation_ok 自动垫 4×4 foundation 墩基；
  - 无 foundation 强跨 44 格深油海/熔岩严格报错（绝不生成悬空无支撑高架轨）；
  - 施工实体顺序严格保证 [地面轨, 坡道, 桥墩, 高架轨]；
- RailSupplier.supply 高架跨河端到端（含大杆跨海与福尔戈拉自动非煤燃料）；
- 3 套星际武装太空平台模板（inner_freighter / aquilo_cruiser / shattered_dreadnought）全量离线校验通过 + 负面校验（尾焰遮挡、电磁炮 72° 友伤、炮塔缺供弹）。
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from server.execution.runtime import FactoryRuntime as Commander
from server.core.config import BuildMode, Settings
from server.geometry.routers.rail_router import RailRouteError, TileTerrain, poles_along_rail_checked, route_rail
from server.geometry.templates.base import E, N, OPPOSITE, S, W, make
from server.geometry.templates.platform import (
    ASTEROID_PRIO_GUN,
    ASTEROID_PRIO_RAILGUN,
    ASTEROID_PRIO_ROCKET,
    LAYOUTS,
    aquilo_cruiser_platform,
    check_platform,
    inner_freighter_platform,
    platform_layout,
    platform_power,
    shattered_dreadnought_platform,
)
from server.geometry.templates.rail import (
    ELEVATED_CURVED_A,
    ELEVATED_CURVED_B,
    ELEVATED_STRAIGHT,
    RAIL_RAMP,
    RAIL_SUPPORT,
    RAMP_DELTA,
    STRAIGHT_RAIL,
    SUPPORT_MAX_SPAN,
    TURN_90,
    build_ramp,
    build_support,
    build_turn,
    ramp_footprint,
    support_footprint,
)
from tests.test_commander import FakeGame
from tests.test_space_age import D as SA_D, _tech as _sa_tech


# ------------------------------------------------------------------ 1. 高架铁路几何测试

def test_elevated_ramp_support_and_turn_geometry_reversible() -> None:
    """rail-ramp 四方向严格可逆（RAMP_DELTA=18，奇数对齐），高架 TURN_90 与地面严格对称。"""
    ox, oy = 101, 201
    for d in (N, E, S, W):
        up_e, (ex, ey) = build_ramp(ox, oy, d, up=True)
        assert ex % 2 == 1 and ey % 2 == 1
        assert abs(ex - ox) + abs(ey - oy) == RAMP_DELTA
        assert (up_e.w, up_e.h) == ((2, 16) if d in (N, S) else (16, 2))
        assert up_e.d == d
        # 从高架出口反向下坡回起点，占用完全相同的格子、中心与朝向
        dn_e, (rx, ry) = build_ramp(ex, ey, OPPOSITE[d], up=False)
        assert (rx, ry) == (ox, oy)
        assert dn_e.center() == up_e.center()
        assert dn_e.d == up_e.d
        assert set(dn_e.tiles()) == set(up_e.tiles())

    # 桥墩中心精确对齐奇数铁轨中心并覆盖 4×4 格
    sup = build_support(101, 201, E)
    assert sup.center() == (101.0, 201.0)
    assert set(sup.tiles()) == support_footprint(101, 201)
    assert len(support_footprint(101, 201)) == 16

    # 高架 90° 弯道 8 组全部严格对称可逆
    for (d_in, d_out), ((edx, edy), _) in TURN_90.items():
        ents, (ex, ey) = build_turn(ox, oy, d_in, d_out, elevated=True)
        assert [e.name for e in ents] == [
            ELEVATED_CURVED_A, ELEVATED_CURVED_B, ELEVATED_CURVED_B, ELEVATED_CURVED_A, ELEVATED_STRAIGHT,
        ]
        rev, (rx, ry) = build_turn(ex, ey, OPPOSITE[d_out], OPPOSITE[d_in], elevated=True)
        assert (rx, ry) == (ox, oy)
        assert {(e.name, e.center(), e.d) for e in ents[:-1]} == {(e.name, e.center(), e.d) for e in rev[:-1]}


# ------------------------------------------------------------------ 2. 全地形高架 A* 寻路测试

def _assert_build_order(rails: list[Any]) -> None:
    """校验实体排序：地面轨 < 坡道 < 桥墩 < 高架轨。"""
    def stage(name: str) -> int:
        if name in (STRAIGHT_RAIL, "curved-rail-a", "curved-rail-b"):
            return 0
        if name == RAIL_RAMP:
            return 1
        if name == RAIL_SUPPORT:
            return 2
        return 3

    stages = [stage(e.name) for e in rails]
    assert stages == sorted(stages), f"高架铁路实体未按 地面→坡道→桥墩→高架 排序: {[e.name for e in rails]}"


def test_fulgora_shallow_oil_ocean_elevated_crossing() -> None:
    """福尔戈拉 100 格浅油海（oil-ocean-shallow, SUPPORT_ONLY）：自动上坡、水中立墩、下坡登岛，无需 foundation。"""
    def terrain(t: tuple[int, int]) -> TileTerrain:
        x, _ = t
        if 140 <= x < 240:
            return TileTerrain.SUPPORT_ONLY
        return TileTerrain.GROUND

    path = route_rail(
        (101, 101), E, (281, 101), E,
        lambda t: terrain(t) != TileTerrain.GROUND,
        (80, 60, 320, 140),
        allow_elevated=True, tile_terrain=terrain,
    )
    assert path.ramps == 2
    assert path.supports >= 4
    assert path.elevated_pieces >= 50
    assert path.foundation_tiles == []
    _assert_build_order(path.rails)
    # 地面轨和坡道绝不落进浅油海，所有桥墩跨距 ≤ SUPPORT_MAX_SPAN
    ramps = [e for e in path.rails if e.name == RAIL_RAMP]
    supports = [e for e in path.rails if e.name == RAIL_SUPPORT]
    for e in path.rails:
        if e.name in (STRAIGHT_RAIL, RAIL_RAMP):
            assert all(terrain(t) == TileTerrain.GROUND for t in e.tiles()), e
    # 检查桥墩与坡道高架端之间的最大跨距严格 ≤ SUPPORT_MAX_SPAN
    xs = sorted([ramps[0].x + ramps[0].w + 1, *(int(s.center()[0]) for s in supports), ramps[1].x - 1])
    assert all(b - a <= SUPPORT_MAX_SPAN for a, b in zip(xs, xs[1:])), xs


def test_vulcanus_lava_and_fulgora_deep_oil_single_span_and_foundation() -> None:
    """火山星熔岩河 / 福尔戈拉深油海（SPAN_ONLY）：
    - 16 格窄熔岩河：无需 foundation 直接单跨飞越；
    - 48 格宽熔岩河：无 foundation 报错；开启 foundation_ok 自动在熔岩中垫 4×4 foundation 立墩通过！
    """
    # 1) 16 格窄熔岩河（x ∈ [150, 166)）→ 无需 foundation
    def narrow_lava(t: tuple[int, int]) -> TileTerrain:
        return TileTerrain.SPAN_ONLY if 150 <= t[0] < 166 else TileTerrain.GROUND

    p_narrow = route_rail(
        (101, 101), E, (221, 101), E,
        lambda t: narrow_lava(t) != TileTerrain.GROUND,
        (80, 60, 260, 140),
        allow_elevated=True, tile_terrain=narrow_lava,
    )
    assert p_narrow.ramps == 2 and p_narrow.elevated_pieces > 0
    assert p_narrow.foundation_tiles == []
    # 绝无桥墩落在熔岩格上
    for s in [e for e in p_narrow.rails if e.name == RAIL_SUPPORT]:
        assert all(narrow_lava(t) == TileTerrain.GROUND for t in s.tiles())

    # 2) 60 格宽深油海/熔岩河（x ∈ [140, 200)）→ 不给 foundation 必须失败
    def wide_lava(t: tuple[int, int]) -> TileTerrain:
        return TileTerrain.SPAN_ONLY if 140 <= t[0] < 200 else TileTerrain.GROUND

    with pytest.raises(RailRouteError):
        route_rail(
            (101, 101), E, (251, 101), E,
            lambda t: wide_lava(t) != TileTerrain.GROUND,
            (80, 60, 290, 140),
            budget=20000,
            allow_elevated=True, tile_terrain=wide_lava, foundation_ok=None,
        )

    # 3) 开启 foundation_ok → 自动生成最少 4×4 foundation 垫基跨过 60 格宽熔岩河（至少 2 座熔岩桥墩）
    p_wide = route_rail(
        (101, 101), E, (251, 101), E,
        lambda t: wide_lava(t) != TileTerrain.GROUND,
        (80, 60, 290, 140),
        allow_elevated=True, tile_terrain=wide_lava,
        foundation_ok=lambda t: wide_lava(t) == TileTerrain.SPAN_ONLY,
    )
    assert p_wide.ramps == 2 and p_wide.supports >= 2
    assert len(p_wide.foundation_tiles) >= 32
    assert all(wide_lava(t) == TileTerrain.SPAN_ONLY for t in p_wide.foundation_tiles)
    _assert_build_order(p_wide.rails)


def test_elevated_turn_over_water_and_big_pole_channel_hop() -> None:
    """高架 90° 弯道跨越湖泊/油海拐弯 + 大型电线杆直接跨过 20 格海峡。"""
    def two_islands(t: tuple[int, int]) -> TileTerrain:
        # 只有西岛 [80..135]×[80..120] 和东南岛 [150..200]×[180..240] 是陆地，其余全是浅油海
        x, y = t
        if (80 <= x < 136 and 80 <= y < 120) or (150 <= x < 205 and 180 <= y < 240):
            return TileTerrain.GROUND
        return TileTerrain.SUPPORT_ONLY

    p = route_rail(
        (101, 101), E, (171, 211), S,
        lambda t: two_islands(t) != TileTerrain.GROUND,
        (80, 60, 220, 250),
        allow_elevated=True, tile_terrain=two_islands,
    )
    assert p.ramps == 2 and p.turns >= 1 and p.elevated_pieces > 0
    _assert_build_order(p.rails)

    # 大型电线杆（wire_distance=32）跨 22 格海峡连通
    def channel(t: tuple[int, int]) -> bool:
        return 130 <= t[0] < 152

    poles, connected = poles_along_rail_checked(
        [(101, 101), (181, 101)], [(101, 103)], [(181, 103)],
        "big-electric-pole", SA_D, channel,
    )
    assert connected and poles
    assert all(not channel(e.tile) for e in poles)


# ------------------------------------------------------------------ 3. RailSupplier 多行星高架端到端

class ElevatedFakeGame(FakeGame):
    """允许高架铁路（elevated-* / rail-support）压在浅油海/水域上，并支持 setup_train。"""

    def __init__(self) -> None:
        super().__init__()
        self.train_setups: list[dict[str, Any]] = []

    @staticmethod
    def footprint(e: dict[str, Any]) -> list[tuple[int, int]]:
        n = e["n"]
        if n == RAIL_RAMP:
            w, h = (2, 16) if int(e.get("d", 0)) in (0, 8) else (16, 2)
        elif n == RAIL_SUPPORT:
            w, h = (4, 4)
        else:
            w, h = SA_D.size_of(n)
            if int(e.get("d", 0)) in (4, 12):
                w, h = h, w
        x0, y0 = math.floor(float(e["x"]) - w / 2 + 0.01), math.floor(float(e["y"]) - h / 2 + 0.01)
        return [(x0 + i, y0 + j) for i in range(w) for j in range(h)]

    def _conflicts(self, ents: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for i, e in enumerate(ents):
            # 高架轨与桥墩允许落在浅油海/水域上
            if e["n"] in (ELEVATED_STRAIGHT, ELEVATED_CURVED_A, ELEVATED_CURVED_B, RAIL_SUPPORT):
                continue
            out.extend(super()._conflicts([e]))
        return out

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "setup_train":
            self.train_setups.append(args)
            return {"ok": True, "train_id": 1, "carriages": 4, "cargo_wagons": 2, "fueled": 300,
                    "manual_mode": False, "state": "on_the_path", "has_path": True}
        if cmd == "demolisher_territories":
            return {"surface": args.get("surface", "fulgora"), "count": 0, "territories": [], "danger_boxes": []}
        return super().call(cmd, args)


def test_fulgora_rail_supply_crosses_oil_ocean_with_elevated_rail_and_rocket_fuel(tmp_path: Path) -> None:
    """福尔戈拉远岛拉矿：中间隔 80 格浅油海河，build_rail_supply 自动切高架跨海、自动选火箭燃料（无煤）、电杆跨海告警优雅处理。"""
    g = ElevatedFakeGame()
    g.river = [(180, 260)]                                    # 80 格宽浅油海隔开主岛与远矿岛
    g.ores = {"iron-ore": (380, 140, 420, 180), "coal": (-80, 120, -40, 160)}
    s = Settings(state_file=tmp_path / "bus.json", surface="fulgora")
    c = Commander(s, g, data=SA_D)
    c.live = True
    c.tech = _sa_tech(True)
    c.init_main_bus(0, 0, [])

    out = c.build_rail_supply("iron-ore", rate=15.0, max_radius=800, wagons=2, build_mode="instant")
    assert out["ok"]
    res = out["rail"]
    assert res["ok"]
    assert res["transport"] == "elevated-rail"
    assert res["ramps"] >= 2 and res["supports"] >= 3 and res["elevated_pieces"] > 0
    # 福尔戈拉自动选 rocket-fuel 而非 coal
    assert g.train_setups and g.train_setups[-1]["fuel_item"] == "rocket-fuel"
    # 80 格宽油海超出大电杆 32 格跨度 → 不崩，输出优雅本地供电提示
    assert any("本地独立供电" in w for w in res.get("warnings", []))


# ------------------------------------------------------------------ 4. 星际武装太空平台布局测试

@pytest.mark.parametrize("name", ["basic", "science", "inner_freighter", "aquilo_cruiser", "shattered_dreadnought"])
def test_all_five_platform_layouts_pass_offline_checks(name: str) -> None:
    """全部 5 套太空平台布局（含 3 套新武装航行舰）通过 0 错误离线全检：碰撞、地基连通无洞、供电、机械臂、尾焰、72° 电磁炮净空、炮塔供弹。"""
    lay = platform_layout(name, SA_D)
    errs = check_platform(lay, SA_D)
    assert errs == [], f"{name} 离线校验失败: {errs}"
    bill = lay.bill(SA_D)
    assert bill


def test_armed_platform_tiers_priorities_and_power_scaling() -> None:
    """核对三档武装舰炮塔分层配置、小行星目标优先级（ghost_spec）与按轨道光照/核聚变供电能力。"""
    # 1) inner_freighter：4 座机枪炮塔 + 舰载弹药厂 + 2 推进器 + 货舱 + 太阳能
    f_lay = inner_freighter_platform(SA_D)
    assert sum(1 for e in f_lay.entities if e.name == "gun-turret") == 4
    assert sum(1 for e in f_lay.entities if e.name == "thruster") == 2
    assert sum(1 for e in f_lay.entities if e.name == "cargo-bay") == 1
    assert any(e.recipe == "firearm-magazine" for e in f_lay.entities)
    spec_f = f_lay.ghost_spec()
    gun_specs = [e for e in spec_f["entities"] if e["n"] == "gun-turret"]  # type: ignore[index]
    assert all(e.get("pt") == ASTEROID_PRIO_GUN for e in gun_specs)
    _, gen_vulc = platform_power(f_lay, "vulcanus")
    _, gen_nauv = platform_power(f_lay, "nauvis")
    _, gen_fulg = platform_power(f_lay, "fulgora")
    assert gen_vulc > gen_nauv > gen_fulg

    # 2) aquilo_cruiser：3 火箭炮塔（big-asteroid 优先 + 忽略低优）+ 4 机枪炮塔 + 核电（阿奎罗 60% 光照依然电力富裕）
    aq_lay = aquilo_cruiser_platform(SA_D)
    assert sum(1 for e in aq_lay.entities if e.name == "rocket-turret") == 3
    assert sum(1 for e in aq_lay.entities if e.name == "gun-turret") == 4
    assert any(e.name == "nuclear-reactor" for e in aq_lay.entities)
    spec_aq = aq_lay.ghost_spec()
    rocket_specs = [e for e in spec_aq["entities"] if e["n"] == "rocket-turret"]  # type: ignore[index]
    assert all(e.get("pt") == ASTEROID_PRIO_ROCKET and e.get("iu") is True for e in rocket_specs)
    use_aq, gen_aq = platform_power(aq_lay, "aquilo")
    assert gen_aq > use_aq

    # 3) shattered_dreadnought：3 电磁炮（3×5，huge-asteroid 优先 + 忽略低优）+ 3 火箭 + 4 机枪 + 聚变核心 + 3 推进器
    sh_lay = shattered_dreadnought_platform(SA_D)
    rgs = [e for e in sh_lay.entities if e.name == "railgun-turret"]
    assert len(rgs) == 3 and all((e.w, e.h) == (3, 5) for e in rgs)
    assert sum(1 for e in sh_lay.entities if e.name == "rocket-turret") == 3
    assert sum(1 for e in sh_lay.entities if e.name == "gun-turret") == 4
    assert sum(1 for e in sh_lay.entities if e.name == "thruster") == 3
    assert any(e.name == "fusion-reactor" for e in sh_lay.entities)
    spec_sh = sh_lay.ghost_spec()
    rg_specs = [e for e in spec_sh["entities"] if e["n"] == "railgun-turret"]  # type: ignore[index]
    assert all(e.get("pt") == ASTEROID_PRIO_RAILGUN and e.get("iu") is True for e in rg_specs)
    # 太阳系边缘 1% 光照下聚变发电依然远超全舰功耗
    use_edge, gen_edge = platform_power(sh_lay, "solar-system-edge")
    assert gen_edge >= 100_000.0 and gen_edge > use_edge


def test_check_platform_catches_thruster_plume_railgun_cone_and_unfed_turret() -> None:
    """负面检验：check_platform 必须精准捕获推进器尾焰遮挡、电磁炮 72° 友伤遮挡、以及炮塔缺少供弹机械臂。"""
    # 1) 推进器南侧尾焰被地基遮挡
    f_bad = inner_freighter_platform(SA_D)
    f_bad.tiles = f_bad.tiles + [(-4, 15)]
    assert any("尾焰" in e for e in check_platform(f_bad, SA_D))

    # 2) 电磁炮正前方 72° 射界放了一座友军建筑
    sh_bad = shattered_dreadnought_platform(SA_D)
    sh_bad.tiles = sorted(set(sh_bad.tiles) | {(0, -26), (0, -27), (-1, -26)})
    sh_bad.entities = sh_bad.entities + [make(SA_D, "stone-wall", 0, -26, N)]
    assert any("72°" in e for e in check_platform(sh_bad, SA_D))

    # 3) 删掉一座炮塔的供弹机械臂
    aq_bad = aquilo_cruiser_platform(SA_D)
    aq_bad.entities = [e for e in aq_bad.entities if not (e.name == "inserter" and e.x == -6 and e.y == -17)]
    assert any("没有供弹机械臂" in e for e in check_platform(aq_bad, SA_D))


def test_commander_and_mcp_build_rail_supply_elevated_wiring(tmp_path: Path) -> None:
    """回归（Track F）：Runtime & ToolRegistry/MCP plan_logistics(kind='rail_direct') 透传 elevated/allow_foundation，且深油海打地基走 tile_item='foundation'。"""
    import inspect
    from server.execution.defense_rail import DefenseRailCoordinator
    from server.interface import DEFAULT_REGISTRY
    from server.interface import mcp_server as ms

    # 1) MCP 14 原语工具与 Runtime 透传校验
    mcp = ms.build_server()
    assert "plan_logistics" in mcp._tool_manager._tools
    csig = inspect.signature(DefenseRailCoordinator.build_rail_supply)
    assert "elevated" in csig.parameters and csig.parameters["elevated"].default == "auto"
    assert "allow_foundation" in csig.parameters and csig.parameters["allow_foundation"].default is False

    # 2) Runtime.build_rail_supply 及 ToolRegistry plan_logistics(kind="rail_direct") 将 elevated & allow_foundation 原样透传给 self.rail.supply
    g = ElevatedFakeGame()
    c = Commander(Settings(state_file=tmp_path / "bus.json", surface="fulgora"), g, data=SA_D)
    c.live = True
    c.tech = _sa_tech(True)
    c.init_main_bus(0, 0, [])
    captured: dict[str, Any] = {}

    def _stub_supply(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True, "transport": "elevated-rail"}

    c.rail.supply = _stub_supply  # type: ignore[method-assign]
    c.s.build_mode = BuildMode.INSTANT  # 工具层只在全局模式就是 instant 时才放行 build_mode="instant"
    out = DEFAULT_REGISTRY.dispatch(
        c,
        "plan_logistics",
        {"kind": "rail_direct", "spec": {"resource": "scrap", "rate": 15.0, "elevated": "always", "allow_foundation": True, "build_mode": "instant"}},
    )
    assert out["ok"] is True
    assert captured.get("elevated") == "always"
    assert captured.get("allow_foundation") is True

    # 3) 深油海/熔岩打地基时 rail_supply 发往 terrain.lua 的键必须是 tile_item='foundation'
    g2 = ElevatedFakeGame()
    orig_scan = g2.call

    def _deep_oil_call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "scan_area" and args.get("extended"):
            (x0, y0), (x1, y1) = args["area"]
            rows = []
            for y in range(y0, y1):
                rows.append("".join("D" if 180 <= x < 240 else "." for x in range(x0, x1)))
            return {"x0": x0, "y0": y0, "w": x1 - x0, "h": y1 - y0, "rows": rows}
        return orig_scan(cmd, args)

    g2.call = _deep_oil_call  # type: ignore[method-assign]
    g2.ores = {"iron-ore": (340, 140, 380, 180)}
    c2 = Commander(Settings(state_file=tmp_path / "deep" / "bus.json", surface="fulgora"), g2, data=SA_D)
    c2.live = True
    c2.tech = _sa_tech(True)
    c2.init_main_bus(0, 0, [])
    res = c2.build_rail_supply("iron-ore", rate=15.0, max_radius=800, elevated="auto", allow_foundation=True, build_mode="instant")
    assert res["ok"] and res["rail"]["ok"]
    assert res["rail"]["foundation_tiles"] > 0
    tf_calls = [args for cmd, args in g2.calls if cmd == "terraform"]
    assert tf_calls and all(a.get("tile_item") == "foundation" and "tile" not in a for a in tf_calls)


def test_aquilo_meltable_ice_ground_rail_and_large_pave_meltable_tiling(tmp_path: Path) -> None:
    """回归：
    1) Aquilo 铁轨 elevated='never' 时可直接在可融化冰面 'M' 上铺地面铁轨（无 meltable 碰撞层），且电杆被冰截断时给本地供电提示；
    2) pave_meltable_area 面对 >65536 格（如 300×300）区域自动按 <=192×192 分块扫描，绝不触发 scan_area 上限。
    """
    from server.operations.terrain_ops import CONCRETE_ITEM, ICE_PLATFORM_ITEM, pave_meltable_area

    # 1) Aquilo ground rail across 'M' band (180..240) with elevated="never"
    g = ElevatedFakeGame()
    orig_call = g.call

    def _aquilo_ice_call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "scan_area":
            (x0, y0), (x1, y1) = args["area"]
            rows = []
            for y in range(y0, y1):
                rows.append("".join("M" if 180 <= x < 240 else "." for x in range(x0, x1)))
            return {"x0": x0, "y0": y0, "w": x1 - x0, "h": y1 - y0, "rows": rows}
        return orig_call(cmd, args)

    g.call = _aquilo_ice_call  # type: ignore[method-assign]
    g.ores = {"iron-ore": (340, 140, 380, 180)}
    c = Commander(Settings(state_file=tmp_path / "aq_rail" / "bus.json", surface="aquilo"), g, data=SA_D)
    c.live = True
    c.tech = _sa_tech(True)
    c.init_main_bus(0, 0, [])
    out = c.build_rail_supply("iron-ore", rate=15.0, max_radius=800, elevated="never", build_mode="instant")
    assert out["ok"] and out["rail"]["ok"]
    assert out["rail"]["transport"] == "rail"
    assert any("本地独立供电" in w for w in out["rail"].get("warnings", []))

    # 2) pave_meltable_area > 65536 tiles (300×300 = 90,000) tiles in <=192x192 chunks
    g2 = ElevatedFakeGame()
    scan_areas: list[int] = []
    tf_calls: list[dict[str, Any]] = []

    def _big_aq_call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "scan_area":
            (x0, y0), (x1, y1) = args["area"]
            area = (x1 - x0) * (y1 - y0)
            assert area <= 65536, f"超过 scan_area 上限：{area}"
            scan_areas.append(area)
            rows = []
            for y in range(y0, y1):
                rows.append("".join("I" if x == 0 and y == 0 else ("M" if x == 250 and y == 250 else ".") for x in range(x0, x1)))
            return {"x0": x0, "y0": y0, "w": x1 - x0, "h": y1 - y0, "rows": rows}
        if cmd == "terraform":
            tf_calls.append(dict(args))
            return {"tiles": len(args.get("tiles") or []), "overlay": len(args.get("overlay_tiles") or [])}
        return orig_call(cmd, args)

    g2.call = _big_aq_call  # type: ignore[method-assign]
    c2 = Commander(Settings(state_file=tmp_path / "aq_pave" / "bus.json", surface="aquilo"), g2, data=SA_D)
    c2.live = True
    res = pave_meltable_area(c2, 0, 0, 300, 300, mode="instant")
    assert res["ok"] is True
    assert len(scan_areas) == 4 and all(a <= 65536 for a in scan_areas)
    assert res["bom"] == {ICE_PLATFORM_ITEM: 1, CONCRETE_ITEM: 2}


def test_elevated_rail_signals_only_on_ground_straight_segments(tmp_path: Path) -> None:
    """高架跨海路线启用 signals=True：信号灯仅成对放在地面直轨段，绝不落在高架轨/坡道/桥墩或水域上。"""
    from server.geometry.routers.rail_router import place_track_signals
    from server.geometry.templates.rail import RAIL_SIGNAL

    def terrain(t: tuple[int, int]) -> TileTerrain:
        return TileTerrain.SUPPORT_ONLY if 160 <= t[0] < 240 else TileTerrain.GROUND

    path = route_rail(
        (101, 101), E, (321, 101), E,
        lambda t: terrain(t) != TileTerrain.GROUND,
        (80, 60, 360, 140),
        allow_elevated=True, tile_terrain=terrain,
    )
    assert path.ramps == 2 and path.elevated_pieces > 0
    water_tiles = {(x, y) for x in range(160, 240) for y in range(60, 140)}
    sigs = place_track_signals(path, SA_D, water_tiles, spacing=20)
    assert len(sigs) >= 2 and len(sigs) % 2 == 0
    rail_occ = {t for e in path.rails for t in e.tiles()}
    for s in sigs:
        assert s.name == RAIL_SIGNAL
        assert s.tile not in rail_occ
        assert terrain(s.tile) == TileTerrain.GROUND

    # Commander.build_rail_supply 透传 signals 参数至 RailSupplier.supply
    g = ElevatedFakeGame()
    c = Commander(Settings(state_file=tmp_path / "sig" / "bus.json", surface="fulgora"), g, data=SA_D)
    c.live = True
    c.tech = _sa_tech(True)
    c.init_main_bus(0, 0, [])
    captured: dict[str, Any] = {}

    def _stub_supply(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True, "signals": 4}

    c.rail.supply = _stub_supply  # type: ignore[method-assign]
    out = c.build_rail_supply("scrap", rate=15.0, signals=True, build_mode="instant")
    assert out["ok"] is True and captured.get("signals") is True

