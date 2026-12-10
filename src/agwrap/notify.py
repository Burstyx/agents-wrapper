"""Native terminal OSC 9 / OSC 777 desktop notification helpers."""

from __future__ import annotations

import os
import re
import sys
from typing import TextIO

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _sanitize(value: str, limit: int) -> str:
    cleaned = _CTRL_RE.sub(" ", str(value or ""))
    cleaned = cleaned.replace(";", ":").strip()
    cleaned = " ".join(cleaned.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def detect_notification_protocol() -> str:
    """Detect whether OSC 777 (Kitty/VTE) or OSC 9 (Ghostty/iTerm2/WezTerm) is preferred."""
    if os.environ.get("KITTY_WINDOW_ID") or os.environ.get("VTE_VERSION"):
        return "osc777"
    return "osc9"


def format_osc_notification(
    title: str,
    body: str,
    *,
    protocol: str | None = None,
) -> str:
    """Format a sanitized OSC 9 or OSC 777 notification escape sequence."""
    clean_title = _sanitize(title, 80) or "agwrap"
    clean_body = _sanitize(body, 180)
    chosen = (protocol or detect_notification_protocol()).lower()
    if chosen == "osc777":
        return f"\x1b]777;notify;{clean_title};{clean_body}\x07"
    payload = f"{clean_title}: {clean_body}" if clean_body else clean_title
    return f"\x1b]9;{payload}\x07"


def send_terminal_notification(
    title: str,
    body: str,
    *,
    enabled: bool = True,
    stream: TextIO | None = None,
    protocol: str | None = None,
) -> bool:
    """Emit a terminal OSC notification when enabled and attached to a TTY or explicit stream."""
    if not enabled:
        return False
    seq = format_osc_notification(title, body, protocol=protocol)
    if stream is not None:
        try:
            stream.write(seq)
            stream.flush()
            return True
        except Exception:
            return False

    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False

    stdout = sys.__stdout__
    try:
        if stdout is not None and stdout.isatty():
            stdout.write(seq)
            stdout.flush()
            return True
    except Exception:
        pass

    try:
        with open("/dev/tty", "w", encoding="utf-8", errors="replace") as tty:
            tty.write(seq)
            tty.flush()
            return True
    except OSError:
        return False
