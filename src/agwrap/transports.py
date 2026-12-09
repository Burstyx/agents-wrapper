"""Agent transport abstractions: PTY, Claude stream-json, and Antigravity (agy) stream-json."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

from agwrap.adapters import AgentAdapter
from agwrap.events import (
    ActivityEvent,
    AgentEvent,
    AssistantMessageEvent,
    NoticeEvent,
    PermissionRequestEvent,
    RawLineEvent,
    SessionInitEvent,
    TextDeltaEvent,
    ThinkingBlockEvent,
    ThinkingDeltaEvent,
    ToolCallEvent,
    ToolResultEvent,
    TurnResultEvent,
)
from agwrap.process import PTYAgentProcess, clean_pty_text

_ANSI_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")

EDIT_TOOL_NAMES = {
    "edit",
    "write",
    "multiedit",
    "notebookedit",
    "bash",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "run_command",
}

AGY_SIDECAR_COMMANDS = {
    "/usage",
    "/credits",
    "/changelog",
    "/models",
    "/agents",
    "/context",
    "/permissions",
    "/diff",
    "/model",
}


def _strip_all_ansi(text: str) -> str:
    return _ANSI_SGR_RE.sub("", clean_pty_text(text))


def _is_edit_tool(name: str) -> bool:
    return name.strip().lower() in EDIT_TOOL_NAMES


def _first_line_preview(raw: Any, limit: int = 120) -> str:
    if raw is None:
        return ""
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            else:
                parts.append(str(item))
        text = " ".join(parts)
    else:
        text = str(raw)
    text = text.strip().replace("\r\n", "\n")
    if not text:
        return ""
    first = text.splitlines()[0].strip()
    if len(first) > limit:
        return first[: limit - 1] + "…"
    return first


def _summarize_tool_input(name: str, params: dict[str, Any]) -> str:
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
    # Fallback to first short key=value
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
    if permission_mode and not _has_flag(argv, "--permission-mode"):
        argv.extend(["--permission-mode", permission_mode])
    return argv


def _derive_agy_base_cmd(cmd: list[str]) -> list[str]:
    """Strip headless/streaming flags from cmd so sidecar calls work for binaries and scripts."""
    base: list[str] = []
    skip_next = False
    value_flags = {"--input-format", "--output-format", "--model", "--mode"}
    bool_flags = {"-p", "--print", "--prompt", "--dangerously-skip-permissions"}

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


def build_agy_argv(
    cmd: list[str],
    model: str | None = None,
    permission_mode: str | None = None,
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
    if permission_mode and not _has_flag(argv, "--mode", "--dangerously-skip-permissions"):
        if permission_mode == "bypassPermissions":
            argv.append("--dangerously-skip-permissions")
        else:
            argv.extend(["--mode", permission_mode])
    return argv


class AgentTransport(ABC):
    """Abstract interface for PTY and structured NDJSON agent transports."""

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


class PTYTransport(AgentTransport):
    """Transport wrapping an interactive CLI inside a real PTY."""

    def __init__(
        self,
        cmd: list[str],
        cwd: Path,
        on_event: Callable[[AgentEvent], None],
        on_exit: Callable[[int], None],
        disable_echo: bool = True,
        env: dict[str, str] | None = None,
    ) -> None:
        self._on_event = on_event
        self._proc = PTYAgentProcess(
            cmd=cmd,
            cwd=cwd,
            on_output=lambda chunk: self._on_event(RawLineEvent(chunk)),
            on_exit=on_exit,
            disable_echo=disable_echo,
            env=env,
        )

    @property
    def transport_name(self) -> str:
        return "pty"

    @property
    def is_running(self) -> bool:
        return self._proc.is_running

    @property
    def pid(self) -> int | None:
        return self._proc.pid

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode

    @property
    def session_id(self) -> str | None:
        return None

    async def start(self, rows: int = 36, cols: int = 100) -> None:
        await self._proc.start(rows=rows, cols=cols)

    async def stop(self, timeout: float = 2.0) -> None:
        await self._proc.stop(timeout=timeout)

    async def restart(self, rows: int = 36, cols: int = 100) -> None:
        await self._proc.restart(rows=rows, cols=cols)

    def resize(self, rows: int, cols: int) -> None:
        self._proc.resize(rows, cols)

    async def send_user_input(self, text: str) -> None:
        self._proc.send_line(text)

    def interrupt(self) -> None:
        self._proc.interrupt()

    async def respond_permission(
        self,
        request_id: str,
        allow: bool,
        updated_input: dict[str, Any] | None = None,
        updated_permissions: list[Any] | None = None,
    ) -> None:
        return None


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
        env: dict[str, str] | None = None,
    ) -> None:
        self.cmd = list(cmd)
        self.cwd = Path(cwd)
        self._on_event = on_event
        self._on_exit = on_exit
        self._model = model
        self._permission_mode = permission_mode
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

    async def start(self, rows: int = 36, cols: int = 100) -> None:
        if self.is_running:
            return

        self._exit_notified = False
        self._returncode = None
        argv = self._launch_argv()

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
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            # Skip partial/malformed lines cleanly without crashing the stream.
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
                        self._on_event(NoticeEvent(text, is_error=False))
            if buf:
                text = _strip_all_ansi(bytes(buf).decode("utf-8", errors="replace")).strip()
                if text:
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
        data = (json.dumps(payload) + "\n").encode("utf-8")
        self._proc.stdin.write(data)
        await self._proc.stdin.drain()

    def resize(self, rows: int, cols: int) -> None:
        return None

    def interrupt(self) -> None:
        if self._proc is None or not self.is_running:
            return
        try:
            os.killpg(os.getpgid(self._proc.pid), signal.SIGINT)
        except OSError:
            pass

    async def stop(self, timeout: float = 2.0) -> None:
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

    async def restart(self, rows: int = 36, cols: int = 100) -> None:
        await self.stop()
        await self.start(rows=rows, cols=cols)


class ClaudeStreamTransport(NDJSONTransport):
    """Structured NDJSON transport for Claude Code (`claude -p --output-format stream-json`)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._streamed_in_turn = False
        self._streamed_thinking_in_turn = False
        self._rendered_any_text_in_turn = False
        self._seen_tool_ids: set[str] = set()
        self._tool_names_by_id: dict[str, str] = {}

    @property
    def transport_name(self) -> str:
        return "claude-stream"

    def _launch_argv(self) -> list[str]:
        return build_claude_argv(
            self.cmd,
            model=self._model,
            permission_mode=self._permission_mode,
        )

    def _build_env(self) -> dict[str, str]:
        env = super()._build_env()
        # Avoid nested-session detection when launched from inside Claude Code.
        env.pop("CLAUDECODE", None)
        return env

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

    def _handle_json(self, obj: dict[str, Any]) -> None:
        msg_type = obj.get("type")

        if msg_type == "system":
            subtype = obj.get("subtype")
            if subtype == "init":
                sid = str(obj.get("session_id") or "")
                self._session_id = sid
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
                status_val = str(obj.get("status") or "Working...")
                self._on_event(ActivityEvent("thinking", status_val))
            return

        if msg_type == "stream_event":
            ev = obj.get("event") or {}
            if ev.get("type") == "content_block_delta":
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
                        # Text was already streamed via content_block_delta.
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
                        preview = _first_line_preview(block.get("content"))
                        self._on_event(
                            ToolResultEvent(
                                tool_id=tid,
                                name=tname,
                                output_preview=preview,
                                is_error=is_err,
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

    @property
    def transport_name(self) -> str:
        return "agy-stream"

    def _launch_argv(self) -> list[str]:
        return build_agy_argv(
            self.cmd,
            model=self._model,
            permission_mode=self._permission_mode,
        )

    async def send_user_input(self, text: str) -> None:
        stripped = text.strip()
        head = stripped.split(maxsplit=1)[0].lower() if stripped else ""

        if head in AGY_SIDECAR_COMMANDS:
            if head == "/models":
                sidecar_args = [*self._base_cmd, "models"]
            elif head == "/agents":
                sidecar_args = [*self._base_cmd, "agents"]
            elif head == "/model":
                if " " in stripped:
                    self._on_event(
                        NoticeEvent(
                            "In stream mode, pass --model <slug> and restart to switch models. Listing available models:",
                        )
                    )
                sidecar_args = [*self._base_cmd, "models"]
            else:
                sidecar_args = [*self._base_cmd, "-p", stripped]

            task = asyncio.create_task(self._run_sidecar(sidecar_args, label=head))
            self._sidecar_tasks.add(task)
            task.add_done_callback(self._sidecar_tasks.discard)
            return

        self._rendered_any_text_in_turn = False
        await self._write_json(
            {
                "event": "user",
                "message": {"content": text},
            }
        )

    async def _run_sidecar(self, argv: list[str], label: str) -> None:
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
        return None

    def _handle_json(self, obj: dict[str, Any]) -> None:
        ev_name = obj.get("event")

        if ev_name == "init":
            cid = str(obj.get("conversation_id") or "")
            init = obj.get("init") or {}
            self._session_id = cid
            self._emitted_tool_steps.clear()
            self._rendered_any_text_in_turn = False
            self._on_event(
                SessionInitEvent(
                    session_id=cid,
                    model=init.get("model"),
                    permission_mode=init.get("permission_mode"),
                    tools=list(init.get("tools") or []),
                )
            )
            return

        if ev_name == "step_update":
            su = obj.get("step_update") or {}
            step_type = su.get("step_type")
            state = su.get("state")
            step_idx = su.get("step_index", -1)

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
                if state == "DONE":
                    err_obj = tool_info.get("error")
                    is_err = bool(err_obj)
                    preview = ""
                    if isinstance(err_obj, dict):
                        preview = _first_line_preview(err_obj.get("message") or err_obj)
                    elif err_obj:
                        preview = _first_line_preview(err_obj)
                    elif tool_info.get("output"):
                        preview = _first_line_preview(tool_info.get("output"))
                    self._on_event(
                        ToolResultEvent(
                            tool_id=tid,
                            name=t_name,
                            output_preview=preview,
                            is_error=is_err,
                        )
                    )

            sub_info = su.get("subagent_info")
            if isinstance(sub_info, dict) and sub_info.get("subagents"):
                count = len(sub_info["subagents"])
                self._on_event(NoticeEvent(f"Subagent activity ({count} active/reported)"))
            return

        if ev_name == "result":
            res = obj.get("result") or {}
            status = str(res.get("status") or "SUCCESS")
            usage = res.get("usage") or {}
            total_tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
            resp_text = res.get("response")
            fallback = (
                str(resp_text)
                if (resp_text and status == "SUCCESS" and not self._rendered_any_text_in_turn)
                else None
            )
            self._rendered_any_text_in_turn = False
            self._emitted_tool_steps.clear()
            self._on_event(
                TurnResultEvent(
                    status=status,
                    duration_s=res.get("duration_seconds"),
                    num_turns=res.get("num_turns"),
                    total_tokens=total_tokens,
                    error=res.get("error"),
                    fallback_text=fallback,
                )
            )


class MockStreamTransport(AgyStreamTransport):
    """Structured NDJSON transport for the built-in mock agent (--stream-json)."""

    @property
    def transport_name(self) -> str:
        return "mock-stream"

    def _launch_argv(self) -> list[str]:
        argv = list(self.cmd)
        if "--stream-json" not in argv:
            argv.append("--stream-json")
        return argv

    async def send_user_input(self, text: str) -> None:
        self._rendered_any_text_in_turn = False
        await self._write_json(
            {
                "event": "user",
                "message": {"content": text},
            }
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
    env: dict[str, str] | None = None,
) -> AgentTransport:
    """Instantiate the appropriate transport for the selected adapter or CLI override."""
    chosen = transport_override if transport_override and transport_override != "auto" else adapter.transport

    if chosen == "claude-stream":
        return ClaudeStreamTransport(
            cmd=cmd,
            cwd=cwd,
            on_event=on_event,
            on_exit=on_exit,
            model=model,
            permission_mode=permission_mode,
            env=env,
        )
    if chosen == "agy-stream":
        return AgyStreamTransport(
            cmd=cmd,
            cwd=cwd,
            on_event=on_event,
            on_exit=on_exit,
            model=model,
            permission_mode=permission_mode,
            env=env,
        )
    if chosen == "mock-stream":
        return MockStreamTransport(
            cmd=cmd,
            cwd=cwd,
            on_event=on_event,
            on_exit=on_exit,
            model=model,
            permission_mode=permission_mode,
            env=env,
        )
    return PTYTransport(
        cmd=cmd,
        cwd=cwd,
        on_event=on_event,
        on_exit=on_exit,
        disable_echo=adapter.disable_pty_echo,
        env=env,
    )
