"""实机补充测试（只对测试存档运行）。

    python tools/smoke_extra.py brownfield      # 用脚本造“人类建筑”，测存量体检与零拆除保护
    python tools/smoke_extra.py persist_setup   # 生成工程师、留下进行中的任务，然后 /server-save
    python tools/smoke_extra.py persist_verify  # 重启到刚才的存档后，检查任务、标签、rid 缓存是否恢复

persist_setup 把需要核对的信息写到 tools/.persist.json，persist_verify 读取它。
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
from server.core.rcon_client import FactorioBridge  # noqa: E402

STATE = Path(__file__).with_name(".persist.json")
X, Y = -40, 24  # 人类建筑区左上角
fails: list[str] = []


def ok(cond: bool, name: str, detail: Any) -> None:
    s = json.dumps(detail, ensure_ascii=False) if not isinstance(detail, str) else detail
    print(f"[{'通过' if cond else '失败'}] {name}: {s[:400]}")
    if not cond:
        fails.append(name)


def lua(b: FactorioBridge, code: str) -> str:
    return b.raw("/silent-command " + " ".join(line.strip() for line in code.strip().splitlines())).strip()


def brownfield(b: FactorioBridge) -> None:
    # 1. 清掉区域里的树和石头，再用关卡脚本（不是 Mod）造一批未登记的建筑 = 人类建筑
    out = lua(b, f"""
        local s = game.surfaces.nauvis local f = game.forces.player
        for _, e in pairs(s.find_entities_filtered{{area={{{{{X - 2},{Y - 2}}},{{{X + 24},{Y + 12}}}}}, type={{"tree","simple-entity"}}}}) do e.destroy() end
        local a = s.create_entity{{name="assembling-machine-1", position={{{X + 1.5},{Y + 1.5}}}, force=f, recipe="iron-gear-wheel"}}
        local fu = s.create_entity{{name="stone-furnace", position={{{X + 6},{Y + 1}}}, force=f}}
        local ch = s.create_entity{{name="wooden-chest", position={{{X + 9.5},{Y + 0.5}}}, force=f}}
        ch.insert{{name="iron-plate", count=50}}
        local n = 0
        for i = 0, 5 do
          local bt = s.create_entity{{name="transport-belt", position={{{X} + 0.5 + i, {Y + 5.5}}}, direction=defines.direction.east, force=f}}
          if pcall(function() bt.get_transport_line(1).insert_at_back({{name="iron-plate", count=1}}) end) then n = n + 1 end
        end
        s.create_entity{{name="small-electric-pole", position={{{X + 4.5},{Y + 3.5}}}, force=f}}
        f.chart(s, {{{{{X - 64},{Y - 64}}},{{{X + 96},{Y + 96}}}}})
        rcon.print((a and 1 or 0) + (fu and 1 or 0) + (ch and 1 or 0) .. " " .. n)
    """)
    ok(out.startswith("3 "), "造人类建筑（组装机/熔炉/箱子+皮带上的铁板）", out)
    time.sleep(2)  # 区块标记为已探索后才能加地图标签
    tags = lua(b, f"""
        local s = game.surfaces.nauvis local f = game.forces.player
        local t1 = f.add_chart_tag(s, {{position={{{X + 6},{Y + 6}}}, text="[TAP:iron-plate]"}})
        local t2 = f.add_chart_tag(s, {{position={{{X + 30},{Y}}}, text="[AI_ZONE]"}})
        local t3 = f.add_chart_tag(s, {{position={{{X + 60},{Y + 20}}}, text="[AI_ZONE]"}})
        local t4 = f.add_chart_tag(s, {{position={{{X + 70},{Y - 10}}}, text="[NO_AI:8x8]"}})
        rcon.print(tostring(t1 ~= nil) .. tostring(t2 ~= nil) .. tostring(t3 ~= nil) .. tostring(t4 ~= nil))
    """)
    ok(tags == "truetruetruetrue", "加地图标签", tags)

    audit = b.call("audit_existing_factory", {"area": [[X - 30, Y - 30], [X + 40, Y + 40]]})
    ok(audit.get("machines", 0) >= 2, "audit_existing_factory 识别人类机器", audit)

    sp = b.call("find_supply_points", {"item": "iron-plate", "center": [X + 5, Y + 3], "radius": 40})
    ok(sp.get("total", 0) >= 2, "find_supply_points 找到箱子/皮带/标签取料口", sp)

    mt = b.call("read_map_tags")
    ok(bool(mt.get("taps")) and bool(mt.get("zones")) and bool(mt.get("no_ai")), "read_map_tags 解析 TAP / AI_ZONE / NO_AI", mt)

    bs = b.call("belt_saturation", {"lanes": [{"id": "test", "positions": [[X + 0.5 + i, Y + 5.5] for i in range(6)]}]})
    ok(bool(bs) and bs[0]["sampled"] == 6 and 0 < bs[0]["saturation"] < 1, "belt_saturation", bs)

    grid = b.call("scan_area", {"area": [[X - 1, Y - 1], [X + 12, Y + 8]]})
    rows = grid.get("rows", [])
    ok(any("H" in r for r in rows), "scan_area 把人类建筑标成 H", "\n" + "\n".join(rows))

    # 2. 零拆除：默认 2 格保护边距，紧贴组装机放箱子必须被拒
    near = [{"n": "wooden-chest", "x": X + 3.5, "y": Y + 1.5}]
    d = b.call("build", {"entities": near, "mode": "instant", "label": "too-close"})
    ok(d.get("accepted") is False and d["preflight"]["conflict"] == 1, "距人类建筑 1 格放置被拒（human_too_close）", d)

    before = lua(b, f'rcon.print(#game.surfaces.nauvis.find_entities_filtered{{area={{{{{X - 1},{Y - 1}}},{{{X + 12},{Y + 8}}}}}, force="player"}})')
    rm = b.call("deconstruct_ai", {"area": [[X - 1, Y - 1], [X + 12, Y + 8]], "mode": "instant"})
    after = lua(b, f'rcon.print(#game.surfaces.nauvis.find_entities_filtered{{area={{{{{X - 1},{Y - 1}}},{{{X + 12},{Y + 8}}}}}, force="player"}})')
    ok(rm.get("removed") == 0 and rm.get("protected_human", 0) > 0 and before == after, "deconstruct_ai 不拆人类建筑",
       {"rm": rm, "before": before, "after": after})


def persist_setup(b: FactorioBridge) -> None:
    b.call("set_config", {"allow_cheats": True})
    sp = b.call("spawn_ai_engineer", {"id": "persist", "x": 0, "y": 0, "name": "存档测试工程师"})
    b.call("control_agent", {"id": "persist", "action": "give", "params": {"items": {"wooden-chest": 10}}})
    p = sp["pos"]
    far = {"x": p["x"] + 70, "y": p["y"] - 50}
    # 远处放 3 个箱子：工程师得先走过去，保存时任务一定在进行中
    ents = [{"n": "wooden-chest", "x": far["x"] + i + 0.5, "y": far["y"] + 0.5, "m": 0} for i in range(3)]
    d = b.call("build", {"entities": ents, "mode": "character", "agent": "persist", "label": "persist-job", "margin": 0, "atomic": False})
    ok(bool(d.get("accepted")), "提交 character 任务", d)
    time.sleep(1.5)
    st = b.call("agent_status", {"id": "persist"})
    ok(st.get("task") == "build", "保存前工程师正在执行 build", st)
    # 最后一条带固定 rid 的请求，重启后用同一 rid 重发应命中缓存
    fixed = json.dumps({"rid": "persist-fixed-1", "cmd": "job_status", "args": {"id": d.get("job")}}, ensure_ascii=False)
    cached = b._send_once(fixed)
    saved = lua(b, "rcon.print(game.tick)")
    b.raw("/server-save")
    STATE.write_text(json.dumps({"job": d.get("job"), "status": st, "fixed": fixed, "cached": cached, "tick": int(saved)}, ensure_ascii=False))
    print(f"已请求 /server-save（tick {saved}），等日志出现 Saving finished 后再杀进程重启")


def persist_verify(b: FactorioBridge) -> None:
    s = json.loads(STATE.read_text())
    again = b._send_once(s["fixed"])
    ok(again == s["cached"], "rid 缓存跨存档仍命中", {"before": s["cached"][:120], "after": again[:120]})
    tick = int(lua(b, "rcon.print(game.tick)"))
    # 开服等待与检查本身要十几秒，读档后 tick 会比保存时多几百到一千多
    ok(s["tick"] <= tick < s["tick"] + 3600, "加载的是刚保存的存档", {"saved": s["tick"], "now": tick})
    st = b.call("agent_status", {"id": "persist"})
    ok(st.get("name") == "存档测试工程师" and ("task" in st or st.get("queue", 0) >= 0), "工程师与任务队列恢复", st)
    tags = lua(b, 'rcon.print(#rendering.get_all_objects("factorio_ai_bridge"))')
    ok(int(tags) >= 1, "名字标签恢复", tags)
    js = None
    end = time.time() + 90
    while time.time() < end:
        js = b.call("job_status", {"id": s["job"]})
        if js["state"] != "running":
            break
        time.sleep(1)
    ok(js is not None and js["state"] == "done" and js["counts"].get("done") == 3, "读档后任务继续并完成", js)
    st2 = b.call("agent_status", {"id": "persist"})
    print("工程师最终状态:", json.dumps(st2, ensure_ascii=False))
    ev = b.call("poll_events", {"max": 50})
    evs = ev.get("events") or []
    print("事件:", sorted({e["type"] for e in evs}) if isinstance(evs, list) else evs)


def main() -> int:
    phase = sys.argv[1] if len(sys.argv) > 1 else ""
    if phase in ("-h", "--help"):
        print((__doc__ or "").strip())
        return 0
    fn = {"brownfield": brownfield, "persist_setup": persist_setup, "persist_verify": persist_verify}.get(phase)
    if fn is None:
        print(__doc__)
        return 2
    b = FactorioBridge(load_settings().rcon)
    b.connect()
    b.ping()  # 每次开服后第一条 Lua 命令会被游戏吞掉（成就确认），先用带重发的 ping 消耗掉
    fn(b)
    b.close()
    print(f"\n{phase}: 失败 {len(fails)} 项 {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
