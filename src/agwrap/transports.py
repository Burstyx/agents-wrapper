"""Agent transport abstractions: Claude Code and Antigravity CLI (agy) stream-json."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from agwrap.adapters import AgentAdapter
from agwrap.events import (
    ActivityEvent,
    AgentEvent,
    AskUserQuestionEvent,
    AssistantMessageEvent,
    ChecklistUpdateEvent,
    ClarifyingQuestion,
    ContextUsageEvent,
    ControlAckEvent,
    NoticeEvent,
    PermissionRequestEvent,
    QuestionOption,
    SessionInitEvent,
    TextDeltaEvent,
    ThinkingBlockEvent,
    ThinkingDeltaEvent,
    ToolCallEvent,
    ToolResultEvent,
    TurnResultEvent,
    UsageReportEvent,
)

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_ESC_RE = re.compile(r"\x1b[@-Z\\-_]")

EDIT_TOOL_NAMES = {
    "edit",
    "write",
    "multiedit",
    "notebookedit",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}

AGY_SIDECAR_COMMANDS = {
    "/usage",
    "/quota",
    "/credits",
    "/changelog",
    "/models",
    "/agents",
    "/conversations",
    "/context",
    "/permissions",
    "/diff",
    "/model",
}


def _strip_all_ansi(text: str) -> str:
    cleaned = _ANSI_OSC_RE.sub("", text)
    cleaned = _ANSI_CSI_RE.sub("", cleaned)
    cleaned = _ANSI_ESC_RE.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "")
    return cleaned.replace("\x00", "")


def _is_edit_tool(name: str) -> bool:
    return name.strip().lower() in EDIT_TOOL_NAMES


def _extract_checklist_event(
    tool_name: str, tool_input: Any
) -> ChecklistUpdateEvent | None:
    if not isinstance(tool_input, dict):
        return None
    norm = tool_name.strip().lower()
    if norm in ("todowrite", "todo_write", "update_steps", "update_plan"):
        raw_list = (
            tool_input.get("todos")
            or tool_input.get("steps")
            or tool_input.get("plan")
        )
        if not isinstance(raw_list, list):
            return None
        items: list[dict[str, str]] = []
        for idx, entry in enumerate(raw_list):
            if isinstance(entry, str):
                title = entry.strip()
                if title:
                    items.append({"id": f"ag-{idx + 1}", "title": title, "status": "pending"})
            elif isinstance(entry, dict):
                title = str(
                    entry.get("title")
                    or entry.get("content")
                    or entry.get("step")
                    or entry.get("text")
                    or ""
                ).strip()
                if title:
                    items.append(
                        {
                            "id": str(entry.get("id") or f"ag-{idx + 1}"),
                            "title": title,
                            "status": str(entry.get("status") or "pending"),
                        }
                    )
        return ChecklistUpdateEvent(mode="replace", items=items)
    if norm in ("taskcreate", "task_create"):
        title = str(
            tool_input.get("subject")
            or tool_input.get("title")
            or tool_input.get("description")
            or ""
        ).strip()
        if not title:
            return None
        return ChecklistUpdateEvent(
            mode="add",
            items=[{"title": title, "status": "pending"}],
        )
    if norm in ("taskupdate", "task_update"):
        return ChecklistUpdateEvent(
            mode="update",
            items=[
                {
                    "id": str(tool_input.get("taskId") or tool_input.get("id") or ""),
                    "title": str(
                        tool_input.get("subject") or tool_input.get("title") or ""
                    ),
                    "status": str(tool_input.get("status") or ""),
                }
            ],
        )
    return None


def _extract_full_text(raw: Any, limit: int = 50_000) -> str:
    if raw is None:
        return ""
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif isinstance(item, dict):
                parts.append(json.dumps(item, ensure_ascii=False))
            else:
                parts.append(str(item))
        text = "\n".join(parts)
    elif isinstance(raw, dict):
        text = json.dumps(raw, indent=2, ensure_ascii=False)
    else:
        text = str(raw)
    text = text.replace("\r\n", "\n").strip("\n")
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _first_line_preview(raw: Any, limit: int = 120) -> str:
    text = _extract_full_text(raw, limit=2000).strip()
    if not text:
        return ""
    first = text.splitlines()[0].strip()
    if len(first) > limit:
        return first[: limit - 1] + "…"
    return first


def _summarize_tool_input(name: str, params: dict[str, Any]) -> str:
    del name
    if not isinstance(params, dict) or not params:
        return ""
    for key in (
        "file_path",
        "TargetFile",
        "path",
        "command",
        "CommandLine",
        "pattern",
        "query",
        "AbsolutePath",
    ):
        if key in params and params[key]:
            return _first_line_preview(params[key], limit=90)
    for k, v in params.items():
        if v is not None and v != "":
            return f"{k}={_first_line_preview(v, limit=70)}"
    return ""


def _has_flag(argv: list[str], *flags: str) -> bool:
    for arg in argv:
        for f in flags:
            if arg == f or arg.startswith(f + "="):
                return True
    return False


def build_claude_argv(
    cmd: list[str],
    model: str | None = None,
    permission_mode: str | None = None,
    continue_session: bool = False,
    resume_id: str | None = None,
    append_system_prompt: str | None = None,
) -> list[str]:
    argv = list(cmd)
    if not _has_flag(argv, "-p", "--print"):
        argv.append("-p")
    if not _has_flag(argv, "--output-format"):
        argv.extend(["--output-format", "stream-json"])
    if not _has_flag(argv, "--input-format"):
        argv.extend(["--input-format", "stream-json"])
    if not _has_flag(argv, "--verbose"):
        argv.append("--verbose")
    if not _has_flag(argv, "--include-partial-messages"):
        argv.append("--include-partial-messages")
    if not _has_flag(argv, "--permission-prompt-tool"):
        argv.extend(["--permission-prompt-tool", "stdio"])
    if model and not _has_flag(argv, "--model"):
        argv.extend(["--model", model])
    if permission_mode and not _has_flag(argv, "--permission-mode", "--dangerously-skip-permissions"):
        if permission_mode == "bypassPermissions":
            argv.extend(["--permission-mode", "bypassPermissions", "--dangerously-skip-permissions"])
        else:
            argv.extend(["--permission-mode", permission_mode])
    if resume_id and not _has_flag(argv, "-r", "--resume"):
        argv.extend(["--resume", resume_id])
    elif continue_session and not _has_flag(argv, "-c", "--continue"):
        argv.append("--continue")
    if append_system_prompt and not _has_flag(argv, "--append-system-prompt", "--system-prompt"):
        argv.extend(["--append-system-prompt", append_system_prompt])
    return argv


def _derive_agy_base_cmd(cmd: list[str]) -> list[str]:
    """Strip headless/streaming/session flags so sidecar calls work for binaries and scripts."""
    base: list[str] = []
    skip_next = False
    value_flags = {
        "--input-format",
        "--output-format",
        "--model",
        "--mode",
        "--effort",
        "--conversation",
    }
    bool_flags = {
        "-p",
        "--print",
        "--prompt",
        "--continue",
        "-c",
        "--sandbox",
        "--dangerously-skip-permissions",
    }

    for arg in cmd:
        if skip_next:
            skip_next = False
            continue
        if arg in value_flags:
            skip_next = True
            continue
        if any(arg.startswith(vf + "=") for vf in value_flags):
            continue
        if arg in bool_flags:
            continue
        base.append(arg)
    return base or list(cmd[:1])


def normalize_agy_mode(permission_mode: str | None) -> str | None:
    if not permission_mode:
        return None
    mapping = {
        "acceptEdits": "accept-edits",
        "accept-edits": "accept-edits",
        "auto": "auto",
        "plan": "plan",
        "default": "default",
        "bypassPermissions": "bypassPermissions",
    }
    return mapping.get(permission_mode, permission_mode)


def build_agy_argv(
    cmd: list[str],
    model: str | None = None,
    permission_mode: str | None = None,
    continue_session: bool = False,
    resume_id: str | None = None,
    effort: str | None = None,
    sandbox: bool = False,
) -> list[str]:
    # Never pass -p / --print alongside --input-format stream-json.
    argv: list[str] = []
    for arg in cmd:
        if arg in ("-p", "--print", "--prompt"):
            continue
        argv.append(arg)
    if not _has_flag(argv, "--input-format"):
        argv.extend(["--input-format", "stream-json"])
    if not _has_flag(argv, "--output-format"):
        argv.extend(["--output-format", "stream-json"])
    if model and not _has_flag(argv, "--model"):
        argv.extend(["--model", model])
    if effort and not _has_flag(argv, "--effort"):
        argv.extend(["--effort", effort])
    if sandbox and not _has_flag(argv, "--sandbox"):
        argv.append("--sandbox")

    norm_mode = normalize_agy_mode(permission_mode)
    if norm_mode and norm_mode != "default" and not _has_flag(
        argv, "--mode", "--dangerously-skip-permissions"
    ):
        if norm_mode == "bypassPermissions":
            argv.append("--dangerously-skip-permissions")
        else:
            argv.extend(["--mode", norm_mode])

    if resume_id and not _has_flag(argv, "--conversation"):
        argv.extend(["--conversation", resume_id])
    elif continue_session and not _has_flag(argv, "-c", "--continue"):
        argv.append("--continue")
    return argv


class AgentTransport(ABC):
    """Abstract interface for structured NDJSON agent transports."""

    @property
    @abstractmethod
    def transport_name(self) -> str: ...

    @property
    @abstractmethod
    def is_running(self) -> bool: ...

    @property
    @abstractmethod
    def pid(self) -> int | None: ...

    @property
    @abstractmethod
    def returncode(self) -> int | None: ...

    @property
    @abstractmethod
    def session_id(self) -> str | None: ...

    @abstractmethod
    async def start(self, rows: int = 36, cols: int = 100) -> None: ...

    @abstractmethod
    async def stop(self, timeout: float = 2.0) -> None: ...

    @abstractmethod
    async def restart(self, rows: int = 36, cols: int = 100) -> None: ...

    @abstractmethod
    def resize(self, rows: int, cols: int) -> None: ...

    @abstractmethod
    async def send_user_input(self, text: str) -> None: ...

    @abstractmethod
    def interrupt(self) -> None: ...

    @abstractmethod
    async def respond_permission(
        self,
        request_id: str,
        allow: bool,
        updated_input: dict[str, Any] | None = None,
        updated_permissions: list[Any] | None = None,
    ) -> None: ...

    async def interrupt_turn(self) -> bool:
        self.interrupt()
        return True

    async def set_model(self, model: str) -> bool:
        del model
        return False

    async def set_permission_mode(self, mode: str) -> bool:
        del mode
        return False

    async def respond_question(
        self,
        request_id: str,
        raw_input: dict[str, Any],
        answers: dict[str, str] | None,
    ) -> None:
        del request_id, raw_input, answers
        return None

    async def restart_with_options(
        self,
        *,
        model: str | None = ...,  # type: ignore[assignment]
        permission_mode: str | None = ...,  # type: ignore[assignment]
        resume_id: str | None = ...,  # type: ignore[assignment]
        continue_session: bool | None = None,
    ) -> None:
        del model, permission_mode, resume_id, continue_session
        await self.restart()


class NDJSONTransport(AgentTransport, ABC):
    """Base transport communicating via newline-delimited JSON over stdio pipes."""

    def __init__(
        self,
        cmd: list[str],
        cwd: Path,
        on_event: Callable[[AgentEvent], None],
        on_exit: Callable[[int], None],
        model: str | None = None,
        permission_mode: str | None = None,
        continue_session: bool = False,
        resume_id: str | None = None,
        effort: str | None = None,
        sandbox: bool = False,
        debug_log: Path | None = None,
        env: dict[str, str] | None = None,
        system_prompt: str | None = None,
    ) -> None:
        self.cmd = list(cmd)
        self.cwd = Path(cwd)
        self._on_event = on_event
        self._on_exit = on_exit
        self._model = model
        self._system_prompt = system_prompt
        self._permission_mode = permission_mode
        self._continue_session = continue_session
        self._resume_id = resume_id
        self._effort = effort
        self._sandbox = sandbox
        self._debug_log = Path(debug_log).expanduser() if debug_log else None
        self._extra_env = dict(env) if env else {}

        self._proc: asyncio.subprocess.Process | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._wait_task: asyncio.Task[None] | None = None
        self._sidecar_tasks: set[asyncio.Task[None]] = set()
        self._exit_notified = False
        self._returncode: int | None = None
        self._session_id: str | None = None

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def returncode(self) -> int | None:
        return self._returncode

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @abstractmethod
    def _launch_argv(self) -> list[str]: ...

    @abstractmethod
    def _handle_json(self, obj: dict[str, Any]) -> None: ...

    def _build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update(self._extra_env)
        return env

    def _log_debug(self, direction: str, payload: str) -> None:
        if self._debug_log is None:
            return
        try:
            self._debug_log.parent.mkdir(parents=True, exist_ok=True)
            ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            with self._debug_log.open("a", encoding="utf-8") as fh:
                fh.write(f"[{ts}] {direction} {payload}\n")
        except Exception:
            pass

    async def start(self, rows: int = 36, cols: int = 100) -> None:
        del rows, cols
        if self.is_running:
            return

        self._exit_notified = False
        self._returncode = None
        argv = self._launch_argv()
        self._log_debug("CMD", json.dumps(argv))

        self._proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=self.cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            env=self._build_env(),
        )
        self._stdout_task = asyncio.create_task(self._read_stdout_loop())
        self._stderr_task = asyncio.create_task(self._read_stderr_loop())
        self._wait_task = asyncio.create_task(self._await_exit())

    async def _read_stdout_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        stream = self._proc.stdout
        buf = bytearray()
        try:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        break
                    raw_line = bytes(buf[:nl])
                    del buf[: nl + 1]
                    self._process_raw_line(raw_line)
            if buf:
                self._process_raw_line(bytes(buf))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._on_event(NoticeEvent(f"Stream read error: {exc}", is_error=True))

    def _process_raw_line(self, raw_line: bytes) -> None:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            return
        self._log_debug("<<<", line)
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return
        if isinstance(obj, dict):
            self._handle_json(obj)

    async def _read_stderr_loop(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        stream = self._proc.stderr
        buf = bytearray()
        try:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        break
                    raw_line = bytes(buf[:nl])
                    del buf[: nl + 1]
                    text = _strip_all_ansi(raw_line.decode("utf-8", errors="replace")).strip()
                    if text:
                        self._log_debug("!!!", text)
                        self._on_event(NoticeEvent(text, is_error=False))
            if buf:
                text = _strip_all_ansi(bytes(buf).decode("utf-8", errors="replace")).strip()
                if text:
                    self._log_debug("!!!", text)
                    self._on_event(NoticeEvent(text, is_error=False))
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _await_exit(self) -> None:
        if self._proc is None:
            return
        try:
            code = await self._proc.wait()
            if self._stdout_task is not None:
                await self._stdout_task
            if self._stderr_task is not None:
                await self._stderr_task
        except asyncio.CancelledError:
            return
        self._returncode = code
        if not self._exit_notified:
            self._exit_notified = True
            self._on_exit(code)

    async def _write_json(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None or not self.is_running:
            raise RuntimeError("Agent process is not running")
        encoded = json.dumps(payload, ensure_ascii=False)
        self._log_debug(">>>", encoded)
        data = (encoded + "\n").encode("utf-8")
        self._proc.stdin.write(data)
        await self._proc.stdin.drain()

    def resize(self, rows: int, cols: int) -> None:
        del rows, cols
        return None

    def interrupt(self) -> None:
        if self._proc is None or not self.is_running:
            return
        try:
            os.killpg(os.getpgid(self._proc.pid), signal.SIGINT)
        except OSError:
            pass

    async def stop(self, timeout: float = 2.0, *, suppress_exit: bool = False) -> None:
        if suppress_exit:
            self._exit_notified = True
        for task in list(self._sidecar_tasks):
            task.cancel()
        if self._sidecar_tasks:
            await asyncio.gather(*self._sidecar_tasks, return_exceptions=True)
            self._sidecar_tasks.clear()

        proc = self._proc
        if proc is None:
            return

        if proc.returncode is None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=0.35)
            except asyncio.TimeoutError:
                pass

        if proc.returncode is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass

        for task in (self._stdout_task, self._stderr_task, self._wait_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (self._stdout_task, self._stderr_task, self._wait_task) if t is not None),
            return_exceptions=True,
        )
        self._stdout_task = None
        self._stderr_task = None
        self._wait_task = None

        code = proc.returncode if proc.returncode is not None else 0
        self._returncode = code
        if not self._exit_notified:
            self._exit_notified = True
            self._on_exit(code)

    async def restart(
        self, rows: int = 36, cols: int = 100, *, suppress_exit: bool = False
    ) -> None:
        await self.stop(suppress_exit=suppress_exit)
        await self.start(rows=rows, cols=cols)

    async def restart_with_options(
        self,
        *,
        model: str | None = ...,  # type: ignore[assignment]
        permission_mode: str | None = ...,  # type: ignore[assignment]
        resume_id: str | None = ...,  # type: ignore[assignment]
        continue_session: bool | None = None,
    ) -> None:
        if model is not ...:
            self._model = model
        if permission_mode is not ...:
            self._permission_mode = permission_mode
        if resume_id is not ...:
            self._resume_id = resume_id
        if continue_session is not None:
            self._continue_session = continue_session
        await self.restart(suppress_exit=True)


class ClaudeStreamTransport(NDJSONTransport):
    """Structured NDJSON transport for Claude Code (`claude -p --output-format stream-json`)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._streamed_in_turn = False
        self._streamed_thinking_in_turn = False
        self._rendered_any_text_in_turn = False
        self._seen_tool_ids: set[str] = set()
        self._tool_names_by_id: dict[str, str] = {}
        self._pending_controls: dict[str, tuple[str, str]] = {}
        self._context_window: int | None = None

    @property
    def transport_name(self) -> str:
        return "claude-stream"

    def _launch_argv(self) -> list[str]:
        return build_claude_argv(
            self.cmd,
            model=self._model,
            permission_mode=self._permission_mode,
            continue_session=self._continue_session,
            resume_id=self._resume_id,
            append_system_prompt=self._system_prompt,
        )

    def _build_env(self) -> dict[str, str]:
        env = super()._build_env()
        # Avoid nested-session detection when launched from inside Claude Code.
        env.pop("CLAUDECODE", None)
        return env

    def _default_context_window(self) -> int:
        if self._context_window is not None:
            return self._context_window
        model_l = (self._model or "").lower()
        if "1m" in model_l:
            return 1_000_000
        return 200_000

    async def _send_control_request(self, subtype: str, value: str = "", **extra: Any) -> str:
        rid = f"ctrl_{uuid.uuid4().hex[:10]}"
        self._pending_controls[rid] = (subtype, value)
        req_body: dict[str, Any] = {"subtype": subtype}
        req_body.update(extra)
        await self._write_json(
            {
                "type": "control_request",
                "request_id": rid,
                "request": req_body,
            }
        )
        return rid

    async def interrupt_turn(self) -> bool:
        if not self.is_running:
            return False
        await self._send_control_request("interrupt")
        return True

    async def set_model(self, model: str) -> bool:
        if not self.is_running:
            self._model = model
            return False
        await self._send_control_request("set_model", value=model, model=model)
        self._model = model
        return True

    async def set_permission_mode(self, mode: str) -> bool:
        if not self.is_running:
            self._permission_mode = mode
            return False
        await self._send_control_request("set_permission_mode", value=mode, mode=mode)
        self._permission_mode = mode
        return True

    async def send_user_input(self, text: str) -> None:
        self._streamed_in_turn = False
        self._streamed_thinking_in_turn = False
        self._rendered_any_text_in_turn = False
        await self._write_json(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": text}],
                },
            }
        )

    async def respond_permission(
        self,
        request_id: str,
        allow: bool,
        updated_input: dict[str, Any] | None = None,
        updated_permissions: list[Any] | None = None,
    ) -> None:
        if allow:
            resp: dict[str, Any] = {
                "behavior": "allow",
                "updatedInput": updated_input if updated_input is not None else {},
            }
            if updated_permissions:
                resp["updatedPermissions"] = updated_permissions
        else:
            resp = {
                "behavior": "deny",
                "message": "Denied by user in agwrap",
                "interrupt": False,
            }

        await self._write_json(
            {
                "type": "control_response",
                "response": {
                    "request_id": request_id,
                    "subtype": "success",
                    "response": resp,
                },
            }
        )

    async def respond_question(
        self,
        request_id: str,
        raw_input: dict[str, Any],
        answers: dict[str, str] | None,
    ) -> None:
        if answers is not None:
            updated = dict(raw_input)
            updated["answers"] = answers
            resp: dict[str, Any] = {
                "behavior": "allow",
                "updatedInput": updated,
            }
        else:
            resp = {
                "behavior": "deny",
                "message": "User dismissed the question in agwrap",
                "interrupt": False,
            }

        await self._write_json(
            {
                "type": "control_response",
                "response": {
                    "request_id": request_id,
                    "subtype": "success",
                    "response": resp,
                },
            }
        )

    def _emit_context_from_usage(self, usage: dict[str, Any] | None) -> None:
        if not isinstance(usage, dict) or not usage:
            return
        ctx = sum(
            int(usage[k])
            for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
            if isinstance(usage.get(k), (int, float))
        )
        if ctx > 0:
            self._on_event(
                ContextUsageEvent(
                    context_tokens=ctx,
                    context_window=self._default_context_window(),
                )
            )

    def _handle_json(self, obj: dict[str, Any]) -> None:
        msg_type = obj.get("type")

        if msg_type == "system":
            subtype = obj.get("subtype")
            if subtype == "init":
                sid = str(obj.get("session_id") or "")
                self._session_id = sid
                if obj.get("model"):
                    self._model = str(obj["model"])
                if obj.get("permissionMode"):
                    self._permission_mode = str(obj["permissionMode"])
                self._streamed_in_turn = False
                self._streamed_thinking_in_turn = False
                self._rendered_any_text_in_turn = False
                raw_cmds = obj.get("slash_commands") or []
                cmds = [
                    c if str(c).startswith("/") else f"/{c}"
                    for c in raw_cmds
                    if isinstance(c, str) and c.strip()
                ]
                self._on_event(
                    SessionInitEvent(
                        session_id=sid,
                        model=obj.get("model"),
                        permission_mode=obj.get("permissionMode"),
                        tools=list(obj.get("tools") or []),
                        slash_commands=cmds,
                    )
                )
            elif subtype == "status":
                pm = obj.get("permissionMode")
                if isinstance(pm, str) and pm:
                    prev_pm = self._permission_mode
                    self._permission_mode = pm
                    if prev_pm != pm:
                        self._on_event(ControlAckEvent("set_permission_mode", ok=True, value=pm))
                raw_status = obj.get("status")
                if isinstance(raw_status, str) and raw_status.strip():
                    self._on_event(ActivityEvent("thinking", raw_status.strip()))
            return

        if msg_type == "stream_event":
            ev = obj.get("event") or {}
            ev_type = ev.get("type")
            if ev_type == "message_start":
                msg = ev.get("message") or {}
                self._emit_context_from_usage(msg.get("usage"))
            elif ev_type == "message_delta":
                self._emit_context_from_usage(ev.get("usage"))
            elif ev_type == "content_block_delta":
                delta = ev.get("delta") or {}
                dtype = delta.get("type")
                if dtype == "text_delta":
                    chunk = delta.get("text")
                    if chunk:
                        self._streamed_in_turn = True
                        self._rendered_any_text_in_turn = True
                        self._on_event(TextDeltaEvent(str(chunk)))
                elif dtype == "thinking_delta":
                    tchunk = delta.get("thinking")
                    if tchunk:
                        self._streamed_thinking_in_turn = True
                        self._on_event(ThinkingDeltaEvent(str(tchunk)))
            return

        if msg_type == "assistant":
            message = obj.get("message") or {}
            blocks = message.get("content") or []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "thinking":
                    thk = str(block.get("thinking") or "")
                    if self._streamed_thinking_in_turn:
                        self._streamed_thinking_in_turn = False
                    elif thk:
                        self._on_event(ThinkingBlockEvent(thk))
                elif btype == "text":
                    txt = str(block.get("text") or "")
                    if self._streamed_in_turn:
                        self._streamed_in_turn = False
                    elif txt:
                        self._rendered_any_text_in_turn = True
                        self._on_event(AssistantMessageEvent(txt))
                elif btype == "tool_use":
                    tid = str(block.get("id") or "")
                    tname = str(block.get("name") or "tool")
                    if tid and tid in self._seen_tool_ids:
                        continue
                    if tid:
                        self._seen_tool_ids.add(tid)
                        self._tool_names_by_id[tid] = tname
                    tinput = block.get("input") or {}
                    self._on_event(
                        ToolCallEvent(
                            tool_id=tid,
                            name=tname,
                            summary=_summarize_tool_input(tname, tinput),
                            is_edit=_is_edit_tool(tname),
                        )
                    )
                    chk_ev = _extract_checklist_event(tname, tinput)
                    if chk_ev is not None:
                        self._on_event(chk_ev)
            return

        if msg_type == "user":
            message = obj.get("message") or {}
            blocks = message.get("content") or []
            if isinstance(blocks, list):
                for block in blocks:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_result":
                        tid = str(block.get("tool_use_id") or "")
                        tname = self._tool_names_by_id.get(tid, "tool")
                        is_err = bool(block.get("is_error"))
                        raw_content = block.get("content")
                        self._on_event(
                            ToolResultEvent(
                                tool_id=tid,
                                name=tname,
                                output_preview=_first_line_preview(raw_content),
                                full_output=_extract_full_text(raw_content, limit=50_000),
                                is_error=is_err,
                            )
                        )
            return

        if msg_type == "control_response":
            resp = obj.get("response") or {}
            rid = str(resp.get("request_id") or "")
            if rid and rid in self._pending_controls:
                subtype, val = self._pending_controls.pop(rid)
                is_err = resp.get("subtype") == "error"
                self._on_event(
                    ControlAckEvent(
                        subtype=subtype,
                        ok=not is_err,
                        value=val,
                        error=str(resp.get("error")) if resp.get("error") else None,
                    )
                )
            return

        if msg_type == "control_request":
            req = obj.get("request") or {}
            if req.get("subtype") == "can_use_tool":
                req_id = str(obj.get("request_id") or "")
                tname = str(req.get("tool_name") or "tool")
                raw_input = req.get("input")
                if not isinstance(raw_input, dict):
                    raw_input = {}

                if tname == "AskUserQuestion" and isinstance(raw_input.get("questions"), list):
                    questions: list[ClarifyingQuestion] = []
                    for q in raw_input["questions"]:
                        if not isinstance(q, dict):
                            continue
                        opts: list[QuestionOption] = []
                        for opt in q.get("options") or []:
                            if isinstance(opt, dict):
                                opts.append(
                                    QuestionOption(
                                        label=str(opt.get("label") or ""),
                                        description=str(opt.get("description") or ""),
                                    )
                                )
                        questions.append(
                            ClarifyingQuestion(
                                question=str(q.get("question") or ""),
                                header=str(q.get("header") or ""),
                                options=opts,
                                multi_select=bool(q.get("multiSelect")),
                            )
                        )
                    if questions:
                        self._on_event(
                            AskUserQuestionEvent(
                                request_id=req_id,
                                questions=questions,
                                raw_input=raw_input,
                            )
                        )
                        return

                suggestions = req.get("permission_suggestions")
                if not isinstance(suggestions, list):
                    suggestions = []
                reason_raw = req.get("decision_reason") or req.get("description")
                reason = _strip_all_ansi(str(reason_raw)).strip() if reason_raw else None
                self._on_event(
                    PermissionRequestEvent(
                        request_id=req_id,
                        tool_name=tname,
                        summary=_summarize_tool_input(tname, raw_input),
                        raw_input=raw_input,
                        suggestions=suggestions,
                        reason=reason,
                    )
                )
            return

        if msg_type == "result":
            self._streamed_in_turn = False
            self._streamed_thinking_in_turn = False
            is_err = bool(obj.get("is_error"))
            subtype = str(obj.get("subtype") or ("error" if is_err else "success"))
            dur_ms = obj.get("duration_ms")
            duration_s = (float(dur_ms) / 1000.0) if isinstance(dur_ms, (int, float)) else None
            usage = obj.get("usage") or {}
            total_tokens: int | None = None
            ctx_tokens: int | None = None
            if isinstance(usage, dict) and usage:
                tok_sum = sum(
                    int(usage[k])
                    for k in (
                        "input_tokens",
                        "output_tokens",
                        "cache_read_input_tokens",
                        "cache_creation_input_tokens",
                    )
                    if isinstance(usage.get(k), (int, float))
                )
                if tok_sum > 0:
                    total_tokens = tok_sum
                ctx_sum = sum(
                    int(usage[k])
                    for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
                    if isinstance(usage.get(k), (int, float))
                )
                if ctx_sum > 0:
                    ctx_tokens = ctx_sum

            model_usage = obj.get("modelUsage")
            if isinstance(model_usage, dict):
                for m_info in model_usage.values():
                    if isinstance(m_info, dict) and isinstance(m_info.get("contextWindow"), (int, float)):
                        self._context_window = int(m_info["contextWindow"])
                        break

            res_text = obj.get("result")
            fallback = (
                str(res_text)
                if (res_text and not is_err and not self._rendered_any_text_in_turn)
                else None
            )
            self._rendered_any_text_in_turn = False
            self._on_event(
                TurnResultEvent(
                    status=subtype,
                    duration_s=duration_s,
                    num_turns=obj.get("num_turns"),
                    cost_usd=obj.get("total_cost_usd"),
                    total_tokens=total_tokens,
                    context_tokens=ctx_tokens,
                    context_window=self._default_context_window() if ctx_tokens else None,
                    error=str(res_text) if is_err and res_text else None,
                    fallback_text=fallback,
                )
            )


