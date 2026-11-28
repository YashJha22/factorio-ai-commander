"""L0 基础设施共享类型、错误与工具函数（server/core/utils.py）。

严格位于 L0，仅依赖标准库与 pydantic，不依赖任何上层包。
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

Tile = tuple[int, int]

log = logging.getLogger("fai.core")


class BridgeLike(Protocol):
    """RCON / 离线假桥接统一调用契约。"""

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any: ...


class CommandError(RuntimeError):
    """面向调用方/Agent 的领域业务错误。"""


class Box(BaseModel):
    """世界整数格半开矩形区域 [x0, x1) × [y0, y1)。"""

    x0: int
    y0: int
    x1: int
    y1: int

    @property
    def width(self) -> int:
        return max(0, self.x1 - self.x0)

    @property
    def height(self) -> int:
        return max(0, self.y1 - self.y0)

    @property
    def center(self) -> tuple[float, float]:
        return ((self.x0 + self.x1) / 2.0, (self.y0 + self.y1) / 2.0)

    def overlaps(self, other: Box) -> bool:
        return self.x0 < other.x1 and other.x0 < self.x1 and self.y0 < other.y1 and other.y0 < self.y1

    def contains_tile(self, tile: Tile) -> bool:
        return self.x0 <= tile[0] < self.x1 and self.y0 <= tile[1] < self.y1

    def expanded(self, margin: int) -> Box:
        return Box(x0=self.x0 - margin, y0=self.y0 - margin, x1=self.x1 + margin, y1=self.y1 + margin)

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.x0, self.y0, self.x1, self.y1)

    @classmethod
    def from_tuple(cls, coords: tuple[int | float, int | float, int | float, int | float]) -> Box:
        return cls(x0=int(coords[0]), y0=int(coords[1]), x1=int(coords[2]), y1=int(coords[3]))


def lua_list(v: Any) -> list[Any]:
    """Lua 空表 `{}` 经 JSON 编解码后会变成 `{}`（dict）；非空数组是 list。这里统一归一成 list。"""
    return v if isinstance(v, list) else []


def mods_str(mods: list[str]) -> str:
    """["speed-module-2", "speed-module-2", ""] -> "2×speed-module-2"。"""
    counts: dict[str, int] = {}
    for m in mods:
        if m:
            counts[m] = counts.get(m, 0) + 1
    return "+".join(f"{n}×{m}" for m, n in counts.items()) or "-"


def atomic_write_text(path: Path, text: str) -> None:
    """原子落盘：写同目录临时文件（含进程与线程 ID 防并发冲突）后 `os.replace`，防中途崩溃损坏 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
