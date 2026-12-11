"""Dynamic agwrap environment system prompt and Token Saver (Eco) instructions.

Keep this module updated whenever new user/agent-facing agwrap features are added
(e.g., new panes, environment variables, or collaboration workflows).
"""

from __future__ import annotations

from pathlib import Path

AGWRAP_ENV_VERSION = "2026-12-11"


def build_agwrap_system_prompt(
    *,
    adapter_name: str,
    checklist_path: Path | None = None,
    eco_mode: bool = False,
) -> str:
    """Build a compact, token-efficient system prompt describing the agwrap environment."""
    chk_hint = (
        f" or edit `{checklist_path}` (`AGWRAP_CHECKLIST_FILE`)"
        if checklist_path is not None
        else " or edit `AGWRAP_CHECKLIST_FILE`"
    )
    todo_tool = "TodoWrite/TaskCreate/TaskUpdate" if adapter_name == "claude" else "update_steps"
    lines = [
        f"[agwrap env v{AGWRAP_ENV_VERSION}]",
        "You are running inside agwrap (keyboard-first terminal wrapper).",
        f"- Shared Checklist (Ctrl+K): Use `{todo_tool}`{chk_hint} with Markdown checkboxes (`- [ ]`, `- [/]`, `- [x]`, `- [-]`); updates sync live with the user.",
        "- Diff & Review (Ctrl+D): User inspects Git diffs, stages/reverts hunks, and can send hunk review comments.",
        "- Workspace & UI: ALWAYS write complete file paths (e.g. `src/agwrap/ui/app.py` or full absolute paths, never abbreviated like `.../app.py` or bare filenames) so Ctrl+Click opens them in the fullscreen viewer; user can run `!shell` and `:commands` directly.",
    ]
    if eco_mode:
        lines.extend(
            [
                "",
                "[token-saver: ON]",
                "- Be maximally concise: skip preamble, filler, and restating the request.",
                "- Read targeted line ranges/slices instead of full files when possible; batch searches and shell commands.",
                "- Summarize edits tersely (file paths + key symbols) unless asked for full detail.",
            ]
        )
    return "\n".join(lines)