class AgyStreamTransport(NDJSONTransport):
    """Structured NDJSON transport for Google Antigravity CLI (`agy`)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._base_cmd = _derive_agy_base_cmd(self.cmd)
        self._emitted_tool_steps: set[int] = set()
        self._rendered_any_text_in_turn = False
        self._turn_active: bool = False
        self._silent_reinit: bool = False
        self._sent_system_prompt: bool = False

    @property
    def transport_name(self) -> str:
        return "agy-stream"

    def _launch_argv(self) -> list[str]:
        return build_agy_argv(
            self.cmd,
            model=self._model,
            permission_mode=self._permission_mode,
            continue_session=self._continue_session,
            resume_id=self._resume_id,
            effort=self._effort,
            sandbox=self._sandbox,
        )

    async def set_model(self, model: str) -> bool:
        self._model = model
        if self.is_running:
            rid = self._session_id
            self._silent_reinit = True
            await self.restart_with_options(
                model=model,
                resume_id=rid,
                continue_session=(False if rid else self._continue_session),
            )
            self._on_event(ControlAckEvent("set_model", ok=True, value=model))
        return True

    async def set_permission_mode(self, mode: str) -> bool:
        norm = normalize_agy_mode(mode) or mode
        self._permission_mode = norm
        if self.is_running:
            rid = self._session_id
            self._silent_reinit = True
            await self.restart_with_options(
                permission_mode=norm,
                resume_id=rid,
                continue_session=(False if rid else self._continue_session),
            )
            self._on_event(ControlAckEvent("set_permission_mode", ok=True, value=norm))
        return True

    async def send_user_input(self, text: str) -> None:
        stripped = text.strip()
        head = stripped.split(maxsplit=1)[0].lower() if stripped else ""

        if head in AGY_SIDECAR_COMMANDS:
            if head in ("/usage", "/quota"):
                task = asyncio.create_task(self._run_usage_sidecar(label=head))
                self._sidecar_tasks.add(task)
                task.add_done_callback(self._sidecar_tasks.discard)
                return

            if head == "/models":
                sidecar_args = [*self._base_cmd, "models"]
            elif head == "/agents":
                sidecar_args = [*self._base_cmd, "agents"]
            elif head == "/changelog":
                sidecar_args = [*self._base_cmd, "changelog"]
            elif head == "/conversations":
                sidecar_args = [*self._base_cmd, "conversations", "list"]
            elif head == "/model":
                sidecar_args = [*self._base_cmd, "models"]
            else:
                sidecar_args = [*self._base_cmd, "-p", stripped]

            task = asyncio.create_task(self._run_sidecar(sidecar_args, label=head))
            self._sidecar_tasks.add(task)
            task.add_done_callback(self._sidecar_tasks.discard)
            return

        self._rendered_any_text_in_turn = False
        self._turn_active = True
        payload_text = text
        if self._system_prompt and not self._sent_system_prompt:
            self._sent_system_prompt = True
            payload_text = f"{self._system_prompt}\n\n{text}"
        await self._write_json(
            {
                "event": "user",
                "message": {"content": payload_text},
            }
        )

    async def _run_usage_sidecar(self, label: str) -> None:
        async def _exec(argv: list[str]) -> tuple[int | None, str, str]:
            self._log_debug("SIDECAR", json.dumps(argv))
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=self.cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._build_env(),
            )
            stdout_b, stderr_b = await proc.communicate()
            out_txt = _strip_all_ansi(stdout_b.decode("utf-8", errors="replace")).strip()
            err_txt = _strip_all_ansi(stderr_b.decode("utf-8", errors="replace")).strip()
            return proc.returncode, out_txt, err_txt

        try:
            rc, out_txt, err_txt = await _exec([*self._base_cmd, "usage", "--json"])
            if rc == 0 and out_txt:
                try:
                    parsed = json.loads(out_txt)
                    self._on_event(
                        UsageReportEvent(
                            title="Antigravity Quotas",
                            data=parsed,
                            raw_text=out_txt,
                        )
                    )
                    return
                except json.JSONDecodeError:
                    pass

            rc2, out_txt2, err_txt2 = await _exec([*self._base_cmd, "usage"])
            if out_txt2:
                try:
                    parsed2 = json.loads(out_txt2)
                    self._on_event(
                        UsageReportEvent(
                            title="Antigravity Quotas",
                            data=parsed2,
                            raw_text=out_txt2,
                        )
                    )
                except json.JSONDecodeError:
                    self._on_event(
                        UsageReportEvent(
                            title="Antigravity Quotas",
                            raw_text=out_txt2,
                        )
                    )
                return

            err = err_txt2 or err_txt or f"{label} completed (exit {rc2})."
            self._on_event(NoticeEvent(err, is_error=(rc2 != 0)))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._on_event(NoticeEvent(f"Sidecar {label} failed: {exc}", is_error=True))

    async def _run_sidecar(self, argv: list[str], label: str) -> None:
        self._log_debug("SIDECAR", json.dumps(argv))
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=self.cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._build_env(),
            )
            stdout_b, stderr_b = await proc.communicate()
            out_txt = _strip_all_ansi(stdout_b.decode("utf-8", errors="replace")).strip()
            err_txt = _strip_all_ansi(stderr_b.decode("utf-8", errors="replace")).strip()
            if out_txt:
                for line in out_txt.splitlines():
                    self._on_event(NoticeEvent(line))
            elif err_txt:
                self._on_event(NoticeEvent(err_txt, is_error=(proc.returncode != 0)))
            else:
                self._on_event(NoticeEvent(f"{label} completed (exit {proc.returncode})."))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._on_event(NoticeEvent(f"Sidecar {label} failed: {exc}", is_error=True))

    async def respond_permission(
        self,
        request_id: str,
        allow: bool,
        updated_input: dict[str, Any] | None = None,
        updated_permissions: list[Any] | None = None,
    ) -> None:
        del request_id, allow, updated_input, updated_permissions
        return None

    def _emit_agy_context(self, usage: Any) -> int | None:
        if not isinstance(usage, dict):
            return None
        inp = usage.get("input_tokens")
        if isinstance(inp, (int, float)) and inp > 0:
            ctx = int(inp)
            self._on_event(ContextUsageEvent(context_tokens=ctx, context_window=1_000_000))
            return ctx
        return None

    def _handle_json(self, obj: dict[str, Any]) -> None:
        ev_name = obj.get("event")

        if ev_name == "init":
            cid = str(obj.get("conversation_id") or "")
            init = obj.get("init") or {}
            silent = self._silent_reinit
            self._silent_reinit = False
            self._turn_active = False
            self._session_id = cid
            if init.get("model") and not (silent and self._model):
                self._model = str(init["model"])
            if init.get("permission_mode") and not (silent and self._permission_mode):
                self._permission_mode = str(init["permission_mode"])
            self._emitted_tool_steps.clear()
            self._rendered_any_text_in_turn = False
            self._on_event(
                SessionInitEvent(
                    session_id=cid,
                    model=self._model if silent and self._model else init.get("model"),
                    permission_mode=(
                        self._permission_mode
                        if silent and self._permission_mode
                        else init.get("permission_mode")
                    ),
                    tools=list(init.get("tools") or []),
                    silent=silent,
                )
            )
            return

        if ev_name == "step_update":
            su = obj.get("step_update") or {}
            step_type = su.get("step_type")
            state = su.get("state")
            step_idx = su.get("step_index", -1)

            self._emit_agy_context(su.get("usage"))
            if not self._turn_active:
                return

            if step_type == "user_input":
                self._on_event(ActivityEvent("thinking", "Reasoning..."))
            elif step_type in ("thinking", "thought", "plan", "planner_response"):
                thk = su.get("thinking_delta") or su.get("thought") or su.get("text_delta")
                if thk:
                    self._on_event(ThinkingDeltaEvent(str(thk)))
            elif step_type == "agent_response":
                thk = su.get("thinking_delta") or su.get("thought")
                if thk:
                    self._on_event(ThinkingDeltaEvent(str(thk)))
                delta = su.get("text_delta")
                if delta:
                    self._rendered_any_text_in_turn = True
                    self._on_event(TextDeltaEvent(str(delta)))
            elif step_type == "tool":
                tool_info = su.get("tool_info") or {}
                t_name = str(su.get("tool_name") or tool_info.get("name") or "tool")
                params = tool_info.get("parameters") or {}
                tid = f"step-{step_idx}"
                if isinstance(step_idx, int) and step_idx not in self._emitted_tool_steps:
                    self._emitted_tool_steps.add(step_idx)
                    self._on_event(
                        ToolCallEvent(
                            tool_id=tid,
                            name=t_name,
                            summary=_summarize_tool_input(t_name, params),
                            is_edit=_is_edit_tool(t_name),
                        )
                    )
                    chk_ev = _extract_checklist_event(t_name, params)
                    if chk_ev is not None:
                        self._on_event(chk_ev)
                if state == "DONE":
                    err_obj = tool_info.get("error")
                    is_err = bool(err_obj)
                    raw_out = (
                        err_obj.get("message") if isinstance(err_obj, dict)
                        else err_obj if err_obj
                        else tool_info.get("output")
                    )
                    self._on_event(
                        ToolResultEvent(
                            tool_id=tid,
                            name=t_name,
                            output_preview=_first_line_preview(raw_out),
                            full_output=_extract_full_text(raw_out, limit=50_000),
                            is_error=is_err,
                        )
                    )

            sub_info = su.get("subagent_info")
            if isinstance(sub_info, dict) and sub_info.get("subagents"):
                subs = sub_info["subagents"]
                names = [
                    str(s.get("role") or s.get("type_name") or "subagent")
                    for s in subs
                    if isinstance(s, dict)
                ]
                summary = ", ".join(names[:4])
                if len(names) > 4:
                    summary += f" (+{len(names) - 4})"
                suffix = f": {summary}" if summary else ""
                self._on_event(NoticeEvent(f"Subagents ({len(subs)}){suffix}"))
            return

        if ev_name == "result":
            res = obj.get("result") or {}
            status = str(res.get("status") or "SUCCESS")
            usage = res.get("usage") or {}
            total_tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
            ctx_tokens = self._emit_agy_context(usage)
            resp_text = res.get("response")
            fallback = (
                str(resp_text)
                if (resp_text and status == "SUCCESS" and not self._rendered_any_text_in_turn)
                else None
            )
            self._rendered_any_text_in_turn = False
            self._emitted_tool_steps.clear()
            self._turn_active = False
            self._on_event(
                TurnResultEvent(
                    status=status,
                    duration_s=res.get("duration_seconds"),
                    num_turns=res.get("num_turns"),
                    total_tokens=total_tokens,
                    context_tokens=ctx_tokens,
                    context_window=1_000_000 if ctx_tokens else None,
                    error=res.get("error"),
                    fallback_text=fallback,
                )
            )


def create_transport(
    adapter: AgentAdapter,
    cmd: list[str],
    cwd: Path,
    on_event: Callable[[AgentEvent], None],
    on_exit: Callable[[int], None],
    transport_override: str | None = None,
    model: str | None = None,
    permission_mode: str | None = None,
    continue_session: bool = False,
    resume_id: str | None = None,
    effort: str | None = None,
    sandbox: bool = False,
    debug_log: Path | None = None,
    env: dict[str, str] | None = None,
    system_prompt: str | None = None,
) -> AgentTransport:
    """Instantiate the structured NDJSON transport for Claude Code or Antigravity CLI."""
    chosen = (
        transport_override
        if transport_override and transport_override != "auto"
        else adapter.transport
    )

    if chosen == "claude-stream":
        return ClaudeStreamTransport(
            cmd=cmd,
            cwd=cwd,
            on_event=on_event,
            on_exit=on_exit,
            model=model,
            permission_mode=permission_mode,
            continue_session=continue_session,
            resume_id=resume_id,
            effort=effort,
            sandbox=sandbox,
            debug_log=debug_log,
            env=env,
            system_prompt=system_prompt,
        )
    if chosen == "agy-stream":
        return AgyStreamTransport(
            cmd=cmd,
            cwd=cwd,
            on_event=on_event,
            on_exit=on_exit,
            model=model,
            permission_mode=permission_mode,
            continue_session=continue_session,
            resume_id=resume_id,
            effort=effort,
            sandbox=sandbox,
            debug_log=debug_log,
            env=env,
            system_prompt=system_prompt,
        )
    raise ValueError(f"Unsupported transport '{chosen}'. Supported: claude-stream, agy-stream.")
