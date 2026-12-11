"""End-to-end and unit tests for agwrap (Claude Code + Antigravity CLI)."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest
from rich.console import Console
from textual.widgets import Input, ListView, RichLog, Static

from agwrap.adapters import ADAPTERS, detect_installed_adapters, resolve_adapter
from agwrap.cli import build_parser
from agwrap.files import fuzzy_match_files, load_prompt_history, load_settings
from agwrap.git_diff import (
    commit_and_push,
    commit_changes,
    create_session_worktree,
    detect_diff_language,
    get_file_diff,
    get_publish_info,
    get_repo_state,
    merge_worktree_branch,
    parse_hunks,
    push_branch,
    remove_session_worktree,
    render_diff_with_hunks,
    revert_file,
    revert_hunk,
    stage_file,
    stage_hunk,
    unstage_file,
)
from agwrap.history import (
    PreviewTurn,
    delete_conversation,
    discover_conversations,
    encode_claude_project_dir,
    record_conversation_snapshot,
    rename_conversation,
    set_conversation_done,
)
from agwrap.notify import format_osc_notification, send_terminal_notification
from agwrap.session import AgentState
from agwrap.transports import build_agy_argv, build_claude_argv
from agwrap.ui.app import AgWrapApp, OBSIDIAN_THEME
from agwrap.ui.ascii_fx import (
    AtmosphericRichLog,
    extract_file_path_at,
    render_ascii_cells,
    render_ascii_frame,
    render_blended_cells,
)
from agwrap.ui.markdown_fx import render_assistant_markdown
from agwrap.ui.screensaver_fx import SCREENSAVER_SCENES, render_screensaver_frame
from agwrap.ui.usage_fx import render_usage_card
from agwrap.ui.widgets import (
    AgentLauncherModal,
    AsciiScreensaverModal,
    AskUserQuestionModal,
    CommandInput,
    DiffCommentModal,
    DiffExplorerPane,
    FileChangeItem,
    FileViewerModal,
    LauncherItem,
    PermissionModal,
    PermissionModeModal,
    ResumeConversationItem,
    ResumeConversationModal,
    SessionModalItem,
    SessionsModal,
    ShipDiffModal,
    StatusBanner,
    ThinkingPanel,
    ToolOutputsModal,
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


async def _wait_until(predicate, timeout: float = 5.0, interval: float = 0.04) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("Timed out waiting for condition")


def _stream_text(stream: RichLog) -> str:
    return "\n".join(getattr(line, "text", str(line)) for line in stream.lines)


def _banner_text(banner: StatusBanner) -> str:
    return banner.render_line(0).text


async def test_git_diff_lifecycle(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)

    tracked = repo / "hello.py"
    tracked.write_text("line1\nline2\n", encoding="utf-8")
    _git(repo, "add", "hello.py")
    _git(repo, "commit", "-m", "initial")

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

    ok, _ = await revert_file(repo, unstaged_hello)
    assert ok is True
    ok, _ = await revert_file(repo, notes_change)
    assert ok is True

    clean_state = await get_repo_state(repo)
    assert clean_state.files == []

    # Unborn HEAD edge case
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


def test_adapters_strictly_claude_and_agy_and_arg_builders(tmp_path: Path) -> None:
    assert set(ADAPTERS.keys()) == {"claude", "agy"}
    assert set(detect_installed_adapters().keys()) == {"claude", "agy"}

    with pytest.raises(ValueError, match="Only 'claude' and 'agy'"):
        resolve_adapter(None, "aider")

    claude_argv = build_claude_argv(
        ["claude"],
        model="opus",
        permission_mode="acceptEdits",
        resume_id="sid-123",
    )
    assert "-p" in claude_argv
    assert "--output-format" in claude_argv and "stream-json" in claude_argv
    assert "--input-format" in claude_argv
    assert "--permission-prompt-tool" in claude_argv and "stdio" in claude_argv
    assert "--model" in claude_argv and "opus" in claude_argv
    assert "--permission-mode" in claude_argv and "acceptEdits" in claude_argv
    assert "--resume" in claude_argv and "sid-123" in claude_argv

    claude_bypass = build_claude_argv(
        ["claude"],
        permission_mode="bypassPermissions",
        continue_session=True,
    )
    assert "--dangerously-skip-permissions" in claude_bypass
    assert "--continue" in claude_bypass

    agy_argv = build_agy_argv(
        ["agy", "-p"],
        model="gemini-4-hydrogen-medium",
        permission_mode="acceptEdits",
        continue_session=True,
        effort="high",
        sandbox=True,
    )
    assert "-p" not in agy_argv
    assert "--input-format" in agy_argv and "--output-format" in agy_argv
    assert "--model" in agy_argv and "gemini-4-hydrogen-medium" in agy_argv
    assert "--mode" in agy_argv and "accept-edits" in agy_argv
    assert "--effort" in agy_argv and "high" in agy_argv
    assert "--sandbox" in agy_argv
    assert "--continue" in agy_argv

    agy_default = build_agy_argv(["agy"], permission_mode="default", resume_id="cid-99")
    assert "--mode" not in agy_default
    assert "--conversation" in agy_default and "cid-99" in agy_default

    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["--demo"])

    dbg = tmp_path / "ndjson.log"
    ns = parser.parse_args(
        ["--adapter", "agy", "-r", "conv-1", "--effort", "high", "--sandbox", "--debug-ndjson", str(dbg)]
    )
    assert ns.adapter == "agy"
    assert ns.resume == "conv-1"
    assert ns.effort == "high"
    assert ns.sandbox is True
    assert ns.debug_ndjson == dbg


async def test_claude_full_parity_e2e(tmp_path: Path) -> None:
    repo = tmp_path / "claude_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Claude Demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    debug_log = tmp_path / "claude_ndjson.log"
    state_log = tmp_path / "claude_seen.json"
    fake_claude = tmp_path / "fake_claude.py"
    fake_claude.write_text(
        f'''
import json
import sys
import time
from pathlib import Path

STATE_LOG = Path({str(state_log)!r})
seen = {{"controls": [], "answers": None}}

def save():
    STATE_LOG.write_text(json.dumps(seen), encoding="utf-8")

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

args = sys.argv[1:]
for required in ("-p", "--output-format", "--input-format", "--verbose", "--permission-prompt-tool"):
    assert required in args, f"Missing {{required}} in {{args}}"

emit({{
    "type": "system",
    "subtype": "init",
    "session_id": "11111111-2222-3333-4444-555555555555",
    "model": "claude-sonnet-5",
    "permissionMode": "default",
    "tools": ["Read", "Write", "AskUserQuestion"],
    "slash_commands": ["compact", "review", "/custom-cmd"],
}})

while True:
    raw = sys.stdin.readline()
    if not raw:
        break
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    mtype = msg.get("type")

    if mtype == "control_request":
        rid = msg["request_id"]
        req = msg["request"]
        sub = req["subtype"]
        seen["controls"].append(req)
        save()
        emit({{
            "type": "control_response",
            "response": {{
                "subtype": "success",
                "request_id": rid,
                "response": {{"ok": True}},
            }},
        }})
        if sub == "set_permission_mode":
            emit({{
                "type": "system",
                "subtype": "status",
                "status": None,
                "permissionMode": req.get("mode"),
            }})
        if sub == "interrupt":
            emit({{
                "type": "result",
                "subtype": "interrupted",
                "is_error": True,
                "duration_ms": 50,
                "num_turns": 1,
                "result": "Interrupted by user",
            }})
        continue

    if mtype != "user":
        continue

    prompt = msg["message"]["content"][0]["text"]
    if prompt == "hang":
        # Wait for interrupt control_request
        continue

    # AskUserQuestion first
    emit({{
        "type": "control_request",
        "request_id": "req_ask_1",
        "request": {{
            "subtype": "can_use_tool",
            "tool_name": "AskUserQuestion",
            "input": {{
                "questions": [{{
                    "question": "Which module format?",
                    "header": "Format",
                    "multiSelect": False,
                    "options": [
                        {{"label": "Typed Python", "description": "With dataclasses"}},
                        {{"label": "Plain script", "description": "Single script"}},
                    ],
                }}],
            }},
        }},
    }})
    ans_line = json.loads(sys.stdin.readline())
    seen["answers"] = ans_line["response"]["response"]["updatedInput"]["answers"]
    save()

    emit({{
        "type": "stream_event",
        "event": {{
            "type": "message_start",
            "message": {{"usage": {{"input_tokens": 40000, "cache_read_input_tokens": 10000}}}},
        }},
    }})
    emit({{
        "type": "stream_event",
        "event": {{
            "type": "content_block_delta",
            "index": 0,
            "delta": {{"type": "thinking_delta", "thinking": "Planning claude_created.py step by step."}},
        }},
    }})
    md_reply = "## Created module\\n\\n```python\\ndef greet():\\n    return 'hello'\\n```\\n"
    emit({{
        "type": "stream_event",
        "event": {{
            "type": "content_block_delta",
            "index": 1,
            "delta": {{"type": "text_delta", "text": md_reply}},
        }},
    }})
    emit({{
        "type": "assistant",
        "message": {{
            "id": "msg_1",
            "role": "assistant",
            "content": [{{
                "type": "tool_use",
                "id": "toolu_01",
                "name": "Write",
                "input": {{"file_path": "claude_created.py", "content": "print('hi')\\n"}},
            }}],
        }},
    }})
    emit({{
        "type": "control_request",
        "request_id": "req_perm_1",
        "request": {{
            "subtype": "can_use_tool",
            "tool_name": "Write",
            "input": {{"file_path": "claude_created.py", "content": "print('hi')\\n"}},
            "permission_suggestions": [{{"type": "addRules"}}],
            "decision_reason": "Write workspace file",
        }},
    }})
    reply = json.loads(sys.stdin.readline())
    if reply["response"]["response"]["behavior"] == "allow":
        (Path.cwd() / "claude_created.py").write_text("print('hi from claude')\\n", encoding="utf-8")
        emit({{
            "type": "user",
            "message": {{
                "role": "user",
                "content": [{{
                    "type": "tool_result",
                    "tool_use_id": "toolu_01",
                    "content": "Line 1: file written\\nLine 2: 22 bytes\\nLine 3: complete details",
                    "is_error": False,
                }}],
            }},
        }})
    emit({{
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 1200,
        "num_turns": 1,
        "total_cost_usd": 0.0123,
        "usage": {{"input_tokens": 40000, "output_tokens": 500, "cache_read_input_tokens": 10000}},
        "modelUsage": {{"claude-sonnet-5": {{"contextWindow": 200000}}}},
        "result": "Done",
    }})
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_claude)],
        cwd=repo,
        debug_log=debug_log,
    )

    async with app.run_test(size=(128, 38)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        banner = app.query_one("#status-banner", StatusBanner)
        file_list = app.query_one("#file-list", ListView)
        cmd_input = app.query_one("#command-input", CommandInput)

        await _wait_until(lambda: "Session 11111111 ready" in _stream_text(stream), timeout=4.0)
        assert any(c.name == "/custom-cmd" for c in app.available_agent_commands())

        cmd_input.focus()
        cmd_input.value = "Create claude_created.py"
        await pilot.press("enter")

        # AskUserQuestionModal opens -> select option 1 via hotkey '1'
        await _wait_until(lambda: isinstance(app.screen, AskUserQuestionModal), timeout=4.0)
        assert len(app.screen.query("Button")) == 0
        await pilot.press("1")

        # PermissionModal opens -> allow with 'y'
        await _wait_until(lambda: isinstance(app.screen, PermissionModal), timeout=4.0)
        await pilot.press("y")

        await _wait_until(
            lambda: (repo / "claude_created.py").exists()
            and "✓ Done" in _stream_text(stream)
            and any(isinstance(i, FileChangeItem) and i.change.path == "claude_created.py" for i in file_list.children),
            timeout=5.0,
        )
        await pilot.pause()

        text = _stream_text(stream)
        assert "Created module" in text
        assert "def greet():" in text
        assert "$0.0123" in text
        assert "Ctrl+O" in text
        assert app.active_session is not None
        assert app.active_session.context_pct == 25
        banner_txt = _banner_text(banner)
        assert "ctx " not in banner_txt
        assert "5h " in banner_txt and "7d " in banner_txt

        # Inspect full tool output in ToolOutputsModal via Ctrl+O
        await pilot.press("ctrl+o")
        await _wait_until(lambda: isinstance(app.screen, ToolOutputsModal), timeout=4.0)
        assert len(app.screen.query("Button")) == 0
        tools_out = app.screen.query_one("#tools-output", RichLog)
        assert "Line 3: complete details" in _stream_text(tools_out)
        await pilot.press("escape")
        await _wait_until(lambda: not isinstance(app.screen, ToolOutputsModal), timeout=4.0)

        # Shift+Tab opens PermissionModeModal; selecting acceptEdits keeps session IDLE (never triggers thinking)
        await pilot.press("shift+tab")
        await _wait_until(lambda: isinstance(app.screen, PermissionModeModal), timeout=4.0)
        assert len(app.screen.query("Button")) == 0
        await pilot.press("shift+tab")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_until(
            lambda: not isinstance(app.screen, PermissionModeModal)
            and "Auto-edit" in _stream_text(stream)
            and "acceptEdits" in _stream_text(stream),
            timeout=4.0,
        )
        assert app.active_session.permission_mode == "acceptEdits"
        assert app.active_session.state == AgentState.IDLE
        assert not app.query_one("#turn-status", TurnStatusLine).has_class("visible")
        assert "Working..." not in _stream_text(stream)

        # :mode plan alias works cleanly and stays IDLE
        cmd_input.focus()
        cmd_input.value = ":mode plan"
        await pilot.press("enter")
        await _wait_until(
            lambda: "Plan" in _stream_text(stream)
            and app.active_session.permission_mode == "plan",
            timeout=4.0,
        )
        assert app.active_session.state == AgentState.IDLE
        assert not app.query_one("#turn-status", TurnStatusLine).has_class("visible")

        # /model opus sends set_model control_request
        cmd_input.focus()
        cmd_input.value = "/model opus"
        await pilot.press("enter")
        await _wait_until(lambda: "set_model → opus" in _stream_text(stream), timeout=4.0)

        # Ctrl+X sends JSON interrupt cleanly without killing process
        cmd_input.value = "hang"
        await pilot.press("enter")
        await _wait_until(lambda: app.active_session.state == AgentState.THINKING, timeout=4.0)
        await pilot.press("ctrl+x")
        await _wait_until(lambda: "interrupted" in _stream_text(stream), timeout=4.0)
        assert app.transport.is_running is True

        seen_data = json.loads(state_log.read_text(encoding="utf-8"))
        assert seen_data["answers"] == {"Which module format?": "Typed Python"}
        subtypes = [c["subtype"] for c in seen_data["controls"]]
        assert "set_permission_mode" in subtypes
        assert "set_model" in subtypes
        assert "interrupt" in subtypes

        assert debug_log.exists()
        dbg_txt = debug_log.read_text(encoding="utf-8")
        assert "CMD" in dbg_txt and ">>>" in dbg_txt and "<<<" in dbg_txt

    assert app.transport.is_running is False


async def test_agy_full_parity_e2e(tmp_path: Path) -> None:
    repo = tmp_path / "agy_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Agy Demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    launch_log = tmp_path / "agy_launches.jsonl"
    fake_agy = tmp_path / "fake_agy.py"
    fake_agy.write_text(
        f'''
import json
import sys
from pathlib import Path

LAUNCH_LOG = Path({str(launch_log)!r})
args = sys.argv[1:]

if args == ["models"]:
    print("gemini-4-hydrogen-medium  Gemini 4 Hydrogen (Medium)")
    print("gemini-4-neon-high        Gemini 4 Neon (High)")
    sys.exit(0)
if args == ["usage", "--json"]:
    print(json.dumps({{
        "quotas": [
            {{"display_name": "Gemini 4 Hydrogen", "remaining_fraction": 0.97, "reset_in_seconds": 3600}},
            {{"display_name": "Gemini 4 Neon", "remaining_fraction": 0.42, "reset_time": "2h"}},
        ]
    }}))
    sys.exit(0)
if args == ["usage"]:
    print("Model Quotas: Gemini 4 Hydrogen 97% remaining")
    sys.exit(0)

assert "-p" not in args and "--print" not in args, f"Unexpected -p in {{args}}"
assert "--input-format" in args and "--output-format" in args
with LAUNCH_LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

perm_mode = args[args.index("--mode") + 1] if "--mode" in args and args.index("--mode") + 1 < len(args) else "auto"
emit({{
    "event": "init",
    "conversation_id": "aaaa1111-bbbb-2222-cccc-333333333333",
    "init": {{
        "cwd": str(Path.cwd()),
        "tools": ["run_command", "write_to_file"],
        "permission_mode": perm_mode,
    }},
}})
if "--conversation" in args:
    emit({{
        "event": "step_update",
        "step_update": {{
            "conversation_id": "aaaa1111-bbbb-2222-cccc-333333333333",
            "step_index": 0,
            "state": "DONE",
            "step_type": "user_input",
        }},
    }})

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    ev = json.loads(line)
    if ev.get("event") != "user":
        continue
    emit({{
        "event": "step_update",
        "step_update": {{
            "conversation_id": "aaaa1111-bbbb-2222-cccc-333333333333",
            "step_index": 0,
            "state": "DONE",
            "step_type": "user_input",
        }},
    }})
    emit({{
        "event": "step_update",
        "step_update": {{
            "conversation_id": "aaaa1111-bbbb-2222-cccc-333333333333",
            "step_index": 1,
            "state": "ACTIVE",
            "step_type": "thinking",
            "thinking_delta": "Inspecting workspace before creating agy_created.py",
        }},
    }})
    emit({{
        "event": "step_update",
        "step_update": {{
            "conversation_id": "aaaa1111-bbbb-2222-cccc-333333333333",
            "step_index": 2,
            "state": "ACTIVE",
            "step_type": "tool",
            "tool_name": "write_to_file",
            "tool_info": {{
                "name": "write_to_file",
                "parameters": {{"TargetFile": "agy_created.py"}},
            }},
        }},
    }})
    (Path.cwd() / "agy_created.py").write_text("def from_agy():\\n    return True\\n", encoding="utf-8")
    emit({{
        "event": "step_update",
        "step_update": {{
            "conversation_id": "aaaa1111-bbbb-2222-cccc-333333333333",
            "step_index": 2,
            "state": "DONE",
            "step_type": "tool",
            "tool_name": "write_to_file",
            "tool_info": {{
                "name": "write_to_file",
                "parameters": {{"TargetFile": "agy_created.py"}},
                "output": "Wrote agy_created.py\\n2 lines added\\nVerification ok",
            }},
        }},
    }})
    emit({{
        "event": "step_update",
        "step_update": {{
            "conversation_id": "aaaa1111-bbbb-2222-cccc-333333333333",
            "step_index": 3,
            "state": "DONE",
            "step_type": "agent_response",
            "text_delta": "### Ready\\n\\n```python\\nfrom_agy()\\n```\\n",
            "usage": {{"input_tokens": 50000, "output_tokens": 100, "total_tokens": 50100}},
        }},
    }})
    emit({{
        "event": "result",
        "result": {{
            "conversation_id": "aaaa1111-bbbb-2222-cccc-333333333333",
            "status": "SUCCESS",
            "response": "### Ready\\n\\n```python\\nfrom_agy()\\n```\\n",
            "duration_seconds": 1.4,
            "num_turns": 1,
            "usage": {{"input_tokens": 50000, "output_tokens": 100, "total_tokens": 50100}},
        }},
    }})
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["agy"],
        cmd=[sys.executable, str(fake_agy)],
        cwd=repo,
    )

    async with app.run_test(size=(128, 38)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        file_list = app.query_one("#file-list", ListView)
        diff_pane = app.query_one("#diff-pane", DiffExplorerPane)
        diff_view = app.query_one("#diff-view", RichLog)
        stream_pane = app.query_one("#stream-pane")
        cmd_input = app.query_one("#command-input", CommandInput)

        await _wait_until(lambda: "Session aaaa1111 ready" in _stream_text(stream), timeout=4.0)

        # Sidecars run out-of-band without breaking streaming
        cmd_input.focus()
        cmd_input.value = "/usage"
        await pilot.press("enter")
        await _wait_until(
            lambda: all(
                token in _stream_text(stream)
                for token in (
                    "Quotas",
                    "Gemini 4 Hydrogen",
                    "97%",
                    "Gemini 4 Neon",
                    "42%",
                    "━",
                )
            ),
            timeout=4.0,
        )
        cmd_input.value = "/models"
        await pilot.press("enter")
        await _wait_until(
            lambda: "gemini-4-neon-high" in _stream_text(stream),
            timeout=4.0,
        )
        assert app.transport.is_running is True

        # Prompt turn creating agy_created.py
        cmd_input.value = "Create agy_created.py"
        await pilot.press("enter")
        await _wait_until(
            lambda: (repo / "agy_created.py").exists()
            and "✓ Done" in _stream_text(stream)
            and any(isinstance(i, FileChangeItem) and i.change.path == "agy_created.py" for i in file_list.children),
            timeout=5.0,
        )
        await pilot.pause()

        txt = _stream_text(stream)
        assert "from_agy()" in txt
        assert "write_to_file" in txt
        assert "50.1k tok" in txt
        assert app.active_session.context_pct == 5

        # Diff drawer auto-opened and supports fullscreen 'f' + Esc back
        assert not diff_pane.has_class("hidden")
        await pilot.press("f2")
        await pilot.pause()
        await pilot.press("f")
        await pilot.pause()
        assert diff_pane.has_class("fullscreen")
        assert stream_pane.has_class("hidden")
        assert len(diff_view.lines) > 0
        await pilot.press("escape")
        await pilot.pause()
        assert not diff_pane.has_class("fullscreen")

        # ToolOutputsModal via Ctrl+O shows full agy tool output
        await pilot.press("ctrl+o")
        await _wait_until(lambda: isinstance(app.screen, ToolOutputsModal), timeout=4.0)
        assert "Verification ok" in _stream_text(app.screen.query_one("#tools-output", RichLog))
        await pilot.press("escape")
        await _wait_until(lambda: not isinstance(app.screen, ToolOutputsModal), timeout=4.0)

        # Hot model switch + Shift+Tab restarts with --conversation <id>
        cmd_input.focus()
        cmd_input.value = "/model gemini-4-neon-high"
        await pilot.press("enter")
        await _wait_until(
            lambda: "set_model → gemini-4-neon-high" in _stream_text(stream),
            timeout=4.0,
        )
        await pilot.press("shift+tab")
        await _wait_until(lambda: isinstance(app.screen, PermissionModeModal), timeout=4.0)
        assert len(app.screen.query("Button")) == 0
        await pilot.press("2")
        await _wait_until(
            lambda: not isinstance(app.screen, PermissionModeModal)
            and "Auto-edit" in _stream_text(stream)
            and "accept-edits" in _stream_text(stream),
            timeout=4.0,
        )
        assert app.active_session.permission_mode == "accept-edits"
        assert app.active_session.state == AgentState.IDLE
        assert not app.query_one("#turn-status", TurnStatusLine).has_class("visible")
        assert "Agent exited with code 0" not in _stream_text(stream)

        launches = [json.loads(ln) for ln in launch_log.read_text(encoding="utf-8").splitlines()]
        assert len(launches) == 3
        assert "--conversation" in launches[-1] and "aaaa1111-bbbb-2222-cccc-333333333333" in launches[-1]
        assert "--model" in launches[-1] and "gemini-4-neon-high" in launches[-1]
        assert "--mode" in launches[-1] and "accept-edits" in launches[-1]

    assert app.transport.is_running is False


async def test_multiline_prompt_history_at_files_and_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))

    repo = tmp_path / "ux_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "main.py").write_text("print('main')\n", encoding="utf-8")
    (repo / "src" / "utils.py").write_text("def util():\n    pass\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    assert fuzzy_match_files("ut", ["src/main.py", "src/utils.py"]) == ["src/utils.py"]

    flags = tmp_path / "flags"
    flags.mkdir()
    received_file = tmp_path / "received.jsonl"
    fake_claude = tmp_path / "fake_queue_claude.py"
    fake_claude.write_text(
        f'''
import json
import sys
import time
from pathlib import Path

FLAGS = Path({str(flags)!r})
REC = Path({str(received_file)!r})

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

emit({{
    "type": "system",
    "subtype": "init",
    "session_id": "33333333-4444-5555-6666-777777777777",
    "model": "claude-sonnet-5",
    "permissionMode": "default",
}})

turn = 0
for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    if msg.get("type") != "user":
        continue
    turn += 1
    txt = msg["message"]["content"][0]["text"]
    with REC.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"turn": turn, "text": txt}}) + "\\n")
    if turn == 1:
        while not (FLAGS / "release_turn_1").exists():
            time.sleep(0.01)
    emit({{
        "type": "assistant",
        "message": {{"id": f"m{{turn}}", "role": "assistant", "content": [{{"type": "text", "text": f"Ack turn {{turn}}"}}]}},
    }})
    emit({{
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 100,
        "num_turns": turn,
        "result": "Done",
    }})
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_claude)],
        cwd=repo,
    )

    async with app.run_test(size=(128, 38)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        banner = app.query_one("#status-banner", StatusBanner)
        cmd_input = app.query_one("#command-input", CommandInput)

        await _wait_until(lambda: "Session 33333333 ready" in _stream_text(stream), timeout=4.0)

        # Build multiline prompt + @file fuzzy Tab completion
        cmd_input.focus()
        await pilot.press("h", "i")
        await pilot.press("ctrl+j")
        for ch in "check @ut":
            await pilot.press("space" if ch == " " else ch)
        await pilot.pause()

        assert "utils.py" in str(app.query_one("#suggestions").render())
        await pilot.press("tab")
        await pilot.pause()
        assert cmd_input.value == "hi\ncheck @src/utils.py "

        # Submit multiline prompt with Enter
        await pilot.press("enter")
        await _wait_until(lambda: app.active_session.state == AgentState.THINKING, timeout=4.0)

        # Queue second prompt while agent is busy on turn 1
        cmd_input.value = "second queued task"
        await pilot.press("enter")
        await _wait_until(lambda: "Queued (1)" in _stream_text(stream), timeout=4.0)
        assert "q:1" in _banner_text(banner)

        # Release turn 1 -> queued prompt 2 executes automatically
        (flags / "release_turn_1").write_text("1", encoding="utf-8")
        await _wait_until(lambda: "Ack turn 2" in _stream_text(stream), timeout=5.0)
        await _wait_until(lambda: app.active_session.state == AgentState.IDLE, timeout=4.0)

        # Recall history via Up arrow
        await pilot.press("up")
        await pilot.pause()
        assert cmd_input.value == "second queued task"
        await pilot.press("up")
        await pilot.pause()
        assert cmd_input.value == "hi\ncheck @src/utils.py"

    received = [json.loads(ln) for ln in received_file.read_text(encoding="utf-8").splitlines()]
    assert received == [
        {"turn": 1, "text": "hi\ncheck @src/utils.py"},
        {"turn": 2, "text": "second queued task"},
    ]
    persisted = load_prompt_history()
    assert "hi\ncheck @src/utils.py" in persisted
    assert "second queued task" in persisted


async def test_zero_config_launcher_and_sessions_modal(tmp_path: Path) -> None:
    repo = tmp_path / "multi_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Multi\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    fake_script = tmp_path / "fake_claude_multi.py"
    fake_script.write_text(
        '''
import json
import sys

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

emit({
    "type": "system",
    "subtype": "init",
    "session_id": "44444444-1111-2222-3333-444444444444",
    "model": "claude-sonnet-5",
})

for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    if msg.get("type") != "user":
        continue
    txt = msg["message"]["content"][0]["text"]
    emit({
        "type": "assistant",
        "message": {"id": "m1", "role": "assistant", "content": [{"type": "text", "text": f"Echo: {txt}"}]},
    })
    emit({
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 20,
        "num_turns": 1,
        "result": "Done",
    })
''',
        encoding="utf-8",
    )

    app = AgWrapApp(cwd=repo, open_launcher=True)

    async with app.run_test(size=(130, 38)) as pilot:
        await pilot.pause()
        await _wait_until(lambda: isinstance(app.screen, AgentLauncherModal), timeout=4.0)
        assert len(app.screen.query("Button")) == 0

        launcher_list = app.screen.query_one("#launcher-list", ListView)
        items = list(launcher_list.children)
        assert [i.adapter.name for i in items if isinstance(i, LauncherItem)] == ["claude", "agy"]

        # Switch highlight to agy and verify mode list updates to agy modes (auto -> accept-edits)
        launcher_list.index = 1
        await pilot.pause()
        assert "auto" in str(app.screen.query_one("#launcher-config-line").render())
        await pilot.press("p")
        await pilot.pause()
        assert "accept-edits" in str(app.screen.query_one("#launcher-config-line").render())
        await pilot.press("c")
        await pilot.pause()
        assert "-c continue" in str(app.screen.query_one("#launcher-config-line").render())
        await pilot.press("escape")
        await _wait_until(lambda: not isinstance(app.screen, AgentLauncherModal), timeout=4.0)

        # Spawn 2 parallel sessions using fake_script
        s1 = await app.create_session(
            adapter=ADAPTERS["claude"],
            cmd=[sys.executable, str(fake_script)],
            title="claude-one",
        )
        await _wait_until(lambda: s1.transport.is_running, timeout=4.0)

        cmd_input = app.query_one("#command-input", CommandInput)
        stream = app.query_one("#agent-stream", RichLog)

        cmd_input.focus()
        cmd_input.value = "First session prompt"
        await pilot.press("enter")
        await _wait_until(lambda: "Echo: First session prompt" in _stream_text(stream), timeout=4.0)

        s2 = await app.create_session(
            adapter=ADAPTERS["claude"],
            cmd=[sys.executable, str(fake_script)],
            title="claude-two",
        )
        await _wait_until(lambda: s2.transport.is_running, timeout=4.0)
        assert len(app.sessions) == 2
        assert app.active_session is s2

        cmd_input.value = "Second session prompt"
        await pilot.press("enter")
        await _wait_until(lambda: "Echo: Second session prompt" in _stream_text(stream), timeout=4.0)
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

        # Switch back to Session 2 with Alt+2
        await pilot.press("alt+2")
        await _wait_until(lambda: app.active_session is s2, timeout=4.0)

    assert all(not s.transport.is_running for s in app.sessions)


async def test_ascii_smooth_transitions_compositing_and_in_chat_status(tmp_path: Path) -> None:
    thinking = render_ascii_frame(AgentState.THINKING, width=72, height=8, tick=3).plain
    responding = render_ascii_frame(AgentState.RESPONDING, width=72, height=8, tick=3).plain
    writing = render_ascii_frame(AgentState.WRITING, width=72, height=8, tick=3).plain
    executing = render_ascii_frame(AgentState.EXECUTING, width=72, height=8, tick=3).plain
    permission = render_ascii_frame(AgentState.PERMISSION, width=72, height=8, tick=3).plain

    for frame in (thinking, responding, writing, executing, permission):
        assert frame.strip() != ""
    assert len({thinking, responding, writing, executing, permission}) == 5
    for glyph in ("░", "▒"):
        assert glyph not in writing
        assert glyph not in executing

    from_rows = [render_ascii_cells(AgentState.THINKING, y=y, width=60, height=8, tick=2.5) for y in range(8)]
    to_rows = [render_ascii_cells(AgentState.WRITING, y=y, width=60, height=8, tick=2.5) for y in range(8)]
    b0 = [
        render_blended_cells(AgentState.THINKING, AgentState.WRITING, y=y, width=60, height=8, tick=2.5, blend=0.0, intensity=1.0)
        for y in range(8)
    ]
    b1 = [
        render_blended_cells(AgentState.THINKING, AgentState.WRITING, y=y, width=60, height=8, tick=2.5, blend=1.0, intensity=1.0)
        for y in range(8)
    ]
    b_mid = [
        render_blended_cells(AgentState.THINKING, AgentState.WRITING, y=y, width=60, height=8, tick=2.5, blend=0.5, intensity=1.0)
        for y in range(8)
    ]
    assert b0 == from_rows
    assert b1 == to_rows
    assert b_mid != from_rows and b_mid != to_rows

    repo = tmp_path / "status_ws"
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
    "session_id": "55555555-3333-4444-5555-666666666666",
    "model": "claude-sonnet-5",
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
            "id": "m1",
            "role": "assistant",
            "content": [{{
                "type": "tool_use",
                "id": "toolu_1",
                "name": "Write",
                "input": {{"file_path": "demo.py", "content": "x = 1\\n"}},
            }}],
        }},
    }})
    wait_flag("go_cmd")
    emit({{
        "type": "assistant",
        "message": {{
            "id": "m1b",
            "role": "assistant",
            "content": [{{
                "type": "tool_use",
                "id": "toolu_2",
                "name": "Bash",
                "input": {{"command": "pytest -q"}},
            }}],
        }},
    }})
    wait_flag("go_resp")
    emit({{
        "type": "assistant",
        "message": {{"id": "m2", "role": "assistant", "content": [{{"type": "text", "text": "Implemented demo.py"}}]}},
    }})
    wait_flag("go_done")
    emit({{
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 200,
        "num_turns": 1,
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

    async with app.run_test(size=(128, 36)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        turn_status = app.query_one("#turn-status", TurnStatusLine)
        cmd_input = app.query_one("#command-input", CommandInput)

        await _wait_until(lambda: "Session 55555555 ready" in _stream_text(stream), timeout=4.0)
        assert OBSIDIAN_THEME.primary == "#a78bfa"
        assert app.native_ansi_color is True
        assert app.screen.rich_style.bgcolor is not None and app.screen.rich_style.bgcolor.is_default
        assert stream.rich_style.bgcolor is not None and stream.rich_style.bgcolor.is_default

        # Wrapper status/tool messages are visibly greyed out & dimmed
        note_entry = app.active_session.entries[-1]
        assert hasattr(note_entry, "spans") and note_entry.spans
        assert any("dim" in str(sp.style) and "#71717a" in str(sp.style) for sp in note_entry.spans)

        md_console = Console(width=80, color_system="truecolor", force_terminal=True)
        md_render = render_assistant_markdown("Use `foo()`\n\n```python\nx = 1\n```")
        for seg in md_console.render(md_render):
            bg = seg.style.bgcolor if seg.style else None
            assert bg is None or bg.is_default, f"Unexpected markdown background {bg!r} on {seg.text!r}"

        # Verify smooth fade-in, crossfade, fade-out, and foreground quiet-zone preservation
        stream.clear()
        stream.write("Hello clean foreground text")
        stream.set_agent_state(AgentState.THINKING)
        assert 0.0 < stream.intensity < 1.0
        for _ in range(12):
            stream._advance_frame()
        assert stream.intensity == pytest.approx(1.0)
        assert stream.render_line(0).text.startswith("Hello clean foreground text  ")
        assert any(stream.render_line(y).text.strip() != "" for y in range(2, 12))

        stream.set_agent_state(AgentState.WRITING)
        assert stream.blend == 0.0
        for _ in range(14):
            stream._advance_frame()
        assert stream.blend == pytest.approx(1.0)

        stream.set_agent_state(AgentState.IDLE)
        assert stream.is_dissolving is True
        for _ in range(20):
            if not stream.is_animating:
                break
            stream._advance_frame()
        assert stream.intensity == 0.0
        assert stream.is_animating is False

        # Verify hairline 1x1 scrollbar & native default background everywhere on scrollable screen
        for i in range(40):
            stream.write(f"Scrollable line {i}")
        await pilot.pause()
        assert stream.styles.scrollbar_size_vertical == 1
        assert stream.vertical_scrollbar.size.width == 1
        strips = app.screen._compositor.render_strips(app.screen.size)
        assert any("┃" in seg.text for strip in strips for seg in strip)
        for strip in strips:
            for seg in strip:
                bg = seg.style.bgcolor if seg.style else None
                assert bg is None or bg.is_default, f"Unexpected solid background {bg!r} on {seg.text!r}"
        stream.clear()
        stream.scroll_home(animate=False)
        await pilot.pause()

        # Send prompt -> explicit French in-chat status & TurnStatusLine appear immediately
        cmd_input.focus()
        cmd_input.value = "Build demo.py"
        await pilot.press("enter")

        await _wait_until(
            lambda: "Thinking…" in _stream_text(stream) and turn_status.has_class("visible"),
            timeout=4.0,
        )
        (flags / "go_tool").write_text("1", encoding="utf-8")
        await _wait_until(
            lambda: "Write · Write" in _stream_text(stream)
            and "Writing · Write" in str(turn_status.render()),
            timeout=4.0,
        )
        (flags / "go_cmd").write_text("1", encoding="utf-8")
        await _wait_until(
            lambda: "Running · Bash" in str(turn_status.render())
            and app.active_session.state == AgentState.EXECUTING,
            timeout=4.0,
        )
        (flags / "go_resp").write_text("1", encoding="utf-8")
        await _wait_until(
            lambda: "Responding…" in _stream_text(stream)
            and "Implemented demo.py" in _stream_text(stream)
            and "Responding…" in str(turn_status.render()),
            timeout=4.0,
        )
        (flags / "go_done").write_text("1", encoding="utf-8")
        await _wait_until(
            lambda: "✓ Done" in _stream_text(stream) and not turn_status.has_class("visible"),
            timeout=4.0,
        )

    assert app.transport.is_running is False


def test_usage_card_json_and_text_parsing() -> None:
    json_payload = {
        "quotas": [
            {"display_name": "Gemini 4 Hydrogen", "remaining_fraction": 0.97, "reset_in_seconds": 3600},
            {"display_name": "Gemini 4 Neon", "remaining_fraction": 0.42, "reset_time": "2h"},
            {"display_name": "Legacy Model", "remaining_fraction": 0.0, "disabled": True},
        ]
    }
    panel_json = render_usage_card(
        title="Quotas & Usage",
        data=json_payload,
        session_model="gemini-4-hydrogen-medium",
        context_pct=18,
        stats_label="12.4k tok · 140ms",
        tool_count=3,
    )
    buf = io.StringIO()
    Console(file=buf, width=90, force_terminal=False, no_color=True).print(panel_json)
    rendered_json = buf.getvalue()
    assert "Quotas & Usage" in rendered_json
    assert "Gemini 4 Hydrogen" in rendered_json
    assert "97%" in rendered_json
    assert "Gemini 4 Neon" in rendered_json
    assert "42%" in rendered_json
    assert "━" in rendered_json
    assert "gemini-4-hydrogen-medium" in rendered_json
    assert "18%" in rendered_json

    raw_fallback = (
        "Session limit: 85% remaining (resets in 3h)\n"
        "Weekly cap: 35% used (resets Fri)\n"
    )
    panel_text = render_usage_card(title="Claude Usage", raw_text=raw_fallback)
    buf2 = io.StringIO()
    Console(file=buf2, width=90, force_terminal=False, no_color=True).print(panel_text)
    rendered_text = buf2.getvalue()
    assert "Claude Usage" in rendered_text
    assert "85%" in rendered_text
    assert "65%" in rendered_text
    assert "━" in rendered_text


async def test_diff_drawer_manual_open_stays_open_on_clean_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))

    repo = tmp_path / "clean_repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Clean Repo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    fake_claude = tmp_path / "fake_idle_claude.py"
    fake_claude.write_text(
        '''
import json
import sys

sys.stdout.write(json.dumps({
    "type": "system",
    "subtype": "init",
    "session_id": "44444444-5555-6666-7777-888888888888",
    "model": "claude-sonnet-5",
    "permissionMode": "default",
}) + "\\n")
sys.stdout.flush()
for _ in sys.stdin:
    pass
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_claude)],
        cwd=repo,
    )

    async with app.run_test(size=(128, 38)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        diff_pane = app.query_one("#diff-pane", DiffExplorerPane)
        await _wait_until(lambda: "Session 44444444 ready" in _stream_text(stream), timeout=4.0)

        assert diff_pane.has_class("hidden")

        # User manually opens diff drawer on a clean repository via Ctrl+D
        await pilot.press("ctrl+d")
        await pilot.pause()
        assert not diff_pane.has_class("hidden")

        # Repeated periodic git refreshes on clean repo must NOT auto-close the pinned drawer
        await app.refresh_git_state(force=True)
        await pilot.pause()
        await app.refresh_git_state(force=True)
        await pilot.pause()
        assert not diff_pane.has_class("hidden")

        # Pressing Ctrl+D again explicitly closes it
        await pilot.press("ctrl+d")
        await pilot.pause()
        assert diff_pane.has_class("hidden")

        # When agent introduces a diff drawer opens; once diffs clear, drawer auto-closes
        temp_file = repo / "temp.txt"
        temp_file.write_text("hi\n", encoding="utf-8")
        await app.refresh_git_state(force=True, from_agent=True)
        await pilot.pause()
        assert not diff_pane.has_class("hidden")

        temp_file.unlink()
        await app.refresh_git_state(force=True, from_agent=True)
        await pilot.pause()
        assert diff_pane.has_class("hidden")

        # Even if pinned open while clean, an agent turn finishing with 0 diffs closes it cleanly
        await pilot.press("ctrl+d")
        await pilot.pause()
        assert not diff_pane.has_class("hidden")
        await app.refresh_git_state(force=True, from_agent=True)
        await pilot.pause()
        assert diff_pane.has_class("hidden")


async def test_resume_conversation_modal_claude_and_agy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    claude_cfg = tmp_path / "claude_cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_cfg))

    repo = tmp_path / "resume_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Resume WS\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    # 1) Seed a native Claude Code JSONL transcript under CLAUDE_CONFIG_DIR/projects/<slug>
    claude_sid = "11111111-2222-3333-4444-555555555555"
    proj_dir = claude_cfg / "projects" / encode_claude_project_dir(repo)
    proj_dir.mkdir(parents=True)
    (proj_dir / f"{claude_sid}.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"type": "summary", "summary": "Fix auth middleware", "sessionId": claude_sid}),
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": claude_sid,
                        "cwd": str(repo),
                        "gitBranch": "feat/auth",
                        "timestamp": "2026-12-10T10:00:00Z",
                        "message": {"role": "user", "content": "Audit JWT verification"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "sessionId": claude_sid,
                        "timestamp": "2026-12-10T10:00:05Z",
                        "message": {
                            "model": "claude-sonnet-5",
                            "content": [{"type": "text", "text": "Fixed token expiry check in middleware.py"}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # 2) Seed fake agy supporting `conversations list --json` and an out-of-workspace snapshot
    fake_agy = tmp_path / "fake_agy_hist.py"
    fake_agy.write_text(
        f'''
import json
import sys

args = sys.argv[1:]
if args == ["conversations", "list", "--json"]:
    print(json.dumps([{{
        "id": "99999999-aaaa-bbbb-cccc-dddddddddddd",
        "name": "Refactor agy transport",
        "cwd": {str(repo)!r},
        "last_active": "2026-12-10T09:50:00Z",
        "steps": 4,
    }}]))
    sys.exit(0)
''',
        encoding="utf-8",
    )

    other_ws = tmp_path / "other_ws"
    other_ws.mkdir()
    record_conversation_snapshot(
        "88888888-7777-6666-5555-444444444444",
        "claude",
        other_ws,
        title="Other project task",
        preview=[PreviewTurn("user", "Inspect other repo")],
        turns=1,
    )

    ws_items = await discover_conversations(
        repo,
        agy_base_cmd=[sys.executable, str(fake_agy)],
        include_all_workspaces=False,
    )
    ws_ids = {c.id for c in ws_items}
    assert claude_sid in ws_ids
    assert "99999999-aaaa-bbbb-cccc-dddddddddddd" in ws_ids
    assert "88888888-7777-6666-5555-444444444444" not in ws_ids

    claude_item = next(c for c in ws_items if c.id == claude_sid)
    assert claude_item.title == "Fix auth middleware"
    assert claude_item.git_branch == "feat/auth"
    assert len(claude_item.preview) == 2

    all_items = await discover_conversations(
        repo,
        agy_base_cmd=[sys.executable, str(fake_agy)],
        include_all_workspaces=True,
    )
    assert "88888888-7777-6666-5555-444444444444" in {c.id for c in all_items}

    # 3) E2E UI test: Ctrl+R opens ResumeConversationModal, previews, filters, resumes, & 'o' opens new tab
    launch_log = tmp_path / "resume_launches.jsonl"
    fake_claude = tmp_path / "fake_resume_claude.py"
    fake_claude.write_text(
        f'''
import json
import sys
from pathlib import Path

LOG = Path({str(launch_log)!r})
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")

sid = "00000000-0000-0000-0000-000000000001"
if "--resume" in sys.argv:
    idx = sys.argv.index("--resume")
    if idx + 1 < len(sys.argv):
        sid = sys.argv[idx + 1]

sys.stdout.write(json.dumps({{
    "type": "system",
    "subtype": "init",
    "session_id": sid,
    "model": "claude-sonnet-5",
    "permissionMode": "default",
}}) + "\\n")
sys.stdout.flush()
for _ in sys.stdin:
    pass
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_claude)],
        cwd=repo,
    )

    async with app.run_test(size=(128, 38)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        cmd_input = app.query_one("#command-input", CommandInput)
        await _wait_until(lambda: "Session 00000000 ready" in _stream_text(stream), timeout=4.0)

        await pilot.press("ctrl+r")
        await _wait_until(lambda: isinstance(app.screen, ResumeConversationModal), timeout=4.0)
        assert len(app.screen.query("Button")) == 0

        await _wait_until(
            lambda: isinstance(app.screen, ResumeConversationModal)
            and any(
                isinstance(it, ResumeConversationItem) and it.conversation.id == claude_sid
                for it in app.screen.query_one("#resume-list", ListView).children
            )
            and "Fixed token expiry check" in _stream_text(app.screen.query_one("#resume-preview", RichLog)),
            timeout=4.0,
        )

        # Inline filter with '/' and Esc back to list without closing modal
        await pilot.press("slash")
        await pilot.pause()
        flt = app.screen.query_one("#resume-filter", Input)
        assert flt.has_class("visible") and flt.has_focus
        for ch in "auth":
            await pilot.press(ch)
        await _wait_until(
            lambda: "1 conversation(s)" in str(app.screen.query_one("#resume-subtitle").render()),
            timeout=4.0,
        )
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, ResumeConversationModal)

        # Press Enter to resume inside active session + show muted recap
        await pilot.press("enter")
        await _wait_until(
            lambda: not isinstance(app.screen, ResumeConversationModal)
            and "Recent exchange preview" in _stream_text(stream)
            and "Audit JWT verification" in _stream_text(stream),
            timeout=4.0,
        )
        assert app.active_session.state == AgentState.IDLE
        launches = [json.loads(ln) for ln in launch_log.read_text(encoding="utf-8").splitlines()]
        assert len(launches) == 2
        assert "--resume" in launches[-1] and claude_sid in launches[-1]

        # Open via `:resume` without argument and press 'o' to open in a new parallel tab
        cmd_input.focus()
        cmd_input.value = ":resume"
        await pilot.press("enter")
        await _wait_until(
            lambda: isinstance(app.screen, ResumeConversationModal)
            and any(
                isinstance(it, ResumeConversationItem)
                for it in app.screen.query_one("#resume-list", ListView).children
            ),
            timeout=4.0,
        )
        await pilot.press("o")
        await _wait_until(
            lambda: not isinstance(app.screen, ResumeConversationModal) and len(app.sessions) == 2,
            timeout=4.0,
        )


async def test_ascii_screensaver_scenes_toggle_and_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))

    # 1) Verify all 4 scenes produce distinct non-empty transparent frames without block chars
    frames = []
    buf_console = Console(width=84, color_system="truecolor", force_terminal=True)
    for scene in SCREENSAVER_SCENES:
        txt = render_screensaver_frame(scene, width=84, height=24, tick=3.5, clock_str="14:32")
        plain = txt.plain
        assert plain.strip() != ""
        assert "14:32" in plain
        assert "░" not in plain and "▒" not in plain
        for seg in buf_console.render(txt):
            bg = seg.style.bgcolor if seg.style else None
            assert bg is None or bg.is_default, f"Unexpected solid bg in scene {scene}: {bg!r}"
        frames.append(plain)
    assert len(set(frames)) == len(SCREENSAVER_SCENES) == 8

    repo = tmp_path / "saver_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Saver WS\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    fake_claude = tmp_path / "fake_saver_claude.py"
    fake_claude.write_text(
        '''
import json
import sys

sys.stdout.write(json.dumps({
    "type": "system",
    "subtype": "init",
    "session_id": "77777777-1111-2222-3333-444444444444",
    "model": "claude-sonnet-5",
    "permissionMode": "default",
}) + "\\n")
sys.stdout.flush()
for _ in sys.stdin:
    pass
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_claude)],
        cwd=repo,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        cmd_input = app.query_one("#command-input", CommandInput)
        await _wait_until(lambda: "Session 77777777 ready" in _stream_text(stream), timeout=4.0)

        # Manual launch via `:screensaver`
        cmd_input.focus()
        cmd_input.value = ":screensaver"
        await pilot.press("enter")
        await _wait_until(lambda: isinstance(app.screen, AsciiScreensaverModal), timeout=4.0)
        assert len(app.screen.query("Button")) == 0

        # Compositor strips on AsciiScreensaverModal keep native default background everywhere
        for strip in app.screen._compositor.render_strips(app.screen.size):
            for seg in strip:
                bg = seg.style.bgcolor if seg.style else None
                assert bg is None or bg.is_default, f"Unexpected solid bg in screensaver modal: {bg!r}"

        # Space switches scene; any other key wakes cleanly without leaking text
        await pilot.press("space")
        await pilot.pause()
        assert app.screen._scene == "aurora"

        await pilot.press("escape")
        await _wait_until(lambda: not isinstance(app.screen, AsciiScreensaverModal), timeout=4.0)
        assert load_settings()["screensaver_scene"] == "aurora"

        # Idle timeout triggers AsciiScreensaverModal automatically
        app._last_activity_at -= 200.0
        app._check_screensaver_idle()
        await _wait_until(lambda: isinstance(app.screen, AsciiScreensaverModal), timeout=4.0)

        # Pressing 'd' disables screensaver persistently and prevents idle re-launch
        await pilot.press("d")
        await _wait_until(lambda: not isinstance(app.screen, AsciiScreensaverModal), timeout=4.0)
        assert app._screensaver_enabled is False
        assert load_settings()["screensaver_enabled"] is False

        app._last_activity_at -= 200.0
        app._check_screensaver_idle()
        await pilot.pause()
        assert not isinstance(app.screen, AsciiScreensaverModal)

        # `:screensaver on` and `:screensaver 45` re-enable and persist timeout
        cmd_input.focus()
        cmd_input.value = ":screensaver on"
        await pilot.press("enter")
        await _wait_until(lambda: app._screensaver_enabled is True, timeout=4.0)
        assert load_settings()["screensaver_enabled"] is True

        cmd_input.value = ":screensaver 45"
        await pilot.press("enter")
        await _wait_until(lambda: app._screensaver_timeout == 45, timeout=4.0)
        assert load_settings()["screensaver_timeout"] == 45


async def test_diff_view_never_duplicates_on_refresh_or_concurrent_renders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))

    repo = tmp_path / "diff_dedup_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    (repo / "b.py").write_text("b = 1\n", encoding="utf-8")
    _git(repo, "add", "a.py", "b.py")
    _git(repo, "commit", "-m", "init")

    (repo / "a.py").write_text("a = 1\na2 = 2\n", encoding="utf-8")
    (repo / "b.py").write_text("b = 1\nb2 = 2\n", encoding="utf-8")

    fake_claude = tmp_path / "fake_diff_claude.py"
    fake_claude.write_text(
        '''
import json
import sys

sys.stdout.write(json.dumps({
    "type": "system",
    "subtype": "init",
    "session_id": "88888888-1111-2222-3333-444444444444",
    "model": "claude-sonnet-5",
    "permissionMode": "default",
}) + "\\n")
sys.stdout.flush()
for _ in sys.stdin:
    pass
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_claude)],
        cwd=repo,
        screensaver_enabled=False,
    )

    async with app.run_test(size=(128, 36)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        file_list = app.query_one("#file-list", ListView)
        diff_view = app.query_one("#diff-view", RichLog)
        await _wait_until(lambda: "Session 88888888 ready" in _stream_text(stream), timeout=4.0)
        await _wait_until(lambda: "diff --git a/a.py b/a.py" in _stream_text(diff_view), timeout=4.0)
        assert _stream_text(diff_view).count("diff --git a/a.py b/a.py") == 1

        # Refresh after modifying selected a.py must display its diff exactly once
        (repo / "a.py").write_text("a = 1\na2 = 2\na3 = 3\n", encoding="utf-8")
        await app.refresh_git_state(force=True)
        await pilot.pause(0.2)
        text = _stream_text(diff_view)
        assert text.count("diff --git a/a.py b/a.py") == 1
        assert text.count("+a3 = 3") == 1

        # Navigate to b.py, modify b.py, refresh -> b.py stays selected & rendered once
        file_list.focus()
        await pilot.press("down")
        await _wait_until(lambda: app._selected_path == "b.py", timeout=4.0)
        await _wait_until(lambda: "diff --git a/b.py b/b.py" in _stream_text(diff_view), timeout=4.0)

        (repo / "b.py").write_text("b = 1\nb2 = 2\nb3 = 3\n", encoding="utf-8")
        await app.refresh_git_state(force=True)
        await pilot.pause(0.2)
        text = _stream_text(diff_view)
        assert app._selected_path == "b.py"
        assert text.count("diff --git a/b.py b/b.py") == 1
        assert text.count("+b3 = 3") == 1

        file_a = next(f for f in app._repo_state.files if f.path == "a.py")
        file_b = next(f for f in app._repo_state.files if f.path == "b.py")

        # Concurrent _render_selected_diff calls on the same file never duplicate content
        await asyncio.gather(
            app._render_selected_diff(file_a),
            app._render_selected_diff(file_a),
        )
        await pilot.pause()
        text = _stream_text(diff_view)
        assert text.count("diff --git a/a.py b/a.py") == 1

        # Out-of-order async completion discards stale slow diff cleanly
        real_get_file_diff = get_file_diff

        async def _slow_a_diff(cwd: Path, change):
            if change.path == "a.py":
                await asyncio.sleep(0.12)
            return await real_get_file_diff(cwd, change)

        monkeypatch.setattr("agwrap.ui.app.get_file_diff", _slow_a_diff)

        t_a = asyncio.create_task(app._render_selected_diff(file_a))
        await asyncio.sleep(0.02)
        await app._render_selected_diff(file_b)
        await t_a
        await pilot.pause()
        text = _stream_text(diff_view)
        assert text.count("diff --git a/b.py b/b.py") == 1
        assert "diff --git a/a.py b/a.py" not in text

        # Slow render superseded by clean-tree (None) cannot overwrite the empty state
        t_a2 = asyncio.create_task(app._render_selected_diff(file_a))
        await asyncio.sleep(0.02)
        await app._render_selected_diff(None)
        await t_a2
        await pilot.pause()
        text = _stream_text(diff_view)
        assert "No modified or untracked files." in text
        assert "diff --git a/a.py b/a.py" not in text


async def test_sessions_rename_done_and_history_manage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    claude_cfg = tmp_path / "claude_cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_cfg))

    repo = tmp_path / "hist_manage_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# History Manage\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    native_id = "aaaa1111-2222-3333-4444-555555555555"
    slug_dir = claude_cfg / "projects" / encode_claude_project_dir(repo)
    slug_dir.mkdir(parents=True, exist_ok=True)
    native_jsonl = slug_dir / f"{native_id}.jsonl"
    native_jsonl.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": native_id,
                        "cwd": str(repo),
                        "timestamp": "2026-12-01T10:00:00Z",
                        "message": {"role": "user", "content": "Native initial task"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "sessionId": native_id,
                        "cwd": str(repo),
                        "timestamp": "2026-12-01T10:01:00Z",
                        "message": {
                            "role": "assistant",
                            "model": "claude-sonnet-5",
                            "content": [{"type": "text", "text": "Native reply"}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    fake_claude = tmp_path / "fake_hist_claude.py"
    fake_claude.write_text(
        '''
import json
import sys

sys.stdout.write(json.dumps({
    "type": "system",
    "subtype": "init",
    "session_id": "99999999-1111-2222-3333-444444444444",
    "model": "claude-sonnet-5",
    "permissionMode": "default",
}) + "\\n")
sys.stdout.flush()
for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    if msg.get("type") == "user":
        sys.stdout.write(json.dumps({
            "type": "assistant",
            "message": {"id": "m1", "role": "assistant", "content": [{"type": "text", "text": "OK"}]},
        }) + "\\n")
        sys.stdout.write(json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "duration_ms": 50,
            "num_turns": 1,
            "result": "OK",
        }) + "\\n")
        sys.stdout.flush()
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_claude)],
        cwd=repo,
        screensaver_enabled=False,
    )

    async with app.run_test(size=(128, 38)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        banner = app.query_one("#status-banner", StatusBanner)
        cmd_input = app.query_one("#command-input", CommandInput)
        await _wait_until(lambda: "Session 99999999 ready" in _stream_text(stream), timeout=4.0)

        sess = app.active_session
        assert sess is not None

        # Open SessionsModal -> rename with 'r' (ensure typing 'x' does not close session) & mark done with 'm'
        await pilot.press("ctrl+s")
        await _wait_until(lambda: isinstance(app.screen, SessionsModal), timeout=4.0)
        assert len(app.screen.query("Button")) == 0

        await pilot.press("r")
        await pilot.pause()
        rename_inp = app.screen.query_one("#sessions-rename", Input)
        assert rename_inp.has_class("visible") and rename_inp.has_focus

        await pilot.press("x")
        assert isinstance(app.screen, SessionsModal)
        rename_inp.value = "AuthFix"
        await pilot.press("enter")
        await _wait_until(lambda: sess.title == "AuthFix", timeout=4.0)
        assert "AuthFix" in _banner_text(banner)

        await pilot.press("m")
        await _wait_until(lambda: sess.done is True, timeout=4.0)
        assert "✓" in _banner_text(banner)

        await pilot.press("escape")
        await _wait_until(lambda: not isinstance(app.screen, SessionsModal), timeout=4.0)

        # Wrapper commands :done and :rename
        cmd_input.focus()
        cmd_input.value = ":done"
        await pilot.press("enter")
        await _wait_until(lambda: sess.done is False, timeout=4.0)

        cmd_input.value = ":rename SprintTwo"
        await pilot.press("enter")
        await _wait_until(lambda: sess.title == "SprintTwo", timeout=4.0)

        # Verify persisted into discover_conversations
        convs = await discover_conversations(repo)
        assert any(c.id.startswith("99999999") and c.title == "SprintTwo" for c in convs)
        assert any(c.id == native_id for c in convs)

        # Manage history in ResumeConversationModal: rename ('e'), done ('m'), hide ('h'), two-step delete ('d','d')
        await pilot.press("ctrl+r")
        await _wait_until(lambda: isinstance(app.screen, ResumeConversationModal), timeout=4.0)
        resume_list = app.screen.query_one("#resume-list", ListView)
        await _wait_until(lambda: len(list(resume_list.children)) == 2, timeout=4.0)

        # Move selection to native conversation
        if app.screen._highlighted_conversation().id != native_id:
            await pilot.press("down")
            await _wait_until(
                lambda: app.screen._highlighted_conversation() is not None
                and app.screen._highlighted_conversation().id == native_id,
                timeout=4.0,
            )

        await pilot.press("e")
        await pilot.pause()
        res_rename = app.screen.query_one("#resume-rename", Input)
        assert res_rename.has_class("visible") and res_rename.has_focus
        await pilot.press("d")  # Must NOT arm delete while rename input has focus
        assert app.screen._pending_delete_key is None
        res_rename.value = "NativeRenamed"
        await pilot.press("enter")
        await _wait_until(
            lambda: any(c.id == native_id and c.title == "NativeRenamed" for c in app.screen._all_items),
            timeout=4.0,
        )

        # Toggle done with 'm' and filter hidden with 'h'
        await pilot.press("m")
        await _wait_until(
            lambda: any(c.id == native_id and c.done for c in app.screen._all_items),
            timeout=4.0,
        )
        await pilot.press("h")
        await _wait_until(lambda: len(list(resume_list.children)) == 1, timeout=4.0)
        await pilot.press("h")
        await _wait_until(lambda: len(list(resume_list.children)) == 2, timeout=4.0)

        # Ensure native_id highlighted before deleting
        if app.screen._highlighted_conversation().id != native_id:
            await pilot.press("down")
            await _wait_until(
                lambda: app.screen._highlighted_conversation() is not None
                and app.screen._highlighted_conversation().id == native_id,
                timeout=4.0,
            )

        # Two-step delete: first press arms confirmation, second deletes disk + index
        await pilot.press("d")
        await pilot.pause()
        assert "Press 'd' again" in str(app.screen.query_one("#resume-subtitle").render())
        assert native_jsonl.exists()

        await pilot.press("d")
        await _wait_until(lambda: not native_jsonl.exists(), timeout=4.0)
        await _wait_until(lambda: len(list(resume_list.children)) == 1, timeout=4.0)
        after_convs = await discover_conversations(repo)
        assert not any(c.id == native_id for c in after_convs)


async def test_git_worktree_session_isolation_and_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))

    repo = tmp_path / "wt_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Worktree Demo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    fake_claude = tmp_path / "fake_wt_claude.py"
    fake_claude.write_text(
        '''
import json
import sys

sys.stdout.write(json.dumps({
    "type": "system",
    "subtype": "init",
    "session_id": "bbbb1111-2222-3333-4444-555555555555",
    "model": "claude-sonnet-5",
    "permissionMode": "default",
}) + "\\n")
sys.stdout.flush()
for _ in sys.stdin:
    pass
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_claude)],
        cwd=repo,
        screensaver_enabled=False,
    )

    async with app.run_test(size=(128, 38)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        file_list = app.query_one("#file-list", ListView)
        diff_view = app.query_one("#diff-view", RichLog)
        cmd_input = app.query_one("#command-input", CommandInput)
        await _wait_until(lambda: "Session bbbb1111 ready" in _stream_text(stream), timeout=4.0)
        s_main = app.active_session
        assert s_main is not None

        # Verify 'w' worktree toggle in AgentLauncherModal
        await pilot.press("ctrl+n")
        await _wait_until(lambda: isinstance(app.screen, AgentLauncherModal), timeout=4.0)
        await pilot.press("w")
        await pilot.pause()
        assert "isolated worktree" in str(app.screen.query_one("#launcher-config-line").render())
        await pilot.press("escape")
        await _wait_until(lambda: not isinstance(app.screen, AgentLauncherModal), timeout=4.0)

        # Spawn isolated worktree session
        s_wt = await app.create_session(
            adapter=ADAPTERS["claude"],
            cmd=[sys.executable, str(fake_claude)],
            title="wt-feat",
            use_worktree=True,
        )
        await _wait_until(lambda: s_wt.transport.is_running, timeout=4.0)
        assert s_wt.worktree_path is not None
        assert s_wt.worktree_path != repo
        assert s_wt.worktree_branch is not None and s_wt.worktree_branch.startswith("agwrap/")
        wt_path = s_wt.worktree_path

        # Editing in worktree keeps main repo 100% clean while diff scopes to active worktree session
        (wt_path / "feature.py").write_text("VALUE = 42\n", encoding="utf-8")
        await app.refresh_git_state(force=True)
        await pilot.pause(0.2)
        assert len((await get_repo_state(repo)).files) == 0
        assert any(isinstance(i, FileChangeItem) and i.change.path == "feature.py" for i in file_list.children)
        assert "VALUE = 42" in _stream_text(diff_view)

        # Switching back to main session clears diff drawer to main repo state
        await app.switch_session(s_main.id)
        await pilot.pause(0.2)
        assert len(list(file_list.children)) == 0

        # Switching back to worktree session restores worktree diff
        await app.switch_session(s_wt.id)
        await pilot.pause(0.2)
        assert any(isinstance(i, FileChangeItem) and i.change.path == "feature.py" for i in file_list.children)

        # Commit in worktree and merge cleanly via :worktree merge
        _git(wt_path, "add", "feature.py")
        _git(wt_path, "commit", "-m", "feat: add feature")
        await app.refresh_git_state(force=True)
        cmd_input.focus()
        cmd_input.value = ":worktree merge"
        await pilot.press("enter")
        await _wait_until(lambda: (repo / "feature.py").exists(), timeout=4.0)
        assert "VALUE = 42" in (repo / "feature.py").read_text(encoding="utf-8")

        # Closing clean worktree session automatically cleans up its worktree checkout
        await app._close_session_by_id(s_wt.id)
        await pilot.pause()
        assert not wt_path.exists()


async def test_diff_hunk_stage_revert_and_inline_review_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))

    repo = tmp_path / "hunk_ws"
    repo.mkdir()
    _init_git_repo(repo)
    orig_lines = [f"line {i}" for i in range(1, 25)]
    demo = repo / "hunk_demo.py"
    demo.write_text("\n".join(orig_lines) + "\n", encoding="utf-8")
    _git(repo, "add", "hunk_demo.py")
    _git(repo, "commit", "-m", "init")

    # Verify blank separator lines do not render fake line-number gutters
    sep_diff = (
        "=== [UNSTAGED WORKTREE] ===\n"
        "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n\n"
        "=== [STAGED INDEX] ===\n"
        "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+c"
    )
    sep_rendered, sep_hunks = render_diff_with_hunks(sep_diff, active_hunk_idx=0, commented_hunks={1})
    assert len(sep_hunks) == 2
    assert "◈ review" in sep_rendered.plain
    assert "▸ @@" in sep_rendered.plain
    for rline in sep_rendered.plain.splitlines():
        if rline == "":
            assert "│" not in rline

    # Create 2 separated hunks in hunk_demo.py and test stage_hunk / revert_hunk / staged-only unstage
    mod_lines = list(orig_lines)
    mod_lines[1] = "line 2 edited"
    mod_lines[21] = "line 22 edited"
    demo.write_text("\n".join(mod_lines) + "\n", encoding="utf-8")

    st1 = await get_repo_state(repo)
    ch1 = st1.files[0]
    _, hunks1 = await get_file_diff(repo, ch1)
    assert len(hunks1) == 2

    ok_stage, _ = await stage_hunk(repo, ch1, hunks1[0])
    assert ok_stage
    st2 = await get_repo_state(repo)
    ch2 = st2.files[0]
    assert ch2.staged and ch2.unstaged

    _, hunks2 = await get_file_diff(repo, ch2)
    unstaged_hunk = next(h for h in hunks2 if h.section == "unstaged")
    ok_rev, _ = await revert_hunk(repo, ch2, unstaged_hunk)
    assert ok_rev
    after_rev_text = demo.read_text(encoding="utf-8")
    assert "line 2 edited" in after_rev_text
    assert "line 22 edited" not in after_rev_text

    # Staged-only file unstage via stage_hunk
    st3 = await get_repo_state(repo)
    ch3 = st3.files[0]
    assert ch3.staged and not ch3.unstaged
    _, hunks3 = await get_file_diff(repo, ch3)
    assert len(hunks3) == 1 and hunks3[0].section == "staged"
    ok_unstage, _ = await stage_hunk(repo, ch3, hunks3[0])
    assert ok_unstage
    st4 = await get_repo_state(repo)
    assert st4.files[0].unstaged and not st4.files[0].staged

    # Restore both unstaged edits and test DiffCommentModal queueing + immediate send
    demo.write_text("\n".join(mod_lines) + "\n", encoding="utf-8")
    prompts_log = tmp_path / "prompts.json"
    fake_claude = tmp_path / "fake_comment_claude.py"
    fake_claude.write_text(
        f'''
import json
import sys
from pathlib import Path

LOG = Path({str(prompts_log)!r})
captured = []

sys.stdout.write(json.dumps({{
    "type": "system",
    "subtype": "init",
    "session_id": "cccc1111-2222-3333-4444-555555555555",
    "model": "claude-sonnet-5",
    "permissionMode": "default",
}}) + "\\n")
sys.stdout.flush()

for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    if msg.get("type") == "user":
        captured.append(msg["message"]["content"][0]["text"])
        LOG.write_text(json.dumps(captured), encoding="utf-8")
        sys.stdout.write(json.dumps({{
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "duration_ms": 50,
            "num_turns": 1,
            "result": "Reviewed",
        }}) + "\\n")
        sys.stdout.flush()
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_claude)],
        cwd=repo,
        screensaver_enabled=False,
    )

    async with app.run_test(size=(128, 38)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        diff_view = app.query_one("#diff-view", RichLog)
        diff_meta = app.query_one("#diff-meta", Static)
        await _wait_until(lambda: "Session cccc1111 ready" in _stream_text(stream), timeout=4.0)
        await _wait_until(lambda: "diff --git a/hunk_demo.py" in _stream_text(diff_view), timeout=4.0)

        diff_view.focus()
        await pilot.press("c")
        await _wait_until(lambda: isinstance(app.screen, DiffCommentModal), timeout=4.0)
        assert len(app.screen.query("Button")) == 0
        app.screen.query_one("#comment-input", CommandInput).value = "Rename top line"
        await pilot.press("ctrl+a")
        await _wait_until(lambda: not isinstance(app.screen, DiffCommentModal), timeout=4.0)
        await pilot.pause()

        assert "◈ 1 review" in str(diff_meta.render())
        assert "◈ review" in _stream_text(diff_view)

        await pilot.press("n")
        await pilot.press("c")
        await _wait_until(lambda: isinstance(app.screen, DiffCommentModal), timeout=4.0)
        app.screen.query_one("#comment-input", CommandInput).value = "Refactor bottom line\nAdd docstring"
        await pilot.press("enter")
        await _wait_until(lambda: not isinstance(app.screen, DiffCommentModal), timeout=4.0)

        await _wait_until(lambda: prompts_log.exists(), timeout=4.0)
        sent = json.loads(prompts_log.read_text(encoding="utf-8"))[-1]
        assert "hunk_demo.py" in sent
        assert "Rename top line" in sent
        assert "Refactor bottom line\nAdd docstring" in sent
        assert "```diff" not in sent
        assert "◈ 1 review" not in str(diff_meta.render())


async def test_context_gauge_notifications_and_all_screensavers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agwrap.events import ContextUsageEvent, PermissionRequestEvent

    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))

    # 1) OSC 9 & OSC 777 sanitization + enable/disable handling
    seq9 = format_osc_notification("agwrap;ok", "Done\nnext\x07", protocol="osc9")
    assert seq9.startswith("\x1b]9;") and seq9.endswith("\x07")
    assert "\n" not in seq9[5:-1]
    assert ";" not in seq9[5:-1]
    assert "\x07" not in seq9[:-1]

    seq777 = format_osc_notification("agwrap", "Ready", protocol="osc777")
    assert seq777 == "\x1b]777;notify;agwrap;Ready\x07"

    buf = io.StringIO()
    assert send_terminal_notification("agwrap", "Task finished", enabled=True, stream=buf, protocol="osc9")
    assert "\x1b]9;agwrap: Task finished\x07" == buf.getvalue()

    buf_off = io.StringIO()
    assert not send_terminal_notification("agwrap", "Ignored", enabled=False, stream=buf_off)
    assert buf_off.getvalue() == ""

    # 2) All 8 screensaver scenes render cleanly without opaque bg or block chars
    expected_scenes = ("orbit", "aurora", "constellation", "rain", "helix", "pulse", "horizon", "vortex")
    assert SCREENSAVER_SCENES == expected_scenes
    buf_console = Console(width=84, color_system="truecolor", force_terminal=True)
    rendered_frames = []
    for idx, scene in enumerate(SCREENSAVER_SCENES, start=1):
        txt = render_screensaver_frame(scene, width=84, height=24, tick=4.0, clock_str="09:45")
        plain = txt.plain
        assert f"({idx}/8)" in plain
        assert "░" not in plain and "▒" not in plain
        for seg in buf_console.render(txt):
            bg = seg.style.bgcolor if seg.style else None
            assert bg is None or bg.is_default, f"Unexpected solid bg in scene {scene}: {bg!r}"
        rendered_frames.append(plain)
    assert len(set(rendered_frames)) == 8

    # 3) Live context micro-gauge, :notify persistence, & Alt+0 background attention jump
    repo = tmp_path / "notify_ws"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Notify Demo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    fake_claude = tmp_path / "fake_notify_claude.py"
    fake_claude.write_text(
        '''
import json
import sys

sys.stdout.write(json.dumps({
    "type": "system",
    "subtype": "init",
    "session_id": "dddd1111-2222-3333-4444-555555555555",
    "model": "claude-sonnet-5",
    "permissionMode": "default",
}) + "\\n")
sys.stdout.flush()
for _ in sys.stdin:
    pass
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_claude)],
        cwd=repo,
        screensaver_enabled=False,
    )

    async with app.run_test(size=(132, 38)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        banner = app.query_one("#status-banner", StatusBanner)
        cmd_input = app.query_one("#command-input", CommandInput)
        await _wait_until(lambda: "Session dddd1111 ready" in _stream_text(stream), timeout=4.0)

        s1 = app.active_session
        assert s1 is not None
        s1._handle_event(ContextUsageEvent(context_tokens=172_000, context_window=200_000))
        await pilot.pause()
        banner_txt = _banner_text(banner)
        assert "ctx " not in banner_txt
        assert "5h " in banner_txt and "7d " in banner_txt

        cmd_input.focus()
        cmd_input.value = ":notify off"
        await pilot.press("enter")
        await _wait_until(lambda: app._notifications_enabled is False, timeout=4.0)
        assert load_settings()["notifications_enabled"] is False

        cmd_input.value = ":notify on"
        await pilot.press("enter")
        await _wait_until(lambda: app._notifications_enabled is True, timeout=4.0)
        assert load_settings()["notifications_enabled"] is True

        # Start second foreground session and emit permission alert on background s1
        s2 = await app.create_session(
            adapter=ADAPTERS["claude"],
            cmd=[sys.executable, str(fake_claude)],
            title="worker-two",
        )
        await _wait_until(lambda: s2.transport.is_running, timeout=4.0)
        assert app.active_session is s2

        s1._handle_event(
            PermissionRequestEvent(
                request_id="req_bg_1",
                tool_name="Bash",
                summary="pytest",
                raw_input={"command": "pytest"},
            )
        )
        await pilot.pause()
        assert "⏳1" in _banner_text(banner)

        # Alt+0 jumps directly to the background session requesting approval
        await pilot.press("alt+0")
        await _wait_until(
            lambda: app.active_session is s1 and isinstance(app.screen, PermissionModal),
            timeout=4.0,
        )
        await pilot.press("n")
        await _wait_until(lambda: not isinstance(app.screen, PermissionModal), timeout=4.0)


async def test_diff_syntax_highlighting_and_intraline_emphasis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Language detection across standard extensions, wrapper overrides, and plain fallbacks
    assert detect_diff_language("src/app.py") == "Python"
    assert detect_diff_language("src/styles.tcss") == "CSS"
    assert detect_diff_language("web/App.tsx") == "TSX"
    assert detect_diff_language("db/schema.sql") == "SQL"
    assert detect_diff_language(".env.local") == "Bash"
    assert detect_diff_language("notes.txt") is None
    assert detect_diff_language("mystery.xyzunknown") is None

    # 2. Monokai syntax highlighting with zero #272822 leak, transparent context, and intraline emphasis
    py_diff = "\n".join(
        [
            "diff --git a/sample.py b/sample.py",
            "index 1111111..2222222 100644",
            "--- a/sample.py",
            "+++ b/sample.py",
            "@@ -1,5 +1,6 @@",
            " def greet(name: str) -> str:",
            '-    msg = "old_value"',
            '+    msg = "new_value"',
            "     keep = True",
            "+    count = 42  # updated",
            "     return msg",
        ]
    )
    rendered, hunks = render_diff_with_hunks(py_diff, active_hunk_idx=0)
    assert len(hunks) == 1

    console = Console(force_terminal=True, color_system="truecolor", width=160)
    all_segs = [seg for seg in console.render(rendered) if seg.text]
    assert not any(
        seg.style is not None
        and seg.style.bgcolor is not None
        and seg.style.bgcolor.name.lower() in ("#272822", "#1e0010")
        for seg in all_segs
    )

    line_texts = rendered.split("\n")
    line_segs_by_idx = [
        [s for s in console.render(lt) if s.text and s.text != "\n"] for lt in line_texts
    ]

    # Context lines remain transparent (bgcolor is None) while keeping keyword foregrounds
    ctx_def_line = next(segs for segs in line_segs_by_idx if any("def" in s.text for s in segs))
    assert all(s.style is None or s.style.bgcolor is None for s in ctx_def_line)
    assert any(
        s.text == "def" and s.style and s.style.color and s.style.color.name.lower() == "#66d9ef"
        for s in ctx_def_line
    )

    ctx_ret_line = next(segs for segs in line_segs_by_idx if any("return" in s.text for s in segs))
    assert all(s.style is None or s.style.bgcolor is None for s in ctx_ret_line)
    assert any(
        s.text == "return" and s.style and s.style.color and s.style.color.name.lower() == "#66d9ef"
        for s in ctx_ret_line
    )

    # Added line has number (#ae81ff), comment (#959077), and #0c1f14 tint
    count_line = next(segs for segs in line_segs_by_idx if any("42" in s.text for s in segs))
    assert any(
        s.text == "42"
        and s.style
        and s.style.color
        and s.style.color.name.lower() == "#ae81ff"
        and s.style.bgcolor
        and s.style.bgcolor.name.lower() == "#0c1f14"
        for s in count_line
    )
    assert any(
        "# updated" in s.text
        and s.style
        and s.style.color
        and s.style.color.name.lower() == "#959077"
        for s in count_line
    )

    # Intraline emphasis highlights only changed substring while preserving string fg (#e6db74)
    old_msg_line = next(segs for segs in line_segs_by_idx if any("old" in s.text for s in segs))
    new_msg_line = next(segs for segs in line_segs_by_idx if any("new" in s.text for s in segs))
    assert any(
        s.text == "old"
        and s.style
        and s.style.color
        and s.style.color.name.lower() == "#e6db74"
        and s.style.bgcolor
        and s.style.bgcolor.name.lower() == "#471c20"
        for s in old_msg_line
    )
    assert any(
        s.text == "new"
        and s.style
        and s.style.color
        and s.style.color.name.lower() == "#e6db74"
        and s.style.bgcolor
        and s.style.bgcolor.name.lower() == "#173c26"
        for s in new_msg_line
    )

    # 3. Old/new side isolation prevents docstring/multiline corruption across -/+ pairs
    ml_diff = "\n".join(
        [
            "diff --git a/ml.py b/ml.py",
            "--- a/ml.py",
            "+++ b/ml.py",
            "@@ -1,3 +1,4 @@",
            '-doc = """old',
            '+doc = """new',
            ' end"""',
            "+return 42",
        ]
    )
    ml_rendered, _ = render_diff_with_hunks(ml_diff)
    ml_lines = [
        [s for s in console.render(lt) if s.text and s.text != "\n"]
        for lt in ml_rendered.split("\n")
    ]
    ml_ret = next(segs for segs in ml_lines if any("return" in s.text for s in segs))
    assert any(
        s.text == "return" and s.style and s.style.color and s.style.color.name.lower() == "#66d9ef"
        for s in ml_ret
    )
    assert any(
        s.text == "42" and s.style and s.style.color and s.style.color.name.lower() == "#ae81ff"
        for s in ml_ret
    )

    # 4. Explicit file_path highlights CSS hunk snippets without +++ header (DiffCommentModal preview)
    css_snippet = "@@ -1,2 +1,2 @@\n+#diff-view {\n+    color: #a78bfa;"
    css_rendered, _ = render_diff_with_hunks(css_snippet, file_path="styles.tcss")
    assert len(css_rendered.spans) > 4
    assert "color" in css_rendered.plain

    # 5. Plain text and oversized line fallbacks render cleanly without crashing
    plain_diff = "diff --git a/notes.txt b/notes.txt\n--- a/notes.txt\n+++ b/notes.txt\n@@ -1 +1 @@\n-old\n+new"
    plain_rendered, _ = render_diff_with_hunks(plain_diff)
    assert "-old" in plain_rendered.plain and "+new" in plain_rendered.plain

    huge_line = "x = " + ("a" * 4500)
    huge_diff = f"diff --git a/big.py b/big.py\n--- a/big.py\n+++ b/big.py\n@@ -0,0 +1,1 @@\n+{huge_line}"
    huge_rendered, _ = render_diff_with_hunks(huge_diff)
    assert huge_line in huge_rendered.plain

    # 6. Live Textual UI check: #diff-meta shows language and DiffCommentModal shows styled preview
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))
    repo = tmp_path / "syntax_repo"
    repo.mkdir()
    _init_git_repo(repo)
    demo_py = repo / "demo.py"
    demo_py.write_text('def calc():\n    return 1\n', encoding="utf-8")
    _git(repo, "add", "demo.py")
    _git(repo, "commit", "-m", "init")
    demo_py.write_text('def calc():\n    return 99  # changed\n', encoding="utf-8")

    fake_claude = tmp_path / "fake_syntax_claude.py"
    fake_claude.write_text(
        '''
import json
import sys

sys.stdout.write(json.dumps({
    "type": "system",
    "subtype": "init",
    "session_id": "dddd1111-2222-3333-4444-555555555555",
    "model": "claude-sonnet-5",
    "permissionMode": "default",
}) + "\\n")
sys.stdout.flush()

for line in sys.stdin:
    if line.strip():
        pass
''',
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_claude)],
        cwd=repo,
        screensaver_enabled=False,
    )
    async with app.run_test(size=(128, 38)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        diff_view = app.query_one("#diff-view", RichLog)
        diff_meta = app.query_one("#diff-meta", Static)
        await _wait_until(lambda: "Session dddd1111 ready" in _stream_text(stream), timeout=4.0)
        await _wait_until(lambda: "diff --git a/demo.py" in _stream_text(diff_view), timeout=4.0)

        meta_str = str(diff_meta.render())
        assert "demo.py" in meta_str
        assert "Python" in meta_str

        diff_view.focus()
        await pilot.press("c")
        await _wait_until(lambda: isinstance(app.screen, DiffCommentModal), timeout=4.0)
        assert len(app.screen.query("#comment-preview")) == 0
        meta_widget = app.screen.query_one("#comment-file-meta", Static)
        assert "Scope: entire file" in str(meta_widget.content)
        comment_inp = app.screen.query_one("#comment-input", CommandInput)
        assert comment_inp._min_height == 4
        await pilot.press("escape")
        await _wait_until(lambda: not isinstance(app.screen, DiffCommentModal), timeout=4.0)


async def test_diff_validate_commit_and_push_direct_and_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare")

    repo = tmp_path / "work_repo"
    repo.mkdir()
    _init_git_repo(repo)
    app_py = repo / "app.py"
    app_py.write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "chore: initial")
    init_branch = _git(repo, "branch", "--show-current").strip()
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", init_branch)

    info0 = await get_publish_info(repo)
    assert info0.is_git_repo
    assert info0.branch == init_branch
    assert info0.upstream == f"origin/{init_branch}"
    assert info0.ahead == 0

    app_py.write_text("VALUE = 2\n", encoding="utf-8")
    ok_c, c_msg, sha = await commit_changes(repo, "feat: bump value", stage_all=True)
    assert ok_c and sha
    assert "feat: bump value" in c_msg
    assert (await get_publish_info(repo)).ahead == 1

    ok_p, p_msg = await push_branch(repo)
    assert ok_p, p_msg
    assert (await get_publish_info(repo)).ahead == 0
    assert _git(bare, "log", "-1", "--pretty=%s", init_branch).strip() == "feat: bump value"

    # Branch without upstream auto-publishes via push -u origin <branch>
    _git(repo, "checkout", "-b", "feat/ship-test")
    app_py.write_text("VALUE = 3\n", encoding="utf-8")
    ok_b_c, _, _ = await commit_changes(repo, "feat: branch commit", stage_all=True)
    assert ok_b_c
    b_info = await get_publish_info(repo)
    assert b_info.upstream is None and b_info.remote == "origin" and b_info.ahead == 1
    ok_b_p, _ = await push_branch(repo)
    assert ok_b_p
    b_info_after = await get_publish_info(repo)
    assert b_info_after.upstream == "origin/feat/ship-test" and b_info_after.ahead == 0
    _git(repo, "checkout", init_branch)

    # commit_and_push reports commit success alongside push failure cleanly
    bad_repo = tmp_path / "bad_push_repo"
    bad_repo.mkdir()
    _init_git_repo(bad_repo)
    (bad_repo / "x.py").write_text("X = 1\n", encoding="utf-8")
    _git(bad_repo, "add", "x.py")
    _git(bad_repo, "commit", "-m", "init")
    _git(bad_repo, "remote", "add", "origin", str(tmp_path / "does_not_exist.git"))
    (bad_repo / "x.py").write_text("X = 2\n", encoding="utf-8")
    ok_bad, bad_msg = await commit_and_push(
        bad_repo, "feat: keep local commit", stage_all=True, push=True
    )
    assert not ok_bad
    assert "Push failed" in bad_msg
    assert _git(bad_repo, "log", "-1", "--pretty=%s").strip() == "feat: keep local commit"

    # Live Textual E2E: P in diff (direct + mark_done), P empty (agent), :commit + :push clean
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))
    prompts_log = tmp_path / "ship_prompts.json"
    fake_claude = tmp_path / "fake_ship_claude.py"
    fake_claude.write_text(
        f'''
import json
import sys
from pathlib import Path

LOG = Path({str(prompts_log)!r})
captured = []

sys.stdout.write(json.dumps({{
    "type": "system",
    "subtype": "init",
    "session_id": "eeee1111-2222-3333-4444-555555555555",
    "model": "claude-sonnet-5",
    "permissionMode": "default",
}}) + "\\n")
sys.stdout.flush()

for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    if msg.get("type") == "user":
        captured.append(msg["message"]["content"][0]["text"])
        LOG.write_text(json.dumps(captured), encoding="utf-8")
        sys.stdout.write(json.dumps({{
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "duration_ms": 40,
            "num_turns": 1,
            "result": "Validated and pushed.",
        }}) + "\\n")
        sys.stdout.flush()
''',
        encoding="utf-8",
    )

    app_py.write_text("VALUE = 10\n", encoding="utf-8")
    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_claude)],
        cwd=repo,
        screensaver_enabled=False,
    )
    async with app.run_test(size=(128, 38)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        diff_view = app.query_one("#diff-view", RichLog)
        cmd_input = app.query_one("#command-input", CommandInput)
        await _wait_until(lambda: "Session eeee1111 ready" in _stream_text(stream), timeout=4.0)
        await _wait_until(lambda: "diff --git a/app.py" in _stream_text(diff_view), timeout=4.0)

        # Open ShipDiffModal directly via P inside diff view
        diff_view.focus()
        await pilot.press("P")
        await _wait_until(lambda: isinstance(app.screen, ShipDiffModal), timeout=4.0)
        assert len(app.screen.query("Button")) == 0

        # Toggle push OFF then ON with Tab, toggle Done with Ctrl+Y, fill message and submit
        opts_widget = app.screen.query_one("#ship-options", Static)
        await pilot.press("tab")
        assert "OFF" in str(opts_widget.render())
        await pilot.press("tab")
        assert "ON" in str(opts_widget.render())
        await pilot.press("ctrl+y")
        assert "✓ mark done" in str(opts_widget.render())

        app.screen.query_one("#ship-message", Input).value = "feat: ship directly from diff"
        await pilot.press("enter")
        await _wait_until(lambda: not isinstance(app.screen, ShipDiffModal), timeout=4.0)

        await _wait_until(
            lambda: _git(bare, "log", "-1", "--pretty=%s", init_branch).strip()
            == "feat: ship directly from diff",
            timeout=4.0,
        )
        await _wait_until(
            lambda: app.active_session is not None and app.active_session.done is True,
            timeout=4.0,
        )
        await _wait_until(lambda: len(app._repo_state.files) == 0, timeout=4.0)

        # Dirty diff + P + empty Enter -> delegates validation/commit/push to agent
        app_py.write_text("VALUE = 20\n", encoding="utf-8")
        await app.refresh_git_state(force=True)
        await _wait_until(lambda: "VALUE = 20" in _stream_text(diff_view), timeout=4.0)

        diff_view.focus()
        await pilot.press("P")
        await _wait_until(lambda: isinstance(app.screen, ShipDiffModal), timeout=4.0)
        await pilot.press("enter")
        await _wait_until(lambda: not isinstance(app.screen, ShipDiffModal), timeout=4.0)

        await _wait_until(lambda: prompts_log.exists(), timeout=4.0)
        sent_prompts = json.loads(prompts_log.read_text(encoding="utf-8"))
        assert "I approve your changes" in sent_prompts[-1]
        assert "push" in sent_prompts[-1].lower()

        # :commit <msg> makes local commit only; :push with clean repo ahead=1 opens clean push modal
        cmd_input.focus()
        cmd_input.value = ":commit feat: local only"
        await pilot.press("enter")
        await _wait_until(
            lambda: _git(repo, "log", "-1", "--pretty=%s").strip() == "feat: local only",
            timeout=4.0,
        )
        assert (await get_publish_info(repo)).ahead == 1
        await _wait_until(lambda: len(app._repo_state.files) == 0, timeout=4.0)

        cmd_input.focus()
        cmd_input.value = ":push"
        await pilot.press("enter")
        await _wait_until(lambda: isinstance(app.screen, ShipDiffModal), timeout=4.0)
        assert len(app.screen.query("#ship-message")) == 0
        await pilot.press("enter")
        await _wait_until(lambda: not isinstance(app.screen, ShipDiffModal), timeout=4.0)

        await _wait_until(
            lambda: _git(bare, "log", "-1", "--pretty=%s", init_branch).strip()
            == "feat: local only",
            timeout=4.0,
        )
        assert (await get_publish_info(repo)).ahead == 0


async def test_command_input_auto_wraps_multiline_without_newlines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))

    fake_script = tmp_path / "fake_agent.py"
    fake_script.write_text(
        "import json, sys\n"
        "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'wrap1111'}), flush=True)\n"
        "for _ in sys.stdin:\n"
        "    pass\n",
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_script)],
        cwd=tmp_path,
        open_launcher=False,
    )

    async with app.run_test(size=(60, 24)) as pilot:
        cmd_input = app.query_one("#command-input", CommandInput)
        cmd_input.focus()
        await pilot.pause()
        assert int(cmd_input.styles.height.value) == 1

        # Set a long single-line prompt (no '\n') that wraps across multiple visual lines
        cmd_input.value = "This is a very long prompt without any manual newline characters that should automatically wrap across multiple lines in the input box."
        await pilot.pause()
        assert "\n" not in cmd_input.value
        assert int(cmd_input.styles.height.value) >= 2
        assert int(cmd_input.styles.height.value) <= 6


