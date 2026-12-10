"""Main multi-session Textual application for agwrap (obsidian, keyboard-first CLI)."""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.command import DiscoveryHit, Hit, Hits, Provider
from textual.containers import Horizontal, Vertical
from textual.scrollbar import ScrollBar
from textual.theme import Theme
from textual.timer import Timer
from textual.widgets import Footer, ListView, RichLog, Static, TextArea

from agwrap.adapters import ADAPTERS, WRAPPER_COMMANDS, AgentAdapter, AgentCommand
from agwrap.files import fuzzy_match_files, list_workspace_files, load_settings, save_settings
from agwrap.git_diff import (
    DiffHunk,
    FileChange,
    GitPublishInfo,
    RepoState,
    commit_and_push,
    create_session_worktree,
    detect_diff_language,
    get_file_diff,
    get_publish_info,
    get_repo_state,
    list_repo_worktrees,
    merge_worktree_branch,
    push_branch,
    remove_session_worktree,
    render_diff_with_hunks,
    revert_file,
    revert_hunk,
    stage_file,
    stage_hunk,
    unstage_file,
)
from agwrap.history import PreviewTurn, SavedConversation
from agwrap.notify import send_terminal_notification
from agwrap.session import ACTIVE_STATES, AgentSession, AgentState
from agwrap.transports import _derive_agy_base_cmd
from agwrap.ui.ascii_fx import AtmosphericRichLog
from agwrap.ui.screensaver_fx import SCENE_LABELS, SCREENSAVER_SCENES
from agwrap.ui.widgets import (
    AgentLauncherModal,
    AsciiScreensaverModal,
    AskUserQuestionModal,
    CommandInput,
    ConfirmRevertModal,
    DiffCommentModal,
    DiffExplorerPane,
    FileChangeItem,
    HairlineScrollBarRender,
    PermissionModal,
    PermissionModeModal,
    ResumeConversationModal,
    SessionsModal,
    ShipDiffModal,
    StatusBanner,
    ThinkingPanel,
    ToolOutputsModal,
    TurnStatusLine,
)

_AT_TOKEN_RE = re.compile(r"(?:^|\s)@([^\s]*)$")

OBSIDIAN_THEME = Theme(
    name="obsidian",
    primary="#a78bfa",
    secondary="#8b5cf6",
    accent="#c4b5fd",
    foreground="#f4f4f5",
    background="ansi_default",
    surface="ansi_default",
    panel="ansi_default",
    boost="#27272a",
    warning="#fbbf24",
    error="#f87171",
    success="#4ade80",
    dark=True,
    ansi=True,
    variables={
        "ansi-background": "ansi_default",
        "ansi-foreground": "ansi_default",
        "scrollbar-background": "ansi_default",
        "scrollbar-background-hover": "ansi_default",
        "scrollbar-background-active": "ansi_default",
        "scrollbar-corner-color": "ansi_default",
        "scrollbar": "#3f3f46",
        "scrollbar-hover": "#a78bfa",
        "scrollbar-active": "#c4b5fd",
        "footer-background": "ansi_default",
        "footer-foreground": "#71717a",
        "footer-key-background": "ansi_default",
        "footer-key-foreground": "#c4b5fd",
        "footer-description-background": "ansi_default",
        "footer-description-foreground": "#71717a",
        "footer-item-background": "ansi_default",
        "block-cursor-background": "#262038",
        "block-cursor-foreground": "#f5f3ff",
        "input-cursor-background": "ansi_default",
        "input-cursor-foreground": "ansi_default",
        "input-selection-background": "#3b2f63",
    },
)


class _NullTransport:
    """Safe fallback stub when no session is active yet."""

    transport_name = "none"
    is_running = False
    pid = None
    returncode = None
    session_id = None

    def resize(self, rows: int, cols: int) -> None:
        del rows, cols
        return None


