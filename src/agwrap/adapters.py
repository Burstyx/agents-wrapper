"""Agent adapter registry and command definitions for agwrap."""

from __future__ import annotations

import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class AgentCommand:
    """Represents a slash command (agent) or colon command (wrapper)."""

    name: str
    description: str
    takes_args: bool = False
    arg_hint: str = ""


@dataclass(frozen=True)
class AgentAdapter:
    """Describes how agwrap launches and controls a background CLI agent."""

    name: str
    display_name: str
    default_cmd: list[str]
    commands: list[AgentCommand] = field(default_factory=list)
    transport: str = "claude-stream"
    permission_modes: tuple[str, ...] = ()
    default_permission_mode: str = "default"
    file_change_keywords: tuple[str, ...] = (
        "modified",
        "created",
        "updated",
        "wrote",
        "patched",
        "deleted",
    )

    def detect_file_change_hint(self, line: str) -> bool:
        """Return True when an output line hints that files were modified."""
        lower = line.lower()
        return any(kw in lower for kw in self.file_change_keywords)


ADAPTERS: dict[str, AgentAdapter] = {
    "claude": AgentAdapter(
        name="claude",
        display_name="Claude Code",
        default_cmd=["claude"],
        transport="claude-stream",
        permission_modes=("default", "acceptEdits", "plan", "auto", "bypassPermissions"),
        default_permission_mode="default",
        commands=[
            AgentCommand("/help", "Show Claude Code help"),
            AgentCommand("/clear", "Clear conversation and start fresh"),
            AgentCommand("/compact", "Compact conversation context", takes_args=True, arg_hint="[instructions]"),
            AgentCommand("/cost", "Show token & cost usage"),
            AgentCommand("/context", "Inspect current context usage"),
            AgentCommand("/model", "Switch or view model", takes_args=True, arg_hint="<model>"),
            AgentCommand("/mode", "Switch permission mode", takes_args=True, arg_hint="[mode]"),
            AgentCommand("/effort", "Set reasoning effort", takes_args=True, arg_hint="[level]"),
            AgentCommand("/plan", "Enter or outline a plan", takes_args=True, arg_hint="[task]"),
            AgentCommand("/review", "Ask Claude to review changes"),
            AgentCommand("/usage", "Show visual quota & session usage card"),
            AgentCommand("/resume", "Open Resume modal or resume conversation by ID", takes_args=True, arg_hint="[id]"),
            AgentCommand("/rename", "Rename active session", takes_args=True, arg_hint="<title>"),
            AgentCommand("/status", "Show session & account status"),
        ],
    ),
    "agy": AgentAdapter(
        name="agy",
        display_name="Antigravity CLI (agy)",
        default_cmd=["agy"],
        transport="agy-stream",
        permission_modes=("auto", "accept-edits", "plan", "default", "bypassPermissions"),
        default_permission_mode="auto",
        commands=[
            AgentCommand("/plan", "Create a step-by-step plan", takes_args=True, arg_hint="<task>"),
            AgentCommand("/compact", "Compact conversation context", takes_args=True, arg_hint="[msg]"),
            AgentCommand("/boost", "Enable deep reasoning for a prompt", takes_args=True, arg_hint="<task>"),
            AgentCommand("/grill-me", "Interactive interview to resolve design decisions", takes_args=True, arg_hint="[topic]"),
            AgentCommand("/goal", "Execute an autonomous goal", takes_args=True, arg_hint="<goal>"),
            AgentCommand("/btw", "Ask a quick side question", takes_args=True, arg_hint="<question>"),
            AgentCommand("/learn", "Capture learnings into skills/rules", takes_args=True, arg_hint="[topic]"),
            AgentCommand("/swarm", "Coordinate parallel worker agents", takes_args=True, arg_hint="<task>"),
            AgentCommand("/teamwork", "Run multi-agent project team", takes_args=True, arg_hint="<task>"),
            AgentCommand("/browser", "Use browser automation", takes_args=True, arg_hint="<task>"),
            AgentCommand("/clear", "Clear conversation and start fresh"),
            AgentCommand("/model", "Switch model (or list available models)", takes_args=True, arg_hint="[model]"),
            AgentCommand("/mode", "Switch execution mode", takes_args=True, arg_hint="[mode]"),
            AgentCommand("/effort", "Set reasoning effort", takes_args=True, arg_hint="[level]"),
            AgentCommand("/models", "List available Antigravity model slugs (sidecar)"),
            AgentCommand("/usage", "Show visual quota & usage card (sidecar)"),
            AgentCommand("/credits", "Show AI credits balance (sidecar)"),
            AgentCommand("/agents", "List configured subagents (sidecar)"),
            AgentCommand("/conversations", "List saved conversations (sidecar)"),
            AgentCommand("/resume", "Open Resume modal or resume conversation by ID", takes_args=True, arg_hint="[id]"),
            AgentCommand("/rename", "Rename active session", takes_args=True, arg_hint="<title>"),
            AgentCommand("/changelog", "Show Antigravity CLI changelog (sidecar)"),
        ],
    ),
}

