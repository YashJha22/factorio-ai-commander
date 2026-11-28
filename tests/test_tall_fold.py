"""超长竖向产线自动折行（max_height = 64）验证测试：

覆盖四大高频超长模板在超限时自动横向折行成多列并排：
1. 绿板直插 build_green_circuit（裸机/产能插件、全带级、接主总线）
2. 钢板直插 build_steel（石炉/钢炉燃煤与电炉+插件塔）
3. 冶炼阵列 build_smelting（石炉/钢炉/电炉+插件塔，并验证常规 <= 24 座炉保持不折行以兼容 extend_smelting）
4. 组装机单段阵列 build_chain（1~4 种输入、裸机与插件塔、接主总线保持单入口/单出口）
"""

from __future__ import annotations

import pytest

from server.geometry.bus_layout import BusManager
from server.rules.gamedata import bundled, bundled_space_age
from server.geometry.templates.assembler_array import ChainSpec, Stage, build_chain
from server.geometry.templates.base import check_power, simulate_flow
from server.geometry.templates.direct_insertion import GreenCircuitSpec, SteelSpec, build_green_circuit, build_steel
from server.geometry.templates.smelting import SmeltingSpec, build_smelting, extend_smelting

D = bundled()
D_SA = bundled_space_age()


def _assert_layout_clean(lay, *, max_h: int = 64, min_cols: int = 2, data=D) -> None:
    w, h = lay.size()
    assert h <= max_h, f"{lay.name}: 高度 {h} > {max_h}（宽 {w}，info={lay.info}）"
    assert int(lay.info.get("columns", 1)) >= min_cols, f"{lay.name}: 期望折行 >= {min_cols} 列，实际 {lay.info}"
    cols = lay.collisions()
    assert not cols, f"{lay.name}: 实体碰撞 {cols[:5]}"
    flow = simulate_flow(lay, data)
    assert flow.ok, f"{lay.name}: 物料流问题 {[i.detail for i in flow.issues[:6]]}"
    pwr = check_power(lay, data)
    assert pwr.ok, f"{lay.name}: 电网问题 unpowered={pwr.unpowered[:5]} components={pwr.components}"


@pytest.mark.parametrize(
    ("belt", "use_sa"),
    [
        ("transport-belt", False),
        ("fast-transport-belt", False),
        ("express-transport-belt", False),
        ("turbo-transport-belt", True),
    ],
)
def test_green_circuit_auto_fold_all_belts(belt: str, use_sa: bool) -> None:
    """绿板直插 26 台电路机（单列 248 行）在全带级下均自动折行至 <= 64 行，3 个统一北向接口。"""
    data = D_SA if use_sa else D
    spec = GreenCircuitSpec(
        circuit_machines=26,
        assembler="assembling-machine-3",
        belt=belt,
        inserter="fast-inserter",
        long_inserter="long-handed-inserter",
        modules=["productivity-module-3"] * 4,
    )
    lay = build_green_circuit(spec, data)
    _assert_layout_clean(lay, max_h=64, min_cols=3, data=data)
    in_ports = [p for p in lay.ports if p.kind == "in"]
    out_ports = [p for p in lay.ports if p.kind == "out"]
    assert {p.name for p in in_ports} == {"copper", "iron"}
    assert len(out_ports) == 1 and out_ports[0].name == "out"
    assert all(p.y == 0 for p in lay.ports)

    # 接入主总线：零冲突、单电网、物料流闭环
    bm = BusManager.create(0, 0, ["copper-plate", "iron-plate"], belt=belt, data=data)
    res = bm.add_module(lay, "gc-folded", "circuit")
    assert res.report.ok, f"{belt}: {res.report}"


def test_green_circuit_small_stays_unfolded() -> None:
    """不超过 max_height 的常规绿板保持单列 8 宽不变。"""
    lay = build_green_circuit(GreenCircuitSpec(circuit_machines=6), D)
    w, h = lay.size()
    assert w == 8 and h <= 64
    assert lay.info.get("columns") == 1


