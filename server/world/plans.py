"""L3 统一计划与执行单元数据模型（Plan / PlanStep / ExecUnit / DeferredHook / PlanRecord）。

放在 L3 使 L5（planning）、L6（logistics）、L7（operations）与 L8（execution）都能严格单向共享同一套
可序列化执行契约，消除原架构中计划模型与执行引擎的双向耦合。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from server.rules.tech import ResearchPath
from server.world.swarm_state import RoleName

StepKind = Literal[
    "research", "power", "smelting", "steel", "circuit", "module", "labs", "external_lane", "mining", "raw_lane",
    "chem", "fluid", "upgrade", "modules", "beacons", "refinery", "fluidmod", "silo", "depot", "landing", "lab_chain",
    "solar", "uranium", "kovarex", "nuclear", "bus_export", "belt_link", "terrain", "defense", "fluid_tank",
    "sa_foundry", "sa_emp", "sa_biochamber", "sa_cryo", "sa_chem_fluid", "sa_scrap_recycler", "sa_ag_farm",
    "sa_biolab", "sa_captive_spawner", "vulcanus_acid_power", "heating_tower_power",
    "fulgora_lightning_power", "fusion_power",
    "bot_cell", "bot_mall", "high_beacon", "molten_smelter", "local_casting", "quality_upcycle",
]


class DeferredHook(BaseModel):
    """声明式完工钩子：例如铁路站台落成自动触发 `spawn_train_and_schedule`，平台枢纽落成触发 `draw_platform_ghosts`。"""

    hook_id: str
    on: str                                    # 触发条件，如 "station_built" / "hub_ready" / "power_ready" / "step_done"
    action: str                                # 钩子动作，如 "spawn_train_and_schedule" / "draw_platform_ghosts" / "link_power_grid"
    params: dict[str, Any] = Field(default_factory=dict)
    status: Literal["pending", "fired", "failed", "skipped"] = "pending"
    note: str = ""


class ExecUnit(BaseModel):
    """L8 ExecutionEngine 统一消费的原子施工/动作单元。"""

    unit_id: str
    kind: Literal["research", "terraform", "build_entities", "deconstruct_ai", "agent_task", "platform_op"]
    label: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    entities: list[dict[str, Any]] = Field(default_factory=list)
    barrier: bool = False                                       # 等待虚影/角色落成后再推进后续单元
    assigned_role: RoleName | None = None                       # 若玩家启用了多工程师集群，按角色派单
    on_complete_hooks: list[DeferredHook] = Field(default_factory=list)
    status: Literal["pending", "waiting_research", "submitted", "done", "failed", "skipped"] = "pending"
    job_id: int | None = None
    jobs: list[int] = Field(default_factory=list)
    note: str = ""


class PlanStep(BaseModel):
    """高层语义步骤（与既有规划/验证逻辑无缝衔接，可编译为一个或多个 ExecUnit）。"""

    id: str
    kind: StepKind
    title: str
    item: str | None = None
    rate: float = 0.0
    params: dict[str, Any] = Field(default_factory=dict)
    needs: list[str] = Field(default_factory=list)
    inputs: dict[str, float] = Field(default_factory=dict)
    outputs: dict[str, float] = Field(default_factory=dict)
    external: list[dict[str, Any]] = Field(default_factory=list)
    research: list[str] = Field(default_factory=list)
    entities: int = 0
    bom: dict[str, int] = Field(default_factory=dict)
    power_kw: float = 0.0
    warnings: list[str] = Field(default_factory=list)
    status: str = "pending"                                     # pending | waiting_research | submitted | done | failed | skipped
    job: int | None = None
    jobs: list[int] = Field(default_factory=list)
    module_id: str | None = None
    note: str = ""
    assigned_role: RoleName | None = None
    barrier: bool = False
    on_complete_hooks: list[DeferredHook] = Field(default_factory=list)


class Plan(BaseModel):
    """完整生产/研究/核电/防线/演进计划。"""

    id: str
    product: str
    rate: float
    tiers: dict[str, str] = Field(default_factory=dict)
    steps: list[PlanStep] = Field(default_factory=list)
    exec_units: list[ExecUnit] = Field(default_factory=list)
    pending_hooks: list[DeferredHook] = Field(default_factory=list)
    research: ResearchPath = Field(default_factory=ResearchPath)
    upgrades: list[dict[str, Any]] = Field(default_factory=list)
    bom: dict[str, int] = Field(default_factory=dict)
    power_kw: float = 0.0
    warnings: list[str] = Field(default_factory=list)
    district_id: str = "bus-main"

    def step(self, sid: str) -> PlanStep:
        for s in self.steps:
            if s.id == sid:
                return s
        raise KeyError(sid)

    def brief(self) -> dict[str, Any]:
        """给大模型看的精简版。"""
        out: dict[str, Any] = {
            "id": self.id,
            "product": self.product,
            "rate": self.rate,
            "tiers": self.tiers,
            "steps": [
                {
                    "id": s.id,
                    "kind": s.kind,
                    "title": s.title,
                    "status": s.status,
                    **({"ext": [f"{'+'.join(e['items'])}@{e['rate']:.2f}/s" for e in s.external]} if s.external else {}),
                    **({"research": s.research} if s.research else {}),
                    **({"job": s.job} if s.job is not None else {}),
                    **({"note": s.note} if s.note else {}),
                }
                for s in self.steps
            ],
            "research": {
                "techs": self.research.techs,
                "packs": {k: round(v) for k, v in self.research.packs.items()},
                "triggers": self.research.triggers,
                "unknown": self.research.unknown,
            },
            "upgrades": [{"tech": u["tech"], "next": u["next"]} for u in self.upgrades],
            "bom": self.bom,
            "power_mw": round(self.power_kw / 1000, 2),
            "warnings": self.warnings[:8],
        }
        if self.pending_hooks:
            pending = [h.model_dump() for h in self.pending_hooks if h.status == "pending"]
            if pending:
                out["pending_hooks"] = pending
        return out


class PlanRecord(BaseModel):
    """存放在 WorldSnapshot.plans 里的计划持久化记录。"""

    plan_id: str
    product: str
    rate: float = 0.0
    status: Literal["planned", "running", "done", "failed"] = "planned"
    plan: Plan
    pending_hooks: list[DeferredHook] = Field(default_factory=list)
