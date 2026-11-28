"""L9 统一接口层：唯一 14 工具 ToolRegistry、同源 MCPServer、常驻 AgentLoop 与顶层 CLI。

采用 PEP 562 延迟导入（`__getattr__`），避免 `python -m server.interface.mcp_server` /
`agent_loop` / `cli` 执行时触发 `runpy` 的 `RuntimeWarning`，同时完整保留所有包级导出。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from server.interface import agent_loop, cli, mcp_server, registry, tools
    from server.interface.agent_loop import (
        SYSTEM_PROMPT,
        AgentSession,
        AnthropicAdapter,
        GeminiAdapter,
        LLMResponse,
        OpenAIAdapter,
        ResolvedLLM,
        ToolCall,
        ToolDispatcher,
        ToolSpec,
        UrllibTransport,
        format_events_prompt,
        load_tool_specs,
        make_adapter,
        resolve_llm_config,
    )
    from server.interface.mcp_server import INSTRUCTIONS, build_server, registered_tool_names
    from server.interface.registry import ToolDef, ToolRegistry
    from server.interface.tools import DEFAULT_REGISTRY, build_default_registry

_SUBMODULES: frozenset[str] = frozenset({"agent_loop", "cli", "mcp_server", "registry", "tools"})

_EXPORTS: dict[str, tuple[str, str]] = {
    "SYSTEM_PROMPT": ("server.interface.agent_loop", "SYSTEM_PROMPT"),
    "AgentSession": ("server.interface.agent_loop", "AgentSession"),
    "AnthropicAdapter": ("server.interface.agent_loop", "AnthropicAdapter"),
    "GeminiAdapter": ("server.interface.agent_loop", "GeminiAdapter"),
    "LLMResponse": ("server.interface.agent_loop", "LLMResponse"),
    "OpenAIAdapter": ("server.interface.agent_loop", "OpenAIAdapter"),
    "ResolvedLLM": ("server.interface.agent_loop", "ResolvedLLM"),
    "ToolCall": ("server.interface.agent_loop", "ToolCall"),
    "ToolDispatcher": ("server.interface.agent_loop", "ToolDispatcher"),
    "ToolSpec": ("server.interface.agent_loop", "ToolSpec"),
    "UrllibTransport": ("server.interface.agent_loop", "UrllibTransport"),
    "format_events_prompt": ("server.interface.agent_loop", "format_events_prompt"),
    "load_tool_specs": ("server.interface.agent_loop", "load_tool_specs"),
    "make_adapter": ("server.interface.agent_loop", "make_adapter"),
    "resolve_llm_config": ("server.interface.agent_loop", "resolve_llm_config"),
    "INSTRUCTIONS": ("server.interface.mcp_server", "INSTRUCTIONS"),
    "build_server": ("server.interface.mcp_server", "build_server"),
    "registered_tool_names": ("server.interface.mcp_server", "registered_tool_names"),
    "ToolDef": ("server.interface.registry", "ToolDef"),
    "ToolRegistry": ("server.interface.registry", "ToolRegistry"),
    "DEFAULT_REGISTRY": ("server.interface.tools", "DEFAULT_REGISTRY"),
    "build_default_registry": ("server.interface.tools", "build_default_registry"),
}

__all__ = list(_EXPORTS)


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        mod_name, attr_name = _EXPORTS[name]
        val = getattr(importlib.import_module(mod_name), attr_name)
        globals()[name] = val
        return val
    if name in _SUBMODULES:
        mod = importlib.import_module(f"server.interface.{name}")
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__) | set(_SUBMODULES))