async def test_status_banner_always_shows_5h_weekly_usage_without_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))

    fake_script = tmp_path / "fake_claude.py"
    fake_script.write_text(
        "import json, sys\n"
        "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'u1111'}), flush=True)\n"
        "for raw in sys.stdin:\n"
        "    if not raw.strip(): continue\n"
        "    print(json.dumps({'type': 'result', 'subtype': 'success', 'total_cost_usd': 0.25, 'usage': {'input_tokens': 1000, 'output_tokens': 500}}), flush=True)\n",
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_script)],
        cwd=tmp_path,
        open_launcher=False,
    )

    async with app.run_test(size=(130, 34)) as pilot:
        banner = app.query_one("#status-banner", StatusBanner)
        await _wait_until(lambda: app.active_session is not None, timeout=4.0)
        await pilot.pause()

        # Before any turn, factual 5h and 7d token counts are visible without fake % or $ cost
        initial_banner = _banner_text(banner)
        assert "5h 0" in initial_banner
        assert "7d 0" in initial_banner
        assert "$" not in initial_banner
        assert "ctx " not in initial_banner

        cmd_input = app.query_one("#command-input", CommandInput)
        cmd_input.focus()
        cmd_input.value = "hello"
        await pilot.press("enter")
        await _wait_until(lambda: "5h 1.5k" in _banner_text(banner), timeout=4.0)
        assert "7d 1.5k" in _banner_text(banner)
        assert "$" not in _banner_text(banner)
        assert "ctx " not in _banner_text(banner)

        # Adaptive label for agy uses 1d instead of 5h
        agy_summary = app._usage_tracker.render_banner_usage("agy").plain
        assert "1d " in agy_summary
        assert "$" not in agy_summary


