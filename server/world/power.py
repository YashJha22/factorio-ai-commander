"""L3 电网预算账本（PowerLedger）：按电网 ID 聚合发电装机与满载峰值负载，强制 95% 安全裕度不变式。"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field

from server.core.utils import CommandError

POWER_MARGIN_LIMIT = 0.95


class PowerInvariantError(CommandError):
    """违反电网 95% 装机安全裕度不变式。"""


class PowerNetworkRecord(BaseModel):
    """单张独立电网的装机与满载峰值负载账本。"""

    network_id: str = "main"
    installed_capacity_mw: float = 0.0
    peak_demand_mw: float = 0.0
    generators: dict[str, float] = Field(default_factory=dict)   # source_id -> MW
    loads: dict[str, float] = Field(default_factory=dict)        # module_id -> MW

    def recompute_totals(self, *, force_generators: bool = False, force_loads: bool = False) -> None:
        if self.generators or force_generators:
            self.installed_capacity_mw = round(sum(self.generators.values()), 6)
        if self.loads or force_loads:
            self.peak_demand_mw = round(sum(self.loads.values()), 6)

    @property
    def utilization(self) -> float:
        if self.installed_capacity_mw <= 0:
            return float("inf") if self.peak_demand_mw > 0 else 0.0
        return self.peak_demand_mw / self.installed_capacity_mw

    @property
    def headroom_mw(self) -> float:
        return self.installed_capacity_mw * POWER_MARGIN_LIMIT - self.peak_demand_mw


class PowerLedgerState(BaseModel):
    """单一表面的全部电网预算账本。"""

    networks: dict[str, PowerNetworkRecord] = Field(default_factory=dict)


class PowerLedger:
    """电网预算查询与 95% 安全裕度不变式校验器。"""

    def __init__(self, state: PowerLedgerState) -> None:
        self.state = state

    def network(self, network_id: str = "main") -> PowerNetworkRecord:
        return self.state.networks.get(network_id, PowerNetworkRecord(network_id=network_id))

    def total_capacity_mw(self, network_id: str | None = None) -> float:
        if network_id is not None:
            return self.network(network_id).installed_capacity_mw
        return sum(n.installed_capacity_mw for n in self.state.networks.values())

    def total_demand_mw(self, network_id: str | None = None) -> float:
        if network_id is not None:
            return self.network(network_id).peak_demand_mw
        return sum(n.peak_demand_mw for n in self.state.networks.values())

    def deficit_for_delta_mw(self, delta_mw: float, network_id: str = "main") -> float:
        """若增加 delta_mw 负载后会超出 95% 装机安全线，返回需要前置补建的最小装机缺口（MW）。"""
        net = self.network(network_id)
        projected = net.peak_demand_mw + max(0.0, delta_mw)
        needed_cap = projected / POWER_MARGIN_LIMIT if projected > 0 else 0.0
        return max(0.0, needed_cap - net.installed_capacity_mw)

    def assert_margin_ok(
        self,
        *,
        has_prerequisite_power_step: bool = False,
        allow_cold_start: bool = False,
        tol: float = 1e-6,
    ) -> None:
        """不变式三：含新增/升级负载后的满载需求 <= 95% 装机，除非事务中已包含前置补电步或冷启动豁免。"""
        for nid, net in self.state.networks.items():
            for gid, mw in net.generators.items():
                if not math.isfinite(mw) or mw < 0:
                    raise PowerInvariantError(f"电网 {nid} 发电单元 {gid} 功率非法（必须为非负有限数）：{mw} MW")
            for lid, mw in net.loads.items():
                if not math.isfinite(mw) or mw < 0:
                    raise PowerInvariantError(f"电网 {nid} 负载单元 {lid} 功率非法（必须为非负有限数）：{mw} MW")
            if (
                not math.isfinite(net.installed_capacity_mw)
                or not math.isfinite(net.peak_demand_mw)
                or net.installed_capacity_mw < 0
                or net.peak_demand_mw < 0
            ):
                raise PowerInvariantError(
                    f"电网 {nid} 数据非法：installed={net.installed_capacity_mw} MW, demand={net.peak_demand_mw} MW"
                )
            if net.peak_demand_mw <= tol:
                continue
            limit = net.installed_capacity_mw * POWER_MARGIN_LIMIT
            if net.peak_demand_mw > limit + tol:
                if has_prerequisite_power_step or (allow_cold_start and net.installed_capacity_mw <= tol):
                    continue
                raise PowerInvariantError(
                    f"电网 {nid} 欠容：满载需求 {net.peak_demand_mw:.2f} MW 超过装机 {net.installed_capacity_mw:.2f} MW "
                    f"的 95% 安全线（{limit:.2f} MW），请先补电或在计划中前置补电步骤"
                )
