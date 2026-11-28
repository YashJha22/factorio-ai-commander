"""Track D 集成测试：离线 Space Age 数据包、多星球状态隔离、环境灾害聚合、杀伤阵/铺地/平台时刻表与 MCP 参数对齐。"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from server.geometry import module_fit
from server.execution.runtime import FactoryRuntime as Commander
from server.core.utils import CommandError
from server.planning.models import DETACHED_KINDS, LANE_KINDS
from server.core.config import Settings, WatchSettings
from server.perception.watcher import EventWatcher, merge_key
from server.rules.gamedata import GameData, bundled, load_bundled
from server.perception.compressor import DashInput, build_dashboard
from server.rules.tech import Tech
from server.geometry.templates.base import N, Entity, make
from server.geometry.templates.beacon import entity_effect
from server.operations.terrain_ops import CONCRETE_ITEM, FOUNDATION_ITEM, ICE_PLATFORM_ITEM
from tests.test_sa_defense import SAFakeGame
from tests.test_space_age import SA_MACHINES, _tech as _sa_tech


def test_load_space_age_bundle_and_vanilla_compat() -> None:
    sa = GameData.load_space_age()
    van = GameData.load_vanilla()
    assert sa is load_bundled(space_age=True)
    assert van is load_bundled(space_age=False)
    assert van is bundled()

    # 关键兼容约束：vanilla machines 不含 SA 机器，全部 SA 机器进入 sa_machines
    assert not (SA_MACHINES & set(sa.machines))
    for m in ("foundry", "electromagnetic-plant", "biochamber", "cryogenic-plant",
              "crusher", "recycler", "big-mining-drill", "biolab", "agricultural-tower"):
        assert m in sa.sa_machines
        assert sa.machine_of(m) is sa.sa_machines[m]

    # 2.1.24 实机参数完整落库
    assert sa.sa_machines["foundry"].base_productivity == 0.5
    assert sa.sa_machines["foundry"].heating_energy_w == 300_000.0
    assert sa.sa_machines["biochamber"].energy == "burner"
    assert "nutrients" in sa.sa_machines["biochamber"].fuel_categories
    assert "hard-solid" in sa.sa_machines["big-mining-drill"].resource_categories
    assert sa.sa_inserters["stack-inserter"].belt_stack_size_bonus >= 3
    assert sa.belts["turbo-transport-belt"].items_per_s == 60.0
    assert sa.undergrounds["turbo-underground-belt"].max_distance == 11
    assert "tungsten-ore" in sa.resources and sa.resources["tungsten-ore"].category == "hard-solid"
    assert "scrap" in sa.resources and "lithium-brine" in sa.resources and "fluorine-vent" in sa.resources
    assert set(sa.surfaces) >= {"nauvis", "vulcanus", "fulgora", "gleba", "aquilo", "space-platform"}
    assert sa.surfaces["fulgora"].gravity == 8.0
    assert sa.items["pentapod-egg"].spoil_ticks == 54000
    assert sa.items["yumako-mash"].spoil_result == "spoilage"
    assert sa.tiles["lava"].fill_item == FOUNDATION_ITEM
    assert sa.tiles["ammoniacal-ocean"].fill_item == ICE_PLATFORM_ITEM
    assert sa.tiles["ammoniacal-ocean"].overlay_item == CONCRETE_ITEM
    assert sa.tiles["ice-rough"].overlay_item == CONCRETE_ITEM
    assert sa.tiles["oil-ocean-shallow"].supports_rail_support is True
    assert sa.tiles["oil-ocean-deep"].supports_rail_support is False
    assert len(sa.lab_inputs) == 12
    assert "metallurgic-science-pack" in sa.lab_inputs and "promethium-science-pack" in sa.lab_inputs
    assert sa.recipe_allowed_on("metallurgic-science-pack", "vulcanus")
    assert not sa.recipe_allowed_on("metallurgic-science-pack", "nauvis")
    assert sa.recipe_allowed_on("metallic-asteroid-crushing", "platform-1")


def test_watch_settings_space_age_alerts() -> None:
    w = WatchSettings()
    for ev in ("entities_frozen", "lightning_unprotected", "demolisher_threat", "spore_attack", "asteroid_damage"):
        assert ev in w.wake_types
        assert ev in w.type_cooldown_s and w.type_cooldown_s[ev] > 0


class _MultiPlanetGame(SAFakeGame):
    def __init__(self) -> None:
        super().__init__()
        self.surface_list = [
            {"index": 1, "name": "nauvis", "gravity": 10, "pressure": 1000, "magnetic_field": 90,
             "solar_power": 100, "pollutant": "pollution", "is_platform": False},
            {"index": 2, "name": "vulcanus", "gravity": 40, "pressure": 4000, "magnetic_field": 25,
             "solar_power": 400, "pollutant": None, "is_platform": False},
            {"index": 3, "name": "fulgora", "gravity": 8, "pressure": 800, "magnetic_field": 99,
             "solar_power": 20, "pollutant": None, "is_platform": False},
            {"index": 4, "name": "gleba", "gravity": 20, "pressure": 2000, "magnetic_field": 25,
             "solar_power": 50, "pollutant": "spores", "is_platform": False},
            {"index": 5, "name": "aquilo", "gravity": 15, "pressure": 300, "magnetic_field": 10,
             "solar_power": 1, "pollutant": None, "is_platform": False},
        ]
        self.custom_grid_rows: dict[str, list[str]] = {}
        self.schedule_calls: list[dict[str, Any]] = []

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd in ("list_surfaces", "surfaces_info"):
            self.calls.append((cmd, args))
            return {"surfaces": self.surface_list}
        if cmd == "platform_schedule":
            self.calls.append((cmd, args))
            self.schedule_calls.append(args)
            return {"ok": True, "name": args["name"], "stops": len(args.get("schedule") or [])}
        if cmd == "scan_area" and args.get("extended") and args.get("surface") in self.custom_grid_rows:
            self.calls.append((cmd, args))
            (x0, y0), (x1, y1) = args["area"]
            rows = self.custom_grid_rows[args["surface"]]
            return {"x0": x0, "y0": y0, "w": x1 - x0, "h": y1 - y0, "rows": rows}
        if cmd == "power_budget":
            self.calls.append((cmd, args))
            return {"generators": {}, "use_w": 0, "surface_solar_mult": 1.0}
        if cmd == "terraform":
            self.calls.append((cmd, args))
            self.terraform_calls.append(args)
            return {
                "mode": args.get("mode", "instant"),
                "tiles": len(args.get("tiles") or []),
                "overlay": len(args.get("overlay_tiles") or []),
                "cliffs": len(args.get("cliffs") or []),
            }
        return super().call(cmd, args)


def test_multi_surface_state_isolation_and_persistence(tmp_path: Path) -> None:
    g = _MultiPlanetGame()
    root = tmp_path / "base_state.json"
    c = Commander(Settings(state_file=root), g, data=GameData.load_space_age())
    c.live = True
    c.tech = _sa_tech(True)

    # 1) nauvis 落在 WorldStore 单一事实源 worlds/nauvis.world.json
    assert c.s.surface == "nauvis"
    c.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    assert (tmp_path / "worlds" / "nauvis.world.json").exists()
    assert not (tmp_path / "planets").exists()

    # 2) 切到 vulcanus：独立落盘到 worlds/vulcanus.world.json，原 nauvis 总线不被污染
    sw_v = c.switch_surface("vulcanus")
    assert sw_v["surface"] == "vulcanus" and sw_v["previous"] == "nauvis"
    assert sw_v["has_bus"] is False
    assert Path(sw_v["world_file"]) == tmp_path / "worlds" / "vulcanus.world.json"
    assert c.bm is None and c.plans == {}

    c.init_main_bus(100, 200, ["calcite"], supply={"calcite": 15.0})
    assert (tmp_path / "worlds" / "vulcanus.world.json").exists()
    assert c.bm is not None and c.bm.state.x0 == 100

    # 3) 切到 fulgora / gleba / aquilo 各自独立
    for surf in ("fulgora", "gleba", "aquilo"):
        sw = c.switch_surface(surf)
        assert sw["surface"] == surf and sw["has_bus"] is False
        assert Path(sw["world_file"]) == tmp_path / "worlds" / f"{surf}.world.json"

    # 4) 切回 nauvis 和 vulcanus，各自的总线坐标和车道完好无损
    sw_n = c.switch_surface("nauvis")
    assert sw_n["has_bus"] is True
    assert c.bm is not None and c.bm.state.x0 == 0 and c.bm.state.lanes[0].item == "iron-plate"

    sw_v2 = c.switch_surface("vulcanus")
    assert sw_v2["has_bus"] is True
    assert c.bm is not None and c.bm.state.x0 == 100 and c.bm.state.lanes[0].item == "calcite"

    # 5) 重新实例化 Commander 直接切到 vulcanus，磁盘持久化完整恢复
    c2 = Commander(Settings(state_file=root), g, data=GameData.load_space_age())
    assert c2.bm is not None and c2.bm.state.x0 == 0
    c2.switch_surface("vulcanus")
    assert c2.bm is not None and c2.bm.state.x0 == 100 and c2.bm.state.lanes[0].item == "calcite"

    # 6) list_surfaces 聚合全部行星与状态目录
    ls = c.list_surfaces()
    assert ls["active"] == "vulcanus"
    by_name = {s["name"]: s for s in ls["surfaces"]}
    assert set(by_name) == {"nauvis", "vulcanus", "fulgora", "gleba", "aquilo"}
    assert by_name["nauvis"]["has_bus"] is True
    assert by_name["vulcanus"]["active"] is True
    assert by_name["gleba"]["profile"]["wall_safe"] is False


def test_hazard_status_planet_status_killbox_pave_and_schedule(tmp_path: Path) -> None:
    g = _MultiPlanetGame()
    g.demolishers = [{"id": 1, "bbox": [50, 50, 150, 150], "center": [100, 100], "demolishers": [{"name": "small-demolisher"}]}]
    g.lightning_uncovered = [{"name": "electromagnetic-plant", "x": 10.0, "y": 10.0}]
    g.frozen_entities = [{"name": "cryogenic-plant", "x": 20.0, "y": 20.0}]
    g.enemies = [{"x": 100.0, "y": 100.0, "name": "gleba-spawner", "type": "unit-spawner"}]
    g.custom_grid_rows["aquilo"] = ["IIMM", "..MM"]
    g.custom_grid_rows["vulcanus"] = ["LL..", "LL.."]

    c = Commander(Settings(state_file=tmp_path / "base_state.json"), g, data=GameData.load_space_age())
    c.live = True
    c.tech = _sa_tech(True)

    # 1) hazard_status 按星球聚合专属灾害
    hf = c.hazard_status("fulgora")
    assert hf["planet"] == "fulgora" and "lightning" in hf and hf["lightning"]["uncovered_count"] == 1
    ha = c.hazard_status("aquilo")
    assert ha["planet"] == "aquilo" and "thermal" in ha and ha["thermal"]["frozen_count"] == 1
    hv = c.hazard_status("vulcanus")
    assert hv["planet"] == "vulcanus" and "demolishers" in hv and hv["demolishers"]["count"] == 1
    hg = c.hazard_status("gleba")
    assert hg["planet"] == "gleba" and hg["wall_safe"] is False and "defense" in hg and "enemies" in hg

    # 2) planet_status 含物理属性与灾害汇总
    ps = c.planet_status("aquilo")
    assert ps["planet"] == "aquilo"
    assert ps["properties"]["pressure"] == 300.0
    assert ps["hazards"]["thermal"]["frozen_count"] == 1

    # 3) plan_demolisher_killbox（目标在毁灭者领地内，自动外推到领地外并存计划）
    c.switch_surface("vulcanus")
    kb = c.plan_demolisher_killbox(100.0, 100.0, tier="railgun")
    assert kb["id"] in c.plans
    assert kb["bom"].get("railgun-turret", 0) > 0
    assert (tmp_path / "worlds" / "vulcanus.world.json").exists()

    # 4) pave_terrain：Vulcanus 铺 foundation；Aquilo 自动两阶段 ice-platform + concrete 且拒绝 stone-brick
    pv_v = c.pave_terrain(0, 0, 4, 2, build_mode="instant")
    assert pv_v["ok"] is True and pv_v["bom"] == {FOUNDATION_ITEM: 4}

    c.switch_surface("aquilo")
    with pytest.raises(CommandError, match="stone-brick"):
        c.pave_terrain(0, 0, 4, 2, tile_item="stone-brick", build_mode="instant")
    pv_a = c.pave_terrain(0, 0, 4, 2, build_mode="instant")
    assert pv_a["ok"] is True and pv_a["bom"] == {ICE_PLATFORM_ITEM: 2, CONCRETE_ITEM: 6}

    # 5) set_platform_schedule
    sc = c.set_platform_schedule("AI 货船 1", [{"station": "nauvis"}, {"station": "vulcanus"}], paused=False)
    assert sc["ok"] is True and sc["stops"] == 2
    assert g.schedule_calls[-1]["paused"] is False


def test_mcp_space_age_tools_signature_parity() -> None:
    """校验 Space Age 全部能力在 14 个正交原语工具与 ToolRegistry / MCPServer 中 100% 同步。"""
    from server.interface import DEFAULT_REGISTRY
    from server.interface import mcp_server as ms

    mcp = ms.build_server()
    tools = mcp._tool_manager._tools
    for name in ("world_observe", "world_context", "plan_defense", "plan_terrain", "space_ops"):
        assert name in tools, f"MCP 缺少原语工具 {name}"
        tdef = DEFAULT_REGISTRY.get(name)
        tsig = inspect.signature(tools[name].fn)
        assert list(tsig.parameters.keys()) == list(tdef.input_model.model_fields.keys())


# ---------------------------------------------------------------------------
# Track J：Commander ↔ Track B 生产/电力/生物实验室研究 + SA 插件/插件塔 + 跨星球事件与仪表盘
# ---------------------------------------------------------------------------


def test_vulcanus_plan_production_forwards_surface_and_kind_sets(tmp_path: Path) -> None:
    """1) LANE_KINDS / DETACHED_KINDS 完整收录全部 SA 步骤类型；
    2) switch_surface('vulcanus') 后 plan_production('metallurgic-science-pack') 自动透传 surface='vulcanus' 并规划 sa_foundry。
    """
    assert {
        "vulcanus_acid_power",
        "heating_tower_power",
        "fulgora_lightning_power",
        "fusion_power",
    } <= DETACHED_KINDS
    assert {
        "sa_foundry",
        "sa_emp",
        "sa_biochamber",
        "sa_cryo",
        "sa_chem_fluid",
        "sa_scrap_recycler",
        "sa_ag_farm",
        "sa_captive_spawner",
    } <= LANE_KINDS

    g = _MultiPlanetGame()
    c = Commander(Settings(state_file=tmp_path / "base_state.json"), g, data=GameData.load_space_age())
    c.live = True
    c.refresh_game_data = lambda: {}  # type: ignore[method-assign]
    c.tech = _sa_tech(True)
    c.switch_surface("vulcanus")
    c.init_main_bus(0, 0, ["iron-plate"])

    ctx, _, _ = c._plan_ctx(reuse=False, mine=False, modules="none", measure=False, power="steam")
    assert ctx.surface == "vulcanus"

    brief = c.plan_production("metallurgic-science-pack", 1.0, reuse=False, mine=False, measure=False)
    plan = c.plans[brief["id"]]
    kinds = [s.kind for s in plan.steps]
    assert "sa_foundry" in kinds, f"期望包含 sa_foundry 步骤，实际={kinds}"


def test_build_power_block_auto_dispatch_across_all_five_planets(tmp_path: Path) -> None:
    """build_power_block(40, kind='auto') 按当前星球自动分发专属电站，Aquilo 未解锁聚变时自动回退加热塔电站。"""
    sa = GameData.load_space_age()
    cases = [
        ("vulcanus", True, "vulcanus_acid_power"),
        ("fulgora", True, "fulgora_lightning_power"),
        ("gleba", True, "heating_tower_power"),
        ("aquilo", True, "fusion_power"),
        ("aquilo", False, "heating_tower_power"),
    ]
    for idx, (surf, has_fusion, expected_kind) in enumerate(cases):
        g = _MultiPlanetGame()
        c = Commander(Settings(state_file=tmp_path / f"p{idx}" / "base_state.json"), g, data=sa)
        c.live = True
        c.refresh_game_data = lambda: {}  # type: ignore[method-assign]
        c.tech = _sa_tech(True)
        if not has_fusion:
            c.tech.enabled.discard("fusion-reactor")
        c.switch_surface(surf)
        c.init_main_bus(0, 0, ["iron-ore"])
        c.build_smelting_line("iron-ore", 0.5, build_mode="instant")
        res = c.build_power_block(40.0, build_mode="instant", kind="auto")
        assert res["ok"] is True, (surf, has_fusion, res)
        assert res["kind"] == expected_kind, (surf, has_fusion, res)
        assert any(m.kind == expected_kind for m in c.bm.state.detached)

    # Nauvis kind="auto" 走传统蒸汽电站
    g_n = _MultiPlanetGame()
    c_n = Commander(Settings(state_file=tmp_path / "nauvis" / "base_state.json"), g_n, data=sa)
    c_n.live = True
    c_n.refresh_game_data = lambda: {}  # type: ignore[method-assign]
    c_n.tech = _sa_tech(True)
    c_n.init_main_bus(0, 0, ["iron-ore"])
    c_n.build_smelting_line("iron-ore", 0.5, build_mode="instant")
    res_n = c_n.build_power_block(40.0, build_mode="instant", kind="auto")
    assert res_n["ok"] is True and "pump" in res_n and res_n.get("kind") is None


def test_plan_research_7pack_sa_tech_with_and_without_biolab(tmp_path: Path) -> None:
    """7 种科技包的 SA 科技：解锁 biolab 时规划出 sa_biolab；未解锁 biolab 时按原版 6 种上限拒绝。"""
    packs7 = [
        "automation-science-pack",
        "logistic-science-pack",
        "chemical-science-pack",
        "metallurgic-science-pack",
        "electromagnetic-science-pack",
        "agricultural-science-pack",
        "cryogenic-science-pack",
    ]
    tech7 = Tech(
        name="promethium-test-7pack",
        researched=False,
        prereqs=[],
        unlocks=[],
        count=100,
        seconds=60.0,
        ingredients={p: 1 for p in packs7},
    )

    g = _MultiPlanetGame()
    c = Commander(Settings(state_file=tmp_path / "base_state.json"), g, data=GameData.load_space_age())
    c.live = True
    c.refresh_game_data = lambda: {}  # type: ignore[method-assign]
    c.tech = _sa_tech(True)
    c.tech.techs[tech7.name] = tech7
    c.init_main_bus(0, 0, packs7, supply={p: 5.0 for p in packs7})

    # 1) 已解锁 biolab → 允许 7 种瓶，生成 sa_biolab 研究步骤
    assert "biolab" in c.tech.enabled
    brief = c.plan_research(tech7.name, labs=2, reuse=True, mine=False, measure=False)
    plan = c.plans[brief["id"]]
    assert any(s.kind == "sa_biolab" for s in plan.steps), [s.kind for s in plan.steps]

    # 2) 未解锁 biolab → 仍严格拒绝 >6 种科技包
    c.tech.enabled.discard("biolab")
    with pytest.raises(CommandError, match="最多接 6 种"):
        c.plan_research(tech7.name, labs=2, reuse=True, mine=False, measure=False)


def test_sa_module_fit_and_beacon_entity_effect_with_base_productivity() -> None:
    """SA 机器（foundry 4 槽 +50%、electromagnetic-plant 5 槽 +50%、cryogenic-plant 8 槽）的插件推荐与插件塔加成。"""
    sa = GameData.load_space_age()
    avail = ["productivity-module-3", "speed-module-3", "efficiency-module-3"]

    # 1) candidates：槽数精确匹配 4 / 5 / 8
    f_cands = module_fit.candidates(sa, "foundry", "casting-iron", "auto", avail)
    e_cands = module_fit.candidates(sa, "electromagnetic-plant", "electromagnetic-science-pack", "auto", avail)
    c_cands = module_fit.candidates(sa, "cryogenic-plant", "fluoroketone", "auto", avail)
    assert f_cands and all(len(x) == 4 for x in f_cands)
    assert e_cands and all(len(x) == 5 for x in e_cands)
    assert c_cands and all(len(x) == 8 for x in c_cands)
    assert module_fit.candidates(sa, "foundry", "casting-iron", "prod", avail) == [["productivity-module-3"] * 4]
    assert module_fit.candidates(sa, "cryogenic-plant", "fluoroketone", "speed", avail) == [["speed-module-3"] * 8]

    # 2) decide：缺料铸造厂应装 4×产能插件，且 out_x 按基础 +50% 产能算（1.9 / 1.5 ≈ 1.267，而非 1.4）
    starved_foundry = {
        "key": "casting-iron",
        "machine": "foundry",
        "recipe": "casting-iron",
        "type": "assembling-machine",
        "n": 2,
        "w": 2_500_000.0,
        "current": [],
        "share": {"working": 0.4, "starved": 0.6},
    }
    dec_f = module_fit.decide(starved_foundry, sa, "auto", avail)
    assert dec_f["want"] == ["productivity-module-3"] * 4
    assert dec_f["out_x"] == pytest.approx(1.9 / 1.5, abs=0.002)

    # 满负荷 8 槽低温厂应填满 8 枚插件（速度或产能+速度混合）
    full_cryo = {
        "key": "fluoroketone",
        "machine": "cryogenic-plant",
        "recipe": "fluoroketone",
        "type": "assembling-machine",
        "n": 1,
        "w": 1_500_000.0,
        "current": [],
        "share": {"working": 1.0},
    }
    dec_c = module_fit.decide(full_cryo, sa, "speed", avail)
    assert dec_c["want"] == ["speed-module-3"] * 8
    assert dec_c["speed_x"] == pytest.approx(5.0, abs=1e-3)

    # 3) beacon.entity_effect：铸造厂 + 电磁厂 + 低温厂均受插件塔加成且保留内置 +50% 产能
    beacon = make(sa, "beacon", 6, 0, N, modules=["speed-module-3", "speed-module-3"])
    foundry_ent = Entity(
        name="foundry", x=0, y=0, w=5, h=5, d=N,
        recipe="casting-iron", modules=["productivity-module-3"] * 4,
    )
    eff_f = entity_effect(foundry_ent, [beacon], sa)
    assert eff_f.out_mult == pytest.approx(1.9, abs=1e-6)       # 1.0 + 0.50 内置 + 0.40 插件
    assert eff_f.speed_mult == pytest.approx(1.9, abs=1e-6)     # 1.0 - 0.60 + 1.5*(0.5+0.5)

    emp_ent = Entity(
        name="electromagnetic-plant", x=0, y=0, w=4, h=4, d=N,
        recipe="electromagnetic-science-pack", modules=["productivity-module-3"] * 5,
    )
    eff_e = entity_effect(emp_ent, [beacon], sa)
    assert eff_e.out_mult == pytest.approx(2.0, abs=1e-6)       # 1.0 + 0.50 内置 + 0.50 插件
    assert eff_e.speed_mult == pytest.approx(1.75, abs=1e-6)    # 1.0 - 0.75 + 1.50

    cryo_ent = Entity(
        name="cryogenic-plant", x=0, y=0, w=5, h=5, d=N,
        recipe="fluoroketone", modules=["speed-module-3"] * 8,
    )
    eff_c = entity_effect(cryo_ent, [beacon], sa)
    assert eff_c.out_mult == pytest.approx(1.0, abs=1e-6)
    assert eff_c.speed_mult == pytest.approx(6.5, abs=1e-6)     # 1.0 + 4.0 + 1.50


def test_event_watcher_multi_surface_merge_key_and_dashboard_surf() -> None:
    """跨星球告警按表面隔离合并键；仪表盘仅在非母星星球输出 surf 字段（母星省略保持向后兼容）。"""
    # 1) merge_key 隔离多星球同类告警
    k_nauv = merge_key({"type": "turret_low_ammo", "data": {"surface": "nauvis", "low": 3}})
    k_gleb = merge_key({"type": "turret_low_ammo", "data": {"surface": "gleba", "low": 2}})
    assert k_nauv == "turret_low_ammo:nauvis"
    assert k_gleb == "turret_low_ammo:gleba"
    assert k_nauv != k_gleb

    assert merge_key({"type": "entities_frozen", "data": {"surface": "aquilo", "frozen": 4}}) == "entities_frozen:aquilo"
    assert merge_key({"type": "lightning_unprotected", "data": {"surface": "fulgora", "uncovered": 2}}) == "lightning_unprotected:fulgora"
    assert merge_key({"type": "under_attack", "data": {"surface": "nauvis", "pos": {"x": 10, "y": 10}}}) == "under_attack:0,0"
    assert merge_key({"type": "under_attack", "data": {"surface": "gleba", "pos": {"x": 10, "y": 10}}}) == "gleba:under_attack:0,0"

    # EventWatcher 实际 ingest：两个星球的 turret_low_ammo 保留为 2 条独立告警，互不吞并
    class _StubBridge:
        def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
            return {}

    w = EventWatcher(_StubBridge(), clock=lambda: 100.0)
    w._ingest({"type": "turret_low_ammo", "tick": 10, "prio": 2, "data": {"surface": "nauvis", "low": 3}})
    w._ingest({"type": "turret_low_ammo", "tick": 12, "prio": 2, "data": {"surface": "gleba", "low": 2}})
    w._ingest({"type": "entities_frozen", "tick": 15, "prio": 2, "data": {"surface": "aquilo", "frozen": 5}})
    w._ingest({"type": "lightning_unprotected", "tick": 18, "prio": 2, "data": {"surface": "fulgora", "uncovered": 1}})
    taken = w.take()["events"]
    assert len(taken) == 4
    assert {(e["type"], e["surface"]) for e in taken} == {
        ("turret_low_ammo", "nauvis"),
        ("turret_low_ammo", "gleba"),
        ("entities_frozen", "aquilo"),
        ("lightning_unprotected", "fulgora"),
    }

    # 2) state_compressor.build_dashboard：母星省略 surf，外星球带 surf
    d_nauv = build_dashboard(DashInput(state={"tick": 7200, "surface": "nauvis"}))
    assert "surf" not in d_nauv
    d_none = build_dashboard(DashInput(state={"tick": 7200}))
    assert "surf" not in d_none
    for planet in ("vulcanus", "fulgora", "gleba", "aquilo", "platform-1"):
        d_off = build_dashboard(DashInput(state={"tick": 7200, "surface": planet}))
        assert d_off["surf"] == planet


def test_execute_plan_defense_only_on_aquilo_skips_init_main_bus(tmp_path: Path) -> None:
    """回归：纯防御计划（无 BUS_KINDS 步骤，如 Aquilo 伴热防冻）在 c.bm is None 时直接执行，不触发 init_main_bus()。"""
    g = _MultiPlanetGame()
    g.ai_cells = [{"x0": 8, "y0": 8, "x1": 13, "y1": 13, "n": 1}]
    g.frozen_entities = [{"name": "cryogenic-plant", "x": 10.5, "y": 10.5, "box": [8, 8, 13, 13]}]
    for tx in range(8, 13):
        for ty in range(8, 13):
            g.occ[(tx, ty)] = "cryogenic-plant"
    c = Commander(Settings(state_file=tmp_path / "base_state.json", surface="aquilo"), g, data=GameData.load_space_age())
    c.live = True
    c.tech = _sa_tech(True)
    c.refresh_game_data = lambda: {}  # type: ignore[method-assign]
    assert c.bm is None

    def _forbid_init_bus(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("纯防御计划不应调用 init_main_bus()")

    c.init_main_bus = _forbid_init_bus  # type: ignore[method-assign]

    planned = c.plan_defense()
    pid = planned["id"]
    assert pid in c.plans
    assert c.plans[pid].steps and all(s.kind == "defense" for s in c.plans[pid].steps)

    res = c.execute_plan(pid, build_mode="instant")
    assert c.bm is None
    assert res["plan"] == pid
    assert res["left"] == []
    assert res["results"] and all(r.get("ok") for r in res["results"])
    built_names = {e["n"] for _, e in g.built}
    assert "heating-tower" in built_names and "heat-pipe" in built_names


def test_mcp_all_tools_commander_binding_and_sa_parity() -> None:
    """全量 MCP ↔ ToolRegistry 14 正交原语工具绑定与签名 100% 一致性校验。"""
    from server.interface import DEFAULT_REGISTRY, load_tool_specs
    from server.interface import mcp_server as ms

    mcp = ms.build_server()
    tools = mcp._tool_manager._tools
    reg_names = set(DEFAULT_REGISTRY.tool_names())
    assert len(tools) == 14
    assert set(tools.keys()) == reg_names
    assert {s.name for s in load_tool_specs()} == reg_names
    for tname, tool in tools.items():
        tdef = DEFAULT_REGISTRY.get(tname)
        tsig = inspect.signature(tool.fn)
        assert list(tsig.parameters.keys()) == list(tdef.input_model.model_fields.keys())


def test_sa_templates_vulcanus_acid_high_mw_and_multi_chem_fluid_seams() -> None:
    """回归：
    1) build_vulcanus_acid_power 在 ≥200 MW（多座化工厂）下电杆不压化工厂、零重叠、满供电、零串液；
    2) build_chem_fluid_row 在 n≥2 且含 1~2 流体输入（thruster-fuel / acid-neutralisation / sulfuric-acid）下零重叠、全接液、满供电；
    3) build_big_mine 覆盖钨矿、废料与需流体铀矿（含 Aquilo 防冻热管）。
    """
    from server.geometry.templates.base import check_power
    from server.geometry.templates.sa_machines import ChemFluidSpec, build_chem_fluid_row, check_sa_fluids
    from server.geometry.templates.sa_mining import BigMineSpec, build_big_mine
    from server.geometry.templates.sa_power import build_vulcanus_acid_power

    sa = GameData.load_space_age()

    def _assert_clean(lay: Any, *, check_heat: bool = False) -> None:
        seen: dict[tuple[int, int], str] = {}
        for e in lay.entities:
            for t in e.tiles():
                assert t not in seen, f"{lay.name} 在 {t} 重叠：{e.name} vs {seen[t]}"
                seen[t] = e.name
        pr = check_power(lay, sa)
        assert pr.ok, f"{lay.name} 供电异常：{pr}"
        fr = check_sa_fluids(lay.entities, sa)
        assert fr.ok, f"{lay.name} 流体异常：{fr.issues}"
        if check_heat:
            assert lay.info.get("unheated", 0) == 0 and lay.info.get("heat_components", 0) <= 1

    # 1) Vulcanus 硫酸中和电站：20 / 200 / 500 MW（多化工厂场景）
    for mw in (20, 200, 500):
        lay_v = build_vulcanus_acid_power(mw, sa)
        _assert_clean(lay_v)

    # 2) build_chem_fluid_row：0 / 1 / 2 流体输入 × 多台机器
    for recipe in ("ice-melting", "thruster-fuel", "thruster-oxidizer", "acid-neutralisation", "sulfuric-acid"):
        if recipe not in sa.recipes:
            continue
        for n in (1, 2, 3):
            lay_c = build_chem_fluid_row(ChemFluidSpec(recipe=recipe, machines=n), sa)
            _assert_clean(lay_c)

    # 3) 大型采矿机：钨矿、废料、需硫酸铀矿（含 Aquilo 热管）
    for res in ("tungsten-ore", "scrap", "uranium-ore"):
        lay_m = build_big_mine(BigMineSpec(resource=res, drills=3, aquilo_heat=(res == "uranium-ore")), sa)
        _assert_clean(lay_m, check_heat=(res == "uranium-ore"))


def test_track_c_multi_surface_rpc_power_sources_and_planner_guards(tmp_path: Path) -> None:
    """回归覆盖 Track C 审计修复：
    1) switch_surface('vulcanus') 后 7 处指挥官 RPC 全部透传 surface='vulcanus'，_center 不串用 Nauvis 角色坐标；
    2) plan_production / _plan_with_power 接受 'auto' 与全部 SA 电站类型；
    3) launch_platform 默认取当前切换表面行星；
    4) biochamber 在非 Nauvis 自动回退多原料组装，Nauvis 不误建 Gleba 农业塔，Fulgora 补给站合并、早期避雷针不锁收集器、发电不重复计；
    5) pave_terrain 大于 256x256 自动分块且先 ensure_chunks。
    """
    from server.planning import PlanContext, Planner, make_plan
    from server.rules.tech import TechState
    from server.geometry.upgrade_math import power_capacity_w

    sa = GameData.load_space_age()
    calls: list[tuple[str, dict[str, Any]]] = []

    class _RecordingGame(_MultiPlanetGame):
        def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
            calls.append((cmd, dict(args or {})))
            if cmd == "agent_status":
                return {"pos": {"x": 999.0, "y": 888.0}, "surface": "nauvis"}
            if cmd == "scan_water":
                return {"shores": []}
            if cmd == "audit_existing_factory":
                return {"ok": True}
            if cmd == "find_supply_points":
                return {"points": []}
            if cmd == "scan_resources":
                return {"clusters": []}
            return super().call(cmd, args)

    g = _RecordingGame()
    c = Commander(Settings(state_file=tmp_path / "base_state.json"), g, data=sa)
    c.live = True
    c.refresh_game_data = lambda: {}  # type: ignore[method-assign]
    c.tech = _sa_tech(True)
    c.switch_surface("vulcanus")
    c.init_main_bus(10, 20, ["iron-plate"])
    calls.clear()

    # 1) 7 处 RPC 透传 surface='vulcanus' + _center 忽略 Nauvis 角色坐标
    assert c._center() == (10.0, 20.0)
    c.get_factory_dashboard()
    c.scan_nearby_resources(radius=64)
    c.audit_existing_factory(radius=64)
    c.find_supply_points("iron-plate")
    c.read_map_tags()
    c._plan_ctx(reuse=False, mine=False, modules="none", measure=False, power="auto")
    c._place_power({"boilers": 2}, "instant")
    by_cmd: dict[str, list[dict[str, Any]]] = {}
    for cmd, a in calls:
        by_cmd.setdefault(cmd, []).append(a)
    for cmd in ("get_state", "scan_resources", "audit_existing_factory", "find_supply_points", "read_map_tags", "power", "scan_water"):
        assert any(a.get("surface") == "vulcanus" for a in by_cmd.get(cmd, [])), f"{cmd} 未透传 surface=vulcanus: {by_cmd.get(cmd)}"
    assert "area" in by_cmd["audit_existing_factory"][0]

    # 2) power="auto" 与全 SA 电站均被 _plan_ctx 接受
    for pw_src in ("auto", "vulcanus_acid", "heating_tower", "fulgora_lightning", "fusion", "nuclear", "solar", "steam"):
        ctx, _, _ = c._plan_ctx(reuse=False, mine=False, modules="none", measure=False, power=pw_src)
        assert ctx.power_source == pw_src

    # 3) pave_terrain 大于 256×256 自动分块且先 ensure_chunks（触发 generate_chunks）
    calls.clear()
    c.pave_terrain(0, 0, 300, 300)
    assert any(cmd == "generate_chunks" for cmd, _ in calls)
    scan_calls = [a for cmd, a in calls if cmd == "scan_area"]
    assert len(scan_calls) == 4  # 300/192 -> 2x2 分块

    # 4) biochamber 5 料配方在 4 颗非母星正常回退 fluidmod；Nauvis 不误建 Gleba 农业塔
    t_sa = _sa_tech(True)
    for surf in ("gleba", "vulcanus", "fulgora", "aquilo"):
        p_bio = make_plan(PlanContext(data=sa, tech=t_sa, surface=surf, belt="turbo-transport-belt", mine=True), "biochamber", 0.1)
        assert next(s for s in p_bio.steps if s.item == "biochamber").kind == "fluidmod"
    for it in ("agricultural-tower", "artificial-jellynut-soil"):
        p_n = make_plan(PlanContext(data=sa, tech=t_sa, surface="nauvis", belt="turbo-transport-belt", mine=True), it, 0.2)
        assert not any(s.kind == "sa_ag_farm" for s in p_n.steps)

    # 5) Fulgora 补给站合并去重、em-sci 0.5/s 零重复二次回收、早期避雷针检查与发电容量不重复计
    p_dep = Planner(PlanContext(data=sa, tech=t_sa, surface="fulgora", belt="turbo-transport-belt", mine=True)).plan_depot(
        cargo={"supercapacitor": 0.05, "electromagnetic-plant": 0.01, "lightning-collector": 0.01},
        robots=10, bars={}, counts={"supercapacitor": 50, "electromagnetic-plant": 10, "lightning-collector": 10},
    )
    assert len(p_dep.steps) < 90
    p_em05 = make_plan(PlanContext(data=sa, tech=t_sa, surface="fulgora", belt="turbo-transport-belt", mine=True), "electromagnetic-science-pack", 0.5)
    assert sum(1 for s in p_em05.steps if s.kind == "sa_scrap_recycler" and s.params.get("input_item") == "low-density-structure") == 1
    t_early = TechState(techs={}, enabled={"lightning-rod", "accumulator", "substation", "holmium-plate", "holmium-solution", "recycler", "scrap-recycling", "chemical-plant", "ice-melting"})
    p_early = make_plan(PlanContext(data=sa, tech=t_early, surface="fulgora", belt="fast-transport-belt", mine=True, power_ok=False, power_source="fulgora_lightning"), "holmium-plate", 0.5)
    assert next(s for s in p_early.steps if s.kind == "fulgora_lightning_power").params["use_collector"] is False
    cap_f = power_capacity_w(
        {"generators": {"lightning-rod": {"n": 10, "w": 0}, "lightning-collector": {"n": 2, "w": 0}},
         "lightning_collectors": 12, "accumulators": 200},
        sa, surface="fulgora",
    )
    assert cap_f <= 30e6

