"""实机验证在位升级（测试服专用，会改存档里的科技和实体）。

用法（设好 FAI_* 环境变量与 PYTHONPATH）：
    verify_upgrade.py flow <游戏秒> [速度]   末端产物随时清走当消耗者，测各产物每秒产量
    verify_upgrade.py human                  把一台 AI 组装机换成“玩家建的”（同位置未登记），记下位置
    verify_upgrade.py research <科技>...     直接标成已研究
    verify_upgrade.py plan | run [模式]      plan_upgrade / upgrade_factory
    verify_upgrade.py check                  核对：AI 记录里没有旧档、地下带都配对、分接臂电路条件和红线还在、
                                             组装机配方都在、同格没有叠放、“玩家”那台没被换
    verify_upgrade.py small                  测试区 (4000,4000)：ghost 模式由机器人换 + 认领，角色模式换
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from server.core.config import load_settings  # noqa: E402
from server.execution.runtime import make_runtime  # noqa: E402

SINK = ["automation-science-pack", "logistic-science-pack", "military-science-pack", "chemical-science-pack"]
WATCH = SINK + ["iron-plate", "copper-plate", "steel-plate", "iron-gear-wheel", "electronic-circuit", "plastic-bar",
                "sulfur", "advanced-circuit", "engine-unit"]
HUMAN_FILE = Path("up_human.json")


def lua(c, code: str) -> str:
    return c.bridge.raw("/silent-command " + code.replace("\n", " ")).strip()


def counts(c) -> dict:
    names = ",".join(f"'{n}'" for n in WATCH)
    return json.loads(lua(c, f"""local st=game.forces.player.get_item_production_statistics(game.surfaces[1])
local o={{tick=game.tick}} for _,n in pairs({{{names}}}) do o[n]=st.get_input_count(n) end
rcon.print(helpers.table_to_json(o))"""))


def sink(c) -> int:
    names = ",".join(f"'{n}'" for n in SINK)
    out = lua(c, f"""local n=0 local s=game.surfaces[1]
storage.fai_sink=storage.fai_sink or s.find_entities_filtered{{type={{'transport-belt','underground-belt','splitter'}},force='player'}}
for _,b in pairs(storage.fai_sink) do if b.valid then for i=1,b.get_max_transport_line_index() do local l=b.get_transport_line(i)
for _,nm in pairs({{{names}}}) do n=n+l.remove_item{{name=nm,count=100}} end end end end
rcon.print(n)""")
    return int(out or 0)


def flow(c, seconds: float, speed: float) -> None:
    lua(c, f"game.speed={speed} storage.fai_sink=nil rcon.print(game.speed)")
    end = time.time() + 15
    while time.time() < end:                     # 先清一阵，让堵住的产线动起来
        sink(c)
        time.sleep(0.25)
    a = counts(c)
    removed = 0
    while True:
        removed += sink(c)
        time.sleep(0.25)
        b = counts(c)
        if b["tick"] - a["tick"] >= seconds * 60:
            break
    dt = (b["tick"] - a["tick"]) / 60
    print(json.dumps({"game_s": round(dt), "removed": removed,
                      "per_s": {k: round((b[k] - a[k]) / dt, 3) for k in WATCH if b[k] - a[k] > 0}}, ensure_ascii=False))


def human(c) -> None:
    st = c._need_bus().state
    m = next(m for m in st.modules for e in m.entities if e.name.startswith("assembling-machine"))
    e = next(e for e in m.entities if e.name.startswith("assembling-machine"))
    name = c.tier_map.get(e.name, e.name)
    cx, cy = e.center()
    out = lua(c, f"""local s=game.surfaces[1] local a=s.find_entities_filtered{{position={{{cx},{cy}}},name='{name}',limit=1}}[1]
