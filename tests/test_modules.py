"""插件：效果和实机探测一致、求解器/组装机阵列按插件配台数、补装插件按状态挑组合、指令只发给 Mod 补装。"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from server.geometry.module_fit import candidates, compatible, decide, flow_limits, group_targets
from server.planning import PlanContext, make_plan
from server.geometry.solver import SolveRequest, solve
from server.rules.tech import TechState
from server.geometry.templates.assembler_array import build_chain, plan_chain
from tests.test_commander import D
from tests.test_upgrade import UpGame, make

P3, S3, E3 = "productivity-module-3", "speed-module-3", "efficiency-module-3"


# ---- 效果：数值来自 2.1.24 实机探测（tools/probes/probe_modules.lua）----

@pytest.mark.parametrize("machine,recipe,mods,speed,prod,cons", [
    ("assembling-machine-3", "iron-gear-wheel", [P3] * 4, -0.6, 0.4, 3.2),       # 实测 crafting_speed 0.5 = 1.25×0.4
    ("chemical-plant", "plastic-bar", [S3] * 3, 1.5, 0.0, 2.1),
    ("oil-refinery", "basic-oil-processing", [E3] * 3, 0.0, 0.0, -0.8),          # -150% 截到 -80%
    ("electric-mining-drill", None, ["productivity-module", "speed-module", "efficiency-module"], 0.15, 0.04, 0.6),
    ("pumpjack", None, ["speed-module-2"] * 2, 0.6, 0.0, 1.2),
    ("assembling-machine-3", "iron-gear-wheel", [E3] * 4, 0.0, 0.0, -0.8),
])
def test_effect_matches_game(machine: str, recipe: str | None, mods: list[str], speed: float, prod: float,
                             cons: float) -> None:
    e = D.effect(mods, machine, recipe)
    assert e.speed == pytest.approx(speed) and e.productivity == pytest.approx(prod)
    assert e.consumption == pytest.approx(cons)


def test_module_permissions() -> None:
    assert D.machines["assembling-machine-3"].module_slots == 4 and D.machines["pumpjack"].module_slots == 2
    assert D.machines["steel-furnace"].module_slots == 0
    assert not D.recipes["productivity-module"].prod_ok and not D.recipes["rail"].prod_ok
    assert D.recipes["iron-gear-wheel"].prod_ok and D.recipes["plastic-bar"].prod_ok
    assert not D.module_fits(P3, "assembling-machine-3", "rail")
    assert D.module_fits(S3, "assembling-machine-3", "rail")
    assert not D.module_fits(S3, "steel-furnace", "iron-plate")
    with pytest.raises(ValueError):
        D.effect([P3], "assembling-machine-3", "productivity-module")
    # prod 策略：配方不许产能时改装速度
    assert D.pick_modules("assembling-machine-3", "rail", "prod", [P3, S3]) == [S3] * 4
    assert D.pick_modules("assembling-machine-3", "iron-gear-wheel", "prod", [P3, S3, "productivity-module"]) == [P3] * 4
    assert D.pick_modules("assembling-machine-3", "iron-gear-wheel", "none", [P3]) == []


# ---- 求解器 ----

def test_solver_without_modules_unchanged() -> None:
    req = SolveRequest(product="electronic-circuit", rate=2, assembler="assembling-machine-3",
                       inputs=["iron-plate", "copper-plate"])
    a, b = solve(req, D), solve(req.model_copy(update={"module_items": [P3, S3]}), D)
    assert a.model_dump() == b.model_dump()                 # 策略 none：给了可用插件也不装
    assert all(not s.modules and s.speed_mult == 1.0 and s.prod == 0.0 for s in a.steps)


def test_solver_prod_modules() -> None:
    base = SolveRequest(product="electronic-circuit", rate=2, assembler="assembling-machine-3",
                        inputs=["iron-plate", "copper-plate"])
    a = solve(base, D)
    b = solve(base.model_copy(update={"modules": "prod", "module_items": [P3, S3]}), D)
    assert b.raw_inputs["iron-plate"] == pytest.approx(a.raw_inputs["iron-plate"] / 1.4)
    # 铜线也装了产能：铜板 = 铜线需求 / 1.4 / 1.4（每个铜线配方产 2 根）
    assert b.raw_inputs["copper-plate"] == pytest.approx(a.raw_inputs["copper-plate"] / 1.4 / 1.4)
    s = b.step("electronic-circuit")
    assert s.modules == [P3] * 4 and s.speed_mult == pytest.approx(0.4)
    assert s.outputs["electronic-circuit"] == pytest.approx(2.0)
    assert s.machines_exact == pytest.approx(s.crafts_per_s * D.recipes["electronic-circuit"].time / (1.25 * 0.4))
    assert s.power_kw == pytest.approx(375 * 4.2 * s.machines)
    sp = solve(base.model_copy(update={"modules": "speed", "module_items": [S3]}), D)
    assert sp.step("electronic-circuit").machines_exact == pytest.approx(
        a.step("electronic-circuit").machines_exact / 3.0)


def test_solver_module_override_checked() -> None:
    req = SolveRequest(product="rail", rate=1, assembler="assembling-machine-3",
                       inputs=["iron-stick", "steel-plate", "stone"], module_overrides={"rail": [P3]})
    with pytest.raises(ValueError):
        solve(req, D)


# ---- 组装机阵列 ----

def test_chain_places_modules_and_derates() -> None:
    bus = ["steel-plate", "iron-gear-wheel", "pipe"]
    spec0, _ = plan_chain("engine-unit", 0.5, bus, "assembling-machine-3", "fast-transport-belt", "fast-inserter", data=D)
    spec, res = plan_chain("engine-unit", 0.5, bus, "assembling-machine-3", "fast-transport-belt", "fast-inserter",
                           data=D, modules="speed", module_items=[S3])
    assert spec.modules == {"engine-unit": [S3] * 4}
    n0 = sum(st.n_west + st.n_east for st in spec0.stages)
    n1 = sum(st.n_west + st.n_east for st in spec.stages)
    assert n1 < n0
    lay = build_chain(spec, D)
    asm = [e for e in lay.entities if e.name == "assembling-machine-3"]
    assert asm and all(e.modules == [S3] * 4 for e in asm)
    assert all(e.to_spec()["mo"] == [S3] * 4 for e in asm)
    assert not any("mo" in e.to_spec() for e in lay.entities if e.name != "assembling-machine-3")
    # 每台出料要的速度含插件：机械臂跟不上时 _derate 会多加机器，台数不会少于求解器的
    for st in spec.stages:
        for rn in st.recipes():
            have = st.n_west + st.n_east if len(st.recipes()) == 1 else (st.n_west if rn == st.west else st.n_east)
            assert have >= res.step(rn).machines


def test_planner_modules_policy() -> None:
    tech = TechState.everything()
    p0 = make_plan(PlanContext(data=D, tech=tech, mine=False), "electronic-circuit", 2, "p1")
    p1 = make_plan(PlanContext(data=D, tech=tech, mine=False, modules="none"), "electronic-circuit", 2, "p1")
    assert p0.model_dump() == p1.model_dump()
    pg = make_plan(PlanContext(data=D, tech=tech, mine=False, modules="prod"), "engine-unit", 0.5, "p1")
    mod = [s for s in pg.steps if s.kind == "module"]
    assert mod and any(P3 in s.bom for s in mod)
    assert pg.bom.get(P3, 0) > 0
    assert any("插件" in w for w in pg.warnings)


# ---- 补装插件：按状态挑组合 ----

def _group(machine: str, recipe: str | None, n: int, share: dict[str, int], cur: list[str] | None = None,
           key: str | None = None) -> dict[str, Any]:
    slots = D.machines[machine].module_slots
    mo = (cur or []) + [""] * (slots - len(cur or []))
    ents = [{"n": machine, "x": i * 4 + 0.5, "y": 0.5, "t": "assembling-machine", "k": key or recipe, "r": recipe,
             "mo": mo, "s": "working", "w": 375000.0} for i in range(n)]
    samples = []
    for st, k in share.items():
        for _ in range(k):
            samples.append([{**e, "s": st} for e in ents])
    return next(iter(group_targets(samples).values()))


def test_decide_working_gets_speed() -> None:
    g = _group("assembling-machine-3", "iron-gear-wheel", 3, {"working": 6})
    d = decide(g, D, "auto", [P3, S3])
    assert d["want"] == [S3] * 4 and d["rel"] == pytest.approx(2.0) and d["delta_w"] > 0


def test_decide_starved_gets_prod() -> None:
    g = _group("assembling-machine-3", "advanced-circuit", 2, {"working": 1, "starved": 5})
    d = decide(g, D, "auto", [P3, S3])
    assert d["want"] and d["want"].count(P3) >= 1 and d["rel"] > 0
    # 只缺一点料（几乎满负荷）：4 个产能 3 会把机器拖到 40%，模型挑能维持产量的组合
    g2 = _group("assembling-machine-3", "advanced-circuit", 2, {"working": 4, "starved": 2})
    d2 = decide(g2, D, "auto", [P3, S3])
    assert d2["want"] and d2["rel"] >= 0


def test_decide_prod_policy_refuses_output_drop() -> None:
    g = _group("assembling-machine-3", "iron-gear-wheel", 3, {"working": 6})
    d = decide(g, D, "prod", [P3])
    assert d["want"] == [] and "降产" in d["why"]


def test_decide_respects_existing_modules() -> None:
    assert compatible(["speed-module", ""], [S3, S3], D)
    assert not compatible([P3], [S3, S3], D)
    assert not compatible([S3], ["speed-module", "speed-module"], D)
    g = _group("assembling-machine-3", "iron-gear-wheel", 2, {"working": 6}, cur=[S3] * 4)
    assert decide(g, D, "auto", [P3, S3])["want"] == []
    assert candidates(D, "steel-furnace", "iron-plate", "auto", [S3]) == []


def test_decide_pumpjack_speed() -> None:
    g = _group("pumpjack", None, 1, {"working": 6}, key="mine:crude-oil")
    d = decide(g, D, "auto", ["productivity-module", "speed-module-2"])
    assert d["want"] == ["speed-module-2"] * 2 and d["rel"] == pytest.approx(0.6)


def test_decide_auto_skips_no_gain() -> None:
    # 一直堵着的组：装产能插件产量不变（下游吃不下），auto 不装；明确要 prod 时照装
    g = _group("assembling-machine-3", "copper-cable", 4, {"blocked": 5, "working": 1})
    d = decide(g, D, "auto", [P3, S3])
    assert d["want"] == [] and "不增产" in d["why"]
    assert decide(g, D, "prod", [P3, S3])["want"] == [P3] * 4


def _groups(*gs: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {f"{g['key']}|{g['machine']}": g for g in gs}


def test_flow_limits_buffer_drain() -> None:
    # 实机案例：蓝瓶 2 台 3 型组装机一直在干活（0.208 瓶/s，要 0.3125 红路板/s），红路板只产 0.217/s → 在吃库存
    chem = _group("assembling-machine-3", "chemical-science-pack", 2, {"working": 8})
    adv = _group("assembling-machine-3", "advanced-circuit", 2, {"working": 3, "starved": 5})
    gs = _groups(chem, adv)
    flow_limits(gs, D, {"advanced-circuit": 0.217, "engine-unit": 0.2, "sulfur": 0.3, "copper-cable": 3.0},
                {"advanced-circuit": 0.3125, "engine-unit": 0.206, "sulfur": 0.103, "copper-cable": 3.0})
    assert chem["short"] == ["advanced-circuit"] and chem["supply"] == pytest.approx(0.217 / 0.3125, rel=1e-3)
    assert "short" not in adv
    d = decide(chem, D, "auto", [P3, S3])
    assert P3 in d["want"] and "吃库存" in d["state"]
    # 不看产量时会误判成满负荷、装 4 个速度插件
    plain = _group("assembling-machine-3", "chemical-science-pack", 2, {"working": 8})
    assert decide(plain, D, "auto", [P3, S3])["want"] == [S3] * 4


def test_flow_limits_no_pull() -> None:
    # 齿轮一直在干活，但唯一的下游（发动机）堵着、不缺料：多产的齿轮没人要
    gear = _group("assembling-machine-3", "iron-gear-wheel", 2, {"working": 6})
    eng = _group("assembling-machine-3", "engine-unit", 2, {"blocked": 3, "working": 3})
    gs = _groups(gear, eng)
    flow_limits(gs, D, {})
    assert gear.get("no_pull") and not eng.get("no_pull")
    assert decide(gear, D, "auto", [P3, S3])["want"] == []
    # 下游缺料时照常装速度插件
    eng2 = _group("assembling-machine-3", "engine-unit", 2, {"starved": 3, "working": 3})
    gear2 = _group("assembling-machine-3", "iron-gear-wheel", 2, {"working": 6})
    flow_limits(_groups(gear2, eng2), D, {})
    assert not gear2.get("no_pull") and decide(gear2, D, "auto", [P3, S3])["want"] == [S3] * 4


# ---- 指令 ----

class ModGame(UpGame):
    def __init__(self) -> None:
        super().__init__()
        self.targets: list[dict[str, Any]] = []
        self.fills: list[dict[str, Any]] = []

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "production":
            return {}
        if cmd == "module_targets":
            self.calls.append((cmd, args))
            return {"targets": self.targets}
        if cmd == "build" and any(e.get("fill") for e in args["entities"]):
            self.calls.append((cmd, args))
            assert args.get("atomic") is False and all(e.get("fill") for e in args["entities"])
            self.fills += args["entities"]
            self.jobs += 1
            need = Counter(m for e in args["entities"] for m in e["mo"])
            return {"accepted": True, "job": self.jobs, "conflicts": {}, "need": dict(need)}
        return super().call(cmd, args)


def test_plan_and_fill_modules(tmp_path: Path) -> None:
    c, _ = make(tmp_path)
    g = ModGame()
    c.bridge = g
    c.tech = TechState.everything()
    c.init_main_bus(0, 0, [])
    asm = lambda x, r, s: {"n": "assembling-machine-3", "x": x, "y": 10.5, "t": "assembling-machine", "k": r,  # noqa: E731
                           "r": r, "mo": ["", "", "", ""], "s": s, "w": 375000.0}
    g.targets = [asm(1.5, "iron-gear-wheel", "working"), asm(4.5, "iron-gear-wheel", "working"),
                 asm(7.5, "advanced-circuit", "starved"), asm(10.5, "advanced-circuit", "working"),
                 {"n": "pumpjack", "x": 30.5, "y": 30.5, "t": "mining-drill", "k": "mine:crude-oil", "r": None,
                  "mo": ["", ""], "s": "working", "w": 90000.0}]
    out = c.plan_modules(samples=2, interval_s=0)
    gr = out["groups"]
    assert gr["iron-gear-wheel|assembling-machine-3"]["want"] == f"4×{S3}"
    assert P3 in gr["advanced-circuit|assembling-machine-3"]["want"]
    assert gr["mine:crude-oil|pumpjack"]["want"] == f"2×{S3}"
    assert out["delta_mw"] > 0 and out["bom"][S3] >= 10
    run = c.execute_plan(out["id"])
    assert not run["left"], run
    assert len(g.fills) == 5
    assert {(e["x"], e["y"]) for e in g.fills} == {(t["x"], t["y"]) for t in g.targets}


def test_plan_modules_needs_unlocked(tmp_path: Path) -> None:
    c, _ = make(tmp_path)
    c.bridge = ModGame()
    c.init_main_bus(0, 0, [])
    out = c.plan_modules(samples=1, interval_s=0)
    assert out.get("nothing") and "插件" in out["reason"]
