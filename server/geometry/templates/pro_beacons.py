"""后期高密度 4~8 插件塔双排夹心阵模板（Factorio 2.1 `1.5/sqrt(n)` 递减公式精确校验）。

经典社区后期高密度夹心结构（自北向南）：
    - （可选）北侧流体输出/输入外总管（地下管道从机器口直接钻过走廊与北排插件塔）
    - 北排 3×3 插件塔（与机器间隔 2 格走廊，恰好落入 9×9 覆盖框内）
    - 北侧 2 格物流走廊（传送带 / 蓝箱 + 机械臂）
    - 中央机器排（3×3 / 4×4 / 5×5，按周期留 3~5 格变电站间确保单连通变电站网且不破坏插件塔相位）
    - 南侧 2 格物流走廊（机械臂 + 输出带/编织带 / 红箱）
    - 南排 3×3 插件塔（与机器间隔 2 格走廊，恰好落入 9×9 覆盖框内）
    - （可选）南侧流体输入/输出外总管（地下管道从机器口直接钻过走廊与南排插件塔）

支持 5 种后期主力建筑：
- `assembling-machine-3` (3×3)
- `electric-furnace` (3×3，按熔炉语义写 `smelts` 而非 `recipe`)
- `foundry` (5×5，+50% 内置产能)
- `electromagnetic-plant` (4×4，+50% 内置产能)
- `cryogenic-plant` (5×5，8 插件槽)

支持每台机器精确覆盖 4~8 座插件塔（默认 8 塔经典 1 格错位夹心阵；4 塔采用步距 6 错位双排），
同时支持 `belt`（含 3~6 固体原料时自动双档地下带周期-4 编织）与 `bot`（蓝箱请求 + 红箱无线限产）。
"""

from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, Field

from server.rules.gamedata import (
    BEACON,
    BEACON_DIST_EFF,
    BEACON_KW,
    BEACON_REACH,
    BEACON_SLOTS,
    GameData,
    bundled,
    bundled_space_age,
)
from server.geometry.templates.base import (
    E,
    INSERTERS,
    N,
    S,
    W,
    Entity,
    Issue,
    Layout,
    Port,
    Tile,
    check_power,
)
from server.geometry.templates.beacon import beacon_covers, beacons_covering, entity_effect
from server.geometry.templates.fluids import PIPE, PTG, PUMP, PUMP_KW, fluid_role
from server.geometry.templates.sa_machines import (
    CRYO,
    EMP,
    FOUNDRY,
    add_heat_pipes,
    ensure_connected_power,
)

SUPPORTED_MACHINES: tuple[str, ...] = (
    "assembling-machine-3",
    "electric-furnace",
    "foundry",
    "electromagnetic-plant",
    "cryogenic-plant",
)
SA_ONLY_MACHINES = frozenset({FOUNDRY, EMP, CRYO})
MAX_HIGH_BEACON_MACHINES = 64
PUMP_FLOW_PER_S = 1200.0  # Factorio 2.1 单泵最大额定流量 1200 fluid/s


class HighBeaconError(ValueError):
    """高密度插件塔夹心阵配置或约束错误。"""


class HighBeaconSpec(BaseModel):
    """4~8 插件塔双排夹心阵规格。"""

    recipe: str
    machine: str = "assembling-machine-3"
    machines: int | None = Field(default=None, gt=0, le=64)
    rate: float | None = Field(default=None, gt=0)
    target: str | None = None
    beacons_per_machine: int = Field(default=8, ge=4, le=8)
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


class MachineBeaconInfo(BaseModel):
    """单台机器实测插件塔覆盖与 2.1 递减效果明细。"""

    tile: Tile
    machine: str
    recipe: str
    beacons: int
    transmission_factor: float
    theoretical_factor: float
    total_transmission: float
    speed_mult: float
    productivity_mult: float
    power_mult: float
    crafting_speed: float
    throughput: float
    power_kw: float


class BeaconCoverageReport(BaseModel):
    """整块高密度插件塔阵列的精确覆盖与 2.1 效能校验报告。"""

    machines: list[MachineBeaconInfo] = Field(default_factory=list)
    issues: list[Issue] = Field(default_factory=list)
    machine_count: int = 0
    beacon_count: int = 0
    min_beacons: int = 0
    max_beacons: int = 0
    avg_beacons: float = 0.0
    uniform: bool = False
    total_throughput: float = 0.0
    total_inputs: dict[str, float] = Field(default_factory=dict)
    total_outputs: dict[str, float] = Field(default_factory=dict)
    machines_power_kw: float = 0.0
    beacons_power_kw: float = 0.0
    aux_power_kw: float = 0.0
    total_power_kw: float = 0.0

    @property
    def ok(self) -> bool:
        return not self.issues and self.machine_count > 0


# ---------------------------------------------------------------------------
# 几何与插件塔排布表（已对 N=1..64 全枚举验证每台机器精确命中 k_row ∈ {2,3,4} 座塔）
# ---------------------------------------------------------------------------

# (w, fl_in_count_for_emp, aquilo_heat) -> (pitch, bay_step, group_size, pole_bay_offset, west_pole_off, east_pole_off)
# bay_step 是跨变电站间时从上一台机器左上角到下一台机器左上角的步进
def _row_geometry(
    machine: str,
    w: int,
    n_fl_in: int,
    *,
    aquilo_heat: bool = False,
) -> tuple[int, int, int, int, int, int]:
    if aquilo_heat:
        # Aquilo 防冻模式：机器间保证留出热管纵贯通道，且 5×5 机器的 4~8 塔全部步距 >=4（含塔缝）
        if w == 3:
            # 2 格机间空位 + 4 格变电站间（两侧各留 1 格热管），周期 12 <= 18
            return (5, 7, 2, 1, -3, 1)
        if w == 4:
            if machine == EMP and n_fl_in >= 2:
                # 3 格机间（东管+热管+西管）+ 5 格变电站间（东管+热管+2格变电站+西管），周期 16 <= 18
                return (7, 9, 2, 2, -4, 2)
            if machine == EMP and n_fl_in == 1:
                # 2 格机间（热管+西管）+ 4 格变电站间（2格变电站+热管+西管），周期 14 <= 18
                return (6, 8, 2, 0, -4, 1)
            return (6, 8, 2, 1, -3, 1)
        if w == 5:
            # 3 格机间（含变电站时留 1 列直通热管），且 k_row ∈ {2,3,4} 全为步距 >=4（塔间有热管缝）
            return (8, 8, 2, 0, -3, 1)
        raise HighBeaconError(f"不支持机器宽度 w={w}（{machine}）")
    if w == 3:
        # 3×3 机器紧贴（pitch=3），每 4 台留 3 格变电站间（bay_step=6，跨距 15 <= 18）
        return (3, 6, 4, 0, -3, 1)
    if w == 4:
        # 4×4 电磁厂：无流体入时紧贴；1 流体入（西侧管）pitch=5；2 流体入（西/东管）pitch=6
        if machine == EMP and n_fl_in >= 2:
            return (6, 9, 2, 1, -4, 2)
        if machine == EMP and n_fl_in == 1:
            return (5, 8, 2, 0, -4, 1)
        return (4, 7, 3, 0, -3, 1)
    if w == 5:
        # 5×5 铸造厂/低温厂：pitch=6（1 格间隙），每 2 台留 4 格变电站间（bay_step=9，跨距 15 <= 18）
        return (6, 9, 2, 1, -3, 1)
    raise HighBeaconError(f"不支持机器宽度 w={w}（{machine}）")


# 每排目标覆盖数 k_row ∈ {2, 3, 4} 对应的 (beacon_stride, phase_offset_from_mx0)
_BEACON_ROW_RULE: dict[tuple[int, int], tuple[int, int]] = {
    (3, 2): (6, -2),
    (3, 3): (3, -3),
    (3, 4): (3, -4),
    (4, 2): (6, -3),
    (4, 3): (4, -3),
    (4, 4): (3, -4),
    (5, 2): (6, -1),
    (5, 3): (5, -4),
    (5, 4): (3, -4),
}

_BEACON_ROW_RULE_AQUILO: dict[tuple[int, int], tuple[int, int]] = {
    (3, 2): (6, -5),
    (3, 3): (4, -4),
    (3, 4): (3, -5),
    (4, 2): (6, -6),
    (4, 3): (4, -6),
    (4, 4): (3, -6),
    (5, 2): (6, -6),
    (5, 3): (4, -6),
    (5, 4): (4, -5),
}


def _split_row_beacons(beacons_per_machine: int) -> tuple[int, int]:
    """把每台机器 4~8 座插件塔分配到北排与南排（(k_north, k_south)）。"""
    if beacons_per_machine == 0:
        return (0, 0)
    if not (4 <= beacons_per_machine <= 8):
        raise HighBeaconError(f"高密度夹心阵每台机器仅支持 4~8 座插件塔（收到 {beacons_per_machine}）")
    k_south = beacons_per_machine // 2
    k_north = beacons_per_machine - k_south
    return (k_north, k_south)


def _compute_machine_positions(
    n: int,
    w: int,
    pitch: int,
    bay_step: int,
    group_size: int,
    pole_bay_offset: int,
    x0: int = 0,
) -> tuple[list[int], list[int]]:
    """生成 n 台机器的 x 坐标及中间变电站间的 2×2 变电站左上角 x 列表。"""
    mxs: list[int] = []
    bay_pole_xs: list[int] = []
    x = x0
    for i in range(n):
        if i > 0:
            if i % group_size == 0:
                bay_pole_xs.append(x + w + pole_bay_offset)
                x += bay_step
            else:
                x += pitch
        mxs.append(x)
    return mxs, bay_pole_xs


