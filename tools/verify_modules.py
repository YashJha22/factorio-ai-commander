"""实机验证插件（测试服专用，会改存档里的科技和实体）。

用法（设好 FAI_* 环境变量与 PYTHONPATH）：
    verify_modules.py research <科技>...       直接标成已研究（用 verify_upgrade 的实现）
    verify_modules.py plan [策略] [模式]       末端产物随时清走（当消耗者），产线跑起来后 plan_modules 采样出计划；
                                               给了模式就接着执行（fill_modules）
    verify_modules.py check                    每台装了插件的机器（控制台读不到 Mod 的 storage，不分 AI/玩家）：游戏里的速度/产能/耗电加成和 Python 模型比
    verify_modules.py small                    测试区 (4000,4000)：新建带插件（instant / ghost+机器人 / 角色）、
                                               补装插件（ghost 机器人送 + 低档换高档 / 角色从背包取）
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from server.core.config import load_settings  # noqa: E402
from server.execution.runtime import make_runtime  # noqa: E402
from tools.verify_upgrade import _collect_result_jobs, lua, research, sink  # noqa: E402


def _sinker(stop: threading.Event) -> None:
    c2 = make_runtime(load_settings())
    while not stop.is_set():
        sink(c2)
        time.sleep(0.25)


def plan(c, policy: str, mode: str | None) -> None:
    lua(c, "game.speed=4 storage.fai_sink=nil rcon.print(1)")
    stop = threading.Event()
    th = threading.Thread(target=_sinker, args=(stop,), daemon=True)
    th.start()
    try:
        time.sleep(30)                      # 先清 120 游戏秒，让堵住的产线动起来
        out = c.plan_modules(policy, samples=8, interval_s=4.0)
        print(json.dumps(out, ensure_ascii=False, indent=1)[:6000])
        if mode and not out.get("nothing"):
            run = c.execute_plan(out["id"], mode)
            print(json.dumps(run, ensure_ascii=False)[:3000])
            for r in run.get("results", []):
                for jid in _collect_result_jobs(c, out["id"], r):
                    print("job", jid, json.dumps(c._wait_job(jid, 120), ensure_ascii=False)[:800])
    finally:
        stop.set()
        th.join(5)
        lua(c, "game.speed=1 rcon.print(1)")


def check(c) -> None:
    c.refresh_game_data()
    got = json.loads(lua(c, """local s=game.surfaces[1] local o={}
