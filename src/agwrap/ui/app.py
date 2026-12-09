"""Main multi-session Textual application for agwrap."""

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

from agwrap.adapters import ADAPTERS, WRAPPER_COMMANDS, AgentAdapter, AgentCommand
from agwrap.git_diff import (
    FileChange,
    RepoState,
    get_file_diff,
    get_repo_state,
    render_diff_with_hunks,
    revert_file,
    stage_file,
    unstage_file,
)
from agwrap.session import ACTIVE_STATES, AgentSession, AgentState
from agwrap.ui.ascii_fx import AsciiAtmosphere
from agwrap.ui.widgets import (
    AgentLauncherModal,
    CommandInput,
    ConfirmRevertModal,
    DiffExplorerPane,
    FileChangeItem,
    PermissionModal,
    SessionListItem,
    StatusBanner,
    ThinkingPanel,
)


class _NullTransport:
    """Safe fallback stub when no session is active yet."""

    transport_name = "none"
    is_running = False
    pid = None
    returncode = None
    session_id = None

    def resize(self, rows: int, cols: int) -> None:
        return None


class AgWrapCommandProvider(Provider):
    """Command Palette (Ctrl+P) provider for wrapper actions, sessions, and agent commands."""

    def _entries(self) -> list[tuple[str, str, object]]:
        app = self.app
        assert isinstance(app, AgWrapApp)
        entries: list[tuple[str, str, object]] = [
            ("Session: New Parallel Session", "Open Agent Launcher to spawn a parallel agent (Ctrl+N)", app.action_new_session),
            ("Session: Close Active Session", "Stop and close the active session", app.action_close_session),
            ("Session: Toggle Sessions Sidebar", "Show or hide the parallel sessions sidebar (Ctrl+B)", app.action_toggle_sidebar),
            ("View: Cycle Diff Layout", "Cycle Split / Fullscreen Diff / Agent Focus (Ctrl+D)", app.action_toggle_diff),
            ("View: Toggle Thought Trail", "Expand or collapse the agent thinking block (Ctrl+T)", app.action_toggle_thinking),
            ("Git: Refresh Diffs", "Force rescan Git status & diffs (Ctrl+R)", app.action_refresh_diffs),
            ("Git: Stage / Unstage File", "Toggle stage state for selected file", app.action_stage_toggle),
            ("Git: Revert Selected File", "Discard edits or delete untracked file", app.action_revert_selected),
            ("Agent: Restart Active", "Stop and respawn the active agent process", app.action_restart_agent),
            ("Agent: Interrupt (SIGINT)", "Send Ctrl+C / SIGINT to the active agent (Ctrl+X)", app.action_interrupt_agent),
            ("Agent: Stop Active", "Terminate the active agent process", app.action_stop_agent),
            ("Agent: Start Active", "Start the active agent if stopped", app.action_start_agent),
            ("View: Clear Stream", "Clear the active session output stream (Ctrl+L)", app.action_clear_stream),
        ]
        for idx, sess in enumerate(app.sessions, start=1):
            entries.append(
                (
                    f"Switch Session {idx}: {sess.title} ({sess.adapter.name})",
                    f"State: {sess.state.value}",
                    lambda sid=sess.id: app.run_worker(app.switch_session(sid), exclusive=False),
                )
            )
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
    """Multi-session Nordic Slate terminal wrapper with animated ASCII states & fullscreen diff."""

    TITLE = "agwrap"
    CSS_PATH = "styles.tcss"
    COMMANDS = App.COMMANDS | {AgWrapCommandProvider}

    BINDINGS = [
        Binding("ctrl+n", "new_session", "New Agent", priority=True),
        Binding("ctrl+b", "toggle_sidebar", "Sessions", priority=True),
        Binding("ctrl+d", "toggle_diff", "Diff Layout", priority=True),
        Binding("ctrl+t", "toggle_thinking", "Thought", priority=True),
        Binding("ctrl+r", "refresh_diffs", "Refresh", priority=True),
        Binding("ctrl+x", "interrupt_agent", "Interrupt", priority=True),
        Binding("ctrl+l", "clear_stream", "Clear", priority=True),
        Binding("f2", "cycle_focus", "Focus", priority=True),
        Binding("ctrl+q", "quit", "Quit", priority=True),
        Binding("alt+1", "switch_slot(0)", "S1", show=False, priority=True),
        Binding("alt+2", "switch_slot(1)", "S2", show=False, priority=True),
        Binding("alt+3", "switch_slot(2)", "S3", show=False, priority=True),
        Binding("alt+4", "switch_slot(3)", "S4", show=False, priority=True),
        Binding("alt+5", "switch_slot(4)", "S5", show=False, priority=True),
        Binding("alt+6", "switch_slot(5)", "S6", show=False, priority=True),
        Binding("alt+7", "switch_slot(6)", "S7", show=False, priority=True),
        Binding("alt+8", "switch_slot(7)", "S8", show=False, priority=True),
        Binding("alt+9", "switch_slot(8)", "S9", show=False, priority=True),
    ]

    def __init__(
        self,
        adapter: AgentAdapter | None = None,
        cmd: list[str] | None = None,
        cwd: Path | None = None,
        transport_override: str | None = None,
        model: str | None = None,
        permission_mode: str | None = None,
        open_launcher: bool = False,
    ) -> None:
        super().__init__()
        self._initial_adapter = adapter
        self._initial_cmd = list(cmd) if cmd else (list(adapter.default_cmd) if adapter else None)
        self.cwd = (cwd or Path.cwd()).resolve()
        self._initial_transport = transport_override
        self._initial_model = model
        self._initial_permission_mode = permission_mode
        self._open_launcher = open_launcher or (adapter is None)

        self.sessions: list[AgentSession] = []
        self._active_session_id: str | None = None
        self._session_counter: int = 0
        self._null_transport = _NullTransport()

        self._repo_state = RepoState(
            is_git_repo=False,
            root=None,
            branch="...",
            files=[],
            fingerprint="",
        )
        self._selected_path: str | None = None
        self._current_hunk_lines: list[int] = []
        self._current_hunk_idx: int = -1
        self._layout_mode: str = "split"
        self._sidebar_visible: bool = True
        self._sidebar_tick: int = 0
        self._sidebar_timer: Timer | None = None
        self._poll_timer: Timer | None = None
        self._refresh_in_flight: bool = False
        self._unmounting: bool = False
        self._matching_commands: list[AgentCommand] = []

    @property
    def active_session(self) -> AgentSession | None:
        if self._active_session_id is None:
            return None
        for s in self.sessions:
            if s.id == self._active_session_id:
                return s
        return None

    @property
    def adapter(self) -> AgentAdapter:
        sess = self.active_session
        if sess is not None:
            return sess.adapter
        return self._initial_adapter or ADAPTERS["mock"]

    @property
    def transport(self):
        sess = self.active_session
        return sess.transport if sess is not None else self._null_transport

    @property
    def process(self):
        return self.transport

    def available_agent_commands(self) -> list[AgentCommand]:
        sess = self.active_session
        if sess is not None:
            return sess.dynamic_commands
        return self.adapter.commands

    def compose(self) -> ComposeResult:
        yield StatusBanner(id="status-banner")
        with Horizontal(id="workspace"):
            with Vertical(id="sessions-sidebar"):
                yield Static("◈ SESSIONS", id="sidebar-header", markup=False)
                yield ListView(id="session-list")
                yield Button("+ Nouvelle session", id="btn-new-session", variant="primary", compact=True)
            with Vertical(id="stream-pane"):
                yield AsciiAtmosphere(id="ascii-fx")
                yield RichLog(
                    id="agent-stream",
                    highlight=False,
                    markup=False,
                    wrap=True,
                    auto_scroll=True,
                )
                yield ThinkingPanel(id="thinking-panel", markup=False)
                yield Static("", id="live-stream-preview", markup=False)
            with DiffExplorerPane(id="diff-pane"):
                yield ListView(id="file-list")
                with Vertical(id="diff-content-col"):
                    yield Static("No file selected", id="diff-meta", markup=False)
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
                        yield Button("Next Hunk", id="btn-next-hunk", compact=True)
                        yield Button("Refresh", id="btn-refresh", compact=True)
        with Vertical(id="command-dock"):
            yield Static("", id="suggestions")
            with Horizontal(id="prompt-row"):
                yield Static("❯", id="prompt-prefix")
                yield CommandInput(
                    id="command-input",
                    placeholder="Message, /commande-agent, :commande-wrapper (:help), Ctrl+N nouvelle session, Ctrl+P...",
                    compact=True,
                )
        yield Footer()

    async def on_mount(self) -> None:
        self._apply_layout_mode("split")
        await self.refresh_git_state(force=True)
        self._poll_timer = self.set_interval(1.5, self._periodic_git_poll)

        if self._initial_adapter is not None and not self._open_launcher:
            await self.create_session(
                adapter=self._initial_adapter,
                cmd=self._initial_cmd or list(self._initial_adapter.default_cmd),
                transport_override=self._initial_transport,
                model=self._initial_model,
                permission_mode=self._initial_permission_mode,
            )
            self.query_one("#command-input", CommandInput).focus()
        else:
            self._update_banner()
            self.push_screen(AgentLauncherModal(initial=True), self._on_launcher_result)

    async def on_unmount(self) -> None:
        self._unmounting = True
        if self._poll_timer is not None:
            self._poll_timer.stop()
            self._poll_timer = None
        if self._sidebar_timer is not None:
            self._sidebar_timer.stop()
            self._sidebar_timer = None
        if self.sessions:
            await asyncio.gather(*(s.stop() for s in self.sessions), return_exceptions=True)

    def on_resize(self, event) -> None:
        cols = max(40, int(event.size.width * 0.50))
        rows = max(12, event.size.height - 9)
        for sess in self.sessions:
            sess.transport.resize(rows=rows, cols=cols)

    def _on_launcher_result(self, result: dict | None) -> None:
        if self._unmounting:
            return
        if result is None:
            if self.active_session is not None:
                self.query_one("#command-input", CommandInput).focus()
            return
        adapter_name = result["adapter_name"]
        adapter = ADAPTERS[adapter_name]
        self.run_worker(
            self._launch_from_modal(
                adapter=adapter,
                model=result.get("model"),
                permission_mode=result.get("permission_mode"),
            ),
            exclusive=False,
        )

    async def _launch_from_modal(
        self,
        adapter: AgentAdapter,
        model: str | None,
        permission_mode: str | None,
    ) -> None:
        await self.create_session(
            adapter=adapter,
            cmd=list(adapter.default_cmd),
            model=model,
            permission_mode=permission_mode,
        )
        if not self._unmounting:
            self.query_one("#command-input", CommandInput).focus()

    async def create_session(
        self,
        adapter: AgentAdapter,
        cmd: list[str],
        transport_override: str | None = None,
        model: str | None = None,
        permission_mode: str | None = None,
        title: str | None = None,
    ) -> AgentSession:
        self._session_counter += 1
        sid = f"s{self._session_counter}"
        sess_title = title or f"{adapter.name}-{self._session_counter}"
        session = AgentSession(
            session_id=sid,
            title=sess_title,
            adapter=adapter,
            cmd=cmd,
            cwd=self.cwd,
            on_update=self._on_session_update,
            transport_override=transport_override,
            model=model,
            permission_mode=permission_mode,
        )
        self.sessions.append(session)
        await self._rebuild_sidebar()
        await self.switch_session(sid)

        cols = max(40, int(self.size.width * 0.50)) if self.size.width else 80
        rows = max(12, self.size.height - 9) if self.size.height else 28
        await session.start(rows=rows, cols=cols)
        return session

    async def switch_session(self, session_id: str) -> None:
        target = next((s for s in self.sessions if s.id == session_id), None)
        if target is None:
            return

        self._active_session_id = session_id
        target.unread = False

        stream = self.query_one("#agent-stream", RichLog)
        stream.clear()
        for entry in target.entries:
            stream.write(entry)

        fx = self.query_one("#ascii-fx", AsciiAtmosphere)
        fx.set_agent_state(
            target.state,
            detail=target.state_detail,
            instant=(target.state not in ACTIVE_STATES),
        )

        self.query_one("#thinking-panel", ThinkingPanel).sync_from_session(target)
        self._sync_live_preview(target)
        self._update_banner()
        self._refresh_sidebar_items()

        session_list = self.query_one("#session-list", ListView)
        for idx, s in enumerate(self.sessions):
            if s.id == session_id:
                if session_list.index != idx:
                    session_list.index = idx
                break

        inp = self.query_one("#command-input", CommandInput)
        self._update_suggestions(inp.value)

        if target.pending_permission is not None and not isinstance(self.screen, PermissionModal):
            self._prompt_session_permission(target)

    async def _rebuild_sidebar(self) -> None:
        if self._unmounting:
            return
        session_list = self.query_one("#session-list", ListView)
        await session_list.clear()
        for idx, s in enumerate(self.sessions):
            item = SessionListItem(s.id)
            item.refresh_view(
                s,
                index=idx,
                is_active=(s.id == self._active_session_id),
                anim_tick=self._sidebar_tick,
            )
            await session_list.append(item)

        if self._active_session_id is not None:
            for idx, s in enumerate(self.sessions):
                if s.id == self._active_session_id:
                    session_list.index = idx
                    break

    def _refresh_sidebar_items(self) -> None:
        if self._unmounting:
            return
        lists = self.query("#session-list")
        if not lists:
            return
        session_list = lists.first(ListView)
        by_id = {s.id: (idx, s) for idx, s in enumerate(self.sessions)}
        for child in session_list.children:
            if isinstance(child, SessionListItem) and child.session_id in by_id:
                idx, sess = by_id[child.session_id]
                child.refresh_view(
                    sess,
                    index=idx,
                    is_active=(sess.id == self._active_session_id),
                    anim_tick=self._sidebar_tick,
                )

    def _sync_sidebar_timer(self) -> None:
        if self._unmounting:
            return
        any_active = any(s.state in ACTIVE_STATES for s in self.sessions)
        if any_active and self._sidebar_timer is None:
            self._sidebar_timer = self.set_interval(0.15, self._on_sidebar_tick)
        elif not any_active and self._sidebar_timer is not None:
            self._sidebar_timer.stop()
            self._sidebar_timer = None

    def _on_sidebar_tick(self) -> None:
        self._sidebar_tick += 1
        self._refresh_sidebar_items()

    def _sync_live_preview(self, session: AgentSession | None) -> None:
        if self._unmounting:
            return
        previews = self.query("#live-stream-preview")
        if not previews:
            return
        preview = previews.first(Static)
        if session is not None and session.delta_buf:
            preview.update(session.delta_buf)
            preview.add_class("visible")
        else:
            preview.update("")
            preview.remove_class("visible")

    def _on_session_update(self, session: AgentSession, kind: str) -> None:
        if self._unmounting:
            return

        self._sync_sidebar_timer()

        if kind == "git_hint":
            self.call_later(self.refresh_git_state, True)

        if session.id != self._active_session_id:
            if kind in ("state", "permission", "exit"):
                if session.state in (AgentState.IDLE, AgentState.PERMISSION, AgentState.EXITED):
                    session.unread = True
                self._refresh_sidebar_items()
                self._update_banner()
            return

        if kind == "append":
            streams = self.query("#agent-stream")
            if streams and session.entries:
                streams.first(RichLog).write(session.entries[-1])
        elif kind == "preview":
            self._sync_live_preview(session)
        elif kind == "thinking":
            panels = self.query("#thinking-panel")
            if panels:
                panels.first(ThinkingPanel).sync_from_session(session)
        elif kind == "state":
            fxs = self.query("#ascii-fx")
            if fxs:
                fxs.first(AsciiAtmosphere).set_agent_state(
                    session.state,
                    detail=session.state_detail,
                )
            self._update_banner()
            self._refresh_sidebar_items()
        elif kind == "permission":
            fxs = self.query("#ascii-fx")
            if fxs:
                fxs.first(AsciiAtmosphere).set_agent_state(
                    AgentState.PERMISSION,
                    detail=session.state_detail,
                )
            self._update_banner()
            self._refresh_sidebar_items()
            self._prompt_session_permission(session)
        elif kind == "exit":
            self._update_banner()
            self._refresh_sidebar_items()

    def _prompt_session_permission(self, session: AgentSession) -> None:
        if self._unmounting or session.pending_permission is None:
            return
        if isinstance(self.screen, PermissionModal):
            return

        req = session.pending_permission

        def _on_decision(result: tuple[str, bool] | None) -> None:
            if self._unmounting:
                return
            decision, persist = result or ("deny", False)
            allow = decision == "allow"
            self.run_worker(
                session.respond_permission(allow=allow, persist=persist),
                exclusive=False,
            )

        self.push_screen(PermissionModal(req), _on_decision)

    def _update_banner(self) -> None:
        if self._unmounting:
            return
        banners = self.query("#status-banner")
        if not banners:
            return
        sess = self.active_session
        banner = banners.first(StatusBanner)
        if sess is None:
            banner.update_status(
                session_title="",
                adapter_display="No Agent",
                agent_state=AgentState.STOPPED,
                pid=None,
                repo=self._repo_state,
                transport_label="none",
                layout_mode=self._layout_mode,
                session_count=len(self.sessions),
            )
            return

        banner.update_status(
            session_title=sess.title,
            adapter_display=sess.adapter.display_name,
            agent_state=sess.state,
            pid=sess.transport.pid if sess.transport.is_running else None,
            repo=self._repo_state,
            transport_label=sess.transport.transport_name,
            model=sess.model,
            stats_label=sess.stats_label,
            layout_mode=self._layout_mode,
            session_count=len(self.sessions),
        )

    def _write_wrapper_note(self, message: str, error: bool = False) -> None:
        sess = self.active_session
        if sess is not None:
            sess.append_note(message, error=error)
            return
        if self._unmounting:
            return
        streams = self.query("#agent-stream")
        if not streams:
            return
        txt = Text()
        txt.append("✖ " if error else "◈ ", style="bold #fda4af" if error else "bold #5eead4")
        txt.append(message, style="#fda4af" if error else "#94a3b8")
        streams.first(RichLog).write(txt)

    async def _periodic_git_poll(self) -> None:
        await self.refresh_git_state(force=False)

    async def refresh_git_state(self, force: bool = False) -> None:
        if self._refresh_in_flight or self._unmounting:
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
        if self._unmounting:
            return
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
        if self._unmounting:
            return
        meta = self.query_one("#diff-meta", Static)
        diff_view = self.query_one("#diff-view", RichLog)
        diff_view.clear()
        self._current_hunk_lines = []
        self._current_hunk_idx = -1

        if not self._repo_state.is_git_repo:
            meta.update("Not a Git repository")
            diff_view.write(Text("Initialize a Git repo (`git init`) to track agent diffs live.", style="#64748b"))
            return

        if change is None:
            meta.update("✓ Working tree clean — no diffs")
            diff_view.write(
                Text(
                    "No modified or untracked files.\n"
                    "Ask the agent to edit a file (or run /demo-edit in mock mode).",
                    style="#64748b",
                )
            )
            return

        diff_text, hunks = await get_file_diff(self.cwd, change)
        rendered, hunk_lines = render_diff_with_hunks(diff_text)
        self._current_hunk_lines = hunk_lines
        self._current_hunk_idx = 0 if hunk_lines else -1
        hunk_label = "hunk" if len(hunks) == 1 else "hunks"
        meta.update(
            f"{change.path}  ·  {len(hunks)} {hunk_label}  ·  +{change.additions} -{change.deletions}"
        )
        diff_view.write(rendered)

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
        elif isinstance(event.item, SessionListItem):
            if event.item.session_id != self._active_session_id:
                await self.switch_session(event.item.session_id)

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
                c for c in self.available_agent_commands() if c.name.startswith(token.lower())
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
        preview.append("Tab ↹  ", style="bold #5eead4")
        for idx, cmd in enumerate(candidates[:5]):
            if idx > 0:
                preview.append("  │  ", style="#3f4a61")
            preview.append(cmd.name, style="bold #6ee7b7" if cmd.name.startswith(":") else "bold #7dd3fc")
            if cmd.arg_hint:
                preview.append(f" {cmd.arg_hint}", style="#64748b")
            preview.append(f" {cmd.description}", style="#cbd5e1")
        if len(candidates) > 5:
            preview.append(f"  (+{len(candidates) - 5} more)", style="#64748b")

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
        sess = self.active_session
        if sess is None:
            self._write_wrapper_note("No active session. Press Ctrl+N to launch an agent.", error=True)
            return
        self.run_worker(sess.send_user_input(text), exclusive=False)

    async def _dispatch_wrapper_command(self, raw: str) -> None:
        parts = raw.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd == ":help":
            self._print_help()
        elif cmd == ":new":
            self.action_new_session()
        elif cmd == ":close":
            await self.action_close_session()
        elif cmd == ":rename":
            if not arg:
                self._write_wrapper_note("Usage: :rename <title>", error=True)
            elif self.active_session is not None:
                self.active_session.title = arg
                self._refresh_sidebar_items()
                self._update_banner()
                self._write_wrapper_note(f"Session renamed to «{arg}».")
        elif cmd == ":sidebar":
            self.action_toggle_sidebar()
        elif cmd == ":thought":
            self.action_toggle_thinking()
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
            lower_arg = arg.lower()
            if lower_arg in ("full", "fullscreen"):
                self._apply_layout_mode("fullscreen-diff")
            elif lower_arg == "split":
                self._apply_layout_mode("split")
            elif lower_arg in ("off", "hide"):
                self._apply_layout_mode("agent-only")
            else:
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
        stream.write(Text("── Wrapper Commands (:) ──────────────────────────────", style="bold #5eead4"))
        for c in WRAPPER_COMMANDS:
            line = Text()
            hint = f" {c.arg_hint}" if c.arg_hint else ""
            line.append(f"  {c.name + hint:<20}", style="bold #6ee7b7")
            line.append(c.description, style="#edf2f7")
            stream.write(line)
        stream.write(
            Text(
                f"── Agent Commands (/) · {self.adapter.display_name} ─────────────",
                style="bold #c4b5fd",
            )
        )
        for c in self.available_agent_commands():
            line = Text()
            hint = f" {c.arg_hint}" if c.arg_hint else ""
            line.append(f"  {c.name + hint:<20}", style="bold #7dd3fc")
            line.append(c.description, style="#edf2f7")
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
        bid = event.button.id
        if bid == "btn-new-session":
            self.action_new_session()
        elif bid == "btn-stage":
            await self.action_stage_toggle()
        elif bid == "btn-revert":
            await self.action_revert_selected()
        elif bid == "btn-next-hunk":
            self.action_next_hunk()
        elif bid == "btn-refresh":
            await self.action_refresh_diffs()

    def on_thinking_panel_toggle_requested(self, _event: ThinkingPanel.ToggleRequested) -> None:
        self.action_toggle_thinking()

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

    def on_diff_explorer_pane_next_hunk_requested(
        self, _event: DiffExplorerPane.NextHunkRequested
    ) -> None:
        self.action_next_hunk()

    def on_diff_explorer_pane_prev_hunk_requested(
        self, _event: DiffExplorerPane.PrevHunkRequested
    ) -> None:
        self.action_prev_hunk()

    def on_diff_explorer_pane_exit_fullscreen_requested(
        self, _event: DiffExplorerPane.ExitFullscreenRequested
    ) -> None:
        if self._layout_mode == "fullscreen-diff":
            self._apply_layout_mode("split")
            self.query_one("#command-input", CommandInput).focus()

    def _apply_layout_mode(self, mode: str) -> None:
        self._layout_mode = mode
        stream_pane = self.query_one("#stream-pane", Vertical)
        diff_pane = self.query_one("#diff-pane", DiffExplorerPane)

        if mode == "split":
            stream_pane.remove_class("hidden")
            diff_pane.remove_class("hidden")
            diff_pane.remove_class("fullscreen")
        elif mode == "fullscreen-diff":
            stream_pane.add_class("hidden")
            diff_pane.remove_class("hidden")
            diff_pane.add_class("fullscreen")
            if self._repo_state.files:
                self.query_one("#file-list", ListView).focus()
            else:
                self.query_one("#diff-view", RichLog).focus()
        else:  # agent-only
            stream_pane.remove_class("hidden")
            diff_pane.add_class("hidden")
            diff_pane.remove_class("fullscreen")
            self.query_one("#command-input", CommandInput).focus()

        self._update_banner()

    def action_toggle_diff(self) -> None:
        order = ("split", "fullscreen-diff", "agent-only")
        nxt = order[(order.index(self._layout_mode) + 1) % len(order)]
        self._apply_layout_mode(nxt)

    def action_toggle_sidebar(self) -> None:
        sidebar = self.query_one("#sessions-sidebar", Vertical)
        self._sidebar_visible = not self._sidebar_visible
        if self._sidebar_visible:
            sidebar.remove_class("hidden")
        else:
            sidebar.add_class("hidden")

    def action_toggle_thinking(self) -> None:
        sess = self.active_session
        if sess is None or sess.last_thinking is None:
            return
        sess.thinking_expanded = not sess.thinking_expanded
        self.query_one("#thinking-panel", ThinkingPanel).sync_from_session(sess)

    def action_next_hunk(self) -> None:
        if not self._current_hunk_lines:
            return
        self._current_hunk_idx = (self._current_hunk_idx + 1) % len(self._current_hunk_lines)
        target_y = self._current_hunk_lines[self._current_hunk_idx]
        self.query_one("#diff-view", RichLog).scroll_to(y=target_y, animate=False)

    def action_prev_hunk(self) -> None:
        if not self._current_hunk_lines:
            return
        self._current_hunk_idx = (self._current_hunk_idx - 1) % len(self._current_hunk_lines)
        target_y = self._current_hunk_lines[self._current_hunk_idx]
        self.query_one("#diff-view", RichLog).scroll_to(y=target_y, animate=False)

    def action_new_session(self) -> None:
        if not isinstance(self.screen, AgentLauncherModal):
            self.push_screen(
                AgentLauncherModal(initial=(len(self.sessions) == 0)),
                self._on_launcher_result,
            )

    async def action_close_session(self) -> None:
        sess = self.active_session
        if sess is None:
            return
        await sess.stop()
        self.sessions = [s for s in self.sessions if s.id != sess.id]
        self._active_session_id = None
        await self._rebuild_sidebar()
        if self.sessions:
            await self.switch_session(self.sessions[0].id)
        else:
            self.query_one("#agent-stream", RichLog).clear()
            self.query_one("#ascii-fx", AsciiAtmosphere).set_agent_state(
                AgentState.STOPPED, instant=True
            )
            self.query_one("#thinking-panel", ThinkingPanel).sync_from_session(None)
            self._sync_live_preview(None)
            self._update_banner()
            self.action_new_session()

    async def action_switch_slot(self, index: int) -> None:
        if 0 <= index < len(self.sessions):
            await self.switch_session(self.sessions[index].id)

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
        sess = self.active_session
        if sess is None or not sess.transport.is_running:
            self._write_wrapper_note("Active agent process is not running.", error=True)
            return
        sess.interrupt()

    async def action_stop_agent(self) -> None:
        sess = self.active_session
        if sess is None or not sess.transport.is_running:
            self._write_wrapper_note("Active agent process is already stopped.")
            return
        await sess.transport.stop()
        sess.state = AgentState.STOPPED
        sess.state_detail = ""
        self.query_one("#ascii-fx", AsciiAtmosphere).set_agent_state(AgentState.STOPPED)
        self._update_banner()
        self._refresh_sidebar_items()
        sess.append_note("Agent stopped.")

    async def action_start_agent(self) -> None:
        sess = self.active_session
        if sess is None:
            self.action_new_session()
            return
        if sess.transport.is_running:
            self._write_wrapper_note("Active agent process is already running.")
            return
        cols = max(40, int(self.size.width * 0.50)) if self.size.width else 80
        rows = max(12, self.size.height - 9) if self.size.height else 28
        await sess.start(rows=rows, cols=cols)

    async def action_restart_agent(self) -> None:
        sess = self.active_session
        if sess is None:
            self.action_new_session()
            return
        sess.append_note("Restarting active agent...")
        cols = max(40, int(self.size.width * 0.50)) if self.size.width else 80
        rows = max(12, self.size.height - 9) if self.size.height else 28
        await sess.restart(rows=rows, cols=cols)

    def action_clear_stream(self) -> None:
        sess = self.active_session
        if sess is not None:
            sess.clear_entries()
        self.query_one("#agent-stream", RichLog).clear()
        self._sync_live_preview(sess)

    def action_cycle_focus(self) -> None:
        inp = self.query_one("#command-input", CommandInput)
        session_list = self.query_one("#session-list", ListView)
        file_list = self.query_one("#file-list", ListView)
        diff_view = self.query_one("#diff-view", RichLog)

        order = []
        if self._layout_mode != "fullscreen-diff":
            order.append(inp)
        if self._sidebar_visible and self._layout_mode != "fullscreen-diff":
            order.append(session_list)
        if self._layout_mode != "agent-only":
            order.extend([file_list, diff_view])

        if not order:
            inp.focus()
            return

        current = self.focused
        if current in order:
            nxt = order[(order.index(current) + 1) % len(order)]
        else:
            nxt = order[0]
        nxt.focus()

    async def action_quit(self) -> None:
        self._unmounting = True
        if self._poll_timer is not None:
            self._poll_timer.stop()
            self._poll_timer = None
        if self._sidebar_timer is not None:
            self._sidebar_timer.stop()
            self._sidebar_timer = None
        if self.sessions:
            await asyncio.gather(*(s.stop() for s in self.sessions), return_exceptions=True)
        self.exit()