class AgWrapCommandProvider(Provider):
    """Command Palette (Ctrl+P) provider for wrapper actions, sessions, and agent commands."""

    def _entries(self) -> list[tuple[str, str, object]]:
        app = self.app
        assert isinstance(app, AgWrapApp)
        entries: list[tuple[str, str, object]] = [
            ("Session: Open Sessions Modal", "View & switch parallel sessions (Ctrl+S)", app.action_open_sessions),
            ("Session: New Parallel Session", "Open Agent Launcher for Claude / agy (Ctrl+N)", app.action_new_session),
            ("Session: Close Active Session", "Stop and close the active session", app.action_close_session),
            ("Session: Toggle Done Status", "Mark or unmark active session as completed (:done)", app.action_toggle_session_done),
            ("Session: Jump to Next Alert / Unread", "Focus session awaiting permission/question or unread output (Alt+0)", lambda: app.run_worker(app.action_jump_attention(), exclusive=False)),
            ("Session: Resume Saved Conversation", "Browse & resume past Claude / agy conversations (Ctrl+R)", app.action_open_resume),
            ("Agent: Select Execution Mode", "Choose execution/permission mode (Shift+Tab)", app.action_open_mode_picker),
            ("View: Inspect Tool Outputs", "Open full tool outputs modal (Ctrl+O)", app.action_open_tools),
            ("Agent: Show Usage & Quotas", "Display visual quota & context usage card (:usage)", lambda: app.run_worker(app._show_usage_card(), exclusive=False)),
            ("View: Toggle Diff Drawer", "Expand or collapse right Diff drawer (Ctrl+D)", app.action_toggle_diff),
            ("View: Toggle Fullscreen Diff", "Expand Diff view to fullscreen", lambda: app._apply_diff_state(open=True, fullscreen=not app._diff_fullscreen)),
            ("View: Toggle Thought Trail", "Expand or collapse the agent thinking block (Ctrl+T)", app.action_toggle_thinking),
            ("Git: Refresh Diffs", "Force rescan Git status & diffs (F5 / :refresh)", app.action_refresh_diffs),
            ("Git: Stage / Unstage File", "Toggle stage state for selected file", app.action_stage_toggle),
            ("Git: Stage / Unstage Active Hunk", "Stage or unstage selected diff hunk (S in diff)", lambda: app.run_worker(app.action_stage_hunk(), exclusive=False)),
            ("Git: Comment Active Hunk for Agent", "Annotate active hunk and send review feedback to agent (c in diff)", app.action_comment_hunk),
            ("Git: Validate, Commit & Push", "Approve diff and commit/push directly or via agent (P in diff / :push)", lambda: app.run_worker(app.action_open_ship_modal(), exclusive=False)),
            ("Git: Revert Selected File", "Discard edits or delete untracked file", app.action_revert_selected),
            ("Git: Worktree Status / List", "Inspect session worktree and active repo worktrees (:worktree status)", lambda: app.run_worker(app._handle_worktree_cmd("status"), exclusive=False)),
            ("Agent: Interrupt Turn", "Interrupt the active agent turn (Ctrl+X)", app.action_interrupt_agent),
            ("Agent: Clear Prompt Queue", "Discard queued prompts for active session", lambda: app._handle_queue_cmd("clear")),
            ("Agent: Restart Active", "Stop and respawn the active agent process", app.action_restart_agent),
            ("Agent: Stop Active", "Terminate the active agent process", app.action_stop_agent),
            ("Agent: Start Active", "Start the active agent if stopped", app.action_start_agent),
            ("View: Clear Stream", "Clear the active session output stream (Ctrl+L)", app.action_clear_stream),
            ("View: Toggle Terminal Notifications", "Enable or disable native terminal OSC notifications (:notify toggle)", app.action_toggle_notifications),
            ("View: Launch ASCII Screensaver", "Preview full-screen ASCII screensaver now (:screensaver)", app.action_launch_screensaver),
            ("View: Toggle ASCII Screensaver", "Enable or disable idle ASCII screensaver (:screensaver toggle)", app.action_toggle_screensaver),
        ]
        for idx, sess in enumerate(app.sessions, start=1):
            entries.append(
                (
                    f"Switch Session {idx}: {sess.title} ({sess.adapter.name})",
                    f"State: {sess.state.value}",
                    lambda sid=sess.id: app.run_worker(app._switch_and_focus(sid), exclusive=False),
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
    """Matte-black, keyboard-first multi-session terminal wrapper for Claude Code & agy."""

    TITLE = "agwrap"
    CSS_PATH = "styles.tcss"
    COMMANDS = App.COMMANDS | {AgWrapCommandProvider}

    BINDINGS = [
        Binding("ctrl+s", "open_sessions", "Sessions", priority=True),
        Binding("ctrl+n", "new_session", "New", priority=True),
        Binding("ctrl+r", "open_resume", "Resume", priority=True),
        Binding("shift+tab", "open_mode_picker", "Mode", priority=True),
        Binding("ctrl+o", "open_tools", "Tools", priority=True),
        Binding("ctrl+d", "toggle_diff", "Diff", priority=True),
        Binding("ctrl+t", "toggle_thinking", "Thought", priority=True),
        Binding("ctrl+x", "interrupt_agent", "Stop", priority=True),
        Binding("f5", "refresh_diffs", "Refresh", show=False, priority=True),
        Binding("ctrl+l", "clear_stream", "Clear", show=False, priority=True),
        Binding("f2", "cycle_focus", "Focus", priority=True),
        Binding("ctrl+q", "quit", "Quit", priority=True),
        Binding("escape", "handle_escape", "Esc", show=False),
        Binding("alt+0", "jump_attention", "Alert", show=False, priority=True),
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
        continue_session: bool = False,
        resume_id: str | None = None,
        effort: str | None = None,
        sandbox: bool = False,
        debug_log: Path | None = None,
        open_launcher: bool = False,
        screensaver_enabled: bool | None = None,
        screensaver_timeout: int | None = None,
    ) -> None:
        super().__init__(ansi_color=True)
        ScrollBar.renderer = HairlineScrollBarRender
        self.register_theme(OBSIDIAN_THEME)
        self.theme = "obsidian"

        cfg = load_settings()
        self._screensaver_enabled: bool = (
            bool(cfg["screensaver_enabled"])
            if screensaver_enabled is None
            else bool(screensaver_enabled)
        )
        self._screensaver_timeout: int = (
            max(10, int(screensaver_timeout))
            if screensaver_timeout is not None
            else int(cfg["screensaver_timeout"])
        )
        raw_scene = str(cfg.get("screensaver_scene") or "orbit")
        self._screensaver_scene: str = (
            raw_scene if raw_scene in SCREENSAVER_SCENES else SCREENSAVER_SCENES[0]
        )
        self._notifications_enabled: bool = bool(cfg.get("notifications_enabled", True))
        self._last_activity_at: float = time.monotonic()

        self._initial_adapter = adapter
        self._initial_cmd = list(cmd) if cmd else (list(adapter.default_cmd) if adapter else None)
        self.cwd = (cwd or Path.cwd()).resolve()
        self._initial_transport = transport_override
        self._initial_model = model
        self._initial_permission_mode = permission_mode
        self._initial_continue = continue_session
        self._initial_resume_id = resume_id
        self._initial_effort = effort
        self._initial_sandbox = sandbox
        self._initial_debug_log = debug_log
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
        self._workspace_files: list[str] = []
        self._selected_path: str | None = None
        self._current_hunk_lines: list[int] = []
        self._current_hunk_idx: int = -1
        self._current_diff_text: str = ""
        self._current_hunks: list[DiffHunk] = []
        self._last_rendered_diff_path: str | None = None
        self._diff_comments: list[dict[str, object]] = []
        self._diff_open: bool = False
        self._diff_fullscreen: bool = False
        self._diff_user_dismissed: bool = False
        self._diff_user_pinned: bool = False
        self._last_diff_fp: str = ""
        self._banner_tick: int = 0
        self._banner_timer: Timer | None = None
        self._poll_timer: Timer | None = None
        self._refresh_in_flight: bool = False
        self._refresh_pending: bool = False
        self._diff_render_seq: int = 0
        self._pending_mark_done_sessions: set[str] = set()
        self._unmounting: bool = False
        self._matching_commands: list[AgentCommand] = []
        self._matching_files: list[str] = []

    @property
    def active_session(self) -> AgentSession | None:
        if self._active_session_id is None:
            return None
        for s in self.sessions:
            if s.id == self._active_session_id:
                return s
        return None

    def _active_cwd(self) -> Path:
        sess = self.active_session
        return sess.cwd if sess is not None else self.cwd

    @property
    def adapter(self) -> AgentAdapter:
        sess = self.active_session
        if sess is not None:
            return sess.adapter
        return self._initial_adapter or ADAPTERS["claude"]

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
            with Vertical(id="stream-pane"):
                yield AtmosphericRichLog(
                    id="agent-stream",
                    highlight=False,
                    markup=False,
                    wrap=True,
                    auto_scroll=True,
                )
                yield ThinkingPanel(id="thinking-panel", markup=False)
                yield Static("", id="live-stream-preview", markup=False)
                yield TurnStatusLine(id="turn-status", markup=False)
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
                    yield Static(
                        "j/k nav · n/p hunk · s/S stage · x/X rev · c/C review · P push · f full · Esc",
                        id="diff-hints",
                        markup=False,
                    )
        with Vertical(id="command-dock"):
            yield Static("", id="suggestions")
            with Horizontal(id="prompt-row"):
                yield Static("❯", id="prompt-prefix")
                yield CommandInput(
                    id="command-input",
                    placeholder="Prompt (Shift+Enter/Ctrl+J newline), @file, /cmd, :cmd (:help)...",
                )
        yield Footer()

    async def on_mount(self) -> None:
        self._apply_diff_state(open=False, fullscreen=False)
        await self.refresh_git_state(force=True)
        self._workspace_files = await list_workspace_files(self._active_cwd())
        self._poll_timer = self.set_interval(1.5, self._periodic_git_poll)

        if self._initial_adapter is not None and not self._open_launcher:
            await self.create_session(
                adapter=self._initial_adapter,
                cmd=self._initial_cmd or list(self._initial_adapter.default_cmd),
                transport_override=self._initial_transport,
                model=self._initial_model,
                permission_mode=self._initial_permission_mode,
                continue_session=self._initial_continue,
                resume_id=self._initial_resume_id,
                effort=self._initial_effort,
                sandbox=self._initial_sandbox,
                debug_log=self._initial_debug_log,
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
        if self._banner_timer is not None:
            self._banner_timer.stop()
            self._banner_timer = None
        if self.sessions:
            await asyncio.gather(*(s.stop() for s in self.sessions), return_exceptions=True)

    def on_resize(self, event) -> None:
        cols = max(40, int(event.size.width * 0.56))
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
                continue_session=bool(result.get("continue_session")),
                resume_id=result.get("resume_id"),
                use_worktree=bool(result.get("use_worktree")),
            ),
            exclusive=False,
        )

    async def _launch_from_modal(
        self,
        adapter: AgentAdapter,
        model: str | None,
        permission_mode: str | None,
        continue_session: bool = False,
        resume_id: str | None = None,
        use_worktree: bool = False,
    ) -> None:
        await self.create_session(
            adapter=adapter,
            cmd=list(adapter.default_cmd),
            model=model,
            permission_mode=permission_mode,
            continue_session=continue_session,
            resume_id=resume_id,
            effort=self._initial_effort,
            sandbox=self._initial_sandbox,
            debug_log=self._initial_debug_log,
            use_worktree=use_worktree,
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
        continue_session: bool = False,
        resume_id: str | None = None,
        effort: str | None = None,
        sandbox: bool = False,
        debug_log: Path | None = None,
        title: str | None = None,
        initial_preview: list[PreviewTurn] | None = None,
        use_worktree: bool = False,
        worktree_path: Path | None = None,
        worktree_branch: str | None = None,
        worktree_root: Path | None = None,
    ) -> AgentSession:
        self._session_counter += 1
        sid = f"s{self._session_counter}"
        sess_title = title or f"{adapter.name}-{self._session_counter}"
        session_cwd = Path(worktree_path).resolve() if worktree_path else self.cwd
        wt_err_note: str | None = None
        if use_worktree and worktree_path is None:
            ok_wt, wt_p, wt_b, wt_msg = await create_session_worktree(self.cwd, sess_title)
            if ok_wt and wt_p is not None:
                session_cwd = wt_p
                worktree_path = wt_p
                worktree_branch = wt_b
                worktree_root = self.cwd
            else:
                wt_err_note = wt_msg

        session = AgentSession(
            session_id=sid,
            title=sess_title,
            adapter=adapter,
            cmd=cmd,
            cwd=session_cwd,
            on_update=self._on_session_update,
            transport_override=transport_override,
            model=model,
            permission_mode=permission_mode,
            continue_session=continue_session,
            resume_id=resume_id,
            effort=effort,
            sandbox=sandbox,
            debug_log=debug_log,
            initial_preview=initial_preview,
            worktree_path=worktree_path,
            worktree_branch=worktree_branch,
            worktree_root=worktree_root,
        )
        self.sessions.append(session)
        await self.switch_session(sid)

        if worktree_branch:
            session.append_note(f"Worktree isolé : {worktree_branch} ({session_cwd})")
        elif wt_err_note:
            session.append_note(wt_err_note, error=True)

        cols = max(40, int(self.size.width * 0.56)) if self.size.width else 80
        rows = max(12, self.size.height - 9) if self.size.height else 28
        await session.start(rows=rows, cols=cols)
        return session

    async def switch_session(self, session_id: str) -> None:
        target = next((s for s in self.sessions if s.id == session_id), None)
        if target is None:
            return

        prev_sess = self.active_session
        prev_cwd = prev_sess.cwd if prev_sess is not None else self.cwd

        self._active_session_id = session_id
        target.unread = False

        stream = self.query_one("#agent-stream", AtmosphericRichLog)
        stream.clear()
        for entry in target.entries:
            stream.write(entry)
        stream.set_agent_state(
            target.state,
            detail=target.state_detail,
            instant=(target.state not in ACTIVE_STATES),
        )

        self.query_one("#thinking-panel", ThinkingPanel).sync_from_session(target)
        self._sync_live_preview(target)
        self._sync_turn_status(target)
        self._update_banner()

        if not self._unmounting and self.is_running and prev_cwd != target.cwd:
            self._last_diff_fp = ""
            self._selected_path = None
            self._last_rendered_diff_path = None
            await self.refresh_git_state(force=True)
            self._workspace_files = await list_workspace_files(self._active_cwd())

        inp = self.query_one("#command-input", CommandInput)
        self._update_suggestions(inp.value)

        if target.pending_question is not None and not isinstance(
            self.screen, (PermissionModal, AskUserQuestionModal)
        ):
            self._prompt_session_question(target)
        elif target.pending_permission is not None and not isinstance(
            self.screen, (PermissionModal, AskUserQuestionModal)
        ):
            self._prompt_session_permission(target)

    async def _switch_and_focus(self, session_id: str) -> None:
        await self.switch_session(session_id)
        if not self._unmounting and not isinstance(
            self.screen, (PermissionModal, AskUserQuestionModal)
        ):
            self.query_one("#command-input", CommandInput).focus()

    def _sync_banner_timer(self) -> None:
        if self._unmounting:
            return
        any_bg_active = any(
            s.id != self._active_session_id and s.state in ACTIVE_STATES
            for s in self.sessions
        )
        if any_bg_active and self._banner_timer is None:
            self._banner_timer = self.set_interval(0.2, self._on_banner_tick)
        elif not any_bg_active and self._banner_timer is not None:
            self._banner_timer.stop()
            self._banner_timer = None

    def _on_banner_tick(self) -> None:
        self._banner_tick += 1
        self._update_banner()

    def _sync_live_preview(self, session: AgentSession | None) -> None:
        if self._unmounting:
            return
        previews = self.query("#live-stream-preview")
        if not previews:
            return
        preview = previews.first(Static)
        if session is not None and session.delta_buf:
            tail = "\n".join(session.delta_buf.splitlines()[-6:])
            preview.update(tail)
            preview.add_class("visible")
        else:
            preview.update("")
            preview.remove_class("visible")

    def _sync_turn_status(self, session: AgentSession | None) -> None:
        if self._unmounting:
            return
        lines = self.query("#turn-status")
        if lines:
            lines.first(TurnStatusLine).sync_from_session(session)

    def _on_session_update(self, session: AgentSession, kind: str) -> None:
        if self._unmounting:
            return

        self._touch_activity()
        self._sync_banner_timer()

        if kind == "git_hint":
            if session.id == self._active_session_id:
                self.call_later(self.refresh_git_state, True, True)
            return

        if kind == "turn_done" and session.id in self._pending_mark_done_sessions:
            self._pending_mark_done_sessions.discard(session.id)
            session.set_done(True)
            self._update_banner()
            if session.id == self._active_session_id:
                self.call_later(self.refresh_git_state, True, True)

        if session.id != self._active_session_id:
            if kind == "turn_done":
                send_terminal_notification(
                    "agwrap · Tour terminé",
                    f"{session.title} a terminé",
                    enabled=self._notifications_enabled,
                )
            elif kind == "permission":
                send_terminal_notification(
                    "agwrap · Approbation requise",
                    f"{session.title} ({session.state_detail})",
                    enabled=self._notifications_enabled,
                )
            elif kind == "question":
                send_terminal_notification(
                    "agwrap · Question de l'agent",
                    f"{session.title} attend votre réponse",
                    enabled=self._notifications_enabled,
                )
            elif kind == "exit":
                send_terminal_notification(
                    "agwrap · Session terminée",
                    f"{session.title} ({session.state_detail})",
                    enabled=self._notifications_enabled,
                )
            if kind in ("state", "permission", "question", "exit"):
                if session.state in (AgentState.IDLE, AgentState.PERMISSION, AgentState.EXITED):
                    session.unread = True
                self._update_banner()
            return

        if kind == "turn_done":
            if session.last_turn_duration_s >= 5.0:
                send_terminal_notification(
                    "agwrap · Tour terminé",
                    f"{session.title} a terminé ({session.last_turn_duration_s:.1f}s)",
                    enabled=self._notifications_enabled,
                )
            return

        if kind == "append":
            streams = self.query("#agent-stream")
            if streams and session.entries:
                streams.first(RichLog).write(session.entries[-1])
        elif kind == "clear":
            streams = self.query("#agent-stream")
            if streams:
                streams.first(RichLog).clear()
        elif kind == "preview":
            self._sync_live_preview(session)
        elif kind == "thinking":
            panels = self.query("#thinking-panel")
            if panels:
                panels.first(ThinkingPanel).sync_from_session(session)
        elif kind == "state":
            streams = self.query("#agent-stream")
            if streams:
                streams.first(AtmosphericRichLog).set_agent_state(
                    session.state,
                    detail=session.state_detail,
                )
            self._sync_turn_status(session)
            self._update_banner()
        elif kind == "permission":
            send_terminal_notification(
                "agwrap · Approbation requise",
                f"{session.title} ({session.state_detail})",
                enabled=self._notifications_enabled,
            )
            streams = self.query("#agent-stream")
            if streams:
                streams.first(AtmosphericRichLog).set_agent_state(
                    AgentState.PERMISSION,
                    detail=session.state_detail,
                )
            self._sync_turn_status(session)
            self._update_banner()
            self._prompt_session_permission(session)
        elif kind == "question":
            send_terminal_notification(
                "agwrap · Question de l'agent",
                f"{session.title} attend votre réponse",
                enabled=self._notifications_enabled,
            )
            streams = self.query("#agent-stream")
            if streams:
                streams.first(AtmosphericRichLog).set_agent_state(
                    AgentState.PERMISSION,
                    detail=session.state_detail,
                )
            self._sync_turn_status(session)
            self._update_banner()
            self._prompt_session_question(session)
        elif kind == "exit":
            if "exit 0" not in session.state_detail:
                send_terminal_notification(
                    "agwrap · Session terminée",
                    f"{session.title} ({session.state_detail})",
                    enabled=self._notifications_enabled,
                )
            self._sync_turn_status(session)
            self._update_banner()

    def _prompt_session_permission(self, session: AgentSession) -> None:
        if self._unmounting or session.pending_permission is None:
            return
        if isinstance(self.screen, (PermissionModal, AskUserQuestionModal)):
            return
        if isinstance(self.screen, AsciiScreensaverModal):
            self.screen.dismiss({"disable": False, "scene": self._screensaver_scene})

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

    def _prompt_session_question(self, session: AgentSession) -> None:
        if self._unmounting or session.pending_question is None:
            return
        if isinstance(self.screen, (PermissionModal, AskUserQuestionModal)):
            return
        if isinstance(self.screen, AsciiScreensaverModal):
            self.screen.dismiss({"disable": False, "scene": self._screensaver_scene})

        req = session.pending_question

        def _on_answers(answers: dict[str, str] | None) -> None:
            if self._unmounting:
                return
            self.run_worker(session.respond_question(answers), exclusive=False)

        self.push_screen(AskUserQuestionModal(req), _on_answers)

    def _update_banner(self) -> None:
        if self._unmounting:
            return
        banners = self.query("#status-banner")
        if not banners:
            return
        sess = self.active_session
        banner = banners.first(StatusBanner)
        layout_label = "diff full" if self._diff_fullscreen else ("diff" if self._diff_open else "")
        if sess is None:
            banner.update_status(
                session_title="",
                adapter_display="no agent",
                agent_state=AgentState.STOPPED,
                pid=None,
                repo=self._repo_state,
                transport_label="none",
                layout_label=layout_label,
                sessions=self.sessions,
                active_session_id=self._active_session_id,
                anim_tick=self._banner_tick,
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
            permission_mode=sess.permission_mode,
            context_pct=sess.context_pct,
            queue_len=len(sess.prompt_queue),
            stats_label=sess.stats_label,
            layout_label=layout_label,
            sessions=self.sessions,
            active_session_id=self._active_session_id,
            anim_tick=self._banner_tick,
            done=sess.done,
            worktree_branch=sess.worktree_branch,
            context_tokens=sess.context_tokens,
            context_window=sess.context_window,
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
        txt.append("✖ " if error else "◈ ", style="bold #f87171" if error else "dim #52525b")
        txt.append(message, style="#f87171" if error else "dim #71717a")
        streams.first(RichLog).write(txt)

    async def _periodic_git_poll(self) -> None:
        await self.refresh_git_state(force=False, from_agent=False)
        self._check_screensaver_idle()

    async def refresh_git_state(self, force: bool = False, from_agent: bool = False) -> None:
        if self._unmounting:
            return
        if self._refresh_in_flight:
            self._refresh_pending = True
            return
        self._refresh_in_flight = True
        try:
            active_cwd = self._active_cwd()
            prev_had_files = len(self._repo_state.files) > 0
            new_state = await get_repo_state(active_cwd)
            changed = (
                force
                or (new_state.fingerprint != self._repo_state.fingerprint)
                or (new_state.root != self._repo_state.root)
            )
            self._repo_state = new_state

            has_files = len(new_state.files) > 0
            if has_files:
                fp_changed = new_state.fingerprint != self._last_diff_fp
                self._last_diff_fp = new_state.fingerprint
                if not self._diff_open and (
                    (from_agent and fp_changed) or not self._diff_user_dismissed
                ):
                    self._diff_user_dismissed = False
                    self._apply_diff_state(open=True, fullscreen=False)
            else:
                self._last_diff_fp = ""
                self._diff_user_dismissed = False
                cleared_after_changes = prev_had_files or from_agent
                if self._diff_open and (
                    cleared_after_changes
                    or (not self._diff_user_pinned and not self._diff_focused())
                ):
                    was_focused = self._diff_focused()
                    self._diff_user_pinned = False
                    self._apply_diff_state(open=False, fullscreen=False)
                    if was_focused and not self._unmounting:
                        self.query_one("#command-input", CommandInput).focus()

            self._update_banner()
            if changed:
                await self._render_file_list()
                self._workspace_files = await list_workspace_files(active_cwd)
        finally:
            self._refresh_in_flight = False
            if self._refresh_pending and not self._unmounting:
                self._refresh_pending = False
                self.call_later(self.refresh_git_state, True, False)

    def _diff_focused(self) -> bool:
        diff_pane = self.query("#diff-pane")
        if not diff_pane:
            return False
        focused = self.focused
        return focused is not None and diff_pane.first() in focused.ancestors_with_self

    async def _render_file_list(self) -> None:
        if self._unmounting or not self.is_running:
            return
        file_lists = self.query("#file-list")
        if not file_lists:
            return
        file_list = file_lists.first(ListView)
        files = self._repo_state.files

        target_path = self._selected_path
        if target_path is None or not any(f.path == target_path for f in files):
            target_path = files[0].path if files else None
        self._selected_path = target_path

        with file_list.prevent(ListView.Highlighted):
            clear_await = file_list.clear()
        await clear_await
        if self._unmounting or not self.is_running:
            return

        if not files:
            await self._render_selected_diff(None)
            return

        selected_idx = 0
        items: list[FileChangeItem] = []
        for idx, change in enumerate(files):
            items.append(FileChangeItem(change))
            if change.path == target_path:
                selected_idx = idx

        await file_list.extend(items)
        if self._unmounting or not self.is_running:
            return

        with file_list.prevent(ListView.Highlighted):
            file_list.index = selected_idx
        await self._render_selected_diff(files[selected_idx])

    def _format_diff_meta_line(self, change: FileChange, hunk_count: int) -> str:
        active_cwd = str(self._active_cwd())
        hunk_label = "hunk" if hunk_count == 1 else "hunks"
        lang = detect_diff_language(change.path)
        lang_part = f"  ·  {lang}" if lang else ""
        line = f"{change.path}{lang_part}  ·  {hunk_count} {hunk_label}  ·  +{change.additions} -{change.deletions}"
        total_queued = sum(1 for c in self._diff_comments if c["cwd"] == active_cwd)
        if total_queued > 0:
            line += f"  ·  ◈ {total_queued} review (C)"
        return line

    def _redraw_current_diff_view(self) -> None:
        if self._unmounting or not self.is_running or not self._current_diff_text:
            return
        change = self._current_file_change()
        if change is None:
            return
        diff_metas = self.query("#diff-meta")
        diff_views = self.query("#diff-view")
        if not diff_metas or not diff_views:
            return
        meta = diff_metas.first(Static)
        diff_view = diff_views.first(RichLog)
        active_cwd_str = str(self._active_cwd())
        commented = {
            int(c["hunk_idx"])
            for c in self._diff_comments
            if c["path"] == change.path and c["cwd"] == active_cwd_str
        }
        rendered, hunk_lines = render_diff_with_hunks(
            self._current_diff_text,
            active_hunk_idx=self._current_hunk_idx,
            commented_hunks=commented,
            file_path=change.path,
        )
        self._current_hunk_lines = hunk_lines
        meta.update(self._format_diff_meta_line(change, len(self._current_hunks)))
        prev_y = diff_view.scroll_offset.y
        diff_view.clear()
        diff_view.write(rendered, shrink=False)
        diff_view.scroll_to(y=prev_y, animate=False)

    async def _render_selected_diff(self, change: FileChange | None) -> None:
        self._diff_render_seq += 1
        render_seq = self._diff_render_seq
        if self._unmounting or not self.is_running:
            return
        diff_metas = self.query("#diff-meta")
        diff_views = self.query("#diff-view")
        if not diff_metas or not diff_views:
            return
        meta = diff_metas.first(Static)
        diff_view = diff_views.first(RichLog)

        if not self._repo_state.is_git_repo:
            diff_view.clear()
            self._current_hunk_lines = []
            self._current_hunk_idx = -1
            self._current_diff_text = ""
            self._current_hunks = []
            self._last_rendered_diff_path = None
            meta.update("Not a Git repository")
            diff_view.write(Text("Initialize a Git repo (`git init`) to track agent diffs.", style="#52525b"))
            return

        if change is None:
            diff_view.clear()
            self._current_hunk_lines = []
            self._current_hunk_idx = -1
            self._current_diff_text = ""
            self._current_hunks = []
            self._last_rendered_diff_path = None
            meta.update("✓ Working tree clean")
            diff_view.write(
                Text(
                    "No modified or untracked files.",
                    style="#52525b",
                )
            )
            return

        active_cwd = self._active_cwd()
        diff_text, hunk_lines_raw = await get_file_diff(active_cwd, change)
        if render_seq != self._diff_render_seq or self._unmounting or not self.is_running:
            return
        diff_metas = self.query("#diff-meta")
        diff_views = self.query("#diff-view")
        if not diff_metas or not diff_views:
            return
        meta = diff_metas.first(Static)
        diff_view = diff_views.first(RichLog)

        self._current_diff_text = diff_text
        self._current_hunks = hunk_lines_raw
        same_file = change.path == self._last_rendered_diff_path
        if hunk_lines_raw:
            active_hunk = (
                min(max(0, self._current_hunk_idx), len(hunk_lines_raw) - 1)
                if same_file and self._current_hunk_idx >= 0
                else 0
            )
        else:
            active_hunk = -1

        active_cwd_str = str(active_cwd)
        commented = {
            int(c["hunk_idx"])
            for c in self._diff_comments
            if c["path"] == change.path and c["cwd"] == active_cwd_str
        }
        rendered, hunk_lines = render_diff_with_hunks(
            diff_text,
            active_hunk_idx=active_hunk,
            commented_hunks=commented,
            file_path=change.path,
        )
        self._current_hunk_lines = hunk_lines
        self._current_hunk_idx = active_hunk if hunk_lines else -1
        meta.update(self._format_diff_meta_line(change, len(hunk_lines_raw)))
        prev_y = diff_view.scroll_offset.y
        diff_view.clear()
        diff_view.write(rendered, shrink=False)
        if not same_file:
            diff_view.scroll_home(animate=False)
            self._last_rendered_diff_path = change.path
        else:
            diff_view.scroll_to(y=prev_y, animate=False)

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
        if event.list_view.id == "file-list" and isinstance(event.item, FileChangeItem):
            self._selected_path = event.item.change.path
            await self._render_selected_diff(event.item.change)

    async def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.list_view.id == "file-list" and isinstance(event.item, FileChangeItem):
            self._selected_path = event.item.change.path
            await self._render_selected_diff(event.item.change)

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area.id != "command-input":
            return
        if isinstance(event.text_area, CommandInput):
            event.text_area.sync_height()
        self._update_suggestions(event.text_area.text)

    def _update_suggestions(self, value: str) -> None:
        bar = self.query_one("#suggestions", Static)
        stripped = value.lstrip()

        # Single-line /agent or :wrapper command suggestions
        if "\n" not in value and stripped:
            token = stripped.split(maxsplit=1)[0]
            if stripped.startswith("/") and " " not in stripped:
                candidates = [
                    c for c in self.available_agent_commands() if c.name.startswith(token.lower())
                ]
                self._matching_commands = candidates
                self._matching_files = []
                if candidates:
                    preview = Text()
                    preview.append("Tab ↹  ", style="bold #fafafa")
                    for idx, cmd in enumerate(candidates[:5]):
                        if idx > 0:
                            preview.append("  │  ", style="#3f3f46")
                        preview.append(cmd.name, style="bold #e4e4e7")
                        if cmd.arg_hint:
                            preview.append(f" {cmd.arg_hint}", style="#52525b")
                        preview.append(f" {cmd.description}", style="#a1a1aa")
                    if len(candidates) > 5:
                        preview.append(f"  (+{len(candidates) - 5} more)", style="#52525b")
                    bar.update(preview)
                    bar.add_class("visible")
                    return
            elif stripped.startswith(":") and " " not in stripped:
                candidates = [
                    c for c in WRAPPER_COMMANDS if c.name.startswith(token.lower())
                ]
                self._matching_commands = candidates
                self._matching_files = []
                if candidates:
                    preview = Text()
                    preview.append("Tab ↹  ", style="bold #fafafa")
                    for idx, cmd in enumerate(candidates[:5]):
                        if idx > 0:
                            preview.append("  │  ", style="#3f3f46")
                        preview.append(cmd.name, style="bold #4ade80")
                        if cmd.arg_hint:
                            preview.append(f" {cmd.arg_hint}", style="#52525b")
                        preview.append(f" {cmd.description}", style="#a1a1aa")
                    if len(candidates) > 5:
                        preview.append(f"  (+{len(candidates) - 5} more)", style="#52525b")
                    bar.update(preview)
                    bar.add_class("visible")
                    return

        # @file fuzzy suggestions near cursor
        inp = self.query_one("#command-input", CommandInput)
        before_cursor = value[: inp.cursor_position] if value else ""
        match = _AT_TOKEN_RE.search(before_cursor)
        if match and self._workspace_files:
            file_matches = fuzzy_match_files(match.group(1), self._workspace_files, limit=5)
            self._matching_commands = []
            self._matching_files = file_matches
            if file_matches:
                preview = Text()
                preview.append("Tab ↹  ", style="bold #fafafa")
                for idx, rel in enumerate(file_matches):
                    if idx > 0:
                        preview.append("  │  ", style="#3f3f46")
                    preview.append(f"@{rel}", style="bold #4ade80" if idx == 0 else "#d4d4d8")
                bar.update(preview)
                bar.add_class("visible")
                return

        self._matching_commands = []
        self._matching_files = []
        bar.remove_class("visible")
        bar.update("")

    def on_command_input_tab_complete(self, _event: CommandInput.TabComplete) -> None:
        inp = self.query_one("#command-input", CommandInput)
        if self._matching_commands:
            cmd = self._matching_commands[0]
            suffix = " " if cmd.takes_args else ""
            inp.value = f"{cmd.name}{suffix}"
            inp.cursor_position = len(inp.value)
            return

        if self._matching_files:
            pos = inp.cursor_position
            text = inp.text
            before = text[:pos]
            after = text[pos:]
            match = _AT_TOKEN_RE.search(before)
            if not match:
                return
            at_pos = before.rfind("@")
            if at_pos < 0:
                return
            inserted = f"@{self._matching_files[0]} "
            new_before = before[:at_pos] + inserted
            inp.load_text(new_before + after)
            inp.cursor_position = len(new_before)
            inp.sync_height()
            self._update_suggestions(inp.text)

    async def on_command_input_submitted(self, event: CommandInput.Submitted) -> None:
        if event.input.id != "command-input":
            return
        raw = event.value.strip()
        inp = self.query_one("#command-input", CommandInput)
        inp.value = ""
        self._update_suggestions("")

        if not raw:
            return

        inp.record_history(raw)
        if raw.lower() == "/mode":
            self.action_open_mode_picker()
        elif raw.lower() == "/resume":
            self.action_open_resume()
        elif raw.startswith(":") and "\n" not in raw:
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

    def _handle_queue_cmd(self, arg: str) -> None:
        sess = self.active_session
        if sess is None:
            self._write_wrapper_note("No active session.", error=True)
            return
        if arg.lower() == "clear":
            cleared = sess.clear_queue()
            self._write_wrapper_note(f"Cleared {cleared} queued prompt(s).")
            return
        if not sess.prompt_queue:
            self._write_wrapper_note("Prompt queue is empty.")
            return
        self._write_wrapper_note(f"{len(sess.prompt_queue)} queued prompt(s):")
        for idx, item in enumerate(sess.prompt_queue, start=1):
            preview = item.splitlines()[0][:80]
            self._write_wrapper_note(f"  [{idx}] {preview}")

    async def _show_usage_card(self) -> None:
        sess = self.active_session
        if sess is None:
            self._write_wrapper_note("No active session.", error=True)
            return
        if sess.adapter.name == "agy":
            await sess.send_user_input("/usage")
        else:
            sess.append_usage_card(title="Claude Code Usage")

    async def _dispatch_wrapper_command(self, raw: str) -> None:
        parts = raw.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd == ":help":
            self._print_help()
        elif cmd == ":sessions":
            self.action_open_sessions()
        elif cmd == ":new":
            self.action_new_session()
        elif cmd == ":close":
            await self.action_close_session()
        elif cmd == ":rename":
            if not arg:
                self._write_wrapper_note("Usage: :rename <title>", error=True)
            elif self.active_session is not None:
                self.active_session.rename(arg)
                self._update_banner()
                self._write_wrapper_note(f"Session renommée en «{self.active_session.title}».")
        elif cmd == ":done":
            self.action_toggle_session_done()
        elif cmd == ":worktree":
            await self._handle_worktree_cmd(arg)
        elif cmd == ":notify":
            self._handle_notify_cmd(arg)
        elif cmd == ":thought":
            self.action_toggle_thinking()
        elif cmd == ":tools":
            self.action_open_tools()
        elif cmd == ":usage":
            await self._show_usage_card()
        elif cmd == ":model":
            if self.active_session is not None:
                await self.active_session.switch_model(arg)
        elif cmd == ":mode":
            if self.active_session is not None:
                if arg:
                    await self.active_session.switch_permission_mode(arg)
                else:
                    self.action_open_mode_picker()
        elif cmd == ":resume":
            if not arg:
                self.action_open_resume()
            elif self.active_session is not None:
                await self.active_session.resume_conversation(arg)
        elif cmd == ":queue":
            self._handle_queue_cmd(arg)
        elif cmd == ":refresh":
            await self.action_refresh_diffs()
            self._write_wrapper_note("Git status and diffs refreshed.")
        elif cmd == ":stage":
            await self._stage_current(force_stage=True)
        elif cmd == ":unstage":
            await self._stage_current(force_stage=False)
        elif cmd == ":revert":
            await self.action_revert_selected()
        elif cmd == ":commit":
            if arg:
                await self._execute_direct_ship(
                    message=arg,
                    stage_all=not any(f.staged for f in self._repo_state.files),
                    push=False,
                    mark_done=False,
                )
            else:
                await self.action_open_ship_modal(default_push=False)
        elif cmd == ":push":
            if arg:
                await self._execute_direct_ship(
                    message=arg,
                    stage_all=not any(f.staged for f in self._repo_state.files),
                    push=True,
                    mark_done=False,
                )
            else:
                await self.action_open_ship_modal(default_push=True)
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
                self._diff_user_pinned = True
                self._diff_user_dismissed = False
                self._apply_diff_state(open=True, fullscreen=True)
            elif lower_arg in ("open", "split"):
                self._diff_user_pinned = True
                self._diff_user_dismissed = False
                self._apply_diff_state(open=True, fullscreen=False)
            elif lower_arg in ("off", "hide", "close"):
                self._diff_user_pinned = False
                self._diff_user_dismissed = True
                self._apply_diff_state(open=False, fullscreen=False)
            else:
                self.action_toggle_diff()
        elif cmd == ":screensaver":
            self._handle_screensaver_cmd(arg)
        elif cmd in (":quit", ":q", ":exit"):
            await self.action_quit()
        else:
            self._write_wrapper_note(
                f"Unknown wrapper command '{cmd}'. Type :help for available commands.",
                error=True,
            )

    def _print_help(self) -> None:
        stream = self.query_one("#agent-stream", RichLog)
        stream.write(Text("── Wrapper Commands (:) ──────────────────────────────", style="bold #f4f4f5"))
        for c in WRAPPER_COMMANDS:
            line = Text()
            hint = f" {c.arg_hint}" if c.arg_hint else ""
            line.append(f"  {c.name + hint:<22}", style="bold #4ade80")
            line.append(c.description, style="#d4d4d8")
            stream.write(line)
        stream.write(
            Text(
                f"── Agent Commands (/) · {self.adapter.display_name} ─────────────",
                style="bold #f4f4f5",
            )
        )
        for c in self.available_agent_commands():
            line = Text()
            hint = f" {c.arg_hint}" if c.arg_hint else ""
            line.append(f"  {c.name + hint:<22}", style="bold #e4e4e7")
            line.append(c.description, style="#a1a1aa")
            stream.write(line)

    async def _stage_current(self, force_stage: bool | None = None) -> None:
        change = self._current_file_change()
        if change is None:
            self._write_wrapper_note("No changed file selected.", error=True)
            return

        active_cwd = self._active_cwd()
        do_stage = (not change.staged) if force_stage is None else force_stage
        if do_stage:
            ok, msg = await stage_file(active_cwd, change.path)
        else:
            ok, msg = await unstage_file(active_cwd, change.path)
        self._write_wrapper_note(msg, error=not ok)
        await self.refresh_git_state(force=True)

    async def on_diff_explorer_pane_stage_toggle_requested(
        self, _event: DiffExplorerPane.StageToggleRequested
    ) -> None:
        await self.action_stage_toggle()

    async def on_diff_explorer_pane_hunk_stage_toggle_requested(
        self, _event: DiffExplorerPane.HunkStageToggleRequested
    ) -> None:
        await self.action_stage_hunk()

    async def on_diff_explorer_pane_revert_requested(
        self, _event: DiffExplorerPane.RevertRequested
    ) -> None:
        await self.action_revert_selected()

    async def on_diff_explorer_pane_hunk_revert_requested(
        self, _event: DiffExplorerPane.HunkRevertRequested
    ) -> None:
        await self.action_revert_hunk()

    def on_diff_explorer_pane_comment_hunk_requested(
        self, _event: DiffExplorerPane.CommentHunkRequested
    ) -> None:
        self.action_comment_hunk()

    async def on_diff_explorer_pane_send_comments_requested(
        self, _event: DiffExplorerPane.SendCommentsRequested
    ) -> None:
        await self.action_send_diff_comments()

    async def on_diff_explorer_pane_ship_requested(
        self, _event: DiffExplorerPane.ShipRequested
    ) -> None:
        await self.action_open_ship_modal(default_push=True)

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

    def on_diff_explorer_pane_fullscreen_toggle_requested(
        self, _event: DiffExplorerPane.FullscreenToggleRequested
    ) -> None:
        self._diff_user_pinned = True
        self._diff_user_dismissed = False
        self._apply_diff_state(open=True, fullscreen=not self._diff_fullscreen)

    def on_diff_explorer_pane_exit_diff_requested(
        self, _event: DiffExplorerPane.ExitDiffRequested
    ) -> None:
        if self._diff_fullscreen:
            self._apply_diff_state(open=True, fullscreen=False)
        else:
            self.query_one("#command-input", CommandInput).focus()

    def _apply_diff_state(self, *, open: bool, fullscreen: bool) -> None:
        self._diff_open = open
        self._diff_fullscreen = open and fullscreen

        stream_pane = self.query_one("#stream-pane", Vertical)
        diff_pane = self.query_one("#diff-pane", DiffExplorerPane)

        if not self._diff_open:
            stream_pane.remove_class("hidden")
            diff_pane.add_class("hidden")
            diff_pane.remove_class("fullscreen")
        elif self._diff_fullscreen:
            stream_pane.add_class("hidden")
            diff_pane.remove_class("hidden")
            diff_pane.add_class("fullscreen")
            if self._repo_state.files:
                self.query_one("#file-list", ListView).focus()
            else:
                self.query_one("#diff-view", RichLog).focus()
        else:
            stream_pane.remove_class("hidden")
            diff_pane.remove_class("hidden")
            diff_pane.remove_class("fullscreen")

        self._update_banner()

    def action_toggle_diff(self) -> None:
        if self._diff_open:
            self._diff_user_pinned = False
            self._diff_user_dismissed = True
            self._apply_diff_state(open=False, fullscreen=False)
            self.query_one("#command-input", CommandInput).focus()
        else:
            self._diff_user_pinned = True
            self._diff_user_dismissed = False
            self._apply_diff_state(open=True, fullscreen=False)

    def action_open_sessions(self) -> None:
        if isinstance(self.screen, SessionsModal):
            return

        def _on_modal_result(result: tuple[str, str | None] | None) -> None:
            if self._unmounting:
                return
            if result is None:
                self._update_banner()
                if self.active_session is not None:
                    self.query_one("#command-input", CommandInput).focus()
                return
            action, sid = result
            if action == "switch" and sid is not None:
                self.run_worker(self._switch_and_focus(sid), exclusive=False)
            elif action == "new":
                self.action_new_session()
            elif action == "close" and sid is not None:
                self.run_worker(self._close_session_by_id(sid), exclusive=False)

        self.push_screen(
            SessionsModal(
                self.sessions,
                self._active_session_id,
                on_rename=lambda _sid, _title: self._update_banner(),
                on_toggle_done=lambda _sid, _done: self._update_banner(),
            ),
            _on_modal_result,
        )

    def action_open_resume(self) -> None:
        if isinstance(self.screen, ResumeConversationModal) or len(self.screen_stack) > 1:
            return
        sess = self.active_session
        agy_sess = next((s for s in self.sessions if s.adapter.name == "agy"), None)
        agy_cmd = _derive_agy_base_cmd(agy_sess.cmd) if agy_sess is not None else list(ADAPTERS["agy"].default_cmd)

        def _on_resume_choice(result: tuple[str, SavedConversation] | None) -> None:
            if self._unmounting:
                return
            if result is None:
                if self.active_session is not None:
                    self.query_one("#command-input", CommandInput).focus()
                return
            action, conv = result
            self.run_worker(self._resume_selected_conversation(action, conv), exclusive=False)

        self.push_screen(
            ResumeConversationModal(
                self.cwd,
                active_adapter=(sess.adapter.name if sess is not None else None),
                agy_base_cmd=agy_cmd,
            ),
            _on_resume_choice,
        )

    async def _resume_selected_conversation(
        self,
        action: str,
        conv: SavedConversation,
    ) -> None:
        sess = self.active_session
        if action == "resume" and sess is not None and sess.adapter.name == conv.adapter:
            await sess.resume_conversation(
                conv.id,
                preview=conv.preview,
                title_hint=conv.title,
            )
        else:
            existing = next((s for s in self.sessions if s.adapter.name == conv.adapter), None)
            adapter = ADAPTERS[conv.adapter]
            cmd = list(existing.cmd) if existing is not None else list(adapter.default_cmd)
            raw_title = conv.title.strip()
            short_title = (
                (raw_title[:25].rstrip() + "…") if len(raw_title) > 26 else raw_title
            ) or f"{adapter.name}-{conv.id[:8]}"
            await self.create_session(
                adapter=adapter,
                cmd=cmd,
                resume_id=conv.id,
                title=short_title,
                initial_preview=conv.preview,
            )
        if not self._unmounting:
            self.query_one("#command-input", CommandInput).focus()

    def action_open_tools(self) -> None:
        if isinstance(self.screen, ToolOutputsModal):
            return
        sess = self.active_session
        records = sess.tool_records if sess is not None else []

        def _on_close(_result: None) -> None:
            if not self._unmounting:
                self.query_one("#command-input", CommandInput).focus()

        self.push_screen(ToolOutputsModal(records), _on_close)

    def action_open_mode_picker(self) -> None:
        if isinstance(self.screen, PermissionModeModal):
            self.screen.action_next_mode()
            return
        if len(self.screen_stack) > 1:
            return
        sess = self.active_session
        if sess is None:
            return
        current = sess.permission_mode or sess.adapter.default_permission_mode

        def _on_choice(chosen: str | None) -> None:
            if chosen is not None:
                self.run_worker(sess.switch_permission_mode(chosen), exclusive=False)
            if not self._unmounting:
                self.query_one("#command-input", CommandInput).focus()

        self.push_screen(PermissionModeModal(sess.adapter, current), _on_choice)

    def action_cycle_permission_mode(self) -> None:
        self.action_open_mode_picker()

    def _touch_activity(self) -> None:
        self._last_activity_at = time.monotonic()

    def on_key(self, _event) -> None:
        self._touch_activity()

    def on_mouse_down(self, _event) -> None:
        self._touch_activity()

    def on_mouse_move(self, _event) -> None:
        self._touch_activity()

    def _check_screensaver_idle(self) -> None:
        if not self._screensaver_enabled or self._unmounting:
            return
        if len(self.screen_stack) > 1:
            return
        if any(s.state in ACTIVE_STATES for s in self.sessions):
            self._touch_activity()
            return
        if (time.monotonic() - self._last_activity_at) >= self._screensaver_timeout:
            self.action_launch_screensaver()

    def action_launch_screensaver(self) -> None:
        if (
            isinstance(self.screen, AsciiScreensaverModal)
            or len(self.screen_stack) > 1
            or self._unmounting
        ):
            return

        def _on_wake(result: dict[str, object] | None) -> None:
            self._touch_activity()
            if result:
                chosen_scene = result.get("scene")
                if (
                    isinstance(chosen_scene, str)
                    and chosen_scene in SCREENSAVER_SCENES
                    and chosen_scene != self._screensaver_scene
                ):
                    self._screensaver_scene = chosen_scene
                    save_settings({"screensaver_scene": chosen_scene})
                if result.get("disable"):
                    self._screensaver_enabled = False
                    save_settings({"screensaver_enabled": False})
                    self._write_wrapper_note(
                        "Écran de veille ASCII désactivé (:screensaver on pour réactiver)."
                    )
            if not self._unmounting and self.active_session is not None:
                self.query_one("#command-input", CommandInput).focus()

        self.push_screen(AsciiScreensaverModal(scene=self._screensaver_scene), _on_wake)

    def action_toggle_screensaver(self) -> None:
        self._screensaver_enabled = not self._screensaver_enabled
        save_settings({"screensaver_enabled": self._screensaver_enabled})
        self._touch_activity()
        if self._screensaver_enabled:
            self._write_wrapper_note(
                f"Écran de veille ASCII activé ({self._screensaver_timeout}s · scène {self._screensaver_scene})."
            )
        else:
            self._write_wrapper_note(
                "Écran de veille ASCII désactivé (:screensaver on pour réactiver)."
            )

    def _handle_screensaver_cmd(self, arg: str) -> None:
        low = arg.strip().lower()
        if not low:
            self.action_launch_screensaver()
            return
        if low in ("off", "disable", "0"):
            self._screensaver_enabled = False
            save_settings({"screensaver_enabled": False})
            self._touch_activity()
            self._write_wrapper_note(
                "Écran de veille ASCII désactivé (:screensaver on pour réactiver)."
            )
            return
        if low in ("on", "enable"):
            self._screensaver_enabled = True
            save_settings({"screensaver_enabled": True})
            self._touch_activity()
            self._write_wrapper_note(
                f"Écran de veille ASCII activé ({self._screensaver_timeout}s · scène {self._screensaver_scene})."
            )
            return
        if low == "toggle":
            self.action_toggle_screensaver()
            return
        if low == "status":
            etat = "activé" if self._screensaver_enabled else "désactivé"
            self._write_wrapper_note(
                f"Écran de veille {etat} · délai {self._screensaver_timeout}s · scène {SCENE_LABELS.get(self._screensaver_scene, self._screensaver_scene)}"
            )
            return
        if low in SCREENSAVER_SCENES:
            self._screensaver_scene = low
            save_settings({"screensaver_scene": low})
            self._touch_activity()
            self._write_wrapper_note(
                f"Scène écran de veille → {SCENE_LABELS.get(low, low)} ({low})."
            )
            return
        if low.isdigit():
            secs = max(10, int(low))
            self._screensaver_timeout = secs
            save_settings({"screensaver_timeout": secs})
            self._touch_activity()
            self._write_wrapper_note(f"Délai écran de veille réglé sur {secs}s.")
            return
        scenes_txt = "|".join(SCREENSAVER_SCENES)
        self._write_wrapper_note(
            f"Usage :screensaver [on|off|toggle|status|<secondes>|{scenes_txt}]",
            error=True,
        )

    def action_handle_escape(self) -> None:
        if self._diff_focused():
            return
        sess = self.active_session
        inp = self.query_one("#command-input", CommandInput)
        if sess is not None and sess.state in ACTIVE_STATES and not inp.value.strip():
            self.run_worker(sess.interrupt_turn(), exclusive=False)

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
        self._redraw_current_diff_view()
        target_y = self._current_hunk_lines[self._current_hunk_idx]
        self.query_one("#diff-view", RichLog).scroll_to(y=target_y, animate=False)

    def action_prev_hunk(self) -> None:
        if not self._current_hunk_lines:
            return
        self._current_hunk_idx = (self._current_hunk_idx - 1) % len(self._current_hunk_lines)
        self._redraw_current_diff_view()
        target_y = self._current_hunk_lines[self._current_hunk_idx]
        self.query_one("#diff-view", RichLog).scroll_to(y=target_y, animate=False)

    def action_new_session(self) -> None:
        if not isinstance(self.screen, AgentLauncherModal):
            self.push_screen(
                AgentLauncherModal(initial=(len(self.sessions) == 0)),
                self._on_launcher_result,
            )

    def action_toggle_session_done(self) -> None:
        sess = self.active_session
        if sess is None:
            self._write_wrapper_note("No active session.", error=True)
            return
        new_done = not sess.done
        sess.set_done(new_done)
        self._update_banner()
        label = "marquée comme terminée ✓" if new_done else "réouverte (en cours)"
        self._write_wrapper_note(f"Session «{sess.title}» {label}.")

    async def action_jump_attention(self) -> None:
        bg = [s for s in self.sessions if s.id != self._active_session_id]
        target = next((s for s in bg if s.state == AgentState.PERMISSION), None)
        if target is None:
            target = next((s for s in bg if s.unread), None)
        if target is None:
            self._write_wrapper_note("Aucune session en arrière-plan ne demande d'attention.")
            return
        await self._switch_and_focus(target.id)

    def action_toggle_notifications(self) -> None:
        self._notifications_enabled = not self._notifications_enabled
        save_settings({"notifications_enabled": self._notifications_enabled})
        etat = "activées" if self._notifications_enabled else "désactivées"
        self._write_wrapper_note(f"Notifications terminales (OSC) {etat}.")

    def _handle_notify_cmd(self, arg: str) -> None:
        low = arg.strip().lower()
        if not low or low == "status":
            etat = "activées" if self._notifications_enabled else "désactivées"
            self._write_wrapper_note(f"Notifications terminales (OSC 9/777) {etat}.")
            return
        if low in ("on", "enable", "1"):
            self._notifications_enabled = True
            save_settings({"notifications_enabled": True})
            self._write_wrapper_note("Notifications terminales (OSC) activées.")
            return
        if low in ("off", "disable", "0"):
            self._notifications_enabled = False
            save_settings({"notifications_enabled": False})
            self._write_wrapper_note("Notifications terminales (OSC) désactivées.")
            return
        if low == "toggle":
            self.action_toggle_notifications()
            return
        if low == "test":
            sent = send_terminal_notification(
                "agwrap · Test",
                "Notification terminale active",
                enabled=self._notifications_enabled,
            )
            self._write_wrapper_note(
                "Notification test envoyée." if sent else "Aucun TTY actif pour afficher la notif."
            )
            return
        self._write_wrapper_note("Usage :notify [on|off|toggle|status|test]", error=True)

    async def _handle_worktree_cmd(self, arg: str) -> None:
        parts = arg.strip().split()
        sub = parts[0].lower() if parts else "status"
        force = "--force" in parts or "-f" in parts
        sess = self.active_session

        if sub == "list":
            wts = await list_repo_worktrees(self.cwd)
            if not wts:
                self._write_wrapper_note("Aucun worktree Git détecté.")
                return
            self._write_wrapper_note(f"{len(wts)} worktree(s) Git :")
            for wt in wts:
                branch = wt.get("branch", "detached")
                path = wt.get("path", "")
                self._write_wrapper_note(f"  ⎇ {branch} -> {path}")
            return

        if sub == "status":
            if sess is not None and sess.worktree_branch and sess.worktree_path:
                self._write_wrapper_note(
                    f"Session dans le worktree {sess.worktree_branch} ({sess.worktree_path})"
                )
            else:
                self._write_wrapper_note(f"Session sur le dépôt principal ({self._active_cwd()}).")
            return

        if sub == "merge":
            if sess is None or not sess.worktree_branch or not sess.worktree_root or not sess.worktree_path:
                self._write_wrapper_note(
                    "La session active n'utilise pas de worktree isolé.", error=True
                )
                return
            wt_state = await get_repo_state(sess.worktree_path)
            if wt_state.files:
                self._write_wrapper_note(
                    "Le worktree a des modifications non commitées : commitez d'abord dans ce worktree avant :worktree merge.",
                    error=True,
                )
                return
            ok, msg = await merge_worktree_branch(sess.worktree_root, sess.worktree_branch)
            self._write_wrapper_note(msg, error=not ok)
            if ok:
                await self.refresh_git_state(force=True)
            return

        if sub == "remove":
            if sess is None or not sess.worktree_path or not sess.worktree_root:
                self._write_wrapper_note(
                    "La session active n'utilise pas de worktree isolé.", error=True
                )
                return
            root_dir = sess.worktree_root
            wt_dir = sess.worktree_path
            branch = sess.worktree_branch
            if not force:
                wt_state = await get_repo_state(wt_dir)
                if wt_state.files:
                    self._write_wrapper_note(
                        "Worktree non propre : commitez ou utilisez `:worktree remove --force`.",
                        error=True,
                    )
                    return
            ok, msg = await remove_session_worktree(root_dir, wt_dir, branch, force=force)
            self._write_wrapper_note(msg, error=not ok)
            if ok:
                sess.cwd = root_dir
                sess.worktree_path = None
                sess.worktree_branch = None
                sess.worktree_root = None
                self._last_diff_fp = ""
                await self.refresh_git_state(force=True)
            return

        self._write_wrapper_note("Usage :worktree [status|list|merge|remove [--force]]", error=True)

    async def _close_session_by_id(self, session_id: str) -> None:
        target = next((s for s in self.sessions if s.id == session_id), None)
        if target is None:
            return
        await target.stop()

        wt_note: str | None = None
        if target.worktree_path is not None and target.worktree_root is not None:
            wt_state = await get_repo_state(target.worktree_path)
            if not wt_state.files:
                ok_rm, rm_msg = await remove_session_worktree(
                    target.worktree_root,
                    target.worktree_path,
                    target.worktree_branch,
                    force=False,
                )
                if ok_rm:
                    wt_note = rm_msg
            else:
                wt_note = (
                    f"Worktree conservé (modifs non commitées) : "
                    f"{target.worktree_path} ({target.worktree_branch})"
                )

        self.sessions = [s for s in self.sessions if s.id != session_id]
        if self._active_session_id == session_id:
            self._active_session_id = None

        self._sync_banner_timer()
        if self._active_session_id is None:
            if self.sessions:
                await self._switch_and_focus(self.sessions[0].id)
            else:
                stream = self.query_one("#agent-stream", AtmosphericRichLog)
                stream.clear()
                stream.set_agent_state(AgentState.STOPPED, instant=True)
                self.query_one("#thinking-panel", ThinkingPanel).sync_from_session(None)
                self._sync_live_preview(None)
                self._sync_turn_status(None)
                self._last_diff_fp = ""
                await self.refresh_git_state(force=True)
                self._update_banner()
                self.action_new_session()
        else:
            self._update_banner()
            self.query_one("#command-input", CommandInput).focus()

        if wt_note:
            self._write_wrapper_note(wt_note)

    async def action_close_session(self) -> None:
        if self._active_session_id is not None:
            await self._close_session_by_id(self._active_session_id)

    async def action_switch_slot(self, index: int) -> None:
        if 0 <= index < len(self.sessions):
            await self._switch_and_focus(self.sessions[index].id)

    async def action_refresh_diffs(self) -> None:
        await self.refresh_git_state(force=True)

    async def action_stage_toggle(self) -> None:
        await self._stage_current(force_stage=None)

    def _active_hunk(self) -> tuple[FileChange, int, DiffHunk] | None:
        change = self._current_file_change()
        if change is None or not self._current_hunks:
            return None
        idx = self._current_hunk_idx if 0 <= self._current_hunk_idx < len(self._current_hunks) else 0
        return change, idx, self._current_hunks[idx]

    async def action_stage_hunk(self) -> None:
        cur = self._active_hunk()
        if cur is None:
            self._write_wrapper_note("Aucun hunk actif à stage/unstage.", error=True)
            return
        change, _idx, hunk = cur
        ok, msg = await stage_hunk(self._active_cwd(), change, hunk)
        self._write_wrapper_note(msg, error=not ok)
        await self.refresh_git_state(force=True)

    async def action_revert_hunk(self) -> None:
        cur = self._active_hunk()
        if cur is None:
            self._write_wrapper_note("Aucun hunk actif à annuler.", error=True)
            return
        change, _idx, hunk = cur
        if change.untracked:
            self._write_wrapper_note(
                "Fichier non suivi : utilisez 'x' pour supprimer le fichier complet.",
                error=True,
            )
            return

        def _on_confirm(confirmed: bool | None) -> None:
            if confirmed:
                self.run_worker(self._perform_revert_hunk(change, hunk), exclusive=False)

        self.push_screen(
            ConfirmRevertModal(change.path, untracked=False, hunk_header=hunk.header),
            _on_confirm,
        )

    async def _perform_revert_hunk(self, change: FileChange, hunk: DiffHunk) -> None:
        ok, msg = await revert_hunk(self._active_cwd(), change, hunk)
        self._write_wrapper_note(msg, error=not ok)
        await self.refresh_git_state(force=True)

    def action_comment_hunk(self) -> None:
        cur = self._active_hunk()
        if cur is None:
            self._write_wrapper_note("Aucun hunk sélectionné à commenter.", error=True)
            return
        change, hunk_idx, hunk = cur
        active_cwd_str = str(self._active_cwd())

        def _on_comment(result: tuple[str, str] | None) -> None:
            if self._unmounting or not result:
                return
            mode, comment_text = result
            snippet = "\n".join(hunk.lines[:6])
            self._diff_comments.append(
                {
                    "path": change.path,
                    "hunk_idx": hunk_idx,
                    "hunk_header": hunk.header,
                    "snippet": snippet,
                    "comment": comment_text,
                    "cwd": active_cwd_str,
                }
            )
            self._redraw_current_diff_view()
            if mode == "send":
                self.run_worker(self._send_diff_review_comments(), exclusive=False)
            else:
                self._write_wrapper_note(
                    f"Commentaire ajouté sur {change.path} ({hunk.header}) · C pour envoyer."
                )

        self.push_screen(
            DiffCommentModal(change.path, hunk.header, hunk.lines[:6]),
            _on_comment,
        )

    async def action_send_diff_comments(self) -> None:
        await self._send_diff_review_comments()

    async def _send_diff_review_comments(self) -> None:
        active_cwd_str = str(self._active_cwd())
        pending = [c for c in self._diff_comments if c["cwd"] == active_cwd_str]
        if not pending:
            self._write_wrapper_note(
                "Aucun commentaire de review en attente (appuyez sur 'c' sur un hunk).",
                error=True,
            )
            return
        sess = self.active_session
        if sess is None:
            self._write_wrapper_note("Aucune session active pour envoyer la review.", error=True)
            return

        lines = ["Merci de corriger ces points issus de ma review du diff :"]
        for i, item in enumerate(pending, start=1):
            lines.append(f"\n### {i}. {item['path']} ({item['hunk_header']})")
            snippet = str(item.get("snippet") or "").strip()
            if snippet:
                lines.append("```diff\n" + snippet + "\n```")
            lines.append(f"Commentaire : {item['comment']}")
        prompt = "\n".join(lines)

        self._diff_comments = [c for c in self._diff_comments if c["cwd"] != active_cwd_str]
        self._redraw_current_diff_view()
        await sess.send_user_input(prompt)
        if not self._unmounting:
            self.query_one("#command-input", CommandInput).focus()

    async def action_open_ship_modal(self, *, default_push: bool = True) -> None:
        if isinstance(self.screen, ShipDiffModal) or self._unmounting:
            return
        active_cwd = self._active_cwd()
        state = await get_repo_state(active_cwd)
        info = await get_publish_info(active_cwd)
        self._repo_state = state

        if not info.is_git_repo:
            self._write_wrapper_note("Pas dans un dépôt Git.", error=True)
            return
        if not state.files and info.upstream is not None and info.ahead == 0:
            self._write_wrapper_note(f"✓ Arbre propre et déjà à jour avec {info.upstream}.")
            return
        if not state.files and info.unborn:
            self._write_wrapper_note("Aucun fichier modifié ni commit à pusher.")
            return

        is_wt = bool(self.active_session and self.active_session.worktree_path)

        def _on_ship(result: dict[str, object] | None) -> None:
            if result and not self._unmounting:
                self.run_worker(
                    self._handle_ship_result(result, state, info),
                    exclusive=False,
                )

        self.push_screen(
            ShipDiffModal(
                state,
                info,
                has_active_session=(self.active_session is not None),
                default_push=default_push,
                is_worktree=is_wt,
            ),
            _on_ship,
        )

    async def _handle_ship_result(
        self,
        result: dict[str, object],
        state: RepoState,
        info: GitPublishInfo,
    ) -> None:
        mode = str(result.get("mode") or "")
        message = str(result.get("message") or "")
        stage_all = bool(result.get("stage_all"))
        push = bool(result.get("push"))
        mark_done = bool(result.get("mark_done"))

        if mode == "direct":
            await self._execute_direct_ship(
                message=message,
                stage_all=stage_all,
                push=push,
                mark_done=mark_done,
            )
        elif mode == "agent":
            await self._execute_agent_ship(
                state=state,
                info=info,
                stage_all=stage_all,
                push=push,
                mark_done=mark_done,
                extra_instruction=message,
            )

    async def _execute_direct_ship(
        self,
        *,
        message: str,
        stage_all: bool,
        push: bool,
        mark_done: bool,
    ) -> None:
        active_cwd = self._active_cwd()
        if message.strip() and push:
            self._write_wrapper_note("Commit & push en cours…")
        elif message.strip():
            self._write_wrapper_note("Commit en cours…")
        elif push:
            self._write_wrapper_note("Push en cours…")

        ok, msg = await commit_and_push(
            active_cwd,
            message,
            stage_all=stage_all,
            push=push,
        )
        self._write_wrapper_note(msg, error=not ok)
        if ok and mark_done and self.active_session is not None:
            self.active_session.set_done(True)
            self._update_banner()
        await self.refresh_git_state(force=True, from_agent=False)
        if ok and not self._unmounting and not self._diff_open:
            self.query_one("#command-input", CommandInput).focus()

    def _build_agent_ship_prompt(
        self,
        *,
        state: RepoState,
        info: GitPublishInfo,
        stage_all: bool,
        push: bool,
        extra_instruction: str,
    ) -> str:
        target = info.upstream or (f"{info.remote}/{info.branch}" if info.remote else info.branch)
        if not state.files:
            lines = [
                "Je valide le travail actuel : l'arbre de travail est propre.",
                f"Merci de pusher les commits locaux sur la branche `{info.branch}` vers `{target}`.",
            ]
            if not info.upstream and info.remote:
                lines.append(f"Utilise `git push -u {info.remote} {info.branch}` car l'upstream n'est pas encore configuré.")
        else:
            scope_note = (
                "Stage les fichiers pertinents modifiés/ajoutés puis crée un commit clair (Conventional Commits)."
                if stage_all
                else "Commite uniquement les changements déjà stagés (`git diff --cached`) avec un message clair (Conventional Commits)."
            )
            push_note = (
                (
                    f"Ensuite, pousse la branche `{info.branch}` vers `{target}`"
                    + (
                        f" (`git push -u {info.remote} {info.branch}`)."
                        if (not info.upstream and info.remote)
                        else "."
                    )
                )
                if push
                else "Ne pousse pas encore sur le remote (commit local uniquement)."
            )
            lines = [
                "Je valide tes modifications dans le diff.",
                f"Branche : `{info.branch}` · Cible : `{target}`",
                scope_note,
                push_note,
                "",
                "Fichiers concernés :",
            ]
            for fc in state.files[:15]:
                lines.append(f"- {fc.status} {fc.path} (+{fc.additions} -{fc.deletions})")
            if len(state.files) > 15:
                lines.append(f"- … (+{len(state.files) - 15} autres)")
        if extra_instruction.strip():
            lines.append(f"\nConsigne supplémentaire : {extra_instruction.strip()}")
        return "\n".join(lines)

    async def _execute_agent_ship(
        self,
        *,
        state: RepoState,
        info: GitPublishInfo,
        stage_all: bool,
        push: bool,
        mark_done: bool,
        extra_instruction: str,
    ) -> None:
        sess = self.active_session
        if sess is None:
            self._write_wrapper_note("Aucune session active pour valider via agent.", error=True)
            return
        prompt = self._build_agent_ship_prompt(
            state=state,
            info=info,
            stage_all=stage_all,
            push=push,
            extra_instruction=extra_instruction,
        )
        if self._diff_fullscreen:
            self._apply_diff_state(open=True, fullscreen=False)
        if mark_done:
            self._pending_mark_done_sessions.add(sess.id)
        await sess.send_user_input(prompt)
        if not self._unmounting:
            self.query_one("#command-input", CommandInput).focus()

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
        ok, msg = await revert_file(self._active_cwd(), change)
        self._write_wrapper_note(msg, error=not ok)
        await self.refresh_git_state(force=True)

    def action_interrupt_agent(self) -> None:
        sess = self.active_session
        if sess is None or not sess.transport.is_running:
            self._write_wrapper_note("Active agent process is not running.", error=True)
            return
        self.run_worker(sess.interrupt_turn(), exclusive=False)

    async def action_stop_agent(self) -> None:
        sess = self.active_session
        if sess is None or not sess.transport.is_running:
            self._write_wrapper_note("Active agent process is already stopped.")
            return
        await sess.transport.stop()
        sess.state = AgentState.STOPPED
        sess.state_detail = ""
        sess.turn_started_at = None
        sess._last_chat_phase = None
        self.query_one("#agent-stream", AtmosphericRichLog).set_agent_state(AgentState.STOPPED)
        self._sync_turn_status(sess)
        self._update_banner()
        sess.append_note("Agent stopped.")

    async def action_start_agent(self) -> None:
        sess = self.active_session
        if sess is None:
            self.action_new_session()
            return
        if sess.transport.is_running:
            self._write_wrapper_note("Active agent process is already running.")
            return
        cols = max(40, int(self.size.width * 0.56)) if self.size.width else 80
        rows = max(12, self.size.height - 9) if self.size.height else 28
        await sess.start(rows=rows, cols=cols)

    async def action_restart_agent(self) -> None:
        sess = self.active_session
        if sess is None:
            self.action_new_session()
            return
        sess.append_note("Restarting active agent...")
        cols = max(40, int(self.size.width * 0.56)) if self.size.width else 80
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
        file_list = self.query_one("#file-list", ListView)
        diff_view = self.query_one("#diff-view", RichLog)

        order = []
        if not self._diff_fullscreen:
            order.append(inp)
        if self._diff_open:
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
        if self._banner_timer is not None:
            self._banner_timer.stop()
            self._banner_timer = None
        if self.sessions:
            await asyncio.gather(*(s.stop() for s in self.sessions), return_exceptions=True)
        self.exit()