async def test_agent_launcher_mode_picker_and_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))

    app = AgWrapApp(cwd=tmp_path, open_launcher=True)
    async with app.run_test(size=(130, 38)) as pilot:
        await _wait_until(lambda: isinstance(app.screen, AgentLauncherModal), timeout=4.0)
        mode_bar = app.screen.query_one("#launcher-mode-bar", Static)
        assert "Auto-edit" in str(mode_bar.render())

        # Press '3' to pick acceptEdits directly, then Enter to launch
        await pilot.press("3")
        await pilot.pause()
        assert "acceptEdits" in str(app.screen.query_one("#launcher-config-line").render())
        await pilot.press("enter")
        await _wait_until(lambda: not isinstance(app.screen, AgentLauncherModal), timeout=4.0)
        assert app.active_session is not None
        assert app.active_session.permission_mode == "acceptEdits"
        assert load_settings()["default_modes"].get("claude") == "acceptEdits"

        # Re-open launcher: Claude now defaults to saved acceptEdits instead of ask
        await pilot.press("ctrl+n")
        await _wait_until(lambda: isinstance(app.screen, AgentLauncherModal), timeout=4.0)
        assert "acceptEdits" in str(app.screen.query_one("#launcher-config-line").render())
        await pilot.press("escape")
        await _wait_until(lambda: not isinstance(app.screen, AgentLauncherModal), timeout=4.0)


