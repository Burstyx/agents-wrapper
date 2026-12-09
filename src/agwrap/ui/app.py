"""Main Textual application for agwrap."""

from __future__ import annotations

import asyncio
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.command import DiscoveryHit, Hit, Hits, Provider
from textual.containers import Horizontal, Vertical
from textual.timer import Timer
from textual.widgets import Button, Footer, ListView, RichLog, Static

from agwrap.adapters import WRAPPER_COMMANDS, AgentAdapter, AgentCommand
from agwrap.events import (
    AgentEvent,
    AssistantMessageEvent,
    NoticeEvent,
    PermissionRequestEvent,
    RawLineEvent,
    SessionInitEvent,
    TextDeltaEvent,
    ToolCallEvent,
    ToolResultEvent,
    TurnResultEvent,
)
from agwrap.git_diff import (
    FileChange,
    RepoState,
    get_file_diff,
    get_repo_state,
    render_diff_rich,
    revert_file,
    stage_file,
    unstage_file,
)
from agwrap.transports import AgentTransport, create_transport
from agwrap.ui.widgets import (
    CommandInput,
    ConfirmRevertModal,
    DiffExplorerPane,
    FileChangeItem,
    PermissionModal,
    StatusBanner,
)


class AgWrapCommandProvider(Provider):
    """Command Palette (Ctrl+P) provider for wrapper actions and agent slash commands."""

    def _entries(self) -> list[tuple[str, str, object]]:
        app = self.app
        assert isinstance(app, AgWrapApp)
        entries: list[tuple[str, str, object]] = [
            ("Wrapper: Toggle Diff Pane", "Show or hide the Git Diff Explorer (Ctrl+D)", app.action_toggle_diff),
            ("Wrapper: Refresh Git Diffs", "Force rescan Git status & diffs (Ctrl+R)", app.action_refresh_diffs),
            ("Wrapper: Stage / Unstage File", "Toggle stage state for selected file", app.action_stage_toggle),
            ("Wrapper: Revert Selected File", "Discard edits or delete untracked file", app.action_revert_selected),
            ("Wrapper: Restart Agent", "Stop and respawn the background agent process", app.action_restart_agent),
            ("Wrapper: Interrupt Agent (SIGINT)", "Send Ctrl+C / SIGINT to the agent (Ctrl+X)", app.action_interrupt_agent),
            ("Wrapper: Stop Agent", "Terminate the background agent process", app.action_stop_agent),
            ("Wrapper: Start Agent", "Start the background agent if stopped", app.action_start_agent),
            ("Wrapper: Clear Stream", "Clear the agent output stream (Ctrl+L)", app.action_clear_stream),
        ]
        for cmd in app.available_agent_commands():
            hint = f" {cmd.arg_hint}" if cmd.arg_hint else ""
            title = f"Agent: {cmd.name}{hint}"
            if cmd.takes_args:
                cb = lambda c=cmd: app.prefill_input(f"{c.name} ")
            else:
                cb = lambda c=cmd: app.send_to_agent(c.name)
            entries.append((title, cmd.description, cb))
        return entries

    async def discover(self) -> Hits:
        for title, help_text, callback in self._entries():
            yield DiscoveryHit(title, callback, help=help_text)

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        for title, help_text, callback in self._entries():
            score = matcher.match(title)
            if score > 0:
                yield Hit(
                    score,
                    matcher.highlight(title),
                    callback,
                    help=help_text,
                )


