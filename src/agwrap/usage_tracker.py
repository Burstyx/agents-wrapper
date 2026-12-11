"""Persistent 5h / daily & weekly usage tracker and status banner formatter."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from agwrap.ui.usage_fx import QuotaEntry, parse_usage_data

FIVE_HOURS_S = 5 * 3600
ONE_DAY_S = 24 * 3600
SEVEN_DAYS_S = 7 * 86400


def _agwrap_config_dir() -> Path:
    override = os.environ.get("AGWRAP_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "agwrap"


def usage_ledger_path() -> Path:
    return _agwrap_config_dir() / "usage_ledger.jsonl"


def _claude_projects_dir() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(override).expanduser() if override else (Path.home() / ".claude")
    return base / "projects"


def _format_compact_tokens(tokens: int) -> str:
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M"
    if tokens >= 1000:
        return f"{tokens / 1000:.1f}k"
    return str(tokens)


def _format_usd(cost: float) -> str:
    if cost <= 0:
        return "$0.00"
    if cost < 0.01:
        return f"${cost:.3f}"
    return f"${cost:.2f}"


def _parse_iso_ts(raw: Any) -> float | None:
    if isinstance(raw, (int, float)):
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


@dataclass
class UsageTotals:
    short_tokens: int = 0
    short_cost_usd: float = 0.0
    weekly_tokens: int = 0
    weekly_cost_usd: float = 0.0


class UsageTracker:
    """Tracks 5h/daily & weekly usage across sessions and caches agent quota snapshots."""

    def __init__(self) -> None:
        self._quotas_by_adapter: dict[str, list[QuotaEntry]] = {}
        self._cache_ts: float = 0.0
        self._cached_totals: dict[str, UsageTotals] = {}
        self._refreshing: bool = False

    def invalidate_cache(self) -> None:
        self._cache_ts = 0.0

    async def refresh_async(self, adapter: str) -> None:
        """Refresh usage totals off the main event loop thread."""
        if self._refreshing:
            return
        self._refreshing = True
        try:
            import asyncio

            await asyncio.to_thread(self.get_totals, adapter)
        finally:
            self._refreshing = False

    def record_turn(
        self,
        adapter: str,
        *,
        tokens: int | None = None,
        cost_usd: float | None = None,
        model: str | None = None,
        session_id: str | None = None,
        ts: float | None = None,
    ) -> None:
        tok = max(0, int(tokens or 0))
        cost = max(0.0, float(cost_usd or 0.0))
        if tok == 0 and cost == 0.0:
            return
        entry = {
            "ts": float(ts if ts is not None else time.time()),
            "adapter": (adapter or "claude").strip().lower(),
            "tokens": tok,
            "cost_usd": cost,
        }
        if model:
            entry["model"] = model
        if session_id:
            entry["session_id"] = session_id
        path = usage_ledger_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass
        self.invalidate_cache()

    def update_quota_snapshot(
        self,
        adapter: str,
        *,
        data: Any = None,
        raw_text: str = "",
    ) -> None:
        entries, _ = parse_usage_data(data=data, raw_text=raw_text)
        if entries:
            self._quotas_by_adapter[(adapter or "").strip().lower()] = entries

    def get_totals(self, adapter: str, *, now: float | None = None) -> UsageTotals:
        key = (adapter or "claude").strip().lower()
        cur = float(now if now is not None else time.time())
        if cur - self._cache_ts < 15.0 and key in self._cached_totals:
            return self._cached_totals[key]

        short_window = FIVE_HOURS_S if key == "claude" else ONE_DAY_S
        short_cutoff = cur - short_window
        weekly_cutoff = cur - SEVEN_DAYS_S

        totals = UsageTotals()
        known_sids: set[str] = set()

        ledger = usage_ledger_path()
        if ledger.is_file():
            try:
                for raw in ledger.read_text(encoding="utf-8", errors="replace").splitlines():
                    s = raw.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if str(obj.get("adapter") or "").lower() != key:
                        continue
                    ts_val = obj.get("ts")
                    if not isinstance(ts_val, (int, float)) or ts_val < weekly_cutoff:
                        continue
                    sid = obj.get("session_id")
                    if isinstance(sid, str) and sid:
                        known_sids.add(sid)
                    tok = int(obj.get("tokens") or 0)
                    cost = float(obj.get("cost_usd") or 0.0)
                    totals.weekly_tokens += max(0, tok)
                    totals.weekly_cost_usd += max(0.0, cost)
                    if ts_val >= short_cutoff:
                        totals.short_tokens += max(0, tok)
                        totals.short_cost_usd += max(0.0, cost)
            except Exception:
                pass

        if key == "claude":
            self._merge_claude_external_logs(
                totals,
                known_sids=known_sids,
                short_cutoff=short_cutoff,
                weekly_cutoff=weekly_cutoff,
            )

        self._cached_totals[key] = totals
        self._cache_ts = cur
        return totals

    def _merge_claude_external_logs(
        self,
        totals: UsageTotals,
        *,
        known_sids: set[str],
        short_cutoff: float,
        weekly_cutoff: float,
    ) -> None:
        proj_dir = _claude_projects_dir()
        if not proj_dir.is_dir():
            return
        try:
            for jsonl_path in proj_dir.glob("*/*.jsonl"):
                try:
                    if jsonl_path.stat().st_mtime < weekly_cutoff:
                        continue
                except OSError:
                    continue
                if jsonl_path.stem in known_sids:
                    continue
                try:
                    for raw in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
                        s = raw.strip()
                        if not s:
                            continue
                        try:
                            obj = json.loads(s)
                        except Exception:
                            continue
                        if not isinstance(obj, dict):
                            continue
                        sid = obj.get("sessionId")
                        if isinstance(sid, str) and sid in known_sids:
                            continue
                        ts_val = _parse_iso_ts(obj.get("timestamp"))
                        if ts_val is None or ts_val < weekly_cutoff:
                            continue
                        msg = obj.get("message")
                        usage = msg.get("usage") if isinstance(msg, dict) else obj.get("usage")
                        tok = 0
                        if isinstance(usage, dict):
                            for k in (
                                "input_tokens",
                                "output_tokens",
                                "cache_read_input_tokens",
                                "cache_creation_input_tokens",
                            ):
                                v = usage.get(k)
                                if isinstance(v, (int, float)):
                                    tok += int(v)
                        cost = obj.get("costUSD")
                        cost_f = float(cost) if isinstance(cost, (int, float)) else 0.0
                        if tok <= 0 and cost_f <= 0:
                            continue
                        totals.weekly_tokens += tok
                        totals.weekly_cost_usd += cost_f
                        if ts_val >= short_cutoff:
                            totals.short_tokens += tok
                            totals.weekly_cost_usd += 0.0
                            totals.short_cost_usd += cost_f
                except Exception:
                    continue
        except Exception:
            pass

    def _weekly_bar_text(
        self,
        pct: float,
        *,
        invert_severity: bool = True,
        width: int = 5,
    ) -> Text:
        from rich.text import Text

        clamped = max(0.0, min(100.0, float(pct)))
        filled = min(width, max(0, int(round(width * clamped / 100.0))))
        if clamped > 0 and filled == 0:
            filled = 1
        empty = max(0, width - filled)

        if invert_severity:
            fill_style = "bold #f87171" if clamped >= 90 else ("bold #fbbf24" if clamped >= 75 else "#a78bfa")
        else:
            fill_style = "#4ade80" if clamped >= 50 else ("#fbbf24" if clamped >= 20 else "#f87171")

        t = Text(no_wrap=True)
        if filled:
            t.append("▰" * filled, style=fill_style)
        if empty:
            t.append("▱" * empty, style="#3f3f46")
        return t

    def render_banner_usage(
        self,
        adapter: str | None,
        *,
        model: str | None = None,
        now: float | None = None,
        weekly_budget_usd: float | None = None,
    ) -> Any:
        """Return a styled Rich Text with 5h/daily & weekly usage + 7d progress bar."""
        from rich.text import Text

        from agwrap.files import load_settings

        key = (adapter or "claude").strip().lower()
        short_lbl = "5h" if key == "claude" else "1d"
        if weekly_budget_usd is None:
            raw_b = load_settings().get("weekly_budget_usd")
            weekly_budget_usd = float(raw_b) if isinstance(raw_b, (int, float)) and float(raw_b) > 0 else 50.0

        out = Text(no_wrap=True)
        quotas = self._quotas_by_adapter.get(key) or []
        if quotas:
            five_h_q = next(
                (q for q in quotas if any(w in q.label.lower() for w in ("5h", "session", "hour", "day", "daily"))),
                None,
            )
            weekly_q = next(
                (q for q in quotas if any(w in q.label.lower() for w in ("week", "7d", "weekly"))),
                None,
            )
            if five_h_q is not None and weekly_q is not None:
                rem_w = weekly_q.remaining_pct
                out.append(f"5h {int(round(five_h_q.remaining_pct))}%", style="#a1a1aa")
                out.append(" · ", style="#3f3f46")
                out.append("7d ", style="#c4b5fd")
                out.append_text(self._weekly_bar_text(rem_w, invert_severity=False))
                out.append(f" {int(round(rem_w))}%", style="#c4b5fd")
                return out

            active_q = None
            if model:
                ml = model.lower()
                active_q = next((q for q in quotas if ml in q.label.lower()), None)
            if active_q is None:
                enabled = [q for q in quotas if q.detail != "disabled"]
                active_q = min(enabled, key=lambda q: q.remaining_pct) if enabled else quotas[0]

            q_pct = int(round(active_q.remaining_pct))
            out.append(f"quota {q_pct}%", style="#a1a1aa")
            out.append(" · ", style="#3f3f46")

        totals = self.get_totals(key, now=now)
        if totals.weekly_cost_usd > 0 or totals.short_cost_usd > 0:
            pct = min(100.0, 100.0 * totals.weekly_cost_usd / weekly_budget_usd)
            out.append(f"{short_lbl} {_format_usd(totals.short_cost_usd)}", style="#a1a1aa")
            out.append(" · ", style="#3f3f46")
            out.append("7d ", style="#c4b5fd")
            out.append_text(self._weekly_bar_text(pct, invert_severity=True))
            out.append(f" {_format_usd(totals.weekly_cost_usd)}", style="#c4b5fd")
            return out

        if totals.weekly_tokens > 0 or totals.short_tokens > 0:
            pct = min(100.0, 100.0 * totals.weekly_tokens / 5_000_000.0)
            out.append(f"{short_lbl} {_format_compact_tokens(totals.short_tokens)}", style="#a1a1aa")
            out.append(" · ", style="#3f3f46")
            out.append("7d ", style="#c4b5fd")
            out.append_text(self._weekly_bar_text(pct, invert_severity=True))
            out.append(f" {_format_compact_tokens(totals.weekly_tokens)}", style="#c4b5fd")
            return out

        zero_val = "$0.00" if key == "claude" else "0"
        out.append(f"{short_lbl} {zero_val}", style="#71717a")
        out.append(" · ", style="#3f3f46")
        out.append("7d ", style="#71717a")
        out.append_text(self._weekly_bar_text(0.0, invert_severity=True))
        out.append(f" {zero_val}", style="#71717a")
        return out

    def format_banner_summary(
        self,
        adapter: str | None,
        *,
        model: str | None = None,
        now: float | None = None,
    ) -> str:
        """Return plain-text 5h/daily & weekly usage summary with progress bar."""
        return self.render_banner_usage(adapter, model=model, now=now).plain
