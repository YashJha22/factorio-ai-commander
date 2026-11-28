"""阶段 M3：流体管道跨总线穿越口（pipe_cross_entities / plan_pipe_crossing / FluidSupplier）与 ghost 多步大计划。"""

from __future__ import annotations

from pathlib import Path

from server.geometry.bus_layout import BusManager
from server.geometry.templates.base import check_power
from server.geometry.templates.bus_tap import pipe_cross_entities
from server.geometry.templates.fluids import FLUID_ENTITIES, PIPE, PTG, check_fluids
from server.geometry.templates.smelting import SmeltingSpec, build_smelting
from tests.test_commander import D, make
from tests.test_fluids import _make_fluid


def test_pipe_cross_entities_and_future_bus_lanes_validate() -> None:
    """管道穿越口用地下管道跳过每组 4 车道与走廊，北端普通管道在后续加新车道组时自动让地下带越过，零碰撞无串液。"""
    bm = BusManager.create(0, 0, ["iron-plate", "copper-plate"], belt="express-transport-belt", data=D)
    s1 = build_smelting(SmeltingSpec(product="iron-plate", furnaces=2, belt="express-transport-belt"), D)
    s2 = build_smelting(SmeltingSpec(product="copper-plate", furnaces=2, belt="express-transport-belt"), D)
    bm.add_module(s1, "m1", "smelting")
    bm.add_module(s2, "m2", "smelting")

    cands = bm.cross_candidates()
    assert cands
    col = cands[0]
    rec = bm.plan_pipe_crossing(col, "pipe:water:1", "water")
    assert rec is not None and rec.fluid == "water" and rec.col == col
    bm.commit_crossing(rec)
    rep = bm.validate()
    assert rep.ok, (rep.collisions, rep.issues, rep.power)

    # 异种流体不能紧贴着放到相邻列（col+1），但隔一列（col+2）可以并存且零串液
    assert bm.plan_pipe_crossing(col + 1, "pipe:oil:bad", "crude-oil") is None
    if col + 2 in bm.cross_candidates():
        rec2 = bm.plan_pipe_crossing(col + 2, "pipe:oil:ok", "crude-oil")
        assert rec2 is not None and rec2.fluid == "crude-oil"
        bm.commit_crossing(rec2)
        assert bm.validate().ok

    # 后续继续往总线加新物品车道（跨入第 2 组车道）：新建的车道在第 col 列自动开窗口跳过北端普通管道
    for it in ("steel-plate", "stone-brick", "electronic-circuit", "plastic-bar"):
        bm.add_lane(it, 15.0)
    rep2 = bm.validate()
    assert rep2.ok, (rep2.collisions, rep2.issues, rep2.power)
    lay = bm.full_layout()
    fl = check_fluids([e for e in lay.entities if e.name in FLUID_ENTITIES], D, fed=False)
    assert fl.ok, fl.issues


def test_fluid_supplier_crosses_bus_for_north_water(tmp_path: Path) -> None:
    """公理设计固定边界：只有总线北侧有水时，FluidSupplier 严禁向总线内部打穿越孔，
    改为沿固定边界领地外缘走廊绕行把水送到南侧消费口，并登记 CorridorLease 与 AssetLedger。"""
    c, g = _make_fluid(tmp_path)
    # 只有总线北侧有水池（y = -50..-24），南侧无水
    g.lakes = [(15, -50, 45, -24)]
    orig_call = g.call
    g.call = lambda cmd, args=None: {"missing": 0} if cmd == "generate_chunks" else orig_call(cmd, args)  # type: ignore[method-assign]
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate"])
    s1 = build_smelting(SmeltingSpec(product="iron-plate", furnaces=2, belt="express-transport-belt"), D)
    s2 = build_smelting(SmeltingSpec(product="copper-plate", furnaces=2, belt="express-transport-belt"), D)
    assert c.place_module(s1, "m1", "smelting", "instant").ok
    assert c.place_module(s2, "m2", "smelting", "instant").ok

    target = (20, 22)  # 南侧模块的水口
    anchors = [(e.x, e.y) for e in c.bm.state.poles]
    res = c.fluids.supply("test:north-water", "water", target, 100.0, anchors, "instant", "small-electric-pole")
    assert res["ok"], res
    assert "crossing" not in res, res
    assert c.bm.state.crossings == []
    assert c.bm.validate().ok
    # 全部流体实体整体检查无断连、无混流，且 WorldStore 登记 pipe_trunk 走廊与资产
    all_fl = [e for e in c.fluids._world() if e.name in FLUID_ENTITIES]
    fl = check_fluids(all_fl, D, fed=False)
    assert fl.ok, fl.issues
    assert any(e.name == "offshore-pump" and e.y < 0 for e in all_fl)
    snap = c.store.snapshot("nauvis")
    assert any(cor.kind == "pipe_trunk" for cor in snap.spatial.corridors.values())
    assert snap.assets.assets