async def test_ux_turn_boundaries_drafts_copy_and_navigation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))

    fake_script = tmp_path / "fake_claude.py"
    fake_script.write_text(
        "import json, sys\n"
        "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'ux1111'}), flush=True)\n"
        "for raw in sys.stdin:\n"
        "    if not raw.strip(): continue\n"
        "    reply = 'Here is the code:\\n\\n```python\\nprint(42)\\n```\\n'\n"
        "    print(json.dumps({'type': 'assistant', 'message': {'id': 'm1', 'role': 'assistant', 'content': [{'type': 'text', 'text': reply}]}}), flush=True)\n"
        "    print(json.dumps({'type': 'result', 'subtype': 'success', 'total_cost_usd': 0.01, 'usage': {'input_tokens': 100, 'output_tokens': 20}}), flush=True)\n",
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_script)],
        cwd=tmp_path,
        open_launcher=False,
    )

    copied: list[str] = []
    monkeypatch.setattr(app, "copy_to_clipboard", lambda text: copied.append(text))

    async with app.run_test(size=(120, 34)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        cmd_input = app.query_one("#command-input", CommandInput)
        await _wait_until(lambda: app.active_session is not None, timeout=4.0)
        s1 = app.active_session
        assert s1 is not None

        # Send prompt and check turn header, code block frame, and turn footer
        cmd_input.focus()
        cmd_input.value = "show me python"
        await pilot.press("enter")
        await _wait_until(lambda: "╰─ ✓ Done" in _stream_text(stream), timeout=4.0)
        rendered = _stream_text(stream)
        assert "╭─ ◈ Claude Code" in rendered
        assert "┌ python" in rendered
        assert "print(42)" in rendered
        assert "╰─ ✓ Done" in rendered
        assert len(app._turn_line_offsets()) == 1

        # Test :copy and :copy code
        cmd_input.value = ":copy"
        await pilot.press("enter")
        await _wait_until(lambda: len(copied) == 1, timeout=4.0)
        assert "Here is the code:" in copied[0]

        cmd_input.value = ":copy code"
        await pilot.press("enter")
        await _wait_until(lambda: len(copied) == 2, timeout=4.0)
        assert copied[1] == "print(42)"

        # Test per-session prompt draft preservation
        cmd_input.value = "draft for session 1"
        s2 = await app.create_session(
            adapter=ADAPTERS["agy"],
            cmd=[sys.executable, str(fake_script)],
            title="s2",
        )
        await pilot.pause()
        assert cmd_input.value == ""
        cmd_input.value = "draft for session 2"
        await app.switch_session(s1.id)
        await pilot.pause()
        assert cmd_input.value == "draft for session 1"
        await app.switch_session(s2.id)
        await pilot.pause()
        assert cmd_input.value == "draft for session 2"

        # Test /rename updates session title and StatusBanner
        cmd_input.value = "/rename MyRenamedSession"
        await pilot.press("enter")
        await _wait_until(lambda: s2.title == "MyRenamedSession", timeout=4.0)
        assert "MyRenamedSession" in _banner_text(app.query_one("#status-banner", StatusBanner))
        assert "Session renamed to 'MyRenamedSession'." in _stream_text(stream)


async def test_ctrl_click_file_viewer_fullscreen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))

    target = tmp_path / "src" / "example.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("def hello():\n    return 'world'\n", encoding="utf-8")

    # Unit check on extract_file_path_at
    assert extract_file_path_at("Check `src/example.py:2` for details", 12) == ("src/example.py", 2)
    assert extract_file_path_at("No path here 1.2.3", 5) is None

    fake_script = tmp_path / "fake_claude.py"
    fake_script.write_text(
        "import json, sys\n"
        "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'fv1111'}), flush=True)\n"
        "for raw in sys.stdin:\n"
        "    if not raw.strip(): continue\n"
        "    print(json.dumps({'type': 'assistant', 'message': {'id': 'm1', 'role': 'assistant', 'content': [{'type': 'text', 'text': 'See src/example.py:2'}]}}), flush=True)\n"
        "    print(json.dumps({'type': 'result', 'subtype': 'success', 'total_cost_usd': 0.01, 'usage': {'input_tokens': 10, 'output_tokens': 5}}), flush=True)\n",
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_script)],
        cwd=tmp_path,
        open_launcher=False,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        cmd_input = app.query_one("#command-input", CommandInput)
        await _wait_until(lambda: app.active_session is not None, timeout=4.0)

        cmd_input.focus()
        cmd_input.value = "where is hello?"
        await pilot.press("enter")
        await _wait_until(lambda: "src/example.py:2" in _stream_text(stream), timeout=4.0)

        # Simulate Ctrl+Click on the file path in the stream
        stream.post_message(AtmosphericRichLog.FilePathClicked("src/example.py", 2))
        await _wait_until(lambda: isinstance(app.screen, FileViewerModal), timeout=4.0)
        title_txt = str(app.screen.query_one("#file-viewer-title", Static).render())
        assert "src/example.py" in title_txt
        assert "line 2" in title_txt
        viewer_log = app.screen.query_one("#file-viewer-log", RichLog)
        await _wait_until(lambda: "def hello():" in _stream_text(viewer_log), timeout=4.0)
        assert "def hello():" in _stream_text(viewer_log)

        # Escape exits back to main view
        await pilot.press("escape")
        await _wait_until(lambda: not isinstance(app.screen, FileViewerModal), timeout=4.0)

        # :view command also opens FileViewerModal
        cmd_input.focus()
        cmd_input.value = ":view src/example.py"
        await pilot.press("enter")
        await _wait_until(lambda: isinstance(app.screen, FileViewerModal), timeout=4.0)
        await pilot.press("escape")
        await _wait_until(lambda: not isinstance(app.screen, FileViewerModal), timeout=4.0)


