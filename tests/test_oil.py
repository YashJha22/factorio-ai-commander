"""阶段 C：高级炼油块（裂解 + 润滑油 + 重油优先泵）、流体模块（化工厂 / 流体组装机）、
按全计划流体需求配生产方、生产方出口管网分接。"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from server.geometry.bus_layout import BusManager
from server.rules.gamedata import bundled
from server.planning import PlanContext, PlanError, make_plan, module_layout
from server.rules.tech import TechState
from server.geometry.templates.base import S, check_power
from server.geometry.templates.fluidmod import (FluidModError, FluidModSpec, build_fluidmod, fluid_recipe_info, fluidmod_sizes,
                                       machine_for)
from server.geometry.templates.fluids import FLUID_ENTITIES, check_fluids
from server.geometry.templates.fluids import ENGINE_STEAM, _float_points
from server.geometry.templates.refinery import (GATE_AT, SINK_AT, SINK_RECIPE, RefineryError, build_refinery, refinery_sizes,
                                      sink_engines_for)
from tests.test_fluids import _make_fluid, _net, _world_ok

D = bundled()
GAS, LIGHT, HEAVY, LUBE = "petroleum-gas", "light-oil", "heavy-oil", "lubricant"


def _fl(lay):  # type: ignore[no-untyped-def]
    return [e for e in lay.entities if e.name in FLUID_ENTITIES]


# ---------------------------------------------------------------- 炼油配比


@pytest.mark.parametrize("dem", [{GAS: 30}, {GAS: 30, LUBE: 5}, {LUBE: 10}, {GAS: 20, LIGHT: 4}, {GAS: 2, LUBE: 3}])
def test_refinery_sizes_balance(dem: dict[str, float]) -> None:
    """按配方数据核对：设计次数下石油气、轻油、重油都够，台数够跑设计次数。"""
    spec, _ = refinery_sizes(dem, D)
    r, hc, lc, lu = (D.recipes[k] for k in ("advanced-oil-processing", "heavy-oil-cracking", "light-oil-cracking",
                                             "lubricant"))
    amt = lambda xs, n: sum(a.amount for a in xs if a.name == n)  # noqa: E731
    x = spec.crafts
    heavy = amt(r.products, HEAVY) * x
    lube_heavy = dem.get(LUBE, 0) * amt(lu.ingredients, HEAVY) / amt(lu.products, LUBE)
    assert heavy + 1e-6 >= lube_heavy
    light = amt(r.products, LIGHT) * x + (heavy - lube_heavy) / amt(hc.ingredients, HEAVY) * amt(hc.products, LIGHT)
    assert light + 1e-6 >= dem.get(LIGHT, 0)
    gas = amt(r.products, GAS) * x + (light - dem.get(LIGHT, 0)) / amt(lc.ingredients, LIGHT) * amt(lc.products, GAS)
    assert gas + 1e-6 >= dem.get(GAS, 0)
    per_ref = D.machines["oil-refinery"].speed / r.time
    assert spec.refineries * per_ref + 1e-9 >= x
    # 重油裂解按重油全部裂解配（润滑油停了也不堵）
    assert spec.heavy_crackers * D.machines["chemical-plant"].speed / hc.time + 1e-9 >= heavy / amt(hc.ingredients, HEAVY)
    assert spec.exports == {k: v for k, v in dem.items() if v > 0}


def test_refinery_basic_only_gas() -> None:
    spec, _ = refinery_sizes({GAS: 20}, D, advanced=False)
    assert spec.recipe == "basic-oil-processing" and not spec.heavy_crackers and not spec.light_crackers
    with pytest.raises(RefineryError):
        refinery_sizes({LUBE: 1}, D, advanced=False)


def test_refinery_sizes_warns_on_idle_gas_and_light_export() -> None:
    _, w = refinery_sizes({LUBE: 10}, D)
    assert any("没有消耗" in x for x in w)
    _, w = refinery_sizes({GAS: 10, LIGHT: 2}, D)
    assert any("轻油对外" in x for x in w)


# ---------------------------------------------------------------- 炼油块模板


@pytest.mark.parametrize("dem", [{GAS: 30}, {GAS: 30, LUBE: 5}, {LUBE: 10}, {GAS: 20, LIGHT: 4}, {GAS: 60, LUBE: 15}])
def test_refinery_template_fluids_power(dem: dict[str, float]) -> None:
    spec, _ = refinery_sizes(dem, D)
    lay = build_refinery(spec, D)
    assert not lay.collisions()
    rep = check_fluids(_fl(lay), D)
    assert rep.ok, rep.issues[:5]
    assert all(len(n["fluids"]) <= 1 for n in rep.networks)
    pw = check_power(lay, D)
    assert not pw.unpowered and pw.components == 1
    ext = {p.name: p for p in lay.ports if p.kind == "out"}
    assert set(ext) == set(dem) and all(p.external and p.d == S for p in ext.values())   # 朝南出模块
    ins = {p.items[0] for p in lay.ports if p.kind == "in"}
    assert ins == {"crude-oil", "water"}
    machines: dict[str, int] = {}
    for n in rep.networks:
        for k, v in n["machines"].items():
            machines[k] = machines.get(k, 0) + v
    # 每座炼油厂在原油网、水网和每种产物网里各算一次
    assert sum(n["machines"].get("oil-refinery", 0) for n in rep.networks if n["fluids"] == ["crude-oil"]) == spec.refineries


def test_refinery_lube_priority_pump() -> None:
    """有润滑油时：重油总管被泵切成两段，泵靠储罐里的重油量开关（重油先给润滑油）。"""
    spec, _ = refinery_sizes({GAS: 30, LUBE: 5}, D)
    lay = build_refinery(spec, D)
    pumps = [e for e in lay.entities if e.name == "pump"]
    assert len(pumps) == 1
    gx, gy, fluid, n = pumps[0].gate  # type: ignore[misc]
    assert fluid == HEAVY and n == GATE_AT
    tank = next(e for e in lay.entities if e.name == "storage-tank")
    assert (gx, gy) in set(tank.tiles())
    heavy = [n for n in check_fluids(_fl(lay), D).networks if n["fluids"] == [HEAVY]]
    assert len(heavy) == 2
    # 储罐和润滑油厂在泵前那段，重油裂解在泵后
    front = next(n for n in heavy if n["machines"].get("storage-tank"))
    assert front["machines"].get("chemical-plant", 0) == spec.lube_plants
    back = next(n for n in heavy if n is not front)
    assert back["machines"].get("chemical-plant", 0) == spec.heavy_crackers


def test_gas_sink_sizing_follows_grid_load() -> None:
    """余气出口的蒸汽机按电网负载分摊：黄瓶基地 40 台蒸汽机（36 MW 满载）实发 9.3 MW，烧 1.7 气/s 要 5 台。"""
    n, w = sink_engines_for(1.7, D, grid=(36e6, 9.3e6))
    assert n == 5 and not w
    n0, _ = sink_engines_for(1.7, D)                 # 不知道电网：按 25% 出力
    assert n0 == 5
    n2, w2 = sink_engines_for(1.7, D, grid=(36e6, 0.5e6))
    assert n2 == 5 and any("不够" in x for x in w2)
    assert refinery_sizes({LUBE: 5}, D)[0].sink_engines == 0             # 默认不加
    assert refinery_sizes({GAS: 30}, D, sink=True)[0].sink_engines == 0  # 只出石油气不用加


@pytest.mark.parametrize("dem", [{LUBE: 5}, {GAS: 30, LUBE: 5}, {GAS: 60, LUBE: 15}, {GAS: 10, LIGHT: 2, LUBE: 2}])
@pytest.mark.parametrize("gap", [0, 3])
def test_refinery_gas_sink(dem: dict[str, float], gap: int) -> None:
    """余气出口：石油气总管东端储罐 → 泵（读储罐气量过 80% 才开）→ 化工厂做固体燃料 → 锅炉 → 蒸汽机。"""
    spec, _ = refinery_sizes(dem, D, sink=True)
    spec = spec.model_copy(update={"sink_gap": gap})
    n = spec.sink_engines
    assert n >= 1
    lay = build_refinery(spec, D)
    assert not lay.collisions()
    rep = check_fluids(_fl(lay), D)
    assert rep.ok, rep.issues[:5]
    pw = check_power(lay, D)
    assert not pw.unpowered and pw.components == 1
    gas = [x for x in rep.networks if x["fluids"] == [GAS]]
    sink_net = [x for x in gas if x["machines"].get("chemical-plant", 0) == n and "oil-refinery" not in x["machines"]]
    assert len(sink_net) == 1 and sink_net[0]["machines"].get("pump") == 1
    main = [x for x in gas if x["machines"].get("oil-refinery")]
    assert len(main) == 1 and main[0]["machines"].get("storage-tank") == 1
    steam = [x for x in rep.networks if x["fluids"] == ["steam"]]
    assert len(steam) == n and all(x["machines"] == {"boiler": 1, "steam-engine": 1} for x in steam)
    water = [x for x in rep.networks if x["fluids"] == ["water"]]
    assert len(water) == 1 and water[0]["machines"].get("boiler") == n
    # 闸门：读储罐中心格的石油气
    pump = next(e for e in lay.entities if e.name == "pump" and e.gate and e.gate[2] == GAS)
    gx, gy, _, at = pump.gate  # type: ignore[misc]
    tank = next(e for e in lay.entities if e.name == "storage-tank" and (gx, gy) in set(e.tiles()))
    assert at == SINK_AT and tank.role == "fluid:" + GAS
    # 蒸汽机南端口外面什么都没有
    occ = lay.occupancy()
    for e in lay.entities:
        if e.name == "steam-engine":
            (_, far), = [p for p in _float_points(e, ENGINE_STEAM) if p[1][1] > e.y + e.h - 1]
            assert far not in occ
    assert sum(1 for e in lay.entities if e.recipe == SINK_RECIPE) == n
    # 出口还在南沿
    y_max = max(e.y + e.h - 1 for e in lay.entities)
    assert all(p.y == y_max for p in lay.ports if p.external)
    assert lay.info["gas_sink"] == n


def test_refinery_gas_sink_on_bus() -> None:
    spec, _ = refinery_sizes({GAS: 30, LUBE: 5}, D, sink=True)
    bm = BusManager.create(0, 0, ["iron-plate", "copper-plate"], supply={"iron-plate": 15, "copper-plate": 15}, data=D)
    bm.add_module(build_refinery(spec, D), "oil", "refinery")
    assert bm.validate().ok


def test_refinery_sits_on_bus() -> None:
    spec, _ = refinery_sizes({GAS: 30, LUBE: 5}, D)
    bm = BusManager.create(0, 0, ["iron-plate", "copper-plate"], supply={"iron-plate": 15, "copper-plate": 15}, data=D)
    r = bm.add_module(build_refinery(spec, D), "oil", "refinery")
    assert set(r.module.external) >= {"crude", "water", GAS, LUBE}
    assert bm.validate().ok
    _gates_on_tanks(r.module.entities)


def _gates_on_tanks(ents) -> int:  # type: ignore[no-untyped-def]
    """模块放到世界坐标后，泵的电路条件格要落在储罐上（以前 moved 不平移条件格，实机接不上线）。"""
    tanks = {t for e in ents if e.name == "storage-tank" for t in e.tiles()}
    gated = [e for e in ents if e.gate]
    assert gated and all((e.gate[0], e.gate[1]) in tanks for e in gated), [(e.tile, e.gate) for e in gated]
    return len(gated)


def test_old_state_gates_migrated(tmp_path: Path) -> None:
    """老存档：模块里条件格还是模块内坐标，加载时平移到世界坐标。"""
    from server.geometry.bus_layout import fix_module_gates
    spec, _ = refinery_sizes({GAS: 30, LUBE: 5}, D, sink=True)
    bm = BusManager.create(0, 0, ["iron-plate", "copper-plate"], supply={"iron-plate": 15, "copper-plate": 15}, data=D)
    m = bm.add_module(build_refinery(spec, D), "oil", "refinery").module
    assert _gates_on_tanks(m.entities) == 2
    good = [e.gate for e in m.entities if e.gate]
    for i, e in enumerate(m.entities):
        if e.gate:
            gx, gy, it, n = e.gate
            m.entities[i] = e.model_copy(update={"gate": (gx - m.x, gy - m.y, it, n)})
    p = tmp_path / "bus.json"
    p.write_text(bm.state.model_dump_json(), encoding="utf-8")
    bm2 = BusManager.from_json(p.read_text(encoding="utf-8"), D)
    m2 = next(x for x in bm2.state.modules if x.id == m.id)
    assert [e.gate for e in m2.entities if e.gate] == good
    assert fix_module_gates(bm2.state) == []          # 再跑一次不动


# ---------------------------------------------------------------- 流体模块


RECIPES = [("plastic-bar", 2.0, "assembling-machine-2"), ("sulfur", 1.0, ""), ("sulfuric-acid", 50.0, ""),
           ("battery", 0.5, ""), ("processing-unit", 0.3, "assembling-machine-3"),
           ("electric-engine-unit", 0.2, "assembling-machine-2"), ("express-transport-belt", 0.5, "assembling-machine-2"),
           ("solid-fuel-from-petroleum-gas", 1.0, ""), ("rocket-fuel", 0.1, "assembling-machine-3")]


@pytest.mark.parametrize("recipe,rate,asm", RECIPES)
def test_fluidmod_template(recipe: str, rate: float, asm: str) -> None:
    m = machine_for(recipe, asm, D)
    n, long_in = fluidmod_sizes(recipe, rate, m, D)
    lay = build_fluidmod(FluidModSpec(recipe=recipe, machine=m, machines=n, rate=rate, long_in=long_in), D)
    assert not lay.collisions()
    rep = check_fluids(_fl(lay), D)
    assert rep.ok, rep.issues[:5]
    assert all(len(x["fluids"]) <= 1 for x in rep.networks)
    pw = check_power(lay, D)
    assert not pw.unpowered and pw.components == 1
    info = fluid_recipe_info(recipe, D)
    assert lay.info["rate"] == pytest.approx(rate)      # 台数按机械臂吞吐配足
    fl_ports = {p.items[0] for p in lay.ports if p.external}
    assert fl_ports == {f for f, _ in info["fluids"]} | ({info["product"]} if info["fluid_out"] else set())
    for net in rep.networks:
        if net["fluids"] and net["fluids"][0] in fl_ports:
            assert sum(net["machines"].values()) == n, net


def test_fluidmod_long_inserters_and_machine_tier() -> None:
    # 处理器一次要 22 个固体：一台长臂跟不上 3 型组装机，放两台
    n, long_in = fluidmod_sizes("processing-unit", 0.3, "assembling-machine-3", D)
    assert long_in == 2
    assert machine_for("processing-unit", "assembling-machine-1", D) == "assembling-machine-2"   # 1 型没有流体口
    assert machine_for("plastic-bar", "assembling-machine-3", D) == "chemical-plant"
    with pytest.raises(FluidModError):
        fluid_recipe_info("iron-gear-wheel", D)
    with pytest.raises(FluidModError):
        fluid_recipe_info("advanced-oil-processing", D)       # 三种产物：在炼油块里


# ---------------------------------------------------------------- 规划


def _plan(product: str, rate: float, **kw):  # type: ignore[no-untyped-def]
    return make_plan(PlanContext(data=D, tech=TechState.everything(), power_ok=True, **kw), product, rate)


def _tee_order_ok(plan) -> None:  # type: ignore[no-untyped-def]
    idx = {s.id: i for i, s in enumerate(plan.steps)}
    for s in plan.steps:
        for d in s.needs:
            assert idx[d] < idx[s.id], (s.id, d)


@pytest.mark.parametrize("product,fluidmods,exports", [
    ("production-science-pack", {"plastic-bar"}, {GAS}),
    ("utility-science-pack", {"plastic-bar", "battery", "sulfur", "sulfuric-acid", "processing-unit",
                              "electric-engine-unit"}, {GAS, LUBE}),
    ("chemical-science-pack", {"plastic-bar", "sulfur"}, {GAS}),
    ("express-transport-belt", {"express-transport-belt"}, {LUBE}),
    ("rocket-fuel", {"solid-fuel", "rocket-fuel"}, {GAS, LIGHT}),
])
def test_plan_oil_products(product: str, fluidmods: set[str], exports: set[str]) -> None:
    plan = _plan(product, 0.1)
    assert not [s for s in plan.steps if s.kind == "chem"]
    assert {s.item for s in plan.steps if s.kind == "fluidmod"} == fluidmods
    refs = [s for s in plan.steps if s.kind == "refinery"]
    assert len(refs) == 1 and set(refs[0].outputs) == exports      # 全计划只一个炼油块
    _tee_order_ok(plan)
    # 每个吃非原料流体的口都有一个分接步骤，依赖消耗方和生产方
    tees = [s for s in plan.steps if s.kind == "fluid" and s.title.startswith("管线分接")]
    fm = {s.id: s for s in plan.steps if s.kind == "fluidmod"}
    need_tee = {sid for sid, s in fm.items() if any(e["items"][0] in (GAS, LIGHT, LUBE, "sulfuric-acid") for e in s.external)}
    assert {t.params["for"] for t in tees} == need_tee
    for t in tees:
        assert t.params["from"] and all(p in t.needs for p in t.params["from"])
    # 原油只进炼油块；炼油块的出口总量 = 各消耗口之和
    crude = [e for s in plan.steps for e in s.external if e["items"] == ["crude-oil"]]
    assert len(crude) == 1
    for f in exports:
        want = sum(e["rate"] for s in plan.steps if s.kind == "fluidmod" for e in s.external if e["items"] == [f])
        assert refs[0].outputs[f] == pytest.approx(want, rel=1e-3)
    assert "advanced-oil-processing" in plan.steps[0].params.get("techs", []) or not plan.research.techs


def test_plan_acid_before_refinery_and_sulfur_gas_counted() -> None:
    plan = _plan("battery", 0.5)
    ids = [s.id for s in plan.steps]
    acid = next(s for s in plan.steps if s.kind == "fluidmod" and s.item == "sulfuric-acid")
    sulfur = next(s for s in plan.steps if s.kind == "fluidmod" and s.item == "sulfur")
    ref = next(s for s in plan.steps if s.kind == "refinery")
    assert ids.index(acid.id) < ids.index(ref.id)
    gas = next(e["rate"] for e in sulfur.external if e["items"] == [GAS])
    assert ref.outputs[GAS] == pytest.approx(gas)
    assert acid.outputs["sulfuric-acid"] == pytest.approx(10.0)     # 0.5 电池 × 20 硫酸


def test_plan_uses_spare_producer_net() -> None:
    """已建的炼油块石油气还有余量：塑料口整口接过去，不再新建炼油块。"""
    plan = _plan("plastic-bar", 0.5, fluid_spare={GAS: 20.0})
    assert not [s for s in plan.steps if s.kind == "refinery"]
    tee = next(s for s in plan.steps if s.kind == "fluid" and s.title.startswith("管线分接"))
    assert tee.params["from"] == [] and "已建管网" in tee.title
    # 余量不够一个口：新建
    plan = _plan("plastic-bar", 0.5, fluid_spare={GAS: 1.0})
    assert [s for s in plan.steps if s.kind == "refinery"]


def test_plan_old_chem_path_still_available() -> None:
    plan = _plan("plastic-bar", 0.5, oil_block=False)
    assert [s for s in plan.steps if s.kind == "chem"] and not [s for s in plan.steps if s.kind == "refinery"]


def test_plan_fluid_target_supported_and_unknown_rejected() -> None:
    p = _plan("lubricant", 1.0)
    assert any(s.kind == "fluid_tank" and s.item == "lubricant" for s in p.steps)
    assert any(s.kind == "refinery" and "lubricant" in s.outputs for s in p.steps)
    with pytest.raises(PlanError):
        _plan("steam", 1.0)


# ---------------------------------------------------------------- 假游戏整条施工


def _built_ok(c, g, plan_id):  # type: ignore[no-untyped-def]
    res = c.execute_plan(plan_id, build_mode="instant", max_steps=60)
    assert not res["left"], [r for r in res["results"] if not r.get("ok", True)]
    return _world_ok(c, g)


def test_execute_battery_acid_chain(tmp_path: Path) -> None:
    """电池：硫磺（吃炼油块的石油气）→ 硫酸模块（出口登记成管网）→ 电池分接硫酸。"""
    c, g = _make_fluid(tmp_path)
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("battery", 0.2, reuse=False)
    nets = _built_ok(c, g, brief["id"])
    recs = [r for r in c.supplier.recs.values() if r.fluid]
    acid_root = next(r for r in recs if r.fluid.fluid == "sulfuric-acid" and r.fluid.root == r.id)
    acid_tee = next(r for r in recs if r.fluid.fluid == "sulfuric-acid" and r.fluid.root != r.id)
    assert acid_root.id.startswith("prod:") and acid_tee.fluid.load == pytest.approx(4.0)
    an = _net(nets, "sulfuric-acid")
    assert sum(n["machines"].get("chemical-plant", 0) for n in an) >= 2      # 硫酸厂 + 电池厂
    gn = _net(nets, GAS)
    assert sum(n["machines"].get("oil-refinery", 0) for n in gn) == 1
    assert c._need_bus().validate().ok
    # 炼油块不占总线槽位：建在槽位带以南的空地上，电线杆串接回总线电网（validate 的电网检查已覆盖）
    st = c._need_bus().state
    assert [m.kind for m in st.detached] == ["refinery"] and all(m.kind != "refinery" for m in st.modules)
    ref = st.detached[0]
    assert ref.y >= st.geom.slot_y + 40
    assert any(e.role == "power" and e.y < ref.y for e in ref.entities)


def test_refinery_placed_near_running_plan(tmp_path: Path) -> None:
    """总线很长、老产线都在远处：炼油块放在正在执行的计划自己的产线附近，不放在全线平均位置（2026-11-24 实机：
    总线 2000 格，炼油块落在半路，石油气管线上千格放不下泵）。"""
    from server.geometry.bus_layout import ModuleRec
    c, g = _make_fluid(tmp_path)
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("battery", 0.2, reuse=False)
    res = c.execute_plan(brief["id"], build_mode="instant", max_steps=60)
    assert not res["left"]
    plan = c.plans[brief["id"]]
    st = c._need_bus().state
    xs = [m.x for m in st.modules]
    ref_step = next(s for s in plan.steps if s.kind == "refinery")
    for i in range(12):    # 远在西边的老产线（只占位置，不画实体）
        st.modules.insert(0, ModuleRec(id=f"old-{i}", name="old", kind="module", x=-3000 - 10 * i, y=st.geom.slot_y,
                                       width=4, height=4, entities=[], ports=[]))
    lay = module_layout("refinery", ref_step.params, c.data)
    c._running = plan
    try:
        out = c.place_detached(lay, "refinery-again", "refinery", "instant")
    finally:
        c._running = None
    assert out.ok, out.reason
    assert min(xs) - 300 <= out.x <= max(xs) + 300, (out.x, xs)


def test_execute_express_belt_lube_gate(tmp_path: Path) -> None:
    """极速带：炼油块出润滑油（重油优先泵带电路条件），组装机分接润滑油；泵的条件发给了游戏。"""
    c, g = _make_fluid(tmp_path)
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("express-transport-belt", 0.1, reuse=False)
    nets = _built_ok(c, g, brief["id"])
    ln = _net(nets, LUBE)
    assert any(n["machines"].get("assembling-machine-3") or n["machines"].get("assembling-machine-2") for n in ln), ln
    gated = [e for _, e in g.built if e["n"] == "pump" and e.get("g")]
    by = {e["g"][2]: e["g"][3] for e in gated}
    tanks = {t for _, e in g.built if e["n"] == "storage-tank" for t in g.footprint(e)}
    assert all((math.floor(e["g"][0]), math.floor(e["g"][1])) in tanks for e in gated), gated
    assert len(gated) == 2 and by == {HEAVY: GATE_AT, GAS: SINK_AT}      # 重油优先泵 + 余气出口泵
    assert any(e["n"] == "steam-engine" for _, e in g.built) and any(e.get("r") == SINK_RECIPE for _, e in g.built)


def test_add_gas_sink_to_built_refinery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """已建的老炼油块（没有余气出口）：只建新增实体，旧实体一个不动，世界里流体网照样对。"""
    import server.execution.planning_coord as pc
    monkeypatch.setattr(pc, "PlanContext", lambda **kw: PlanContext(**kw, gas_sink=False))
    c, g = _make_fluid(tmp_path)
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("express-transport-belt", 0.1, reuse=False, mine=False)
    _built_ok(c, g, brief["id"])
    assert not any(e["n"] == "steam-engine" for _, e in g.built)
    n0 = len(g.built)
    ref = next(m for m in c.bm.state.detached if m.kind == "refinery")
    old = [(e.name, e.x, e.y) for e in ref.entities]
    dry = c.add_gas_sink(apply=False)
    assert dry["ok"] and dry["dry"] and len(g.built) == n0
    r = c.add_gas_sink()
    assert r["ok"], r
    new = g.built[n0:]
    assert len(new) == r["entities"] and sum(1 for _, e in new if e["n"] == "steam-engine") == r["engines"]
    ref2 = next(m for m in c.bm.state.detached if m.id == ref.id)
    assert [(e.name, e.x, e.y) for e in ref2.entities[:len(old)]] == old
    assert c.bm.validate().ok
    _world_ok(c, g)
    gated = {e["g"][2] for _, e in g.built if e["n"] == "pump" and e.get("g")}
    assert gated == {HEAVY, GAS}
    assert c.add_gas_sink()["already"] == r["engines"]


def test_add_gas_sink_refuses_when_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """加装区域压着采矿送料带（不在总线状态里）：余气单元往东挪也让不开时拒绝，什么都不建，状态不变。"""
    import server.execution.planning_coord as pc
    monkeypatch.setattr(pc, "PlanContext", lambda **kw: PlanContext(**kw, gas_sink=False))
    c, g = _make_fluid(tmp_path)
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("express-transport-belt", 0.1, reuse=False)
    _built_ok(c, g, brief["id"])
    n0, st0 = len(g.built), c.bm.state.model_dump_json()
    r = c.add_gas_sink()       # 这张图上送料带南北穿过炼油块东边，总管延长段怎么挪都要压上
    assert not r["ok"] and r["conflicts"] and r["gap"] == 40, r
    assert len(g.built) == n0 and c.bm.state.model_dump_json() == st0


def test_crude_root_grows_pumpjacks(tmp_path: Path) -> None:
    """第二个炼油块要的原油超过已建油田余量：在同一油田补抽油机接回原管网（cap 增加），不另开长管线。"""
    c, g = _make_fluid(tmp_path)
    c.init_main_bus(0, 0, [])
    a = c.plan_production("plastic-bar", 0.3, reuse=False)
    _built_ok(c, g, a["id"])
    root = next(r for r in c.supplier.recs.values() if r.fluid and r.fluid.fluid == "crude-oil" and r.fluid.root == r.id)
    cap0, pj0 = root.fluid.cap, sum(1 for _, e in g.built if e["n"] == "pumpjack")
    b = c.plan_production("plastic-bar", 2.0, reuse=False)
    res = c.execute_plan(b["id"], build_mode="instant", max_steps=60)
    assert not res["left"], [r for r in res["results"] if not r.get("ok", True)]
    nets = _world_ok(c, g)
    roots = [r for r in c.supplier.recs.values() if r.fluid and r.fluid.fluid == "crude-oil" and r.fluid.root == r.id]
    assert roots == [root]
    assert root.fluid.cap > cap0 and root.fluid.cap + 1e-6 >= root.fluid.load
    assert sum(1 for _, e in g.built if e["n"] == "pumpjack") > pj0
    tee = next(r for r in c.supplier.recs.values() if r.id.startswith(b["id"]) and r.fluid and r.fluid.fluid == "crude-oil")
    assert any(e.name == "pumpjack" for e in tee.entities)
    # 新抽油机都在有炼油厂的原油网里（经泵），每台都通电
    cn = _net(nets, "crude-oil")
    assert sum(n["machines"].get("pumpjack", 0) for n in cn) == sum(1 for _, e in g.built if e["n"] == "pumpjack")
    from server.geometry.templates.base import Layout
    lay = Layout(entities=c.fluids._world())
    pw = check_power(lay, D)
    assert not {e.tile for e in lay.entities if e.name in ("pumpjack", "pump")} & set(pw.unpowered)