def _compute_beacon_row_xs(
    mxs: list[int],
    w: int,
    k_row: int,
    *,
    aquilo_heat: bool = False,
) -> list[int]:
    """按精确相位表生成单排 3×3 插件塔的左上角 x 列表，保证每台机器恰好被 k_row 座覆盖。"""
    if k_row <= 0 or not mxs:
        return []
    rule_table = _BEACON_ROW_RULE_AQUILO if aquilo_heat else _BEACON_ROW_RULE
    stride, phase = rule_table[(w, k_row)]
    lo = min(mxs) - (BEACON_REACH + 2)  # ex - 5
    hi = max(mxs) + w + (BEACON_REACH - 1)  # ex + w + 2
    b0 = mxs[0] + phase
    t0 = math.ceil((lo - b0) / stride)
    bxs: list[int] = []
    t = t0
    while b0 + stride * t <= hi:
        bx = b0 + stride * t
        # 仅保留至少覆盖 1 台机器的插件塔（过滤极端边界）
        if any(ex < bx + 3 + BEACON_REACH and ex + w > bx - BEACON_REACH for ex in mxs):
            bxs.append(bx)
        t += 1
    return bxs


def _default_data_for_machine(machine: str) -> GameData:
    return bundled_space_age() if machine in SA_ONLY_MACHINES else bundled()


def _beacon_module_allowed(module: str, data: GameData) -> bool:
    """Factorio 2.1 实测：插件塔只允许速度/节能插件，严禁产能与品质插件（避免 quality-module 误判）。"""
    mod = data.modules.get(module)
    if mod is None or mod.category not in ("speed", "efficiency"):
        return False
    return data.beacon_module_fits(module)


def _resolve_inserter(name: str, data: GameData) -> str:
    """校验并解析夹心阵可用的 1 格电力机械臂（拒绝长臂与燃料机械臂）。"""
    ins = data.inserter_of(name)
    if ins is None:
        raise HighBeaconError(f"未知机械臂: {name}")
    if ins.reach != 1:
        raise HighBeaconError(f"高密度夹心阵仅支持 1 格臂展机械臂，不能使用 {name}（臂展={ins.reach}）")
    if not ins.electric:
        raise HighBeaconError(f"高密度夹心阵不支持燃料机械臂 {name}，请改用电力机械臂")
    return name


def _resolve_secondary_ug(primary_belt: str, data: GameData) -> tuple[str, str]:
    """为周期-4 双带编织挑选与主带不同档位的副带及地下带。"""
    primary_ug = data.underground_for(primary_belt)
    order = [
        ("fast-transport-belt", "fast-underground-belt"),
        ("express-transport-belt", "express-underground-belt"),
        ("transport-belt", "underground-belt"),
        ("turbo-transport-belt", "turbo-underground-belt"),
    ]
    for b_alt, ug_alt in order:
        if ug_alt != primary_ug and ug_alt in data.undergrounds and b_alt in data.belts:
            return b_alt, ug_alt
    raise HighBeaconError(f"游戏数据中缺少可用于编织的第二档地下带（主带 {primary_belt}）")


def _resolve_modules(
    machine: str,
    recipe: str,
    modules: list[str] | None,
    beacon_modules: list[str] | None,
    beacons_per_machine: int,
    data: GameData,
) -> tuple[list[str], list[str]]:
    """解析并校验机器插件与插件塔插件（自动默认：可产能配方满 prod3，否则满 speed3；塔满 2×speed3）。"""
    m_obj = data.machine_of(machine)
    if m_obj is None:
        raise HighBeaconError(f"游戏数据中没有机器 {machine}")
    avail = set(data.modules.keys())

    if modules is None:
        m_mods = data.pick_modules(machine, recipe, "prod", avail)
    else:
        m_mods = list(modules)
        if len(m_mods) > m_obj.module_slots:
            raise HighBeaconError(f"{machine} 最多 {m_obj.module_slots} 个插件槽，给了 {len(m_mods)} 个")
        for mod in m_mods:
            if mod not in data.modules:
                raise HighBeaconError(f"未知插件: {mod}")
            if not data.module_fits(mod, machine, recipe):
                raise HighBeaconError(f"插件 {mod} 不适用于 {machine} 生产 {recipe}")

    if beacons_per_machine <= 0:
        b_mods: list[str] = []
    elif beacon_modules is None:
        b_mods = data.pick_beacon_modules(avail, "speed")
        if not b_mods:
            raise HighBeaconError("游戏数据中没有可用的插件塔速度插件")
    else:
        b_mods = list(beacon_modules)
        if not b_mods or len(b_mods) > BEACON_SLOTS:
            raise HighBeaconError(f"每座插件塔需要 1~{BEACON_SLOTS} 个插件，收到 {len(b_mods)} 个")
        for mod in b_mods:
            if mod not in data.modules:
                raise HighBeaconError(f"未知插件塔插件: {mod}")
            if not _beacon_module_allowed(mod, data):
                raise HighBeaconError(f"插件 {mod} 不能放入插件塔（仅允许速度/节能插件，禁止产能与品质插件）")
    return m_mods, b_mods


def _inserter_power_kw(name: str) -> float:
    if name == "stack-inserter":
        return 336.0
    if name == "bulk-inserter":
        return 132.0
    if name == "fast-inserter":
        return 46.0
    if name == "inserter":
        return 13.2
    return 20.0


def _calc_aux_power_kw(lay: Layout, data: GameData) -> float:
    kw = 0.0
    for e in lay.entities:
        if e.name == PUMP:
            kw += PUMP_KW
        elif e.name in INSERTERS:
            ins = data.inserter_of(e.name)
            if ins is not None and ins.electric:
                kw += _inserter_power_kw(e.name)
    return kw


def _place_west_solid_entry(
    lay: Layout,
    data: GameData,
    belt: str,
    solids: list[tuple[str, float]],
    x_join: int,
    y_belt: int,
    side_dir: int,
    craft_s: float,
    port_prefix: str,
) -> None:
    """在西端 (x_join, y_belt) 布置 1 或 2 种固体输入口。

    2 种物品时使用标准对向 T 型合流：A 从北侧 (S) 落左车道、B 从南侧 (N) 落右车道，
    绝不直冲带尾再侧挤（防止上游满带时侧挤原料彻底饿死）。
    """
    del side_dir  # 保持调用签名向后兼容；对向 T 型合流同时使用南北两侧车道
    if not solids:
        return
    if len(solids) == 1:
        item, amt = solids[0]
        lay.place(data, belt, x_join, y_belt, E, role="in")
        lay.ports.append(Port(kind="in", name=port_prefix, items=[item], x=x_join, y=y_belt, d=E, rate=craft_s * amt))
    else:
        (item_a, amt_a), (item_b, amt_b) = solids[0], solids[1]
        # 北臂 (E→S) 独占北车道，南臂 (E→N) 独占南车道，合并进 (x_join, y_belt, E)
        lay.place(data, belt, x_join - 1, y_belt - 1, E, role="in")
        lay.place(data, belt, x_join, y_belt - 1, S, role="in")
        lay.place(data, belt, x_join - 1, y_belt + 1, E, role="in")
        lay.place(data, belt, x_join, y_belt + 1, N, role="in")
        lay.place(data, belt, x_join, y_belt, E, role="in")
        lay.ports.append(
            Port(kind="in", name=f"{port_prefix}_a", items=[item_a], x=x_join - 1, y=y_belt - 1, d=E, rate=craft_s * amt_a)
        )
        lay.ports.append(
            Port(kind="in", name=f"{port_prefix}_b", items=[item_b], x=x_join - 1, y=y_belt + 1, d=E, rate=craft_s * amt_b)
        )


def _place_belt_with_heat_gaps(
    lay: Layout,
    data: GameData,
    belt: str,
    x_start: int,
    x_end: int,
    y_row: int,
    gap_xs: list[int],
    role: str,
) -> None:
    """沿 y_row 铺设 [x_start, x_end] 向东传送带；在 gap_xs 处用 1 格地下带跨空留出热管直穿口。"""
    if x_end < x_start:
        return
    ug = data.underground_for(belt)
    valid_gaps: list[int] = []
    last_gx = -10**9
    for gx in sorted(set(gap_xs)):
        if x_start + 1 <= gx <= x_end - 1 and gx >= last_gx + 3:
            valid_gaps.append(gx)
            last_gx = gx
    gap_set = set(valid_gaps)
    in_set = {gx - 1 for gx in valid_gaps}
    out_set = {gx + 1 for gx in valid_gaps}
    for x in range(x_start, x_end + 1):
        if x in gap_set:
            continue
        if x in in_set:
            lay.place(data, ug, x, y_row, E, ug="input", role=role)
        elif x in out_set:
            lay.place(data, ug, x, y_row, E, ug="output", role=role)
        else:
            lay.place(data, belt, x, y_row, E, role=role)


def _aquilo_heat_gap_xs(
    mxs: list[int],
    mw: int,
    beacon_xs: list[int],
) -> list[int]:
    """为 Aquilo 模式找出每个机间空隙中与插件塔缝对齐的纵贯热管列。"""
    if len(mxs) <= 1:
        return []
    occ_b = {bx + dx for bx in beacon_xs for dx in range(3)}
    gaps: list[int] = []
    for a, b in zip(mxs, mxs[1:]):
        cols = list(range(a + mw, b))
        if not cols:
            continue
        open_cols = [c for c in cols if c not in occ_b]
        if open_cols:
            # 优先选靠近空隙中央的列，避免紧贴机器边沿
            mid = (a + mw + b - 1) / 2.0
            gaps.append(min(open_cols, key=lambda c: (abs(c - mid), c)))
    return gaps


