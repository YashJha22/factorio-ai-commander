"""L5 科研链规划编译器（ResearchCompiler）。"""

from __future__ import annotations

from server.core.utils import CommandError
from server.geometry.solver import SolverError
from server.geometry.templates.lab_chain import MAX_PACKS as LAB_MAX_PACKS
from server.planning.models import PlanContext, PlanError
from server.planning.production import Planner, compile_exec_units
from server.world import Plan


class ResearchCompiler:
    def compile_research(
        self,
        ctx: PlanContext,
        *,
        plan_id: str,
        tech_name: str,
        labs: int = 6,
    ) -> tuple[Plan, dict[str, float]]:
        t = ctx.tech.techs.get(tech_name)
        if t is None:
            raise CommandError(f"没有科技 {tech_name}")
        if t.researched:
            raise CommandError(f"{tech_name} 已经研究完了")
        if not t.ingredients or t.seconds <= 0:
            raise CommandError(f"{tech_name} 不用科技包（触发式科技）")
        if labs <= 0:
            raise CommandError("labs 要大于 0")
        rates = {p: labs * n / t.seconds for p, n in t.ingredients.items()}
        max_packs = 12 if ("biolab" in ctx.data.sa_machines and "biolab" in ctx.tech.enabled) else LAB_MAX_PACKS
        if len(rates) > max_packs:
            raise CommandError(f"{tech_name} 要 {len(rates)} 种科技包（{sorted(rates)}），研究中心链最多接 {max_packs} 种")
        try:
            plan = Planner(ctx).plan_research(rates, labs, tech_name, plan_id)
        except (PlanError, SolverError) as ex:
            raise CommandError(str(ex)) from ex
        hours = t.count * t.seconds / labs / 3600
        plan.warnings.insert(
            0,
            f"{tech_name}：{int(t.count)} 单位 × {t.seconds:g} 秒，{labs} 台研究中心约 {hours:.1f} 游戏小时；"
            f"每种包 {labs / t.seconds * max(t.ingredients.values()):.3g}/s",
        )
        if ctx.capability is not None:
            compile_exec_units(plan, ctx.capability)
        return plan, rates
