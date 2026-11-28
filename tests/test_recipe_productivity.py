"""配方产能研究加成（prod_bonus）与催化剂产出（ignored_by_productivity / catalyst_out）完整验证。"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.rules.gamedata import GameData, overlay_live
from server.geometry.module_fit import decide
from server.geometry.solver import SolveRequest, solve
from tools.check_lua_api import FORBIDDEN, strip_lua

VANILLA = GameData.load_vanilla()
SA = GameData.load_space_age()
P3, S3 = "productivity-module-3", "speed-module-3"


def _with_prod_bonus(base: GameData, bonuses: dict[str, float],
                     max_prods: dict[str, float] | None = None) -> GameData:
    d = base.model_copy(deep=True)
    for rname, pb in bonuses.items():
        d.recipes[rname].prod_bonus = pb
    for rname, mp in (max_prods or {}).items():
        d.recipes[rname].max_productivity = mp
    return d


def test_overlay_live_parses_prod_bonus_and_defaults_zero() -> None:
    """overlay_live 从导出字段 pb 写入 Recipe.prod_bonus，缺省时为 0.0 保持 100% 向后兼容。"""
    assert all(r.prod_bonus == 0.0 for r in VANILLA.recipes.values())
    assert all(r.prod_bonus == 0.0 for r in SA.recipes.values())
    over = overlay_live(VANILLA, recipes={
        "steel-plate": {
            "t": 16.0, "i": [["item", "iron-plate", 5]], "p": [["item", "steel-plate", 1]],
            "c": ["smelting"], "e": True, "pb": 0.4, "max_prod": 3.0,
        },
        "iron-plate": {
            "t": 3.2, "i": [["item", "iron-ore", 1]], "p": [["item", "iron-plate", 1]],
            "c": ["smelting"], "e": True,
        },
    })
    assert over.recipes["steel-plate"].prod_bonus == pytest.approx(0.4)
    assert over.recipes["steel-plate"].max_productivity == pytest.approx(3.0)
    assert over.recipes["iron-plate"].prod_bonus == 0.0


def test_effect_includes_prod_bonus_for_zero_slot_prod_disallowed_and_clamps() -> None:
    """prod_bonus 对 0 槽机器、prod_ok=False 配方同样生效，与机器内置产能和插件累加后按 max_productivity 封顶。"""
    d = _with_prod_bonus(
        SA,
        {"steel-plate": 0.4, "rail": 0.3, "casting-steel": 0.5, "electronic-circuit": 2.8},
        max_prods={"electronic-circuit": 3.0, "casting-steel": 1.2},
    )
    # 1) 0 槽机器（steel-furnace）照样吃配方产能科技加成
    ef_sf = d.effect([], "steel-furnace", "steel-plate")
    assert ef_sf.productivity == pytest.approx(0.4)
    assert ef_sf.out_mult == pytest.approx(1.4)

    # 2) prod_ok=False 配方（rail）仍吃研究产能，但依然禁止插产能插件
    assert not d.recipes["rail"].prod_ok
    ef_rail = d.effect([], "assembling-machine-3", "rail")
    assert ef_rail.productivity == pytest.approx(0.3)
    with pytest.raises(ValueError):
        d.effect([P3], "assembling-machine-3", "rail")

    # 3) Foundry 内置 +0.5 + 科技 +0.5 + 4×prod-3 (+0.4) = 1.4 → 封顶 max_productivity=1.2
    ef_f = d.effect([P3] * 4, "foundry", "casting-steel")
    assert ef_f.productivity == pytest.approx(1.2)

    # 4) 组装机 4×prod-3 (+0.4) + 科技 2.8 = 3.2 → 封顶 3.0
    ef_ec = d.effect([P3] * 4, "assembling-machine-3", "electronic-circuit")
    assert ef_ec.productivity == pytest.approx(3.0)


def test_solver_applies_recipe_prod_bonus_and_zero_regression() -> None:
    """solve() 自动吃进 prod_bonus，按 1/(1+prod_bonus) 等比缩减原料与机器数，且 prod_bonus=0 时与原结果一致。"""
    req = SolveRequest(
        product="steel-plate", rate=5.0, furnace="steel-furnace", inputs=["iron-plate"],
    )
    base_res = solve(req, VANILLA)
    d50 = _with_prod_bonus(VANILLA, {"steel-plate": 0.5})
    res50 = solve(req, d50)

    s0, s1 = base_res.step("steel-plate"), res50.step("steel-plate")
    assert s0.prod == 0.0 and s1.prod == pytest.approx(0.5)
    assert s1.crafts_per_s == pytest.approx(s0.crafts_per_s / 1.5)
    assert s1.machines_exact == pytest.approx(s0.machines_exact / 1.5)
    assert res50.raw_inputs["iron-plate"] == pytest.approx(base_res.raw_inputs["iron-plate"] / 1.5)
    assert s1.outputs["steel-plate"] == pytest.approx(5.0)


def test_catalyst_gross_net_and_solver_mass_balance() -> None:
    """催化剂配方（kovarex / coal-liquefaction / cryogenic-science-pack）下，产能只放大非催化产出部分，
    Step.outputs 与原料满足精确质量守恒。"""
    # 1) kovarex-enrichment-process: 40 U-235 + 5 U-238 -> 41 U-235 (cat 40) + 2 U-238 (cat 2)
    kov = SA.recipes["kovarex-enrichment-process"]
    assert kov.catalyst_out == {"uranium-235": 40.0, "uranium-238": 2.0}
    assert kov.gross(0.2)["uranium-235"] == pytest.approx(41.2)
    assert kov.gross(0.2)["uranium-238"] == pytest.approx(2.0)
    assert kov.net(0.2)["uranium-235"] == pytest.approx(1.2)
    assert kov.net(0.2)["uranium-238"] == pytest.approx(-3.0)

    # 求解 1.2 U-235/s（装 2×prod-3 得 +20% 产能）：恰好 1.0 craft/s，产出 41.2 U-235、2.0 U-238
    k_res = solve(SolveRequest(
        product="uranium-235", rate=1.2, inputs=["uranium-238"],
        recipe_overrides={"uranium-235": "kovarex-enrichment-process"},
        modules="prod", module_items=[P3, S3],
    ), SA)
    ks = k_res.step("kovarex-enrichment-process")
    assert ks.prod == pytest.approx(0.2)
    assert ks.crafts_per_s == pytest.approx(1.0)
    assert ks.inputs["uranium-235"] == pytest.approx(40.0)
    assert ks.outputs["uranium-235"] == pytest.approx(41.2)
    assert ks.outputs["uranium-238"] == pytest.approx(2.0)
    assert ks.outputs["uranium-235"] - ks.inputs["uranium-235"] == pytest.approx(1.2)
    assert k_res.raw_inputs["uranium-238"] == pytest.approx(3.0)

    # 2) coal-liquefaction: 10 coal + 25 heavy-oil + 50 steam -> 90 heavy-oil (cat 25) + 20 light + 10 gas
    d_cl = _with_prod_bonus(SA, {"coal-liquefaction": 0.5})
    cl = d_cl.recipes["coal-liquefaction"]
    assert cl.gross(0.5)["heavy-oil"] == pytest.approx(25.0 + 65.0 * 1.5)
    assert cl.net(0.5)["heavy-oil"] == pytest.approx(65.0 * 1.5)
    cl_res = solve(SolveRequest(
        product="heavy-oil", rate=97.5, inputs=["coal", "steam"],
        recipe_overrides={"heavy-oil": "coal-liquefaction"},
    ), d_cl)
    cls = cl_res.step("coal-liquefaction")
    assert cls.crafts_per_s == pytest.approx(1.0)
    assert cls.outputs["heavy-oil"] == pytest.approx(122.5)
    assert cls.outputs["heavy-oil"] - cls.inputs["heavy-oil"] == pytest.approx(97.5)
    assert cls.outputs["light-oil"] == pytest.approx(30.0)

    # 3) cryogenic-science-pack: 副产冷却剂 fluoroketone-hot (cat=3) 不吃产能加成
    cryo_res = solve(SolveRequest(
        product="cryogenic-science-pack", rate=1.8, surface="aquilo",
        inputs=["ice", "lithium-plate", "fluoroketone-cold"],
        modules="prod", module_items=[P3, S3],
    ), SA)
    cs = cryo_res.step("cryogenic-science-pack")
    assert cs.prod == pytest.approx(0.8)  # cryogenic-plant 8×prod-3 = +80%
    assert cs.crafts_per_s == pytest.approx(1.0)
    assert cs.outputs["cryogenic-science-pack"] == pytest.approx(1.8)
    assert cs.outputs["fluoroketone-hot"] == pytest.approx(3.0)


def test_module_fit_accounts_for_prod_bonus_and_catalyst() -> None:
    """module_fit.decide() 正确折算配方研究产能 prod_bonus、max_productivity 上限以及 catalyst_out 催化占比。"""
    avail = [P3, S3]

    # 1) 已有研究产能 +100% 时，4×prod-3 仅把产物倍数从 2.0 提到 2.4（out_x = 1.2，而非 1.4）
    d_pb = _with_prod_bonus(VANILLA, {"electronic-circuit": 1.0})
    g_ec = {
        "key": "electronic-circuit", "machine": "assembling-machine-3", "recipe": "electronic-circuit",
        "type": "assembling-machine", "n": 2, "w": 375_000.0, "current": [],
        "share": {"working": 0.2, "starved": 0.8},
    }
    dec_pb = decide(g_ec, d_pb, "auto", avail)
    assert dec_pb["want"] == [P3] * 4
    assert dec_pb["out_x"] == pytest.approx(2.4 / 2.0, abs=0.002)

    # 2) 已达 max_productivity=3.0 上限时，产能插件零增产（auto 不再浪费产能插件）
    d_cap = _with_prod_bonus(VANILLA, {"electronic-circuit": 3.0}, max_prods={"electronic-circuit": 3.0})
    dec_cap = decide(g_ec, d_cap, "auto", avail)
    assert dec_cap["want"] == []

    # 3) kovarex-enrichment-process（40/41 是催化剂）：2×prod-3 总产物仅增 0.2/41 ≈ +0.49% < MIN_GAIN(2%)
    g_kov = {
        "key": "kovarex-enrichment-process", "machine": "centrifuge", "recipe": "kovarex-enrichment-process",
        "type": "assembling-machine", "n": 2, "w": 350_000.0, "current": [],
        "share": {"working": 0.2, "starved": 0.8},
    }
    dec_kov_auto = decide(g_kov, SA, "auto", avail)
    assert dec_kov_auto["want"] == [] and "不增产" in dec_kov_auto["why"]
    dec_kov_prod = decide(g_kov, SA, "prod", avail)
    assert dec_kov_prod["want"] == [P3, P3]
    assert dec_kov_prod["out_x"] == pytest.approx(41.2 / 41.0, abs=0.002)

    # 4) coal-liquefaction（25/90 催化，65/90 非催化）：3×prod-3 有效 out_x = (25 + 65*1.3)/90 ≈ 1.217
    g_cl = {
        "key": "coal-liquefaction", "machine": "oil-refinery", "recipe": "coal-liquefaction",
        "type": "assembling-machine", "n": 2, "w": 420_000.0, "current": [],
        "share": {"working": 0.2, "starved": 0.8},
    }
    dec_cl = decide(g_cl, SA, "auto", avail)
    assert dec_cl["want"] == [P3] * 3
    assert dec_cl["out_x"] == pytest.approx((25.0 + 65.0 * 1.3) / 90.0, abs=0.002)

    # 5) quantum-processor：主产物无催化（副产冷却剂催化），仍享满额产能收益（EM 厂内置 +50% + 5×prod-3 = 2.0/1.5）
    g_qp = {
        "key": "quantum-processor", "machine": "electromagnetic-plant", "recipe": "quantum-processor",
        "type": "assembling-machine", "n": 1, "w": 2_000_000.0, "current": [],
        "share": {"working": 0.2, "starved": 0.8},
    }
    dec_qp = decide(g_qp, SA, "auto", avail)
    assert dec_qp["want"] == [P3] * 5
    assert dec_qp["out_x"] == pytest.approx(2.0 / 1.5, abs=0.002)


def test_scanner_lua_exports_productivity_bonus_and_passes_api_rules() -> None:
    """scanner.lua 的 export_recipes 正确读取 productivity_bonus 并输出 pb，且符合 2.1 Lua API 禁则。"""
    src = (Path(__file__).resolve().parents[1] / "mod" / "factorio_ai_bridge" / "modules" / "scanner.lua").read_text(encoding="utf-8")
    assert 'util.try_get(fr, "productivity_bonus")' in src
    assert "pb = (type(pb) == \"number\" and pb ~= 0) and pb or nil" in src
    stripped = strip_lua(src)
    for rx, why in FORBIDDEN:
        assert not rx.search(stripped), f"scanner.lua 触发禁用规则: {why}"