WRAPPER_COMMANDS: list[AgentCommand] = [
    AgentCommand(":help", "Show wrapper & agent commands in the stream"),
    AgentCommand(":new", "Open Agent Launcher to start a new parallel session (Ctrl+N)"),
    AgentCommand(":close", "Close the active session and stop its process"),
    AgentCommand(":rename", "Rename active session", takes_args=True, arg_hint="<title>"),
    AgentCommand(":done", "Toggle completed (done) status on active session"),
    AgentCommand(":worktree", "Manage session Git worktree (status/list/merge/remove)", takes_args=True, arg_hint="[status|list|merge|remove]"),
    AgentCommand(":notify", "Configure native terminal notifications (on/off/toggle/status/test)", takes_args=True, arg_hint="[on|off|toggle|status|test]"),
    AgentCommand(":sessions", "Open parallel sessions modal (Ctrl+S)"),
    AgentCommand(":thought", "Expand/collapse the agent thought trail (Ctrl+T)"),
    AgentCommand(":tools", "Inspect full tool call outputs (Ctrl+O)"),
    AgentCommand(":usage", "Show visual quota & session usage card"),
    AgentCommand(":copy", "Copy last assistant response (or ':copy code' for last code block)", takes_args=True, arg_hint="[code]"),
    AgentCommand(":view", "Open a workspace file in fullscreen syntax viewer (or Ctrl+Click path)", takes_args=True, arg_hint="<path>"),
    AgentCommand(":sh", "Run a local shell command (or prefix with !<cmd>)", takes_args=True, arg_hint="<command>"),
    AgentCommand(":model", "Switch active model", takes_args=True, arg_hint="<slug>"),
    AgentCommand(":mode", "Switch permission mode (Shift+Tab)", takes_args=True, arg_hint="[mode]"),
    AgentCommand(":resume", "Open Resume modal (Ctrl+R) or resume by ID", takes_args=True, arg_hint="[id]"),
    AgentCommand(":queue", "Show or clear queued prompts", takes_args=True, arg_hint="[clear]"),
    AgentCommand(":refresh", "Force refresh Git status and diffs"),
    AgentCommand(":stage", "Stage the currently selected file"),
    AgentCommand(":unstage", "Unstage the currently selected file"),
    AgentCommand(":revert", "Revert/delete the currently selected file (with confirm)"),
    AgentCommand(":commit", "Validate diff and commit changes directly or via agent", takes_args=True, arg_hint="[message]"),
    AgentCommand(":push", "Validate diff, commit and push changes (P in diff)", takes_args=True, arg_hint="[message]"),
    AgentCommand(":restart", "Restart the active agent process"),
    AgentCommand(":stop", "Stop the active agent process"),
    AgentCommand(":start", "Start the active agent process if stopped"),
    AgentCommand(":interrupt", "Interrupt active turn (Ctrl+X)"),
    AgentCommand(":clear", "Clear the active session stream output"),
    AgentCommand(":diff", "Cycle diff layout (split / fullscreen / off)", takes_args=True, arg_hint="[full|split|off]"),
    AgentCommand(":checklist", "Toggle shared Checklist drawer (Ctrl+K)", takes_args=True, arg_hint="[full|split|off|add|send]"),
    AgentCommand(":eco", "Toggle Token Saver (Eco) mode (on/off/toggle)", takes_args=True, arg_hint="[on|off|toggle]"),
    AgentCommand(":screensaver", "Launch or configure ASCII screensaver (on/off/sec/scene)", takes_args=True, arg_hint="[on|off|sec|scene]"),
    AgentCommand(":quit", "Stop all agents cleanly and exit agwrap"),
]


def detect_installed_adapters() -> dict[str, bool]:
    """Return availability per adapter name based on PATH inspection."""
    availability: dict[str, bool] = {}
    for name, adapter in ADAPTERS.items():
        if adapter.default_cmd:
            availability[name] = shutil.which(adapter.default_cmd[0]) is not None
        else:
            availability[name] = False
    return availability


def _infer_adapter_from_cmd(cmd: list[str]) -> str | None:
    if not cmd:
        return None
    binary = Path(cmd[0]).name.lower()
    for candidate in ("claude", "agy"):
        if candidate in binary:
            return candidate
    return None


def resolve_adapter(
    adapter_name: str | None,
    custom_cmd: str | None,
) -> tuple[AgentAdapter, list[str]]:
    """Resolve the active AgentAdapter and concrete command argv list."""
    if custom_cmd:
        cmd = shlex.split(custom_cmd)
        if not cmd:
            raise ValueError("--cmd cannot be empty")
        chosen_name = adapter_name or _infer_adapter_from_cmd(cmd)
        if chosen_name is None or chosen_name not in ADAPTERS:
            raise ValueError(
                "Only 'claude' and 'agy' adapters are supported; pass --adapter claude|agy with --cmd."
            )
        return ADAPTERS[chosen_name], cmd

    if adapter_name is None:
        installed = detect_installed_adapters()
        chosen_name = next((n for n in ("claude", "agy") if installed.get(n)), "claude")
    else:
        chosen_name = adapter_name

    adapter = ADAPTERS.get(chosen_name)
    if adapter is None:
        raise ValueError(
            f"Unknown adapter '{chosen_name}'. Available: {', '.join(ADAPTERS)}"
        )
    return adapter, list(adapter.default_cmd)


