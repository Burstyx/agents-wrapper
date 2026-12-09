"""Custom Textual widgets for agwrap (obsidian, keyboard-first minimalist CLI)."""

from __future__ import annotations

import json
import time

from rich.table import Table
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.containers import Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widgets import Input, Label, ListItem, ListView, RichLog, Static

from agwrap.adapters import ADAPTERS, AgentAdapter, detect_installed_adapters
from agwrap.events import PermissionRequestEvent
from agwrap.git_diff import FileChange, RepoState
from agwrap.session import ACTIVE_STATES, AgentSession, AgentState

_SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
_WAVE_FRAMES = ("≈", "∼", "~", "≈", "∿", "~")
_PERMISSION_MODES = ("default", "auto", "acceptEdits", "plan", "bypassPermissions")


class StatusBanner(Static):
    """Minimal 1-line matte-black top status bar."""

    def update_status(
        self,
        session_title: str,
        adapter_display: str,
        agent_state: AgentState,
        pid: int | None,
        repo: RepoState,
        transport_label: str = "pty",
        model: str | None = None,
        stats_label: str | None = None,
        layout_label: str = "",
        sessions: list[AgentSession] | None = None,
        active_session_id: str | None = None,
        anim_tick: int = 0,
    ) -> None:
        grid = Table.grid(expand=True)
        grid.add_column(justify="left", ratio=1)
        grid.add_column(justify="right", ratio=1)

        left = Text(no_wrap=True)
        left.append("◈ agwrap", style="bold #f4f4f5")
        if session_title:
            left.append(" · ", style="#3f3f46")
            left.append(session_title, style="bold #e4e4e7")
            left.append(f" ({adapter_display})", style="#71717a")
        else:
            left.append(" · ", style="#3f3f46")
            left.append("no active session", style="#71717a")

        left.append("  ", style="")
        if agent_state == AgentState.IDLE:
            left.append("● ready", style="#4ade80")
        elif agent_state == AgentState.THINKING:
            left.append("◈ thinking", style="bold #f4f4f5")
        elif agent_state == AgentState.RESPONDING:
            left.append("≈ streaming", style="bold #f4f4f5")
        elif agent_state == AgentState.WRITING:
            left.append("⚙ writing", style="bold #4ade80")
        elif agent_state == AgentState.PERMISSION:
            left.append("⏳ approval", style="bold #fbbf24")
        elif agent_state == AgentState.EXITED:
            left.append("■ exited", style="#f87171")
        else:
            left.append("○ stopped", style="#71717a")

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
            right.append(f"{len(sess_list)} sessions", style="#d4d4d8")
            if bg_perm:
                right.append(f" ⏳{bg_perm}", style="bold #fbbf24")
            elif bg_busy:
                glyph = _SPINNER_FRAMES[anim_tick % len(_SPINNER_FRAMES)]
                right.append(f" {glyph}{bg_busy}", style="#e4e4e7")
            elif bg_unread:
                right.append(f" •{bg_unread}", style="#4ade80")
            right.append(" · ", style="#3f3f46")

        if stats_label:
            right.append(stats_label, style="#71717a")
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
                label = "file" if count == 1 else "files"
                right.append(f"{count} {label} ", style="#e4e4e7")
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
        txt.append(prefix, style="bold #fafafa" if is_active else "#52525b")
        txt.append(f"[{index + 1}] ", style="#71717a")
        txt.append(session.title, style="bold #fafafa" if is_active else "#d4d4d8")
        txt.append(f"  {session.adapter.name}", style="#71717a")
        if session.model:
            txt.append(f"/{session.model}", style="#52525b")
        if session.unread and not is_active:
            txt.append(" •", style="bold #4ade80")
        txt.append("\n    ")

        st = session.state
        if st == AgentState.THINKING:
            glyph = _SPINNER_FRAMES[anim_tick % len(_SPINNER_FRAMES)]
            detail = session.state_detail or "thinking..."
            txt.append(f"{glyph} {detail}", style="#f4f4f5")
        elif st == AgentState.RESPONDING:
            glyph = _WAVE_FRAMES[anim_tick % len(_WAVE_FRAMES)]
            txt.append(f"{glyph} responding...", style="#e4e4e7")
        elif st == AgentState.WRITING:
            glyph = _SPINNER_FRAMES[anim_tick % len(_SPINNER_FRAMES)]
            detail = session.state_detail or "writing"
            txt.append(f"{glyph} {detail}", style="#4ade80")
        elif st == AgentState.PERMISSION:
            glyph = "⏳" if anim_tick % 2 == 0 else "◈"
            txt.append(f"{glyph} approval needed ({session.state_detail})", style="bold #fbbf24")
        elif st == AgentState.IDLE:
            txt.append("● ready", style="#4ade80")
        elif st == AgentState.EXITED:
            txt.append("■ exited", style="#f87171")
        else:
            txt.append("○ stopped", style="#71717a")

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
        Binding("d", "close_selected", "Close", show=False),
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
    ) -> None:
        super().__init__()
        self._sessions = list(sessions)
        self._active_id = active_session_id
        self._tick = 0
        self._timer: Timer | None = None

    def compose(self):
        with Vertical(id="sessions-dialog"):
            yield Static("◈ Sessions", id="sessions-title", markup=False)
            yield Static(
                f"{len(self._sessions)} active workspace session(s)",
                id="sessions-subtitle",
                markup=False,
            )
            yield ListView(id="sessions-modal-list")
            yield Static(
                "↑↓/jk select  ·  Enter switch  ·  1-9 jump  ·  n new  ·  x close  ·  Esc back",
                classes="modal-hints",
                markup=False,
            )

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

    def _on_tick(self) -> None:
        self._tick += 1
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

    def _selected_session_id(self) -> str | None:
        lv = self.query_one("#sessions-modal-list", ListView)
        item = lv.highlighted_child
        if isinstance(item, SessionModalItem):
            return item.session_id
        return None

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, SessionModalItem):
            self.dismiss(("switch", event.item.session_id))

    def action_cursor_down(self) -> None:
        self.query_one("#sessions-modal-list", ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#sessions-modal-list", ListView).action_cursor_up()

    def action_new_session(self) -> None:
        self.dismiss(("new", None))

    def action_close_selected(self) -> None:
        sid = self._selected_session_id()
        if sid is not None:
            self.dismiss(("close", sid))

    def action_jump_slot(self, index: int) -> None:
        if 0 <= index < len(self._sessions):
            self.dismiss(("switch", self._sessions[index].id))

    def action_cancel(self) -> None:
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
            txt.append("◌ Thought (live)...\n", style="bold #d4d4d8")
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
                style="#a1a1aa",
            )
        else:
            txt.append(
                f"▾ Thought ({entry.duration_s:.1f}s)  Ctrl+T to collapse\n",
                style="bold #d4d4d8",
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
            txt.append(f"  {glyph} ", style="bold #d4d4d8")
            if detail and detail not in ("working...", "reasoning..."):
                txt.append(f"Réflexion · {detail}", style="#a1a1aa")
            else:
                txt.append("Réflexion en cours…", style="#a1a1aa")
        elif st == AgentState.WRITING:
            glyph = _SPINNER_FRAMES[self._tick % len(_SPINNER_FRAMES)]
            txt.append(f"  {glyph} ", style="bold #4ade80")
            txt.append(f"Exécution · {detail or 'outil'}…", style="#e4e4e7")
        elif st == AgentState.RESPONDING:
            glyph = _WAVE_FRAMES[self._tick % len(_WAVE_FRAMES)]
            txt.append(f"  {glyph} ", style="bold #e4e4e7")
            txt.append("Réponse en cours…", style="#e4e4e7")
        elif st == AgentState.PERMISSION:
            txt.append("  ⏳ ", style="bold #fbbf24")
            txt.append(f"En attente d'approbation · {detail or 'outil'}", style="bold #fbbf24")

        if sess.turn_started_at is not None:
            elapsed = max(0.0, time.monotonic() - sess.turn_started_at)
            txt.append(f"  {elapsed:.1f}s", style="#52525b")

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
        Binding("x", "revert_selected", "Revert"),
        Binding("n", "next_hunk", "Next Hunk"),
        Binding("p", "prev_hunk", "Prev Hunk"),
        Binding("f", "toggle_fullscreen", "Fullscreen"),
        Binding("r", "refresh_diffs", "Refresh"),
        Binding("escape", "exit_diff", "Back"),
    ]

    class StageToggleRequested(Message):
        pass

    class RevertRequested(Message):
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

    def action_move_down(self) -> None:
        fl = self.query_one("#file-list", ListView)
        if self.app.focused is fl:
            fl.action_cursor_down()
        else:
            dv = self.query_one("#diff-view", RichLog)
            dv.scroll_to(y=dv.scroll_offset.y + 3, animate=False)

    def action_move_up(self) -> None:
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

    def action_revert_selected(self) -> None:
        self.post_message(self.RevertRequested())

    def action_refresh_diffs(self) -> None:
        self.post_message(self.RefreshRequested())

    def action_next_hunk(self) -> None:
        self.post_message(self.NextHunkRequested())

    def action_prev_hunk(self) -> None:
        self.post_message(self.PrevHunkRequested())

    def action_toggle_fullscreen(self) -> None:
        self.post_message(self.FullscreenToggleRequested())

    def action_exit_diff(self) -> None:
        self.post_message(self.ExitDiffRequested())


