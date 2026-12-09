"""Custom Textual widgets for agwrap (Nordic Slate multi-session UI)."""

from __future__ import annotations

import json

from rich.table import Table
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, ListItem, ListView, Static

from agwrap.adapters import ADAPTERS, AgentAdapter, detect_installed_adapters
from agwrap.events import PermissionRequestEvent
from agwrap.git_diff import FileChange, RepoState
from agwrap.session import AgentSession, AgentState

_SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
_WAVE_FRAMES = ("≈", "∼", "~", "≈", "∿", "~")


class StatusBanner(Static):
    """Minimal 1-line top status bar showing session, transport, state, model, and Git info."""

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
        layout_mode: str = "split",
        session_count: int = 1,
    ) -> None:
        grid = Table.grid(expand=True)
        grid.add_column(justify="left", ratio=1)
        grid.add_column(justify="right", ratio=1)

        left = Text(no_wrap=True)
        left.append("◈ agwrap", style="bold #5eead4")
        if session_title:
            left.append("  │  ", style="#3f4a61")
            left.append(session_title, style="bold #edf2f7")
            left.append(f" ({adapter_display} · {transport_label})", style="#94a3b8")
        else:
            left.append("  │  ", style="#3f4a61")
            left.append("No active session", style="#94a3b8")

        left.append("  ", style="")
        if agent_state == AgentState.IDLE:
            left.append("● READY", style="bold #6ee7b7")
        elif agent_state == AgentState.THINKING:
            left.append("◈ THINKING", style="bold #c4b5fd")
        elif agent_state == AgentState.RESPONDING:
            left.append("≈ STREAMING", style="bold #5eead4")
        elif agent_state == AgentState.WRITING:
            left.append("⚙ WORKING", style="bold #6ee7b7")
        elif agent_state == AgentState.PERMISSION:
            left.append("⏳ APPROVAL", style="bold #fcd34d")
        elif agent_state == AgentState.EXITED:
            left.append("■ EXITED", style="bold #fda4af")
        else:
            left.append("○ STOPPED", style="bold #94a3b8")

        if pid is not None and agent_state not in (AgentState.STOPPED, AgentState.EXITED):
            left.append(f" #{pid}", style="#64748b")

        if model:
            left.append("  │  ", style="#3f4a61")
            left.append(model, style="#c4b5fd")

        right = Text(no_wrap=True)
        if session_count > 1:
            right.append(f"{session_count} sessions", style="#7dd3fc")
            right.append("  │  ", style="#3f4a61")

        if stats_label:
            right.append(stats_label, style="#cbd5e1")
            right.append("  │  ", style="#3f4a61")

        if not repo.is_git_repo:
            right.append("no git", style="#64748b")
        else:
            right.append(f"⎇ {repo.branch}", style="bold #c4b5fd")
            right.append("  ·  ", style="#3f4a61")
            count = len(repo.files)
            if count == 0:
                right.append("clean", style="#6ee7b7")
            else:
                label = "file" if count == 1 else "files"
                right.append(f"{count} {label} ", style="#edf2f7")
                right.append(f"+{repo.total_additions}", style="bold #6ee7b7")
                right.append(" ", style="")
                right.append(f"-{repo.total_deletions}", style="bold #fda4af")

        layout_tag = {
            "split": "Split",
            "fullscreen-diff": "Diff Full",
            "agent-only": "Focus",
        }.get(layout_mode, layout_mode)
        right.append("  │  ", style="#3f4a61")
        right.append(layout_tag, style="#5eead4")

        grid.add_row(left, right)
        self.update(grid)


class SessionListItem(ListItem):
    """Sidebar card showing a session title and live animated status."""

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
        txt.append(prefix, style="bold #5eead4" if is_active else "#64748b")
        txt.append(f"{index + 1}. ", style="#64748b")
        txt.append(session.title, style="bold #edf2f7" if is_active else "#cbd5e1")
        if session.unread and not is_active:
            txt.append(" ●", style="bold #5eead4")
        txt.append("\n")

        st = session.state
        if st == AgentState.THINKING:
            glyph = _SPINNER_FRAMES[anim_tick % len(_SPINNER_FRAMES)]
            txt.append(f"  {glyph} Réflexion", style="#c4b5fd")
        elif st == AgentState.RESPONDING:
            glyph = _WAVE_FRAMES[anim_tick % len(_WAVE_FRAMES)]
            txt.append(f"  {glyph} Répond", style="#5eead4")
        elif st == AgentState.WRITING:
            glyph = _SPINNER_FRAMES[anim_tick % len(_SPINNER_FRAMES)]
            detail = session.state_detail or "Écrit"
            txt.append(f"  {glyph} {detail}", style="#6ee7b7")
        elif st == AgentState.PERMISSION:
            glyph = "⏳" if anim_tick % 2 == 0 else "◈"
            txt.append(f"  {glyph} Approbation!", style="bold #fcd34d")
        elif st == AgentState.IDLE:
            txt.append("  ● Prêt", style="#6ee7b7")
        elif st == AgentState.EXITED:
            txt.append("  ■ Terminé", style="#fda4af")
        else:
            txt.append("  ○ Arrêté", style="#64748b")

        txt.append(f" · {session.adapter.name}", style="#64748b")
        self._label.update(txt)


