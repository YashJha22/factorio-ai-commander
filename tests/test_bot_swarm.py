"""Stage 2 无人机集群模块化全面测试（builder.lua 2.1 守卫、bot_cell、bot_mall、凸形蜂窝 robonet、swarm_feeder、bot_planner）。"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

import pytest

from server.rules.gamedata import Amount, GameData, Recipe, bundled, bundled_space_age
from server.planning.bot_district import (
    BotPlan,
    explain_logistics_choice,
    plan_bot_production,
    plan_mall,
    should_use_bot_cell,
)
from server.planning.models import PlanContext, PlanError
from server.geometry.routers.robonet_geom import (
    RobonetGridResult,
    build_robonet_grid,
    build_swarm_feeder,
    covers,
    linked,
)
from server.rules.tech import TechState
from server.geometry.templates.base import (
    LOGISTIC_CHESTS,
    N,
    check_power,
    make,
    simulate_flow,
)
from server.geometry.templates.beacon import beacons_covering, entity_effect
from server.geometry.templates.bot_cell import (
    ACTIVE_PROVIDER,
    MALL_TIERS,
    PROVIDER,
    REQUESTER,
    STORAGE,
    BotCellError,
    BotCellSpec,
    BotMallSpec,
    build_bot_cell,
    build_bot_mall,
    compute_requester_counts,
)
from server.geometry.templates.platform import ROBOPORT
from tools.check_lua_api import FORBIDDEN, strip_lua

VD = bundled()
SA = bundled_space_age()
_SA_PROTO = json.loads((Path(__file__).parent / "data" / "sa_2_1_proto.json").read_text(encoding="utf-8"))
_BUILDER_LUA = Path(__file__).resolve().parents[1] / "mod" / "factorio_ai_bridge" / "modules" / "builder.lua"


def _tech_with(researched: set[str]) -> TechState:
    st = TechState.from_export(_SA_PROTO["technologies"], _SA_PROTO["recipes"])
    for name in researched:
        if name in st.techs:
            st.techs[name].researched = True
            st.enabled |= set(st.techs[name].unlocks)
    return st


def _assert_clean_layout(lay, data: GameData, *, check_flow: bool = True, check_heat: bool = False) -> None:
    assert lay.collisions() == [], f"{lay.name} collisions: {lay.collisions()[:5]}"
    pw = check_power(lay, data)
    assert pw.ok, f"{lay.name} power issue: unpowered={pw.unpowered[:5]} comps={pw.components}"
    if check_flow:
        fl = simulate_flow(lay, data)
        assert fl.ok, f"{lay.name} flow issues: {[i.detail for i in fl.issues[:5]]}"
    if check_heat:
        assert lay.info.get("heat_pipes", 0) > 0, f"{lay.name} missing heat pipes"
        assert lay.info.get("unheated", 0) == 0, f"{lay.name} unheated entities: {lay.info}"
        assert lay.info.get("heat_components", 0) <= 1, f"{lay.name} split heat net: {lay.info}"


# ---------------------------------------------------------------------------
# 1. builder.lua 2.1 静态守卫与契约核对
# ---------------------------------------------------------------------------


def test_builder_lua_forbidden_and_syntax_clean() -> None:
    raw = _BUILDER_LUA.read_text(encoding="utf-8")
    stripped = strip_lua(raw)
    problems: list[str] = []
    for ln, line in enumerate(stripped.split("\n"), 1):
        for rx, why in FORBIDDEN:
            if rx.search(line):
                problems.append(f"L{ln}: {why}: {line.strip()}")
    assert problems == [], f"builder.lua 含禁用写法: {problems}"

    # 括号配平校验
    assert stripped.count("(") == stripped.count(")")
    assert stripped.count("{") == stripped.count("}")
    assert stripped.count("[") == stripped.count("]")

    # Lua 块级关键词配平（function / if / for / while / repeat vs end / until）
    tokens = re.findall(r"\b(function|if|for|while|repeat|do|then|end|until|elseif)\b", stripped)
    depth = 0
    for i, tok in enumerate(tokens):
        if tok in ("function", "if", "for", "while", "repeat"):
            depth += 1
        elif tok in ("end", "until"):
            depth -= 1
            assert depth >= 0, f"builder.lua 第 {i} 个词出现多余 {tok}"
    assert depth == 0, f"builder.lua 块级关键词未配平，剩余深度 {depth}"


def test_builder_lua_2_1_logistic_and_circuit_hooks() -> None:
    raw = _BUILDER_LUA.read_text(encoding="utf-8")
    for required in (
        "B.apply_logistic_requests",
        "get_logistic_sections",
        "get_requester_point",
        "trash_not_requested",
        "B.apply_logistic_condition",
        "connect_to_logistic_network",
        "logistic_condition",
        "B.apply_circuit_limit",
        "B.apply_circuit",
        "B.retry_circuits",
        "read_robot_stats",
        "available_logistic_output_signal",
        "total_logistic_output_signal",
        "available_construction_output_signal",
        "total_construction_output_signal",
        "set_trains_limit",
        "trains_limit_signal",
        "arithmetic_conditions",
        "first_constant",
        "get_wire_connector",
        "circuit_red",
        "circuit_green",
        "combinator_input_red",
        "combinator_output_red",
        "fai_rq",
        "fai_tu",
    ):
        assert required in raw, f"builder.lua 缺少关键 2.1 接口: {required}"


# ---------------------------------------------------------------------------
# 2. BotCellSpec & build_bot_cell
# ---------------------------------------------------------------------------


def test_bot_cell_requester_formula_both_regimes() -> None:
    # 低速昂贵配方（roboport：钢/齿轮/红板各 45）→ 2 × recipe_qty = 90 主导
    req_slow = compute_requester_counts("roboport", rate_per_machine=0.05, data=VD)
    assert req_slow == {"steel-plate": 90, "iron-gear-wheel": 90, "advanced-circuit": 90}

    # 高速廉价配方（electronic-circuit：铁 1 铜线 3，2/s）→ ceil(ing_rate * 15) 主导
    req_fast = compute_requester_counts("electronic-circuit", rate_per_machine=2.0, data=VD)
    assert req_fast == {"iron-plate": math.ceil(2.0 * 15), "copper-cable": math.ceil(6.0 * 15)}


def test_bot_cell_vanilla_solid_1_to_8_ingredients_and_lcond() -> None:
    # 1、3、4、5、6 种固体原料真实配方
    for recipe in ("stone-wall", "roboport", "beacon", "rocket-turret", "satellite"):
        lay = build_bot_cell(BotCellSpec(recipe=recipe, rate=0.25), SA)
        _assert_clean_layout(lay, SA)
        reqs = [e for e in lay.entities if e.name == REQUESTER]
        outs = [e for e in lay.entities if e.role == "bot-out"]
        assert reqs and outs
        assert all(e.req for e in reqs)
        assert all(e.lcond is not None and e.lcond[1] == "<" for e in outs)
        specs = lay.specs()
        assert any("rq" in s for s in specs)
        assert any("lc" in s for s in specs)

    # 8 种固体原料边界配方（合成数据包）+ 9 种固体原料应被拒绝
    d8 = VD.model_copy(deep=True)
    ing8 = [
        Amount(type="item", name=n, amount=2.0)
        for n in (
            "iron-plate", "copper-plate", "steel-plate", "stone-brick",
            "iron-gear-wheel", "copper-cable", "electronic-circuit", "advanced-circuit",
        )
    ]
    d8.recipes["omni-8"] = Recipe(
        name="omni-8",
        time=5.0,
        ingredients=ing8,
        products=[Amount(type="item", name="beacon", amount=1.0)],
        categories=["crafting"],
    )
    lay8 = build_bot_cell(BotCellSpec(recipe="omni-8", rate=0.5), d8)
    _assert_clean_layout(lay8, d8)
    assert len(lay8.info["requester_counts"]) == 8

    d8.recipes["omni-9"] = Recipe(
        name="omni-9",
        time=5.0,
        ingredients=ing8 + [Amount(type="item", name="plastic-bar", amount=1.0)],
        products=[Amount(type="item", name="beacon", amount=1.0)],
        categories=["crafting"],
    )
    with pytest.raises(BotCellError):
        build_bot_cell(BotCellSpec(recipe="omni-9", rate=0.5), d8)


def test_bot_cell_rejects_fluid_invalid_pole_and_unbeaconable() -> None:
    with pytest.raises(BotCellError):
        build_bot_cell(BotCellSpec(recipe="express-transport-belt", rate=1.0), VD)
    with pytest.raises(BotCellError):
        build_bot_cell(BotCellSpec(recipe="foundation", rate=1.0), SA)
    with pytest.raises(BotCellError):
        build_bot_cell(BotCellSpec(recipe="nonexistent-recipe"), VD)
    with pytest.raises(BotCellError):
        build_bot_cell(BotCellSpec(recipe="electronic-circuit", pole="big-electric-pole"), VD)
    with pytest.raises(BotCellError):
        build_bot_cell(BotCellSpec(recipe="electronic-circuit", machine="assembling-machine-1", beacons=1), VD)


@pytest.mark.parametrize("beacons", [0, 1, 4])
@pytest.mark.parametrize(
    "machine,recipe",
    [
        ("assembling-machine-3", "beacon"),
        ("foundry", "fast-transport-belt"),
        ("electromagnetic-plant", "substation"),
        ("biochamber", "bioflux"),
        ("cryogenic-plant", "cryogenic-plant"),
    ],
)
def test_bot_cell_sa_machines_beacons_and_2_1_effect(beacons: int, machine: str, recipe: str) -> None:
    lay = build_bot_cell(BotCellSpec(recipe=recipe, machines=2, machine=machine, beacons=beacons), SA)
    _assert_clean_layout(lay, SA)
    assert lay.info["beacons_per_machine"] == [beacons, beacons]
    beac_ents = [e for e in lay.entities if e.name == "beacon"]
    mach_ents = [e for e in lay.entities if e.role == "bot-machine"]
    assert len(mach_ents) == 2
    for m in mach_ents:
        cov = beacons_covering(m, beac_ents, SA)
        assert len(cov) == beacons
        ef = entity_effect(m, beac_ents, SA)
        if beacons == 4:
            # 4 座装满 speed-module-3（+50%×2=+100%）的塔：1.5 × 0.5 × 4 = +3.0 速度（×4.0）
            assert ef.speed_mult == pytest.approx(4.0, rel=1e-3)
        elif beacons == 1:
            # 1 座装满 speed-module-3：1.5 × 1.0 = +1.5 速度（×2.5）
            assert ef.speed_mult == pytest.approx(2.5, rel=1e-3)


def test_bot_cell_gleba_biochamber_nutrients_and_spoilage() -> None:
    lay = build_bot_cell(
        BotCellSpec(recipe="agricultural-science-pack", rate=1.0, machine="biochamber", beacons=1),
        SA,
    )
    _assert_clean_layout(lay, SA)
    req_chests = [e for e in lay.entities if e.name == REQUESTER]
    assert req_chests
    for rc in req_chests:
        assert rc.req is not None and rc.req.get("nutrients", 0) >= 40
        assert rc.trash_unreq is True
        sp = rc.to_spec()
        assert sp.get("tu") is True
        assert "nutrients" in sp.get("rq", {})
    spoil_ins = [e for e in lay.entities if e.role == "bot-spoilage-out"]
    spoil_ch = [e for e in lay.entities if e.role == "bot-spoilage-chest"]
    assert len(spoil_ins) == lay.info["machines"]
    assert all(e.filter == "spoilage" and e.spoil_priority == "spoiled-first" for e in spoil_ins)
    assert all(e.name == ACTIVE_PROVIDER for e in spoil_ch)


def test_bot_cell_aquilo_heat_quality_and_transforms() -> None:
    lay = build_bot_cell(
        BotCellSpec(
            recipe="cryogenic-plant",
            machines=2,
            machine="cryogenic-plant",
            beacons=4,
            aquilo_heat=True,
            quality="legendary",
        ),
        SA,
    )
    _assert_clean_layout(lay, SA, check_heat=True)
    specs = lay.specs()
    assert any(s.get("q") == "legendary" and s["n"] == "cryogenic-plant" for s in specs)
    assert any(s.get("q") == "legendary" and s["n"] == REQUESTER for s in specs)

    moved = lay.moved(12, -7)
    _assert_clean_layout(moved, SA)
    for k in (1, 2, 3):
        rot = lay.rotated(k)
        _assert_clean_layout(rot, SA)


# ---------------------------------------------------------------------------
# 3. BotMallSpec & build_bot_mall
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tier,data",
    [("early", VD), ("mid", VD), ("late", VD), ("space_age", SA)],
)
def test_bot_mall_all_four_tiers_clean_and_covered(tier: str, data: GameData) -> None:
    lay = build_bot_mall(BotMallSpec(tier=tier), data)
    _assert_clean_layout(lay, data)
    rps = [e for e in lay.entities if e.name == ROBOPORT]
    st_chests = [e for e in lay.entities if e.name == STORAGE]
    outs = [e for e in lay.entities if e.role == "mall-out"]
    reqs = [e for e in lay.entities if e.role == "mall-req"]
    assert len(rps) >= 1
    assert len(st_chests) == 6
    assert len(outs) == lay.info["machines"] == len(reqs)
    assert all(e.lcond is not None and e.lcond[1] == "<" and e.lcond[2] > 0 for e in outs)
    assert all(e.req for e in reqs)

    # 所有物流箱均被商业街自带的指令平台覆盖
    for ch in [e for e in lay.entities if e.name in LOGISTIC_CHESTS]:
        assert any(covers(rp.center(), (ch.x, ch.y, ch.x + ch.w, ch.y + ch.h)) for rp in rps)


def test_bot_mall_curated_category_coverage() -> None:
    # 核对 4 档整体覆盖任务书要求的全部 9 大基建分类
    late_set = set(MALL_TIERS["late"])
    sa_set = set(MALL_TIERS["space_age"])
    # 1. 带/地下带/分流器
    assert {"fast-transport-belt", "fast-underground-belt", "fast-splitter"} <= late_set
    # 2. 机械臂
    assert {"fast-inserter", "bulk-inserter"} <= late_set and "stack-inserter" in sa_set
    # 3. 电杆/变电站
    assert {"medium-electric-pole", "big-electric-pole", "substation"} <= late_set
    # 4. 组装机/熔炉
    assert {"assembling-machine-3", "electric-furnace"} <= late_set
    # 5. 炮塔/墙/弹药
    assert {"laser-turret", "stone-wall", "uranium-rounds-magazine"} <= late_set
    # 6. 填海/悬崖炸药/地基
    assert {"landfill", "cliff-explosives"} <= late_set and "space-platform-foundation" in sa_set
    # 7. 铁轨/信号灯/火车站
    assert {"rail", "rail-signal", "rail-chain-signal", "train-stop"} <= late_set
    # 8. 指令平台/机器人/物流箱
    assert {"roboport", "logistic-robot", "construction-robot", REQUESTER, PROVIDER, STORAGE, "buffer-chest"} <= late_set
    # 9. 插件塔
    assert "beacon" in late_set and "beacon" in sa_set


def test_bot_mall_vanilla_graceful_fallback_aquilo_and_tall_cols() -> None:
    # 原版数据包跑 space_age 档不崩溃，跳过 SA 专属物品并告警
    lay_v = build_bot_mall(BotMallSpec(tier="space_age"), VD)
    _assert_clean_layout(lay_v, VD)
    assert lay_v.info["skipped_items"] and lay_v.warnings

    # 窄长 2 列商业街自动布设多条互联指令平台带，覆盖 100% 箱子
    lay_tall = build_bot_mall(BotMallSpec(tier="mid", cols=2), VD)
    _assert_clean_layout(lay_tall, VD)
    rps = [e for e in lay_tall.entities if e.name == ROBOPORT]
    assert len(rps) >= 2
    for ch in [e for e in lay_tall.entities if e.name in LOGISTIC_CHESTS]:
        assert any(covers(rp.center(), (ch.x, ch.y, ch.x + ch.w, ch.y + ch.h)) for rp in rps)

    # Aquilo 伴热商业街
    lay_aq = build_bot_mall(BotMallSpec(tier="early", aquilo_heat=True), SA)
    _assert_clean_layout(lay_aq, SA, check_heat=True)


# ---------------------------------------------------------------------------
# 4. server/robonet.py：凸形蜂窝网（防跨海）+ 集群自扩编馈送器
# ---------------------------------------------------------------------------


def test_robonet_grid_convex_honeycomb_single_linked_net() -> None:
    blocked = {(x, y) for x in range(52, 58) for y in range(52, 58)}
    existing_poles = [make(VD, "medium-electric-pole", 8, 8, N)]
    res = build_robonet_grid((0, 0, 120, 120), blocked, existing_poles, VD, surface="nauvis")
    assert isinstance(res, RobonetGridResult)
    assert res.ok and res.convex and res.disconnected_islands == 1
    assert res.liquid_fraction == 0.0
    assert res.layout.collisions() == []
    # 不碰 blocked
    for e in res.layout.entities:
        assert not (set(e.tiles()) & blocked)
    # 单张连通电网（含既有电杆接入）
    assert check_power(res.layout, VD, extra_poles=existing_poles).ok
    # 指令平台形成单张互联物流网，含中心充电集群与黄箱缓冲
    rps = [e for e in res.layout.entities if e.name == ROBOPORT]
    assert len(rps) >= 6
    seen = {0}
    stack = [0]
    while stack:
        u = stack.pop()
        for v in range(len(rps)):
            if v not in seen and linked(rps[u].center(), rps[v].center()):
                seen.add(v)
                stack.append(v)
    assert len(seen) == len(rps)
    assert any(e.role == "robonet-charger" for e in res.layout.entities)
    assert sum(1 for e in res.layout.entities if e.name == STORAGE) == 6
    center_rp = next(e for e in res.layout.entities if e.role == "robonet-center")
    assert center_rp.circuit and center_rp.circuit.get("read_robot_stats") is True


@pytest.mark.parametrize(
    "surface,ch",
    [("fulgora", "O"), ("vulcanus", "L"), ("aquilo", "I"), ("nauvis", "~")],
)
def test_robonet_grid_refuses_cross_ocean_disconnected_islands(surface: str, ch: str) -> None:
    # 两个 40×60 岛屿，中间隔 60 格海/油海/熔岩/氨海
    liquid = {(x, y): ch for x in range(40, 100) for y in range(0, 60)}
    res = build_robonet_grid((0, 0, 140, 60), set(), [], SA, surface=surface, liquid_tiles=liquid, aquilo_heat=False)
    assert not res.ok
    assert not res.convex
    assert res.disconnected_islands == 2
    assert len(res.sub_zones) == 2
    assert "elevated-rail" in res.recommendation or "高架铁路" in res.recommendation
    # 主 layout 为空拒绝单网，各 sub_zone 互不跨海互联、零碰撞、零落水、单电网
    assert res.layout.entities == []
    rp_lists = []
    for sz in res.sub_zones:
        assert sz.roboports >= 1
        assert sz.layout.collisions() == []
        assert check_power(sz.layout, SA).ok
        for e in sz.layout.entities:
            assert not (set(e.tiles()) & set(liquid))
        rp_lists.append([e for e in sz.layout.entities if e.name == ROBOPORT])
    for a in rp_lists[0]:
        for b in rp_lists[1]:
            assert not linked(a.center(), b.center())


def test_robonet_grid_refuses_u_shaped_concave_bay_and_all_water() -> None:
    # U 形单块陆地围住 28 格宽湖湾：虽然陆地连通，但机器人直线飞跃海湾会飞死，必须拒绝
    bay = {(x, y) for x in range(36, 64) for y in range(20, 80)}
    res = build_robonet_grid((0, 0, 100, 80), set(), [], VD, surface="nauvis", liquid_tiles=bay)
    assert not res.ok and not res.convex
    assert res.disconnected_islands == 1
    assert res.max_internal_gap >= 24
    assert len(res.sub_zones) >= 2
    assert "elevated-rail" in res.recommendation

    # 全水域
    all_w = {(x, y) for x in range(0, 40) for y in range(0, 40)}
    res_w = build_robonet_grid((0, 0, 40, 40), set(), [], VD, liquid_tiles=all_w)
    assert not res_w.ok and not res_w.convex and res_w.disconnected_islands == 0 and res_w.sub_zones == []


def test_swarm_feeder_total_idle_aquilo_and_transforms() -> None:
    lay = build_swarm_feeder((10, 20), VD, logistic_target=250, construction_target=120)
    _assert_clean_layout(lay, VD)
    specs = lay.specs()
    rp_spec = next(s for s in specs if s["n"] == ROBOPORT)
    assert rp_spec["cc"]["read_robot_stats"] is True
    assert rp_spec["cc"]["total_logistic_output_signal"] == "signal-Y"
    assert rp_spec["cc"]["total_construction_output_signal"] == "signal-T"
    cl_specs = [s for s in specs if "cl" in s]
    assert len(cl_specs) == 2
    sigs = {s["cl"][2]: s["cl"][3] for s in cl_specs}
    assert sigs == {"signal-Y": 250, "signal-T": 120}
    rq_items = {next(iter(s["rq"])) for s in specs if "rq" in s}
    assert rq_items == {"logistic-robot", "construction-robot"}

    # 空闲率自扩编模式 + Aquilo 热管
    idle_lay = build_swarm_feeder(
        (0, 0),
        SA,
        min_idle_logistic=30,
        min_idle_construction=15,
        aquilo_heat=True,
    )
    _assert_clean_layout(idle_lay, SA, check_heat=True)
    idle_sigs = {s["cl"][2]: s["cl"][3] for s in idle_lay.specs() if "cl" in s}
    assert idle_sigs == {"signal-X": 30, "signal-Z": 15}

    # 平移与旋转后保持电路指向指令平台内部且 0 碰撞
    for k in (1, 2, 3):
        rot = lay.rotated(k)
        _assert_clean_layout(rot, VD)
        rp = next(e for e in rot.entities if e.name == ROBOPORT)
        rp_tiles = set(rp.tiles())
        for e in rot.entities:
            if e.circuit_limit is not None:
                assert (e.circuit_limit[0], e.circuit_limit[1]) in rp_tiles

    # 边界：两个目标都为 0 报错；仅物流机正常
    with pytest.raises(ValueError):
        build_swarm_feeder((0, 0), VD, logistic_target=0, construction_target=0)
    log_only = build_swarm_feeder((0, 0), VD, logistic_target=100, construction_target=0)
    _assert_clean_layout(log_only, VD)
    assert sum(1 for e in log_only.entities if e.name == REQUESTER) == 1


# ---------------------------------------------------------------------------
# 5. server/planner/bot_planner.py：路由规则、plan_mall 与 plan_bot_production
# ---------------------------------------------------------------------------


def test_should_use_bot_cell_rules() -> None:
    ctx_all = PlanContext(data=SA, tech=TechState.everything(), surface="nauvis")
    ctx_locked = PlanContext(data=SA, tech=_tech_with({"automation", "logistics"}), surface="nauvis")
    ctx_ful = PlanContext(data=SA, tech=TechState.everything(), surface="fulgora")
    ctx_gleba = PlanContext(data=SA, tech=TechState.everything(), surface="gleba")

    # 1) 强制 bus / bot 开关
    assert not should_use_bot_cell("beacon", 0.2, ctx_all, SA, logistics="bus")
    assert should_use_bot_cell("electronic-circuit", 5.0, ctx_all, SA, logistics="bot")
    assert not should_use_bot_cell("express-transport-belt", 1.0, ctx_all, SA, logistics="bot")  # 含流体润滑油

    # 2) 未解锁 logistic-system 时 auto 一律回退总线
    assert not should_use_bot_cell("beacon", 0.2, ctx_locked, SA)
    assert not should_use_bot_cell("assembling-machine-2", 0.5, ctx_locked, SA)

    # 3) 大宗基础件始终留给总线/铁路
    for bulk in ("iron-plate", "copper-plate", "steel-plate", "stone-brick", "iron-gear-wheel", "copper-cable", "electronic-circuit", "plastic-bar", "sulfur"):
        assert not should_use_bot_cell(bulk, 5.0, ctx_all, SA), f"{bulk} 应留给总线"
    # 高吞吐普通品留给总线
    assert not should_use_bot_cell("advanced-circuit", 20.0, ctx_all, SA)

    # 4) ≥4 原料复杂品 / 低速后期品 / 商业街物资自动走 bot_cell
    for item, rate in (
        ("assembling-machine-2", 0.5),
        ("beacon", 0.2),
        ("train-stop", 0.2),
        ("rocket-turret", 0.1),
        ("satellite", 0.05),
        ("speed-module-3", 0.2),
        ("roboport", 0.1),
        ("substation", 0.5),
    ):
        ok, reason = explain_logistics_choice(item, rate, ctx_all, SA)
        assert ok and reason, f"{item}@{rate} 应自动走 bot_cell"

    # 5) Fulgora 废料高阶链与 Gleba 易腐配方自动走 bot_cell
    assert should_use_bot_cell("accumulator", 2.0, ctx_ful, SA)
    assert should_use_bot_cell("advanced-circuit", 2.0, ctx_ful, SA)
    assert should_use_bot_cell("bioflux", 4.0, ctx_gleba, SA)
    assert should_use_bot_cell("agricultural-science-pack", 2.0, ctx_gleba, SA)


def test_plan_mall_tech_power_convexity_and_feeder() -> None:
    # 未解锁 logistic-system → missing_techs 包含前置科技且 ready=False
    ctx_lock = PlanContext(data=SA, tech=_tech_with({"automation", "logistics"}), surface="nauvis")
    p_lock = plan_mall(ctx_lock, SA, tier="mid")
    assert isinstance(p_lock, BotPlan)
    assert not p_lock.ready
    assert "logistic-system" in p_lock.missing_techs
    assert p_lock.steps[0]["kind"] == "research"

    # 全解锁 + 附带 swarm_feeder → ready=True、0 碰撞、单电网、完整 BOM
    ctx_ok = PlanContext(data=SA, tech=TechState.everything(), surface="nauvis")
    p_ok = plan_mall(ctx_ok, SA, tier="late", include_feeder=True, logistic_target=300, construction_target=150)
    assert p_ok.ready and p_ok.power_ok and p_ok.robonet_covered and p_ok.robonet_convex
    assert p_ok.power_kw > 0 and p_ok.bom.get(ROBOPORT, 0) >= 2
    assert p_ok.feeder_layout is not None
    _assert_clean_layout(p_ok.layout, SA)
    _assert_clean_layout(p_ok.feeder_layout, SA)
    brief = p_ok.brief()
    assert brief["kind"] == "bot_mall" and brief["ready"] is True

    # 电力余量不足 → power_ok=False 且排入扩电步骤
    ctx_lowpw = PlanContext(data=SA, tech=TechState.everything(), power_spare_w=100_000.0)
    p_pw = plan_mall(ctx_lowpw, SA, tier="mid")
    assert not p_pw.power_ok and p_pw.power_shortfall_kw > 0
    assert any(s["kind"] == "power" for s in p_pw.steps)

    # 非凸水域拦截
    ocean = {(x, y): "~" for x in range(10, 26) for y in range(0, 40)}
    p_conc = plan_mall(ctx_ok, SA, tier="early", liquid_tiles=ocean)
    assert not p_conc.robonet_convex and not p_conc.ready
    assert p_conc.robonet is not None and not p_conc.robonet.convex

    # Aquilo 自动贴热管
    ctx_aq = PlanContext(data=SA, tech=TechState.everything(), surface="aquilo")
    p_aq = plan_mall(ctx_aq, SA, tier="early")
    assert p_aq.ready and p_aq.layout.info["aquilo_heat"] is True
    _assert_clean_layout(p_aq.layout, SA, check_heat=True)


def test_plan_bot_production_coverage_beacons_tech_and_errors() -> None:
    ctx_ok = PlanContext(data=SA, tech=TechState.everything(), surface="nauvis", modules="prod", beacons=True)

    # 1) 已被现有指令平台覆盖
    p_cov = plan_bot_production(ctx_ok, SA, "beacon", 0.5, existing_roboports=[(8.0, 6.0)])
    assert p_cov.ready and p_cov.robonet_covered and p_cov.robonet is None
    assert p_cov.layout.info["beacons"] == 4
    _assert_clean_layout(p_cov.layout, SA)

    # 2) 未被现有指令平台覆盖 → 自动附加凸形指令平台步骤，且不与单元重叠
    p_uncov = plan_bot_production(ctx_ok, SA, "beacon", 0.5, beacons=0, existing_roboports=[])
    assert p_uncov.ready and not p_uncov.robonet_covered
    assert p_uncov.robonet is not None and p_uncov.robonet.ok
    assert any(s["kind"] == "robonet" for s in p_uncov.steps)
    cell_tiles = set(p_uncov.layout.occupancy().keys())
    robo_tiles = set(p_uncov.robonet.layout.occupancy().keys())
    assert not (cell_tiles & robo_tiles)

    # 3) 缺少 effect-transmission 科技（使用插件塔）
    ctx_nob = PlanContext(
        data=SA,
        tech=_tech_with({"automation", "automation-2", "automation-3", "logistics", "robotics", "logistic-robotics", "construction-robotics", "logistic-system"}),
        surface="nauvis",
    )
    p_nob = plan_bot_production(ctx_nob, SA, "assembling-machine-2", 0.5, beacons=4, existing_roboports=[(4.0, 4.0)])
    assert not p_nob.ready
    assert "effect-transmission" in p_nob.missing_techs

    # 4) 跨海非凸区域拒绝
    sea = {(x, y): "O" for x in range(-4, 16) for y in range(-12, 20)}
    ctx_ful = PlanContext(data=SA, tech=TechState.everything(), surface="fulgora")
    p_sea = plan_bot_production(ctx_ful, SA, "substation", 0.5, liquid_tiles=sea)
    assert not p_sea.robonet_convex and not p_sea.ready
    assert p_sea.robonet is not None and "elevated-rail" in p_sea.robonet.recommendation

    # 5) 异常输入校验
    with pytest.raises(PlanError):
        plan_bot_production(ctx_ok, SA, "express-transport-belt", 1.0)
    with pytest.raises(PlanError):
        plan_bot_production(ctx_ok, SA, "beacon", 0.0)
    with pytest.raises(PlanError):
        plan_bot_production(ctx_ok, SA, "nonexistent-item", 1.0)
    with pytest.raises(PlanError):
        plan_bot_production(ctx_ok, SA, "space-science-pack", 0.5)


# ---------------------------------------------------------------------------
# 6. 回归测试：覆盖审计发现的全部边界与真实游戏语义问题
# ---------------------------------------------------------------------------


def test_builder_lua_quality_recipe_ghost_and_wire_return_checks() -> None:
    raw = _BUILDER_LUA.read_text(encoding="utf-8")
    # 1) 配方品质必须用 e.set_recipe(ent.recipe, rq)，不能误把物流箱/机械臂/配方的建筑本体设为高阶品质
    assert "e.set_recipe(ent.recipe, rq)" in raw
    assert "item_quality_only" in raw
    assert 'ptype == "logistic-container" or ptype == "inserter"' in raw
    assert "local function resolve_quality(q)" in raw
    assert "prototypes.quality" in raw
    # 2) 多过滤机械臂（ent.filters）与单过滤同样尊重 quality，虚影标签保留 fai_lc / fai_rc
    assert "fai_lc = ent.lcond" in raw
    assert "fai_rc =" in raw
    assert "B.apply_logistic_condition, e.entity, tags.fai_lc, tags.fai_q" in raw
    # 3) 无线物流条件比较符白名单校验 + 电路连线失败返回值向 retry_circuits 传递
    assert "VALID_COMPARATORS" in raw
    assert "if not connect_circuit_pair(" in raw
    assert "local wired = connect_circuit_pair(" in raw


def test_bot_cell_explicit_machines_quality_multiproduct_cap_and_inserter_reach() -> None:
    # 1) 显式指定 machines + beacons 时，蓝箱按满速单机产率配缓冲（而非默认 rate=0.5 除以台数导致断料）
    lay_fast = build_bot_cell(BotCellSpec(recipe="electronic-circuit", machines=4, beacons=4), SA)
    _assert_clean_layout(lay_fast, SA)
    assert lay_fast.info["requester_counts"]["iron-plate"] >= 150
    assert lay_fast.info["requester_counts"]["copper-cable"] >= 450

    # 2) quality 必须传递到出料机械臂（保证无线 lcond 监控目标品质而非普通品质）
    lay_q = build_bot_cell(BotCellSpec(recipe="beacon", quality="legendary"), SA)
    _assert_clean_layout(lay_q, SA)
    out_ins = next(e for e in lay_q.entities if e.role == "bot-out")
    assert out_ins.quality == "legendary"
    assert out_ins.to_spec().get("q") == "legendary"

    # 3) 48 格蓝箱防溢满保护（高堆叠体积配方如 satellite @ 1.0/s 自动压到 <= 46 格并告警）
    from server.geometry.templates.bot_cell import _item_stack_size

    lay_sat = build_bot_cell(BotCellSpec(recipe="satellite", rate=1.0), SA)
    _assert_clean_layout(lay_sat, SA)
    req_sat = lay_sat.info["requester_counts"]
    total_slots = sum(math.ceil(cnt / _item_stack_size(it, SA)) for it, cnt in req_sat.items())
    assert total_slots <= 46
    assert any("46 格" in w for w in lay_sat.warnings)

    # 4) 多固体产物配方支持精确指定 product（如 yumako-mash vs yumako-seed）
    lay_mash = build_bot_cell(BotCellSpec(recipe="yumako-processing", product="yumako-mash", rate=2.0), SA)
    _assert_clean_layout(lay_mash, SA)
    assert lay_mash.info["product"] == "yumako-mash"
    assert next(e for e in lay_mash.entities if e.role == "bot-out").lcond[0] == "yumako-mash"
    assert "yumako-seed" in lay_mash.info["byproducts"]

    # 5) 臂长 != 1 的长臂（long-handed-inserter）必须被拒绝
    with pytest.raises(BotCellError):
        build_bot_cell(BotCellSpec(recipe="beacon", inserter="long-handed-inserter"), VD)
    with pytest.raises(BotCellError):
        build_bot_mall(BotMallSpec(tier="early", inserter="long-handed-inserter"), VD)


@pytest.mark.parametrize("tier", ["early", "mid", "late", "space_age"])
@pytest.mark.parametrize("cols", [2, 4, 8, 16])
@pytest.mark.parametrize("aquilo_heat", [False, True])
def test_bot_mall_full_coverage_and_linked_roboports_all_geometries(
    tier: str, cols: int, aquilo_heat: bool
) -> None:
    lay = build_bot_mall(BotMallSpec(tier=tier, cols=cols, aquilo_heat=aquilo_heat), SA)
    _assert_clean_layout(lay, SA, check_heat=aquilo_heat)
    rps = [e for e in lay.entities if e.name == ROBOPORT]
    assert len(rps) >= 1
    # 所有物流箱 100% 落在商业街指令平台物流覆盖内
    for ch in [e for e in lay.entities if e.name in LOGISTIC_CHESTS]:
        assert any(covers(rp.center(), (ch.x, ch.y, ch.x + ch.w, ch.y + ch.h)) for rp in rps), (
            f"mall({tier}, cols={cols}, heat={aquilo_heat}) chest {ch.tile} uncovered"
        )
    # 全部指令平台互联成单一物流网络
    seen = {0}
    stack = [0]
    while stack:
        u = stack.pop()
        for v in range(len(rps)):
            if v not in seen and linked(rps[u].center(), rps[v].center()):
                seen.add(v)
                stack.append(v)
    assert len(seen) == len(rps)


def test_bot_mall_custom_recipe_name_and_quality_lcond() -> None:
    # 配方名 != 产物名（nutrients-from-bioflux -> nutrients）时 lcond 必须用真实物品名且继承 quality
    lay = build_bot_mall(BotMallSpec(items=["nutrients-from-bioflux", "iron-gear-wheel"], quality="rare"), SA)
    _assert_clean_layout(lay, SA)
    outs = {e.lcond[0]: e for e in lay.entities if e.role == "mall-out" and e.lcond}
    assert "nutrients" in outs and "nutrients-from-bioflux" not in outs
    assert all(e.quality == "rare" for e in outs.values())


def test_robonet_l_shape_four_corners_convex_pentagon_coast_and_52x52() -> None:
    # 1) 四种朝向的 L 形内凹海湾（液体仅 11.6% < 15% 但机器人直线飞跃海湾会飞死）全部必须拒绝并干净拆分
    corners = [
        {(x, y) for x in range(66, 100) for y in range(0, 34)},
        {(x, y) for x in range(0, 34) for y in range(0, 34)},
        {(x, y) for x in range(66, 100) for y in range(66, 100)},
        {(x, y) for x in range(0, 34) for y in range(66, 100)},
    ]
    for bay in corners:
        res = build_robonet_grid((0, 0, 100, 100), set(), [], VD, surface="nauvis", liquid_tiles=bay)
        assert not res.ok and not res.convex
        assert res.max_internal_gap >= 30
        assert len(res.sub_zones) == 2
        for sz in res.sub_zones:
            assert sz.roboports >= 1 and sz.liquid_fraction <= 0.05
            assert sz.layout.collisions() == []
            assert check_power(sz.layout, VD).ok
            assert not any(set(e.tiles()) & bay for e in sz.layout.entities)

    # 2) 半平面斜切角是真正的凸五边形（11.8% 水域），不应误拒
    conv_pent = {(x, y) for x in range(0, 100) for y in range(0, 100) if x + y < 48}
    res_ok = build_robonet_grid((0, 0, 100, 100), set(), [], VD, surface="nauvis", liquid_tiles=conv_pent)
    assert res_ok.ok and res_ok.convex and res_ok.max_internal_gap == 0

    # 3) 沿岸孤岛被区外水域包围：电杆绝不能落到区外海面
    blk_in = {(x, y) for x in range(4, 30) for y in range(0, 30)}
    outer_sea = {(x, y) for x in range(-10, 40) for y in range(-10, 40) if not (0 <= x < 30 and 0 <= y < 30)}
    res_coast = build_robonet_grid((0, 0, 30, 30), blk_in, [], VD, liquid_tiles=outer_sea, charging_cluster=0, storage_chests=0)
    assert res_coast.ok
    assert not any(set(e.tiles()) & outer_sea for e in res_coast.layout.entities)

    # 4) 52×52 边界框去重无重叠堆叠指令平台
    res_52 = build_robonet_grid((0, 0, 52, 52), set(), [], VD, charging_cluster=0, storage_chests=0)
    assert res_52.ok and res_52.layout.collisions() == []
    rps52 = [e for e in res_52.layout.entities if e.name == ROBOPORT]
    assert len(rps52) == 4


def test_swarm_feeder_existing_roboport_no_collision_and_idle_zero() -> None:
    # 1) include_roboport=False + substation / aquilo_heat 绝不能把电杆或热管塞进既有指令平台 4×4 范围内
    rp_tiles = {(10 + dx, 20 + dy) for dx in range(4) for dy in range(4)}
    for pole in ("small-electric-pole", "medium-electric-pole", "substation"):
        for heat in (False, True):
            lay = build_swarm_feeder((10, 20), SA, include_roboport=False, pole=pole, aquilo_heat=heat)
            assert lay.collisions() == []
            assert check_power(lay, SA).ok
            assert not any(set(e.tiles()) & rp_tiles for e in lay.entities)

    # 2) min_idle_logistic=0 关闭物流补机，不生成不可能满足的 signal-X < 0
    lay_idle = build_swarm_feeder((0, 0), VD, min_idle_logistic=0, min_idle_construction=15)
    _assert_clean_layout(lay_idle, VD)
    cls = [e.circuit_limit for e in lay_idle.entities if e.circuit_limit is not None]
    assert len(cls) == 1 and cls[0][2] == "signal-Z" and cls[0][3] == 15

    # 3) 负数目标与长臂拒绝
    with pytest.raises(ValueError):
        build_swarm_feeder((0, 0), VD, logistic_target=-1, construction_target=50)
    with pytest.raises(ValueError):
        build_swarm_feeder((0, 0), VD, inserter="long-handed-inserter")


def test_bot_planner_edge_cases_platform_only_multiproduct_and_partial_block() -> None:
    ctx_ok = PlanContext(data=SA, tech=TechState.everything(), surface="nauvis")
    # 1) space-science-pack 只能在太空平台造，Nauvis 必须返回 False；非正产率返回 False
    assert not should_use_bot_cell("space-science-pack", 0.5, ctx_ok, SA)
    assert not should_use_bot_cell("beacon", 0.0, ctx_ok, SA)
    assert not should_use_bot_cell("beacon", -1.0, ctx_ok, SA)

    # 2) 多产物配方精确按请求的 product 定额与限产
    p_mash = plan_bot_production(ctx_ok, SA, "yumako-mash", 2.0, existing_roboports=[(4.0, 4.0)])
    assert p_mash.ready and p_mash.layout.info["product"] == "yumako-mash"
    assert next(e for e in p_mash.layout.entities if e.role == "bot-out").lcond[0] == "yumako-mash"

    # 3) 自动补放指令平台被障碍阻挡导致部分箱子未覆盖时，不能虚报 ready=True
    p_ref = plan_bot_production(ctx_ok, SA, "beacon", 10.0, beacons=0, existing_roboports=[(0.0, 0.0)])
    bx0, by0, bx1, by1 = p_ref.layout.bbox()
    blk_right = {(x, y) for x in range(bx1 // 2, bx1 + 10) for y in range(by0 - 10, by1 + 10)}
    p_blk = plan_bot_production(ctx_ok, SA, "beacon", 10.0, beacons=0, existing_roboports=[], blocked=blk_right)
    assert not p_blk.ready
    assert any("未能覆盖" in w for w in p_blk.warnings)

    # 4) plan_mall(include_feeder=True, cols=4) 馈送器不与商业街重叠且与商业街指令平台互联
    p_mf = plan_mall(ctx_ok, SA, tier="mid", cols=4, include_feeder=True)
    assert p_mf.ready and p_mf.feeder_layout is not None
    assert not (set(p_mf.layout.occupancy()) & set(p_mf.feeder_layout.occupancy()))
    mall_rps = [e.center() for e in p_mf.layout.entities if e.name == ROBOPORT]
    feeder_rp = next(e.center() for e in p_mf.feeder_layout.entities if e.name == ROBOPORT)
    assert any(linked(feeder_rp, m) for m in mall_rps)
