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
from agwrap.ui.app import AgWrapApp
from agwrap.ui.widgets import (
    CommandInput,
    DiffExplorerPane,
    FileChangeItem,
    PermissionModal,
    StatusBanner,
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
        assert len(diff_view.lines) > 0

        # Stage via :stage wrapper command
        cmd_input.value = ":stage"
        await pilot.press("enter")
        await _wait_until(
            lambda: _git(repo, "status", "--porcelain").strip().startswith("A  .agwrap_demo.py"),
            timeout=4.0,
        )

        # Toggle diff pane with Ctrl+D
        await pilot.press("ctrl+d")
        await pilot.pause()
        assert diff_pane.has_class("hidden")

        await pilot.press("ctrl+d")
        await pilot.pause()
        assert not diff_pane.has_class("hidden")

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

