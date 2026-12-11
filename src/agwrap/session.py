"""Multi-session state container and normalized event engine for agwrap."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from rich.console import RenderableType
from rich.text import Text

from agwrap.adapters import (
    AgentAdapter,
    AgentCommand,
    get_permission_mode_info,
    resolve_permission_mode,
)
from agwrap.async_ops import run_bg, submit_io
from agwrap.checklist import checklist_file_for_cwd
from agwrap.system_prompt import build_agwrap_system_prompt
from agwrap.events import (
    ActivityEvent,
    AgentEvent,
    AskUserQuestionEvent,
    AssistantMessageEvent,
    ChecklistUpdateEvent,
    ContextUsageEvent,
    ControlAckEvent,
    NoticeEvent,
    PermissionRequestEvent,
    SessionInitEvent,
    TextDeltaEvent,
    ThinkingBlockEvent,
    ThinkingDeltaEvent,
    ToolCallEvent,
    ToolResultEvent,
    TurnResultEvent,
    UsageReportEvent,
)
from agwrap.history import (
    PreviewTurn,
    load_conversation_history_turns,
    load_conversation_model,
    load_conversation_preview,
    record_conversation_snapshot,
    rename_conversation,
    set_conversation_done,
)
from agwrap.transports import (
    AGY_SIDECAR_COMMANDS,
    AgentTransport,
    _first_line_preview,
    create_transport,
    normalize_agy_mode,
)
from agwrap.ui.markdown_fx import render_assistant_markdown
from agwrap.ui.usage_fx import render_usage_card


class AgentState(str, Enum):
    IDLE = "idle"
    THINKING = "thinking"
    RESPONDING = "responding"
    WRITING = "writing"
    EXECUTING = "executing"
    PERMISSION = "permission"
    STOPPED = "stopped"
    EXITED = "exited"


ACTIVE_STATES = {
    AgentState.THINKING,
    AgentState.RESPONDING,
    AgentState.WRITING,
    AgentState.EXECUTING,
    AgentState.PERMISSION,
}


@dataclass
class ThinkingEntry:
    text: str
    duration_s: float


@dataclass
class ToolRecord:
    tool_id: str
    name: str
    summary: str
    is_edit: bool
    status: str = "running"
    output: str = ""
    is_error: bool = False


def format_tokens(tokens: int) -> str:
    if tokens >= 1000:
        return f"{tokens / 1000:.1f}k tok"
    return f"{tokens} tok"


class AgentSession:
    """Encapsulates one running agent transport, its transcript, thinking trace, tools, and queue."""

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
        continue_session: bool = False,
        resume_id: str | None = None,
        effort: str | None = None,
        sandbox: bool = False,
        debug_log: Path | None = None,
        initial_preview: list[PreviewTurn] | None = None,
        worktree_path: Path | None = None,
        worktree_branch: str | None = None,
        worktree_root: Path | None = None,
        done: bool = False,
        eco_mode: bool = False,
    ) -> None:
        self.id = session_id
        self.title = title
        self.adapter = adapter
        self.cmd = list(cmd)
        self.cwd = Path(cwd).resolve()
        self._on_update = on_update
        self.transport_override = transport_override
        self.model = model
        self.permission_mode = permission_mode or adapter.default_permission_mode
        self.continue_session = continue_session
        self.resume_id = resume_id
        self.effort = effort
        self.sandbox = sandbox
        self.debug_log = debug_log
        self._initial_preview: list[PreviewTurn] = list(initial_preview or [])
        self._recent_turns: list[PreviewTurn] = list(initial_preview or [])[-6:]
        self._turn_count: int = 0
        self._conv_title: str | None = None
        self._custom_title: bool = False
        self.worktree_path: Path | None = Path(worktree_path).resolve() if worktree_path else None
        self.worktree_branch: str | None = worktree_branch
        self.worktree_root: Path | None = Path(worktree_root).resolve() if worktree_root else None
        self.done: bool = bool(done)
        self.eco_mode: bool = bool(eco_mode)
        self._pending_eco_notice: bool = False
        self.last_turn_duration_s: float = 0.0

        checklist_path = checklist_file_for_cwd(self.cwd)
        sys_prompt = build_agwrap_system_prompt(
            adapter_name=self.adapter.name,
            checklist_path=checklist_path,
            eco_mode=self.eco_mode,
        )
        eff_effort = self.effort or ("low" if self.eco_mode and self.adapter.name == "agy" else None)

        self.transport: AgentTransport = create_transport(
            adapter=self.adapter,
            cmd=self.cmd,
            cwd=self.cwd,
            on_event=self._handle_event,
            on_exit=self._handle_exit,
            transport_override=self.transport_override,
            model=self.model,
            permission_mode=self.permission_mode,
            continue_session=self.continue_session,
            resume_id=self.resume_id,
            effort=eff_effort,
            sandbox=self.sandbox,
            debug_log=self.debug_log,
            env={"AGWRAP_CHECKLIST_FILE": str(checklist_path)},
            system_prompt=sys_prompt,
        )

        self.state: AgentState = AgentState.STOPPED
        self.state_detail: str = ""
        self.stats_label: str | None = None
        self.last_turn_tokens: int | None = None
        self.last_turn_cost_usd: float | None = None
        self.last_usage_data: Any = None
        self.last_usage_raw: str = ""
        self.context_tokens: int | None = None
        self.pending_checklist_updates: list[ChecklistUpdateEvent] = []
        self.context_window: int | None = None
        self.entries: list[RenderableType] = []
        self.delta_buf: str = ""
        self.thinking_buf: str = ""
        self.thinking_started_at: float | None = None
        self.turn_started_at: float | None = None
        self._last_chat_phase: AgentState | None = None
        self._turn_header_emitted: bool = False
        self.last_assistant_text: str = ""
        self.last_thinking: ThinkingEntry | None = None
        self.thinking_expanded: bool = False
        self.pending_permission: PermissionRequestEvent | None = None
        self.pending_question: AskUserQuestionEvent | None = None
        self.tool_records: list[ToolRecord] = []
        self.prompt_queue: list[str] = []
        self.unread: bool = False
        self.dynamic_commands: list[AgentCommand] = list(self.adapter.commands)

        self._closed: bool = False

    @property
    def context_pct(self) -> int | None:
        if self.context_tokens is None or self.context_window is None or self.context_window <= 0:
            return None
        return min(100, int(round(100.0 * self.context_tokens / self.context_window)))

    def set_eco_mode(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self.eco_mode == enabled:
            return
        self.eco_mode = enabled
        self._pending_eco_notice = True
        if hasattr(self.transport, "_system_prompt"):
            self.transport._system_prompt = build_agwrap_system_prompt(
                adapter_name=self.adapter.name,
                checklist_path=checklist_file_for_cwd(self.cwd),
                eco_mode=self.eco_mode,
            )
        self._emit("state")

    def _emit(self, kind: str) -> None:
        if not self._closed:
            self._on_update(self, kind)

    def rename(self, new_title: str) -> None:
        clean = " ".join((new_title or "").strip().split())[:90]
        if not clean:
            return
        self.title = clean
        self._conv_title = clean
        self._custom_title = True
        cid = self.transport.session_id or self.resume_id
        if cid:
            rename_conversation(self.adapter.name, cid, clean)
            self._sync_conversation_index(force_title=True)
        self._emit("state")

    def set_done(self, done: bool) -> None:
        self.done = bool(done)
        cid = self.transport.session_id or self.resume_id
        if cid:
            set_conversation_done(self.adapter.name, cid, self.done)
            self._sync_conversation_index()
        self._emit("state")

    def _append_row(self, renderable: RenderableType) -> None:
        self.entries.append(renderable)
        if len(self.entries) > 3000:
            self.entries.pop(0)
        self._emit("append")

    def append_note(self, message: str, error: bool = False) -> None:
        text = Text()
        if error:
            text.append("✖ ", style="bold #f87171")
            text.append(message, style="#f87171")
        else:
            text.append("◈ ", style="dim #52525b")
            text.append(message, style="dim #71717a")
        self._append_row(text)

    def _adapter_accent(self) -> str:
        return "#38bdf8" if self.adapter.name == "agy" else "#a78bfa"

    def _ensure_turn_header(self) -> None:
        if self._turn_header_emitted:
            return
        self._turn_header_emitted = True
        accent = self._adapter_accent()
        ts_str = time.strftime("%H:%M")
        hdr = Text()
        hdr.append("╭─ ", style=f"bold {accent}")
        hdr.append(f"◈ {self.adapter.display_name}", style=f"bold {accent}")
        hdr.append(f" · {ts_str}", style="dim #52525b")
        self._append_row(hdr)

    def append_user_echo(self, line: str) -> None:
        self._turn_header_emitted = False
        if self.entries:
            self._append_row(Text(""))
        lines = line.splitlines() or [""]
        text = Text()
        text.append("❯ ", style="bold #a78bfa")
        text.append(lines[0], style="bold #f4f4f5")
        for extra in lines[1:]:
            text.append("\n  " + extra, style="#e4e4e7")
        self._append_row(text)

    def append_usage_card(
        self,
        title: str = "Quotas & Usage",
        data: Any = None,
        raw_text: str = "",
    ) -> None:
        card = render_usage_card(
            title=title,
            data=data,
            raw_text=raw_text,
            session_model=self.model,
            context_pct=self.context_pct,
            stats_label=self.stats_label,
            tool_count=len(self.tool_records),
        )
        self._append_row(card)

    def _log_chat_status(self, state: AgentState, detail: str = "") -> None:
        if self.turn_started_at is None or state == self._last_chat_phase:
            return
        self._last_chat_phase = state
        self._ensure_turn_header()
        row = Text()
        row.append("│ ", style=f"dim {self._adapter_accent()}")
        if state == AgentState.THINKING:
            if detail and detail not in ("working...", "reasoning..."):
                row.append(f"◈ Thinking · {detail}", style="dim #71717a")
            else:
                row.append("◈ Thinking…", style="dim #71717a")
        elif state == AgentState.RESPONDING:
            row.append("≈ Responding…", style="dim #71717a")
        else:
            return
        self._append_row(row)

    def append_resume_recap(self, conversation_id: str, preview: list[PreviewTurn]) -> None:
        turns = [p for p in preview if p.text.strip()][-20:]
        if not turns:
            return
        header = Text()
        header.append(
            f"  ◈ Recent exchange preview ({conversation_id[:8]}) · {len(turns)} turns",
            style="dim #71717a",
        )
        self._append_row(header)
        accent = self._adapter_accent()
        for turn in turns:
            if turn.role == "user":
                self.append_user_echo(turn.text)
            else:
                self.last_assistant_text = turn.text.strip()
                hdr = Text()
                hdr.append("╭─ ", style=f"bold {accent}")
                hdr.append(f"◈ {self.adapter.display_name}", style=f"bold {accent}")
                hdr.append(" · resumed", style="dim #52525b")
                self._append_row(hdr)
                self._append_row(render_assistant_markdown(turn.text))
                ftr = Text()
                ftr.append("╰─ ", style=f"bold {accent}")
                ftr.append("history", style="dim #52525b")
                self._append_row(ftr)
        self._append_row(Text("  ────────────────────────────────────────", style="#27272a"))

    def _record_turn(self, role: str, text: str) -> None:
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            return
        if role == "user" and not self._conv_title:
            self._conv_title = _first_line_preview(text, limit=80)
        self._recent_turns.append(PreviewTurn(role=role, text=cleaned[:240]))
        if len(self._recent_turns) > 6:
            self._recent_turns = self._recent_turns[-6:]
        self._sync_conversation_index()

    def _sync_conversation_index(self, *, force_title: bool = False) -> None:
        if self._turn_count <= 0 and not self._recent_turns and not self._custom_title:
            return
        cid = self.transport.session_id or self.resume_id
        if not cid:
            return
        index_cwd = self.worktree_root or self.cwd
        submit_io(
            record_conversation_snapshot,
            cid,
            self.adapter.name,
            index_cwd,
            title=(self.title if self._custom_title else self._conv_title),
            model=self.model,
            git_branch=self.worktree_branch,
            preview=list(self._recent_turns),
            turns=self._turn_count,
            done=self.done,
            force_title=force_title,
        )

    async def start(self, rows: int = 36, cols: int = 100) -> None:
        self._closed = False
        self.append_note(
            f"Session «{self.title}» [{self.adapter.name}/{self.transport.transport_name}] -> {' '.join(self.cmd)}"
        )
        if self.resume_id:
            if not self.model:
                self.model = await run_bg(
                    load_conversation_model, self.adapter.name, self.resume_id, self.cwd
                )
            recap = (
                await run_bg(
                    load_conversation_history_turns,
                    self.adapter.name,
                    self.resume_id,
                    self.cwd,
                )
            ) or (list(self._initial_preview) if self._initial_preview else [])
            if recap:
                self._recent_turns = list(recap)[-6:]
                self.append_resume_recap(self.resume_id, recap)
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
        self.turn_started_at = None
        self._last_chat_phase = None
        self.prompt_queue.clear()
        await self.transport.stop(timeout=timeout)
        if self.state not in (AgentState.EXITED, AgentState.STOPPED):
            self.state = AgentState.STOPPED
            self.state_detail = ""

    async def restart(self, rows: int = 36, cols: int = 100) -> None:
        await self.transport.stop()
        self.delta_buf = ""
        self.thinking_buf = ""
        self.turn_started_at = None
        self._last_chat_phase = None
        self.pending_permission = None
        self.pending_question = None
        await self.start(rows=rows, cols=cols)

    def interrupt(self) -> None:
        self.transport.interrupt()
        self.append_note("Sent SIGINT to agent.")

    async def interrupt_turn(self) -> None:
        if not self.transport.is_running:
            self.append_note("Active agent process is not running.", error=True)
            return
        await self.transport.interrupt_turn()
        self.append_note("Interrupt sent to active turn.")

    def clear_entries(self) -> None:
        self.entries.clear()
        self.delta_buf = ""
        self._emit("preview")
        self._emit("clear")

    def clear_queue(self) -> int:
        count = len(self.prompt_queue)
        self.prompt_queue.clear()
        self._emit("state")
        return count

    async def switch_model(self, model: str) -> None:
        target = model.strip()
        if not target:
            self.append_note(f"Active model: {self.model or 'default'}")
            return
        self.model = target
        ok = await self.transport.set_model(target)
        if not ok:
            self.append_note(f"Model set to {target} (active on next start).")
        self._emit("state")

    async def switch_permission_mode(self, mode: str) -> None:
        raw = mode.strip()
        current = self.permission_mode or self.adapter.default_permission_mode
        if not raw:
            cur_info = get_permission_mode_info(current)
            self.append_note(f"Active mode: {cur_info.icon} {cur_info.label} ({current})")
            return
        target = resolve_permission_mode(self.adapter, raw)
        if target is None:
            valid = ", ".join(self.adapter.permission_modes)
            self.append_note(
                f"Unknown mode '{raw}'. Valid modes: {valid}",
                error=True,
            )
            return
        info = get_permission_mode_info(target)
        if target == current and self.transport.is_running:
            self.append_note(f"Mode already active: {info.icon} {info.label} ({target})")
            return
        self.permission_mode = target
        ok = await self.transport.set_permission_mode(target)
        if not ok:
            self.append_note(
                f"Mode set to {info.icon} {info.label} ({target}) — active on next start."
            )
        self._emit("state")

    async def resume_conversation(
        self,
        conversation_id: str,
        *,
        preview: list[PreviewTurn] | None = None,
        title_hint: str | None = None,
    ) -> None:
        cid = conversation_id.strip()
        if not cid:
            self.append_note("Usage: :resume <session-id>", error=True)
            return
        self.resume_id = cid
        self.continue_session = False
        if title_hint and title_hint.strip() and self.title.startswith(f"{self.adapter.name}-"):
            self.title = _first_line_preview(title_hint, limit=28)
        self.clear_entries()
        self.tool_records.clear()
        self.prompt_queue.clear()
        self.last_thinking = None
        self.thinking_buf = ""
        self.turn_started_at = None
        self._last_chat_phase = None
        self.pending_permission = None
        self.pending_question = None
        self.append_note(f"Resuming conversation {cid[:12]}…")
        if not self.model:
            self.model = await run_bg(
                load_conversation_model, self.adapter.name, cid, self.cwd
            )
        recap = (
            await run_bg(
                load_conversation_history_turns, self.adapter.name, cid, self.cwd
            )
        ) or (list(preview) if preview is not None else [])
        if recap:
            self._recent_turns = list(recap)[-6:]
            self.append_resume_recap(cid, recap)
        if title_hint and title_hint.strip():
            self._conv_title = title_hint.strip()
        await self.transport.restart_with_options(resume_id=cid, continue_session=False)
        if self.transport.is_running:
            self.state = AgentState.IDLE
            self.state_detail = ""
        self._emit("thinking")
        self._emit("tools")
        self._emit("state")

    async def send_user_input(self, text: str) -> None:
        stripped = text.strip()
        if not stripped:
            return

        parts = stripped.split(maxsplit=1)
        head = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if head == "/clear" or (self.adapter.name == "agy" and head == "/new"):
            self.resume_id = None
            self.continue_session = False
            self.clear_entries()
            self.tool_records.clear()
            self.prompt_queue.clear()
            self.last_thinking = None
            self.thinking_buf = ""
            self.stats_label = None
            self.context_tokens = None
            self.turn_started_at = None
            self._last_chat_phase = None
            self.pending_permission = None
            self.pending_question = None
            await self.transport.restart_with_options(resume_id=None, continue_session=False)
            if self.transport.is_running:
                self.state = AgentState.IDLE
                self.state_detail = ""
            self.append_note("Session reset.")
            self._emit("thinking")
            self._emit("tools")
            self._emit("state")
            return

        if head == "/model":
            self.append_user_echo(text)
            if arg:
                await self.switch_model(arg)
                return
            if self.adapter.name == "claude":
                self.append_note(f"Active model: {self.model or 'default'}. Usage: /model <slug>")
                return

        if head == "/mode":
            self.append_user_echo(text)
            if arg:
                await self.switch_permission_mode(arg)
            else:
                modes = ", ".join(self.adapter.permission_modes)
                self.append_note(f"Active mode: {self.permission_mode} ({modes})")
            return

        if head == "/resume" and arg:
            self.append_user_echo(text)
            await self.resume_conversation(arg)
            return

        if head == "/rename":
            self.append_user_echo(text)
            if not arg:
                self.append_note("Usage: /rename <title>", error=True)
                return
            self.rename(arg)
            self.append_note(f"Session renamed to '{self.title}'.")
            return

        if head == "/usage" and self.adapter.name == "claude":
            self.append_user_echo(text)
            if self._on_update is not None:
                self._emit("usage_request")
            else:
                self.append_usage_card(title="Claude Code Usage")
            return

        if head == "/status":
            self.append_user_echo(text)
            sid = (self.transport.session_id or self.resume_id or "pending")[:12]
            ctx_part = (
                f" · ctx {self.context_pct}% ({self.context_tokens:,}/{self.context_window:,})"
                if self.context_pct is not None and self.context_tokens and self.context_window
                else ""
            )
            eco_part = " · eco ON" if self.eco_mode else ""
            wt_part = f" · worktree {self.worktree_branch}" if self.worktree_branch else ""
            self.append_note(
                f"Session '{self.title}' [{sid}] · {self.adapter.name}/{self.transport.transport_name} "
                f"· state={self.state.value} · model={self.model or 'default'} · mode={self.permission_mode}"
                f"{ctx_part}{eco_part}{wt_part}"
            )
            if self._on_update is not None:
                self._emit("usage_request")
            else:
                self.append_usage_card(title=f"{self.adapter.display_name} · Status & Quotas")
            return

        is_agy_sidecar = self.adapter.name == "agy" and head in AGY_SIDECAR_COMMANDS

        if self.state in ACTIVE_STATES and not is_agy_sidecar:
            self.prompt_queue.append(text)
            preview = _first_line_preview(text, limit=70)
            row = Text()
            row.append(f"  ⏳ Queued ({len(self.prompt_queue)}) · ", style="dim #71717a")
            row.append(preview, style="dim #52525b")
            self._append_row(row)
            self._emit("state")
            return

        self.append_user_echo(text)
        if not self.transport.is_running and not is_agy_sidecar:
            self.append_note(
                "Agent process is not running. Use :start or :restart first.",
                error=True,
            )
            return

        if is_agy_sidecar:
            try:
                await self.transport.send_user_input(text)
            except Exception as exc:
                self.append_note(f"Failed running {head}: {exc}", error=True)
            return

        if self.done:
            self.set_done(False)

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
        self._turn_count += 1
        self._record_turn("user", stripped)

        payload = text
        if self._pending_eco_notice:
            self._pending_eco_notice = False
            cue = (
                "[token-saver: ON — be maximally concise, skip filler, batch reads/tools]"
                if self.eco_mode
                else "[token-saver: OFF]"
            )
            payload = f"{cue}\n\n{text}"

        try:
            await self.transport.send_user_input(payload)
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

    async def respond_question(self, answers: dict[str, str] | None) -> None:
        req = self.pending_question
        if req is None:
            return
        self.pending_question = None
        try:
            await self.transport.respond_question(
                request_id=req.request_id,
                raw_input=req.raw_input,
                answers=answers,
            )
            if answers is not None:
                summary = "; ".join(f"{k}: {v}" for k, v in list(answers.items())[:2])
                self.append_note(f"Answer sent · {summary}")
            else:
                self.append_note("Question skipped.")
            self._set_state(AgentState.THINKING, "reasoning...")
            self._log_chat_status(AgentState.THINKING)
        except Exception as exc:
            self.append_note(f"Failed sending question answer: {exc}", error=True)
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
        if self.delta_buf.strip():
            self._ensure_turn_header()
            self.last_assistant_text = self.delta_buf.strip()
            self._append_row(render_assistant_markdown(self.delta_buf))
            self._record_turn("assistant", self.delta_buf)
        if self.delta_buf:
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

        if (
            self.state == AgentState.IDLE
            and self.turn_started_at is None
            and isinstance(
                event,
                (ThinkingDeltaEvent, TextDeltaEvent, AssistantMessageEvent, ToolCallEvent),
            )
        ):
            # Agent resumed by itself (e.g. a background task finished while idle).
            self.turn_started_at = time.monotonic()
            self.append_note("↻ Agent resumed on its own (background task finished)")

        if isinstance(event, SessionInitEvent):
            if event.model:
                self.model = event.model
            if event.permission_mode:
                self.permission_mode = event.permission_mode
            if event.slash_commands:
                self._merge_dynamic_commands(event.slash_commands)
            if not event.silent:
                short_sid = event.session_id[:8] if event.session_id else "active"
                details = f"model={self.model}" if self.model else ""
                if event.permission_mode:
                    details = f"{details} mode={event.permission_mode}".strip()
                suffix = f" ({details})" if details else ""
                self.append_note(f"Session {short_sid} ready{suffix}")
            self._sync_conversation_index()
            self._emit("state")
            return

        if isinstance(event, ContextUsageEvent):
            self.context_tokens = event.context_tokens
            if event.context_window:
                self.context_window = event.context_window
            self._emit("state")
            return

        if isinstance(event, ControlAckEvent):
            if event.ok:
                if event.subtype == "set_permission_mode" and event.value:
                    self.permission_mode = event.value
                    info = get_permission_mode_info(event.value)
                    row = Text()
                    row.append("  ◈ Mode → ", style="dim #52525b")
                    row.append(f"{info.icon} {info.label}", style="#71717a")
                    row.append(f" ({info.slug}) · {info.description}", style="dim #52525b")
                    self._append_row(row)
                else:
                    label = f"{event.subtype} → {event.value}" if event.value else f"{event.subtype} OK"
                    self.append_note(label)
            else:
                self.append_note(f"{event.subtype} failed: {event.error or 'unknown error'}", error=True)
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
            self._emit("preview")
            return

        if isinstance(event, AssistantMessageEvent):
            self._finalize_thinking()
            self._flush_delta_buf()
            self._set_state(AgentState.RESPONDING, "")
            self._log_chat_status(AgentState.RESPONDING)
            if event.text.strip():
                self._ensure_turn_header()
                self.last_assistant_text = event.text.strip()
                self._append_row(render_assistant_markdown(event.text))
                self._record_turn("assistant", event.text)
            return

        if isinstance(event, ToolCallEvent):
            self._finalize_thinking()
            self._flush_delta_buf()
            self._ensure_turn_header()
            tool_state = AgentState.WRITING if event.is_edit else AgentState.EXECUTING
            self._last_chat_phase = tool_state
            self._set_state(tool_state, event.name)
            self.tool_records.append(
                ToolRecord(
                    tool_id=event.tool_id,
                    name=event.name,
                    summary=event.summary,
                    is_edit=event.is_edit,
                    status="running",
                )
            )
            if len(self.tool_records) > 200:
                self.tool_records.pop(0)
            self._emit("tools")

            action_label = "Write" if event.is_edit else "Run"
            row = Text()
            row.append("│ ", style=f"dim {self._adapter_accent()}")
            row.append("⚙ ", style="dim #71717a")
            row.append(f"{action_label} · ", style="dim #52525b")
            row.append(event.name, style="#71717a")
            if event.summary:
                row.append(f"  {event.summary}", style="dim #52525b")
            self._append_row(row)
            if event.is_edit:
                self._emit("git_hint")
            return

        if isinstance(event, ToolResultEvent):
            target_rec: ToolRecord | None = None
            for rec in reversed(self.tool_records):
                if event.tool_id and rec.tool_id == event.tool_id:
                    target_rec = rec
                    break
                if not event.tool_id and rec.name == event.name and rec.status == "running":
                    target_rec = rec
                    break
            full_text = event.full_output or event.output_preview
            if target_rec is not None:
                target_rec.status = "error" if event.is_error else "done"
                target_rec.is_error = event.is_error
                target_rec.output = full_text
            else:
                self.tool_records.append(
                    ToolRecord(
                        tool_id=event.tool_id,
                        name=event.name,
                        summary="",
                        is_edit=False,
                        status="error" if event.is_error else "done",
                        output=full_text,
                        is_error=event.is_error,
                    )
                )
            self._emit("tools")

            has_more = "\n" in full_text or len(full_text) > 120
            row = Text()
            row.append("│ ", style=f"dim {self._adapter_accent()}")
            if event.is_error:
                row.append("✖ ", style="bold #f87171")
                row.append(f"{event.name} failed", style="#f87171")
                if event.output_preview:
                    row.append(f": {event.output_preview}", style="#f87171")
            else:
                row.append("↳ ", style="dim #52525b")
                row.append(event.name, style="dim #71717a")
                if event.output_preview:
                    row.append(f" · {event.output_preview}", style="dim #52525b")
            if has_more:
                row.append("  · Ctrl+O", style="dim #52525b")
            self._append_row(row)
            self._emit("git_hint")
            self._emit("checklist_sync")
            return

        if isinstance(event, TurnResultEvent):
            self._finalize_thinking()
            self._flush_delta_buf()
            if event.fallback_text and event.fallback_text.strip():
                self._ensure_turn_header()
                self.last_assistant_text = event.fallback_text.strip()
                self._append_row(render_assistant_markdown(event.fallback_text))
                self._record_turn("assistant", event.fallback_text)

            if event.context_tokens is not None:
                self.context_tokens = event.context_tokens
            if event.context_window is not None:
                self.context_window = event.context_window
            self.last_turn_tokens = event.total_tokens
            self.last_turn_cost_usd = event.cost_usd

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
            accent = self._adapter_accent()
            row = Text()
            if self._turn_header_emitted:
                row.append("╰─ ", style="bold #f87171" if is_err else f"bold {accent}")
            else:
                row.append("  ", style="")
            if is_err:
                row.append("✖ ", style="bold #f87171")
                row.append(event.status, style="bold #f87171")
                if event.error:
                    row.append(f": {event.error}", style="#f87171")
            else:
                row.append("✓ Done", style="dim #71717a")
                if parts:
                    row.append(" · " + " · ".join(parts), style="dim #52525b")
            self._append_row(row)
            self._turn_header_emitted = False
            self.last_turn_duration_s = (
                event.duration_s
                if event.duration_s is not None
                else max(0.0, time.monotonic() - (self.turn_started_at or time.monotonic()))
            )
            self.thinking_started_at = None
            self.turn_started_at = None
            self._last_chat_phase = None
            self._set_state(AgentState.IDLE, "")
            self._emit("turn_done")
            self._emit("git_hint")

            if self.prompt_queue and not is_err and self.transport.is_running:
                next_prompt = self.prompt_queue.pop(0)
                asyncio.create_task(self.send_user_input(next_prompt))
            return

        if isinstance(event, PermissionRequestEvent):
            self._finalize_thinking()
            self._flush_delta_buf()
            self.pending_permission = event
            self._last_chat_phase = AgentState.PERMISSION
            row = Text()
            row.append("  ⏳ Waiting for approval · ", style="dim #fbbf24")
            row.append(event.tool_name, style="#71717a")
            if event.summary:
                row.append(f" ({event.summary})", style="dim #71717a")
            self._append_row(row)
            self._set_state(AgentState.PERMISSION, event.tool_name)
            self._emit("permission")
            return

        if isinstance(event, AskUserQuestionEvent):
            self._finalize_thinking()
            self._flush_delta_buf()
            self.pending_question = event
            self._last_chat_phase = AgentState.PERMISSION
            row = Text()
            row.append("  ❓ Agent question · ", style="dim #fbbf24")
            row.append(f"{len(event.questions)} question(s)", style="#71717a")
            self._append_row(row)
            self._set_state(AgentState.PERMISSION, "question")
            self._emit("question")
            return

        if isinstance(event, UsageReportEvent):
            if event.is_error:
                self.append_note(event.raw_text or "Usage unavailable.", error=True)
            else:
                self.last_usage_data = event.data
                self.last_usage_raw = event.raw_text
                self._emit("usage_report")
                self.append_usage_card(
                    title=event.title,
                    data=event.data,
                    raw_text=event.raw_text,
                )
            return

        if isinstance(event, ChecklistUpdateEvent):
            self.pending_checklist_updates.append(event)
            self._emit("checklist")
            return

        if isinstance(event, NoticeEvent):
            self.append_note(event.text, error=event.is_error)

    def _handle_exit(self, code: int) -> None:
        if self._closed:
            return
        self._finalize_thinking()
        self._flush_delta_buf()
        self.append_note(
            f"Agent exited with code {code}. Use :restart or :start to relaunch.",
            error=(code != 0),
        )
        self.turn_started_at = None
        self._last_chat_phase = None
        self.prompt_queue.clear()
        self.state = AgentState.EXITED
        self.state_detail = f"exit {code}"
        self._emit("exit")
        self._emit("state")
        self._emit("git_hint")
