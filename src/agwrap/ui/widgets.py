"""Custom Textual widgets for agwrap."""

from __future__ import annotations

import json

from rich.table import Table
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, ListItem, Static

from agwrap.events import PermissionRequestEvent
from agwrap.git_diff import FileChange, RepoState


class StatusBanner(Static):
    """Top status bar showing adapter, transport, agent process status, and Git summary."""

    def update_status(
        self,
        adapter_display: str,
        proc_state: str,
        pid: int | None,
        repo: RepoState,
        transport_label: str = "pty",
        model: str | None = None,
        stats_label: str | None = None,
    ) -> None:
        grid = Table.grid(expand=True)
        grid.add_column(justify="left", ratio=1)
        grid.add_column(justify="right", ratio=1)

        left = Text()
        left.append("◈ agwrap", style="bold #7aa2f7")
        left.append("  │  ", style="#3b4261")
        left.append(adapter_display, style="bold #c0caf5")
        left.append(f" [{transport_label}]", style="#7dcfff")
        left.append("  ", style="")

        if proc_state == "running":
            left.append("● RUNNING", style="bold #9ece6a")
            if pid is not None:
                left.append(f" ({pid})", style="#565f89")
        elif proc_state == "exited":
            left.append("■ EXITED", style="bold #f7768e")
        else:
            left.append("○ STOPPED", style="bold #e0af68")

        if model:
            left.append("  │  ", style="#3b4261")
            left.append(model, style="#bb9af7")

        right = Text()
        if stats_label:
            right.append(stats_label, style="#9aa5ce")
            right.append("  │  ", style="#3b4261")
        if not repo.is_git_repo:
            right.append("no git repo", style="#565f89")
        else:
            right.append(f"⎇ {repo.branch}", style="bold #bb9af7")
            right.append("  │  ", style="#3b4261")
            count = len(repo.files)
            if count == 0:
                right.append("clean", style="#9ece6a")
            else:
                label = "file" if count == 1 else "files"
                right.append(f"{count} {label}  ", style="#c0caf5")
                right.append(f"+{repo.total_additions}", style="bold #9ece6a")
                right.append(" ", style="")
                right.append(f"-{repo.total_deletions}", style="bold #f7768e")

        grid.add_row(left, right)
        self.update(grid)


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
            "M": "#e0af68",
            "A": "#9ece6a",
            "D": "#f7768e",
            "R": "#7dcfff",
            "?": "#7aa2f7",
        }
        s_color = status_colors.get(change.status, "#c0caf5")
        text.append(f"{change.status} ", style=f"bold {s_color}")

        if change.untracked:
            text.append("[?] ", style="#7aa2f7")
        elif change.staged and change.unstaged:
            text.append("[SU]", style="#bb9af7")
            text.append(" ", style="")
        elif change.staged:
            text.append("[S] ", style="bold #9ece6a")
        else:
            text.append("[U] ", style="#e0af68")

        text.append(change.path, style="#c0caf5")
        if change.additions or change.deletions:
            text.append("  ", style="")
            if change.additions:
                text.append(f"+{change.additions}", style="#9ece6a")
            if change.deletions:
                if change.additions:
                    text.append(" ", style="")
                text.append(f"-{change.deletions}", style="#f7768e")
        return text


class DiffExplorerPane(Vertical):
    """Right-hand Git file list and diff viewer with contextual key bindings."""

    BINDINGS = [
        Binding("s", "stage_toggle", "Stage/Unstage"),
        Binding("x", "revert_selected", "Revert"),
        Binding("r", "refresh_diffs", "Refresh"),
    ]

    class StageToggleRequested(Message):
        pass

    class RevertRequested(Message):
        pass

    class RefreshRequested(Message):
        pass

    def action_stage_toggle(self) -> None:
        self.post_message(self.StageToggleRequested())

    def action_revert_selected(self) -> None:
        self.post_message(self.RevertRequested())

    def action_refresh_diffs(self) -> None:
        self.post_message(self.RefreshRequested())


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
            yield Static(f"⚠ {action_word}?", id="revert-title")
            yield Static(
                f"Target: [bold]{self._path}[/bold]\n"
                "This will discard local edits on disk and cannot be undone.",
                id="revert-body",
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