def _pick_weave_cols(cols: list[int], mx: int, x_w_start: int, *, prefer_adjacent: bool = False) -> tuple[int, int]:
    """在空闲机械臂列中挑选分别命中编织带 A（r∈{0,1}）与 B（r∈{2,3}）的两列。"""
    cands_a = [c for c in cols if (mx + c - x_w_start) % 4 in (0, 1)]
    cands_b = [c for c in cols if (mx + c - x_w_start) % 4 in (2, 3)]
    if not prefer_adjacent:
        return cands_a[0], cands_b[0]
    best_pair = min(
        ((ca, cb) for ca in cands_a for cb in cands_b),
        key=lambda p: (abs(p[0] - p[1]), min(p[0], p[1]), max(p[0], p[1])),
    )
    return best_pair


def _append_solid_throughput_warnings(
    lay: Layout,
    data: GameData,
    port_belt_info: list[tuple[Port, str, float]],
    *,
    ins_name: str,
    ins_stack: int,
    per_m_in_rates: list[tuple[str, float, int]],
    per_m_out_rates: list[tuple[str, float, int]],
) -> None:
    """按全仓模板统一约定，对超单带/半带或单机机械臂吞吐上限的工况写入 `lay.warnings`。"""
    for port, belt_name, lane_share in port_belt_info:
        if port.external or belt_name not in data.belts:
            continue
        cap = data.belts[belt_name].items_per_s * lane_share
        if port.rate > cap + 1e-6:
            label = "+".join(port.items)
            kind_txt = "单侧车道" if lane_share < 0.99 else "单条传送带"
            lay.warnings.append(
                f"{label} 速率 {port.rate:.1f}/s 超过 {belt_name} {kind_txt}上限（{cap:g}/s），建议减少单块台数或改用 feeding='bot'"
            )
    ins_obj = data.inserter_of(ins_name)
    if ins_obj is not None:
        one_ins = ins_obj.items_per_s(ins_stack)
        for label, rate_m, n_ins in (*per_m_in_rates, *per_m_out_rates):
            if n_ins > 0 and rate_m > one_ins * n_ins + 1e-6:
                lay.warnings.append(
                    f"单机 {label} 速率 {rate_m:.1f}/s 超过 {n_ins}×{ins_name}（stack={ins_stack}）估算上限 {one_ins * n_ins:.1f}/s"
                )


def _place_belt_weave(
    lay: Layout,
    data: GameData,
    y_row: int,
    x_start: int,
    x_end: int,
    belt_a: str,
    ug_a: str,
    belt_b: str,
    ug_b: str,
    *,
    belt_a_is_input: bool,
    belt_b_is_output: bool,
) -> tuple[int, int]:
    """在单行 y_row 上铺设周期-4 双档地下带编织：r=0 ug_a(out), r=1 ug_a(in), r=2 ug_b(out), r=3 ug_b(in)。

    要求 (x_end - x_start) >= 8 且为 4 的倍数；所有机器必须位于 [x_start + 4, x_end - 4) 内。
    返回 (x_a_in_connect, x_b_out_port)：
    - belt_a 的输入入口在 x_start - 1 放了 ug_a(in, E)，调用方从 x_start - 2 朝东接进即可；
    - belt_b 若为输出带，出口传送带落在 x_end - 1（朝东流出）；若为第二输入带，入口在 x_start + 2（belt_b, E）。
    """
    assert (x_end - x_start) >= 8 and (x_end - x_start) % 4 == 0
    # Belt A 西端入口：x_start - 1 放 ug_a(in, E) 配对 x_start 的 ug_a(out, E)
    if belt_a_is_input:
        lay.place(data, ug_a, x_start - 1, y_row, E, ug="input", role="in")

    for x in range(x_start, x_end):
        r = (x - x_start) % 4
        if r == 0:
            lay.place(data, ug_a, x, y_row, E, ug="output", role="in" if belt_a_is_input else "out")
        elif r == 1:
            if x == x_end - 3:
                # Belt A 在东端终止（不留未配对 ug_a input）
                continue
            lay.place(data, ug_a, x, y_row, E, ug="input", role="in" if belt_a_is_input else "out")
        elif r == 2:
            if x == x_start + 2:
                # Belt B 西端起始：用普通传送带代替孤立 ug_b(out)
                lay.place(data, belt_b, x, y_row, E, role="out" if belt_b_is_output else "in")
            else:
                lay.place(data, ug_b, x, y_row, E, ug="output", role="out" if belt_b_is_output else "in")
        else:
            if x == x_end - 1:
                if belt_b_is_output:
                    lay.place(data, belt_b, x, y_row, E, role="out")
                else:
                    # Belt B 作为第二输入带时东端止于 x_end - 2 的 ug_b(out)
                    continue
            else:
                lay.place(data, ug_b, x, y_row, E, ug="input", role="out" if belt_b_is_output else "in")
    return (x_start - 2, x_end - 1)


def _free_machine_cols(machine: str, w: int, n_fl_in: int, n_fl_out: int) -> tuple[list[int], list[int]]:
    """返回相对机器左上角 mx 的北侧/南侧空闲机械臂列偏移列表（精确避开实际启用的流体口）。"""
    if machine == "assembling-machine-3":
        north = [0, 2] if n_fl_in >= 1 else [0, 1, 2]
        south = [0, 2] if n_fl_out >= 1 else [0, 1, 2]
        return north, south
    if machine == "electric-furnace":
        return [0, 1, 2], [0, 1, 2]
    if machine == FOUNDRY:
        n_used = {1} if n_fl_out == 1 else ({1, 3} if n_fl_out >= 2 else set())
        s_used = {1} if n_fl_in == 1 else ({1, 3} if n_fl_in >= 2 else set())
        return [c for c in range(5) if c not in n_used], [c for c in range(5) if c not in s_used]
    if machine == EMP:
        north = [0, 2, 3] if n_fl_out >= 2 else [0, 1, 2, 3]
        south = [0, 1, 3] if n_fl_out >= 1 else [0, 1, 2, 3]
        return north, south
    if machine == CRYO:
        n_used = {0, 2, 4} if n_fl_out >= 3 else ({0, 2} if n_fl_out == 2 else ({0} if n_fl_out == 1 else set()))
        s_used = {0, 2, 4} if n_fl_in >= 3 else ({0, 2} if n_fl_in == 2 else ({0} if n_fl_in == 1 else set()))
        return [c for c in range(5) if c not in n_used], [c for c in range(5) if c not in s_used]
    return list(range(w)), list(range(w))


def _lay_horizontal_manifold(
    lay: Layout,
    data: GameData,
    x_lo: int,
    x_hi: int,
    y_man: int,
    tap_xs: set[int],
    role: str,
    *,
    aquilo_heat: bool = False,
    pump_dir: int = E,
    max_span: int = 240,
) -> int:
    """铺设水平流体总管：超 max_span 格自动插加压泵分段防 2.1 320 格外包框断流；Aquilo 模式用地下管留热管通道。

    返回插入的行内加压泵数量。
    """
    # 1) 若水平长度超 max_span 格，在相邻管口之间的空管段每隔 <=200 格插入一台泵切分管网
    pump_xs: set[int] = set()
    if x_hi - x_lo > max_span:
        last_cut = x_lo
        for x in range(x_lo + 1, x_hi - 1):
            if x - last_cut >= 200 and x not in tap_xs and (x + 1) not in tap_xs and (x - 1) not in pump_xs:
                pump_xs.add(x)
                last_cut = x + 2

    # 2) Aquilo 模式：在不含泵的相邻管口区间用 PTG 桥接，空出中间格供热管直穿
    ptg_spans_skip: set[int] = set()
    ptg_w: set[int] = set()
    ptg_e: set[int] = set()
    if aquilo_heat:
        anchors = sorted(tap_xs | {x_lo, x_hi})
        for xa, xb in zip(anchors, anchors[1:]):
            if 4 <= xb - xa <= 12 and not any(xa <= px <= xb or xa <= px + 1 <= xb for px in pump_xs):
                ptg_w.add(xa + 1)
                ptg_e.add(xb - 1)
                for gx in range(xa + 2, xb - 1):
                    ptg_spans_skip.add(gx)

    x = x_lo
    while x <= x_hi:
        if x in pump_xs:
            lay.place(data, PUMP, x, y_man, pump_dir, role=role)
            x += 2
            continue
        if x in ptg_w:
            lay.place(data, PTG, x, y_man, W, role=role)
        elif x in ptg_e:
            lay.place(data, PTG, x, y_man, E, role=role)
        elif x not in ptg_spans_skip:
            lay.place(data, PIPE, x, y_man, role=role)
        x += 1
    return len(pump_xs)


