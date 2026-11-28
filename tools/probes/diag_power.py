"""诊断电站选址：重放 _place_power 的候选，打印每个候选的预检冲突。用法：diag_power.py <锅炉数>"""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[2])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from server.core.config import load_settings  # noqa: E402
from server.execution.runtime import make_runtime  # noqa: E402
from server.perception.scanner import FREE, SITE_FREE  # noqa: E402
from server.planning import module_layout  # noqa: E402
from server.rules.gamedata import lua_list  # noqa: E402


def diagnose(c, n: int) -> None:
    params = {"boilers": n, "belt": "transport-belt", "pole": "small-electric-pole"}
    lay = module_layout("power", params, c.data)
    print("size", lay.size())
    bm = c._need_bus()
    cx, cy = float(bm.state.x0), float(bm.state.B)
    water = c.bridge.call("scan_water", {"center": {"x": cx, "y": cy}, "radius": 256, "limit": 12}) or {}
    shores = lua_list(water.get("shores"))
    print("shores", [(s["pos"]["x"], s["pos"]["y"], round(s.get("dist", 0))) for s in shores])
    _, no_ai = c._zones()
    reasons: Counter[str] = Counter()
    tried = 0
    for sh in shores:
        sx, sy = int(sh["pos"]["x"]), int(sh["pos"]["y"])
        g = c.scan_grid(sx - 40, sy - 40, sx + 40, sy + 40)
        cand = 0
        for dy in range(-30, 31):
            for dx in range(-30, 31):
                px, py = sx + dx, sy + dy
                if g.at((px, py - 1)) != "~" or g.at((px, py)) not in FREE:
                    continue
                moved = lay.moved(px, py)
                tiles = [t for e in moved.entities if e.name != "offshore-pump" for t in e.tiles()]
                bad = [g.at(t) for t in tiles if g.at(t) not in SITE_FREE or c._in_boxes(t, no_ai)]
                if bad:
                    reasons["grid:" + "".join(sorted(set(bad)))] += 1
                    continue
                cand += 1
                tried += 1
                pre = c.bridge.call("check_placement", {"entities": c._specs(moved.entities), "mode": "instant", "surface": c.s.surface}) or {}
                cf = lua_list(pre.get("conflicts"))
                print("cand", (px, py), "conflicts", len(cf), [(x.get("name"), x.get("reason"), x.get("what")) for x in cf[:4]])
                if tried >= 20:
                    break
            if tried >= 20:
                break
        print("shore", (sx, sy), "cands", cand)
    print(reasons.most_common(10))


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print((__doc__ or "").strip())
        return
    if len(sys.argv) < 2:
        raise SystemExit((__doc__ or "").strip())
    try:
        n = int(sys.argv[1])
    except ValueError:
        raise SystemExit(f"锅炉数必须为整数：{sys.argv[1]!r}\n{(__doc__ or '').strip()}") from None
    c = make_runtime(load_settings())
    c.bridge.call("ping")
    c.refresh_game_data()
    diagnose(c, n)


if __name__ == "__main__":
    main()