local r=a.get_recipe() r=r and r.name a.destroy()
local b=s.create_entity{{name='{name}',position={{{cx},{cy}}},force='player'}} if r then b.set_recipe(r) end
rcon.print(b.name..' '..tostring(r))""")
    HUMAN_FILE.write_text(json.dumps({"x": cx, "y": cy, "name": name, "module": m.id}), encoding="utf-8")
    print("human", m.id, cx, cy, out)


def research(c, techs: list[str]) -> None:
    code = "local f=game.forces.player " + " ".join(f"f.technologies['{t}'].researched=true" for t in techs) + " rcon.print('ok')"
    print(lua(c, code))


def check(c) -> None:
    from server.geometry.upgrade_math import tier_map
    c.refresh_game_data()
    m = tier_map(c.tech, c.data)
    ents = c._ai_entities()
    old = [e for e in ents if e.name in m]
    print("ai_entities", len(ents), "still_low_in_records", len(old))
    # 按记录逐格核对游戏里的名字（抽样全部组装机/熔炉/机械臂/地下带/分流器，传送带抽 1/5）
    pick = [e for i, e in enumerate(ents)
            if e.name.startswith(("assembling", "steel-furnace", "stone-furnace", "fast-inserter", "inserter",
                                  "fast-underground", "underground", "fast-splitter", "splitter"))
            or (e.name.endswith("transport-belt") and i % 5 == 0)]
    mism = 0
    examples = []
    for i in range(0, len(pick), 250):
        part = pick[i:i + 250]
        specs = ";".join(f"{{{e.center()[0]},{e.center()[1]},'{e.name}'}}" for e in part)
        got = lua(c, f"""local s=game.surfaces[1] local bad={{}} for _,q in pairs({{{specs.replace(';', ',')}}}) do