async def test_inline_shell_command_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(cfg_dir))

    fake_script = tmp_path / "fake_claude.py"
    fake_script.write_text(
        "import json, sys\n"
        "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sh1111'}), flush=True)\n"
        "for _ in sys.stdin:\n"
        "    pass\n",
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_script)],
        cwd=tmp_path,
        open_launcher=False,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        cmd_input = app.query_one("#command-input", CommandInput)
        await _wait_until(lambda: app.active_session is not None, timeout=4.0)

        cmd_input.focus()
        cmd_input.value = "!echo shell_ok_123"
        await pilot.press("enter")
        await _wait_until(
            lambda: "shell_ok_123" in _stream_text(stream) and "exit 0" in _stream_text(stream),
            timeout=4.0,
        )

        # Failing command shows non-zero exit code
        cmd_input.value = ":sh python3 -c 'import sys; sys.exit(7)'"
        await pilot.press("enter")
        await _wait_until(lambda: "exit 7" in _stream_text(stream), timeout=4.0)


@pytest.mark.asyncio
async def test_monkey_fix_narrow_status_banner_keeps_right_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from io import StringIO
    from rich.console import Console
    from agwrap.git_diff import RepoState

    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(tmp_path / "cfg"))
    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, "-c", "import sys; sys.stdin.read()"],
        cwd=tmp_path,
        open_launcher=False,
    )
    async with app.run_test(size=(70, 24)) as pilot:
        await _wait_until(lambda: app.active_session is not None, timeout=4.0)
        banner = app.query_one("#status-banner", StatusBanner)
        repo = RepoState(
            root=tmp_path,
            is_git_repo=True,
            branch="feature/super-long-branch-name",
            files=[],
        )
        banner.update_status(
            "very-long-session-title-for-narrow-terminal",
            "Codex",
            AgentState.IDLE,
            1234,
            repo,
            model="gpt-5.4-very-long-model-name",
            permission_mode="yolo",
            usage_summary="5h 42% · 7d 18%",
        )
        await pilot.pause()
        buf = StringIO()
        console = Console(file=buf, width=70, force_terminal=False)
        console.print(banner.content)
        rendered = buf.getvalue()
        assert "5h 42%" in rendered
        assert "7d 18%" in rendered


