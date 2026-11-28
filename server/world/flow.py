"""L3 流率合同账本（FlowLedger）：模块产率合同、限速器强制隔离与定额追踪。

解决原架构中「升级/加插件后上游吃光共享车道、下游饿断」的产能耦合问题：
- 任何产线/演进变更必须通过合同更新；
- 当机器理论满速超过合同承诺速率 1.15 倍且具备电路能力时，强制 `meter_enforced=True`。
"""

from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, Field

from server.core.utils import CommandError

METER_OVERCAPACITY_RATIO = 1.15


class FlowInvariantError(CommandError):
    """违反流率合同均衡或超容无限速器隔离不变式。"""


class FlowContract(BaseModel):
    """单条产率/消费合同记录。"""

    contract_id: str
    producer_module: str
    consumer_target: str                   # 具体模块 ID、"bus_public" 或 "depot_quota"
    item: str
    contract_rate: float                   # 合同承诺速率（/s）
    machine_capacity: float                # 机器理论满速（随档位/插件/塔更新）
    meter_enforced: bool = False           # 若 machine_capacity > 1.15 * contract_rate 且支持电路则强制 True
    quota_limit: int | None = None         # 定额放行上限（太空平台补给站）
    quota_delivered: int = 0
    district_id: str = "bus-main"
    direction: Literal["supply", "consume"] = "supply"  # "supply"（供入）| "consume"（从 bus_public 消费）


class FlowLedgerState(BaseModel):
    """单一表面的流率合同持久化状态。"""

    contracts: dict[str, FlowContract] = Field(default_factory=dict)
    can_use_circuit_meters: bool = True


class FlowLedger:
    """流率合同只读查询与不变式校验器。"""

    def __init__(self, state: FlowLedgerState) -> None:
        self.state = state

    def supply_rate(self, item: str, district_id: str | None = None, *, public_only: bool = True) -> float:
        return sum(
            c.contract_rate
            for c in self.state.contracts.values()
            if c.item == item
            and c.direction == "supply"
            and c.quota_limit is None
            and (not public_only or c.consumer_target == "bus_public")
            and (district_id is None or c.district_id == district_id)
        )

    def demand_rate(self, item: str, district_id: str | None = None, *, public_only: bool = True) -> float:
        return sum(
            c.contract_rate
            for c in self.state.contracts.values()
            if c.item == item
            and c.direction == "consume"
            and (not public_only or c.producer_module == "bus_public")
            and (district_id is None or c.district_id == district_id)
        )

    def spare_rate(self, item: str, district_id: str | None = None) -> float:
        return max(0.0, self.supply_rate(item, district_id, public_only=True) - self.demand_rate(item, district_id, public_only=True))

    def quota_contracts(self) -> list[FlowContract]:
        return [c for c in self.state.contracts.values() if c.quota_limit is not None]

    def contracts_needing_meter(self, can_use_circuit_meters: bool | None = None, *, tol: float = 1e-3) -> list[FlowContract]:
        meters_ok = self.state.can_use_circuit_meters if can_use_circuit_meters is None else can_use_circuit_meters
        if not meters_ok:
            return []
        out: list[FlowContract] = []
        for c in self.state.contracts.values():
            if (
                c.contract_rate > 0
                and c.machine_capacity > METER_OVERCAPACITY_RATIO * c.contract_rate + tol
                and not c.meter_enforced
            ):
                out.append(c)
        return out

    def assert_contracts_balanced(self, *, can_use_circuit_meters: bool | None = None, tol: float = 1e-3) -> None:
        """不变式二：
        1. 所有合同产率与产能非负，且合同承诺速率不得超过机器理论满速（contract_rate <= machine_capacity + tol）；
        2. 定额合同满足 0 <= quota_delivered <= quota_limit；
        3. 具备电路能力时，凡机器理论满速 > 1.15 × 合同速率的合同必须强制 `meter_enforced=True`（防超契约截料）；
        4. 同一领地内从公共总线消费的总合同速率不得超过已承诺的公共总线供给速率。
        """
        meters_ok = self.state.can_use_circuit_meters if can_use_circuit_meters is None else can_use_circuit_meters
        pub_supply: dict[tuple[str, str], float] = {}
        pub_demand: dict[tuple[str, str], float] = {}

        for cid, c in self.state.contracts.items():
            if (
                not math.isfinite(c.contract_rate)
                or not math.isfinite(c.machine_capacity)
                or c.contract_rate < 0
                or c.machine_capacity < 0
            ):
                raise FlowInvariantError(
                    f"流率合同 {cid} 存在非法速率（必须为非负有限数）：rate={c.contract_rate}, cap={c.machine_capacity}"
                )
            if c.contract_rate > c.machine_capacity + tol:
                raise FlowInvariantError(
                    f"流率合同 {cid}（{c.producer_module} -> {c.item}）合同承诺速率 {c.contract_rate:.3g}/s "
                    f"超过机器理论满速 {c.machine_capacity:.3g}/s"
                )
            if c.quota_delivered < 0:
                raise FlowInvariantError(f"流率合同 {cid} 已交付定额不能为负：{c.quota_delivered}")
            if c.quota_limit is not None:
                if c.quota_limit < 0:
                    raise FlowInvariantError(f"流率合同 {cid} 定额上限不能为负：{c.quota_limit}")
                if c.quota_delivered > c.quota_limit:
                    raise FlowInvariantError(
                        f"流率合同 {cid} 已交付定额 {c.quota_delivered} 超过定额上限 {c.quota_limit}"
                    )
            if (
                meters_ok
                and c.contract_rate > 0
                and c.machine_capacity > METER_OVERCAPACITY_RATIO * c.contract_rate + tol
                and not c.meter_enforced
            ):
                raise FlowInvariantError(
                    f"流率合同 {cid}（{c.producer_module} -> {c.item}）机器满速 {c.machine_capacity:.3g}/s "
                    f"超过合同速率 {c.contract_rate:.3g}/s 的 1.15 倍，且未启用限速器（meter_enforced=False），"
                    "会截断下游共线物料"
                )
            key = (c.district_id, c.item)
            if c.direction == "supply" and c.consumer_target == "bus_public" and c.quota_limit is None:
                pub_supply[key] = pub_supply.get(key, 0.0) + c.contract_rate
            elif c.direction == "consume" and c.producer_module == "bus_public":
                pub_demand[key] = pub_demand.get(key, 0.0) + c.contract_rate

        for (did, item), dem in pub_demand.items():
            sup = pub_supply.get((did, item), 0.0)
            if dem > sup + tol:
                raise FlowInvariantError(
                    f"领地 {did} 物品 {item} 流率失衡：公共总线消费合同 {dem:.3g}/s 超过供给合同 {sup:.3g}/s"
                )
