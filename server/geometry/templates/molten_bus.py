"""液态金属管道总管与就地铸造模板（Factorio 2.1 Space Age 后期冶金总线）。

彻底摆脱传统动辄十几条铁铜板传送带的瓶颈：
1. `build_molten_smelter(MoltenSmelterSpec, data)`：
   - 铸造厂（`foundry`，自带 +50% 内置产能、4 插件槽，可选 0 或 4~8 座插件塔夹心阵）大批量熔炼
     `molten-iron` / `molten-copper`；
   - 支持 **母星/外星矿石模式**（`iron-ore-melting` / `copper-ore-melting`：矿 + 方解石 → 液态金属）与
     **Vulcanus 熔岩模式**（`molten-iron-from-lava` / `molten-copper-from-lava`：岩浆 + 方解石 → 液态金属 + 石头副产带）；
   - 输出经高压水平总管汇入自动按流量扩编的并联泵组（每泵 1200/s）输出端口。
2. `build_local_casting_block(LocalCastingSpec, data)`：
   - 直接从 `molten-iron` / `molten-copper` 管道进料（支持伴随固体原料，如 `casting-low-density-structure` 的 `plastic-bar`），
     就地铸造 `iron-plate` / `copper-plate` / `steel-plate` / `iron-gear-wheel` / `copper-cable` /
     `low-density-structure`（以及 `iron-stick` / `pipe` / `pipe-to-ground` / `concrete`）；
   - 支持紧凑无塔模式（`beacons_per_machine=0`）与高密度 4~8 塔夹心模式（`beacons_per_machine=4..8`），
     同时支持 `belt` 与 `bot` 供料。

所有布局离线强制保证：0 碰撞、单连通供电网（`check_power().ok`）、0 串液全连通流体网（`check_sa_fluids().ok`）、
固体物料流全通（`simulate_flow().ok`），并在 `lay.info` 中输出精确液态金属耗量与质量守恒明细。
"""

from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, Field

from server.rules.gamedata import (
    BEACON,
    BEACON_DIST_EFF,
    BEACON_KW,
    GameData,
    bundled_space_age,
)
from server.rules.surface_ctx import canonical_planet
from server.geometry.templates.base import (
    E,
    N,
    S,
    Layout,
    Port,
    check_power,
)
from server.geometry.templates.fluids import PIPE, PTG, PUMP, fluid_role
from server.geometry.templates.pro_beacons import (
    HighBeaconError,
    HighBeaconSpec,
    _append_solid_throughput_warnings,
    _aquilo_heat_gap_xs,
    _calc_aux_power_kw,
    _compute_beacon_row_xs,
    _compute_machine_positions,
    _free_machine_cols,
    _lay_horizontal_manifold,
    _normalize_layout,
    _pick_weave_cols,
    _place_belt_weave,
    _place_belt_with_heat_gaps,
    _place_fluid_manifolds,
    _place_west_solid_entry,
    _resolve_inserter,
    _resolve_modules,
    _resolve_secondary_ug,
    _row_geometry,
    _split_row_beacons,
    build_high_beacon_block,
    verify_beacon_coverage,
)
from server.geometry.templates.sa_machines import (
    FOUNDRY,
    add_heat_pipes,
    ensure_connected_power,
)

MOLTEN_IRON = "molten-iron"
MOLTEN_COPPER = "molten-copper"
MOLTEN_FLUIDS = frozenset({MOLTEN_IRON, MOLTEN_COPPER})
PUMP_FLOW_PER_S = 1200.0  # Factorio 2.1 原型实测单台泵额定流量 1200 fluid/s
MAX_SMELTER_MACHINES = 32
MAX_CASTING_MACHINES = 32

CASTING_RECIPES: dict[str, str] = {
    "iron-plate": "casting-iron",
    "copper-plate": "casting-copper",
    "steel-plate": "casting-steel",
    "iron-gear-wheel": "casting-iron-gear-wheel",
    "copper-cable": "casting-copper-cable",
    "low-density-structure": "casting-low-density-structure",
    "iron-stick": "casting-iron-stick",
    "pipe": "casting-pipe",
    "pipe-to-ground": "casting-pipe-to-ground",
    "concrete": "concrete-from-molten-iron",
}
_CASTING_BY_RECIPE: dict[str, str] = {rec: prod for prod, rec in CASTING_RECIPES.items()}


class MoltenBusError(ValueError):
    """液态金属熔炼或就地铸造模板配置错误。"""


class MoltenSmelterSpec(BaseModel):
    """液态金属熔炼铸造厂集群规格（矿石+方解石 或 Vulcanus 岩浆+方解石 → 高压泵出口总管）。"""

    metal: Literal["iron", "copper", "molten-iron", "molten-copper"] = "iron"
    source: Literal["auto", "ore", "lava"] = "auto"
    surface: str = "nauvis"
    machines: int | None = Field(default=None, gt=0, le=32)
    rate: float | None = Field(default=None, gt=0)
    beacons_per_machine: int = Field(default=0, ge=0, le=8)
    feeding: Literal["belt", "bot"] = "belt"
    modules: list[str] | None = None
    beacon_modules: list[str] | None = None
    belt: str = "express-transport-belt"
    inserter: str = "bulk-inserter"
    pole: str = "substation"
    inserter_stack: int = Field(default=4, ge=1, le=16)
    bot_buffer_seconds: float = Field(default=15.0, gt=0)
    aquilo_heat: bool = False


class LocalCastingSpec(BaseModel):
    """液态金属就地铸造块规格（直连 molten-iron/copper 管道，可选 4~8 插件塔夹心阵）。"""

    product: str = "iron-plate"
    machines: int | None = Field(default=None, gt=0, le=32)
    rate: float | None = Field(default=None, gt=0)
    beacons_per_machine: int = Field(default=0, ge=0, le=8)
    feeding: Literal["belt", "bot"] = "belt"
    modules: list[str] | None = None
    beacon_modules: list[str] | None = None
    belt: str = "express-transport-belt"
    inserter: str = "bulk-inserter"
    pole: str = "substation"
    inserter_stack: int = Field(default=4, ge=1, le=16)
    bot_buffer_seconds: float = Field(default=15.0, gt=0)
    bot_output_limit: int | None = Field(default=None, gt=0)
    aquilo_heat: bool = False


def _validate_beacon_count(n_b: int) -> None:
    if n_b != 0 and not (4 <= n_b <= 8):
        raise MoltenBusError(f"beacons_per_machine 仅支持 0（无插件塔）或 4~8（双排夹心阵），收到 {n_b}")


