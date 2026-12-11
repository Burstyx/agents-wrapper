"""Persistent 5h / daily & weekly usage tracker and status banner formatter."""

from __future__ import annotations

import json
import os
import sys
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


DEFAULT_EST_SHORT_LIMIT = 25_000_000.0
DEFAULT_EST_WEEKLY_LIMIT = 500_000_000.0


class UsageTracker:
    """Tracks 5h/daily & weekly usage across sessions and caches agent quota snapshots."""

    def __init__(self) -> None:
        self._quotas_by_adapter: dict[str, list[QuotaEntry]] = {}
        self.quota_error: dict[str, str] = {}
        self._cache_ts: float = 0.0
        self._oauth_ts: float = 0.0
        self._agy_quota_ts: float = 0.0
        self._cached_totals: dict[str, UsageTotals] = {}
        self._refreshing: bool = False

    def invalidate_cache(self) -> None:
        self._cache_ts = 0.0

    def export_quotas_data(self, adapter: str) -> list[dict[str, Any]]:
        """Return cached QuotaEntry list as dicts suitable for render_usage_card(data=...)."""
        key = (adapter or "claude").strip().lower()
        real = [
            {
                "label": q.label,
                "remaining_pct": q.remaining_pct,
                "reset_label": q.reset_label,
                "detail": q.detail,
            }
            for q in (self._quotas_by_adapter.get(key) or [])
        ]
        if real or key != "claude":
            return real
        # Fallback: estimate from local token counts (no OAuth quota available).
        from agwrap.files import load_settings

        cfg = load_settings()

        def _lim(name: str, default: float) -> tuple[float, bool]:
            raw = cfg.get(name)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and float(raw) > 0:
                return float(raw), True
            return default, False

        sl, s_exp = _lim("short_token_limit", DEFAULT_EST_SHORT_LIMIT)
        wl, w_exp = _lim("weekly_token_limit", DEFAULT_EST_WEEKLY_LIMIT)
        totals = self.get_totals(key)
        out: list[dict[str, Any]] = []
        for label, tok, lim, exp in (
            ("5h (est.)", totals.short_tokens, sl, s_exp),
            ("7d (est.)", totals.weekly_tokens, wl, w_exp),
        ):
            used = min(100.0, 100.0 * tok / lim)
            out.append(
                {
                    "label": label,
                    "remaining_pct": max(0.0, 100.0 - used),
                    "reset_label": "",
                    "detail": f"{int(round(used))}% used · {_format_compact_tokens(tok)} tokens"
                    + (
                        f" · real quota unavailable: {self.quota_error[key]}"
                        if key in self.quota_error
                        else ("" if exp else " (estimate, set limits in settings)")
                    ),
                }
            )
        return out

    @staticmethod
    def _format_reset_iso(raw: str) -> str:
        ts = _parse_iso_ts(raw)
        if ts is None:
            return raw.strip()
        delta = max(0, int(ts - time.time()))
        days, rem = divmod(delta, 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60
        if days > 0:
            return f"reset in {days}d{hours}h"
        if hours > 0:
            return f"reset in {hours}h{mins:02d}m"
        return f"reset in {max(1, mins)}m"

    def _fetch_claude_oauth_quotas(self) -> list[QuotaEntry]:
        """Fetch real 5h & 7d utilization from Claude Code OAuth credentials if present."""
        import urllib.request

        override = os.environ.get("CLAUDE_CONFIG_DIR")
        base = Path(override).expanduser() if override else (Path.home() / ".claude")
        creds_path = base / ".credentials.json"
        creds: Any = None
        if creds_path.is_file():
            try:
                creds = json.loads(creds_path.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                creds = None
        if creds is None and sys.platform == "darwin":
            try:
                import subprocess

                proc = subprocess.run(
                    ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                    capture_output=True,
                    text=True,
                    timeout=4.0,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    creds = json.loads(proc.stdout.strip())
            except Exception:
                creds = None
        self.quota_error.pop("claude", None)
        if creds is None:
            self.quota_error["claude"] = "no credentials found"
            return []
        oauth = creds.get("claudeAiOauth") if isinstance(creds, dict) else None
        if not isinstance(oauth, dict):
            self.quota_error["claude"] = "no OAuth login (run `claude` and /login)"
            return []
        token = str(oauth.get("accessToken") or "").strip()
        if not token:
            self.quota_error["claude"] = "no access token"
            return []
        expires_at = oauth.get("expiresAt")
        if isinstance(expires_at, (int, float)) and expires_at > 0:
            exp_s = float(expires_at) / 1000.0 if expires_at > 1e12 else float(expires_at)
            if exp_s < time.time():
                self.quota_error["claude"] = "token expired (open `claude` to refresh)"
                return []

        req = urllib.request.Request(
            "https://api.anthropic.com/api/oauth/usage",
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "Accept": "application/json",
                "User-Agent": "agwrap",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            self.quota_error["claude"] = f"quota API failed ({type(exc).__name__})"
            return []
        if not isinstance(data, dict):
            self.quota_error["claude"] = "unexpected quota API response"
            return []

        entries: list[QuotaEntry] = []
        for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
            bucket = data.get(key)
            if not isinstance(bucket, dict):
                continue
            util = bucket.get("utilization")
            if not isinstance(util, (int, float)):
                continue
            used = max(0.0, min(100.0, float(util)))
            reset_raw = str(bucket.get("resets_at") or "").strip()
            reset_lbl = self._format_reset_iso(reset_raw) if reset_raw else ""
            entries.append(
                QuotaEntry(
                    label=label,
                    remaining_pct=max(0.0, 100.0 - used),
                    reset_label=reset_lbl,
                    detail=f"{int(round(used))}% used",
                )
            )
        return entries

    def _fetch_agy_cli_quotas(self, agy_cmd: list[str], cwd: Path | None = None) -> list[QuotaEntry]:
        """Fetch live Antigravity model quotas via `agy usage --json` off-thread."""
        import subprocess

        if not agy_cmd:
            return []
        for args in ([*agy_cmd, "usage", "--json"], [*agy_cmd, "usage"]):
            try:
                res = subprocess.run(
                    args,
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    timeout=6.0,
                )
            except Exception:
                continue
            out = (res.stdout or "").strip()
            if res.returncode != 0 or not out:
                continue
            try:
                parsed = json.loads(out)
                entries, _ = parse_usage_data(data=parsed, raw_text=out)
            except json.JSONDecodeError:
                entries, _ = parse_usage_data(raw_text=out)
            if entries:
                return entries
        return []

    async def refresh_async(
        self,
        adapter: str,
        *,
        agy_cmd: list[str] | None = None,
        agy_cwd: Path | None = None,
        force: bool = False,
    ) -> None:
        """Refresh usage totals and live OAuth/sidecar quotas off the main event loop thread."""
        if self._refreshing and not force:
            return
        self._refreshing = True
        try:
            from agwrap.async_ops import run_bg

            key = (adapter or "claude").strip().lower()
            now = time.monotonic()
            if key == "claude" and (force or self._oauth_ts == 0.0 or (now - self._oauth_ts >= 60.0)):
                self._oauth_ts = now
                quotas = await run_bg(self._fetch_claude_oauth_quotas)
                if quotas:
                    self._quotas_by_adapter["claude"] = quotas
                else:
                    # Retry sooner than the normal 60s cadence after a failed fetch.
                    self._oauth_ts = now - 45.0
            elif key == "agy" and agy_cmd and (
                force or self._agy_quota_ts == 0.0 or (now - self._agy_quota_ts >= 120.0)
            ):
                self._agy_quota_ts = now
                quotas = await run_bg(self._fetch_agy_cli_quotas, agy_cmd, agy_cwd)
                if quotas:
                    self._quotas_by_adapter["agy"] = quotas
            try:
                await run_bg(self.get_totals, key)
            except Exception:
                pass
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
        """Return a compact styled Rich Text with adaptive 5h/1d & 7d token limit progress."""
        del weekly_budget_usd
        from rich.text import Text

        from agwrap.files import load_settings

        key = (adapter or "claude").strip().lower()
        short_lbl = "5h" if key == "claude" else "1d"

        cfg = load_settings()
        raw_sl = cfg.get("short_token_limit")
        raw_wl = cfg.get("weekly_token_limit")
        explicit_short_limit = (
            float(raw_sl)
            if isinstance(raw_sl, (int, float)) and not isinstance(raw_sl, bool) and float(raw_sl) > 0
            else None
        )
        explicit_weekly_limit = (
            float(raw_wl)
            if isinstance(raw_wl, (int, float)) and not isinstance(raw_wl, bool) and float(raw_wl) > 0
            else None
        )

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
                used_short = max(0.0, min(100.0, 100.0 - five_h_q.remaining_pct))
                used_w = max(0.0, min(100.0, 100.0 - weekly_q.remaining_pct))
                short_style = (
                    "bold #f87171"
                    if used_short >= 90
                    else ("bold #fbbf24" if used_short >= 75 else "#a1a1aa")
                )
                out.append(f"{short_lbl} {int(round(used_short))}%", style=short_style)
                out.append(" · ", style="#3f3f46")
                out.append("7d ", style="#c4b5fd")
                out.append_text(self._weekly_bar_text(used_w, invert_severity=True, width=4))
                out.append(f" {int(round(used_w))}%", style="#c4b5fd")
                return out

            active_q = None
            if model:
                ml = model.lower()
                active_q = next((q for q in quotas if ml in q.label.lower()), None)
            if active_q is None:
                enabled = [q for q in quotas if q.detail != "disabled"]
                active_q = min(enabled, key=lambda q: q.remaining_pct) if enabled else quotas[0]

            q_pct = int(round(active_q.remaining_pct))
            q_style = (
                "bold #f87171"
                if q_pct <= 10
                else ("bold #fbbf24" if q_pct <= 25 else "#a1a1aa")
            )
            out.append("q ", style=q_style)
            out.append_text(self._weekly_bar_text(float(q_pct), invert_severity=False, width=4))
            out.append(f" {q_pct}%", style=q_style)
            return out

        totals = self.get_totals(key, now=now)
        short_tok_str = _format_compact_tokens(totals.short_tokens) if totals.short_tokens > 0 else "0"
        weekly_tok_str = _format_compact_tokens(totals.weekly_tokens) if totals.weekly_tokens > 0 else "0"

        # No real quota available: estimate % from local token counts against
        # configurable (or default) limits, flagged with "~".
        est_short_limit = explicit_short_limit or DEFAULT_EST_SHORT_LIMIT
        est_weekly_limit = explicit_weekly_limit or DEFAULT_EST_WEEKLY_LIMIT
        est = "" if explicit_short_limit is not None else "~"
        short_pct = min(100.0, 100.0 * totals.short_tokens / est_short_limit)
        short_style = (
            "bold #f87171"
            if short_pct >= 90
            else ("bold #fbbf24" if short_pct >= 75 else "#a1a1aa")
        )
        out.append(
            f"{short_lbl} {short_tok_str} ({est}{int(round(short_pct))}%)",
            style=short_style,
        )

        out.append(" · ", style="#3f3f46")
        w_style = "#c4b5fd" if totals.weekly_tokens > 0 else "#71717a"
        west = "" if explicit_weekly_limit is not None else "~"
        weekly_pct = min(100.0, 100.0 * totals.weekly_tokens / est_weekly_limit)
        out.append(f"7d {weekly_tok_str} ", style=w_style)
        out.append_text(self._weekly_bar_text(weekly_pct, invert_severity=True, width=4))
        out.append(f" {west}{int(round(weekly_pct))}%", style=w_style)
        if key in self.quota_error:
            out.append(" ⚠", style="#fbbf24")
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
