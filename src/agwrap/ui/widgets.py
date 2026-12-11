"""Custom Textual widgets for agwrap (obsidian, keyboard-first minimalist CLI)."""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from rich.color import Color as RichColor
from rich.segment import Segment, Segments
from rich.style import Style
from rich.table import Table
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.containers import Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.scrollbar import ScrollBarRender
from textual.timer import Timer
from textual.widgets import Input, Label, ListItem, ListView, RichLog, Static, TextArea

from agwrap.adapters import (
    ADAPTERS,
    AgentAdapter,
    detect_installed_adapters,
    get_permission_mode_info,
)
from agwrap.async_ops import submit_io
from agwrap.checklist import ChecklistItem
from agwrap.events import AskUserQuestionEvent, PermissionRequestEvent
from agwrap.files import (
    append_prompt_history,
    load_prompt_history,
    load_settings,
    save_settings,
)
from agwrap.git_diff import FileChange, GitPublishInfo, RepoState, render_diff_with_hunks
from agwrap.history import (
    SavedConversation,
    delete_conversation,
    discover_conversations,
    format_relative_time,
    rename_conversation,
    set_conversation_done,
)
from agwrap.session import ACTIVE_STATES, AgentSession, AgentState, ToolRecord
from agwrap.ui.screensaver_fx import (
    SCENE_LABELS,
    SCREENSAVER_SCENES,
    render_screensaver_frame,
)

_SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
_WAVE_FRAMES = ("≈", "∼", "~", "≈", "∿", "~")


def _format_context_gauge(
    pct: int,
    tokens: int | None = None,
    window: int | None = None,
) -> tuple[str, str]:
    """Render a compact 5-cell geometric context window micro-gauge (zero block-fill chars)."""
    del tokens, window
    clamped = max(0, min(100, int(pct)))
    filled = min(5, max(0, int(round(clamped / 20.0))))
    if clamped > 0 and filled == 0:
        filled = 1
    bar = ("▰" * filled) + ("▱" * (5 - filled))
    if clamped >= 90:
        style = "bold #f87171"
    elif clamped >= 75:
        style = "bold #fbbf24"
    elif clamped >= 50:
        style = "#a78bfa"
    else:
        style = "#71717a"
    warn = " ⚠" if clamped >= 85 else ""
    return f"ctx {bar} {clamped}%{warn}", style


class HairlineScrollBarRender(ScrollBarRender):
    """Ultra-thin 1-cell hairline scrollbar with transparent track."""

    @classmethod
    def render_bar(
        cls,
        size: int = 25,
        virtual_size: float = 50,
        window_size: float = 20,
        position: float = 0,
        thickness: int = 1,
        vertical: bool = True,
        back_color: RichColor = RichColor.parse("default"),
        bar_color: RichColor = RichColor.parse("#71717a"),
    ) -> Segments:
        size_i = max(0, int(size))
        if size_i == 0:
            return Segments([], new_lines=vertical)
        width_t = max(1, int(thickness)) if vertical else 1
        blank = " " * width_t
        track_style = Style(bgcolor=back_color)

        if window_size and virtual_size and window_size < virtual_size:
            bar_ratio = virtual_size / size_i
            thumb_len = min(size_i, max(1, int(round(window_size / bar_ratio))))
            max_pos = max(1.0, float(virtual_size - window_size))
            ratio = max(0.0, min(1.0, float(position) / max_pos))
            start_idx = int(round((size_i - thumb_len) * ratio))
            end_idx = min(size_i, start_idx + thumb_len)

            upper_seg = Segment(blank, Style(bgcolor=back_color, meta={"@mouse.down": "scroll_up"}))
            lower_seg = Segment(blank, Style(bgcolor=back_color, meta={"@mouse.down": "scroll_down"}))
            glyph = ("┃" if width_t == 1 else " " * (width_t - 1) + "┃") if vertical else "━"
            thumb_seg = Segment(
                glyph,
                Style(color=bar_color, bgcolor=back_color, meta={"@mouse.down": "grab"}),
            )
            segments = [upper_seg] * size_i
            segments[end_idx:] = [lower_seg] * (size_i - end_idx)
            segments[start_idx:end_idx] = [thumb_seg] * (end_idx - start_idx)
        else:
            segments = [Segment(blank, track_style)] * size_i

        if vertical:
            return Segments(segments, new_lines=True)
        return Segments((segments + [Segment.line()]) * max(1, int(thickness)), new_lines=False)


class StatusBanner(Static):
    """Minimal 1-line matte-black top status bar."""

    def update_status(
        self,
        session_title: str,
        adapter_display: str,
        agent_state: AgentState,
        pid: int | None,
        repo: RepoState,
        transport_label: str = "claude-stream",
        model: str | None = None,
        permission_mode: str | None = None,
        context_pct: int | None = None,
        queue_len: int = 0,
        stats_label: str | None = None,
        usage_summary: str | Text | None = None,
        layout_label: str = "",
        sessions: list[AgentSession] | None = None,
        active_session_id: str | None = None,
        anim_tick: int = 0,
        *,
        done: bool = False,
        worktree_branch: str | None = None,
        context_tokens: int | None = None,
        context_window: int | None = None,
        eco_mode: bool = False,
    ) -> None:
        del pid, transport_label, context_pct, stats_label, context_tokens, context_window
        grid = Table.grid(expand=True)
        grid.add_column(justify="left", ratio=1, no_wrap=True, overflow="ellipsis")
        grid.add_column(justify="right", no_wrap=True)

        left = Text(no_wrap=True, overflow="ellipsis")
        left.append("◈ ", style="bold #a78bfa")
        if session_title:
            left.append(session_title, style="bold #e4e4e7")
            left.append(f" ({adapter_display})", style="#71717a")
            if done:
                left.append(" ✓", style="bold #4ade80")
            if worktree_branch:
                short_wt = worktree_branch.removeprefix("agwrap/")
                left.append(f" ⎇ {short_wt}", style="#c4b5fd")
        else:
            left.append("agwrap", style="bold #f4f4f5")
            left.append(" · ", style="#3f3f46")
            left.append("no active session", style="#71717a")

        left.append("  ", style="")
        if agent_state == AgentState.IDLE:
            left.append("● ready", style="#4ade80")
        elif agent_state == AgentState.THINKING:
            left.append("◈ thinking", style="bold #c4b5fd")
        elif agent_state == AgentState.RESPONDING:
            left.append("≈ streaming", style="bold #a78bfa")
        elif agent_state == AgentState.WRITING:
            left.append("✎ writing", style="bold #4ade80")
        elif agent_state == AgentState.EXECUTING:
            left.append("› running", style="bold #c4b5fd")
        elif agent_state == AgentState.PERMISSION:
            left.append("⏳ approval", style="bold #fbbf24")
        elif agent_state == AgentState.EXITED:
            left.append("■ exited", style="#f87171")
        else:
            left.append("○ stopped", style="#71717a")

        if permission_mode:
            info = get_permission_mode_info(permission_mode)
            left.append(" ", style="")
            left.append(f"[{info.icon} {info.badge}]", style=info.style)

        if eco_mode:
            left.append(" ", style="")
            left.append("🌿eco", style="bold #4ade80")

        if model:
            left.append(" · ", style="#3f3f46")
            left.append(model, style="#a1a1aa")

        right = Text(no_wrap=True)
        sess_list = sessions or []
        if len(sess_list) > 1:
            bg = [s for s in sess_list if s.id != active_session_id]
            bg_perm = sum(1 for s in bg if s.state == AgentState.PERMISSION)
            bg_busy = sum(1 for s in bg if s.state in ACTIVE_STATES and s.state != AgentState.PERMISSION)
            bg_unread = sum(1 for s in bg if s.unread)
            right.append(f"{len(sess_list)}s", style="#d4d4d8")
            if bg_perm:
                right.append(f" ⏳{bg_perm}", style="bold #fbbf24")
            elif bg_busy:
                glyph = _SPINNER_FRAMES[anim_tick % len(_SPINNER_FRAMES)]
                right.append(f" {glyph}{bg_busy}", style="#a78bfa")
            elif bg_unread:
                right.append(f" •{bg_unread}", style="#4ade80")
            right.append(" · ", style="#3f3f46")

        if queue_len > 0:
            right.append(f"q:{queue_len}", style="bold #c4b5fd")
            right.append(" · ", style="#3f3f46")

        if usage_summary:
            if isinstance(usage_summary, Text):
                right.append_text(usage_summary)
            else:
                right.append(usage_summary, style="#c4b5fd")
            right.append(" · ", style="#3f3f46")

        if not repo.is_git_repo:
            right.append("no git", style="#52525b")
        else:
            right.append(f"⎇ {repo.branch}", style="#a1a1aa")
            right.append(" · ", style="#3f3f46")
            count = len(repo.files)
            if count == 0:
                right.append("clean", style="#71717a")
            else:
                right.append(f"{count}f ", style="#e4e4e7")
                right.append(f"+{repo.total_additions}", style="#4ade80")
                right.append(" ", style="")
                right.append(f"-{repo.total_deletions}", style="#f87171")

        if layout_label:
            right.append(" · ", style="#3f3f46")
            right.append(layout_label, style="#a1a1aa")

        grid.add_row(left, right)
        self.update(grid)


