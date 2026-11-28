"""阶段三实机验证：科技读取、自动规划、选址、冲突避让、电站、执行计划。

用法（测试服，RCON 已开）：
  set FAI_RCON_PORT=27115 & set FAI_RCON_PASSWORD_FILE=..\\rcon.pw & set FAI_STATE_FILE=..\\e2e\\base_state.json
  python tools/verify_stage3.py tech|plan|...
每个子命令打印一段紧凑 JSON，方便人工核对。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from server.core.config import load_settings  # noqa: E402
from server.execution.runtime import FactoryRuntime, make_runtime  # noqa: E402
from server.world import WorldTransaction  # noqa: E402


def show(title: str, obj: Any) -> None:
    print(f"== {title}")
    print(json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)[:6000])


def lua(c: FactoryRuntime, code: str) -> Any:
    return c.bridge.raw(f"/silent-command {code}")


def cmd_tech(c: FactoryRuntime) -> None:
    c.bridge.call("ping")
    info = c.refresh_game_data()
    show("refresh", info)
    done = sorted(n for n, t in c.tech.techs.items() if t.researched)
    show("researched", done)
    show("tiers", {k: c.tech.best(k, c.data) for k in ("assembler", "furnace", "belt", "inserter", "pole")})
    for name in ("automation", "automation-2", "logistics", "fast-inserter", "steam-power", "electronics"):
        t = c.tech.techs.get(name)
        show(name, t.model_dump() if t else None)
    show("upgrades", c.tech.upgrade_suggestions(c.data))


def main() -> None:
    what = sys.argv[1] if len(sys.argv) > 1 else "tech"
    if what in ("-h", "--help"):
        cmds = sorted(k[4:] for k in globals() if k.startswith("cmd_"))
        print(__doc__.strip())
        print("可用子命令:", ", ".join(cmds))
        return
    fn = globals().get(f"cmd_{what}")
    if fn is None:
        cmds = sorted(k[4:] for k in globals() if k.startswith("cmd_"))
        raise SystemExit(f"未知子命令: {what}（可用: {', '.join(cmds)}）")
    c = make_runtime(load_settings())
    fn(c)



ROUND1 = ["electronics", "steam-power", "automation-science-pack", "automation", "logistics"]
ROUND2 = ROUND1 + ["logistic-science-pack", "steel-processing", "automation-2", "fast-inserter"]
MINING = ROUND1 + ["electric-mining-drill"]


def cmd_research(c: FactoryRuntime) -> None:
    """测试服专用：直接把一组科技标成已研究（round1 / round2 / none）。"""
    c.bridge.call("ping")
    which = sys.argv[2]
    names = {"round1": ROUND1, "round2": ROUND2, "mining": MINING, "none": []}[which]
    code = ("local f=game.forces.player; for _,t in pairs(f.technologies) do t.researched=false end; "
            + "".join(f"f.technologies['{n}'].researched=true; " for n in names)
            + "rcon.print('ok')")
    print(lua(c, code))
    info = c.refresh_game_data()
    show("refresh", info)
    show("tiers", {k: c.tech.best(k, c.data) for k in ("assembler", "furnace", "belt", "inserter")})
    show("upgrades", c.upgrade_research(apply=False))


def cmd_plan(c: FactoryRuntime) -> None:
    """plan 物品 产率 [book]：book 时不实测车道余量、只按账面"""
    c.bridge.call("ping")
    product, rate = sys.argv[2], float(sys.argv[3])
    show("plan", c.plan_production(product, rate, reuse=True, measure="book" not in sys.argv[4:]))


def cmd_rplan(c: FactoryRuntime) -> None:
    """研究中心链规划：rplan 科技名 [研究中心台数]"""
    c.bridge.call("ping")
    show("rplan", c.plan_research(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 6))


def cmd_lanes(c: FactoryRuntime) -> None:
    """总线公用车道的账面余量和实测余量：lanes [采样次数] [间隔秒]"""
    c.bridge.call("ping")
    a = sys.argv[2:]
    show("lanes", c.lane_spare(int(a[0]) if a else None, float(a[1]) if len(a) > 1 else None))


def cmd_bus(c: FactoryRuntime) -> None:
    c.bridge.call("ping")
    t0 = time.monotonic()
    show("bus", c.init_main_bus())
    show("seconds", round(time.monotonic() - t0, 1))


def cmd_exec(c: FactoryRuntime) -> None:
    c.bridge.call("ping")
    t0 = time.monotonic()
    show("exec", c.execute_plan(sys.argv[2], build_mode=sys.argv[3] if len(sys.argv) > 3 else None))
    show("seconds", round(time.monotonic() - t0, 1))
    show("plan", c.plans[sys.argv[2]].brief()["steps"])


def cmd_meters(c: FactoryRuntime) -> None:
    """给已建的最终产物产线补装出口限速器：meters [产线编号|all] [dry]"""
    c.bridge.call("ping")
    mid = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] != "all" else None
    show("meters", c.add_meters(mid, build_mode="instant", apply=not (len(sys.argv) > 3 and sys.argv[3] == "dry")))


def cmd_pplan(c: FactoryRuntime) -> None:
    """太空平台地面部分规划：pplan [布局] [horizon_s] [robots] [book]（book：不实测车道余量）"""
    c.bridge.call("ping")
    a = [x for x in sys.argv[2:] if x != "book"]
    show("pplan", c.plan_platform(a[0] if a else "basic", float(a[1]) if len(a) > 1 else 3600.0,
                                  int(a[2]) if len(a) > 2 else 10, measure="book" not in sys.argv[2:]))


def cmd_plaunch(c: FactoryRuntime) -> None:
    """发射/推进太空平台：plaunch [平台名] [布局]"""
    c.bridge.call("ping")
    show("plaunch", c.launch_platform(sys.argv[2] if len(sys.argv) > 2 else "AI 平台 1",
                                      sys.argv[3] if len(sys.argv) > 3 else "basic", build_mode="instant"))


def cmd_quotas(c: FactoryRuntime) -> None:
    """定额放行的产线：quotas [产线编号 加几件]"""
    c.bridge.call("ping")
    if len(sys.argv) > 3:
        show("quota_add", c.quota_add(sys.argv[2], int(sys.argv[3])))
    show("quotas", c.quotas())


def cmd_pnet(c: FactoryRuntime) -> None:
    """只做补给站物流网连发射井：pnet [dry]"""
    c.bridge.call("ping")
    show("pnet", c.connect_depot("instant", apply=not (len(sys.argv) > 2 and sys.argv[2] == "dry")))


def cmd_pstat(c: FactoryRuntime) -> None:
    """平台状态：pstat [平台名]"""
    c.bridge.call("ping")
    show("pstat", c.platform_status(sys.argv[2] if len(sys.argv) > 2 else "AI 平台 1"))


def cmd_wall(c: FactoryRuntime) -> None:
    """在下一个槽位里放一段“玩家的”石墙，验证冲突避让。"""
    c.bridge.call("ping")
    bm = c._need_bus()
    x = bm.next_slot_x(width=1)
    y = bm.state.geom.slot_y
    code = (f"local s=game.surfaces[1]; local n=0; for dx=0,2 do for dy=2,4 do "
            f"local e=s.create_entity{{name='stone-wall',position={{{x}+dx+0.5,{y}+dy+0.5}},force='player'}}; if e then n=n+1 end end end; "
            "rcon.print(n)")
    show("wall", {"x": x, "y": y, "placed": lua(c, code)})


def cmd_check(c: FactoryRuntime) -> None:
    """核对：AI 建的实体数、包围盒重叠、所有电线杆是否在同一电网、每台机器是否接上电。"""
    c.bridge.call("ping")
    bm = c._need_bus()
    xs = [m.x for m in bm.state.modules] + [bm.state.x0]
    code = (
        "local s=game.surfaces[1]; local ids={}; local np=0; local unpowered=0; local ents=0; local ov=0; "
        f"local area={{{{{min(xs) - 80},{bm.state.B - 80}}},{{{max([m.x + m.width for m in bm.state.modules] + [bm.state.x0]) + 80},{bm.state.B + 120}}}}}; "
        "for _,e in pairs(s.find_entities_filtered{area=area,force='player'}) do ents=ents+1; "

        " if (e.type=='assembling-machine' or e.type=='inserter' or e.type=='lab') and e.prototype.electric_energy_source_prototype and not e.is_connected_to_electric_network() then unpowered=unpowered+1 end; "
        " local o=s.find_entities_filtered{area=e.bounding_box,force='player'}; for _,x in pairs(o) do if x~=e and x.type~='entity-ghost' then "
        "   local a,b=e.bounding_box,x.bounding_box; if a.left_top.x<b.right_bottom.x-0.05 and b.left_top.x<a.right_bottom.x-0.05 and a.left_top.y<b.right_bottom.y-0.05 and b.left_top.y<a.right_bottom.y-0.05 then ov=ov+1 end end end "
        "end; for _,e in pairs(s.find_entities_filtered{type='electric-pole',force='player'}) do np=np+1; ids[e.electric_network_id or -1]=(ids[e.electric_network_id or -1] or 0)+1 end; "
        "local nets=0; for _ in pairs(ids) do nets=nets+1 end; "
        "rcon.print(helpers.table_to_json{entities=ents,poles=np,networks=nets,unpowered=unpowered,overlap_pairs=ov/2})"
    )
    show("check", json.loads(lua(c, code)))
    show("modules", [[m.id, m.x, m.width, m.external] for m in bm.state.modules])
    show("reserved", bm.state.reserved)


def cmd_terrain(c: FactoryRuntime) -> None:
    """原点附近 512×512 地形字符统计，和每 64 格一块的缩略图（. 空地 T 树石 R 矿 ~ 水 X 其他 H 玩家 A AI）。"""
    c.bridge.call("ping")
    g = c.scan_grid(-256, -256, 256, 256)
    cnt: dict[str, int] = {}
    for row in g.rows:
        for ch in row:
            cnt[ch] = cnt.get(ch, 0) + 1
    show("counts", cnt)
    for j in range(0, 512, 16):
        line = ""
        for i in range(0, 512, 8):
            cell = [g.rows[y][x] for y in range(j, j + 16) for x in range(i, i + 8)]
            top = max(set(cell), key=cell.count)
            line += top if cell.count(".") < len(cell) * 0.9 else "."
        print(line)


def cmd_save(c: FactoryRuntime) -> None:
    """存一份到写数据目录的 saves 下，名字取第二个参数。"""
    name = sys.argv[2] if len(sys.argv) > 2 else "stage3"
    c.bridge.call("ping")
    show("save", lua(c, f'game.server_save("{name}")'))


def cmd_power(c: FactoryRuntime) -> None:
    c.bridge.call("ping")
    show("power", c.bridge.call("power", {"refresh": True}))


def cmd_ores(c: FactoryRuntime) -> None:
    c.bridge.call("ping")
    cx, cy = (c.bm.state.x0, c.bm.state.B) if c.bm else (0, 0)
    r = c.bridge.call("scan_resources", {"center": {"x": cx, "y": cy}, "radius": 512, "limit": 30})
    show("ores", [(k["resource"], k["center"], round(k["dist"]), k["tiles"], k["box"]) for k in r["clusters"]])


def cmd_speed(c: FactoryRuntime) -> None:
    c.bridge.call("ping")
    show("speed", lua(c, f"game.speed={float(sys.argv[2])}; rcon.print(game.speed)"))


FLOW_ITEMS = ["coal", "iron-ore", "copper-ore", "iron-plate", "copper-plate", "iron-gear-wheel", "automation-science-pack"]


def cmd_flow(c: FactoryRuntime) -> None:
    """跑一段之后核对：产量统计、锅炉燃料、电力满足率、采矿机是否在转、混合口两条车道各是什么。"""
    c.bridge.call("ping")
    items = "{" + ",".join(f"'{i}'" for i in FLOW_ITEMS) + "}"
    code = (
        "local s=game.surfaces[1]; local st=game.forces.player.get_item_production_statistics(s); local out={tick=game.tick, made={}}; "
        f"for _,n in pairs({items}) do local ok,v=pcall(function() return st.get_input_count(n) end); out.made[n]=ok and v or -1 end; "
        "local bo={}; for _,b in pairs(s.find_entities_filtered{type='boiler'}) do local inv=b.get_fuel_inventory(); "
        " bo[#bo+1]={st=b.status, fuel=inv and inv.get_item_count() or -1} end; out.boilers=bo; "
        "local dr={}; for _,d in pairs(s.find_entities_filtered{type='mining-drill'}) do dr[d.status]=(dr[d.status] or 0)+1 end; out.drills=dr; "
        "rcon.print(helpers.table_to_json(out))"
    )
    show("flow", json.loads(lua(c, code)))
    show("power", c.bridge.call("power", {"refresh": True}))
    # 混合口：口外那节直带两条车道的内容
    lanes = []
    for rec in c.supplier.recs.values():
        for e in rec.entities:
            if e.role != "merge":
                continue
            x, y = e.x + 0.5, e.y + 0.5
            code = (f"local b=game.surfaces[1].find_entity('{e.name}',{{{x},{y}}}); if not b then rcon.print('null') return end; "
                    "local o={}; for li=1,2 do o[li]=b.get_transport_line(li).get_contents() end; rcon.print(helpers.table_to_json(o))")
            lanes.append({"rec": rec.id, "at": [e.x, e.y], "lanes": json.loads(lua(c, code))})
    show("merge_lanes", lanes)
    # 分接机械臂状态、每座熔炉的燃料
    taps = []
    for rec in c.supplier.recs.values():
        for e in rec.entities:
            if e.role != "tap":
                continue
            code = (f"local i=game.surfaces[1].find_entity('{e.name}',{{{e.x + 0.5},{e.y + 0.5}}}); "
                    "local n={} for k,v in pairs(defines.entity_status) do n[v]=k end; "
                    "rcon.print(i and n[i.status] or 'missing')")
            taps.append([rec.id, [e.x, e.y], lua(c, code).strip()])
    show("taps", taps)
    code = ("local o={} for _,f in pairs(game.surfaces[1].find_entities_filtered{type='furnace'}) do local inv=f.get_fuel_inventory(); "
            "o[#o+1]={math.floor(f.position.x), math.floor(f.position.y), inv and inv.get_item_count() or -1} end; "
            "rcon.print(helpers.table_to_json(o))")
    show("furnace_fuel", json.loads(lua(c, code)))
    show("supply", {k: {"items": r.items, "mines": r.mines, "n": len(r.entities),
                        "feeds": {i: [round(f.cap, 3), round(f.load, 3)] for i, f in r.feeds.items()}}
                    for k, r in c.supplier.recs.items()})


def cmd_peace(c: FactoryRuntime) -> None:
    """测试服专用：和平模式并清掉所有虫子，避免长时间跑流量时被污染引来的虫群拆掉产线。"""
    c.bridge.call("ping")
    show("peace", lua(c, "local s=game.surfaces[1]; s.peaceful_mode=true; game.map_settings.enemy_expansion.enabled=false; "
                         "local n=0; for _,e in pairs(s.find_entities_filtered{force='enemy'}) do e.destroy(); n=n+1 end; rcon.print(n)"))


def cmd_powerdry(c: FactoryRuntime) -> None:
    """只规划不施工：看电网余量够不够、计划前面有没有加电站；规划完删掉这份计划。"""
    budget = c._power_budget()
    from server.geometry.upgrade_math import POWER_HEADROOM, power_capacity_w
    cap = power_capacity_w(budget, c.data)
    show("budget", {"cap_mw": round(cap / 1e6, 2), "use_mw": round(float(budget.get("use_w") or 0) / 1e6, 2),
                    "spare_mw": round((cap * POWER_HEADROOM - float(budget.get("use_w") or 0)) / 1e6, 2),
                    "boilers": budget.get("boilers")})
    brief = c.plan_production(sys.argv[2], float(sys.argv[3]))
    show("steps", [(s["kind"], s["title"]) for s in brief["steps"]][:6])
    show("warnings", [w for w in brief["warnings"] if "电" in w])
    c.plans.pop(brief["id"], None)
    c.store.commit(
        WorldTransaction(description="powerdry_cleanup", remove_plans=[brief["id"]]),
        surface=c.s.surface,
    )
    c._save()


def cmd_powerblock(c: FactoryRuntime) -> None:
    show("power_block", c.build_power_block(float(sys.argv[2]), build_mode=sys.argv[3] if len(sys.argv) > 3 else None))


def cmd_powerplan(c: FactoryRuntime) -> None:
    """测试服补电：现有电网超载时单独出一份“电站 + 煤矿送料”计划（和规划时补电站同一套步骤），按缺口配锅炉。"""
    from server.geometry.upgrade_math import POWER_HEADROOM, power_capacity_w
    from server.planning import Plan, PlanContext, Planner
    c.refresh_game_data()
    budget = c._power_budget()
    cap = power_capacity_w(budget, c.data)
    short_kw = (float(budget.get("use_w") or 0) - cap * POWER_HEADROOM) / 1000
    show("short_mw", round(short_kw / 1000, 2))
    if short_kw <= 0:
        return
    pl = Planner(PlanContext(data=c.data, tech=c.tech, bus=c._need_bus().state, power_ok=False, mine=True))
    pl._n = 1
    pl.steps = []
    pl._power(short_kw)
    n = len(c.plans) + 1
    while f"p{n}" in c.plans:
        n += 1
    plan = Plan(id=f"p{n}", product="power", rate=0.0, tiers=dict(pl.tiers), steps=pl.steps, warnings=pl.warnings)
    for s in plan.steps:
        for k, v in s.bom.items():
            plan.bom[k] = plan.bom.get(k, 0) + v
    c.plans[plan.id] = plan
    c._save()
    show("plan", plan.brief())


def cmd_mines(c: FactoryRuntime) -> None:
    """查 AI 建的矿场有没有挖空 / 快挖空；第二个参数 repair 时就近补矿（第三个参数是施工模式，默认 instant）。"""
    c.bridge.call("ping")
    c.refresh_game_data()
    repair = len(sys.argv) > 2 and sys.argv[2] == "repair"
    t0 = time.monotonic()
    show("mines", c.check_mines(repair=repair, build_mode=sys.argv[3] if len(sys.argv) > 3 else "instant"))
    show("seconds", round(time.monotonic() - t0, 1))


INF_ORE = 1_000_000_000     # 测试服“无限矿”：每格矿设成这么多（uint32 以内），实际挖不完


def cmd_infore(c: FactoryRuntime) -> None:
    """测试服专用：把地表上已生成区块里的固体矿（basic-solid，不含原油）每格储量设成 INF_ORE，
    免得测试图上的矿挖空打断长时间实测。之后新生成的区块还是正常储量。第二个参数 dry 只数不改。"""
    c.bridge.call("ping")
    dry = len(sys.argv) > 2 and sys.argv[2] == "dry"
    code = ("local s=game.surfaces['nauvis'] local n,low,tot=0,0,0 "
            "for _,e in pairs(s.find_entities_filtered{type='resource'}) do "
            "if e.prototype.resource_category=='basic-solid' then n=n+1 tot=tot+e.amount "
            "if e.amount<1000 then low=low+1 end "
            + ("" if dry else f"e.amount={INF_ORE} ")
            + "end end rcon.print(helpers.table_to_json({tiles=n,below_1000=low,total_before=tot}))")
    show("infore" + (" dry" if dry else ""), lua(c, code))


if __name__ == "__main__":
    main()
