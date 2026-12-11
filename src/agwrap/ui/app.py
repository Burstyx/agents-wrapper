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
from textual.widgets import Footer, Input, ListView, RichLog, Static, TextArea

from agwrap.adapters import ADAPTERS, WRAPPER_COMMANDS, AgentAdapter, AgentCommand
from agwrap.async_ops import run_bg, submit_io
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
from agwrap.checklist import (
    ChecklistItem,
    apply_agent_checklist_update,
    checklist_file_for_cwd,
    format_checklist_for_agent,
    load_checklist,
    save_checklist,
)
from agwrap.notify import send_terminal_notification
from agwrap.session import ACTIVE_STATES, AgentSession, AgentState
from agwrap.transports import _derive_agy_base_cmd
from agwrap.ui.ascii_fx import AtmosphericRichLog
from agwrap.ui.markdown_fx import get_registered_code_block
from agwrap.ui.screensaver_fx import SCENE_LABELS, SCREENSAVER_SCENES
from agwrap.ui.widgets import (
    AgentLauncherModal,
    AsciiScreensaverModal,
    AskUserQuestionModal,
    ChecklistPane,
    CommandInput,
    ConfirmRevertModal,
    DiffCommentModal,
    DiffExplorerPane,
    FileChangeItem,
    FileViewerModal,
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
from agwrap.usage_tracker import UsageTracker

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
            ("Session: Copy Last Response", "Copy the last assistant response to clipboard (Ctrl+Y / :copy)", app.action_copy_last),
            ("Session: Copy Last Code Block", "Copy the last fenced code block from the last response (:copy code)", lambda: app._copy_last(code_only=True)),
            ("View: Previous Bot Turn", "Jump to previous response turn in stream (Ctrl+Up)", app.action_prev_turn),
            ("View: Next Bot Turn", "Jump to next response turn in stream (Ctrl+Down)", app.action_next_turn),
            ("Shell: Run Local Command", "Execute a shell command in workspace (!<cmd>)", lambda: app.prefill_input("!")),
            ("View: Toggle Diff Drawer", "Expand or collapse right Diff drawer (Ctrl+D)", app.action_toggle_diff),
            ("View: Toggle Checklist Drawer", "Expand or collapse right Checklist drawer (Ctrl+K)", app.action_toggle_checklist),
            ("Mode: Toggle Token Saver (Eco)", "Enable/disable concise Token Saver mode (:eco)", app.action_toggle_eco),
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
        Binding("ctrl+r", "open_resume", "Resume", show=False, priority=True),
        Binding("shift+tab", "open_mode_picker", "Mode", priority=True),
        Binding("ctrl+o", "open_tools", "Tools", show=False, priority=True),
        Binding("ctrl+d", "toggle_diff", "Diff", priority=True),
        Binding("ctrl+k", "toggle_checklist", "Tasks", priority=True),
        Binding("ctrl+y", "copy_last", "Copy"),
        Binding("ctrl+c", "copy_selection", "Copy Sel", show=False, priority=True),
        Binding("ctrl+t", "toggle_thinking", "Thought", show=False, priority=True),
        Binding("ctrl+x", "interrupt_agent", "Stop", show=False, priority=True),
        Binding("ctrl+up", "prev_turn", "Prev Turn", show=False),
        Binding("ctrl+down", "next_turn", "Next Turn", show=False),
        Binding("f5", "refresh_diffs", "Refresh", show=False, priority=True),
        Binding("ctrl+l", "clear_stream", "Clear", show=False, priority=True),
        Binding("f2", "cycle_focus", "Focus", show=False, priority=True),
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
        self._token_saver: bool = bool(cfg.get("token_saver", False))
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
        self._usage_tracker = UsageTracker()
        self._session_drafts: dict[str, str] = {}
        self._preview_last_at: float = 0.0
        self._preview_timer: Timer | None = None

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
        self._checklist_open: bool = False
        self._checklist_fullscreen: bool = False
        self._checklist_items: list[ChecklistItem] = []
        self._checklist_mtime: float = 0.0
        self._last_diff_fp: str = ""
        self._banner_tick: int = 0
        self._banner_timer: Timer | None = None
        self._poll_timer: Timer | None = None
        self._refresh_in_flight: bool = False
        self._refresh_pending: bool = False
        self._diff_render_seq: int = 0
        self._diff_dirty: bool = False
        self._last_file_list_sig: tuple = ()
        self._last_selected_change_sig: tuple | None = None
        self._workspace_files_ts: float = 0.0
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
            with Vertical(id="side-dock"):
                with DiffExplorerPane(id="diff-pane"):
                    yield Input(
                        id="diff-file-filter",
                        placeholder="Filter files (Esc clear)...",
                        compact=True,
                    )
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
                with ChecklistPane(id="checklist-pane"):
                    yield Static("◈ Checklist", id="checklist-header", markup=False)
                    yield Input(
                        id="checklist-input",
                        placeholder="New task (Enter save, Esc cancel)...",
                        compact=True,
                    )
                    yield Static(
                        "No tasks yet.\nPress 'a' to add a task or ask the agent.",
                        id="checklist-empty",
                        markup=False,
                    )
                    yield ListView(id="checklist-list")
                    yield Static(
                        "a add · space toggle · e edit · m state · d del · J/K move · s send · f full · Esc",
                        id="checklist-hints",
                        markup=False,
                    )
        with Vertical(id="command-dock"):
            yield Static("", id="suggestions")
            with Horizontal(id="prompt-row"):
                yield Static("❯", id="prompt-prefix")
                yield CommandInput(
                    id="command-input",
                    placeholder="Prompt (Shift+Enter newline), !shell, @file, /cmd, :cmd (:help)...",
                )
        yield Footer()

    async def _init_workspace_files(self) -> None:
        self._workspace_files = await list_workspace_files(self._active_cwd())
        self._workspace_files_ts = time.monotonic()

    async def on_mount(self) -> None:
        self._apply_diff_state(open=False, fullscreen=False)
        self._apply_checklist_state(open=False, fullscreen=False)
        self.run_worker(self._reload_checklist_from_disk(force=True), exclusive=False)
        self.run_worker(self.refresh_git_state(force=True), exclusive=False)
        self.run_worker(self._init_workspace_files(), exclusive=False)
        self.run_worker(self._refresh_usage_async(), exclusive=False)
        self._poll_timer = self.set_interval(3.0, self._periodic_git_poll)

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
            eco_mode=self._token_saver,
        )
        self.sessions.append(session)
        await self.switch_session(sid)

        if worktree_branch:
            session.append_note(f"Isolated worktree: {worktree_branch} ({session_cwd})")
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

        inp = self.query_one("#command-input", CommandInput)
        if prev_sess is not None and prev_sess.id != session_id:
            self._session_drafts[prev_sess.id] = inp.value

        self._active_session_id = session_id
        target.unread = False

        if prev_sess is None or prev_sess.id != session_id:
            restored = self._session_drafts.get(session_id, "")
            if inp.value != restored:
                inp.value = restored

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
            self._banner_timer = self.set_interval(0.35, self._on_banner_tick)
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
        if session is None or not session.delta_buf:
            if self._preview_timer is not None:
                self._preview_timer.stop()
                self._preview_timer = None
            preview.update("")
            preview.remove_class("visible")
            return

        now = time.monotonic()
        elapsed = now - self._preview_last_at
        if elapsed >= 0.06:
            self._preview_last_at = now
            if self._preview_timer is not None:
                self._preview_timer.stop()
                self._preview_timer = None
            tail = "\n".join(session.delta_buf.splitlines()[-6:])
            preview.update(tail)
            preview.add_class("visible")
        elif self._preview_timer is None:
            delay = max(0.01, 0.06 - elapsed)
            self._preview_timer = self.set_timer(
                delay, lambda s=session: self._flush_debounced_preview(s)
            )

    def _flush_debounced_preview(self, session: AgentSession) -> None:
        self._preview_timer = None
        if self._unmounting or session.id != self._active_session_id:
            return
        self._preview_last_at = time.monotonic()
        previews = self.query("#live-stream-preview")
        if not previews:
            return
        preview = previews.first(Static)
        if session.delta_buf:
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

        if kind == "checklist":
            if session.pending_checklist_updates:
                events_to_apply = list(session.pending_checklist_updates)
                session.pending_checklist_updates.clear()
                self.run_worker(
                    self._apply_agent_checklist_events(session.cwd, events_to_apply),
                    exclusive=False,
                )
            return

        if kind == "checklist_sync":
            if session.id == self._active_session_id:
                self.run_worker(self._reload_checklist_from_disk(), exclusive=False)
            return

        if kind == "turn_done" and session.id in self._pending_mark_done_sessions:
            self._pending_mark_done_sessions.discard(session.id)
            session.set_done(True)
            self._update_banner()
            if session.id == self._active_session_id:
                self.call_later(self.refresh_git_state, True, True)

        if kind == "turn_done":
            submit_io(
                self._usage_tracker.record_turn,
                session.adapter.name,
                tokens=session.last_turn_tokens,
                cost_usd=session.last_turn_cost_usd,
                model=session.model,
                session_id=session.transport.session_id,
            )
            self._update_banner()
        elif kind == "usage_report":
            self._usage_tracker.update_quota_snapshot(
                session.adapter.name,
                data=session.last_usage_data,
                raw_text=session.last_usage_raw,
            )
            self._update_banner()
        elif kind == "usage_request":
            self.run_worker(self._append_live_usage_card(session), exclusive=False)

        if session.id != self._active_session_id:
            if kind == "turn_done":
                send_terminal_notification(
                    "agwrap · Turn complete",
                    f"{session.title} finished",
                    enabled=self._notifications_enabled,
                )
                self.notify(
                    "Turn complete · Alt+0 to switch",
                    title=session.title,
                    severity="information",
                    timeout=3.5,
                )
            elif kind == "permission":
                send_terminal_notification(
                    "agwrap · Approval required",
                    f"{session.title} ({session.state_detail})",
                    enabled=self._notifications_enabled,
                )
                self.notify(
                    f"Approval required ({session.state_detail}) · Alt+0",
                    title=session.title,
                    severity="warning",
                    timeout=5.0,
                )
            elif kind == "question":
                send_terminal_notification(
                    "agwrap · Agent question",
                    f"{session.title} is waiting for your answer",
                    enabled=self._notifications_enabled,
                )
                self.notify(
                    "Waiting for your answer · Alt+0",
                    title=session.title,
                    severity="warning",
                    timeout=5.0,
                )
            elif kind == "exit":
                send_terminal_notification(
                    "agwrap · Session ended",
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
                    "agwrap · Turn complete",
                    f"{session.title} finished ({session.last_turn_duration_s:.1f}s)",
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
                "agwrap · Approval required",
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
                "agwrap · Agent question",
                f"{session.title} is waiting for your answer",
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
                    "agwrap · Session ended",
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
            usage_summary = self._usage_tracker.render_banner_usage(
                self._initial_adapter.name if self._initial_adapter else "claude"
            )
            banner.update_status(
                session_title="",
                adapter_display="no agent",
                agent_state=AgentState.STOPPED,
                pid=None,
                repo=self._repo_state,
                transport_label="none",
                usage_summary=usage_summary,
                layout_label=layout_label,
                sessions=self.sessions,
                active_session_id=self._active_session_id,
                anim_tick=self._banner_tick,
                eco_mode=self._token_saver,
            )
            return

        usage_summary = self._usage_tracker.render_banner_usage(
            sess.adapter.name,
            model=sess.model,
        )
        banner.update_status(
            session_title=sess.title,
            adapter_display=sess.adapter.name,
            agent_state=sess.state,
            pid=sess.transport.pid if sess.transport.is_running else None,
            repo=self._repo_state,
            transport_label=sess.transport.transport_name,
            model=sess.model,
            permission_mode=sess.permission_mode,
            context_pct=sess.context_pct,
            queue_len=len(sess.prompt_queue),
            stats_label=sess.stats_label,
            usage_summary=usage_summary,
            layout_label=layout_label,
            sessions=self.sessions,
            active_session_id=self._active_session_id,
            anim_tick=self._banner_tick,
            done=sess.done,
            worktree_branch=sess.worktree_branch,
            context_tokens=sess.context_tokens,
            context_window=sess.context_window,
            eco_mode=self._token_saver,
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

    async def _refresh_usage_async(self) -> None:
        if self._unmounting:
            return
        sess = self.active_session
        adapter_name = sess.adapter.name if sess else (
            self._initial_adapter.name if self._initial_adapter else "claude"
        )
        agy_cmd = _derive_agy_base_cmd(sess.cmd) if sess and adapter_name == "agy" else None
        agy_cwd = sess.cwd if sess else None
        await self._usage_tracker.refresh_async(
            adapter_name,
            agy_cmd=agy_cmd,
            agy_cwd=agy_cwd,
        )
        if not self._unmounting:
            self._update_banner()

    async def _periodic_git_poll(self) -> None:
        await self.refresh_git_state(force=False, from_agent=False)
        self._check_screensaver_idle()
        self.run_worker(self._refresh_usage_async(), exclusive=False)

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
                if self._diff_open or not has_files:
                    self._diff_dirty = False
                    await self._render_file_list()
                else:
                    self._diff_dirty = True
                now_mono = time.monotonic()
                if force or (now_mono - self._workspace_files_ts >= 15.0):
                    self._workspace_files = await list_workspace_files(active_cwd)
                    self._workspace_files_ts = time.monotonic()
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
        all_files = self._repo_state.files
        filter_query = self._diff_filter_query()
        files = (
            [f for f in all_files if filter_query in f.path.lower()]
            if filter_query
            else all_files
        )

        target_path = self._selected_path
        if target_path is None or not any(f.path == target_path for f in files):
            target_path = files[0].path if files else None
        self._selected_path = target_path

        max_items = 250
        visible_files = files[:max_items]
        list_sig = (
            filter_query,
            len(files),
            tuple(
                (f.path, f.status, f.staged, f.unstaged, f.untracked, f.additions, f.deletions)
                for f in visible_files
            ),
        )

        if not files:
            if self._last_file_list_sig != list_sig:
                self._last_file_list_sig = list_sig
                with file_list.prevent(ListView.Highlighted):
                    clear_await = file_list.clear()
                await clear_await
            if self._unmounting or not self.is_running:
                return
            self._last_selected_change_sig = None
            await self._render_selected_diff(None)
            return

        selected_idx = 0
        for idx, change in enumerate(visible_files):
            if change.path == target_path:
                selected_idx = idx
                break

        if list_sig != self._last_file_list_sig:
            self._last_file_list_sig = list_sig
            with file_list.prevent(ListView.Highlighted):
                clear_await = file_list.clear()
            await clear_await
            if self._unmounting or not self.is_running:
                return

            items: list[FileChangeItem] = [FileChangeItem(c) for c in visible_files]
            await file_list.extend(items)
            if self._unmounting or not self.is_running:
                return

        with file_list.prevent(ListView.Highlighted):
            file_list.index = selected_idx

        selected_change = next((f for f in files if f.path == target_path), visible_files[selected_idx])
        selected_sig = (
            selected_change.path,
            selected_change.status,
            selected_change.staged,
            selected_change.unstaged,
            selected_change.untracked,
            selected_change.additions,
            selected_change.deletions,
            self._repo_state.fingerprint,
        )
        if selected_sig != self._last_selected_change_sig:
            self._last_selected_change_sig = selected_sig
            await self._render_selected_diff(selected_change)

    def _diff_filter_query(self) -> str:
        filters = self.query("#diff-file-filter")
        if not filters:
            return ""
        return filters.first(Input).value.strip().lower()

    async def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "diff-file-filter":
            await self._render_file_list()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "diff-file-filter":
            file_lists = self.query("#file-list")
            if file_lists:
                file_lists.first(ListView).focus()

    def _format_diff_meta_line(self, change: FileChange, hunk_count: int) -> str:
        active_cwd = str(self._active_cwd())
        hunk_label = "hunk" if hunk_count == 1 else "hunks"
        lang = detect_diff_language(change.path)
        lang_part = f"  ·  {lang}" if lang else ""
        all_files = self._repo_state.files
        total_files = len(all_files)
        filter_query = self._diff_filter_query()
        if filter_query:
            matched = sum(1 for f in all_files if filter_query in f.path.lower())
            cap_note = f"  ·  filter {matched}/{total_files}"
        elif total_files > 250:
            cap_note = f"  ·  showing 250/{total_files} files"
        else:
            cap_note = ""
        line = f"{change.path}{lang_part}  ·  {hunk_count} {hunk_label}  ·  +{change.additions} -{change.deletions}{cap_note}"
        total_queued = sum(1 for c in self._diff_comments if c["cwd"] == active_cwd)
        if total_queued > 0:
            line += f"  ·  ◈ {total_queued} review (C)"
        return line

    def _commented_hunk_indices(
        self, path: str, cwd_str: str, hunks: list[DiffHunk]
    ) -> set[int]:
        headers = {h.header: idx for idx, h in enumerate(hunks)}
        out: set[int] = set()
        for c in self._diff_comments:
            if c["path"] != path or c["cwd"] != cwd_str:
                continue
            hdr = c.get("hunk_header")
            if isinstance(hdr, str) and hdr in headers:
                out.add(headers[hdr])
            elif isinstance(c.get("hunk_idx"), int):
                out.add(int(c["hunk_idx"]))
        return out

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
        commented = self._commented_hunk_indices(change.path, active_cwd_str, self._current_hunks)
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
        commented = self._commented_hunk_indices(change.path, active_cwd_str, hunk_lines_raw)
        rendered, hunk_lines = await asyncio.to_thread(
            render_diff_with_hunks,
            diff_text,
            active_hunk_idx=active_hunk,
            commented_hunks=commented,
            file_path=change.path,
        )
        if render_seq != self._diff_render_seq or self._unmounting or not self.is_running:
            return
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
            elif stripped.startswith("!"):
                self._matching_commands = []
                self._matching_files = []
                preview = Text()
                preview.append("$ ", style="bold #fbbf24")
                preview.append(self._active_cwd().name or str(self._active_cwd()), style="bold #e4e4e7")
                preview.append("  ·  Local shell command (not sent to agent)", style="#a1a1aa")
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
        if self._active_session_id:
            self._session_drafts.pop(self._active_session_id, None)
        self._update_suggestions("")

        if not raw:
            return

        inp.record_history(raw)
        if raw.startswith("!"):
            shell_cmd = raw[1:].strip()
            if not shell_cmd:
                self._write_wrapper_note("Usage: !<shell command>", error=True)
            else:
                self.run_worker(self._run_shell_command(shell_cmd), exclusive=False)
        elif raw.lower() == "/mode":
            self.action_open_mode_picker()
        elif raw.lower() == "/resume":
            self.action_open_resume()
        elif raw.startswith(":") and "\n" not in raw:
            await self._dispatch_wrapper_command(raw)
        else:
            self.send_to_agent(raw)

    def _append_stream_renderable(self, renderable: object) -> None:
        sess = self.active_session
        if sess is not None:
            sess._append_row(renderable)
            return
        if self._unmounting:
            return
        streams = self.query("#agent-stream")
        if streams:
            streams.first(RichLog).write(renderable)

    async def _run_shell_command(self, command: str) -> None:
        from agwrap.transports import _strip_all_ansi

        cwd = self._active_cwd()
        hdr = Text()
        hdr.append("❯ $ ", style="bold #fbbf24")
        hdr.append(command, style="bold #f4f4f5")
        hdr.append(f"  ({cwd.name or cwd})", style="dim #71717a")
        self._append_stream_renderable(hdr)

        started = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_b, stderr_b = await proc.communicate()
            elapsed = max(0.0, time.monotonic() - started)
            out_txt = _strip_all_ansi(stdout_b.decode("utf-8", errors="replace")).rstrip("\n")
            err_txt = _strip_all_ansi(stderr_b.decode("utf-8", errors="replace")).rstrip("\n")
            combined_lines: list[str] = []
            if out_txt:
                combined_lines.extend(out_txt.splitlines())
            if err_txt:
                combined_lines.extend(err_txt.splitlines())

            max_lines = 120
            truncated = len(combined_lines) > max_lines
            shown = combined_lines[:max_lines]
            for line in shown:
                row = Text()
                row.append("  │ ", style="#3f3f46")
                row.append(line, style="#d4d4d8" if proc.returncode == 0 else "#fca5a5")
                self._append_stream_renderable(row)
            if truncated:
                self._append_stream_renderable(
                    Text(f"  │ … ({len(combined_lines) - max_lines} more lines truncated)", style="dim #71717a")
                )

            ftr = Text()
            if proc.returncode == 0:
                ftr.append(f"  ✓ exit 0 · {elapsed:.2f}s", style="dim #4ade80")
            else:
                ftr.append(f"  ✖ exit {proc.returncode} · {elapsed:.2f}s", style="bold #f87171")
            self._append_stream_renderable(ftr)
            await self.refresh_git_state(force=True)
        except Exception as exc:
            self._write_wrapper_note(f"Shell command failed: {exc}", error=True)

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

    async def _append_live_usage_card(self, sess: AgentSession, title: str | None = None) -> None:
        if self._unmounting:
            return
        adapter_name = sess.adapter.name
        agy_cmd = _derive_agy_base_cmd(sess.cmd) if adapter_name == "agy" else None
        await self._usage_tracker.refresh_async(
            adapter_name,
            agy_cmd=agy_cmd,
            agy_cwd=sess.cwd,
            force=True,
        )
        if self._unmounting:
            return
        quotas_data = self._usage_tracker.export_quotas_data(adapter_name)
        card_title = title or (
            "Claude Code Usage"
            if adapter_name == "claude"
            else f"{sess.adapter.display_name} Usage"
        )
        sess.append_usage_card(title=card_title, data=quotas_data or None)
        self._update_banner()

    async def _show_usage_card(self) -> None:
        sess = self.active_session
        if sess is None:
            self._write_wrapper_note("No active session.", error=True)
            return
        if sess.adapter.name == "agy":
            await sess.send_user_input("/usage")
        else:
            await self._append_live_usage_card(sess, title="Claude Code Usage")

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
                self._write_wrapper_note(f"Session renamed to '{self.active_session.title}'.")
        elif cmd == ":done":
            self.action_toggle_session_done()
        elif cmd == ":copy":
            self._copy_last(code_only=(arg.lower() in ("code", "block")))
        elif cmd in (":view", ":open"):
            if not arg:
                self._write_wrapper_note("Usage: :view <path[:line]>", error=True)
            else:
                self._open_file_viewer_from_raw(arg)
        elif cmd in (":sh", ":shell", ":!"):
            if not arg:
                self._write_wrapper_note("Usage: :sh <shell command> (or !<cmd>)", error=True)
            else:
                self.run_worker(self._run_shell_command(arg), exclusive=False)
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
        elif cmd == ":status":
            if sess is not None:
                await sess.send_user_input("/status")
            else:
                self._write_wrapper_note("No active session.", error=True)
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
        elif cmd in (":checklist", ":tasks"):
            lower_arg = arg.strip().lower()
            if lower_arg in ("full", "fullscreen"):
                self._apply_checklist_state(open=True, fullscreen=True)
            elif lower_arg in ("open", "split"):
                self._apply_checklist_state(open=True, fullscreen=False)
            elif lower_arg in ("off", "hide", "close"):
                self._apply_checklist_state(open=False, fullscreen=False)
            elif lower_arg.startswith("add "):
                title = " ".join(arg.strip()[4:].split()).strip()
                if title:
                    await self._add_checklist_item(title)
                    if not self._checklist_open:
                        self._apply_checklist_state(open=True, fullscreen=False)
            elif lower_arg == "send":
                await self._send_checklist_to_agent()
            else:
                self.action_toggle_checklist()
        elif cmd in (":eco", ":saver"):
            self._handle_eco_cmd(arg)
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

    def _sync_side_dock(self) -> None:
        stream_pane = self.query_one("#stream-pane", Vertical)
        side_dock = self.query_one("#side-dock", Vertical)
        diff_pane = self.query_one("#diff-pane", DiffExplorerPane)
        checklist_pane = self.query_one("#checklist-pane", ChecklistPane)

        any_full = (self._diff_open and self._diff_fullscreen) or (
            self._checklist_open and self._checklist_fullscreen
        )
        if any_full:
            stream_pane.add_class("hidden")
            side_dock.remove_class("hidden")
            side_dock.add_class("fullscreen")
        elif self._diff_open or self._checklist_open:
            stream_pane.remove_class("hidden")
            side_dock.remove_class("hidden")
            side_dock.remove_class("fullscreen")
        else:
            stream_pane.remove_class("hidden")
            side_dock.add_class("hidden")
            side_dock.remove_class("fullscreen")

        if self._diff_open and not (self._checklist_open and self._checklist_fullscreen):
            diff_pane.remove_class("hidden")
            if self._diff_fullscreen:
                diff_pane.add_class("fullscreen")
            else:
                diff_pane.remove_class("fullscreen")
        else:
            diff_pane.add_class("hidden")
            diff_pane.remove_class("fullscreen")

        if self._checklist_open and not (self._diff_open and self._diff_fullscreen):
            checklist_pane.remove_class("hidden")
            if self._checklist_fullscreen:
                checklist_pane.add_class("fullscreen")
            else:
                checklist_pane.remove_class("fullscreen")
        else:
            checklist_pane.add_class("hidden")
            checklist_pane.remove_class("fullscreen")

    def _apply_diff_state(self, *, open: bool, fullscreen: bool) -> None:
        self._diff_open = open
        self._diff_fullscreen = open and fullscreen
        if self._diff_fullscreen:
            self._checklist_fullscreen = False

        self._sync_side_dock()
        if self._diff_open and self._diff_fullscreen:
            if self._repo_state.files:
                self.query_one("#file-list", ListView).focus()
            else:
                self.query_one("#diff-view", RichLog).focus()

        self._update_banner()
        if self._diff_open and self._diff_dirty and not self._unmounting and self.is_running:
            self._diff_dirty = False
            self.run_worker(self._render_file_list(), exclusive=False)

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

    def _checklist_focused(self) -> bool:
        focused = self.focused
        panes = self.query("#checklist-pane")
        if not panes:
            return False
        return focused is not None and panes.first() in focused.ancestors_with_self

    def _apply_checklist_state(self, *, open: bool, fullscreen: bool) -> None:
        self._checklist_open = open
        self._checklist_fullscreen = open and fullscreen
        if self._checklist_fullscreen:
            self._diff_fullscreen = False

        self._sync_side_dock()
        if self._checklist_open and self._checklist_fullscreen:
            self.query_one("#checklist-list", ListView).focus()

        self._update_banner()
        if self._checklist_open and not self._unmounting and self.is_running:
            self.run_worker(self._reload_checklist_from_disk(), exclusive=False)

    def action_toggle_checklist(self) -> None:
        if self._checklist_open:
            self._apply_checklist_state(open=False, fullscreen=False)
            self.query_one("#command-input", CommandInput).focus()
        else:
            self._apply_checklist_state(open=True, fullscreen=False)
            if not self._unmounting and self.is_running:
                self.query_one("#checklist-list", ListView).focus()

    async def _render_checklist(self, selected_index: int | None = None) -> None:
        if self._unmounting or not self.is_running:
            return
        panes = self.query("#checklist-pane")
        if not panes:
            return
        await panes.first(ChecklistPane).render_items(
            self._checklist_items, selected_index=selected_index
        )

    async def _save_and_render_checklist(self, selected_index: int | None = None) -> None:
        path = checklist_file_for_cwd(self._active_cwd())
        items_copy = list(self._checklist_items)

        def _persist() -> float:
            save_checklist(path, items_copy)
            try:
                return path.stat().st_mtime
            except OSError:
                return 0.0

        self._checklist_mtime = await run_bg(_persist)
        await self._render_checklist(selected_index=selected_index)

    async def _reload_checklist_from_disk(self, *, force: bool = False) -> None:
        path = checklist_file_for_cwd(self._active_cwd())

        def _load_if_changed() -> tuple[float, list[ChecklistItem]] | None:
            try:
                mtime = path.stat().st_mtime if path.is_file() else 0.0
            except OSError:
                mtime = 0.0
            if not force and mtime == self._checklist_mtime:
                return None
            return mtime, load_checklist(path)

        res = await run_bg(_load_if_changed)
        if res is None:
            return
        self._checklist_mtime, self._checklist_items = res
        await self._render_checklist()

    async def _apply_agent_checklist_events(self, session_cwd: Path, events_list: list[Any]) -> None:
        path = checklist_file_for_cwd(session_cwd)
        same_cwd = session_cwd.resolve() == self._active_cwd().resolve()
        seed_items = list(self._checklist_items) if same_cwd else None

        def _apply_and_save() -> tuple[list[ChecklistItem], float]:
            current = seed_items if seed_items is not None else load_checklist(path)
            for ev in events_list:
                current = apply_agent_checklist_update(
                    current,
                    mode=getattr(ev, "mode", "replace"),
                    raw_items=getattr(ev, "items", []) or [],
                )
            save_checklist(path, current)
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = 0.0
            return current, mtime

        current, mtime = await run_bg(_apply_and_save)
        if session_cwd.resolve() == self._active_cwd().resolve():
            self._checklist_items = current
            self._checklist_mtime = mtime
            await self._render_checklist()

    async def _add_checklist_item(self, title: str) -> None:
        import uuid

        self._checklist_items.append(
            ChecklistItem(
                id=uuid.uuid4().hex[:8],
                title=title,
                status="pending",
                owner="user",
            )
        )
        await self._save_and_render_checklist(selected_index=len(self._checklist_items) - 1)

    def _set_eco_mode(self, enabled: bool) -> None:
        self._token_saver = bool(enabled)
        submit_io(save_settings, {"token_saver": self._token_saver})
        for s in self.sessions:
            s.set_eco_mode(self._token_saver)
        self._update_banner()
        state_lbl = "ON (concise prompts, targeted reads, compact context)" if self._token_saver else "OFF"
        self._write_wrapper_note(f"Token Saver (Eco): {state_lbl}")

    def action_toggle_eco(self) -> None:
        self._set_eco_mode(not self._token_saver)

    def _handle_eco_cmd(self, arg: str) -> None:
        tok = (arg or "").strip().lower()
        if not tok or tok in ("toggle", "t"):
            self._set_eco_mode(not self._token_saver)
        elif tok in ("on", "true", "1", "enable"):
            self._set_eco_mode(True)
        elif tok in ("off", "false", "0", "disable"):
            self._set_eco_mode(False)
        elif tok in ("status", "show"):
            self._write_wrapper_note(
                f"Token Saver (Eco) is {'ON' if self._token_saver else 'OFF'}."
            )
        else:
            self._write_wrapper_note("Usage: :eco [on|off|toggle|status]", error=True)

    async def _send_checklist_to_agent(self) -> None:
        sess = self.active_session
        if sess is None:
            self._write_wrapper_note("No active session.", error=True)
            return
        path = checklist_file_for_cwd(self._active_cwd())
        items_copy = list(self._checklist_items)
        await run_bg(save_checklist, path, items_copy)
        prompt = format_checklist_for_agent(
            items_copy, path, eco_mode=self._token_saver
        )
        await sess.send_user_input(prompt)
        self.query_one("#command-input", CommandInput).focus()

    async def on_checklist_pane_toggle_item_requested(
        self, event: ChecklistPane.ToggleItemRequested
    ) -> None:
        if 0 <= event.index < len(self._checklist_items):
            item = self._checklist_items[event.index]
            item.status = "pending" if item.status == "done" else "done"
            await self._save_and_render_checklist(selected_index=event.index)

    async def on_checklist_pane_cycle_item_requested(
        self, event: ChecklistPane.CycleItemRequested
    ) -> None:
        order = ("pending", "in_progress", "done", "skipped")
        if 0 <= event.index < len(self._checklist_items):
            item = self._checklist_items[event.index]
            nxt = order[(order.index(item.status) + 1) % len(order)] if item.status in order else "pending"
            item.status = nxt  # type: ignore[assignment]
            await self._save_and_render_checklist(selected_index=event.index)

    async def on_checklist_pane_add_item_requested(
        self, event: ChecklistPane.AddItemRequested
    ) -> None:
        await self._add_checklist_item(event.title)

    async def on_checklist_pane_edit_item_requested(
        self, event: ChecklistPane.EditItemRequested
    ) -> None:
        if 0 <= event.index < len(self._checklist_items):
            self._checklist_items[event.index].title = event.title
            await self._save_and_render_checklist(selected_index=event.index)

    async def on_checklist_pane_delete_item_requested(
        self, event: ChecklistPane.DeleteItemRequested
    ) -> None:
        if 0 <= event.index < len(self._checklist_items):
            self._checklist_items.pop(event.index)
            nxt_idx = min(event.index, len(self._checklist_items) - 1) if self._checklist_items else 0
            await self._save_and_render_checklist(selected_index=nxt_idx)

    async def on_checklist_pane_move_item_requested(
        self, event: ChecklistPane.MoveItemRequested
    ) -> None:
        i = event.index
        j = i + event.delta
        if 0 <= i < len(self._checklist_items) and 0 <= j < len(self._checklist_items):
            self._checklist_items[i], self._checklist_items[j] = (
                self._checklist_items[j],
                self._checklist_items[i],
            )
            await self._save_and_render_checklist(selected_index=j)

    async def on_checklist_pane_clear_done_requested(
        self, _event: ChecklistPane.ClearDoneRequested
    ) -> None:
        self._checklist_items = [
            it for it in self._checklist_items if it.status not in ("done", "skipped")
        ]
        await self._save_and_render_checklist(selected_index=0)

    async def on_checklist_pane_clear_all_requested(
        self, _event: ChecklistPane.ClearAllRequested
    ) -> None:
        self._checklist_items = []
        await self._save_and_render_checklist(selected_index=0)

    async def on_checklist_pane_send_checklist_requested(
        self, _event: ChecklistPane.SendChecklistRequested
    ) -> None:
        await self._send_checklist_to_agent()

    def on_checklist_pane_fullscreen_toggle_requested(
        self, _event: ChecklistPane.FullscreenToggleRequested
    ) -> None:
        self._apply_checklist_state(open=True, fullscreen=not self._checklist_fullscreen)

    def on_checklist_pane_exit_checklist_requested(
        self, _event: ChecklistPane.ExitChecklistRequested
    ) -> None:
        self._apply_checklist_state(open=False, fullscreen=False)
        self.query_one("#command-input", CommandInput).focus()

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

    def on_mouse_up(self, _event) -> None:
        self._touch_activity()
        selected = self._current_selected_text()
        if selected:
            self._copy_text_to_clipboard(selected, label="selection", silent=True)
            self.notify(f"Copied {len(selected)} chars", timeout=1.5)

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
                        "ASCII screensaver disabled (:screensaver on to re-enable)."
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
                f"ASCII screensaver enabled ({self._screensaver_timeout}s · scene {self._screensaver_scene})."
            )
        else:
            self._write_wrapper_note(
                "ASCII screensaver disabled (:screensaver on to re-enable)."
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
                "ASCII screensaver disabled (:screensaver on to re-enable)."
            )
            return
        if low in ("on", "enable"):
            self._screensaver_enabled = True
            save_settings({"screensaver_enabled": True})
            self._touch_activity()
            self._write_wrapper_note(
                f"ASCII screensaver enabled ({self._screensaver_timeout}s · scene {self._screensaver_scene})."
            )
            return
        if low == "toggle":
            self.action_toggle_screensaver()
            return
        if low == "status":
            state_lbl = "enabled" if self._screensaver_enabled else "disabled"
            self._write_wrapper_note(
                f"Screensaver {state_lbl} · timeout {self._screensaver_timeout}s · scene {SCENE_LABELS.get(self._screensaver_scene, self._screensaver_scene)}"
            )
            return
        if low in SCREENSAVER_SCENES:
            self._screensaver_scene = low
            save_settings({"screensaver_scene": low})
            self._touch_activity()
            self._write_wrapper_note(
                f"Screensaver scene → {SCENE_LABELS.get(low, low)} ({low})."
            )
            return
        if low.isdigit():
            secs = max(10, int(low))
            self._screensaver_timeout = secs
            save_settings({"screensaver_timeout": secs})
            self._touch_activity()
            self._write_wrapper_note(f"Screensaver timeout set to {secs}s.")
            return
        scenes_txt = "|".join(SCREENSAVER_SCENES)
        self._write_wrapper_note(
            f"Usage: :screensaver [on|off|toggle|status|<seconds>|{scenes_txt}]",
            error=True,
        )

    def action_handle_escape(self) -> None:
        if self._diff_focused() or self._checklist_focused():
            return
        sess = self.active_session
        if sess is not None and sess.state in ACTIVE_STATES:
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
        label = "marked as done ✓" if new_done else "reopened (active)"
        self._write_wrapper_note(f"Session '{sess.title}' {label}.")

    async def action_jump_attention(self) -> None:
        bg = [s for s in self.sessions if s.id != self._active_session_id]
        target = next((s for s in bg if s.state == AgentState.PERMISSION), None)
        if target is None:
            target = next((s for s in bg if s.unread), None)
        if target is None:
            self._write_wrapper_note("No background session needs attention.")
            return
        await self._switch_and_focus(target.id)

    def action_toggle_notifications(self) -> None:
        self._notifications_enabled = not self._notifications_enabled
        save_settings({"notifications_enabled": self._notifications_enabled})
        state_lbl = "enabled" if self._notifications_enabled else "disabled"
        self._write_wrapper_note(f"Terminal notifications (OSC) {state_lbl}.")

    def _handle_notify_cmd(self, arg: str) -> None:
        low = arg.strip().lower()
        if not low or low == "status":
            state_lbl = "enabled" if self._notifications_enabled else "disabled"
            self._write_wrapper_note(f"Terminal notifications (OSC 9/777) {state_lbl}.")
            return
        if low in ("on", "enable", "1"):
            self._notifications_enabled = True
            save_settings({"notifications_enabled": True})
            self._write_wrapper_note("Terminal notifications (OSC) enabled.")
            return
        if low in ("off", "disable", "0"):
            self._notifications_enabled = False
            save_settings({"notifications_enabled": False})
            self._write_wrapper_note("Terminal notifications (OSC) disabled.")
            return
        if low == "toggle":
            self.action_toggle_notifications()
            return
        if low == "test":
            sent = send_terminal_notification(
                "agwrap · Test",
                "Terminal notification active",
                enabled=self._notifications_enabled,
            )
            self._write_wrapper_note(
                "Test notification sent." if sent else "No active TTY to display notification."
            )
            return
        self._write_wrapper_note("Usage: :notify [on|off|toggle|status|test]", error=True)

    async def _handle_worktree_cmd(self, arg: str) -> None:
        parts = arg.strip().split()
        sub = parts[0].lower() if parts else "status"
        force = "--force" in parts or "-f" in parts
        sess = self.active_session

        if sub == "list":
            wts = await list_repo_worktrees(self.cwd)
            if not wts:
                self._write_wrapper_note("No Git worktrees detected.")
                return
            self._write_wrapper_note(f"{len(wts)} Git worktree(s):")
            for wt in wts:
                branch = wt.get("branch", "detached")
                path = wt.get("path", "")
                self._write_wrapper_note(f"  ⎇ {branch} -> {path}")
            return

        if sub == "status":
            if sess is not None and sess.worktree_branch and sess.worktree_path:
                self._write_wrapper_note(
                    f"Session in worktree {sess.worktree_branch} ({sess.worktree_path})"
                )
            else:
                self._write_wrapper_note(f"Session on main repository ({self._active_cwd()}).")
            return

        if sub == "merge":
            if sess is None or not sess.worktree_branch or not sess.worktree_root or not sess.worktree_path:
                self._write_wrapper_note(
                    "Active session does not use an isolated worktree.", error=True
                )
                return
            wt_state = await get_repo_state(sess.worktree_path)
            if wt_state.files:
                self._write_wrapper_note(
                    "Worktree has uncommitted changes: commit in this worktree before :worktree merge.",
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
                    "Active session does not use an isolated worktree.", error=True
                )
                return
            root_dir = sess.worktree_root
            wt_dir = sess.worktree_path
            branch = sess.worktree_branch
            if not force:
                wt_state = await get_repo_state(wt_dir)
                if wt_state.files:
                    self._write_wrapper_note(
                        "Worktree not clean: commit or use `:worktree remove --force`.",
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

        self._write_wrapper_note("Usage: :worktree [status|list|merge|remove [--force]]", error=True)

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
                    f"Worktree kept (uncommitted changes): "
                    f"{target.worktree_path} ({target.worktree_branch})"
                )

        self.sessions = [s for s in self.sessions if s.id != session_id]
        self._session_drafts.pop(session_id, None)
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
            self._write_wrapper_note("No active hunk to stage/unstage.", error=True)
            return
        change, _idx, hunk = cur
        ok, msg = await stage_hunk(self._active_cwd(), change, hunk)
        self._write_wrapper_note(msg, error=not ok)
        await self.refresh_git_state(force=True)

    async def action_revert_hunk(self) -> None:
        cur = self._active_hunk()
        if cur is None:
            self._write_wrapper_note("No active hunk to revert.", error=True)
            return
        change, _idx, hunk = cur
        if change.untracked:
            self._write_wrapper_note(
                "Untracked file: use 'x' to delete the entire file.",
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
        change = next(
            (f for f in self._repo_state.files if f.path == self._selected_path),
            None,
        )
        if change is None:
            self._write_wrapper_note("No file selected to comment on.", error=True)
            return
        cur = self._active_hunk()
        hunk_idx = cur[1] if cur is not None else 0
        hunk_header = cur[2].header if cur is not None else ""
        active_cwd_str = str(self._active_cwd())

        def _on_comment(result: tuple[str, str] | None) -> None:
            if self._unmounting or not result:
                return
            mode, comment_text = result
            self._diff_comments.append(
                {
                    "path": change.path,
                    "hunk_idx": hunk_idx,
                    "hunk_header": hunk_header,
                    "comment": comment_text,
                    "cwd": active_cwd_str,
                }
            )
            self._redraw_current_diff_view()
            if mode == "send":
                self.run_worker(self._send_diff_review_comments(), exclusive=False)
            else:
                self._write_wrapper_note(
                    f"Comment added on {change.path} · C to send."
                )

        self.push_screen(
            DiffCommentModal(
                change.path,
                additions=change.additions,
                deletions=change.deletions,
                status_label=change.status,
            ),
            _on_comment,
        )

    async def action_send_diff_comments(self) -> None:
        await self._send_diff_review_comments()

    async def _send_diff_review_comments(self) -> None:
        active_cwd_str = str(self._active_cwd())
        pending = [c for c in self._diff_comments if c["cwd"] == active_cwd_str]
        if not pending:
            self._write_wrapper_note(
                "No pending review comments (press 'c' on a file).",
                error=True,
            )
            return
        sess = self.active_session
        if sess is None:
            self._write_wrapper_note("No active session to send review.", error=True)
            return

        lines = ["Please fix these points from my file review:"]
        for i, item in enumerate(pending, start=1):
            lines.append(f"\n### {i}. {item['path']}")
            lines.append(f"Comment: {item['comment']}")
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
            self._write_wrapper_note("Not in a Git repository.", error=True)
            return
        if not state.files and info.upstream is not None and info.ahead == 0:
            self._write_wrapper_note(f"✓ Working tree clean and already up-to-date with {info.upstream}.")
            return
        if not state.files and info.unborn:
            self._write_wrapper_note("No modified files or commits to push.")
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
            self._write_wrapper_note("Committing & pushing…")
        elif message.strip():
            self._write_wrapper_note("Committing…")
        elif push:
            self._write_wrapper_note("Pushing…")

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
                "I approve the current work: the working tree is clean.",
                f"Please push local commits on branch `{info.branch}` to `{target}`.",
            ]
            if not info.upstream and info.remote:
                lines.append(f"Use `git push -u {info.remote} {info.branch}` since upstream is not configured yet.")
        else:
            scope_note = (
                "Stage the relevant modified/added files and create a clear commit (Conventional Commits)."
                if stage_all
                else "Commit only the already staged changes (`git diff --cached`) with a clear message (Conventional Commits)."
            )
            push_note = (
                (
                    f"Then push branch `{info.branch}` to `{target}`"
                    + (
                        f" (`git push -u {info.remote} {info.branch}`)."
                        if (not info.upstream and info.remote)
                        else "."
                    )
                )
                if push
                else "Do not push to remote yet (local commit only)."
            )
            lines = [
                "I approve your changes in the diff.",
                f"Branch: `{info.branch}` · Target: `{target}`",
                scope_note,
                push_note,
                "",
                "Files:",
            ]
            for fc in state.files[:15]:
                lines.append(f"- {fc.status} {fc.path} (+{fc.additions} -{fc.deletions})")
            if len(state.files) > 15:
                lines.append(f"- … (+{len(state.files) - 15} more)")
        if extra_instruction.strip():
            lines.append(f"\nAdditional instruction: {extra_instruction.strip()}")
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
            self._write_wrapper_note("No active session to validate via agent.", error=True)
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
        checklist_list = self.query_one("#checklist-list", ListView)

        order = []
        if not self._diff_fullscreen and not self._checklist_fullscreen:
            order.append(inp)
        if self._diff_open:
            order.extend([file_list, diff_view])
        if self._checklist_open:
            order.append(checklist_list)

        if not order:
            inp.focus()
            return

        current = self.focused
        if current in order:
            nxt = order[(order.index(current) + 1) % len(order)]
        else:
            nxt = order[0]
        nxt.focus()

    def _current_selected_text(self) -> str:
        try:
            sel = self.screen.get_selected_text()
            if sel and sel.strip():
                return sel.strip("\n")
        except Exception:
            pass
        focused = self.focused
        if isinstance(focused, TextArea):
            try:
                sel = focused.selected_text
                if sel:
                    return sel
            except Exception:
                pass
        return ""

    def _copy_text_to_clipboard(
        self, payload: str, *, label: str = "text", silent: bool = False
    ) -> None:
        self.copy_to_clipboard(payload)
        self.run_worker(self._copy_via_system_clipboard(payload), exclusive=False)
        if not silent:
            self._write_wrapper_note(f"✓ Copied {label} ({len(payload)} chars).")

    def action_copy_selection(self) -> None:
        selected = self._current_selected_text()
        if selected:
            self._copy_text_to_clipboard(selected, label="selection")
            return
        sess = self.active_session
        if sess is not None and sess.state in ACTIVE_STATES:
            self.run_worker(sess.interrupt_turn(), exclusive=False)

    def action_copy_last(self) -> None:
        selected = self._current_selected_text()
        if selected:
            self._copy_text_to_clipboard(selected, label="selection")
            return
        self._copy_last(code_only=False)

    def _copy_last(self, *, code_only: bool = False) -> None:
        sess = self.active_session
        if sess is None or not sess.last_assistant_text.strip():
            self._write_wrapper_note("No assistant response to copy yet.", error=True)
            return
        payload = sess.last_assistant_text.strip()
        label = "last response"
        if code_only:
            blocks = re.findall(r"```[^\n]*\n(.*?)```", payload, flags=re.DOTALL)
            if not blocks:
                self._write_wrapper_note("No code block found in the last response.", error=True)
                return
            payload = blocks[-1].strip()
            label = "last code block"
        self._copy_text_to_clipboard(payload, label=label)

    async def _copy_via_system_clipboard(self, payload: str) -> None:
        import shutil

        candidates = (
            ["wl-copy"],
            ["xclip", "-selection", "clipboard"],
            ["xsel", "--clipboard", "--input"],
            ["pbcopy"],
        )
        for cmd in candidates:
            if shutil.which(cmd[0]) is None:
                continue
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(
                    proc.communicate(payload.encode("utf-8", errors="replace")),
                    timeout=1.5,
                )
                if proc.returncode == 0:
                    return
            except Exception:
                continue

    def _turn_line_offsets(self) -> list[int]:
        stream = self.query_one("#agent-stream", RichLog)
        offsets: list[int] = []
        for idx, strip in enumerate(stream.lines):
            txt = strip.text if hasattr(strip, "text") else ""
            if "╭─ ◈" in txt:
                offsets.append(idx)
        return offsets

    def action_prev_turn(self) -> None:
        offsets = self._turn_line_offsets()
        if not offsets:
            return
        stream = self.query_one("#agent-stream", RichLog)
        cur_y = int(stream.scroll_offset.y)
        prev_targets = [y for y in offsets if y < cur_y - 1]
        target_y = prev_targets[-1] if prev_targets else offsets[0]
        stream.scroll_to(y=target_y, animate=False)

    def action_next_turn(self) -> None:
        offsets = self._turn_line_offsets()
        if not offsets:
            return
        stream = self.query_one("#agent-stream", RichLog)
        cur_y = int(stream.scroll_offset.y)
        next_targets = [y for y in offsets if y > cur_y + 1]
        if next_targets:
            stream.scroll_to(y=next_targets[0], animate=False)
        else:
            stream.scroll_end(animate=False)

    def on_atmospheric_rich_log_file_path_clicked(
        self, event: AtmosphericRichLog.FilePathClicked
    ) -> None:
        self._open_file_viewer_from_raw(event.raw_path, line_number=event.line_number)

    def on_atmospheric_rich_log_copy_code_block_clicked(
        self, event: AtmosphericRichLog.CopyCodeBlockClicked
    ) -> None:
        code = get_registered_code_block(event.code_id)
        if not code:
            self._write_wrapper_note("Code block is no longer in copy cache.", error=True)
            return
        self._copy_text_to_clipboard(code, label="code block")

    def _resolve_clicked_file(self, raw_path: str) -> Path | None:
        cleaned = raw_path.strip().strip("`'\"()[]<>.,;")
        if not cleaned:
            return None
        candidates: list[str] = [cleaned]
        if cleaned.startswith(("a/", "b/")):
            candidates.append(cleaned[2:])
        for cand in candidates:
            p = Path(cand).expanduser()
            if p.is_absolute():
                if p.is_file():
                    return p.resolve()
            else:
                for base in (self._active_cwd(), self.cwd):
                    joined = (base / p).resolve()
                    if joined.is_file():
                        return joined
        return None

    def _open_file_viewer_from_raw(
        self,
        raw_spec: str,
        *,
        line_number: int | None = None,
    ) -> None:
        raw_path = raw_spec.strip()
        if line_number is None:
            m = re.search(r":(\d+)(?:[-:]\d+)?$", raw_path)
            if m:
                line_number = int(m.group(1))
                raw_path = raw_path[: m.start()]
        resolved = self._resolve_clicked_file(raw_path)
        if resolved is None:
            self._write_wrapper_note(f"File not found: {raw_path}", error=True)
            return
        try:
            display_path = str(resolved.relative_to(self._active_cwd()))
        except ValueError:
            display_path = str(resolved)

        def _on_close(_res: None) -> None:
            if not self._unmounting and not self._diff_open:
                self.query_one("#command-input", CommandInput).focus()

        self.push_screen(
            FileViewerModal(resolved, display_path=display_path, line_number=line_number),
            _on_close,
        )

    async def action_quit(self) -> None:
        self._unmounting = True
        if self._poll_timer is not None:
            self._poll_timer.stop()
            self._poll_timer = None
        if self._banner_timer is not None:
            self._banner_timer.stop()
            self._banner_timer = None
        if self._preview_timer is not None:
            self._preview_timer.stop()
            self._preview_timer = None
        if self.sessions:
            await asyncio.gather(*(s.stop() for s in self.sessions), return_exceptions=True)
        self.exit()
