"""电站选址：模板可转四个方向；抽水机按 2.1.24 规则（正前方三格都是水）落位。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from server.execution.runtime import FactoryRuntime as Commander
from server.perception.scanner import Grid
from server.core.config import Settings
from server.planning import module_layout
from server.geometry.templates.base import DIRV, E, N, S, W
from tests.test_commander import D, FakeGame


def test_rotated_layout_is_rigid() -> None:
    lay = module_layout("power", {"boilers": 4, "belt": "transport-belt", "pole": "small-electric-pole"}, D)
    w0, h0 = lay.size()
    for k, d in enumerate((N, E, S, W)):
        r = lay.rotated(k)
        assert not r.collisions()
        assert r.size() == ((w0, h0) if k % 2 == 0 else (h0, w0))
        pump = next(e for e in r.entities if e.name == "offshore-pump")
        assert pump.d == d
        # 机器与抽水机的相对关系转过来仍一致：锅炉都在抽水机“背面”
        back = (-DIRV[d][0], -DIRV[d][1])
        for b in (e for e in r.entities if e.name == "boiler"):
            bx, by = b.center()
            px, py = pump.center()
            assert (bx - px) * back[0] + (by - py) * back[1] > 0
        assert all(e.w == D.size_of(e.name)[e.d in (E, W)] for e in r.entities)
    r4 = lay.rotated(1).rotated(1).rotated(1).rotated(1)
    assert r4.entities == lay.entities and r4.ports == lay.ports          # 转四次回到原样


def test_pump_rule_needs_three_water_tiles_in_front() -> None:
    g = Grid(0, 0, 6, 6)
    g.put_chunk(0, 0, ["~~~...", "~~....", "~~....", "~~....", "......", "......"])
    ok = Commander._pump_ok
    assert ok(g, (2, 2), W)            # 西边 (1,1)(1,2)(1,3) 都是水
    assert not ok(g, (2, 3), W)        # 西边 (1,4) 是陆地
    assert not ok(g, (2, 1), N)        # 北边 (3,0) 是陆地
    assert ok(g, (1, 1), N) is False   # 本格是水


class EastWater(FakeGame):
    """水在 x ≥ 70 的东边；北边那片湖岸（y < water_y）被老建筑占满。"""

    def __init__(self) -> None:
        super().__init__()
        self.water_x = 70

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "scan_water":
            self.calls.append((cmd, args))
            return {"shores": [{"pos": {"x": self.water_x - 0.5, "y": 0.5}, "dist": 70}]}
        if cmd == "scan_area":
            self.calls.append((cmd, args))
            (x0, y0), (x1, y1) = args["area"]

            def ch(x: int, y: int) -> str:
                if (x, y) in self.occ:
                    return "A"
                return "~" if x >= self.water_x else "."
            return {"x0": x0, "y0": y0, "rows": ["".join(ch(x, y) for x in range(x0, x1)) for y in range(y0, y1)],
                    "belts": []}
        return super().call(cmd, args)


def test_power_faces_east_when_only_east_shore(tmp_path: Path) -> None:
    g = EastWater()
    c = Commander(Settings(state_file=tmp_path / "base_state.json"), g, data=D)
    c.live = True
    out = c._place_power({"boilers": 10, "belt": "transport-belt", "pole": "small-electric-pole"}, "instant")
    assert out["ok"], out
    assert out["pump_dir"] == E
    ents = next(a for k, a in g.calls if k == "build" and a["label"] == "power")["entities"]
    pump = next(e for e in ents if e["n"] == "offshore-pump")
    assert pump["d"] == E and int(float(pump["x"])) == g.water_x - 1
    tiles = [t for e in ents if e["n"] != "offshore-pump" for t in g.footprint(e)]
    assert all(x < g.water_x for x, _ in tiles)
    # 燃料口指向陆地这边
    (port,) = out["fuel_port"]
    assert port["at"][0] < g.water_x


def test_power_avoids_bus_reserve(tmp_path: Path) -> None:
    """总线预留区（后面要加的车道往北变宽）盖住岸边北半段：电站整块和燃料口都落在预留区外。"""
    g = EastWater()
    c = Commander(Settings(state_file=tmp_path / "base_state.json"), g, data=D)
    c.live = True
    box = (20, -60, 80, 4)
    c.supplier.keepout = lambda: [box]  # type: ignore[method-assign]
    out = c._place_power({"boilers": 10, "belt": "transport-belt", "pole": "small-electric-pole"}, "instant")
    assert out["ok"], out
    ents = next(a for k, a in g.calls if k == "build" and a["label"] == "power")["entities"]
    tiles = [t for e in ents for t in g.footprint(e)] + [tuple(p["at"]) for p in out["fuel_port"]]
    assert not [t for t in tiles if box[0] <= t[0] < box[2] and box[1] <= t[1] < box[3]]


class FarEastWater(EastWater):
    """总线起点 256 格内没有水，水在总线东头（x ≥ 1070）。"""

    def __init__(self) -> None:
        super().__init__()
        self.water_x = 1070

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "scan_water":
            self.calls.append((cmd, args))
            cx = float(args["center"]["x"])
            return {"shores": [{"pos": {"x": self.water_x - 0.5, "y": 0.5}, "dist": 70}]} if cx > 800 else {"shores": []}
        return super().call(cmd, args)


def test_power_looks_near_bus_end(tmp_path: Path) -> None:
    """工厂大了：起点附近找不到能放的岸，就到总线东头附近找（2026-11-24 实机）。"""
    g = FarEastWater()
    c = Commander(Settings(state_file=tmp_path / "base_state.json"), g, data=D)
    c.live = True
    c.init_main_bus(0, 0, ["iron-ore"])
    c.bm.state.end_x = 1000                        # type: ignore[union-attr]
    out = c._place_power({"boilers": 10, "belt": "transport-belt", "pole": "small-electric-pole"}, "instant")
    assert out["ok"], out
    centers = [a["center"]["x"] for k, a in g.calls if k == "scan_water"]
    assert centers[0] < 100 and centers[1] == 1000
    assert out["pump"][0] == g.water_x - 1
