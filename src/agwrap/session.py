"""Multi-session state container and normalized event engine for agwrap."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from rich.text import Text

from agwrap.adapters import AgentAdapter, AgentCommand
from agwrap.events import (
    ActivityEvent,
    AgentEvent,
    AssistantMessageEvent,
    NoticeEvent,
    PermissionRequestEvent,
    RawLineEvent,
    SessionInitEvent,
    TextDeltaEvent,
    ThinkingBlockEvent,
    ThinkingDeltaEvent,
    ToolCallEvent,
    ToolResultEvent,
    TurnResultEvent,
)
from agwrap.transports import AgentTransport, create_transport


class AgentState(str, Enum):
    IDLE = "idle"
    THINKING = "thinking"
    RESPONDING = "responding"
    WRITING = "writing"
    PERMISSION = "permission"
    STOPPED = "stopped"
    EXITED = "exited"


ACTIVE_STATES = {
    AgentState.THINKING,
    AgentState.RESPONDING,
    AgentState.WRITING,
    AgentState.PERMISSION,
}


@dataclass
class ThinkingEntry:
    text: str
    duration_s: float


def format_tokens(tokens: int) -> str:
    if tokens >= 1000:
        return f"{tokens / 1000:.1f}k tok"
    return f"{tokens} tok"


class AgentSession:
    """Encapsulates one running agent transport, its transcript, thinking trace, and live state."""

    def __init__(
        self,
        session_id: str,
        title: str,
        adapter: AgentAdapter,
        cmd: list[str],
        cwd: Path,
        on_update: Callable[[AgentSession, str], None],
        transport_override: str | None = None,
        model: str | None = None,
        permission_mode: str | None = None,
    ) -> None:
        self.id = session_id
        self.title = title
        self.adapter = adapter
        self.cmd = list(cmd)
        self.cwd = Path(cwd).resolve()
        self._on_update = on_update
        self.transport_override = transport_override
        self.model = model
        self.permission_mode = permission_mode

        self.transport: AgentTransport = create_transport(
            adapter=self.adapter,
            cmd=self.cmd,
            cwd=self.cwd,
            on_event=self._handle_event,
            on_exit=self._handle_exit,
            transport_override=self.transport_override,
            model=self.model,
            permission_mode=self.permission_mode,
        )

        self.state: AgentState = AgentState.STOPPED
        self.state_detail: str = ""
        self.stats_label: str | None = None
        self.entries: list[Text] = []
        self.raw_buf: str = ""
        self.delta_buf: str = ""
        self.thinking_buf: str = ""
        self.thinking_started_at: float | None = None
        self.turn_started_at: float | None = None
        self._last_chat_phase: AgentState | None = None
        self.last_thinking: ThinkingEntry | None = None
        self.thinking_expanded: bool = False
        self.pending_permission: PermissionRequestEvent | None = None
        self.unread: bool = False
        self.dynamic_commands: list[AgentCommand] = list(self.adapter.commands)

        self._raw_flush_task: asyncio.Task[None] | None = None
        self._pty_idle_task: asyncio.Task[None] | None = None
        self._closed: bool = False

    def _emit(self, kind: str) -> None:
        if not self._closed:
            self._on_update(self, kind)

    def _append_row(self, text: Text) -> None:
        self.entries.append(text)
        if len(self.entries) > 3000:
            self.entries.pop(0)
        self._emit("append")

    def append_note(self, message: str, error: bool = False) -> None:
        text = Text()
        if error:
            text.append("✖ ", style="bold #f87171")
            text.append(message, style="#f87171")
        else:
            text.append("◈ ", style="#71717a")
            text.append(message, style="#a1a1aa")
        self._append_row(text)

    def append_user_echo(self, line: str) -> None:
        text = Text()
        text.append("❯ ", style="bold #fafafa")
        text.append(line, style="bold #f4f4f5")
        self._append_row(text)

    def _log_chat_status(self, state: AgentState, detail: str = "") -> None:
        if self.turn_started_at is None or state == self._last_chat_phase:
            return
        self._last_chat_phase = state
        row = Text()
        if state == AgentState.THINKING:
            if detail and detail not in ("working...", "reasoning..."):
                row.append(f"  ◈ Réflexion · {detail}", style="#71717a")
            else:
                row.append("  ◈ Réflexion en cours…", style="#71717a")
        elif state == AgentState.RESPONDING:
            row.append("  ≈ Réponse en cours…", style="#71717a")
        else:
            return
        self._append_row(row)

    async def start(self, rows: int = 36, cols: int = 100) -> None:
        self._closed = False
        self.append_note(
            f"Session «{self.title}» [{self.adapter.name}/{self.transport.transport_name}] -> {' '.join(self.cmd)}"
        )
        try:
            await self.transport.start(rows=rows, cols=cols)
            self.state = AgentState.IDLE
            self.state_detail = ""
        except Exception as exc:
            self.state = AgentState.EXITED
            self.state_detail = "Launch failed"
            self.append_note(f"Failed to start agent process: {exc}", error=True)
        self._emit("state")

    async def stop(self, timeout: float = 2.0) -> None:
        self._closed = True
        self._cancel_timers()
        self.turn_started_at = None
        self._last_chat_phase = None
        await self.transport.stop(timeout=timeout)
        if self.state not in (AgentState.EXITED, AgentState.STOPPED):
            self.state = AgentState.STOPPED
            self.state_detail = ""

    async def restart(self, rows: int = 36, cols: int = 100) -> None:
        self._cancel_timers()
        await self.transport.stop()
        self.delta_buf = ""
        self.raw_buf = ""
        self.thinking_buf = ""
        self.turn_started_at = None
        self._last_chat_phase = None
        self.pending_permission = None
        await self.start(rows=rows, cols=cols)

    def interrupt(self) -> None:
        self.transport.interrupt()
        self.append_note("Sent SIGINT to agent.")

    def clear_entries(self) -> None:
        self.entries.clear()
        self.delta_buf = ""
        self.raw_buf = ""
        self._emit("preview")

    def _cancel_timers(self) -> None:
        for task in (self._raw_flush_task, self._pty_idle_task):
            if task is not None and not task.done():
                task.cancel()
        self._raw_flush_task = None
        self._pty_idle_task = None

    async def send_user_input(self, text: str) -> None:
        self.append_user_echo(text)
        if not self.transport.is_running:
            self.append_note(
                "Agent process is not running. Use :start or :restart first.",
                error=True,
            )
            return

        now = time.monotonic()
        self.thinking_buf = ""
        self.last_thinking = None
        self.thinking_expanded = False
        self.turn_started_at = now
        self.thinking_started_at = now
        self._last_chat_phase = None
        self._set_state(AgentState.THINKING, "")
        self._log_chat_status(AgentState.THINKING)
        self._emit("thinking")

        try:
            await self.transport.send_user_input(text)
        except Exception as exc:
            self.append_note(f"Failed sending input to agent: {exc}", error=True)
            self.turn_started_at = None
            self._last_chat_phase = None
            self._set_state(AgentState.IDLE, "")

    async def respond_permission(self, allow: bool, persist: bool) -> None:
        req = self.pending_permission
        if req is None:
            return
        self.pending_permission = None
        suggestions = req.suggestions if (allow and persist) else None
        try:
            await self.transport.respond_permission(
                request_id=req.request_id,
                allow=allow,
                updated_input=req.raw_input,
                updated_permissions=suggestions,
            )
            label = "Allowed" if allow else "Denied"
            self.append_note(f"{label} {req.tool_name}", error=not allow)
            if allow:
                self._set_state(AgentState.THINKING, req.tool_name)
                self._log_chat_status(AgentState.THINKING, req.tool_name)
            else:
                self.turn_started_at = None
                self._last_chat_phase = None
                self._set_state(AgentState.IDLE, "")
        except Exception as exc:
            self.append_note(f"Failed sending permission response: {exc}", error=True)
            self.turn_started_at = None
            self._last_chat_phase = None
            self._set_state(AgentState.IDLE, "")

    def _set_state(self, state: AgentState, detail: str = "") -> None:
        if self.state != state or self.state_detail != detail:
            self.state = state
            self.state_detail = detail
            self._emit("state")

    def _finalize_thinking(self) -> None:
        if self.thinking_buf.strip():
            dur = max(0.1, time.monotonic() - (self.thinking_started_at or time.monotonic()))
            self.last_thinking = ThinkingEntry(text=self.thinking_buf.strip(), duration_s=dur)
            self.thinking_buf = ""
            self.thinking_expanded = False
            self._emit("thinking")

    def _flush_delta_buf(self) -> None:
        if self.delta_buf:
            for line in self.delta_buf.splitlines():
                self._append_row(Text(line, style="#e4e4e7"))
            self.delta_buf = ""
            self._emit("preview")

    def _merge_dynamic_commands(self, slash_commands: list[str]) -> None:
        existing = {c.name for c in self.dynamic_commands}
        for raw in slash_commands:
            name = raw if raw.startswith("/") else f"/{raw}"
            if name not in existing:
                existing.add(name)
                self.dynamic_commands.append(
                    AgentCommand(name, "Agent command reported at session init")
                )

    def _handle_event(self, event: AgentEvent) -> None:
        if self._closed:
            return

        if isinstance(event, RawLineEvent):
            self._handle_raw_chunk(event.text)
            return

        if isinstance(event, SessionInitEvent):
            if event.model:
                self.model = event.model
            if event.permission_mode:
                self.permission_mode = event.permission_mode
            if event.slash_commands:
                self._merge_dynamic_commands(event.slash_commands)
            short_sid = event.session_id[:8] if event.session_id else "active"
            details = f"model={self.model}" if self.model else ""
            if event.permission_mode:
                details = f"{details} mode={event.permission_mode}".strip()
            suffix = f" ({details})" if details else ""
            self.append_note(f"Session {short_sid} ready{suffix}")
            self._emit("state")
            return

        if isinstance(event, ActivityEvent):
            st = AgentState.THINKING if event.state == "thinking" else AgentState.RESPONDING
            if st == AgentState.THINKING and self.thinking_started_at is None:
                self.thinking_started_at = time.monotonic()
            self._set_state(st, event.detail or "working...")
            if st == AgentState.THINKING:
                self._log_chat_status(AgentState.THINKING, event.detail)
            return

        if isinstance(event, ThinkingDeltaEvent):
            if self.thinking_started_at is None:
                self.thinking_started_at = time.monotonic()
            self.thinking_buf += event.text
            self._set_state(AgentState.THINKING, "reasoning...")
            self._log_chat_status(AgentState.THINKING)
            self._emit("thinking")
            return

        if isinstance(event, ThinkingBlockEvent):
            dur = max(0.1, time.monotonic() - (self.thinking_started_at or time.monotonic()))
            self.last_thinking = ThinkingEntry(text=event.text.strip(), duration_s=dur)
            self.thinking_buf = ""
            self.thinking_expanded = False
            self._emit("thinking")
            return

        if isinstance(event, TextDeltaEvent):
            self._finalize_thinking()
            self._set_state(AgentState.RESPONDING, "")
            self._log_chat_status(AgentState.RESPONDING)
            self.delta_buf += event.text
            while "\n" in self.delta_buf:
                line, self.delta_buf = self.delta_buf.split("\n", 1)
                self._append_row(Text(line, style="#e4e4e7"))
            self._emit("preview")
            return

        if isinstance(event, AssistantMessageEvent):
            self._finalize_thinking()
            self._flush_delta_buf()
            self._set_state(AgentState.RESPONDING, "")
            self._log_chat_status(AgentState.RESPONDING)
            for line in event.text.splitlines():
                self._append_row(Text(line, style="#e4e4e7"))
            return

        if isinstance(event, ToolCallEvent):
            self._finalize_thinking()
            self._flush_delta_buf()
            self._last_chat_phase = AgentState.WRITING
            self._set_state(AgentState.WRITING, event.name)
            action_label = "Écriture" if event.is_edit else "Exécution"
            row = Text()
            row.append("  ⚙ ", style="bold #4ade80" if event.is_edit else "bold #e4e4e7")
            row.append(f"{action_label} · ", style="#71717a")
            row.append(event.name, style="bold #e4e4e7")
            if event.summary:
                row.append(f"  {event.summary}", style="#71717a")
            self._append_row(row)
            if event.is_edit:
                self._emit("git_hint")
            return

        if isinstance(event, ToolResultEvent):
            row = Text()
            if event.is_error:
                row.append("  ✖ ", style="bold #f87171")
                row.append(f"{event.name} failed", style="#f87171")
                if event.output_preview:
                    row.append(f": {event.output_preview}", style="#f87171")
            else:
                row.append("  ↳ ", style="#4ade80")
                row.append(event.name, style="#4ade80")
                if event.output_preview:
                    row.append(f" · {event.output_preview}", style="#52525b")
            self._append_row(row)
            self._emit("git_hint")
            return

        if isinstance(event, TurnResultEvent):
            self._finalize_thinking()
            self._flush_delta_buf()
            if event.fallback_text:
                for line in event.fallback_text.splitlines():
                    self._append_row(Text(line, style="#e4e4e7"))

            parts: list[str] = []
            if event.duration_s is not None:
                parts.append(f"{event.duration_s:.1f}s")
            if event.total_tokens is not None:
                parts.append(format_tokens(event.total_tokens))
            if event.cost_usd is not None:
                parts.append(f"${event.cost_usd:.4f}".rstrip("0").rstrip("."))

            if parts:
                stats_parts = [p for p in parts if "tok" in p or "$" in p]
                if stats_parts:
                    self.stats_label = " · ".join(stats_parts)

            is_err = event.status not in ("success", "SUCCESS")
            row = Text()
            if is_err:
                row.append("  ✖ ", style="bold #f87171")
                row.append(event.status, style="bold #f87171")
                if event.error:
                    row.append(f": {event.error}", style="#f87171")
            else:
                row.append("  ✓ Done", style="#4ade80")
                if parts:
                    row.append(" · " + " · ".join(parts), style="#71717a")
            self._append_row(row)
            self.thinking_started_at = None
            self.turn_started_at = None
            self._last_chat_phase = None
            self._set_state(AgentState.IDLE, "")
            self._emit("git_hint")
            return

        if isinstance(event, PermissionRequestEvent):
            self._finalize_thinking()
            self._flush_delta_buf()
            self.pending_permission = event
            self._last_chat_phase = AgentState.PERMISSION
            row = Text()
            row.append("  ⏳ En attente d'approbation · ", style="bold #fbbf24")
            row.append(event.tool_name, style="bold #f4f4f5")
            if event.summary:
                row.append(f" ({event.summary})", style="#71717a")
            self._append_row(row)
            self._set_state(AgentState.PERMISSION, event.tool_name)
            self._emit("permission")
            return

        if isinstance(event, NoticeEvent):
            self.append_note(event.text, error=event.is_error)

    def _handle_raw_chunk(self, chunk: str) -> None:
        self._set_state(AgentState.RESPONDING, "Stream PTY")
        if self.turn_started_at is not None:
            self._log_chat_status(AgentState.RESPONDING)
        self.raw_buf += chunk
        hint_detected = False

        while "\n" in self.raw_buf:
            line, self.raw_buf = self.raw_buf.split("\n", 1)
            self._append_row(Text.from_ansi(line))
            if self.adapter.detect_file_change_hint(line):
                hint_detected = True

        if self._raw_flush_task is not None and not self._raw_flush_task.done():
            self._raw_flush_task.cancel()
        if self.raw_buf:
            self._raw_flush_task = asyncio.create_task(self._delayed_raw_flush())

        if self._pty_idle_task is not None and not self._pty_idle_task.done():
            self._pty_idle_task.cancel()
        self._pty_idle_task = asyncio.create_task(self._delayed_pty_idle())

        if hint_detected:
            self._emit("git_hint")

    async def _delayed_raw_flush(self) -> None:
        try:
            await asyncio.sleep(0.06)
        except asyncio.CancelledError:
            return
        if self._closed or not self.raw_buf:
            self.raw_buf = ""
            return
        line = self.raw_buf
        self.raw_buf = ""
        self._append_row(Text.from_ansi(line))
        if self.adapter.detect_file_change_hint(line):
            self._emit("git_hint")

    async def _delayed_pty_idle(self) -> None:
        try:
            await asyncio.sleep(0.4)
        except asyncio.CancelledError:
            return
        if not self._closed and self.state == AgentState.RESPONDING:
            self.turn_started_at = None
            self._last_chat_phase = None
            self._set_state(AgentState.IDLE, "")

    def _handle_exit(self, code: int) -> None:
        if self._closed:
            return
        self._cancel_timers()
        if self.raw_buf:
            self._append_row(Text.from_ansi(self.raw_buf))
            self.raw_buf = ""
        self._finalize_thinking()
        self._flush_delta_buf()
        self.append_note(
            f"Agent exited with code {code}. Use :restart or :start to relaunch.",
            error=(code != 0),
        )
        self.turn_started_at = None
        self._last_chat_phase = None
        self.state = AgentState.EXITED
        self.state_detail = f"exit {code}"
        self._emit("exit")
        self._emit("state")
        self._emit("git_hint")
