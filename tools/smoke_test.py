"""实机冒烟测试：连到正在运行的 Factorio（装了 factorio_ai_bridge），逐项验证 RCON 闭环。

用法（在项目根目录）：
    FAI_RCON_PORT=27015 FAI_RCON_PASSWORD_FILE=rcon.pw python tools/smoke_test.py [--keep]

会做的事（全部在测试存档里）：开 allow_cheats、生成 AI 工程师、在出生点附近建几件东西再拆掉、
砍一棵树、搭一个用电量已知的雷达测功率单位。结束时拆掉 AI 建的东西、收回 AI 工程师、
恢复 allow_cheats；--keep 时保留 AI 工程师。不要对正式存档运行。
"""

from __future__ import annotations

import json
import sys
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from server.core.config import load_settings  # noqa: E402
from server.core.rcon_client import BridgeError, FactorioBridge  # noqa: E402

AGENT = "smoke"
results: list[tuple[str, bool, str]] = []


def check(name: str) -> Callable[[Callable[[], str]], Callable[[], str]]:
    def deco(fn: Callable[[], str]) -> Callable[[], str]:
        t0 = time.perf_counter()
        try:
            note = fn()
            results.append((name, True, f"{note}（{time.perf_counter() - t0:.1f}s）"))
            print(f"[通过] {name}: {note}")
        except Exception as e:  # 冒烟测试要把每一项的失败都记下来继续跑
            results.append((name, False, f"{type(e).__name__}: {e}"))
            print(f"[失败] {name}: {type(e).__name__}: {e}")
            traceback.print_exc(limit=2)
        return fn

    return deco


def wait_until(pred: Callable[[], Any], timeout_s: float, step_s: float = 0.5) -> Any:
    end = time.time() + timeout_s
    last: Any = None
    while time.time() < end:
        last = pred()
        if last:
            return last
        time.sleep(step_s)
    raise TimeoutError(f"{timeout_s}s 内条件未满足，最后一次: {str(last)[:300]}")


def short(v: Any, n: int = 160) -> str:
    s = json.dumps(v, ensure_ascii=False)
    return s if len(s) <= n else s[:n] + "…"


