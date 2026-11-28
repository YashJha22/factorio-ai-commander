"""测试服：列出每条自开矿送料线的剩余储量与可挖小时数，再跑一次 check_mines（只查不修）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from server.core.config import load_settings  # noqa: E402
from server.execution.runtime import make_runtime  # noqa: E402


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print((__doc__ or "").strip())
        return
    c = make_runtime(load_settings())
    c.bridge.call("ping")
    c.refresh_game_data()
    sp = c.supplier
    for sid, rec in sp.recs.items():
        if rec.fluid is not None:
            continue
        for item, drills in sp._legs(rec):
            f = rec.feeds.get(item)
            if f is None or f.parent is not None:
                continue
            left = sp.ore_amount(drills, item)
            use = min(f.load, f.cap) if f.cap > 0 else f.load
            print(sid, item, len(drills), "left", left, "use", round(use, 3), "h", round(left / use / 3600, 1) if use > 0 else "-")
    print(json.dumps(c.check_mines(), ensure_ascii=False)[:800])


if __name__ == "__main__":
    main()
