"""Stage 1 单元测试：穿越口北扩 3 组保护、西侧服务列、老存档短 stub 自动北移、采矿/流体死锁与超距自动切铁路兜底。"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from server.geometry.bus_layout import BusManager, _key
from server.execution.runtime import FactoryRuntime as Commander
from server.core.config import Settings
from server.planning import Plan, PlanStep
from server.logistics.mining import SupplyError, SupplyRec
from server.rules.tech import TechState
from server.geometry.templates.base import (
    BELTS,
    UNDERGROUNDS,
    E,
    Layout,
    N,
    S,
    W,
    check_power,
    make as mk,
    underground_pairs,
)
from server.geometry.templates.bus_tap import CROSS_STUB_GROUPS, GROUP, GROUP_PITCH
from server.geometry.templates.smelting import SmeltingSpec, build_smelting
from tests.test_commander import D, FakeGame, make


def test_cross_stub_default_three_groups_supports_twelve_new_lanes(tmp_path: Path) -> None:
    """BusState.cross_stub_groups 默认 3 组（18 格 = 12 条车道净空），连续新增 12 条新车道零缺口、零碰撞、单电网。"""
    c, g = make(tmp_path)
    g.water_y = -2000
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate"])
    assert c.bm.state.cross_stub_groups == CROSS_STUB_GROUPS == 3

    s1 = build_smelting(SmeltingSpec(product="iron-plate", furnaces=2, belt="transport-belt"), D)
    s2 = build_smelting(SmeltingSpec(product="copper-plate", furnaces=2, belt="transport-belt"), D)
    assert c.place_module(s1, "m1", "smelting", "instant").ok
    assert c.place_module(s2, "m2", "smelting", "instant").ok

    bm = c._need_bus()
    col = bm.cross_candidates()[0]
    rec = bm.plan_crossing(col, "c-three-groups")
    assert rec is not None
    stub_belts = [e for e in rec.entities if e.name in BELTS]
    assert len(stub_belts) == 3 * GROUP_PITCH == 18
    bm.commit_crossing(rec)

    # 先填满当前组（第 1 组 4 条车道），再追加整整 3 组（12 条新车道）
    for k in range(14):
        bm.add_lane(f"future-item-{k}", 1.0)
    assert len(bm.state.lanes) == 16  # 4 组（组 0 原有 + 组 1/2/3 新增共 12 条）
    assert bm.crossing_stub_shortfalls() == []
    assert bm.validate().ok
    lay = bm.full_layout()
    assert not lay.collisions()
    assert not underground_pairs(lay, D)[1]
    assert check_power(lay, D).ok

    # 再尝试跨进第 4 组（extra_lanes=1 -> 第 17 条车道）时精准报缺口
    sfs = bm.crossing_stub_shortfalls(extra_lanes=1)
    assert len(sfs) == 1 and sfs[0]["col"] == col
    assert sfs[0]["cur_stub"] == 18 and sfs[0]["need_stub"] == 24


def test_west_side_service_column_candidates_on_single_module_bus(tmp_path: Path) -> None:
    """仅有 1 个产线模块时，cross_candidates() 包含总线西侧服务列（x0+1..m1.x-1），可开穿越口并支持北侧采矿穿越。"""
    c, g = make(tmp_path)
    g.water_y = -2000
    c.init_main_bus(0, 0, ["iron-plate"])
    s1 = build_smelting(SmeltingSpec(product="copper-plate", furnaces=2, belt="transport-belt"), D)
    assert c.place_module(s1, "m1", "smelting", "instant").ok

    bm = c._need_bus()
    assert len(bm.state.modules) == 1
    m1 = bm.state.modules[0]
    cands = bm.cross_candidates()
    assert cands, "单模块总线应提供西侧服务列候选"
    assert all(bm.state.x0 + 1 <= col < m1.x for col in cands), cands

    # 离线试排穿越口 0 碰撞且单电网
    rec = next((r for col in cands if (r := bm.plan_crossing(col, "west-test")) is not None), None)
    assert rec is not None
    st = bm.state.model_copy(deep=True)
    st.crossings.append(rec)
    assert bm.validate(st).ok

    # 实机采矿从北侧沿固定边界领地外缘走廊绕行送到南侧（L6 绝不向总线内部打孔）
    north = bm.state.geom.north_edge(len(bm.state.lanes))
    g.ores["iron-ore"] = (-15, north - 75, 25, north - 45)
    g.extra_ores = []
    res = c.build_mining(["iron-ore"], 0.5, rec.col, bm.state.geom.slot_y + 3, "S", build_mode="instant")
    assert res["ok"], res
    assert "cross" not in res["mines"][0]
    assert bm.state.crossings == []
    assert bm.validate().ok
    snap = c.store.snapshot("nauvis")
    assert any(cor.kind == "belt_trunk" for cor in snap.spatial.corridors.values())


def test_legacy_short_crossing_relocates_north_leg_safely_before_new_lane_group(tmp_path: Path) -> None:
    """老存档短 stub（6 格，仅容 1 组新车道）带横向拐弯的 AI 北侧送料腿：
    - 进入第 2 组新车道前，crossing_stub_shortfalls() 精准检出；
    - place_module() 自动触发 _extend_crossing_north()，安全北移 AI 北侧送料腿并加长穿越口；
    - 随后新车道组顺利落位，总线 + 送料带 0 碰撞且游戏世界 0 重叠；
    - 若北侧紧邻玩家建筑('H')阻挡北移，则零破坏回滚并给出 create_bus 引导。"""
    c, g = make(tmp_path)
    g.water_y = -2000
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate", "steel-plate", "stone-brick"])
    s1 = build_smelting(SmeltingSpec(product="iron-plate", furnaces=2, belt="transport-belt"), D)
    s2 = build_smelting(SmeltingSpec(product="copper-plate", furnaces=2, belt="transport-belt"), D)
    assert c.place_module(s1, "m1", "smelting", "instant").ok
    assert c.place_module(s2, "m2", "smelting", "instant").ok

    bm = c._need_bus()
    col = bm.cross_candidates()[0]
    # 模拟老存档：stub=6（仅 1 组余量），cr.groups=1，top=(col, -12)
    short_cr = bm.plan_crossing(col, "legacy:iron-ore", stub=GROUP_PITCH)
    assert short_cr is not None and short_cr.top == (col, -12)
    bm.commit_crossing(short_cr)

    # 构造一条 AI 自己的北侧送料腿：从 (col+10, -35) 南下到 y=-12 再西折进 old_cr.top=(col, -12)
    north_leg = (
        [mk(D, "transport-belt", col + 10, y, S, role="route") for y in range(-35, -12)]
        + [mk(D, "transport-belt", x, -12, W, role="route") for x in range(col + 10, col, -1)]
        + [mk(D, "transport-belt", col, -12, S, role="route")]
    )
    leg_ents = list(north_leg) + list(short_cr.entities)
    sub = g.call("build", {"entities": c._specs(leg_ents), "mode": "instant", "label": "supply:legacy", "atomic": True})
    assert sub["accepted"]
    c.supplier.recs["legacy"] = SupplyRec(
        id="legacy", items=["iron-ore"], target=(col, 10), d=S, entities=leg_ents,
    )
    c.supplier.save()

    # 再加满第 1 组（共 8 条车道）：短 stub=6 刚好够第 1 组，尚未产生缺口
    for k in range(4):
        bm.add_lane(f"grp1-{k}", 1.0)
    assert len(bm.state.lanes) == 8
    assert bm.crossing_stub_shortfalls() == []
    assert len(bm.crossing_stub_shortfalls(extra_lanes=1)) == 1

    # 放入新模块强制开出第 9 条车道（进入组 2，行 y=-13）：place_module 自动先触发 _extend_crossing_north()
    s3 = build_smelting(SmeltingSpec(product="stone-brick", furnaces=2, belt="transport-belt"), D)
    s3.info["lane_key"] = "force-new:stone-brick"
    res = c.place_module(s3, "m3-grp2", "smelting", "instant")
    assert res.ok, res.reason

    bm = c._need_bus()
    assert len(bm.state.lanes) == 9
    updated_cr = next(cr for cr in bm.state.crossings if cr.col == col)
    assert updated_cr.top[1] <= -24, f"穿越口北端未充分北移：{updated_cr.top}"
    assert bm.crossing_stub_shortfalls() == []
    assert bm.validate().ok

    # 原先在 y=-12 挡住组 2 车道的横向旧送料带已被安全北移清除，组合布局零碰撞
    rec = c.supplier.recs["legacy"]
    cr_keys = {_key(e) for e in updated_cr.entities}
    other_leg = [e for e in rec.entities if _key(e) not in cr_keys]
    assert not any(-23 <= e.y <= -12 and e.x != col for e in other_leg), "旧横带仍留在扩张车道带内"
    combined = Layout(entities=bm.full_layout().entities + other_leg)
    assert not combined.collisions(), combined.collisions()[:5]
    # 游戏内已建实体占地也完全无重叠
    all_fp = [t for _, e in g.built for t in g.footprint(e)]
    assert len(all_fp) == len(set(all_fp))

    # 负向安全验证：若玩家建筑('H')正卡在穿越口北端，_extend_crossing_north 绝不破坏且提示 create_bus
    c2, g2 = make(tmp_path / "blocked_north")
    g2.water_y = -2000
    c2.init_main_bus(0, 0, ["iron-plate", "copper-plate", "steel-plate", "stone-brick"])
    assert c2.place_module(s1, "m1", "smelting", "instant").ok
    assert c2.place_module(s2, "m2", "smelting", "instant").ok
    bm2 = c2._need_bus()
    col2 = bm2.cross_candidates()[0]
    cr2 = bm2.plan_crossing(col2, "legacy2:iron-ore", stub=GROUP_PITCH)
    assert cr2 is not None
    bm2.commit_crossing(cr2)
    for k in range(4):
        bm2.add_lane(f"grp1-{k}", 1.0)
    # 玩家建筑放在穿越口正北 (col2, -14)
    orig_call = g2.call

    def _with_human(cmd: str, args: dict[str, Any] | None = None) -> Any:
        res_c = orig_call(cmd, args)
        if cmd == "scan_area":
            (x0, y0), (x1, y1) = (args or {})["area"]
            rows = [list(r) for r in res_c["rows"]]
            if x0 <= col2 < x1 and y0 <= -14 < y1:
                rows[-14 - y0][col2 - x0] = "H"
            res_c["rows"] = ["".join(r) for r in rows]
        return res_c

    g2.call = _with_human  # type: ignore[method-assign]
    res_blk = c2.place_module(s3, "m3-blocked", "smelting", "instant")
    assert not res_blk.ok
    assert "create_bus" in res_blk.reason, res_blk.reason
    assert not any(cmd == "deconstruct_ai" for cmd, _ in g2.calls)


def _install_rail_hooks(g: FakeGame, *, wells: list[tuple[int, int, float]] | None = None) -> list[dict[str, Any]]:
    trains_db: list[dict[str, Any]] = []
    orig = g.call
    wells = list(wells or [])

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "scan_resources":
            out = orig(cmd, args)
            names = args.get("names")
            c_pt = args["center"]
            if wells and (not names or "crude-oil" in names):
                xs = [w[0] for w in wells]
                ys = [w[1] for w in wells]
                cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
                out["clusters"].append({
                    "resource": "crude-oil",
                    "center": {"x": cx, "y": cy},
                    "amount": sum(w[2] for w in wells),
                    "tiles": len(wells),
                    "box": [min(xs) - 2, min(ys) - 2, max(xs) + 3, max(ys) + 3],
                    "dist": math.dist((cx, cy), (c_pt["x"], c_pt["y"])),
                })
            rad = float(args.get("radius") or 512)
            out["clusters"] = [cl for cl in out.get("clusters", []) if float(cl.get("dist", 0)) <= rad]
            out["clusters"].sort(key=lambda r: r["dist"])
            return out
        if cmd == "resource_entities" and args.get("name") == "crude-oil":
            (x0, y0), (x1, y1) = args["area"]
            return {"entities": [
                {"name": "crude-oil", "x": x + 0.5, "y": y + 0.5, "amount": amt}
                for x, y, amt in wells if x0 <= x < x1 and y0 <= y < y1
            ]}
        if cmd == "setup_train":
            rec = {"id": len(trains_db) + 1, "pos": args["pos"], "records": args["records"], "auto": args.get("auto", True)}
            trains_db.append(rec)
            return {"ok": True, "train_id": rec["id"], "carriages": 4, "cargo_wagons": 2,
                    "fueled": 100, "manual_mode": False, "state": "on_the_path", "has_path": True}
        if cmd == "trains_status":
            return {"trains": trains_db, "stops": []}
        return orig(cmd, args)

    g.call = call  # type: ignore[method-assign]
    return trains_db


def test_exec_mining_escalates_to_rail_on_deadlock_and_distance_and_respects_flag(tmp_path: Path) -> None:
    """_exec_mining 自动升级 RailSupplier：
    1) 近处矿发生传送带寻路死锁（SupplyError）且 rail_fallback=True + railway 已解锁 -> 自动切火车；
    2) 矿距超过 settings.rail_escalation_dist -> 主动升级火车；
    3) rail_fallback=False 或未研究 railway -> 绝不调用 RailSupplier，直接返回失败。"""
    # Case 1: 传送带死锁（非 "512 格内找不到"）自动兜底到 RailSupplier
    c, g = make(tmp_path / "deadlock")
    g.water_y = -2000
    g.ores = {"iron-ore": (260, 180, 310, 230)}
    _install_rail_hooks(g)
    c.init_main_bus(0, 0, [])
    assert c.build_smelting_line("iron-ore", 0.5)["ok"]

    called_rail: list[tuple[Any, ...]] = []
    orig_belt = c.supplier.supply

    def _deadlock_belt(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise SupplyError("送料带 (260,180) → (10,20) 找不到路线：密集工厂围死")

    def _stub_rail(*args: Any, **kwargs: Any) -> dict[str, Any]:
        called_rail.append(args)
        return {"ok": True, "id": args[0], "transport": "rail", "load_station": "L1", "unload_station": "U1", "rail_length": 280}

    c.supplier.supply = _deadlock_belt  # type: ignore[method-assign]
    c.rail.supply = _stub_rail  # type: ignore[method-assign]

    p_step = PlanStep(id="m1", kind="raw_lane", title="raw", item="iron-ore",
                      params={"_ports": [{"port": "in", "items": ["iron-ore"], "at": [10, 24], "d": N, "rate": 5.0}],
                              "_anchors": [[4, 3]]})
    m_step = PlanStep(id="mine1", kind="mining", title="mine", params={"for": "m1", "ports": ["in"]})
    plan = Plan(id="p1", product="iron-ore", rate=5.0, tiers={}, steps=[p_step, m_step])

    out = c._exec_mining(m_step, plan, "instant")
    assert out["ok"] is True and len(called_rail) == 1
    assert out["supply"][0]["transport"] == "rail"
    assert out["supply"][0]["escalated_to_rail"] is True

    # Case 2: 距离超过 settings.rail_escalation_dist（设为 200，矿在 ~305 格）主动直切火车，根本不调用传送带
    belt_calls = 0

    def _count_belt(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal belt_calls
        belt_calls += 1
        return orig_belt(*args, **kwargs)

    c.supplier.supply = _count_belt  # type: ignore[method-assign]
    c.s.rail_escalation_dist = 200
    called_rail.clear()
    m_step2 = PlanStep(id="mine2", kind="mining", title="mine", params={"for": "m1", "ports": ["in"]})
    plan2 = Plan(id="p2", product="iron-ore", rate=5.0, tiers={}, steps=[p_step, m_step2])
    out2 = c._exec_mining(m_step2, plan2, "instant")
    assert out2["ok"] is True and len(called_rail) == 1 and belt_calls == 0
    assert out2["supply"][0]["escalated_to_rail"] is True

    # Case 3: rail_fallback=False 时绝不切火车
    c.s.rail_fallback = False
    c.supplier.supply = _deadlock_belt  # type: ignore[method-assign]
    called_rail.clear()
    m_step3 = PlanStep(id="mine3", kind="mining", title="mine", params={"for": "m1", "ports": ["in"]})
    plan3 = Plan(id="p3", product="iron-ore", rate=5.0, tiers={}, steps=[p_step, m_step3])
    out3 = c._exec_mining(m_step3, plan3, "instant")
    assert out3["ok"] is False and len(called_rail) == 0

    # Case 4: 未解锁 railway 科技时即使 rail_fallback=True 也绝不切火车
    c.s.rail_fallback = True
    c.tech = TechState(techs={}, enabled=set(D.recipes), offline=False)
    m_step4 = PlanStep(id="mine4", kind="mining", title="mine", params={"for": "m1", "ports": ["in"]})
    plan4 = Plan(id="p4", product="iron-ore", rate=5.0, tiers={}, steps=[p_step, m_step4])
    out4 = c._exec_mining(m_step4, plan4, "instant")
    assert out4["ok"] is False and len(called_rail) == 0


def test_exec_mining_deadlock_real_rail_supplier_end_to_end(tmp_path: Path) -> None:
    """真·端到端：传送带在 360 格处矿区发生路由死锁（SupplyError），真实调用 RailSupplier 建成 1-2-1 铁路并跑车。"""
    c, g = make(tmp_path)
    g.water_y = -2000
    g.ores = {"stone": (340, 200, 390, 250), "iron-ore": (20, 120, 60, 160), "coal": (-80, 120, -40, 160)}
    trains_db = _install_rail_hooks(g)
    c.init_main_bus(0, 0, [])
    assert c.build_smelting_line("iron-ore", 0.5)["ok"]

    # 真实规划并执行：只让 stone 的总线主送料带 dead-lock，验证 _exec_mining 真实调用 RailSupplier 建站铺轨发车
    orig_supply = c.supplier.supply

    def _stone_bus_deadlock(sid: str, items: list[str], *args: Any, **kwargs: Any) -> dict[str, Any]:
        if items == ["stone"] and not sid.endswith(":mine"):
            raise SupplyError("送料带找不到路线：密集产线死锁")
        return orig_supply(sid, items, *args, **kwargs)

    c.supplier.supply = _stone_bus_deadlock  # type: ignore[method-assign]
    brief = c.plan_production("rail", 0.2, reuse=False, mine=True, measure=False)
    res = c.execute_plan(brief["id"], build_mode="instant", max_steps=30)
    assert not res["left"], [r for r in res["results"] if not r.get("ok", True)]
    assert len(trains_db) == 1
    assert any(r.item == "stone" for r in c.rail.recs.values())
    assert c.bm.validate().ok


def test_exec_fluid_escalates_to_rail_on_deadlock_and_distance(tmp_path: Path) -> None:
    """_exec_fluid 在管线死锁或超 rail_escalation_dist 且允许铁路兜底时自动升级液罐火车；关闭开关则不升级。"""
    c, g = make(tmp_path)
    g.water_y = -2000
    _install_rail_hooks(g, wells=[(350, 180, 300000.0)])
    c.init_main_bus(0, 0, [])

    p_step = PlanStep(id="ref1", kind="refinery", title="ref",
                      params={"_ports": [{"port": "oil_in", "items": ["crude-oil"], "at": [10, 30], "d": N, "rate": 20.0}],
                              "_anchors": [[4, 3]]})

    rail_calls: list[tuple[Any, ...]] = []

    def _stub_rail(*args: Any, **kwargs: Any) -> dict[str, Any]:
        rail_calls.append(args)
        return {"ok": True, "id": args[0], "transport": "rail", "is_fluid": True,
                "load_station": "FAI-crude-oil-装-1", "unload_station": "FAI-crude-oil-卸-1", "rail_length": 360}

    c.rail.supply = _stub_rail  # type: ignore[method-assign]

    # 1) 管线死锁 -> 自动切液罐火车
    def _deadlock_pipe(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise SupplyError("crude-oil 管线 (10,30) 找不到路线：密集工厂死锁")

    c.fluids.supply = _deadlock_pipe  # type: ignore[method-assign]
    f_step = PlanStep(id="fl1", kind="fluid", title="oil", params={"for": "ref1", "ports": ["oil_in"]})
    plan1 = Plan(id="pf1", product="petroleum-gas", rate=10.0, tiers={}, steps=[p_step, f_step])
    out1 = c._exec_fluid(f_step, plan1, "instant")
    assert out1["ok"] is True and len(rail_calls) == 1
    assert rail_calls[0][1] == "crude-oil"
    assert out1["supply"][0]["escalated_to_rail"] is True

    # 2) 超出 rail_escalation_dist (250 < ~372) -> 主动切液罐火车，不调管线
    pipe_called = 0

    def _count_pipe(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal pipe_called
        pipe_called += 1
        return {"ok": True}

    c.fluids.supply = _count_pipe  # type: ignore[method-assign]
    c.s.rail_escalation_dist = 250
    rail_calls.clear()
    f_step2 = PlanStep(id="fl2", kind="fluid", title="oil", params={"for": "ref1", "ports": ["oil_in"]})
    plan2 = Plan(id="pf2", product="petroleum-gas", rate=10.0, tiers={}, steps=[p_step, f_step2])
    out2 = c._exec_fluid(f_step2, plan2, "instant")
    assert out2["ok"] is True and len(rail_calls) == 1 and pipe_called == 0
    assert out2["supply"][0]["escalated_to_rail"] is True

    # 3) rail_fallback=False 时绝不切液罐火车
    c.s.rail_fallback = False
    c.fluids.supply = _deadlock_pipe  # type: ignore[method-assign]
    rail_calls.clear()
    f_step3 = PlanStep(id="fl3", kind="fluid", title="oil", params={"for": "ref1", "ports": ["oil_in"]})
    plan3 = Plan(id="pf3", product="petroleum-gas", rate=10.0, tiers={}, steps=[p_step, f_step3])
    out3 = c._exec_fluid(f_step3, plan3, "instant")
    assert out3["ok"] is False and len(rail_calls) == 0


def test_fluid_crossing_north_relocation_straddling_ptg_pump_and_branch(tmp_path: Path) -> None:
    """端到端流体穿越口北移回归：
    - 扩张带内含跨界地下管道对（-35..-26）、在线泵（-24..-23）、扩张带电线杆以及第二支抽油机汇入横管；
    - 北移后：0 重复实体、0 残留带内泵/管/杆、0 碰撞、双支路全部连通、check_fluids(fed=False) 100% 通过。"""
    from server.logistics.mining import FluidNet
    from server.geometry.templates.fluids import PIPE, PTG, PUMP, check_fluids, fluid_role

    c, g = make(tmp_path)
    g.water_y = -2000
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate", "steel-plate", "stone-brick"])
    s1 = build_smelting(SmeltingSpec(product="iron-plate", furnaces=2, belt="transport-belt"), D)
    s2 = build_smelting(SmeltingSpec(product="copper-plate", furnaces=2, belt="transport-belt"), D)
    assert c.place_module(s1, "m1", "smelting", "instant").ok
    assert c.place_module(s2, "m2", "smelting", "instant").ok

    bm = c._need_bus()
    col = bm.cross_candidates()[0]
    pcr = bm.plan_pipe_crossing(col, "pipe:oil_complex", "crude-oil", stub=GROUP_PITCH)
    assert pcr is not None
    bm.commit_crossing(pcr)
    role = fluid_role("crude-oil")
    # 支路 1：竖直主干含跨界 PTG(-35..-26) + 在线泵(-24..-23) + 直管(-22..-12)
    # 支路 2：东侧抽油机支管在扩张带 y=-16 横穿汇入主干 + 扩张带内电线杆
    north_pipes = (
        [
            mk(D, PIPE, col, -38, role=role),
            mk(D, PIPE, col, -37, role=role),
            mk(D, PIPE, col, -36, role=role),
            mk(D, PTG, col, -35, N, role=role),
            mk(D, PTG, col, -26, S, role=role),
            mk(D, PIPE, col, -25, role=role),
            mk(D, PUMP, col, -24, S, role=role),
        ]
        + [mk(D, PIPE, col, y, role=role) for y in range(-22, -11)]
        + [mk(D, PIPE, col + 10, y, role=role) for y in range(-38, -15)]
        + [mk(D, PIPE, x, -16, role=role) for x in range(col + 1, col + 10)]
        + [mk(D, "small-electric-pole", col + 3, -18, role="power"),
           mk(D, "small-electric-pole", col + 3, -36, role="power")]
    )
    sub = g.call("build", {"entities": c._specs(list(pcr.entities) + north_pipes), "mode": "instant",
                           "label": "fluid:oil_complex", "atomic": True})
    assert sub["accepted"]
    c.supplier.recs["oil_complex"] = SupplyRec(
        id="oil_complex", items=["crude-oil"], target=(col, 10), d=0,
        entities=north_pipes,  # 与真实 FluidSupplier.supply 一致：不含 crossing 实体
        fluid=FluidNet(fluid="crude-oil", cap=100.0, load=10.0, root="oil_complex"),
    )
    c.supplier.save()
    for k in range(4):
        bm.add_lane(f"g1-{k}", 1.0)

    ext = c._extend_crossing_north(col, 24, mode="instant")
    assert ext["ok"], ext
    world = c.fluids._world()
    assert len(world) == len({(e.name, e.x, e.y, e.d) for e in world}), "fluids._world() 存在重复穿越口实体"
    assert not Layout(entities=world).collisions()
    fl = check_fluids([e for e in world if e.name in (PIPE, PTG, PUMP)], D, fed=False)
    assert fl.ok, [i.detail for i in fl.issues]
    # 扩张带 [-29..-12] 内（除穿越口自身列外）不能残留旧管/泵/电杆
    rec_ents = c.supplier.recs["oil_complex"].entities
    assert not any(-29 <= ty <= -12 and tx != col for e in rec_ents for tx, ty in e.tiles())
    assert not any(e.name == PUMP and -29 <= e.y <= -12 for e in rec_ents)


def test_crossing_extend_during_large_plan_lane_reserve_and_west_service_untrimmed(tmp_path: Path) -> None:
    """回归：
    1) 执行大型计划（lane_reserve=16）期间触发穿越口北移，北端一次性越过 keepout()[2] 不被自身禁区挡死；
    2) trim_shared=False 且尚无模块时在西侧服务列开穿越口后继续新增 4 条车道，_end() 不报越界。"""
    # Case 1: large lane_reserve
    c, g = make(tmp_path / "reserve")
    g.water_y = -2000
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate", "steel-plate", "stone-brick"])
    s1 = build_smelting(SmeltingSpec(product="iron-plate", furnaces=2, belt="transport-belt"), D)
    s2 = build_smelting(SmeltingSpec(product="copper-plate", furnaces=2, belt="transport-belt"), D)
    assert c.place_module(s1, "m1", "smelting", "instant").ok
    assert c.place_module(s2, "m2", "smelting", "instant").ok
    bm = c._need_bus()
    col = bm.cross_candidates()[0]
    cr = bm.plan_crossing(col, "leg:iron-ore", stub=GROUP_PITCH)
    assert cr is not None
    bm.commit_crossing(cr)
    north_leg = (
        [mk(D, "transport-belt", col + 10, y, S, role="route") for y in range(-50, -12)]
        + [mk(D, "transport-belt", x, -12, W, role="route") for x in range(col + 10, col, -1)]
        + [mk(D, "transport-belt", col, -12, S, role="route")]
    )
    assert g.call("build", {"entities": c._specs(list(north_leg) + list(cr.entities)), "mode": "instant",
                            "label": "supply:leg", "atomic": True})["accepted"]
    c.supplier.recs["leg"] = SupplyRec(id="leg", items=["iron-ore"], target=(col, 10), d=S,
                                       entities=list(north_leg) + list(cr.entities))
    for k in range(4):
        bm.add_lane(f"g1-{k}", 1.0)
    c._running = Plan(id="big", product="big", rate=1.0, tiers={},
                      steps=[PlanStep(id=f"s{i}", kind="smelting", title="s", item="iron-plate") for i in range(16)])
    try:
        s3 = build_smelting(SmeltingSpec(product="stone-brick", furnaces=2, belt="transport-belt"), D)
        s3.info["lane_key"] = "force:stone-brick"
        res = c.place_module(s3, "m3", "smelting", "instant")
    finally:
        c._running = None
    assert res.ok, res.reason
    assert c.bm.state.crossings[0].top[1] <= -38

    # Case 2: west service column on untrimmed 0-module bus
    bm2 = BusManager.create(0, 0, ["iron-plate"], data=D, trim_shared=False)
    col2 = bm2.cross_candidates()[0]
    cr2 = bm2.plan_crossing(col2, "west0")
    assert cr2 is not None
    bm2.commit_crossing(cr2)
    for k in range(4):
        bm2.add_lane(f"lane-{k}", 1.0)
    assert bm2.validate().ok


def test_mixed_ore_coal_rail_fallback_no_orphan_merge_and_both_escalate(tmp_path: Path) -> None:
    """回归：
    1) 混合 ore+coal 口超距铁路失败时绝不残留孤立合流带；
    2) 混合 ore+coal 双腿传送带均死锁时，原矿与煤双腿均升级 RailSupplier 并完整汇总 BOM；
    3) _exec_fluid 管线死锁时真实调用 RailSupplier 端到端建成液罐火车。"""
    # Case 1: proactive rail fail -> zero orphan merge belt
    c1, g1 = make(tmp_path / "no_orphan")
    g1.water_y = -2000
    g1.ores = {"iron-ore": (260, 180, 310, 230), "coal": (30, 80, 70, 120)}
    _install_rail_hooks(g1)
    c1.init_main_bus(0, 0, [])
    c1.s.rail_escalation_dist = 200
    c1.rail.supply = lambda *a, **kw: (_ for _ in ()).throw(SupplyError("车站放不下"))  # type: ignore[method-assign]
    p_step = PlanStep(id="sm1", kind="smelting", title="sm", item="iron-plate",
                      params={"_ports": [{"port": "in", "items": ["iron-ore", "coal"], "at": [10, 24], "d": N, "rate": 5.0,
                                          "split": {"iron-ore": 4.5, "coal": 0.5}}], "_anchors": [[4, 3]]})
    m_step = PlanStep(id="mine1", kind="mining", title="mine", params={"for": "sm1", "ports": ["in"]})
    plan1 = Plan(id="pm1", product="iron-plate", rate=5.0, tiers={}, steps=[p_step, m_step])
    c1._exec_mining(m_step, plan1, "instant")
    assert not any(lb.startswith("merge:") for lb, _ in g1.built)

    # Case 2: BOTH ore and coal belts deadlocked -> BOTH escalate to RailSupplier
    c2, g2 = make(tmp_path / "both_deadlock")
    g2.water_y = -2000
    g2.ores = {"iron-ore": (260, 180, 310, 230), "coal": (260, 260, 310, 310)}
    _install_rail_hooks(g2)
    c2.init_main_bus(0, 0, [])
    rail_log: list[tuple[str, str]] = []

    def _deadlock(*a: Any, **kw: Any) -> dict[str, Any]:
        raise SupplyError("密集产线死锁")

    def _ok_rail(sid: str, item: str, *a: Any, **kw: Any) -> dict[str, Any]:
        rail_log.append((sid, item))
        return {"ok": True, "id": sid, "transport": "rail"}

    c2.supplier.supply = _deadlock  # type: ignore[method-assign]
    c2.rail.supply = _ok_rail  # type: ignore[method-assign]
    m_step2 = PlanStep(id="mine2", kind="mining", title="mine", params={"for": "sm1", "ports": ["in"]})
    plan2 = Plan(id="pm2", product="iron-plate", rate=5.0, tiers={}, steps=[p_step, m_step2])
    out2 = c2._exec_mining(m_step2, plan2, "instant")
    assert out2["ok"] is True
    assert rail_log == [("pm2:sm1:in", "iron-ore"), ("pm2:sm1:in:fuel", "coal")]

    # Case 3: Real end-to-end _exec_fluid deadlock -> real RailSupplier fluid train
    c3, g3 = make(tmp_path / "fluid_rail_e2e")
    g3.water_y = -2000
    trains_db = _install_rail_hooks(g3, wells=[(340, 200, 300000.0), (346, 200, 300000.0)])
    c3.init_main_bus(0, 0, [])
    assert c3.build_smelting_line("iron-ore", 0.5)["ok"]
    orig_fluid_supply = c3.fluids.supply

    def _oil_bus_deadlock(sid: str, fluid: str, *a: Any, **kw: Any) -> dict[str, Any]:
        if fluid == "crude-oil" and not sid.endswith(":mine"):
            raise SupplyError("原油管线被密集工厂围死")
        return orig_fluid_supply(sid, fluid, *a, **kw)

    c3.fluids.supply = _oil_bus_deadlock  # type: ignore[method-assign]
    ref_step = PlanStep(id="ref1", kind="refinery", title="ref",
                        params={"_ports": [{"port": "oil_in", "items": ["crude-oil"], "at": [10, 50], "d": N, "rate": 10.0}],
                                "_anchors": [[4, 3]]})
    fl_step = PlanStep(id="fl1", kind="fluid", title="oil", params={"for": "ref1", "ports": ["oil_in"]})
    plan3 = Plan(id="pf_e2e", product="petroleum-gas", rate=5.0, tiers={}, steps=[ref_step, fl_step])
    out3 = c3._exec_fluid(fl_step, plan3, "instant")
    assert out3["ok"] is True, out3
    assert out3["supply"][0]["escalated_to_rail"] is True
    assert len(trains_db) == 1
    assert any(r.item == "crude-oil" and r.is_fluid for r in c3.rail.recs.values())