class AgWrapApp(App[None]):
    """Split-pane TUI wrapping a background coding agent alongside live Git diffs."""

    TITLE = "agwrap"
    CSS_PATH = "styles.tcss"
    COMMANDS = App.COMMANDS | {AgWrapCommandProvider}

    BINDINGS = [
        Binding("ctrl+d", "toggle_diff", "Diffs", priority=True),
        Binding("ctrl+r", "refresh_diffs", "Refresh", priority=True),
        Binding("ctrl+x", "interrupt_agent", "Interrupt", priority=True),
        Binding("ctrl+l", "clear_stream", "Clear", priority=True),
        Binding("f2", "cycle_focus", "Focus", priority=True),
        Binding("ctrl+q", "quit", "Quit", priority=True),
    ]

    def __init__(
        self,
        adapter: AgentAdapter,
        cmd: list[str],
        cwd: Path | None = None,
        transport_override: str | None = None,
        model: str | None = None,
        permission_mode: str | None = None,
    ) -> None:
        super().__init__()
        self.adapter = adapter
        self.cmd = list(cmd)
        self.cwd = (cwd or Path.cwd()).resolve()
        self._transport_override = transport_override
        self._active_model = model
        self._permission_mode = permission_mode

        self.transport: AgentTransport = create_transport(
            adapter=self.adapter,
            cmd=self.cmd,
            cwd=self.cwd,
            on_event=self._on_agent_event,
            on_exit=self._on_agent_exit,
            transport_override=self._transport_override,
            model=self._active_model,
            permission_mode=self._permission_mode,
        )

        self._repo_state = RepoState(
            is_git_repo=False,
            root=None,
            branch="...",
            files=[],
            fingerprint="",
        )
        self._selected_path: str | None = None
        self._stream_buf = ""
        self._delta_buf = ""
        self._flush_timer: Timer | None = None
        self._poll_timer: Timer | None = None
        self._refresh_in_flight = False
        self._diff_visible = True
        self._unmounting = False
        self._stats_label: str | None = None
        self._dynamic_commands: list[AgentCommand] = list(self.adapter.commands)
        self._matching_commands: list[AgentCommand] = []

    @property
    def process(self) -> AgentTransport:
        return self.transport

    def available_agent_commands(self) -> list[AgentCommand]:
        return self._dynamic_commands

    def compose(self) -> ComposeResult:
        yield StatusBanner(id="status-banner")
        with Horizontal(id="workspace"):
            with Vertical(id="stream-pane"):
                yield RichLog(
                    id="agent-stream",
                    highlight=False,
                    markup=False,
                    wrap=True,
                    auto_scroll=True,
                )
                yield Static("", id="live-stream-preview", markup=False)
            with DiffExplorerPane(id="diff-pane"):
                yield ListView(id="file-list")
                yield Static("No file selected", id="diff-meta")
                yield RichLog(
                    id="diff-view",
                    highlight=False,
                    markup=False,
                    wrap=False,
                    auto_scroll=False,
                )
                with Horizontal(id="diff-actions"):
                    yield Button("Stage/Unstage", id="btn-stage", variant="primary", compact=True)
                    yield Button("Revert", id="btn-revert", variant="error", compact=True)
                    yield Button("Refresh", id="btn-refresh", compact=True)
        with Vertical(id="command-dock"):
            yield Static("", id="suggestions")
            with Horizontal(id="prompt-row"):
                yield Static("❯", id="prompt-prefix")
                yield CommandInput(
                    id="command-input",
                    placeholder="Type prompt, /agent-cmd, :wrapper-cmd (:help), or Ctrl+P...",
                    compact=True,
                )
        yield Footer()

    async def on_mount(self) -> None:
        stream_pane = self.query_one("#stream-pane", Vertical)
        stream_pane.border_title = f"Agent Stream · {self.adapter.display_name}"

        diff_pane = self.query_one("#diff-pane", DiffExplorerPane)
        diff_pane.border_title = "Diff Explorer"

        self._write_wrapper_note(
            f"Launching [{self.adapter.name}/{self.transport.transport_name}] -> {' '.join(self.cmd)} in {self.cwd}"
        )
        self._write_wrapper_note(
            "Use /cmd for agent commands, :help for wrapper commands, Ctrl+P for palette."
        )

        await self._start_agent_process()
        await self.refresh_git_state(force=True)
        self._poll_timer = self.set_interval(1.5, self._periodic_git_poll)
        self.query_one("#command-input", CommandInput).focus()

    async def on_unmount(self) -> None:
        self._unmounting = True
        self._delta_buf = ""
        self._stream_buf = ""
        if self._poll_timer is not None:
            self._poll_timer.stop()
            self._poll_timer = None
        if self._flush_timer is not None:
            self._flush_timer.stop()
            self._flush_timer = None
        await self.transport.stop()

    def on_resize(self, event) -> None:
        cols = max(40, int(event.size.width * 0.56))
        rows = max(12, event.size.height - 9)
        self.transport.resize(rows=rows, cols=cols)

    async def _start_agent_process(self) -> None:
        cols = max(40, int(self.size.width * 0.56)) if self.size.width else 80
        rows = max(12, self.size.height - 9) if self.size.height else 28
        try:
            await self.transport.start(rows=rows, cols=cols)
        except Exception as exc:
            self._write_wrapper_note(f"Failed to start agent process: {exc}", error=True)
        self._update_banner()

    def _proc_status_label(self) -> str:
        if self.transport.is_running:
            return "running"
        if self.transport.returncode is not None:
            return "exited"
        return "stopped"

    def _update_banner(self) -> None:
        if self._unmounting:
            return
        banners = self.query("#status-banner")
        if not banners:
            return
        banner = banners.first(StatusBanner)
        banner.update_status(
            adapter_display=self.adapter.display_name,
            proc_state=self._proc_status_label(),
            pid=self.transport.pid if self.transport.is_running else None,
            repo=self._repo_state,
            transport_label=self.transport.transport_name,
            model=self._active_model,
            stats_label=self._stats_label,
        )

    def _write_wrapper_note(self, message: str, error: bool = False) -> None:
        if self._unmounting:
            return
        streams = self.query("#agent-stream")
        if not streams:
            return
        stream = streams.first(RichLog)
        text = Text()
        if error:
            text.append("✖ ", style="bold #f7768e")
            text.append(message, style="#f7768e")
        else:
            text.append("◈ ", style="bold #7aa2f7")
            text.append(message, style="#9aa5ce")
        stream.write(text)

    def _write_user_echo(self, line: str) -> None:
        if self._unmounting:
            return
        stream = self.query_one("#agent-stream", RichLog)
        text = Text()
        text.append("❯ ", style="bold #bb9af7")
        text.append(line, style="bold #c0caf5")
        stream.write(text)

    def _update_live_preview(self) -> None:
        if self._unmounting:
            return
        previews = self.query("#live-stream-preview")
        if not previews:
            return
        preview = previews.first(Static)
        if self._delta_buf:
            preview.update(self._delta_buf)
            preview.add_class("visible")
        else:
            preview.update("")
            preview.remove_class("visible")

    def _flush_delta_buf(self) -> None:
        if self._unmounting:
            self._delta_buf = ""
            return
        if self._delta_buf:
            streams = self.query("#agent-stream")
            if streams:
                streams.first(RichLog).write(Text(self._delta_buf, style="#c0caf5"))
            self._delta_buf = ""
        self._update_live_preview()

    def _merge_dynamic_commands(self, slash_commands: list[str]) -> None:
        existing = {c.name for c in self._dynamic_commands}
        for raw in slash_commands:
            name = raw if raw.startswith("/") else f"/{raw}"
            if name not in existing:
                existing.add(name)
                self._dynamic_commands.append(
                    AgentCommand(name, "Agent command reported at session init")
                )

    @staticmethod
    def _format_tokens(tokens: int) -> str:
        if tokens >= 1000:
            return f"{tokens / 1000:.1f}k tok"
        return f"{tokens} tok"

    def _on_agent_event(self, event: AgentEvent) -> None:
        if self._unmounting:
            return

        if isinstance(event, RawLineEvent):
            self._on_raw_chunk(event.text)
            return

        streams = self.query("#agent-stream")
        if not streams:
            return
        stream = streams.first(RichLog)

        if isinstance(event, SessionInitEvent):
            if event.model:
                self._active_model = event.model
            if event.slash_commands:
                self._merge_dynamic_commands(event.slash_commands)
            self._update_banner()
            short_sid = event.session_id[:8] if event.session_id else "active"
            details = f"model={self._active_model}" if self._active_model else ""
            if event.permission_mode:
                details = f"{details} mode={event.permission_mode}".strip()
            suffix = f" ({details})" if details else ""
            self._write_wrapper_note(f"Session {short_sid} ready{suffix}")
            return

        if isinstance(event, TextDeltaEvent):
            self._delta_buf += event.text
            while "\n" in self._delta_buf:
                line, self._delta_buf = self._delta_buf.split("\n", 1)
                stream.write(Text(line, style="#c0caf5"))
            self._update_live_preview()
            return

        if isinstance(event, AssistantMessageEvent):
            self._flush_delta_buf()
            for line in event.text.splitlines():
                stream.write(Text(line, style="#c0caf5"))
            return

        if isinstance(event, ToolCallEvent):
            self._flush_delta_buf()
            row = Text()
            row.append("  ⚙ ", style="bold #7dcfff")
            row.append(event.name, style="bold #7dcfff")
            if event.summary:
                row.append(f"  {event.summary}", style="#9aa5ce")
            stream.write(row)
            if event.is_edit:
                self.call_later(self.refresh_git_state, True)
            return

        if isinstance(event, ToolResultEvent):
            row = Text()
            if event.is_error:
                row.append("  ✖ ", style="bold #f7768e")
                row.append(f"{event.name} failed", style="#f7768e")
                if event.output_preview:
                    row.append(f": {event.output_preview}", style="#f7768e")
            else:
                row.append("  ↳ ", style="#9ece6a")
                row.append(event.name, style="#9ece6a")
                if event.output_preview:
                    row.append(f" · {event.output_preview}", style="#565f89")
            stream.write(row)
            self.call_later(self.refresh_git_state, True)
            return

        if isinstance(event, TurnResultEvent):
            self._flush_delta_buf()
            if event.fallback_text:
                for line in event.fallback_text.splitlines():
                    stream.write(Text(line, style="#c0caf5"))

            parts: list[str] = []
            if event.duration_s is not None:
                parts.append(f"{event.duration_s:.1f}s")
            if event.total_tokens is not None:
                parts.append(self._format_tokens(event.total_tokens))
            if event.cost_usd is not None:
                parts.append(f"${event.cost_usd:.4f}".rstrip("0").rstrip("."))

            if parts:
                stats_parts = [p for p in parts if "tok" in p or "$" in p]
                if stats_parts:
                    self._stats_label = " · ".join(stats_parts)
                self._update_banner()

            is_err = event.status not in ("success", "SUCCESS")
            row = Text()
            if is_err:
                row.append("  ✖ ", style="bold #f7768e")
                row.append(event.status, style="bold #f7768e")
                if event.error:
                    row.append(f": {event.error}", style="#f7768e")
            else:
                row.append("  ✓ Done", style="bold #9ece6a")
                if parts:
                    row.append(" · " + " · ".join(parts), style="#565f89")
            stream.write(row)
            self.call_later(self.refresh_git_state, True)
            return

        if isinstance(event, PermissionRequestEvent):
            self._flush_delta_buf()
            row = Text()
            row.append("  ⏳ Permission requested: ", style="bold #e0af68")
            row.append(event.tool_name, style="bold #c0caf5")
            if event.summary:
                row.append(f" ({event.summary})", style="#9aa5ce")
            stream.write(row)
            self._prompt_permission(event)
            return

        if isinstance(event, NoticeEvent):
            self._write_wrapper_note(event.text, error=event.is_error)

    def _prompt_permission(self, req: PermissionRequestEvent) -> None:
        if self._unmounting:
            return

        def _on_decision(result: tuple[str, bool] | None) -> None:
            if self._unmounting:
                return
            decision, persist = result or ("deny", False)
            allow = decision == "allow"
            suggestions = req.suggestions if (allow and persist) else None
            self.run_worker(
                self._send_permission_reply(
                    req=req,
                    allow=allow,
                    suggestions=suggestions,
                ),
                exclusive=False,
            )

        self.push_screen(PermissionModal(req), _on_decision)

    async def _send_permission_reply(
        self,
        req: PermissionRequestEvent,
        allow: bool,
        suggestions: list | None,
    ) -> None:
        try:
            await self.transport.respond_permission(
                request_id=req.request_id,
                allow=allow,
                updated_input=req.raw_input,
                updated_permissions=suggestions,
            )
            label = "Allowed" if allow else "Denied"
            self._write_wrapper_note(f"{label} {req.tool_name}", error=not allow)
        except Exception as exc:
            self._write_wrapper_note(f"Failed sending permission response: {exc}", error=True)

    def _on_raw_chunk(self, chunk: str) -> None:
        if self._unmounting:
            return
        streams = self.query("#agent-stream")
        if not streams:
            return
        stream = streams.first(RichLog)
        self._stream_buf += chunk
        hint_detected = False

        while "\n" in self._stream_buf:
            line, self._stream_buf = self._stream_buf.split("\n", 1)
            stream.write(Text.from_ansi(line))
            if self.adapter.detect_file_change_hint(line):
                hint_detected = True

        if self._flush_timer is not None:
            self._flush_timer.stop()
            self._flush_timer = None

        if self._stream_buf:
            self._flush_timer = self.set_timer(0.06, self._flush_partial_stream)

        if hint_detected:
            self.call_later(self.refresh_git_state, True)

    def _flush_partial_stream(self) -> None:
        self._flush_timer = None
        if self._unmounting or not self._stream_buf:
            self._stream_buf = ""
            return
        streams = self.query("#agent-stream")
        if not streams:
            self._stream_buf = ""
            return
        line = self._stream_buf
        self._stream_buf = ""
        streams.first(RichLog).write(Text.from_ansi(line))
        if self.adapter.detect_file_change_hint(line):
            self.call_later(self.refresh_git_state, True)

    def _on_agent_exit(self, code: int) -> None:
        if self._unmounting:
            return
        self._flush_partial_stream()
        self._flush_delta_buf()
        self._write_wrapper_note(
            f"Agent process exited with code {code}. Use :restart or :start to relaunch.",
            error=(code != 0),
        )
        self._update_banner()
        self.call_later(self.refresh_git_state, True)

    async def _periodic_git_poll(self) -> None:
        await self.refresh_git_state(force=False)

    async def refresh_git_state(self, force: bool = False) -> None:
        if self._refresh_in_flight:
            return
        self._refresh_in_flight = True
        try:
            new_state = await get_repo_state(self.cwd)
            changed = force or (new_state.fingerprint != self._repo_state.fingerprint)
            self._repo_state = new_state
            self._update_banner()
            if changed:
                await self._render_file_list()
        finally:
            self._refresh_in_flight = False

    async def _render_file_list(self) -> None:
        file_list = self.query_one("#file-list", ListView)
        files = self._repo_state.files

        target_path = self._selected_path
        if target_path is None or not any(f.path == target_path for f in files):
            target_path = files[0].path if files else None
        self._selected_path = target_path

        await file_list.clear()
        if not files:
            await self._render_selected_diff(None)
            return

        selected_idx = 0
        for idx, change in enumerate(files):
            await file_list.append(FileChangeItem(change))
            if change.path == target_path:
                selected_idx = idx

        file_list.index = selected_idx
        await self._render_selected_diff(files[selected_idx])

    async def _render_selected_diff(self, change: FileChange | None) -> None:
        meta = self.query_one("#diff-meta", Static)
        diff_view = self.query_one("#diff-view", RichLog)
        diff_view.clear()

        if not self._repo_state.is_git_repo:
            meta.update("Not a Git repository")
            diff_view.write(Text("Initialize a Git repo (`git init`) to track agent diffs live.", style="#565f89"))
            return

        if change is None:
            meta.update("✓ Working tree clean — no diffs")
            diff_view.write(
                Text(
                    "No modified or untracked files.\n"
                    "Ask the agent to edit a file (or run /demo-edit in mock mode).",
                    style="#565f89",
                )
            )
            return

        diff_text, hunks = await get_file_diff(self.cwd, change)
        hunk_label = "hunk" if len(hunks) == 1 else "hunks"
        meta.update(
            f"{change.path}  ·  {len(hunks)} {hunk_label}  ·  +{change.additions} -{change.deletions}"
        )
        diff_view.write(render_diff_rich(diff_text))

    def _current_file_change(self) -> FileChange | None:
        files = self._repo_state.files
        if not files:
            return None
        file_list = self.query_one("#file-list", ListView)
        highlighted = file_list.highlighted_child
        if isinstance(highlighted, FileChangeItem):
            return highlighted.change
        if self._selected_path is not None:
            for item in files:
                if item.path == self._selected_path:
                    return item
        return files[0]

    async def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if isinstance(event.item, FileChangeItem):
            self._selected_path = event.item.change.path
            await self._render_selected_diff(event.item.change)

    async def on_list_view_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, FileChangeItem):
            self._selected_path = event.item.change.path
            await self._render_selected_diff(event.item.change)

    def on_input_changed(self, event: CommandInput.Changed) -> None:
        if event.input.id != "command-input":
            return
        self._update_suggestions(event.value)

    def _update_suggestions(self, value: str) -> None:
        bar = self.query_one("#suggestions", Static)
        stripped = value.lstrip()
        token = stripped.split(maxsplit=1)[0] if stripped else ""

        candidates: list[AgentCommand] = []
        if stripped.startswith("/") and " " not in stripped:
            candidates = [
                c for c in self._dynamic_commands if c.name.startswith(token.lower())
            ]
        elif stripped.startswith(":") and " " not in stripped:
            candidates = [
                c for c in WRAPPER_COMMANDS if c.name.startswith(token.lower())
            ]

        self._matching_commands = candidates
        if not candidates:
            bar.remove_class("visible")
            bar.update("")
            return

        preview = Text()
        preview.append("Tab ↹  ", style="bold #7aa2f7")
        for idx, cmd in enumerate(candidates[:5]):
            if idx > 0:
                preview.append("  │  ", style="#3b4261")
            preview.append(cmd.name, style="bold #9ece6a" if cmd.name.startswith(":") else "bold #7dcfff")
            if cmd.arg_hint:
                preview.append(f" {cmd.arg_hint}", style="#565f89")
            preview.append(f" {cmd.description}", style="#a9b1d6")
        if len(candidates) > 5:
            preview.append(f"  (+{len(candidates) - 5} more)", style="#565f89")

        bar.update(preview)
        bar.add_class("visible")

    def on_command_input_tab_complete(self, _event: CommandInput.TabComplete) -> None:
        if not self._matching_commands:
            return
        cmd = self._matching_commands[0]
        inp = self.query_one("#command-input", CommandInput)
        suffix = " " if cmd.takes_args else ""
        inp.value = f"{cmd.name}{suffix}"
        inp.cursor_position = len(inp.value)

    async def on_input_submitted(self, event: CommandInput.Submitted) -> None:
        if event.input.id != "command-input":
            return
        raw = event.value.strip()
        inp = self.query_one("#command-input", CommandInput)
        inp.value = ""
        self._update_suggestions("")

        if not raw:
            return

        inp.record_history(raw)
        if raw.startswith(":"):
            await self._dispatch_wrapper_command(raw)
        else:
            self.send_to_agent(raw)

    def prefill_input(self, text: str) -> None:
        inp = self.query_one("#command-input", CommandInput)
        inp.value = text
        inp.cursor_position = len(text)
        inp.focus()

    def send_to_agent(self, text: str) -> None:
        self._write_user_echo(text)
        if not self.transport.is_running:
            self._write_wrapper_note(
                "Agent process is not running. Run :start or :restart first.",
                error=True,
            )
            return
        self.run_worker(self._send_async(text), exclusive=False)

    async def _send_async(self, text: str) -> None:
        try:
            await self.transport.send_user_input(text)
        except Exception as exc:
            self._write_wrapper_note(f"Failed sending input to agent: {exc}", error=True)

    async def _dispatch_wrapper_command(self, raw: str) -> None:
        cmd = raw.split(maxsplit=1)[0].lower()
        if cmd == ":help":
            self._print_help()
        elif cmd == ":refresh":
            await self.action_refresh_diffs()
            self._write_wrapper_note("Git status and diffs refreshed.")
        elif cmd == ":stage":
            await self._stage_current(force_stage=True)
        elif cmd == ":unstage":
            await self._stage_current(force_stage=False)
        elif cmd == ":revert":
            await self.action_revert_selected()
        elif cmd == ":restart":
            await self.action_restart_agent()
        elif cmd == ":stop":
            await self.action_stop_agent()
        elif cmd == ":start":
            await self.action_start_agent()
        elif cmd == ":interrupt":
            self.action_interrupt_agent()
        elif cmd == ":clear":
            self.action_clear_stream()
        elif cmd == ":diff":
            self.action_toggle_diff()
        elif cmd in (":quit", ":q", ":exit"):
            await self.action_quit()
        else:
            self._write_wrapper_note(
                f"Unknown wrapper command '{cmd}'. Type :help for available commands.",
                error=True,
            )

    def _print_help(self) -> None:
        stream = self.query_one("#agent-stream", RichLog)
        stream.write(Text("── Wrapper Commands (:) ──────────────────────────────", style="bold #7aa2f7"))
        for c in WRAPPER_COMMANDS:
            line = Text()
            line.append(f"  {c.name:<12}", style="bold #9ece6a")
            line.append(c.description, style="#c0caf5")
            stream.write(line)
        stream.write(
            Text(
                f"── Agent Commands (/) · {self.adapter.display_name} ─────────────",
                style="bold #bb9af7",
            )
        )
        for c in self._dynamic_commands:
            line = Text()
            hint = f" {c.arg_hint}" if c.arg_hint else ""
            line.append(f"  {c.name + hint:<20}", style="bold #7dcfff")
            line.append(c.description, style="#c0caf5")
            stream.write(line)

    async def _stage_current(self, force_stage: bool | None = None) -> None:
        change = self._current_file_change()
        if change is None:
            self._write_wrapper_note("No changed file selected.", error=True)
            return

        do_stage = (not change.staged) if force_stage is None else force_stage
        if do_stage:
            ok, msg = await stage_file(self.cwd, change.path)
        else:
            ok, msg = await unstage_file(self.cwd, change.path)
        self._write_wrapper_note(msg, error=not ok)
        await self.refresh_git_state(force=True)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-stage":
            await self.action_stage_toggle()
        elif event.button.id == "btn-revert":
            await self.action_revert_selected()
        elif event.button.id == "btn-refresh":
            await self.action_refresh_diffs()

    async def on_diff_explorer_pane_stage_toggle_requested(
        self, _event: DiffExplorerPane.StageToggleRequested
    ) -> None:
        await self.action_stage_toggle()

    async def on_diff_explorer_pane_revert_requested(
        self, _event: DiffExplorerPane.RevertRequested
    ) -> None:
        await self.action_revert_selected()

    async def on_diff_explorer_pane_refresh_requested(
        self, _event: DiffExplorerPane.RefreshRequested
    ) -> None:
        await self.action_refresh_diffs()

    def action_toggle_diff(self) -> None:
        diff_pane = self.query_one("#diff-pane", DiffExplorerPane)
        stream_pane = self.query_one("#stream-pane", Vertical)
        self._diff_visible = not self._diff_visible
        if self._diff_visible:
            diff_pane.remove_class("hidden")
            stream_pane.remove_class("expanded")
        else:
            diff_pane.add_class("hidden")
            stream_pane.add_class("expanded")

    async def action_refresh_diffs(self) -> None:
        await self.refresh_git_state(force=True)

    async def action_stage_toggle(self) -> None:
        await self._stage_current(force_stage=None)

    async def action_revert_selected(self) -> None:
        change = self._current_file_change()
        if change is None:
            self._write_wrapper_note("No changed file selected to revert.", error=True)
            return

        def _on_confirm(confirmed: bool | None) -> None:
            if confirmed:
                self.run_worker(self._perform_revert(change), exclusive=False)

        self.push_screen(
            ConfirmRevertModal(change.path, untracked=change.untracked),
            _on_confirm,
        )

    async def _perform_revert(self, change: FileChange) -> None:
        ok, msg = await revert_file(self.cwd, change)
        self._write_wrapper_note(msg, error=not ok)
        await self.refresh_git_state(force=True)

    def action_interrupt_agent(self) -> None:
        if not self.process.is_running:
            self._write_wrapper_note("Agent process is not running.", error=True)
            return
        self.process.interrupt()
        self._write_wrapper_note("Sent SIGINT to background agent.")

    async def action_stop_agent(self) -> None:
        if not self.process.is_running:
            self._write_wrapper_note("Agent process is already stopped.")
            return
        await self.process.stop()
        self._update_banner()
        self._write_wrapper_note("Background agent stopped.")

    async def action_start_agent(self) -> None:
        if self.process.is_running:
            self._write_wrapper_note("Agent process is already running.")
            return
        await self._start_agent_process()
        self._write_wrapper_note("Background agent started.")

    async def action_restart_agent(self) -> None:
        self._write_wrapper_note("Restarting background agent...")
        await self.process.stop()
        await self._start_agent_process()

    def action_clear_stream(self) -> None:
        self._delta_buf = ""
        self._update_live_preview()
        self.query_one("#agent-stream", RichLog).clear()

    def action_cycle_focus(self) -> None:
        inp = self.query_one("#command-input", CommandInput)
        file_list = self.query_one("#file-list", ListView)
        diff_view = self.query_one("#diff-view", RichLog)

        if not self._diff_visible:
            inp.focus()
            return

        order = [inp, file_list, diff_view]
        current = self.focused
        if current in order:
            nxt = order[(order.index(current) + 1) % len(order)]
        else:
            nxt = inp
        nxt.focus()

    async def action_quit(self) -> None:
        self._unmounting = True
        await self.transport.stop()
        self.exit()
