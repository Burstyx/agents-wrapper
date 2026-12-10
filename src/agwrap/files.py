"""Workspace file discovery, fuzzy @file matching, and persistent prompt history."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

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


async def list_workspace_files(cwd: Path, limit: int = 3000) -> list[str]:
    """List relative workspace files via `git ls-files`, falling back to os.walk."""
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
