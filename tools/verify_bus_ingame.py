"""实机验证：在测试服远处空地按 BusManager 生成“冶炼 -> 绿板 -> 红瓶 -> 绿瓶”四产线基地，喂料后测产量。

只用于独立的测试服（会开和平模式、清空选定区域、改游戏速度），不要对玩家的正式存档运行。

流程：
1. 生成区块、把区域铺成实验室地砖并清掉区域内所有非角色实体、消灭附近敌人、解锁用到的配方；
2. 用 Mod 的 build 命令（instant、atomic）一次建出全部实体；
3. 核对：实体数量、组装机配方、分流器优先级、每对地下带的游戏配对与离线预测一致；
4. 放电能接口 + 电线杆接到走廊主干；熔炉预先塞煤；
5. 外部输入口（铜板车道西端、冶炼阵列底部）上游各铺一段源传送带，循环往上面塞物品；
   绿板/红瓶/绿瓶车道末端循环清空，模拟下游消耗；
6. 预热后统计窗口内各配方的 products_finished，换算成每秒产量，与离线模型对比；同时统计机器状态。

用法（Windows 测试服）：
    $env:FAI_RCON_PORT="27115"; $env:FAI_RCON_PASSWORD_FILE="C:\\path\\to\\rcon.pw"
    .venv\\Scripts\\python.exe tools\\verify_bus_ingame.py [--origin 3000 3000] [--speed 4] [--warmup 100] [--window 120]
"""

from __future__ import annotations

import argparse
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
from server.geometry.bus_layout import BusManager  # noqa: E402
from server.geometry.templates.assembler_array import build_assembler_module  # noqa: E402
from server.geometry.templates.base import DIRV, UNDERGROUNDS, add, underground_pairs  # noqa: E402
from server.geometry.templates.direct_insertion import GreenCircuitSpec, build_green_circuit  # noqa: E402
from server.geometry.templates.smelting import SmeltingSpec, build_smelting, furnaces_for  # noqa: E402
from server.rules.gamedata import bundled  # noqa: E402

D = bundled()
SOURCE_LEN = 16


def build_base(ox: int, oy: int) -> BusManager:
    bm = BusManager.create(ox, oy, ["copper-plate"], supply={"copper-plate": 15.0}, data=D)
    bm.add_module(build_smelting(SmeltingSpec(product="iron-plate", furnaces=furnaces_for("iron-plate", 15)), D), "iron")
    bm.add_module(build_green_circuit(GreenCircuitSpec(circuit_machines=2), D), "gc")
    bm.add_module(build_assembler_module("automation-science-pack", 1.5, ["iron-plate", "copper-plate"],
                                         "assembling-machine-1", data=D)[0], "red")
    bm.add_module(build_assembler_module("logistic-science-pack", 1.5, ["iron-plate", "electronic-circuit"],
                                         "assembling-machine-2", data=D)[0], "green")
    return bm


def lua(b: FactorioBridge, code: str) -> Any:
    body = " ".join(line.strip() for line in code.strip().splitlines() if line.strip())
    out = b.raw("/silent-command " + body).strip()
    if not out:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        raise RuntimeError(f"Lua 输出不是 JSON：{out[:500]}") from None


