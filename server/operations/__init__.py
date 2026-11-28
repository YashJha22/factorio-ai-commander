"""L7 运维与演进层：存量工厂合同演进事务（EvolutionService）、全行星防御（defense）与地形运维（terrain_ops）。"""

from server.operations import defense
from server.operations.base import DEFAULT_DETACHED_KINDS, OperationsContext, ensure_operations_context
from server.operations.evolution import EvolutionProposal, EvolutionService, plan_retrofit_beacons
from server.operations.terrain_ops import (
    Span,
    Survey,
    add_terrain_step,
    exec_terrain,
    fill_now,
    gap_span,
    pave_meltable_area,
    survey,
)

__all__ = [
    "defense",
    "DEFAULT_DETACHED_KINDS",
    "OperationsContext",
    "ensure_operations_context",
    "EvolutionProposal",
    "EvolutionService",
    "plan_retrofit_beacons",
    "Span",
    "Survey",
    "add_terrain_step",
    "exec_terrain",
    "fill_now",
    "gap_span",
    "pave_meltable_area",
    "survey",
]