class SessionModalItem(ListItem):
    """Row inside SessionsModal displaying a session and live animated state."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self._label = Static("", markup=False)
        super().__init__(self._label)

    def refresh_view(
        self,
        session: AgentSession,
        index: int,
        is_active: bool,
        anim_tick: int,
    ) -> None:
        txt = Text(no_wrap=True, overflow="ellipsis")
        prefix = "▸ " if is_active else "  "
        txt.append(prefix, style="bold #a78bfa" if is_active else "#52525b")
        txt.append(f"[{index + 1}] ", style="#71717a")
        txt.append(session.title, style="bold #f5f3ff" if is_active else "#d4d4d8")
        txt.append(f"  {session.adapter.name}", style="#71717a")
        if session.model:
            txt.append(f"/{session.model}", style="#52525b")
        if session.done:
            txt.append("  ✓ done", style="bold #4ade80")
        if session.worktree_branch:
            txt.append(f"  ⎇ {session.worktree_branch}", style="#c4b5fd")
        if session.unread and not is_active:
            txt.append(" •", style="bold #a78bfa")
        txt.append("\n    ")

        st = session.state
        if st == AgentState.THINKING:
            glyph = _SPINNER_FRAMES[anim_tick % len(_SPINNER_FRAMES)]
            detail = session.state_detail or "thinking..."
            txt.append(f"{glyph} {detail}", style="#c4b5fd")
        elif st == AgentState.RESPONDING:
            glyph = _WAVE_FRAMES[anim_tick % len(_WAVE_FRAMES)]
            txt.append(f"{glyph} responding...", style="#a78bfa")
        elif st == AgentState.WRITING:
            glyph = _SPINNER_FRAMES[anim_tick % len(_SPINNER_FRAMES)]
            detail = session.state_detail or "writing"
            txt.append(f"{glyph} writing · {detail}", style="#4ade80")
        elif st == AgentState.EXECUTING:
            glyph = _SPINNER_FRAMES[anim_tick % len(_SPINNER_FRAMES)]
            detail = session.state_detail or "running"
            txt.append(f"{glyph} {detail}", style="#c4b5fd")
        elif st == AgentState.PERMISSION:
            glyph = "⏳" if anim_tick % 2 == 0 else "◈"
            txt.append(f"{glyph} approval needed ({session.state_detail})", style="bold #fbbf24")
        elif st == AgentState.IDLE:
            txt.append("● ready", style="#4ade80")
        elif st == AgentState.EXITED:
            txt.append("■ exited", style="#f87171")
        else:
            txt.append("○ stopped", style="#71717a")

        if session.context_pct is not None:
            gauge_txt, gauge_style = _format_context_gauge(
                session.context_pct, session.context_tokens, session.context_window
            )
            txt.append("  ·  ", style="#3f3f46")
            txt.append(gauge_txt, style=gauge_style)

        if session.stats_label:
            txt.append(f"  ·  {session.stats_label}", style="#52525b")

        self._label.update(txt)


class SessionsModal(ModalScreen[tuple[str, str | None] | None]):
    """Keyboard-first modal listing parallel agent sessions with live animated status."""

    BINDINGS = [
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("n", "new_session", "New", show=False),
        Binding("x", "close_selected", "Close", show=False),
        Binding("r", "start_rename", "Rename", show=False),
        Binding("m", "toggle_done", "Done", show=False),
        Binding("escape", "cancel", "Back", show=False),
        Binding("1", "jump_slot(0)", "1", show=False),
        Binding("2", "jump_slot(1)", "2", show=False),
        Binding("3", "jump_slot(2)", "3", show=False),
        Binding("4", "jump_slot(3)", "4", show=False),
        Binding("5", "jump_slot(4)", "5", show=False),
        Binding("6", "jump_slot(5)", "6", show=False),
        Binding("7", "jump_slot(6)", "7", show=False),
        Binding("8", "jump_slot(7)", "8", show=False),
        Binding("9", "jump_slot(8)", "9", show=False),
    ]

    def __init__(
        self,
        sessions: list[AgentSession],
        active_session_id: str | None,
        *,
        on_rename: Callable[[str, str], None] | None = None,
        on_toggle_done: Callable[[str, bool], None] | None = None,
    ) -> None:
        super().__init__()
        self._sessions = list(sessions)
        self._active_id = active_session_id
        self._on_rename = on_rename
        self._on_toggle_done = on_toggle_done
        self._rename_target_id: str | None = None
        self._tick = 0
        self._timer: Timer | None = None

    def compose(self):
        with Vertical(id="sessions-dialog"):
            yield Static("◈ Sessions", id="sessions-title", markup=False)
            yield Static(
                self._subtitle_text(),
                id="sessions-subtitle",
                markup=False,
            )
            yield ListView(id="sessions-modal-list")
            yield Input(
                id="sessions-rename",
                placeholder="New session name (Enter save · Esc cancel)…",
                compact=True,
            )
            yield Static(
                "↑↓/jk · Enter open · r rename · m done · n new · x close · 1-9 · Esc",
                classes="modal-hints",
                markup=False,
            )

    def _subtitle_text(self) -> str:
        done_count = sum(1 for s in self._sessions if s.done)
        return f"{len(self._sessions)} active session(s) · {done_count} done"

    def _refresh_subtitle(self) -> None:
        self.query_one("#sessions-subtitle", Static).update(self._subtitle_text())

    def _rename_focused(self) -> bool:
        return self.query_one("#sessions-rename", Input).has_focus

    async def on_mount(self) -> None:
        lv = self.query_one("#sessions-modal-list", ListView)
        active_idx = 0
        for idx, sess in enumerate(self._sessions):
            item = SessionModalItem(sess.id)
            item.refresh_view(
                sess,
                index=idx,
                is_active=(sess.id == self._active_id),
                anim_tick=self._tick,
            )
            await lv.append(item)
            if sess.id == self._active_id:
                active_idx = idx
        if self._sessions:
            lv.index = active_idx
        lv.focus()
        self._timer = self.set_interval(0.15, self._on_tick)

    def on_unmount(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _refresh_rows(self) -> None:
        lv = self.query_one("#sessions-modal-list", ListView)
        by_id = {s.id: (i, s) for i, s in enumerate(self._sessions)}
        for child in lv.children:
            if isinstance(child, SessionModalItem) and child.session_id in by_id:
                idx, sess = by_id[child.session_id]
                child.refresh_view(
                    sess,
                    index=idx,
                    is_active=(sess.id == self._active_id),
                    anim_tick=self._tick,
                )

    def _on_tick(self) -> None:
        self._tick += 1
        self._refresh_rows()

    def _selected_session_id(self) -> str | None:
        lv = self.query_one("#sessions-modal-list", ListView)
        item = lv.highlighted_child
        if isinstance(item, SessionModalItem):
            return item.session_id
        return None

    def _selected_session(self) -> AgentSession | None:
        sid = self._selected_session_id()
        if sid is None:
            return None
        return next((s for s in self._sessions if s.id == sid), None)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, SessionModalItem):
            self.dismiss(("switch", event.item.session_id))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "sessions-rename":
            return
        new_title = event.value.strip()
        target_id = self._rename_target_id
        event.input.value = ""
        event.input.remove_class("visible")
        self._rename_target_id = None
        if new_title and target_id is not None:
            sess = next((s for s in self._sessions if s.id == target_id), None)
            if sess is not None:
                sess.rename(new_title)
                if self._on_rename is not None:
                    self._on_rename(sess.id, new_title)
                self._refresh_rows()
        self.query_one("#sessions-modal-list", ListView).focus()

    def action_cursor_down(self) -> None:
        if not self._rename_focused():
            self.query_one("#sessions-modal-list", ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        if not self._rename_focused():
            self.query_one("#sessions-modal-list", ListView).action_cursor_up()

    def action_new_session(self) -> None:
        if not self._rename_focused():
            self.dismiss(("new", None))

    def action_close_selected(self) -> None:
        if self._rename_focused():
            return
        sid = self._selected_session_id()
        if sid is not None:
            self.dismiss(("close", sid))

    def action_start_rename(self) -> None:
        if self._rename_focused():
            return
        sess = self._selected_session()
        if sess is None:
            return
        self._rename_target_id = sess.id
        inp = self.query_one("#sessions-rename", Input)
        inp.value = sess.title
        inp.add_class("visible")
        inp.focus()

    def action_toggle_done(self) -> None:
        if self._rename_focused():
            return
        sess = self._selected_session()
        if sess is None:
            return
        new_done = not sess.done
        sess.set_done(new_done)
        if self._on_toggle_done is not None:
            self._on_toggle_done(sess.id, new_done)
        self._refresh_rows()
        self._refresh_subtitle()

    def action_jump_slot(self, index: int) -> None:
        if self._rename_focused():
            return
        if 0 <= index < len(self._sessions):
            self.dismiss(("switch", self._sessions[index].id))

    def action_cancel(self) -> None:
        inp = self.query_one("#sessions-rename", Input)
        if inp.has_focus:
            inp.value = ""
            inp.remove_class("visible")
            self._rename_target_id = None
            self.query_one("#sessions-modal-list", ListView).focus()
            return
        self.dismiss(None)


class ThinkingPanel(Static):
    """Collapsible monochrome thought trail above the live response."""

    def sync_from_session(self, session: AgentSession | None) -> None:
        if session is None:
            self.remove_class("visible")
            self.update("")
            return

        if session.thinking_buf.strip():
            lines = session.thinking_buf.strip().splitlines()
            preview = lines[-4:]
            txt = Text(no_wrap=False)
            txt.append("◌ Thought (live)...\n", style="bold #c4b5fd")
            txt.append("\n".join(preview), style="italic #a1a1aa")
            self.update(txt)
            self.add_class("visible")
            return

        entry = session.last_thinking
        if entry is None or not entry.text.strip():
            self.remove_class("visible")
            self.update("")
            return

        lines = entry.text.splitlines()
        count_label = "line" if len(lines) == 1 else "lines"
        txt = Text(no_wrap=False)
        if not session.thinking_expanded:
            txt.append(
                f"▸ Thought ({entry.duration_s:.1f}s · {len(lines)} {count_label})  Ctrl+T",
                style="dim #71717a",
            )
        else:
            txt.append(
                f"▾ Thought ({entry.duration_s:.1f}s)  Ctrl+T to collapse\n",
                style="bold #c4b5fd",
            )
            txt.append(entry.text, style="italic #a1a1aa")

        self.update(txt)
        self.add_class("visible")


class TurnStatusLine(Static):
    """Borderless live status line integrated at the bottom of the chat stream."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._session: AgentSession | None = None
        self._tick: int = 0
        self._timer: Timer | None = None

    def on_unmount(self) -> None:
        self._stop_timer()

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def sync_from_session(self, session: AgentSession | None) -> None:
        self._session = session
        if session is not None and session.state in ACTIVE_STATES:
            self.add_class("visible")
            if self._timer is None:
                self._timer = self.set_interval(0.12, self._on_tick)
            self._render_status()
        else:
            self._stop_timer()
            self.remove_class("visible")
            self.update("")

    def _on_tick(self) -> None:
        if self._session is None or self._session.state not in ACTIVE_STATES:
            self.sync_from_session(self._session)
            return
        self._tick += 1
        self._render_status()

    def _render_status(self) -> None:
        sess = self._session
        if sess is None or sess.state not in ACTIVE_STATES:
            self.update("")
            return

        txt = Text(no_wrap=True, overflow="ellipsis")
        st = sess.state
        detail = sess.state_detail
        if st == AgentState.THINKING:
            glyph = _SPINNER_FRAMES[self._tick % len(_SPINNER_FRAMES)]
            txt.append(f"  {glyph} ", style="bold #a78bfa")
            if detail and detail not in ("working...", "reasoning..."):
                txt.append(f"Thinking · {detail}", style="#a1a1aa")
            else:
                txt.append("Thinking…", style="#a1a1aa")
        elif st == AgentState.WRITING:
            glyph = _SPINNER_FRAMES[self._tick % len(_SPINNER_FRAMES)]
            txt.append(f"  {glyph} ", style="bold #4ade80")
            txt.append(f"Writing · {detail or 'file'}…", style="#a1a1aa")
        elif st == AgentState.EXECUTING:
            glyph = _SPINNER_FRAMES[self._tick % len(_SPINNER_FRAMES)]
            txt.append(f"  {glyph} ", style="bold #a78bfa")
            txt.append(f"Running · {detail or 'tool'}…", style="#a1a1aa")
        elif st == AgentState.RESPONDING:
            glyph = _WAVE_FRAMES[self._tick % len(_WAVE_FRAMES)]
            txt.append(f"  {glyph} ", style="bold #a78bfa")
            txt.append("Responding…", style="#a1a1aa")
        elif st == AgentState.PERMISSION:
            txt.append("  ⏳ ", style="bold #fbbf24")
            if detail == "question":
                txt.append("Waiting for your answer…", style="bold #fbbf24")
            else:
                txt.append(f"Waiting for approval · {detail or 'tool'}", style="bold #fbbf24")

        if sess.turn_started_at is not None:
            elapsed = max(0.0, time.monotonic() - sess.turn_started_at)
            txt.append(f"  {elapsed:.1f}s", style="#52525b")

        if sess.prompt_queue:
            txt.append(f"  ·  {len(sess.prompt_queue)} queued", style="#71717a")

        self.update(txt)


class FileChangeItem(ListItem):
    """List row representing a modified/untracked/staged Git file."""

    def __init__(self, change: FileChange) -> None:
        self.change = change
        label = self._format_label(change)
        super().__init__(Label(label))

    @staticmethod
    def _format_label(change: FileChange) -> Text:
        text = Text(no_wrap=True, overflow="ellipsis")
        status_colors = {
            "M": "#fbbf24",
            "A": "#4ade80",
            "D": "#f87171",
            "R": "#d4d4d8",
            "?": "#a1a1aa",
        }
        s_color = status_colors.get(change.status, "#e4e4e7")
        text.append(f"{change.status} ", style=f"bold {s_color}")

        if change.untracked:
            text.append("[?] ", style="#a1a1aa")
        elif change.staged and change.unstaged:
            text.append("[SU]", style="#fbbf24")
            text.append(" ", style="")
        elif change.staged:
            text.append("[S] ", style="bold #4ade80")
        else:
            text.append("[U] ", style="#fbbf24")

        text.append(change.path, style="#e4e4e7")
        if change.additions or change.deletions:
            text.append("  ", style="")
            if change.additions:
                text.append(f"+{change.additions}", style="#4ade80")
            if change.deletions:
                if change.additions:
                    text.append(" ", style="")
                text.append(f"-{change.deletions}", style="#f87171")
        return text


