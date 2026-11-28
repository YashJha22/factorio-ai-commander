"""Fulgora 废料回收分拣 + 溢流防堵销毁回路模板（2×4 `recycler`）。

Fulgora 核心机制：
- 废料 `scrap` 经回收机 `recycler`（2×4，速度 0.5，4 插件槽，180 kW）拆出 12 种产物：
  `iron-gear-wheel`(20%)、`solid-fuel`(7%)、`concrete`(6%)、`ice`(5%)、`steel-plate`(4%)、
  `battery`(4%)、`stone`(4%)、`advanced-circuit`(3%)、`copper-cable`(3%)、
  `processing-unit`(2%)、`low-density-structure`(2%)、`holmium-ore`(1%)。
- 二次回收（`input_item != "scrap"`）：在 Fulgora 无铁/铜/煤/石矿的情况下，直接将废料拆出的
  `iron-gear-wheel` / `low-density-structure` / `processing-unit` / `advanced-circuit` / `concrete`
  送入 `recycler` 自动按 25% 配方逆向拆解，获得 `iron-plate` / `copper-plate` / `plastic-bar` /
  `electronic-circuit` / `stone-brick`（零假矿）。
- **极致紧凑三层纵向布局**：
  1. 北层（`y=0..7`）：3 列/路紧缩过滤分拣 + `y=2` 顶置溢流带（每路出口直通总线 `y=0`）；
  2. 中层（`y=9..15`）：内嵌在分拣区正下方的防堵销毁回收机闭环（不额外占总线横向宽度）；
  3. 南层（`y=17+`）：自动按宽度折行的双排/四排对顶回收机阵（共用中央收集带经 `x=3` 回送上层）。
- **防死锁设计（绝对核心）**：任一分拣支路堵满时，通过第二级优先分流器把溢流物品汇入
  `y=2` 溢流销毁带，送进中层销毁回收机循环（`void_recyclers`）持续粉碎至清零。
"""

from __future__ import annotations

import math
from typing import Any

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData, bundled
from server.geometry.templates.base import E, N, S, W, Layout, Port
from server.geometry.templates.sa_machines import add_heat_pipes, ensure_connected_power

RECYCLER = "recycler"
SCRAP_YIELDS: dict[str, float] = {
    "holmium-ore": 0.01,
    "processing-unit": 0.02,
    "low-density-structure": 0.02,
    "advanced-circuit": 0.03,
    "battery": 0.04,
    "steel-plate": 0.04,
    "ice": 0.05,
    "stone": 0.04,
    "concrete": 0.06,
    "solid-fuel": 0.07,
    "copper-cable": 0.03,
    "iron-gear-wheel": 0.20,
}
SCRAP_OUTPUTS: tuple[str, ...] = tuple(SCRAP_YIELDS.keys())

# Fulgora 二次拆解表（Factorio 2.1 recycler 为 furnace 型，自动返回 25% 原料，耗时 = 原配方时间 / 16）
SECONDARY_RECYCLE: dict[str, dict[str, Any]] = {
    "iron-gear-wheel": {
        "in_per_rec": 4.0,          # 单 fast-inserter 稳态喂料上限；每台出 2.0 iron-plate/s
        "yields": {"iron-plate": 0.5},
    },
    "low-density-structure": {
        "in_per_rec": 8.0 / 15.0,   # 0.5 / (15/16) = 0.5333 LDS/s -> 2.667 铜 + 0.667 塑料 + 0.267 钢
        "yields": {"copper-plate": 5.0, "plastic-bar": 1.25, "steel-plate": 0.5},
    },
    "processing-unit": {
        "in_per_rec": 8.0 / 10.0,   # 0.5 / (10/16) = 0.8 PU/s -> 4.0 绿板 + 0.4 红板
        "yields": {"electronic-circuit": 5.0, "advanced-circuit": 0.5},
    },
    "advanced-circuit": {
        "in_per_rec": 8.0 / 6.0,    # 1.333 AC/s -> 0.667 塑料 + 1.333 铜线 + 0.667 绿板
        "yields": {"plastic-bar": 0.5, "copper-cable": 1.0, "electronic-circuit": 0.5},
    },
    "concrete": {
        "in_per_rec": 8.0 / 10.0,   # 0.8 concrete/s -> 0.1 stone-brick + 0.02 iron-ore
        "yields": {"stone-brick": 0.125, "iron-ore": 0.025},
    },
}


