"""Track A 单元测试：多星球上下文（surface_ctx）、Space Age 原型扩展（gamedata）、实体字段（base）与全星球地形规划（terrain）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.rules.gamedata import Amount, GameData, Recipe, bundled, overlay_live
from server.rules.surface_ctx import (
    PLANET_PROFILES,
    canonical_planet,
    is_platform_surface,
    planet_profile,
    surface_state_dir,
    surface_state_file,
)
from server.geometry.templates.base import E, INSERTERS, MACHINE_TYPES, W, Entity, Layout, Port, simulate_flow
from server.operations.terrain_ops import (
    BOOM_ITEM,
    CONCRETE_ITEM,
    FILL_ITEM,
    FOUNDATION_ITEM,
    ICE_PLATFORM_ITEM,
    REFINED_CONCRETE_ITEM,
    SPACE_FOUNDATION_ITEM,
    agriculture_soil_for,
    cover_for_char,
    pave_meltable_area,
    planet_terrain_plan,
)

SA_EXPORT = json.loads((Path(__file__).parent / "data" / "sa_2_1_proto.json").read_text(encoding="utf-8"))


def _sa_data() -> GameData:
    return overlay_live(
        bundled(),
        SA_EXPORT["recipes"],
        SA_EXPORT["machines"],
        SA_EXPORT["logistics"],
        SA_EXPORT["modules"],
    )


def test_planet_profiles_and_surface_isolation(tmp_path: Path) -> None:
    root = tmp_path / "base_state.json"
    # nauvis 沿用根路径（100% 兼容已有测试与存档）
    assert surface_state_dir(root, "nauvis") == tmp_path
    assert surface_state_file(root, "nauvis") == root
    assert surface_state_file(root, "") == root
    # 其他星球和太空平台隔离到 planets/<surface>/
    assert surface_state_dir(root, "vulcanus") == tmp_path / "planets" / "vulcanus"
    assert surface_state_file(root, "aquilo") == tmp_path / "planets" / "aquilo" / "base_state.json"
    assert surface_state_file(root, "platform-1") == tmp_path / "planets" / "platform-1" / "base_state.json"

    assert is_platform_surface("platform-1")
    assert is_platform_surface("space-platform")
    assert not is_platform_surface("nauvis")
    assert canonical_planet("platform-3") == "space-platform"

    assert set(PLANET_PROFILES) >= {"nauvis", "vulcanus", "fulgora", "gleba", "aquilo", "space-platform"}
    assert PLANET_PROFILES["gleba"].wall_safe is False
    assert PLANET_PROFILES["nauvis"].wall_safe is True
    assert PLANET_PROFILES["vulcanus"].fill_tile == FOUNDATION_ITEM
    assert PLANET_PROFILES["vulcanus"].offshore_fluid == "lava"
    assert PLANET_PROFILES["fulgora"].offshore_fluid == "heavy-oil"
    assert PLANET_PROFILES["fulgora"].requires_lightning_rod is True
    assert PLANET_PROFILES["fulgora"].default_properties["gravity"] == 8.0
    assert PLANET_PROFILES["aquilo"].fill_tile == ICE_PLATFORM_ITEM
    assert PLANET_PROFILES["aquilo"].overlay_tile == CONCRETE_ITEM
    assert PLANET_PROFILES["aquilo"].requires_heat is True
    assert planet_profile("platform-2").fill_tile == SPACE_FOUNDATION_ITEM


def test_gamedata_sa_machines_sizes_and_base_productivity() -> None:
    d = _sa_data()
    # 关键兼容约束：vanilla machines 不含太空时代新机器，SA 机器全部进 sa_machines
    for name in ("foundry", "electromagnetic-plant", "cryogenic-plant", "biochamber",
                 "recycler", "crusher", "big-mining-drill", "biolab"):
        assert name not in d.machines
        assert name in d.sa_machines
        assert d.machine_of(name) is d.sa_machines[name]

    # 2.1.24 实机尺寸核对
    assert d.size_of("tesla-turret") == (4, 4)
    assert d.size_of("railgun-turret") == (3, 5)
    assert d.size_of("rail-ramp") == (2, 16)
    assert d.size_of("rail-support") == (3, 3)
    assert d.size_of("foundry") == (5, 5)
    assert d.size_of("electromagnetic-plant") == (4, 4)
    assert d.size_of("fusion-reactor") == (6, 6)

    assert d.sa_machines["foundry"].base_productivity == 0.5
    assert d.sa_machines["foundry"].heating_energy_w == 300_000.0
    assert d.sa_machines["electromagnetic-plant"].base_productivity == 0.5
    assert d.sa_machines["biochamber"].base_productivity == 0.5
    assert d.sa_machines["biochamber"].energy == "burner"
    assert "nutrients" in d.sa_machines["biochamber"].fuel_categories
    assert d.sa_machines["big-mining-drill"].resource_drain == 0.5
    assert d.sa_machines["big-mining-drill"].heating_energy_w == 200_000.0
    assert "hard-solid" in d.sa_machines["big-mining-drill"].resource_categories
    assert d.sa_machines["biolab"].science_drain == 0.5

    # effect() 自动计入内置产能 +50%，并支持 SA 机器插插件
    ef_base = d.effect([], machine="foundry", recipe="casting-iron")
    assert abs(ef_base.productivity - 0.5) < 1e-9
    ef_mod = d.effect(["productivity-module-3"] * 4, machine="foundry", recipe="casting-iron")
    assert abs(ef_mod.productivity - 0.9) < 1e-9

    # stack-inserter 进 sa_inserters，belt_stack_size_bonus = 3
    assert "stack-inserter" not in d.inserters
    assert "stack-inserter" in d.sa_inserters
    assert d.inserter_of("stack-inserter") is not None
    assert d.inserter_of("stack-inserter").belt_stack_size_bonus == 3
    assert d.inserter_of("stack-inserter").heating_energy_w == 50_000.0


def test_gamedata_catalyst_surface_conditions_and_live_overlay() -> None:
    d = overlay_live(
        bundled(),
        recipes={
            "egg-breed": {
                "t": 15.0,
                "i": [["item", "pentapod-egg", 1], ["item", "nutrients", 30]],
                "p": [["item", "pentapod-egg", 2]],
                "c": ["organic"],
                "sc": [{"property": "pressure", "min": 2000, "max": 2000}],
                "cat": {"pentapod-egg": 1.0},
                "max_prod": 3.0,
            },
            "space-crush": {
                "t": 2.0,
                "i": [["item", "metallic-asteroid-chunk", 1]],
                "p": [["item", "iron-ore", 20]],
                "c": ["crushing"],
                "sc": [{"property": "gravity", "min": 0, "max": 0}],
            },
        },
        machines={
            "biolab": {
                "type": "lab", "speed": 2, "size": [5, 5], "slots": 4, "drain": 0.5,
                "sc": [{"property": "pressure", "min": 1000, "max": 1000}],
                "lab_inputs": ["automation-science-pack", "metallurgic-science-pack", "agricultural-science-pack"],
            },
        },
        resources={
            "tungsten-ore": {"t": 5.0, "cat": "hard-solid", "p": [["item", "tungsten-ore", 1]]},
        },
        sa_entities={
            "tesla-turret": {"type": "electric-turret", "size": [4, 4], "range": 30, "w": 1_000_000, "electric": True},
        },
        surfaces={
            "gleba": {"gravity": 20, "pressure": 2000, "magnetic_field": 25, "solar_power": 50, "pollutant": "spores"},
        },
        items={
            "pentapod-egg": {"spoil_ticks": 54000, "spoil_result": "spoilage", "rocket_lift_weight": 5000},
        },
        tiles={
            "lava": {"fluid": "lava", "fill_item": "foundation", "supports_rail_support": False},
        },
    )

    # 表面条件过滤
    assert d.recipe_allowed_on("egg-breed", "gleba")
    assert not d.recipe_allowed_on("egg-breed", "nauvis")
    assert d.recipe_allowed_on("space-crush", "platform-1")
    assert not d.recipe_allowed_on("space-crush", "vulcanus")
    assert "biolab" in d.machines_for_surface("nauvis")
    assert "biolab" not in d.machines_for_surface("vulcanus")

    # 催化剂净产出：1 个催化剂不吃产能，非催化 1 个吃 +50% => 总产 2.5，扣原料 1 => 净产 1.5 / 15s = 0.1/s
    assert abs(d.net_product_rate("egg-breed", "pentapod-egg", prod_bonus=0.5) - 0.1) < 1e-9
    # max_prod 截断在 3.0：1 + 1*(1+3) - 1 = 4 => 4/15
    assert abs(d.net_product_rate("egg-breed", "pentapod-egg", prod_bonus=10.0) - (4.0 / 15.0)) < 1e-9

    # 扩展导出全部落库
    assert "tungsten-ore" in d.resources and d.resources["tungsten-ore"].category == "hard-solid"
    assert "tungsten-ore" in d.raw_resources()
    assert "lava" in d.raw_resources_for_surface("vulcanus")
    assert "metallurgic-science-pack" in d.lab_inputs
    assert d.sa_turrets["tesla-turret"].range == 30
    assert d.items["pentapod-egg"].spoil_ticks == 54000
    assert d.tiles["lava"].fill_item == "foundation"


def test_base_entity_sa_fields_and_flow() -> None:
    assert "stack-inserter" in INSERTERS
    assert "agricultural-tower" in MACHINE_TYPES

    # 默认 Entity.to_spec() 不输出新字段（与既有快照 100% 一致）
    plain = Entity(name="inserter", x=0, y=0)
    assert set(plain.to_spec()) == {"n", "x", "y", "d"}

    # 设置 Space Age 字段时正确序列化（含炮塔优先目标 pt / iu）
    sa_ins = Entity(name="stack-inserter", x=1, y=2, d=E, spoil_priority="spoiled-first",
                    filters=["spoilage", "nutrients"], quality="rare")
    sp = sa_ins.to_spec()
    assert sp["sp"] == "spoiled-first"
    assert sp["fs"] == ["spoilage", "nutrients"]
    assert sp["q"] == "rare"

    turret = Entity(name="rocket-turret", x=0, y=0, w=3, h=3,
                    priority_targets=["big-metallic-asteroid", "big-carbonic-asteroid"],
                    ignore_unprioritized=True)
    tsp = turret.to_spec()
    assert tsp["pt"] == ["big-metallic-asteroid", "big-carbonic-asteroid"]
    assert tsp["iu"] is True

    # simulate_flow 支持 biochamber（自动识别燃烧 nutrients）+ stack-inserter 多过滤
    d = _sa_data()
    d.recipes["test-bio"] = Recipe(
        name="test-bio", time=1.0,
        ingredients=[Amount(type="item", name="yumako", amount=1)],
        products=[Amount(type="item", name="yumako-mash", amount=2)],
        categories=["organic"],
    )
    lay = Layout(name="bio-test")
    lay.place(d, "transport-belt", 0, 1, E)
    lay.place(d, "stack-inserter", 1, 1, W, filters=["yumako", "nutrients"])
    lay.place(d, "biochamber", 2, 0, E, recipe="test-bio")
    lay.place(d, "stack-inserter", 5, 1, W, spoil_priority="fresh-first")
    lay.place(d, "transport-belt", 6, 1, E)
    lay.ports.append(Port(kind="in", name="in", items=["yumako", "nutrients"], x=0, y=1, d=E))
    lay.ports.append(Port(kind="out", name="out", items=["yumako-mash"], x=6, y=1, d=E))
    rep = simulate_flow(lay, d)
    assert rep.ok, rep.issues
    assert rep.machines_ok == 1


# ---------------------------------------------------------------- 全星球地形规划测试


def test_all_five_planets_terrain_planning() -> None:
    # 1. Vulcanus：岩浆(L)必须用 foundation，悬崖用 cliff-explosives
    vul = planet_terrain_plan("vulcanus", {(0, 0): "L", (1, 0): "L", (2, 0): "L"}, cliffs=[(4.5, 0.5)])
    assert vul["bom"] == {FOUNDATION_ITEM: 3, BOOM_ITEM: 1}
    assert vul["stages"][0]["tile_item"] == FOUNDATION_ITEM

    # 2. Fulgora：浅油海(O) vs 深油海(D) — 普通地面都用 foundation；高架铁路模式跳过浅油海(O)直接架桥墩！
    ful_ground = planet_terrain_plan("fulgora", {(0, 0): "O", (1, 0): "O", (2, 0): "D"})
    assert ful_ground["bom"] == {FOUNDATION_ITEM: 3}
    assert not ful_ground["rail_support_tiles"]

    ful_elev = planet_terrain_plan("fulgora", {(0, 0): "O", (1, 0): "O", (2, 0): "D"}, prefer_elevated_rail=True)
    assert ful_elev["bom"] == {FOUNDATION_ITEM: 1}
    assert ful_elev["rail_support_tiles"] == [(0, 0), (1, 0)]

    # 3. Gleba：湿地建厂用 landfill；湿地农田按植物类型映射人工土 / 疯长土
    glb = planet_terrain_plan("gleba", {(0, 0): "W", (1, 0): "W", (2, 0): "~"})
    assert glb["bom"] == {FILL_ITEM: 3}
    assert agriculture_soil_for("wetland-yumako") == "artificial-yumako-soil"
    assert agriculture_soil_for("wetland-yumako", overgrowth=True) == "overgrowth-yumako-soil"
    assert agriculture_soil_for("wetland-jellynut") == "artificial-jellynut-soil"
    assert agriculture_soil_for("wetland-jellynut", overgrowth=True) == "overgrowth-jellynut-soil"
    assert agriculture_soil_for("wetland-blue-slime") == FILL_ITEM

    # 4. Aquilo：氨海/碎冰(I)必须二阶段 ice-platform + concrete；已有 meltable 冰面(M)直接盖 concrete；禁止 stone-brick！
    aq = planet_terrain_plan("aquilo", {(0, 0): "I", (1, 0): "I", (2, 0): "M", (3, 0): "M", (4, 0): "M"})
    assert aq["bom"] == {ICE_PLATFORM_ITEM: 2, CONCRETE_ITEM: 5}
    assert len(aq["two_stage_tiles"]) == 2
    assert len(aq["overlay_tiles"]) == 3
    assert aq["stages"][0]["tile_item"] == ICE_PLATFORM_ITEM
    assert aq["stages"][0]["overlay_item"] == CONCRETE_ITEM
    assert aq["stages"][1]["overlay_tiles"] == [[2, 0], [3, 0], [4, 0]]

    # Aquilo 支持 refined-concrete，严禁 stone-brick（2.1.24 实测与 meltable 层冲突）
    aq_ref = planet_terrain_plan("aquilo", {(0, 0): "M"}, concrete_item=REFINED_CONCRETE_ITEM)
    assert aq_ref["bom"] == {REFINED_CONCRETE_ITEM: 1}
    with pytest.raises(ValueError, match="stone-brick"):
        planet_terrain_plan("aquilo", {(0, 0): "M"}, concrete_item="stone-brick")
    with pytest.raises(ValueError, match="stone-brick"):
        cover_for_char("M", "aquilo", concrete_item="stone-brick")

    # 5. Space Platform：虚空用 space-platform-foundation
    plat = planet_terrain_plan("platform-1", {(0, 0): "~", (1, 0): "~"})
    assert plat["bom"] == {SPACE_FOUNDATION_ITEM: 2}


def test_pave_meltable_area_aquilo_calls_terraform() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeBridge:
        def call(self, cmd: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append((cmd, args))
            if cmd == "scan_area":
                assert args.get("extended") is True
                assert args.get("surface") == "aquilo"
                return {"x0": 10, "y0": 20, "w": 4, "h": 2, "rows": ["IIMM", "..MM"]}
            return {"tiles": len(args.get("tiles", [])), "overlay": len(args.get("overlay_tiles", []))}

    class _FakeSettings:
        surface = "aquilo"
        agent_id = "main"

    class _FakeCommander:
        bridge = _FakeBridge()
        s = _FakeSettings()
        chunk_calls: list[tuple[int, int, int, int]] = []

        def ensure_chunks(self, x0: int, y0: int, x1: int, y1: int) -> None:
            self.chunk_calls.append((x0, y0, x1, y1))

    fc = _FakeCommander()
    res = pave_meltable_area(fc, 10, 20, 14, 22, mode="instant")  # type: ignore[arg-type]
    assert fc.chunk_calls == [(10, 20, 14, 22)]
    assert res["ok"] is True
    assert res["bom"] == {ICE_PLATFORM_ITEM: 2, CONCRETE_ITEM: 6}
    tf_calls = [a for c, a in calls if c == "terraform"]
    assert len(tf_calls) == 2
    assert tf_calls[0]["tile_item"] == ICE_PLATFORM_ITEM
    assert tf_calls[0]["overlay_item"] == CONCRETE_ITEM
    assert tf_calls[0]["tiles"] == [[10, 20], [11, 20]]
    assert tf_calls[1]["overlay_tiles"] == [[12, 20], [12, 21], [13, 20], [13, 21]]


def test_bus_survey_vulcanus_lava_and_aquilo_meltable(tmp_path: Path) -> None:
    """在 Vulcanus 总线跨岩浆段自动规划 foundation；在 Aquilo 跨可融化冰面自动规划 concrete。"""
    from server.rules.tech import TechState
    from server.operations.terrain_ops import survey
    from tests.test_commander import make

    # Vulcanus 岩浆河：scan_grid 返回 'L'（或 '~'）自动算 foundation
    tech = TechState(known=set(bundled().recipes) | {FOUNDATION_ITEM, ICE_PLATFORM_ITEM, CONCRETE_ITEM},
                     enabled=set(bundled().recipes) | {FOUNDATION_ITEM, ICE_PLATFORM_ITEM, CONCRETE_ITEM})
    c, g = make(tmp_path, tech)
    g.power_nets = []
    c.s.surface = "vulcanus"
    c.init_main_bus(0, 0, ["iron-plate"], supply={"iron-plate": 15.0})
    a = c.bm.state.end_x + 8
    g.river = [(a, a + 15)]
    sv = survey(c, extra_lanes=0, ext=20)
    assert len(sv.wide) == 1
    assert sv.tile_item == FOUNDATION_ITEM
    assert FOUNDATION_ITEM in sv.bom() and FILL_ITEM not in sv.bom()

    # Aquilo 氨海：自动规划 ice-platform + concrete 二阶段 BOM
    c.s.surface = "aquilo"
    sv_aq = survey(c, extra_lanes=0, ext=20)
    assert len(sv_aq.wide) == 1
    bom_aq = sv_aq.bom()
    assert ICE_PLATFORM_ITEM in bom_aq and CONCRETE_ITEM in bom_aq
    assert bom_aq[ICE_PLATFORM_ITEM] == bom_aq[CONCRETE_ITEM]


def test_lua_files_static_checks_for_bugs_c1_c2_c4() -> None:
    """核对 Mod Lua 端的关键修复与 RPC 注册存在且配对正确（含 BUG C1/C2/C4 与 control.lua 注册）。"""
    root = Path(__file__).parent.parent / "mod" / "factorio_ai_bridge"
    scanner = (root / "modules" / "scanner.lua").read_text(encoding="utf-8")
    terrain = (root / "modules" / "terrain.lua").read_text(encoding="utf-8")
    builder = (root / "modules" / "builder.lua").read_text(encoding="utf-8")
    control = (root / "control.lua").read_text(encoding="utf-8")

    # BUG C1: meltable -> 'M'
    assert 'collision_mask = "meltable"' in scanner
    assert 'return "M"' in scanner
    # BUG C2: tile.prototype.fluid + extended tile alphabet L/O/D/I/W
    assert "tile_fluid_name" in scanner
    assert "function S.fluid_shores" in scanner
    assert "oil-ocean-shallow-2" in scanner
    # BUG C4: fulgoran-ruin-attractor excluded from 'H' and human_too_close
    assert "fulgoran-ruin-attractor" in scanner
    assert "fulgoran-ruin-attractor" in builder
    # Export extensions
    for kind in ('"sa_entities"', '"surfaces"', '"items"', '"tiles"'):
        assert kind in scanner
    assert '"hard-solid"' in scanner
    # Terrain multi-planet cover + overlay
    assert "overlay_item" in terrain and "overlay_tiles" in terrain
    assert "pr.invert" in terrain
    # Builder SA fields + artillery ammo + elevated rails
    assert "artillery_turret_ammo" in builder
    assert "ELEVATED_RAILS" in builder
    assert "spoil_priority" in builder
    assert "priority_targets" in builder
    # Control.lua registrations
    for rpc in ("scan_fluid_shores", "list_surfaces", "surfaces_info",
                "demolisher_territories", "lightning_coverage", "thermal_status", "platform_schedule"):
        assert rpc in control


def test_lua_2_1_24_api_attribute_spellings_and_pcall_hardening() -> None:
    """回归：校验 Factorio 2.1.24 实机 API 精确属性/方法名（英式拼写 + 真实原型方法，杜绝 pcall 静默失效）。"""
    root = Path(__file__).parent.parent / "mod" / "factorio_ai_bridge"
    builder = (root / "modules" / "builder.lua").read_text(encoding="utf-8")
    platform = (root / "modules" / "platform.lua").read_text(encoding="utf-8")
    scanner = (root / "modules" / "scanner.lua").read_text(encoding="utf-8")
    defense = (root / "modules" / "defense.lua").read_text(encoding="utf-8")

    # 1) builder.lua：inserter_spoil_priority & 英式 ignore_unprioritised_targets
    assert "e.inserter_spoil_priority" in builder
    assert "e.ignore_unprioritised_targets" in builder
    assert "e.spoil_priority =" not in builder
    assert "ignore_unprioritized_targets" not in builder

    # 2) platform.lua：inserter_spoil_priority & 英式 ignore_unprioritised_targets
    assert "g.inserter_spoil_priority" in platform
    assert "g.ignore_unprioritised_targets" in platform
    assert "g.spoil_priority =" not in platform
    assert "ignore_unprioritized_targets" not in platform

    # 3) scanner.lua & defense.lua：2.1.24 实机原型方法（无虚构 get_lightning_attractor_range，支持 get_spoil_ticks）
    assert "get_lightning_attractor_range" not in scanner
    assert "get_attraction_range_elongation" in scanner


def test_lua_track_a_scanner_defense_control_event_train_regressions() -> None:
    """回归 Fix Track A（P0 #1/#2/#4 + P1 #7/#8/#11 + P2 #19-#21）：
    - defense.lua: LuaSegmentedUnit get_segmented_units + segment 回退 + 多槽位 ghost rearm；
    - scanner.lua: resolve_recipe_proto 处理 previous_recipe.name userdata、ammo_categories 序列化为字符串、
      audit_existing_factory 支持 center/radius、power_samples 按地表隔离、S.is_ai_built 支持地表前缀；
    - control.lua: get_state 返回 surface、/fai-status 遍历 ipairs(jobs or {})、on_configuration_changed 保留覆盖配置、
      on_runtime_mod_setting_changed 联动 A.on_setting_changed、power_check_interval > 0 保护；
    - util.lua / train.lua / event_queue.lua：sorted_keys、util.force(name)、LuaSchedule 回退、q.count 与 d.names 修复。"""
    root = Path(__file__).parent.parent / "mod" / "factorio_ai_bridge"
    ctrl = (root / "control.lua").read_text(encoding="utf-8")
    util = (root / "modules" / "util.lua").read_text(encoding="utf-8")
    scanner = (root / "modules" / "scanner.lua").read_text(encoding="utf-8")
    defense = (root / "modules" / "defense.lua").read_text(encoding="utf-8")
    train = (root / "modules" / "train.lua").read_text(encoding="utf-8")
    eq = (root / "modules" / "event_queue.lua").read_text(encoding="utf-8")

    # defense.lua
    assert "surf.get_segmented_units" in defense
    assert 'type = "segment"' in defense and "seg.segmented_unit" in defense
    assert "u.territory" in defense
    assert "local proxy = surf.create_entity(p)" in defense
    assert "if proxy and proxy.valid then" in defense
    assert "rem_by_item" in defense

    # scanner.lua
    assert "prototypes.recipe[pr.name or pr]" not in scanner
    idx_helper = scanner.index("local function resolve_recipe_proto(pr)")
    idx_caller = scanner.index("function S.module_targets(args)")
    assert idx_helper < idx_caller, "resolve_recipe_proto 必须声明在 S.module_targets 之前"
    assert scanner.count("resolve_recipe_proto(") >= 4
    assert "elseif args.center and args.radius then" in scanner
    assert "storage.power_samples[surf.index]" in scanner
    assert 'tostring(sidx) .. ":" .. base' in scanner
    assert 'rec.ammo_cats = ac' in scanner

    # control.lua
    assert "surface = surf.name," in ctrl
    assert "for _, j in ipairs(jobs or {}) do" in ctrl
    assert "jobs.jobs" not in ctrl
    assert "init_storage(true)" in ctrl and "init_storage(false)" in ctrl
    assert "A.on_setting_changed(e.setting)" in ctrl
    assert "if interval > 0 and e.tick % interval == 0 then" in ctrl

    # util.lua / train.lua / event_queue.lua
    assert "function util.sorted_keys(t)" in util
    assert "function util.force(name)" in util
    assert "sch and sch.valid then" in train and "sch.add_record(rec)" in train
    assert "s.count = count() + 1" in eq and "names = { [ent.name] = 1 }" in eq
    assert "get_spoil_ticks" in scanner
    assert "get_attraction_range_elongation" in defense
    assert "get_fuel_inventory" in defense

    # 4) 全 Mod 10 个 Lua 文件均不含美式拼写错误 ignore_unprioritized_targets
    for lua_file in sorted(root.rglob("*.lua")):
        src = lua_file.read_text(encoding="utf-8")
        assert "ignore_unprioritized_targets" not in src, f"{lua_file} 含错误美式拼写 ignore_unprioritized_targets"