class DiffExplorerPane(Vertical):
    """Keyboard-first collapsible right Git Diff drawer supporting fullscreen mode."""

    BINDINGS = [
        Binding("j", "move_down", "Down", show=False),
        Binding("k", "move_up", "Up", show=False),
        Binding("h", "focus_files", "Files", show=False),
        Binding("l", "focus_diff", "Diff", show=False),
        Binding("tab", "swap_inner_focus", "Pane", show=False),
        Binding("s", "stage_toggle", "Stage/Unstage"),
        Binding("S", "stage_hunk", "Stage Hunk", show=False),
        Binding("x", "revert_selected", "Revert"),
        Binding("X", "revert_hunk", "Revert Hunk", show=False),
        Binding("c", "comment_hunk", "Comment", show=False),
        Binding("C", "send_comments", "Send Comments", show=False),
        Binding("P", "ship_changes", "Commit/Push", show=False),
        Binding("n", "next_hunk", "Next Hunk"),
        Binding("p", "prev_hunk", "Prev Hunk"),
        Binding("f", "toggle_fullscreen", "Fullscreen"),
        Binding("r", "refresh_diffs", "Refresh"),
        Binding("slash", "filter_files", "Filter", show=False),
        Binding("escape", "exit_diff", "Back"),
    ]

    class StageToggleRequested(Message):
        pass

    class HunkStageToggleRequested(Message):
        pass

    class RevertRequested(Message):
        pass

    class HunkRevertRequested(Message):
        pass

    class CommentHunkRequested(Message):
        pass

    class SendCommentsRequested(Message):
        pass

    class ShipRequested(Message):
        pass

    class RefreshRequested(Message):
        pass

    class NextHunkRequested(Message):
        pass

    class PrevHunkRequested(Message):
        pass

    class FullscreenToggleRequested(Message):
        pass

    class ExitDiffRequested(Message):
        pass

    def _filter_focused(self) -> bool:
        filters = self.query("#diff-file-filter")
        return bool(filters and filters.first(Input).has_focus)

    def action_filter_files(self) -> None:
        filters = self.query("#diff-file-filter")
        if not filters:
            return
        inp = filters.first(Input)
        inp.add_class("visible")
        inp.focus()

    def action_move_down(self) -> None:
        if self._filter_focused():
            return
        fl = self.query_one("#file-list", ListView)
        if self.app.focused is fl:
            fl.action_cursor_down()
        else:
            dv = self.query_one("#diff-view", RichLog)
            dv.scroll_to(y=dv.scroll_offset.y + 3, animate=False)

    def action_move_up(self) -> None:
        if self._filter_focused():
            return
        fl = self.query_one("#file-list", ListView)
        if self.app.focused is fl:
            fl.action_cursor_up()
        else:
            dv = self.query_one("#diff-view", RichLog)
            dv.scroll_to(y=max(0, dv.scroll_offset.y - 3), animate=False)

    def action_focus_files(self) -> None:
        self.query_one("#file-list", ListView).focus()

    def action_focus_diff(self) -> None:
        self.query_one("#diff-view", RichLog).focus()

    def action_swap_inner_focus(self) -> None:
        fl = self.query_one("#file-list", ListView)
        dv = self.query_one("#diff-view", RichLog)
        if self.app.focused is fl:
            dv.focus()
        else:
            fl.focus()

    def action_stage_toggle(self) -> None:
        self.post_message(self.StageToggleRequested())

    def action_stage_hunk(self) -> None:
        self.post_message(self.HunkStageToggleRequested())

    def action_revert_selected(self) -> None:
        self.post_message(self.RevertRequested())

    def action_revert_hunk(self) -> None:
        self.post_message(self.HunkRevertRequested())

    def action_comment_hunk(self) -> None:
        self.post_message(self.CommentHunkRequested())

    def action_send_comments(self) -> None:
        self.post_message(self.SendCommentsRequested())

    def action_ship_changes(self) -> None:
        self.post_message(self.ShipRequested())

    def action_refresh_diffs(self) -> None:
        self.post_message(self.RefreshRequested())

    def action_next_hunk(self) -> None:
        self.post_message(self.NextHunkRequested())

    def action_prev_hunk(self) -> None:
        self.post_message(self.PrevHunkRequested())

    def action_toggle_fullscreen(self) -> None:
        self.post_message(self.FullscreenToggleRequested())

    def action_exit_diff(self) -> None:
        if self._filter_focused():
            inp = self.query_one("#diff-file-filter", Input)
            if inp.value:
                inp.value = ""
            else:
                inp.remove_class("visible")
                self.query_one("#file-list", ListView).focus()
            return
        self.post_message(self.ExitDiffRequested())


class ChecklistItemRow(ListItem):
    """Single row inside ChecklistPane."""

    def __init__(self, item: ChecklistItem, index: int) -> None:
        self.item = item
        self.index = index
        txt = Text(no_wrap=True)
        if item.status == "done":
            txt.append("✓ ", style="bold #4ade80")
            txt.append(item.title, style="dim strike #71717a")
        elif item.status == "in_progress":
            txt.append("◐ ", style="bold #fbbf24")
            txt.append(item.title, style="bold #f4f4f5")
        elif item.status == "skipped":
            txt.append("⊘ ", style="dim #52525b")
            txt.append(item.title, style="dim #52525b")
        else:
            txt.append("○ ", style="#a1a1aa")
            txt.append(item.title, style="#e4e4e7")
        if item.owner == "agent":
            txt.append("  ◈", style="dim #a78bfa")
        super().__init__(Label(txt, markup=False))


class ChecklistPane(Vertical):
    """Keyboard-first collapsible right Checklist drawer shared between user & agent."""

    BINDINGS = [
        Binding("j", "move_down", "Down", show=False),
        Binding("k", "move_up", "Up", show=False),
        Binding("space", "toggle_item", "Toggle"),
        Binding("enter", "toggle_item", "Toggle", show=False),
        Binding("m", "cycle_item", "State"),
        Binding("a", "add_item", "Add"),
        Binding("e", "edit_item", "Edit"),
        Binding("d", "delete_item", "Del", show=False),
        Binding("backspace", "delete_item", "Del", show=False),
        Binding("delete", "delete_item", "Del", show=False),
        Binding("J", "move_item_down", "Move Down", show=False),
        Binding("K", "move_item_up", "Move Up", show=False),
        Binding("c", "clear_done", "Clear Done", show=False),
        Binding("x", "clear_all", "Clear All", show=False),
        Binding("s", "send_checklist", "Send"),
        Binding("f", "toggle_fullscreen", "Full"),
        Binding("escape", "exit_checklist", "Back"),
    ]

    class ToggleItemRequested(Message):
        def __init__(self, index: int) -> None:
            super().__init__()
            self.index = index

    class CycleItemRequested(Message):
        def __init__(self, index: int) -> None:
            super().__init__()
            self.index = index

    class AddItemRequested(Message):
        def __init__(self, title: str) -> None:
            super().__init__()
            self.title = title

    class EditItemRequested(Message):
        def __init__(self, index: int, title: str) -> None:
            super().__init__()
            self.index = index
            self.title = title

    class DeleteItemRequested(Message):
        def __init__(self, index: int) -> None:
            super().__init__()
            self.index = index

    class MoveItemRequested(Message):
        def __init__(self, index: int, delta: int) -> None:
            super().__init__()
            self.index = index
            self.delta = delta

    class ClearDoneRequested(Message):
        pass

    class ClearAllRequested(Message):
        pass

    class SendChecklistRequested(Message):
        pass

    class FullscreenToggleRequested(Message):
        pass

    class ExitChecklistRequested(Message):
        pass

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._edit_index: int | None = None

    def _input_focused(self) -> bool:
        inputs = self.query("#checklist-input")
        return bool(inputs and self.app.focused is inputs.first())

    def _selected_index(self) -> int | None:
        lv = self.query_one("#checklist-list", ListView)
        if lv.index is None or lv.index < 0 or lv.index >= len(lv.children):
            return None
        return lv.index

    def open_add_input(self) -> None:
        self._edit_index = None
        inp = self.query_one("#checklist-input", Input)
        inp.placeholder = "New task (Enter save, Esc cancel)..."
        inp.value = ""
        inp.add_class("visible")
        inp.focus()

    def open_edit_input(self, index: int, current_title: str) -> None:
        self._edit_index = index
        inp = self.query_one("#checklist-input", Input)
        inp.placeholder = "Edit task (Enter save, Esc cancel)..."
        inp.value = current_title
        inp.add_class("visible")
        inp.focus()

    def close_input(self) -> None:
        self._edit_index = None
        inp = self.query_one("#checklist-input", Input)
        inp.value = ""
        inp.remove_class("visible")
        self.query_one("#checklist-list", ListView).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "checklist-input":
            return
        event.stop()
        title = " ".join((event.value or "").split()).strip()
        edit_idx = self._edit_index
        self.close_input()
        if not title:
            return
        if edit_idx is not None:
            self.post_message(self.EditItemRequested(edit_idx, title))
        else:
            self.post_message(self.AddItemRequested(title))

    async def render_items(
        self, items: list[ChecklistItem], selected_index: int | None = None
    ) -> None:
        header = self.query_one("#checklist-header", Static)
        empty = self.query_one("#checklist-empty", Static)
        lv = self.query_one("#checklist-list", ListView)

        total = len(items)
        done = sum(1 for it in items if it.status == "done")
        active = sum(1 for it in items if it.status == "in_progress")
        pct = int(round((done / total) * 100)) if total else 0
        bar_w = 8
        filled = int(round((done / total) * bar_w)) if total else 0

        hdr = Text(no_wrap=True)
        hdr.append("◈ ", style="bold #a78bfa")
        hdr.append("Checklist", style="bold #f4f4f5")
        if total:
            hdr.append(f"  ·  {done}/{total}", style="#a1a1aa")
            if active:
                hdr.append(f" · ◐{active}", style="#fbbf24")
            hdr.append("  ")
            hdr.append("█" * filled, style="#4ade80" if done == total else "#a78bfa")
            hdr.append("░" * (bar_w - filled), style="#3f3f46")
            hdr.append(f" {pct}%", style="dim #a1a1aa")
        else:
            hdr.append("  ·  empty", style="dim #71717a")
        header.update(hdr)

        if total == 0:
            empty.remove_class("hidden")
        else:
            empty.add_class("hidden")

        prev_idx = selected_index if selected_index is not None else lv.index
        with lv.prevent(ListView.Highlighted):
            await lv.clear()
            if items:
                await lv.extend([ChecklistItemRow(it, i) for i, it in enumerate(items)])
                target = 0 if prev_idx is None else max(0, min(prev_idx, len(items) - 1))
                lv.index = target

    def action_move_down(self) -> None:
        if self._input_focused():
            return
        self.query_one("#checklist-list", ListView).action_cursor_down()

    def action_move_up(self) -> None:
        if self._input_focused():
            return
        self.query_one("#checklist-list", ListView).action_cursor_up()

    def action_toggle_item(self) -> None:
        if self._input_focused():
            return
        idx = self._selected_index()
        if idx is not None:
            self.post_message(self.ToggleItemRequested(idx))

    def action_cycle_item(self) -> None:
        if self._input_focused():
            return
        idx = self._selected_index()
        if idx is not None:
            self.post_message(self.CycleItemRequested(idx))

    def action_add_item(self) -> None:
        if self._input_focused():
            return
        self.open_add_input()

    def action_edit_item(self) -> None:
        if self._input_focused():
            return
        lv = self.query_one("#checklist-list", ListView)
        idx = self._selected_index()
        if idx is None:
            return
        row = lv.children[idx]
        if isinstance(row, ChecklistItemRow):
            self.open_edit_input(idx, row.item.title)

    def action_delete_item(self) -> None:
        if self._input_focused():
            return
        idx = self._selected_index()
        if idx is not None:
            self.post_message(self.DeleteItemRequested(idx))

    def action_move_item_down(self) -> None:
        if self._input_focused():
            return
        idx = self._selected_index()
        if idx is not None:
            self.post_message(self.MoveItemRequested(idx, 1))

    def action_move_item_up(self) -> None:
        if self._input_focused():
            return
        idx = self._selected_index()
        if idx is not None:
            self.post_message(self.MoveItemRequested(idx, -1))

    def action_clear_done(self) -> None:
        if self._input_focused():
            return
        self.post_message(self.ClearDoneRequested())

    def action_clear_all(self) -> None:
        if self._input_focused():
            return
        self.post_message(self.ClearAllRequested())

    def action_send_checklist(self) -> None:
        if self._input_focused():
            return
        self.post_message(self.SendChecklistRequested())

    def action_toggle_fullscreen(self) -> None:
        if self._input_focused():
            return
        self.post_message(self.FullscreenToggleRequested())

    def action_exit_checklist(self) -> None:
        if self._input_focused():
            self.close_input()
            return
        self.post_message(self.ExitChecklistRequested())


class LauncherItem(ListItem):
    """Selectable agent option inside AgentLauncherModal."""

    def __init__(self, adapter: AgentAdapter, installed: bool) -> None:
        self.adapter = adapter
        self.installed = installed
        txt = Text(no_wrap=True)
        if installed:
            txt.append("● ", style="bold #4ade80")
        else:
            txt.append("○ ", style="#52525b")

        txt.append(f"{adapter.display_name:<26}", style="bold #f4f4f5")
        txt.append(f" [{adapter.transport}]", style="#71717a")
        txt.append("\n  ", style="")
        if installed:
            txt.append(f"Installed on PATH ({' '.join(adapter.default_cmd)})", style="#4ade80")
        else:
            txt.append(f"Not found on PATH ({' '.join(adapter.default_cmd)})", style="#71717a")
        super().__init__(Static(txt, markup=False))


