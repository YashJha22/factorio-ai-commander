"""离线覆盖率：太空时代母星上每种物品各规划一次（全科技、0.1/s、不接矿），再把整份计划摆上一条空总线校验。"""

from __future__ import annotations

import collections
import json
import sys
from pathlib import Path
from typing import Any

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from server.execution.runtime import FactoryRuntime  # noqa: E402
from server.geometry.bus_layout import BusManager  # noqa: E402
from server.planning import BUS_KINDS, PlanContext, Planner, module_layout  # noqa: E402
from tests.test_space_age import D, SA_MACHINES, _tech  # noqa: E402


def run(out_path: str | Path = "sa_coverage.json") -> dict[str, Any]:
    base_machines = {
        n for n, m in D.machines.items()
        if n not in SA_MACHINES and m.type in ("assembling-machine", "furnace", "rocket-silo")
    }
    base_cats = {c for n in base_machines for c in D.machines[n].categories}

    items: dict[str, str] = {}
    for rn, r in D.recipes.items():
        if rn.endswith("-recycling") or rn.startswith(("casting-", "molten-")):
            continue
        for p in r.products:
            if p.type != "item":
                continue
            where = "base" if set(r.categories) & base_cats else "sa-only"
            if items.get(p.name) != "base":
                items[p.name] = where

    tech = _tech(True)
    res: dict[str, tuple[str, str]] = {}
    for item in sorted(items):
        try:
            p = Planner(PlanContext(data=D, tech=tech, mine=False, belt="express-transport-belt")).plan(
                item, 0.1, plan_id="p1"
            )
        except Exception as ex:  # noqa: BLE001
            res[item] = ("plan_error", type(ex).__name__ + ": " + str(ex)[:160])
            continue
        try:
            bm = BusManager.create(0, 0, [], belt="express-transport-belt", data=D)
            for st in p.steps:
                if st.kind in BUS_KINDS and st.kind != "refinery":
                    ml = module_layout(st.kind, st.params, D)
                    FactoryRuntime._resolve_lane_refs(ml, p)
                    st.module_id = f"p1-{st.id}"
                    bm.add_module(ml, st.module_id, st.kind)
            rep = bm.validate()
            if not rep.ok:
                res[item] = ("bus_invalid", str(getattr(rep, "issues", rep))[:160])
            else:
                kinds = collections.Counter(s.kind for s in p.steps)
                res[item] = ("ok", f"{len(p.steps)} 步 " + ",".join(f"{k}{v}" for k, v in sorted(kinds.items())))
        except Exception as ex:  # noqa: BLE001
            res[item] = ("bus_error", type(ex).__name__ + ": " + str(ex)[:160])

    out = {"items": {k: {"where": items[k], "status": v[0], "info": v[1]} for k, v in res.items()}}
    with Path(out_path).open("w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    c = collections.Counter((items[k], v[0]) for k, v in res.items())
    for k, v in sorted(c.items()):
        print(k, v)
    return out


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print((__doc__ or "").strip())
        return
    run(sys.argv[1] if len(sys.argv) > 1 else "sa_coverage.json")


if __name__ == "__main__":
    main()
