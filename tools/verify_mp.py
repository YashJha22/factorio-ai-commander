"""联机实机验证：有真客户端玩家在服时的 CRC 校验，以及只有玩家在场才会走到的分支。

测试服开着、另一个客户端已用 --mp-connect 连进来（玩家名由 FAI_MP_PLAYER 指定，默认 fai-tester）：
  python tools/verify_mp.py crc [秒]       强制所有端算 CRC，等几秒后确认玩家还在线（不同步会被踢掉重连）
  python tools/verify_mp.py player         站在施工格上 / 走开、手放建筑的避让距离、虚影由玩家手放与个人机器人建造
  python tools/verify_mp.py shot <文件名>   让该玩家的客户端截一张图（存进客户端写数据目录的 script-output）
player 会把玩家传送走、往身上塞动力装甲和建筑机器人，只能在测试图上跑。
"""

from __future__ import annotations

import math
import os
import sys
import time
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from server.core.config import load_settings  # noqa: E402
from server.execution.runtime import FactoryRuntime, make_runtime  # noqa: E402

NAME = os.environ.get("FAI_MP_PLAYER", "fai-tester")
PL = f"game.get_player('{NAME}')"


def lua(c: FactoryRuntime, code: str) -> str:
    return str(c.bridge.raw("/silent-command " + code)).strip()


def players(c: FactoryRuntime) -> str:
    return lua(c, "local o={} for _,p in pairs(game.connected_players) do o[#o+1]=p.name end "
                  "rcon.print(game.tick..' '..table.concat(o,','))")


def cmd_crc(c: FactoryRuntime) -> None:
    wait = float(sys.argv[2]) if len(sys.argv) > 2 else 3.0
    print("before", players(c))
    r = lua(c, "game.force_crc(); rcon.print('crc requested')")
    print("force_crc:", r)          # 命令出错时这里是错误文本
    time.sleep(wait)
    print("after ", players(c))


def spot(c: FactoryRuntime, cx: int, cy: int) -> tuple[int, int]:
    r = lua(c, f"local p=game.surfaces[1].find_non_colliding_position('oil-refinery',{{{cx},{cy}}},60,1,true) "
               "rcon.print(p and (p.x..' '..p.y) or 'nil')")
    x, y = map(float, r.split())
    return math.floor(x), math.floor(y)


def tp(c: FactoryRuntime, x: float, y: float) -> str:
    return lua(c, f"local p={PL}; p.teleport({{{x},{y}}}); rcon.print(p.position.x..','..p.position.y)")


def job(c: FactoryRuntime, jid: int) -> dict:
    st = c.bridge.call("job_status", {"id": jid}) or {}
    return {k: st.get(k) for k in ("state", "conflicts", "total")}


def build(c: FactoryRuntime, ents: list[dict], mode: str = "instant") -> int:
    r = c.bridge.call("build", {"entities": ents, "mode": mode, "atomic": False, "label": "mp-test"}) or {}
    return int(r.get("id") or r.get("job"))


def at(c: FactoryRuntime, name: str, x: float, y: float) -> str:
    return lua(c, f"local e=game.surfaces[1].find_entity('{name}',{{{x},{y}}}); "
                  "rcon.print(e and ('yes, last_user='..(e.last_user and e.last_user.name or '-')) or 'no')")