@pytest.mark.parametrize(
    "spec",
    [
        SteelSpec(pairs=28, furnace="steel-furnace", belt="fast-transport-belt"),
        SteelSpec(pairs=28, furnace="stone-furnace", belt="transport-belt"),
        SteelSpec(pairs=24, furnace="electric-furnace", belt="express-transport-belt", inserter="fast-inserter"),
        SteelSpec(
            pairs=24,
            furnace="electric-furnace",
            belt="express-transport-belt",
            inserter="fast-inserter",
            modules=["productivity-module-2", "productivity-module-2"],
            beacons=True,
            beacon_modules=["speed-module-2", "speed-module-2"],
        ),
    ],
)
def test_steel_auto_fold(spec: SteelSpec) -> None:
    """钢板直插（燃煤/电炉/插件塔）超 64 行时自动折行，单北向输出口、零碰撞、单电网。"""
    lay = build_steel(spec, D)
    _assert_layout_clean(lay, max_h=64, min_cols=2)
    out_ports = [p for p in lay.ports if p.kind == "out"]
    assert len(out_ports) == 1 and out_ports[0].y == 0
    assert all(p.external for p in lay.ports if p.kind == "in")


@pytest.mark.parametrize(
    "spec",
    [
        SmeltingSpec(product="iron-plate", furnaces=64, furnace="steel-furnace", belt="express-transport-belt"),
        SmeltingSpec(product="copper-plate", furnaces=48, furnace="electric-furnace", belt="express-transport-belt", inserter="fast-inserter"),
        SmeltingSpec(
            product="iron-plate",
            furnaces=48,
            furnace="electric-furnace",
            belt="express-transport-belt",
            inserter="fast-inserter",
            modules=["productivity-module-2", "productivity-module-2"],
            beacons=True,
            beacon_modules=["speed-module-2", "speed-module-2"],
        ),
    ],
)
def test_smelting_auto_fold(spec: SmeltingSpec) -> None:
    """高产冶炼阵列超 64 行时自动折行，单北向输出口、单电网、零碰撞。"""
    lay = build_smelting(spec, D)
    _assert_layout_clean(lay, max_h=64, min_cols=2)
    out_ports = [p for p in lay.ports if p.kind == "out"]
    assert len(out_ports) == 1 and out_ports[0].y == 0


def test_smelting_normal_compatible_with_extend() -> None:
    """常规规模（<= 24 座炉）保持单列，增量扩展 extend_smelting 100% 兼容。"""
    base = SmeltingSpec(product="iron-plate", furnaces=12, furnace="steel-furnace")
    lay = build_smelting(base, D)
    assert "columns" not in lay.info
    after, delta = extend_smelting(base, 8, D)
    assert after.size()[1] <= 64 and len(delta.entities) > 0