class ThinkingPanel(Static):
    """Collapsible thought trail rendered cleanly above the live response."""

    class ToggleRequested(Message):
        pass

    def on_click(self) -> None:
        self.post_message(self.ToggleRequested())

    def sync_from_session(self, session: AgentSession | None) -> None:
        if session is None:
            self.remove_class("visible")
            self.update("")
            return

        if session.thinking_buf.strip():
            lines = session.thinking_buf.strip().splitlines()
            preview = lines[-4:]
            txt = Text(no_wrap=False)
            txt.append("◌ Cheminement de pensée (en direct)...\n", style="bold #c4b5fd")
            txt.append("\n".join(preview), style="italic #cbd5e1")
            self.update(txt)
            self.add_class("visible")
            return

        entry = session.last_thinking
        if entry is None or not entry.text.strip():
            self.remove_class("visible")
            self.update("")
            return

        lines = entry.text.splitlines()
        count_label = "ligne" if len(lines) == 1 else "lignes"
        txt = Text(no_wrap=False)
        if not session.thinking_expanded:
            txt.append(
                f"▸ Pensée ({entry.duration_s:.1f}s · {len(lines)} {count_label})  [Ctrl+T / clic]",
                style="#c4b5fd",
            )
        else:
            txt.append(
                f"▾ Pensée ({entry.duration_s:.1f}s)  [Ctrl+T pour replier]\n",
                style="bold #c4b5fd",
            )
            txt.append(entry.text, style="italic #cbd5e1")

        self.update(txt)
        self.add_class("visible")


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
            "M": "#fcd34d",
            "A": "#6ee7b7",
            "D": "#fda4af",
            "R": "#7dd3fc",
            "?": "#5eead4",
        }
        s_color = status_colors.get(change.status, "#edf2f7")
        text.append(f"{change.status} ", style=f"bold {s_color}")

        if change.untracked:
            text.append("[?] ", style="#5eead4")
        elif change.staged and change.unstaged:
            text.append("[SU]", style="#c4b5fd")
            text.append(" ", style="")
        elif change.staged:
            text.append("[S] ", style="bold #6ee7b7")
        else:
            text.append("[U] ", style="#fcd34d")

        text.append(change.path, style="#edf2f7")
        if change.additions or change.deletions:
            text.append("  ", style="")
            if change.additions:
                text.append(f"+{change.additions}", style="#6ee7b7")
            if change.deletions:
                if change.additions:
                    text.append(" ", style="")
                text.append(f"-{change.deletions}", style="#fda4af")
        return text