class LauncherItem(ListItem):
    """Selectable agent option inside AgentLauncherModal."""

    def __init__(self, adapter: AgentAdapter, installed: bool) -> None:
        self.adapter = adapter
        self.installed = installed
        txt = Text(no_wrap=True)
        if adapter.name == "mock":
            txt.append("● ", style="bold #e4e4e7")
        elif installed:
            txt.append("● ", style="bold #4ade80")
        else:
            txt.append("○ ", style="#52525b")

        txt.append(f"{adapter.display_name:<24}", style="bold #f4f4f5")
        txt.append(f" [{adapter.transport}]", style="#71717a")
        txt.append("\n  ", style="")
        if adapter.name == "mock":
            txt.append("Built-in demo (0 token) · thinking + tools + diffs", style="#a1a1aa")
        elif installed:
            txt.append(f"Installed on PATH ({' '.join(adapter.default_cmd)})", style="#4ade80")
        else:
            txt.append(f"Not found on PATH ({' '.join(adapter.default_cmd)})", style="#52525b")
        super().__init__(Static(txt, markup=False))


class AgentLauncherModal(ModalScreen[dict | None]):
    """100% keyboard-first zero-config agent selector."""

    BINDINGS = [
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("p", "cycle_mode", "Mode", show=False),
        Binding("m", "toggle_model_input", "Model", show=False),
        Binding("escape", "cancel_or_back", "Cancel", show=False),
    ]

    def __init__(self, initial: bool = False) -> None:
        super().__init__()
        self._initial = initial
        self._availability = detect_installed_adapters()
        order = ("claude", "agy", "mock", "aider", "codex", "generic")
        self._ordered: list[AgentAdapter] = [
            ADAPTERS[k] for k in order if k in ADAPTERS
        ]
        self._mode_idx = 0

    def compose(self):
        title = "◈ Select an Agent" if self._initial else "◈ New Parallel Session"
        subtitle = "Zero-config launcher · arrow/jk to navigate, Enter to start"
        with Vertical(id="launcher-dialog"):
            yield Static(title, id="launcher-title", markup=False)
            yield Static(subtitle, id="launcher-subtitle", markup=False)
            yield ListView(id="launcher-list")
            yield Static("", id="launcher-config-line", markup=False)
            yield Input(
                id="launcher-model",
                placeholder="Model slug (Enter to launch, Esc to cancel input)...",
                compact=True,
            )
            yield Static(
                "↑↓/jk select  ·  Enter launch  ·  p permission mode  ·  m model  ·  Esc cancel",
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
        lv.index = default_idx
        self._refresh_config_line()
        lv.focus()

    def _refresh_config_line(self) -> None:
        mode = _PERMISSION_MODES[self._mode_idx]
        model_val = self.query_one("#launcher-model", Input).value.strip() or "default"
        cfg = Text()
        cfg.append("Mode: ", style="#71717a")
        cfg.append(mode, style="bold #e4e4e7")
        cfg.append("   ·   Model: ", style="#71717a")
        cfg.append(model_val, style="bold #e4e4e7")
        self.query_one("#launcher-config-line", Static).update(cfg)

    def _emit_choice(self) -> None:
        lv = self.query_one("#launcher-list", ListView)
        item = lv.highlighted_child
        if not isinstance(item, LauncherItem):
            if not self._ordered:
                self.dismiss(None)
                return
            adapter = self._ordered[0]
        else:
            adapter = item.adapter

        model = self.query_one("#launcher-model", Input).value.strip() or None
        mode = _PERMISSION_MODES[self._mode_idx]
        self.dismiss(
            {
                "adapter_name": adapter.name,
                "model": model,
                "permission_mode": None if mode == "default" else mode,
            }
        )

    def on_list_view_selected(self, _event: ListView.Selected) -> None:
        self._emit_choice()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "launcher-model":
            self._refresh_config_line()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "launcher-model":
            self._emit_choice()

    def action_cursor_down(self) -> None:
        self.query_one("#launcher-list", ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#launcher-list", ListView).action_cursor_up()

    def action_cycle_mode(self) -> None:
        self._mode_idx = (self._mode_idx + 1) % len(_PERMISSION_MODES)
        self._refresh_config_line()

    def action_toggle_model_input(self) -> None:
        inp = self.query_one("#launcher-model", Input)
        if inp.has_class("visible") and self.focused is inp:
            inp.remove_class("visible")
            self.query_one("#launcher-list", ListView).focus()
        else:
            inp.add_class("visible")
            inp.focus()

    def action_cancel_or_back(self) -> None:
        inp = self.query_one("#launcher-model", Input)
        if self.focused is inp:
            inp.remove_class("visible")
            self.query_one("#launcher-list", ListView).focus()
            return
        self.dismiss(None)


class ConfirmRevertModal(ModalScreen[bool]):
    """Keyboard-only confirmation before reverting or deleting a changed file."""

    BINDINGS = [
        Binding("y", "confirm", "Confirm", show=False),
        Binding("enter", "confirm", "Confirm", show=False),
        Binding("n", "cancel", "Cancel", show=False),
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(self, path: str, untracked: bool) -> None:
        super().__init__()
        self._path = path
        self._untracked = untracked

    def compose(self):
        action_word = "Delete untracked file" if self._untracked else "Revert changes in"
        with Vertical(id="revert-dialog"):
            yield Static(f"⚠ {action_word}?", id="revert-title", markup=False)
            yield Static(
                f"Target: {self._path}\n"
                "This will discard local edits on disk and cannot be undone.",
                id="revert-body",
                markup=False,
            )
            yield Static(
                "y / Enter confirm  ·  n / Esc cancel",
                classes="modal-hints",
                markup=False,
            )

    def action_cancel(self) -> None:
        self.dismiss(False)

    def action_confirm(self) -> None:
        self.dismiss(True)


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


class CommandInput(Input):
    """Prompt input supporting Up/Down history and Tab completion."""

    class TabComplete(Message):
        """Posted when user presses Tab inside the command input."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._history: list[str] = []
        self._history_idx: int = -1
        self._draft: str = ""

    def record_history(self, value: str) -> None:
        cleaned = value.strip()
        if not cleaned:
            return
        if not self._history or self._history[-1] != cleaned:
            self._history.append(cleaned)
        self._history_idx = -1
        self._draft = ""

    def on_key(self, event: events.Key) -> None:
        if event.key == "tab":
            event.prevent_default()
            event.stop()
            self.post_message(self.TabComplete())
            return

        if event.key == "up":
            if not self._history:
                return
            event.prevent_default()
            event.stop()
            if self._history_idx == -1:
                self._draft = self.value
                self._history_idx = len(self._history) - 1
            elif self._history_idx > 0:
                self._history_idx -= 1
            self.value = self._history[self._history_idx]
            self.cursor_position = len(self.value)
            return

        if event.key == "down":
            if self._history_idx == -1:
                return
            event.prevent_default()
            event.stop()
            if self._history_idx < len(self._history) - 1:
                self._history_idx += 1
                self.value = self._history[self._history_idx]
            else:
                self._history_idx = -1
                self.value = self._draft
            self.cursor_position = len(self.value)