@pytest.mark.parametrize(
    ("product", "recipe", "x_items", "y_items", "beacons"),
    [
        ("iron-gear-wheel", "iron-gear-wheel", ["iron-plate"], [], False),
        ("automation-science-pack", "automation-science-pack", ["copper-plate"], ["iron-gear-wheel"], False),
        ("chemical-science-pack", "chemical-science-pack", ["advanced-circuit", "engine-unit"], ["sulfur"], False),
        ("production-science-pack", "production-science-pack", ["electric-furnace", "productivity-module"], ["rail"], True),
        ("utility-science-pack", "utility-science-pack", ["flying-robot-frame", "low-density-structure"], ["processing-unit"], False),
        ("flying-robot-frame", "flying-robot-frame", ["battery", "electric-engine-unit"], ["electronic-circuit", "steel-plate"], False),
        ("flying-robot-frame", "flying-robot-frame", ["battery", "electric-engine-unit"], ["electronic-circuit", "steel-plate"], True),
    ],
)
def test_assembler_chain_auto_fold_1_to_4_inputs(
    product: str,
    recipe: str,
    x_items: list[str],
    y_items: list[str],
    beacons: bool,
) -> None:
    """组装机单段阵列（1~4 种输入，含/不含插件塔）超 64 行时自动折行，保持统一北向端口并可接入主总线。"""
    spec = ChainSpec(
        product=product,
        rate=4.0,
        stages=[Stage(west=recipe, n_west=24, n_east=23)],
        x_items=x_items,
        y_items=y_items,
        x_rates={it: 4.0 for it in x_items},
        y_rates={it: 4.0 for it in y_items},
        assembler="assembling-machine-3",
        belt="transport-belt",
        inserter="fast-inserter",
        beacons=beacons,
        beacon_modules=["speed-module-2", "speed-module-2"] if beacons else [],
    )
    lay = build_chain(spec, D)
    _assert_layout_clean(lay, max_h=64, min_cols=2)
    in_ports = [p for p in lay.ports if p.kind == "in"]
    out_ports = [p for p in lay.ports if p.kind == "out"]
    assert len(in_ports) == len(x_items) + len(y_items)
    assert len(out_ports) == 1 and out_ports[0].tile == (0, 0)
    assert all(p.y == 0 for p in lay.ports)

    # 接入主总线：走廊布线、单电网、物料流全通过
    bm = BusManager.create(0, 0, x_items + y_items, belt="transport-belt", data=D)
    res = bm.add_module(lay, f"fold-{product}", "assembler")
    assert res.report.ok, f"{product} beacons={beacons}: {res.report}"


@pytest.mark.parametrize("labs", [12, 20, 35])
def test_lab_chain_2d_fold(labs: int) -> None:
    """超过 10 台研究中心自动折成二维矩阵：总宽度大幅收缩且物料流、单电网全通过。"""
    from server.geometry.templates.lab_chain import LabChainSpec, build_lab_chain

    packs = [
        "automation-science-pack", "logistic-science-pack", "military-science-pack",
        "chemical-science-pack", "utility-science-pack", "space-science-pack",
    ]
    lay = build_lab_chain(LabChainSpec(labs=labs, packs=packs), D)
    w, h = lay.size()
    assert w <= 45, f"labs={labs}: 宽 {w} 未折行"
    assert lay.info["rows"] >= 2 and lay.info["cols"] == 10
    assert not lay.collisions()
    flow = simulate_flow(lay, D)
    assert flow.ok, [i.detail for i in flow.issues[:5]]
    assert flow.machines_ok == labs
    pwr = check_power(lay, D)
    assert pwr.ok, (pwr.unpowered[:5], pwr.components)
    bm = BusManager.create(0, 0, packs, belt="transport-belt", data=D)
    res = bm.add_module(lay, f"labs-{labs}", "lab_chain")
    assert res.report.ok, res.report


def test_assembler_multistage_auto_fold_red_science_6s() -> None:
    """多段组装机阵列（如 6/s 红瓶：齿轮 → 红瓶）超过 64 行时自动横向折行，单电网、物料流与主总线挂载全通过。"""
    from server.geometry.templates.assembler_array import build_assembler_module

    lay, _ = build_assembler_module(
        "automation-science-pack", 6.0, ["iron-plate", "copper-plate"],
        "assembling-machine-2", "fast-transport-belt", "fast-inserter", data=D,
    )
    _assert_layout_clean(lay, max_h=64, min_cols=2)
    out_ports = [p for p in lay.ports if p.kind == "out"]
    assert len(out_ports) == 1 and out_ports[0].items == ["automation-science-pack"]
    bm = BusManager.create(0, 0, ["copper-plate", "iron-plate"], belt="fast-transport-belt", data=D)
    res = bm.add_module(lay, "red-6s", "assembler")
    assert res.report.ok, res.report
