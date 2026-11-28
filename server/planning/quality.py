"""L5 品质洗炼独立领地编译器（QualityCompiler）：严格与主总线物理隔离，杜绝非普通品质污染普通传送带。"""

from __future__ import annotations

from typing import Any

from server.core.utils import CommandError
from server.geometry.templates.quality_upcycle import (
    QualityUpcycleError,
    QualityUpcycleSpec,
    build_quality_upcycle_block,
)
from server.planning.models import _bom
from server.rules.gamedata import GameData
from server.rules.tech import TechState
from server.world import DistrictLease, ExternalPort, WorldStore, WorldTransaction


class QualityCompiler:
    """编译并登记严格隔离的品质洗炼块（DistrictLease(kind='quality')）。"""

    def __init__(self, store: WorldStore, data: GameData, tech: TechState) -> None:
        self.store = store
        self.data = data
        self.tech = tech

    def compile_upcycle(
        self,
        surface: str,
        recipe: str,
        *,
        target_quality: str = "legendary",
        target_rate: float = 0.05,
        output_cap: int = 50,
        machine: str | None = None,
        quality_module: str | None = None,
        module_quality: str = "normal",
        include_roboport: bool = True,
        lease_in_store: bool = False,
    ) -> dict[str, Any]:
        try:
            qmod = quality_module or self._best_quality_module()
            spec = QualityUpcycleSpec(
                recipe=recipe,
                target_quality=target_quality,
                target_rate=target_rate,
                output_cap=output_cap,
                machine=machine,
                quality_module=qmod,
                module_quality=module_quality,
                include_roboport=include_roboport,
            )
            lay = build_quality_upcycle_block(spec, self.data)
            est = dict(lay.info.get("estimate") or {})
        except (QualityUpcycleError, ValueError, KeyError) as ex:
            raise CommandError(str(ex)) from ex

        w, h = lay.size()
        out: dict[str, Any] = {
            "recipe": recipe,
            "target_quality": target_quality,
            "target_rate": target_rate,
            "output_cap": output_cap,
            "quality_module": qmod,
            "machine": lay.info.get("machine"),
            "size": [w, h],
            "entities": len(lay.entities),
            "bom": _bom(lay),
            "estimate": est,
            "isolated": True,
            "layout": lay,
        }
        if lease_in_store:
            snap = self.store.snapshot(surface)
            box = snap.spatial_registry().find_free_box(w + 4, h + 4, anchor=(0, 120))
            if box is None:
                raise CommandError("找不到容纳品质洗炼独立领地的空地")
            n = 1
            while f"quality-{n}" in snap.spatial.districts:
                n += 1
            did = f"quality-{n}"
            lease = DistrictLease(
                district_id=did,
                kind="quality",
                bounds=box,
                ports=[
                    ExternalPort(
                        port_id=f"dist:{did}:roboport:io",
                        district_id=did,
                        kind="roboport",
                        direction="N",
                        flow="bi",
                        resource=recipe,
                        rate=target_rate,
                        tile=(box.x0, box.y0 - 1),
                        edge="N",
                    )
                ],
                allow_internal_traversal=False,
                metadata={"recipe": recipe, "target_quality": target_quality},
            )
            self.store.commit(WorldTransaction(description=f"lease_quality:{did}", lease_districts=[lease]), surface=surface)
            out["district_id"] = did
            out["bounds"] = list(box.as_tuple())
        return out

    def _best_quality_module(self) -> str:
        for cand in ("quality-module-3", "quality-module-2", "quality-module"):
            if cand in self.data.modules and self.tech.recipe_enabled(cand):
                return cand
        return "quality-module"