def _emit_manifold_and_ports(
    lay: Layout,
    data: GameData,
    fl: str,
    is_out: bool,
    xs: list[int],
    y_man: int,
    role: str,
    rate: float,
    x_port_west: int,
    x_port_east: int,
    *,
    aquilo_heat: bool = False,
) -> None:
    """按流量与跨度铺设水平总管并登记端口：
    - 跨度 <= 240：单段无瓶颈管道；
    - 跨度 > 240 且流量 <= 1200/s：自动插行内加压泵切分外包框（无损单口）；
    - 跨度 > 240 且流量 > 1200/s：在跨中拆为东西两段独立高流量总管，避免单台 1200/s 泵把大流量液态金属/冷却液卡死。
    """
    x_lo_single = min(min(xs), x_port_west) if not is_out else min(xs)
    x_hi_single = max(max(xs), x_port_east) if is_out else max(xs)
    if x_hi_single - x_lo_single > 240 and rate > PUMP_FLOW_PER_S and len(xs) >= 2:
        mid = len(xs) // 2
        xs_w, xs_e = xs[:mid], xs[mid:]
        x_lo = min(xs_w[0], x_port_west)
        x_hi = max(xs_e[-1], x_port_east)
        n_pw = _lay_horizontal_manifold(
            lay, data, x_lo, xs_w[-1], y_man, set(xs_w), role, aquilo_heat=aquilo_heat, pump_dir=W if is_out else E, max_span=280
        )
        n_pe = _lay_horizontal_manifold(
            lay, data, xs_e[0], x_hi, y_man, set(xs_e), role, aquilo_heat=aquilo_heat, pump_dir=E if is_out else W, max_span=280
        )
        rate_w = rate * len(xs_w) / len(xs)
        rate_e = rate * len(xs_e) / len(xs)
        lay.ports.append(
            Port(kind="out" if is_out else "in", name=f"{fl}_west", items=[fl], x=x_lo, y=y_man, d=W if is_out else E, external=True, rate=rate_w)
        )
        lay.ports.append(
            Port(kind="out" if is_out else "in", name=f"{fl}_east", items=[fl], x=x_hi, y=y_man, d=E if is_out else W, external=True, rate=rate_e)
        )
        if n_pw > 0 or n_pe > 0:
            lay.warnings.append(f"流体 {fl} 总管超过 560 格已自动分段加泵，建议拆分为 ≤32 台的子块")
        return

    _lay_horizontal_manifold(lay, data, x_lo_single, x_hi_single, y_man, set(xs), role, aquilo_heat=aquilo_heat)
    lay.ports.append(
        Port(
            kind="out" if is_out else "in",
            name=fl,
            items=[fl],
            x=x_hi_single if is_out else x_lo_single,
            y=y_man,
            d=E,
            external=True,
            rate=rate,
        )
    )


def _place_fluid_manifolds(
    lay: Layout,
    data: GameData,
    machine: str,
    mxs: list[int],
    my: int,
    mh: int,
    by_n: int,
    by_s: int,
    has_beacons: bool,
    fl_in: list[tuple[str, float]],
    fl_out: list[tuple[str, float]],
    total_crafts_s: float,
    prod_bonus: float,
    recipe_name: str,
    x_port_west: int,
    x_port_east: int,
    *,
    aquilo_heat: bool = False,
) -> None:
    """将机器全部流体口用地下管道直接钻出插件塔夹心外侧并汇入独立水平总管（0 串液、距离 <= 10 格）。"""
    r_obj = data.recipes[recipe_name]
    gross = r_obj.gross(prod_bonus)

    # 每个水平总管规格: (side "north"|"south", fluid_name, is_out, [(x_ptg, y_machine_port), ...])
    north_headers: list[tuple[str, bool, list[tuple[int, int]]]] = []
    south_headers: list[tuple[str, bool, list[tuple[int, int]]]] = []

    if machine == "assembling-machine-3":
        if len(fl_in) > 1 or len(fl_out) > 1:
            raise HighBeaconError(f"assembling-machine-3 最多 1 入 1 出流体口（{recipe_name}）")
        if fl_in:
            north_headers.append((fl_in[0][0], False, [(mx + 1, my - 1) for mx in mxs]))
        if fl_out:
            south_headers.append((fl_out[0][0], True, [(mx + 1, my + mh) for mx in mxs]))
    elif machine == FOUNDRY:
        if len(fl_in) > 2 or len(fl_out) > 2:
            raise HighBeaconError(f"foundry 最多 2 入 2 出流体口（{recipe_name}）")
        in_dxs = (1, 3)
        out_dxs = (1, 3)
        for idx, (fl, _) in enumerate(fl_in):
            south_headers.append((fl, False, [(mx + in_dxs[idx], my + mh) for mx in mxs]))
        for idx, (fl, _) in enumerate(fl_out):
            north_headers.append((fl, True, [(mx + out_dxs[idx], my - 1) for mx in mxs]))
    elif machine == CRYO:
        if len(fl_in) > 3 or len(fl_out) > 3:
            raise HighBeaconError(f"cryogenic-plant 最多 3 入 3 出流体口（{recipe_name}）")
        dxs = (0, 2, 4)
        for idx, (fl, _) in enumerate(fl_in):
            south_headers.append((fl, False, [(mx + dxs[idx], my + mh) for mx in mxs]))
        for idx, (fl, _) in enumerate(fl_out):
            north_headers.append((fl, True, [(mx + dxs[idx], my - 1) for mx in mxs]))
    elif machine == EMP:
        if len(fl_in) > 2 or len(fl_out) > 2:
            raise HighBeaconError(f"electromagnetic-plant 最多 2 入 2 出流体口（{recipe_name}）")
        # EMP_OUT[0] 在南口 (mx+2, my+4)，EMP_OUT[1] 在北口 (mx+1, my-1)
        if len(fl_out) >= 1:
            south_headers.append((fl_out[0][0], True, [(mx + 2, my + mh) for mx in mxs]))
        if len(fl_out) >= 2:
            north_headers.append((fl_out[1][0], True, [(mx + 1, my - 1) for mx in mxs]))
        # EMP_IN[0] 在西口 (mx-1, my+2) → 接一节管到 (mx-1, my+3) 再 PTG 南钻
        if len(fl_in) >= 1:
            r0 = fluid_role(fl_in[0][0])
            for mx in mxs:
                lay.place(data, PIPE, mx - 1, my + 2, role=r0)
            south_headers.append((fl_in[0][0], False, [(mx - 1, my + 3) for mx in mxs]))
        # EMP_IN[1] 在东口 (mx+4, my+1) → 接一节管到 (mx+4, my) 再 PTG 北钻
        if len(fl_in) >= 2:
            r1 = fluid_role(fl_in[1][0])
            for mx in mxs:
                lay.place(data, PIPE, mx + 4, my + 1, role=r1)
            north_headers.append((fl_in[1][0], False, [(mx + 4, my) for mx in mxs]))

    # 布置北侧水平总管（按 idx=0,1,2 逐层向北错 2 格：PTG 出口 y_exit，总管 y_man = y_exit - 1）
    n_base = (by_n - 1) if has_beacons else (my - 3)
    for idx, (fl, is_out, pts) in enumerate(north_headers):
        y_exit = n_base - 2 * idx
        y_man = y_exit - 1
        role = fluid_role(fl)
        xs = [x for x, _ in pts]
        for x, y_src in pts:
            if y_src - y_exit > 10:
                raise HighBeaconError(f"北侧地下管道跨距超限: {y_src} -> {y_exit} ({fl})")
            lay.place(data, PTG, x, y_src, S, role=role)
            lay.place(data, PTG, x, y_exit, N, role=role)
        rate = total_crafts_s * (gross.get(fl, 0.0) if is_out else next(a for n_, a in fl_in if n_ == fl))
        _emit_manifold_and_ports(
            lay, data, fl, is_out, xs, y_man, role, rate, x_port_west, x_port_east, aquilo_heat=aquilo_heat
        )

    # 布置南侧水平总管（按 idx=0,1,2 逐层向南错 2 格：PTG 出口 y_exit，总管 y_man = y_exit + 1）
    s_base = (by_s + 3) if has_beacons else (my + mh + 2)
    for idx, (fl, is_out, pts) in enumerate(south_headers):
        y_exit = s_base + 2 * idx
        y_man = y_exit + 1
        role = fluid_role(fl)
        xs = [x for x, _ in pts]
        for x, y_src in pts:
            if y_exit - y_src > 10:
                raise HighBeaconError(f"南侧地下管道跨距超限: {y_src} -> {y_exit} ({fl})")
            lay.place(data, PTG, x, y_src, N, role=role)
            lay.place(data, PTG, x, y_exit, S, role=role)
        rate = total_crafts_s * (gross.get(fl, 0.0) if is_out else next(a for n_, a in fl_in if n_ == fl))
        _emit_manifold_and_ports(
            lay, data, fl, is_out, xs, y_man, role, rate, x_port_west, x_port_east, aquilo_heat=aquilo_heat
        )


def _normalize_layout(lay: Layout) -> Layout:
    """将布局平移至非负紧凑坐标系 (x0=0, y0=0)。"""
    if not lay.entities:
        return lay
    x0, y0, _, _ = lay.bbox()
    if x0 == 0 and y0 == 0:
        return lay
    return lay.moved(-x0, -y0)