local f=s.find_entities_filtered{{position={{q[1],q[2]}},name=q[3],limit=1}}[1]
if not f then local o=s.find_entities_filtered{{position={{q[1],q[2]}},limit=3}} local nm={{}} for _,x in pairs(o) do nm[#nm+1]=x.name end
bad[#bad+1]=q[3]..'@'..q[1]..','..q[2]..'='..table.concat(nm,'/') end end rcon.print(#bad..' '..table.concat(bad,' ',1,math.min(#bad,4)))""")
        n, _, ex = got.partition(" ")
        mism += int(n)
        if ex:
            examples.append(ex)
    print("record_vs_game checked", len(pick), "mismatch", mism, examples[:3])
    print(lua(c, """local s=game.surfaces[1] local o={}
local un,ug=0,0 for _,u in pairs(s.find_entities_filtered{type='underground-belt',force='player'}) do ug=ug+1 if not u.underground_belt_neighbour then un=un+1 end end
o[#o+1]='undergrounds='..ug..' unpaired='..un
local byname={} for _,u in pairs(s.find_entities_filtered{type='underground-belt',force='player'}) do byname[u.name]=(byname[u.name] or 0)+1 end
for k,v in pairs(byname) do o[#o+1]=k..'='..v end
local g,wired,ok=0,0,0 for _,e in pairs(s.find_entities_filtered{type='inserter',force='player'}) do local cb=e.get_control_behavior()
if cb and cb.circuit_enable_disable then g=g+1 local w=e.get_wire_connector(defines.wire_connector_id.circuit_red,false)
if w and w.connection_count>0 then wired=wired+1 local t=w.connections[1].target.owner local bc=t.get_control_behavior()
if bc and bc.read_contents and bc.read_contents_mode==defines.control_behavior.transport_belt.content_read_mode.hold then ok=ok+1 end end
o[#o+1]='  gate '..e.name..'@'..e.position.x..','..e.position.y..' cond='..cb.circuit_condition.comparator..cb.circuit_condition.constant end end
o[#o+1]='gated='..g..' wired='..wired..' belt_hold='..ok
local norec=0 for _,a in pairs(s.find_entities_filtered{type='assembling-machine',force='player'}) do if not a.get_recipe() then norec=norec+1 end end
o[#o+1]='assemblers_without_recipe='..norec
local seen,dup={},0 for _,e in pairs(s.find_entities_filtered{type={'assembling-machine','furnace','inserter','transport-belt','underground-belt','splitter'},force='player'}) do
local k=math.floor(e.position.x*2)..','..math.floor(e.position.y*2) if seen[k] then dup=dup+1 end seen[k]=true end
o[#o+1]='stacked_same_tile='..dup
local cnt={} for _,e in pairs(s.find_entities_filtered{type={'assembling-machine','furnace','inserter'},force='player'}) do cnt[e.name]=(cnt[e.name] or 0)+1 end
for k,v in pairs(cnt) do o[#o+1]=k..'='..v end
local fu,fn=0,0 for _,f in pairs(s.find_entities_filtered{type='furnace',force='player'}) do fn=fn+1 local fi=f.get_fuel_inventory() if fi and not fi.is_empty() or f.burner.currently_burning then fu=fu+1 end end
o[#o+1]='furnaces='..fn..' fueled='..fu
rcon.print(table.concat(o,'\\n'))"""))
    if HUMAN_FILE.exists():
        h = json.loads(HUMAN_FILE.read_text(encoding="utf-8"))
        print("human", h, lua(c, f"""local a=game.surfaces[1].find_entities_filtered{{position={{{h['x']},{h['y']}}},type='assembling-machine',limit=1}}[1]
rcon.print(a.name..' recipe='..tostring(a.get_recipe() and a.get_recipe().name))"""))


def small(c) -> None:
    """测试区：AI 先用 instant 建一小段（1 型组装机、机械臂、黄带、地下带一对），再分别用 ghost（机器人换）和角色模式换。"""
    lua(c, """local s=game.surfaces[1] s.request_to_generate_chunks({4010,4010},3) s.force_generate_chunk_requests()
for _,e in pairs(s.find_entities_filtered{area={{3980,3980},{4060,4060}}}) do if e.type~='character' then e.destroy() end end
local t={} for x=3980,4060 do for y=3980,4060 do t[#t+1]={name='grass-1',position={x,y}} end end s.set_tiles(t)
rcon.print('ok')""")

    def specs(y0: int) -> list[dict]:
        out = [{"n": "assembling-machine-1", "x": 4001.5, "y": y0 + 1.5, "r": "iron-gear-wheel"},
               {"n": "inserter", "x": 4004.5, "y": y0 + 0.5, "d": 4}]
        out += [{"n": "transport-belt", "x": 4006.5 + i, "y": y0 + 0.5, "d": 4} for i in range(3)]
        out += [{"n": "underground-belt", "x": 4009.5, "y": y0 + 0.5, "d": 4, "u": "input"},
                {"n": "underground-belt", "x": 4012.5, "y": y0 + 0.5, "d": 4, "u": "output"}]
        return out

    def up(sp: list[dict]) -> list[dict]:
        m = {"assembling-machine-1": "assembling-machine-2", "inserter": "fast-inserter", "transport-belt": "fast-transport-belt",
             "underground-belt": "fast-underground-belt"}
        return [{**e, "n": m[e["n"]], "up": e["n"]} for e in sp]

    def job(args: dict) -> dict:
        sub = c.bridge.call("build", {"surface": c.s.surface, **args}) or {}
        st = c._wait_job(int(sub["job"]), 20) if sub.get("accepted") else {}
        return {"accepted": sub.get("accepted"), "pre": sub.get("preflight"), "state": st.get("state"),
                "placed": st.get("placed"), "conflicts": st.get("conflicts")}

    # ghost：机器人去换
    print("build g", job({"entities": specs(4000), "mode": "instant", "label": "up-g"}))
    print("mark g", job({"entities": up(specs(4000)), "mode": "ghost", "label": "up-g2", "atomic": False}))
    print(lua(c, """local s=game.surfaces[1] local n=0 for _,e in pairs(s.find_entities_filtered{area={{3995,3995},{4020,4005}}}) do if e.to_be_upgraded() then n=n+1 end end
local f=game.forces.player f.technologies['construction-robotics'].researched=true
local r=s.create_entity{name='roboport',position={4004,4020},force=f} r.insert{name='construction-robot',count=10}
local inf=s.create_entity{name='electric-energy-interface',position={4010,4020},force=f}
s.create_entity{name='medium-electric-pole',position={4007.5,4020.5},force=f}
local ch=s.create_entity{name='storage-chest',position={4001.5,4020.5},force=f}
ch.insert{name='assembling-machine-2',count=2} ch.insert{name='fast-inserter',count=2} ch.insert{name='fast-transport-belt',count=5} ch.insert{name='fast-underground-belt',count=4}
rcon.print('marked='..n)"""))
    lua(c, "game.speed=8 rcon.print(1)")
    time.sleep(8)
    print(lua(c, """local s=game.surfaces[1] local o={} for _,e in pairs(s.find_entities_filtered{area={{3995,3999},{4020,4004}},force='player'}) do
o[#o+1]=e.name..(e.to_be_upgraded() and '*' or '') end table.sort(o) rcon.print(table.concat(o,' '))"""))
    print("claim g", c.bridge.call("ai_owned", {"area": [[3999, 3999], [4014, 4003]], "surface": c.s.surface}))
    print(lua(c, """local s=game.surfaces[1]
local i=s.find_entities_filtered{area={{4004,4000},{4005,4001}},type='inserter'}[1] local u=s.find_entities_filtered{area={{4009,4000},{4010,4001}},type='underground-belt'}[1]
rcon.print('gins='..tostring(i and i.name)..' ug_pair='..tostring(u and u.underground_belt_neighbour and u.underground_belt_neighbour.name))"""))
    # 角色模式
    c.bridge.call("set_config", {"allow_cheats": True})
    c.bridge.call("spawn_ai_engineer", {"id": "up", "position": {"x": 4005, "y": 4036}})
    print("build c", job({"entities": specs(4030), "mode": "instant", "label": "up-c"}))
    c.bridge.call("control_agent", {"id": "up", "action": "give", "params": {"items": {
        "assembling-machine-2": 1, "fast-inserter": 1, "fast-transport-belt": 3, "fast-underground-belt": 2}}})
    print("char c", job({"entities": up(specs(4030)), "mode": "character", "agent": "up", "label": "up-c2", "atomic": False}))
    time.sleep(6)
    print(lua(c, """local s=game.surfaces[1] local o={} for _,e in pairs(s.find_entities_filtered{area={{3995,4029},{4020,4034}},force='player'}) do if e.type~='character' then o[#o+1]=e.name end end table.sort(o)
local u=s.find_entities_filtered{area={{4009,4030},{4010,4031}},type='underground-belt'}[1]
rcon.print(table.concat(o,' ')..' ug_pair='..tostring(u and u.underground_belt_neighbour and u.underground_belt_neighbour.name))"""))
    print("agent inv", (c.bridge.call("agent_status", {"id": "up"}) or {}).get("inv"))
    print("claim c", c.bridge.call("ai_owned", {"area": [[3999, 4029], [4014, 4033]], "surface": c.s.surface}))
    c.bridge.call("control_agent", {"id": "up", "action": "dismiss"})
    c.bridge.call("set_config", {"allow_cheats": False})
    lua(c, "game.speed=1 rcon.print(1)")


def _collect_result_jobs(c, plan_id: str | None, result: dict) -> list[int]:
    """收集某一步提交的全部 Mod job ID（engine.py 会过滤掉 results 里的 jobs，需从 plan.step.jobs 读取完整分片列表）。"""
    plan = c.plans.get(plan_id) if plan_id else None
    step_id = result.get("step")
    if plan is not None and step_id:
        try:
            st = plan.step(str(step_id))
            if st.jobs:
                return [int(jid) for jid in st.jobs]
        except Exception:  # noqa: BLE001
            pass
    if result.get("jobs"):
        return [int(jid) for jid in result["jobs"]]
    if result.get("job") is not None:
        return [int(result["job"])]
    return []


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print((__doc__ or "").strip())
        return
    if len(sys.argv) < 2 or sys.argv[1] not in ("flow", "human", "research", "plan", "run", "check", "small"):
        raise SystemExit((__doc__ or "").strip())
    cmd = sys.argv[1]
    c = make_runtime(load_settings())
    c.bridge.call("ping")
    if cmd == "flow":
        flow(c, float(sys.argv[2]), float(sys.argv[3]) if len(sys.argv) > 3 else 2.0)
    elif cmd == "human":
        human(c)
    elif cmd == "research":
        research(c, sys.argv[2:])
    elif cmd == "plan":
        print(json.dumps(c.plan_upgrade(), ensure_ascii=False)[:3000])
    elif cmd == "run":
        out = c.upgrade_factory(build_mode=sys.argv[2] if len(sys.argv) > 2 else "instant")
        print(json.dumps(out, ensure_ascii=False)[:4000])
        run = out.get("run") or {}
        pid = run.get("plan") or (out.get("plan") or {}).get("id")
        for j in run.get("results", []):
            for jid in _collect_result_jobs(c, pid, j):
                print("job", jid, json.dumps(c._wait_job(jid, 120), ensure_ascii=False)[:800])
    elif cmd == "check":
        check(c)
    elif cmd == "small":
        small(c)


if __name__ == "__main__":
    main()
