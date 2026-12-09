"""Agent adapter registry and command definitions for agwrap."""

from __future__ import annotations

import shlex
import shutil
import sys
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
    """Describes how agwrap launches, feeds, and parses a background CLI agent."""

    name: str
    display_name: str
    default_cmd: list[str]
    commands: list[AgentCommand] = field(default_factory=list)
    transport: str = "pty"
    disable_pty_echo: bool = True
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
    "mock": AgentAdapter(
        name="mock",
        display_name="Mock Agent (PoC Demo)",
        default_cmd=[sys.executable, "-m", "agwrap.mock_agent"],
        transport="mock-stream",
        commands=[
            AgentCommand("/help", "Show mock agent commands"),
            AgentCommand("/status", "Inspect workspace & simulated context"),
            AgentCommand(
                "/demo-edit",
                "Create or modify a file to test live Git diffs",
                takes_args=True,
                arg_hint="[filename]",
            ),
            AgentCommand(
                "/plan",
                "Generate a simulated implementation plan",
                takes_args=True,
                arg_hint="<task>",
            ),
            AgentCommand(
                "/explain",
                "Explain a topic or concept",
                takes_args=True,
                arg_hint="<topic>",
            ),
            AgentCommand("/clear", "Reset simulated agent session"),
        ],
    ),
    "claude": AgentAdapter(
        name="claude",
        display_name="Claude Code",
        default_cmd=["claude"],
        transport="claude-stream",
        commands=[
            AgentCommand("/help", "Show Claude Code help"),
            AgentCommand("/clear", "Clear conversation history"),
            AgentCommand("/compact", "Compact conversation context"),
            AgentCommand("/cost", "Show token & cost usage"),
            AgentCommand("/context", "Inspect current context usage"),
            AgentCommand("/model", "Switch or view model", takes_args=True, arg_hint="[model]"),
            AgentCommand("/effort", "Set reasoning effort", takes_args=True, arg_hint="[level]"),
            AgentCommand("/review", "Ask Claude to review changes"),
            AgentCommand("/status", "Show session & account status"),
        ],
    ),
    "agy": AgentAdapter(
        name="agy",
        display_name="Antigravity CLI (agy)",
        default_cmd=["agy"],
        transport="agy-stream",
        commands=[
            AgentCommand("/plan", "Create a step-by-step plan", takes_args=True, arg_hint="<task>"),
            AgentCommand("/compact", "Compact conversation context"),
            AgentCommand("/boost", "Enable deep reasoning for a prompt", takes_args=True, arg_hint="<task>"),
            AgentCommand("/grill-me", "Interactive interview to resolve design decisions", takes_args=True, arg_hint="[topic]"),
            AgentCommand("/goal", "Execute an autonomous goal", takes_args=True, arg_hint="<goal>"),
            AgentCommand("/btw", "Ask a quick side question", takes_args=True, arg_hint="<question>"),
            AgentCommand("/learn", "Capture learnings into skills/rules", takes_args=True, arg_hint="[topic]"),
            AgentCommand("/swarm", "Coordinate parallel worker agents", takes_args=True, arg_hint="<task>"),
            AgentCommand("/teamwork", "Run multi-agent project team", takes_args=True, arg_hint="<task>"),
            AgentCommand("/browser", "Use browser automation", takes_args=True, arg_hint="<task>"),
            AgentCommand("/models", "List available Antigravity model slugs (sidecar)"),
            AgentCommand("/usage", "Show model quotas & usage (sidecar)"),
            AgentCommand("/credits", "Show AI credits balance (sidecar)"),
            AgentCommand("/agents", "List configured subagents (sidecar)"),
            AgentCommand("/changelog", "Show Antigravity CLI changelog (sidecar)"),
        ],
    ),
    "aider": AgentAdapter(
        name="aider",
        display_name="Aider",
        default_cmd=["aider"],
        transport="pty",
        commands=[
            AgentCommand("/help", "Show Aider commands"),
            AgentCommand("/add", "Add files to chat context", takes_args=True, arg_hint="<files>"),
            AgentCommand("/drop", "Drop files from chat context", takes_args=True, arg_hint="<files>"),
            AgentCommand("/diff", "Show changes since last message"),
            AgentCommand("/undo", "Undo last Aider commit"),
            AgentCommand("/commit", "Commit pending changes", takes_args=True, arg_hint="[msg]"),
            AgentCommand("/model", "Switch model", takes_args=True, arg_hint="<model>"),
            AgentCommand("/clear", "Clear chat history"),
        ],
    ),
    "codex": AgentAdapter(
        name="codex",
        display_name="Codex CLI",
        default_cmd=["codex"],
        transport="pty",
        commands=[
            AgentCommand("/help", "Show Codex CLI commands"),
            AgentCommand("/model", "Select model", takes_args=True, arg_hint="[model]"),
            AgentCommand("/approvals", "Inspect or update approval mode"),
            AgentCommand("/compact", "Compact conversation history"),
            AgentCommand("/status", "Show session status"),
            AgentCommand("/diff", "Show git diff from Codex"),
        ],
    ),
    "generic": AgentAdapter(
        name="generic",
        display_name="Generic PTY Process",
        default_cmd=["bash"],
        transport="pty",
        commands=[
            AgentCommand("/help", "Forward /help to process"),
        ],
    ),
}