def verify_beacon_coverage(
    lay: Layout,
    data: GameData | None = None,
    *,
    expected_beacons: int | None = None,
    target: str | None = None,
) -> BeaconCoverageReport:
    """按真实 3×3 插件塔 9×9 覆盖盒逐台核对每台机器的覆盖塔数 n 与 2.1 `1.5/sqrt(n)` 递减效果。

    使用 `server.geometry.templates.beacon.entity_effect`（内部走 `data.effect` + `BEACON_DIST_EFF=1.5`
    × `BEACON_PROFILE[n-1]`）精确计算真实合成速度、产出倍率、净吞吐量与总功耗（kW）。
    """
    data = data or bundled_space_age()
    beacons = [e for e in lay.entities if e.name == BEACON]
    mach_ents = [
        e
        for e in lay.entities
        if data.machine_of(e.name) is not None and data.can_beacon(e.name) and (e.recipe or e.smelts)
    ]

    issues: list[Issue] = []
    valid_beacons: list[Entity] = []
    # 检查每个插件塔本身插件合法性与是否至少覆盖 1 台机器
    for b in beacons:
        b_ok = True
        if not b.modules:
            issues.append(Issue(kind="beacon_empty", at=b.tile, detail="插件塔没有插插件"))
            b_ok = False
        else:
            if len(b.modules) > BEACON_SLOTS:
                issues.append(Issue(kind="beacon_slots_exceeded", at=b.tile, detail=f"插件数 {len(b.modules)} > {BEACON_SLOTS}"))
                b_ok = False
            for mod in b.modules:
                if not _beacon_module_allowed(mod, data):
                    issues.append(Issue(kind="beacon_invalid_module", at=b.tile, detail=f"{mod} 不能放入插件塔"))
                    b_ok = False
        if mach_ents and not any(beacon_covers(b.x, b.y, m) for m in mach_ents):
            issues.append(Issue(kind="beacon_unused", at=b.tile, detail="插件塔未覆盖任何机器"))
        if b_ok:
            valid_beacons.append(b)

    eff_target = target or (
        str(lay.info["target"]) if isinstance(lay.info.get("target"), str) and lay.info.get("target") else None
    )

    per_machine: list[MachineBeaconInfo] = []
    tot_in: dict[str, float] = {}
    tot_out: dict[str, float] = {}
    machines_kw = 0.0
    total_throughput = 0.0

    for m in mach_ents:
        rname = m.recipe or m.smelts or ""
        m_proto = data.machine_of(m.name)
        assert m_proto is not None
        cov = beacons_covering(m, valid_beacons, data)
        n_cov = len(cov)
        if expected_beacons is not None and n_cov != expected_beacons:
            issues.append(
                Issue(
                    kind="beacon_count_mismatch",
                    at=m.tile,
                    detail=f"{m.name}({rname}) 实测被 {n_cov} 座插件塔覆盖，预期 {expected_beacons} 座",
                )
            )
        # 先校验机器自身插件合法性，避免非法插件引发未捕获异常
        raw_mods = list(m.modules or [])
        if len(raw_mods) > m_proto.module_slots:
            issues.append(
                Issue(
                    kind="machine_slots_exceeded",
                    at=m.tile,
                    detail=f"{m.name} 插件数 {len(raw_mods)} > {m_proto.module_slots}",
                )
            )
        safe_mods: list[str] = []
        for mod in raw_mods:
            if mod not in data.modules or not data.module_fits(mod, m.name, rname or None):
                issues.append(
                    Issue(
                        kind="machine_invalid_module",
                        at=m.tile,
                        detail=f"{mod} 不能装进 {m.name}（{rname}）",
                    )
                )
            elif len(safe_mods) < m_proto.module_slots:
                safe_mods.append(mod)
        m_eval = m if safe_mods == raw_mods else m.model_copy(update={"modules": safe_mods or None})
        ef = entity_effect(m_eval, valid_beacons, data)
        prof = data.beacon_profile(n_cov)
        trans = BEACON_DIST_EFF * prof
        theo = (BEACON_DIST_EFF / math.sqrt(n_cov)) if n_cov > 0 else 0.0
        craft_speed = m_proto.speed * ef.speed_mult

        m_throughput = 0.0
        if rname in data.recipes:
            r = data.recipes[rname]
            crafts_s = craft_speed / r.time if r.time > 0 else 0.0
            gross = r.gross(ef.productivity)
            for a in r.ingredients:
                tot_in[a.name] = tot_in.get(a.name, 0.0) + a.amount * crafts_s
            for pname, amt in gross.items():
                tot_out[pname] = tot_out.get(pname, 0.0) + amt * crafts_s
            if r.products:
                main_p = eff_target if (eff_target and eff_target in gross) else r.products[0].name
                m_throughput = gross.get(main_p, 0.0) * crafts_s

        m_kw = ((m_proto.power_w or 0.0) * ef.power_mult / 1000.0) if m_proto.energy == "electric" else 0.0
        machines_kw += m_kw
        total_throughput += m_throughput
        per_machine.append(
            MachineBeaconInfo(
                tile=m.tile,
                machine=m.name,
                recipe=rname,
                beacons=n_cov,
                transmission_factor=round(trans, 6),
                theoretical_factor=round(theo, 6),
                total_transmission=round(n_cov * trans, 6),
                speed_mult=round(ef.speed_mult, 6),
                productivity_mult=round(ef.out_mult, 6),
                power_mult=round(ef.power_mult, 6),
                crafting_speed=round(craft_speed, 6),
                throughput=round(m_throughput, 6),
                power_kw=round(m_kw, 3),
            )
        )

    counts = [info.beacons for info in per_machine]
    beacons_kw = len(beacons) * BEACON_KW
    aux_kw = _calc_aux_power_kw(lay, data)
    return BeaconCoverageReport(
        machines=per_machine,
        issues=issues,
        machine_count=len(per_machine),
        beacon_count=len(beacons),
        min_beacons=min(counts) if counts else 0,
        max_beacons=max(counts) if counts else 0,
        avg_beacons=round(sum(counts) / len(counts), 3) if counts else 0.0,
        uniform=(bool(counts) and min(counts) == max(counts)),
        total_throughput=round(total_throughput, 6),
        total_inputs={k: round(v, 6) for k, v in sorted(tot_in.items())},
        total_outputs={k: round(v, 6) for k, v in sorted(tot_out.items())},
        machines_power_kw=round(machines_kw, 2),
        beacons_power_kw=round(beacons_kw, 2),
        aux_power_kw=round(aux_kw, 2),
        total_power_kw=round(machines_kw + beacons_kw + aux_kw, 2),
    )


def _side_fluid_counts(machine: str, n_fl_in: int, n_fl_out: int) -> tuple[int, int]:
    """返回 (北走廊流体口数, 南走廊流体口数)。"""
    if machine == "assembling-machine-3":
        return (min(1, n_fl_in), min(1, n_fl_out))
    if machine in (FOUNDRY, CRYO):
        return (n_fl_out, n_fl_in)
    if machine == EMP:
        return (1 if n_fl_out >= 2 else 0, 1 if n_fl_out >= 1 else 0)
    return (0, 0)


def _pick_aquilo_single_col(machine: str, cols: list[int], n_fl_side: int) -> int:
    """在 Aquilo 单臂走廊中挑选不会把流体 PTG 围死的机械臂列。"""
    if n_fl_side == 0 or len(cols) <= 1:
        return cols[0]
    if machine == FOUNDRY and n_fl_side == 1 and 2 in cols:
        # Foundry PTG 在 col=1：留 col=0 贴左缝，臂放 col=2（贴右缝经 3,4 供热）
        return 2
    if machine == CRYO and n_fl_side == 1 and 1 in cols:
        # Cryo PTG 在 col=0：PTG 贴左缝，臂放 col=1（贴右缝经 2,3,4 供热）
        return 1
    return cols[-1]


