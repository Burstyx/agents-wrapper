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
        cmd_preview = " ".join(adapter.default_cmd)
        print(f"  {name:<10} {adapter.display_name} [{adapter.transport}] (default: {cmd_preview})")
        modes = ", ".join(adapter.permission_modes)
        print(f"             Modes: {modes} (default: {adapter.default_permission_mode})")
        slash_names = ", ".join(c.name for c in adapter.commands)
        print(f"             Slash commands: {slash_names}\n")

    print("Wrapper commands (:prefix):")
    for cmd in WRAPPER_COMMANDS:
        print(f"  {cmd.name:<12} {cmd.description}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agwrap",
        description="Minimalist, multi-session terminal wrapper for Claude Code and Antigravity CLI (agy).",
    )
    parser.add_argument(
        "--cmd",
        type=str,
        default=None,
        help="Custom agent command to spawn (e.g. 'claude', 'agy').",
    )
    parser.add_argument(
        "--adapter",
        choices=list(ADAPTERS.keys()),
        default=None,
        help="Adapter profile for transport, modes, and slash commands (inferred from --cmd when omitted).",
    )
    parser.add_argument(
        "--transport",
        choices=["auto", "claude-stream", "agy-stream"],
        default="auto",
        help="Override agent transport protocol (default: auto based on adapter).",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="Optional model slug/alias forwarded to Claude Code or agy.",
    )
    parser.add_argument(
        "--permission-mode",
        type=str,
        default=None,
        help="Execution/permission mode (claude: default/acceptEdits/plan/auto/bypassPermissions; agy: auto/accept-edits/plan/default/bypassPermissions).",
    )
    parser.add_argument(
        "-c",
        "--continue",
        dest="continue_session",
        action="store_true",
        help="Continue the most recent conversation in the target workspace.",
    )
    parser.add_argument(
        "-r",
        "--resume",
        type=str,
        default=None,
        help="Resume a previous session/conversation by ID.",
    )
    parser.add_argument(
        "--effort",
        type=str,
        default=None,
        help="Reasoning effort level (low, medium, high, xhigh, max).",
    )
    parser.add_argument(
        "--sandbox",
        action="store_true",
        help="Enable OS terminal sandbox restrictions (for agy).",
    )
    parser.add_argument(
        "--debug-ndjson",
        type=Path,
        default=None,
        help="Log raw NDJSON stdin/stdout/stderr frames to a file for debugging.",
    )
    parser.add_argument(
        "--cwd",
        type=Path,
        default=None,
        help="Target workspace directory (defaults to current working directory).",
    )
    parser.add_argument(
        "--no-screensaver",
        action="store_true",
        help="Disable idle ASCII screensaver for this run.",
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

    screensaver_override = False if args.no_screensaver else None

    if args.cmd is None and args.adapter is None:
        app = AgWrapApp(
            cwd=cwd,
            transport_override=args.transport,
            model=args.model,
            permission_mode=args.permission_mode,
            continue_session=args.continue_session,
            resume_id=args.resume,
            effort=args.effort,
            sandbox=args.sandbox,
            debug_log=args.debug_ndjson,
            open_launcher=True,
            screensaver_enabled=screensaver_override,
        )
        app.run()
        return 0

    try:
        adapter, cmd = resolve_adapter(args.adapter, args.cmd)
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
        continue_session=args.continue_session,
        resume_id=args.resume,
        effort=args.effort,
        sandbox=args.sandbox,
        debug_log=args.debug_ndjson,
        open_launcher=False,
        screensaver_enabled=screensaver_override,
    )
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
