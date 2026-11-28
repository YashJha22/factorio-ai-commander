"""Phase 2 验收测试：WorldStore 单一事实源 + 4 项原子不变式守卫 + 持久化恢复与回滚。"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.core.utils import Box
from server.world import (
    AssetRecord,
    CorridorLease,
    DeferredHook,
    DistrictLease,
    ExternalPort,
    FlowContract,
    Plan,
    PlanRecord,
    WorldInvariantError,
    WorldStore,
    WorldTransaction,
)


def _bus_lease(did: str, x0: int, y0: int, w: int = 240, h: int = 96) -> DistrictLease:
    return DistrictLease(
        district_id=did,
        kind="bus",
        bounds=Box(x0=x0, y0=y0, x1=x0 + w, y1=y0 + h),
        ports=[
            ExternalPort(
                port_id=f"dist:{did}:in:iron-ore:0",
                district_id=did,
                kind="belt",
                direction="N",
                flow="in",
                resource="iron-ore",
                rate=15.0,
                tile=(x0 + 10, y0 + h),
                edge="S",
            )
        ],
    )


def test_world_store_single_atomic_file_and_reload(tmp_path: Path) -> None:
    store = WorldStore(tmp_path)
    snap = store.commit(
        WorldTransaction(
            description="init bus-main",
            lease_districts=[_bus_lease("bus-main", 0, 0)],
            upsert_generators_mw={"steam-1": 36.0},
            upsert_loads_mw={"smelt-1": 10.0},
            upsert_contracts=[
                FlowContract(
                    contract_id="c1",
                    producer_module="smelt-1",
                    consumer_target="bus_public",
                    item="iron-plate",
                    contract_rate=15.0,
                    machine_capacity=15.0,
                    meter_enforced=False,
                    district_id="bus-main",
                    direction="supply",
                )
            ],
            upsert_assets=[
                AssetRecord(asset_id="ai-1", name="stone-furnace", x=10, y=10, w=2, h=2, owner="ai", district_id="bus-main")
            ],
        )
    )
    assert snap.schema_version == 2
    expected_file = tmp_path / "worlds" / "nauvis.world.json"
    assert expected_file.exists()
    # 确认没有散落旧 JSON
    assert not (tmp_path / "base_state.json").exists()
    assert not (tmp_path / "plans.json").exists()
    assert not (tmp_path / "supply.json").exists()

    # 重载后状态一致
    store2 = WorldStore(tmp_path)
    snap2 = store2.snapshot()
    assert "bus-main" in snap2.spatial.districts
    assert snap2.power_ledger().total_capacity_mw() == 36.0
    assert snap2.flow_ledger().supply_rate("iron-plate") == 15.0
    assert snap2.asset_ledger().is_ai_owned("ai-1")


def test_invariant_1_spatial_overlap_and_corridor_and_human_margin(tmp_path: Path) -> None:
    store = WorldStore(tmp_path)
    store.commit(WorldTransaction(lease_districts=[_bus_lease("bus-1", 0, 0, 240, 96)]))

    # 1a. 领地重叠被拦截且原子回滚
    with pytest.raises(WorldInvariantError) as ei:
        store.commit(WorldTransaction(lease_districts=[_bus_lease("bus-2", 200, 0, 240, 96)]))
    assert ei.value.invariant == "spatial"
    assert "bus-2" not in store.snapshot().spatial.districts

    # 1b. 外部走廊穿越不可穿越领地被拦截
    with pytest.raises(WorldInvariantError) as ei:
        store.commit(
            WorldTransaction(
                lease_corridors=[
                    CorridorLease(corridor_id="belt-1", kind="belt_trunk", boxes=[Box(x0=50, y0=-20, x1=54, y1=120)])
                ]
            )
        )
    assert ei.value.invariant == "spatial"

    # 1c. [NO_AI] 禁区被拦截
    with pytest.raises(WorldInvariantError) as ei:
        store.commit(
            WorldTransaction(
                set_no_ai_boxes=[Box(x0=300, y0=0, x1=350, y1=50)],
                lease_districts=[_bus_lease("mall-1", 320, 10, 40, 40)],
            )
        )
    assert ei.value.invariant == "spatial"

    # 1d. 侵犯玩家建筑 human_margin >= 2 格被拦截
    with pytest.raises(WorldInvariantError) as ei:
        store.commit(
            WorldTransaction(
                add_human_tiles=[(300, 300)],
                lease_districts=[_bus_lease("near-player", 302, 300, 20, 20)],
            )
        )
    assert ei.value.invariant == "spatial"

    # 1e. 留足 >=3 格间距（外扩 2 格后不重叠）则放行
    snap = store.commit(
        WorldTransaction(
            add_human_tiles=[(300, 300)],
            lease_districts=[_bus_lease("safe-dist", 303, 300, 20, 20)],
        )
    )
    assert "safe-dist" in snap.spatial.districts


def test_invariant_2_flow_overcapacity_without_meter_and_demand_imbalance(tmp_path: Path) -> None:
    store = WorldStore(tmp_path)

    # 2a. 满速 > 1.15 * contract_rate 且未装限速器 -> 拦截
    with pytest.raises(WorldInvariantError) as ei:
        store.commit(
            WorldTransaction(
                can_use_circuit_meters=True,
                upsert_contracts=[
                    FlowContract(
                        contract_id="overcap",
                        producer_module="m1",
                        consumer_target="bus_public",
                        item="electronic-circuit",
                        contract_rate=10.0,
                        machine_capacity=15.0,
                        meter_enforced=False,
                    )
                ],
            )
        )
    assert ei.value.invariant == "flow"

    # 装上限速器 -> 放行
    store.commit(
        WorldTransaction(
            can_use_circuit_meters=True,
            upsert_contracts=[
                FlowContract(
                    contract_id="sup-gc",
                    producer_module="m1",
                    consumer_target="bus_public",
                    item="electronic-circuit",
                    contract_rate=10.0,
                    machine_capacity=15.0,
                    meter_enforced=True,
                    direction="supply",
                )
            ],
        )
    )

    # 2b. 消费超过公共总线供给 -> 拦截
    with pytest.raises(WorldInvariantError) as ei:
        store.commit(
            WorldTransaction(
                upsert_contracts=[
                    FlowContract(
                        contract_id="con-gc",
                        producer_module="bus_public",
                        consumer_target="m2",
                        item="electronic-circuit",
                        contract_rate=12.0,
                        machine_capacity=12.0,
                        meter_enforced=True,
                        direction="consume",
                    )
                ]
            )
        )
    assert ei.value.invariant == "flow"


def test_invariant_3_power_margin_95_percent(tmp_path: Path) -> None:
    store = WorldStore(tmp_path)
    store.commit(WorldTransaction(upsert_generators_mw={"steam-1": 10.0}, upsert_loads_mw={"m1": 9.0}))

    # 9.6 MW > 10.0 * 0.95 (9.5 MW) -> 拦截
    with pytest.raises(WorldInvariantError) as ei:
        store.commit(WorldTransaction(upsert_loads_mw={"m2": 0.6}))
    assert ei.value.invariant == "power"
    assert store.snapshot().power_ledger().total_demand_mw() == 9.0

    # 带前置补电步骤标记 -> 允许入账计划
    snap = store.commit(
        WorldTransaction(upsert_loads_mw={"m2": 0.6}, has_prerequisite_power_step=True)
    )
    assert snap.power_ledger().total_demand_mw() == pytest.approx(9.6)


def test_invariant_4_player_asset_ownership_protection(tmp_path: Path) -> None:
    store = WorldStore(tmp_path)
    store.commit(
        WorldTransaction(
            upsert_assets=[
                AssetRecord(asset_id="p-1", name="assembling-machine-2", x=50, y=50, w=3, h=3, owner="player"),
                AssetRecord(asset_id="a-1", name="assembling-machine-1", x=60, y=50, w=3, h=3, owner="ai"),
            ]
        )
    )

    # 试图修改玩家资产 -> 拦截
    with pytest.raises(WorldInvariantError) as ei:
        store.commit(WorldTransaction(mutate_asset_ids=["p-1"]))
    assert ei.value.invariant == "assets"

    # 试图在玩家建筑占用格放 AI 实体 -> 拦截
    with pytest.raises(WorldInvariantError) as ei:
        store.commit(
            WorldTransaction(
                upsert_assets=[AssetRecord(asset_id="a-bad", name="inserter", x=51, y=51, w=1, h=1, owner="ai")]
            )
        )
    assert ei.value.invariant == "assets"

    # 试图删除玩家资产 -> 拦截
    with pytest.raises(WorldInvariantError) as ei:
        store.commit(WorldTransaction(remove_assets=["p-1"]))
    assert ei.value.invariant == "assets"
    assert "p-1" in store.snapshot().assets.assets

    # 修改/删除 AI 资产 -> 放行
    snap = store.commit(WorldTransaction(mutate_asset_ids=["a-1"], remove_assets=["a-1"]))
    assert "a-1" not in snap.assets.assets
    assert "p-1" in snap.assets.assets


def test_spatial_port_queries_and_cold_start_detection(tmp_path: Path) -> None:
    store = WorldStore(tmp_path)
    assert store.is_cold_start() is True

    store.commit(WorldTransaction(lease_districts=[_bus_lease("bus-main", 0, 0)]))
    assert store.is_cold_start() is False
    snap = store.snapshot()
    ports = snap.spatial_registry().get_unconnected_ports(kind="belt", flow="in", resource="iron-ore")
    assert len(ports) == 1
    assert ports[0].port_id == "dist:bus-main:in:iron-ore:0"

    store.commit(WorldTransaction(connect_ports={ports[0].port_id: "mine-iron-1"}))
    assert store.snapshot().spatial_registry().get_unconnected_ports(kind="belt", flow="in") == []

    # Plan + DeferredHook 持久化
    p = Plan(
        id="p1",
        product="iron-plate",
        rate=15.0,
        pending_hooks=[DeferredHook(hook_id="h1", on="station_built", action="spawn_train_and_schedule")],
    )
    store.save_plan(p)
    assert store.snapshot().plans["p1"].pending_hooks[0].action == "spawn_train_and_schedule"


def test_legacy_auto_migration_root_multi_bus_and_planets(tmp_path: Path) -> None:
    """旧版散落 JSON（base_state/plans/supply/rail_supply/rail_network/engineer_swarm + buses/* + planets/*）
    首次加载时自动无损迁移至 worlds/<surface>.world.json，且旧文件原样保留、二次加载幂等。"""
    import json
    import shutil

    # 1. 构造完整 nauvis 旧存档：主总线（使用真实 900KB 存档样本）+ 计划 + 供给 + 含未发车列车的铁路 + 路网 + 机群 + 命名子总线
    real_fixture = Path(__file__).parent / "data" / "bk_sink_state.json"
    assert real_fixture.exists()
    shutil.copyfile(real_fixture, tmp_path / "base_state.json")

    (tmp_path / "plans.json").write_text(
        json.dumps(
            {
                "version": 1,
                "plans": {
                    "p-legacy": {
                        "id": "p-legacy",
                        "product": "automation-science-pack",
                        "rate": 1.0,
                        "tiers": {},
                        "steps": [
                            {"id": "s1", "kind": "smelting", "title": "炼铁", "status": "done", "params": {}},
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "supply.json").write_text(
        json.dumps(
            {
                "version": 1,
                "recs": {
                    "sup-iron-1": {
                        "id": "sup-iron-1",
                        "items": ["iron-ore"],
                        "target": [0, 10],
                        "d": 0,
                        "entities": [
                            {"name": "transport-belt", "x": -100, "y": -200, "w": 1, "h": 1, "d": 4},
                            {"name": "transport-belt", "x": -99, "y": -200, "w": 1, "h": 1, "d": 4},
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "rail_supply.json").write_text(
        json.dumps(
            {
                "version": 1,
                "recs": {
                    "rail-copper": {
                        "id": "rail-copper",
                        "item": "copper-ore",
                        "target": [0, 20],
                        "train_activated": False,
                        "load_station": "AI-Copper-Load",
                        "unload_station": "AI-Copper-Unload",
                        "entities": [
                            {"name": "straight-rail", "x": -300, "y": -300, "w": 2, "h": 2, "d": 0},
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "rail_network.json").write_text(
        json.dumps({"version": 1, "stations": {"st-1": {"name": "Depot-1", "x": -400, "y": -400}}}),
        encoding="utf-8",
    )
    (tmp_path / "engineer_swarm.json").write_text(
        json.dumps(
            {
                "version": 1,
                "engineers": [
                    {
                        "id": "eng-1",
                        "role": "builder",
                        "task": "扩建冶炼",
                        "zone": "east",
                        "home": [-500, -500],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # 命名子总线 buses/east-mall/base_state.json（放置在远东不与主总线重叠）
    mall_dir = tmp_path / "buses" / "east-mall"
    mall_dir.mkdir(parents=True)
    (mall_dir / "base_state.json").write_text(
        json.dumps(
            {
                "version": 1,
                "x0": 2000,
                "B": 0,
                "belt": "express-transport-belt",
                "lanes": [{"index": 0, "item": "iron-plate", "from_west": True, "supply": 15.0}],
                "modules": [],
                "poles": [{"name": "medium-electric-pole", "x": 2000, "y": 1, "w": 1, "h": 1}],
            }
        ),
        encoding="utf-8",
    )

    # 异星旧存档 planets/vulcanus/base_state.json + planets/vulcanus/buses/forge/base_state.json
    vulc_dir = tmp_path / "planets" / "vulcanus"
    vulc_dir.mkdir(parents=True)
    (vulc_dir / "base_state.json").write_text(
        json.dumps(
            {
                "version": 1,
                "x0": 0,
                "B": 0,
                "belt": "turbo-transport-belt",
                "lanes": [{"index": 0, "item": "tungsten-plate", "from_west": True, "supply": 30.0}],
                "modules": [],
                "poles": [],
            }
        ),
        encoding="utf-8",
    )
    vulc_sub = vulc_dir / "buses" / "forge"
    vulc_sub.mkdir(parents=True)
    (vulc_sub / "base_state.json").write_text(
        json.dumps(
            {
                "version": 1,
                "x0": 400,
                "B": 0,
                "belt": "turbo-transport-belt",
                "lanes": [],
                "modules": [],
                "poles": [],
            }
        ),
        encoding="utf-8",
    )

    # 2. 首次初始化 WorldStore：list_known_surfaces 能发现未迁移星球，snapshot 自动迁移并落盘
    store = WorldStore(tmp_path)
    assert set(store.list_known_surfaces()) >= {"nauvis", "vulcanus"}

    snap_n = store.snapshot("nauvis")
    assert (tmp_path / "worlds" / "nauvis.world.json").exists()
    assert "bus-main" in snap_n.spatial.districts
    assert "bus-east-mall" in snap_n.spatial.districts
    assert not snap_n.spatial.districts["bus-main"].bounds.overlaps(
        snap_n.spatial.districts["bus-east-mall"].bounds
    )
    assert "p-legacy" in snap_n.plans
    assert "_logistics_supply:bus-main" in snap_n.district_data
    assert "sup-iron-1" in snap_n.district_data["_logistics_supply:bus-main"]
    assert "_logistics_rail_direct:bus-main" in snap_n.district_data
    assert "rail-copper" in snap_n.district_data["_logistics_rail_direct:bus-main"]
    assert "_logistics_rail_network" in snap_n.district_data
    assert "eng-1" in snap_n.swarm.engineers
    assert snap_n.swarm.engineers["eng-1"].role == "builder"
    # 验证 L6 MiningLogistics / DirectRailLogistics / RailNetworkLogistics 与 BusState 均可直接反序列化迁移后的记录
    from server.core.config import Settings
    from server.geometry.bus_layout import BusState
    from server.logistics import DirectRailLogistics, LogisticsContext, MiningLogistics, RailNetworkLogistics
    from server.perception import PerceptionEngine

    for did_chk in ("bus-main", "bus-east-mall"):
        assert BusState.model_validate(snap_n.district_data[did_chk]["bus_state"]) is not None
    lctx = LogisticsContext(Settings(state_file=tmp_path / "base_state.json"), PerceptionEngine(Settings(), type("_B", (), {"call": lambda *a, **k: {}})()), store, district_id="bus-main")
    ml = MiningLogistics(lctx)
    assert "sup-iron-1" in ml.recs
    dr = DirectRailLogistics(lctx)
    assert "rail-copper" in dr.recs
    rn = RailNetworkLogistics(lctx)
    assert "st-1" in rn.state.stations
    # 未激活的旧列车自动合成为 DeferredHook
    assert any(h.action == "spawn_train_and_schedule" for h in snap_n.hooks.values())
    # 资产账本已导入 AI 实体
    assert len(snap_n.assets.assets) > 0
    # 迁移非破坏性：所有旧文件原样保留
    assert (tmp_path / "base_state.json").exists()
    assert (tmp_path / "plans.json").exists()
    assert (tmp_path / "supply.json").exists()

    # 3. 批量迁移全部星球并验证幂等性
    rep = store.migrate_legacy(all_surfaces=True)
    assert "vulcanus" in rep["migrated"]
    assert "nauvis" in rep["skipped"]
    snap_v = store.snapshot("vulcanus")
    assert (tmp_path / "worlds" / "vulcanus.world.json").exists()
    assert set(snap_v.spatial.districts) == {"bus-main", "bus-forge"}
    assert any(p.resource == "tungsten-plate" for p in snap_v.spatial.districts["bus-main"].ports)

    # 二次重载幂等：已有 worlds/*.world.json 不被重复覆盖
    store_reload = WorldStore(tmp_path)
    assert store_reload.snapshot("nauvis").model_dump() == snap_n.model_dump()
    assert store_reload.migrate_legacy(all_surfaces=True)["migrated"] == []


def test_legacy_migration_handles_empty_and_corrupt_json_safely(tmp_path: Path) -> None:
    """空文件 {} 或损坏 JSON 不得导致 WorldStore 初始化崩溃。"""
    (tmp_path / "base_state.json").write_text("{corrupt json", encoding="utf-8")
    (tmp_path / "plans.json").write_text("{}", encoding="utf-8")
    (tmp_path / "supply.json").write_text("not-json-at-all", encoding="utf-8")
    store = WorldStore(tmp_path)
    snap = store.snapshot("nauvis")
    assert snap.surface == "nauvis"
    assert snap.spatial.districts == {}
    assert snap.plans == {}


def test_inplace_asset_replacement_preserves_upserted_record(tmp_path: Path) -> None:
    """原地替换同 ID AI 资产（upsert_assets 与 remove_assets 同含该 asset_id）时保留新记录，且仍拒绝玩家资产变更。"""
    store = WorldStore(tmp_path)
    old_rec = AssetRecord(
        asset_id="ai:transport-belt:10:10",
        name="transport-belt",
        x=10,
        y=10,
        w=1,
        h=1,
        owner="ai",
        module_id="old-mod",
    )
    player_rec = AssetRecord(
        asset_id="player:transport-belt:50:50",
        name="transport-belt",
        x=50,
        y=50,
        w=1,
        h=1,
        owner="player",
    )
    store.commit(WorldTransaction(upsert_assets=[old_rec, player_rec]))

    new_rec = old_rec.model_copy(update={"module_id": "new-mod"})
    snap = store.commit(
        WorldTransaction(
            upsert_assets=[new_rec],
            remove_assets=[old_rec.asset_id],
            mutate_asset_ids=[old_rec.asset_id],
        )
    )
    assert old_rec.asset_id in snap.assets.assets
    assert snap.assets.assets[old_rec.asset_id].module_id == "new-mod"

    with pytest.raises(WorldInvariantError) as exc:
        store.commit(WorldTransaction(remove_assets=[player_rec.asset_id]))
    assert exc.value.invariant == "assets"


def test_entities_to_asset_records_resolves_sizes_position_and_negative_coords() -> None:
    """entities_to_asset_records 正确处理原型尺寸查询、东西向旋转、position 中心坐标与负坐标 floor。"""
    from server.world import entities_to_asset_records

    recs = entities_to_asset_records(
        [
            {"n": "assembling-machine-2", "x": 1.5, "y": 1.5},
            {"name": "inserter", "position": {"x": -0.5, "y": -0.5}},
            {"name": "assembling-machine-2", "position": {"x": 4.5, "y": 4.5}},
            {"n": "boiler", "x": 1.0, "y": 1.5, "d": 4},
            {"n": "transport-belt", "x": -0.5, "y": -1.5, "m": 0.0},
        ]
    )
    by_id = {r.asset_id: r for r in recs}
    assert ("ai:assembling-machine-2:0:0" in by_id) and (by_id["ai:assembling-machine-2:0:0"].w == 3)
    assert ("ai:inserter:-1:-1" in by_id) and (by_id["ai:inserter:-1:-1"].x == -1) and (by_id["ai:inserter:-1:-1"].y == -1)
    assert ("ai:assembling-machine-2:3:3" in by_id) and (by_id["ai:assembling-machine-2:3:3"].h == 3)
    assert ("ai:boiler:0:0" in by_id) and (by_id["ai:boiler:0:0"].w == 2) and (by_id["ai:boiler:0:0"].h == 3)
    assert ("ai:transport-belt:-1:-2" in by_id) and (by_id["ai:transport-belt:-1:-2"].tap_authorized is True)