def build_high_beacon_block(spec: HighBeaconSpec, data: GameData | None = None) -> Layout:
    """构建 4~8 插件塔双排夹心阵，支持 belt / bot 两种供料与 5 种后期机器。"""
    data = data or _default_data_for_machine(spec.machine)
    if spec.machine not in SUPPORTED_MACHINES:
        raise HighBeaconError(f"不支持的机器 {spec.machine}，允许: {', '.join(SUPPORTED_MACHINES)}")
    m_obj = data.machine_of(spec.machine)
    if m_obj is None:
        raise HighBeaconError(f"当前游戏数据不含机器 {spec.machine}（太空时代机器请加载 space_age 数据）")
    if not data.can_beacon(spec.machine):
        raise HighBeaconError(f"机器 {spec.machine} 不受插件塔加成")
    r_obj = data.recipes.get(spec.recipe)
    if r_obj is None:
        raise HighBeaconError(f"当前游戏数据不含配方 {spec.recipe}")
    if r_obj.categories and m_obj.categories and not (set(r_obj.categories) & set(m_obj.categories)):
        raise HighBeaconError(
            f"{spec.machine} 无法生产 {spec.recipe}（配方类别 {r_obj.categories}，机器类别 {sorted(m_obj.categories)}）"
        )
    if spec.pole not in data.poles:
        raise HighBeaconError(f"未知电线杆/变电站: {spec.pole}")
    if spec.belt not in data.belts:
        raise HighBeaconError(f"未知传送带: {spec.belt}")

    so_in = [(a.name, a.amount) for a in r_obj.ingredients if a.type == "item"]
    fl_in = [(a.name, a.amount) for a in r_obj.ingredients if a.type == "fluid"]
    so_out = [(a.name, a.amount) for a in r_obj.products if a.type == "item"]
    fl_out = [(a.name, a.amount) for a in r_obj.products if a.type == "fluid"]
    if spec.feeding == "belt" and len(so_in) > 6:
        raise HighBeaconError(f"{spec.recipe} 有 {len(so_in)} 种固体原料，传送带夹心模式最多 6 种（请改用 feeding='bot'）")

    m_mods, b_mods = _resolve_modules(
        spec.machine, spec.recipe, spec.modules, spec.beacon_modules, spec.beacons_per_machine, data
    )
    k_north, k_south = _split_row_beacons(spec.beacons_per_machine)

    # 先按精确 2.1 插件塔公式计算单机效率与所需台数
    ef = data.effect(
        m_mods or None,
        spec.machine,
        spec.recipe,
        beacon_modules=b_mods or None,
        beacons=spec.beacons_per_machine,
    )
    crafts_per_m = m_obj.speed * ef.speed_mult / r_obj.time
    gross = r_obj.gross(ef.productivity)
    if spec.target is not None:
        if spec.target not in gross:
            raise HighBeaconError(f"配方 {spec.recipe} 不产出目标物品/流体 {spec.target}（产物: {sorted(gross)}）")
        main_out_name = spec.target
    else:
        main_out_name = r_obj.products[0].name if r_obj.products else ""
    per_m_out = gross.get(main_out_name, 0.0) * crafts_per_m
    if spec.machines is not None:
        n_machines = spec.machines
    elif spec.rate is not None:
        if per_m_out <= 1e-12:
            raise HighBeaconError(f"配方 {spec.recipe} 产率为 0，无法按速率计算台数")
        n_machines = max(1, math.ceil(spec.rate / per_m_out - 1e-9))
        if n_machines > MAX_HIGH_BEACON_MACHINES:
            raise HighBeaconError(
                f"目标产率 {spec.rate:g}/s 需要 {n_machines} 台 {spec.machine}，"
                f"超过单块上限 {MAX_HIGH_BEACON_MACHINES} 台，请拆分为多个并行夹心块"
            )
    else:
        n_machines = 4
    total_crafts_s = n_machines * crafts_per_m

    mw, mh = m_obj.size
    if spec.aquilo_heat and spec.feeding == "belt":
        if len(so_in) >= 5:
            raise HighBeaconError(
                f"Aquilo 防冻模式下 {spec.recipe} 有 {len(so_in)} 种固体原料，南北双面编织带会封闭热管通道，请改用 feeding='bot'"
            )
        if len(so_in) >= 3 and mw in (3, 4) and spec.beacons_per_machine >= 7 and n_machines >= 2:
            raise HighBeaconError(
                f"Aquilo 防冻模式下 {mw}×{mh} 机器的 {spec.beacons_per_machine} 塔夹心阵（步距 3 无塔缝）"
                "配合 ≥3 种固体双走廊传送带无法构成单连通热网，请改用 feeding='bot' 或 beacons_per_machine<=6"
            )

    ins_name = _resolve_inserter(spec.inserter, data)
    pitch, bay_step, group_size, pole_bay_off, west_pole_off, east_pole_off = _row_geometry(
        spec.machine, mw, len(fl_in), aquilo_heat=spec.aquilo_heat
    )
    mxs, bay_pole_xs = _compute_machine_positions(n_machines, mw, pitch, bay_step, group_size, pole_bay_off, x0=0)
    bxs_north = _compute_beacon_row_xs(mxs, mw, k_north, aquilo_heat=spec.aquilo_heat)
    bxs_south = _compute_beacon_row_xs(mxs, mw, k_south, aquilo_heat=spec.aquilo_heat)
    all_bxs = bxs_north + bxs_south
    bx_min = min(all_bxs) if all_bxs else mxs[0]
    bx_max_end = (max(all_bxs) + 3) if all_bxs else (mxs[-1] + mw)

    # 相对纵坐标：北塔 my-5..my-3 | 北走廊 my-2..my-1 | 机器 my..my+mh-1 | 南走廊 my+mh..my+mh+1 | 南塔 my+mh+2..my+mh+4
    my = 10
    by_n = my - 5
    y_n_belt = my - 2
    y_n_ins = my - 1
    y_s_ins = my + mh
    y_s_belt = my + mh + 1
    by_s = my + mh + 2

    lay = Layout(name=f"high_beacon:{spec.machine}:{spec.recipe}:{spec.beacons_per_machine}b")

    # 1) 放置南北双排插件塔
    for bx in bxs_north:
        lay.place(data, BEACON, bx, by_n, N, modules=list(b_mods), role="beacon")
    for bx in bxs_south:
        lay.place(data, BEACON, bx, by_s, N, modules=list(b_mods), role="beacon")

    # 2) 放置中央机器排（电炉写 smelts，其余写 recipe）
    is_furnace = m_obj.type == "furnace"
    for mx in mxs:
        if is_furnace:
            lay.place(
                data,
                spec.machine,
                mx,
                my,
                N,
                smelts=spec.recipe,
                modules=list(m_mods) if m_mods else None,
                role="machine",
            )
        else:
            lay.place(
                data,
                spec.machine,
                mx,
                my,
                N,
                recipe=spec.recipe,
                modules=list(m_mods) if m_mods else None,
                role="machine",
            )

    # 3) 布置物流（belt 模式或 bot 蓝红箱模式）
    north_cols, south_cols = _free_machine_cols(spec.machine, mw, len(fl_in), len(fl_out))
    n_fl_north, n_fl_south = _side_fluid_counts(spec.machine, len(fl_in), len(fl_out))
    x_content_west = min(bx_min, mxs[0] + west_pole_off)
    x_content_east = max(bx_max_end, mxs[-1] + mw + east_pole_off + 2)
    port_belt_info: list[tuple[Port, str, float]] = []
    per_m_in_rates: list[tuple[str, float, int]] = []
    per_m_out_rates: list[tuple[str, float, int]] = []

    if spec.feeding == "bot":
        req_map: dict[str, int] = {}
        for item, amt in so_in:
            req_map[item] = max(int(math.ceil(2 * amt)), int(math.ceil(crafts_per_m * amt * spec.bot_buffer_seconds)))
        main_so_name = so_out[0][0] if so_out else None
        out_limit = spec.bot_output_limit
        if out_limit is None and main_so_name is not None:
            stack = data.items[main_so_name].stack_size if main_so_name in data.items else 50
            out_limit = max(stack * 2, int(math.ceil(crafts_per_m * gross.get(main_so_name, 1.0) * 30.0)))
        lcond = (main_so_name, "<", int(out_limit)) if (main_so_name and out_limit) else None

        if spec.aquilo_heat:
            # Aquilo Bot 模式：蓝红箱全放流体口更少的一侧走廊，另一侧走廊完全留空做贯通热管主干
            use_south = n_fl_south < n_fl_north
            cols = south_cols if use_south else north_cols
            y_ch = y_s_belt if use_south else y_n_belt
            y_in = y_s_ins if use_south else y_n_ins
            d_in = S if use_south else N
            d_out = N if use_south else S
            for mx in mxs:
                if so_in and so_out:
                    # 优先把双箱放在两端或紧邻两列，保证所有流体 PTG 与机械臂都贴外围连通热网
                    c_in = cols[0] if (n_fl_south if use_south else n_fl_north) == 0 else cols[-2]
                    c_out = cols[-1]
                    lay.place(
                        data, "requester-chest", mx + c_in, y_ch, N, req=dict(req_map), trash_unreq=True, role="bot-in"
                    )
                    lay.place(data, ins_name, mx + c_in, y_in, d_in, role="in")
                    lay.place(data, ins_name, mx + c_out, y_in, d_out, lcond=lcond, role="out")
                    lay.place(data, "passive-provider-chest", mx + c_out, y_ch, N, role="bot-out")
                elif so_in:
                    c_in = cols[-1]
                    lay.place(
                        data, "requester-chest", mx + c_in, y_ch, N, req=dict(req_map), trash_unreq=True, role="bot-in"
                    )
                    lay.place(data, ins_name, mx + c_in, y_in, d_in, role="in")
                elif so_out:
                    c_out = cols[-1]
                    lay.place(data, ins_name, mx + c_out, y_in, d_out, lcond=lcond, role="out")
                    lay.place(data, "passive-provider-chest", mx + c_out, y_ch, N, role="bot-out")
            n_in_ins = 1 if so_in else 0
            n_out_ins = 1 if so_out else 0
        else:
            n_in_ins = 0
            n_out_ins = 0
            for mx in mxs:
                if so_in:
                    in_c = north_cols[0]
                    lay.place(
                        data,
                        "requester-chest",
                        mx + in_c,
                        y_n_belt,
                        N,
                        req=dict(req_map),
                        trash_unreq=True,
                        role="bot-in",
                    )
                    lay.place(data, ins_name, mx + in_c, y_n_ins, N, role="in")
                    n_in_ins = 1
                    if len(north_cols) >= 2:
                        in_c2 = north_cols[-1]
                        lay.place(
                            data,
                            "requester-chest",
                            mx + in_c2,
                            y_n_belt,
                            N,
                            req=dict(req_map),
                            trash_unreq=True,
                            role="bot-in",
                        )
                        lay.place(data, ins_name, mx + in_c2, y_n_ins, N, role="in")
                        n_in_ins = 2
                if so_out:
                    out_c = south_cols[0]
                    lay.place(data, ins_name, mx + out_c, y_s_ins, N, lcond=lcond, role="out")
                    lay.place(data, "passive-provider-chest", mx + out_c, y_s_belt, N, role="bot-out")
                    n_out_ins = 1
                    if len(south_cols) >= 2:
                        out_c2 = south_cols[-1]
                        lay.place(data, ins_name, mx + out_c2, y_s_ins, N, lcond=lcond, role="out")
                        lay.place(data, "passive-provider-chest", mx + out_c2, y_s_belt, N, role="bot-out")
                        n_out_ins = 2
        if so_in:
            per_m_in_rates.append(("固体总输入", sum(crafts_per_m * a for _, a in so_in), n_in_ins))
        if so_out:
            per_m_out_rates.append(("固体总输出", sum(crafts_per_m * gross.get(nm, 0.0) for nm, _ in so_out), n_out_ins))
    else:
        # belt 模式：
        # 非 Aquilo：0..2 固体输入北单带+南出；3..4 北单带+南编织；5..6 北编织+南编织
        # Aquilo 且 <=2 固体输入：若有 0 流体口走廊，把全部固体收进该单走廊（单带或编织带），另一走廊全留空做热管主干；
        # 其余 Aquilo 工况在直带上对齐插件塔缝留地下带热管穿口并采用单臂/相邻编织臂防死格。
        belt_main = spec.belt
        ug_main = data.underground_for(belt_main)
        out_items_list = [nm for nm, _ in so_out]
        out_rate_total = sum(gross.get(nm, 0.0) * total_crafts_s for nm in out_items_list)
        n_ports_before = len(lay.ports)

        def _record_new_ports(belt_name: str, shared: bool = False) -> None:
            nonlocal n_ports_before
            for p in lay.ports[n_ports_before:]:
                port_belt_info.append((p, belt_name, 0.5 if shared else 1.0))
            n_ports_before = len(lay.ports)

        aq_single_corridor = (
            spec.aquilo_heat
            and len(so_in) <= 2
            and (
                (bool(so_in) and bool(so_out) and (n_fl_north == 0 or n_fl_south == 0))
                or (bool(so_in) != bool(so_out))
            )
        )

        if aq_single_corridor:
            use_south = n_fl_south < n_fl_north
            cols = south_cols if use_south else north_cols
            n_fl_act = n_fl_south if use_south else n_fl_north
            y_b = y_s_belt if use_south else y_n_belt
            y_i = y_s_ins if use_south else y_n_ins
            d_in = S if use_south else N
            d_out = N if use_south else S
            side_d = N if use_south else S
            gap_xs = _aquilo_heat_gap_xs(mxs, mw, bxs_south if use_south else bxs_north)

            if so_in and so_out:
                belt_alt, ug_alt = _resolve_secondary_ug(belt_main, data)
                x_w_start = ((min(bx_min, mxs[0]) - 6) // 4) * 4
                x_w_end = ((max(bx_max_end, mxs[-1] + mw) + 7) // 4) * 4
                x_a_conn, x_b_out = _place_belt_weave(
                    lay,
                    data,
                    y_b,
                    x_w_start,
                    x_w_end,
                    belt_alt,
                    ug_alt,
                    belt_main,
                    ug_main,
                    belt_a_is_input=True,
                    belt_b_is_output=True,
                )
                _place_west_solid_entry(lay, data, belt_alt, so_in, x_a_conn, y_b, side_d, total_crafts_s, "in")
                _record_new_ports(belt_alt, shared=(len(so_in) == 2))
                for mx in mxs:
                    c_in, c_out = _pick_weave_cols(cols, mx, x_w_start, prefer_adjacent=True)
                    lay.place(data, ins_name, mx + c_in, y_i, d_in, role="in")
                    lay.place(data, ins_name, mx + c_out, y_i, d_out, role="out")
                lay.ports.append(
                    Port(kind="out", name="out", items=out_items_list, x=x_b_out, y=y_b, d=E, rate=out_rate_total)
                )
                _record_new_ports(belt_main, shared=False)
                x_content_west = min(x_content_west, x_a_conn - (1 if len(so_in) == 2 else 0))
                x_content_east = max(x_content_east, x_b_out + 1)
                per_m_in_rates.append(("固体总输入", sum(crafts_per_m * a for _, a in so_in), 1))
                per_m_out_rates.append(("固体总输出", sum(crafts_per_m * gross.get(nm, 0.0) for nm, _ in so_out), 1))
            elif so_in:
                x_join = bx_min - 1
                x_end = mxs[-1] + mw - 1
                _place_west_solid_entry(lay, data, belt_main, so_in, x_join, y_b, side_d, total_crafts_s, "in")
                _record_new_ports(belt_main, shared=(len(so_in) == 2))
                _place_belt_with_heat_gaps(lay, data, belt_main, x_join + 1, x_end, y_b, gap_xs, "in")
                c_in = _pick_aquilo_single_col(spec.machine, cols, n_fl_act)
                for mx in mxs:
                    lay.place(data, ins_name, mx + c_in, y_i, d_in, role="in")
                x_content_west = min(x_content_west, x_join - (1 if len(so_in) == 2 else 0))
                per_m_in_rates.append(("固体总输入", sum(crafts_per_m * a for _, a in so_in), 1))
            elif so_out:
                c_out = _pick_aquilo_single_col(spec.machine, cols, n_fl_act)
                x_out_start = mxs[0] + c_out
                x_out_end = max(bx_max_end, mxs[-1] + mw)
                _place_belt_with_heat_gaps(lay, data, belt_main, x_out_start, x_out_end, y_b, gap_xs, "out")
                for mx in mxs:
                    lay.place(data, ins_name, mx + c_out, y_i, d_out, role="out")
                lay.ports.append(
                    Port(kind="out", name="out", items=out_items_list, x=x_out_end, y=y_b, d=E, rate=out_rate_total)
                )
                _record_new_ports(belt_main, shared=False)
                x_content_east = max(x_content_east, x_out_end + 1)
                per_m_out_rates.append(("固体总输出", sum(crafts_per_m * gross.get(nm, 0.0) for nm, _ in so_out), 1))
        else:
            if len(so_in) <= 4:
                north_s1 = so_in[:2]
                north_s2: list[tuple[str, float]] = []
                south_in = so_in[2:4]
            else:
                north_s1 = so_in[:2]
                north_s2 = so_in[2:4]
                south_in = so_in[4:6]

            gap_xs_n = _aquilo_heat_gap_xs(mxs, mw, bxs_north) if spec.aquilo_heat else []
            gap_xs_s = _aquilo_heat_gap_xs(mxs, mw, bxs_south) if spec.aquilo_heat else []

            # ---- 北走廊 ----
            if north_s1 and not north_s2:
                x_n_join = min(bx_min, mxs[0]) - (2 if spec.aquilo_heat else 1)
                x_n_end = mxs[-1] + mw
                _place_west_solid_entry(lay, data, belt_main, north_s1, x_n_join, y_n_belt, S, total_crafts_s, "in")
                _record_new_ports(belt_main, shared=(len(north_s1) == 2))
                if spec.aquilo_heat:
                    _place_belt_with_heat_gaps(lay, data, belt_main, x_n_join + 1, x_n_end - 1, y_n_belt, gap_xs_n, "in")
                    c_n = _pick_aquilo_single_col(spec.machine, north_cols, n_fl_north)
                    for mx in mxs:
                        lay.place(data, ins_name, mx + c_n, y_n_ins, N, role="in")
                    n_ins_n = 1
                else:
                    lay.belt_line(data, belt_main, [(x, y_n_belt) for x in range(x_n_join + 1, x_n_end)], E, role="in")
                    n_ins_n = 2 if len(north_cols) >= 2 else 1
                    for mx in mxs:
                        lay.place(data, ins_name, mx + north_cols[0], y_n_ins, N, role="in")
                        if len(north_cols) >= 2:
                            lay.place(data, ins_name, mx + north_cols[-1], y_n_ins, N, role="in")
                x_content_west = min(x_content_west, x_n_join - (1 if len(north_s1) == 2 else 0))
                per_m_in_rates.append(("北带输入", sum(crafts_per_m * a for _, a in north_s1), n_ins_n))
            elif north_s1 and north_s2:
                belt_alt, ug_alt = _resolve_secondary_ug(belt_main, data)
                # 对齐周期-4 编织起止点，确保全部机器完全落入 [x_w_start + 4, x_w_end - 4)
                x_w_start = ((min(bx_min, mxs[0]) - 6) // 4) * 4
                x_w_end = ((max(bx_max_end, mxs[-1] + mw) + 7) // 4) * 4
                x_a_conn, _ = _place_belt_weave(
                    lay,
                    data,
                    y_n_belt,
                    x_w_start,
                    x_w_end,
                    belt_alt,
                    ug_alt,
                    belt_main,
                    ug_main,
                    belt_a_is_input=True,
                    belt_b_is_output=False,
                )
                _place_west_solid_entry(lay, data, belt_alt, north_s1, x_a_conn, y_n_belt, S, total_crafts_s, "in1")
                _record_new_ports(belt_alt, shared=(len(north_s1) == 2))
                # 第二组固体从北侧通道接入 x_w_start + 2（2 种物品采用对向 T 型合流防满带饿死）
                x_b_join = x_w_start + 2
                if len(north_s2) == 1:
                    lay.place(data, belt_main, x_b_join, y_n_belt - 1, S, role="in")
                    lay.ports.append(
                        Port(
                            kind="in",
                            name="in2",
                            items=[north_s2[0][0]],
                            x=x_b_join,
                            y=y_n_belt - 1,
                            d=S,
                            rate=total_crafts_s * north_s2[0][1],
                        )
                    )
                    _record_new_ports(belt_main, shared=False)
                else:
                    lay.place(data, belt_main, x_b_join - 1, y_n_belt - 2, S, role="in")
                    lay.place(data, belt_main, x_b_join - 1, y_n_belt - 1, E, role="in")
                    lay.place(data, belt_main, x_b_join + 1, y_n_belt - 2, S, role="in")
                    lay.place(data, belt_main, x_b_join + 1, y_n_belt - 1, W, role="in")
                    lay.place(data, belt_main, x_b_join, y_n_belt - 1, S, role="in")
                    lay.ports.append(
                        Port(
                            kind="in",
                            name="in2_a",
                            items=[north_s2[0][0]],
                            x=x_b_join - 1,
                            y=y_n_belt - 2,
                            d=S,
                            rate=total_crafts_s * north_s2[0][1],
                        )
                    )
                    lay.ports.append(
                        Port(
                            kind="in",
                            name="in2_b",
                            items=[north_s2[1][0]],
                            x=x_b_join + 1,
                            y=y_n_belt - 2,
                            d=S,
                            rate=total_crafts_s * north_s2[1][1],
                        )
                    )
                    _record_new_ports(belt_main, shared=True)
                for mx in mxs:
                    c_a, c_b = _pick_weave_cols(north_cols, mx, x_w_start, prefer_adjacent=spec.aquilo_heat)
                    lay.place(data, ins_name, mx + c_a, y_n_ins, N, role="in")
                    lay.place(data, ins_name, mx + c_b, y_n_ins, N, role="in")
                x_content_west = min(x_content_west, x_a_conn - (1 if len(north_s1) == 2 else 0))
                per_m_in_rates.append(("北编织A输入", sum(crafts_per_m * a for _, a in north_s1), 1))
                per_m_in_rates.append(("北编织B输入", sum(crafts_per_m * a for _, a in north_s2), 1))

            # ---- 南走廊 ----
            if south_in and so_out:
                belt_alt, ug_alt = _resolve_secondary_ug(belt_main, data)
                # Aquilo 模式下若电磁厂南侧含 col=2 流体口，令 x_w_start 为奇数以保证 (col 0, col 1) 分属两条编织带，避免夹死 col=2 PTG
                x_w_start = ((min(bx_min, mxs[0]) - 6) // 4) * 4
                if spec.aquilo_heat and spec.machine == EMP and n_fl_south >= 1:
                    x_w_start -= 1
                x_w_end = x_w_start + math.ceil((max(bx_max_end, mxs[-1] + mw) + 5 - x_w_start) / 4) * 4
                x_a_conn, x_b_out = _place_belt_weave(
                    lay,
                    data,
                    y_s_belt,
                    x_w_start,
                    x_w_end,
                    belt_alt,
                    ug_alt,
                    belt_main,
                    ug_main,
                    belt_a_is_input=True,
                    belt_b_is_output=True,
                )
                _place_west_solid_entry(lay, data, belt_alt, south_in, x_a_conn, y_s_belt, N, total_crafts_s, "in_s")
                _record_new_ports(belt_alt, shared=(len(south_in) == 2))
                for mx in mxs:
                    c_in, c_out = _pick_weave_cols(south_cols, mx, x_w_start, prefer_adjacent=spec.aquilo_heat)
                    lay.place(data, ins_name, mx + c_in, y_s_ins, S, role="in")
                    lay.place(data, ins_name, mx + c_out, y_s_ins, N, role="out")
                lay.ports.append(
                    Port(kind="out", name="out", items=out_items_list, x=x_b_out, y=y_s_belt, d=E, rate=out_rate_total)
                )
                _record_new_ports(belt_main, shared=False)
                x_content_west = min(x_content_west, x_a_conn - (1 if len(south_in) == 2 else 0))
                x_content_east = max(x_content_east, x_b_out + 1)
                per_m_in_rates.append(("南编织输入", sum(crafts_per_m * a for _, a in south_in), 1))
                per_m_out_rates.append(("固体总输出", sum(crafts_per_m * gross.get(nm, 0.0) for nm, _ in so_out), 1))
            elif south_in and not so_out:
                x_s_join = bx_min - 1
                x_s_end = mxs[-1] + mw
                _place_west_solid_entry(lay, data, belt_main, south_in, x_s_join, y_s_belt, N, total_crafts_s, "in_s")
                _record_new_ports(belt_main, shared=(len(south_in) == 2))
                if spec.aquilo_heat:
                    _place_belt_with_heat_gaps(lay, data, belt_main, x_s_join + 1, x_s_end - 1, y_s_belt, gap_xs_s, "in")
                    c_s = _pick_aquilo_single_col(spec.machine, south_cols, n_fl_south)
                    for mx in mxs:
                        lay.place(data, ins_name, mx + c_s, y_s_ins, S, role="in")
                    n_ins_s = 1
                else:
                    lay.belt_line(data, belt_main, [(x, y_s_belt) for x in range(x_s_join + 1, x_s_end)], E, role="in")
                    n_ins_s = 2 if len(south_cols) >= 2 else 1
                    for mx in mxs:
                        lay.place(data, ins_name, mx + south_cols[0], y_s_ins, S, role="in")
                        if len(south_cols) >= 2:
                            lay.place(data, ins_name, mx + south_cols[-1], y_s_ins, S, role="in")
                x_content_west = min(x_content_west, x_s_join - (1 if len(south_in) == 2 else 0))
                per_m_in_rates.append(("南带输入", sum(crafts_per_m * a for _, a in south_in), n_ins_s))
            elif so_out:
                c_s = _pick_aquilo_single_col(spec.machine, south_cols, n_fl_south) if spec.aquilo_heat else south_cols[0]
                x_out_start = mxs[0] + c_s
                x_out_end = max(bx_max_end, mxs[-1] + mw)
                if spec.aquilo_heat:
                    _place_belt_with_heat_gaps(lay, data, belt_main, x_out_start, x_out_end, y_s_belt, gap_xs_s, "out")
                    for mx in mxs:
                        lay.place(data, ins_name, mx + c_s, y_s_ins, N, role="out")
                    n_ins_o = 1
                else:
                    lay.belt_line(data, belt_main, [(x, y_s_belt) for x in range(x_out_start, x_out_end + 1)], E, role="out")
                    n_ins_o = 2 if len(south_cols) >= 2 else 1
                    for mx in mxs:
                        lay.place(data, ins_name, mx + south_cols[0], y_s_ins, N, role="out")
                        if len(south_cols) >= 2:
                            lay.place(data, ins_name, mx + south_cols[-1], y_s_ins, N, role="out")
                lay.ports.append(
                    Port(kind="out", name="out", items=out_items_list, x=x_out_end, y=y_s_belt, d=E, rate=out_rate_total)
                )
                _record_new_ports(belt_main, shared=False)
                x_content_east = max(x_content_east, x_out_end + 1)
                per_m_out_rates.append(("固体总输出", sum(crafts_per_m * gross.get(nm, 0.0) for nm, _ in so_out), n_ins_o))

    # 4) 流体进出口（如有）：PTG 钻过走廊与插件塔排接入外侧水平总管
    if fl_in or fl_out:
        _place_fluid_manifolds(
            lay,
            data,
            spec.machine,
            mxs,
            my,
            mh,
            by_n,
            by_s,
            True,
            fl_in,
            fl_out,
            total_crafts_s,
            ef.productivity,
            spec.recipe,
            x_port_west=x_content_west,
            x_port_east=x_content_east,
            aquilo_heat=spec.aquilo_heat,
        )

    # 5) 单连通变电站网（中央机器排间 + 东西两翼，全部落在垂直中心覆盖南北双排插件塔）
    pole_sy = my if mh <= 3 else (my + 1)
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
        raise HighBeaconError(
            f"电线杆 {spec.pole} 无法为整块阵列提供单连通全覆盖供电"
            f"（未供电 {len(pw_rep.unpowered)} 处，电网分量 {pw_rep.components}），请改用 substation 或 medium-electric-pole"
        )

    if spec.aquilo_heat:
        lay = add_heat_pipes(lay, data)
        if lay.info.get("unheated", 0) != 0 or lay.info.get("heat_components", 0) > 1:
            raise HighBeaconError(
                f"Aquilo 防冻热网未完全闭合（unheated={lay.info.get('unheated')}, "
                f"heat_components={lay.info.get('heat_components')}），建议改用 feeding='bot' 或降低 beacons_per_machine"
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
    cov = verify_beacon_coverage(lay, data, expected_beacons=spec.beacons_per_machine, target=main_out_name or None)
    if not cov.ok:
        raise HighBeaconError(f"插件塔覆盖校验失败: {[i.detail for i in cov.issues[:5]]}")

    w, h = lay.size()
    trans = BEACON_DIST_EFF * data.beacon_profile(spec.beacons_per_machine)
    lay.info.update(
        {
            "kind": "high_beacon",
            "recipe": spec.recipe,
            "machine": spec.machine,
            "machines": n_machines,
            "feeding": spec.feeding,
            "beacons_per_machine": spec.beacons_per_machine,
            "beacons": cov.beacon_count,
            "beacon_modules": list(b_mods),
            "machine_modules": list(m_mods),
            "transmission_factor": round(trans, 6),
            "theoretical_factor": round(BEACON_DIST_EFF / math.sqrt(spec.beacons_per_machine), 6),
            "total_transmission": round(spec.beacons_per_machine * trans, 6),
            "speed_mult": round(ef.speed_mult, 6),
            "productivity_mult": round(ef.out_mult, 6),
            "power_mult": round(ef.power_mult, 6),
            "crafting_speed": round(m_obj.speed * ef.speed_mult, 6),
            "target": main_out_name,
            "rate": cov.total_outputs.get(main_out_name, cov.total_throughput) if main_out_name else cov.total_throughput,
            "inputs": cov.total_inputs,
            "outputs": cov.total_outputs,
            "machines_power_kw": cov.machines_power_kw,
            "beacons_power_kw": cov.beacons_power_kw,
            "aux_power_kw": cov.aux_power_kw,
            "power_kw": cov.total_power_kw,
            "width": w,
            "height": h,
        }
    )
    return lay