@dataclass(frozen=True)
class PermissionModeInfo:
    """Human-friendly metadata for an agent execution/permission mode."""

    slug: str
    label: str
    badge: str
    icon: str
    description: str
    style: str = "#a1a1aa"
    dangerous: bool = False


PERMISSION_MODE_CATALOG: dict[str, PermissionModeInfo] = {
    "default": PermissionModeInfo(
        slug="default",
        label="Ask",
        badge="ask",
        icon="○",
        style="#a1a1aa",
        description="Ask confirmation before every file edit or command",
    ),
    "acceptEdits": PermissionModeInfo(
        slug="acceptEdits",
        label="Auto-edit",
        badge="auto-edit",
        icon="✎",
        style="#4ade80",
        description="Edit files automatically, confirm shell commands",
    ),
    "accept-edits": PermissionModeInfo(
        slug="accept-edits",
        label="Auto-edit",
        badge="auto-edit",
        icon="✎",
        style="#4ade80",
        description="Edit files automatically, confirm shell commands",
    ),
    "plan": PermissionModeInfo(
        slug="plan",
        label="Plan",
        badge="plan",
        icon="◎",
        style="#93c5fd",
        description="Read-only: analyze code and propose a plan without editing",
    ),
    "auto": PermissionModeInfo(
        slug="auto",
        label="Autonomous",
        badge="auto",
        icon="✦",
        style="#c4b5fd",
        description="Run freely with the agent's automatic guardrails",
    ),
    "bypassPermissions": PermissionModeInfo(
        slug="bypassPermissions",
        label="Bypass",
        badge="bypass",
        icon="⚡",
        style="bold #fbbf24",
        dangerous=True,
        description="No confirmations — full access to files and commands",
    ),
}

_CATALOG_BY_LOWER: dict[str, PermissionModeInfo] = {
    k.lower(): v for k, v in PERMISSION_MODE_CATALOG.items()
}

_MODE_ALIAS_CANDIDATES: dict[str, tuple[str, ...]] = {
    "ask": ("default",),
    "demander": ("default",),
    "default": ("default",),
    "edit": ("accept-edits", "acceptEdits"),
    "edits": ("accept-edits", "acceptEdits"),
    "auto-edit": ("accept-edits", "acceptEdits"),
    "autoedit": ("accept-edits", "acceptEdits"),
    "edition": ("accept-edits", "acceptEdits"),
    "édition": ("accept-edits", "acceptEdits"),
    "edition-auto": ("accept-edits", "acceptEdits"),
    "accept-edits": ("accept-edits", "acceptEdits"),
    "acceptedits": ("acceptEdits", "accept-edits"),
    "plan": ("plan",),
    "planification": ("plan",),
    "auto": ("auto",),
    "autonome": ("auto",),
    "bypass": ("bypassPermissions",),
    "yolo": ("bypassPermissions",),
    "sans-restrictions": ("bypassPermissions",),
    "bypasspermissions": ("bypassPermissions",),
}


def get_permission_mode_info(mode: str | None) -> PermissionModeInfo:
    """Return friendly metadata for a permission mode slug."""
    m = (mode or "").strip() or "default"
    if m in PERMISSION_MODE_CATALOG:
        return PERMISSION_MODE_CATALOG[m]
    lower_hit = _CATALOG_BY_LOWER.get(m.lower())
    if lower_hit is not None:
        return PermissionModeInfo(
            slug=m,
            label=lower_hit.label,
            badge=lower_hit.badge,
            icon=lower_hit.icon,
            description=lower_hit.description,
            style=lower_hit.style,
            dangerous=lower_hit.dangerous,
        )
    return PermissionModeInfo(
        slug=m,
        label=m,
        badge=m,
        icon="◈",
        description="Custom mode",
    )


def resolve_permission_mode(adapter: AgentAdapter, query: str) -> str | None:
    """Resolve a 1-based index, slug, or friendly alias against adapter.permission_modes."""
    q = query.strip()
    if not q:
        return None
    modes = adapter.permission_modes or ()
    if q.isdigit():
        idx = int(q)
        if 1 <= idx <= len(modes):
            return modes[idx - 1]
        return None
    q_low = q.lower()
    for m in modes:
        if m.lower() == q_low:
            return m
    norm_key = q_low.replace("_", "-").replace(" ", "-")
    for key in (q_low, norm_key):
        candidates = _MODE_ALIAS_CANDIDATES.get(key)
        if candidates:
            for cand in candidates:
                if cand in modes:
                    return cand
    return None

