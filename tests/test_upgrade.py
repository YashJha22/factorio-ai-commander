"""在位升级（假游戏）：换名表、只换 AI 记录里的实体、几何不变、地下带两端挨着换、耗电不够先加电站、以后新建用新档。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.execution.runtime import FactoryRuntime as Commander
from server.core.config import Settings
from server.geometry.templates.base import SPLITTERS, UNDERGROUNDS, E, W, Entity, make as mk
from server.geometry.upgrade_math import compose, power_capacity_w, retier, tier_map, upgrade_items
from tests.test_commander import D, FakeGame
from tests.test_planner import tech_state

EARLY = {"automation", "logistics"}
LATER = EARLY | {"logistic-science-pack", "steel-processing", "automation-2", "logistics-2", "fast-inserter",
                 "advanced-material-processing"}
LOW = {"assembling-machine-1", "inserter", "stone-furnace", "transport-belt", "underground-belt", "splitter"}


class UpGame(FakeGame):
    def __init__(self) -> None:
        super().__init__()
        self.budget: dict[str, Any] = {"generators": {"steam-engine": {"n": 40, "w": 40 * 9e5}}, "boilers": 20,
                                       "use_w": 1e6}
        self.upgrades: list[list[dict[str, Any]]] = []

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "power_budget":
            self.calls.append((cmd, args))
            return self.budget
        if cmd == "build" and any("up" in e for e in args["entities"]):
            self.calls.append((cmd, args))
            assert args.get("atomic") is False
            assert all("up" in e for e in args["entities"])
            self.upgrades.append(args["entities"])
            self.jobs += 1
            return {"accepted": True, "job": self.jobs, "conflicts": {}}
        return super().call(cmd, args)


def make(tmp_path: Path) -> tuple[Commander, UpGame]:
    g = UpGame()
    c = Commander(Settings(state_file=tmp_path / "base_state.json"), g, data=D)
    c.tech = tech_state(EARLY)
    c.live = True
    c.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    return c, g


def built_early(tmp_path: Path) -> tuple[Commander, UpGame]:
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False, mine=False)
    res = c.execute_plan(brief["id"])
    assert not res["left"], res
    names = {e.name for e in c._ai_entities()}
    assert {"assembling-machine-1", "inserter", "stone-furnace", "transport-belt"} <= names
    return c, g


def test_tier_map_basic() -> None:
    m = tier_map(tech_state(LATER), D)
    assert m["assembling-machine-1"] == "assembling-machine-2"
    assert m["stone-furnace"] == "steel-furnace"
    assert m["inserter"] == "fast-inserter"
    assert m["transport-belt"] == "fast-transport-belt"
    assert m["underground-belt"] == "fast-underground-belt" and m["splitter"] == "fast-splitter"
    assert "electric-furnace" not in m.values()                    # 3×3 不能原地换 2×2
    assert "long-handed-inserter" not in m                          # 不同快速替换组
    assert tier_map(tech_state(EARLY), D) == {}                     # 最好档就是现有档
    assert tier_map(tech_state(LATER), D, ["belt"]).keys() == {"transport-belt", "underground-belt", "splitter"}


def test_compose_and_retier() -> None:
    old = {"assembling-machine-1": "assembling-machine-2"}
    new = {"assembling-machine-2": "assembling-machine-3", "assembling-machine-1": "assembling-machine-3"}
    assert compose(old, new) == {"assembling-machine-1": "assembling-machine-3",
                                 "assembling-machine-2": "assembling-machine-3"}
    e = mk(D, "assembling-machine-1", 3, 4, recipe="iron-gear-wheel")
    (r,) = retier([e], compose(old, new))
    assert r.name == "assembling-machine-3" and r.recipe == "iron-gear-wheel" and (r.x, r.y) == (3, 4)


def test_underground_ends_are_adjacent() -> None:
    ents: list[Entity] = []
    for y, d, xs in ((0, E, (0, 4, 6, 9)), (1, W, (9, 6, 4, 0))):
        for k, x in enumerate(xs):
            ents.append(mk(D, "underground-belt", x, y, d, ug="input" if k % 2 == 0 else "output"))
    ents.append(mk(D, "transport-belt", 20, 20))
    pairs = upgrade_items(list(reversed(ents)), {"underground-belt": "fast-underground-belt",
                                                 "transport-belt": "fast-transport-belt"})
    ugs = [old for old, _ in pairs if old.ug]
    for i in range(0, len(ugs), 2):
        a, b = ugs[i], ugs[i + 1]
        assert a.y == b.y and a.d == b.d and {a.ug, b.ug} == {"input", "output"}
        assert abs(a.x - b.x) in (3, 4)                          # 同一对，不是隔壁那对


def test_upgrade_keeps_geometry_and_only_touches_ai_records(tmp_path: Path) -> None:
    c, g = built_early(tmp_path)
    before = c._ai_entities()
    c.tech = tech_state(LATER)
    brief = c.plan_upgrade()
    assert [s["kind"] for s in brief["steps"]] == ["upgrade"]
    groups = brief["upgrade"]
    assert groups["assembling-machine-1->assembling-machine-2"]["n"] > 0
    assert groups["assembling-machine-1->assembling-machine-2"]["speed_x"] == 1.5
    assert groups["stone-furnace->steel-furnace"]["speed_x"] == 2.0
    assert groups["transport-belt->fast-transport-belt"]["n"] > 0
    assert brief["delta_mw"] > 0
    run = c.execute_plan(brief["id"])
    assert not run["left"], run
    specs = [e for batch in g.upgrades for e in batch]
    n_low = sum(1 for e in before if e.name in LOW)
    assert len(specs) == n_low
    assert {e["up"] for e in specs} <= LOW
    assert all(e["n"] not in LOW for e in specs)
    # 只换名字：位置、方向、地下带类型都一样
    key = lambda e: (e.x, e.y, e.d, e.ug)  # noqa: E731
    after = c._ai_entities()
    assert sorted(map(key, before)) == sorted(map(key, after))
    assert not {e.name for e in after} & LOW
    # 状态里记的是意图 + 换名表，再规划一次没东西可换
    assert c.bm is not None and c.bm.state.tier_map["transport-belt"] == "fast-transport-belt"
    assert c.bm.state.belt == "transport-belt" and c.bm.state.belt_now == "fast-transport-belt"
    again = c.plan_upgrade()
    assert again.get("nothing") is True


def test_new_builds_after_upgrade_use_new_tier(tmp_path: Path) -> None:
    c, g = built_early(tmp_path)
    c.tech = tech_state(LATER)
    c.execute_plan(c.plan_upgrade()["id"])
    n0 = len(g.built)
    brief = c.plan_production("iron-gear-wheel", 0.5, reuse=False, mine=False)
    assert brief["tiers"]["belt"] == "fast-transport-belt"
    c.execute_plan(brief["id"])
    new = [e for _, e in g.built[n0:]]
    assert new
    assert not {e["n"] for e in new} & LOW, {e["n"] for e in new} & LOW
    assert all(e["n"] not in UNDERGROUNDS | SPLITTERS or e["n"].startswith("fast-") for e in new)


def test_power_short_adds_power_block_first(tmp_path: Path) -> None:
    c, g = built_early(tmp_path)
    c.tech = tech_state(LATER)
    g.budget = {"generators": {"steam-engine": {"n": 2, "w": 2 * 9e5}}, "boilers": 1, "use_w": 1.5e6}
    brief = c.plan_upgrade()
    kinds = [s["kind"] for s in brief["steps"]]
    assert kinds[0] == "power" and kinds[-1] == "upgrade"
    assert brief["power"]["after_mw"] > brief["power"]["capacity_mw"] * 0.95
    plan = c.plans[brief["id"]]
    up = plan.steps[-1]
    assert plan.steps[0].id in up.needs


def test_power_capacity_limited_by_boilers() -> None:
    b = {"generators": {"steam-engine": {"n": 10, "w": 10 * 9e5}, "solar-panel": {"n": 5, "w": 5 * 6e4}}, "boilers": 3}
    # 太阳能按平均出力 70% 算（老 Mod 不报蓄电池数），不按峰值
    assert abs(power_capacity_w(b, D) - (6 * 9e5 + 5 * 6e4 * 0.7)) < 1e-6


def test_research_hint(tmp_path: Path) -> None:
    c, _ = built_early(tmp_path)
    assert "upgrade_factory" in c.upgrade_hint(["assembling-machine-2", "long-handed-inserter"])
    assert "upgrade_factory" in c.upgrade_hint(["turbo-transport-belt", "turbo-underground-belt"])
    assert "upgrade_factory" in c.upgrade_hint(["stack-inserter"])
    assert c.upgrade_hint(["rail"]) == ""


def test_sa_upgrade_turbo_belts_and_stack_inserter_no_cross_size_swaps(tmp_path: Path) -> None:
    """Space Age 在位升级：支持 express-*→turbo-* 与 bulk-inserter→stack-inserter，且绝不跨尺寸互换建筑。"""
    import json
    from server.rules.gamedata import GameData
    from server.rules.tech import TechState
    from server.geometry.upgrade_math import best_upgrade_tier, summarize

    sa_data = GameData.load_space_age()
    export = json.loads((Path(__file__).parent / "data" / "sa_2_1_proto.json").read_text(encoding="utf-8"))

    def sa_tech(unlocked: set[str] | None = None, all_done: bool = False) -> TechState:
        st = TechState.from_export(export["technologies"], export["recipes"])
        for name, t in st.techs.items():
            if all_done or (unlocked and name in unlocked):
                t.researched = True
                st.enabled |= set(t.unlocks)
        return st

    # 1. 解锁全部 SA 科技时：turbo 带 + stack-inserter 均可原地升级
    ts_all = sa_tech(all_done=True)
    m_all = tier_map(ts_all, sa_data)
    assert m_all["express-transport-belt"] == "turbo-transport-belt"
    assert m_all["express-underground-belt"] == "turbo-underground-belt"
    assert m_all["express-splitter"] == "turbo-splitter"
    assert m_all["transport-belt"] == "turbo-transport-belt"
    assert m_all["fast-transport-belt"] == "turbo-transport-belt"
    assert m_all["bulk-inserter"] == "stack-inserter"
    assert m_all["inserter"] == "fast-inserter"
    # 不把普通 fast-inserter 强行升级为昂贵的 bulk-inserter / stack-inserter
    assert "fast-inserter" not in m_all
    assert best_upgrade_tier("belt", ts_all, sa_data) == "turbo-transport-belt"
    # tech.best("belt") 仍保持 express（母星默认规划不强求钨）
    assert ts_all.best("belt", sa_data) == "express-transport-belt"

    # 2. 绝不跨尺寸互换（3×3 assembling-machine-3 ≠ 5×5 foundry，3×3 electric-mining-drill ≠ 5×5 big-mining-drill）
    for src, dst in m_all.items():
        assert sa_data.size_of(src) == sa_data.size_of(dst), (src, dst)
    for forbidden_dst in ("foundry", "electromagnetic-plant", "cryogenic-plant", "biochamber",
                          "big-mining-drill", "biolab", "recycler", "crusher", "electric-furnace"):
        assert forbidden_dst not in m_all.values()
    assert "assembling-machine-3" not in m_all
    assert "electric-mining-drill" not in m_all

    # 3. 未解锁 turbo / stack-inserter 科技时不越级
    ts_mid = sa_tech({"automation-3", "logistics-3", "fast-inserter", "bulk-inserter", "advanced-material-processing"})
    m_mid = tier_map(ts_mid, sa_data)
    assert m_mid.get("fast-transport-belt") == "express-transport-belt"
    assert "express-transport-belt" not in m_mid
    assert "bulk-inserter" not in m_mid

    # 4. 原版数据（无 turbo / stack-inserter）即使用 TechState.everything() 也不误生成 SA 升级项
    m_van = tier_map(TechState.everything(), D)
    assert "turbo-transport-belt" not in m_van.values()
    assert "stack-inserter" not in m_van.values()

    # 5. upgrade_items + summarize 正确统计 turbo 传送带与 stack-inserter（含类别、倍速、耗电增量）
    ents = [
        mk(sa_data, "express-transport-belt", 0, 0, E),
        mk(sa_data, "express-underground-belt", 1, 0, E, ug="input"),
        mk(sa_data, "express-underground-belt", 5, 0, E, ug="output"),
        mk(sa_data, "express-splitter", 6, 0, E),
        mk(sa_data, "bulk-inserter", 0, 2, E),
        mk(sa_data, "assembling-machine-3", 10, 0),
        mk(sa_data, "electric-mining-drill", 15, 0),
    ]
    pairs = upgrade_items(ents, m_all)
    upgraded_from = [old.name for old, _ in pairs]
    assert set(upgraded_from) == {
        "express-transport-belt", "express-underground-belt", "express-splitter", "bulk-inserter",
    }
    summ = summarize(pairs, sa_data)
    assert summ["groups"]["bulk-inserter->stack-inserter"]["kind"] == "inserter"
    assert summ["groups"]["express-transport-belt->turbo-transport-belt"]["kind"] == "belt"
    assert summ["groups"]["express-transport-belt->turbo-transport-belt"]["speed_x"] == round(60 / 45, 2)
    assert summ["delta_kw"] > 0


def test_sa_module_fit_all_eight_machines_and_constraints() -> None:
    """Space Age 全部 8 种带插件槽机器的插件槽数、产能限制、燃烧机零电耗与 Lua scanner 覆盖。"""
    from server.rules.gamedata import GameData
    from server.geometry.module_fit import candidates, decide, group_targets

    sa_data = GameData.load_space_age()
    avail = sorted(sa_data.modules)

    expected_slots = {
        "foundry": (4, "casting-iron", True),
        "electromagnetic-plant": (5, "processing-unit", True),
        "biochamber": (4, "agricultural-science-pack", True),
        "cryogenic-plant": (8, "cryogenic-science-pack", True),
        "big-mining-drill": (4, None, True),
        "biolab": (4, None, True),
        "recycler": (4, "scrap-recycling", False),
        "crusher": (2, "metallic-asteroid-crushing", True),
    }
    for mach, (slots, rec, prod_ok) in expected_slots.items():
        mspec = sa_data.machine_of(mach)
        assert mspec is not None and mspec.module_slots == slots, (mach, mspec)
        c_prod = candidates(sa_data, mach, rec, "prod", avail)
        assert len(c_prod) == 1 and len(c_prod[0]) == slots, (mach, c_prod)
        if prod_ok:
            assert c_prod[0] == ["productivity-module-3"] * slots, (mach, c_prod)
        else:
            assert c_prod[0] == ["speed-module-3"] * slots, (mach, c_prod)
            assert not sa_data.module_fits("productivity-module-3", mach, rec)

    # 非中间产物配方（foundry 造 turbo 带 / electromagnetic-plant 造插件）禁止产能插件
    for mach, rec in (("foundry", "turbo-transport-belt"), ("electromagnetic-plant", "quality-module-3"),
                      ("recycler", None)):
        assert not sa_data.module_fits("productivity-module-3", mach, rec)
        c_auto = candidates(sa_data, mach, rec, "auto", avail)
        assert c_auto and all("productivity" not in m for comb in c_auto for m in comb)

    # biochamber 是燃烧营养素的机器（energy="burner"），补装插件的电网 delta_w 必须为 0
    bio_samples = [[{
        "n": "biochamber", "x": 1.5, "y": 1.5, "t": "assembling-machine",
        "k": "agricultural-science-pack", "r": "agricultural-science-pack",
        "mo": ["", "", "", ""], "s": "working", "w": 500_000.0,
    }]]
    bio_g = next(iter(group_targets(bio_samples).values()))
    bio_dec = decide(bio_g, sa_data, "auto", avail)
    assert bio_dec["want"] == ["speed-module-3"] * 4
    assert bio_dec["delta_w"] == 0.0

    # biolab（type="lab"）缺科技包时自动挑含产能插件组合，且 scanner.lua 必须扫描 "lab"
    lab_samples = [
        [{"n": "biolab", "x": 2.5, "y": 2.5, "t": "lab", "k": "lab:biolab", "r": None,
          "mo": ["", "", "", ""], "s": "working", "w": 300_000.0}],
        [{"n": "biolab", "x": 2.5, "y": 2.5, "t": "lab", "k": "lab:biolab", "r": None,
          "mo": ["", "", "", ""], "s": "starved", "w": 300_000.0}],
    ]
    lab_g = next(iter(group_targets(lab_samples).values()))
    lab_dec = decide(lab_g, sa_data, "auto", avail)
    assert len(lab_dec["want"]) == 4 and any("productivity" in m for m in lab_dec["want"])
    assert lab_dec["delta_w"] > 0

    scanner_lua = (Path(__file__).resolve().parent.parent / "mod" / "factorio_ai_bridge" / "modules" / "scanner.lua").read_text(encoding="utf-8")
    assert '"lab"' in scanner_lua.split("MODULE_TARGET_TYPES")[1].splitlines()[0]


def test_sa_beacons_eligibility_coverage_and_retrofit(tmp_path: Path) -> None:
    """Space Age 机器插件塔资格、大尺寸/非正方形覆盖、内置产能叠加，以及 furnace smelts 保留。"""
    from server.geometry.bus_layout import BusManager
    from server.rules.gamedata import BEACON, GameData
    from server.rules.tech import TechState
    from server.geometry.templates.base import Layout, N, S
    from server.geometry.templates.beacon import beacon_covers, beacons_covering, entity_effect
    from server.operations.evolution import plan_retrofit_beacons

    sa_data = GameData.load_space_age()
    s3 = "speed-module-3"
    p3 = "productivity-module-3"

    # 8 种带插件槽的 SA 机器全部可受插件塔加成；无槽 SA 机器（captive-biter-spawner / agricultural-tower）不可
    for mach in ("foundry", "electromagnetic-plant", "biochamber", "cryogenic-plant",
                 "big-mining-drill", "biolab", "recycler", "crusher"):
        assert sa_data.can_beacon(mach), mach
    for no_b in ("captive-biter-spawner", "agricultural-tower"):
        assert not sa_data.can_beacon(no_b), no_b

    # 5×5 foundry（内置 +50% 产能）+ 4×prod3 + 1 座 2×speed3 插件塔：产能 0.5+0.4=0.9，速度 1-0.6+1.5=1.9
    f_ent = mk(sa_data, "foundry", 10, 10, N, recipe="casting-iron", modules=[p3] * 4)
    b_ent = mk(sa_data, BEACON, 17, 10, N, modules=[s3, s3])  # 距 foundry 右边 (x=15) 隔 2 格空地，仍在 3 格作用半径内
    assert beacon_covers(17, 10, f_ent)
    assert not beacon_covers(18, 10, f_ent)
    ef = entity_effect(f_ent, [b_ent], sa_data)
    assert ef.productivity == pytest.approx(0.9)
    assert ef.speed_mult == pytest.approx(1.9)

    # 非正方形旋转实体（recycler 4×2 朝东，crusher 3×2 朝东）覆盖按实际 w/h 判定
    rec_e = mk(sa_data, "recycler", 0, 0, E, smelts="scrap-recycling", modules=[s3] * 4)
    assert (rec_e.w, rec_e.h) == (4, 2)
    assert beacon_covers(6, 0, rec_e) and not beacon_covers(7, 0, rec_e)
    assert len(beacons_covering(rec_e, [mk(sa_data, BEACON, 6, 0, N, modules=[s3, s3])], sa_data)) == 1

    # plan_retrofit_beacons 在独立 SA 模块（foundry + biochamber + recycler(smelts)）上正常工作且不崩
    from server.geometry.bus_layout import ModuleRec
    g = UpGame()
    c = Commander(Settings(state_file=tmp_path / "sa_beacon_state.json"), g, data=sa_data)
    c.tech = TechState.everything()
    c.live = True
    c.refresh_game_data = lambda: {"recipes": 0}  # type: ignore[method-assign]
    c.bm = BusManager.create(0, 0, [], data=sa_data)
    ents = [
        mk(sa_data, "foundry", 20, 40, N, recipe="casting-iron", modules=[p3] * 4),
        mk(sa_data, "biochamber", 20, 46, N, recipe="agricultural-science-pack", modules=[p3] * 4),
        mk(sa_data, "recycler", 26, 40, N, smelts="scrap-recycling", modules=[s3] * 4),
        mk(sa_data, "substation", 25, 45, N, role="power"),
    ]
    c.bm.state.detached.append(ModuleRec(
        id="sa-mod", name="sa-test", kind="sa_foundry", x=20, y=40, width=10, height=10,
        entities=ents, ports=[], external=[], info={"detached": True},
    ))
    res = plan_retrofit_beacons(c, max_beacons=2)
    assert not res["nothing"], res
    assert len(res["placements"]) >= 1
    assert any("foundry" in k or "biochamber" in k or "recycler" in k for k in res["groups"])
    # 单测纯 biochamber（burner 机器）加插件塔：delta_kw 仅含插件塔本体 480 kW，不把燃烧功率算进电网
    res_bio = plan_retrofit_beacons(c, recipes=["agricultural-science-pack"], max_beacons=1)
    assert not res_bio["nothing"] and len(res_bio["placements"]) == 1
    assert res_bio["delta_kw"] == pytest.approx(480.0)

