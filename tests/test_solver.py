"""求解器：配比与手算结果逐项核对（base 2.1.24 配方）。

手算依据：
- 机器每秒合成次数 = 制造速度 / 配方时间；石炉速度 1、钢炉 2；组装机 1/2/3 型 0.5/0.75/1.25。
- 铁板 3.2 秒 1 块（1 矿）；铜线 0.5 秒 2 根（1 铜）；绿板 0.5 秒（3 铜线 + 1 铁）；
  齿轮 0.5 秒（2 铁）；红瓶 5 秒（1 铜 + 1 齿轮）；绿瓶 6 秒（1 机械臂 + 1 传送带）；
  机械臂 0.5 秒（1 绿板 + 1 齿轮 + 1 铁）；传送带 0.5 秒 2 条（1 齿轮 + 1 铁）。
- 石炉 90 kW，煤 4 MJ。
"""

from __future__ import annotations

import pytest

from server.rules.gamedata import bundled
from server.geometry.solver import SolveRequest, SolverError, calculate_production, solve

PLATES = ["iron-plate", "copper-plate"]


def approx(v: float) -> object:
    return pytest.approx(v, rel=1e-9, abs=1e-9)


def test_iron_smelting_15_per_s_stone_furnace() -> None:
    r = solve(SolveRequest(product="iron-plate", rate=15))
    s = r.step("iron-plate")
    assert s.machine == "stone-furnace"
    assert s.machines_exact == approx(15 / (1 / 3.2))          # 48
    assert s.machines == 48
    assert r.raw_inputs == {"iron-ore": approx(15)}
    assert s.fuel_per_s == approx(48 * 90e3 / 4e6)               # 1.08 煤/秒
    assert r.fuel["coal"] == approx(1.08)


def test_iron_smelting_steel_furnace_halves_count() -> None:
    r = solve(SolveRequest(product="iron-plate", rate=15, furnace="steel-furnace"))
    assert r.step("iron-plate").machines_exact == approx(24)


def test_green_circuit_15_per_s() -> None:
    r = calculate_production("electronic-circuit", 15, assembler=0.75, inputs=PLATES)
    gc, cable = r.step("electronic-circuit"), r.step("copper-cable")
    assert gc.crafts_per_s == approx(15)
    assert gc.machines_exact == approx(15 / (0.75 / 0.5))        # 10
    assert cable.crafts_per_s == approx(45 / 2)                  # 22.5 次/秒 = 45 根
    assert cable.machines_exact == approx(22.5 / 1.5)            # 15，正好 3:2
    assert (gc.machines, cable.machines) == (10, 15)
    assert r.raw_inputs == {"copper-plate": approx(22.5), "iron-plate": approx(15)}
    usage = {b.item: b for b in r.belts}
    assert usage["copper-plate"].utilization == approx(1.5)
    assert usage["copper-plate"].over and usage["copper-plate"].belts_needed == 2
    assert not usage["iron-plate"].over


def test_red_science_1_5_per_s_am1() -> None:
    r = calculate_production("automation-science-pack", 1.5, assembler="assembling-machine-1", inputs=PLATES)
    red, gear = r.step("automation-science-pack"), r.step("iron-gear-wheel")
    assert red.machines_exact == approx(1.5 / (0.5 / 5))         # 15
    assert gear.crafts_per_s == approx(1.5)
    assert gear.machines_exact == approx(1.5 / (0.5 / 0.5))      # 1.5 -> 2
    assert gear.machines == 2
    assert r.raw_inputs == {"iron-plate": approx(3), "copper-plate": approx(1.5)}


def test_green_science_1_5_per_s_am2() -> None:
    r = calculate_production("logistic-science-pack", 1.5, assembler=0.75, inputs=PLATES)
    per = lambda t: 0.75 / t  # noqa: E731
    assert r.step("logistic-science-pack").machines_exact == approx(1.5 / per(6))   # 12
    assert r.step("inserter").machines_exact == approx(1.5 / per(0.5))             # 1
    assert r.step("transport-belt").crafts_per_s == approx(0.75)
    assert r.step("transport-belt").machines_exact == approx(0.75 / per(0.5))      # 0.5
    assert r.step("iron-gear-wheel").crafts_per_s == approx(1.5 + 0.75)
    assert r.step("iron-gear-wheel").machines_exact == approx(2.25 / per(0.5))     # 1.5
    assert r.step("electronic-circuit").crafts_per_s == approx(1.5)
    assert r.step("copper-cable").crafts_per_s == approx(1.5 * 3 / 2)
    # 铁：齿轮 2.25×2 + 机械臂 1.5 + 传送带 0.75 + 绿板 1.5 = 8.25；铜：铜线 4.5 根 = 2.25 块
    assert r.raw_inputs == {"iron-plate": approx(8.25), "copper-plate": approx(2.25)}


def test_assembler_tiers_scale_machine_count() -> None:
    counts = {}
    for tier, speed in (("assembling-machine-1", 0.5), ("assembling-machine-2", 0.75), ("assembling-machine-3", 1.25)):
        r = calculate_production("iron-gear-wheel", 5, assembler=tier, inputs=PLATES)
        counts[tier] = r.step("iron-gear-wheel").machines_exact
        assert counts[tier] == approx(5 / (speed / 0.5))
    r = calculate_production("iron-gear-wheel", 5, assembler=1.25, inputs=PLATES)
    assert r.step("iron-gear-wheel").machine == "assembling-machine-3"


def test_belt_throughput_flags_bottleneck() -> None:
    r = calculate_production("iron-gear-wheel", 10, inputs=PLATES, belt=15)
    iron = next(b for b in r.belts if b.item == "iron-plate")
    assert iron.rate == approx(20) and iron.utilization == approx(20 / 15) and iron.over
    r = calculate_production("iron-gear-wheel", 10, inputs=PLATES, belt=30)
    iron = next(b for b in r.belts if b.item == "iron-plate")
    assert iron.utilization == approx(20 / 30) and not iron.over


def test_oil_byproducts_balanced_by_lp() -> None:
    r = solve(SolveRequest(product="plastic-bar", rate=10, assembler=0.75))
    assert "crude-oil" in r.raw_inputs
    # 线性规划用裂解把重油/轻油都转成石油气，不应留下大量副产
    assert sum(r.byproducts.values()) < 1.0


def test_multi_output_byproduct_reported() -> None:
    # 2.1.24 真实铀处理产出 0.007 U-235 + 0.993 U-238：不开科瓦雷克斯浓缩时，多余 U-238 作为副产物报告
    r = solve(SolveRequest(product="uranium-235", rate=0.1, assembler=0.75,
                           exclude_recipes=["kovarex-enrichment-process"]))
    assert r.byproducts.get("uranium-238", 0) > 10.0
    # 开科瓦雷克斯浓缩时，LP 自动把铀处理产出的 U-238 喂进浓缩、消除副产
    rk = solve(SolveRequest(product="uranium-235", rate=0.1, assembler=0.75))
    assert rk.byproducts.get("uranium-238", 0) < 1e-6


def test_unknown_product_raises() -> None:
    with pytest.raises(SolverError):
        solve(SolveRequest(product="no-such-item", rate=1))


def test_data_ratios_power_block() -> None:
    d = bundled()
    assert d.power.steam_per_boiler() == approx(60)
    assert d.power.offshore_pump.water_per_s / d.power.steam_per_boiler() == approx(20)
    assert d.power.steam_per_boiler() / d.power.steam_engine.steam_per_s == approx(2)
