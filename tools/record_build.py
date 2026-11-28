"""实机建造录制（测试服专用，会改科技、清虫）。

要有一个图形客户端以玩家 fai-tester 连进来：截图由它渲染，存到客户端写数据目录 script-output/rec/<前缀>/。
流程：按计划需要的科技直接标成已研究 → 规划 → 一步一步 instant 执行，每步执行完对准这一步新建的东西截一张；
全部建完后游戏加速运行，定时拍炼油块和目标产线。帧说明写到当前目录 rec_<前缀>.json，供合成视频时加字幕。

用法：record_build.py <产物> <速率> <前缀> [运行秒数=240] [先研究的科技,逗号分隔]
续跑：record_build.py resume:<计划号> - <前缀> [运行秒数]（接着上次 rec_<前缀>.json，丢掉上次的运行帧，帧号往后排）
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
from server.execution.runtime import make_runtime  # noqa: E402
from server.world import WorldTransaction  # noqa: E402
from tools.verify_upgrade import lua  # noqa: E402

PLAYER = "fai-tester"
RES = (1920, 1080)
Box = tuple[float, float, float, float]


def _box(ents: list[Any]) -> Box | None:
    if not ents:
        return None
    return (min(e.x for e in ents), min(e.y for e in ents), max(e.x + e.w for e in ents), max(e.y + e.h for e in ents))


def _union(a: Box | None, b: Box | None) -> Box | None:
    if a is None or b is None:
        return a or b
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def step_box(c, plan, step) -> Box | None:  # type: ignore[no-untyped-def]
    bm = c.bm
    if step.module_id and bm is not None:
        try:
            m = bm.state.module(step.module_id)
            return (m.x, m.y, m.x + m.width, m.y + m.height)
        except Exception:  # noqa: BLE001
            pass
    if step.kind in ("mining", "fluid"):
        tgt = str(step.params.get("for"))
        ports = set(step.params.get("ports") or [])
        ents = [e for rid, r in c.supplier.recs.items() if rid.startswith(f"{plan.id}:{tgt}:")
                and rid.split(":")[-1] in ports for e in r.entities]
        return _box(ents)
    return None


def shot(c, path: str, box: Box, pad: float = 6) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    x0, y0, x1, y1 = box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad
    w, h = max(x1 - x0, 20), max(y1 - y0, 12)
    zoom = max(0.05, min(1.0, RES[0] / (w * 32), RES[1] / (h * 32)))
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    lua(c, f"game.take_screenshot{{by_player='{PLAYER}', surface=game.surfaces[1], position={{{cx:.1f},{cy:.1f}}}, "
           f"resolution={{{RES[0]},{RES[1]}}}, zoom={zoom:.4f}, path='{path}', show_entity_info=true, daytime=0}} "
           f"rcon.print('ok')")
    time.sleep(1.5)
    return {"file": path, "center": [round(cx, 1), round(cy, 1)], "zoom": round(zoom, 4)}


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print((__doc__ or "").strip())
        return
    if len(sys.argv) < 4:
        raise SystemExit((__doc__ or "").strip())
    product, name = sys.argv[1], sys.argv[3]
    rate = 0.0 if product.startswith("resume:") else float(sys.argv[2])
    run_s = int(sys.argv[4]) if len(sys.argv) > 4 else 240
    pre = [t for t in (sys.argv[5] if len(sys.argv) > 5 else "").split(",") if t]
    c = make_runtime(load_settings())
    c.bridge.call("ping")
    on = lua(c, f"local p=game.players['{PLAYER}'] rcon.print(p and p.connected and 'yes' or 'no')")
    if on.strip() != "yes":
        raise SystemExit(f"{PLAYER} 没连上：截图要客户端渲染")
    lua(c, "local s=game.surfaces[1]; s.peaceful_mode=true; game.map_settings.enemy_expansion.enabled=false; "
           "for _,e in pairs(s.find_entities_filtered{force='enemy'}) do e.destroy() end rcon.print(1)")
    if pre:
        lua(c, "local f=game.forces.player; " + "".join(f"f.technologies['{t}'].researched=true; " for t in pre)
            + "rcon.print('ok')")
    c.refresh_game_data()
    frames: list[dict[str, Any]] = []
    n = 0
    built: Box | None = None
    if product.startswith("resume:"):
        pid = product.split(":", 1)[1]
        with open(f"rec_{name}.json", encoding="utf-8") as fh:
            prev = json.load(fh)
        n = max((int(f["file"].rsplit("/", 1)[-1].split(".")[0]) for f in prev["frames"]), default=0) + 50
        frames = [f for f in prev["frames"] if f["kind"] != "run"]
        plan = c.plans[pid]
        product, rate = prev["product"], prev["rate"]
        for s in plan.steps:
            if s.status in ("done", "submitted") and s.kind not in ("mining", "fluid", "research"):
                built = _union(built, step_box(c, plan, s))
        print("resume", pid, "frames", len(frames), flush=True)
    else:
        b = c.plan_production(product, rate, reuse=False)
        techs = c.plans[b["id"]].research.techs
        if techs:
            lua(c, "local f=game.forces.player; " + "".join(f"f.technologies['{t}'].researched=true; " for t in techs)
                + "rcon.print('ok')")
            c.refresh_game_data()
            c.plans.pop(b["id"], None)
            c.store.commit(
                WorldTransaction(description="record_build_replan_cleanup", remove_plans=[b["id"]]),
                surface=c.s.surface,
            )
            b = c.plan_production(product, rate, reuse=False)
        pid = b["id"]
        plan = c.plans[pid]
        print("plan", pid, "research", techs, "steps", len(plan.steps), flush=True)
    while True:
        ts = time.time()
        res = c.execute_plan(pid, build_mode="instant", max_steps=1)
        ran = [r for r in res["results"] if r.get("status") not in ("waiting", "waiting_research")]
        if not ran:
            break
        for r in ran:
            step = plan.step(r["step"])
            jids = list(step.jobs) if step.jobs else ([int(r["job"])] if r.get("job") is not None else [])
            for jid in jids:
                c._wait_job(int(jid), 60)
            box = step_box(c, plan, step)
            ok = bool(r.get("ok", True))
            print(f"{step.id:28s} ok={ok} {time.time() - ts:6.1f}s {step.title[:70]} "
                  f"{'' if ok else str(r.get('reason'))[:300]}", flush=True)
            if box is not None:
                n += 1
                built = _union(built, box) if step.kind not in ("mining", "fluid") else built
                f = shot(c, f"rec/{name}/{n:03d}.png", box)
                frames.append({**f, "step": step.id, "kind": step.kind, "title": step.title, "ok": ok})
            if not ok:
                break
        if not res["left"] or any(not r.get("ok", True) for r in ran):
            break
    left = [s.id for s in plan.steps if s.status not in ("done", "submitted", "skipped")]
    print("left", left, flush=True)
    # 运行：炼油块 + 目标产线
    ref = next((s for s in plan.steps if s.kind == "refinery" and s.module_id), None)
    main_step = next((s for s in plan.steps if s.item == product and s.module_id), None)
    views = [("refinery", step_box(c, plan, ref)) if ref else None,
             ("product", step_box(c, plan, main_step)) if main_step else None,
             ("all", built)]
    views = [v for v in views if v and v[1]]
    lua(c, "game.speed=4 rcon.print(1)")
    t0 = time.time()
    k = 0
    try:
        while time.time() - t0 < run_s:
            for tag, box in views:
                n += 1
                f = shot(c, f"rec/{name}/{n:03d}.png", box)
                frames.append({**f, "step": f"run-{tag}", "kind": "run", "title": f"运行 {k * 10 * 4}+ 游戏秒（{tag}）",
                               "ok": True, "view": tag})
            k += 1
            time.sleep(max(0.0, 10 - 1.5 * len(views)))
    finally:
        lua(c, "game.speed=1 rcon.print(1)")
    with open(f"rec_{name}.json", "w", encoding="utf-8") as fh:
        json.dump({"plan": pid, "product": product, "rate": rate, "left": left, "frames": frames}, fh,
                  ensure_ascii=False, indent=1)
    print("frames", len(frames))


if __name__ == "__main__":
    main()
