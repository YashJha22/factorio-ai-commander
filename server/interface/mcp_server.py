"""L9 MCP 服务（stdio）：完全从唯一 `ToolRegistry` 动态同源生成全部 14 个领域正交原语工具。

- 只有 stderr 可以打日志，stdout 是 MCP 协议通道；
- 禁止在此文件单独维护工具清单，全部由 `DEFAULT_REGISTRY.all_tools()` 自动注册；
- 串行锁保护写状态事务，确保 WorldStore 原子一致性。
"""

from __future__ import annotations

import inspect
import json
import logging
import sys
import threading
from typing import TYPE_CHECKING, Any

import anyio
from pydantic import BaseModel, ConfigDict

from server.core.config import load_settings
from server.core.utils import CommandError
from server.interface.registry import ToolDef, ToolRegistry
from server.interface.tools import DEFAULT_REGISTRY

if TYPE_CHECKING:
    from server.execution.runtime import FactoryRuntime

log = logging.getLogger("fai.mcp")

try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore[no-redef]

INSTRUCTIONS = """你是《异星工厂 2.1》（原版 + Space Age）的 AI 工程师队友，严格遵循公理化 14 原语工具工作流：
1. 用 world_observe 感知仪表盘/资源/已有工厂/地图标记/领地/能力档案，用 world_events 拉取游戏事件。
2. 需要切换星球或开辟独立固定边界领地时用 world_context；纯配比测算用 calc_ratio。
3. 复杂建造先用 plan_factory / plan_logistics / plan_defense / plan_terrain / space_ops 出方案，用 chat_player 告知玩家，再用 execute_plan 推进（自动处理 Barrier 与 DeferredHook）。
4. 存量工厂升级、插件、插件塔、余气与限速器统一走 evolve_factory 合同演进事务。
5. 零开局冷启动用 bootstrap_starter；多虚拟工程师必须由玩家显式授权后调用 manage_engineers。默认虚影零作弊、绝不拆玩家建筑。
6. 所有工具的 spec / params / options 均按分支白名单强校验（严格按各工具 Schema 传精确键名，未知键会立即报错并返回合法键清单，绝不静默吞参）。"""


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


class _LazyRuntime:
    """第一次工具调用时才连接游戏并启动事件监听。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rt: FactoryRuntime | None = None

    def get(self) -> FactoryRuntime:
        with self._lock:
            if self._rt is None:
                from server.execution.runtime import make_runtime

                rt = make_runtime(load_settings())
                if rt.watcher is not None:
                    rt.watcher.start()
                self._rt = rt
            return self._rt


LAZY = _LazyRuntime()
CALL_LOCK = threading.Lock()


def _make_mcp_tool_fn(tdef: ToolDef, registry: ToolRegistry) -> Any:
    """按 ToolDef.input_model 字段动态构造具名异步函数签名，供 FastMCP / MCPServer 自动生成精确 Schema。"""
    fields = tdef.input_model.model_fields
    params: list[inspect.Parameter] = []
    annotations: dict[str, Any] = {"return": str}
    for fname, finfo in fields.items():
        ann = finfo.annotation if finfo.annotation is not None else Any
        if finfo.is_required():
            annotations[fname] = ann
            params.append(inspect.Parameter(fname, inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=ann))
        else:
            if finfo.default_factory is not None:
                eff_ann: Any = ann | None if ann is not Any else Any
                default: Any = None
            else:
                eff_ann = ann
                default = finfo.default
            annotations[fname] = eff_ann
            params.append(
                inspect.Parameter(fname, inspect.Parameter.POSITIONAL_OR_KEYWORD, default=default, annotation=eff_ann)
            )

    async def _tool_impl(**kwargs: Any) -> str:
        # 过滤掉 default_factory 字段传入的 None，让 Pydantic 使用真实默认工厂
        cleaned = {
            k: v
            for k, v in kwargs.items()
            if not (v is None and fields[k].default_factory is not None)
        }

        def _call() -> str:
            try:
                with CALL_LOCK:
                    res = registry.dispatch(LAZY.get(), tdef.name, cleaned)
                    return _dump(res)
            except CommandError as ex:
                return _dump({"error": str(ex)})
            except Exception as ex:  # noqa: BLE001
                log.exception("MCP 工具 %s 调用失败", tdef.name)
                return _dump({"error": f"{type(ex).__name__}: {ex}"})

        return await anyio.to_thread.run_sync(_call)

    _tool_impl.__name__ = tdef.name
    _tool_impl.__doc__ = tdef.description
    _tool_impl.__annotations__ = annotations
    _tool_impl.__signature__ = inspect.Signature(parameters=params, return_annotation=str)  # type: ignore[attr-defined]
    return _tool_impl


def build_server(registry: ToolRegistry = DEFAULT_REGISTRY) -> Any:
    """从唯一 ToolRegistry 动态构建 MCP 服务器（零手工工具列表，且 100% 同源同步强类型子模型 Schema 与顶层 extra='forbid'）。"""
    mcp = _Server("factorio-ai-commander", instructions=INSTRUCTIONS)
    for tdef in registry.all_tools():
        mcp.tool(name=tdef.name, description=tdef.description)(_make_mcp_tool_fn(tdef, registry))
        tool_obj = mcp._tool_manager._tools.get(tdef.name)
        if tool_obj is None:
            continue
        if hasattr(tool_obj, "parameters"):
            tool_obj.parameters = tdef.parameters_schema(nullable_default_factories=True)
        # FastMCP/MCPServer 自动生成的 arg_model 默认 extra='ignore'，会静默丢弃顶层未知键
        # （例如 plan_factory(goal_type='production', spec={'product':'iron-plate'}, rate=15) 吞掉 rate）；
        # 为其包裹 extra='forbid'，彻底杜绝 MCP 通道的顶层静默吞参。
        fn_meta = getattr(tool_obj, "fn_metadata", None)
        arg_model = getattr(fn_meta, "arg_model", None)
        if fn_meta is not None and isinstance(arg_model, type) and issubclass(arg_model, BaseModel):
            strict_cfg = ConfigDict(**{**dict(arg_model.model_config), "extra": "forbid"})
            fn_meta.arg_model = type(arg_model.__name__, (arg_model,), {"model_config": strict_cfg})
    return mcp


def registered_tool_names(registry: ToolRegistry = DEFAULT_REGISTRY) -> list[str]:
    mcp = build_server(registry)
    return list(mcp._tool_manager._tools.keys())


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    build_server().run("stdio")


if __name__ == "__main__":
    main()
