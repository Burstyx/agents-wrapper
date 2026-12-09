"""CLI entrypoint for agwrap."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from agwrap import __version__
from agwrap.adapters import ADAPTERS, WRAPPER_COMMANDS, resolve_adapter
from agwrap.ui.app import AgWrapApp


def _print_adapters() -> None:
    print("Available agwrap adapters:\n")
    for name, adapter in ADAPTERS.items():
        cmd_preview = " ".join(adapter.default_cmd) if name != "mock" else "python -m agwrap.mock_agent --stream-json"
        print(f"  {name:<10} {adapter.display_name} [{adapter.transport}] (default: {cmd_preview})")
        slash_names = ", ".join(c.name for c in adapter.commands)
        print(f"             Slash commands: {slash_names}\n")

    print("Wrapper commands (:prefix):")
    for cmd in WRAPPER_COMMANDS:
        print(f"  {cmd.name:<12} {cmd.description}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agwrap",
        description="Minimalist, multi-session terminal wrapper for Claude Code, Antigravity CLI, and other agents.",
    )
    parser.add_argument(
        "--cmd",
        type=str,
        default=None,
        help="Custom agent command to spawn (e.g. 'claude', 'agy', 'aider --no-auto-commits').",
    )
    parser.add_argument(
        "--adapter",
        choices=list(ADAPTERS.keys()),
        default=None,
        help="Adapter profile for transport, slash commands, and hints (inferred from --cmd when omitted).",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Start immediately with the built-in zero-token Mock Agent (skipping the launcher).",
    )
    parser.add_argument(
        "--transport",
        choices=["auto", "pty", "claude-stream", "agy-stream", "mock-stream"],
        default="auto",
        help="Override agent transport protocol (default: auto based on adapter).",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="Optional model slug/alias forwarded to supported agents (claude, agy).",
    )
    parser.add_argument(
        "--permission-mode",
        type=str,
        default=None,
        help="Optional permission mode forwarded to supported agents (e.g. auto, acceptEdits, plan, bypassPermissions).",
    )
    parser.add_argument(
        "--cwd",
        type=Path,
        default=None,
        help="Target workspace directory (defaults to current working directory).",
    )
    parser.add_argument(
        "--list-adapters",
        action="store_true",
        help="List built-in agent adapters and wrapper commands, then exit.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_adapters:
        _print_adapters()
        return 0

    cwd = (args.cwd or Path(os.getcwd())).expanduser().resolve()
    if not cwd.exists() or not cwd.is_dir():
        print(f"Error: --cwd path is not an existing directory: {cwd}", file=sys.stderr)
        return 2

    if args.cmd is None and args.adapter is None and not args.demo:
        app = AgWrapApp(
            cwd=cwd,
            transport_override=args.transport,
            model=args.model,
            permission_mode=args.permission_mode,
            open_launcher=True,
        )
        app.run()
        return 0

    target_adapter = args.adapter or ("mock" if args.demo and args.cmd is None else None)
    try:
        adapter, cmd = resolve_adapter(target_adapter, args.cmd)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    app = AgWrapApp(
        adapter=adapter,
        cmd=cmd,
        cwd=cwd,
        transport_override=args.transport,
        model=args.model,
        permission_mode=args.permission_mode,
        open_launcher=False,
    )
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
