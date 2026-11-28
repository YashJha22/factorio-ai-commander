"""Stage 1 单元测试：Space Age 扩展地形统一（L/O/D/I/W/M/~/X + extended=True）、Fulgora 最大主岛选址与港口不误判、Aquilo 冰面 concrete 预铺。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

import pytest

from server.geometry.bus_layout import BusManager
from server.execution.runtime import FactoryRuntime as Commander
from server.core.utils import CommandError
from server.core.config import Settings
from server.rules.tech import TechState
from server.geometry.templates.base import N, Port
from server.geometry.templates.smelting import SmeltingSpec, build_smelting
from server.operations.terrain_ops import CONCRETE_ITEM, REFINED_CONCRETE_ITEM
from tests.test_commander import D, FakeGame


class SATerrainFakeGame(FakeGame):
    """可自定义扩展地形函数 tile_fn(x, y) -> ch 的假游戏，记录 scan_area 是否透传 extended=True。"""

    def __init__(self, tile_fn: Callable[[int, int], str]) -> None:
        super().__init__()
        self.water_y = -10_000
        self.tile_fn = tile_fn
        self.scan_calls: list[dict[str, Any]] = []

    def _conflicts(self, ents: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = super()._conflicts(ents)
        for i, e in enumerate(ents):
            for tx, ty in self.footprint(e):
                ch = self.tile_fn(tx, ty)
                if ch in ("~", "L", "O", "D", "I", "W"):
                    out.append({"i": i + 1, "name": e["n"], "x": e["x"], "y": e["y"], "reason": "water", "what": ch})
                    break
                if ch == "M":
                    out.append({"i": i + 1, "name": e["n"], "x": e["x"], "y": e["y"], "reason": "meltable", "what": "ice"})
                    break
                if ch == "X":
                    out.append({"i": i + 1, "name": e["n"], "x": e["x"], "y": e["y"], "reason": "cliff", "what": "cliff"})
                    break
        return out

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "scan_area":
            self.calls.append((cmd, args))
            self.scan_calls.append(dict(args))
            (x0, y0), (x1, y1) = args["area"]
            rows = [
                "".join(
                    "A" if (x, y) in self.occ else self.tile_fn(x, y)
                    for x in range(x0, x1)
                )
                for y in range(y0, y1)
            ]
            belts = [
                {"name": e["n"], "x": e["x"], "y": e["y"], "dir": e.get("d", 0), "ug": e.get("u"), "ai": True}
                for _, e in self.built
                if "belt" in e["n"] and x0 <= float(e["x"]) < x1 and y0 <= float(e["y"]) < y1
            ]
            return {"x0": x0, "y0": y0, "rows": rows, "belts": belts}
        return super().call(cmd, args)


def _make_sa_cmd(tmp_path: Path, surface: str, tile_fn: Callable[[int, int], str],
                 tech: TechState | None = None) -> tuple[Commander, SATerrainFakeGame]:
    g = SATerrainFakeGame(tile_fn)
    c = Commander(Settings(state_file=tmp_path / "base_state.json", surface=surface), g, data=D)
    c.tech = tech if tech is not None else TechState.everything()
    c.live = True
    c.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    return c, g


def test_scan_grid_passes_extended_on_non_nauvis_planets(tmp_path: Path) -> None:
    """非 Nauvis 行星默认传 extended=True，Nauvis 保持兼容不强制传 extended。"""
    c_n, g_n = _make_sa_cmd(tmp_path / "nauvis", "nauvis", lambda x, y: ".")
    c_n.scan_grid(0, 0, 16, 16)
    assert g_n.scan_calls and not g_n.scan_calls[-1].get("extended")

    for planet in ("vulcanus", "fulgora", "gleba", "aquilo"):
        c_p, g_p = _make_sa_cmd(tmp_path / planet, planet, lambda x, y: ".")
        c_p.scan_grid(0, 0, 16, 16)
        assert g_p.scan_calls and g_p.scan_calls[-1].get("extended") is True, planet


@pytest.mark.parametrize("ch", ["L", "O", "D", "I", "W", "M", "~", "X"])
def test_extended_terrain_codes_recognized_in_east_run_port_terrain_and_bridge_gaps(
    tmp_path: Path, ch: str,
) -> None:
    """east_run / _port_terrain / _bridge_gaps 全部统一识别 L/O/D/I/W/M/~/X 八类障碍码。"""
    # 1) east_run：宽 10 格跨不过 -> 停在 x=50；宽 3 格能钻地下 -> 全程 600
    c1, _ = _make_sa_cmd(tmp_path / f"er_wide_{ch}", "vulcanus", lambda x, y, c_=ch: c_ if 50 <= x < 60 else ".")
    assert c1.east_run(0, 0) == 50

    c2, _ = _make_sa_cmd(tmp_path / f"er_narrow_{ch}", "vulcanus", lambda x, y, c_=ch: c_ if 50 <= x < 53 else ".")
    assert c2.east_run(0, 0) == 600

    # 2) _port_terrain：外部进料口外 1 格就是 ch -> 识别为地形冲突
    c3, _ = _make_sa_cmd(tmp_path / f"pt_{ch}", "vulcanus", lambda x, y, c_=ch: c_ if y >= 22 else ".")
    c3.init_main_bus(0, 0, [])
    lay = build_smelting(SmeltingSpec(product="iron-plate", furnaces=2, belt="transport-belt"), D)
    m = BusManager(c3.bm.state.model_copy(deep=True), D).add_module(lay, "probe", "smelting").module
    port = Port(kind="in", items=["iron-ore"], x=m.x + 2, y=21, d=N, name="in_ore")
    m_bad = m.model_copy(update={"ports": [port], "external": ["in_ore"]})
    conflicts = c3._port_terrain(m_bad)
    assert conflicts, f"_port_terrain 未识别扩展地形码 {ch!r}"

    # 3) _bridge_gaps：总线东延遇到 3 格宽的 ch 带 -> 自动加地下穿越段跨过去
    gap_start = [None]

    def _tile_gap(x: int, y: int) -> str:
        a = gap_start[0]
        if a is not None and a <= x < a + 3:
            return ch
        return "."

    c4, _ = _make_sa_cmd(tmp_path / f"bg_{ch}", "vulcanus", _tile_gap)
    c4.init_main_bus(0, 0, [])
    assert c4.build_smelting_line("iron-ore", 0.5)["ok"]
    a = c4.bm.next_slot_x() + 6
    gap_start[0] = a
    out = c4.build_production_module("iron-gear-wheel", 0.5)
    assert out["ok"], f"{ch!r} 窄带未成功地下穿越：{out.get('reason')}"
    assert (a, a + 2) in c4.bm.state.gaps


def test_fulgora_island_tiered_site_selection_picks_largest_island(tmp_path: Path) -> None:
    """Fulgora 岛屿选址：按 (160,80) -> (110,60) -> (80,48) 阶梯降级，并优先选最大连续干燥高地主岛。"""
    # 场景 A：中心小岛 90×52（仅满足 Tier 3），东侧主岛 126×68（满足 Tier 2 (110,60)）-> 降级到 Tier 2 选中主岛
    def map_tier2(x: int, y: int) -> str:
        if -45 <= x < 45 and -26 <= y < 26:
            return "."
        if 100 <= x < 226 and -34 <= y < 34:
            return "."
        return "O" if (x + y) % 3 else "D"

    c_a, _ = _make_sa_cmd(tmp_path / "fulg_t2", "fulgora", map_tier2)
    bx, by = c_a.find_bus_site((0.0, 0.0), searches=(256, 512))
    assert 100 <= bx < 226 and -34 <= by < 34, f"应选中 126×68 主岛，实际落点 ({bx},{by})"

    # 场景 B：两座岛都只满足 Tier 3 (80,48) —— 中心小岛 84×50 (4200 格) vs 东侧更大岛 104×56 (5824 格) -> 选面积更大的岛
    def map_tier3(x: int, y: int) -> str:
        if -42 <= x < 42 and -25 <= y < 25:
            return "."
        if 80 <= x < 184 and -28 <= y < 28:
            return "."
        return "O"

    c_b, _ = _make_sa_cmd(tmp_path / "fulg_t3", "fulgora", map_tier3)
    bx2, by2 = c_b.find_bus_site((0.0, 0.0), searches=(256, 512))
    assert 80 <= bx2 < 184 and -28 <= by2 < 28, f"应选中更大面积高地岛，实际落点 ({bx2},{by2})"


def test_fulgora_port_terrain_does_not_misclassify_oil_ocean_island_as_dead_pocket(tmp_path: Path) -> None:
    """Fulgora 86×52 高地岛四面环油海(O/D)：
    - 正常面朝岛内开阔区的外部进料口不被 _port_terrain 误判为口袋地；
    - 贴着油海边（PORT_CLEAR 内有 O）或被困在极小死角（< 64 格）的进料口仍会被准确拦截。"""
    def island_map(x: int, y: int) -> str:
        if -4 <= x < 82 and -16 <= y < 36:
            return "."
        return "O"

    c, _ = _make_sa_cmd(tmp_path / "fulg_port", "fulgora", island_map)
    c.init_main_bus(0, 0, [])
    lay = build_smelting(SmeltingSpec(product="iron-plate", furnaces=2, belt="transport-belt"), D)
    m = BusManager(c.bm.state.model_copy(deep=True), D).add_module(lay, "probe", "smelting").module

    # 岛内宽阔高地（虽然四面被油海围在 R=100 以内无法 escaped，但岛上可用空地远超 64 格）-> 合法！
    ok_port = Port(kind="in", items=["scrap"], x=m.x + 2, y=m.y + m.height - 1, d=N, name="in_scrap")
    m_ok = m.model_copy(update={"ports": [ok_port], "external": ["in_scrap"]})
    assert c._port_terrain(m_ok) == []

    # 进料口正对油海（y=35 外 1 格 y=36 是油海 'O'）-> 仍应报地形冲突！
    edge_port = Port(kind="in", items=["scrap"], x=m.x + 2, y=35, d=N, name="in_edge")
    m_edge = m.model_copy(update={"ports": [edge_port], "external": ["in_edge"]})
    assert c._port_terrain(m_edge)

    # 极小 4×4 死角口袋 -> 仍应报地形冲突！
    def tiny_pocket(x: int, y: int) -> str:
        if m.x <= x < m.x + m.width and m.y <= y < m.y + m.height:
            return "."
        if m.x <= x < m.x + 4 and m.y + m.height <= y < m.y + m.height + 4:
            return "."
        return "O"

    c2, _ = _make_sa_cmd(tmp_path / "fulg_pocket", "fulgora", tiny_pocket)
    c2.init_main_bus(0, 0, [])
    assert c2._port_terrain(m_ok)


def test_aquilo_meltable_ice_site_scoring_and_concrete_pre_pave_never_stone_brick(tmp_path: Path) -> None:
    """Aquilo 可融化冰面(M)：
    1) 未解锁 concrete 时拒绝在 M 冰面上建总线并明确提示需解锁 concrete（严禁 stone-brick）；
    2) 解锁 concrete 后允许 M 参与选址并输出含具体 M 格清单的 concrete 预铺指导（绝不为 stone-brick）；
    3) 仅解锁 refined-concrete 时使用 refined-concrete。"""
    def aquilo_map(x: int, y: int) -> str:
        if -60 <= x < 120 and -25 <= y < 65:
            return "M"
        return "I"

    # 1) concrete 未解锁 -> 拒绝
    tech_locked = TechState(
        techs={},
        enabled=set(D.recipes) - {CONCRETE_ITEM, REFINED_CONCRETE_ITEM},
        offline=False,
    )
    c_locked, _ = _make_sa_cmd(tmp_path / "aq_locked", "aquilo", aquilo_map, tech=tech_locked)
    with pytest.raises(CommandError) as exc_info:
        c_locked.find_bus_site((0.0, 0.0), searches=(256,))
    assert CONCRETE_ITEM in str(exc_info.value)
    assert "stone-brick" in str(exc_info.value)  # 明确警示严禁 stone-brick

    # 2) concrete 已解锁 -> 选中冰岛并返回 concrete 预铺清单与指导
    tech_conc = TechState(
        techs={},
        enabled=set(D.recipes) | {CONCRETE_ITEM},
        offline=False,
    )
    c_ok, _ = _make_sa_cmd(tmp_path / "aq_ok", "aquilo", aquilo_map, tech=tech_conc)
    init_res = c_ok.init_main_bus()
    assert "pre_pave" in init_res, init_res
    pp = init_res["pre_pave"]
    assert pp["tile_item"] == CONCRETE_ITEM
    assert pp["tile_item"] != "stone-brick"
    assert pp["meltable_count"] == len(pp["tiles"]) > 0
    assert "pave_terrain" in pp["guidance"] and CONCRETE_ITEM in pp["guidance"]
    assert any(CONCRETE_ITEM in w for w in init_res.get("warnings") or [])

    # 3) 仅解锁 refined-concrete -> 选用 refined-concrete，绝不用 stone-brick
    tech_ref = TechState(
        techs={},
        enabled=(set(D.recipes) - {CONCRETE_ITEM}) | {REFINED_CONCRETE_ITEM},
        offline=False,
    )
    c_ref, _ = _make_sa_cmd(tmp_path / "aq_ref", "aquilo", aquilo_map, tech=tech_ref)
    init_ref = c_ref.init_main_bus()
    assert init_ref["pre_pave"]["tile_item"] == REFINED_CONCRETE_ITEM
    assert init_ref["pre_pave"]["tile_item"] != "stone-brick"


def test_scan_grid_keeps_extended_codes_on_equal_cropped_fallback(tmp_path: Path) -> None:
    """回归：非 Nauvis 星球 scan_area 返回裁剪行时，回退重试若未返回更多格子，绝不覆盖掉 extended=True 的扩展地形码。"""
    class CroppedFakeGame(FakeGame):
        def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
            args = args or {}
            if cmd == "scan_area":
                (x0, y0), (x1, y1) = args["area"]
                ch = "L" if args.get("extended") else "~"
                # 模拟返回少 1 行的裁剪响应，两次行数相同
                rows = [ch * (x1 - x0) for _ in range(max(1, (y1 - y0) - 1))]
                return {"x0": x0, "y0": y0, "rows": rows, "belts": []}
            return super().call(cmd, args)

    g = CroppedFakeGame()
    c = Commander(Settings(state_file=tmp_path / "base_state.json", surface="vulcanus"), g, data=D)
    c.live = True
    c.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    grid = c.scan_grid(0, 0, 8, 8)
    assert grid.at((0, 0)) == "L"

