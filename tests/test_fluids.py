"""流体：化工模板（炼油厂 + 化工厂）、流体网络检查、管道寻路、规划与假游戏里的整条施工。"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from server.core.utils import CommandError
from server.rules.gamedata import bundled
from server.geometry.routers.pipe_router import PipeRouter, densify
from server.planning import PlanContext, PlanError, make_plan
from server.rules.tech import TechState
from server.geometry.templates.base import E, N, S, W, Layout, check_power, make, simulate_flow, underground_pairs
from server.geometry.templates.chem import ChemSpec, build_chem
from server.geometry.templates.fluids import FLUID_ENTITIES, PIPE, PTG, check_fluids, fluid_role, fluid_tiles, neighbours
from tests.test_commander import FakeGame, make as make_cmd

D = bundled()


def _fluid_ents(lay: Layout) -> list:
    return [e for e in lay.entities if e.name in FLUID_ENTITIES]


@pytest.mark.parametrize("recipe,nc,nr", [("plastic-bar", 1, 1), ("plastic-bar", 3, 2), ("sulfur", 1, 1),
                                          ("sulfur", 4, 3)])
def test_chem_template_offline(recipe: str, nc: int, nr: int) -> None:
    lay = build_chem(ChemSpec(recipe=recipe, plants=nc, refineries=nr, rate=1.0, inserter="fast-inserter"), D)
    assert not lay.collisions()
    assert simulate_flow(lay, D).ok
    assert check_power(lay, D).ok
    rep = check_fluids(_fluid_ents(lay), D)
    assert rep.ok, rep.issues
    fluids = sorted(tuple(n["fluids"]) for n in rep.networks)
    want = [("crude-oil",), ("petroleum-gas",)] + ([("water",)] if recipe == "sulfur" else [])
    assert fluids == sorted(want)
    ext = {p.name: p for p in lay.ports if p.external}
    assert set(ext) == ({"crude", "water"} if recipe == "sulfur" else {"crude"})
    # 外部口都在模块最南边、朝北进料，口外那一格空着
    h = lay.bbox()[3]
    occ = lay.occupancy()
    for p in ext.values():
        assert p.d == N and p.y == h - 1 and p.outside() not in occ


def test_chem_rate_limited_by_inserter() -> None:
    lay = build_chem(ChemSpec(recipe="plastic-bar", plants=1, refineries=3, rate=2.0, inserter="inserter"), D)
    assert lay.info["rate"] < 1.0 and lay.warnings


def test_check_fluids_rejects_mixing_and_swapped_inputs() -> None:
    # 两种流体的管子相邻：同一张网里混了
    ents = [make(D, PIPE, x, 0, role=fluid_role("water")) for x in range(3)]
    ents += [make(D, PIPE, x, 1, role=fluid_role("petroleum-gas")) for x in range(3)]
    assert any(i.kind == "fluid_mixed" for i in check_fluids(ents, D).issues)
    # 隔一行就没事
    ok = [make(D, PIPE, x, 0, role=fluid_role("water")) for x in range(3)]
    ok += [make(D, PIPE, x, 2, role=fluid_role("petroleum-gas")) for x in range(3)]
    assert check_fluids(ok, D, fed=False).ok
    # 硫磺化工厂水、气接反
    lay = build_chem(ChemSpec(recipe="sulfur", plants=1, refineries=1, rate=1.0), D)
    swapped = []
    for e in lay.entities:
        if e.name in (PIPE, PTG) and e.y in (7, 8, 9) and e.role == fluid_role("petroleum-gas"):
            e = e.model_copy(update={"role": fluid_role("water")})
        swapped.append(e)
    assert not check_fluids([e for e in swapped if e.name in FLUID_ENTITIES], D).ok


def _pipes(pts: list[tuple[int, int]]) -> list[Any]:
    out, seen = [], set()
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        dx, dy = (bx > ax) - (bx < ax), (by > ay) - (by < ay)
        x, y = ax, ay
        while True:
            if (x, y) not in seen:
                seen.add((x, y))
                out.append(make(D, PIPE, x, y, role=fluid_role("crude-oil")))
            if (x, y) == (bx, by):
                break
            x, y = x + dx, y + dy
    return out


def test_check_fluids_extent_is_bounding_box() -> None:
    """管网大小按外包框长边算、不按管子总长（实测 L 形 310+310 通、直管 340 不通、53x41 里 613 节蛇形通）。"""
    rep = check_fluids(_pipes([(0, 0), (0, 200), (200, 200)]), D, fed=False)
    assert rep.ok and rep.networks[0]["extent"] == 201
    snake = [(0, 0)]
    for r in range(11):
        x = 52 if r % 2 == 0 else 0
        snake += [(x, r * 4)] + ([(x, (r + 1) * 4)] if r < 10 else [])
    rep = check_fluids(_pipes(snake), D, fed=False)
    assert len([e for e in _pipes(snake)]) > 600 and rep.ok and rep.networks[0]["extent"] == 53
    rep = check_fluids(_pipes([(0, 0), (0, 150), (330, 150)]), D, fed=False)
    assert [i.kind for i in rep.issues] == ["fluid_extent"]


def test_pipe_router_ducks_under_foreign_line() -> None:
    """起终点之间横着一条水管：原油管线不贴它走，用地下管道钻过去，合起来流体检查通过。"""
    water = [make(D, PIPE, x, 20, role=fluid_role("water")) for x in range(-40, 41)]
    _, foreign = fluid_tiles(water, "crude-oil")
    r = PipeRouter(D, "crude-oil", (-40, 0, 40, 40), set(), neighbours(foreign), [], {})
    path = r.route((0, 2), {(5, 38)})
    tiles = {e.tile for e in path}
    assert not tiles & neighbours(foreign) and not tiles & foreign
    assert any(e.name == PTG for e in path)
    # 管线首尾是普通管道，地下管道成对
    assert path[0].name == PIPE and path[-1].name == PIPE and path[0].tile == (0, 2) and path[-1].tile == (5, 38)
    rep = check_fluids(water + path, D, fed=False)
    assert rep.ok, rep.issues
    assert sorted(tuple(n["fluids"]) for n in rep.networks) == [("crude-oil",), ("water",)]
    # 补齐地下段后是连续的一串格子
    dense = densify(path)
    assert all(abs(a.x - b.x) + abs(a.y - b.y) == 1 for a, b in zip(dense, dense[1:]))


def test_pipe_router_respects_existing_underground() -> None:
    """已有一段竖向地下管道：新管线的地下管道不能落在它中间、也不能把同轴的端头放进去。"""
    old = [make(D, PTG, 10, 5, N, role=fluid_role("water")), make(D, PTG, 10, 15, S, role=fluid_role("water"))]
    _, foreign = fluid_tiles(old, "crude-oil")
    from server.geometry.templates.fluids import ptg_spans
    r = PipeRouter(D, "crude-oil", (0, 0, 30, 30), {e.tile for e in old}, neighbours(foreign), ptg_spans(old),
                   {e.tile: 1 for e in old})
    path = r.route((10, 25), {(10, 0)})
    assert check_fluids(old + path, D, fed=False).ok


def test_long_pipeline_gets_pumps() -> None:
    """一段管网超过约 320 格机器就拿不到流体：600 格的管线每 200 格内放一台泵，泵朝着流向、两头都接上。"""
    r = PipeRouter(D, "crude-oil", (-10, -10, 620, 10), set(), set(), [], {})
    raw = r.route((0, 0), {(600, 0)})
    path = r.with_pumps(raw, 160, 200)
    pumps = [e for e in path if e.name == "pump"]
    assert len(pumps) >= 3
    # 原油从 (600,0) 流向 (0,0)：泵朝西
    assert all(p.d == W for p in pumps)
    # 两头接上机器后整条线流体检查通过，每段都有进有出
    rep = check_fluids(path, D, fed=False)
    assert rep.ok, rep.issues
    assert len(rep.networks) == len(pumps) + 1
    xs = sorted([0] + [min(t[0] for t in p.tiles()) for p in pumps] + [600])
    assert max(b - a for a, b in zip(xs, xs[1:])) <= 200 + 2
    assert 600 - xs[-2] <= 160 + 2           # 水源那头第一段
    # 短管线不插泵
    short = r.route((0, 0), {(150, 0)})
    assert r.with_pumps(short, 160, 200) == short


# ---------------------------------------------------------------- 规划


def _ctx() -> PlanContext:
    """老路线：化工模块自带基础炼油（oil_block=False 时仍可用）。新路线的测试在 test_oil.py。"""
    return PlanContext(data=D, tech=TechState.everything(), power_ok=True, oil_block=False)


def test_plan_plastic_has_chem_and_fluid_steps() -> None:
    plan = make_plan(_ctx(), "plastic-bar", 1.0)
    kinds = [s.kind for s in plan.steps]
    chem = next(s for s in plan.steps if s.kind == "chem")
    i = plan.steps.index(chem)
    assert plan.steps[i + 1].kind == "fluid" and plan.steps[i + 1].params["for"] == chem.id
    assert {e["port"] for e in chem.external} == {"crude"}
    assert "raw_lane" in kinds          # 塑料的煤从总线来
    assert chem.params["recipe"] == "plastic-bar" and chem.params["refineries"] == 2   # 1/s 塑料要 10/s 石油气，一座出 9/s
    assert not any(s.kind == "mining" and s.params["for"] == chem.id for s in plan.steps)


def test_plan_chemical_science_pack() -> None:
    plan = make_plan(_ctx(), "chemical-science-pack", 0.1)
    chems = {s.item for s in plan.steps if s.kind == "chem"}
    assert chems == {"plastic-bar", "sulfur"}
    mods = {s.item for s in plan.steps if s.kind == "module"}
    assert {"advanced-circuit", "engine-unit", "chemical-science-pack"} <= mods
    assert sum(1 for s in plan.steps if s.kind == "fluid") == 2
    # 炼油厂按要的量配：0.1/s 蓝瓶只要一座
    assert all(s.params["refineries"] == 1 for s in plan.steps if s.kind == "chem")


def test_plan_research_includes_oil() -> None:
    from server.rules.tech import Tech
    from tests.test_planner import tech_state
    st = tech_state({"automation", "logistics"})
    st.techs["oil-processing"] = Tech(name="oil-processing", unlocks=["pumpjack", "oil-refinery", "chemical-plant",
                                                                       "basic-oil-processing"], count=100,
                                      ingredients={"automation-science-pack": 1}, seconds=30)
    st.techs["plastics"] = Tech(name="plastics", prereqs=["oil-processing"], unlocks=["plastic-bar"], count=200,
                                ingredients={"automation-science-pack": 1}, seconds=30)
    plan = make_plan(PlanContext(data=D, tech=st, power_ok=True), "plastic-bar", 0.5)
    assert plan.research.techs[-2:] == ["oil-processing", "plastics"]
    fl = next(s for s in plan.steps if s.kind == "fluid")
    assert "oil-processing" in fl.research


def test_plan_fluid_product_supported_and_unknown_rejected() -> None:
    p = make_plan(_ctx(), "petroleum-gas", 5.0)
    assert any(s.kind == "fluid_tank" and s.item == "petroleum-gas" for s in p.steps)
    with pytest.raises(PlanError):
        make_plan(_ctx(), "steam", 5.0)


# ---------------------------------------------------------------- 假游戏整条施工


class FluidGame(FakeGame):
    """多了油井（resource_entities / scan_resources）和总线南边的湖。"""

    def __init__(self) -> None:
        super().__init__()
        self.wells: list[tuple[int, int, float]] = [(-200, 40, 450000.0), (-194, 41, 300000.0), (-200, 46, 600000.0),
                                                    (-188, 47, 150000.0)]
        # 北边那个湖离得近但在总线另一边，管道不跨总线，只能用南边的
        self.lakes: list[tuple[int, int, int, int]] = [(20, -60, 60, -30), (-140, 40, -110, 80)]

    def in_lake(self, x: int, y: int) -> bool:
        return any(x0 <= x < x1 and y0 <= y < y1 for x0, y0, x1, y1 in self.lakes)

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "resource_entities" and args.get("name") == "crude-oil":
            self.calls.append((cmd, args))
            (x0, y0), (x1, y1) = args["area"]
            return {"entities": [{"name": "crude-oil", "x": x + 0.5, "y": y + 0.5, "amount": a}
                                 for x, y, a in self.wells if x0 <= x < x1 and y0 <= y < y1]}
        if cmd == "scan_resources" and "crude-oil" in (args.get("names") or []):
            self.calls.append((cmd, args))
            out = super().call(cmd, {**args, "names": [n for n in args["names"] if n != "crude-oil"]})["clusters"]
            xs, ys = [w[0] for w in self.wells], [w[1] for w in self.wells]
            c = args["center"]
            cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
            out.append({"resource": "crude-oil", "center": {"x": cx, "y": cy}, "amount": 1.5e6, "tiles": len(xs),
                        "box": [min(xs), min(ys), max(xs) + 1, max(ys) + 1], "dist": math.dist((cx, cy), (c["x"], c["y"]))})
            out.sort(key=lambda r: r["dist"])
            return {"clusters": out}
        if cmd == "scan_water" and self.lakes:
            self.calls.append((cmd, args))
            c = args["center"]
            shores = []
            for x0, y0, x1, y1 in self.lakes:
                for x in range(x0, x1, 8):
                    for y in (y0, y1 - 1):
                        shores.append({"pos": {"x": x + 0.5, "y": y + 0.5}, "dist": math.dist((x, y), (c["x"], c["y"]))})
                for y in range(y0, y1, 8):
                    for x in (x0, x1 - 1):
                        shores.append({"pos": {"x": x + 0.5, "y": y + 0.5}, "dist": math.dist((x, y), (c["x"], c["y"]))})
            shores.sort(key=lambda s: s["dist"])
            return {"shores": shores[: int(args.get("limit", 8))]}
        out = super().call(cmd, args)
        if cmd == "scan_area":
            (x0, y0), _ = args["area"]
            rows = []
            for j, row in enumerate(out["rows"]):
                rows.append("".join("~" if ch in ".R" and self.in_lake(x0 + i, y0 + j) else ch for i, ch in enumerate(row)))
            out["rows"] = rows
        return out


def _make_fluid(tmp_path: Path) -> tuple[Any, FluidGame]:
    c, _ = make_cmd(tmp_path)
    g = FluidGame()
    c.bridge = g
    g.power_nets = [{"satisfaction": 1.0}]
    return c, g


def _world_ok(c: Any, g: FluidGame) -> list[dict[str, Any]]:
    tiles = [t for _, e in g.built for t in g.footprint(e)]
    assert len(tiles) == len(set(tiles)), "施工的实体有重叠"
    world = c.fluids._world()
    rep = check_fluids([e for e in world if e.name in FLUID_ENTITIES], D)
    assert rep.ok, rep.issues[:5]
    assert all(len(n["fluids"]) <= 1 for n in rep.networks)
    return rep.networks


def _net(nets: list[dict[str, Any]], fluid: str) -> list[dict[str, Any]]:
    return [n for n in nets if n["fluids"] == [fluid]]


def test_execute_plastic_builds_oil_field_and_pipeline(tmp_path: Path) -> None:
    c, g = _make_fluid(tmp_path)
    c.detached_kinds = set()          # 这里核对的管网分段按炼油块在总线槽位上的几何写
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("plastic-bar", 0.5, reuse=False)
    res = c.execute_plan(brief["id"], build_mode="instant")
    assert not res["left"], [r for r in res["results"] if not r.get("ok", True)]
    recs = [r for r in c.supplier.recs.values() if r.fluid]
    crude_roots = [r for r in recs if r.fluid.fluid == "crude-oil" and r.fluid.root == r.id]
    assert len(crude_roots) == 1 and crude_roots[0].fluid.cap >= crude_roots[0].fluid.load > 0
    # 炼油块的石油气出口登记成管网根（cap = 设计产率），塑料模块的石油气口从它分接
    gas_root = next(r for r in recs if r.fluid.fluid == "petroleum-gas" and r.fluid.root == r.id)
    gas_tee = next(r for r in recs if r.fluid.fluid == "petroleum-gas" and r.fluid.root != r.id)
    assert gas_root.id.startswith("prod:") and gas_root.fluid.tee and gas_tee.fluid.root == gas_root.id
    assert gas_root.fluid.cap + 1e-9 >= gas_root.fluid.load == pytest.approx(5.0)
    names = [e["n"] for _, e in g.built]
    assert "pumpjack" in names and "pipe-to-ground" in names and "oil-refinery" in names
    nets = _world_ok(c, g)
    gas = _net(nets, "petroleum-gas")
    gas_pumps = sum(1 for e in gas_tee.entities if e.name == "pump")
    assert len([n for n in gas if n["machines"]]) == gas_pumps + 1, gas
    assert sum(n["machines"].get("oil-refinery", 0) for n in gas) == 1
    crude = _net(nets, "crude-oil")
    # 油田离产线 200 多格：管线中间有泵，泵把管网切成两段，靠抽油机那段有抽油机、靠产线那段有炼油厂
    pumps = [e for _, e in g.built if e["n"] == "pump"]
    assert pumps, "长管线没有放泵"
    assert len(crude) == len(pumps) + 1, crude
    assert any(n["machines"].get("oil-refinery") == 1 for n in crude)
    assert any(n["machines"].get("pumpjack", 0) >= 1 for n in crude)
    # 抽油机通电：抽油机、管线杆子、产线杆子连成一张电网
    lay = Layout(entities=c.fluids._world())
    pw = check_power(lay, D)
    pj = {e.tile for e in lay.entities if e.name in ("pumpjack", "pump")}
    assert not pj & set(pw.unpowered)
    assert c._need_bus().validate().ok


def test_execute_chemical_science_shares_crude_and_pumps_water(tmp_path: Path) -> None:
    """蓝瓶：一个炼油块供塑料和硫磺两处石油气（两条分接支线），水只开一台抽水机（炼油块和硫磺共用）。"""
    c, g = _make_fluid(tmp_path)
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("chemical-science-pack", 0.1, reuse=False)
    res = c.execute_plan(brief["id"], build_mode="instant", max_steps=40)
    assert not res["left"], [r for r in res["results"] if not r.get("ok", True)]
    recs = [r for r in c.supplier.recs.values() if r.fluid]
    by = lambda f: [r for r in recs if r.fluid.fluid == f]  # noqa: E731
    crude, water, gas = by("crude-oil"), by("water"), by("petroleum-gas")
    assert len(crude) == 1 and crude[0].fluid.root == crude[0].id
    wroots = [r for r in water if r.fluid.root == r.id]
    assert len(wroots) == 1 and len(water) == 2       # 第二个水口接在第一条水管上，不另放抽水机
    groot = next(r for r in gas if r.fluid.root == r.id)
    tees = [r for r in gas if r is not groot]
    assert groot.id.startswith("prod:") and len(tees) == 2 and all(t.fluid.root == groot.id for t in tees)
    assert groot.fluid.load == pytest.approx(sum(t.fluid.load for t in tees))
    assert groot.fluid.cap + 1e-6 >= groot.fluid.load
    nets = _world_ok(c, g)
    cn, wn, gn = _net(nets, "crude-oil"), _net(nets, "water"), _net(nets, "petroleum-gas")
    assert sum(n["machines"].get("oil-refinery", 0) for n in cn) == 1, cn
    assert any(n["machines"].get("offshore-pump") == 1 for n in wn), wn
    assert sum(n["machines"].get("oil-refinery", 0) for n in gn) == 1, gn
    # 石油气网里：轻油裂解出口 + 塑料 + 硫磺
    assert sum(n["machines"].get("chemical-plant", 0) for n in gn) >= 3, gn
    pump = next(e for _, e in g.built if e["n"] == "offshore-pump")
    assert float(pump["y"]) > 0, "抽水机放到了总线北边"
    assert c._need_bus().validate().ok


def test_fluid_product_plan_supported_and_unknown_errors(tmp_path: Path) -> None:
    c, _ = _make_fluid(tmp_path)
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("petroleum-gas", 1.0)
    assert any(s["kind"] == "fluid_tank" for s in brief["steps"])
    with pytest.raises(CommandError):
        c.plan_production("steam", 1.0)


def test_tee_respects_segment_extent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """分接支管不能把被接的那段管网撑过上限：先建塑料，把上限压到炼油厂那段 + 12，再拉一条小塑料线。

    支管原样接上（20 格，不到 60 不插泵）会把那段从 70 撑到 91 格；有核对时泵挪到紧挨接口处，那段不超限。"""
    import server.geometry.templates.fluids as fluids
    c, g = _make_fluid(tmp_path)
    c.detached_kinds = set()          # 分接核对的场景按炼油块在总线槽位上的几何搭
    c.init_main_bus(0, 0, [])
    a = c.plan_production("plastic-bar", 0.5, reuse=False)
    assert not c.execute_plan(a["id"], build_mode="instant")["left"]
    nets = _net(_world_ok(c, g), "crude-oil")
    top = next(n["extent"] for n in nets if n["machines"].get("oil-refinery")) + 12
    monkeypatch.setattr(fluids, "EXTENT_MAX", top)

    def long_nets() -> set[Any]:
        world = [e for e in c.fluids._world() if e.name in FLUID_ENTITIES]
        return {i.at for i in check_fluids(world, D).issues if i.kind == "fluid_extent"}
    before = long_nets()                        # 抽油机那段本来就比 top 长，不算
    b = c.plan_production("plastic-bar", 0.1, reuse=False)
    res = c.execute_plan(b["id"], build_mode="instant")
    assert not res["left"], [r for r in res["results"] if not r.get("ok", True)]
    assert long_nets() == before
    tee = next(r for r in c.supplier.recs.values() if r.fluid and r.id.startswith(b["id"]))
    assert tee.fluid.root != tee.id and any(e.name == "pump" for e in tee.entities)


def test_water_pump_sites_follow_three_tile_rule(tmp_path: Path) -> None:
    """湖边伸出一条一格宽的水沟、离口最近：沟两侧的抽水机正前方只有一格水，游戏不让放（2.1.24），不能当候选。"""
    from server.execution.runtime import FactoryRuntime as Commander
    c, g = _make_fluid(tmp_path)
    g.lakes.append((-116, 80, -115, 100))          # 南湖往南伸出的一格宽水沟
    target = (-100, 100)
    sites = c.fluids.pump_sites(target)
    assert sites
    for pump, _ in sites:
        gr = c.scan_grid(pump.x - 3, pump.y - 3, pump.x + 4, pump.y + 4)
        assert Commander._pump_ok(gr, pump.tile, pump.d), pump


def test_pipe_router_start_ducks_out_when_boxed_in() -> None:
    """口外第一格两边是模块保留圈、正前方第二格被电线杆占了：起点直接放地下管道入口（地上一侧朝口）钻出去；
    没有出口方向时照旧报找不到路线；起点四周走得通时结果和不给方向一样。"""
    port = make(D, PIPE, 0, 4, role=fluid_role("sulfuric-acid"))
    blocked = {(0, 4), (-1, 5), (1, 5), (0, 6)}
    r = PipeRouter(D, "sulfuric-acid", (-20, 0, 20, 30), blocked, set(), [], {})
    with pytest.raises(Exception, match="找不到路线"):
        r.route((0, 5), {(0, 25)})
    path = r.route((0, 5), {(0, 25)}, start_d=S)
    assert path[0].name == PTG and path[0].tile == (0, 5) and path[0].d == N
    assert sum(1 for e in path if e.tile == (0, 5)) == 1
    assert not {e.tile for e in path} & blocked - {(0, 4)}
    assert check_fluids([port] + path, D, fed=False).ok
    dense = densify(path)
    assert all(abs(a.x - b.x) + abs(a.y - b.y) == 1 for a, b in zip(dense, dense[1:]))
    # 最远的落点 (0, 15) 往前一格被堵、两边也走不了：换近一点的落点
    dead = blocked | {(0, 16), (-1, 15), (1, 15), (-1, 14), (1, 14), (0, 14)}
    path = PipeRouter(D, "sulfuric-acid", (-20, 0, 20, 30), dead, set(), [], {}).route((0, 5), {(0, 25)}, start_d=S)
    assert path[0].tile == (0, 5) and path[1].name == PTG and path[1].tile[1] < 14
    assert check_fluids([port] + path, D, fed=False).ok
    free = PipeRouter(D, "sulfuric-acid", (-20, 0, 20, 30), {(0, 4)}, set(), [], {})
    assert [(e.name, e.tile, e.d) for e in free.route((0, 5), {(0, 25)}, start_d=S)] == \
        [(e.name, e.tile, e.d) for e in free.route((0, 5), {(0, 25)})]


def test_supply_keeps_off_fluid_port_fronts(tmp_path: Path) -> None:
    """模块流体口外两格：采矿场、送料带、电线杆选址时算禁区；流体寻路不算（它自己从口出来）。"""
    c, _ = _make_fluid(tmp_path)
    c.detached_kinds = set()
    c.init_main_bus(0, 0, [])
    plan = make_plan(_ctx(), "plastic-bar", 0.5)
    chem = next(s for s in plan.steps if s.kind == "chem")
    from server.planning import module_layout
    c.bm.add_module(module_layout("chem", chem.params, D), "m1", "chem")
    c._save()
    m = c.bm.state.modules[-1]
    fluid_ports = [p for p in m.ports if p.name in m.external and p.items and D.is_fluid(p.items[0])]
    assert fluid_ports
    res = c.supplier.port_reserve()
    box = (-300, -300, 300, 300)
    for p in fluid_ports:
        o = p.outside()
        two = {o, (2 * o[0] - p.x, 2 * o[1] - p.y)}
        assert two <= res
        assert two <= c.supplier._forbidden(box)
        assert not two & c.supplier._forbidden(box, ports=False)


@pytest.mark.parametrize("gap", [1, 2])
def test_pumps_between_underground_pairs_with_pipes(gap: int) -> None:
    """地下管道对之间隔一两节普通管道（挤的地方寻路常这样走）：泵放在这几格上，两头仍接上、流体检查通过。"""
    role = fluid_role("petroleum-gas")
    path = [make(D, PIPE, 0, 0, role=role)]
    x = 1
    while x < 120:
        path += [make(D, PTG, x, 0, W, role=role), make(D, PTG, x + 9, 0, E, role=role)]
        path += [make(D, PIPE, x + 10 + j, 0, role=role) for j in range(gap)]
        x += 10 + gap
    path.append(make(D, PIPE, x, 0, role=role))
    r = PipeRouter(D, "petroleum-gas", (-5, -5, x + 5, 5), set(), set(), [], {})
    assert check_fluids(path, D, fed=False).ok
    out = r.with_pumps(path, 60, 200)
    pumps = [e for e in out if e.name == "pump"]
    assert pumps and all(p.d == W for p in pumps)
    rep = check_fluids(out, D, fed=False)
    assert rep.ok, rep.issues
    assert len(rep.networks) == len(pumps) + 1
    assert x - max(t[0] for t in pumps[-1].tiles()) <= 60 + 2
    tiles = [t for e in out for t in e.tiles()]
    assert len(tiles) == len(set(tiles))


def test_wells_skip_keepout_and_generate_chunks(tmp_path: Path) -> None:
    """近处唯一的油田落在总线往东延伸的禁区里：这些井不要；一口能用的都没有时先让游戏生成一圈区块，
    远处那片油田（原来区块没生成、扫不到）生成后再找到。"""
    c, g = _make_fluid(tmp_path)
    c.init_main_bus(0, 0, [])
    kx0, ky0, kx1, ky1 = c.supplier.keepout()[0]
    inside = [(kx0 + 20, ky0 + 5, 9e5), (kx0 + 26, ky0 + 8, 9e5)]
    far = [(kx0 + 20, ky1 + 30, 8e5), (kx0 + 25, ky1 + 33, 8e5)]
    g.wells = list(inside)
    gen: list[dict[str, Any]] = []
    orig = g.call

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "generate_chunks":
            gen.append(args or {})
            g.wells = inside + far
            return {"missing": 40, "chunks": (args or {}).get("chunks")}
        return orig(cmd, args)
    g.call = call  # type: ignore[method-assign]
    ws = c.fluids.wells((0, ky1 + 10))
    assert gen and {(w["x"], w["y"]) for w in ws} == {(x, y) for x, y, _ in far}
    # 已经有能用的井就不再生成区块
    gen.clear()
    assert c.fluids.wells((0, ky1 + 10)) and not gen


def test_pump_sites_generate_chunks_when_only_far_side_water(tmp_path: Path) -> None:
    """256 格内只有总线另一边的湖（这边的区块还没生成）：先让游戏生成一圈区块，这边的湖出来后照常选泵位；
    生成后还是没有就报“水都在总线另一边”。"""
    c, g = _make_fluid(tmp_path)
    c.init_main_bus(0, 0, [])
    south = (-140, 40, -110, 80)
    g.lakes = [(20, -60, 60, -30)]
    gen: list[dict[str, Any]] = []
    orig = g.call

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "generate_chunks":
            gen.append(args or {})
            if south not in g.lakes:
                g.lakes.append(south)
            return {"missing": 40, "chunks": (args or {}).get("chunks")}
        return orig(cmd, args)
    g.call = call  # type: ignore[method-assign]
    sites = c.fluids.pump_sites((-100, 100))
    assert gen and sites
    assert all(p.y >= 30 for p, _ in sites)
    # 没有可生成的区块、这边也没水：在固定边界领地下退回对侧岸线走外缘绕行；彻底无湖时报错
    g.lakes = [(20, -60, 60, -30)]
    g.call = lambda cmd, args=None: {"missing": 0} if cmd == "generate_chunks" else orig(cmd, args)  # type: ignore[method-assign]
    sites_far = c.fluids.pump_sites((-100, 100))
    assert sites_far and all(p.y < 0 for p, _ in sites_far)
    g.lakes = []
    g.call = lambda cmd, args=None: {"shores": []} if cmd == "scan_water" else ({"missing": 0} if cmd == "generate_chunks" else orig(cmd, args))  # type: ignore[method-assign]
    from server.logistics.mining import SupplyError
    with pytest.raises(SupplyError, match="岸线"):
        c.fluids.pump_sites((-100, 100))


def test_route_budget_grows_with_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """管道寻路每放大一档外框，展开上限也跟着放大（绕总线西端四五百格的原油线 40 万步不够）。"""
    from server.geometry.routers import pipe_router
    from server.logistics.fluid import ROUTE_BUDGET
    from server.logistics.mining import SupplyError
    c, _ = _make_fluid(tmp_path)
    seen: list[int] = []

    def fail(self, start, goals, max_expand=400000, start_d=None):  # noqa: ANN001, ANN202
        seen.append(max_expand)
        raise pipe_router.PipeRouteError("测试：找不到")
    monkeypatch.setattr(pipe_router.PipeRouter, "route", fail)
    with pytest.raises(SupplyError):
        c.fluids._route("water", (0, 200), {(40, 240)}, [], [], set())
    assert seen == list(ROUTE_BUDGET) and seen[-1] >= 2_000_000


def test_pump_sites_prefer_safe_far_shore_over_infested_near_shore(tmp_path: Path) -> None:
    """南侧（同侧）水源挨着虫巢、北侧（跨总线）水源安全：safe_far 必须排在 unsafe_near 前面，避免把抽水机建进虫巢。"""
    from server.geometry.templates.smelting import SmeltingSpec, build_smelting
    c, g = _make_fluid(tmp_path)
    c.s.nest_clear = 128
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate"])
    # 建两个标准冶炼模块留出总线穿越缝隙，确保 cross_candidates() 非空
    s1 = build_smelting(SmeltingSpec(product="iron-plate", furnaces=2, belt="express-transport-belt"), D)
    s2 = build_smelting(SmeltingSpec(product="copper-plate", furnaces=2, belt="express-transport-belt"), D)
    assert c.place_module(s1, "m1", "smelting", "instant").ok
    assert c.place_module(s2, "m2", "smelting", "instant").ok
    assert c.bm.cross_candidates(), "需要总线槽位缝隙用于跨总线取水"

    # 同侧（南侧 y=140..170）湖紧挨着虫巢 (0, 165)，对侧（北侧 y=-70..-40）湖远离虫巢（>200 格）
    g.lakes = [(-20, 140, 20, 170), (-20, -70, 20, -40)]
    orig = g.call

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "enemy_bases":
            return {"points": [[0, 165], [5, 168]]}
        return orig(cmd, args)
    g.call = call  # type: ignore[method-assign]

    sites = c.fluids.pump_sites((0, 90))
    assert sites
    # 第一候选必须在安全对侧（北侧 y < 0），而不是虫巢旁边的南侧（y > 100）
    first_pump, _ = sites[0]
    assert first_pump.y < 0, f"应优先对侧安全岸线，却选了 {first_pump}"


def test_pick_pumpjacks_prefer_safe_wells_over_infested_wells(tmp_path: Path) -> None:
    """近处油井挨着虫巢、稍远油井远离虫巢（>= nest_clear）：pick_pumpjacks 必须优先选安全油井。"""
    c, g = _make_fluid(tmp_path)
    c.s.nest_clear = 128
    c.init_main_bus(0, 0, [])
    # 近处油井 (20, 120) 紧挨虫巢 (25, 125)；安全油井 (220, 120) 距虫巢 195 格 >= 128
    g.wells = [(20, 120, 9e5), (26, 122, 9e5), (220, 120, 9e5), (226, 122, 9e5)]
    orig = g.call

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "enemy_bases":
            return {"points": [[25, 125]]}
        return orig(cmd, args)
    g.call = call  # type: ignore[method-assign]

    chosen, total = c.fluids.pick_pumpjacks((0, 100), need=10.0, avoid=set())
    assert chosen and total >= 10.0
    assert all(pj.x >= 200 for pj, _, _ in chosen), f"应选安全油井，却选了 {[pj.tile for pj, _, _ in chosen]}"

