"""Visual quota & session usage card rendering for agwrap."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from rich import box
from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_RESET_RE = re.compile(r"(?:\breset(?:s)?(?:\s+in)?|\bdans)\s+([0-9a-zA-Z :T+-]+)", re.IGNORECASE)
_BAR_NOISE_RE = re.compile(r"[█▓▒░━─=\[\]#]+")


@dataclass
class QuotaEntry:
    label: str
    remaining_pct: float
    reset_label: str = ""
    detail: str = ""


def _format_reset_seconds(seconds: float | int) -> str:
    sec = max(0, int(round(float(seconds))))
    if sec < 60:
        return f"reset {sec}s"
    mins, _ = divmod(sec, 60)
    hours, mins = divmod(mins, 60)
    days, hours = divmod(hours, 24)
    if days > 0:
        return f"reset {days}d {hours}h" if hours else f"reset {days}d"
    if hours > 0:
        return f"reset {hours}h {mins:02d}m" if mins else f"reset {hours}h"
    return f"reset {mins}m"


def _clean_reset_str(item: dict[str, Any]) -> str:
    for key in ("reset_in_seconds", "resetInSeconds", "resets_in_seconds"):
        val = item.get(key)
        if isinstance(val, (int, float)):
            return _format_reset_seconds(val)
    for key in ("reset_time", "resetTime", "resets_at", "reset_at", "reset"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            s = val.strip()
            return s if s.lower().startswith("reset") else f"reset {s}"
    return ""


def _extract_pct_from_dict(item: dict[str, Any]) -> float | None:
    for key in ("remaining_fraction", "remainingFraction"):
        val = item.get(key)
        if isinstance(val, (int, float)):
            pct = float(val) * 100.0 if float(val) <= 1.0 else float(val)
            return max(0.0, min(100.0, pct))
    for key in ("remaining_percent", "remainingPercent", "remainingPercentage", "remaining_pct"):
        val = item.get(key)
        if isinstance(val, (int, float)):
            return max(0.0, min(100.0, float(val)))
    for key in ("used_fraction", "usedFraction"):
        val = item.get(key)
        if isinstance(val, (int, float)):
            used = float(val) * 100.0 if float(val) <= 1.0 else float(val)
            return max(0.0, min(100.0, 100.0 - used))
    for key in ("used_percent", "usedPercent", "usedPercentage", "used_pct"):
        val = item.get(key)
        if isinstance(val, (int, float)):
            return max(0.0, min(100.0, 100.0 - float(val)))
    return None


def _entry_label(item: dict[str, Any], fallback: str = "") -> str:
    for key in ("display_name", "displayName", "label", "name", "model", "bucket_id", "bucketId", "id"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return fallback.strip()


def parse_usage_data(data: Any = None, raw_text: str = "") -> tuple[list[QuotaEntry], list[str]]:
    """Parse structured JSON or plain text quota/usage reports into QuotaEntry items."""
    entries: list[QuotaEntry] = []
    meta_lines: list[str] = []
    seen_labels: set[str] = set()

    def _add_entry(entry: QuotaEntry) -> None:
        key = entry.label.lower()
        if not entry.label or key in seen_labels:
            return
        seen_labels.add(key)
        entries.append(entry)

    def _walk(node: Any, hint_name: str = "") -> None:
        if isinstance(node, list):
            for elem in node:
                _walk(elem)
            return
        if not isinstance(node, dict):
            return

        pct = _extract_pct_from_dict(node)
        if pct is not None:
            label = _entry_label(node, fallback=hint_name or "Quota")
            reset_label = _clean_reset_str(node)
            detail = "disabled" if node.get("disabled") else ""
            if not detail and isinstance(node.get("remaining_amount"), (int, float)):
                detail = f"{node['remaining_amount']}"
            _add_entry(
                QuotaEntry(
                    label=label,
                    remaining_pct=pct,
                    reset_label=reset_label,
                    detail=detail,
                )
            )
            return

        # Nested collections & account metadata
        for key, val in node.items():
            lk = str(key).lower()
            if isinstance(val, (dict, list)):
                if lk in ("quotas", "models", "buckets", "model_quotas", "items", "limits", "usage"):
                    _walk(val)
                else:
                    _walk(val, hint_name=str(key))
            elif val not in (None, "") and lk in (
                "tier",
                "plan",
                "account",
                "email",
                "credits",
                "remaining_credits",
                "subscription_tier",
            ):
                pretty_k = lk.replace("_", " ").capitalize()
                meta_lines.append(f"{pretty_k}: {val}")

    if data is not None:
        _walk(data)

    if not entries and raw_text:
        for raw_line in raw_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            m = _PCT_RE.search(line)
            if m:
                val = float(m.group(1))
                lower = line.lower()
                if "used" in lower or "utilis" in lower:
                    rem = max(0.0, min(100.0, 100.0 - val))
                else:
                    rem = max(0.0, min(100.0, val))

                prefix = line[: m.start()].strip(" :-|•·")
                label = _BAR_NOISE_RE.sub(" ", prefix).strip(" :-|•·")
                if label.lower().endswith(("remaining", "left", "used")):
                    for suffix in ("remaining", "left", "used"):
                        if label.lower().endswith(suffix):
                            label = label[: -len(suffix)].strip(" :-|•·")
                if not label:
                    label = "Quota"

                rm = _RESET_RE.search(line[m.end() :])
                reset_lbl = f"reset {rm.group(1).strip()}" if rm else ""
                _add_entry(QuotaEntry(label=label, remaining_pct=rem, reset_label=reset_lbl))
            else:
                cleaned = _BAR_NOISE_RE.sub("", line).strip()
                if cleaned:
                    meta_lines.append(line)

    return entries, meta_lines


def render_progress_bar(pct: float, width: int = 20, *, invert_severity: bool = False) -> Text:
    """Render a sleek hairline Unicode bar without opaque backgrounds."""
    clamped = max(0.0, min(100.0, pct))
    filled = max(0, min(width, int(round(width * clamped / 100.0))))
    empty = max(0, width - filled)

    if invert_severity:
        fill_style = "#f87171" if clamped >= 90 else ("#fbbf24" if clamped >= 75 else "#4ade80")
    else:
        fill_style = "#4ade80" if clamped >= 50 else ("#fbbf24" if clamped >= 20 else "#f87171")

    bar = Text(no_wrap=True)
    if filled:
        bar.append("━" * filled, style=fill_style)
    if empty:
        bar.append("─" * empty, style="#3f3f46")
    return bar


def render_usage_card(
    title: str = "Quotas & Usage",
    data: Any = None,
    raw_text: str = "",
    session_model: str | None = None,
    context_pct: int | None = None,
    stats_label: str | None = None,
    tool_count: int = 0,
) -> Panel:
    """Render a sleek rounded visual usage/quota card that inherits the terminal background."""
    entries, meta_lines = parse_usage_data(data=data, raw_text=raw_text)
    parts: list[RenderableType] = []

    if entries:
        tbl = Table.grid(padding=(0, 2))
        tbl.add_column(justify="left", no_wrap=True)
        tbl.add_column(justify="left", no_wrap=True)
        tbl.add_column(justify="right", no_wrap=True)
        tbl.add_column(justify="left", no_wrap=True)

        for entry in entries:
            lbl = Text(entry.label, style="bold #e4e4e7")
            bar = render_progress_bar(entry.remaining_pct, width=20)
            pct_val = int(round(entry.remaining_pct))
            pct_style = (
                "bold #4ade80"
                if pct_val >= 50
                else ("bold #fbbf24" if pct_val >= 20 else "bold #f87171")
            )
            pct_txt = Text(f"{pct_val:>3}%", style=pct_style)
            extra_parts = [p for p in (entry.reset_label, entry.detail) if p]
            extra_txt = Text(" · ".join(extra_parts), style="#71717a")
            tbl.add_row(lbl, bar, pct_txt, extra_txt)
        parts.append(tbl)

    if meta_lines:
        for line in meta_lines[:6]:
            parts.append(Text(line, style="#a1a1aa"))

    session_bits: list[Text] = []
    if session_model:
        t = Text()
        t.append("Model ", style="#71717a")
        t.append(session_model, style="bold #c4b5fd")
        session_bits.append(t)
    if context_pct is not None:
        t = Text()
        t.append("Context ", style="#71717a")
        t.append_text(render_progress_bar(float(context_pct), width=14, invert_severity=True))
        ctx_style = "#f87171" if context_pct >= 90 else ("#fbbf24" if context_pct >= 75 else "#4ade80")
        t.append(f" {context_pct}%", style=f"bold {ctx_style}")
        session_bits.append(t)
    if stats_label:
        session_bits.append(Text(stats_label, style="#a1a1aa"))
    if tool_count > 0:
        session_bits.append(Text(f"{tool_count} tool(s)", style="#71717a"))

    if session_bits:
        if parts:
            parts.append(Text("─" * 44, style="#27272a"))
        summary_row = Text()
        for idx, bit in enumerate(session_bits):
            if idx > 0:
                summary_row.append("  ·  ", style="#3f3f46")
            summary_row.append_text(bit)
        parts.append(summary_row)

    if not parts:
        parts.append(Text("Aucune donnée d'usage disponible pour cette session.", style="#71717a"))

    return Panel(
        Group(*parts),
        title=f"[bold #a78bfa]◈[/] [bold #f4f4f5]{title}[/]",
        title_align="left",
        box=box.ROUNDED,
        border_style="#5b4b8a",
        padding=(0, 1),
    )
