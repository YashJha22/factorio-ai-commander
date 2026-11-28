"""直插（机器之间用机械臂直接传递）模板。

绿色电路板 3:2（一个单元 19 行，自上而下）：
    铜线机 | 臂行(朝北) | 电路机 | 臂行(朝南) | 铜线机 | 臂行(朝北) | 电路机 | 臂行(朝南) | 铜线机
    列：0 铜板带(向南) | 1 铜线机取铜臂/电线杆 | 2-4 组装机 | 5 电路机取铁臂、出料长臂、电线杆 | 6 铁板带(向南) | 7 成品带(向北)
  每台电路机上下各一台铜线机，三格宽的臂行里放三只机械臂；中间那台铜线机同时供上下两台电路机。
  成品由长臂从电路机越过铁板带放到第 7 列，所以成品带只有一侧车道有货，单条带上限是半条带的速率。

钢板 1:1（石炉/钢炉，每座 2 行，两座一组后空一行放电线杆）：
    0 矿+煤带(向北) | 1 臂 | 2-3 熔炉(铁) | 4 直插臂 | 5-6 熔炉(钢) | 7 出料臂/长臂 | 8 成品带(向北) | 9 煤带(向北)
  第一座炼铁、第二座把 5 块铁板炼成 1 块钢板：铁板炉 3.2 秒 1 块，钢 16 秒用 5 块，正好 1:1。
  钢炉的燃料由第 7 列的长臂从第 9 列煤带取。
"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field

from server.rules.gamedata import BEACON, GameData, bundled
from server.geometry.templates.base import N, S, W, E, Layout, Port

UNIT_ROWS = 19


def _single_tile_pole(pole: str, data: GameData) -> str:
    """直插模板电杆槽位仅 1×1，遇到 2×2 大电杆/变电站自动改用 1×1 中电杆或小电杆避免碰撞。"""
    if data.size_of(pole) == (1, 1):
        return pole
    return "medium-electric-pole" if "medium-electric-pole" in data.poles else "small-electric-pole"


class GreenCircuitSpec(BaseModel):
    circuit_machines: int = Field(ge=2, description="电路机台数，按 2 的倍数向上取整（每单元 2 台）")
    assembler: str = "assembling-machine-2"
    belt: str = "transport-belt"
    inserter: str = "inserter"
    long_inserter: str = "long-handed-inserter"
    pole: str = "small-electric-pole"
    inserter_stack: int = 1
    modules: list[str] = Field(default_factory=list)
    max_height: int = Field(default=64, ge=28, description="单列超限时自动横向折行成多列并排（保持 3 个统一北向接口）")


def circuits_machines_for(rate: float, assembler: str = "assembling-machine-2", data: GameData | None = None,
                          modules: list[str] | None = None) -> int:
    data = data or bundled()
    slots = data.machines[assembler].module_slots
    cmods = [m for m in (modules or []) if data.module_fits(m, assembler, "electronic-circuit")][:slots] if slots > 0 else []
    ef = data.effect(cmods or None, assembler, "electronic-circuit") if cmods else data.effect(None)
    per = data.machines[assembler].speed * ef.speed_mult / data.recipes["electronic-circuit"].time * ef.out_mult
    n = math.ceil(rate / per - 1e-9)
    return n + (n % 2)


def build_green_circuit(spec: GreenCircuitSpec, data: GameData | None = None) -> Layout:
    data = data or bundled()
    li = data.inserter_of(spec.long_inserter)
    ni = data.inserter_of(spec.inserter)
    if li is None or ni is None or li.reach != 2 or ni.reach != 1:
        raise ValueError("inserter 必须是近端机械臂、long_inserter 必须是长臂（越过铁板带放料）")
    units = math.ceil(spec.circuit_machines / 2)
    lay = Layout(name="direct:electronic-circuit")
    asm = spec.assembler
    pole = _single_tile_pole(spec.pole, data)
    slots = data.machines[asm].module_slots
    cable_mods = [m for m in spec.modules if data.module_fits(m, asm, "copper-cable")][:slots] if slots > 0 else []
    circ_mods = [m for m in spec.modules if data.module_fits(m, asm, "electronic-circuit")][:slots] if slots > 0 else []
    top = 1
    single_h = top + units * UNIT_ROWS
    folded = single_h > spec.max_height and units > 1
    if not folded:
        last = top + units * UNIT_ROWS - 1
        for u in range(units):
            b = top + u * UNIT_ROWS
            cables = [b, b + 8, b + 16]
            circuits = [b + 4, b + 12]
            for i, r in enumerate(cables):
                lay.place(data, asm, 2, r, recipe="copper-cable", modules=cable_mods or None)
                lay.place(data, spec.inserter, 1, r, W)                     # 从铜板带（西）取
                lay.place(data, pole, 1, r + 1, role="power")
                if i < 2:
                    lay.place(data, pole, 5, r + 2, role="power")           # 覆盖下方朝北臂行的第 4 列
            for r in circuits:
                lay.place(data, asm, 2, r, recipe="electronic-circuit", modules=circ_mods or None)
                lay.place(data, spec.inserter, 5, r, E)                     # 从铁板带（东）取
                lay.place(data, spec.long_inserter, 5, r + 1, W)            # 从电路机（西 2 格）取，放到第 7 列
                lay.place(data, pole, 5, r + 2, role="power")
                lay.place(data, pole, 1, r + 1, role="power")
            for r, d in ((b + 3, N), (b + 7, S), (b + 11, N), (b + 15, S)):
                for x in (2, 3, 4):
                    lay.place(data, spec.inserter, x, r, d)                 # 朝北：从北边铜线机取放进南边电路机
        copper_end = last - 2                                               # 最后一台铜线机的取料行
        lay.belt_line(data, spec.belt, [(0, y) for y in range(0, copper_end + 1)], S, role="in")
        iron_end = top + (units - 1) * UNIT_ROWS + 12
        lay.belt_line(data, spec.belt, [(6, y) for y in range(0, iron_end + 1)], S, role="in")
        out_end = iron_end + 1
        lay.belt_line(data, spec.belt, [(7, y) for y in range(out_end, -1, -1)], N, role="out")
        copper_port_x, iron_port_x, out_port_x, total_width = 0, 6, 7, 8
        cols_n = 1
    else:
        # 超过 max_height 自动横向折行：y=0..7 为无交叉北向分配/汇流歧管，各子列自 y=8 起并行排列
        ug = data.underground_for(spec.belt)
        spl = data.splitter_for(spec.belt)
        y_body = 8
        max_u = max(1, (spec.max_height - y_body) // UNIT_ROWS)
        cols_n = math.ceil(units / max_u)
        col_units = [units // cols_n + (1 if c < units % cols_n else 0) for c in range(cols_n)]
        out_col = 8 * (cols_n - 1) + 7

        # 1) 铜板歧管（y=0..3，地下带 dy=5 从 y=3 跨过铁板与成品条到 y=8）
        lay.place(data, spec.belt, 0, 0, S, role="in")
        lay.place(data, spec.belt, 0, 1, E, role="in")
        for c in range(cols_n):
            ox = 8 * c
            if c < cols_n - 1:
                if c > 0:
                    lay.place(data, spec.belt, ox, 1, E, role="in")
                lay.place(data, spl, ox + 1, 1, E, role="in")
                if c == 0:
                    # 跳越 col 0 的铁板竖落列 (3, 1)
                    lay.place(data, ug, 2, 1, E, ug="input", role="in")
                    lay.place(data, ug, 4, 1, E, ug="output", role="in")
                    lay.belt_line(data, spec.belt, [(x, 1) for x in range(5, 8)], E, role="in")
                else:
                    lay.belt_line(data, spec.belt, [(x, 1) for x in range(ox + 2, ox + 8)], E, role="in")
                lay.place(data, spec.belt, ox + 2, 2, S, role="in")
                lay.belt_line(data, spec.belt, [(ox + 2, 3), (ox + 1, 3)], W, role="in")
                lay.place(data, ug, ox, 3, S, ug="input", role="in")
            else:
                lay.belt_line(data, spec.belt, [(ox, 1), (ox, 2)], S, role="in")
                lay.place(data, ug, ox, 3, S, ug="input", role="in")

        # 2) 铁板歧管（y=0..6，地下带 dy=2 从 y=6 跨过 y=7 成品汇流条到 y=8）
        lay.belt_line(data, spec.belt, [(3, y) for y in range(0, 4)], S, role="in")
        lay.place(data, spec.belt, 3, 4, E, role="in")
        for c in range(cols_n):
            ox = 8 * c
            if c < cols_n - 1:
                lay.place(data, spl, ox + 4, 4, E, role="in")
                lay.belt_line(data, spec.belt, [(x, 4) for x in range(ox + 5, ox + 12)], E, role="in")
                lay.place(data, spec.belt, ox + 5, 5, E, role="in")
                lay.place(data, spec.belt, ox + 6, 5, S, role="in")
                lay.place(data, ug, ox + 6, 6, S, ug="input", role="in")
            else:
                lay.belt_line(data, spec.belt, [(ox + 4, 4), (ox + 5, 4)], E, role="in")
                lay.belt_line(data, spec.belt, [(ox + 6, 4), (ox + 6, 5)], S, role="in")
                lay.place(data, ug, ox + 6, 6, S, ug="input", role="in")

        # 3) 成品汇流条（y=7 向东合流，经最东列 out_col 笔直向北出端口）
        lay.belt_line(data, spec.belt, [(x, 7) for x in range(7, out_col)], E, role="out")
        lay.belt_line(data, spec.belt, [(out_col, y) for y in range(7, -1, -1)], N, role="out")
        # 3b) 北向电网桥接杆：将 y_body+1=9 的主体电网经空位 (1, 5) 接到北沿 (1, 0)，确保总线走廊单电网联通
        lay.place(data, pole, 1, 5, role="power")
        lay.place(data, pole, 1, 0, role="power")

        # 4) 各子列主体（自 y_body=8 起，相邻列电杆间距 4 <= 7.5 自动全联通）
        for c, cu in enumerate(col_units):
            ox = 8 * c
            last_c = y_body + cu * UNIT_ROWS - 1
            for u in range(cu):
                b = y_body + u * UNIT_ROWS
                cables = [b, b + 8, b + 16]
                circuits = [b + 4, b + 12]
                for i, r in enumerate(cables):
                    lay.place(data, asm, ox + 2, r, recipe="copper-cable", modules=cable_mods or None)
                    lay.place(data, spec.inserter, ox + 1, r, W)
                    lay.place(data, pole, ox + 1, r + 1, role="power")
                    if i < 2:
                        lay.place(data, pole, ox + 5, r + 2, role="power")
                for r in circuits:
                    lay.place(data, asm, ox + 2, r, recipe="electronic-circuit", modules=circ_mods or None)
                    lay.place(data, spec.inserter, ox + 5, r, E)
                    lay.place(data, spec.long_inserter, ox + 5, r + 1, W)
                    lay.place(data, pole, ox + 5, r + 2, role="power")
                    lay.place(data, pole, ox + 1, r + 1, role="power")
                for r, d in ((b + 3, N), (b + 7, S), (b + 11, N), (b + 15, S)):
                    for x in (ox + 2, ox + 3, ox + 4):
                        lay.place(data, spec.inserter, x, r, d)
            copper_end = last_c - 2
            lay.place(data, ug, ox, y_body, S, ug="output", role="in")
            lay.belt_line(data, spec.belt, [(ox, y) for y in range(y_body + 1, copper_end + 1)], S, role="in")
            iron_end = y_body + (cu - 1) * UNIT_ROWS + 12
            lay.place(data, ug, ox + 6, y_body, S, ug="output", role="in")
            lay.belt_line(data, spec.belt, [(ox + 6, y) for y in range(y_body + 1, iron_end + 1)], S, role="in")
            out_end = iron_end + 1
            lay.belt_line(data, spec.belt, [(ox + 7, y) for y in range(out_end, y_body - 1, -1)], N, role="out")

        copper_port_x, iron_port_x, out_port_x, total_width = 0, 3, out_col, 8 * cols_n

    r = data.recipes["electronic-circuit"]
    cable_r = data.recipes["copper-cable"]
    ef_c = data.effect(cable_mods or None, asm, "copper-cable") if cable_mods else data.effect(None)
    ef_g = data.effect(circ_mods or None, asm, "electronic-circuit") if circ_mods else data.effect(None)
    speed = data.machines[asm].speed
    per_craft = speed * ef_g.speed_mult / r.time
    per_machine = per_craft * ef_g.out_mult
    nominal = units * 2 * per_machine
    cable_out = next(p.amount for p in cable_r.products if p.name == "copper-cable") * ef_c.out_mult
    cable_in = next(a.amount for a in cable_r.ingredients if a.name == "copper-plate")
    cable_need = next(a.amount for a in r.ingredients if a.name == "copper-cable")
    iron_need = next(a.amount for a in r.ingredients if a.name == "iron-plate")
    cable_per = speed * ef_c.speed_mult / cable_r.time * cable_out
    cap = data.belts[spec.belt].items_per_s
    ins_cap = (data.inserter_of(spec.inserter) or data.inserters["inserter"]).items_per_s(spec.inserter_stack)
    out_cap = (data.inserter_of(spec.long_inserter) or data.inserters["long-handed-inserter"]).items_per_s(spec.inserter_stack)
    # 逐项找机械臂瓶颈（每项给出“能跑到满速的比例”，取最小）：
    # 1) 每台铜线机只有一只取铜臂；2) 直插臂：两端铜线机各经 3 只臂送出，中间那台被上下两台电路机分；
    # 3) 每台电路机一只取铁臂；4) 一只出料长臂。阶段二实机测得普通机械臂实际比这个估计快约 8%，所以是保守估计。
    cable_eff = min(cable_per, ins_cap * cable_out / cable_in)
    limits: dict[str, float] = {"取铜臂": cable_eff / cable_per}
    need = per_craft * cable_need
    edge = min(3 * ins_cap, cable_eff)
    supply = (edge * 2 + cable_eff) / 2
    limits["直插臂"] = supply / need
    limits["取铁臂"] = ins_cap / (per_craft * iron_need)
    limits["出料长臂"] = out_cap / per_machine
    names = {"取铜臂": f"取铜臂 {ins_cap:.2f}/s 只够铜线机出 {cable_eff:.2f}/{cable_per:g} 根每秒",
             "直插臂": f"直插臂只能给每台电路机 {supply:.2f}/{need:.2f} 铜线每秒",
             "取铁臂": f"取铁臂 {ins_cap:.2f}/s，电路机要 {per_craft * iron_need:g} 铁每秒",
             "出料长臂": f"出料长臂 {out_cap:.2f}/s，电路机出 {per_machine:g} 每秒"}
    for k, v in limits.items():
        if v < 1 - 1e-9:
            lay.warnings.append(f"{names[k]}（{v:.0%}）")
    factor = min(1.0, *limits.values())
    crafts_out = nominal * factor
    crafts_in = units * 2 * per_craft * factor
    copper = crafts_in * cable_need * cable_in / cable_out       # 计入铜线机产能插件后的铜板需求
    if factor < 1 - 1e-9:
        lay.warnings.append(f"按机械臂吞吐折算，实际产率约 {crafts_out:.2f}/s（满速 {nominal:g}/s），"
                            "换快速机械臂或研究机械臂容量可跑满")
    lay.ports += [
        Port(kind="in", name="copper", items=["copper-plate"], x=copper_port_x, y=0, d=S, rate=copper),
        Port(kind="in", name="iron", items=["iron-plate"], x=iron_port_x, y=0, d=S, rate=crafts_in * iron_need),
        Port(kind="out", name="out", items=["electronic-circuit"], x=out_port_x, y=0, d=N, rate=crafts_out),
    ]
    if crafts_out > cap / 2 + 1e-9:
        lay.warnings.append(f"成品只占一侧车道，{crafts_out:g}/s 超过 {cap / 2:g}/s，请拆成两个模块或升级传送带")
    if copper > cap + 1e-9:
        lay.warnings.append(f"铜板 {copper:g}/s 超过一条 {spec.belt}")
    lay.info = {"kind": "green_circuit_di", "circuit_machines": units * 2, "cable_machines": units * 3,
                "rate": crafts_out, "nominal_rate": nominal, "width": total_width, "columns": cols_n}
    return lay


class SteelSpec(BaseModel):
    pairs: int = Field(gt=0, description="炼铁炉+炼钢炉的组数")
    furnace: str = "stone-furnace"
    belt: str = "transport-belt"
    inserter: str = "inserter"
    long_inserter: str = "long-handed-inserter"
    pole: str = "small-electric-pole"
    fuel: str = "coal"
    inserter_stack: int = 1
    modules: list[str] = Field(default_factory=list)
    beacons: bool = False
    beacon_modules: list[str] = Field(default_factory=list)
    max_height: int = Field(default=64, ge=24, description="单列超限时自动横向折行并北向汇流")


def _build_electric_steel(spec: SteelSpec, data: GameData) -> Layout:
    """3×3 电炉直插炼钢（无煤带，支持插件与两侧外排插件塔）：
    无塔（11 列）：0 铁矿带 | 1 进料臂 | 2..4 铁炉 | 5 直插臂 | 6..8 钢炉 | 9 出料臂 | 10 钢板带
    带塔（17 列）：0..2 西插件塔 | 3 铁矿带 | 4 进料臂 | 5..7 铁炉 | 8 直插臂 | 9..11 钢炉 | 12 出料臂 | 13 钢板带 | 14..16 东插件塔
    每组铁炉与钢炉各恰好受 1 座外排插件塔覆盖，产能插件下铁炉产能略高于钢炉耗量，直插满速且双重省矿。"""
    m = data.machines[spec.furnace]
    use_b = bool(spec.beacons and spec.beacon_modules and data.can_beacon(spec.furnace))
    shift = 3 if use_b else 0
    c_bw = 0
    c_in, c_ins_in, c_iron, c_ins_mid, c_steel, c_ins_out, c_out = (
        shift, 1 + shift, 2 + shift, 5 + shift, 6 + shift, 9 + shift, 10 + shift
    )
    c_be = 11 + shift

    iron_mods = [mm for mm in spec.modules if data.module_fits(mm, spec.furnace, "iron-plate")] if m.module_slots > 0 else []
    steel_mods = [mm for mm in spec.modules if data.module_fits(mm, spec.furnace, "steel-plate")] if m.module_slots > 0 else []
    ef_iron = data.effect(iron_mods or None, spec.furnace, "iron-plate",
                          beacon_modules=spec.beacon_modules if use_b else None, beacons=1 if use_b else 0)
    ef_steel = data.effect(steel_mods or None, spec.furnace, "steel-plate",
                           beacon_modules=spec.beacon_modules if use_b else None, beacons=1 if use_b else 0)
    iron_r, steel_r = data.recipes["iron-plate"], data.recipes["steel-plate"]
    iron_out = m.speed * ef_iron.speed_mult / iron_r.time * ef_iron.out_mult
    steel_max = m.speed * ef_steel.speed_mult / steel_r.time
    steel_crafts = min(steel_max, iron_out / 5.0)
    steel_per = steel_crafts * ef_steel.out_mult
    ore_per = steel_crafts * 5.0 / ef_iron.out_mult
    ins_cap = (data.inserter_of(spec.inserter) or data.inserters["inserter"]).items_per_s(spec.inserter_stack)
    double_in = ore_per > ins_cap - 1e-9
    double_mid = steel_crafts * 5.0 > ins_cap - 1e-9
    double_out = steel_per > ins_cap - 1e-9

    b_ys = ([1] if spec.pairs < 3 else [1 + 3 * g + 3 for g in range(0, spec.pairs, 3)]) if use_b else []
    bottom = max(1 + spec.pairs * 3, max((by + 3 for by in b_ys), default=0))
    pole = _single_tile_pole(spec.pole, data)
    lay = Layout(name="direct:steel-plate")
    last_pole = -10
    for k in range(spec.pairs):
        r = 1 + 3 * k
        lay.place(data, spec.furnace, c_iron, r, smelts="iron-plate", modules=list(iron_mods) if iron_mods else None)
        lay.place(data, spec.furnace, c_steel, r, smelts="steel-plate", modules=list(steel_mods) if steel_mods else None)
        lay.place(data, spec.inserter, c_ins_in, r, W)
        lay.place(data, spec.inserter, c_ins_mid, r, W)
        lay.place(data, spec.inserter, c_ins_out, r, W)
        if double_in:
            lay.place(data, spec.inserter, c_ins_in, r + 2, W)
        if double_mid:
            lay.place(data, spec.inserter, c_ins_mid, r + 2, W)
        if double_out:
            lay.place(data, spec.inserter, c_ins_out, r + 2, W)
        if k % 2 == 0 or ((double_in or double_mid or double_out) and k == spec.pairs - 1):
            lay.place(data, pole, c_ins_in, r + 1, role="power")
            lay.place(data, pole, c_ins_mid, r + 1, role="power")
            lay.place(data, pole, c_ins_out, r + 1, role="power")
            last_pole = r + 1
    for by in b_ys:
        lay.place(data, BEACON, c_bw, by, N, modules=list(spec.beacon_modules), role="beacon")
        lay.place(data, BEACON, c_be, by, N, modules=list(spec.beacon_modules), role="beacon")
    if b_ys and b_ys[-1] + 1 > last_pole + 2:
        yp = last_pole
        while yp < b_ys[-1] + 1:
            yp = min(b_ys[-1] + 1, yp + 6)
            lay.place(data, pole, c_ins_in, yp, role="power")
            lay.place(data, pole, c_ins_out, yp, role="power")
    last_out = 1 + (spec.pairs - 1) * 3 + (2 if double_out else 0)
    lay.belt_line(data, spec.belt, [(c_in, yy) for yy in range(1, bottom + 1)], N, role="in")
    lay.belt_line(data, spec.belt, [(c_out, yy) for yy in range(0, last_out + 1)], N, role="out")
    out_rate = spec.pairs * steel_per
    ore_rate = spec.pairs * ore_per
    lay.ports += [
        Port(kind="in", name="ore", items=["iron-ore"], x=c_in, y=bottom, d=N, external=True, rate=ore_rate),
        Port(kind="out", name="out", items=["steel-plate"], x=c_out, y=0, d=N, rate=out_rate),
    ]
    cap = data.belts[spec.belt].items_per_s
    if ore_rate > cap + 1e-9:
        lay.warnings.append(f"铁矿 {ore_rate:g}/s 超过一条 {spec.belt}（{cap:g}/s）")
    if out_rate > cap + 1e-9:
        lay.warnings.append(f"钢板 {out_rate:g}/s 超过一条 {spec.belt}（{cap:g}/s）")
    lay.info = {"kind": "steel_di", "pairs": spec.pairs, "rate": out_rate,
                "width": 11 + (6 if use_b else 0), "beacons": 2 * len(b_ys)}
    return lay


def _bridge_bay_poles(
    lay: Layout,
    bay_poles: list[list[tuple[int, int]]],
    pole: str,
    data: GameData,
    bridge_y: int,
    occ: dict[tuple[int, int], int],
) -> None:
    """若相邻子列电杆未直接联通，沿 y=bridge_y 空位补桥接电杆使整块保持单电网。"""
    wire = data.poles[pole].wire_distance
    for i in range(len(bay_poles) - 1):
        ps_a, ps_b = bay_poles[i], bay_poles[i + 1]
        if not ps_a or not ps_b:
            continue
        if min(math.dist(a, b) for a in ps_a for b in ps_b) <= wire - 1e-6:
            continue
        pa = min(ps_a, key=lambda p: (abs(p[1] - bridge_y), -p[0]))
        pb = min(ps_b, key=lambda p: (abs(p[1] - bridge_y), p[0]))
        max_dx_a = math.sqrt(max(0.0, (wire - 0.2) ** 2 - (pa[1] - bridge_y) ** 2))
        cur_p: tuple[int, int] = pa
        while math.dist(cur_p, pb) > wire - 1e-6:
            dy = abs(cur_p[1] - bridge_y)
            if dy >= wire - 0.1:
                break
            reach_x = int(math.floor(math.sqrt((wire - 0.15) ** 2 - dy * dy)))
            target_x = min(pb[0], cur_p[0] + reach_x)
            lo_x = cur_p[0] + 1 if cur_p[1] == bridge_y else max(0, int(math.ceil(pa[0] - max_dx_a)))
            placed_x = None
            for x in range(target_x, lo_x - 1, -1):
                if (x, bridge_y) not in occ and math.dist(cur_p, (x, bridge_y)) <= wire - 1e-6:
                    placed_x = x
                    break
            if placed_x is None:
                break
            lay.place(data, pole, placed_x, bridge_y, role="power")
            occ[(placed_x, bridge_y)] = len(lay.entities) - 1
            cur_p = (placed_x, bridge_y)


def _fold_parallel_bays(
    sub_layouts: list[Layout],
    belt: str,
    pole: str,
    data: GameData,
    *,
    name: str,
    product: str,
    info_base: dict[str, object],
) -> Layout:
    """将多个垂直子列并排折行：顶部 y=0..1 向东汇流为单一北向输出口，底侧外部进料口保留独立命名，并桥接跨列电网。"""
    lay = Layout(name=name)
    y_off = 2
    ox = 0
    out_xs: list[int] = []
    total_out = 0.0
    bay_poles: list[list[tuple[int, int]]] = []
    for idx, sub in enumerate(sub_layouts):
        w_s, _ = sub.size()
        moved = sub.moved(ox, y_off)
        lay.entities.extend(moved.entities)
        poles_here = [(e.x, e.y) for e in moved.entities if e.name in data.poles]
        bay_poles.append(poles_here)
        for p in moved.ports:
            if p.kind == "out":
                out_xs.append(p.x)
                total_out += p.rate
            else:
                pname = p.name if idx == 0 else f"{p.name}_{idx + 1}"
                lay.ports.append(p.model_copy(update={"name": pname}))
        ox += w_s
    # 顶部 y=1 输出汇流条：各子列 (out_x, 2) N 向东合流至最东列 (out_xs[-1], 0) N
    last_x = out_xs[-1]
    lay.belt_line(data, belt, [(x, 1) for x in range(out_xs[0], last_x)], E, role="out")
    lay.belt_line(data, belt, [(last_x, 1), (last_x, 0)], N, role="out")
    # 跨列电网桥接（y=0 除 last_x 外全空）
    occ = lay.occupancy()
    _bridge_bay_poles(lay, bay_poles, pole, data, 0, occ)
    lay.ports.append(Port(kind="out", name="out", items=[product], x=last_x, y=0, d=N, rate=total_out))
    cap = data.belts[belt].items_per_s
    if total_out > cap + 1e-9:
        lay.warnings.append(f"{product} {total_out:g}/s 超过一条 {belt}（{cap:g}/s）")
    lay.info = {**info_base, "rate": total_out, "width": ox, "columns": len(sub_layouts)}
    return lay


def build_steel(spec: SteelSpec, data: GameData | None = None) -> Layout:
    data = data or bundled()
    pole = _single_tile_pole(spec.pole, data)
    m = data.machines[spec.furnace]
    is_elec = m.size == (3, 3) and m.energy == "electric"
    # 估算单列高度；超过 max_height 自动横向折行成多列并排
    est_h = (1 + spec.pairs * 3 + (3 if spec.beacons else 0)) if is_elec else (1 + spec.pairs * 2 + math.ceil(spec.pairs / 2))
    if est_h > spec.max_height and spec.pairs > 1:
        per_col = max(1, (spec.max_height - 6) // 3) if is_elec else max(2, int((spec.max_height - 4) / 2.5))
        cols = math.ceil(spec.pairs / per_col)
        counts = [spec.pairs // cols + (1 if i < spec.pairs % cols else 0) for i in range(cols)]
        subs = [
            (_build_electric_steel(spec.model_copy(update={"pairs": n, "max_height": 10**6}), data)
             if is_elec else build_steel(spec.model_copy(update={"pairs": n, "max_height": 10**6}), data))
            for n in counts
        ]
        return _fold_parallel_bays(
            subs, spec.belt, pole, data,
            name="direct:steel-plate", product="steel-plate",
            info_base={"kind": "steel_di", "pairs": spec.pairs,
                       "beacons": sum(int(s.info.get("beacons", 0)) for s in subs)},
        )
    if is_elec:
        return _build_electric_steel(spec, data)
    if m.size != (2, 2) or m.energy != "burner":
        raise ValueError("钢板直插模板支持 2x2 烧煤熔炉（石炉/钢炉）与 3x3 电炉")
    lay = Layout(name="direct:steel-plate")
    rows: list[int] = []
    y = 1
    for k in range(spec.pairs):
        rows.append(y)
        y += 2
        if k % 2 == 0:
            # 电线杆行夹在第 k、k+1 组之间，上下各覆盖一组（供电半径 2.5 格）
            for x in (1, 4, 7):
                lay.place(data, pole, x, y, role="power")
            y += 1
    bottom = y
    for r in rows:
        lay.place(data, spec.furnace, 2, r, smelts="iron-plate")
        lay.place(data, spec.furnace, 5, r, smelts="steel-plate")
        lay.place(data, spec.inserter, 1, r, W)             # 矿+煤 -> 炼铁炉
        lay.place(data, spec.inserter, 4, r, W)             # 炼铁炉 -> 炼钢炉
        lay.place(data, spec.inserter, 7, r, W)             # 炼钢炉 -> 成品带
        lay.place(data, spec.long_inserter, 7, r + 1, E)    # 煤带(第 9 列) -> 炼钢炉(第 5 列)
    lay.belt_line(data, spec.belt, [(0, yy) for yy in range(rows[0], bottom + 1)], N, role="in")
    lay.belt_line(data, spec.belt, [(9, yy) for yy in range(rows[0], bottom + 1)], N, role="in")
    lay.belt_line(data, spec.belt, [(8, yy) for yy in range(0, rows[-1] + 1)], N, role="out")
    iron_r = data.recipes["iron-plate"]
    steel_r = data.recipes["steel-plate"]
    iron_per = m.speed / iron_r.time
    steel_per = m.speed / steel_r.time
    fuel = (m.power_w or 0) / data.fuel_values[spec.fuel]
    lay.ports += [
        Port(kind="in", name="ore", items=["iron-ore", spec.fuel], x=0, y=bottom, d=N, external=True,
             rate=spec.pairs * (iron_per + fuel),
             split={"iron-ore": spec.pairs * iron_per, spec.fuel: spec.pairs * fuel}),
        Port(kind="in", name="fuel", items=[spec.fuel], x=9, y=bottom, d=N, rate=spec.pairs * fuel, external=True),
        Port(kind="out", name="out", items=["steel-plate"], x=8, y=0, d=N, rate=spec.pairs * steel_per),
    ]
    if abs(iron_per - steel_per * 5) > 1e-9:
        lay.warnings.append(f"铁板 {iron_per:g}/s 与炼钢需求 {steel_per * 5:g}/s 不是 1:1")
    lay.info = {"kind": "steel_di", "pairs": spec.pairs, "rate": spec.pairs * steel_per, "width": 10}
    return lay