WRAPPER_COMMANDS: list[AgentCommand] = [
    AgentCommand(":help", "Show wrapper & agent commands in the stream"),
    AgentCommand(":new", "Open Agent Launcher to start a new parallel session (Ctrl+N)"),
    AgentCommand(":close", "Close the active session and stop its process"),
    AgentCommand(":rename", "Rename active session", takes_args=True, arg_hint="<title>"),
    AgentCommand(":sidebar", "Toggle the parallel sessions sidebar (Ctrl+B)"),
    AgentCommand(":thought", "Expand/collapse the agent thought trail (Ctrl+T)"),
    AgentCommand(":refresh", "Force refresh Git status and diffs"),
    AgentCommand(":stage", "Stage the currently selected file"),
    AgentCommand(":unstage", "Unstage the currently selected file"),
    AgentCommand(":revert", "Revert/delete the currently selected file (with confirm)"),
    AgentCommand(":restart", "Restart the active agent process"),
    AgentCommand(":stop", "Stop the active agent process"),
    AgentCommand(":start", "Start the active agent process if stopped"),
    AgentCommand(":interrupt", "Send SIGINT (Ctrl+C) to the active agent"),
    AgentCommand(":clear", "Clear the active session stream output"),
    AgentCommand(":diff", "Cycle diff layout (split / fullscreen / off)", takes_args=True, arg_hint="[full|split|off]"),
    AgentCommand(":quit", "Stop all agents cleanly and exit agwrap"),
]


def detect_installed_adapters() -> dict[str, bool]:
    """Return availability per adapter name based on PATH inspection."""
    availability: dict[str, bool] = {}
    for name, adapter in ADAPTERS.items():
        if name == "mock":
            availability[name] = True
        elif adapter.default_cmd:
            availability[name] = shutil.which(adapter.default_cmd[0]) is not None
        else:
            availability[name] = False
    return availability


def _infer_adapter_from_cmd(cmd: list[str]) -> str:
    if not cmd:
        return "generic"
    if "mock_agent" in " ".join(cmd):
        return "mock"
    binary = Path(cmd[0]).name.lower()
    for candidate in ("claude", "agy", "aider", "codex"):
        if candidate in binary:
            return candidate
    return "generic"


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
        adapter = ADAPTERS.get(chosen_name)
        if adapter is None:
            raise ValueError(
                f"Unknown adapter '{chosen_name}'. Available: {', '.join(ADAPTERS)}"
            )
        return adapter, cmd

    chosen_name = adapter_name or "mock"
    adapter = ADAPTERS.get(chosen_name)
    if adapter is None:
        raise ValueError(
            f"Unknown adapter '{chosen_name}'. Available: {', '.join(ADAPTERS)}"
        )
    return adapter, list(adapter.default_cmd)
