"""End-to-end tests for the agwrap PoC."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
from textual.widgets import ListView, RichLog

from agwrap.adapters import ADAPTERS, resolve_adapter
from agwrap.git_diff import (
    get_file_diff,
    get_repo_state,
    revert_file,
    stage_file,
    unstage_file,
)
from agwrap.process import PTYAgentProcess
from agwrap.session import AgentState
from agwrap.ui.app import AgWrapApp
from agwrap.ui.ascii_fx import (
    AtmosphericRichLog,
    render_ascii_cells,
    render_ascii_frame,
    render_blended_cells,
)
from agwrap.ui.widgets import (
    AgentLauncherModal,
    CommandInput,
    DiffExplorerPane,
    FileChangeItem,
    PermissionModal,
    SessionModalItem,
    SessionsModal,
    StatusBanner,
    ThinkingPanel,
    TurnStatusLine,
)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout


def _init_git_repo(path: Path) -> None:
    _git(path, "init")
    _git(path, "config", "user.name", "AgWrap Tester")
    _git(path, "config", "user.email", "tester@agwrap.local")


async def _wait_until(predicate, timeout: float = 4.0, interval: float = 0.05) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("Timed out waiting for condition")


async def test_git_diff_lifecycle(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)

    tracked = repo / "hello.py"
    tracked.write_text("line1\nline2\n", encoding="utf-8")
    _git(repo, "add", "hello.py")
    _git(repo, "commit", "-m", "initial")

    # Modify tracked file & create untracked file
    tracked.write_text("line1\nline2_edited\nline3\n", encoding="utf-8")
    untracked = repo / "notes.txt"
    untracked.write_text("alpha\nbeta\n", encoding="utf-8")

    state = await get_repo_state(repo)
    assert state.is_git_repo is True
    by_path = {f.path: f for f in state.files}
    assert set(by_path.keys()) == {"hello.py", "notes.txt"}

    hello_change = by_path["hello.py"]
    assert hello_change.status == "M"
    assert hello_change.unstaged is True
    assert hello_change.staged is False
    assert hello_change.additions == 2
    assert hello_change.deletions == 1

    notes_change = by_path["notes.txt"]
    assert notes_change.untracked is True
    assert notes_change.additions == 2

    diff_text, hunks = await get_file_diff(repo, hello_change)
    assert "+line2_edited" in diff_text
    assert "-line2" in diff_text
    assert len(hunks) == 1
    assert hunks[0].new_start == 1

    untracked_diff, untracked_hunks = await get_file_diff(repo, notes_change)
    assert "+alpha" in untracked_diff
    assert len(untracked_hunks) == 1

    # Stage & unstage
    ok, _ = await stage_file(repo, "hello.py")
    assert ok is True
    staged_state = await get_repo_state(repo)
    staged_hello = next(f for f in staged_state.files if f.path == "hello.py")
    assert staged_hello.staged is True
    assert staged_hello.unstaged is False

    ok, _ = await unstage_file(repo, "hello.py")
    assert ok is True
    unstaged_state = await get_repo_state(repo)
    unstaged_hello = next(f for f in unstaged_state.files if f.path == "hello.py")
    assert unstaged_hello.staged is False
    assert unstaged_hello.unstaged is True

    # Revert both
    ok, _ = await revert_file(repo, unstaged_hello)
    assert ok is True
    ok, _ = await revert_file(repo, notes_change)
    assert ok is True

    clean_state = await get_repo_state(repo)
    assert clean_state.files == []

    # Unborn HEAD edge case (no commits yet)
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    _init_git_repo(unborn)
    draft = unborn / "draft.py"
    draft.write_text("x = 1\n", encoding="utf-8")

    ok, _ = await stage_file(unborn, "draft.py")
    assert ok is True
    ok, _ = await unstage_file(unborn, "draft.py")
    assert ok is True

    ok, _ = await stage_file(unborn, "draft.py")
    assert ok is True
    unborn_state = await get_repo_state(unborn)
    draft_change = next(f for f in unborn_state.files if f.path == "draft.py")
    ok, _ = await revert_file(unborn, draft_change)
    assert ok is True
    assert not draft.exists()
    assert (await get_repo_state(unborn)).files == []


async def test_pty_process_with_mock_agent(tmp_path: Path) -> None:
    chunks: list[str] = []
    exits: list[int] = []

    proc = PTYAgentProcess(
        cmd=[sys.executable, "-m", "agwrap.mock_agent"],
        cwd=tmp_path,
        on_output=chunks.append,
        on_exit=exits.append,
        disable_echo=True,
        env={"AGWRAP_FAST_MOCK": "1"},
    )
    await proc.start(rows=30, cols=90)
    assert proc.is_running is True
    assert proc.pid is not None

    await _wait_until(lambda: "Mock Agent ready" in "".join(chunks))

    proc.send_line("/status")
    await _wait_until(lambda: "Mock Agent Status" in "".join(chunks))

    proc.send_line("/help")
    await _wait_until(lambda: "Mock Agent Commands:" in "".join(chunks))

    await proc.stop()
    assert proc.is_running is False
    assert len(exits) == 1


async def test_tui_poc_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGWRAP_FAST_MOCK", "1")
    repo = tmp_path / "workspace"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    adapter, cmd = resolve_adapter("mock", None)
    app = AgWrapApp(adapter=adapter, cmd=cmd, cwd=repo)

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()

        assert app.query_one("#status-banner", StatusBanner) is not None
        stream = app.query_one("#agent-stream", RichLog)
        file_list = app.query_one("#file-list", ListView)
        diff_view = app.query_one("#diff-view", RichLog)
        diff_pane = app.query_one("#diff-pane", DiffExplorerPane)
        cmd_input = app.query_one("#command-input", CommandInput)

        assert app.process.is_running is True
        # Clean repo starts with right Diff drawer collapsed
        assert diff_pane.has_class("hidden")

        # Trigger mock agent edit via CommandInput
        cmd_input.focus()
        cmd_input.value = "/demo-edit"
        await pilot.press("enter")

        await _wait_until(
            lambda: (repo / ".agwrap_demo.py").exists()
            and any(
                isinstance(item, FileChangeItem) and item.change.path == ".agwrap_demo.py"
                for item in file_list.children
            ),
            timeout=5.0,
        )
        await pilot.pause()
        # Right Diff drawer auto-opens when diffs appear
        assert not diff_pane.has_class("hidden")
        assert not diff_pane.has_class("fullscreen")
        assert len(diff_view.lines) > 0

        # Stage via :stage wrapper command
        cmd_input.value = ":stage"
        await pilot.press("enter")
        await _wait_until(
            lambda: _git(repo, "status", "--porcelain").strip().startswith("A  .agwrap_demo.py"),
            timeout=4.0,
        )

        # Collapse and reopen right Diff drawer with Ctrl+D
        await pilot.press("ctrl+d")
        await pilot.pause()
        assert diff_pane.has_class("hidden")

        await pilot.press("ctrl+d")
        await pilot.pause()
        assert not diff_pane.has_class("hidden")
        assert not diff_pane.has_class("fullscreen")

        # Clear stream with :clear
        assert len(stream.lines) > 0
        cmd_input.value = ":clear"
        await pilot.press("enter")
        await pilot.pause()
        assert len(stream.lines) == 0

    assert app.process.is_running is False


def _stream_text(stream: RichLog) -> str:
    return "\n".join(getattr(line, "text", str(line)) for line in stream.lines)


async def test_claude_stream_end_to_end(tmp_path: Path) -> None:
    repo = tmp_path / "claude_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Claude Demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    fake_claude = tmp_path / "fake_claude.py"
    fake_claude.write_text(
        '''
import json
import sys
from pathlib import Path

args = sys.argv[1:]
for required in ("-p", "--output-format", "--input-format", "--verbose", "--permission-prompt-tool"):
    assert required in args, f"Missing {required} in {args}"

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

emit({
    "type": "system",
    "subtype": "init",
    "session_id": "11111111-2222-3333-4444-555555555555",
    "model": "claude-sonnet-5",
    "permissionMode": "default",
    "tools": ["Read", "Write"],
    "slash_commands": ["compact", "review", "/custom-cmd"],
})

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    if msg.get("type") != "user":
        continue
    emit({
        "type": "stream_event",
        "event": {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "Creating claude_created.py now.\\n"},
        },
    })
    emit({
        "type": "assistant",
        "message": {
            "id": "msg_1",
            "role": "assistant",
            "content": [{"type": "text", "text": "Creating claude_created.py now.\\n"}],
        },
    })
    emit({
        "type": "assistant",
        "message": {
            "id": "msg_1",
            "role": "assistant",
            "content": [{
                "type": "tool_use",
                "id": "toolu_01",
                "name": "Write",
                "input": {"file_path": "claude_created.py", "content": "print('hi')\\n"},
            }],
        },
    })
    emit({
        "type": "control_request",
        "request_id": "req_perm_1",
        "request": {
            "subtype": "can_use_tool",
            "tool_name": "Write",
            "input": {"file_path": "claude_created.py", "content": "print('hi')\\n"},
            "permission_suggestions": [{"type": "addRules"}],
            "decision_reason": "Write workspace file",
        },
    })
    reply_line = sys.stdin.readline()
    reply = json.loads(reply_line)
    assert reply["type"] == "control_response"
    behavior = reply["response"]["response"]["behavior"]
    if behavior == "allow":
        (Path.cwd() / "claude_created.py").write_text("print('hi from claude')\\n", encoding="utf-8")
        emit({
            "type": "user",
            "message": {
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": "toolu_01",
                    "content": "File written",
                    "is_error": False,
                }],
            },
        })
    emit({
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 1200,
        "num_turns": 1,
        "total_cost_usd": 0.0123,
        "usage": {"input_tokens": 100, "output_tokens": 50},
        "result": "Done",
    })
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_claude)],
        cwd=repo,
    )

    async with app.run_test(size=(120, 36)) as pilot:
        stream = app.query_one("#agent-stream", RichLog)
        file_list = app.query_one("#file-list", ListView)
        diff_view = app.query_one("#diff-view", RichLog)
        cmd_input = app.query_one("#command-input", CommandInput)

        await _wait_until(lambda: "Session 11111111 ready" in _stream_text(stream), timeout=4.0)
        assert any(c.name == "/custom-cmd" for c in app.available_agent_commands())

        cmd_input.focus()
        cmd_input.value = "Create claude_created.py"
        await pilot.press("enter")

        # Wait for PermissionModal to appear on top of screen stack
        await _wait_until(lambda: isinstance(app.screen, PermissionModal), timeout=4.0)
        await pilot.press("y")

        await _wait_until(
            lambda: (repo / "claude_created.py").exists()
            and any(
                isinstance(item, FileChangeItem) and item.change.path == "claude_created.py"
                for item in file_list.children
            ),
            timeout=5.0,
        )
        await _wait_until(lambda: "✓ Done" in _stream_text(stream), timeout=4.0)
        await pilot.pause()

        text = _stream_text(stream)
        assert text.count("Creating claude_created.py now.") == 1
        assert "Write" in text
        assert "$0.0123" in text
        assert len(diff_view.lines) > 0

    assert app.transport.is_running is False


async def test_agy_stream_end_to_end(tmp_path: Path) -> None:
    repo = tmp_path / "agy_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Agy Demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    fake_agy = tmp_path / "fake_agy.py"
    fake_agy.write_text(
        '''
import json
import sys
from pathlib import Path

args = sys.argv[1:]

# Sidecar mode: -p /usage or models
if args == ["models"]:
    print("gemini-4-hydrogen-medium  Gemini 4 Hydrogen (Medium)")
    sys.exit(0)
if args == ["-p", "/usage"]:
    print("Model Quotas: Gemini 4 Hydrogen 98% remaining")
    sys.exit(0)

# Streaming mode must NEVER receive -p
assert "-p" not in args and "--print" not in args, f"Unexpected -p in {args}"
assert "--input-format" in args and "--output-format" in args

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

emit({
    "event": "init",
    "conversation_id": "aaaa1111-bbbb-2222-cccc-333333333333",
    "init": {
        "cwd": str(Path.cwd()),
        "tools": ["write_to_file", "run_command"],
        "permission_mode": "auto",
        "model": "gemini-4-hydrogen-medium",
    },
})

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    assert msg.get("event") == "user"
    content = msg["message"]["content"]
    if content.startswith("/usage"):
        # Simulate real agy failing with exit 2 if CLI-local command sent on stdin
        sys.exit(2)

    emit({
        "event": "step_update",
        "step_update": {
            "conversation_id": "aaaa1111-bbbb-2222-cccc-333333333333",
            "step_index": 1,
            "state": "ACTIVE",
            "step_type": "agent_response",
            "text_delta": "Working on ",
        },
    })
    emit({
        "event": "step_update",
        "step_update": {
            "conversation_id": "aaaa1111-bbbb-2222-cccc-333333333333",
            "step_index": 2,
            "state": "ACTIVE",
            "step_type": "tool",
            "tool_name": "write_to_file",
            "tool_info": {
                "name": "write_to_file",
                "parameters": {"TargetFile": "agy_created.py"},
            },
        },
    })
    (Path.cwd() / "agy_created.py").write_text("print('hi from agy')\\n", encoding="utf-8")
    emit({
        "event": "step_update",
        "step_update": {
            "conversation_id": "aaaa1111-bbbb-2222-cccc-333333333333",
            "step_index": 2,
            "state": "DONE",
            "step_type": "tool",
            "tool_name": "write_to_file",
            "tool_info": {
                "name": "write_to_file",
                "parameters": {"TargetFile": "agy_created.py"},
                "output": "Created agy_created.py",
            },
        },
    })
    emit({
        "event": "step_update",
        "step_update": {
            "conversation_id": "aaaa1111-bbbb-2222-cccc-333333333333",
            "step_index": 3,
            "state": "DONE",
            "step_type": "agent_response",
            "text_delta": "agy_created.py!\\n",
        },
    })
    emit({
        "event": "result",
        "result": {
            "conversation_id": "aaaa1111-bbbb-2222-cccc-333333333333",
            "status": "SUCCESS",
            "response": "Working on agy_created.py!\\n",
            "duration_seconds": 1.4,
            "num_turns": 1,
            "usage": {"total_tokens": 1234},
        },
    })
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["agy"],
        cmd=[sys.executable, str(fake_agy)],
        cwd=repo,
    )

    async with app.run_test(size=(120, 36)) as pilot:
        stream = app.query_one("#agent-stream", RichLog)
        file_list = app.query_one("#file-list", ListView)
        diff_view = app.query_one("#diff-view", RichLog)
        cmd_input = app.query_one("#command-input", CommandInput)

        await _wait_until(lambda: "Session aaaa1111 ready" in _stream_text(stream), timeout=4.0)

        # Test sidecar command /usage (must NOT kill or confuse the live stream-json process)
        cmd_input.focus()
        cmd_input.value = "/usage"
        await pilot.press("enter")

        await _wait_until(
            lambda: "Model Quotas: Gemini 4 Hydrogen 98% remaining" in _stream_text(stream),
            timeout=4.0,
        )
        assert app.transport.is_running is True

        # Now send an actual prompt turn
        cmd_input.value = "Create agy_created.py"
        await pilot.press("enter")

        await _wait_until(
            lambda: (repo / "agy_created.py").exists()
            and any(
                isinstance(item, FileChangeItem) and item.change.path == "agy_created.py"
                for item in file_list.children
            ),
            timeout=5.0,
        )
        await _wait_until(lambda: "1.2k tok" in _stream_text(stream), timeout=4.0)
        await pilot.pause()

        text = _stream_text(stream)
        assert "write_to_file" in text
        assert "Working on" in text
        assert "agy_created.py!" in text
        assert len(diff_view.lines) > 0

    assert app.transport.is_running is False


def test_ascii_atmosphere_states_and_dissolve() -> None:
    thinking = render_ascii_frame(AgentState.THINKING, width=72, height=8, tick=3).plain
    responding = render_ascii_frame(AgentState.RESPONDING, width=72, height=8, tick=3).plain
    writing = render_ascii_frame(AgentState.WRITING, width=72, height=8, tick=3).plain
    permission = render_ascii_frame(AgentState.PERMISSION, width=72, height=8, tick=3).plain

    for frame in (thinking, responding, writing, permission):
        assert frame.strip() != ""
    assert len({thinking, responding, writing, permission}) == 4

    solid_count = sum(1 for ch in writing if ch not in (" ", "\n"))
    fading = render_ascii_frame(AgentState.WRITING, width=72, height=8, tick=3, dissolve=0.75).plain
    fading_count = sum(1 for ch in fading if ch not in (" ", "\n"))
    assert fading_count < solid_count

    gone = render_ascii_frame(AgentState.WRITING, width=72, height=8, tick=3, dissolve=1.0).plain
    assert gone == ""


async def test_background_ascii_compositing_preserves_foreground(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGWRAP_FAST_MOCK", "1")
    repo = tmp_path / "bg_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# BG\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    adapter, cmd = resolve_adapter("mock", None)
    app = AgWrapApp(adapter=adapter, cmd=cmd, cwd=repo)

    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        stream.clear()
        stream.write("Hello clean foreground text")
        stream.set_agent_state(AgentState.THINKING)
        await pilot.pause()

        assert stream.is_animating is True
        row0 = stream.render_line(0).text
        assert "Hello clean foreground text" in row0
        assert row0.startswith("Hello clean foreground text  ")

        # Open background canvas below the foreground line renders ambient glyphs
        bg_rows = [stream.render_line(y).text for y in range(2, 12)]
        assert any(r.strip() != "" for r in bg_rows)

        stream.set_agent_state(AgentState.IDLE, instant=True)
        await pilot.pause()
        assert stream.is_animating is False
        assert all(stream.render_line(y).text.strip() == "" for y in range(2, 12))

    assert app.process.is_running is False


async def test_zero_config_launcher_and_sessions_modal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGWRAP_FAST_MOCK", "1")
    repo = tmp_path / "multi_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Multi\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    app = AgWrapApp(cwd=repo, open_launcher=True)

    async with app.run_test(size=(130, 38)) as pilot:
        await pilot.pause()
        # Zero-config startup opens AgentLauncherModal automatically
        await _wait_until(lambda: isinstance(app.screen, AgentLauncherModal), timeout=4.0)
        assert len(app.screen.query("Button")) == 0

        launcher_list = app.screen.query_one("#launcher-list", ListView)
        mock_idx = next(
            i for i, item in enumerate(launcher_list.children)
            if item.adapter.name == "mock"
        )
        launcher_list.index = mock_idx
        await pilot.press("enter")

        await _wait_until(lambda: len(app.sessions) == 1 and app.sessions[0].transport.is_running, timeout=4.0)
        s1 = app.sessions[0]

        cmd_input = app.query_one("#command-input", CommandInput)
        stream = app.query_one("#agent-stream", RichLog)

        # Send prompt in Session 1
        cmd_input.focus()
        cmd_input.value = "First session prompt"
        await pilot.press("enter")
        await _wait_until(lambda: "First session prompt" in _stream_text(stream), timeout=4.0)

        # Spawn 2nd parallel session
        s2 = await app.create_session(
            adapter=ADAPTERS["mock"],
            cmd=list(ADAPTERS["mock"].default_cmd),
            title="worker-two",
        )
        await _wait_until(lambda: s2.transport.is_running, timeout=4.0)
        assert len(app.sessions) == 2
        assert app.active_session is s2

        # Send distinct prompt in Session 2
        cmd_input.value = "Second session prompt"
        await pilot.press("enter")
        await _wait_until(lambda: "Second session prompt" in _stream_text(stream), timeout=4.0)
        assert "First session prompt" not in _stream_text(stream)

        # Open SessionsModal via Ctrl+S and jump to Session 1 with key "1"
        await pilot.press("ctrl+s")
        await _wait_until(lambda: isinstance(app.screen, SessionsModal), timeout=4.0)
        modal_list = app.screen.query_one("#sessions-modal-list", ListView)
        assert len(list(modal_list.children)) == 2
        assert all(isinstance(c, SessionModalItem) for c in modal_list.children)
        assert len(app.screen.query("Button")) == 0

        await pilot.press("1")
        await _wait_until(lambda: app.active_session is s1 and not isinstance(app.screen, SessionsModal), timeout=4.0)
        await pilot.pause()
        assert "First session prompt" in _stream_text(stream)
        assert "Second session prompt" not in _stream_text(stream)

        # Switch to Session 2 with Alt+2
        await pilot.press("alt+2")
        await _wait_until(lambda: app.active_session is s2, timeout=4.0)

    assert all(not s.transport.is_running for s in app.sessions)


async def test_thinking_panel_and_diff_drawer_fullscreen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGWRAP_FAST_MOCK", "1")
    repo = tmp_path / "think_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Thinking\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    adapter, cmd = resolve_adapter("mock", None)
    app = AgWrapApp(adapter=adapter, cmd=cmd, cwd=repo)

    async with app.run_test(size=(130, 38)) as pilot:
        await pilot.pause()
        assert app.theme == "obsidian"
        assert len(app.query("Button")) == 0

        tcss = Path(__file__).resolve().parents[1] / "src" / "agwrap" / "ui" / "styles.tcss"
        css_text = tcss.read_text(encoding="utf-8")
        assert "#1f2430" not in css_text
        assert "#262c3a" not in css_text

        cmd_input = app.query_one("#command-input", CommandInput)
        thinking_panel = app.query_one("#thinking-panel", ThinkingPanel)
        diff_pane = app.query_one("#diff-pane", DiffExplorerPane)
        stream_pane = app.query_one("#stream-pane")
        diff_view = app.query_one("#diff-view", RichLog)

        # Clean workspace starts with diff drawer hidden
        assert diff_pane.has_class("hidden")

        cmd_input.focus()
        cmd_input.value = "/demo-edit"
        await pilot.press("enter")

        await _wait_until(
            lambda: (repo / ".agwrap_demo.py").exists()
            and app.active_session is not None
            and app.active_session.last_thinking is not None
            and app.active_session.state == AgentState.IDLE,
            timeout=5.0,
        )
        await pilot.pause()

        # ThinkingPanel visible and auto-collapsed
        assert thinking_panel.has_class("visible")
        assert app.active_session.thinking_expanded is False
        assert "▸ Thought" in str(thinking_panel.render())

        # Toggle expand with Ctrl+T
        await pilot.press("ctrl+t")
        await pilot.pause()
        assert app.active_session.thinking_expanded is True
        assert "▾ Thought" in str(thinking_panel.render())

        # Diff drawer auto-opened on right (not fullscreen yet)
        assert not diff_pane.has_class("hidden")
        assert not diff_pane.has_class("fullscreen")

        # Focus diff pane via F2 and press 'f' for fullscreen diff
        await pilot.press("f2")
        await pilot.pause()
        await pilot.press("f")
        await pilot.pause()
        assert diff_pane.has_class("fullscreen")
        assert stream_pane.has_class("hidden")
        assert len(diff_view.lines) > 0
        diff_text = _stream_text(diff_view)
        assert "│" in diff_text

        # Escape from fullscreen returns to right drawer
        await pilot.press("escape")
        await pilot.pause()
        assert not diff_pane.has_class("fullscreen")
        assert not diff_pane.has_class("hidden")
        assert not stream_pane.has_class("hidden")

    assert app.process.is_running is False


async def test_smooth_animation_fade_and_crossfade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGWRAP_FAST_MOCK", "1")
    repo = tmp_path / "fade_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Fade\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    # Unit-test blended cell rendering
    from_rows = [
        render_ascii_cells(AgentState.THINKING, y=y, width=60, height=8, tick=2.5)
        for y in range(8)
    ]
    to_rows = [
        render_ascii_cells(AgentState.WRITING, y=y, width=60, height=8, tick=2.5)
        for y in range(8)
    ]
    b0 = [
        render_blended_cells(
            AgentState.THINKING, AgentState.WRITING, y=y, width=60, height=8, tick=2.5, blend=0.0, intensity=1.0
        )
        for y in range(8)
    ]
    b1 = [
        render_blended_cells(
            AgentState.THINKING, AgentState.WRITING, y=y, width=60, height=8, tick=2.5, blend=1.0, intensity=1.0
        )
        for y in range(8)
    ]
    b_mid = [
        render_blended_cells(
            AgentState.THINKING, AgentState.WRITING, y=y, width=60, height=8, tick=2.5, blend=0.5, intensity=1.0
        )
        for y in range(8)
    ]
    b_zero = render_blended_cells(
        AgentState.THINKING, AgentState.WRITING, y=0, width=60, height=8, tick=2.5, blend=0.5, intensity=0.0
    )

    assert b0 == from_rows
    assert b1 == to_rows
    assert b_mid != from_rows and b_mid != to_rows
    assert all(cell == (" ", None) for cell in b_zero)

    adapter, cmd = resolve_adapter("mock", None)
    app = AgWrapApp(adapter=adapter, cmd=cmd, cwd=repo)

    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        stream = app.query_one("#agent-stream", AtmosphericRichLog)

        # Smooth fade-in from IDLE
        stream.set_agent_state(AgentState.THINKING)
        assert 0.0 < stream.intensity < 1.0
        assert stream.is_transitioning is True
        prev_intensity = stream.intensity
        for _ in range(12):
            stream._advance_frame()
            assert stream.intensity >= prev_intensity
            prev_intensity = stream.intensity
        assert stream.intensity == pytest.approx(1.0)
        assert stream.is_transitioning is False

        # Smooth cross-fade morph from THINKING -> WRITING
        stream.set_agent_state(AgentState.WRITING)
        assert stream.blend == 0.0
        assert stream.is_transitioning is True
        prev_blend = stream.blend
        for _ in range(14):
            stream._advance_frame()
            assert stream.blend >= prev_blend
            prev_blend = stream.blend
        assert stream.blend == pytest.approx(1.0)
        assert stream.is_transitioning is False

        # Smooth fade-out back to IDLE
        stream.set_agent_state(AgentState.IDLE)
        assert stream.is_dissolving is True
        assert stream.is_transitioning is True
        assert stream.is_animating is True
        for _ in range(20):
            if not stream.is_animating:
                break
            stream._advance_frame()
        assert stream.intensity == 0.0
        assert stream.is_dissolving is False
        assert stream.is_animating is False


async def test_in_chat_status_written_on_message_and_lifecycle(tmp_path: Path) -> None:
    repo = tmp_path / "chat_status_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Status\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    flags = tmp_path / "flags"
    flags.mkdir()
    fake_agent = tmp_path / "fake_status_agent.py"
    fake_agent.write_text(
        f'''
import json
import sys
import time
from pathlib import Path

FLAGS = Path({str(flags)!r})

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

def wait_flag(name):
    p = FLAGS / name
    while not p.exists():
        time.sleep(0.01)

emit({{
    "type": "system",
    "subtype": "init",
    "session_id": "22222222-3333-4444-5555-666666666666",
    "model": "claude-sonnet-5",
    "permissionMode": "default",
    "tools": ["Write"],
}})

for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    if msg.get("type") != "user":
        continue
    wait_flag("go_tool")
    emit({{
        "type": "assistant",
        "message": {{
            "id": "msg_1",
            "role": "assistant",
            "content": [{{
                "type": "tool_use",
                "id": "toolu_1",
                "name": "Write",
                "input": {{"file_path": "demo.py", "content": "x = 1\\n"}},
            }}],
        }},
    }})
    wait_flag("go_resp")
    emit({{
        "type": "assistant",
        "message": {{
            "id": "msg_2",
            "role": "assistant",
            "content": [{{"type": "text", "text": "Implemented demo.py"}}],
        }},
    }})
    wait_flag("go_done")
    emit({{
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 400,
        "num_turns": 1,
        "usage": {{"input_tokens": 50, "output_tokens": 25}},
        "result": "Done",
    }})
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_agent)],
        cwd=repo,
    )

    async with app.run_test(size=(120, 36)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        turn_status = app.query_one("#turn-status", TurnStatusLine)
        cmd_input = app.query_one("#command-input", CommandInput)

        await _wait_until(lambda: "Session 22222222 ready" in _stream_text(stream), timeout=4.0)
        assert not turn_status.has_class("visible")

        # Send a user message -> status must immediately appear in the chat
        cmd_input.focus()
        cmd_input.value = "Build demo.py"
        await pilot.press("enter")

        await _wait_until(
            lambda: "Réflexion en cours" in _stream_text(stream) and turn_status.has_class("visible"),
            timeout=4.0,
        )
        assert "Réflexion en cours" in str(turn_status.render())

        # Advance to tool execution
        (flags / "go_tool").write_text("1", encoding="utf-8")
        await _wait_until(
            lambda: "Écriture · Write" in _stream_text(stream)
            and "Exécution · Write" in str(turn_status.render()),
            timeout=4.0,
        )

        # Advance to assistant response
        (flags / "go_resp").write_text("1", encoding="utf-8")
        await _wait_until(
            lambda: "Réponse en cours" in _stream_text(stream)
            and "Implemented demo.py" in _stream_text(stream)
            and "Réponse en cours" in str(turn_status.render()),
            timeout=4.0,
        )

        # Finish turn -> live bottom line hides and ✓ Done is in stream
        (flags / "go_done").write_text("1", encoding="utf-8")
        await _wait_until(
            lambda: "✓ Done" in _stream_text(stream) and not turn_status.has_class("visible"),
            timeout=4.0,
        )

    assert app.transport.is_running is False