@pytest.mark.asyncio
async def test_monkey_fix_diff_file_filter_and_hunk_header_matching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(tmp_path / "cfg"))
    (tmp_path / "alpha.py").write_text("print('a')\n", encoding="utf-8")
    (tmp_path / "beta.py").write_text("print('b')\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "alpha.py").write_text("print('a2')\n", encoding="utf-8")
    (tmp_path / "beta.py").write_text("print('b2')\n", encoding="utf-8")

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, "-c", "import sys; sys.stdin.read()"],
        cwd=tmp_path,
        open_launcher=False,
    )
    async with app.run_test(size=(100, 30)) as pilot:
        await _wait_until(lambda: app.active_session is not None, timeout=4.0)
        await app.refresh_git_state()
        await _wait_until(lambda: len(app._repo_state.files) == 2, timeout=4.0)

        # Open diff pane and trigger '/' filter
        await pilot.press("f2")
        await pilot.pause()
        await pilot.press("slash")
        await pilot.pause()
        filter_inp = app.query_one("#diff-file-filter", Input)
        assert filter_inp.has_class("visible")
        assert app.focused is filter_inp

        filter_inp.value = "beta"
        await _wait_until(
            lambda: len(app.query_one("#file-list", ListView).children) == 1,
            timeout=3.0,
        )
        assert app._selected_path == "beta.py"

        # Escape clears non-empty filter, second Escape hides it and focuses file-list
        await pilot.press("escape")
        await pilot.pause()
        assert filter_inp.value == ""
        await pilot.press("escape")
        await pilot.pause()
        assert not filter_inp.has_class("visible")
        assert app.focused is app.query_one("#file-list", ListView)

        # Hunk header matching survives shifted hunk_idx
        from agwrap.git_diff import DiffHunk

        app._diff_comments.append(
            {
                "cwd": str(app._active_cwd()),
                "path": "beta.py",
                "hunk_idx": 0,
                "hunk_header": "@@ -10,2 +10,3 @@",
                "comment": "check this",
            }
        )
        hunks = [
            DiffHunk(header="@@ -1,2 +1,2 @@", old_start=1, old_count=2, new_start=1, new_count=2, lines=[]),
            DiffHunk(header="@@ -10,2 +10,3 @@", old_start=10, old_count=2, new_start=10, new_count=3, lines=[]),
        ]
        matched = app._commented_hunk_indices("beta.py", str(app._active_cwd()), hunks)
        assert matched == {1}


