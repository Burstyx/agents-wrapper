"""Workspace file discovery, fuzzy @file matching, and persistent prompt history."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from agwrap.async_ops import run_bg

_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".next",
    "target",
}


def _walk_workspace_files(cwd: Path, limit: int = 3000) -> list[str]:
    results: list[str] = []
    root = Path(cwd).resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        rel_dir = Path(dirpath).relative_to(root)
        for fname in sorted(filenames):
            rel = str(fname) if str(rel_dir) == "." else str(rel_dir / fname)
            results.append(rel.replace("\\", "/"))
            if len(results) >= limit:
                return results
    return results


async def list_workspace_files(cwd: Path, limit: int = 3000) -> list[str]:
    """List relative workspace files via `git ls-files`, falling back to threaded os.walk."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, _ = await proc.communicate()
        if proc.returncode == 0:
            files: list[str] = []
            for raw in stdout_b.decode("utf-8", errors="replace").splitlines():
                cleaned = raw.strip()
                if cleaned:
                    files.append(cleaned)
                    if len(files) >= limit:
                        break
            if files:
                return sorted(set(files))
    except Exception:
        pass

    return await run_bg(_walk_workspace_files, cwd, limit)


def _is_subsequence(needle: str, haystack: str) -> bool:
    if not needle:
        return True
    it = iter(haystack)
    return all(ch in it for ch in needle)


def fuzzy_match_files(query: str, files: list[str], limit: int = 5) -> list[str]:
    """Rank workspace file paths matching query: basename prefix > path substring > subsequence."""
    q = query.strip().lstrip("@").lower()
    if not q:
        return files[:limit]

    scored: list[tuple[int, int, str]] = []
    for path in files:
        lp = path.lower()
        base = lp.rsplit("/", 1)[-1]
        if base.startswith(q):
            scored.append((0, len(path), path))
        elif q in base:
            scored.append((1, len(path), path))
        elif lp.startswith(q):
            scored.append((2, len(path), path))
        elif q in lp:
            scored.append((3, len(path), path))
        elif _is_subsequence(q, base):
            scored.append((4, len(path), path))
        elif _is_subsequence(q, lp):
            scored.append((5, len(path), path))

    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[2] for item in scored[:limit]]


def history_file_path() -> Path:
    """Return path to persistent prompt history JSONL file."""
    override = os.environ.get("AGWRAP_CONFIG_DIR")
    if override:
        return Path(override).expanduser() / "history.jsonl"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "agwrap" / "history.jsonl"


def load_prompt_history(limit: int = 500) -> list[str]:
    """Load persisted prompt strings from JSONL history file."""
    path = history_file_path()
    if not path.exists():
        return []
    items: list[str] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except Exception:
                continue
            text = obj.get("text") if isinstance(obj, dict) else None
            if isinstance(text, str) and text.strip():
                if not items or items[-1] != text:
                    items.append(text)
    except Exception:
        return []
    return items[-limit:]


def append_prompt_history(prompt: str, limit: int = 500) -> None:
    """Append one prompt entry to persistent JSONL history, keeping up to `limit` items."""
    cleaned = prompt.strip()
    if not cleaned:
        return
    path = history_file_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = load_prompt_history(limit=limit)
        if existing and existing[-1] == cleaned:
            return
        existing.append(cleaned)
        if len(existing) > limit:
            existing = existing[-limit:]
        payload = "\n".join(json.dumps({"text": p}, ensure_ascii=False) for p in existing) + "\n"
        path.write_text(payload, encoding="utf-8")
    except Exception:
        return


DEFAULT_SETTINGS: dict[str, object] = {
    "screensaver_enabled": True,
    "screensaver_timeout": 120,
    "screensaver_scene": "orbit",
    "notifications_enabled": True,
    "token_saver": False,
    "default_modes": {},
    "weekly_budget_usd": 50.0,
}


def settings_file_path() -> Path:
    """Return path to persistent agwrap settings JSON file."""
    override = os.environ.get("AGWRAP_CONFIG_DIR")
    if override:
        return Path(override).expanduser() / "settings.json"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "agwrap" / "settings.json"


def load_settings() -> dict[str, object]:
    """Load persistent agwrap settings merged with DEFAULT_SETTINGS."""
    settings = dict(DEFAULT_SETTINGS)
    settings["default_modes"] = {}
    path = settings_file_path()
    if not path.is_file():
        return settings
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return settings
    if not isinstance(raw, dict):
        return settings

    if isinstance(raw.get("screensaver_enabled"), bool):
        settings["screensaver_enabled"] = raw["screensaver_enabled"]
    if isinstance(raw.get("notifications_enabled"), bool):
        settings["notifications_enabled"] = raw["notifications_enabled"]
    if isinstance(raw.get("token_saver"), bool):
        settings["token_saver"] = raw["token_saver"]
    timeout_val = raw.get("screensaver_timeout")
    if isinstance(timeout_val, (int, float)) and not isinstance(timeout_val, bool):
        settings["screensaver_timeout"] = max(10, int(timeout_val))
    scene_val = raw.get("screensaver_scene")
    if isinstance(scene_val, str) and scene_val.strip():
        settings["screensaver_scene"] = scene_val.strip().lower()
    dm = raw.get("default_modes")
    if isinstance(dm, dict):
        settings["default_modes"] = {
            str(k): str(v) for k, v in dm.items() if isinstance(k, str) and isinstance(v, str) and v.strip()
        }
    wb = raw.get("weekly_budget_usd")
    if isinstance(wb, (int, float)) and not isinstance(wb, bool) and float(wb) > 0:
        settings["weekly_budget_usd"] = float(wb)
    return settings


def save_settings(updates: dict[str, object]) -> dict[str, object]:
    """Persist updated settings keys into settings.json and return the merged dict."""
    merged = load_settings()
    for key, val in updates.items():
        if key in ("screensaver_enabled", "notifications_enabled", "token_saver"):
            merged[key] = bool(val)
        elif key == "screensaver_timeout" and isinstance(val, (int, float)):
            merged[key] = max(10, int(val))
        elif key == "screensaver_scene" and isinstance(val, str) and val.strip():
            merged[key] = val.strip().lower()
        elif key == "weekly_budget_usd" and isinstance(val, (int, float)) and float(val) > 0:
            merged[key] = float(val)
        elif key == "default_modes" and isinstance(val, dict):
            cur = dict(merged.get("default_modes") or {}) if isinstance(merged.get("default_modes"), dict) else {}
            for ak, mv in val.items():
                if isinstance(ak, str) and isinstance(mv, str) and mv.strip():
                    cur[ak] = mv.strip()
            merged["default_modes"] = cur
    path = settings_file_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass
    return merged

