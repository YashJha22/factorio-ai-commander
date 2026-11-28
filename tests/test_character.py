"""角色模式实测（2026-11-25，新地图早期科技）暴露的规划问题：没研究组合器时不装限速器；清单里列出限速器 /
定额放行要的组合器；角色模式下电站点火派给 AI 角色（去材料箱拿煤、给锅炉和烧煤机械臂加煤）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from server.geometry.bus_layout import BusManager
from server.planning import BUS_KINDS, METER_PARTS, PlanContext, make_plan, module_layout
from server.rules.tech import TechState
from tests.test_commander import D, make


def _early() -> TechState:
    """早期科技：配方都解锁了，只有组合器没有（没研究电路网络）。"""
    return TechState(enabled=set(D.recipes) - set(METER_PARTS))


def test_no_meter_without_combinators() -> None:
    p = make_plan(PlanContext(data=D, tech=_early(), mine=False), "automation-science-pack", 0.5)
    fin = [s for s in p.steps if s.item == "automation-science-pack"]
    assert fin and all(s.params.get("_no_meter") and not s.params.get("_meter_rate") for s in fin)
    assert not any(s.params.get("_meter_rate") for s in p.steps)
    assert any("电路网络" in w for w in p.warnings)
    assert not any(r in p.bom for r in METER_PARTS)
    bm = BusManager.create(0, 0, [], data=D)
    for st in p.steps:
        if st.kind in BUS_KINDS:
            bm.add_module(module_layout(st.kind, st.params, D), f"p-{st.id}", st.kind)
    assert not any(e.role == "meter" for m in bm.state.modules for e in m.entities)


def test_bom_lists_meter_combinators() -> None:
    """研究了电路网络：最终产物出口的限速器要 3 个组合器，清单里有（角色模式要背包里有）。"""
    p = make_plan(PlanContext(data=D, tech=TechState.everything(), mine=False), "automation-science-pack", 0.5)
    fin = [s for s in p.steps if s.item == "automation-science-pack"]
    for r in METER_PARTS:
        assert p.bom.get(r, 0) >= len(fin)
        assert all(s.bom.get(r) == 1 for s in fin)


def test_character_kickstart_goes_to_agent(tmp_path: Path) -> None:
    """角色模式点火：派给 AI 角色两个任务——拿煤（每个烧煤建筑 5 块 + 5）、给电站范围里的烧煤建筑加到 5 块。"""
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("iron-gear-wheel", 0.5, reuse=False, mine=False)
    plan = c.plans[brief["id"]]
    power = next((s for s in plan.steps if s.kind == "power"), None)
    if power is None:
        c._need_bus()
        from server.planning import Planner
        pl = Planner(PlanContext(data=D, tech=TechState.everything(), power_ok=False, mine=False))
        pl._power(2000)
        power = pl.steps[0]
    power.params["_at"] = [10, 40]
    power.params["_dir"] = 0
    calls: list[tuple[str, dict[str, Any]]] = []
    orig = g.call

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "control_agent":
            calls.append((str((args or {}).get("action")), (args or {}).get("params") or {}))
            return {"ok": True}
        return orig(cmd, args)

    g.call = call                                # type: ignore[method-assign]
    out = c._kickstart(power, [], "character")
    assert out["ok"] and [a for a, _ in calls] == ["supply", "refuel"]
    lay = module_layout("power", power.params, D)
    burners = sum(e.name in ("boiler", "burner-inserter") for e in lay.entities)
    assert calls[0][1]["items"] == {"coal": 5 * burners + 5}
    assert calls[1][1]["min"] == 5 and calls[1][1]["radius"] > 2
    assert c._kickstart(power, [], "ghost")["ok"] is False      # 虚影模式照旧交给玩家


def test_character_mode_replaces_bus_belts_without_instant_deconstruct(tmp_path: Path) -> None:
    """角色模式下替换总线传送带（放分流器/地下带）：绝不调 instant 瞬拆，改传 remove_ai 交给角色先亲手挖回背包。"""
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, ["iron-plate", "copper-plate"], supply={"iron-plate": 15.0, "copper-plate": 15.0})
    assert c.build_production_module("iron-gear-wheel", 0.5, build_mode="character")["ok"]
    # 模拟总线已往东延伸并铺过直带（例如后续扩车道或取料口落在已铺段），验证替换旧带时走 remove_ai 而非 instant 瞬拆
    c.bm.state.end_x += 40
    assert c.build_production_module("electronic-circuit", 0.5, build_mode="character")["ok"]
    assert not any(cmd == "deconstruct_ai" and a.get("mode") == "instant" for cmd, a in g.calls)
    builds = [a for cmd, a in g.calls if cmd == "build"]
    assert any(a.get("remove_ai") for a in builds), "替换已有总线传送带应通过 remove_ai 交给角色亲手拆除"


def test_character_execute_plan_pauses_while_job_running(tmp_path: Path) -> None:
    """character 模式多步计划：前一步施工任务仍在 running 或 blocked 时，execute_plan 暂停返回 in_progress 不抢跑。"""
    c, g = make(tmp_path)
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False, mine=False)
    job_states: dict[int, str] = {}
    orig = g.call

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "job_status":
            jid = int((args or {}).get("id") or 0)
            st = job_states.get(jid, "running")
            return {"state": st, "id": jid, "counts": {"done": 0, "pending": 5}}
        return orig(cmd, args)

    g.call = call  # type: ignore[method-assign]
    r1 = c.execute_plan(brief["id"], build_mode="character", wait_character=False)
    assert r1.get("in_progress") is not None
    assert r1["in_progress"]["state"] == "running"
    submitted_1 = [s for s in c.plans[brief["id"]].steps if s.status == "submitted"]
    assert len(submitted_1) == 1, "只应下发第 1 步，绝不能在前序任务未完工前抢跑后续步骤"

    # 再次调用但任务仍在 running：依然不推进下一步
    r2 = c.execute_plan(brief["id"], build_mode="character", wait_character=False)
    assert r2.get("in_progress") is not None and len([s for s in c.plans[brief["id"]].steps if s.status == "submitted"]) == 1

    # 模拟全部任务依次完工：继续执行完所有步骤
    for jid in range(1, 30):
        job_states[jid] = "done"
    r3 = c.execute_plan(brief["id"], build_mode="character", wait_character=True)
    assert r3.get("in_progress") is None
    assert not r3["left"], r3


def test_character_wait_handles_running_blocked_and_done_transitions(tmp_path: Path, monkeypatch: Any) -> None:
    """execute_plan(wait_character=True)：running→done 顺利推进；blocked 立刻暂停返回缺料；超时返回 running 不抢跑。"""
    import time as _time
    monkeypatch.setattr(_time, "sleep", lambda _s: None)

    c, g = make(tmp_path)
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("automation-science-pack", 0.5, reuse=False, mine=False)
    plan = c.plans[brief["id"]]
    # 记录每个 job 的状态序列（每次 job_status 依次弹出，最后一项持续返回）
    seqs: dict[int, list[dict[str, Any]]] = {
        1: [
            {"state": "running", "id": 1, "counts": {"done": 2, "pending": 5}},
            {"state": "done", "id": 1, "counts": {"done": 7}},
        ],
        2: [
            {"state": "running", "id": 2, "counts": {"done": 1, "pending": 4}},
            {"state": "blocked", "id": 2, "counts": {"done": 1, "missing": 4}, "missing": {"stone-furnace": 4}},
        ],
    }
    orig = g.call

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "job_status":
            jid = int((args or {}).get("id") or 0)
            q = seqs.get(jid)
            if q:
                return q.pop(0) if len(q) > 1 else q[0]
            return {"state": "done", "id": jid, "counts": {"done": 5}}
        return orig(cmd, args)

    g.call = call  # type: ignore[method-assign]
    # 1) 第 1 步 running→done 推进到第 2 步，第 2 步进入 blocked → 立即返回 in_progress(blocked) 且不跑第 3 步
    r1 = c.execute_plan(brief["id"], build_mode="character", wait_character=True, step_timeout_s=5.0)
    assert r1["in_progress"]["state"] == "blocked"
    assert r1["in_progress"]["job"] == 2
    assert r1["in_progress"]["missing"] == {"stone-furnace": 4}
    assert plan.steps[0].status == "done"
    assert plan.steps[1].status == "submitted"
    assert all(s.status == "pending" for s in plan.steps[2:])

    # 2) 第 2 步补料后仍处于 running 且超过 step_timeout_s → 干净返回 in_progress(running) 不抢跑
    seqs[2] = [{"state": "running", "id": 2, "counts": {"done": 3, "pending": 2}}]
    r2 = c.execute_plan(brief["id"], build_mode="character", wait_character=True, step_timeout_s=0.005)
    assert r2["in_progress"]["state"] == "running" and r2["in_progress"]["job"] == 2
    assert all(s.status == "pending" for s in plan.steps[2:])

    # 3) 第 2 步及后续任务全部 done → 顺利跑完整个计划
    seqs[2] = [{"state": "done", "id": 2, "counts": {"done": 5}}]
    r3 = c.execute_plan(brief["id"], build_mode="character", wait_character=True, step_timeout_s=5.0)
    assert r3.get("in_progress") is None
    assert not r3["left"], r3
    assert all(s.status in ("done", "submitted") for s in plan.steps)


def test_find_mine_expands_outer_chunks_when_starter_patch_full(tmp_path: Path) -> None:
    """Supplier._find_mine_once：初始矿簇放不下（或 512 格内暂无该矿）时触发 generate_chunks 扩外圈区块并重选。"""
    import pytest
    from server.logistics.mining import SupplyError
    from server.geometry.templates.mining import MineSpec

    c, g = make(tmp_path)
    c.init_main_bus(0, 0, [])
    # 初始铁矿 (0,120,40,160) 全被已有建筑占满
    for x in range(0, 40):
        for y in range(120, 160):
            g.occ[(x, y)] = "occupied"

    gen_calls: list[dict[str, Any]] = []
    expanded = {"iron": False, "stone": False}
    orig = g.call

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        if cmd == "generate_chunks":
            gen_calls.append(dict(args or {}))
            if not expanded["iron"]:
                expanded["iron"] = True
                g.extra_ores.append(("iron-ore", (200, 120, 240, 160)))
                return {"missing": 24, "chunks": (args or {}).get("chunks", 15)}
            if not expanded["stone"] and "stone" not in g.ores:
                expanded["stone"] = True
                g.ores["stone"] = (-200, 120, -160, 160)
                return {"missing": 16, "chunks": (args or {}).get("chunks", 15)}
            return {"missing": 0, "chunks": (args or {}).get("chunks", 15)}
        return orig(cmd, args)

    g.call = call  # type: ignore[method-assign]
    # 1) 初始铁矿满 → 外扩区块后在新生成的外圈铁矿 (200..240, 120..160) 上成功落地
    lay = c.supplier._find_mine_once(MineSpec(resource="iron-ore", drills=4), (20, 60), set())
    assert any(gc.get("chunks", 0) >= 10 for gc in gen_calls), gen_calls
    drills = [e for e in lay.entities if e.role == "drill"]
    assert len(drills) == 4
    assert all(200 <= e.x < 240 and 120 <= e.y < 160 for e in drills)

    # 2) 初始 512 格内完全没有石矿 → 外扩区块后发现新石矿并落地
    lay_stone = c.supplier._find_mine_once(MineSpec(resource="stone", drills=2), (20, 60), set())
    s_drills = [e for e in lay_stone.entities if e.role == "drill"]
    assert len(s_drills) == 2 and all(-200 <= e.x < -160 and 120 <= e.y < 160 for e in s_drills)

    # 3) 外扩后再无新区块（missing=0）且无铀矿 → 正常抛 SupplyError，不无限递归
    with pytest.raises(SupplyError, match="uranium-ore"):
        c.supplier._find_mine_once(MineSpec(resource="uranium-ore", drills=2), (20, 60), set())


def test_character_mode_links_starter_power_after_done(tmp_path: Path) -> None:
    """character 模式从零开局：第 1 步电站完工后 status 变为 done，总线建出电杆后 _link_pending_power 仍能补拉电线。"""
    c, g = make(tmp_path)
    g.power_nets = []
    c.init_main_bus(0, 0, [])
    brief = c.plan_production("iron-gear-wheel", 0.5, reuse=False, mine=False)
    assert brief["steps"][0]["kind"] == "power"

    res = c.execute_plan(brief["id"], build_mode="character", wait_character=True)
    assert not res["left"], res
    power_step = c.plans[brief["id"]].steps[0]
    assert power_step.status == "done"
    assert power_step.params.get("_linked") is True
    labels = [a["label"] for cmd, a in g.calls if cmd == "build"]
    assert "power" in labels and "power-link" in labels, labels
    assert labels.index("power-link") > labels.index("power")


def test_character_lua_sa_guards_oscillation_rearm_terraform_and_threats() -> None:
    """核对 agent_controller.lua & terrain.lua 的全部 Space Age 与防死循环修复：
    - solar-1 防乒乓：外环偏移传送、跨循环单调 total_tp / idx_tp0 熔断、self_block 优先建造半径内落脚且不误清 sb_tries；
    - 多星球隔离：build / terraform / rearm / repair / mine_ai / follow 均检查 surface_mismatch，status 带 surface；
    - 多弹种补弹：steps.rearm 支持 artillery-turret、artillery_turret_ammo 与弹药类别匹配；
    - Aquilo 二阶段角色铺地：terrain.lua 传递 overlay_item/overlay_tiles/surface，steps.terraform 走两阶段并按原型条件判定；
    - Space Age 威胁：探测毁灭者 segmented-unit 与重型五足兽 spider-unit 并强制撤离，忽略 neutral / fulgoran-ruin-attractor。"""
    root = Path(__file__).parent.parent / "mod" / "factorio_ai_bridge" / "modules"
    ac = (root / "agent_controller.lua").read_text(encoding="utf-8")
    tr = (root / "terrain.lua").read_text(encoding="utf-8")

    # 1) solar-1 oscillation fixes
    assert "a.total_tp = (a.total_tp or 0) + 1" in ac
    assert "t.idx_tp0 = a.total_tp or 0" in ac
    assert 'reason = "unreachable_loop"' in ac
    assert "pick_in_reach" in ac and "pick_escape" in ac
    assert "util.dist(cand, ent.pos) <= reach" in ac

    # 2) multi-surface guards
    assert ac.count('"surface_mismatch"') >= 6
    assert "surface = (c and c.valid and c.surface.name) or a.surface" in ac

    # 3) SA turret rearm (gun / rocket / railgun / artillery)
    assert '{ "ammo-turret", "artillery-turret" }' in ac
    assert "defines.inventory.artillery_turret_ammo" in ac
    assert "turret_accepts_ammo" in ac

    # 4) Aquilo 2-pass character terraform
    assert "enqueue_terraform(id, tl, cl, tile_item, ov_item, ov_tl, surf.name)" in tr
    assert "tile_can_place_item" in ac
    assert "overlay_tiles" in ac and "overlay_item" in ac
    assert 'collides_with("water_tile")' not in ac

    # 5) SA threats: Demolisher + heavy Pentapod flee, neutral ruin safe
    assert '"segmented-unit"' in ac
    assert '"spider-unit"' in ac
    assert "fulgoran-ruin-attractor" in ac
    assert "not heavy_sa" in ac


def test_character_mode_aquilo_pave_terrain_sends_two_stage_payload(tmp_path: Path) -> None:
    """character 模式下在 Aquilo 调用 pave_terrain，按两阶段给 Mod 传 ice-platform + concrete 与 overlay_tiles。"""
    from server.rules.gamedata import GameData
    from server.operations.terrain_ops import CONCRETE_ITEM, ICE_PLATFORM_ITEM

    c, g = make(tmp_path)
    c.data = GameData.load_space_age()
    c.s.surface = "aquilo"
    orig = g.call
    tf_calls: list[dict[str, Any]] = []

    def call(cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "scan_area" and args.get("extended"):
            return {"x0": 0, "y0": 0, "w": 3, "h": 1, "rows": ["IMM"]}
        if cmd == "terraform":
            tf_calls.append(dict(args))
            return {"mode": args.get("mode"), "queued": 1}
        return orig(cmd, args)

    g.call = call  # type: ignore[method-assign]
    out = c.pave_terrain(0, 0, 3, 1, build_mode="character")
    assert out["ok"] is True
    assert out["bom"] == {ICE_PLATFORM_ITEM: 1, CONCRETE_ITEM: 3}
    assert len(tf_calls) == 2
    assert all(tc["mode"] == "character" and tc["surface"] == "aquilo" for tc in tf_calls)
    assert tf_calls[0]["tile_item"] == ICE_PLATFORM_ITEM and tf_calls[0]["overlay_item"] == CONCRETE_ITEM
    assert tf_calls[1]["overlay_tiles"] == [[1, 0], [2, 0]]


def test_agent_controller_same_surface_helper_and_callsites() -> None:
    """回归：agent_controller.lua 统一通过 same_surface(c, s) 比对 nil / 整数 index / userdata / 字符串表面，
    所有任务步骤与 idle_behaviour 不得残留易受类型错配影响的裸 `c.surface.name ~= job.surface` 等比对。"""
    import re

    ac_path = Path(__file__).parent.parent / "mod" / "factorio_ai_bridge" / "modules" / "agent_controller.lua"
    ac = ac_path.read_text(encoding="utf-8")

    # 1) same_surface(c, s) 实现完整支持 nil / number(index) / userdata / string(name)
    m = re.search(r"local function same_surface\(c,\s*s\)(.*?)\nend", ac, re.S)
    assert m is not None, "agent_controller.lua 缺少 local function same_surface(c, s)"
    body = m.group(1)
    assert "s == nil" in body and "return true" in body
    assert 'type(s)' in body or 'tp == "number"' in body
    assert '== "number"' in body and "c.surface.index == s" in body
    assert '== "userdata"' in body and "c.surface == s" in body
    assert "c.surface.name == s" in body

    # 2) steps.build / steps.repair / steps.mine_ai / steps.terraform / steps.rearm 与 idle_behaviour 全部调用 same_surface(...)
    for fn_pat, call_sub in (
        (r"function steps\.repair\b.*?(?=\nfunction |\nlocal function |\Z)", "same_surface(c, t.surface)"),
        (r"function steps\.mine_ai\b.*?(?=\nfunction |\nlocal function |\Z)", "same_surface(c, t.surface)"),
        (r"function steps\.build\b.*?(?=\nfunction |\nlocal function |\Z)", "same_surface(c, job.surface)"),
        (r"function steps\.terraform\b.*?(?=\nfunction |\nlocal function |\Z)", "same_surface(c, t.surface)"),
        (r"function steps\.rearm\b.*?(?=\nfunction |\nlocal function |\Z)", "same_surface(c, t.surface)"),
        (r"local function idle_behaviour\b.*?(?=\nlocal function |\nfunction |\Z)", "same_surface(c, job.surface)"),
    ):
        fm = re.search(fn_pat, ac, re.S)
        assert fm is not None, f"未找到匹配函数：{fn_pat}"
        assert call_sub in fm.group(0), f"{fn_pat} 未使用 {call_sub}"

    # 3) 全文件严禁残留裸字符串表面比对 bug
    for forbidden in (
        "c.surface.name ~= job.surface",
        "job.surface == c.surface.name",
        "c.surface.name == job.surface",
        "job.surface ~= c.surface.name",
        "c.surface.name ~= t.surface",
        "t.surface ~= c.surface.name",
        "t.surface == c.surface.name",
        "c.surface.name == t.surface",
    ):
        assert forbidden not in ac, f"agent_controller.lua 残留裸表面比对 bug：{forbidden}"


def test_agent_controller_flee_tries_enemy_blocked_livelock_breaker() -> None:
    """回归：agent_controller.lua 防止角色在敌群/虫巢旁 WALKING↔FLEEING 活锁：
    - combat_check 仅在首次切入 FLEEING（not was_flee）且执行 build 时递增 a.task.flee_tries；
    - steps.build 检测到 flee_tries >= 3 时，将该格周围 24 格内的 pending 实体记为 reason='enemy_blocked' 并清零 t.flee_tries。"""
    import re

    ac_path = Path(__file__).parent.parent / "mod" / "factorio_ai_bridge" / "modules" / "agent_controller.lua"
    ac = ac_path.read_text(encoding="utf-8")

    # 1) combat_check 仅在非连续 FLEEING（not was_flee）切入时累计 a.task.flee_tries
    m_cc = re.search(r"local function combat_check\b.*?(?=\nlocal function |\nfunction |\Z)", ac, re.S)
    assert m_cc is not None
    cc = m_cc.group(0)
    assert 'local was_flee = (a.state == "FLEEING")' in cc
    assert 'if not was_flee and a.task and a.task.kind == "build" and a.task.idx then' in cc
    assert "a.task.flee_tries = (a.task.flee_tries or 0) + 1" in cc

    # 2) steps.build 在 flee_tries >= 3 时批量标记 24 格内 pending 实体为 enemy_blocked 并清零 t.flee_tries
    m_sb = re.search(r"function steps\.build\b.*?(?=\nfunction |\nlocal function |\Z)", ac, re.S)
    assert m_sb is not None
    sb = m_sb.group(0)
    assert "if t.idx and (t.flee_tries or 0) >= 3 then" in sb
    assert "local r2 = 24 * 24" in sb
    assert 'reason = "enemy_blocked"' in sb
    assert sb.count("t.flee_tries = 0") >= 2, "steps.build 熔断后及切换目标实体时均需清零 t.flee_tries"


def test_lua_track_a_character_and_builder_regressions() -> None:
    """回归 Fix Track A（P0 #1/#3 + P1 #8/#9/#10）：
    - builder.lua: mine_ai 传 surface=surf.index、instant/ghost 落盘 remove_ai、self_block 同地表校验、
      create_entity 后 e.valid 校验、surf_index 隔离 pos_key + 迁移、out-of-map 排除、get_surface 空校验、B.fail_job；
    - agent_controller.lua: get_segmented_units + segment 毁灭者探测、on_setting_changed 标签/重生联动、
      steps.refuel can_insert 校验、steps.terraform 重置 t.asked、respawn_agent 空地表保护、
      exhausted build 调 B.fail_job、A.command 阵亡校验、util.sorted_keys 联机确定性遍历。"""
    root = Path(__file__).parent.parent / "mod" / "factorio_ai_bridge" / "modules"
    b = (root / "builder.lua").read_text(encoding="utf-8")
    ac = (root / "agent_controller.lua").read_text(encoding="utf-8")

    # builder.lua
    assert '{ kind = "mine_ai", boxes = remove_ai, surface = surf.index }' in b
    assert '{ kind = "mine_ai", boxes = { args.area }, surface = surf.index }' in b
    assert "elseif remove_ai then" in b
    assert "c.surface == surf" in b
    assert "if not (e and e.valid) then return nil end" in b
    assert "local function pos_key(surf_index, name, p)" in b
    assert "migrate_pos_table" in b
    assert 't.name ~= "out-of-map"' in b
    assert b.count("if not (surf and force) then") >= 5
    assert "function B.fail_job(job, reason)" in b
    assert "util.sorted_keys(need_m)" in b and "util.sorted_keys(req)" in b

    # agent_controller.lua
    assert "surf.get_segmented_units" in ac
    assert 'type = "segment"' in ac and "seg.segmented_unit" in ac
    assert 'enemy.type == "segment"' in ac
    assert "function A.on_setting_changed(setting_name)" in ac
    assert '"fai-chat-prefix"' in ac and '"fai-auto-respawn-seconds"' in ac
    assert "inv.can_insert({ name = probe_fuel, count = 1 })" in ac
    assert "t.asked[item] = nil" in ac
    assert "local surf = game.get_surface(a.surface or storage.config.surface)" in ac
    assert "B.fail_job(job, why)" in ac
    assert "util.sorted_keys(storage.agents)" in ac
    assert "util.sorted_keys(t.items)" in ac
    assert "util.sorted_keys(p.items or {})" in ac
    assert 'error("AI 工程师当前已阵亡，无法执行 " .. action)' in ac