class AgentLauncherModal(ModalScreen[dict | None]):
    """100% keyboard-first launcher for Claude Code & Antigravity CLI."""

    BINDINGS = [
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("p", "cycle_mode", "Mode", show=False),
        Binding("shift+tab", "cycle_mode", "Mode", show=False),
        Binding("right", "cycle_mode", "Next Mode", show=False),
        Binding("left", "prev_mode", "Prev Mode", show=False),
        Binding("1", "pick_mode(0)", "1", show=False),
        Binding("2", "pick_mode(1)", "2", show=False),
        Binding("3", "pick_mode(2)", "3", show=False),
        Binding("4", "pick_mode(3)", "4", show=False),
        Binding("5", "pick_mode(4)", "5", show=False),
        Binding("w", "toggle_worktree", "Worktree", show=False),
        Binding("c", "toggle_continue", "Continue", show=False),
        Binding("m", "toggle_model_input", "Model", show=False),
        Binding("r", "toggle_resume_input", "Resume", show=False),
        Binding("escape", "cancel_or_back", "Cancel", show=False),
    ]

    def __init__(self, initial: bool = False) -> None:
        super().__init__()
        self._initial = initial
        self._availability = detect_installed_adapters()
        order = ("claude", "agy")
        self._ordered: list[AgentAdapter] = [ADAPTERS[k] for k in order if k in ADAPTERS]
        self._selected_adapter: AgentAdapter = self._ordered[0]
        raw_dm = load_settings().get("default_modes")
        self._saved_modes: dict[str, str] = dict(raw_dm) if isinstance(raw_dm, dict) else {}
        self._mode_idx: int = self._default_mode_index(self._selected_adapter)
        self._continue_session: bool = False
        self._use_worktree: bool = False

    def _default_mode_index(self, adapter: AgentAdapter) -> int:
        modes = adapter.permission_modes or ("default",)
        saved = self._saved_modes.get(adapter.name)
        if saved and saved in modes:
            return modes.index(saved)
        if adapter.default_permission_mode in modes:
            return modes.index(adapter.default_permission_mode)
        return 0

    def compose(self):
        title = "◈ Select an Agent" if self._initial else "◈ New Parallel Session"
        subtitle = "Claude Code & Antigravity CLI · ↑↓/jk agent · 1-5/←→/p mode · Enter launch"
        with Vertical(id="launcher-dialog"):
            yield Static(title, id="launcher-title", markup=False)
            yield Static(subtitle, id="launcher-subtitle", markup=False)
            yield ListView(id="launcher-list")
            yield Static("", id="launcher-mode-bar", markup=False)
            yield Static("", id="launcher-config-line", markup=False)
            yield Input(
                id="launcher-model",
                placeholder="Model slug (Enter to launch, Esc to cancel input)...",
                compact=True,
            )
            yield Input(
                id="launcher-resume",
                placeholder="Resume session/conversation ID (Enter to launch, Esc to cancel)...",
                compact=True,
            )
            yield Static(
                "↑↓/jk agent · 1-5/←→/p mode · Enter launch · w worktree · c continue · r resume · m model · Esc cancel",
                classes="modal-hints",
                markup=False,
            )

    async def on_mount(self) -> None:
        lv = self.query_one("#launcher-list", ListView)
        default_idx = 0
        found_preferred = False
        for idx, adapter in enumerate(self._ordered):
            installed = self._availability.get(adapter.name, False)
            await lv.append(LauncherItem(adapter, installed))
            if not found_preferred and installed:
                default_idx = idx
                found_preferred = True
        self._selected_adapter = self._ordered[default_idx]
        self._mode_idx = self._default_mode_index(self._selected_adapter)
        lv.index = default_idx
        self._refresh_config_line()
        lv.focus()

    def _current_modes(self) -> tuple[str, ...]:
        modes = self._selected_adapter.permission_modes
        return modes or ("default",)

    def _current_mode(self) -> str:
        modes = self._current_modes()
        return modes[self._mode_idx % len(modes)]

    def _input_focused(self) -> bool:
        return (
            self.query_one("#launcher-model", Input).has_focus
            or self.query_one("#launcher-resume", Input).has_focus
        )

    def _refresh_config_line(self) -> None:
        modes = self._current_modes()
        mode = self._current_mode()
        info = get_permission_mode_info(mode)

        bar = Text(no_wrap=False)
        bar.append("Mode: ", style="#71717a")
        for idx, slug in enumerate(modes):
            m_info = get_permission_mode_info(slug)
            selected = slug == mode
            if idx > 0:
                bar.append("  ", style="")
            if selected:
                sel_style = m_info.style if m_info.style.startswith("bold") else f"bold {m_info.style}"
                bar.append(f"[{idx + 1} {m_info.icon} {m_info.label}]", style=sel_style)
            else:
                bar.append(f"{idx + 1} {m_info.label}", style="#52525b")
        self.query_one("#launcher-mode-bar", Static).update(bar)

        model_val = self.query_one("#launcher-model", Input).value.strip() or "default"
        resume_val = self.query_one("#launcher-resume", Input).value.strip()
        cfg = Text()
        cfg.append("Mode: ", style="#71717a")
        mode_style = info.style if info.style.startswith("bold") else f"bold {info.style}"
        cfg.append(f"{info.icon} {info.label} ({mode})", style=mode_style)
        cfg.append("   ·   Model: ", style="#71717a")
        cfg.append(model_val, style="bold #e4e4e7")
        if self._use_worktree:
            cfg.append("   ·   ", style="#71717a")
            cfg.append("⎇ isolated worktree", style="bold #c4b5fd")
        if resume_val:
            cfg.append("   ·   Resume: ", style="#71717a")
            cfg.append(resume_val[:12], style="bold #4ade80")
        elif self._continue_session:
            cfg.append("   ·   ", style="#71717a")
            cfg.append("-c continue", style="bold #4ade80")
        self.query_one("#launcher-config-line", Static).update(cfg)

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if isinstance(event.item, LauncherItem):
            if event.item.adapter.name != self._selected_adapter.name:
                self._selected_adapter = event.item.adapter
                self._mode_idx = self._default_mode_index(self._selected_adapter)
                self._refresh_config_line()

    def _emit_choice(self) -> None:
        lv = self.query_one("#launcher-list", ListView)
        item = lv.highlighted_child
        if isinstance(item, LauncherItem):
            adapter = item.adapter
            self._selected_adapter = adapter
        else:
            adapter = self._selected_adapter

        model = self.query_one("#launcher-model", Input).value.strip() or None
        resume_id = self.query_one("#launcher-resume", Input).value.strip() or None
        mode = self._current_mode()
        save_settings({"default_modes": {adapter.name: mode}})
        self.dismiss(
            {
                "adapter_name": adapter.name,
                "model": model,
                "permission_mode": mode,
                "continue_session": self._continue_session and resume_id is None,
                "resume_id": resume_id,
                "use_worktree": self._use_worktree,
            }
        )

    def on_list_view_selected(self, _event: ListView.Selected) -> None:
        self._emit_choice()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id in ("launcher-model", "launcher-resume"):
            self._refresh_config_line()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id in ("launcher-model", "launcher-resume"):
            self._emit_choice()

    def action_cursor_down(self) -> None:
        if not self._input_focused():
            self.query_one("#launcher-list", ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        if not self._input_focused():
            self.query_one("#launcher-list", ListView).action_cursor_up()

    def action_cycle_mode(self) -> None:
        if self._input_focused():
            return
        modes = self._current_modes()
        self._mode_idx = (self._mode_idx + 1) % len(modes)
        self._refresh_config_line()

    def action_prev_mode(self) -> None:
        if self._input_focused():
            return
        modes = self._current_modes()
        self._mode_idx = (self._mode_idx - 1) % len(modes)
        self._refresh_config_line()

    def action_pick_mode(self, idx: int) -> None:
        if self._input_focused():
            return
        modes = self._current_modes()
        if 0 <= idx < len(modes):
            self._mode_idx = idx
            self._refresh_config_line()

    def action_toggle_worktree(self) -> None:
        if self._input_focused():
            return
        self._use_worktree = not self._use_worktree
        self._refresh_config_line()

    def action_toggle_continue(self) -> None:
        if self._input_focused():
            return
        self._continue_session = not self._continue_session
        self._refresh_config_line()

    def action_toggle_model_input(self) -> None:
        resume_inp = self.query_one("#launcher-resume", Input)
        if resume_inp.has_focus:
            return
        inp = self.query_one("#launcher-model", Input)
        if inp.has_class("visible") and self.focused is inp:
            inp.remove_class("visible")
            self.query_one("#launcher-list", ListView).focus()
        else:
            inp.add_class("visible")
            inp.focus()

    def action_toggle_resume_input(self) -> None:
        model_inp = self.query_one("#launcher-model", Input)
        if model_inp.has_focus:
            return
        inp = self.query_one("#launcher-resume", Input)
        if inp.has_class("visible") and self.focused is inp:
            inp.remove_class("visible")
            self.query_one("#launcher-list", ListView).focus()
        else:
            inp.add_class("visible")
            inp.focus()

    def action_cancel_or_back(self) -> None:
        for inp_id in ("#launcher-model", "#launcher-resume"):
            inp = self.query_one(inp_id, Input)
            if self.focused is inp:
                inp.remove_class("visible")
                self.query_one("#launcher-list", ListView).focus()
                return
        self.dismiss(None)


class PermissionModeItem(ListItem):
    """Selectable execution/permission mode row inside PermissionModeModal."""

    def __init__(self, idx: int, mode_slug: str, is_active: bool) -> None:
        self.mode_slug = mode_slug
        info = get_permission_mode_info(mode_slug)
        txt = Text(no_wrap=True)
        if is_active:
            txt.append("● ", style="bold #a78bfa")
        else:
            txt.append("○ ", style="#52525b")
        txt.append(f"{idx} ", style="bold #71717a")
        label_style = info.style if info.style.startswith("bold") else f"bold {info.style}"
        txt.append(f"{info.icon} {info.label}", style=label_style)
        txt.append(f" ({info.slug})", style="#71717a")
        if is_active:
            txt.append("  [ACTIVE]", style="bold #a78bfa")
        if info.dangerous:
            txt.append("  ⚠", style="bold #fbbf24")
        txt.append(f"\n    {info.description}", style="#a1a1aa")
        super().__init__(Static(txt, markup=False))


class PermissionModeModal(ModalScreen[str | None]):
    """100% keyboard-first modal selector for execution/permission modes."""

    BINDINGS = [
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("shift+tab", "next_mode", "Next mode", show=False),
        Binding("1", "pick_index(0)", "1", show=False),
        Binding("2", "pick_index(1)", "2", show=False),
        Binding("3", "pick_index(2)", "3", show=False),
        Binding("4", "pick_index(3)", "4", show=False),
        Binding("5", "pick_index(4)", "5", show=False),
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(self, adapter: AgentAdapter, current_mode: str | None) -> None:
        super().__init__()
        self._adapter = adapter
        self._modes: tuple[str, ...] = adapter.permission_modes or ("default",)
        self._current_mode = current_mode or adapter.default_permission_mode

    def compose(self):
        with Vertical(id="mode-dialog"):
            yield Static(
                f"◈ Execution Mode · {self._adapter.display_name}",
                id="mode-title",
                markup=False,
            )
            yield Static(
                "Choose the agent autonomy level (no action runs until you confirm)",
                id="mode-subtitle",
                markup=False,
            )
            yield ListView(id="mode-list")
            yield Static(
                "↑↓/jk navigate · Shift+Tab next · 1-5 quick pick · Enter confirm · Esc cancel",
                classes="modal-hints",
                markup=False,
            )

    async def on_mount(self) -> None:
        lv = self.query_one("#mode-list", ListView)
        active_idx = 0
        for idx, mode_slug in enumerate(self._modes):
            is_active = mode_slug == self._current_mode
            if is_active:
                active_idx = idx
            await lv.append(PermissionModeItem(idx + 1, mode_slug, is_active))
        lv.index = active_idx
        lv.focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, PermissionModeItem):
            self.dismiss(event.item.mode_slug)

    def action_cursor_down(self) -> None:
        self.query_one("#mode-list", ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#mode-list", ListView).action_cursor_up()

    def action_next_mode(self) -> None:
        lv = self.query_one("#mode-list", ListView)
        if not self._modes:
            return
        cur = 0 if lv.index is None else lv.index
        lv.index = (cur + 1) % len(self._modes)

    def action_pick_index(self, idx: int) -> None:
        if 0 <= idx < len(self._modes):
            self.dismiss(self._modes[idx])

    def action_cancel(self) -> None:
        self.dismiss(None)


class ResumeConversationItem(ListItem):
    """Row representing a saved Claude Code or Antigravity conversation in ResumeConversationModal."""

    def __init__(
        self,
        idx: int,
        conversation: SavedConversation,
        *,
        show_workspace: bool = False,
    ) -> None:
        self.conversation = conversation
        txt = Text(no_wrap=True, overflow="ellipsis")
        txt.append(f"{idx} ", style="bold #71717a")
        badge_style = "bold #c4b5fd" if conversation.adapter == "claude" else "bold #a78bfa"
        txt.append(conversation.adapter, style=badge_style)
        txt.append(" · ", style="#3f3f46")
        if conversation.done:
            txt.append("✓ ", style="bold #4ade80")
        title_clean = conversation.title.strip() or f"{conversation.adapter} · {conversation.id[:8]}"
        if len(title_clean) > 54:
            title_clean = title_clean[:53].rstrip() + "…"
        txt.append(title_clean, style="#a1a1aa" if conversation.done else "bold #f4f4f5")
        age = format_relative_time(conversation.updated_at)
        if age:
            txt.append(f"  {age}", style="#71717a")

        meta_parts: list[str] = [conversation.id[:8]]
        if conversation.done:
            meta_parts.append("done")
        if conversation.git_branch:
            meta_parts.append(f"⎇ {conversation.git_branch}")
        if conversation.turns > 0:
            meta_parts.append(f"{conversation.turns} turns")
        if conversation.model:
            meta_parts.append(conversation.model)
        if show_workspace and conversation.cwd:
            ws_name = conversation.cwd.rstrip("/").rsplit("/", 1)[-1] or conversation.cwd
            meta_parts.append(f"📁 {ws_name}")
        txt.append("\n   " + " · ".join(meta_parts), style="dim #71717a")
        super().__init__(Static(txt, markup=False))


class ResumeConversationModal(ModalScreen[tuple[str, SavedConversation] | None]):
    """100% keyboard-first modal browser to resume, rename, finish, or delete conversations."""

    BINDINGS = [
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("o", "open_new_session", "New tab", show=False),
        Binding("e", "start_rename", "Rename", show=False),
        Binding("m", "toggle_done", "Done", show=False),
        Binding("h", "toggle_hide_done", "Hide done", show=False),
        Binding("d", "delete_selected", "Delete", show=False),
        Binding("delete", "delete_selected", "Delete", show=False),
        Binding("slash", "toggle_filter", "Filter", show=False),
        Binding("f", "cycle_agent_filter", "Agent filter", show=False),
        Binding("a", "toggle_all_workspaces", "All workspaces", show=False),
        Binding("r", "refresh_list", "Refresh", show=False),
        Binding("1", "pick_index(0)", "1", show=False),
        Binding("2", "pick_index(1)", "2", show=False),
        Binding("3", "pick_index(2)", "3", show=False),
        Binding("4", "pick_index(3)", "4", show=False),
        Binding("5", "pick_index(4)", "5", show=False),
        Binding("6", "pick_index(5)", "6", show=False),
        Binding("7", "pick_index(6)", "7", show=False),
        Binding("8", "pick_index(7)", "8", show=False),
        Binding("9", "pick_index(8)", "9", show=False),
        Binding("escape", "cancel_or_unfocus", "Cancel", show=False),
    ]

    def __init__(
        self,
        cwd: Path,
        active_adapter: str | None = None,
        agy_base_cmd: list[str] | None = None,
    ) -> None:
        super().__init__()
        self._cwd = cwd
        self._active_adapter = active_adapter
        self._agy_base_cmd = list(agy_base_cmd) if agy_base_cmd else None
        self._all_items: list[SavedConversation] = []
        self._filtered_items: list[SavedConversation] = []
        self._agent_filter: str | None = None
        self._all_workspaces: bool = False
        self._hide_done: bool = False
        self._pending_delete_key: tuple[str, str] | None = None
        self._rename_target: SavedConversation | None = None
        self._loading: bool = True

    def compose(self):
        with Vertical(id="resume-dialog"):
            yield Static("◈ Resume Conversation", id="resume-title", markup=False)
            yield Static("Loading conversations…", id="resume-subtitle", markup=False)
            yield Input(
                id="resume-filter",
                placeholder="Filter by title, ID, branch, or model… (Enter list · Esc back)",
                compact=True,
            )
            yield Input(
                id="resume-rename",
                placeholder="Rename conversation (Enter save · Esc cancel)…",
                compact=True,
            )
            yield ListView(id="resume-list")
            yield RichLog(id="resume-preview", highlight=False, markup=False, wrap=True)
            yield Static(
                "↑↓/jk · Enter resume · o tab · e rename · m done · d delete · h hide ✓ · / filter · f agent · a folders · Esc",
                classes="modal-hints",
                markup=False,
            )

    async def on_mount(self) -> None:
        self.query_one("#resume-list", ListView).focus()
        self.run_worker(self._load_conversations(), exclusive=True)

    async def _load_conversations(self) -> None:
        self._loading = True
        self._pending_delete_key = None
        self._update_subtitle()
        items = await discover_conversations(
            self._cwd,
            adapter=None,
            agy_base_cmd=self._agy_base_cmd,
            include_all_workspaces=self._all_workspaces,
            limit=50,
        )
        self._all_items = items
        self._loading = False
        await self._rebuild_list()

    def _update_subtitle(self) -> None:
        if self._pending_delete_key is not None:
            self.query_one("#resume-subtitle", Static).update(
                "⚠ Press 'd' again to permanently delete · Esc cancel"
            )
            return
        agent_label = self._agent_filter or "All"
        scope_label = "all folders" if self._all_workspaces else (self._cwd.name or str(self._cwd))
        if self._loading:
            msg = f"Loading · Agent: {agent_label} · Folder: {scope_label}…"
        else:
            count = len(self._filtered_items)
            done_total = sum(1 for c in self._all_items if c.done)
            hide_note = " · ✓ hidden" if self._hide_done else ""
            done_note = f" ({done_total} ✓)" if done_total else ""
            msg = f"{count} conversation(s){done_note} · Agent: {agent_label} · Folder: {scope_label}{hide_note}"
        self.query_one("#resume-subtitle", Static).update(msg)

    async def _rebuild_list(
        self,
        preserve_key: tuple[str, str] | None = None,
    ) -> None:
        query = self.query_one("#resume-filter", Input).value.strip().lower()
        lv = self.query_one("#resume-list", ListView)
        filtered: list[SavedConversation] = []
        for conv in self._all_items:
            if self._hide_done and conv.done:
                continue
            if self._agent_filter and conv.adapter != self._agent_filter:
                continue
            if query:
                haystack = " ".join(
                    p for p in (conv.title, conv.id, conv.git_branch or "", conv.model or "", conv.cwd) if p
                ).lower()
                if query not in haystack:
                    continue
            filtered.append(conv)

        self._filtered_items = filtered
        self._update_subtitle()

        await lv.clear()
        if not filtered:
            msg = "No saved conversations found for this filter."
            self._render_preview(None, empty_message=msg)
            return

        target_idx = 0
        for idx, conv in enumerate(filtered, start=1):
            await lv.append(
                ResumeConversationItem(idx, conv, show_workspace=self._all_workspaces)
            )
            if preserve_key is not None and (conv.adapter, conv.id) == preserve_key:
                target_idx = idx - 1
        lv.index = target_idx
        self._render_preview(filtered[target_idx])
        if not self._input_focused():
            lv.focus()

    def _render_preview(
        self,
        conv: SavedConversation | None,
        *,
        empty_message: str = "",
    ) -> None:
        prev = self.query_one("#resume-preview", RichLog)
        prev.clear()
        if conv is None:
            if empty_message:
                prev.write(Text(empty_message, style="dim #71717a"))
            return

        header = Text()
        header.append(f"{conv.adapter}", style="bold #c4b5fd")
        header.append(f" · {conv.id}", style="dim #71717a")
        if conv.done:
            header.append(" · ✓ done", style="bold #4ade80")
        if conv.cwd:
            header.append(f" · {conv.cwd}", style="dim #52525b")
        prev.write(header)

        if not conv.preview:
            prev.write(Text("  (No local text preview — full resume by ID)", style="dim #52525b"))
            return

        for turn in conv.preview[-4:]:
            row = Text()
            if turn.role == "user":
                row.append("❯ ", style="bold #a78bfa")
                row.append(turn.text, style="#e4e4e7")
            else:
                row.append("↳ ", style="dim #71717a")
                row.append(turn.text, style="#a1a1aa")
            prev.write(row)

    def _highlighted_conversation(self) -> SavedConversation | None:
        lv = self.query_one("#resume-list", ListView)
        item = lv.highlighted_child
        if isinstance(item, ResumeConversationItem):
            return item.conversation
        return None

    def _input_focused(self) -> bool:
        return (
            self.query_one("#resume-filter", Input).has_focus
            or self.query_one("#resume-rename", Input).has_focus
        )

    def _filter_focused(self) -> bool:
        return self._input_focused()

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if isinstance(event.item, ResumeConversationItem):
            conv = event.item.conversation
            key = (conv.adapter, conv.id)
            if self._pending_delete_key is not None and self._pending_delete_key != key:
                self._pending_delete_key = None
                self._update_subtitle()
            self._render_preview(conv)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, ResumeConversationItem):
            self.dismiss(("resume", event.item.conversation))

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "resume-filter":
            self._pending_delete_key = None
            self.run_worker(self._rebuild_list(), exclusive=False)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "resume-filter":
            self.query_one("#resume-list", ListView).focus()
            return
        if event.input.id == "resume-rename":
            new_title = event.value.strip()
            target = self._rename_target
            event.input.value = ""
            event.input.remove_class("visible")
            self._rename_target = None
            if target is not None and new_title:
                if rename_conversation(target.adapter, target.id, new_title):
                    target.title = new_title
                self.run_worker(self._rebuild_list((target.adapter, target.id)), exclusive=False)
            else:
                self.query_one("#resume-list", ListView).focus()

    def action_cursor_down(self) -> None:
        if not self._input_focused():
            self.query_one("#resume-list", ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        if not self._input_focused():
            self.query_one("#resume-list", ListView).action_cursor_up()

    def action_open_new_session(self) -> None:
        if self._input_focused():
            return
        conv = self._highlighted_conversation()
        if conv is not None:
            self.dismiss(("new", conv))

    def action_start_rename(self) -> None:
        if self._input_focused():
            return
        conv = self._highlighted_conversation()
        if conv is None:
            return
        self._pending_delete_key = None
        self._rename_target = conv
        inp = self.query_one("#resume-rename", Input)
        inp.value = conv.title
        inp.add_class("visible")
        inp.focus()

    def action_toggle_done(self) -> None:
        if self._input_focused():
            return
        conv = self._highlighted_conversation()
        if conv is None:
            return
        self._pending_delete_key = None
        conv.done = not conv.done
        set_conversation_done(conv.adapter, conv.id, conv.done)
        self.run_worker(self._rebuild_list((conv.adapter, conv.id)), exclusive=False)

    def action_toggle_hide_done(self) -> None:
        if self._input_focused():
            return
        self._pending_delete_key = None
        self._hide_done = not self._hide_done
        self.run_worker(self._rebuild_list(), exclusive=False)

    def action_delete_selected(self) -> None:
        if self._input_focused():
            return
        conv = self._highlighted_conversation()
        if conv is None:
            return
        key = (conv.adapter, conv.id)
        if self._pending_delete_key != key:
            self._pending_delete_key = key
            self._update_subtitle()
            return
        self._pending_delete_key = None
        delete_conversation(conv.adapter, conv.id, self._cwd)
        self._all_items = [
            c for c in self._all_items if not (c.adapter == conv.adapter and c.id == conv.id)
        ]
        self.run_worker(self._rebuild_list(), exclusive=False)

    def action_toggle_filter(self) -> None:
        if self._input_focused():
            return
        self._pending_delete_key = None
        inp = self.query_one("#resume-filter", Input)
        inp.add_class("visible")
        inp.focus()

    def action_cycle_agent_filter(self) -> None:
        if self._input_focused():
            return
        self._pending_delete_key = None
        order = (None, "claude", "agy")
        cur_idx = order.index(self._agent_filter) if self._agent_filter in order else 0
        self._agent_filter = order[(cur_idx + 1) % len(order)]
        self.run_worker(self._rebuild_list(), exclusive=False)

    def action_toggle_all_workspaces(self) -> None:
        if self._input_focused():
            return
        self._pending_delete_key = None
        self._all_workspaces = not self._all_workspaces
        self.run_worker(self._load_conversations(), exclusive=True)

    def action_refresh_list(self) -> None:
        if self._input_focused():
            return
        self._pending_delete_key = None
        self.run_worker(self._load_conversations(), exclusive=True)

    def action_pick_index(self, idx: int) -> None:
        if self._input_focused():
            return
        if 0 <= idx < len(self._filtered_items):
            self.dismiss(("resume", self._filtered_items[idx]))

    def action_cancel_or_unfocus(self) -> None:
        if self._pending_delete_key is not None:
            self._pending_delete_key = None
            self._update_subtitle()
            return
        rename_inp = self.query_one("#resume-rename", Input)
        if rename_inp.has_focus:
            rename_inp.value = ""
            rename_inp.remove_class("visible")
            self._rename_target = None
            self.query_one("#resume-list", ListView).focus()
            return
        inp = self.query_one("#resume-filter", Input)
        if inp.has_focus:
            if inp.value:
                inp.value = ""
            inp.remove_class("visible")
            self.query_one("#resume-list", ListView).focus()
            return
        self.dismiss(None)


class ConfirmRevertModal(ModalScreen[bool]):
    """Keyboard-only confirmation before reverting a hunk/file or deleting an untracked file."""

    BINDINGS = [
        Binding("y", "confirm", "Confirm", show=False),
        Binding("enter", "confirm", "Confirm", show=False),
        Binding("n", "cancel", "Cancel", show=False),
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(
        self,
        path: str,
        untracked: bool = False,
        *,
        hunk_header: str | None = None,
    ) -> None:
        super().__init__()
        self._path = path
        self._untracked = untracked
        self._hunk_header = hunk_header

    def compose(self):
        if self._hunk_header:
            action_word = "Revert hunk in"
            body = (
                f"Target: {self._path}\n"
                f"Hunk: {self._hunk_header}\n"
                "This will discard edits in this hunk and cannot be undone."
            )
        else:
            action_word = "Delete untracked file" if self._untracked else "Revert changes in"
            body = (
                f"Target: {self._path}\n"
                "This will discard local edits on disk and cannot be undone."
            )
        with Vertical(id="revert-dialog"):
            yield Static(f"⚠ {action_word}?", id="revert-title", markup=False)
            yield Static(body, id="revert-body", markup=False)
            yield Static(
                "y / Enter confirm  ·  n / Esc cancel",
                classes="modal-hints",
                markup=False,
            )

    def action_cancel(self) -> None:
        self.dismiss(False)

    def action_confirm(self) -> None:
        self.dismiss(True)


class DiffCommentModal(ModalScreen[tuple[str, str] | None]):
    """100% keyboard-first modal to annotate a modified file for agent review."""

    BINDINGS = [
        Binding("ctrl+a", "queue_comment", "Queue", show=False, priority=True),
        Binding("escape", "cancel", "Cancel", show=False, priority=True),
    ]

    def __init__(
        self,
        path: str,
        *,
        additions: int = 0,
        deletions: int = 0,
        status_label: str = "",
    ) -> None:
        super().__init__()
        self._path = path
        self._additions = additions
        self._deletions = deletions
        self._status_label = status_label

    def compose(self):
        meta_parts = ["Scope: entire file", f"+{self._additions} -{self._deletions}"]
        if self._status_label:
            meta_parts.append(self._status_label)
        with Vertical(id="comment-dialog"):
            yield Static(
                f"◈ Review comment · {self._path}",
                id="comment-title",
                markup=False,
            )
            yield Static(
                "  ·  ".join(meta_parts),
                id="comment-file-meta",
                markup=False,
            )
            yield CommandInput(
                id="comment-input",
                placeholder="Explain what needs to change in this file (Shift+Enter = newline · Enter = send · Ctrl+A = batch)…",
                min_height=4,
                max_height=10,
                enable_history=False,
            )
            yield Static(
                "Enter send immediately  ·  Shift+Enter newline  ·  Ctrl+A add to batch (C send all)  ·  Esc cancel",
                classes="modal-hints",
                markup=False,
            )

    def on_mount(self) -> None:
        inp = self.query_one("#comment-input", CommandInput)
        inp.sync_height()
        inp.focus()

    def on_command_input_submitted(self, event: CommandInput.Submitted) -> None:
        if event.input.id == "comment-input":
            text = event.value.strip()
            self.dismiss(("send", text) if text else None)

    def action_queue_comment(self) -> None:
        text = self.query_one("#comment-input", CommandInput).value.strip()
        if text:
            self.dismiss(("queue", text))

    def action_cancel(self) -> None:
        self.dismiss(None)


class ShipDiffModal(ModalScreen[dict[str, object] | None]):
    """100% keyboard-first modal to validate agent diffs and commit/push directly or via agent."""

    BINDINGS = [
        Binding("ctrl+g", "ship_via_agent", "Agent", show=False, priority=True),
        Binding("ctrl+f", "toggle_scope", "Scope", show=False, priority=True),
        Binding("tab", "toggle_push", "Push", show=False, priority=True),
        Binding("ctrl+y", "toggle_mark_done", "Done", show=False, priority=True),
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(
        self,
        repo_state: RepoState,
        publish_info: GitPublishInfo,
        *,
        has_active_session: bool = True,
        default_push: bool = True,
        is_worktree: bool = False,
    ) -> None:
        super().__init__()
        self._repo_state = repo_state
        self._publish_info = publish_info
        self._has_active_session = has_active_session
        self._is_worktree = is_worktree
        self._has_changes = len(repo_state.files) > 0
        self._staged_count = sum(1 for f in repo_state.files if f.staged)
        self._unstaged_count = sum(1 for f in repo_state.files if f.unstaged or f.untracked)
        self._stage_all = self._staged_count == 0
        self._can_toggle_scope = self._staged_count > 0 and self._unstaged_count > 0
        self._can_push = (not publish_info.detached) and (
            publish_info.upstream is not None or publish_info.remote is not None
        )
        self._do_push = (True if not self._has_changes else default_push) and self._can_push
        self._mark_done = False

    def _build_summary_text(self) -> Text:
        info = self._publish_info
        txt = Text(no_wrap=False)
        txt.append("Branch: ", style="#71717a")
        txt.append(info.branch, style="bold #c4b5fd")
        if self._is_worktree:
            txt.append(" [worktree]", style="#a78bfa")
        txt.append("  →  ", style="#52525b")
        if info.detached:
            txt.append("detached HEAD (push unavailable)", style="#fbbf24")
        elif info.upstream:
            txt.append(info.upstream, style="#4ade80")
        elif info.remote:
            txt.append(f"new upstream {info.remote}/{info.branch}", style="#fbbf24")
        else:
            txt.append("no remote configured", style="#f87171")

        if info.ahead or info.behind:
            txt.append("  ·  ", style="#52525b")
            if info.ahead:
                txt.append(f"↑{info.ahead}", style="bold #4ade80")
            if info.behind:
                if info.ahead:
                    txt.append(" ", style="#52525b")
                txt.append(f"↓{info.behind}", style="bold #fbbf24")

        if self._has_changes:
            files = self._repo_state.files
            txt.append(
                f"\n{len(files)} modified file(s) · +{self._repo_state.total_additions} -{self._repo_state.total_deletions}",
                style="#e4e4e7",
            )
            txt.append(
                f"  ({self._staged_count} staged, {self._unstaged_count} unstaged)",
                style="#71717a",
            )
            for fc in files[:5]:
                txt.append(f"\n  {fc.status} {fc.path}", style="#a1a1aa")
            if len(files) > 5:
                txt.append(f"\n  … (+{len(files) - 5} more)", style="#71717a")
        else:
            txt.append(
                "\n✓ Clean working tree · local commits ready to push.",
                style="#4ade80",
            )
        return txt

    def _refresh_lines(self, *, error_msg: str | None = None) -> None:
        opts = Text(no_wrap=False)
        if self._has_changes:
            opts.append("[Ctrl+F] Scope: ", style="#71717a")
            if self._stage_all:
                opts.append("stage all (git add -A)", style="bold #e4e4e7")
            else:
                opts.append(f"staged only ({self._staged_count})", style="bold #c4b5fd")
            if not self._can_toggle_scope:
                opts.append(" (auto)", style="#52525b")
            opts.append("   ·   ", style="#52525b")

        opts.append("[Tab] Push: ", style="#71717a")
        if not self._can_push:
            opts.append("UNAVAILABLE", style="bold #f87171")
        elif self._do_push:
            opts.append("ON", style="bold #4ade80")
        else:
            opts.append("OFF (local commit)", style="#a1a1aa")

        if self._has_active_session:
            opts.append("   ·   [Ctrl+Y] Done: ", style="#71717a")
            if self._mark_done:
                opts.append("✓ mark done", style="bold #a78bfa")
            else:
                opts.append("no", style="#71717a")

        self.query_one("#ship-options", Static).update(opts)

        action_txt = Text(no_wrap=False)
        if error_msg:
            action_txt.append(error_msg, style="bold #f87171")
        elif not self._has_changes:
            if self._can_push:
                target = self._publish_info.upstream or f"{self._publish_info.remote}/{self._publish_info.branch}"
                action_txt.append("Enter → ", style="bold #c4b5fd")
                action_txt.append(f"Direct Git: git push → {target}", style="#4ade80")
            else:
                action_txt.append("Cannot push (no remote or detached HEAD).", style="#f87171")
        else:
            msg = self.query_one("#ship-message", Input).value.strip()
            push_verb = " + push" if self._do_push else ""
            if msg:
                scope_verb = "stage + commit" if self._stage_all else "commit staged"
                action_txt.append("Enter → ", style="bold #4ade80")
                action_txt.append(f"Direct Git: {scope_verb}{push_verb}", style="#e4e4e7")
                if self._has_active_session:
                    action_txt.append("   ·   Ctrl+G → via agent", style="#a78bfa")
            elif self._has_active_session:
                action_txt.append("Enter / Ctrl+G → ", style="bold #a78bfa")
                action_txt.append(f"Agent validates, commits{push_verb}", style="#e4e4e7")
            else:
                action_txt.append("Enter a commit message to run direct Git.", style="#fbbf24")

        self.query_one("#ship-action-line", Static).update(action_txt)

    def compose(self):
        with Vertical(id="ship-dialog"):
            yield Static(
                f"◈ Validate & Push · {self._publish_info.branch}",
                id="ship-title",
                markup=False,
            )
            yield Static(self._build_summary_text(), id="ship-summary")
            yield Static("", id="ship-options")
            if self._has_changes:
                yield Input(
                    id="ship-message",
                    placeholder="Commit message (empty + Enter = auto agent · filled + Enter = direct Git)…",
                    compact=True,
                )
            yield Static("", id="ship-action-line")
            yield Static(
                "Enter confirm · Ctrl+G via agent · Ctrl+F scope · Tab push · Ctrl+Y done · Esc",
                classes="modal-hints",
                markup=False,
            )

    def on_mount(self) -> None:
        self._refresh_lines()
        if self._has_changes:
            self.query_one("#ship-message", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "ship-message":
            self._refresh_lines()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "ship-message":
            self._submit_ship(force_agent=False)

    def on_key(self, event: events.Key) -> None:
        if not self._has_changes and event.key == "enter":
            event.stop()
            self._submit_ship(force_agent=False)

    def _submit_ship(self, *, force_agent: bool) -> None:
        msg = self.query_one("#ship-message", Input).value.strip() if self._has_changes else ""
        if force_agent:
            if not self._has_active_session:
                self._refresh_lines(error_msg="✖ No active agent session to delegate to.")
                return
            self.dismiss(
                {
                    "mode": "agent",
                    "message": msg,
                    "stage_all": self._stage_all,
                    "push": self._do_push,
                    "mark_done": self._mark_done,
                }
            )
            return

        if not self._has_changes:
            if not self._can_push:
                self._refresh_lines(error_msg="✖ Cannot push (no remote or detached HEAD).")
                return
            self.dismiss(
                {
                    "mode": "direct",
                    "message": "",
                    "stage_all": False,
                    "push": True,
                    "mark_done": self._mark_done,
                }
            )
            return

        if msg:
            self.dismiss(
                {
                    "mode": "direct",
                    "message": msg,
                    "stage_all": self._stage_all,
                    "push": self._do_push,
                    "mark_done": self._mark_done,
                }
            )
            return

        if self._has_active_session:
            self.dismiss(
                {
                    "mode": "agent",
                    "message": "",
                    "stage_all": self._stage_all,
                    "push": self._do_push,
                    "mark_done": self._mark_done,
                }
            )
            return

        self._refresh_lines(error_msg="✖ Enter a commit message (no active agent session).")

    def action_ship_via_agent(self) -> None:
        self._submit_ship(force_agent=True)

    def action_toggle_scope(self) -> None:
        if self._has_changes and self._can_toggle_scope:
            self._stage_all = not self._stage_all
            self._refresh_lines()

    def action_toggle_push(self) -> None:
        if self._has_changes and self._can_push:
            self._do_push = not self._do_push
            self._refresh_lines()

    def action_toggle_mark_done(self) -> None:
        if self._has_active_session:
            self._mark_done = not self._mark_done
            self._refresh_lines()

    def action_cancel(self) -> None:
        self.dismiss(None)


class PermissionModal(ModalScreen[tuple[str, bool]]):
    """Keyboard-only modal for approving or denying an agent tool request."""

    BINDINGS = [
        Binding("y", "allow_once", "Allow once", show=False),
        Binding("a", "allow_session", "Allow session", show=False),
        Binding("n", "deny", "Deny", show=False),
        Binding("escape", "deny", "Deny", show=False),
    ]

    def __init__(self, request: PermissionRequestEvent) -> None:
        super().__init__()
        self._request = request

    def compose(self):
        req = self._request
        try:
            pretty = json.dumps(req.raw_input, indent=2, ensure_ascii=False)
        except Exception:
            pretty = str(req.raw_input)
        if len(pretty) > 700:
            pretty = pretty[:697] + "..."

        hint = "y allow once  ·  "
        if req.suggestions:
            hint += "a allow session  ·  "
        hint += "n / Esc deny"

        with Vertical(id="perm-dialog"):
            yield Static(f"⏳ Permission requested: {req.tool_name}", id="perm-title", markup=False)
            if req.reason:
                yield Static(req.reason, id="perm-reason", markup=False)
            yield Static(pretty, id="perm-params", markup=False)
            yield Static(hint, classes="modal-hints", markup=False)

    def action_allow_once(self) -> None:
        self.dismiss(("allow", False))

    def action_allow_session(self) -> None:
        if self._request.suggestions:
            self.dismiss(("allow", True))
        else:
            self.dismiss(("allow", False))

    def action_deny(self) -> None:
        self.dismiss(("deny", False))


class _QuestionOptionItem(ListItem):
    """Selectable option inside AskUserQuestionModal."""

    def __init__(self, index: int, label: str, description: str = "", is_custom: bool = False) -> None:
        self.option_index = index
        self.option_label = label
        self.description = description
        self.is_custom = is_custom
        self._widget = Static("", markup=False)
        super().__init__(self._widget)

    def render_option(self, multi_select: bool, selected: bool) -> None:
        txt = Text(no_wrap=True, overflow="ellipsis")
        if self.is_custom:
            txt.append("  [o] ", style="#71717a")
            txt.append(self.option_label, style="#d4d4d8")
        else:
            if multi_select:
                mark = "[x] " if selected else "[ ] "
                txt.append(mark, style="bold #4ade80" if selected else "#71717a")
            txt.append(f"[{self.option_index + 1}] ", style="#71717a")
            txt.append(self.option_label, style="bold #fafafa" if selected else "#f4f4f5")
            if self.description:
                txt.append(f"\n      {self.description}", style="#71717a")
        self._widget.update(txt)


class AskUserQuestionModal(ModalScreen[dict[str, str] | None]):
    """100% keyboard-first modal answering AskUserQuestion control requests."""

    BINDINGS = [
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("space", "toggle_current", "Toggle", show=False),
        Binding("o", "open_custom", "Custom", show=False),
        Binding("escape", "cancel_or_close", "Cancel", show=False),
        Binding("1", "pick_num(0)", "1", show=False),
        Binding("2", "pick_num(1)", "2", show=False),
        Binding("3", "pick_num(2)", "3", show=False),
        Binding("4", "pick_num(3)", "4", show=False),
        Binding("5", "pick_num(4)", "5", show=False),
        Binding("6", "pick_num(5)", "6", show=False),
        Binding("7", "pick_num(6)", "7", show=False),
        Binding("8", "pick_num(7)", "8", show=False),
        Binding("9", "pick_num(8)", "9", show=False),
    ]

    def __init__(self, event: AskUserQuestionEvent) -> None:
        super().__init__()
        self._event = event
        self._q_idx = 0
        self._answers: dict[str, str] = {}
        self._selected: set[int] = set()

    def compose(self):
        with Vertical(id="question-dialog"):
            yield Static("", id="question-title", markup=False)
            yield Static("", id="question-prompt", markup=False)
            yield ListView(id="question-list")
            yield Input(
                id="question-custom",
                placeholder="Type your answer and press Enter (Esc to return)...",
                compact=True,
            )
            yield Static("", id="question-hints", classes="modal-hints", markup=False)

    async def on_mount(self) -> None:
        await self._render_current_question()

    async def _render_current_question(self) -> None:
        questions = self._event.questions
        if self._q_idx >= len(questions):
            self.dismiss(self._answers)
            return

        q = questions[self._q_idx]
        self._selected.clear()
        hdr = f" [{q.header}]" if q.header else ""
        self.query_one("#question-title", Static).update(
            f"❓ Question {self._q_idx + 1}/{len(questions)}{hdr}"
        )
        self.query_one("#question-prompt", Static).update(q.question)

        custom_inp = self.query_one("#question-custom", Input)
        custom_inp.value = ""
        custom_inp.remove_class("visible")

        lv = self.query_one("#question-list", ListView)
        await lv.clear()
        for idx, opt in enumerate(q.options):
            item = _QuestionOptionItem(idx, opt.label, opt.description)
            item.render_option(multi_select=q.multi_select, selected=False)
            await lv.append(item)

        custom_item = _QuestionOptionItem(len(q.options), "Other (custom response)...", is_custom=True)
        custom_item.render_option(multi_select=False, selected=False)
        await lv.append(custom_item)

        hints = (
            "↑↓/jk nav · Space toggle · Enter confirm · o custom · Esc cancel"
            if q.multi_select
            else "↑↓/jk nav · 1-9/Enter select · o custom · Esc cancel"
        )
        self.query_one("#question-hints", Static).update(hints)
        if lv.children:
            lv.index = 0
        lv.focus()

    async def _submit_answer(self, answer_text: str) -> None:
        q = self._event.questions[self._q_idx]
        self._answers[q.question] = answer_text
        self._q_idx += 1
        if self._q_idx >= len(self._event.questions):
            self.dismiss(self._answers)
        else:
            await self._render_current_question()

    def _refresh_option_items(self) -> None:
        q = self._event.questions[self._q_idx]
        lv = self.query_one("#question-list", ListView)
        for child in lv.children:
            if isinstance(child, _QuestionOptionItem) and not child.is_custom:
                child.render_option(
                    multi_select=q.multi_select,
                    selected=(child.option_index in self._selected),
                )

    async def on_list_view_selected(self, event: ListView.Selected) -> None:
        item = event.item
        if not isinstance(item, _QuestionOptionItem):
            return
        if item.is_custom:
            self.action_open_custom()
            return
        q = self._event.questions[self._q_idx]
        if q.multi_select:
            if not self._selected:
                self._selected.add(item.option_index)
            chosen = [q.options[i].label for i in sorted(self._selected) if 0 <= i < len(q.options)]
            await self._submit_answer(", ".join(chosen))
        else:
            await self._submit_answer(item.option_label)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "question-custom":
            val = event.value.strip()
            if val:
                await self._submit_answer(val)

    def action_cursor_down(self) -> None:
        if not self.query_one("#question-custom", Input).has_class("visible"):
            self.query_one("#question-list", ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        if not self.query_one("#question-custom", Input).has_class("visible"):
            self.query_one("#question-list", ListView).action_cursor_up()

    def action_toggle_current(self) -> None:
        q = self._event.questions[self._q_idx]
        if not q.multi_select:
            return
        lv = self.query_one("#question-list", ListView)
        item = lv.highlighted_child
        if isinstance(item, _QuestionOptionItem) and not item.is_custom:
            if item.option_index in self._selected:
                self._selected.remove(item.option_index)
            else:
                self._selected.add(item.option_index)
            self._refresh_option_items()

    async def action_pick_num(self, index: int) -> None:
        custom_inp = self.query_one("#question-custom", Input)
        if custom_inp.has_class("visible"):
            return
        q = self._event.questions[self._q_idx]
        if not (0 <= index < len(q.options)):
            return
        if q.multi_select:
            if index in self._selected:
                self._selected.remove(index)
            else:
                self._selected.add(index)
            self._refresh_option_items()
        else:
            await self._submit_answer(q.options[index].label)

    def action_open_custom(self) -> None:
        inp = self.query_one("#question-custom", Input)
        inp.add_class("visible")
        inp.focus()

    def action_cancel_or_close(self) -> None:
        inp = self.query_one("#question-custom", Input)
        if inp.has_class("visible") and self.focused is inp:
            inp.remove_class("visible")
            self.query_one("#question-list", ListView).focus()
            return
        self.dismiss(None)


class _ToolRecordItem(ListItem):
    """Row inside ToolOutputsModal representing one tool invocation."""

    def __init__(self, record: ToolRecord) -> None:
        self.record = record
        txt = Text(no_wrap=True, overflow="ellipsis")
        if record.status == "error":
            txt.append("✖ ", style="bold #f87171")
        elif record.status == "done":
            txt.append("↳ ", style="bold #4ade80")
        else:
            txt.append("⚙ ", style="bold #fbbf24")
        txt.append(record.name, style="bold #f4f4f5")
        if record.summary:
            txt.append(f"  {record.summary}", style="#71717a")
        super().__init__(Static(txt, markup=False))


class ToolOutputsModal(ModalScreen[None]):
    """Keyboard-only modal for inspecting full stdout/stderr/payload of tool calls."""

    BINDINGS = [
        Binding("j", "move_down", "Down", show=False),
        Binding("k", "move_up", "Up", show=False),
        Binding("h", "focus_list", "List", show=False),
        Binding("l", "focus_output", "Output", show=False),
        Binding("tab", "swap_focus", "Swap", show=False),
        Binding("escape", "close", "Close", show=False),
        Binding("q", "close", "Close", show=False),
        Binding("ctrl+o", "close", "Close", show=False),
    ]

    def __init__(self, records: list[ToolRecord]) -> None:
        super().__init__()
        self._records = list(records)

    def compose(self):
        with Vertical(id="tools-dialog"):
            yield Static("⚙ Tool Outputs", id="tools-title", markup=False)
            yield Static(
                f"{len(self._records)} tool call(s) in this session",
                id="tools-subtitle",
                markup=False,
            )
            yield ListView(id="tools-list")
            yield RichLog(
                id="tools-output",
                highlight=False,
                markup=False,
                wrap=True,
                auto_scroll=False,
            )
            yield Static(
                "↑↓/jk select or scroll · h/l/Tab swap pane · Esc/q/Ctrl+O close",
                classes="modal-hints",
                markup=False,
            )

    async def on_mount(self) -> None:
        lv = self.query_one("#tools-list", ListView)
        if not self._records:
            out = self.query_one("#tools-output", RichLog)
            out.write(Text("No tool calls recorded in this session.", style="#71717a"))
            lv.focus()
            return
        for rec in self._records:
            await lv.append(_ToolRecordItem(rec))
        last_idx = len(self._records) - 1
        lv.index = last_idx
        self._render_record(self._records[last_idx])
        lv.focus()

    def _render_record(self, rec: ToolRecord) -> None:
        out = self.query_one("#tools-output", RichLog)
        out.clear()
        hdr = Text()
        hdr.append(rec.name, style="bold #fafafa")
        if rec.summary:
            hdr.append(f"  {rec.summary}", style="#a1a1aa")
        hdr.append(f"  [{rec.status}]", style="#f87171" if rec.is_error else "#4ade80")
        out.write(hdr)
        out.write(Text("─" * 60, style="#27272a"))
        body = rec.output.strip("\n") if rec.output else ("(running…)" if rec.status == "running" else "(no output)")
        out.write(Text(body, style="#f87171" if rec.is_error else "#e4e4e7"))

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if isinstance(event.item, _ToolRecordItem):
            self._render_record(event.item.record)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, _ToolRecordItem):
            self._render_record(event.item.record)

    def action_move_down(self) -> None:
        lv = self.query_one("#tools-list", ListView)
        if self.focused is lv:
            lv.action_cursor_down()
        else:
            out = self.query_one("#tools-output", RichLog)
            out.scroll_to(y=out.scroll_offset.y + 3, animate=False)

    def action_move_up(self) -> None:
        lv = self.query_one("#tools-list", ListView)
        if self.focused is lv:
            lv.action_cursor_up()
        else:
            out = self.query_one("#tools-output", RichLog)
            out.scroll_to(y=max(0, out.scroll_offset.y - 3), animate=False)

    def action_focus_list(self) -> None:
        self.query_one("#tools-list", ListView).focus()

    def action_focus_output(self) -> None:
        self.query_one("#tools-output", RichLog).focus()

    def action_swap_focus(self) -> None:
        lv = self.query_one("#tools-list", ListView)
        out = self.query_one("#tools-output", RichLog)
        if self.focused is lv:
            out.focus()
        else:
            lv.focus()

    def action_close(self) -> None:
        self.dismiss(None)


class AsciiScreensaverModal(ModalScreen[dict[str, object]]):
    """Full-screen transparent generative ASCII screensaver with instant wake."""

    def __init__(self, scene: str = "orbit") -> None:
        super().__init__()
        self._scene = scene if scene in SCREENSAVER_SCENES else SCREENSAVER_SCENES[0]
        self._tick: float = 0.0
        self._timer: Timer | None = None

    def compose(self):
        yield Static("", id="screensaver-canvas", markup=False)

    def on_mount(self) -> None:
        self._render_canvas()
        self._timer = self.set_interval(0.065, self._advance)

    def on_unmount(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _advance(self) -> None:
        self._tick += 1.0
        self._render_canvas()

    def _render_canvas(self) -> None:
        canvas = self.query_one("#screensaver-canvas", Static)
        w = canvas.size.width or self.size.width or 80
        h = canvas.size.height or self.size.height or 24
        frame = render_screensaver_frame(
            self._scene,
            width=max(20, w),
            height=max(8, h),
            tick=self._tick,
            clock_str=datetime.now().strftime("%H:%M"),
        )
        canvas.update(frame)

    def on_resize(self, _event: events.Resize) -> None:
        self._render_canvas()

    def on_key(self, event: events.Key) -> None:
        event.prevent_default()
        event.stop()
        if event.key in ("space", "right", "tab"):
            idx = SCREENSAVER_SCENES.index(self._scene)
            self._scene = SCREENSAVER_SCENES[(idx + 1) % len(SCREENSAVER_SCENES)]
            self._render_canvas()
            return
        if event.key == "left":
            idx = SCREENSAVER_SCENES.index(self._scene)
            self._scene = SCREENSAVER_SCENES[(idx - 1) % len(SCREENSAVER_SCENES)]
            self._render_canvas()
            return
        if event.key == "d":
            self.dismiss({"disable": True, "scene": self._scene})
            return
        self.dismiss({"disable": False, "scene": self._scene})

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.dismiss({"disable": False, "scene": self._scene})


class CommandInput(TextArea):
    """Multiline prompt input with Enter submit, Shift+Enter/Ctrl+J newline, Tab complete, and persistent history."""

    class Submitted(Message):
        """Posted when user submits the prompt with Enter."""

        def __init__(self, input_widget: "CommandInput", value: str) -> None:
            self.input = input_widget
            self.value = value
            super().__init__()

    class TabComplete(Message):
        """Posted when user presses Tab inside the prompt."""

    def __init__(
        self,
        *,
        min_height: int = 1,
        max_height: int = 6,
        enable_history: bool = True,
        **kwargs,
    ) -> None:
        kwargs.setdefault("soft_wrap", True)
        kwargs.setdefault("show_line_numbers", False)
        kwargs.setdefault("highlight_cursor_line", False)
        kwargs.setdefault("tab_behavior", "indent")
        kwargs.setdefault("theme", "css")
        kwargs.setdefault("compact", True)
        super().__init__(**kwargs)
        self._min_height = max(1, min_height)
        self._max_height = max(self._min_height, max_height)
        self._enable_history = enable_history
        self._history: list[str] = load_prompt_history() if enable_history else []
        self._history_idx: int = -1
        self._draft: str = ""

    @property
    def value(self) -> str:
        return self.text

    @value.setter
    def value(self, new_value: str) -> None:
        self.load_text(new_value)
        lines = new_value.split("\n")
        last_row = max(0, len(lines) - 1)
        self.move_cursor((last_row, len(lines[-1])))
        self.sync_height()
        if self.is_mounted:
            self.call_after_refresh(self.sync_height)

    @property
    def cursor_position(self) -> int:
        row, col = self.cursor_location
        lines = self.text.split("\n")
        offset = sum(len(lines[i]) + 1 for i in range(min(row, len(lines))))
        return offset + col

    @cursor_position.setter
    def cursor_position(self, pos: int) -> None:
        text = self.text
        clamped = max(0, min(len(text), pos))
        prefix = text[:clamped]
        row = prefix.count("\n")
        last_nl = prefix.rfind("\n")
        col = clamped if last_nl == -1 else (clamped - last_nl - 1)
        self.move_cursor((row, col))

    def sync_height(self) -> None:
        wrapped_h = getattr(getattr(self, "wrapped_document", None), "height", None)
        if isinstance(wrapped_h, int) and wrapped_h >= 1:
            line_count = wrapped_h
        else:
            line_count = max(1, self.text.count("\n") + 1)
        target_h = min(self._max_height, max(self._min_height, line_count))
        self.styles.height = target_h

    def on_resize(self, _event: events.Resize) -> None:
        self.call_after_refresh(self.sync_height)

    def record_history(self, value: str) -> None:
        cleaned = value.strip()
        if not cleaned:
            return
        if not self._history or self._history[-1] != cleaned:
            self._history.append(cleaned)
        submit_io(append_prompt_history, cleaned)
        self._history_idx = -1
        self._draft = ""

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "enter":
            event.prevent_default()
            event.stop()
            self.post_message(self.Submitted(self, self.text))
            return

        if event.key in ("shift+enter", "ctrl+enter", "ctrl+j", "alt+enter"):
            event.prevent_default()
            event.stop()
            self.insert("\n")
            self.sync_height()
            return

        if event.key == "tab":
            event.prevent_default()
            event.stop()
            self.post_message(self.TabComplete())
            return

        await super()._on_key(event)
        self.sync_height()

    def action_cursor_up(self, select: bool = False) -> None:
        if not select and self.cursor_location[0] == 0 and self._history:
            if self._history_idx == -1:
                self._draft = self.text
                self._history_idx = len(self._history) - 1
            elif self._history_idx > 0:
                self._history_idx -= 1
            self.value = self._history[self._history_idx]
            return
        super().action_cursor_up(select=select)

    def action_cursor_down(self, select: bool = False) -> None:
        last_row = max(0, self.text.count("\n"))
        if not select and self.cursor_location[0] >= last_row and self._history_idx != -1:
            if self._history_idx < len(self._history) - 1:
                self._history_idx += 1
                self.value = self._history[self._history_idx]
            else:
                self._history_idx = -1
                self.value = self._draft
            return
        super().action_cursor_down(select=select)


class FileViewerModal(ModalScreen[None]):
    """Fullscreen syntax-highlighted file viewer opened via Ctrl+Click on file paths."""

    BINDINGS = [
        Binding("escape", "close_viewer", "Close", show=False),
        Binding("q", "close_viewer", "Close", show=False),
        Binding("j", "scroll_down", "Down", show=False),
        Binding("k", "scroll_up", "Up", show=False),
        Binding("down", "scroll_down", "Down", show=False),
        Binding("up", "scroll_up", "Up", show=False),
        Binding("g", "scroll_top", "Top", show=False),
        Binding("G", "scroll_bottom", "Bottom", show=False),
        Binding("w", "toggle_wrap", "Wrap", show=False),
    ]

    def __init__(
        self,
        file_path: Path,
        *,
        display_path: str | None = None,
        line_number: int | None = None,
    ) -> None:
        super().__init__()
        self._file_path = file_path
        self._display_path = display_path or str(file_path)
        self._line_number = line_number
        self._word_wrap: bool = False
        self._code_text: str = ""
        self._total_lines: int = 0
        self._truncated: bool = False
        self._is_binary: bool = False
        self._error_msg: str | None = None
        self._lang_name: str = "text"

    def _load_file(self) -> None:
        from agwrap.git_diff import detect_diff_language

        try:
            with self._file_path.open("rb") as fh:
                raw = fh.read(524_288)
        except OSError as exc:
            self._error_msg = f"Cannot read file: {exc}"
            return
        if b"\x00" in raw[:4096]:
            self._is_binary = True
            return
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        self._total_lines = len(lines)
        max_lines = 4000
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            self._truncated = True
        self._code_text = "\n".join(lines)
        self._lang_name = detect_diff_language(str(self._file_path)) or "text"

    def compose(self):
        self._load_file()
        meta_parts = [f"◈ {self._display_path}", self._lang_name]
        if self._total_lines:
            meta_parts.append(f"{self._total_lines} lines")
        if self._line_number is not None:
            meta_parts.append(f"line {self._line_number}")
        if self._truncated:
            meta_parts.append("truncated at 4000 lines")

        with Vertical(id="file-viewer-dialog"):
            yield Static("  ·  ".join(meta_parts), id="file-viewer-title", markup=False)
            yield RichLog(
                id="file-viewer-log",
                highlight=False,
                markup=False,
                wrap=False,
                auto_scroll=False,
            )
            yield Static(
                "↑↓/jk scroll · PgUp/PgDn page · g/G top/bottom · w wrap · Esc/q close",
                classes="modal-hints",
                markup=False,
            )

    def _render_file_body(self) -> None:
        from rich.syntax import Syntax

        log = self.query_one("#file-viewer-log", RichLog)
        log.clear()
        if self._error_msg:
            log.write(Text(self._error_msg, style="bold #f87171"))
            return
        if self._is_binary:
            log.write(Text(f"Binary file: {self._display_path}", style="#71717a"))
            return

        lexer_name = self._file_path.suffix.lstrip(".").lower() or "text"
        if not self._code_text:
            log.write(Text("(empty file)", style="#71717a"))
            return

        hl_lines = {self._line_number} if self._line_number and self._line_number > 0 else None
        syntax = Syntax(
            self._code_text,
            lexer_name,
            theme="monokai",
            background_color="default",
            line_numbers=True,
            word_wrap=self._word_wrap,
            highlight_lines=hl_lines,
        )
        log.write(syntax, shrink=False)
        if self._line_number and self._line_number > 1:
            target_y = max(0, self._line_number - 6)
            self.call_after_refresh(lambda: log.scroll_to(y=target_y, animate=False))

    def on_mount(self) -> None:
        self._render_file_body()
        self.query_one("#file-viewer-log", RichLog).focus()

    def action_close_viewer(self) -> None:
        self.dismiss(None)

    def action_scroll_down(self) -> None:
        log = self.query_one("#file-viewer-log", RichLog)
        log.scroll_to(y=log.scroll_offset.y + 3, animate=False)

    def action_scroll_up(self) -> None:
        log = self.query_one("#file-viewer-log", RichLog)
        log.scroll_to(y=max(0, log.scroll_offset.y - 3), animate=False)

    def action_scroll_top(self) -> None:
        self.query_one("#file-viewer-log", RichLog).scroll_home(animate=False)

    def action_scroll_bottom(self) -> None:
        self.query_one("#file-viewer-log", RichLog).scroll_end(animate=False)

    def action_toggle_wrap(self) -> None:
        self._word_wrap = not self._word_wrap
        log = self.query_one("#file-viewer-log", RichLog)
        prev_y = log.scroll_offset.y
        self._render_file_body()
        self.call_after_refresh(lambda: log.scroll_to(y=prev_y, animate=False))