def test_monkey_fix_load_conversation_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agwrap.history import encode_claude_project_dir, load_conversation_model

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(tmp_path / "cfg"))
    proj_dir = tmp_path / ".claude" / "projects" / encode_claude_project_dir(tmp_path)
    proj_dir.mkdir(parents=True)
    session_file = proj_dir / "conv-xyz.jsonl"
    session_file.write_text(
        json.dumps(
            {
                "type": "assistant",
                "sessionId": "conv-xyz",
                "cwd": str(tmp_path),
                "message": {"model": "claude-sonnet-4-5", "content": [{"type": "text", "text": "hi"}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert load_conversation_model("claude", "conv-xyz", tmp_path) == "claude-sonnet-4-5"


def test_checklist_markdown_roundtrip_and_agent_updates() -> None:
    from agwrap.checklist import (
        ChecklistItem,
        apply_agent_checklist_update,
        parse_checklist_markdown,
        serialize_checklist_markdown,
    )

    items = [
        ChecklistItem(id="u1", title="Add shortcut", status="pending", owner="user"),
        ChecklistItem(id="a1", title="Implement widget", status="in_progress", owner="agent"),
        ChecklistItem(id="a2", title="Run tests", status="done", owner="agent"),
        ChecklistItem(id="u2", title="Optional polish", status="skipped", owner="user"),
    ]
    md = serialize_checklist_markdown(items)
    parsed = parse_checklist_markdown(md)
    assert [(p.title, p.status, p.owner) for p in parsed] == [
        ("Add shortcut", "pending", "user"),
        ("Implement widget", "in_progress", "agent"),
        ("Run tests", "done", "agent"),
        ("Optional polish", "skipped", "user"),
    ]

    replaced = apply_agent_checklist_update(
        parsed,
        mode="replace",
        raw_items=[{"id": "1", "title": "Step one", "status": "completed"}],
    )
    assert len(replaced) == 1
    assert replaced[0].status == "done"
    assert replaced[0].owner == "agent"

    added = apply_agent_checklist_update(
        replaced,
        mode="add",
        raw_items=[{"id": "2", "title": "Step two", "status": "pending"}],
    )
    assert len(added) == 2

    updated = apply_agent_checklist_update(
        added,
        mode="update",
        raw_items=[{"id": "2", "title": "", "status": "in_progress"}],
    )
    assert updated[1].status == "in_progress"


@pytest.mark.asyncio
async def test_checklist_pane_toggle_user_edit_and_agent_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(tmp_path / "cfg"))
    fake_script = tmp_path / "fake_claude_chk.py"
    payload = json.dumps(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu1",
                        "name": "TodoWrite",
                        "input": {
                            "todos": [
                                {"content": "Agent task 1", "status": "in_progress"},
                                {"content": "Agent task 2", "status": "completed"},
                            ]
                        },
                    }
                ]
            },
        }
    )
    fake_script.write_text(
        "import json, sys\n"
        "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'chk1'}), flush=True)\n"
        "while True:\n"
        "    raw = sys.stdin.readline()\n"
        "    if not raw: break\n"
        "    if not raw.strip(): continue\n"
        f"    print({payload!r}, flush=True)\n"
        "    print(json.dumps({'type': 'result', 'subtype': 'success'}), flush=True)\n",
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_script)],
        cwd=tmp_path,
        open_launcher=False,
    )
    async with app.run_test(size=(110, 30)) as pilot:
        await _wait_until(
            lambda: app.active_session is not None and app.active_session.state == AgentState.IDLE,
            timeout=4.0,
        )
        cmd_input = app.query_one("#command-input", CommandInput)
        cmd_input.focus()
        cmd_input.value = "plan"
        await pilot.press("enter")
        await _wait_until(lambda: len(app._checklist_items) == 2, timeout=4.0)
        assert app._checklist_items[0].title == "Agent task 1"
        assert app._checklist_items[0].status == "in_progress"
        assert app._checklist_items[1].status == "done"

        # Ctrl+K opens ChecklistPane
        await pilot.press("ctrl+k")
        await pilot.pause()
        pane = app.query_one("#checklist-pane")
        assert app._checklist_open is True
        assert not pane.has_class("hidden")

        # User adds a long task with 'a' -> Enter (verifies horizontal scrollability)
        await pilot.press("a")
        await pilot.pause()
        chk_inp = app.query_one("#checklist-input", Input)
        assert chk_inp.has_class("visible")
        long_title = "User added very long task title that overflows the checklist panel width horizontally for scrollbar"
        chk_inp.value = long_title
        await pilot.press("enter")
        await _wait_until(lambda: len(app._checklist_items) == 3, timeout=3.0)
        assert app._checklist_items[2].title == long_title
        assert app._checklist_items[2].owner == "user"

        # Toggle item with space and check horizontal scrollability
        lv = app.query_one("#checklist-list", ListView)
        lv.index = 2
        await pilot.press("space")
        await _wait_until(lambda: app._checklist_items[2].status == "done", timeout=3.0)
        await _wait_until(lambda: lv.max_scroll_x > 0, timeout=3.0)

        # Opening Diff (Ctrl+D) keeps Checklist open and splits #side-dock vertically
        await pilot.press("ctrl+d")
        await pilot.pause()
        side_dock = app.query_one("#side-dock")
        diff_pane = app.query_one("#diff-pane")
        assert app._diff_open is True and app._checklist_open is True
        assert not side_dock.has_class("hidden")
        assert not diff_pane.has_class("hidden")
        assert not pane.has_class("hidden")
        await pilot.press("ctrl+d")
        await pilot.pause()

        # Escape closes ChecklistPane and returns focus to command-input
        lv.focus()
        await pilot.press("escape")
        await pilot.pause()
        assert app._checklist_open is False
        assert pane.has_class("hidden")
        assert app.focused is app.query_one("#command-input", CommandInput)


