"""Phases 3–6 新公理层专项测试：固定边界领地溢出、演进提案前置补电与限速同步、ExecutionEngine Barrier/Hook 与 14 工具分发。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.core.config import BuildMode, Settings
from server.core.utils import Box, CommandError
from server.execution import (
    DeferredHookDispatcher,
    FactoryRuntime,
    handoff_starter_to_world_store,
)
from server.interface import DEFAULT_REGISTRY
from server.operations.evolution import EvolutionService
from server.planning import BusDistrictCompiler
from server.rules.gamedata import bundled
from server.world import (
    AssetRecord,
    DeferredHook,
    ExecUnit,
    FlowContract,
    WorldStore,
    WorldTransaction,
)


class _StubBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.job_seq = 0
        self.job_states: dict[int, str] = {}
        self.hub_ready = False

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        payload = dict(args or {})
        self.calls.append((cmd, payload))
        if cmd == "ping":
            return {"ok": True, "human_margin": 2, "mod": "0.2.0"}
        if cmd == "build":
            self.job_seq += 1
            return {"accepted": True, "job": self.job_seq}
        if cmd == "job_status":
            jid = int(payload.get("id", 0))
            return {"id": jid, "state": self.job_states.get(jid, "done")}
        if cmd == "set_research":
            return {"ok": True, "tech": payload.get("tech")}
        if cmd == "platform_ghosts":
            return {"ready": self.hub_ready, "placed": 10 if self.hub_ready else 0}
        if cmd == "chat_reply":
            return {"ok": True, "message": payload.get("message")}
        if cmd == "get_state":
            return {"tick": 3600, "surface": "nauvis", "players": 1, "research": {}, "power": {}}
        if cmd == "read_map_tags":
            return {"zones": [], "no_ai": [], "taps": []}
        if cmd == "poll_events":
            return {"events": [], "remaining": 0}
        return {"ok": True}


def test_bus_district_fixed_boundary_and_auto_overflow(tmp_path: Path) -> None:
    store = WorldStore(tmp_path)
    compiler = BusDistrictCompiler(store, bundled())

    d1 = compiler.create_bus_district("nauvis", "main", 0, 0, initial_lanes=["iron-plate"])
    assert d1["district_id"] == "bus-main"
    assert d1["bounds"] == [-12, -36, 228, 60]
    assert d1["ports"] >= 1

    # 领地将满时自动开辟第二块不重叠领地 bus-2
    d2 = compiler.allocate_overflow_district("nauvis")
    assert d2["district_id"] == "bus-2"
    snap = store.snapshot("nauvis")
    b1 = snap.spatial.districts["bus-main"].bounds
    b2 = snap.spatial.districts["bus-2"].bounds
    assert not b1.overlaps(b2)
    assert len(snap.spatial.districts) == 2


def test_evolution_service_prerequisite_power_and_meter_recalibration(tmp_path: Path) -> None:
    store = WorldStore(tmp_path)
    store.commit(
        WorldTransaction(
            upsert_generators_mw={"steam-1": 10.0},
            upsert_loads_mw={"m1": 8.0},
            can_use_circuit_meters=True,
            upsert_contracts=[
                FlowContract(
                    contract_id="c-m1",
                    producer_module="m1",
                    consumer_target="bus_public",
                    item="electronic-circuit",
                    contract_rate=10.0,
                    machine_capacity=10.5,
                    meter_enforced=False,
                )
            ],
            upsert_assets=[
                AssetRecord(asset_id="p-asm", name="assembling-machine-2", x=10, y=10, w=3, h=3, owner="player"),
                AssetRecord(asset_id="ai-asm", name="assembling-machine-1", x=20, y=10, w=3, h=3, owner="ai"),
            ],
        )
    )

    svc = EvolutionService(store)
    # 尝试改造玩家资产 -> 立刻拦截
    with pytest.raises(CommandError):
        svc.build_proposal(
            "nauvis",
            proposal_id="evo-bad",
            kind="upgrade_tier",
            target_modules=["m1"],
            delta_power_mw=1.0,
            target_asset_ids=["p-asm"],
        )

    # 合法改造 AI 资产：+3 MW 超出 95% 装机线，且满速从 10.5 升至 18.0（> 1.15 * 10.0）
    prop = svc.build_proposal(
        "nauvis",
        proposal_id="evo-1",
        kind="upgrade_tier",
        target_modules=["m1"],
        delta_power_mw=3.0,
        new_capacities={"c-m1": 18.0},
        target_asset_ids=["ai-asm"],
    )
    assert len(prop.prerequisite_power_plan) == 1
    assert len(prop.meter_recalibrations) == 1
    assert prop.contract_updates[0].meter_enforced is True
    assert prop.contract_updates[0].machine_capacity == 18.0

    # 提交到 WorldStore（因为带有前置补电步且已开启限速器，4 项不变式全部通过！）
    svc.commit_proposal("nauvis", prop)
    snap = store.snapshot("nauvis")
    assert snap.flow.contracts["c-m1"].meter_enforced is True
    assert snap.power_ledger().total_demand_mw("main") == pytest.approx(11.0)


def test_execution_engine_barrier_and_deferred_hooks(tmp_path: Path) -> None:
    bridge = _StubBridge()
    settings = Settings(state_file=tmp_path / "base_state.json", build_mode=BuildMode.CHARACTER)
    rt = FactoryRuntime(settings, bridge)

    # 模拟 job 1 仍在运行 -> character 模式 Barrier 自动暂停不抢跑 unit 2
    bridge.job_states[1] = "running"
    u1 = ExecUnit(
        unit_id="u1",
        kind="build_entities",
        label="step1",
        entities=[{"name": "stone-furnace", "position": {"x": 1, "y": 1}}],
        barrier=True,
        on_complete_hooks=[
            DeferredHook(
                hook_id="hk-platform",
                on="hub_ready",
                action="draw_platform_ghosts",
                params={"name": "AI 平台 1", "layout": "basic"},
            )
        ],
    )
    u2 = ExecUnit(unit_id="u2", kind="research", params={"techs": ["automation"]})
    res1 = rt.execute_units([u1, u2], build_mode="character")
    assert res1["ok"] is False
    assert "barrier_waiting" in res1
    assert u2.status == "pending"

    # job 1 完成后再次执行 -> u1 落成、u2 执行、钩子注册并自动触发
    bridge.job_states[1] = "done"
    bridge.hub_ready = True
    u1.status = "pending"
    res2 = rt.execute_units([u1, u2], build_mode="character")
    assert res2["ok"] is True
    assert u1.status == "done"
    assert u2.status == "done"
    assert any(h["hook_id"] == "hk-platform" for h in res2["hooks"]["fired"])


def test_phase0_starter_handoff_to_world_store(tmp_path: Path) -> None:
    store = WorldStore(tmp_path)
    assert store.is_cold_start("nauvis") is True
    res = handoff_starter_to_world_store(store, "nauvis", origin=(10, 20), starter_power_mw=7.2)
    assert res["ok"] is True
    assert store.is_cold_start("nauvis") is False
    snap = store.snapshot("nauvis")
    assert "starter" in snap.spatial.districts
    assert snap.spatial.districts["starter"].kind == "starter"
    assert snap.power_ledger().total_capacity_mw() == pytest.approx(7.2)


def test_tool_registry_14_tools_dispatch_and_validation(tmp_path: Path) -> None:
    bridge = _StubBridge()
    settings = Settings(state_file=tmp_path / "base_state.json", build_mode=BuildMode.GHOST)
    rt = FactoryRuntime(settings, bridge)

    assert len(DEFAULT_REGISTRY.all_tools()) == 14

    # 1. 合法调用 world_observe(capability / dashboard) & calc_ratio & chat_player
    cap_out = DEFAULT_REGISTRY.dispatch(rt, "world_observe", {"scope": "capability"})
    assert cap_out["planet"] == "nauvis"
    assert cap_out["build_mode"] == "ghost"

    dash = DEFAULT_REGISTRY.dispatch(rt, "world_observe", {"scope": "dashboard"})
    assert "t" in dash

    ratio = DEFAULT_REGISTRY.dispatch(rt, "calc_ratio", {"product": "electronic-circuit", "rate": 1.0})
    assert ratio["steps"] and ratio["power_mw"] >= 0

    chat = DEFAULT_REGISTRY.dispatch(rt, "chat_player", {"message": "测试播报"})
    assert chat["ok"] is True

    # 2. 非法参数被 Pydantic 强校验拦截并返回精确纠偏提示
    with pytest.raises(CommandError, match="参数校验失败"):
        DEFAULT_REGISTRY.dispatch(rt, "world_observe", {"scope": "nonexistent_scope"})
    with pytest.raises(CommandError, match="参数校验失败"):
        DEFAULT_REGISTRY.dispatch(rt, "plan_terrain", {"area": [0, 0]})  # 少于 4 元素
    with pytest.raises(CommandError, match="未知工具"):
        DEFAULT_REGISTRY.dispatch(rt, "legacy_deleted_tool", {})


def test_default_runtime_strict_bounds_auto_overflow_and_asset_ledger_c1(tmp_path: Path) -> None:
    """生产路径端到端验收：
    1) FactoryRuntime 默认启用 strict_district_bounds=True + auto_overflow_district=True，越界自动开辟 bus-2 并导出 ExternalPort；
    2) PlacementService 建造落盘激活 L3 AssetLedger，PerceptionEngine.scan_grid 观测到的玩家 'H' 格同步入库；
    3) 试图在玩家实体安全边距内写入 AI 资产时被 L3 不变式四（C1）拦截。"""
    from server.geometry.templates.smelting import SmeltingSpec, build_smelting
    from server.world import WorldInvariantError
    from tests.test_commander import D, FakeGame

    g = FakeGame()
    g.water_y = -2000
    rt = FactoryRuntime(Settings(state_file=tmp_path / "base_state.json"), g, data=D)
    rt.live = True
    rt.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    assert rt.strict_district_bounds is True
    assert rt.auto_overflow_district is True

    rt.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    assert rt.bm is not None
    lay = build_smelting(SmeltingSpec(product="iron-plate", furnaces=2, belt="transport-belt"), D)
    r1 = rt.place_module(lay, "m-in-main", "smelting", "instant")
    assert r1.ok, r1
    snap1 = rt.store.snapshot("nauvis")
    assert len(snap1.assets.assets) > 0, "PlacementService 必须将新建 AI 实体写入 AssetLedger"

    # 推至 bus-main 固定边界外侧 -> 默认自动开辟 bus-2 并导出西侧 ExternalPort
    rt.bm.reserve(10, 225)
    r2 = rt.build_production_module("iron-gear-wheel", 1.0, build_mode="instant")
    assert r2["ok"], r2
    assert rt.active_district_id == "bus-2"
    snap2 = rt.store.snapshot("nauvis")
    assert set(snap2.spatial.districts) == {"bus-main", "bus-2"}
    assert not snap2.spatial.districts["bus-main"].bounds.overlaps(snap2.spatial.districts["bus-2"].bounds)
    assert any(p.edge == "W" and p.resource == "iron-plate" for p in snap2.spatial.districts["bus-2"].ports)

    # scan_grid 观测到玩家 'H' 格后自动同步至 WorldStore.assets.player_tiles，L3 不变式四立即拦截违约 AI 写入
    orig_call = g.call

    def _with_human(cmd: str, args: dict[str, Any] | None = None) -> Any:
        out = orig_call(cmd, args)
        if cmd == "scan_area":
            x0, y0 = int(out["x0"]), int(out["y0"])
            rows = list(out["rows"])
            if 500 >= x0 and 500 >= y0 and 500 - y0 < len(rows) and 500 - x0 < len(rows[0]):
                r = list(rows[500 - y0])
                r[500 - x0] = "H"
                rows[500 - y0] = "".join(r)
                out["rows"] = rows
        return out

    g.call = _with_human  # type: ignore[method-assign]
    rt.scan_grid(495, 495, 506, 506)
    snap3 = rt.store.snapshot("nauvis")
    assert (500, 500) in snap3.asset_ledger().player_tile_set()
    with pytest.raises(WorldInvariantError) as exc:
        rt.store.commit(
            WorldTransaction(
                description="bad_ai_near_human",
                upsert_assets=[AssetRecord(asset_id="bad-1", name="stone-furnace", x=501, y=500, w=2, h=2, owner="ai")],
            ),
            surface="nauvis",
        )
    assert exc.value.invariant == "assets"


def test_l6_mining_runs_on_pure_logistics_context_and_connects_external_ports(tmp_path: Path) -> None:
    """L6 零 L8 依赖端到端验证：不实例化 FactoryRuntime，仅用 WorldStore + LogisticsContext + MiningLogistics
    直接从 SpatialRegistry 消费未连接 ExternalPort、完成采矿布带并提交 CorridorLease + connect_ports + AssetLedger。"""
    from server.logistics import LogisticsContext, MiningLogistics
    from server.perception import PerceptionEngine
    from server.rules.tech import TechState
    from tests.test_commander import D, FakeGame

    g = FakeGame()
    g.water_y = -2000
    g.ores["iron-ore"] = (-80, -30, -35, 20)
    settings = Settings(state_file=tmp_path / "base_state.json")
    store = WorldStore(tmp_path)
    compiler = BusDistrictCompiler(store, D)
    compiler.create_bus_district("nauvis", "main", 0, 0, initial_lanes=["iron-ore"])

    perc = PerceptionEngine(settings, g, data=D, tech=TechState.everything())
    lctx = LogisticsContext(settings, perc, store, district_id="bus-main")
    mining = MiningLogistics(lctx)

    snap_before = store.snapshot("nauvis")
    unconn = snap_before.spatial_registry().get_unconnected_ports(kind="belt", flow="in", resource="iron-ore")
    assert len(unconn) == 1

    res = mining.connect_unconnected_ports(district_id="bus-main", mode="instant")
    assert res["ok"] is True, res
    assert len(res["connected"]) == 1, res

    snap_after = store.snapshot("nauvis")
    assert snap_after.spatial_registry().get_unconnected_ports(kind="belt", flow="in", resource="iron-ore") == []
    assert any(cor.kind == "belt_trunk" for cor in snap_after.spatial.corridors.values())
    assert len(snap_after.assets.assets) > 0


def test_l7_operations_run_on_pure_operations_context_without_runtime(tmp_path: Path) -> None:
    """L7 零 L8 依赖端到端验证：不实例化 FactoryRuntime，仅用 OperationsContext 直接运行防御规划/施工与地形施工，
    并将新建防御实体落盘至 L3 AssetLedger。"""
    from server.logistics import LogisticsContext
    from server.operations import OperationsContext, defense as dfn
    from server.operations.terrain_ops import exec_terrain
    from server.perception import PerceptionEngine
    from server.planning import PlanStep
    from server.rules.tech import TechState
    from tests.test_commander import D, FakeGame

    g = FakeGame()
    g.water_y = -2000
    g.ai_cells = [{"x0": 10, "y0": 130, "x1": 40, "y1": 150, "n": 10}]
    g.enemies = [{"x": 25, "y": 185, "spawners": 2, "worms": 0}]
    settings = Settings(state_file=tmp_path / "base_state.json")
    store = WorldStore(tmp_path)
    compiler = BusDistrictCompiler(store, D)
    compiler.create_bus_district("nauvis", "main", 0, 0, initial_lanes=["iron-plate"])

    perc = PerceptionEngine(settings, g, data=D, tech=TechState.everything())
    lctx = LogisticsContext(settings, perc, store, district_id="bus-main")
    op_ctx = OperationsContext(lctx)

    plan = dfn.plan_defense(op_ctx, "p-pure-def")
    def_steps = [s for s in plan.steps if s.kind == "defense"]
    assert len(def_steps) == 1
    out = dfn.exec_defense(op_ctx, def_steps[0], "instant")
    assert out["ok"] is True, out

    snap = store.snapshot("nauvis")
    assert any(rec.name == dfn.TURRET for rec in snap.assets.assets.values())

    # L7 地形执行同样可在纯 OperationsContext 上完成并返回 dirty 标记（不反调 _save）
    tstep = PlanStep(id="t1", kind="terrain", title="填水", params={"tiles": [[200, 200]], "cliffs": []})
    tout = exec_terrain(op_ctx, tstep, "instant")
    assert tout["ok"] is True and tout.get("dirty") is True


def test_match_district_ports_target_none_and_non_active_district_port_connect(tmp_path: Path) -> None:
    """回归验证：
    1) match_district_ports(..., target=None) 正常返回未接通端口而非空列表；
    2) MiningLogistics / FluidLogistics.connect_unconnected_ports(district_id=非激活领地) 正确接通目标领地端口、
       写入目标领地 store key，绝不污染激活领地状态或更改 active_district_id。"""
    from server.logistics.base import match_district_ports
    from server.world import ExternalPort, WorldTransaction
    from tests.test_fluids import _make_fluid

    c, g = _make_fluid(tmp_path)
    g.lakes = [(200, 70, 290, 110)]
    g.wells = [(255, 65, 300000.0)]
    g.ores = {"iron-ore": (275, 75, 295, 95)}
    c.init_main_bus(0, 0, ["iron-plate"])
    c.create_bus("zone-2", 260, 0, [])
    c.switch_bus("main")
    assert c.active_district_id == "bus-main"

    snap = c.store.snapshot("nauvis")
    b2 = snap.spatial.districts["bus-zone-2"].bounds
    p_ore = ExternalPort(
        port_id="z2:ore",
        district_id="bus-zone-2",
        kind="belt",
        flow="in",
        resource="iron-ore",
        tile=(264, b2.y1),
        edge="S",
        direction="N",
        rate=1.0,
    )
    p_water = ExternalPort(
        port_id="z2:water",
        district_id="bus-zone-2",
        kind="fluid",
        flow="in",
        resource="water",
        tile=(248, b2.y1),
        edge="S",
        direction="N",
        rate=100.0,
    )
    p_oil = ExternalPort(
        port_id="z2:oil",
        district_id="bus-zone-2",
        kind="fluid",
        flow="in",
        resource="crude-oil",
        tile=(256, b2.y1),
        edge="S",
        direction="N",
        rate=5.0,
    )
    c.store.commit(WorldTransaction(add_ports=[p_ore, p_water, p_oil]))

    matched_all = match_district_ports(
        c.store.snapshot("nauvis"),
        district_id="bus-zone-2",
        kind="fluid",
        flow="in",
        resources=["water", "crude-oil"],
        target=None,
    )
    assert {p.port_id for p in matched_all} == {"z2:water", "z2:oil"}

    rm = c.supplier.connect_unconnected_ports(district_id="bus-zone-2", mode="instant")
    rf = c.fluids.connect_unconnected_ports(district_id="bus-zone-2", mode="instant")
    assert rm["ok"] and len(rm["connected"]) == 1, rm
    assert rf["ok"] and len(rf["connected"]) == 2, rf
    assert c.active_district_id == "bus-main"

    snap2 = c.store.snapshot("nauvis")
    pmap = {p.port_id: p.connected_by for p in snap2.spatial.districts["bus-zone-2"].ports}
    assert pmap["z2:ore"] is not None
    assert pmap["z2:water"] is not None
    assert pmap["z2:oil"] is not None
    assert "_logistics_supply:bus-zone-2" in snap2.district_data
    assert "port:z2:ore" not in (snap2.district_data.get("_logistics_supply:bus-main") or {})
    assert "port:z2:water" not in (snap2.district_data.get("_logistics_supply:bus-main") or {})


def test_runtime_restart_preserves_active_district_and_migrated_custom_bus(tmp_path: Path) -> None:
    """回归验证：FactoryRuntime 重启与 switch_surface 还原持久化 active_district，并同步刷新 rail_net 状态。"""
    import json
    from tests.test_commander import make

    rt, g = make(tmp_path)
    rt.init_main_bus(0, 0, ["iron-plate"])
    rt.create_bus("zone-2", 300, 0, ["copper-plate"])
    assert rt.active_district_id == "bus-zone-2"
    rt.rail_net.register_station("load", at=(100, 100), item="iron-ore")

    # 1) 重启后保持 bus-zone-2 而不是重置回 bus-main
    rt2 = FactoryRuntime(rt.s, g, data=rt.data)
    assert rt2.active_district_id == "bus-zone-2"
    assert rt2.bm is not None

    # 2) 仅含自定义子总线的旧星存档迁移后，switch_surface 直接落点到 bus-forge 且刷新 rail_net
    forge_dir = tmp_path / "planets" / "vulcanus" / "buses" / "forge"
    forge_dir.mkdir(parents=True)
    (forge_dir / "base_state.json").write_text(
        json.dumps({"version": 1, "x0": 0, "B": 0, "belt": "turbo-transport-belt", "lanes": [], "modules": [], "poles": []}),
        encoding="utf-8",
    )
    sw = rt2.switch_surface("vulcanus")
    assert sw["district_id"] == "bus-forge"
    assert rt2.bm is not None
    assert rt2.rail_net.state.surface == "vulcanus"
    assert rt2.rail_net.state.stations == {}


def test_execute_units_position_and_deconstruct_ai_rpc_and_ledger(tmp_path: Path) -> None:
    """回归验证：execute_units 支持 position 字典资产登记，deconstruct_ai 调用正确 RPC 名并同步移出 AssetLedger。"""
    from server.world import ExecUnit

    calls: list[tuple[str, dict[str, Any]]] = []

    class _PosBridge:
        def call(self, cmd: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
            calls.append((cmd, args or {}))
            if cmd in ("build", "deconstruct_ai"):
                return {"accepted": True, "job": len(calls)}
            return {}

    rt = FactoryRuntime(Settings(state_file=tmp_path / "base_state.json"), _PosBridge())
    u_build = ExecUnit(
        unit_id="u-pos",
        kind="build_entities",
        entities=[{"name": "stone-furnace", "position": {"x": 20.0, "y": 20.0}}],
    )
    res_b = rt.engine.execute_units([u_build], build_mode="instant")
    assert res_b["ok"], res_b
    assert "ai:stone-furnace:19:19" in rt.store.snapshot().assets.assets

    u_dec = ExecUnit(
        unit_id="u-dec",
        kind="deconstruct_ai",
        params={"asset_ids": ["ai:stone-furnace:19:19"], "tiles": [[19, 19]]},
    )
    res_d = rt.engine.execute_units([u_dec], build_mode="instant")
    assert res_d["ok"], res_d
    assert any(cmd == "deconstruct_ai" for cmd, _ in calls)
    assert not any(cmd == "deconstruct" for cmd, _ in calls)
    assert "ai:stone-furnace:19:19" not in rt.store.snapshot().assets.assets


def test_upgrade_removes_stale_old_tier_assets_and_midplan_overflow_avoids_spurious_third_district(
    tmp_path: Path,
) -> None:
    """回归验证：
    1) 在位升级后 AssetLedger 移除旧档资产（零残留 assembling-machine-1）；
    2) 多步计划中途溢出到 bus-2 后，下游消费模块在 bus-2 自动导出西侧 ExternalPort 进料车道，不产生假水冲突或冗余 bus-3。"""
    from tests.test_commander import make
    from tests.test_planner import tech_state
    from tests.test_upgrade import LATER, make as make_up

    # 1) 在位升级清除旧档资产
    rt_up, _ = make_up(tmp_path / "up")
    rt_up.init_main_bus(0, 0, ["iron-plate", "copper-plate"])
    p_up = rt_up.plan_production("electronic-circuit", 0.5)
    rt_up.execute_plan(p_up["id"], build_mode="instant")
    rt_up.tech = tech_state(LATER)
    up_res = rt_up.upgrade_factory(build_mode="instant")
    assert up_res["run"]["left"] == [], up_res
    snap_up = rt_up.store.snapshot()
    assert not any(a.name == "assembling-machine-1" for a in snap_up.assets.assets.values())
    assert any(a.name == "assembling-machine-2" for a in snap_up.assets.assets.values())

    # 2) 多步计划中途溢出：bus-main -> bus-2（绝不误造 bus-3 或写脏 reserved）
    rt_ov, _ = make(tmp_path / "ov")
    rt_ov.init_main_bus(0, 0, ["iron-plate", "copper-plate"])
    rt_ov.bm.state.reserved.append((20, 225))
    rt_ov._save()
    p_ov = rt_ov.plan_production("electronic-circuit", 1.0)
    r_ov = rt_ov.execute_plan(p_ov["id"], build_mode="instant")
    assert not r_ov["left"], r_ov
    snap_ov = rt_ov.store.snapshot()
    assert list(snap_ov.spatial.districts.keys()) == ["bus-main", "bus-2"]
    st2 = rt_ov.logistics_ctx.bus_state("bus-2")
    assert st2 is not None and st2.reserved == []
    assert any(pt.resource == "copper-plate" and pt.edge == "W" for pt in snap_ov.spatial.districts["bus-2"].ports)


def test_plan_follows_overflow_district_so_resume_does_not_open_another(tmp_path: Path) -> None:
    """计划施工途中溢出到 bus-2：计划改记 bus-2，再次执行/补料都在 bus-2，不会切回 bus-main 再溢出出 bus-3
    （实机 2026-11-28 种子街：计划记主总线、模块全在新领地，supply_ports 看不见新领地的缺料车道）。"""
    from tests.test_commander import make

    rt, _ = make(tmp_path)
    rt.init_main_bus(0, 0, ["iron-plate", "copper-plate"])
    rt.bm.state.reserved.append((20, 225))
    rt._save()
    pid = rt.plan_production("electronic-circuit", 1.0)["id"]
    out = rt.execute_plan(pid, build_mode="instant")
    assert out.get("district_moved") == {"from": "bus-main", "to": "bus-2"}, out
    assert rt.find_plan(pid).district_id == "bus-2"
    rt.switch_district("bus-main")
    again = rt.execute_plan(pid, build_mode="instant")
    assert "district_moved" not in again and rt.active_district_id == "bus-main"
    assert list(rt.store.snapshot().spatial.districts.keys()) == ["bus-main", "bus-2"]