class DiffExplorerPane(Vertical):
    """Git file list and diff viewer supporting split & fullscreen productivity modes."""

    BINDINGS = [
        Binding("s", "stage_toggle", "Stage/Unstage"),
        Binding("x", "revert_selected", "Revert"),
        Binding("n", "next_hunk", "Next Hunk"),
        Binding("p", "prev_hunk", "Prev Hunk"),
        Binding("r", "refresh_diffs", "Refresh"),
        Binding("escape", "exit_fullscreen", "Exit Full"),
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

    class ExitFullscreenRequested(Message):
        pass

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

    def action_exit_fullscreen(self) -> None:
        self.post_message(self.ExitFullscreenRequested())


class LauncherItem(ListItem):
    """Selectable agent option inside AgentLauncherModal."""

    def __init__(self, adapter: AgentAdapter, installed: bool) -> None:
        self.adapter = adapter
        self.installed = installed
        txt = Text(no_wrap=True)
        if adapter.name == "mock":
            txt.append("● ", style="bold #5eead4")
        elif installed:
            txt.append("● ", style="bold #6ee7b7")
        else:
            txt.append("○ ", style="#64748b")

        txt.append(f"{adapter.display_name:<24}", style="bold #edf2f7")
        txt.append(f" [{adapter.transport}]", style="#7dd3fc")
        txt.append("\n  ", style="")
        if adapter.name == "mock":
            txt.append("Built-in demo (0 token) · thinking + tools + diffs", style="#94a3b8")
        elif installed:
            txt.append(f"Installed on PATH ({' '.join(adapter.default_cmd)})", style="#6ee7b7")
        else:
            txt.append(f"Not found on PATH ({' '.join(adapter.default_cmd)})", style="#64748b")
        super().__init__(Static(txt, markup=False))


class AgentLauncherModal(ModalScreen[dict | None]):
    """Zero-config agent selector used at startup (when no flags given) and on Ctrl+N."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(self, initial: bool = False) -> None:
        super().__init__()
        self._initial = initial
        self._availability = detect_installed_adapters()
        # Preferred display order
        order = ("claude", "agy", "mock", "aider", "codex", "generic")
        self._ordered: list[AgentAdapter] = [
            ADAPTERS[k] for k in order if k in ADAPTERS
        ]

    def compose(self):
        title = "◈ Choisir un agent à lancer" if self._initial else "◈ Nouvelle session parallèle"
        subtitle = (
            "Sélectionne un agent avec ↑/↓ puis Entrée (ou configure modèle / permissions)."
        )
        with Vertical(id="launcher-dialog"):
            yield Static(title, id="launcher-title", markup=False)
            yield Static(subtitle, id="launcher-subtitle", markup=False)
            yield ListView(id="launcher-list")
            with Horizontal(id="launcher-options"):
                yield Input(
                    id="launcher-model",
                    placeholder="Modèle optionnel (ex: sonnet, gemini-4-hydrogen-medium)",
                    compact=True,
                )
                yield Input(
                    id="launcher-mode",
                    placeholder="Permissions (auto, acceptEdits, plan)",
                    compact=True,
                )
            with Horizontal(id="launcher-buttons"):
                if not self._initial:
                    yield Button("Annuler", id="launcher-cancel", compact=True)
                yield Button("Lancer", variant="primary", id="launcher-launch", compact=True)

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
        lv.focus()

    def _emit_choice(self) -> None:
        lv = self.query_one("#launcher-list", ListView)
        item = lv.highlighted_child
        if not isinstance(item, LauncherItem):
            if self._ordered:
                adapter = self._ordered[0]
            else:
                self.dismiss(None)
                return
        else:
            adapter = item.adapter

        model = self.query_one("#launcher-model", Input).value.strip() or None
        mode = self.query_one("#launcher-mode", Input).value.strip() or None
        self.dismiss(
            {
                "adapter_name": adapter.name,
                "model": model,
                "permission_mode": mode,
            }
        )

    def on_list_view_selected(self, _event: ListView.Selected) -> None:
        self._emit_choice()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "launcher-launch":
            self._emit_choice()
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmRevertModal(ModalScreen[bool]):
    """Modal confirmation before reverting or deleting a changed file."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("y", "confirm", "Confirm"),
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
            with Horizontal(id="revert-buttons"):
                yield Button("Cancel", id="cancel-revert", compact=True)
                yield Button("Revert", variant="error", id="confirm-revert", compact=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm-revert")

    def action_cancel(self) -> None:
        self.dismiss(False)

    def action_confirm(self) -> None:
        self.dismiss(True)


class PermissionModal(ModalScreen[tuple[str, bool]]):
    """Modal dialog for approving or denying an agent tool permission request."""

    BINDINGS = [
        Binding("y", "allow_once", "Allow once"),
        Binding("a", "allow_session", "Allow session"),
        Binding("n", "deny", "Deny"),
        Binding("escape", "deny", "Deny"),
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

        with Vertical(id="perm-dialog"):
            yield Static(f"⏳ Permission requested: {req.tool_name}", id="perm-title", markup=False)
            if req.reason:
                yield Static(req.reason, id="perm-reason", markup=False)
            yield Static(pretty, id="perm-params", markup=False)
            with Horizontal(id="perm-buttons"):
                yield Button("Deny (n)", variant="error", id="perm-deny", compact=True)
                if req.suggestions:
                    yield Button(
                        "Allow session (a)",
                        variant="default",
                        id="perm-allow-session",
                        compact=True,
                    )
                yield Button("Allow once (y)", variant="primary", id="perm-allow-once", compact=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "perm-allow-once":
            self.dismiss(("allow", False))
        elif bid == "perm-allow-session":
            self.dismiss(("allow", True))
        else:
            self.dismiss(("deny", False))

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