def recycle_yields(input_item: str) -> tuple[float, dict[str, float]]:
    """返回 (单台回收机输入吞吐/s, {产出物品: 单件输入产率})。"""
    if input_item == "scrap":
        return 2.5, SCRAP_YIELDS
    info = SECONDARY_RECYCLE.get(input_item)
    if info is not None:
        return float(info["in_per_rec"]), dict(info["yields"])
    return 2.5, SCRAP_YIELDS


class ScrapSortSpec(BaseModel):
    recyclers: int = Field(default=4, gt=0, le=64)
    input_item: str = "scrap"
    in_rate: float | None = Field(default=None, gt=0)
    outputs: list[str] = Field(default_factory=lambda: list(SCRAP_OUTPUTS))
    belt: str = "fast-transport-belt"
    inserter: str = "fast-inserter"
    pole: str = "medium-electric-pole"
    void_recyclers: int = Field(default=2, ge=0, le=8)
    modules: list[str] = Field(default_factory=list)
    aquilo_heat: bool = False


def build_scrap_recycler(spec: ScrapSortSpec, data: GameData | None = None) -> Layout:
    """构建紧凑三层纵向回收阵列（3 列/路分拣出口 + 内嵌防堵销毁闭环 + 自动折行对顶回收机阵）。"""
    data = data or bundled()
    lay = Layout(name="scrap_recycler" if spec.input_item == "scrap" else f"recycle_{spec.input_item}")
    belt = spec.belt
    spl = data.splitter_for(belt)
    ug = data.underground_for(belt)
    belt_cap = data.belts[belt].items_per_s

    in_per_rec, yields = recycle_yields(spec.input_item)
    n_rec = spec.recyclers
    max_in_rate = n_rec * in_per_rec
    total_in_rate = min(max_in_rate, float(spec.in_rate)) if spec.in_rate is not None else max_in_rate

    use_scrap_recipe = spec.input_item == "scrap" and "scrap-recycling" in data.recipes
    rec_recipe = "scrap-recycling" if use_scrap_recipe else None
    rec_smelts = None if use_scrap_recipe else (spec.input_item if spec.input_item in data.recipes else None)
    pure_direct = (
        spec.void_recyclers == 0
        and len(spec.outputs) == 1
        and len(yields) == 1
        and spec.outputs[0] in yields
    )

    # 北侧总线接电柱（(1, 0) 在所有单/双入口与纯直出模式下均空置，确保任何电杆档位与 BusManager 主干单连通）
    lay.place(data, spec.pole, 1, 0, N, role="power")

    # ---- 1) 北层：3 列/路紧缩分拣出口（Aquilo 防冻扩为 4 列/路留热管竖通道，y=0..7） + 中层：内嵌防堵销毁闭环（y=9..15） ----
    output_rates: dict[str, float] = {}
    if pure_direct:
        sort_width_x = 6
        y_rec0 = 2
    else:
        sort_pitch = 4 if spec.aquilo_heat else 3
        sort_start_x = 7 if spec.aquilo_heat else 4
        n_out = len(spec.outputs)
        sort_end_x = sort_start_x + sort_pitch * n_out
        lay.place(data, belt, 3, 7, E, role="sort")
        if spec.aquilo_heat:
            # 在 (5, 7) 留 1 格地下带通道，供热管从南层直通西北侧 (3..5, 0..6)
            lay.place(data, ug, 4, 7, E, ug="input", role="sort")
            lay.place(data, ug, 6, 7, E, ug="output", role="sort")
        for idx, item in enumerate(spec.outputs):
            sx = sort_start_x + sort_pitch * idx
            # 主过滤分流器（(sx, 6..7) 朝东 E）：北格滤出 item，南格继续东行
            lay.place(data, spl, sx, 6, E, filter=item, out_prio="left", role="sort")
            if spec.aquilo_heat:
                # 在 (sx+2, 7) 留 1 格地下带间隙，供热管穿入每个分拣舱
                lay.place(data, ug, sx + 1, 7, E, ug="input", role="sort")
                lay.place(data, ug, sx + 3, 7, E, ug="output", role="sort")
            else:
                lay.belt_line(data, belt, [(sx + 1, 7), (sx + 2, 7)], E, role="sort")
            # 北格折北进第二级防堵优先分流器（(sx+1..sx+2, 4) 朝北 N）
            lay.place(data, belt, sx + 1, 6, N, role="sort-out")
            lay.place(data, belt, sx + 1, 5, N, role="sort-out")
            lay.place(data, spl, sx + 1, 4, N, out_prio="left", role="overflow-guard")
            # 左路优先出口：经 (sx+1, 3)->(sx+1, 1) 地下带跨过 y=2 溢流带直通总线 (sx+1, 0)（零侧插地下带）
            lay.place(data, ug, sx + 1, 3, N, ug="input", role="out")
            lay.place(data, ug, sx + 1, 1, N, ug="output", role="out")
            lay.place(data, belt, sx + 1, 0, N, role="out")
            out_r = total_in_rate * yields.get(item, 0.02)
            output_rates[item] = out_r
            lay.ports.append(Port(kind="out", name=f"out_{item}", items=[item], x=sx + 1, y=0, d=N, rate=out_r))
            # 右路溢流口：直上汇入 y=2 顶置溢流带
            lay.place(data, belt, sx + 2, 3, N, role="void")
            if spec.aquilo_heat:
                if idx % 2 == 0 or idx == n_out - 1:
                    lay.place(data, spec.pole, sx, 5, N, role="power")
            else:
                if idx % 2 == 0 or idx == n_out - 1:
                    lay.place(data, spec.pole, sx, 1, N, role="power")
                if idx % 2 == 0:
                    lay.place(data, spec.pole, sx, 5, N, role="power")

        # 主干尾部杂物沿 sort_end_x 折北汇入 y=2 溢流带
        lay.belt_line(data, belt, [(sort_end_x, y) for y in range(7, 2, -1)], N, role="void")
        v_start = 5  # x=4 留 1 格净空，绝不与 x=3 上行分拣带接触
        v_n = spec.void_recyclers
        v_pitch = 3 if spec.aquilo_heat else 2
        v_east = v_start + v_pitch * v_n
        v_ret = (v_east + 1) if spec.aquilo_heat else v_east
        x_turn = max(sort_end_x + 1, (v_ret + 1) if v_n > 0 else (sort_end_x + 1))
        ov_start = (sort_start_x + 2) if n_out else sort_end_x
        if spec.aquilo_heat and n_out > 0:
            # Aquilo 模式下在每个下一舱的 (next_sx, 2) 留 1 格地下带通道，供热管穿至北沿 y=0..1
            for idx in range(n_out):
                sx = sort_start_x + sort_pitch * idx
                lay.place(data, belt, sx + 2, 2, E, role="void")
                if idx < n_out - 1:
                    lay.place(data, ug, sx + 3, 2, E, ug="input", role="void")
                    lay.place(data, ug, sx + 5, 2, E, ug="output", role="void")
                else:
                    lay.belt_line(data, belt, [(x, 2) for x in range(sx + 3, x_turn)], E, role="void")
        else:
            lay.belt_line(data, belt, [(x, 2) for x in range(ov_start, x_turn)], E, role="void")
        sort_width_x = x_turn

        if v_n > 0:
            # 溢流从 (x_turn, 2) 沿最东列南下至 y=9，西行喂给内嵌在 y=11..14 的销毁回收机闭环
            lay.belt_line(data, belt, [(x_turn, y) for y in range(2, 9)], S, role="void")
            if spec.aquilo_heat:
                # 在每个销毁机东侧间隙列留 1 格地下带通道，供 Aquilo 热管穿行进出 y=10..14
                gap_xs = {v_start + v_pitch * k + 2 for k in range(v_n)}
                x = x_turn
                while x >= v_start:
                    if (x - 1) in gap_xs and x - 2 >= v_start:
                        lay.place(data, ug, x, 9, W, ug="input", role="void")
                        lay.place(data, ug, x - 2, 9, W, ug="output", role="void")
                        x -= 3
                    else:
                        lay.place(data, belt, x, 9, W, role="void")
                        x -= 1
            else:
                lay.belt_line(data, belt, [(x, 9) for x in range(x_turn, v_start - 1, -1)], W, role="void")
            for k in range(v_n):
                vx = v_start + v_pitch * k
                lay.place(data, spec.inserter, vx, 10, N, role="void")
                lay.place(data, RECYCLER, vx, 11, S, role="void-recycler")
                if spec.aquilo_heat:
                    lay.place(data, spec.pole, vx + 1, 10, N, role="power")
                elif k % 2 == 0 or k == v_n - 1:
                    lay.place(data, spec.pole, vx + 1, 10, N, role="power")
            # 销毁回收机南口直落 y=15 回流带东行至 v_ret，北上重新并入 y=9 闭环（每圈销毁 75% 至清零）
            if spec.aquilo_heat:
                lay.place(data, belt, v_start, 15, E, role="void")
                for k in range(v_n):
                    vx = v_start + v_pitch * k
                    lay.place(data, ug, vx + 1, 15, E, ug="input", role="void")
                    lay.place(data, ug, vx + 3, 15, E, ug="output", role="void")
            else:
                lay.belt_line(data, belt, [(x, 15) for x in range(v_start, v_ret)], E, role="void")
            lay.belt_line(data, belt, [(v_ret, y) for y in range(15, 9, -1)], N, role="void")
            y_rec0 = 17
        else:
            y_rec0 = 9

    # ---- 2) 南层：紧凑自动折行对顶回收机阵（pitch=2；Aquilo 防冻时 pitch=3 且 rec_x0=5 留出 x=4 热管竖通道） ----
    pitch = 3 if spec.aquilo_heat else 2
    rec_x0 = 5 if spec.aquilo_heat else 4
    # 按上层分拣宽度自动折行：保证大枢纽（如 38 台回收机）宽度与分拣区齐平而不横向膨胀
    max_cols = max(8, (sort_width_x - rec_x0 + 1) // pitch)
    n_pairs = max(1, math.ceil(n_rec / (2 * max_cols)))
    # 把 n_rec 均匀分到 n_pairs 对（最多 2*n_pairs 排）
    rem = n_rec
    pairs: list[tuple[int, int]] = []
    for pi in range(n_pairs):
        left_pairs = n_pairs - pi
        take = math.ceil(rem / left_pairs)
        rem -= take
        nt = (take + 1) // 2
        nb = take // 2
        pairs.append((nt, nb))

    pair_stride = 15
    pole_step = 2 if (spec.pole == "small-electric-pole" or spec.aquilo_heat) else 3
    # 收集全部活跃输入行 [(ry, row_recyclers, row_east)]
    in_rows: list[tuple[int, int, int]] = []
    y_col_last = y_rec0 + 6
    def _h_belt(x_start: int, x_end: int, ry: int, d_dir: int, role: str, gap_xs: set[int]) -> None:
        """水平传送带：Aquilo 防冻模式下在间隙列用 1 格地下带跨过，供热管纵向连通全阵。"""
        if not spec.aquilo_heat or not gap_xs:
            xs = range(x_start, x_end + 1) if d_dir == E else range(x_start, x_end - 1, -1)
            lay.belt_line(data, belt, [(x, ry) for x in xs], d_dir, role=role)
            return
        if d_dir == E:
            x = x_start
            while x <= x_end:
                if (x + 1) in gap_xs and x + 2 <= x_end:
                    lay.place(data, ug, x, ry, E, ug="input", role=role)
                    lay.place(data, ug, x + 2, ry, E, ug="output", role=role)
                    x += 3
                else:
                    lay.place(data, belt, x, ry, E, role=role)
                    x += 1
        else:
            x = x_start
            while x >= x_end:
                if (x - 1) in gap_xs and x - 2 >= x_end:
                    lay.place(data, ug, x, ry, W, ug="input", role=role)
                    lay.place(data, ug, x - 2, ry, W, ug="output", role=role)
                    x -= 3
                else:
                    lay.place(data, belt, x, ry, W, role=role)
                    x -= 1

    for pi, (nt, nb) in enumerate(pairs):
        py = y_rec0 + pair_stride * pi
        top_rxs = [rec_x0 + pitch * k for k in range(nt)]
        top_east = top_rxs[-1] + 1
        rec_gaps = {rx + 2 for rx in top_rxs} if spec.aquilo_heat else set()
        in_rows.append((py, nt, top_east))
        for idx, rx in enumerate(top_rxs):
            lay.place(data, spec.inserter, rx, py + 1, N, role="in")
            lay.place(
                data, RECYCLER, rx, py + 2, S,
                recipe=rec_recipe,
                smelts=rec_smelts,
                modules=list(spec.modules) if spec.modules else None,
                role="scrap-recycler",
            )
            if idx % pole_step == 0 or idx == nt - 1:
                lay.place(data, spec.pole, rx + 1, py + 1, N, role="power")
        y_col = py + 6
        y_col_last = y_col
        _h_belt(top_east, 4, y_col, W, "sort", rec_gaps)
        if nb > 0:
            bot_rxs = [rec_x0 + pitch * k for k in range(nb)]
            bot_east = bot_rxs[-1] + 1
            in_rows.append((py + 12, nb, bot_east))
            for idx, rx in enumerate(bot_rxs):
                lay.place(
                    data, RECYCLER, rx, py + 7, N,
                    recipe=rec_recipe,
                    smelts=rec_smelts,
                    modules=list(spec.modules) if spec.modules else None,
                    role="scrap-recycler",
                )
                lay.place(data, spec.inserter, rx, py + 11, S, role="in")
                if idx % pole_step == 0 or idx == nb - 1:
                    lay.place(data, spec.pole, rx + 1, py + 11, N, role="power")

    # ---- 3) 西侧多路进料干线（x=0 / x=2）与 x=3 上行收集干线（地下跨过所有输入行，零交叉） ----
    two_in = len(in_rows) >= 2 and total_in_rate > belt_cap + 1e-6
    all_rec_gaps = (
        ({4} | {rec_x0 + pitch * k + 2 for k in range(max(nt for nt, _ in pairs))})
        if spec.aquilo_heat
        else set()
    )

    def _v_in_belt(col_x: int, y_from: int, y_to: int, aq_west_gate: bool) -> None:
        if aq_west_gate and col_x == 0 and y_from <= 4 and y_to >= 7:
            # 在 (0, 5) 留 1 格地下带通道，供 Aquilo 热管从西沿进入 x=1 夹缝温暖双路输入带
            lay.belt_line(data, belt, [(0, y) for y in range(y_from, 4)], S, role="in")
            lay.place(data, ug, 0, 4, S, ug="input", role="in")
            lay.place(data, ug, 0, 6, S, ug="output", role="in")
            lay.belt_line(data, belt, [(0, y) for y in range(7, y_to)], S, role="in")
        else:
            lay.belt_line(data, belt, [(col_x, y) for y in range(y_from, y_to)], S, role="in")

    def _feed_group(col_x: int, rows: list[tuple[int, int, int]], port_name: str, grp_rate: float) -> None:
        lay.ports.append(Port(kind="in", name=port_name, items=[spec.input_item], x=col_x, y=0, d=S, rate=grp_rate))
        aq_gate = bool(spec.aquilo_heat and two_in and col_x == 0)
        if len(rows) == 1:
            ry, _, r_east = rows[0]
            _v_in_belt(col_x, 0, ry, aq_gate)
            _h_belt(col_x, r_east, ry, E, "in", all_rec_gaps)
            return
        # 多行进料：在每条中间行上方 ry-1 放朝南分流器，一路东行喂当前行，另一路继续南下喂余下行
        cur_x = col_x
        cur_y = 0
        for idx, (ry, _, r_east) in enumerate(rows):
            if idx < len(rows) - 1:
                _v_in_belt(cur_x, cur_y, ry - 1, aq_gate and idx == 0)
                if cur_x == 0:
                    lay.place(data, spl, 0, ry - 1, S, role="in")
                    _h_belt(1, r_east, ry, E, "in", all_rec_gaps)
                    cur_x, cur_y = 0, ry
                else:
                    # cur_x == 2：分流器放 (1..2, ry-1)，右路 (2, ry) 东行喂当前行，左路 (1, ry..) 南下喂下一行
                    lay.place(data, spl, 1, ry - 1, S, role="in")
                    _h_belt(2, r_east, ry, E, "in", all_rec_gaps)
                    cur_x, cur_y = 1, ry
            else:
                _v_in_belt(cur_x, cur_y, ry, aq_gate and idx == 0)
                _h_belt(cur_x, r_east, ry, E, "in", all_rec_gaps)

    if two_in:
        # 选使两组回收机台数最均衡的切分点；只要两边吞吐均能承接均分，则按 50/50 均分匹配 _raw_lane 双带分配
        mid = min(range(1, len(in_rows)), key=lambda i: abs(sum(r[1] for r in in_rows[:i]) - n_rec / 2.0))
        cap1 = sum(r[1] for r in in_rows[:mid]) * in_per_rec
        cap2 = sum(r[1] for r in in_rows[mid:]) * in_per_rec
        if total_in_rate <= 2.0 * min(cap1, cap2) + 1e-9:
            rate1 = rate2 = total_in_rate / 2.0
        elif cap1 <= cap2:
            rate1, rate2 = cap1, total_in_rate - cap1
        else:
            rate2, rate1 = cap2, total_in_rate - cap2
        _feed_group(2, in_rows[:mid], f"in_{spec.input_item}_2", rate1)
        _feed_group(0, in_rows[mid:], f"in_{spec.input_item}", rate2)
    else:
        _feed_group(0, in_rows, f"in_{spec.input_item}", total_in_rate)

    # x=3 上行收集干线：从最南收集行 y_col_last 直上至 y=7（或纯净直出至 y=0），遇到输入行 ry 用 1 格地下带跨过
    # Aquilo 模式下每对回收机中段 (3, py+4) 同样留 1 格地下带通道，把 x=4 热管主干横向连通到西侧 x=2 夹缝
    in_row_ys = {ry for ry, _, _ in in_rows}
    aq_col_gaps = {y_rec0 + pair_stride * pi + 4 for pi in range(n_pairs)} if spec.aquilo_heat else set()
    skip_ys = in_row_ys | aq_col_gaps
    top_y = 0 if pure_direct else 8
    y = y_col_last
    while y >= top_y:
        if spec.aquilo_heat and (y - 1) in in_row_ys and (y - 4) in in_row_ys and y - 5 >= top_y:
            # 一次 5 格地下跨越相邻两对的输入行 (y-1 与 y-4)，同时打开中间 (3, y-2..y-3) 两格给热管横穿 x=2..4
            lay.place(data, ug, 3, y, N, ug="input", role="sort")
            lay.place(data, ug, 3, y - 5, N, ug="output", role="sort")
            y -= 6
        elif y - 1 in skip_ys and y - 2 >= top_y:
            lay.place(data, ug, 3, y, N, ug="input", role="sort")
            lay.place(data, ug, 3, y - 2, N, ug="output", role="sort")
            y -= 3
        else:
            lay.place(data, belt, 3, y, N, role="out" if pure_direct and y == 0 else "sort")
            y -= 1
    if pure_direct:
        item = spec.outputs[0]
        out_r = total_in_rate * yields.get(item, 0.02)
        output_rates[item] = out_r
        lay.ports.append(Port(kind="out", name=f"out_{item}", items=[item], x=3, y=0, d=N, rate=out_r))

    total_out_rate = sum(total_in_rate * y_val for y_val in yields.values())
    if total_out_rate > belt_cap + 1e-9:
        lay.warnings.append(
            f"回收总产出 {total_out_rate:.2f}/s 超过单条收集带 {belt}（{belt_cap:g}/s），建议升级传送带或拆分模块"
        )

    ensure_connected_power(lay, data, spec.pole)
    if spec.aquilo_heat:
        lay = add_heat_pipes(lay, data)

    w, h = lay.size()
    lay.info.update(
        {
            "kind": "sa_scrap_recycler",
            "input_item": spec.input_item,
            "recyclers": n_rec,
            "void_recyclers": spec.void_recyclers,
            "outputs": list(spec.outputs),
            "scrap_rate": total_in_rate,
            "input_rate": total_in_rate,
            "output_rates": output_rates,
            "width": w,
            "height": h,
        }
    )
    return lay