def main() -> int:
    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        print((__doc__ or "").strip())
        return 0
    keep = "--keep" in sys.argv
    settings = load_settings()
    b = FactorioBridge(settings.rcon)
    b.connect()
    ctx: dict[str, Any] = {}

    @check("ping（含首条命令被吞的重发）")
    def _() -> str:
        d = b.ping()
        assert d["mod"], d
        return f"{short(d)}；空响应重发 {b.stats['empty_retries']} 次"

    @check("set_config allow_cheats=true")
    def _() -> str:
        ctx["cfg0"] = b.call("get_config")
        b.call("set_config", {"allow_cheats": True})
        return "ok"

    @check("remote 接口 version 与 rendering")
    def _() -> str:
        v = b.raw('/silent-command rcon.print(remote.call("factorio_ai_bridge","version"))')
        return f"version={v.strip()}"

    @check("大响应分片下载 export_prototypes recipes")
    def _() -> str:
        before = b.stats["chunks_down"]
        d = b.call("export_prototypes", {"kind": "recipes"})
        n = len(d) if isinstance(d, (list, dict)) else 0
        assert n > 50, short(d)
        size = len(json.dumps(d, ensure_ascii=False).encode())
        return f"{n} 条，约 {size} 字节，下载分片 {b.stats['chunks_down'] - before}"

    @check("get_state")
    def _() -> str:
        d = b.call("get_state")
        return f"tick={d['tick']} players={d['players']} 键={sorted(d)}"

    @check("spawn_ai_engineer + 名字标签 + 不碰 players[1]")
    def _() -> str:
        d = b.call("spawn_ai_engineer", {"id": AGENT, "x": 0, "y": 0, "name": "冒烟测试工程师"})
        ctx["pos"] = d["pos"]
        tags = b.raw('/silent-command rcon.print(#rendering.get_all_objects("factorio_ai_bridge"))').strip()
        players = b.raw("/silent-command rcon.print(#game.players)").strip()
        assert int(tags) >= 1, tags
        return f"{short(d)}；标签 {tags} 个；game.players={players}"

    @check("扫描：资源 / 水 / 占用网格 / 电力 / 研究 / 产量")
    def _() -> str:
        r = b.call("scan_resources", {"center": ctx.get("pos", [0, 0]), "radius": 128})
        w = b.call("scan_water", {"center": ctx.get("pos", [0, 0]), "radius": 128})
        g = b.call("scan_area", {"area": [[-16, -16], [16, 16]]})
        p = b.call("power")
        rs = b.call("research_status")
        pr = b.call("production", {"items": ["iron-plate"]})
        nres = len(r) if isinstance(r, list) else len(r.get("clusters", [])) if isinstance(r, dict) else 0
        return f"矿簇 {nres}；水 {short(w, 60)}；网格键 {sorted(g)[:6]}；电 {short(p, 60)}；研究 {short(rs, 60)}；产量 {short(pr, 60)}"

    @check("存量工厂：audit / supply points / map tags")
    def _() -> str:
        a = b.call("audit_existing_factory")
        s = b.call("find_supply_points", {"item": "iron-plate"})
        t = b.call("read_map_tags")
        return f"audit {short(a, 80)}；supply {short(s, 60)}；tags {short(t, 60)}"

    @check("chat_reply")
    def _() -> str:
        d = b.call("chat_reply", {"message": "冒烟测试：桥接正常。"})
        return short(d)

    def free_spot(dx: float, dy: float) -> tuple[float, float]:
        px, py = ctx["pos"]["x"], ctx["pos"]["y"]
        for r in range(0, 60, 4):
            x, y = round(px + dx + r) + 0.5, round(py + dy) + 0.5
            ents = [{"n": "wooden-chest", "x": x + i, "y": y} for i in range(4)]
            d = b.call("check_placement", {"entities": ents, "mode": "instant", "margin": 0})
            pf = d["preflight"]
            if pf["ok"] == 4:
                return x, y
        raise RuntimeError("找不到空地")

    @check("大请求分片上传 check_placement 600 个实体")
    def _() -> str:
        before = b.stats["chunks_up"]
        ents = [{"n": "transport-belt", "x": 500 + i + 0.5, "y": 500.5, "d": "east"} for i in range(600)]
        d = b.call("check_placement", {"entities": ents, "mode": "ghost"})
        return f"preflight={d['preflight']}；上传分片 {b.stats['chunks_up'] - before}"

    @check("instant 建造并拆除")
    def _() -> str:
        x, y = free_spot(6, -6)
        ents = [{"n": "wooden-chest", "x": x, "y": y}, {"n": "burner-inserter", "x": x + 1, "y": y, "d": "east"},
                {"n": "wooden-chest", "x": x + 2, "y": y}]
        d = b.call("build", {"entities": ents, "mode": "instant", "label": "smoke-instant", "margin": 0})
        assert d["accepted"], d
        job = d["job"]
        s = wait_until(lambda: (lambda j: j if j["state"] != "running" else None)(b.call("job_status", {"id": job})), 10)
        rm = b.call("deconstruct_ai", {"area": [[x - 1, y - 1], [x + 3, y + 1]], "mode": "instant"})
        return f"任务 {short(s, 100)}；拆除 {short(rm, 80)}"

    @check("ghost 虚影建造并撤销")
    def _() -> str:
        x, y = free_spot(6, -10)
        d = b.call("build", {"entities": [{"n": "wooden-chest", "x": x, "y": y}], "mode": "ghost", "label": "smoke-ghost", "margin": 0})
        assert d["accepted"], d
        s = wait_until(lambda: (lambda j: j if j["counts"].get("pending", 0) == 0 else None)(b.call("job_status", {"id": d["job"]})), 10)
        cnt = b.raw(f'/silent-command rcon.print(#game.surfaces.nauvis.find_entities_filtered{{area={{{{{x - 1},{y - 1}}},{{{x + 1},{y + 1}}}}}, name="entity-ghost"}})').strip()
        rm = b.call("deconstruct_ai", {"area": [[x - 1, y - 1], [x + 1, y + 1]]})
        return f"任务 {short(s, 100)}；虚影 {cnt} 个；撤销 {short(rm, 60)}"

    @check("AI 工程师 goto")
    def _() -> str:
        p = ctx["pos"]
        tgt = {"x": p["x"] + 8, "y": p["y"] + 3}
        b.call("control_agent", {"id": AGENT, "action": "goto", "params": {"position": tgt}})
        st = wait_until(lambda: (lambda s: s if s["state"] == "IDLE" and s["queue"] == 0 and "task" not in s else None)(
            b.call("agent_status", {"id": AGENT})), 30)
        dist = ((st["pos"]["x"] - tgt["x"]) ** 2 + (st["pos"]["y"] - tgt["y"]) ** 2) ** 0.5
        assert dist < 2.5, st
        return f"到达 {st['pos']}，距目标 {dist:.2f}"

    @check("AI 工程师砍树（playerless mine）")
    def _() -> str:
        b.call("control_agent", {"id": AGENT, "action": "mine", "params": {"entity_type": "tree", "radius": 64, "count": 1}})
        st = wait_until(lambda: (lambda s: s if "task" not in s and s["queue"] == 0 else None)(
            b.call("agent_status", {"id": AGENT})), 60)
        inv = json.dumps(st.get("inv"), ensure_ascii=False)
        assert "wood" in inv, st
        return f"背包 {inv}"

    @check("character 模式：AI 工程师亲手放箱子")
    def _() -> str:
        b.call("control_agent", {"id": AGENT, "action": "give", "params": {"items": {"wooden-chest": 4}}})
        x, y = free_spot(-12, 6)
        ents = [{"n": "wooden-chest", "x": x + i, "y": y} for i in range(2)]
        d = b.call("build", {"entities": ents, "mode": "character", "agent": AGENT, "label": "smoke-char", "margin": 0})
        assert d["accepted"], d
        s = wait_until(lambda: (lambda j: j if j["state"] != "running" else None)(b.call("job_status", {"id": d["job"]})), 60)
        st = b.call("agent_status", {"id": AGENT})
        rm = b.call("deconstruct_ai", {"area": [[x - 1, y - 1], [x + 2, y + 1]], "mode": "instant"})
        return f"任务 {short(s, 100)}；工程师 {st['pos']}；拆除 {short(rm, 60)}"

    @check("电力单位：雷达 300 kW")
    def _() -> str:
        x, y = free_spot(14, 14)
        # x、y 是格心（.5）；2x2 实体中心在整数点，1x1 和 3x3 在 .5
        ents = [{"n": "electric-energy-interface", "x": x - 0.5, "y": y - 0.5, "m": 0},
                {"n": "small-electric-pole", "x": x + 1, "y": y - 1, "m": 0},
                {"n": "radar", "x": x + 4, "y": y - 1, "m": 0}]
        d = b.call("build", {"entities": ents, "mode": "instant", "label": "smoke-power", "margin": 0, "atomic": True})
        assert d["accepted"], d
        wait_until(lambda: b.call("job_status", {"id": d["job"]})["state"] != "running", 10)
        b.raw('/silent-command for _, e in pairs(game.surfaces.nauvis.find_entities_filtered{name="electric-energy-interface"}) do '
              'e.power_production = 1e6 e.electric_buffer_size = 1e8 end')
        time.sleep(7)
        pf = b.call("power_flow")
        ctx["power_area"] = [[x - 3, y - 4], [x + 7, y + 2]]
        return f"power_flow={short(pf, 300)}"

    @check("poll_events")
    def _() -> str:
        ev = b.call("poll_events", {"max": 50})
        kinds = sorted({e.get("type") for e in ev.get("events", [])})
        return f"{len(ev.get('events', []))} 条：{kinds}"

    @check("清理")
    def _() -> str:
        out = []
        if "power_area" in ctx:
            out.append(short(b.call("deconstruct_ai", {"area": ctx["power_area"], "mode": "instant"}), 60))
        if not keep:
            out.append(short(b.call("control_agent", {"id": AGENT, "action": "dismiss"}), 60))
        if "cfg0" in ctx:
            b.call("set_config", {"allow_cheats": bool(ctx["cfg0"].get("allow_cheats", False))})
        return "；".join(out)

    b.close()
    bad = [r for r in results if not r[1]]
    print(f"\n共 {len(results)} 项，通过 {len(results) - len(bad)}，失败 {len(bad)}；统计 {b.stats}")
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BridgeError as e:
        print(f"桥接错误: {e}")
        sys.exit(1)