def test_fluid_supplier_crosses_bus_for_north_crude_oil_with_poles(tmp_path: Path) -> None:
    """公理设计固定边界：原油井在固定边界总线领地北侧外缘（y=-46 < y0=-36）时，
    FluidSupplier 沿固定领地外缘走廊绕行输油并把北侧抽油机电线杆连成单张电网，绝不向总线内部打孔。"""
    c, g = _make_fluid(tmp_path)
    g.lakes = []
    g.wells = [(22, -46, 300000.0)]
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate"])
    s1 = build_smelting(SmeltingSpec(product="iron-plate", furnaces=2, belt="express-transport-belt"), D)
    s2 = build_smelting(SmeltingSpec(product="copper-plate", furnaces=2, belt="express-transport-belt"), D)
    assert c.place_module(s1, "m1", "smelting", "instant").ok
    assert c.place_module(s2, "m2", "smelting", "instant").ok

    target = (20, 22)
    anchors = [(e.x, e.y) for e in c.bm.state.poles]
    res = c.fluids.supply("test:north-oil", "crude-oil", target, 5.0, anchors, "instant", "small-electric-pole")
    assert res["ok"], res
    assert "crossing" not in res, res
    assert c.bm.state.crossings == []
    assert c.bm.validate().ok
    all_fl = [e for e in c.fluids._world() if e.name in FLUID_ENTITIES]
    assert check_fluids(all_fl, D, fed=False).ok
    # 抽油机与总线共用单张电网
    pw = check_power(c.bm.full_layout().model_copy(
        update={"entities": c.fluids._world()}), D)
    assert pw.ok and pw.components == 1, pw
    snap = c.store.snapshot("nauvis")
    assert any(cor.kind == "pipe_trunk" for cor in snap.spatial.corridors.values())


def test_ghost_mode_multistep_plan_waits_jobs_and_tracks_ghost_status(tmp_path: Path) -> None:
    """ghost 模式执行多步带插件/插件塔电炉计划：每步等虚影提交完毕防并发竞态，并可调用 ghost_status。"""
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("electronic-circuit", 1.0, reuse=False, mine=False, modules="prod", beacons=True)
    res = c.execute_plan(brief["id"], build_mode="ghost", max_steps=20)
    assert not res["left"], res
    assert c.bm.validate().ok
    # 所有 build 请求都是 ghost 模式，且每个已建步骤后都等待了 job_status
    build_modes = [a["mode"] for k, a in g.calls if k == "build"]
    assert build_modes and all(m == "ghost" for m in build_modes)
    assert any(k == "job_status" for k, _ in g.calls)
    # 调用 ghost_status 传 plan_id 正常带 jobs 过滤
    c.ghost_status(brief["id"])
    gs_calls = [a for k, a in g.calls if k == "ghost_status"]
    assert gs_calls and isinstance(gs_calls[-1].get("jobs"), list)
