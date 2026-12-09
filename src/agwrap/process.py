"""Asynchronous PTY process wrapper for background CLI agents."""

from __future__ import annotations

import asyncio
import codecs
import errno
import fcntl
import os
import pty
import re
import signal
import struct
import subprocess
import termios
from pathlib import Path
from typing import Callable

_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CSI_NON_SGR_RE = re.compile(r"\x1b\[[0-9;?]*[A-LN-Za-ln-z~]")
_SINGLE_ESC_RE = re.compile(r"\x1b[@-Z\\-_]")


def clean_pty_text(raw: str) -> str:
    """Normalize PTY output while preserving SGR ANSI color codes."""
    text = raw.replace("\r\n", "\n")
    text = _OSC_RE.sub("", text)
    text = _CSI_NON_SGR_RE.sub("", text)
    text = _SINGLE_ESC_RE.sub("", text)

    cleaned_lines: list[str] = []
    for line in text.split("\n"):
        if "\r" in line:
            segments = line.split("\r")
            # Keep the last non-empty overwrite segment if present.
            chosen = ""
            for seg in reversed(segments):
                if seg:
                    chosen = seg
                    break
            cleaned_lines.append(chosen)
        else:
            cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    rows = max(10, rows)
    cols = max(20, cols)
    winsize = struct.pack("HHHH", rows, cols, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)


class PTYAgentProcess:
    """Manages an interactive CLI agent inside a dedicated pseudo-terminal."""

    def __init__(
        self,
        cmd: list[str],
        cwd: Path,
        on_output: Callable[[str], None],
        on_exit: Callable[[int], None],
        disable_echo: bool = True,
        env: dict[str, str] | None = None,
    ) -> None:
        self.cmd = list(cmd)
        self.cwd = Path(cwd)
        self._on_output = on_output
        self._on_exit = on_exit
        self._disable_echo = disable_echo
        self._extra_env = dict(env) if env else {}

        self._proc: subprocess.Popen[bytes] | None = None
        self._master_fd: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._exit_notified = False
        self._returncode: int | None = None

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def returncode(self) -> int | None:
        return self._returncode

    @property
    def is_running(self) -> bool:
        if self._proc is None:
            return False
        return self._proc.poll() is None

    async def start(self, rows: int = 36, cols: int = 100) -> None:
        if self.is_running:
            return

        self._loop = asyncio.get_running_loop()
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._exit_notified = False
        self._returncode = None

        master_fd, slave_fd = pty.openpty()
        try:
            _set_winsize(master_fd, rows, cols)
            if self._disable_echo:
                attrs = termios.tcgetattr(slave_fd)
                attrs[3] &= ~termios.ECHO
                termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)

            merged_env = os.environ.copy()
            merged_env.setdefault("TERM", "xterm-256color")
            merged_env.setdefault("COLORTERM", "truecolor")
            merged_env.update(self._extra_env)

            self._proc = subprocess.Popen(
                self.cmd,
                cwd=self.cwd,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
                close_fds=True,
                env=merged_env,
            )
        except Exception:
            try:
                os.close(master_fd)
            except OSError:
                pass
            raise
        finally:
            try:
                os.close(slave_fd)
            except OSError:
                pass

        os.set_blocking(master_fd, False)
        self._master_fd = master_fd
        self._loop.add_reader(master_fd, self._on_readable)

    def _close_master(self) -> None:
        fd = self._master_fd
        if fd is None:
            return
        self._master_fd = None
        if self._loop is not None:
            try:
                self._loop.remove_reader(fd)
            except Exception:
                pass
        try:
            os.close(fd)
        except OSError:
            pass

    def _finish_process(self) -> None:
        self._close_master()
        trailing = self._decoder.decode(b"", final=True)
        if trailing:
            cleaned = clean_pty_text(trailing)
            if cleaned:
                self._on_output(cleaned)

        code = 0
        if self._proc is not None:
            polled = self._proc.poll()
            if polled is None:
                try:
                    polled = self._proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    polled = -1
            code = polled
            self._returncode = code

        if not self._exit_notified:
            self._exit_notified = True
            self._on_exit(code)

    def _on_readable(self) -> None:
        fd = self._master_fd
        if fd is None:
            return

        chunks: list[bytes] = []
        eof = False
        while True:
            try:
                data = os.read(fd, 4096)
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno in (errno.EIO, errno.EBADF):
                    eof = True
                    break
                eof = True
                break
            if not data:
                eof = True
                break
            chunks.append(data)

        if chunks:
            decoded = self._decoder.decode(b"".join(chunks), final=False)
            if decoded:
                cleaned = clean_pty_text(decoded)
                if cleaned:
                    self._on_output(cleaned)

        if eof:
            self._finish_process()

    def resize(self, rows: int, cols: int) -> None:
        if self._master_fd is None:
            return
        try:
            _set_winsize(self._master_fd, rows, cols)
        except OSError:
            return
        if self._proc is not None and self.is_running:
            try:
                os.killpg(os.getpgid(self._proc.pid), signal.SIGWINCH)
            except OSError:
                pass

    def send_raw(self, data: bytes) -> None:
        if self._master_fd is None or not self.is_running:
            raise RuntimeError("Agent process is not running")
        os.write(self._master_fd, data)

    def send_line(self, text: str) -> None:
        self.send_raw((text + "\n").encode("utf-8"))

    def interrupt(self) -> None:
        if self._proc is None or not self.is_running:
            return
        try:
            os.killpg(os.getpgid(self._proc.pid), signal.SIGINT)
        except OSError:
            if self._master_fd is not None:
                try:
                    os.write(self._master_fd, b"\x03")
                except OSError:
                    pass

    async def stop(self, timeout: float = 2.0) -> None:
        if self._proc is None:
            self._close_master()
            return

        if self._proc.poll() is None:
            try:
                os.killpg(os.getpgid(self._proc.pid), signal.SIGTERM)
            except OSError:
                try:
                    self._proc.terminate()
                except OSError:
                    pass

            deadline = asyncio.get_running_loop().time() + timeout
            while self._proc.poll() is None and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.05)

            if self._proc.poll() is None:
                try:
                    os.killpg(os.getpgid(self._proc.pid), signal.SIGKILL)
                except OSError:
                    try:
                        self._proc.kill()
                    except OSError:
                        pass
                try:
                    self._proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass

        self._finish_process()

    async def restart(self, rows: int = 36, cols: int = 100) -> None:
        await self.stop()
        await self.start(rows=rows, cols=cols)
