"""L0 基础层：配置加载、RCON 通信桥接、基础 CLI 运维与共享类型。

对可执行入口子模块（`rcon_client` / `cli`）采用 PEP 562 延迟导入，避免 `python -m server.core.rcon_client`
触发 `runpy` 的 `RuntimeWarning`。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from server.core.config import (
    SERVER_DIR,
    AgentSettings,
    BuildMode,
    RconSettings,
    Settings,
    Transport,
    WatchSettings,
    load_settings,
)
from server.core.utils import (
    Box,
    BridgeLike,
    CommandError,
    Tile,
    atomic_write_text,
    lua_list,
    mods_str,
)

if TYPE_CHECKING:
    from server.core import cli, rcon_client
    from server.core.rcon_client import (
        BridgeError,
        FactorioBridge,
        RconAuthError,
        RconConnection,
        RconError,
    )

_LAZY_SUBMODULES: frozenset[str] = frozenset({"cli", "rcon_client"})
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "BridgeError": ("server.core.rcon_client", "BridgeError"),
    "FactorioBridge": ("server.core.rcon_client", "FactorioBridge"),
    "RconAuthError": ("server.core.rcon_client", "RconAuthError"),
    "RconConnection": ("server.core.rcon_client", "RconConnection"),
    "RconError": ("server.core.rcon_client", "RconError"),
}

__all__ = [
    "SERVER_DIR",
    "AgentSettings",
    "BuildMode",
    "RconSettings",
    "Settings",
    "Transport",
    "WatchSettings",
    "load_settings",
    "BridgeError",
    "FactorioBridge",
    "RconAuthError",
    "RconConnection",
    "RconError",
    "Box",
    "BridgeLike",
    "CommandError",
    "Tile",
    "atomic_write_text",
    "lua_list",
    "mods_str",
]


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        mod_name, attr_name = _LAZY_EXPORTS[name]
        val = getattr(importlib.import_module(mod_name), attr_name)
        globals()[name] = val
        return val
    if name in _LAZY_SUBMODULES:
        mod = importlib.import_module(f"server.core.{name}")
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__) | set(_LAZY_SUBMODULES))
