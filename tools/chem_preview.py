"""离线预览化工模板：python -m tools.chem_preview [配方] [化工厂数] [炼油厂数]"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from server.geometry.templates.base import check_power, simulate_flow  # noqa: E402
from server.geometry.templates.chem import ChemSpec, build_chem  # noqa: E402
from server.geometry.templates.fluids import FLUID_ENTITIES, check_fluids  # noqa: E402
from server.rules.gamedata import bundled  # noqa: E402


def preview(recipe: str = "plastic-bar", nc: int = 2, nr: int = 2) -> None:
    d = bundled()
    lay = build_chem(ChemSpec(recipe=recipe, plants=nc, refineries=nr, rate=1.0, inserter="fast-inserter"), d)
    print(lay.ascii())
    print("collisions", lay.collisions())
    print("flow", [i.detail for i in simulate_flow(lay, d).issues])
    print("power", check_power(lay, d))
    fr = check_fluids([e for e in lay.entities if e.name in FLUID_ENTITIES], d)
    print("fluids", [i.detail for i in fr.issues], fr.networks)
    print("ports", [(p.name, p.items, p.x, p.y, p.d, round(p.rate, 3)) for p in lay.ports])
    print("info", lay.info, lay.warnings)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print((__doc__ or "").strip())
        return
    recipe = sys.argv[1] if len(sys.argv) > 1 else "plastic-bar"
    nc = int(sys.argv[2]) if len(sys.argv) > 2 else 2
    nr = int(sys.argv[3]) if len(sys.argv) > 3 else 2
    preview(recipe, nc, nr)


if __name__ == "__main__":
    main()