def lua_list(tiles: list[tuple[int, int]]) -> str:
    return "{" + ",".join(f"{{{x},{y}}}" for x, y in tiles) + "}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--origin", type=int, nargs=2, default=[3000, 3000])
    ap.add_argument("--speed", type=float, default=4.0)
    ap.add_argument("--warmup", type=float, default=100.0, help="预热（游戏秒）")
    ap.add_argument("--window", type=float, default=120.0, help="统计窗口（游戏秒）")
    args = ap.parse_args()
    ox, oy = args.origin
    bm = build_base(ox, oy)
    full = bm.full_layout()
    rep = bm.validate()
    print("离线校验", "通过" if rep.ok else "失败", "实体", len(full.entities), flush=True)
    x0, y0, x1, y1 = full.bbox()
    m = SOURCE_LEN + 10
    area = (x0 - m, y0 - m, x1 + m, y1 + m)

    b = FactorioBridge(load_settings().rcon)
    b.connect()
    b.ping()

    # 1. 清场；测试存档可能没研究过这些配方，只解锁本次用到的（不动其他科技）
    recipes = ",".join(f'"{r}"' for r in sorted({e.recipe for e in full.entities if e.recipe}))
    prep = lua(b, f"""
local s = game.surfaces[1]
local a = {{{{{area[0]},{area[1]}}},{{{area[2]},{area[3]}}}}}
s.request_to_generate_chunks({{{(area[0] + area[2]) // 2},{(area[1] + area[3]) // 2}}}, {max(area[2] - area[0], area[3] - area[1]) // 64 + 2})
s.force_generate_chunk_requests()
s.peaceful_mode = true
for _, rn in pairs({{{recipes}}}) do game.forces.player.recipes[rn].enabled = true end
local killed = 0
for _, e in pairs(s.find_entities_filtered{{force = "enemy", position = {{{(area[0] + area[2]) // 2},{(area[1] + area[3]) // 2}}}, radius = 400}}) do e.destroy() killed = killed + 1 end
local removed = 0
for _, e in pairs(s.find_entities_filtered{{area = a}}) do if e.valid and e.type ~= "character" then e.destroy() removed = removed + 1 end end
local tiles = {{}}
for x = {area[0]}, {area[2] - 1} do for y = {area[1]}, {area[3] - 1} do tiles[#tiles + 1] = {{name = "lab-dark-1", position = {{x, y}}}} end end
s.set_tiles(tiles)
rcon.print(helpers.table_to_json({{removed = removed, enemies = killed, tiles = #tiles}}))
""")
    print("清场", prep, flush=True)

    # 2. 建造
    t0 = time.time()
    res = b.call("build", {"entities": full.specs(), "mode": "instant", "label": "bus4-verify", "margin": 0,
                           "atomic": True})
    print("提交", {k: res.get(k) for k in ("accepted", "job", "reason", "preflight")}, flush=True)
    if not res.get("accepted"):
        print("冲突样例", res.get("conflicts"))
        return 1
    while True:
        st = b.call("job_status", {"id": res["job"]})
        if st.get("state") != "running":
            break
        time.sleep(0.5)
    print("建造完成", st.get("state"), st.get("counts"), f"{time.time() - t0:.1f}s", flush=True)

    # 3. 核对
    names = sorted(set(e.name for e in full.entities))
    got = lua(b, f"""
local s = game.surfaces[1]
local a = {{{{{x0},{y0}}},{{{x1},{y1}}}}}
local cnt, ugs, spl, rec = {{}}, {{}}, {{}}, {{}}
for _, e in pairs(s.find_entities_filtered{{area = a, force = "player"}}) do
  cnt[e.name] = (cnt[e.name] or 0) + 1
  if e.type == "underground-belt" then
    local n = e.underground_belt_neighbour
    ugs[#ugs + 1] = {{e.position.x, e.position.y, e.belt_to_ground_type, n and n.position.x or false, n and n.position.y or false}}
  elseif e.type == "splitter" then
    spl[#spl + 1] = {{e.position.x, e.position.y, e.splitter_output_priority}}
  elseif e.type == "assembling-machine" then
    local r = e.get_recipe()
    rec[#rec + 1] = {{e.position.x, e.position.y, r and r.name or false}}
  end
end
rcon.print(helpers.table_to_json({{count = cnt, ugs = ugs, spl = spl, rec = rec}}))
""")
    want = full.count()
    count_ok = all(got["count"].get(n, 0) == want[n] for n in names)
    print("实体数量", "一致" if count_ok else f"不一致 想要 {want} 实际 {got['count']}", flush=True)
    pairs, _ = underground_pairs(full, D)
    exp: dict[tuple[float, float], tuple[float, float]] = {}
    for i, j in pairs.items():
        a, c = full.entities[i].center(), full.entities[j].center()
        exp[a] = c
        exp[c] = a
    ug_bad = []
    for x, y, _typ, nx, ny in got["ugs"]:
        partner = (nx, ny) if nx is not False else None
        if exp.get((x, y)) != partner:
            ug_bad.append(((x, y), partner, exp.get((x, y))))
    print("地下带配对", f"{len(got['ugs'])} 个全部与离线预测一致" if not ug_bad else f"不一致 {ug_bad[:5]}", flush=True)
    spl_bad = [s for s in got["spl"] if s[2] != "right"]
    print("分流器", f"{len(got['spl'])} 个输出优先都是 right" if not spl_bad else f"优先级不对 {spl_bad}", flush=True)
    rec_want = {e.center(): e.recipe for e in full.entities if e.recipe}
    rec_bad = [r for r in got["rec"] if rec_want.get((r[0], r[1])) != r[2]]
    print("组装机配方", f"{len(got['rec'])} 台全部正确" if not rec_bad else f"不对 {rec_bad[:5]}", flush=True)

    # 4. 电源、燃料、源与汇
    g = bm.state.geom
    r0, _ = g.corridor_rows()
    spine_x = min(p.x for p in bm.state.poles if p.y == r0 + 2) if any(p.y == r0 + 2 for p in bm.state.poles) else ox + 4
    sources: list[tuple[int, int, str, int]] = []
    for p in full.ports:
        if p.kind != "in":
            continue
        item = next(i for i in p.items if i != "coal")
        for k in range(1, SOURCE_LEN + 1):
            t = add(p.tile, (p.d + 8) % 16, k)
            sources.append((t[0], t[1], item, p.d))
    lua(b, f"""
local s = game.surfaces[1]
local f = game.forces.player
local eei = s.create_entity{{name = "electric-energy-interface", position = {{{ox - 7},{r0 + 3}}}, force = f}}
eei.power_production = 100000000 / 60
eei.electric_buffer_size = 100000000 / 60 * 2
s.create_entity{{name = "small-electric-pole", position = {{{ox - 5} + 0.5,{r0 + 2} + 0.5}}, force = f}}
s.create_entity{{name = "small-electric-pole", position = {{{(ox - 5 + spine_x) // 2} + 0.5,{r0 + 2} + 0.5}}, force = f}}
for _, e in pairs(s.find_entities_filtered{{area = {{{{{x0},{y0}}},{{{x1},{y1}}}}}, name = "stone-furnace"}}) do e.insert{{name = "coal", count = 50}} end
local src = {{{",".join(f"{{{x},{y},'{it}',{d}}}" for x, y, it, d in sources)}}}
for _, v in pairs(src) do s.create_entity{{name = "transport-belt", position = {{v[1] + 0.5, v[2] + 0.5}}, direction = v[4], force = f}} end
rcon.print(helpers.table_to_json({{ok = true}}))
""")
    end = bm.state.end_x
    sinks = [(x, g.lane_row(ln.index)) for ln in bm.state.lanes if ln.index >= 2 for x in range(end - 3, end + 1)]
    feed_code = f"""
local s = game.surfaces[1]
local n = 0
for _, v in pairs({{{",".join(f"{{{x},{y},'{it}'}}" for x, y, it, _ in sources)}}}) do
  local e = s.find_entity("transport-belt", {{v[1] + 0.5, v[2] + 0.5}})
  if e then for i = 1, 2 do local l = e.get_transport_line(i)
    for _, p in pairs({{0.125, 0.375, 0.625, 0.875}}) do if l.insert_at(p, {{name = v[3], count = 1}}) then n = n + 1 end end end end
end
for _, v in pairs({lua_list(sinks)}) do
  for _, e in pairs(s.find_entities_filtered{{position = {{v[1] + 0.5, v[2] + 0.5}}, type = {{"transport-belt", "underground-belt"}}}}) do
    for i = 1, 2 do e.get_transport_line(i).clear() end end
end
rcon.print(helpers.table_to_json({{tick = game.tick, fed = n}}))
"""
    measure_code = f"""
local s = game.surfaces[1]
local rev = {{}}
for k, v in pairs(defines.entity_status) do rev[v] = k end
local done, status = {{}}, {{}}
for _, e in pairs(s.find_entities_filtered{{area = {{{{{x0},{y0}}},{{{x1},{y1}}}}}, type = {{"assembling-machine", "furnace"}}}}) do
  local rn = "iron-plate"
  if e.type == "assembling-machine" then local r = e.get_recipe() rn = r and r.name or "none" end
  done[rn] = (done[rn] or 0) + e.products_finished
  local key = rn .. ":" .. (rev[e.status] or tostring(e.status))
  status[key] = (status[key] or 0) + 1
end
rcon.print(helpers.table_to_json({{tick = game.tick, done = done, status = status}}))
"""
    lua(b, f"game.speed = {args.speed} rcon.print('{{}}')")
    try:
        start = lua(b, feed_code)["tick"]
        m0 = None
        while True:
            info = lua(b, feed_code)
            el = (info["tick"] - start) / 60
            if m0 is None and el >= args.warmup:
                m0 = lua(b, measure_code)
                print(f"预热 {el:.0f} 游戏秒，开始统计", m0["status"], flush=True)
            if m0 is not None and el >= args.warmup + args.window:
                break
            time.sleep(0.15)
        m1 = lua(b, measure_code)
    finally:
        lua(b, "game.speed = 1 rcon.print('{}')")
    secs = (m1["tick"] - m0["tick"]) / 60
    print(f"统计窗口 {secs:.1f} 游戏秒")
    expect = {
        "iron-plate": 15.0, "electronic-circuit": float(bm.state.module("gc").info.get("rate", 0)),
        "automation-science-pack": 1.5, "logistic-science-pack": 1.5,
    }
    rates = {}
    for rn, v in sorted(m1["done"].items()):
        out = D.recipes[rn].products[0].amount if rn in D.recipes else 1
        rates[rn] = (v - m0["done"].get(rn, 0)) * out / secs
        tag = f"（离线模型 {expect[rn]:.2f}/s）" if rn in expect else ""
        print(f"  {rn:28s} {rates[rn]:6.2f}/s {tag}")
    print("机器状态", m1["status"])
    summary = {"offline_ok": rep.ok, "count_ok": count_ok, "ug_ok": not ug_bad, "splitter_ok": not spl_bad,
               "recipe_ok": not rec_bad, "rates": rates, "status": m1["status"]}
    print("SUMMARY " + json.dumps(summary, ensure_ascii=False))
    b.close()
    return 0 if (count_ok and not ug_bad and not spl_bad and not rec_bad) else 1


if __name__ == "__main__":
    raise SystemExit(main())
