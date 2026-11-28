"""太空时代（Space Age）适配：用测试服导出的太空时代原型数据（tests/data/sa_2_1_proto.json，游戏 2.1.24 +
space-age/quality/recycler/elevated-rails）核对母星上的规划。

太空时代新增的机器（铸造厂、电磁厂、低温厂、回收机、生物室……）不进可选机器：模板都是按 3x3 组装机 / 化工厂
排的，配方能在组装机里做就照旧用组装机；turbo 传送带只加数据、不进自动档位（要靠钨，母星做不出来）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.rules.gamedata import GameData, bundled, overlay_live
from server.planning import PlanContext, Planner
from server.geometry.routers.belt_router import Router
from server.rules.tech import TechState
from server.geometry.templates.base import E, Layout, make, underground_pairs

EXPORT = json.loads((Path(__file__).parent / "data" / "sa_2_1_proto.json").read_text(encoding="utf-8"))
SA_MACHINES = {"foundry", "electromagnetic-plant", "cryogenic-plant", "recycler", "biochamber", "crusher",
               "captive-biter-spawner", "big-mining-drill", "biolab"}


def _data() -> GameData:
    return overlay_live(bundled(), EXPORT["recipes"], EXPORT["machines"], EXPORT["logistics"], EXPORT["modules"])


def _tech(all_researched: bool) -> TechState:
    st = TechState.from_export(EXPORT["technologies"], EXPORT["recipes"])
    if all_researched:
        for t in st.techs.values():
            t.researched = True
            st.enabled |= set(t.unlocks)
    return st


D = _data()


def test_sa_recipes_from_export() -> None:
    """火箭零件：低密度结构、处理器、火箭燃料各 1 个，3 秒；卫星配方没有了；新机器不进可选机器。"""
    r = D.recipes["rocket-part"]
    assert r.time == 3
    assert {a.name: a.amount for a in r.ingredients} == {"low-density-structure": 1, "processing-unit": 1,
                                                          "rocket-fuel": 1}
    # 卫星：内置数据里还留着，但游戏里没有这个配方，科技层认为它不存在（规划时报“解不开”）
    assert "satellite" not in _tech(True).known
    assert not SA_MACHINES & set(D.machines)
    assert "casting-iron" in D.recipes and "electromagnetic-plant" in D.recipes


def test_turbo_belt_data_but_not_auto_tier() -> None:
    """turbo 传送带 / 地下带有数据（玩家建的会出现在障碍里），但全研究时自动档位仍是 express。"""
    assert D.belts["turbo-transport-belt"].items_per_s == 60
    assert D.undergrounds["turbo-underground-belt"].max_distance == 11
    assert D.size_of("turbo-splitter") == D.size_of("splitter")
    assert _tech(True).best("belt", D) == "express-transport-belt"


def test_player_turbo_underground_in_obstacles() -> None:
    """玩家建的 turbo 地下带出现在寻路障碍里：配对按 11 格算，寻路器不报 KeyError（实机就是在这里崩的）。"""
    lay = Layout(entities=[make(D, "turbo-underground-belt", 0, 0, E, ug="input"),
                           make(D, "turbo-underground-belt", 11, 0, E, ug="output")])
    pairs, issues = underground_pairs(lay, D)
    assert pairs == {0: 1} and not issues
    Router(D, "express-transport-belt", lay, (-20, -20, 40, 20), set())


def test_quality_modules_never_auto_picked() -> None:
    avail = sorted(D.modules)
    assert any(m.startswith("quality-module") for m in avail)
    for policy in ("speed", "prod", "efficiency"):
        for machine, recipe in (("assembling-machine-3", "electronic-circuit"), ("chemical-plant", "plastic-bar"),
                                ("electric-mining-drill", None)):
            mods = D.pick_modules(machine, recipe, policy, avail)
            assert mods and not any(m.startswith("quality") for m in mods), (policy, machine, mods)


@pytest.mark.parametrize("product", ["automation-science-pack", "logistic-science-pack", "military-science-pack",
                                     "chemical-science-pack", "production-science-pack", "utility-science-pack",
                                     "low-density-structure", "rocket-fuel", "processing-unit", "battery"])
def test_plan_on_sa_data(product: str) -> None:
    """全研究时规划用的配方都是同名配方（不挑铸造 / 回收），机器都是本体机器。"""
    p = Planner(PlanContext(data=D, tech=_tech(True), mine=False)).plan(product, 0.1, plan_id="p1")
    recipes = {r for s in p.steps for r in s.params.get("_recipes", [])}
    assert not [r for r in recipes if r.startswith(("casting-", "molten-")) or r.endswith("-recycling")], recipes
    machines = {s.params.get("machine") for s in p.steps} - {None}
    assert not machines & SA_MACHINES
    assert p.tiers["belt"] == "express-transport-belt"


def test_fresh_sa_map_research_path() -> None:
    """新图：触发式科技（制作铁板、开采原油……）单独列出、不排进研究队列，没有解不开的配方。"""
    p = Planner(PlanContext(data=D, tech=_tech(False), mine=False)).plan("chemical-science-pack", 0.1, plan_id="p1")
    assert p.research.techs and not p.research.unknown
    assert {"steam-power", "electronics", "automation-science-pack", "oil-processing"} <= set(p.research.triggers)
    assert p.steps[0].kind == "research"


def test_suppliers_follow_refreshed_data(tmp_path: Path) -> None:
    """采矿 / 流体补给器跟着指挥官换数据：refresh_game_data 换成游戏导出的数据后，补给器寻路用的也是新数据
    （原来构造时拷了一份内置数据，玩家建的 turbo 地下带在采矿送料寻路里 KeyError）。"""
    from tests.test_commander import make as make_cmd
    c, _ = make_cmd(tmp_path)
    assert "turbo-underground-belt" not in c.supplier.data.undergrounds
    c.data = D
    assert c.supplier.data is D and c.fluids.data is D
    assert c.supplier.data.undergrounds["turbo-underground-belt"].max_distance == 11


RK = {"low-density-structure", "processing-unit", "rocket-fuel"}


def test_rocket_part_plan_and_silo_on_bus() -> None:
    """火箭零件：原料按计划速率配，发射井三种原料各一个输入口；单独过物料流（井收得到三样），整份计划上总线
    校验通过（碰撞、供电、物料流），发射井三个口都从总线取、没有外部口；耗电按 3.99 MW 算。"""
    from server.geometry.bus_layout import BusManager
    from server.execution.runtime import FactoryRuntime as Commander
    from server.planning import BUS_KINDS, module_layout
    from server.geometry.templates.base import simulate_flow

    belt = "express-transport-belt"
    p = Planner(PlanContext(data=D, tech=_tech(True), mine=False, belt=belt)).plan("rocket-part", 0.05, plan_id="p1")
    silos = [s for s in p.steps if s.kind == "silo"]
    assert len(silos) == 1
    s = silos[0]
    assert set(s.inputs) == RK and all(abs(v - 0.05) < 1e-9 for v in s.inputs.values())
    assert s.bom["rocket-silo"] == 1 and s.power_kw >= 3990
    assert not any(st.item == "rocket-part" for st in p.steps)
    lay = module_layout("silo", s.params, D)
    flow = simulate_flow(lay, D)
    assert not flow.issues and flow.machines_ok == flow.machines_total == 1, flow.issues
    bm = BusManager.create(0, 0, [], belt=belt, data=D)
    for st in p.steps:
        if st.kind in BUS_KINDS and st.kind != "refinery":
            ml = module_layout(st.kind, st.params, D)
            Commander._resolve_lane_refs(ml, p)
            st.module_id = f"p1-{st.id}"
            r = bm.add_module(ml, st.module_id, st.kind)
            if st.kind == "silo":
                assert not r.module.external, r.warnings
                assert {t.port for t in r.taps} == RK, r.taps
    assert bm.validate().ok


def test_rocket_part_over_one_silo_and_research() -> None:
    """超过一座发射井产能（1 个零件 / 3 秒）拆成两座；新图上规划会排发射井科技。"""
    p = Planner(PlanContext(data=D, tech=_tech(True), mine=False)).plan("rocket-part", 0.5, plan_id="p1")
    assert len([s for s in p.steps if s.kind == "silo"]) == 2
    p = Planner(PlanContext(data=D, tech=_tech(False), mine=False)).plan("rocket-part", 0.05, plan_id="p1")
    assert "rocket-silo" in p.research.techs and not p.research.unknown


# ---------------------------------------------------------------- 规划缺口（离线覆盖扫描，2026-11-24）


def _bus_ok(p) -> None:  # type: ignore[no-untyped-def]
    from server.geometry.bus_layout import BusManager
    from server.execution.runtime import FactoryRuntime as Commander
    from server.planning import BUS_KINDS, module_layout
    bm = BusManager.create(0, 0, [], belt="express-transport-belt", data=D)
    for st in p.steps:
        if st.kind in BUS_KINDS and st.kind != "refinery":
            ml = module_layout(st.kind, st.params, D)
            Commander._resolve_lane_refs(ml, p)
            st.module_id = f"p1-{st.id}"
            bm.add_module(ml, st.module_id, st.kind)
    rep = bm.validate()
    assert rep.ok, (rep.collisions[:3], [i.detail for i in rep.issues[:3]])


def _plan_sa(product: str, rate: float):  # type: ignore[no-untyped-def]
    return Planner(PlanContext(data=D, tech=_tech(True), mine=False, belt="express-transport-belt")).plan(
        product, rate, plan_id="p1")


@pytest.mark.parametrize("recipe,machines,dry,n_solid", [("refined-concrete", 3, False, 3),
                                                         ("express-splitter", 1, False, 3),
                                                         ("oil-refinery", 2, True, 5),
                                                         ("power-armor-mk2", 1, True, 5)])
def test_fluidmod_more_solids(recipe: str, machines: int, dry: bool, n_solid: int) -> None:
    """3~4 种固体 + 一种流体（钢筋混凝土、特快分流器）走第二条带；不吃流体的 5~6 种（炼油厂、能量装甲 Mk2）
    再加第三条带。碰撞、管网、供电、物料流都要过，每种固体一个口。"""
    from server.geometry.templates.base import check_power, simulate_flow
    from server.geometry.templates.fluidmod import FluidModSpec, build_fluidmod, machine_for
    from tests.test_oil import _fl, check_fluids
    m = machine_for(recipe, "assembling-machine-3", D, dry)
    lay = build_fluidmod(FluidModSpec(recipe=recipe, machine=m, machines=machines, rate=0.05, dry=dry,
                                      belt="express-transport-belt"), D)
    assert not lay.collisions()
    assert check_fluids(_fl(lay), D).ok
    pw = check_power(lay, D)
    assert not pw.unpowered and pw.components == 1
    flow = simulate_flow(lay, D)
    assert not flow.issues and flow.machines_ok == flow.machines_total == machines, flow.issues
    solid_in = [p for p in lay.ports if p.kind == "in" and not p.external]
    assert len(solid_in) == n_solid and len({p.items[0] for p in solid_in}) == n_solid
    assert len([p for p in lay.ports if p.external]) == (0 if dry else 1)


@pytest.mark.parametrize("product,rate", [("rail-ramp", 0.1), ("express-splitter", 0.1), ("oil-refinery", 0.1),
                                          ("rocket-silo", 0.01)])
def test_plan_more_solid_inputs_on_bus(product: str, rate: float) -> None:
    """原来报“组装机阵列放不下”的配方：规划出流体组装 / 多原料组装步骤，整份计划上总线校验通过。"""
    p = _plan_sa(product, rate)
    assert any(s.kind == "fluidmod" and s.params["recipe"] in ("refined-concrete", product) for s in p.steps)
    _bus_ok(p)


@pytest.mark.parametrize("product", ["piercing-shotgun-shell", "flamethrower-turret", "programmable-speaker"])
def test_bus_tap_order_retry(product: str) -> None:
    """四个原料口挨着、外侧两口先接会把中间的口围死：换顺序重试后接得上。"""
    _bus_ok(_plan_sa(product, 0.1))


def test_wood_is_external_port() -> None:
    """木头没有配方：产线照排，木头口是外部口、计划里提醒自己送；总线校验照过。"""
    p = _plan_sa("small-electric-pole", 0.5)
    st = next(s for s in p.steps if s.item == "small-electric-pole")
    assert any(e["items"] == ["wood"] for e in st.external)
    assert any(w.startswith("wood 没有配方") for w in p.warnings)
    _bus_ok(p)


def test_step_limit_only_guards_runaway() -> None:
    """着陆台卸货舱 0.005/s 共享合并后已由 46 步压缩至 ≤30 步，高产率平台起步包超过 40 步仍正常规划得出；
    产率离谱时照样报错、提示降低产率。"""
    from server.planning import PlanError
    assert 1 <= len(_plan_sa("landing-pad-unloading-bay", 0.005).steps) <= 30
    assert len(_plan_sa("space-platform-starter-pack", 0.1).steps) > 40
    assert _plan_sa("space-platform-starter-pack", 0.01).steps
    with pytest.raises(PlanError, match="降低产率"):
        _plan_sa("space-platform-starter-pack", 1.0)


def test_all_14_sa_fluids_recognized_and_routed_without_vanilla_hardcoding(tmp_path: Path) -> None:
    """回归（SA 流体全栈审计）：
    1) 全部 14 种 Space Age 流体（含无合成配方的 fusion-plasma）均被 GameData.is_fluid 识别为流体；
    2) fluid_tiles 尊重 offshore-pump / pumpjack 的真实 role 流体且保护 SA 流体机器不被异流贴管；
    3) FluidSupplier._is_offshore_fluid 严格按星球生效（火山/雷电/冰星绝不把 water 当近海泵）；
    4) 非水近海流体（lava/heavy-oil/ammoniacal-solution）走 scan_fluid_shores 并能端到端出管。
    """
    from server.execution.runtime import FactoryRuntime as Commander
    from server.core.config import Settings
    from server.rules.gamedata import GameData
    from server.geometry.templates.base import E, Entity, N, make
    from server.geometry.templates.fluids import fluid_role, fluid_tiles
    from tests.test_commander import FakeGame

    sa = GameData.load_space_age()
    sa_fluids = (
        "molten-iron", "molten-copper", "lava", "holmium-solution", "electrolyte",
        "ammoniacal-solution", "ammonia", "fluorine", "lithium-brine",
        "fluoroketone-hot", "fluoroketone-cold", "fusion-plasma",
        "thruster-fuel", "thruster-oxidizer",
    )
    for fl in sa_fluids:
        assert sa.is_fluid(fl) is True, f"{fl} 必须识别为流体"

    # 2) fluid_tiles 尊重 SA 泵/抽油机的 role 流体并把 SA 流体机器算入 foreign
    lava_pump = make(sa, "offshore-pump", 10, 10, N, role=fluid_role("lava"))
    acid_pj = make(sa, "pumpjack", 20, 20, N, role=fluid_role("sulfuric-acid"))
    foundry = Entity(name="foundry", x=30, y=30, w=5, h=5, d=N, recipe="casting-iron")
    own_l, for_l = fluid_tiles([lava_pump, acid_pj, foundry], "lava")
    assert lava_pump.tile in own_l and lava_pump.tile not in for_l
    assert acid_pj.tile in for_l and foundry.tile in for_l
    own_a, for_a = fluid_tiles([lava_pump, acid_pj, foundry], "sulfuric-acid")
    assert acid_pj.tile in own_a and lava_pump.tile in for_a

    # 3) _is_offshore_fluid 按星球精确生效
    g = FakeGame()
    c = Commander(Settings(state_file=tmp_path / "base.json"), g, data=sa)
    c.live = True
    c.refresh_game_data = lambda: {}  # type: ignore[method-assign]
    c.tech = _tech(True)
    expected_offshore = {
        "nauvis": "water",
        "gleba": "water",
        "vulcanus": "lava",
        "fulgora": "heavy-oil",
        "aquilo": "ammoniacal-solution",
        "platform-1": None,
    }
    for surf, want in expected_offshore.items():
        c.switch_surface(surf)
        for fl in ("water", "lava", "heavy-oil", "ammoniacal-solution"):
            assert c.fluids._is_offshore_fluid(fl) is (fl == want), (surf, fl)

    # 4) Vulcanus 端到端 lava 管线走 scan_fluid_shores（绝不走 scan_water），且 water 不会误寻湖岸
    c.switch_surface("vulcanus")
    g.water_y = -20  # FakeGame: y <= water_y 为熔岩海，y > water_y 为陆地
    orig_call = g.call
    shore_cmds: list[tuple[str, dict]] = []

    def _vulc_call(cmd: str, args=None):  # type: ignore[no-untyped-def]
        args = args or {}
        if cmd == "scan_fluid_shores":
            shore_cmds.append((cmd, dict(args)))
            return {"shores": [{"pos": {"x": 10.5, "y": -19.5}, "dist": 10, "fluid": "lava"}]}
        if cmd == "scan_water":
            shore_cmds.append((cmd, dict(args)))
            return {"shores": []}
        return orig_call(cmd, args)

    g.call = _vulc_call  # type: ignore[method-assign]
    res_lava = c.fluids.supply("vulc:lava", "lava", (10, 10), 100.0, [(10, 5)], "instant", "medium-electric-pole")
    assert res_lava["ok"] is True, res_lava
    assert res_lava["source"] == "offshore:lava"
    assert any(cmd == "scan_fluid_shores" and a.get("fluid") == "lava" for cmd, a in shore_cmds)
    assert not any(cmd == "scan_water" for cmd, _ in shore_cmds)

    res_water = c.fluids.supply("vulc:water", "water", (15, 10), 50.0, [(15, 5)], "instant", "medium-electric-pole")
    assert res_water["ok"] is False and "没有能分接的管网" in res_water["reason"]


def test_multi_planet_state_persistence_zero_bleed_bus_plans_supply_rail(tmp_path: Path) -> None:
    """全 5 星球 switch_surface / save / reload：总线、计划、supply.json、rail_supply.json 严格隔离且落盘恢复无串味。"""
    from server.execution.runtime import FactoryRuntime as Commander
    from server.core.config import Settings
    from server.rules.gamedata import GameData
    from server.planning import Plan
    from server.logistics.rail_direct import RailLineRec
    from tests.test_commander import FakeGame

    sa = GameData.load_space_age()
    root = tmp_path / "base_state.json"
    g = FakeGame()
    c = Commander(Settings(state_file=root), g, data=sa)
    c.live = True
    c.refresh_game_data = lambda: {}  # type: ignore[method-assign]
    c.tech = _tech(True)

    planets = [
        ("nauvis", 0, "iron-plate", "water"),
        ("vulcanus", 100, "calcite", "lava"),
        ("fulgora", 200, "scrap", "heavy-oil"),
        ("gleba", 300, "yumako", "water"),
        ("aquilo", 400, "lithium", "ammoniacal-solution"),
    ]
    for surf, x0, lane_item, fluid_name in planets:
        c.switch_surface(surf)
        c.init_main_bus(x0, 0, [lane_item], supply={lane_item: 15.0})
        c.plans[f"plan-{surf}"] = Plan(id=f"plan-{surf}", product=lane_item, rate=1.0, tiers={"surface": surf})
        c.fluids.register_producer(f"prod-{surf}", fluid_name, (x0 + 5, 20), 500.0)
        c.rail.recs[f"rail-{surf}"] = RailLineRec(
            id=f"rail-{surf}", item=lane_item, load_station=f"L-{surf}", unload_station=f"U-{surf}",
            load_at=(x0 + 200, 50), unload_at=(x0, 50), wagons=2, length_tiles=200, turns=0,
        )
        c.rail.save()
        c._save()

    # 切回全部 5 星验证内存缓存零串味，再开新 Commander 验证磁盘持久化零串味
    c2 = Commander(Settings(state_file=root), g, data=sa)
    for surf, x0, lane_item, fluid_name in planets:
        c.switch_surface(surf)
        c2.switch_surface(surf)
        for inst in (c, c2):
            assert inst.bm is not None and inst.bm.state.x0 == x0
            assert [ln.item for ln in inst.bm.state.lanes] == [lane_item]
            assert list(inst.plans.keys()) == [f"plan-{surf}"]
            assert list(inst.supplier.recs.keys()) == [f"prod-{surf}"]
            assert inst.supplier.recs[f"prod-{surf}"].fluid.fluid == fluid_name  # type: ignore[union-attr]
            assert list(inst.rail.recs.keys()) == [f"rail-{surf}"]


def test_vulcanus_supply_avoids_demolisher_territory_and_warns_when_unavoidable(tmp_path: Path) -> None:
    """回归（火山星采矿安全）：
    1) 有两片钨矿（近矿在毁灭者领地内、远矿在安全区）时，Supplier 自动跳过近矿选安全区并装 big-mining-drill；
    2) 附近全部矿脉都在毁灭者领地内时，标记 demolisher_warn=True 并由 note_nest 发出 plan_demolisher_killbox 告警。
    """
    from server.execution.runtime import FactoryRuntime as Commander
    from server.core.config import Settings
    from server.rules.gamedata import GameData
    from server.geometry.templates.mining import MineSpec
    from tests.test_sa_defense import SAFakeGame

    sa = GameData.load_space_age()
    g = SAFakeGame()
    g.ores = {"tungsten-ore": (20, 120, 60, 160)}
    g.extra_ores = [("tungsten-ore", (200, 120, 240, 160))]
    g.demolishers = [{
        "id": "t:0:100:100:200",
        "bbox": [0, 100, 100, 200],
        "center": [50, 150],
        "demolishers": [{"name": "small-demolisher", "x": 50, "y": 150, "hp": 30000, "max_hp": 30000}],
    }]

    c = Commander(Settings(state_file=tmp_path / "base.json"), g, data=sa)
    c.live = True
    c.refresh_game_data = lambda: {}  # type: ignore[method-assign]
    c.tech = _tech(True)
    c.switch_surface("vulcanus")
    c.init_main_bus(0, 0, [])

    # 1) 硬矿 tungsten-ore 强制使用 big-mining-drill，且跳过更近的毁灭者领地矿簇，选中 (200..240, 120..160) 安全矿簇
    drill = c.supplier._drill_for("tungsten-ore", "electric-mining-drill")
    assert drill == "big-mining-drill"
    safe_mine = c.supplier.find_mine(MineSpec(resource="tungsten-ore", drills=2, drill=drill), (20, 60), set())
    drills = [e for e in safe_mine.entities if e.role == "drill"]
    assert len(drills) == 2 and all(e.name == "big-mining-drill" for e in drills)
    assert all(e.x >= 200 for e in drills), [(e.x, e.y) for e in drills]
    assert not safe_mine.info.get("demolisher_warn")

    # 2) 当唯一可用矿脉位于毁灭者领地内时，标记 demolisher_warn 并由 note_nest 记录杀伤阵提醒
    g.extra_ores = []
    warn_mine = c.supplier.find_mine(MineSpec(resource="tungsten-ore", drills=2, drill=drill), (20, 60), set())
    assert warn_mine.info.get("demolisher_warn") is True
    c.supplier.note_nest("tungsten-ore", warn_mine)
    notes = c.supplier.pop_notes()
    assert any("毁灭者领地" in n and "plan_demolisher_killbox" in n for n in notes), notes