def _require_foundry(data: GameData) -> None:
    if data.machine_of(FOUNDRY) is None:
        raise MoltenBusError("当前游戏数据缺少 foundry 原型（请使用 GameData.load_space_age()）")


def resolve_smelter_recipe(
    metal: str,
    source: str,
    surface: str,
    data: GameData,
) -> tuple[str, str, str]:
    """解析液态金属熔炼配方，返回 (recipe_name, molten_fluid, resolved_source)。"""
    norm = metal.strip().lower()
    if norm in ("iron", MOLTEN_IRON):
        metal_key, molten_fluid = "iron", MOLTEN_IRON
    elif norm in ("copper", MOLTEN_COPPER):
        metal_key, molten_fluid = "copper", MOLTEN_COPPER
    else:
        raise MoltenBusError(f"不支持的液态金属类型: {metal}（仅支持 iron / copper / molten-iron / molten-copper）")

    if source == "auto":
        resolved_source = "lava" if canonical_planet(surface) == "vulcanus" else "ore"
    elif source in ("ore", "lava"):
        resolved_source = source
    else:
        raise MoltenBusError(f"不支持的原料来源: {source}（仅支持 auto / ore / lava）")

    if resolved_source == "lava":
        candidates = [f"molten-{metal_key}-from-lava"]
    else:
        # Factorio 2.1.24 导出为 iron-ore-melting / copper-ore-melting，兼容旧名 molten-iron / molten-copper
        candidates = [f"{metal_key}-ore-melting", f"molten-{metal_key}"]

    recipe_name = next((c for c in candidates if c in data.recipes), None)
    if recipe_name is None:
        raise MoltenBusError(f"游戏数据中缺少熔炼配方 {candidates}（请加载 Space Age 数据）")
    return recipe_name, molten_fluid, resolved_source


def resolve_casting_recipe(product: str, data: GameData) -> tuple[str, str]:
    """解析就地铸造配方（支持传产物名或配方名），返回 (recipe_name, main_product)。"""
    key = product.strip()
    if key in CASTING_RECIPES:
        recipe_name = CASTING_RECIPES[key]
        main_product = key
    elif key in _CASTING_BY_RECIPE:
        recipe_name = key
        main_product = _CASTING_BY_RECIPE[key]
    elif key in data.recipes:
        r = data.recipes[key]
        if "metallurgy" not in r.categories or not any(
            a.type == "fluid" and a.name in MOLTEN_FLUIDS for a in r.ingredients
        ):
            raise MoltenBusError(f"配方 {key} 不是液态金属铸造配方")
        recipe_name = key
        so_outs = [a.name for a in r.products if a.type == "item"]
        main_product = so_outs[0] if so_outs else r.products[0].name
    else:
        raise MoltenBusError(
            f"不支持的铸造目标 {product}，支持: {', '.join(sorted(CASTING_RECIPES))}"
        )

    if recipe_name not in data.recipes:
        raise MoltenBusError(f"当前游戏数据不含配方 {recipe_name}（请使用 GameData.load_space_age()）")
    return recipe_name, main_product


