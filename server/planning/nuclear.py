"""L5 核电链规划编译器（NuclearCompiler）。"""

from __future__ import annotations

from server.core.utils import CommandError
from server.geometry.solver import SolverError
from server.planning.models import PlanContext, PlanError
from server.planning.production import Planner, compile_exec_units
from server.world import Plan


class NuclearCompiler:
    def compile_nuclear(
        self,
        ctx: PlanContext,
        *,
        plan_id: str,
        target_mw: float = 160.0,
        reprocess: bool | None = None,
        smart_fuel: bool = False,
    ) -> Plan:
        try:
            plan = Planner(ctx).plan_nuclear(target_mw, plan_id, reprocess=reprocess, smart_fuel=smart_fuel)
        except (PlanError, SolverError) as ex:
            raise CommandError(str(ex)) from ex
        if ctx.capability is not None:
            compile_exec_units(plan, ctx.capability)
        return plan
