"""L5 核心生产规划器与领地计划编译器（Planner / make_plan / DistrictPlanner）。"""

from __future__ import annotations

from server.perception.capability import CapabilityProfile
from server.planning.core import _CoreMixin
from server.planning.logistics_steps import _LogisticsMixin
from server.planning.models import PlanContext
from server.planning.space_age import _SpaceAgeMixin
from server.planning.vanilla import _VanillaMixin
from server.planning.workflows import _WorkflowsMixin
from server.world import ExecUnit, FlowContract, Plan, PlanStep


class Planner(_WorkflowsMixin, _SpaceAgeMixin, _LogisticsMixin, _VanillaMixin, _CoreMixin):
    """自动规划器：按“研究 → 电力 → 冶炼 → 中间品 → 目标产线”编排全链建造计划。"""


def make_plan(ctx: PlanContext, product: str, rate: float, plan_id: str = "p1", labs: int = 0) -> Plan:
    plan = Planner(ctx).plan(product, rate, plan_id, labs)
    # 若提供了 L2 CapabilityProfile，自动编译 ExecUnit 序列与 barrier 标志（不直接比较 build_mode 字符串）
    if ctx.capability is not None:
        compile_exec_units(plan, ctx.capability)
    return plan


def compile_exec_units(plan: Plan, cap: CapabilityProfile) -> list[ExecUnit]:
    """将高层 PlanStep 编译为 L8 ExecutionEngine 统一执行的有序 ExecUnit 列表（仅读取 CapabilityProfile 布尔标志）。"""
    units: list[ExecUnit] = []
    for step in plan.steps:
        unit_kind = _step_kind_to_unit_kind(step.kind)
        role = _role_for_step(step.kind)
        step.assigned_role = role
        step.barrier = cap.requires_step_sync_barrier and unit_kind in ("terraform", "build_entities", "deconstruct_ai")
        units.append(
            ExecUnit(
                unit_id=f"{plan.id}:{step.id}",
                kind=unit_kind,  # type: ignore[arg-type]
                label=step.title,
                params={"step_id": step.id, "step_kind": step.kind, **step.params},
                barrier=step.barrier,
                assigned_role=role,
                on_complete_hooks=list(step.on_complete_hooks),
                status=step.status if step.status in ("pending", "waiting_research", "submitted", "done", "failed", "skipped") else "pending",  # type: ignore[arg-type]
                job_id=step.job,
                jobs=list(step.jobs),
                note=step.note,
            )
        )
    plan.exec_units = units
    return units


def derive_flow_contracts(plan: Plan, cap: CapabilityProfile | None = None) -> list[FlowContract]:
    """从计划步骤派生待登记的 FlowContract 列表：仅在实际配置限速/定额器时标记 meter_enforced=True。"""
    contracts: list[FlowContract] = []
    meters_ok = cap.can_use_circuit_meters if cap is not None else True
    for step in plan.steps:
        if not step.item or step.rate <= 0:
            continue
        if step.kind in ("research", "power", "mining", "fluid", "belt_link", "terrain", "defense"):
            continue
        meter_rate_val = step.params.get("_meter_rate")
        contract_rate = float(meter_rate_val) if meter_rate_val is not None and float(meter_rate_val) > 0 else float(step.rate)
        raw_cap = float(step.outputs.get(step.item, contract_rate) or contract_rate)
        cap_rate = max(contract_rate, raw_cap)
        has_real_meter = (
            meters_ok
            and not bool(step.params.get("_no_meter"))
            and (
                (meter_rate_val is not None and float(meter_rate_val) > 0)
                or bool(step.params.get("_quota"))
            )
        )
        contracts.append(
            FlowContract(
                contract_id=f"{plan.id}:{step.id}:{step.item}",
                producer_module=step.module_id or step.id,
                consumer_target="depot_quota" if step.params.get("_quota") else "bus_public",
                item=step.item,
                contract_rate=contract_rate,
                machine_capacity=cap_rate,
                meter_enforced=has_real_meter,
                quota_limit=int(step.params["_quota"]) if step.params.get("_quota") else None,
                district_id=plan.district_id,
                direction="supply",
            )
        )
    return contracts


def _step_kind_to_unit_kind(step_kind: str) -> str:
    if step_kind == "research":
        return "research"
    if step_kind == "terrain":
        return "terraform"
    if step_kind in ("silo", "depot", "landing"):
        return "build_entities"
    return "build_entities"


def _role_for_step(step_kind: str) -> str:
    if step_kind == "defense":
        return "defender"
    if step_kind in ("mining", "fluid", "belt_link"):
        return "logistics"
    return "builder"


class DistrictPlanner:
    """L5 统一领地规划门面（消费 L2 CapabilityProfile，输出 Plan + ExecUnits + FlowContracts）。"""

    def plan_production(
        self,
        ctx: PlanContext,
        product: str,
        rate: float,
        plan_id: str = "p1",
        labs: int = 0,
    ) -> tuple[Plan, list[FlowContract]]:
        plan = make_plan(ctx, product, rate, plan_id, labs)
        contracts = derive_flow_contracts(plan, ctx.capability)
        return plan, contracts
