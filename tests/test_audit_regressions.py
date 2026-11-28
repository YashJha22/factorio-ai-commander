"""针对 DeepInvestigator 审计发现 #1–#7 的全量专项回归测试。

覆盖项：
1. L6 物流层零残留 `from server import defense`，Vulcanus 毁灭者查询走 L2 PerceptionEngine；
2. PerceptionEngine.human_margin() 走 get_config、demolisher_boxes() 兼容 defense.lua bbox/[cx,cy] 去重、
   ensure_chunks() 2D 铺块与负跨度防死循环；
3. QualityCompiler 正常编译、_bom、外缘 ExternalPort、释放后非冲突 ID；
4. RoboLogistics 走分块 scan_grid、强制 human_margin >= 2、[NO_AI] 与 SpatialRegistry、不吞异常；
5. LogisticsHost.ensure_chunks 返回 int，DeferredHook 统一落盘至 WorldSnapshot.hooks；
6. WorldStore 五大不变式闭环：C1 玩家资产防覆盖/防缩小/边距保护、C5 SwarmSovereigntyError、
   Power 移除最后电源归零与负功率拦截、Spatial hard_occupancy/player_tile_set 一致/观测同步不锁死/
   ExternalPort 严格外缘唯一/Corridor 重叠拦截/2D 环形螺旋/大小写归一、Flow 方向/超产能/定额边界；
7. CapabilityProfile 接入 Planner.can_meter、derive_flow_contracts 真实限速判定、
   Nuclear/Platform/Research 编译器编译 ExecUnit、BotMallCompiler、BusDistrictCompiler 越界拦截与
   switch_district('mall-1')、C3 默认 /fai 通道。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from server.core.config import BuildMode, RconSettings, Settings, Transport
from server.core.utils import Box, CommandError
from server.execution import DeferredHookDispatcher, FactoryRuntime
from server.geometry.bus_layout import BusManager
from server.geometry.templates.smelting import SmeltingSpec, build_smelting
from server.logistics.base import LogisticsHost, register_deferred_hook
from server.perception import PerceptionEngine, build_capability_profile
from server.planning import (
    BotMallCompiler,
    BusDistrictCompiler,
    NuclearCompiler,
    PlanContext,
    PlatformCompiler,
    QualityCompiler,
    ResearchCompiler,
    derive_flow_contracts,
)
from server.planning.production import Planner
from server.rules.gamedata import bundled, bundled_space_age
from server.rules.tech import TechState
from server.world import (
    AssetRecord,
    CorridorLease,
    DeferredHook,
    DistrictLease,
    EngineerSpec,
    ExternalPort,
    FlowContract,
    Plan,
    PlanStep,
    WorldInvariantError,
    WorldStore,
    WorldTransaction,
)


class _RecordingBridge:
    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.responses = dict(responses or {})
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        payload = dict(args or {})
        self.calls.append((cmd, payload))
        val = self.responses.get(cmd)
        if isinstance(val, Exception):
            raise val
        if callable(val):
            return val(payload)
        return val if val is not None else {}


# ---------------------------------------------------------------------------
# Finding #2: PerceptionEngine live-game RPC fixes
# ---------------------------------------------------------------------------


def test_perception_human_margin_prefers_get_config_and_floors_at_2() -> None:
    b1 = _RecordingBridge({"get_config": {"human_margin": 5}, "ping": {"human_margin": 2}})
    pe1 = PerceptionEngine(Settings(), b1)
    assert pe1.human_margin() == 5
    assert b1.calls[0][0] == "get_config"

    # get_config 报错时优雅回退到 ping，且不低于 2
    b2 = _RecordingBridge({"get_config": RuntimeError("unsupported"), "ping": {"human_margin": 1}})
    pe2 = PerceptionEngine(Settings(), b2)
    assert pe2.human_margin() == 2


def test_perception_demolisher_boxes_parses_lua_schema_and_deduplicates() -> None:
    # 模拟 mod/factorio_ai_bridge/modules/defense.lua:671 的真实返回格式
    lua_resp = {
        "surface": "vulcanus",
        "count": 3,
        "territories": [
            {"id": "t1", "bbox": [100.0, 200.0, 228.0, 328.0], "chunks": [[3, 6], [4, 7]]},
            {"id": "t2", "chunks": [[10, 20], [11, 21]]},  # 无 bbox 时回退 [cx, cy] 列表
            {"id": "t3", "bbox": [500.0, 500.0, 600.0, 600.0], "status": "defeated"},
        ],
        "danger_boxes": [
            [100.0, 200.0, 228.0, 328.0],  # 与 t1 重复，必须去重
            [500.0, 500.0, 600.0, 600.0],  # t3 已击败，不得回填
        ],
    }
    pe = PerceptionEngine(Settings(surface="vulcanus"), _RecordingBridge({"demolisher_territories": lua_resp}))
    boxes = pe.demolisher_boxes("vulcanus", center=(0.0, 0.0), radius=600.0)
    assert boxes == [
        (100.0, 200.0, 228.0, 328.0),
        (320.0, 640.0, 384.0, 704.0),
    ]


def test_perception_ensure_chunks_2d_tiling_and_negative_span_guard() -> None:
    seen: list[tuple[float, float, int]] = []

    def _gen(args: dict[str, Any]) -> dict[str, Any]:
        seen.append((args["center"]["x"], args["center"]["y"], args["chunks"]))
        return {"missing": 1}

    pe = PerceptionEngine(Settings(), _RecordingBridge({"generate_chunks": _gen}))
    # 反向或零尺寸包围框立即返回 0，不死循环
    assert pe.ensure_chunks(100, 100, 100, 200) == 0
    assert pe.ensure_chunks(0, 200, 100, 0) == 0
    assert pe.ensure_chunks(0, 100, 100, 0) == 0
    assert seen == []

    # 高度超过 1024 格的大矩形：必须沿 x 和 y 双轴完整覆盖
    n = pe.ensure_chunks(0, 0, 2200, 2500)
    assert n == len(seen) >= 6
    for x in range(0, 2200, 113):
        for y in range(0, 2500, 113):
            assert any(
                cx - r * 32 <= x < cx + r * 32 and cy - r * 32 <= y < cy + r * 32
                for cx, cy, r in seen
            ), (x, y)


# ---------------------------------------------------------------------------
# Finding #1: Vulcanus demolisher queries in L6 (no broken `from server import defense`)
# ---------------------------------------------------------------------------


def test_l6_vulcanus_demolisher_helpers_use_l2_perception(tmp_path: Path) -> None:
    lua_resp = {
        "territories": [{"id": "v1", "bbox": [64.0, 64.0, 192.0, 192.0], "chunks": [[2, 2]]}],
        "danger_boxes": [[64.0, 64.0, 192.0, 192.0]],
    }
    bridge = _RecordingBridge({"demolisher_territories": lua_resp, "enemy_bases": {"bases": []}})
    rt = FactoryRuntime(Settings(state_file=tmp_path / "base_state.json", surface="vulcanus"), bridge)
    _, _, fluid_boxes = rt.fluids._hazard_info((0, 0), 256.0)
    rail_boxes = rt.rail._demolisher_boxes((0.0, 0.0), 256.0)
    assert fluid_boxes == [(64.0, 64.0, 192.0, 192.0)]
    assert rail_boxes == [(64.0, 64.0, 192.0, 192.0)]


# ---------------------------------------------------------------------------
# Finding #3: QualityCompiler
# ---------------------------------------------------------------------------


def test_quality_compiler_end_to_end_and_id_reuse_without_collision(tmp_path: Path) -> None:
    store = WorldStore(tmp_path)
    qc = QualityCompiler(store, bundled_space_age(), TechState.everything())

    res1 = qc.compile_upcycle(
        "nauvis",
        "electronic-circuit",
        target_quality="legendary",
        target_rate=0.05,
        lease_in_store=True,
    )
    assert res1["district_id"] == "quality-1"
    assert res1["bom"] and isinstance(res1["bom"], dict)
    assert res1["estimate"]["raw_input_multiplier"] > 1.0

    # 验证外缘端口严格位于领地外部
    snap1 = store.snapshot("nauvis")
    d1 = snap1.spatial.districts["quality-1"]
    assert not d1.bounds.contains_tile(d1.ports[0].tile)
    assert d1.ports[0].tile == (d1.bounds.x0, d1.bounds.y0 - 1)

    res2 = qc.compile_upcycle("nauvis", "iron-gear-wheel", target_quality="rare", lease_in_store=True)
    assert res2["district_id"] == "quality-2"

    # 释放 quality-1 后再租：绝不能碰撞已存在的 quality-2
    store.commit(WorldTransaction(release_districts=["quality-1"]), surface="nauvis")
    res3 = qc.compile_upcycle("nauvis", "copper-cable", target_quality="rare", lease_in_store=True)
    assert res3["district_id"] == "quality-1"
    assert set(store.snapshot("nauvis").spatial.districts) == {"quality-1", "quality-2"}


# ---------------------------------------------------------------------------
# Finding #4: RoboLogistics C1 & SpatialRegistry enforcement
# ---------------------------------------------------------------------------


def test_robonet_logistics_enforces_c1_no_ai_spatial_and_propagates_errors(tmp_path: Path) -> None:
    # 1. 桥接报错不能被静默吞掉
    bad_bridge = _RecordingBridge({"scan_area": RuntimeError("rcon disconnected")})
    rt_bad = FactoryRuntime(Settings(state_file=tmp_path / "bad.json"), bad_bridge)
    with pytest.raises(RuntimeError, match="rcon disconnected"):
        rt_bad.robonet.plan_robonet_grid(0, 0, 40, 40)

    # 2. 正常扫描：放一个玩家实体 'H' + [NO_AI] + SpatialRegistry 既有领地，所有放置实体必须严格避让
    def _scan(args: dict[str, Any]) -> dict[str, Any]:
        (ax0, ay0), (ax1, ay1) = args["area"]
        rows = []
        for y in range(ay0, ay1):
            row = []
            for x in range(ax0, ax1):
                row.append("H" if (x, y) == (10, 10) else ".")
            rows.append("".join(row))
        return {"x0": ax0, "y0": ay0, "rows": rows, "belts": []}

    bridge = _RecordingBridge({
        "get_config": {"human_margin": 3},
        "generate_chunks": {"missing": 0},
        "scan_area": _scan,
        "read_map_tags": {"zones": [], "no_ai": [{"box": [20, 0, 35, 35]}]},
    })
    rt = FactoryRuntime(Settings(state_file=tmp_path / "good.json"), bridge)
    rt.store.commit(
        WorldTransaction(
            lease_districts=[
                DistrictLease(district_id="bus-main", kind="bus", bounds=Box(x0=40, y0=0, x1=60, y1=30))
            ]
        ),
        surface="nauvis",
    )
    res = rt.robonet.plan_robonet_grid(0, 0, 60, 60, spacing=48, charging_cluster=0, storage_chests=0)
    assert res["ok"] is True
    for ent in res["layout"].entities:
        for tx, ty in ent.tiles():
            # C1: 避让玩家实体 (10,10) 周围 human_margin=3 格
            assert not (abs(tx - 10) <= 3 and abs(ty - 10) <= 3), f"侵犯玩家边距: {ent}"
            # C1: 避让 [NO_AI] [20,0,35,35)
            assert not (20 <= tx < 35 and 0 <= ty < 35), f"侵犯 [NO_AI]: {ent}"
            # SpatialRegistry: 避让 bus-main [40,0,60,30)
            assert not (40 <= tx < 60 and 0 <= ty < 30), f"侵犯 SpatialRegistry 领地: {ent}"


# ---------------------------------------------------------------------------
# Finding #5: LogisticsHost contract & unified WorldSnapshot.hooks store
# ---------------------------------------------------------------------------


def test_unified_canonical_hook_store_and_logistics_host_return_type(tmp_path: Path) -> None:
    assert LogisticsHost.ensure_chunks.__annotations__.get("return") in ("int", int)

    store = WorldStore(tmp_path)
    hk = DeferredHook(
        hook_id="rail_direct:line1:spawn_train",
        on="station_built",
        action="spawn_train_and_schedule",
        params={"line_id": "line1", "kind": "direct"},
    )
    register_deferred_hook(store, "nauvis", hk)
    snap = store.snapshot("nauvis")
    # 必须落在顶层 canonical WorldSnapshot.hooks，而不是 district_data["_deferred_hooks"]
    assert "rail_direct:line1:spawn_train" in snap.hooks
    assert "_deferred_hooks" not in snap.district_data

    disp = DeferredHookDispatcher(store)
    assert [h.hook_id for h in disp.list_pending("nauvis")] == ["rail_direct:line1:spawn_train"]

    class _FakeRail:
        def activate_pending_trains(self, build_mode: str | None = None) -> dict[str, Any]:
            return {"activated_count": 1, "pending_count": 0}

    flushed = disp.flush("nauvis", rail_direct=_FakeRail())
    assert len(flushed["fired"]) == 1
    assert disp.list_pending("nauvis") == []
    assert store.snapshot("nauvis").hooks["rail_direct:line1:spawn_train"].status == "fired"


# ---------------------------------------------------------------------------
# Finding #6: WorldStore & All 5 Ledger Invariant Bypasses
# ---------------------------------------------------------------------------


def test_world_store_c1_margin_and_player_asset_shrink_protection(tmp_path: Path) -> None:
    # AssetRecord w/h 必须 >= 1
    with pytest.raises(ValidationError):
        AssetRecord(asset_id="bad", name="chest", x=0, y=0, w=0, h=0, owner="player")

    store = WorldStore(tmp_path)
    store.commit(
        WorldTransaction(
            add_human_tiles=[(100, 100)],
            upsert_assets=[
                AssetRecord(asset_id="p1", name="assembling-machine-2", x=200, y=200, w=3, h=3, owner="player"),
            ],
        )
    )

    # C1: AI 资产在 spatial.human_tiles 的 human_margin=2 格内 -> 拦截
    with pytest.raises(WorldInvariantError) as e1:
        store.commit(
            WorldTransaction(
                upsert_assets=[AssetRecord(asset_id="ai-near", name="inserter", x=102, y=100, owner="ai")]
            )
        )
    assert e1.value.invariant == "assets"

    # C1: 试图覆写已有玩家资产（即使保持 owner="player" 但缩小尺寸/改位置）-> 拦截
    with pytest.raises(WorldInvariantError) as e2:
        store.commit(
            WorldTransaction(
                upsert_assets=[
                    AssetRecord(asset_id="p1", name="assembling-machine-2", x=200, y=200, w=1, h=1, owner="player")
                ]
            )
        )
    assert e2.value.invariant == "assets"
    assert store.snapshot().assets.assets["p1"].w == 3

    # C1: 留足 >=3 格间距放 AI 资产 -> 放行
    store.commit(
        WorldTransaction(
            upsert_assets=[AssetRecord(asset_id="ai-safe", name="inserter", x=103, y=100, owner="ai")]
        )
    )


def test_world_store_c5_swarm_sovereignty_enforced(tmp_path: Path) -> None:
    store = WorldStore(tmp_path)
    eng = EngineerSpec(id="b1", role="builder", task="建绿板")

    # 未授权自增虚拟工程师 -> 拦截
    with pytest.raises(WorldInvariantError) as ei:
        store.commit(WorldTransaction(upsert_engineers=[eng]))
    assert ei.value.invariant == "swarm"
    assert store.snapshot().swarm.engineers == {}

    # 玩家显式授权 -> 放行
    snap = store.commit(WorldTransaction(upsert_engineers=[eng], set_swarm_authorized=True))
    assert "b1" in snap.swarm.engineers


def test_world_store_power_remove_last_generator_and_reject_negative(tmp_path: Path) -> None:
    store = WorldStore(tmp_path)
    store.commit(WorldTransaction(upsert_generators_mw={"g1": 10.0}, upsert_loads_mw={"l1": 5.0}))

    # 负发电或负负载必须抛 PowerInvariantError（不可静默 clamp 为 0）
    with pytest.raises(WorldInvariantError) as e_neg:
        store.commit(WorldTransaction(upsert_generators_mw={"g-bad": -5.0}))
    assert e_neg.value.invariant == "power"

    # 移除最后一台发电机而负载仍在 -> 装机清零 -> 立刻拦截欠容
    with pytest.raises(WorldInvariantError) as e_rm:
        store.commit(WorldTransaction(remove_generators=["g1"]))
    assert e_rm.value.invariant == "power"

    # 同时移除最后负载与最后发电机 -> 双双准确归零
    snap = store.commit(WorldTransaction(remove_generators=["g1"], remove_loads=["l1"]))
    assert snap.power_ledger().total_capacity_mw("main") == 0.0
    assert snap.power_ledger().total_demand_mw("main") == 0.0


def test_world_store_spatial_hard_occupancy_ports_corridors_observational_sync_and_2d_spiral(tmp_path: Path) -> None:
    store = WorldStore(tmp_path)

    # 1. hard_occupancy 重叠拦截
    with pytest.raises(WorldInvariantError) as e_ho:
        store.commit(
            WorldTransaction(
                add_hard_occupancy=[Box(x0=0, y0=0, x1=20, y1=20)],
                lease_districts=[DistrictLease(district_id="d1", kind="bus", bounds=Box(x0=10, y0=10, x1=30, y1=30))],
            )
        )
    assert e_ho.value.invariant == "spatial"

    # 2. ExternalPort 内嵌格 / 归属错误 / 重复 ID 拦截
    with pytest.raises(WorldInvariantError) as e_port:
        store.commit(
            WorldTransaction(
                lease_districts=[
                    DistrictLease(
                        district_id="d-bad-port",
                        kind="quality",
                        bounds=Box(x0=0, y0=0, x1=20, y1=20),
                        ports=[
                            ExternalPort(
                                port_id="p-in",
                                district_id="d-bad-port",
                                kind="belt",
                                direction="N",
                                flow="in",
                                resource="iron-plate",
                                tile=(0, 0),  # 落在内部，非法
                                edge="N",
                            )
                        ],
                    )
                ]
            )
        )
    assert e_port.value.invariant == "spatial"

    # 3. CorridorLease 间重叠拦截
    store.commit(
        WorldTransaction(
            lease_corridors=[CorridorLease(corridor_id="c1", kind="belt_trunk", boxes=[Box(x0=50, y0=0, x1=60, y1=50)])]
        )
    )
    with pytest.raises(WorldInvariantError) as e_cor:
        store.commit(
            WorldTransaction(
                lease_corridors=[CorridorLease(corridor_id="c2", kind="pipe_trunk", boxes=[Box(x0=40, y0=20, x1=80, y1=24)])]
            )
        )
    assert e_cor.value.invariant == "spatial"

    # 4. 观测性同步玩家地块落入既有领地：不应锁死 commit；但新领地靠近玩家地块必须被拦
    store.commit(
        WorldTransaction(
            lease_districts=[DistrictLease(district_id="old-bus", kind="bus", bounds=Box(x0=100, y0=100, x1=140, y1=140))]
        )
    )
    store.commit(WorldTransaction(add_human_tiles=[(120, 120)]))  # 观测同步成功不锁死
    store.commit(WorldTransaction(add_human_tiles=[(300, 300)]))
    with pytest.raises(WorldInvariantError) as e_new2:
        store.commit(
            WorldTransaction(
                lease_districts=[DistrictLease(district_id="new-near2", kind="mall", bounds=Box(x0=302, y0=300, x1=320, y1=320))]
            )
        )
    assert e_new2.value.invariant == "spatial"

    # 5. spatial_registry() 同步包含 AssetLedger.player_tile_set()，find_free_box 绝不会选出 commit 拒绝的区域
    store.commit(
        WorldTransaction(
            upsert_assets=[AssetRecord(asset_id="p-home", name="chest", x=500, y=500, w=2, h=2, owner="player")]
        )
    )
    reg = store.snapshot().spatial_registry()
    free = reg.find_free_box(16, 16, anchor=(500, 500), step=8)
    assert free is not None
    store.commit(WorldTransaction(lease_districts=[DistrictLease(district_id="found-ok", kind="mall", bounds=free)]))

    # 6. find_free_box 非法尺寸校验 + 2D 全环螺旋（8 方向全堵时命中非对角环点 (2*step, 1*step)）
    with pytest.raises(ValueError):
        reg.find_free_box(0, 10)
    store2 = WorldStore(tmp_path / "spiral")
    # 堵住原点及所有 8 条射线上的 ring=1,2 位置，留空 (20, 10)
    blockers = [Box(x0=0, y0=0, x1=4, y1=4)]
    for ring in (1, 2):
        d = ring * 10
        for dx, dy in ((d, 0), (-d, 0), (0, d), (0, -d), (d, d), (-d, d), (d, -d), (-d, -d)):
            blockers.append(Box(x0=dx, y0=dy, x1=dx + 4, y1=dy + 4))
    store2.commit(WorldTransaction(add_hard_occupancy=blockers))
    box_2d = store2.snapshot().spatial_registry().find_free_box(4, 4, anchor=(0, 0), step=10, max_rings=2, pad=1)
    assert box_2d is not None  # 若仍是旧 8 射线搜索则会返回 None

    # 7. 表面名大小写归一缓存一致
    store.commit(WorldTransaction(set_active_district="bus-main"), surface="Nauvis")
    assert store.snapshot("nauvis").active_district == "bus-main"
    assert store.path_for("Nauvis") == store.path_for("nauvis")


def test_world_store_flow_invariants_and_spare_alignment(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        FlowContract(
            contract_id="bad-dir",
            producer_module="m1",
            consumer_target="bus_public",
            item="iron-plate",
            contract_rate=5.0,
            machine_capacity=5.0,
            direction="invalid",  # type: ignore[arg-type]
        )

    store = WorldStore(tmp_path)
    # contract_rate > machine_capacity -> 拦截
    with pytest.raises(WorldInvariantError) as e_cap:
        store.commit(
            WorldTransaction(
                upsert_contracts=[
                    FlowContract(
                        contract_id="over-promise",
                        producer_module="m1",
                        consumer_target="bus_public",
                        item="iron-plate",
                        contract_rate=20.0,
                        machine_capacity=10.0,
                    )
                ]
            )
        )
    assert e_cap.value.invariant == "flow"

    # quota_delivered > quota_limit -> 拦截
    with pytest.raises(WorldInvariantError) as e_q:
        store.commit(
            WorldTransaction(
                upsert_contracts=[
                    FlowContract(
                        contract_id="bad-quota",
                        producer_module="m1",
                        consumer_target="depot_quota",
                        item="iron-plate",
                        contract_rate=5.0,
                        machine_capacity=5.0,
                        quota_limit=100,
                        quota_delivered=120,
                    )
                ]
            )
        )
    assert e_q.value.invariant == "flow"

    # spare_rate() 仅统计 bus_public 合同，与 assert_contracts_balanced() 语义一致
    snap = store.commit(
        WorldTransaction(
            upsert_contracts=[
                FlowContract(
                    contract_id="pub-sup",
                    producer_module="m1",
                    consumer_target="bus_public",
                    item="iron-plate",
                    contract_rate=10.0,
                    machine_capacity=10.0,
                    direction="supply",
                ),
                FlowContract(
                    contract_id="priv-sup",
                    producer_module="m-priv",
                    consumer_target="m-dedicated",
                    item="iron-plate",
                    contract_rate=30.0,
                    machine_capacity=30.0,
                    direction="supply",
                ),
            ]
        )
    )
    assert snap.flow_ledger().spare_rate("iron-plate") == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# Finding #7: CapabilityProfile wiring, derive_flow_contracts, L5 compilers, C3 default
# ---------------------------------------------------------------------------


def test_capability_wiring_flow_contracts_and_l5_compilers(tmp_path: Path) -> None:
    assert RconSettings().transport == Transport.FAI_COMMAND

    data = bundled()
    tech = TechState.everything()
    cap_no_meter = build_capability_profile("nauvis", BuildMode.CHARACTER, TechState.from_export({}, {}))
    assert cap_no_meter.can_use_circuit_meters is False

    # Planner.can_meter 优先听从 ctx.capability.can_use_circuit_meters
    p = Planner(PlanContext(data=data, tech=tech, capability=cap_no_meter))
    assert p.can_meter is False

    # derive_flow_contracts: 未真实挂载 _meter_rate/_quota 时绝不虚标 meter_enforced=True
    cap_ok = build_capability_profile("nauvis", BuildMode.GHOST, tech)
    fake_plan = Plan(
        id="p-test",
        product="electronic-circuit",
        rate=5.0,
        steps=[
            PlanStep(
                id="s-unmetered",
                kind="circuit",
                title="unmetered overcap",
                item="electronic-circuit",
                rate=5.0,
                outputs={"electronic-circuit": 10.0},
                params={"_to_end": True},
            ),
            PlanStep(
                id="s-metered",
                kind="smelting",
                title="metered",
                item="iron-plate",
                rate=8.0,
                outputs={"iron-plate": 15.0},
                params={"_meter_rate": 6.0},
            ),
        ],
    )
    contracts = derive_flow_contracts(fake_plan, cap_ok)
    c_unm = next(c for c in contracts if c.producer_module == "s-unmetered")
    c_met = next(c for c in contracts if c.producer_module == "s-metered")
    assert c_unm.meter_enforced is False
    assert c_met.meter_enforced is True
    assert c_met.contract_rate == pytest.approx(6.0)

    # Nuclear / Platform / Research 编译器在提供 capability 时自动编译 exec_units
    ctx = PlanContext(data=data, tech=tech, capability=cap_ok, mine=False)
    nuc = NuclearCompiler().compile_nuclear(ctx, plan_id="p-nuc", target_mw=40.0)
    assert len(nuc.exec_units) == len(nuc.steps) > 0

    plat, _, _ = PlatformCompiler().compile_platform(
        PlanContext(data=bundled_space_age(), tech=tech, capability=cap_ok, mine=False),
        plan_id="p-plat",
    )
    assert len(plat.exec_units) == len(plat.steps) > 0

    # ResearchCompiler
    tech_res = TechState.from_export(
        {
            "automation-2": {
                "r": False,
                "p": [],
                "i": [["automation-science-pack", 1]],
                "n": 40,
                "s": 15.0,
                "u": ["assembling-machine-2"],
            }
        },
        {r: {"e": True} for r in data.recipes},
    )
    rplan, _ = ResearchCompiler().compile_research(
        PlanContext(data=data, tech=tech_res, capability=cap_ok, mine=False),
        plan_id="p-res",
        tech_name="automation-2",
        labs=2,
    )
    assert len(rplan.exec_units) == len(rplan.steps) > 0

    # BotMallCompiler 租赁 mall-1 + BusDistrictCompiler.switch_district("mall-1") 不被篡改为 bus-mall-1
    store = WorldStore(tmp_path)
    bus_comp = BusDistrictCompiler(store, data)
    bus_comp.create_bus_district("nauvis", "main", 0, 0, initial_lanes=["iron-plate"])
    mall_comp = BotMallCompiler(store)
    mres = mall_comp.compile_mall(PlanContext(data=data, tech=tech), tier="mid", lease_in_store=True)
    assert mres["district_id"] == "mall-1"
    sw = bus_comp.switch_district("nauvis", "mall-1")
    assert sw["district_id"] == "mall-1"

    # BusDistrictCompiler.save_bus() 拦截越出固定边界的模块
    bm = bus_comp.load_bus("nauvis", "bus-main")
    assert bm is not None
    # 构造一个超宽的越界槽位
    bm.add_module(build_smelting(SmeltingSpec(product="iron-plate", furnaces=8), data), "smelt-ok", "smelting")
    bm.state.modules[-1].x = 999
    with pytest.raises(CommandError, match="超出总线领地"):
        bus_comp.save_bus("nauvis", "bus-main", bm)


# ---------------------------------------------------------------------------
# Round-2 Skeptical Review Regressions (#8–#18)
# ---------------------------------------------------------------------------


def test_runtime_s_margin_delegates_to_perception_and_robonet_pads_boundary(tmp_path: Path) -> None:
    def _scan(args: dict[str, Any]) -> dict[str, Any]:
        (ax0, ay0), (ax1, ay1) = args["area"]
        rows = [
            "".join("H" if (x, y) == (-1, 4) else "." for x in range(ax0, ax1))
            for y in range(ay0, ay1)
        ]
        return {"x0": ax0, "y0": ay0, "rows": rows, "belts": []}

    bridge = _RecordingBridge({
        "get_config": {"human_margin": 5},
        "generate_chunks": {"missing": 0},
        "scan_area": _scan,
        "read_map_tags": {"zones": [], "no_ai": []},
    })
    rt = FactoryRuntime(Settings(state_file=tmp_path / "m.json"), bridge)
    assert rt.s_margin() == 5
    assert rt.power_macros.s_margin() == 5

    # 玩家建筑位于矩形 [0,0,12,12) 左侧 1 格 (-1,4)，margin=5 时绝不可在 x<=4 落任何实体（含 feeder）
    res = rt.robonet.plan_robonet_grid(
        0, 0, 12, 12, spacing=48, charging_cluster=0, storage_chests=0, include_feeder=True
    )
    all_ents = list(res["layout"].entities) + (list(res["feeder_layout"].entities) if res["feeder_layout"] else [])
    for ent in all_ents:
        for tx, ty in ent.tiles():
            assert not (abs(tx - (-1)) <= 5 and abs(ty - 4) <= 5), f"越界侵犯玩家边距 margin=5: {ent}"


def test_mcp_nullable_dict_args_spec_validation_and_world_context_non_bus_districts(tmp_path: Path) -> None:
    import asyncio
    import json
    from server.interface import DEFAULT_REGISTRY, mcp_server
    from server.interface.agent_loop import ToolDispatcher, format_events_prompt

    bridge = _RecordingBridge({"get_state": {"tick": 120, "surface": "nauvis"}})
    rt = FactoryRuntime(Settings(state_file=tmp_path / "mcp.json"), bridge)
    rt.live = True

    # 1. MCP list_tools Schema 合法且 call_tool 接受 params=None / 省略 params
    mcp = mcp_server.build_server()
    prev_rt = mcp_server.LAZY._rt
    mcp_server.LAZY._rt = rt
    try:
        async def _run() -> None:
            tools = await mcp.list_tools()
            assert len(tools) == 14
            wo = next(t for t in tools if t.name == "world_observe")
            assert "anyOf" in wo.input_schema["properties"]["params"]
            r_omit = await mcp.call_tool("world_observe", {"scope": "dashboard"})
            r_null = await mcp.call_tool("world_observe", {"scope": "dashboard", "params": None})
            assert not r_omit.is_error and not r_null.is_error
        asyncio.run(_run())
    finally:
        mcp_server.LAZY._rt = prev_rt

    # 2. ToolRegistry.dispatch 对缺失必填 spec 字段抛出清晰 CommandError（绝非原始 KeyError）
    for tname, args in (
        ("plan_factory", {"goal_type": "production", "spec": {}}),
        ("plan_factory", {"goal_type": "research", "spec": {}}),
        ("plan_logistics", {"kind": "mining", "spec": {}}),
        ("plan_logistics", {"kind": "robonet", "spec": {}}),
        ("plan_defense", {"action": "demolisher_killbox", "spec": {}}),
        ("space_ops", {"action": "set_schedule", "spec": {}}),
        ("space_ops", {"action": "quota_add", "spec": {}}),
    ):
        with pytest.raises(CommandError, match="缺少必填 spec 字段"):
            DEFAULT_REGISTRY.dispatch(rt, tname, args)

    # 3. world_context list_districts / switch_district 完整支持非总线领地（如 mall-1）
    rt.store.commit(
        WorldTransaction(
            lease_districts=[
                DistrictLease(district_id="bus-main", kind="bus", bounds=Box(x0=0, y0=0, x1=240, y1=96)),
                DistrictLease(district_id="mall-1", kind="mall", bounds=Box(x0=0, y0=-200, x1=60, y1=-120)),
            ]
        )
    )
    ld = DEFAULT_REGISTRY.dispatch(rt, "world_context", {"action": "list_districts"})
    assert {d["district_id"] for d in ld["districts"]} == {"bus-main", "mall-1"}
    sw = DEFAULT_REGISTRY.dispatch(rt, "world_context", {"action": "switch_district", "district": "mall-1"})
    assert sw["district_id"] == "mall-1"
    assert rt.store.snapshot("nauvis").active_district == "mall-1"

    # 4. ToolDispatcher 超长截断输出必须是合法 JSON；format_events_prompt 使用 chat_player 而非 send_game_chat
    class _HugeRT(FactoryRuntime):
        def get_factory_dashboard(self) -> dict[str, Any]:
            return {"big": ["x" * 200 for _ in range(100)]}

    rt_huge = _HugeRT(Settings(state_file=tmp_path / "huge.json"), bridge)
    trunc = ToolDispatcher(rt_huge).execute("world_observe", {"scope": "dashboard"})
    parsed = json.loads(trunc)
    assert parsed["truncated"] is True
    ep = format_events_prompt([{"type": "player_chat", "player": "Bob", "text": "hello"}])
    assert "chat_player" in ep and "send_game_chat" not in ep


def test_swarm_custom_name_persists_and_world_store_blocks_no_ai_and_nan(tmp_path: Path) -> None:
    from server.execution.swarm import EngineerSwarm

    bridge = _RecordingBridge({
        "spawn_ai_engineer": {"ok": True, "pos": {"x": 2.0, "y": 4.0}},
        "agent_status": {"agents": []},
    })
    s1 = EngineerSwarm(bridge, Settings(state_file=tmp_path / "sw.json"), state_root=tmp_path)
    s1.configure_engineers([{"id": "b1", "role": "builder", "name": "铁板工兵", "task": "扩建绿板"}])
    s2 = EngineerSwarm(bridge, Settings(state_file=tmp_path / "sw.json"), state_root=tmp_path)
    eng = s2.get_engineer("b1")
    assert eng is not None and eng.name == "铁板工兵"

    # WorldStore 阻断 AI 资产侵入 [NO_AI] 与 NaN/Inf 绕过
    store = WorldStore(tmp_path / "ws")
    store.commit(WorldTransaction(set_no_ai_boxes=[Box(x0=0, y0=0, x1=40, y1=40)]))
    with pytest.raises(WorldInvariantError) as e_noai:
        store.commit(WorldTransaction(upsert_assets=[AssetRecord(asset_id="ai-1", name="chest", x=10, y=10, owner="ai")]))
    assert e_noai.value.invariant == "assets"

    with pytest.raises(WorldInvariantError) as e_nan_p:
        store.commit(WorldTransaction(upsert_generators_mw={"g1": 10.0}, upsert_loads_mw={"l1": float("nan")}))
    assert e_nan_p.value.invariant == "power"

    with pytest.raises(WorldInvariantError) as e_inf_p:
        store.commit(WorldTransaction(upsert_generators_mw={"g1": float("inf")}))
    assert e_inf_p.value.invariant == "power"

    with pytest.raises(WorldInvariantError) as e_nan_f:
        store.commit(
            WorldTransaction(
                upsert_contracts=[
                    FlowContract(
                        contract_id="c-nan",
                        producer_module="m1",
                        consumer_target="bus_public",
                        item="iron-plate",
                        contract_rate=float("nan"),
                        machine_capacity=10.0,
                    )
                ]
            )
        )
    assert e_nan_f.value.invariant == "flow"


def test_execute_units_real_evolution_dispatch_idempotent_resume_and_hooks(tmp_path: Path) -> None:
    from server.operations.evolution import EvolutionService
    from server.world import ExecUnit

    # 1. EvolutionProposal.all_exec_units() 真实调度 build_power_block / add_meters（绝非静默 noop）
    store = WorldStore(tmp_path / "evo")
    store.commit(
        WorldTransaction(
            upsert_generators_mw={"steam": 10.0},
            upsert_loads_mw={"m1": 8.0},
            upsert_contracts=[
                FlowContract(
                    contract_id="c1",
                    producer_module="m1",
                    consumer_target="bus_public",
                    item="iron-plate",
                    contract_rate=10.0,
                    machine_capacity=10.0,
                    meter_enforced=False,
                )
            ],
        )
    )
    prop = EvolutionService(store).build_proposal(
        "nauvis",
        proposal_id="evo-1",
        kind="upgrade_tier",
        target_modules=["m1"],
        delta_power_mw=5.0,
        new_capacities={"m1": 20.0},
    )
    called: list[tuple[str, Any]] = []
    rt = FactoryRuntime(Settings(state_file=tmp_path / "evo" / "base_state.json"), _RecordingBridge())
    rt.power_macros.build_power_block = lambda target_mw, build_mode=None, kind="steam": (  # type: ignore[method-assign]
        called.append(("power", (target_mw, kind))) or {"ok": True, "job": None}
    )
    rt.retrofits.add_meters = lambda module_id=None, build_mode=None, apply=True: (  # type: ignore[method-assign]
        called.append(("meter", module_id)) or {"ok": True, "modules": [{"id": module_id, "ok": True}]}
    )
    exec_res = rt.execute_units(prop.all_exec_units(), build_mode="instant")
    assert exec_res["ok"] is True
    assert all(not r.get("noop") for r in exec_res["results"])
    assert [c[0] for c in called] == ["power", "meter"]
    assert called[1][1] == "m1"

    # 2. execute_units 在 submitted 状态下重试绝不重复发 build
    job_states = iter([{"state": "running", "id": 77}, {"state": "running", "id": 77}, {"state": "done", "id": 77}])
    b2 = _RecordingBridge({
        "build": {"accepted": True, "job": 77},
        "job_status": lambda _: next(job_states),
    })
    rt2 = FactoryRuntime(Settings(state_file=tmp_path / "u2" / "s.json"), b2)
    u = ExecUnit(unit_id="u-idem", kind="build_entities", entities=[{"n": "iron-chest", "x": 0.5, "y": 0.5}], barrier=True)
    r1 = rt2.execute_units([u], build_mode="character", wait_barrier=False)
    assert r1["ok"] is False and r1["barrier_waiting"]["job"] == 77
    r2 = rt2.execute_units([u], build_mode="character", wait_barrier=False)
    assert r2["ok"] is False and r2["barrier_waiting"]["job"] == 77
    r3 = rt2.execute_units([u], build_mode="character", wait_barrier=False)
    assert r3["ok"] is True and u.status == "done"
    assert sum(1 for cmd, _ in b2.calls if cmd == "build") == 1

    # 3. DeferredHookDispatcher.flush: 已激活线路的钩子不被其他未完成线路卡死
    st3 = WorldStore(tmp_path / "hk3")
    register_deferred_hook(
        st3,
        "nauvis",
        DeferredHook(hook_id="h-l1", on="station_built", action="spawn_train_and_schedule", params={"kind": "direct", "line_id": "l1"}),
    )
    register_deferred_hook(
        st3,
        "nauvis",
        DeferredHook(hook_id="h-l2", on="station_built", action="spawn_train_and_schedule", params={"kind": "direct", "line_id": "l2"}),
    )

    class _FakeRailPartial:
        def activate_pending_trains(self, build_mode: str | None = None) -> dict[str, Any]:
            return {"activated": [], "pending": [{"id": "l2", "reason": "ghost"}]}

    fl = DeferredHookDispatcher(st3).flush("nauvis", rail_direct=_FakeRailPartial())
    assert [x["hook_id"] for x in fl["fired"]] == ["h-l1"]
    assert fl["pending"] == ["h-l2"]


def test_setup_scripts_point_to_interface_cli() -> None:
    repo = Path(__file__).resolve().parent.parent
    sh = (repo / "scripts" / "setup.sh").read_text(encoding="utf-8")
    bat = (repo / "scripts" / "setup_windows.bat").read_text(encoding="utf-8")
    assert "-m server.interface.cli" in sh and "-m server.cli" not in sh
    assert "-m server.interface.cli" in bat and "-m server.cli" not in bat


# ---------------------------------------------------------------------------
# Round-3 Verification Fixes: -m zero-warning, live human_margin TTL,
# RetrofitService <-> EvolutionService ledger, BusDistrictCompiler bounds
# ---------------------------------------------------------------------------


def test_lazy_interface_and_core_module_execution_zero_runtime_warning() -> None:
    import json
    import subprocess
    import sys
    import server.core
    import server.interface

    # 1. PEP 562 延迟导出完整保留所有包级符号与子模块访问
    for sym in server.interface.__all__:
        assert getattr(server.interface, sym) is not None
    assert hasattr(server.interface, "mcp_server")
    assert hasattr(server.interface, "agent_loop")
    assert hasattr(server.interface, "cli")
    assert set(server.interface.__all__) <= set(dir(server.interface))
    for sym in server.core.__all__:
        assert getattr(server.core, sym) is not None

    repo = Path(__file__).resolve().parent.parent

    # 2. -m 执行 cli / agent_loop / core.cli / rcon_client 严禁任何 runpy RuntimeWarning
    for mod, extra in (
        ("server.interface.cli", ["--help"]),
        ("server.interface.agent_loop", ["--help"]),
        ("server.core.cli", ["--help"]),
    ):
        proc = subprocess.run(
            [sys.executable, "-W", "error::RuntimeWarning", "-m", mod, *extra],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, f"{mod} failed: {proc.stderr}"
        assert "RuntimeWarning" not in proc.stderr

    proc_rcon = subprocess.run(
        [sys.executable, "-W", "error::RuntimeWarning", "-m", "server.core.rcon_client"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert "RuntimeWarning" not in proc_rcon.stderr
    assert proc_rcon.returncode == 2  # 无子命令时返回用法退出码 2，而非 RuntimeWarning 异常

    # 3. Live MCP stdio 交互握手（按协议逐帧读取响应后再关闭 stdin，杜绝 EOF 竞态）零 RuntimeWarning 返回全部 14 工具
    proc_mcp = subprocess.Popen(
        [sys.executable, "-W", "error::RuntimeWarning", "-m", "server.interface.mcp_server"],
        cwd=repo,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc_mcp.stdin is not None and proc_mcp.stdout is not None and proc_mcp.stderr is not None
    try:
        proc_mcp.stdin.write(
            json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-stdio", "version": "1.0"},
                },
            }) + "\n"
        )
        proc_mcp.stdin.flush()
        init_line = proc_mcp.stdout.readline()
        assert init_line, "MCP initialize 未返回响应"
        init_resp = json.loads(init_line)
        assert init_resp.get("id") == 1

        proc_mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc_mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
        proc_mcp.stdin.flush()
        tools_line = proc_mcp.stdout.readline()
        assert tools_line, "MCP tools/list 未返回响应"
        tools_resp = json.loads(tools_line)
        assert tools_resp.get("id") == 2

        proc_mcp.stdin.close()
        stderr_out = proc_mcp.stderr.read()
        rc = proc_mcp.wait(timeout=15)
    finally:
        if proc_mcp.poll() is None:
            proc_mcp.kill()
            proc_mcp.wait(timeout=5)

    assert rc == 0, f"mcp_server stderr={stderr_out}"
    assert "RuntimeWarning" not in stderr_out
    listed_names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert len(listed_names) == 14
    assert listed_names == {
        "world_observe", "world_events", "world_context", "calc_ratio",
        "plan_factory", "plan_logistics", "plan_terrain", "plan_defense",
        "evolve_factory", "space_ops", "execute_plan", "bootstrap_starter",
        "manage_engineers", "chat_player",
    }


def test_perception_human_margin_live_refresh_ttl_and_invalidation(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.perception.scanner as scanner_mod

    now = [100.0]
    monkeypatch.setattr(scanner_mod.time, "monotonic", lambda: now[0])

    live_cfg = {"human_margin": 3}
    calls: list[tuple[str, dict[str, Any]]] = []

    class _LiveCfgBridge:
        def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
            payload = dict(args or {})
            calls.append((cmd, payload))
            if cmd == "get_config":
                return dict(live_cfg)
            if cmd == "set_config":
                live_cfg.update(payload)
                return {"ok": True, **live_cfg}
            if cmd == "export_prototypes":
                return {}
            return {}

    pe = PerceptionEngine(Settings(), _LiveCfgBridge(), margin_ttl_s=5.0)

    # 1. 首次读取返回 3，TTL 内复用缓存不刷爆 RCON
    assert pe.human_margin() == 3
    assert pe.human_margin() == 3
    assert sum(1 for c, _ in calls if c == "get_config") == 1

    # 2. 玩家在游戏内热改 Mod 设置（fai-human-margin=7）：TTL 到期后自动生效
    live_cfg["human_margin"] = 7
    now[0] += 5.1
    assert pe.human_margin() == 7
    assert sum(1 for c, _ in calls if c == "get_config") == 2

    # 3. refresh_game_data() 立即失效缓存（无需等 TTL）
    live_cfg["human_margin"] = 4
    pe.refresh_game_data()
    assert pe.human_margin() == 4
    assert sum(1 for c, _ in calls if c == "get_config") == 3

    # 4. set_config() 立即失效缓存并拾取新值
    pe.set_config({"human_margin": 6})
    assert pe.human_margin() == 6

    # 5. force_refresh=True 立即重读，且 C1 仍硬下限 >= 2
    live_cfg["human_margin"] = 0
    assert pe.human_margin(force_refresh=True) == 2

    # 6. 切换 bridge 立即失效旧缓存；瞬时 RCON 异常保守沿用原更严安全边距且不缓存降级值
    pe.bridge = _RecordingBridge({"get_config": {"human_margin": 9}})
    assert pe.human_margin() == 9

    flaky = {"fail": False, "margin": 6}

    class _FlakyBridge:
        def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
            if flaky["fail"]:
                raise RuntimeError("rcon timeout")
            return {"human_margin": flaky["margin"]}

    pe.bridge = _FlakyBridge()
    assert pe.human_margin() == 6
    now[0] += 6.0
    flaky["fail"] = True
    assert pe.human_margin() == 6  # 传输异常绝不静默降级为 2
    flaky["fail"] = False
    flaky["margin"] = 8
    assert pe.human_margin() == 8  # 恢复后立即重读，不被 5s 缓存锁死

    # 7. bool / 非法值不污染，按 C1 下限回退 2
    pe.bridge = _RecordingBridge({"get_config": {"human_margin": True}, "ping": {}})
    assert pe.human_margin() == 2


def test_retrofit_service_evolution_ledger_runtime_enforcement_via_evolve_factory(tmp_path: Path) -> None:
    from server.interface import DEFAULT_REGISTRY
    from tests.test_commander import D, make as make_cmd
    from tests.test_modules import ModGame
    from tests.test_planner import tech_state
    from tests.test_upgrade import EARLY, LATER, UpGame

    def _tech_with_meters(names: set[str]) -> TechState:
        st = tech_state(names)
        st.enabled |= {"decider-combinator", "arithmetic-combinator", "constant-combinator"}
        return st

    # --- A. upgrade_factory 经 evolve_factory 同步 PowerLedger + FlowLedger + 限速器并拦截 C1 玩家资产 ---
    g_up = UpGame()
    rt = FactoryRuntime(Settings(state_file=tmp_path / "up" / "base_state.json"), g_up, data=D)
    rt.tech = _tech_with_meters(EARLY)
    rt.live = True
    rt.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    rt.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    assert rt.build_production_module("iron-gear-wheel", 2.0, machine_tier="assembling-machine-1", build_mode="instant")["ok"]
    mod_gear = rt.bm.state.modules[0]  # type: ignore[union-attr]
    # 预先登记平衡合同与充裕电网
    rt.store.commit(
        WorldTransaction(
            upsert_generators_mw={"steam-1": 20.0},
            upsert_loads_mw={"base": 2.0},
            can_use_circuit_meters=True,
            upsert_contracts=[
                FlowContract(
                    contract_id="c-gear",
                    producer_module=mod_gear.id,
                    consumer_target="bus_public",
                    item="iron-gear-wheel",
                    contract_rate=2.0,
                    machine_capacity=2.0,
                    meter_enforced=False,
                )
            ],
        )
    )

    # C1 守卫：若 WorldStore 登记了与待升级机器重叠的玩家资产，upgrade_factory 必须在施工前拒绝！
    asm_ent = next(e for e in mod_gear.entities if e.name == "assembling-machine-1")
    rt.store.commit(
        WorldTransaction(
            upsert_assets=[
                AssetRecord(
                    asset_id="player-protect",
                    name="assembling-machine-1",
                    x=asm_ent.x,
                    y=asm_ent.y,
                    w=asm_ent.w,
                    h=asm_ent.h,
                    owner="player",
                )
            ]
        )
    )
    rt.tech = _tech_with_meters(LATER)
    with pytest.raises(CommandError):
        DEFAULT_REGISTRY.dispatch(rt, "evolve_factory", {"action": "upgrade_factory"})
    assert g_up.upgrades == []

    # 清除该测试玩家资产后合法升级（使用干净 WorldStore）
    rt2 = FactoryRuntime(Settings(state_file=tmp_path / "up2" / "base_state.json"), UpGame(), data=D)
    rt2.tech = _tech_with_meters(EARLY)
    rt2.live = True
    rt2.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    rt2.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    assert rt2.build_production_module("iron-gear-wheel", 2.0, machine_tier="assembling-machine-1", build_mode="instant")["ok"]
    mod_gear2 = rt2.bm.state.modules[0]  # type: ignore[union-attr]
    before_cap = rt2.retrofits._module_capacity(mod_gear2, "iron-gear-wheel", tmap=rt2.bm.state.tier_map, beacons=[])
    assert before_cap >= 2.0
    rt2.store.commit(
        WorldTransaction(
            upsert_generators_mw={"steam-1": 20.0},
            upsert_loads_mw={"base": 2.0},
            can_use_circuit_meters=True,
            upsert_contracts=[
                FlowContract(
                    contract_id="c-gear",
                    producer_module=mod_gear2.id,
                    consumer_target="bus_public",
                    item="iron-gear-wheel",
                    contract_rate=before_cap,
                    machine_capacity=before_cap,
                    meter_enforced=False,
                )
            ],
        )
    )
    rt2.tech = _tech_with_meters(LATER)
    res_up = DEFAULT_REGISTRY.dispatch(rt2, "evolve_factory", {"action": "upgrade_factory"})
    assert res_up["plan"]["evolution"]["kind"] == "upgrade_tier"
    assert not res_up["run"]["left"]
    snap_up = rt2.store.snapshot("nauvis")
    # 1. PowerLedger 已记入升级增量负载
    assert any(k.startswith("evo:") for k in snap_up.power_ledger().network("main").loads)
    assert snap_up.power_ledger().total_demand_mw("main") > 2.0
    # 2. FlowLedger 合同产能提升至 1.5x（> 1.15 * contract_rate）且强制开启限速器并实装组合器
    c_gear = snap_up.flow.contracts["c-gear"]
    assert c_gear.machine_capacity == pytest.approx(before_cap * 1.5)
    assert c_gear.meter_enforced is True
    assert rt2.bm is not None and rt2.bm.state.modules[0].info.get("meter")

    # --- B. WorldStore PowerLedger 紧张时，plan_upgrade 自动前置补电步 ---
    rt_tight = FactoryRuntime(Settings(state_file=tmp_path / "tight" / "base_state.json"), UpGame(), data=D)
    rt_tight.tech = tech_state(EARLY)
    rt_tight.live = True
    rt_tight.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    rt_tight.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    assert rt_tight.build_production_module("iron-gear-wheel", 2.0, machine_tier="assembling-machine-1", build_mode="instant")["ok"]
    # 即使 game budget 宽松，WorldStore PowerLedger 处于 94% 满载 -> 演进增量超 95% 必须前置补电！
    rt_tight.store.commit(
        WorldTransaction(
            upsert_generators_mw={"steam-1": 2.0},
            upsert_loads_mw={"base": 1.88},
        )
    )
    rt_tight.tech = tech_state(LATER)
    p_tight = DEFAULT_REGISTRY.dispatch(rt_tight, "evolve_factory", {"action": "plan_upgrade"})
    assert p_tight["steps"][0]["kind"] == "power"
    assert p_tight["evolution"]["prerequisite_power"] >= 1

    # --- C. fill_modules 经 evolve_factory 提交 PowerLedger & FlowLedger 合同更新 ---
    g_mod = ModGame()
    rt_m = FactoryRuntime(Settings(state_file=tmp_path / "mod" / "base_state.json"), g_mod, data=D)
    rt_m.tech = TechState.everything()
    rt_m.live = True
    rt_m.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    rt_m.init_main_bus(0, 0, [])
    rt_m.store.commit(
        WorldTransaction(
            upsert_generators_mw={"steam-1": 50.0},
            upsert_loads_mw={"base": 5.0},
            can_use_circuit_meters=True,
            upsert_contracts=[
                FlowContract(
                    contract_id="c-mod-gear",
                    producer_module="gear-mod",
                    consumer_target="bus_public",
                    item="iron-gear-wheel",
                    contract_rate=2.0,
                    machine_capacity=2.0,
                    meter_enforced=False,
                )
            ],
        )
    )
    g_mod.targets = [
        {"n": "assembling-machine-3", "x": 1.5, "y": 10.5, "t": "assembling-machine", "k": "iron-gear-wheel",
         "r": "iron-gear-wheel", "mo": ["", "", "", ""], "s": "working", "w": 375000.0},
    ]
    res_mod = DEFAULT_REGISTRY.dispatch(
        rt_m, "evolve_factory", {"action": "fill_modules", "spec": {"samples": 1, "interval_s": 0}}
    )
    assert not res_mod["run"]["left"]
    snap_mod = rt_m.store.snapshot("nauvis")
    assert snap_mod.power_ledger().total_demand_mw("main") > 5.0
    assert snap_mod.flow.contracts["c-mod-gear"].machine_capacity > 4.0
    assert snap_mod.flow.contracts["c-mod-gear"].meter_enforced is True

    # --- D. add_beacons 经 evolve_factory 提交 PowerLedger & FlowLedger 并自动实装限速器 ---
    rt_b, g_b = make_cmd(tmp_path / "beacon")
    g_b.power_nets = [{"id": 1, "production_w": 5_000_000, "consumption_w": 500_000}]
    rt_b.init_main_bus(0, 0, ["iron-plate"])
    assert rt_b.build_production_module("iron-gear-wheel", 2.0, machine_tier="assembling-machine-3", build_mode="instant")["ok"]
    rt_b.s.build_mode = BuildMode.INSTANT  # 工具层只在全局模式就是 instant 时才放行 build_mode="instant"
    res_b = DEFAULT_REGISTRY.dispatch(
        rt_b, "evolve_factory", {"action": "add_beacons", "spec": {"max_beacons": 4, "build_mode": "instant"}}
    )
    assert not res_b["run"]["left"]
    snap_b = rt_b.store.snapshot("nauvis")
    assert any(k.startswith("evo:") for k in snap_b.power_ledger().network("main").loads)
    assert snap_b.flow.contracts
    assert any(c.meter_enforced for c in snap_b.flow.contracts.values())
    assert rt_b.bm is not None and rt_b.bm.state.modules[0].info.get("meter")
    # 确认合法前置补电提交后不锁死后续非电网 _save()，而无前置补电的非法电网超载仍被强拦截
    rt_b._save()
    rt_b.store.commit(
        WorldTransaction(upsert_generators_mw={"g1": 5.0}, has_prerequisite_power_step=True)
    )
    with pytest.raises(WorldInvariantError) as e_pw_after:
        rt_b.store.commit(WorldTransaction(upsert_loads_mw={"extra-overload": 1.0}))
    assert e_pw_after.value.invariant == "power"


def test_runtime_save_bus_district_bounds_surface_strict_and_auto_overflow(tmp_path: Path) -> None:
    from tests.test_commander import D, FakeGame

    def _make_rt(sub: str, **kw: Any) -> FactoryRuntime:
        g = FakeGame()
        g.water_y = -2000
        rt = FactoryRuntime(Settings(state_file=tmp_path / sub / "base_state.json"), g, data=D, **kw)
        rt.live = True
        rt.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
        return rt

    # 0. 公理设计默认开启严格固定边界与自动溢出开辟
    rt_default = _make_rt("defaults")
    assert rt_default.strict_district_bounds is True
    assert rt_default.auto_overflow_district is True

    # 1. 显式兼容模式（strict_district_bounds=False, auto_overflow_district=False）：保留兼容出口，并显式暴露 bounds_overflow
    rt_surf = _make_rt("surface", strict_district_bounds=False, auto_overflow_district=False)
    rt_surf.init_main_bus(0, 0, ["iron-plate"])
    assert rt_surf.bm is not None
    rt_surf.bm.reserve(10, 225)  # 将下一个槽位推至固定边界 x1=228 外侧
    lay = build_smelting(SmeltingSpec(product="iron-plate", furnaces=4), D)
    res_s = rt_surf.place_module(lay, "smelt-overflow", "smelting", "instant")
    assert res_s.ok is True
    assert any("固定边界" in w for w in res_s.warnings)
    snap_s = rt_surf.store.snapshot("nauvis")
    lease_s = snap_s.spatial.districts["bus-main"]
    assert lease_s.bounds.as_tuple() == (-12, -36, 228, 60)  # 固定边界绝不被暗中篡改
    assert lease_s.metadata.get("bounds_overflow") is True
    assert rt_surf.list_districts()["districts"][0]["bounds_overflow"] is True
    assert rt_surf.list_buses()["buses"][0]["bounds_overflow"] is True
    # _save(strict_bounds=True) 经 BusDistrictCompiler 严格拦截
    with pytest.raises(CommandError, match="超出总线领地"):
        rt_surf._save(strict_bounds=True)

    # 2. 严格固定边界拦截模式（strict_district_bounds=True, auto_overflow_district=False）：施工前直接拦截，游戏零建造
    rt_strict = _make_rt("strict", strict_district_bounds=True, auto_overflow_district=False)
    rt_strict.init_main_bus(0, 0, ["iron-plate"])
    assert rt_strict.bm is not None
    rt_strict.bm.reserve(10, 225)
    res_blk = rt_strict.place_module(lay, "smelt-blocked", "smelting", "instant")
    assert res_blk.ok is False
    assert "固定边界" in res_blk.reason and "allocate_overflow_district" in res_blk.reason

    # 3. 自动溢出开辟模式（auto_overflow_district=True）：自动向 SpatialRegistry 申请 bus-2 并无碰撞落地
    rt_auto = _make_rt("auto", auto_overflow_district=True)
    rt_auto.init_main_bus(0, 0, ["iron-plate"])
    assert rt_auto.bm is not None
    rt_auto.bm.reserve(10, 225)
    res_ov = rt_auto.place_module(lay, "smelt-auto-b2", "smelting", "instant")
    assert res_ov.ok is True, res_ov
    assert rt_auto.active_district_id == "bus-2"
    assert any("bus-2" in w for w in res_ov.warnings)
    snap_a = rt_auto.store.snapshot("nauvis")
    assert set(snap_a.spatial.districts) == {"bus-main", "bus-2"}
    assert not snap_a.spatial.districts["bus-main"].bounds.overlaps(snap_a.spatial.districts["bus-2"].bounds)
    assert not snap_a.spatial.districts["bus-2"].metadata.get("bounds_overflow")

    # 4. auto_overflow_district 对需要总线输入车道（iron-plate）的加工模块自动导出西侧 ExternalPort 并落地成功
    rt_gear = _make_rt("auto_gear", auto_overflow_district=True)
    rt_gear.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    assert rt_gear.bm is not None
    rt_gear.bm.reserve(10, 225)
    res_gear = rt_gear.build_production_module("iron-gear-wheel", 2.0, build_mode="instant")
    assert res_gear["ok"] is True, res_gear
    assert rt_gear.active_district_id == "bus-2"
    b2_lease = rt_gear.store.snapshot("nauvis").spatial.districts["bus-2"]
    assert any(p.edge == "W" and p.resource == "iron-plate" and p.flow == "in" for p in b2_lease.ports)

    # 5. auto_overflow_district 在 execute_plan 中切换领地时不丢失计划进度
    rt_plan = _make_rt("auto_plan", auto_overflow_district=True)
    rt_plan.init_main_bus(0, 0, ["iron-plate"])
    assert rt_plan.bm is not None
    rt_plan.bm.reserve(10, 225)
    p_ov = rt_plan.plan_production("iron-plate", 2.0, mine=False, reuse=False)
    r_ov = rt_plan.execute_plan(p_ov["id"], "instant")
    assert not r_ov["left"]
    assert p_ov["id"] in rt_plan.plans
    saved_rec = rt_plan.store.snapshot("nauvis").plans[p_ov["id"]]
    assert all(s.status == "submitted" for s in saved_rec.plan.steps)

    # 6. auto_overflow_district 结合实时地形避开 bus-main 东侧大湖（绝不盲目落进湖里）
    g_lake = FakeGame()
    g_lake.water_y = -2000
    g_lake.lakes = [(235, -100, 551, 151)]
    rt_lake = FactoryRuntime(Settings(state_file=tmp_path / "lake" / "base_state.json"), g_lake, data=D, auto_overflow_district=True)
    rt_lake.live = True
    rt_lake.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    rt_lake.init_main_bus(0, 0, ["iron-plate"])
    assert rt_lake.bm is not None
    rt_lake.bm.reserve(10, 225)
    res_lake = rt_lake.place_module(lay, "smelt-lake", "smelting", "instant")
    assert res_lake.ok is True, res_lake
    b2_lake_box = rt_lake.store.snapshot("nauvis").spatial.districts["bus-2"].bounds
    assert not b2_lake_box.overlaps(Box(x0=235, y0=-100, x1=551, y1=151))
    assert not b2_lake_box.overlaps(rt_lake.store.snapshot("nauvis").spatial.districts["bus-main"].bounds)

    # 7. 空表面 list_buses() 同样包含 bounds_overflow=False；set_config 同步 human_margin 至 WorldStore
    rt_empty = _make_rt("empty")
    assert rt_empty.list_buses()["buses"][0]["bounds_overflow"] is False
    rt_empty.bridge = _RecordingBridge({"set_config": {"ok": True}, "get_config": {"human_margin": 6}})
    rt_empty.set_config({"human_margin": 6})
    assert rt_empty.store.snapshot("nauvis").spatial.human_margin == 6


def test_retrofit_evolution_edge_cases_c1_tiles_meter_preflight_consume_beacons_and_power_ledger(tmp_path: Path) -> None:
    from server.interface import DEFAULT_REGISTRY
    from tests.test_commander import D, FakeGame, make as make_cmd
    from tests.test_modules import ModGame
    from tests.test_planner import tech_state
    from tests.test_upgrade import EARLY, LATER, UpGame

    def _tech_with_meters(names: set[str]) -> TechState:
        st = tech_state(names)
        st.enabled |= {"decider-combinator", "arithmetic-combinator", "constant-combinator"}
        return st

    # 1. C1 守卫覆盖 spatial.human_tiles + no_ai_boxes（即使没有 AssetRecord 也不放行）
    g_c1 = UpGame()
    rt_c1 = FactoryRuntime(Settings(state_file=tmp_path / "c1" / "base_state.json"), g_c1, data=D)
    rt_c1.tech = tech_state(EARLY)
    rt_c1.live = True
    rt_c1.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    rt_c1.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    assert rt_c1.build_production_module("iron-gear-wheel", 2.0, machine_tier="assembling-machine-1", build_mode="instant")["ok"]
    asm = next(e for e in rt_c1.bm.state.modules[0].entities if e.name == "assembling-machine-1")  # type: ignore[union-attr]
    rt_c1.store.commit(
        WorldTransaction(
            upsert_generators_mw={"g": 20.0},
            add_human_tiles=[(asm.x, asm.y)],
            set_no_ai_boxes=[Box(x0=asm.x, y0=asm.y, x1=asm.x + 3, y1=asm.y + 3)],
        )
    )
    rt_c1.tech = _tech_with_meters(LATER)
    with pytest.raises(CommandError):
        DEFAULT_REGISTRY.dispatch(rt_c1, "evolve_factory", {"action": "upgrade_factory"})
    assert g_c1.upgrades == []

    # 2. 未装限速器的真实存量模块：限速器位受阻时在施工前预检中止（零改造、不向 WorldStore 虚报 meter_enforced）；解除后实装组合器
    class _BlockMeterGame(UpGame):
        block_meters = False

        def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
            args = args or {}
            if (
                self.block_meters
                and cmd == "check_placement"
                and any(
                    e.get("n") in ("arithmetic-combinator", "decider-combinator", "constant-combinator")
                    for e in (args.get("entities") or [])
                )
            ):
                return {"conflicts": [{"i": 1, "x": 0, "y": 0, "reason": "water"}], "preflight": {"conflict": 1}}
            return super().call(cmd, args)

    g_m = _BlockMeterGame()
    rt_m = FactoryRuntime(Settings(state_file=tmp_path / "meter_blk" / "base_state.json"), g_m, data=D)
    rt_m.tech = tech_state(EARLY)  # 建线时未解锁电路网络 -> 模块确实无 meter
    rt_m.live = True
    rt_m.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    rt_m.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    assert rt_m.build_production_module("iron-gear-wheel", 2.0, machine_tier="assembling-machine-1", build_mode="instant")["ok"]
    mod0 = rt_m.bm.state.modules[0]  # type: ignore[union-attr]
    assert not mod0.info.get("meter")
    cap0 = rt_m.retrofits._module_capacity(mod0, "iron-gear-wheel", tmap=rt_m.bm.state.tier_map, beacons=[])
    rt_m.store.commit(
        WorldTransaction(
            upsert_generators_mw={"g": 20.0},
            can_use_circuit_meters=True,
            upsert_contracts=[
                FlowContract(
                    contract_id="c-real-meter",
                    producer_module=mod0.id,
                    consumer_target="bus_public",
                    item="iron-gear-wheel",
                    contract_rate=cap0,
                    machine_capacity=cap0,
                    meter_enforced=False,
                )
            ],
        )
    )
    rt_m.tech = _tech_with_meters(LATER)
    g_m.block_meters = True
    r_blk = DEFAULT_REGISTRY.dispatch(rt_m, "evolve_factory", {"action": "upgrade_factory"})
    assert g_m.upgrades == []
    assert r_blk["run"]["results"][0]["ok"] is False
    assert "限速器预检失败" in r_blk["run"]["results"][0]["reason"]
    assert rt_m.store.snapshot("nauvis").flow.contracts["c-real-meter"].meter_enforced is False

    g_m.block_meters = False
    r_ok = DEFAULT_REGISTRY.dispatch(rt_m, "evolve_factory", {"action": "upgrade_factory"})
    assert len(g_m.upgrades) == 1
    assert bool(rt_m.bm.state.modules[0].info.get("meter"))  # type: ignore[union-attr]
    assert r_ok["run"]["results"][0]["evolution"]["meters"][0]["ok"] is True
    assert rt_m.store.snapshot("nauvis").flow.contracts["c-real-meter"].meter_enforced is True

    # 3. fill_modules 绝不篡改 direction="consume" 消费合同
    g_mod = ModGame()
    rt_con = FactoryRuntime(Settings(state_file=tmp_path / "con" / "base_state.json"), g_mod, data=D)
    rt_con.tech = TechState.everything()
    rt_con.live = True
    rt_con.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    rt_con.init_main_bus(0, 0, [])
    rt_con.store.commit(
        WorldTransaction(
            upsert_generators_mw={"g": 50.0},
            can_use_circuit_meters=True,
            upsert_contracts=[
                FlowContract(
                    contract_id="c-sup",
                    producer_module="gear-ext",
                    consumer_target="bus_public",
                    item="iron-gear-wheel",
                    contract_rate=5.0,
                    machine_capacity=5.0,
                    direction="supply",
                ),
                FlowContract(
                    contract_id="c-con",
                    producer_module="bus_public",
                    consumer_target="red-sci",
                    item="iron-gear-wheel",
                    contract_rate=2.0,
                    machine_capacity=2.0,
                    direction="consume",
                ),
            ],
        )
    )
    g_mod.targets = [
        {"n": "assembling-machine-3", "x": 1.5, "y": 10.5, "t": "assembling-machine", "k": "iron-gear-wheel",
         "r": "iron-gear-wheel", "mo": ["", "", "", ""], "s": "working", "w": 375000.0},
    ]
    DEFAULT_REGISTRY.dispatch(rt_con, "evolve_factory", {"action": "fill_modules", "spec": {"samples": 1, "interval_s": 0}})
    snap_con = rt_con.store.snapshot("nauvis")
    assert snap_con.flow.contracts["c-sup"].machine_capacity > 10.0
    assert snap_con.flow.contracts["c-con"].machine_capacity == pytest.approx(2.0)
    assert snap_con.flow.contracts["c-con"].meter_enforced is False

    # 4. 冷启动无 power_budget 时 plan_beacons 不产生与 steps 矛盾的虚假前置补电提案；被拒的插件塔升级返回 ok=False 且零记账
    rt_cold, _ = make_cmd(tmp_path / "cold")
    rt_cold.init_main_bus(0, 0, ["iron-plate"])
    assert rt_cold.build_production_module("iron-gear-wheel", 2.0, machine_tier="assembling-machine-3", build_mode="instant")["ok"]
    p_cold = rt_cold.plan_beacons(max_beacons=2)
    assert [s["kind"] for s in p_cold["steps"]] == ["beacons"]
    assert p_cold["evolution"]["prerequisite_power"] == 0
    assert p_cold["evolution"]["warnings"] == []

    class _RejectBuildGame(FakeGame):
        def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
            if cmd == "build":
                return {"accepted": False, "reason": "no_permission"}
            return super().call(cmd, args)

    rt_rej = FactoryRuntime(Settings(state_file=tmp_path / "rej" / "base_state.json"), _RejectBuildGame(), data=D)
    rt_rej.live = True
    rt_rej.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    rt_rej.init_main_bus(0, 0, ["iron-plate"])
    rt_rej.store.commit(WorldTransaction(upsert_generators_mw={"g": 20.0}))
    rej_step = PlanStep(
        id="s1-beacons",
        kind="beacons",
        title="upgrade beacon",
        params={"placements": [], "upgrades": [{"n": "beacon", "x": 1.5, "y": 1.5, "mo": ["speed-module-3", "speed-module-3"], "fill": True}]},
        power_kw=500.0,
    )
    r_rej = rt_rej.retrofits._exec_beacons(rej_step, "instant")
    assert r_rej["ok"] is False and r_rej["upgraded"] == 0
    assert rt_rej.store.snapshot("nauvis").power_ledger().network("main").loads == {}

    # 5. build_power_block(kind="solar") 将真实发电装机（avg_kw / 1000）写入 WorldStore.PowerLedger
    rt_pw, _ = make_cmd(tmp_path / "pw")
    rt_pw.init_main_bus(0, 0, ["iron-plate"])
    assert rt_pw.build_smelting_line("iron-plate", 0.5, build_mode="instant")["ok"]
    bpb = rt_pw.build_power_block(5.0, build_mode="instant", kind="solar")
    assert bpb["ok"] is True
    assert rt_pw.store.snapshot("nauvis").power_ledger().total_capacity_mw("main") == pytest.approx(float(bpb["avg_kw"]) / 1000.0, rel=1e-3)
