"""出口限速器（templates/meter.py）：计划最终产物、产能远超计划的中间产物，出口按计划产率放行。"""

from __future__ import annotations

import math

import pytest

from server.geometry.bus_layout import BusManager
from server.geometry.templates.base import N, Entity, MeterCfg, make
from server.geometry.templates.meter import ARITH, CAP_ITEMS, CONST, DECIDER, S, WIRE, meter_inc, meter_rate, place_meter
from tests.test_space_age import D, _plan_sa


def _bus(p, meter: bool = True):  # type: ignore[no-untyped-def]
    from server.execution.runtime import FactoryRuntime as Commander
    from server.planning import BUS_KINDS, module_layout
    bm = BusManager.create(0, 0, [], belt="express-transport-belt", data=D)
    bm.state.meter_out = meter
    warns: list[str] = []
    for st in p.steps:
        if st.kind in BUS_KINDS and st.kind != "refinery":
            ml = module_layout(st.kind, st.params, D)
            Commander._resolve_lane_refs(ml, p)
            st.module_id = f"p1-{st.id}"
            warns += bm.add_module(ml, st.module_id, st.kind).warnings
    return bm, warns


def _d(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def test_meter_numbers() -> None:
    assert meter_inc(1.0) == 10000 and meter_inc(0.02) == 200 and meter_inc(1e-9) == 1
    assert meter_rate(meter_inc(0.37)) == pytest.approx(0.37)


@pytest.mark.parametrize("item,rate", [("refined-concrete", 1.0), ("oil-refinery", 0.02),
                                       ("electronic-circuit", 0.5), ("rail-ramp", 0.1)])
def test_final_product_gets_meter(item: str, rate: float) -> None:
    """最终产物产线自动带限速器：三个组合器在模块外框里、离受控传送带和彼此都在电路线长度内，
    受控的是出口外第一格普通传送带，放行产率等于汇入口登记的计划产率；中间产物产线不装。总线校验要过。"""
    bm, warns = _bus(_plan_sa(item, rate))
    rep = bm.validate()
    assert rep.ok, (rep.collisions[:3], rep.power.unpowered[:3])
    fin = [m for m in bm.state.modules if m.info.get("to_end")]
    assert fin
    lay = bm.full_layout()
    at = {t: e for e in lay.entities for t in e.tiles()}
    for m in fin:
        assert m.info.get("meter"), warns
        ds = [e for e in m.entities if e.meter is not None]
        assert len(ds) == 1 and ds[0].name == DECIDER
        cfg = ds[0].meter
        assert cfg is not None and cfg.item == item and cfg.s == S and cfg.cap == CAP_ITEMS * S
        assert meter_rate(cfg.inc) == pytest.approx(float(m.info["meter_rate"]), abs=60 / S)   # type: ignore[arg-type]
    assert sum(float(m.info["meter_rate"]) for m in fin) == pytest.approx(rate, rel=1e-6)   # type: ignore[arg-type]
    for m in fin:
        ds = [e for e in m.entities if e.meter is not None]
        cfg = ds[0].meter
        assert cfg is not None
        names = [e.name for e in m.entities if e.role == "meter"]
        assert names.count(DECIDER) == names.count(ARITH) == names.count(CONST) == 1
        for e in m.entities:
            if e.role == "meter":   # 模块外框里，或西侧空隙靠模块的几列（最西一列留给穿越口）
                gx0 = m.x - bm.state.slot_gap + 1
                assert gx0 <= e.x and e.x + e.w <= m.x + m.width and m.y <= e.y and e.y + e.h <= m.y + m.height
        bt = (int(cfg.belt[0]), int(cfg.belt[1]))
        assert at[bt].name in D.belts
        assert at[(int(cfg.const[0]), int(cfg.const[1]))].name == CONST
        assert at[(int(cfg.mul[0]), int(cfg.mul[1]))].name == ARITH
        dc = ds[0].center()
        assert _d(cfg.belt, dc) <= WIRE and _d(dc, cfg.mul) <= WIRE and _d(cfg.const, cfg.mul) <= WIRE
        mt = ds[0].to_spec()["mt"]
        assert mt["i"] == item and mt["inc"] == cfg.inc and mt["b"] == list(cfg.belt)   # type: ignore[index]
    for m in bm.state.modules:
        if not m.info.get("to_end") and not m.info.get("meter_rate"):
            assert not any(e.role == "meter" for e in m.entities)


def test_meter_off() -> None:
    bm, _ = _bus(_plan_sa("refined-concrete", 1.0), meter=False)
    assert bm.validate().ok
    assert not any(e.role == "meter" for m in bm.state.modules for e in m.entities)
    assert not any(m.info.get("meter") for m in bm.state.modules)


def test_place_meter_adds_pole() -> None:
    """现有电线杆够不着组合器时在空格上补一根，补的杆要能接上现有电线杆；没有可接的电线杆就摆不下。"""
    far = make(D, "small-electric-pole", 7, 1, N)
    ents = place_meter(D, set(), [far], (0, -1), "iron-plate", 1.0, (0, 0, 5, 4), "small-electric-pole")
    assert ents is not None and len(ents) == 4
    pole = ents[3]
    assert pole.name == "small-electric-pole" and _d(pole.center(), far.center()) <= 7.5
    assert place_meter(D, set(), [], (0, -1), "iron-plate", 1.0, (0, 0, 5, 4), "small-electric-pole") is None
    full = {(x, y) for x in range(5) for y in range(4)} - {(0, 0)}
    assert place_meter(D, full, [far], (0, -1), "iron-plate", 1.0, (0, 0, 5, 4), "small-electric-pole") is None


def test_meter_moves_with_entity() -> None:
    cfg = MeterCfg(item="iron-plate", inc=1, s=S, cap=S, belt=(0.5, 0.5), const=(2.5, 0.5), mul=(1.5, 1.0))
    e = Entity(name=DECIDER, x=0, y=0, h=2, meter=cfg).moved(10, 20)
    assert e.meter is not None and e.meter.belt == (10.5, 20.5) and e.meter.mul == (11.5, 21.0)


def test_capacity_and_threshold() -> None:
    from server.planning import METER_SLACK, lay_capacity, meter_for, module_layout
    lay = module_layout("fluidmod", {"recipe": "processing-unit", "machine": "assembling-machine-3", "machines": 1,
                                     "rate": 0.006, "long_in": 1, "belt": "express-transport-belt",
                                     "inserter": "fast-inserter", "long_inserter": "long-handed-inserter",
                                     "pole": "small-electric-pole", "inserter_stack": 1}, D)
    cap = lay_capacity(lay, "processing-unit", D)
    assert cap == pytest.approx(D.machines["assembling-machine-3"].speed / D.recipes["processing-unit"].time)
    assert meter_for(cap, 0.006) == pytest.approx(0.006 * METER_SLACK)
    assert meter_for(1.2, 1.0) is None and meter_for(1.3, 1.0) == pytest.approx(1.1) and meter_for(1.0, 0.0) is None


def _mid_steps(p):  # type: ignore[no-untyped-def]
    return [s for s in p.steps if s.params.get("_meter_rate") and not s.params.get("_to_end")]


def test_mid_product_meter() -> None:
    """低产率计划：从总线取料、整台机器产能远超记账供给的中间产物产线（含专用车道的）也带限速器，放行记账供给 × 1.1，
    汇入口和车道账面供给按限速后的产率记；产能没超过 1.25 倍的不装。总线校验要过。"""
    from server.planning import METER_RATIO, BUS_KINDS, lay_capacity, module_layout
    p = _plan_sa("processing-unit", 0.01)
    mids = _mid_steps(p)
    assert mids
    for s in p.steps:
        if s.kind not in BUS_KINDS or not s.inputs or not s.item or s.params.get("_to_end"):
            assert not s.params.get("_meter_rate") or s.params.get("_to_end")
            continue
        cap = lay_capacity(module_layout(s.kind, s.params, D), s.item, D)
        if s.params.get("_meter_rate"):
            assert cap > float(s.params["_meter_rate"]) / 1.1 * METER_RATIO - 1e-9
    bm, warns = _bus(p)
    rep = bm.validate()
    assert rep.ok, (rep.collisions[:3], rep.power.unpowered[:3])
    by_id = {m.id: m for m in bm.state.modules}
    for s in mids:
        m = by_id[s.module_id]
        assert m.info.get("meter"), warns
        mr = float(m.info["meter"]["rate"])   # type: ignore[index]
        assert mr == pytest.approx(float(s.params["_meter_rate"]), abs=60 / S)
        fr = [f for f in bm.state.feeds if f.module == m.id]
        assert fr and all(f.rate <= mr + 1e-9 for f in fr)
    # 车道账面：每条车道的供给 = 汇入口登记产率之和（限速后的）
    for ln in bm.state.lanes:
        fs = [f.rate for f in bm.state.feeds if f.lane == ln.index]
        if fs and not ln.from_west:
            assert ln.supply == pytest.approx(sum(fs), abs=1e-6)


def test_mid_meter_off() -> None:
    from server.planning import Planner, PlanContext
    from tests.test_space_age import _tech
    p = Planner(PlanContext(data=D, tech=_tech(True), mine=False, belt="express-transport-belt",
                            meter_mid=False)).plan("processing-unit", 0.01, plan_id="p1")
    assert not _mid_steps(p)


def test_folded_steel_gets_meter_via_east_slot_gap() -> None:
    """折行炼钢输出口贴在最东列，东侧槽位空隙兜底能成功摆下限速器并自动扩宽 rec.width，不与后续模块冲突。"""
    from server.geometry.templates.direct_insertion import SteelSpec, build_steel
    from server.geometry.templates.smelting import SmeltingSpec, build_smelting

    for pairs, furn, belt in [(24, "steel-furnace", "fast-transport-belt"), (28, "electric-furnace", "express-transport-belt")]:
        lay = build_steel(SteelSpec(pairs=pairs, furnace=furn, belt=belt, inserter="fast-inserter"), D)
        lay.info["to_end"] = True
        lay.info["meter_rate"] = float(lay.info["rate"]) * 0.75
        bm = BusManager.create(0, 0, [], belt=belt, pole="medium-electric-pole", data=D)
        bm.state.meter_out = True
        res = bm.add_module(lay, "steel-folded", "steel_di")
        assert res.report.ok and res.module.info.get("meter"), res.warnings
        # 限速器实体全部在扩展后的模块宽度内，后续追加模块仍保持完整 slot_gap 且零碰撞
        for e in res.module.entities:
            if e.role == "meter":
                assert e.x + e.w <= res.module.x + res.module.width
        res2 = bm.add_module(build_smelting(SmeltingSpec(product="iron-plate", furnaces=8, belt=belt), D), "next-smelt")
        assert res2.report.ok and res2.module.x - (res.module.x + res.module.width) >= bm.state.slot_gap


def test_multi_output_scrap_recycler_meter_quota_and_lane_audit() -> None:
    """多输出回收枢纽：跳过单一定额与标量 meter_rate 误掐；支持按物品 dict 限速；lane_audit 跳过带销毁回路的枢纽。"""
    from server.rules.gamedata import GameData
    from server.perception.lane_audit import feed_boxes, lane_real
    from server.geometry.templates.sa_recycler import SCRAP_OUTPUTS, ScrapSortSpec, build_scrap_recycler

    sa = GameData.load_space_age()
    hub = build_scrap_recycler(ScrapSortSpec(recyclers=8, outputs=list(SCRAP_OUTPUTS[:4]), void_recyclers=2), sa)
    hub.info["quota"] = 100
    hub.info["meter_rate"] = 0.5
    bm = BusManager.create(0, 0, ["scrap"], supply={"scrap": 20.0}, belt="fast-transport-belt",
                           pole="medium-electric-pole", data=sa)
    bm.state.meter_out = True
    res = bm.add_module(hub, "hub-1", "sa_scrap_recycler")
    assert res.report.ok
    assert "quota" not in res.module.info
    assert all(not ln.quota for ln in bm.state.lanes)
    assert "meter" not in res.module.info
    # lane_audit：带 void_recyclers 的枢纽不采样且明确按账面余量计
    assert "hub-1" not in feed_boxes(bm.state)
    lr = lane_real(bm.state, {})
    for idx, r in lr.items():
        if idx > 0:
            assert r.spare is None and "销毁回路" in r.why

    # 显式传入按物品字典 meter_rates 时，多出口各自限速并记录在 info["meters"] 中不被覆盖
    hub2 = build_scrap_recycler(ScrapSortSpec(recyclers=4, outputs=["holmium-ore", "ice"], void_recyclers=2), sa)
    hub2.info["meter_rates"] = {"holmium-ore": 0.05, "ice": 0.25}
    bm2 = BusManager.create(0, 0, ["scrap"], supply={"scrap": 10.0}, belt="fast-transport-belt",
                            pole="medium-electric-pole", data=sa)
    bm2.state.meter_out = True
    res2 = bm2.add_module(hub2, "hub-2", "sa_scrap_recycler")
    assert res2.report.ok
    assert set((res2.module.info.get("meters") or {}).keys()) == {"out_holmium-ore", "out_ice"}
