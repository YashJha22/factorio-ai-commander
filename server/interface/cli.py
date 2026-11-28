"""L9 顶层完整 CLI 入口（`fai`）：组合 L0 运维命令（setup / doctor / pack-mod）与 L9 常驻 Agent（agent）。"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from server.core.cli import build_core_parser, setup_main
from server.interface.agent_loop import add_agent_arguments, run_agent_cli


def _cmd_agent(args: argparse.Namespace) -> int:
    return run_agent_cli(args)


def _register_agent_subcommand(sub: Any) -> None:
    agp = sub.add_parser(
        "agent",
        help="启动常驻自然语言 AI 队友（监听游戏内 @ai 聊天与事件告警，支持 OpenAI/DeepSeek/Claude/Gemini/Ollama）",
    )
    add_agent_arguments(agp)
    agp.set_defaults(func=_cmd_agent)


def build_parser() -> argparse.ArgumentParser:
    return build_core_parser(extra_subparsers=_register_agent_subcommand)


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    return int(args.func(args))


__all__ = ["build_parser", "main", "setup_main"]


if __name__ == "__main__":
    raise SystemExit(main())
