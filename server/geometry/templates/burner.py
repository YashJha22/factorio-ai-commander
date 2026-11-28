"""燃烧时代（零电力开荒）布局模板：热矿机互怼煤圈、热矿机直插石炉、自供煤热能煤矿带、开局研究区与极简建材区。

2×2 热能采矿机（burner-mining-drill）的出矿格（实测与原版约定一致）：
- 朝北 N(0)：(x, y-1)
- 朝东 E(4)：(x+2, y)
- 朝南 S(8)：(x+1, y+2)
- 朝西 W(12)：(x-1, y+1)

因为热能采矿机出矿口不对称，所有热矿机模板只做 90° 纯旋转（rotate_burner_layout, k in 0..3），不做镜像翻转。
"""

from __future__ import annotations

from server.rules.gamedata import GameData, bundled
from server.geometry.templates.base import E, Layout, N, Port, S, Tile, W
from server.geometry.templates.mining import orient

BURNER_COAL_GROSS_S = 0.25      # 单台热矿机挖煤毛速率（0.25 煤/秒）
BURNER_COAL_NET_S = 0.2125      # 扣除自身 150 kW / 4 MJ = 0.0375 煤/秒 后的净速率


def burner_drill_drop(x: int, y: int, d: int) -> Tile:
    """2×2 热能采矿机左上角在 (x, y)、朝向 d 时的出矿落点格。"""
    if d == N:
        return (x, y - 1)
    if d == E:
        return (x + 2, y)
    if d == S:
        return (x + 1, y + 2)
    if d == W:
        return (x - 1, y + 1)
    raise ValueError(f"不支持的热矿机朝向: {d}")


def rotate_burner_layout(lay: Layout, k: int) -> Layout:
    """按顺时针 90°×k 旋转布局（绝不镜像，保持 2×2 热矿机出矿口几何精确）。"""
    return orient(lay, k % 4, flip=False)


