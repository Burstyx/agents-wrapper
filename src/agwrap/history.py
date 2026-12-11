"""Unified saved conversation discovery, local snapshot index, and context previews."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_COMMAND_TAG_RE = re.compile(r"^<(?:command-message|command-name|command-args|local-command-[^>]*)>")


@dataclass(frozen=True)
class PreviewTurn:
    """Single compact message turn shown in resume previews and chat recaps."""

    role: str
    text: str


@dataclass
class SavedConversation:
    """Normalized saved conversation entry across Claude Code, agy, and agwrap."""

    id: str
    adapter: str
    title: str
    cwd: str = ""
    model: str | None = None
    updated_at: float = 0.0
    turns: int = 0
    git_branch: str | None = None
    source: str = "agwrap"
    preview: list[PreviewTurn] = field(default_factory=list)
    done: bool = False


def _agwrap_config_dir() -> Path:
    override = os.environ.get("AGWRAP_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "agwrap"


def conversations_file_path() -> Path:
    """Return path to agwrap's local saved conversations index JSONL file."""
    return _agwrap_config_dir() / "conversations.jsonl"


def history_meta_file_path() -> Path:
    """Return path to persistent per-conversation overrides (titles, done, deleted)."""
    return _agwrap_config_dir() / "history_meta.json"


def _history_key(adapter: str, cid: str) -> str:
    return f"{(adapter or '').strip()}:{(cid or '').strip()}"


def _load_history_meta() -> dict[str, Any]:
    default: dict[str, Any] = {"titles": {}, "done": {}, "deleted": []}
    path = history_meta_file_path()
    if not path.is_file():
        return default
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return default
    if not isinstance(raw, dict):
        return default
    titles = raw.get("titles")
    done_map = raw.get("done")
    deleted = raw.get("deleted")
    return {
        "titles": {str(k): str(v) for k, v in titles.items()} if isinstance(titles, dict) else {},
        "done": {str(k): bool(v) for k, v in done_map.items()} if isinstance(done_map, dict) else {},
        "deleted": [str(x) for x in deleted if isinstance(x, str)] if isinstance(deleted, list) else [],
    }


def _save_history_meta(meta: dict[str, Any]) -> None:
    path = history_meta_file_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except Exception:
        return


def _claude_projects_dir() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(override).expanduser() if override else (Path.home() / ".claude")
    return base / "projects"


