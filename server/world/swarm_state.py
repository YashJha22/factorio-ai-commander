"""L3 多虚拟工程师集群状态账本（SwarmLedger）：严格贯彻 C5 玩家主权铁律与原子任务锁。"""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, Field

from server.core.utils import CommandError

VALID_ROLES: tuple[str, ...] = ("builder", "defender", "logistics", "explorer", "custom")
RoleName = Literal["builder", "defender", "logistics", "explorer", "custom"]

ROLE_DISPLAY_NAMES: dict[str, str] = {
    "builder": "建造工程师",
    "defender": "防御工程师",
    "logistics": "物流工程师",
    "explorer": "探索工程师",
    "custom": "专职工程师",
}


class SwarmSovereigntyError(CommandError):
    """违反 C5 玩家主权约束：未获玩家显式授权严禁静默自增虚拟工程师。"""


class EngineerSpec(BaseModel):
    """单个玩家显式授权的虚拟工程师档案。"""

    id: str
    role: RoleName
    task: str = ""
    zone: str | None = None
    area: tuple[float, float, float, float] | None = None
    surface: str = "nauvis"
    name: str = ""
    active: bool = True
    home: tuple[float, float] | None = None
    display_name: str = ""

    def contains_point(self, x: float, y: float) -> bool:
        if self.area is None:
            return True
        x0, y0, x1, y1 = self.area
        return x0 <= x <= x1 and y0 <= y <= y1

    def area_distance(self, x: float, y: float) -> float:
        if self.area is None:
            if self.home is not None:
                return math.hypot(x - self.home[0], y - self.home[1])
            return 0.0
        x0, y0, x1, y1 = self.area
        dx = max(x0 - x, 0.0, x - x1)
        dy = max(y0 - y, 0.0, y - y1)
        return math.hypot(dx, dy)


class SwarmLockRecord(BaseModel):
    """防抢单原子锁记录。"""

    task_key: str
    agent_id: str
    role: str = ""
    job_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SwarmLedgerState(BaseModel):
    """单一表面的虚拟工程师编组与任务锁持久化状态（并入 WorldSnapshot）。"""

    engineers: dict[str, EngineerSpec] = Field(default_factory=dict)
    locks: dict[str, SwarmLockRecord] = Field(default_factory=dict)
    player_authorized: bool = False
