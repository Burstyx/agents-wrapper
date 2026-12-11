"""Shared interactive checklist model and markdown persistence for agwrap."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
from typing import Literal
import uuid

ChecklistStatus = Literal["pending", "in_progress", "done", "skipped"]
ChecklistOwner = Literal["user", "agent"]

_LINE_RE = re.compile(r"^\s*[-*]\s+\[([ xX/~-])\]\s+(.+?)\s*$")
_AGENT_TAG_RE = re.compile(r"\s*<!--\s*agent(?::([^>]*))?\s*-->\s*$")


@dataclass
class ChecklistItem:
    """Single item in the shared user/agent checklist."""

    id: str
    title: str
    status: ChecklistStatus = "pending"
    owner: ChecklistOwner = "user"


def _config_dir() -> Path:
    override = os.environ.get("AGWRAP_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "agwrap"


def checklist_file_for_cwd(cwd: Path) -> Path:
    """Return the persistent markdown checklist path for a workspace directory."""
    try:
        resolved = str(cwd.resolve())
    except OSError:
        resolved = str(cwd)
    digest = sha256(resolved.encode("utf-8")).hexdigest()[:12]
    return _config_dir() / "checklists" / f"{digest}.md"


def normalize_checklist_status(raw: str) -> ChecklistStatus:
    val = (raw or "").strip().lower()
    if val in ("done", "completed", "complete", "x", "checked"):
        return "done"
    if val in ("in_progress", "in-progress", "active", "working", "doing", "/", "~"):
        return "in_progress"
    if val in ("skipped", "skip", "cancelled", "canceled", "-"):
        return "skipped"
    return "pending"


def parse_checklist_markdown(text: str) -> list[ChecklistItem]:
    """Parse standard markdown task list items into ChecklistItem objects."""
    items: list[ChecklistItem] = []
    for raw_line in text.splitlines():
        m = _LINE_RE.match(raw_line)
        if not m:
            continue
        marker, body = m.group(1), m.group(2).strip()
        owner: ChecklistOwner = "user"
        item_id = uuid.uuid4().hex[:8]
        tag_m = _AGENT_TAG_RE.search(body)
        if tag_m:
            owner = "agent"
            if tag_m.group(1) and tag_m.group(1).strip():
                item_id = tag_m.group(1).strip()
            body = body[: tag_m.start()].strip()
        if not body:
            continue
        if marker in ("x", "X"):
            status: ChecklistStatus = "done"
        elif marker in ("/", "~"):
            status = "in_progress"
        elif marker == "-":
            status = "skipped"
        else:
            status = "pending"
        items.append(ChecklistItem(id=item_id, title=body, status=status, owner=owner))
    return items


def serialize_checklist_markdown(items: list[ChecklistItem]) -> str:
    """Serialize checklist items to a clean, agent-readable markdown file."""
    lines = ["# Checklist", ""]
    marker_map: dict[ChecklistStatus, str] = {
        "pending": " ",
        "in_progress": "/",
        "done": "x",
        "skipped": "-",
    }
    for item in items:
        title = " ".join(item.title.split()).strip()
        if not title:
            continue
        marker = marker_map.get(item.status, " ")
        suffix = f" <!-- agent:{item.id} -->" if item.owner == "agent" else ""
        lines.append(f"- [{marker}] {title}{suffix}")
    lines.append("")
    return "\n".join(lines)


def load_checklist(path: Path) -> list[ChecklistItem]:
    if not path.is_file():
        return []
    try:
        return parse_checklist_markdown(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return []


def save_checklist(path: Path, items: list[ChecklistItem]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(serialize_checklist_markdown(items), encoding="utf-8")


def apply_agent_checklist_update(
    current: list[ChecklistItem],
    *,
    mode: str,
    raw_items: list[dict[str, str]],
) -> list[ChecklistItem]:
    """Apply an agent-emitted checklist update (replace, add, or update)."""
    if mode == "replace":
        next_items: list[ChecklistItem] = []
        for idx, entry in enumerate(raw_items):
            title = " ".join(str(entry.get("title") or "").split()).strip()
            if not title:
                continue
            item_id = str(entry.get("id") or f"ag-{idx + 1}").strip()
            status = normalize_checklist_status(str(entry.get("status") or "pending"))
            next_items.append(
                ChecklistItem(id=item_id, title=title, status=status, owner="agent")
            )
        return next_items

    updated = [
        ChecklistItem(id=it.id, title=it.title, status=it.status, owner=it.owner)
        for it in current
    ]
    if mode == "add":
        for entry in raw_items:
            title = " ".join(str(entry.get("title") or "").split()).strip()
            if not title:
                continue
            item_id = str(entry.get("id") or uuid.uuid4().hex[:8]).strip()
            status = normalize_checklist_status(str(entry.get("status") or "pending"))
            updated.append(
                ChecklistItem(id=item_id, title=title, status=status, owner="agent")
            )
        return updated

    if mode == "update":
        for entry in raw_items:
            target_id = str(entry.get("id") or "").strip()
            new_title = " ".join(str(entry.get("title") or "").split()).strip()
            raw_status = str(entry.get("status") or "").strip()
            matched: ChecklistItem | None = None
            if target_id:
                matched = next((it for it in updated if it.id == target_id), None)
                if matched is None and target_id.isdigit():
                    idx = int(target_id) - 1
                    if 0 <= idx < len(updated):
                        matched = updated[idx]
            if matched is None and new_title:
                low = new_title.lower()
                matched = next((it for it in updated if it.title.lower() == low), None)
            if matched is not None:
                if raw_status:
                    if raw_status.lower() == "deleted":
                        updated = [it for it in updated if it is not matched]
                        continue
                    matched.status = normalize_checklist_status(raw_status)
                if new_title:
                    matched.title = new_title
                matched.owner = "agent"
        return updated

    return updated


def format_checklist_for_agent(
    items: list[ChecklistItem], checklist_path: Path, *, eco_mode: bool = False
) -> str:
    """Format the current checklist as an actionable prompt for the active agent."""
    active_items = (
        [it for it in items if it.status in ("pending", "in_progress")]
        if eco_mode
        else items
    )
    if eco_mode and not active_items and items:
        active_items = items
    lines = [
        "Here is our shared checklist. Work through the pending/in-progress items and keep it updated "
        f"(either via your todo/steps tool or by updating `{checklist_path}`):",
        "",
    ]
    marker_map: dict[ChecklistStatus, str] = {
        "pending": " ",
        "in_progress": "/",
        "done": "x",
        "skipped": "-",
    }
    if not active_items:
        lines.append("(The checklist is currently empty — feel free to populate it with your plan.)")
    else:
        for item in active_items:
            lines.append(f"- [{marker_map.get(item.status, ' ')}] {item.title}")
    return "\n".join(lines)