def _agy_home_dir() -> Path:
    override = os.environ.get("AGY_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".gemini" / "antigravity-cli"


def encode_claude_project_dir(cwd: Path) -> str:
    """Encode a workspace path using Claude Code's project slug scheme."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(Path(cwd).resolve()))


def _clean_preview_text(text: str, limit: int = 240) -> str:
    collapsed = " ".join(text.strip().split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def _parse_timestamp(value: Any) -> float:
    if isinstance(value, (int, float)):
        val = float(value)
        return val / 1000.0 if val > 1e12 else val
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return 0.0
        try:
            num = float(raw)
            return num / 1000.0 if num > 1e12 else num
        except ValueError:
            pass
        try:
            iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            return datetime.fromisoformat(iso).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def format_relative_time(ts: float) -> str:
    """Format a POSIX timestamp as compact relative age."""
    if ts <= 0:
        return ""
    delta = max(0.0, time.time() - ts)
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    if delta < 172800:
        return "yesterday"
    if delta < 86400 * 14:
        return f"{int(delta // 86400)}d ago"
    try:
        return datetime.fromtimestamp(ts).strftime("%m/%d")
    except Exception:
        return ""


def _same_workspace(path_a: str | Path, path_b: Path) -> bool:
    raw = str(path_a or "").strip()
    if not raw:
        return False
    try:
        return Path(raw).expanduser().resolve() == path_b.resolve()
    except Exception:
        return raw == str(path_b)


def _read_all_snapshots() -> list[SavedConversation]:
    path = conversations_file_path()
    if not path.exists():
        return []
    out: list[SavedConversation] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            cid = str(obj.get("id") or "").strip()
            adapter = str(obj.get("adapter") or "").strip()
            if not cid or not adapter:
                continue
            previews: list[PreviewTurn] = []
            for p in obj.get("preview") or []:
                if isinstance(p, dict) and p.get("role") in ("user", "assistant"):
                    ptxt = str(p.get("text") or "").strip()
                    if ptxt:
                        previews.append(PreviewTurn(role=p["role"], text=ptxt))
            out.append(
                SavedConversation(
                    id=cid,
                    adapter=adapter,
                    title=str(obj.get("title") or f"{adapter} · {cid[:8]}"),
                    cwd=str(obj.get("cwd") or ""),
                    model=obj.get("model"),
                    updated_at=float(obj.get("updated_at") or 0.0),
                    turns=int(obj.get("turns") or 0),
                    git_branch=obj.get("git_branch"),
                    source="agwrap",
                    preview=previews[-6:],
                    done=bool(obj.get("done")),
                )
            )
    except Exception:
        return []
    return out


def _rewrite_snapshots(items: list[SavedConversation]) -> None:
    path = conversations_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(items, key=lambda c: c.updated_at, reverse=True)[:200]
    lines = []
    for item in ordered:
        lines.append(
            json.dumps(
                {
                    "id": item.id,
                    "adapter": item.adapter,
                    "title": item.title,
                    "cwd": item.cwd,
                    "model": item.model,
                    "updated_at": item.updated_at,
                    "turns": item.turns,
                    "git_branch": item.git_branch,
                    "done": bool(item.done),
                    "preview": [{"role": p.role, "text": p.text} for p in item.preview],
                },
                ensure_ascii=False,
            )
        )
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def record_conversation_snapshot(
    conversation_id: str,
    adapter: str,
    cwd: Path | str,
    *,
    title: str | None = None,
    model: str | None = None,
    git_branch: str | None = None,
    preview: list[PreviewTurn] | None = None,
    turns: int | None = None,
    done: bool | None = None,
    force_title: bool = False,
) -> None:
    """Upsert a conversation summary into agwrap's persistent local JSONL index."""
    cid = (conversation_id or "").strip()
    adp = (adapter or "").strip()
    if not cid or not adp:
        return
    try:
        existing = _read_all_snapshots()
        by_key: dict[tuple[str, str], SavedConversation] = {
            (c.adapter, c.id): c for c in existing
        }
        prev = by_key.get((adp, cid))
        meta = _load_history_meta()
        meta_key = _history_key(adp, cid)
        meta_changed = False
        if meta_key in meta["deleted"]:
            meta["deleted"] = [x for x in meta["deleted"] if x != meta_key]
            meta_changed = True

        try:
            cwd_str = str(Path(cwd).resolve()) if cwd else ""
        except Exception:
            cwd_str = str(cwd or "")

        clean_title = (title or "").strip()
        if force_title and clean_title:
            meta["titles"][meta_key] = clean_title[:90]
            meta_changed = True
        elif meta_key in meta["titles"] and meta["titles"][meta_key].strip():
            clean_title = meta["titles"][meta_key].strip()
        elif not clean_title and prev is not None:
            clean_title = prev.title
        if not clean_title:
            clean_title = f"{adp} · {cid[:8]}"

        merged_done = (
            bool(done)
            if done is not None
            else (prev.done if prev is not None else bool(meta["done"].get(meta_key, False)))
        )
        if meta_changed:
            _save_history_meta(meta)

        merged_preview: list[PreviewTurn] = []
        source_turns = preview if preview is not None else (prev.preview if prev else [])
        for turn in source_turns[-6:]:
            ctxt = _clean_preview_text(turn.text, limit=240)
            if ctxt:
                merged_preview.append(PreviewTurn(role=turn.role, text=ctxt))

        merged_turns = max(
            turns if turns is not None else 0,
            prev.turns if prev is not None else 0,
        )
        by_key[(adp, cid)] = SavedConversation(
            id=cid,
            adapter=adp,
            title=clean_title[:90],
            cwd=cwd_str or (prev.cwd if prev else ""),
            model=model or (prev.model if prev else None),
            updated_at=time.time(),
            turns=merged_turns,
            git_branch=git_branch or (prev.git_branch if prev else None),
            source="agwrap",
            preview=merged_preview,
            done=merged_done,
        )
        _rewrite_snapshots(list(by_key.values()))
    except Exception:
        return


def rename_conversation(adapter: str, conversation_id: str, new_title: str) -> bool:
    """Persist a custom display title for a saved conversation across modals."""
    adp = (adapter or "").strip()
    cid = (conversation_id or "").strip()
    clean_title = _clean_preview_text(new_title, limit=90)
    if not adp or not cid or not clean_title:
        return False
    meta = _load_history_meta()
    meta["titles"][_history_key(adp, cid)] = clean_title
    _save_history_meta(meta)
    try:
        items = _read_all_snapshots()
        changed = False
        for item in items:
            if item.adapter == adp and item.id == cid:
                item.title = clean_title
                changed = True
        if changed:
            _rewrite_snapshots(items)
    except Exception:
        pass
    return True


def set_conversation_done(adapter: str, conversation_id: str, done: bool) -> bool:
    """Persist completed/done status for a conversation across agwrap history."""
    adp = (adapter or "").strip()
    cid = (conversation_id or "").strip()
    if not adp or not cid:
        return False
    meta = _load_history_meta()
    key = _history_key(adp, cid)
    if done:
        meta["done"][key] = True
    else:
        meta["done"][key] = False
    _save_history_meta(meta)
    try:
        items = _read_all_snapshots()
        changed = False
        for item in items:
            if item.adapter == adp and item.id == cid:
                item.done = bool(done)
                changed = True
        if changed:
            _rewrite_snapshots(items)
    except Exception:
        pass
    return True


def delete_conversation(
    adapter: str,
    conversation_id: str,
    cwd: Path | None = None,
) -> bool:
    """Delete a conversation from agwrap history, tombstone discovery, and prune native Claude logs."""
    adp = (adapter or "").strip()
    cid = (conversation_id or "").strip()
    if not adp or not cid:
        return False

    try:
        items = _read_all_snapshots()
        kept = [it for it in items if not (it.adapter == adp and it.id == cid)]
        if len(kept) != len(items) or conversations_file_path().exists():
            _rewrite_snapshots(kept)
    except Exception:
        pass

    meta = _load_history_meta()
    key = _history_key(adp, cid)
    if key not in meta["deleted"]:
        meta["deleted"].append(key)
    meta["titles"].pop(key, None)
    meta["done"].pop(key, None)
    _save_history_meta(meta)

    if adp == "claude":
        try:
            projects_dir = _claude_projects_dir()
            if projects_dir.is_dir():
                if cwd is not None:
                    (projects_dir / encode_claude_project_dir(cwd) / f"{cid}.jsonl").unlink(
                        missing_ok=True
                    )
                for jf in projects_dir.glob(f"*/{cid}.jsonl"):
                    jf.unlink(missing_ok=True)
        except OSError:
            pass
    return True


def load_agwrap_conversations(
    cwd: Path | None = None,
    adapter: str | None = None,
    include_all_workspaces: bool = False,
) -> list[SavedConversation]:
    """Load saved conversation snapshots recorded by agwrap."""
    items = _read_all_snapshots()
    out: list[SavedConversation] = []
    for item in items:
        if adapter and item.adapter != adapter:
            continue
        if not include_all_workspaces and cwd is not None:
            if not item.cwd or not _same_workspace(item.cwd, cwd):
                continue
        out.append(item)
    out.sort(key=lambda c: c.updated_at, reverse=True)
    return out


def _read_jsonl_head_tail(path: Path, head_bytes: int = 32_768, tail_bytes: int = 262_144) -> list[str]:
    size = path.stat().st_size
    if size <= head_bytes + tail_bytes:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    with path.open("rb") as fh:
        head_raw = fh.read(head_bytes)
        fh.seek(max(0, size - tail_bytes))
        tail_raw = fh.read(tail_bytes)
    head_lines = head_raw.decode("utf-8", errors="replace").splitlines()
    tail_lines = tail_raw.decode("utf-8", errors="replace").splitlines()
    if len(head_lines) > 1:
        head_lines = head_lines[:-1]
    if len(tail_lines) > 1:
        tail_lines = tail_lines[1:]
    return [*head_lines, *tail_lines]


_NOISE_TAGS = (
    "system-reminder",
    "local-command-stdout",
    "local-command-stderr",
    "local-command-caveat",
    "command-name",
    "command-message",
    "command-args",
    "task-notification",
    "user-prompt-submit-hook",
    "ide_opened_file",
    "ide_selection",
    "bash-input",
    "bash-stdout",
    "bash-stderr",
)
_NOISE_BLOCK_RE = re.compile(
    r"<(" + "|".join(re.escape(t) for t in _NOISE_TAGS) + r")(?:\s[^>]*)?>.*?</\1\s*>",
    re.DOTALL | re.IGNORECASE,
)
_NOISE_STRAY_RE = re.compile(
    r"</?(?:" + "|".join(re.escape(t) for t in _NOISE_TAGS) + r")(?:\s[^>]*)?>",
    re.IGNORECASE,
)


def strip_agent_markup(text: str) -> str:
    """Remove agent-internal XML blocks/tags (system reminders, command wrappers, etc.)."""
    cleaned = _NOISE_BLOCK_RE.sub("", text)
    cleaned = _NOISE_STRAY_RE.sub("", cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _extract_claude_message_text(content: Any) -> str:
    if isinstance(content, str):
        return strip_agent_markup(content)
    if isinstance(content, list):
        chunks: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                txt = block.get("text")
                if isinstance(txt, str) and txt.strip():
                    cleaned = strip_agent_markup(txt)
                    if cleaned:
                        chunks.append(cleaned)
        return "\n".join(chunks).strip()
    return ""


def _parse_claude_jsonl(path: Path) -> SavedConversation | None:
    try:
        stat = path.stat()
        lines = _read_jsonl_head_tail(path)
    except Exception:
        return None

    cid = path.stem
    conv_cwd = ""
    git_branch: str | None = None
    model: str | None = None
    custom_title: str | None = None
    summary_title: str | None = None
    first_user_text: str | None = None
    latest_ts = 0.0
    user_turns = 0
    preview: list[PreviewTurn] = []

    for raw in lines:
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue

        if obj.get("sessionId") and isinstance(obj["sessionId"], str):
            cid = obj["sessionId"]
        if obj.get("cwd") and not conv_cwd:
            conv_cwd = str(obj["cwd"])
        if obj.get("gitBranch"):
            git_branch = str(obj["gitBranch"])
        ts = _parse_timestamp(obj.get("timestamp"))
        if ts > latest_ts:
            latest_ts = ts

        ev_type = obj.get("type")
        if ev_type == "custom-title":
            ct = obj.get("customTitle") or obj.get("title")
            if isinstance(ct, str) and ct.strip():
                custom_title = ct.strip()
        elif ev_type == "summary":
            sm = obj.get("summary") or obj.get("title")
            if isinstance(sm, str) and sm.strip():
                summary_title = sm.strip()
        elif ev_type == "user":
            if obj.get("isMeta"):
                continue
            msg = obj.get("message")
            txt = _extract_claude_message_text(
                msg.get("content") if isinstance(msg, dict) else None
            )
            if not txt or _COMMAND_TAG_RE.match(txt):
                continue
            user_turns += 1
            if first_user_text is None:
                first_user_text = txt
            cleaned = _clean_preview_text(txt, limit=240)
            if cleaned:
                preview.append(PreviewTurn(role="user", text=cleaned))
        elif ev_type == "assistant":
            msg = obj.get("message")
            if isinstance(msg, dict):
                if msg.get("model"):
                    model = str(msg["model"])
                txt = _extract_claude_message_text(msg.get("content"))
                if txt:
                    cleaned = _clean_preview_text(txt, limit=240)
                    if cleaned:
                        preview.append(PreviewTurn(role="assistant", text=cleaned))

    if user_turns == 0 and not preview and not custom_title and not summary_title:
        return None

    title_raw = custom_title or summary_title or (
        first_user_text.splitlines()[0] if first_user_text else ""
    )
    title = _clean_preview_text(title_raw, limit=80) if title_raw else f"claude · {cid[:8]}"
    updated_at = latest_ts if latest_ts > 0 else stat.st_mtime
    turns = user_turns or len([p for p in preview if p.role == "user"]) or len(preview)

    return SavedConversation(
        id=cid,
        adapter="claude",
        title=title,
        cwd=conv_cwd,
        model=model,
        updated_at=updated_at,
        turns=turns,
        git_branch=git_branch,
        source="claude",
        preview=preview[-6:],
    )


def discover_claude_conversations(
    cwd: Path,
    include_all_workspaces: bool = False,
    limit: int = 40,
) -> list[SavedConversation]:
    """Discover native Claude Code sessions stored under ~/.claude/projects."""
    projects_dir = _claude_projects_dir()
    if not projects_dir.exists() or not projects_dir.is_dir():
        return []

    candidate_files: list[tuple[float, Path]] = []
    if include_all_workspaces:
        for pdir in projects_dir.iterdir():
            if not pdir.is_dir():
                continue
            for jf in pdir.glob("*.jsonl"):
                if jf.name.startswith("agent-"):
                    continue
                try:
                    candidate_files.append((jf.stat().st_mtime, jf))
                except OSError:
                    continue
        candidate_files.sort(key=lambda pair: pair[0], reverse=True)
        scan_files = [jf for _, jf in candidate_files[: max(limit * 2, 60)]]
    else:
        slug_dir = projects_dir / encode_claude_project_dir(cwd)
        if slug_dir.is_dir():
            for jf in slug_dir.glob("*.jsonl"):
                if jf.name.startswith("agent-"):
                    continue
                try:
                    candidate_files.append((jf.stat().st_mtime, jf))
                except OSError:
                    continue
            candidate_files.sort(key=lambda pair: pair[0], reverse=True)
            scan_files = [jf for _, jf in candidate_files[:limit]]
        else:
            # Fallback: inspect recent project directories and match stored `cwd`
            recent_dirs: list[tuple[float, Path]] = []
            for pdir in projects_dir.iterdir():
                if not pdir.is_dir():
                    continue
                try:
                    recent_dirs.append((pdir.stat().st_mtime, pdir))
                except OSError:
                    continue
            recent_dirs.sort(key=lambda pair: pair[0], reverse=True)
            scan_files = []
            for _, pdir in recent_dirs[:15]:
                for jf in pdir.glob("*.jsonl"):
                    if not jf.name.startswith("agent-"):
                        scan_files.append(jf)

    results: list[SavedConversation] = []
    for jf in scan_files:
        conv = _parse_claude_jsonl(jf)
        if conv is None:
            continue
        if not include_all_workspaces and conv.cwd and not _same_workspace(conv.cwd, cwd):
            slug_dir = projects_dir / encode_claude_project_dir(cwd)
            if jf.parent != slug_dir:
                continue
        if not conv.cwd and not include_all_workspaces:
            conv.cwd = str(cwd.resolve())
        results.append(conv)
        if len(results) >= limit:
            break

    results.sort(key=lambda c: c.updated_at, reverse=True)
    return results


def _load_agy_transcript_preview(cid: str) -> tuple[str | None, list[PreviewTurn]]:
    transcript = _agy_home_dir() / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    if not transcript.is_file():
        return None, []
    try:
        lines = _read_jsonl_head_tail(transcript, head_bytes=16_384, tail_bytes=131_072)
    except Exception:
        return None, []

    first_user: str | None = None
    turns: list[PreviewTurn] = []
    for raw in lines:
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        role_raw = str(obj.get("role") or obj.get("type") or "").lower()
        content = obj.get("text") or obj.get("content") or obj.get("message")
        if isinstance(content, dict):
            content = content.get("content") or content.get("text")
        txt = _extract_claude_message_text(content)
        if not txt:
            continue
        if role_raw in ("user", "user_input"):
            if first_user is None:
                first_user = _clean_preview_text(txt.splitlines()[0], limit=80)
            turns.append(PreviewTurn(role="user", text=_clean_preview_text(txt, limit=240)))
        elif role_raw in ("assistant", "model", "agent", "agent_response"):
            turns.append(PreviewTurn(role="assistant", text=_clean_preview_text(txt, limit=240)))
    return first_user, turns[-6:]


def _parse_agy_conversations_output(
    raw_text: str,
    cwd: Path,
    include_all_workspaces: bool,
) -> list[SavedConversation]:
    cleaned = raw_text.strip()
    if not cleaned:
        return []

    parsed_json: Any = None
    if cleaned.startswith("[") or cleaned.startswith("{"):
        try:
            parsed_json = json.loads(cleaned)
        except Exception:
            parsed_json = None

    items_raw: list[Any] | None = None
    if isinstance(parsed_json, list):
        items_raw = parsed_json
    elif isinstance(parsed_json, dict):
        for key in ("conversations", "items", "data", "sessions"):
            if isinstance(parsed_json.get(key), list):
                items_raw = parsed_json[key]
                break

    results: list[SavedConversation] = []
    if items_raw is not None:
        for entry in items_raw:
            if not isinstance(entry, dict):
                continue
            cid = str(entry.get("id") or entry.get("conversation_id") or "").strip()
            if not cid:
                continue
            conv_cwd = str(entry.get("cwd") or entry.get("workspace") or "").strip()
            if not include_all_workspaces and conv_cwd and not _same_workspace(conv_cwd, cwd):
                continue
            raw_title = str(
                entry.get("name") or entry.get("title") or entry.get("summary") or ""
            ).strip()
            ts = _parse_timestamp(
                entry.get("last_active")
                or entry.get("updated_at")
                or entry.get("updatedAt")
                or entry.get("created_at")
            )
            turns_val = entry.get("steps") or entry.get("turns") or entry.get("message_count") or 0
            try:
                turns_int = int(turns_val)
            except (TypeError, ValueError):
                turns_int = 0
            first_user, preview = _load_agy_transcript_preview(cid)
            title = _clean_preview_text(raw_title or first_user or f"agy · {cid[:8]}", limit=80)
            results.append(
                SavedConversation(
                    id=cid,
                    adapter="agy",
                    title=title,
                    cwd=conv_cwd,
                    model=entry.get("model"),
                    updated_at=ts,
                    turns=turns_int or len([p for p in preview if p.role == "user"]),
                    git_branch=entry.get("git_branch") or entry.get("gitBranch"),
                    source="agy",
                    preview=preview,
                )
            )
        return results

    # Fallback plain-text parser
    for line in cleaned.splitlines():
        m = _UUID_RE.search(line)
        if not m:
            continue
        cid = m.group(0)
        rest = (line[: m.start()] + " " + line[m.end() :]).strip(" -|\t")
        rest = re.sub(r"\s+", " ", rest).strip()
        first_user, preview = _load_agy_transcript_preview(cid)
        title = _clean_preview_text(rest or first_user or f"agy · {cid[:8]}", limit=80)
        results.append(
            SavedConversation(
                id=cid,
                adapter="agy",
                title=title,
                cwd="",
                updated_at=0.0,
                turns=len([p for p in preview if p.role == "user"]),
                source="agy",
                preview=preview,
            )
        )
    return results


async def _run_agy_cmd(argv: list[str], cwd: Path, timeout: float = 4.0) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            return 1, ""
        return (proc.returncode or 0), stdout_b.decode("utf-8", errors="replace").strip()
    except Exception:
        return 1, ""


async def discover_agy_conversations(
    cwd: Path,
    base_cmd: list[str] | None = None,
    include_all_workspaces: bool = False,
    limit: int = 40,
) -> list[SavedConversation]:
    """Discover Antigravity CLI conversations via `agy conversations list`."""
    cmd = list(base_cmd) if base_cmd else ["agy"]
    code, out = await _run_agy_cmd([*cmd, "conversations", "list", "--json"], cwd)
    items = (
        _parse_agy_conversations_output(out, cwd, include_all_workspaces)
        if code == 0 and out
        else []
    )
    if not items:
        code_txt, out_txt = await _run_agy_cmd([*cmd, "conversations", "list"], cwd)
        if code_txt == 0 and out_txt:
            items = _parse_agy_conversations_output(out_txt, cwd, include_all_workspaces)
    items.sort(key=lambda c: c.updated_at, reverse=True)
    return items[:limit]


def _is_generic_title(conv: SavedConversation) -> bool:
    return conv.title.startswith(f"{conv.adapter} · ") or conv.title == conv.id[:8]


async def discover_conversations(
    cwd: Path,
    *,
    adapter: str | None = None,
    agy_base_cmd: list[str] | None = None,
    include_all_workspaces: bool = False,
    limit: int = 40,
) -> list[SavedConversation]:
    """Discover and merge saved conversations from agwrap index, Claude Code, and agy."""
    target_cwd = Path(cwd).resolve()

    local_task = asyncio.to_thread(
        load_agwrap_conversations,
        target_cwd,
        adapter,
        include_all_workspaces,
    )
    claude_task = (
        asyncio.to_thread(discover_claude_conversations, target_cwd, include_all_workspaces, limit)
        if adapter in (None, "claude")
        else None
    )
    agy_task = (
        discover_agy_conversations(
            target_cwd,
            base_cmd=agy_base_cmd,
            include_all_workspaces=include_all_workspaces,
            limit=limit,
        )
        if adapter in (None, "agy")
        else None
    )

    tasks: list[Any] = [local_task]
    if claude_task is not None:
        tasks.append(claude_task)
    if agy_task is not None:
        tasks.append(agy_task)

    gathered = await asyncio.gather(*tasks, return_exceptions=True)

    meta = _load_history_meta()
    deleted_keys = set(meta.get("deleted") or ())
    title_overrides: dict[str, str] = meta.get("titles") or {}
    done_overrides: dict[str, bool] = meta.get("done") or {}

    merged: dict[tuple[str, str], SavedConversation] = {}
    for batch in gathered:
        if isinstance(batch, Exception) or not isinstance(batch, list):
            continue
        for item in batch:
            meta_key = _history_key(item.adapter, item.id)
            if meta_key in deleted_keys:
                continue
            key = (item.adapter, item.id)
            cur = merged.get(key)
            if cur is None:
                merged[key] = SavedConversation(
                    id=item.id,
                    adapter=item.adapter,
                    title=item.title,
                    cwd=item.cwd,
                    model=item.model,
                    updated_at=item.updated_at,
                    turns=item.turns,
                    git_branch=item.git_branch,
                    source=item.source,
                    preview=list(item.preview),
                    done=bool(item.done),
                )
                continue

            if _is_generic_title(cur) and not _is_generic_title(item):
                cur.title = item.title
            if not cur.cwd and item.cwd:
                cur.cwd = item.cwd
            if not cur.model and item.model:
                cur.model = item.model
            if not cur.git_branch and item.git_branch:
                cur.git_branch = item.git_branch
            cur.updated_at = max(cur.updated_at, item.updated_at)
            cur.turns = max(cur.turns, item.turns)
            cur.done = cur.done or bool(item.done)
            if len(item.preview) > len(cur.preview):
                cur.preview = list(item.preview)

    for cur in merged.values():
        meta_key = _history_key(cur.adapter, cur.id)
        if meta_key in title_overrides and str(title_overrides[meta_key]).strip():
            cur.title = str(title_overrides[meta_key]).strip()
        if meta_key in done_overrides:
            cur.done = bool(done_overrides[meta_key])

    ordered = sorted(merged.values(), key=lambda c: c.updated_at, reverse=True)
    return ordered[:limit]


def load_conversation_preview(
    adapter: str,
    conversation_id: str,
    cwd: Path,
) -> list[PreviewTurn]:
    """Synchronously load preview turns for a conversation ID across local stores."""
    cid = (conversation_id or "").strip()
    if not cid:
        return []

    for snap in _read_all_snapshots():
        if snap.adapter == adapter and snap.id == cid and snap.preview:
            return list(snap.preview)

    if adapter == "claude":
        projects_dir = _claude_projects_dir()
        if projects_dir.is_dir():
            slug_file = projects_dir / encode_claude_project_dir(cwd) / f"{cid}.jsonl"
            if slug_file.is_file():
                parsed = _parse_claude_jsonl(slug_file)
                if parsed and parsed.preview:
                    return parsed.preview
            for jf in projects_dir.glob(f"*/{cid}.jsonl"):
                parsed = _parse_claude_jsonl(jf)
                if parsed and parsed.preview:
                    return parsed.preview
    elif adapter == "agy":
        _, preview = _load_agy_transcript_preview(cid)
        if preview:
            return preview

    return []


def load_conversation_history_turns(
    adapter: str,
    conversation_id: str,
    cwd: Path,
    max_turns: int = 30,
) -> list[PreviewTurn]:
    """Load full (markdown-preserving) recent turns for displaying a resumed conversation."""
    cid = (conversation_id or "").strip()
    if not cid:
        return []

    def _cap(txt: str, limit: int = 12_000) -> str:
        s = txt.strip()
        if len(s) <= limit:
            return s
        return s[: limit - 1].rstrip() + "…"

    if adapter == "claude":
        projects_dir = _claude_projects_dir()
        target_file: Path | None = None
        if projects_dir.is_dir():
            cand = projects_dir / encode_claude_project_dir(cwd) / f"{cid}.jsonl"
            if cand.is_file():
                target_file = cand
            else:
                for jf in projects_dir.glob(f"*/{cid}.jsonl"):
                    target_file = jf
                    break
        if target_file is not None:
            try:
                lines = _read_jsonl_head_tail(target_file, head_bytes=32_768, tail_bytes=524_288)
                turns: list[PreviewTurn] = []
                for raw in lines:
                    s = raw.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    ev_type = obj.get("type")
                    if ev_type == "user" and not obj.get("isMeta"):
                        msg = obj.get("message")
                        txt = _extract_claude_message_text(
                            msg.get("content") if isinstance(msg, dict) else None
                        )
                        if txt and not _COMMAND_TAG_RE.match(txt):
                            turns.append(PreviewTurn(role="user", text=_cap(txt)))
                    elif ev_type == "assistant":
                        msg = obj.get("message")
                        if isinstance(msg, dict):
                            txt = _extract_claude_message_text(msg.get("content"))
                            if txt:
                                turns.append(PreviewTurn(role="assistant", text=_cap(txt)))
                if turns:
                    return turns[-max_turns:]
            except Exception:
                pass

    elif adapter == "agy":
        transcript = _agy_home_dir() / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if transcript.is_file():
            try:
                lines = _read_jsonl_head_tail(transcript, head_bytes=32_768, tail_bytes=524_288)
                turns = []
                for raw in lines:
                    s = raw.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    role_raw = str(obj.get("role") or obj.get("type") or "").lower()
                    content = obj.get("text") or obj.get("content") or obj.get("message")
                    if isinstance(content, dict):
                        content = content.get("content") or content.get("text")
                    txt = _extract_claude_message_text(content)
                    if not txt:
                        continue
                    if role_raw in ("user", "user_input"):
                        turns.append(PreviewTurn(role="user", text=_cap(txt)))
                    elif role_raw in ("assistant", "model", "agent", "agent_response"):
                        turns.append(PreviewTurn(role="assistant", text=_cap(txt)))
                if turns:
                    return turns[-max_turns:]
            except Exception:
                pass

    fallback = load_conversation_preview(adapter, cid, cwd)
    return fallback[-max_turns:] if fallback else []


def load_conversation_model(adapter: str, conversation_id: str, cwd: Path) -> str | None:
    """Return the last known model slug for a saved conversation, if available."""
    cid = (conversation_id or "").strip()
    if not cid:
        return None
    for snap in _read_all_snapshots():
        if snap.adapter == adapter and snap.id == cid and snap.model:
            return snap.model
    if adapter == "claude":
        projects_dir = _claude_projects_dir()
        if projects_dir.is_dir():
            cand = projects_dir / encode_claude_project_dir(cwd) / f"{cid}.jsonl"
            if cand.is_file():
                parsed = _parse_claude_jsonl(cand)
                if parsed and parsed.model:
                    return parsed.model
            for jf in projects_dir.glob(f"*/{cid}.jsonl"):
                parsed = _parse_claude_jsonl(jf)
                if parsed and parsed.model:
                    return parsed.model
    return None


