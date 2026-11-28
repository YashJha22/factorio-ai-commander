"""L8 执行层共享类型与选址常量（server/execution/types.py）。"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel, Field

log = logging.getLogger("fai.execution")

PORT_CLEAR = 3       # 外部进料口外面要留几格陆地（送料带 / 管线从这里接进来）
PORT_REACH = 100     # 从进料口沿陆地走得出这么远才算接得出去
PORT_AREA = 0.15     # 进料口以南半个 PORT_REACH 范围里能走到的陆地占比下限
EAST_LOOK = 600      # 选总线原点时往东看多远有没有跨不过去的障碍
SLOT_BAND = 40       # 默认槽位行往南保留宽度


class PlaceResult(BaseModel):
    ok: bool
    module: str | None = None
    x: int | None = None
    job: int | None = None
    entities: int = 0
    removed: int = 0
    attempts: int = 0
    reserved: list[tuple[int, int]] = Field(default_factory=list)
    external: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    reason: str = ""
    missing: dict[str, int] | None = None