def build_burner_coal_loop(drills: int = 4, data: GameData | None = None) -> Layout:
    """无电自循环热能挖煤圈（热能采矿机首尾互插燃料槽，无需传送带与机械臂）。

    - drills == 2：4×2 双机互怼（存 100 煤）
    - drills == 4：4×4 四机闭环（存 200 煤，净产 0.85 煤/秒）
    - drills > 4（偶数）：向下叠放双机互怼对
    """
    if drills < 2 or drills % 2 != 0:
        raise ValueError("热矿机煤圈台数必须是 >= 2 的偶数")
    data = data or bundled()
    lay = Layout(name=f"burner-coal-loop:{drills}")
    if drills == 4:
        lay.place(data, "burner-mining-drill", 0, 0, E, role="drill")
        lay.place(data, "burner-mining-drill", 2, 0, S, role="drill")
        lay.place(data, "burner-mining-drill", 2, 2, W, role="drill")
        lay.place(data, "burner-mining-drill", 0, 2, N, role="drill")
    else:
        for row in range(drills // 2):
            y = 2 * row
            lay.place(data, "burner-mining-drill", 0, y, E, role="drill")
            lay.place(data, "burner-mining-drill", 2, y, W, role="drill")
    lay.info = {
        "kind": "burner_coal_loop",
        "drills": drills,
        "net_coal_s": round(drills * BURNER_COAL_NET_S, 4),
    }
    return lay


def build_burner_smelt_row(pairs: int = 4, resource: str = "iron-ore", data: GameData | None = None) -> Layout:
    """一排热能采矿机直接出矿进石炉（0 传送带、0 机械臂、0 电力）。

    本地朝向（k=0）：
    - y=0..1：pairs 台 burner-mining-drill 朝南 S 紧贴排列（宽 2*pairs）
    - y=2..3：pairs 座 stone-furnace 紧贴南侧，精准接住每台热矿机的 (2*i+1, 2) 出矿格
    """
    if pairs < 1:
        raise ValueError("pairs 必须 >= 1")
    data = data or bundled()
    smelts = {"iron-ore": "iron-plate", "copper-ore": "copper-plate", "stone": "stone-brick"}.get(resource, "iron-plate")
    lay = Layout(name=f"burner-smelt:{resource}:{pairs}")
    for i in range(pairs):
        x = 2 * i
        lay.place(data, "burner-mining-drill", x, 0, S, role="drill")
        lay.place(data, "stone-furnace", x, 2, N, smelts=smelts, role="smelt")
    lay.info = {
        "kind": "burner_smelt",
        "resource": resource,
        "product": smelts,
        "pairs": pairs,
        "rate": round(pairs * 0.25, 4),
    }
    return lay


def build_burner_chest_row(drills: int = 2, resource: str = "stone", chest: str = "wooden-chest",
                           data: GameData | None = None) -> Layout:
    """一排热能采矿机直接出矿进箱子（适合石头开荒采集，避免落地面）。"""
    if drills < 1:
        raise ValueError("drills 必须 >= 1")
    data = data or bundled()
    lay = Layout(name=f"burner-chest:{resource}:{drills}")
    for i in range(drills):
        x = 2 * i
        lay.place(data, "burner-mining-drill", x, 0, S, role="drill")
        lay.place(data, chest, x + 1, 2, N, role="buffer")
    lay.info = {
        "kind": "burner_chest",
        "resource": resource,
        "drills": drills,
        "chest": chest,
        "rate": round(drills * 0.25, 4),
    }
    return lay


def build_burner_coal_mine(drills: int = 4, belt: str = "transport-belt", data: GameData | None = None) -> Layout:
    """0 电力自供煤热能煤矿阵列（给首座蒸汽电站铺纯黄带供煤，在解锁电动采矿机之前就能永续发电）。

    本地几何（k=0，紧凑 100% 密度，宽 2*drills、高 4）：
    - y=0..1：drills 台 burner-mining-drill 朝南 S 紧贴排布在 (2*i, 0)，出矿格为 (2*i+1, 2)
    - y=2：(2*i+1, 2) 放一节朝南黄带汇入主带；(2*i, 2) 放 burner-inserter 朝南（从 (2*i, 3) 主煤带抓煤自供燃料并塞进 (2*i, 1) 热矿机）
    - y=3：主煤带从 (2*drills-1, 3) 一路向西流到 (0, 3) 出口
    """
    if drills < 1:
        raise ValueError("drills 必须 >= 1")
    data = data or bundled()
    lay = Layout(name=f"burner-coal-mine:{drills}")
    for i in range(drills):
        x = 2 * i
        lay.place(data, "burner-mining-drill", x, 0, S, role="drill")
        lay.place(data, "burner-inserter", x, 2, S, role="fuel")
        lay.place(data, belt, x + 1, 2, S, role="mine")
    east = 2 * drills - 1
    lay.belt_line(data, belt, [(x, 3) for x in range(east, -1, -1)], W, role="mine")
    net_rate = round(drills * BURNER_COAL_NET_S, 4)
    lay.ports.append(Port(kind="out", name="out", items=["coal"], x=0, y=3, d=W, rate=net_rate))
    lay.info = {
        "kind": "burner_coal_mine",
        "resource": "coal",
        "drills": drills,
        "rate": net_rate,
    }
    return lay


def build_starter_labs(labs: int = 2, pole: str = "small-electric-pole", data: GameData | None = None) -> Layout:
    """开局极简通电研究区（供刚通电后手喂红瓶研究自动化/物流/电动采矿机）。"""
    if labs < 1:
        raise ValueError("labs 必须 >= 1")
    data = data or bundled()
    lay = Layout(name=f"starter-labs:{labs}")
    for i in range(labs):
        lay.place(data, "lab", 3 * i, 0, N, role="lab")
        lay.place(data, pole, 3 * i + 1, 3, N, role="power")
    lay.info = {"kind": "starter_labs", "labs": labs}
    return lay


def build_starter_mall(recipes: list[str] | None = None, pole: str = "small-electric-pole",
                       chest: str = "iron-chest", data: GameData | None = None) -> Layout:
    """通电后的极简开荒小商业街（箱进 → 机械臂 → 1型组装机 → 机械臂 → 箱出，带小电线杆）。

    默认 2~4 个工位：齿轮 / 铜线 / 黄带 / 绿板，供阶段 B 并行制造建材，完全无需作弊补给箱。
    """
    data = data or bundled()
    recs = list(recipes or ["iron-gear-wheel", "copper-cable"])
    lay = Layout(name="starter-mall")
    for i, rn in enumerate(recs):
        x = 4 * i
        lay.place(data, chest, x + 1, 0, N, role="mall_in")
        lay.place(data, "inserter", x + 1, 1, N, role="mall")
        lay.place(data, "assembling-machine-1", x, 2, N, recipe=rn, role="mall")
        lay.place(data, "inserter", x + 1, 5, N, role="mall")
        lay.place(data, chest, x + 1, 6, N, bar=6, role="mall_out")
        lay.place(data, pole, x + 3, 2, N, role="power")
        lay.place(data, pole, x + 3, 5, N, role="power")
    lay.info = {"kind": "starter_mall", "recipes": recs, "stations": len(recs)}
    return lay