def cmd_player(c: FactoryRuntime) -> None:
    bm = c._need_bus()
    x0, b = bm.state.x0, bm.state.B
    print("players", players(c))

    # 站在施工格上：木箱会挡人（传送带不挡，放在人脚下是正常的）
    ax, ay = spot(c, x0 - 60, b - 60)
    print("stand: tp", tp(c, ax + 0.5, ay + 0.5))
    ja = build(c, [{"n": "wooden-chest", "x": ax + 0.5, "y": ay + 0.5}, {"n": "wooden-chest", "x": ax + 3.5, "y": ay + 0.5}])
    time.sleep(13)
    print("stand: 13s", job(c, ja), "under player:", at(c, "wooden-chest", ax + 0.5, ay + 0.5),
          "next to:", at(c, "wooden-chest", ax + 3.5, ay + 0.5))
    jb = build(c, [{"n": "wooden-chest", "x": ax + 0.5, "y": ay + 0.5}])
    time.sleep(3)
    print("walk away", tp(c, ax + 0.5, ay + 5.5))
    time.sleep(2)
    print("walk away: 5s", job(c, jb), at(c, "wooden-chest", ax + 0.5, ay + 0.5))

    # 玩家亲手放的建筑：边距内（默认 2 格）不放
    hx, hy = spot(c, x0 - 60, b - 100)
    tp(c, hx + 0.5, hy + 3.5)
    lua(c, f"local p={PL}; p.cursor_stack.set_stack{{name='wooden-chest',count=1}}; "
           f"p.build_from_cursor{{position={{{hx + 0.5},{hy + 0.5}}}}}; p.cursor_stack.clear(); rcon.print('ok')")
    print("hand chest:", at(c, "wooden-chest", hx + 0.5, hy + 0.5))
    for dx in (1, 2, 3):
        r = c.bridge.call("check_placement", {"entities": [{"n": "transport-belt", "x": hx + dx + 0.5, "y": hy + 0.5, "d": 0}]}) or {}
        print(f"  belt dx={dx}:", [(k.get("reason"), k.get("what")) for k in (r.get("conflicts") or [])] or "ok")

    # 虚影：玩家手放一格，其余由玩家身上的个人机器人建；都要记成 AI 建的
    gx, gy = spot(c, x0 - 100, b - 60)
    tp(c, gx + 0.5, gy + 4.5)
    print("equip:", lua(c, f"local ch={PL}.character; ch.get_inventory(defines.inventory.character_armor).insert{{name='power-armor-mk2'}}; "
                           "local g=ch.grid; g.put{name='fission-reactor-equipment'}; g.put{name='personal-roboport-equipment'}; "
                           "g.put{name='personal-roboport-equipment'}; rcon.print(#g.equipment)"))
    ghosts = [{"n": "transport-belt", "x": gx + i + 0.5, "y": gy + 0.5, "d": 4} for i in range(6)]
    ghosts += [{"n": "small-electric-pole", "x": gx + 0.5, "y": gy + 2.5}, {"n": "small-electric-pole", "x": gx + 5.5, "y": gy + 2.5}]
    jd = build(c, ghosts, mode="ghost")
    time.sleep(0.5)
    # 先手放，再往背包里放材料：set_stack 再 clear 会连背包里同名物品一起清掉
    lua(c, f"local p={PL}; p.cursor_stack.set_stack{{name='transport-belt',count=1}}; "
           f"p.build_from_cursor{{position={{{gx + 5.5},{gy + 0.5}}},direction=defines.direction.east}}; p.cursor_stack.clear(); "
           "p.insert{name='construction-robot',count=10}; p.insert{name='transport-belt',count=20}; "
           "p.insert{name='small-electric-pole',count=5}; rcon.print('ok')")
    print("hand over ghost:", at(c, "transport-belt", gx + 5.5, gy + 0.5))
    for t in range(15):
        time.sleep(3)
        left = lua(c, f"rcon.print(game.surfaces[1].count_entities_filtered{{type='entity-ghost',area={{{{{gx},{gy}}},{{{gx + 6},{gy + 3}}}}}}})")
        if left == "0":
            break
    print(f"ghosts left after ~{3 * (t + 1)}s:", left, job(c, jd))
    g = c.scan_grid(gx - 1, gy - 1, gx + 8, gy + 4)
    print("grid (A = AI 登记, H = 人类):")
    for row in g.rows:
        print("   ", "".join(row))


def cmd_shot(c: FactoryRuntime) -> None:
    name = sys.argv[2] if len(sys.argv) > 2 else "mp.png"
    bm = c._need_bus()
    x, y = bm.state.x0 + 20, bm.state.B + 30
    print(lua(c, f"game.take_screenshot{{player='{NAME}', by_player='{NAME}', position={{{x},{y}}}, resolution={{1600,1000}}, "
                 f"zoom=0.25, path='{name}', show_entity_info=true, daytime=0}}; rcon.print('ok')"))


def main() -> None:
    what = sys.argv[1] if len(sys.argv) > 1 else "crc"
    if what in ("-h", "--help"):
        print((__doc__ or "").strip())
        return
    fn = globals().get(f"cmd_{what}")
    if fn is None:
        raise SystemExit(f"未知子命令: {what}\n{(__doc__ or '').strip()}")
    c = make_runtime(load_settings())
    c.bridge.call("ping")
    fn(c)


if __name__ == "__main__":
    main()
