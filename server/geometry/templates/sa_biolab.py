"""Space Age 生物实验室链（5×5 `biolab`，最多 12 种科技包）与驯化虫巢阵列（5×5 `captive-biter-spawner`）。

1. `build_biolab_array`：
   - `biolab`（5×5，速度 2.0，科技包消耗 0.5×，4 插件槽，仅 Nauvis 气压 1000）。
   - 首座生物实验室北侧 5 格 + 西侧 5 格 + 南侧 2 格 = 最多 **12 种科技包**独立进带（涵盖 7 原版 + 5 Space Age 瓶），
     全部输入口统一对齐 y=0 总线沿；相邻生物实验室之间双机械臂高速传瓶，每座配腐败清理臂排空变质农业科技包。
2. `build_captive_spawner`：
   - `captive-biter-spawner`（5×5，吃 `bioflux` 食物燃料，产 `biter-egg`，仅 Nauvis）。
   - 内置 `bioflux` 高可靠喂食带、`biter-egg` 快速出料带、近身 `laser-turret` 安全卫队（断粮叛变秒清），
     以及可选末端 `heating-tower` 溢流焚烧炉（防虫卵积压 30 分钟后孵化）。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData, bundled
from server.geometry.templates.base import E, N, S, W, Layout, Port
from server.geometry.templates.sa_machines import HEATING_TOWER, ensure_connected_power

BIOLAB = "biolab"
CAPTIVE_SPAWNER = "captive-biter-spawner"
LASER_TURRET = "laser-turret"
MAX_BIOLAB_PACKS = 12


class BiolabSpec(BaseModel):
    labs: int = Field(default=4, gt=0, le=32)
    packs: list[str] = Field(min_length=1, max_length=MAX_BIOLAB_PACKS)
    rates: dict[str, float] = Field(default_factory=dict)
    belt: str = "fast-transport-belt"
    inserter: str = "fast-inserter"
    chain_inserter: str = "fast-inserter"
    pole: str = "medium-electric-pole"
    modules: list[str] = Field(default_factory=list)
    spoilage_purge: bool = True


def build_biolab_array(spec: BiolabSpec, data: GameData | None = None) -> Layout:
    """5×5 生物实验室研究链，支持 1~12 种科技包独立进带 + 农业瓶腐败防堵清理带。"""
    data = data or bundled()
    pole = "medium-electric-pole" if (spec.pole == "small-electric-pole" and "medium-electric-pole" in data.poles) else spec.pole
    lay = Layout(name="biolab_array")
    belt = spec.belt

    # 布局坐标系：所有北向总线输入口按 3 格均匀步距排布（保证 1~12 瓶在 BusGeom(corridor=6) 全带级零拥堵走线）
    # 北口最多 5 瓶（x0 + 3*j 经阶梯弯道汇至 x0..x0+4, y=y0-2）；西口最多 5 瓶；南口最多 2 瓶。
    top = spec.packs[:5]
    west = spec.packs[5:10]
    south = spec.packs[10:12]
    port_pitch = 3
    x0 = port_pitch * (len(west) + len(south))
    y0 = max(2, len(top) + 2)

    # 1) 北侧最多 5 瓶（内侧先折弯、外侧后折弯，零交叉直达 (x0+j, y0-2)）
    for j, pack in enumerate(top):
        px = x0 + port_pitch * j
        tx = x0 + j
        if j == 0:
            lay.belt_line(data, belt, [(px, y) for y in range(0, y0 - 1)], S, role="in")
        else:
            y_turn = j
            lay.belt_line(data, belt, [(px, y) for y in range(0, y_turn)], S, role="in")
            lay.belt_line(data, belt, [(x, y_turn) for x in range(px, tx, -1)], W, role="in")
            lay.belt_line(data, belt, [(tx, y) for y in range(y_turn, y0 - 1)], S, role="in")
        lay.place(data, spec.inserter, tx, y0 - 1, N, role="in")
        lay.ports.append(Port(kind="in", name=pack, items=[pack], x=px, y=0, d=S, rate=spec.rates.get(pack, 0.0)))

    # 2) 西侧最多 5 瓶（东侧先折入 y0，越往西折入越深，零交叉）
    for i, pack in enumerate(west):
        col = x0 - port_pitch * (i + 1)
        row = y0 + i
        lay.belt_line(data, belt, [(col, y) for y in range(0, row)], S, role="in")
        lay.belt_line(data, belt, [(x, row) for x in range(col, x0 - 1)], E, role="in")
        lay.place(data, spec.inserter, x0 - 1, row, W, role="in")
        lay.ports.append(Port(kind="in", name=pack, items=[pack], x=col, y=0, d=S, rate=spec.rates.get(pack, 0.0)))

    # 3) 南侧最多 2 瓶（第 11、12 种科技包）
    if len(south) >= 1:
        p11 = south[0]
        col1 = x0 - port_pitch * (len(west) + 1)
        row1 = y0 + 6
        lay.belt_line(data, belt, [(col1, y) for y in range(0, row1)], S, role="in")
        lay.belt_line(data, belt, [(x, row1) for x in range(col1, x0 + 2)], E, role="in")
        lay.place(data, spec.inserter, x0 + 1, y0 + 5, S, role="in")
        lay.ports.append(Port(kind="in", name=p11, items=[p11], x=col1, y=0, d=S, rate=spec.rates.get(p11, 0.0)))
    if len(south) >= 2:
        p12 = south[1]
        col2 = x0 - port_pitch * (len(west) + 2)
        row2 = y0 + 7
        lay.belt_line(data, belt, [(col2, y) for y in range(0, row2)], S, role="in")
        lay.belt_line(data, belt, [(x, row2) for x in range(col2, x0 + 3)], E, role="in")
        lay.place(data, "long-handed-inserter", x0 + 2, y0 + 5, S, role="in")
        lay.ports.append(Port(kind="in", name=p12, items=[p12], x=col2, y=0, d=S, rate=spec.rates.get(p12, 0.0)))

    # 4) 生物实验室链（pitch=6：每座 5×5 + 1 列双链式传瓶臂）
    pitch = 6
    last_x = x0 + pitch * (spec.labs - 1)
    for k in range(spec.labs):
        lx = x0 + pitch * k
        lay.place(
            data,
            BIOLAB,
            lx,
            y0,
            N,
            modules=list(spec.modules) if spec.modules else None,
            role="biolab",
        )
        if k > 0:
            lay.place(data, spec.chain_inserter, lx - 1, y0 + 1, W, role="chain")
            lay.place(data, spec.chain_inserter, lx - 1, y0 + 3, W, role="chain")
            lay.place(data, pole, lx - 1, y0 + 2, N, role="power")
        if spec.spoilage_purge:
            # 清理腐败农业科技包：南侧 (lx+4, y0+5) 朝北抓出 spoilage 放到 y=y0+6（与 x0+1/x0+2 南进带错开）
            sx = lx + 4
            lay.place(
                data,
                spec.inserter,
                sx,
                y0 + 5,
                N,
                filter="spoilage",
                spoil_priority="spoiled-first",
                role="spoilage",
            )

    if spec.spoilage_purge:
        spoil_start = x0 + 4
        spoil_end = last_x + 5
        lay.belt_line(data, belt, [(x, y0 + 6) for x in range(spoil_start, spoil_end + 1)], E, role="spoilage")
        lay.place(data, spec.inserter, spoil_end + 1, y0 + 6, W, role="spoilage")
        lay.place(data, "steel-chest", spoil_end + 2, y0 + 6, N, role="spoilage")

    # 首座、北沿与末座周围供电杆（避开已占格并确保与总线走廊电网单连通）
    occ_now = lay.occupancy()
    for px, py in (
        (x0 + 1, 0),
        (x0 - 1, y0 - 1),
        (x0 + 5, y0 - 1),
        (x0, y0 + 5),
        (last_x + 5, y0 + 2),
    ):
        if px >= 0 and py >= 0 and (px, py) not in occ_now:
            lay.place(data, pole, px, py, N, role="power")
            occ_now[(px, py)] = len(lay.entities) - 1
    ensure_connected_power(lay, data, pole)

    w, h = lay.size()
    lay.info = {
        "kind": "sa_biolab",
        "labs": spec.labs,
        "packs": list(spec.packs),
        "science_drain": 0.5,
        "width": w,
        "height": h,
    }
    return lay


# ---------------------------------------------------------------------------
# 2. 驯化虫巢阵列（5×5 captive-biter-spawner + 激光安全卫队 + 可选虫卵焚烧炉）
# ---------------------------------------------------------------------------


class CaptiveSpawnerSpec(BaseModel):
    count: int = Field(default=2, gt=0, le=16)
    belt: str = "fast-transport-belt"
    inserter: str = "fast-inserter"
    pole: str = "medium-electric-pole"
    turrets_per_spawner: int = Field(default=2, ge=0, le=4)
    egg_burner: bool = True         # 溢流虫卵自动焚烧防孵化


def build_captive_spawner(spec: CaptiveSpawnerSpec, data: GameData | None = None) -> Layout:
    """5×5 驯化虫巢阵列：bioflux 进料 + biter-egg 优先快速导出 + 溢流加热塔防孵化 + 激光炮塔安全卫队。"""
    data = data or bundled()
    lay = Layout(name="captive_spawner")
    belt = spec.belt
    spl = data.splitter_for(belt)

    pitch = 7
    sxs = [2 + pitch * k for k in range(spec.count)]
    last_sx = sxs[-1]
    sy = 4  # 虫巢 5×5 占 y=4..8

    # 每座驯化虫巢 30s 产 5 颗虫卵 = 1/6 颗/秒；bioflux 100 kW / 6 MJ ≈ 0.017/s
    egg_rate = round(spec.count * (5.0 / 30.0), 4)
    bioflux_rate = round(spec.count * 0.02, 4)

    # 1) 北侧 bioflux 燃料带（(1,0) 入口 → y=2 东行，与 (0,0..10) 虫卵带及 y=0..1 炮塔完全错开）
    lay.belt_line(data, belt, [(1, 0), (1, 1)], S, role="fuel")
    lay.belt_line(data, belt, [(x, 2) for x in range(1, last_sx + 3)], E, role="fuel")
    lay.ports.append(Port(kind="in", name="bioflux", items=["bioflux"], x=1, y=0, d=S, rate=bioflux_rate))

    # 2) 南侧虫卵收集带 y=10 西行 → 优先北出成品口 (0,0)，溢流进西侧加热塔销毁（防 30 分钟孵化）
    lay.belt_line(data, belt, [(x, 10) for x in range(last_sx + 3, 1, -1)], W, role="out")
    if spec.egg_burner:
        # 朝西分流器占 (1, 10..11)：右手北格 (1, 10) 优先向西到 (0, 10) 北出 (0, 0)；
        # 左手南格 (1, 11) 溢流向西经 (0, 11) 喂西侧加热塔 (-4..-2, 10..12)
        lay.place(data, spl, 1, 10, W, out_prio="right", role="egg-guard")
        lay.place(data, belt, 0, 10, N, role="out")
        lay.belt_line(data, belt, [(0, y) for y in range(9, -1, -1)], N, role="out")
        lay.ports.append(Port(kind="out", name="out", items=["biter-egg"], x=0, y=0, d=N, rate=egg_rate))
        lay.place(data, belt, 0, 11, W, role="egg-burner")
        lay.place(data, spec.inserter, -1, 11, E, role="egg-burner")
        lay.place(data, HEATING_TOWER, -4, 10, N, role="egg-burner")
    else:
        lay.place(data, belt, 1, 10, W, role="out")
        lay.belt_line(data, belt, [(0, y) for y in range(10, -1, -1)], N, role="out")
        lay.ports.append(Port(kind="out", name="out", items=["biter-egg"], x=0, y=0, d=N, rate=egg_rate))

    # 3) 驯化虫巢本体 + 喂食臂 + 出卵臂 + 激光安全卫队（南侧 y=11..12）
    has_egg_recipe = "biter-egg" in data.recipes
    for sx in sxs:
        lay.place(
            data,
            CAPTIVE_SPAWNER,
            sx,
            sy,
            N,
            recipe="biter-egg" if has_egg_recipe else None,
            role="captive-spawner",
        )
        # 北侧 bioflux 喂食臂
        lay.place(data, spec.inserter, sx + 2, 3, N, filter="bioflux", role="fuel")
        # 南侧虫卵快速抽离臂（2 台加速清空，防止在巢内积压）
        lay.place(data, spec.inserter, sx + 1, 9, N, filter="biter-egg", role="out")
        lay.place(data, spec.inserter, sx + 3, 9, N, filter="biter-egg", role="out")
        # 安全卫队：南侧 y=11..12 紧贴布设激光炮塔（断粮叛变立即击毁）
        if spec.turrets_per_spawner >= 1:
            lay.place(data, LASER_TURRET, sx, 11, N, role="guard")
        if spec.turrets_per_spawner >= 2:
            lay.place(data, LASER_TURRET, sx + 3, 11, N, role="guard")
        if spec.turrets_per_spawner >= 3:
            lay.place(data, LASER_TURRET, sx, 0, S, role="guard")
        if spec.turrets_per_spawner >= 4:
            lay.place(data, LASER_TURRET, sx + 3, 0, S, role="guard")
        # 供电杆（空列 sx+5，y=3 与 y=11）
        lay.place(data, spec.pole, sx + 5, 3, N, role="power")
        lay.place(data, spec.pole, sx + 5, 11, N, role="power")

    ensure_connected_power(lay, data, spec.pole)
    w, h = lay.size()
    lay.info = {
        "kind": "sa_captive_spawner",
        "count": spec.count,
        "turrets": spec.count * spec.turrets_per_spawner,
        "egg_burner": spec.egg_burner,
        "egg_rate": egg_rate,
        "bioflux_rate": bioflux_rate,
        "width": w,
        "height": h,
    }
    return lay