def build_molten_smelter(spec: MoltenSmelterSpec, data: GameData | None = None) -> Layout:
    """构建铸造厂液态金属熔炼阵列（高压总管 + 并联泵输出口 + Vulcanus 石头副产口）。"""
    data = data or bundled_space_age()
    _require_foundry(data)
    _validate_beacon_count(spec.beacons_per_machine)
    if spec.pole not in data.poles:
        raise MoltenBusError(f"未知电线杆/变电站: {spec.pole}")
    if spec.belt not in data.belts:
        raise MoltenBusError(f"未知传送带: {spec.belt}")

    recipe_name, molten_fluid, resolved_source = resolve_smelter_recipe(
        spec.metal, spec.source, spec.surface, data
    )
    metal_key = "iron" if molten_fluid == MOLTEN_IRON else "copper"
    r_obj = data.recipes[recipe_name]
    m_obj = data.machine_of(FOUNDRY)
    assert m_obj is not None

    so_in = [(a.name, a.amount) for a in r_obj.ingredients if a.type == "item"]
    fl_in = [(a.name, a.amount) for a in r_obj.ingredients if a.type == "fluid"]
    so_out = [(a.name, a.amount) for a in r_obj.products if a.type == "item"]

    try:
        m_mods, b_mods = _resolve_modules(
            FOUNDRY, recipe_name, spec.modules, spec.beacon_modules, spec.beacons_per_machine, data
        )
        ins_name = _resolve_inserter(spec.inserter, data)
    except HighBeaconError as exc:
        raise MoltenBusError(str(exc)) from exc

    has_beacons = spec.beacons_per_machine > 0
    k_north, k_south = _split_row_beacons(spec.beacons_per_machine)

    ef = data.effect(
        m_mods or None,
        FOUNDRY,
        recipe_name,
        beacon_modules=b_mods or None,
        beacons=spec.beacons_per_machine,
    )
    crafts_per_m = m_obj.speed * ef.speed_mult / r_obj.time
    gross = r_obj.gross(ef.productivity)
    molten_per_m = gross.get(molten_fluid, 0.0) * crafts_per_m
    if molten_per_m <= 1e-12:
        raise MoltenBusError(f"配方 {recipe_name} 不产出 {molten_fluid}")

    if spec.machines is not None:
        n_machines = spec.machines
    elif spec.rate is not None:
        n_machines = max(1, math.ceil(spec.rate / molten_per_m - 1e-9))
        if n_machines > MAX_SMELTER_MACHINES:
            raise MoltenBusError(
                f"目标液态金属产率 {spec.rate:g}/s 需要 {n_machines} 台铸造厂，"
                f"超过单块上限 {MAX_SMELTER_MACHINES} 台，请拆分为多个并行熔炼块"
            )
    else:
        n_machines = 2

    total_crafts_s = n_machines * crafts_per_m
    molten_rate = total_crafts_s * gross[molten_fluid]
    n_pumps = max(1, math.ceil(molten_rate / PUMP_FLOW_PER_S - 1e-9))

    mw, mh = m_obj.size  # (5, 5)
    pitch, bay_step, group_size, pole_bay_off, west_pole_off, east_pole_off = _row_geometry(
        FOUNDRY, mw, len(fl_in), aquilo_heat=spec.aquilo_heat
    )
    mxs, bay_pole_xs = _compute_machine_positions(n_machines, mw, pitch, bay_step, group_size, pole_bay_off, x0=0)
    bxs_north = _compute_beacon_row_xs(mxs, mw, k_north, aquilo_heat=spec.aquilo_heat)
    bxs_south = _compute_beacon_row_xs(mxs, mw, k_south, aquilo_heat=spec.aquilo_heat)
    all_bxs = bxs_north + bxs_south
    bx_min = min(all_bxs) if all_bxs else mxs[0]
    bx_max_end = (max(all_bxs) + 3) if all_bxs else (mxs[-1] + mw)

    # 纵坐标规划（后续会统一平移至 x0=0, y0=0）
    my = 14
    by_n = my - 5
    y_n_belt = my - 2
    y_n_ins = my - 1
    y_s_ins = my + mh
    y_s_belt = my + mh + 1
    by_s = my + mh + 2

    lay = Layout(name=f"molten_smelter:{metal_key}:{resolved_source}")
    if resolved_source == "lava" and canonical_planet(spec.surface) != "vulcanus":
        lay.warnings.append(f"熔岩配方 {recipe_name} 仅在 Vulcanus 原生可得岩浆，当前地表为 {spec.surface}")

    # 1) 可选双排插件塔
    for bx in bxs_north:
        lay.place(data, BEACON, bx, by_n, N, modules=list(b_mods), role="beacon")
    for bx in bxs_south:
        lay.place(data, BEACON, bx, by_s, N, modules=list(b_mods), role="beacon")

    # 2) 中央铸造厂排
    for mx in mxs:
        lay.place(
            data,
            FOUNDRY,
            mx,
            my,
            N,
            recipe=recipe_name,
            modules=list(m_mods) if m_mods else None,
            role="molten-foundry",
        )

    # 3) 固体进出料（矿石模式：北全带矿 + 南全带方解石；熔岩模式：北带方解石 + 南带石头副产）
    x_content_west = min(bx_min, mxs[0] + west_pole_off)
    x_content_east = max(bx_max_end, mxs[-1] + mw + east_pole_off + 2)
    port_belt_info: list[tuple[Port, str, float]] = []
    per_m_in_rates: list[tuple[str, float, int]] = []
    per_m_out_rates: list[tuple[str, float, int]] = []

    if spec.feeding == "bot":
        req_map = {
            item: max(int(math.ceil(2 * amt)), int(math.ceil(crafts_per_m * amt * spec.bot_buffer_seconds)))
            for item, amt in so_in
        }
        if spec.aquilo_heat:
            # Aquilo Bot 模式：蓝红箱统一放在北走廊（col=2 与 col=4），南走廊完全留空做贯通热管主干
            for mx in mxs:
                if so_in:
                    c_in = 2 if so_out else 4
                    lay.place(
                        data, "requester-chest", mx + c_in, y_n_belt, N, req=dict(req_map), trash_unreq=True, role="bot-in"
                    )
                    lay.place(data, ins_name, mx + c_in, y_n_ins, N, role="in")
                if so_out:
                    lay.place(data, ins_name, mx + 4, y_n_ins, S, role="byproduct")
                    lay.place(data, "passive-provider-chest", mx + 4, y_n_belt, N, role="bot-byproduct")
            if so_in:
                per_m_in_rates.append(("固体总输入", sum(crafts_per_m * a for _, a in so_in), 1))
            if so_out:
                per_m_out_rates.append(("石头副产", sum(crafts_per_m * gross.get(nm, 0.0) for nm, _ in so_out), 1))
        else:
            for mx in mxs:
                if so_in:
                    lay.place(data, "requester-chest", mx, y_n_belt, N, req=dict(req_map), trash_unreq=True, role="bot-in")
                    lay.place(data, ins_name, mx, y_n_ins, N, role="in")
                    lay.place(
                        data, "requester-chest", mx + 4, y_n_belt, N, req=dict(req_map), trash_unreq=True, role="bot-in"
                    )
                    lay.place(data, ins_name, mx + 4, y_n_ins, N, role="in")
                if so_out:
                    lay.place(data, ins_name, mx + 2, y_s_ins, N, role="byproduct")
                    lay.place(data, "passive-provider-chest", mx + 2, y_s_belt, N, role="bot-byproduct")
                    lay.place(data, ins_name, mx + 4, y_s_ins, N, role="byproduct")
                    lay.place(data, "passive-provider-chest", mx + 4, y_s_belt, N, role="bot-byproduct")
            if so_in:
                per_m_in_rates.append(("固体总输入", sum(crafts_per_m * a for _, a in so_in), 2))
            if so_out:
                per_m_out_rates.append(("石头副产", sum(crafts_per_m * gross.get(nm, 0.0) for nm, _ in so_out), 2))
    else:
        belt = spec.belt
        ug_main = data.underground_for(belt)
        if resolved_source == "ore":
            ore_pair = next(((nm, a) for nm, a in so_in if nm != "calcite"), so_in[0])
            calcite_pair = next(((nm, a) for nm, a in so_in if nm == "calcite"), so_in[-1])
            if spec.aquilo_heat:
                # Aquilo 矿石模式：南走廊（0 流体口）双档编织矿石(主带)+方解石(副带)，北走廊全留空供热管贯通
                try:
                    belt_alt, ug_alt = _resolve_secondary_ug(belt, data)
                except HighBeaconError as exc:
                    raise MoltenBusError(str(exc)) from exc
                x_w_start = ((min(bx_min, mxs[0]) - 6) // 4) * 4
                x_w_end = ((max(bx_max_end, mxs[-1] + mw) + 7) // 4) * 4
                x_a_conn, _ = _place_belt_weave(
                    lay,
                    data,
                    y_s_belt,
                    x_w_start,
                    x_w_end,
                    belt_alt,
                    ug_alt,
                    belt,
                    ug_main,
                    belt_a_is_input=True,
                    belt_b_is_output=False,
                )
                # Belt A (副带) 输低流量方解石，Belt B (主带) 输高流量矿石
                lay.place(data, belt_alt, x_a_conn, y_s_belt, E, role="in")
                p_cal = Port(
                    kind="in", name="in_calcite", items=[calcite_pair[0]], x=x_a_conn, y=y_s_belt, d=E, rate=total_crafts_s * calcite_pair[1]
                )
                lay.ports.append(p_cal)
                port_belt_info.append((p_cal, belt_alt, 1.0))

                x_b_join = x_w_start + 2
                lay.place(data, belt, x_b_join, y_s_belt + 1, N, role="in")
                p_ore = Port(
                    kind="in", name="in_ore", items=[ore_pair[0]], x=x_b_join, y=y_s_belt + 1, d=N, rate=total_crafts_s * ore_pair[1]
                )
                lay.ports.append(p_ore)
                port_belt_info.append((p_ore, belt, 1.0))

                south_cols = [0, 1, 2, 3, 4]
                for mx in mxs:
                    c_cal, c_ore = _pick_weave_cols(south_cols, mx, x_w_start, prefer_adjacent=True)
                    lay.place(data, ins_name, mx + c_cal, y_s_ins, S, role="in")
                    lay.place(data, ins_name, mx + c_ore, y_s_ins, S, role="in")
                x_content_west = min(x_content_west, x_a_conn)
                per_m_in_rates.append((ore_pair[0], crafts_per_m * ore_pair[1], 1))
                per_m_in_rates.append((calcite_pair[0], crafts_per_m * calcite_pair[1], 1))
            else:
                # 标准矿石模式：高流量矿石独占北带（双抓臂），低流量方解石独占南带（单抓臂），绝不争半带
                x_in_start = bx_min - 1
                x_in_end = mxs[-1] + mw
                lay.belt_line(data, belt, [(x, y_n_belt) for x in range(x_in_start, x_in_end)], E, role="in")
                p_ore = Port(
                    kind="in", name="in_ore", items=[ore_pair[0]], x=x_in_start, y=y_n_belt, d=E, rate=total_crafts_s * ore_pair[1]
                )
                lay.ports.append(p_ore)
                port_belt_info.append((p_ore, belt, 1.0))
                lay.belt_line(data, belt, [(x, y_s_belt) for x in range(x_in_start, x_in_end)], E, role="in")
                p_cal = Port(
                    kind="in",
                    name="in_calcite",
                    items=[calcite_pair[0]],
                    x=x_in_start,
                    y=y_s_belt,
                    d=E,
                    rate=total_crafts_s * calcite_pair[1],
                )
                lay.ports.append(p_cal)
                port_belt_info.append((p_cal, belt, 1.0))
                for mx in mxs:
                    lay.place(data, ins_name, mx, y_n_ins, N, role="in")
                    lay.place(data, ins_name, mx + 4, y_n_ins, N, role="in")
                    lay.place(data, ins_name, mx + 2, y_s_ins, S, role="in")
                x_content_west = min(x_content_west, x_in_start)
                per_m_in_rates.append((ore_pair[0], crafts_per_m * ore_pair[1], 2))
                per_m_in_rates.append((calcite_pair[0], crafts_per_m * calcite_pair[1], 1))
        else:
            # Vulcanus 熔岩模式：北带进方解石，南带排石头副产
            x_in_start = bx_min - 1
            x_in_end = mxs[-1] + mw
            gap_xs_n = _aquilo_heat_gap_xs(mxs, mw, bxs_north) if spec.aquilo_heat else []
            gap_xs_s = _aquilo_heat_gap_xs(mxs, mw, bxs_south) if spec.aquilo_heat else []
            if so_in:
                calcite_pair = so_in[0]
                if spec.aquilo_heat:
                    _place_belt_with_heat_gaps(lay, data, belt, x_in_start, x_in_end - 1, y_n_belt, gap_xs_n, "in")
                    for mx in mxs:
                        # 留 col=0 贴左缝暖 molten PTG(col=1)，col=2 放机械臂贴右缝暖
                        lay.place(data, ins_name, mx + 2, y_n_ins, N, role="in")
                else:
                    lay.belt_line(data, belt, [(x, y_n_belt) for x in range(x_in_start, x_in_end)], E, role="in")
                    for mx in mxs:
                        lay.place(data, ins_name, mx, y_n_ins, N, role="in")
                p_cal = Port(
                    kind="in",
                    name="in_calcite",
                    items=[calcite_pair[0]],
                    x=x_in_start,
                    y=y_n_belt,
                    d=E,
                    rate=total_crafts_s * calcite_pair[1],
                )
                lay.ports.append(p_cal)
                port_belt_info.append((p_cal, belt, 1.0))
                x_content_west = min(x_content_west, x_in_start)
                per_m_in_rates.append((calcite_pair[0], crafts_per_m * calcite_pair[1], 1))
            if so_out:
                by_items = [nm for nm, _ in so_out]
                by_rate = sum(gross.get(nm, 0.0) * total_crafts_s for nm in by_items)
                x_out_end = max(bx_max_end, mxs[-1] + mw)
                if spec.aquilo_heat:
                    _place_belt_with_heat_gaps(lay, data, belt, mxs[0] + 2, x_out_end, y_s_belt, gap_xs_s, "byproduct")
                    for mx in mxs:
                        lay.place(data, ins_name, mx + 2, y_s_ins, N, role="byproduct")
                    n_by_ins = 1
                else:
                    lay.belt_line(data, belt, [(x, y_s_belt) for x in range(mxs[0] + 2, x_out_end + 1)], E, role="byproduct")
                    for mx in mxs:
                        lay.place(data, ins_name, mx + 2, y_s_ins, N, role="byproduct")
                        lay.place(data, ins_name, mx + 4, y_s_ins, N, role="byproduct")
                    n_by_ins = 2
                p_stone = Port(kind="out", name="stone", items=by_items, x=x_out_end, y=y_s_belt, d=E, rate=by_rate)
                lay.ports.append(p_stone)
                port_belt_info.append((p_stone, belt, 1.0))
                x_content_east = max(x_content_east, x_out_end + 1)
                per_m_out_rates.append(("石头副产", sum(gross.get(nm, 0.0) * crafts_per_m for nm in by_items), n_by_ins))

    # 4) 南侧岩浆流体输入总管（仅 Vulcanus 熔岩模式）
    inline_pumps = 0
    if fl_in:
        lava_name, lava_amt = fl_in[0]
        r_lava = fluid_role(lava_name)
        y_s_exit = (by_s + 3) if has_beacons else (my + mh + 2)
        y_s_man = y_s_exit + 1
        for mx in mxs:
            lay.place(data, PTG, mx + 1, my + mh, N, role=r_lava)
            lay.place(data, PTG, mx + 1, y_s_exit, S, role=r_lava)
        x_lava_lo = min(mxs[0] + 1, x_content_west)
        x_lava_hi = mxs[-1] + 1
        inline_pumps += _lay_horizontal_manifold(
            lay,
            data,
            x_lava_lo,
            x_lava_hi,
            y_s_man,
            {mx + 1 for mx in mxs},
            r_lava,
            aquilo_heat=spec.aquilo_heat,
            max_span=280,
        )
        lay.ports.append(
            Port(
                kind="in",
                name=lava_name,
                items=[lava_name],
                x=x_lava_lo,
                y=y_s_man,
                d=E,
                external=True,
                rate=total_crafts_s * lava_amt,
            )
        )

    # 5) 北侧液态金属高压输出总管 + 并联加压泵组输出口
    r_molten = fluid_role(molten_fluid)
    y_n_exit = (by_n - 1) if has_beacons else (my - 3)
    y_n_man = y_n_exit - 1
    for mx in mxs:
        lay.place(data, PTG, mx + 1, my - 1, S, role=r_molten)
        lay.place(data, PTG, mx + 1, y_n_exit, N, role=r_molten)

    x_man_start = mxs[0] + 1
    x_man_end = max(bx_max_end, mxs[-1] + mw)
    inline_pumps += _lay_horizontal_manifold(
        lay,
        data,
        x_man_start,
        x_man_end,
        y_n_man,
        {mx + 1 for mx in mxs} | {x_man_end},
        r_molten,
        aquilo_heat=spec.aquilo_heat,
        max_span=280,
    )

    # 在总管东端布置 n_pumps 台向东加压泵（每台 1200/s，多泵向北堆叠并汇入单出口管口）
    # Aquilo 模式下每 2 台泵为一组、组间用地下管道跨 1 格留水平热管穿口，防止中间泵被封死结冰
    if spec.aquilo_heat and n_pumps >= 3:
        for p in range(n_pumps):
            pair_idx, rem = divmod(p, 2)
            yp = y_n_man - (5 * pair_idx + rem)
            if p > 0:
                if rem == 0:
                    # 桥接上一组北端 (yp + 4) 与当前组南端 yp：yp+3 放 PTG(S)、yp+2 留空热管、yp+1 放 PTG(N)
                    for xcol in (x_man_end, x_man_end + 3):
                        lay.place(data, PTG, xcol, yp + 3, S, role=r_molten)
                        lay.place(data, PTG, xcol, yp + 1, N, role=r_molten)
                lay.place(data, PIPE, x_man_end, yp, role=r_molten)
            lay.place(data, PUMP, x_man_end + 1, yp, E, role=r_molten)
            lay.place(data, PIPE, x_man_end + 3, yp, role=r_molten)
    else:
        for p in range(n_pumps):
            yp = y_n_man - p
            if p > 0:
                lay.place(data, PIPE, x_man_end, yp, role=r_molten)
            lay.place(data, PUMP, x_man_end + 1, yp, E, role=r_molten)
            lay.place(data, PIPE, x_man_end + 3, yp, role=r_molten)

    if n_pumps == 1:
        x_port_out = x_man_end + 3
    else:
        x_port_out = x_man_end + 4
        lay.place(data, PIPE, x_port_out, y_n_man, role=r_molten)
    lay.ports.append(
        Port(
            kind="out",
            name=molten_fluid,
            items=[molten_fluid],
            x=x_port_out,
            y=y_n_man,
            d=E,
            external=True,
            rate=molten_rate,
        )
    )

    # 6) 单连通变电站网（覆盖铸造厂、机械臂、插件塔与加压泵组）
    pole_sy = my + 1
    if spec.pole == "substation":
        sx_west = mxs[0] + west_pole_off
        sx_east = mxs[-1] + mw + east_pole_off
        occ = lay.occupancy()
        for sx in [sx_west, *bay_pole_xs, sx_east]:
            if all((sx + dx, pole_sy + dy) not in occ for dx in range(2) for dy in range(2)):
                lay.place(data, "substation", sx, pole_sy, N, role="power")
                occ = lay.occupancy()
        # 多泵堆叠时在泵组东侧外沿按 <=16 格间距补变电站，覆盖全部泵且绝不堵住 Aquilo 泵组间热管穿口
        if n_pumps >= 2:
            if spec.aquilo_heat and n_pumps >= 3:
                top_yp = y_n_man - (5 * ((n_pumps - 1) // 2) + ((n_pumps - 1) % 2))
            else:
                top_yp = y_n_man - (n_pumps - 1)
            px_p = x_man_end + 5
            py_cur = y_n_man - 3
            while True:
                if all((px_p + dx, py_cur + dy) not in occ for dx in range(2) for dy in range(2)):
                    lay.place(data, "substation", px_p, py_cur, N, role="power")
                    occ = lay.occupancy()
                if py_cur - 9 <= top_yp:
                    break
                py_cur -= 14
    ensure_connected_power(lay, data, spec.pole)
    pw_rep = check_power(lay, data)
    if not pw_rep.ok:
        raise MoltenBusError(
            f"电线杆 {spec.pole} 无法为熔炼阵列提供单连通全覆盖供电"
            f"（未供电 {len(pw_rep.unpowered)} 处，电网分量 {pw_rep.components}），请改用 substation 或 medium-electric-pole"
        )

    if spec.aquilo_heat:
        lay = add_heat_pipes(lay, data)
        if lay.info.get("unheated", 0) != 0 or lay.info.get("heat_components", 0) > 1:
            raise MoltenBusError(
                f"Aquilo 熔炼阵防冻热网未闭合（unheated={lay.info.get('unheated')}, "
                f"heat_components={lay.info.get('heat_components')}）"
            )

    _append_solid_throughput_warnings(
        lay,
        data,
        port_belt_info,
        ins_name=ins_name,
        ins_stack=spec.inserter_stack,
        per_m_in_rates=per_m_in_rates,
        per_m_out_rates=per_m_out_rates,
    )

    lay = _normalize_layout(lay)
    if has_beacons:
        cov = verify_beacon_coverage(lay, data, expected_beacons=spec.beacons_per_machine, target=molten_fluid)
        if not cov.ok:
            raise MoltenBusError(f"熔炼阵插件塔覆盖校验失败: {[i.detail for i in cov.issues[:5]]}")
        beacon_count = cov.beacon_count
        total_kw = cov.total_power_kw
    else:
        beacon_count = 0
        machines_kw = n_machines * (m_obj.power_w or 0.0) * ef.power_mult / 1000.0
        total_kw = round(machines_kw + _calc_aux_power_kw(lay, data), 2)

    inputs_s = {a.name: round(a.amount * total_crafts_s, 6) for a in r_obj.ingredients}
    outputs_s = {k: round(v * total_crafts_s, 6) for k, v in sorted(gross.items())}
    byproducts_s = {k: v for k, v in outputs_s.items() if k != molten_fluid}

    w, h = lay.size()
    lay.info.update(
        {
            "kind": "molten_smelter",
            "metal": metal_key,
            "fluid": molten_fluid,
            "source": resolved_source,
            "surface": spec.surface,
            "recipe": recipe_name,
            "machine": FOUNDRY,
            "machines": n_machines,
            "beacons_per_machine": spec.beacons_per_machine,
            "beacons": beacon_count,
            "pumps": n_pumps + inline_pumps,
            "output_pumps": n_pumps,
            "inline_pumps": inline_pumps,
            "feeding": spec.feeding,
            "machine_modules": list(m_mods),
            "beacon_modules": list(b_mods),
            "speed_mult": round(ef.speed_mult, 6),
            "productivity_mult": round(ef.out_mult, 6),
            "molten_rate": round(molten_rate, 6),
            "rate": round(molten_rate, 6),
            "inputs": inputs_s,
            "outputs": outputs_s,
            "byproducts": byproducts_s,
            "mass_balance": {
                "crafts_per_s": round(total_crafts_s, 6),
                "molten_fluid": molten_fluid,
                "molten_out_per_s": round(molten_rate, 6),
                "inputs_per_s": inputs_s,
                "outputs_per_s": outputs_s,
                "pump_capacity_per_s": n_pumps * PUMP_FLOW_PER_S,
            },
            "power_kw": total_kw,
            "width": w,
            "height": h,
        }
    )
    return lay


def build_local_casting_block(spec: LocalCastingSpec, data: GameData | None = None) -> Layout:
    """构建液态金属就地铸造块（直接管道接 molten-iron/copper，支持 0 塔紧凑或 4~8 塔夹心阵）。"""
    data = data or bundled_space_age()
    _require_foundry(data)
    _validate_beacon_count(spec.beacons_per_machine)
    if spec.pole not in data.poles:
        raise MoltenBusError(f"未知电线杆/变电站: {spec.pole}")
    if spec.belt not in data.belts:
        raise MoltenBusError(f"未知传送带: {spec.belt}")

    recipe_name, main_product = resolve_casting_recipe(spec.product, data)
    r_obj = data.recipes[recipe_name]
    m_obj = data.machine_of(FOUNDRY)
    assert m_obj is not None

    so_in = [(a.name, a.amount) for a in r_obj.ingredients if a.type == "item"]
    fl_in = [(a.name, a.amount) for a in r_obj.ingredients if a.type == "fluid"]
    so_out = [(a.name, a.amount) for a in r_obj.products if a.type == "item"]
    fl_out = [(a.name, a.amount) for a in r_obj.products if a.type == "fluid"]

    try:
        m_mods, b_mods = _resolve_modules(
            FOUNDRY, recipe_name, spec.modules, spec.beacon_modules, spec.beacons_per_machine, data
        )
        ins_name = _resolve_inserter(spec.inserter, data)
    except HighBeaconError as exc:
        raise MoltenBusError(str(exc)) from exc

    ef = data.effect(
        m_mods or None,
        FOUNDRY,
        recipe_name,
        beacon_modules=b_mods or None,
        beacons=spec.beacons_per_machine,
    )
    crafts_per_m = m_obj.speed * ef.speed_mult / r_obj.time
    gross = r_obj.gross(ef.productivity)
    out_per_m = gross.get(main_product, 0.0) * crafts_per_m
    if out_per_m <= 1e-12:
        raise MoltenBusError(f"铸造配方 {recipe_name} 不产出 {main_product}")

    if spec.machines is not None:
        n_machines = spec.machines
    elif spec.rate is not None:
        n_machines = max(1, math.ceil(spec.rate / out_per_m - 1e-9))
        if n_machines > MAX_CASTING_MACHINES:
            raise MoltenBusError(
                f"目标铸造产率 {spec.rate:g}/s 需要 {n_machines} 台铸造厂，"
                f"超过单块上限 {MAX_CASTING_MACHINES} 台，请拆分为多个并行铸造块"
            )
    else:
        n_machines = 2

    total_crafts_s = n_machines * crafts_per_m
    product_rate = total_crafts_s * gross[main_product]

    if spec.beacons_per_machine >= 4:
        # 复用经过全量几何校验的 4~8 塔高密夹心阵引擎
        hb_spec = HighBeaconSpec(
            recipe=recipe_name,
            machine=FOUNDRY,
            machines=n_machines,
            target=main_product,
            beacons_per_machine=spec.beacons_per_machine,
            feeding=spec.feeding,
            modules=m_mods,
            beacon_modules=b_mods,
            belt=spec.belt,
            inserter=spec.inserter,
            pole=spec.pole,
            inserter_stack=spec.inserter_stack,
            bot_buffer_seconds=spec.bot_buffer_seconds,
            bot_output_limit=spec.bot_output_limit,
            aquilo_heat=spec.aquilo_heat,
        )
        try:
            lay = build_high_beacon_block(hb_spec, data)
        except HighBeaconError as exc:
            raise MoltenBusError(str(exc)) from exc
        lay.name = f"local_casting:{main_product}:{spec.beacons_per_machine}b"
        beacon_count = int(lay.info["beacons"])
        total_kw = float(lay.info["power_kw"])
    else:
        # 紧凑无插件塔就地铸造排：相同 5×5 铸造厂结构，省去南北插件塔排，流体总管紧贴走廊外侧
        mw, mh = m_obj.size
        pitch, bay_step, group_size, pole_bay_off, west_pole_off, east_pole_off = _row_geometry(
            FOUNDRY, mw, len(fl_in), aquilo_heat=spec.aquilo_heat
        )
        mxs, bay_pole_xs = _compute_machine_positions(n_machines, mw, pitch, bay_step, group_size, pole_bay_off, x0=0)

        my = 6
        y_n_belt = my - 2
        y_n_ins = my - 1
        y_s_ins = my + mh
        y_s_belt = my + mh + 1

        lay = Layout(name=f"local_casting:{main_product}:0b")
        for mx in mxs:
            lay.place(
                data,
                FOUNDRY,
                mx,
                my,
                N,
                recipe=recipe_name,
                modules=list(m_mods) if m_mods else None,
                role="casting-foundry",
            )

        north_cols, south_cols = _free_machine_cols(FOUNDRY, mw, len(fl_in), len(fl_out))
        x_content_west = mxs[0] + west_pole_off
        x_content_east = mxs[-1] + mw + east_pole_off + 2
        port_belt_info: list[tuple[Port, str, float]] = []
        per_m_in_rates: list[tuple[str, float, int]] = []
        per_m_out_rates: list[tuple[str, float, int]] = []

        if spec.feeding == "bot":
            req_map = {
                item: max(int(math.ceil(2 * amt)), int(math.ceil(crafts_per_m * amt * spec.bot_buffer_seconds)))
                for item, amt in so_in
            }
            out_limit = spec.bot_output_limit
            if out_limit is None:
                stack = data.items[main_product].stack_size if main_product in data.items else 50
                out_limit = max(stack * 2, int(math.ceil(out_per_m * 30.0)))
            lcond = (main_product, "<", int(out_limit))
            if spec.aquilo_heat:
                # Aquilo 0 塔 Bot 模式：全部蓝红箱放北走廊（0 流体口），南走廊完全留空做热管主干
                for mx in mxs:
                    if so_in:
                        lay.place(
                            data,
                            "requester-chest",
                            mx + north_cols[0],
                            y_n_belt,
                            N,
                            req=dict(req_map),
                            trash_unreq=True,
                            role="bot-in",
                        )
                        lay.place(data, ins_name, mx + north_cols[0], y_n_ins, N, role="in")
                    if so_out:
                        lay.place(data, ins_name, mx + north_cols[-1], y_n_ins, S, lcond=lcond, role="out")
                        lay.place(data, "passive-provider-chest", mx + north_cols[-1], y_n_belt, N, role="bot-out")
                if so_in:
                    per_m_in_rates.append(("固体辅料", sum(crafts_per_m * a for _, a in so_in), 1))
                if so_out:
                    per_m_out_rates.append((main_product, out_per_m, 1))
            else:
                for mx in mxs:
                    if so_in:
                        lay.place(
                            data,
                            "requester-chest",
                            mx + north_cols[0],
                            y_n_belt,
                            N,
                            req=dict(req_map),
                            trash_unreq=True,
                            role="bot-in",
                        )
                        lay.place(data, ins_name, mx + north_cols[0], y_n_ins, N, role="in")
                    if so_out:
                        lay.place(data, ins_name, mx + south_cols[0], y_s_ins, N, lcond=lcond, role="out")
                        lay.place(data, "passive-provider-chest", mx + south_cols[0], y_s_belt, N, role="bot-out")
                        if len(south_cols) >= 2:
                            lay.place(data, ins_name, mx + south_cols[-1], y_s_ins, N, lcond=lcond, role="out")
                            lay.place(data, "passive-provider-chest", mx + south_cols[-1], y_s_belt, N, role="bot-out")
                if so_in:
                    per_m_in_rates.append(("固体辅料", sum(crafts_per_m * a for _, a in so_in), 1))
                if so_out:
                    per_m_out_rates.append((main_product, out_per_m, 2 if len(south_cols) >= 2 else 1))
        else:
            belt = spec.belt
            ug_main = data.underground_for(belt)
            out_items = [nm for nm, _ in so_out]
            out_rate = sum(gross.get(nm, 0.0) * total_crafts_s for nm in out_items)
            if spec.aquilo_heat:
                # Aquilo 0 塔 Belt 模式：北走廊无流体口，单输出走北直带（带热管缝）或有辅料时走北编织带，南走廊全空做热管主干
                gap_xs_n = _aquilo_heat_gap_xs(mxs, mw, [])
                if so_in and so_out:
                    if len(so_in) > 2:
                        raise MoltenBusError(f"无塔铸造块最多 2 种固体辅料，{recipe_name} 需要 {len(so_in)} 种")
                    try:
                        belt_alt, ug_alt = _resolve_secondary_ug(belt, data)
                    except HighBeaconError as exc:
                        raise MoltenBusError(str(exc)) from exc
                    x_w_start = ((mxs[0] - 6) // 4) * 4
                    x_w_end = ((mxs[-1] + mw + 7) // 4) * 4
                    x_a_conn, x_b_out = _place_belt_weave(
                        lay,
                        data,
                        y_n_belt,
                        x_w_start,
                        x_w_end,
                        belt_alt,
                        ug_alt,
                        belt,
                        ug_main,
                        belt_a_is_input=True,
                        belt_b_is_output=True,
                    )
                    n_pb = len(lay.ports)
                    _place_west_solid_entry(lay, data, belt_alt, so_in, x_a_conn, y_n_belt, S, total_crafts_s, "in")
                    for p in lay.ports[n_pb:]:
                        port_belt_info.append((p, belt_alt, 0.5 if len(so_in) == 2 else 1.0))
                    for mx in mxs:
                        c_in, c_out = _pick_weave_cols(north_cols, mx, x_w_start, prefer_adjacent=True)
                        lay.place(data, ins_name, mx + c_in, y_n_ins, N, role="in")
                        lay.place(data, ins_name, mx + c_out, y_n_ins, S, role="out")
                    p_out = Port(kind="out", name="out", items=out_items, x=x_b_out, y=y_n_belt, d=E, rate=out_rate)
                    lay.ports.append(p_out)
                    port_belt_info.append((p_out, belt, 1.0))
                    x_content_west = min(x_content_west, x_a_conn - (1 if len(so_in) == 2 else 0))
                    x_content_east = max(x_content_east, x_b_out + 1)
                    per_m_in_rates.append(("固体辅料", sum(crafts_per_m * a for _, a in so_in), 1))
                    per_m_out_rates.append((main_product, out_per_m, 1))
                elif so_out:
                    x_out_end = mxs[-1] + mw
                    _place_belt_with_heat_gaps(lay, data, belt, mxs[0] + north_cols[0], x_out_end, y_n_belt, gap_xs_n, "out")
                    for mx in mxs:
                        lay.place(data, ins_name, mx + north_cols[0], y_n_ins, S, role="out")
                    p_out = Port(kind="out", name="out", items=out_items, x=x_out_end, y=y_n_belt, d=E, rate=out_rate)
                    lay.ports.append(p_out)
                    port_belt_info.append((p_out, belt, 1.0))
                    x_content_east = max(x_content_east, x_out_end + 1)
                    per_m_out_rates.append((main_product, out_per_m, 1))
            else:
                if so_in:
                    if len(so_in) > 2:
                        raise MoltenBusError(f"无塔铸造块最多 2 种固体辅料，{recipe_name} 需要 {len(so_in)} 种")
                    x_n_join = mxs[0] - 1
                    n_pb = len(lay.ports)
                    _place_west_solid_entry(lay, data, belt, so_in, x_n_join, y_n_belt, S, total_crafts_s, "in")
                    for p in lay.ports[n_pb:]:
                        port_belt_info.append((p, belt, 0.5 if len(so_in) == 2 else 1.0))
                    lay.belt_line(data, belt, [(x, y_n_belt) for x in range(x_n_join + 1, mxs[-1] + mw)], E, role="in")
                    for mx in mxs:
                        lay.place(data, ins_name, mx + north_cols[0], y_n_ins, N, role="in")
                        if len(north_cols) >= 2:
                            lay.place(data, ins_name, mx + north_cols[-1], y_n_ins, N, role="in")
                    x_content_west = min(x_content_west, x_n_join - (1 if len(so_in) == 2 else 0))
                    per_m_in_rates.append(("固体辅料", sum(crafts_per_m * a for _, a in so_in), 2 if len(north_cols) >= 2 else 1))
                if so_out:
                    x_out_end = mxs[-1] + mw
                    lay.belt_line(
                        data, belt, [(x, y_s_belt) for x in range(mxs[0] + south_cols[0], x_out_end + 1)], E, role="out"
                    )
                    for mx in mxs:
                        lay.place(data, ins_name, mx + south_cols[0], y_s_ins, N, role="out")
                        if len(south_cols) >= 2:
                            lay.place(data, ins_name, mx + south_cols[-1], y_s_ins, N, role="out")
                    p_out = Port(kind="out", name="out", items=out_items, x=x_out_end, y=y_s_belt, d=E, rate=out_rate)
                    lay.ports.append(p_out)
                    port_belt_info.append((p_out, belt, 1.0))
                    x_content_east = max(x_content_east, x_out_end + 1)
                    per_m_out_rates.append((main_product, out_per_m, 2 if len(south_cols) >= 2 else 1))

        if fl_in or fl_out:
            _place_fluid_manifolds(
                lay,
                data,
                FOUNDRY,
                mxs,
                my,
                mh,
                my - 5,
                my + mh + 2,
                False,
                fl_in,
                fl_out,
                total_crafts_s,
                ef.productivity,
                recipe_name,
                x_port_west=x_content_west,
                x_port_east=x_content_east,
                aquilo_heat=spec.aquilo_heat,
            )

        pole_sy = my + 1
        if spec.pole == "substation":
            sx_west = mxs[0] + west_pole_off
            sx_east = mxs[-1] + mw + east_pole_off
            occ = lay.occupancy()
            for sx in [sx_west, *bay_pole_xs, sx_east]:
                if all((sx + dx, pole_sy + dy) not in occ for dx in range(2) for dy in range(2)):
                    lay.place(data, "substation", sx, pole_sy, N, role="power")
                    occ = lay.occupancy()
        ensure_connected_power(lay, data, spec.pole)
        pw_rep = check_power(lay, data)
        if not pw_rep.ok:
            raise MoltenBusError(
                f"电线杆 {spec.pole} 无法为铸造块提供单连通全覆盖供电"
                f"（未供电 {len(pw_rep.unpowered)} 处，电网分量 {pw_rep.components}），请改用 substation 或 medium-electric-pole"
            )

        if spec.aquilo_heat:
            lay = add_heat_pipes(lay, data)
            if lay.info.get("unheated", 0) != 0 or lay.info.get("heat_components", 0) > 1:
                raise MoltenBusError(
                    f"Aquilo 铸造块防冻热网未闭合（unheated={lay.info.get('unheated')}, "
                    f"heat_components={lay.info.get('heat_components')}）"
                )

        _append_solid_throughput_warnings(
            lay,
            data,
            port_belt_info,
            ins_name=ins_name,
            ins_stack=spec.inserter_stack,
            per_m_in_rates=per_m_in_rates,
            per_m_out_rates=per_m_out_rates,
        )

        lay = _normalize_layout(lay)
        beacon_count = 0
        machines_kw = n_machines * (m_obj.power_w or 0.0) * ef.power_mult / 1000.0
        total_kw = round(machines_kw + _calc_aux_power_kw(lay, data), 2)

    inputs_s = {a.name: round(a.amount * total_crafts_s, 6) for a in r_obj.ingredients}
    outputs_s = {k: round(v * total_crafts_s, 6) for k, v in sorted(gross.items())}
    molten_in_s = {fl: round(amt * total_crafts_s, 6) for fl, amt in fl_in if fl in MOLTEN_FLUIDS}
    fluid_in_s = {fl: round(amt * total_crafts_s, 6) for fl, amt in fl_in}
    solid_in_s = {it: round(amt * total_crafts_s, 6) for it, amt in so_in}
    molten_per_unit = {fl: round(val / product_rate, 6) for fl, val in molten_in_s.items()}

    w, h = lay.size()
    lay.info.update(
        {
            "kind": "local_casting",
            "product": main_product,
            "recipe": recipe_name,
            "machine": FOUNDRY,
            "machines": n_machines,
            "beacons_per_machine": spec.beacons_per_machine,
            "beacons": beacon_count,
            "feeding": spec.feeding,
            "machine_modules": list(m_mods),
            "beacon_modules": list(b_mods),
            "speed_mult": round(ef.speed_mult, 6),
            "productivity_mult": round(ef.out_mult, 6),
            "rate": round(product_rate, 6),
            "molten_inputs": molten_in_s,
            "fluid_inputs": fluid_in_s,
            "solid_inputs": solid_in_s,
            "inputs": inputs_s,
            "outputs": outputs_s,
            "mass_balance": {
                "crafts_per_s": round(total_crafts_s, 6),
                "product": main_product,
                "product_out_per_s": round(product_rate, 6),
                "molten_per_product": molten_per_unit,
                "inputs_per_s": inputs_s,
                "outputs_per_s": outputs_s,
            },
            "power_kw": total_kw,
            "width": w,
            "height": h,
        }
    )
    if spec.beacons_per_machine >= 4:
        trans = BEACON_DIST_EFF * data.beacon_profile(spec.beacons_per_machine)
        lay.info["transmission_factor"] = round(trans, 6)
        lay.info["total_transmission"] = round(spec.beacons_per_machine * trans, 6)
        lay.info["beacons_power_kw"] = round(beacon_count * BEACON_KW, 2)
    return lay
