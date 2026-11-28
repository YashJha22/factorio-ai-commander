"""L5 太空平台与地面补给站规划编译器（PlatformCompiler）：自动挂接 `DeferredHook(on='hub_ready', action='draw_platform_ghosts')`。"""

from __future__ import annotations

from typing import Any

from server.core.utils import CommandError
from server.geometry.templates.platform import (
    STARTER_PACK,
    check_platform,
    depot_bars,
    platform_layout,
    platform_power,
    rockets_for,
)
from server.geometry.templates.utilities import ROCKET_PARTS
from server.planning.models import PlanContext, PlanError
from server.planning.production import Planner, compile_exec_units
from server.world import DeferredHook, Plan


class PlatformCompiler:
    """编译太空平台地面补给站与着陆台计划，并声明枢纽完工自动画虚影的 DeferredHook。"""

    def compile_platform(
        self,
        ctx: PlanContext,
        *,
        plan_id: str,
        layout: str = "basic",
        horizon_s: float = 3600.0,
        robots: int = 10,
        landing_exports: dict[str, float] | None = None,
        platform_name: str = "AI 平台 1",
    ) -> tuple[Plan, dict[str, int], int]:
        try:
            lay = platform_layout(layout, ctx.data)
        except ValueError as ex:
            raise CommandError(str(ex)) from ex
        errs = check_platform(lay, ctx.data)
        if errs:
            raise CommandError(f"平台布局 {layout} 离线检查不过：{errs[:5]}")
        if horizon_s <= 0 or robots < 0:
            raise CommandError("horizon_s 要大于 0，robots 不能小于 0")
        bill = lay.bill(ctx.data)
        bill[STARTER_PACK] = 1
        cargo = {it: max(n / horizon_s, 1e-4) for it, n in bill.items()}
        try:
            plan = Planner(ctx).plan_depot(
                cargo,
                robots,
                depot_bars(bill),
                plan_id,
                landing=landing_exports or {},
                counts=bill,
            )
        except PlanError as ex:
            raise CommandError(str(ex)) from ex

        use_kw, gen_kw = platform_power(lay)
        if use_kw > gen_kw:
            plan.warnings.append(
                f"平台满载耗电约 {use_kw:.0f} kW，太阳能约 {gen_kw:.0f} kW：满载时会降速，平时粉碎机多数在等料"
            )
        rockets = rockets_for(bill)
        plan.product = f"platform:{layout}"
        plan.warnings.extend([
            f"平台 {layout} 要送上去：{bill}，约 {rockets} 枚火箭（发射井需攒够 {rockets * ROCKET_PARTS} 个火箭零件）",
        ])
        # 声明式完工钩子：平台枢纽落成后由 L8 ExecutionEngine 自动触发画平台虚影
        plan.pending_hooks.append(
            DeferredHook(
                hook_id=f"{plan_id}:hub_ready",
                on="hub_ready",
                action="draw_platform_ghosts",
                params={"name": platform_name, "layout": layout, "planet": ctx.surface},
            )
        )
        if ctx.capability is not None:
            compile_exec_units(plan, ctx.capability)
        return plan, bill, rockets