@pytest.mark.asyncio
async def test_async_ops_background_threading() -> None:
    import threading
    from agwrap.async_ops import run_bg, submit_io

    main_tid = threading.get_ident()
    bg_tid = await run_bg(threading.get_ident)
    assert bg_tid != main_tid

    order: list[int] = []
    futs = [submit_io(order.append, i) for i in range(10)]
    for fut in futs:
        fut.result(timeout=2.0)
    assert order == list(range(10))


def test_system_prompt_and_eco_compaction(tmp_path: Path) -> None:
    from agwrap.checklist import ChecklistItem, format_checklist_for_agent
    from agwrap.system_prompt import AGWRAP_ENV_VERSION, build_agwrap_system_prompt
    from agwrap.transports import build_claude_argv

    chk_path = tmp_path / "chk.md"
    normal = build_agwrap_system_prompt(adapter_name="claude", checklist_path=chk_path, eco_mode=False)
    assert AGWRAP_ENV_VERSION in normal
    assert "Shared Checklist (Ctrl+K)" in normal
    assert "[token-saver: ON]" not in normal

    eco = build_agwrap_system_prompt(adapter_name="claude", checklist_path=chk_path, eco_mode=True)
    assert "[token-saver: ON]" in eco
    assert "maximally concise" in eco

    argv = build_claude_argv(["claude"], append_system_prompt=eco)
    assert "--append-system-prompt" in argv
    assert eco in argv

    items = [
        ChecklistItem(id="1", title="Already done", status="done"),
        ChecklistItem(id="2", title="Still pending", status="pending"),
    ]
    compact = format_checklist_for_agent(items, chk_path, eco_mode=True)
    assert "Still pending" in compact
    assert "Already done" not in compact


@pytest.mark.asyncio
async def test_eco_mode_toggle_and_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from io import StringIO
    from rich.console import Console
    from agwrap.files import load_settings

    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(tmp_path / "cfg"))
    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, "-c", "import sys; sys.stdin.read()"],
        cwd=tmp_path,
        open_launcher=False,
    )
    async with app.run_test(size=(100, 30)) as pilot:
        await _wait_until(
            lambda: app.active_session is not None and app.active_session.state == AgentState.IDLE,
            timeout=4.0,
        )
        cmd_input = app.query_one("#command-input", CommandInput)
        cmd_input.focus()
        cmd_input.value = ":eco on"
        await pilot.press("enter")
        await _wait_until(lambda: app._token_saver is True, timeout=3.0)
        assert app.active_session.eco_mode is True

        banner = app.query_one("#status-banner", StatusBanner)
        buf = StringIO()
        Console(file=buf, width=100, force_terminal=False).print(banner.content)
        assert "eco" in buf.getvalue()

        # Flush serialized I/O writer before checking settings.json
        await _wait_until(lambda: bool(load_settings().get("token_saver")), timeout=3.0)

        cmd_input.value = ":eco off"
        await pilot.press("enter")
        await _wait_until(lambda: app._token_saver is False, timeout=3.0)
        assert app.active_session.eco_mode is False


@pytest.mark.asyncio
async def test_slash_status_and_calibrated_token_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    from agwrap.usage_tracker import UsageTracker

    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(tmp_path / "cfg"))
    tracker = UsageTracker()
    tracker.record_turn("claude", tokens=1_200_000, cost_usd=0.5)
    tracker.record_turn("claude", tokens=6_800_000, cost_usd=2.0, ts=time.time() - 6 * 3600)
    summary = tracker.render_banner_usage("claude").plain
    assert "5h 1.2M" in summary
    assert "7d 8.0M" in summary
    assert "(~5%)" in summary and "~2%" in summary

    # When real live quotas are available (e.g. OAuth / sidecar), show exact % used + bar
    tracker.update_quota_snapshot(
        "claude",
        data=[
            {"label": "5h", "remaining_pct": 82.0},
            {"label": "7d", "remaining_pct": 66.0},
        ],
    )
    live_summary = tracker.render_banner_usage("claude").plain
    assert "5h 18%" in live_summary
    assert "7d" in live_summary and "34%" in live_summary

    sent_log = tmp_path / "sent.txt"
    fake_script = tmp_path / "fake_status_claude.py"
    fake_script.write_text(
        f"import json, sys\nfrom pathlib import Path\n"
        f"print(json.dumps({{'type': 'system', 'subtype': 'init', 'session_id': 'st1', 'model': 'claude-sonnet-5'}}), flush=True)\n"
        f"for line in sys.stdin:\n"
        f"    if line.strip(): Path({str(sent_log)!r}).write_text(line)\n",
        encoding="utf-8",
    )

    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, str(fake_script)],
        cwd=tmp_path,
        open_launcher=False,
    )
    async with app.run_test(size=(110, 30)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        await _wait_until(
            lambda: app.active_session is not None and app.active_session.state == AgentState.IDLE,
            timeout=4.0,
        )
        cmd_input = app.query_one("#command-input", CommandInput)
        cmd_input.focus()
        cmd_input.value = "/status"
        await pilot.press("enter")
        await _wait_until(lambda: "claude-sonnet-5" in _stream_text(stream), timeout=3.0)
        assert not sent_log.exists()


@pytest.mark.asyncio
async def test_stream_selection_code_block_copy_and_full_paths_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from textual.selection import Selection
    from agwrap.system_prompt import build_agwrap_system_prompt
    from agwrap.ui.markdown_fx import get_registered_code_block, render_assistant_markdown

    sys_prompt = build_agwrap_system_prompt(adapter_name="claude")
    assert "ALWAYS write complete file paths" in sys_prompt

    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(tmp_path / "cfg"))
    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, "-c", "import sys; sys.stdin.read()"],
        cwd=tmp_path,
        open_launcher=False,
    )
    copied: list[str] = []
    monkeypatch.setattr(app, "copy_to_clipboard", lambda text: copied.append(text))

    async with app.run_test(size=(100, 30)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        await _wait_until(lambda: app.active_session is not None, timeout=4.0)

        rendered = render_assistant_markdown("Run:\n```bash\necho hello_world\n```")
        stream.write(rendered)
        await pilot.pause()

        # Find copy_code_id in rendered stream segments
        code_id: int | None = None
        for strip in stream.lines:
            for seg in strip:
                meta = seg.style.meta if seg.style else None
                if isinstance(meta, dict) and "copy_code_id" in meta:
                    code_id = int(meta["copy_code_id"])
                    break
            if code_id is not None:
                break
        assert code_id is not None
        assert get_registered_code_block(code_id) == "echo hello_world"

        # Clicking copy button message copies the code block
        stream.post_message(AtmosphericRichLog.CopyCodeBlockClicked(code_id))
        await _wait_until(lambda: copied == ["echo hello_world"], timeout=3.0)

        # Textual selection on stream extracts selected text
        from textual.geometry import Offset

        target_row = next(
            i for i, strip in enumerate(stream.lines) if "echo hello_world" in strip.text
        )
        col_start = stream.lines[target_row].text.index("echo hello_world")
        sel = Selection(
            Offset(col_start, target_row),
            Offset(col_start + len("echo hello_world"), target_row),
        )
        extracted = stream.get_selection(sel)
        assert extracted is not None
        assert extracted[0] == "echo hello_world"


@pytest.mark.asyncio
async def test_banner_and_usage_card_show_real_quotas(tmp_path, monkeypatch) -> None:
    from agwrap.usage_tracker import QuotaEntry, UsageTracker

    tracker = UsageTracker()
    tracker.update_quota_snapshot(
        "agy",
        data=[
            {
                "label": "Gemini 2.5 Pro",
                "remaining_pct": 65.0,
                "reset_label": "reset in 2d4h",
            },
            {
                "label": "Claude 4 Sonnet",
                "remaining_pct": 30.0,
                "reset_label": "reset in 4h10m",
            },
        ],
    )
    banner_agy = tracker.render_banner_usage("agy", model="Gemini 2.5 Pro").plain
    assert "q " in banner_agy
    assert "65%" in banner_agy
    assert "▰" in banner_agy

    claude_quotas = [
        QuotaEntry(
            label="5h Session",
            remaining_pct=78.0,
            reset_label="reset in 2h30m",
            detail="22% used",
        ),
        QuotaEntry(
            label="7d Weekly",
            remaining_pct=45.0,
            reset_label="reset in 4d12h",
            detail="55% used",
        ),
    ]
    monkeypatch.setattr(
        UsageTracker,
        "_fetch_claude_oauth_quotas",
        lambda self: list(claude_quotas),
    )

    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(tmp_path / "cfg"))
    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, "-c", "import sys; sys.stdin.read()"],
        cwd=tmp_path,
        open_launcher=False,
    )
    async with app.run_test(size=(110, 30)) as pilot:
        await _wait_until(lambda: app.active_session is not None, timeout=3.0)
        sess = app.active_session
        assert sess is not None
        sess.context_tokens = 40_000
        sess.context_window = 200_000

        await sess.send_user_input("/usage")

        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        await _wait_until(
            lambda: any("5h Session" in strip.text for strip in stream.lines),
            timeout=3.0,
        )
        stream_text = "\n".join(strip.text for strip in stream.lines)
        assert "Context" in stream_text
        assert "20%" in stream_text
        assert "5h Session" in stream_text
        assert "78%" in stream_text
        assert "7d Weekly" in stream_text
        assert "45%" in stream_text

        from io import StringIO
        from rich.console import Console

        buf = StringIO()
        Console(file=buf, width=140, no_color=True).print(
            app.query_one("#status-banner", Static).content
        )
        banner_text = buf.getvalue()
        assert "5h 22%" in banner_text
        assert "7d " in banner_text
        assert "55%" in banner_text












def test_strip_agent_markup_removes_internal_xml_from_history() -> None:
    from agwrap.history import strip_agent_markup

    raw = (
        "<system-reminder>be careful\nmulti line</system-reminder>\n"
        "Fix the bug in src/app.py\n"
        "<local-command-stdout>ok</local-command-stdout>"
    )
    assert strip_agent_markup(raw) == "Fix the bug in src/app.py"
    assert strip_agent_markup("<command-name>/clear</command-name>") == ""
    assert strip_agent_markup("keep <b>this</b> as is") == "keep <b>this</b> as is"


@pytest.mark.asyncio
async def test_stream_selection_is_visibly_highlighted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rich.text import Text as RichText
    from textual.geometry import Offset
    from textual.selection import Selection

    monkeypatch.setenv("AGWRAP_CONFIG_DIR", str(tmp_path / "cfg"))
    app = AgWrapApp(
        adapter=ADAPTERS["claude"],
        cmd=[sys.executable, "-c", "import sys; sys.stdin.read()"],
        cwd=tmp_path,
        open_launcher=False,
    )
    async with app.run_test(size=(100, 30)) as pilot:
        stream = app.query_one("#agent-stream", AtmosphericRichLog)
        await _wait_until(lambda: app.active_session is not None, timeout=4.0)
        stream.write(RichText("selectable_marker_text"))
        await pilot.pause()
        row = next(i for i, s in enumerate(stream.lines) if "selectable_marker_text" in s.text)
        before = stream.render_line(row - stream.scroll_offset.y)
        app.screen.selections = {stream: Selection(Offset(0, row), Offset(10, row))}
        after = stream.render_line(row - stream.scroll_offset.y)
        assert before.text == after.text
        assert [s.style for s in before] != [s.style for s in after]