for _,e in pairs(s.find_entities_filtered{type={'assembling-machine','furnace','mining-drill'},force='player'}) do
local inv=e.get_module_inventory() if inv and not inv.is_empty() then
local m={} for i=1,#inv do m[i]=inv[i].valid_for_read and inv[i].name or '' end
local r=nil if e.type~='mining-drill' and e.get_recipe() then r=e.get_recipe().name end
o[#o+1]={n=e.name,r=r,mo=m,sb=e.speed_bonus,pb=e.productivity_bonus,cb=e.consumption_bonus} end end
rcon.print(helpers.table_to_json(o))"""))
    mining = float(lua(c, "rcon.print(game.forces.player.mining_drill_productivity_bonus)") or 0)
    bad = 0
    seen: dict[str, int] = {}
    for e in got:
        mods = [m for m in e["mo"] if m]
        ef = c.data.effect(mods, e["n"], e.get("r"))
        pb = e["pb"] - (mining if e["n"] in ("electric-mining-drill", "pumpjack") else 0)
        ok = abs(ef.speed - e["sb"]) < 1e-6 and abs(ef.productivity - pb) < 1e-6 and abs(ef.consumption - e["cb"]) < 1e-6
        key = f"{e['n']}:{e.get('r')}:{'+'.join(mods)}"
        seen[key] = seen.get(key, 0) + 1
        if not ok:
            bad += 1
            if bad <= 5:
                print("MISMATCH", key, "game", e["sb"], e["pb"], e["cb"], "model", ef.speed, ef.productivity, ef.consumption)
    print("machines_with_modules", len(got), "model_mismatch", bad)
    for k, n in sorted(seen.items()):
        print(" ", n, k)
    print("power_budget", json.dumps(c.bridge.call("power_budget", {}) or {}, ensure_ascii=False)[:300])
    print("power", json.dumps(c.bridge.call("power", {}) or {}, ensure_ascii=False)[:300])


def small(c) -> None:
    lua(c, """local s=game.surfaces[1] s.request_to_generate_chunks({4010,4010},3) s.force_generate_chunk_requests()
for _,e in pairs(s.find_entities_filtered{area={{3980,3980},{4060,4060}}}) do if e.type~='character' then e.destroy() end end
local t={} for x=3980,4060 do for y=3980,4060 do t[#t+1]={name='grass-1',position={x,y}} end end s.set_tiles(t)
local f=game.forces.player f.technologies['construction-robotics'].researched=true
s.create_entity{name='electric-energy-interface',position={4030,4020},force=f}
for x=3998,4034,6 do s.create_entity{name='medium-electric-pole',position={x+0.5,4018.5},force=f} end
for x=3998,4034,6 do s.create_entity{name='medium-electric-pole',position={x+0.5,4006.5},force=f} end
local r=s.create_entity{name='roboport',position={4016,4012},force=f} r.insert{name='construction-robot',count=20}
local ch=s.create_entity{name='storage-chest',position={4020.5,4012.5},force=f}
ch.insert{name='assembling-machine-3',count=4} ch.insert{name='speed-module',count=8} ch.insert{name='speed-module-2',count=8}
ch.insert{name='productivity-module',count=8}
rcon.print('ok')""")

    def job(args: dict) -> dict:
        sub = c.bridge.call("build", {"surface": c.s.surface, **args}) or {}
        st = c._wait_job(int(sub["job"]), 30) if sub.get("accepted") else {}
        return {"accepted": sub.get("accepted"), "need": sub.get("need"), "missing": sub.get("missing"),
                "state": st.get("state"), "placed": st.get("placed"), "conflicts": st.get("conflicts")}

    def mods_at(x: float, y: float) -> str:
        return lua(c, f"""local s=game.surfaces[1] local e=s.find_entities_filtered{{position={{{x},{y}}},type='assembling-machine',limit=1}}[1]
if not e then local g=s.find_entities_filtered{{position={{{x},{y}}},type='entity-ghost',limit=1}}[1]
rcon.print(g and ('ghost req='..helpers.table_to_json(g.item_requests)) or 'none') return end
local inv=e.get_module_inventory() local m={{}} for i=1,#inv do m[i]=inv[i].valid_for_read and inv[i].name or '-' end
local px=e.item_request_proxy rcon.print(e.name..' ['..table.concat(m,',')..'] speed_b='..e.speed_bonus..' prod_b='..e.productivity_bonus
..(px and (' proxy='..helpers.table_to_json(px.item_requests)) or ''))""")

    sp = lambda x, y, mo, **kw: {"n": "assembling-machine-3", "x": x, "y": y, "r": "iron-gear-wheel", "mo": mo, **kw}  # noqa: E731
    # 1) instant 新建带插件
    print("inst", job({"entities": [sp(4000.5, 4000.5, ["speed-module"] * 4)], "mode": "instant", "label": "mo-i"}))
    print("  ", mods_at(4000.5, 4000.5))
    # 2) ghost 新建带插件：虚影带 insert_plan，机器人建好后送插件
    print("ghost", job({"entities": [sp(4004.5, 4000.5, ["speed-module-2"] * 2 + ["productivity-module"] * 2)],
                        "mode": "ghost", "label": "mo-g"}))
    print("  ", mods_at(4004.5, 4000.5))
    # 3) instant 建一台空的，ghost 补装（请求代理，机器人送）；再建一台装速度 1，ghost 换成速度 2（低档换高档）
    print("inst2", job({"entities": [{"n": "assembling-machine-3", "x": 4008.5, "y": 4000.5, "r": "iron-gear-wheel"},
                                     sp(4012.5, 4000.5, ["speed-module"] * 4)], "mode": "instant", "label": "mo-i2"}))
    print("fill g", job({"entities": [sp(4008.5, 4000.5, ["productivity-module"] * 4, fill=True),
                                      sp(4012.5, 4000.5, ["speed-module-2"] * 4, fill=True)],
                         "mode": "ghost", "label": "mo-fg", "atomic": False}))
    print("  ", mods_at(4008.5, 4000.5))
    print("  ", mods_at(4012.5, 4000.5))
    # 4) 玩家建的（未登记）：补装要拒绝
    lua(c, "game.surfaces[1].create_entity{name='assembling-machine-3',position={4016.5,4000.5},force='player',recipe='iron-gear-wheel'} rcon.print(1)")
    print("fill human", job({"entities": [sp(4016.5, 4000.5, ["speed-module"] * 4, fill=True)], "mode": "instant",
                             "label": "mo-h", "atomic": False}))
    lua(c, "game.speed=8 rcon.print(1)")
    time.sleep(10)
    lua(c, "game.speed=1 rcon.print(1)")
    print("after robots:")
    for x in (4004.5, 4008.5, 4012.5, 4016.5):
        print("  ", x, mods_at(x, 4000.5))
    print("chest", lua(c, """local ch=game.surfaces[1].find_entities_filtered{name='storage-chest',limit=1}[1]
rcon.print(helpers.table_to_json(ch.get_inventory(defines.inventory.chest).get_contents()))"""))
    # 5) 角色：新建带插件 + 补装（背包里扣，换下来的回背包）
    c.bridge.call("set_config", {"allow_cheats": True})
    c.bridge.call("spawn_ai_engineer", {"id": "mo", "position": {"x": 4005, "y": 4030}})
    c.bridge.call("control_agent", {"id": "mo", "action": "give", "params": {"items": {
        "assembling-machine-3": 1, "speed-module-2": 6, "productivity-module": 1}}})
    print("char new", job({"entities": [sp(4000.5, 4026.5, ["speed-module-2"] * 2 + ["productivity-module"] * 2)],
                           "mode": "character", "agent": "mo", "label": "mo-c"}))
    print("  ", mods_at(4000.5, 4026.5))
    print("inst3", job({"entities": [sp(4006.5, 4026.5, ["speed-module"] * 4)], "mode": "instant", "label": "mo-i3"}))
    print("char fill", job({"entities": [sp(4006.5, 4026.5, ["speed-module-2"] * 4, fill=True)], "mode": "character",
                            "agent": "mo", "label": "mo-cf", "atomic": False}))
    time.sleep(4)
    print("  ", mods_at(4006.5, 4026.5))
    print("agent inv", (c.bridge.call("agent_status", {"id": "mo"}) or {}).get("inv"))
    c.bridge.call("control_agent", {"id": "mo", "action": "dismiss"})
    c.bridge.call("set_config", {"allow_cheats": False})


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print((__doc__ or "").strip())
        return
    if len(sys.argv) < 2 or sys.argv[1] not in ("research", "plan", "check", "small"):
        raise SystemExit((__doc__ or "").strip())
    cmd = sys.argv[1]
    c = make_runtime(load_settings())
    c.bridge.call("ping")
    if cmd == "research":
        research(c, sys.argv[2:])
    elif cmd == "plan":
        plan(c, sys.argv[2] if len(sys.argv) > 2 else "auto", sys.argv[3] if len(sys.argv) > 3 else None)
    elif cmd == "check":
        check(c)
    elif cmd == "small":
        small(c)


if __name__ == "__main__":
    main()
