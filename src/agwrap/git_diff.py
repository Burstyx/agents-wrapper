"""Async Git workspace inspector, diff parser, and Rich renderer."""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from pygments.lexer import Lexer
from pygments.lexers import TextLexer, get_lexer_by_name, get_lexer_for_filename
from pygments.styles import get_style_by_name
from pygments.token import _TokenType
from pygments.util import ClassNotFound
from rich.style import Style
from rich.text import Text

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")


@dataclass(frozen=True)
class DiffHunk:
    """Represents a parsed unified diff hunk with section and file headers."""

    header: str
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: list[str] = field(default_factory=list)
    section: str = "unstaged"
    file_header: tuple[str, ...] = ()


@dataclass(frozen=True)
class FileChange:
    """Represents a single changed file in the Git working tree / index."""

    path: str
    status: str
    staged: bool
    unstaged: bool
    untracked: bool
    additions: int = 0
    deletions: int = 0


@dataclass(frozen=True)
class RepoState:
    """Snapshot of the workspace's Git status."""

    is_git_repo: bool
    root: Path | None
    branch: str
    files: list[FileChange]
    fingerprint: str = ""

    @property
    def total_additions(self) -> int:
        return sum(f.additions for f in self.files)

    @property
    def total_deletions(self) -> int:
        return sum(f.deletions for f in self.files)


@dataclass(frozen=True)
class GitPublishInfo:
    """Snapshot of Git branch, remote/upstream, and ahead/behind counts for shipping."""

    is_git_repo: bool
    root: Path | None
    branch: str
    detached: bool
    unborn: bool
    remote: str | None
    upstream: str | None
    ahead: int
    behind: int


def parse_hunks(diff_text: str, *, default_section: str = "unstaged") -> list[DiffHunk]:
    """Parse unified diff hunks from diff text, preserving section and file headers."""
    hunks: list[DiffHunk] = []
    current_header: str | None = None
    old_start = old_count = new_start = new_count = 0
    current_lines: list[str] = []
    current_section = default_section
    hunk_section = default_section
    current_file_header: list[str] = []
    hunk_file_header: tuple[str, ...] = ()

    def _flush() -> None:
        nonlocal current_header, current_lines
        if current_header is not None:
            hunks.append(
                DiffHunk(
                    header=current_header,
                    old_start=old_start,
                    old_count=old_count,
                    new_start=new_start,
                    new_count=new_count,
                    lines=current_lines,
                    section=hunk_section,
                    file_header=hunk_file_header,
                )
            )
            current_header = None
            current_lines = []

    for line in diff_text.splitlines():
        if line == "=== [UNSTAGED WORKTREE] ===":
            _flush()
            current_section = "unstaged"
            current_file_header = []
            continue
        if line == "=== [STAGED INDEX] ===":
            _flush()
            current_section = "staged"
            current_file_header = []
            continue

        match = _HUNK_HEADER_RE.match(line)
        if match:
            _flush()
            current_header = line
            old_start = int(match.group(1))
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_start = int(match.group(3))
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            current_lines = []
            hunk_section = current_section
            hunk_file_header = tuple(current_file_header)
        elif current_header is not None:
            if line == "" or line.startswith(("diff --git ", "--- ", "+++ ", "=== ")):
                _flush()
                if line.startswith("diff --git "):
                    current_file_header = []
                elif line.startswith("--- "):
                    current_file_header = [line]
                elif line.startswith("+++ "):
                    current_file_header.append(line)
            else:
                current_lines.append(line)
        else:
            if line.startswith("diff --git "):
                current_file_header = []
            elif line == "new file":
                current_section = "untracked"
            elif line.startswith("--- "):
                current_file_header = [line]
            elif line.startswith("+++ "):
                current_file_header.append(line)

    _flush()
    return hunks


async def _run_git(
    cwd: Path,
    *args: str,
    env: dict[str, str] | None = None,
    stdin_devnull: bool = False,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.DEVNULL if stdin_devnull else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await proc.communicate()
    return (
        proc.returncode or 0,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


async def _run_git_stdin(cwd: Path, stdin_text: str, *args: str) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=cwd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await proc.communicate(stdin_text.encode("utf-8"))
    return (
        proc.returncode or 0,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


def _unquote_git_path(raw: str) -> str:
    if raw.startswith('"') and raw.endswith('"'):
        inner = raw[1:-1]
        return inner.encode("utf-8").decode("unicode_escape")
    return raw


def _parse_numstat(output: str) -> dict[str, tuple[int, int]]:
    stats: dict[str, tuple[int, int]] = {}
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        add_s, del_s, path = parts[0], parts[1], parts[-1]
        adds = int(add_s) if add_s.isdigit() else 0
        dels = int(del_s) if del_s.isdigit() else 0
        prev = stats.get(path, (0, 0))
        stats[path] = (prev[0] + adds, prev[1] + dels)
    return stats


def _count_untracked_lines(file_path: Path, max_lines: int = 500) -> int:
    try:
        with file_path.open("rb") as fh:
            raw = fh.read(65536)
    except OSError:
        return 0
    if not raw or b"\x00" in raw[:4096]:
        return 0
    count = raw.count(b"\n")
    if not raw.endswith(b"\n"):
        count += 1
    return min(count, max_lines)


def _build_repo_state_sync(
    root: Path,
    branch: str,
    status_out: str,
    unstaged_ns: str,
    staged_ns: str,
) -> RepoState:
    unstaged_stats = _parse_numstat(unstaged_ns)
    staged_stats = _parse_numstat(staged_ns)

    files: list[FileChange] = []
    seen_paths: set[str] = set()
    fp_hasher = hashlib.sha1()
    fp_hasher.update(branch.encode("utf-8"))
    fp_hasher.update(status_out.encode("utf-8"))
    fp_hasher.update(unstaged_ns.encode("utf-8"))
    fp_hasher.update(staged_ns.encode("utf-8"))

    untracked_counted = 0
    for line in status_out.splitlines():
        if len(line) < 4:
            continue
        x, y = line[0], line[1]
        raw_path = line[3:]
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1]
        rel_path = _unquote_git_path(raw_path)
        if rel_path in seen_paths:
            continue
        seen_paths.add(rel_path)

        untracked = x == "?" and y == "?"
        staged = not untracked and x not in (" ", "?")
        unstaged = not untracked and y not in (" ", "?")

        full = root / rel_path
        try:
            st = full.stat()
            fp_hasher.update(f"{rel_path}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8"))
        except OSError:
            st = None
            fp_hasher.update(f"{rel_path}:missing".encode("utf-8"))

        if untracked:
            status_code = "?"
            if untracked_counted < 200 and st is not None and st.st_size <= 1_048_576:
                adds = _count_untracked_lines(full)
                untracked_counted += 1
            else:
                adds = 0
            dels = 0
        else:
            status_code = y if y != " " else x
            u_add, u_del = unstaged_stats.get(rel_path, (0, 0))
            s_add, s_del = staged_stats.get(rel_path, (0, 0))
            adds = u_add + s_add
            dels = u_del + s_del

        files.append(
            FileChange(
                path=rel_path,
                status=status_code,
                staged=staged,
                unstaged=unstaged,
                untracked=untracked,
                additions=adds,
                deletions=dels,
            )
        )

    return RepoState(
        is_git_repo=True,
        root=root,
        branch=branch,
        files=files,
        fingerprint=fp_hasher.hexdigest(),
    )


async def get_repo_state(cwd: Path) -> RepoState:
    """Inspect current Git repository branch, changed files, and stats."""
    rc, top_out, _ = await _run_git(cwd, "rev-parse", "--show-toplevel")
    if rc != 0 or not top_out.strip():
        return RepoState(is_git_repo=False, root=None, branch="no-git", files=[], fingerprint="no-git")

    root = Path(top_out.strip())
    b_rc, b_out, _ = await _run_git(root, "branch", "--show-current")
    branch = b_out.strip() if b_rc == 0 else ""
    if not branch:
        h_rc, _, _ = await _run_git(root, "rev-parse", "--verify", "HEAD")
        branch = "HEAD (detached)" if h_rc == 0 else "HEAD (unborn)"

    s_rc, status_out, _ = await _run_git(root, "status", "--porcelain=v1", "-uall")
    if s_rc != 0:
        return RepoState(is_git_repo=True, root=root, branch=branch, files=[], fingerprint=branch)

    _, unstaged_ns, _ = await _run_git(root, "diff", "--numstat")
    _, staged_ns, _ = await _run_git(root, "diff", "--cached", "--numstat")

    return await asyncio.to_thread(
        _build_repo_state_sync,
        root,
        branch,
        status_out,
        unstaged_ns,
        staged_ns,
    )


def _truncate_diff_text(text: str, max_lines: int = 2500) -> str:
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text
    kept = lines[:max_lines]
    kept.append(f"... ({len(lines) - max_lines} more diff lines truncated for performance)")
    return "\n".join(kept)


async def get_file_diff(cwd: Path, change: FileChange) -> tuple[str, list[DiffHunk]]:
    """Build unified diff text and parsed hunks for a changed file."""
    rc, top_out, _ = await _run_git(cwd, "rev-parse", "--show-toplevel")
    root = Path(top_out.strip()) if rc == 0 and top_out.strip() else cwd

    if change.untracked:
        target = root / change.path
        try:
            with target.open("rb") as fh:
                raw = fh.read(262_144)
        except OSError as exc:
            msg = f"Cannot read {change.path}: {exc}"
            return msg, []

        if b"\x00" in raw[:4096]:
            return f"Binary untracked file: {change.path} ({len(raw)} bytes)", []

        all_lines = raw.decode("utf-8", errors="replace").splitlines()
        max_preview = 400
        truncated = len(all_lines) > max_preview
        shown = all_lines[:max_preview]
        header = [
            f"diff --git a/{change.path} b/{change.path}",
            "new file",
            "--- /dev/null",
            f"+++ b/{change.path}",
            f"@@ -0,0 +1,{len(shown)} @@",
        ]
        body = [f"+{line}" for line in shown]
        if truncated:
            body.append(f"... ({len(all_lines) - max_preview} more lines truncated)")
        text = "\n".join(header + body)
        return text, parse_hunks(text)

    sections: list[str] = []
    seen_outputs: set[str] = set()
    if change.unstaged:
        _, out, _ = await _run_git(root, "diff", "--no-color", "--", change.path)
        stripped_out = out.strip()
        if stripped_out and stripped_out not in seen_outputs:
            seen_outputs.add(stripped_out)
            if change.staged:
                sections.append("=== [UNSTAGED WORKTREE] ===\n" + out.rstrip())
            else:
                sections.append(out.rstrip())

    if change.staged:
        _, out, _ = await _run_git(root, "diff", "--cached", "--no-color", "--", change.path)
        stripped_out = out.strip()
        if stripped_out and stripped_out not in seen_outputs:
            seen_outputs.add(stripped_out)
            if change.unstaged:
                sections.append("=== [STAGED INDEX] ===\n" + out.rstrip())
            else:
                sections.append(out.rstrip())

    if not sections:
        return f"No textual diff available for {change.path}.", []

    combined = _truncate_diff_text("\n\n".join(sections))
    default_section = "staged" if (change.staged and not change.unstaged) else "unstaged"
    return combined, parse_hunks(combined, default_section=default_section)


async def _has_head(root: Path) -> bool:
    rc, _, _ = await _run_git(root, "rev-parse", "--verify", "HEAD")
    return rc == 0


async def _resolve_root(cwd: Path) -> Path:
    rc, top_out, _ = await _run_git(cwd, "rev-parse", "--show-toplevel")
    if rc == 0 and top_out.strip():
        return Path(top_out.strip()).resolve()
    return cwd


async def stage_file(cwd: Path, path: str) -> tuple[bool, str]:
    root = await _resolve_root(cwd)
    rc, _, err = await _run_git(root, "add", "--", path)
    if rc == 0:
        return True, f"Staged {path}"
    return False, err.strip() or f"Failed to stage {path}"


async def unstage_file(cwd: Path, path: str) -> tuple[bool, str]:
    root = await _resolve_root(cwd)
    if await _has_head(root):
        rc, _, err = await _run_git(root, "reset", "HEAD", "--", path)
    else:
        rc, _, err = await _run_git(root, "rm", "--cached", "--", path)
    if rc == 0:
        return True, f"Unstaged {path}"
    return False, err.strip() or f"Failed to unstage {path}"


async def revert_file(cwd: Path, change: FileChange) -> tuple[bool, str]:
    """Revert a tracked change or delete an untracked file inside the repo root."""
    rc, top_out, _ = await _run_git(cwd, "rev-parse", "--show-toplevel")
    if rc != 0 or not top_out.strip():
        return False, "Not inside a Git repository"
    root = Path(top_out.strip()).resolve()
    target = (root / change.path).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return False, f"Refusing to touch path outside repo root: {change.path}"

    if change.untracked:
        try:
            target.unlink(missing_ok=True)
            return True, f"Deleted untracked file {change.path}"
        except OSError as exc:
            return False, f"Failed to delete {change.path}: {exc}"

    has_head = await _has_head(root)
    in_head = False
    if has_head:
        c_rc, _, _ = await _run_git(root, "cat-file", "-e", f"HEAD:{change.path}")
        in_head = c_rc == 0

    if in_head:
        r_rc, _, err = await _run_git(root, "checkout", "HEAD", "--", change.path)
        if r_rc == 0:
            return True, f"Reverted {change.path} to HEAD"
        return False, err.strip() or f"Failed to revert {change.path}"

    # Newly staged file not present in HEAD: unstage and remove from disk.
    u_rc, _, err = await _run_git(root, "rm", "-f", "--cached", "--", change.path)
    if u_rc != 0:
        return False, err.strip() or f"Failed to unstage new file {change.path}"
    try:
        target.unlink(missing_ok=True)
    except OSError as exc:
        return False, f"Unstaged {change.path}, but failed to delete file: {exc}"
    return True, f"Removed newly staged file {change.path}"


def build_hunk_patch(hunk: DiffHunk, path: str) -> str:
    """Build a standalone unified patch string for a single DiffHunk."""
    if (
        len(hunk.file_header) >= 2
        and hunk.file_header[0].startswith("--- ")
        and hunk.file_header[1].startswith("+++ ")
    ):
        header_lines = list(hunk.file_header[:2])
    else:
        header_lines = [f"--- a/{path}", f"+++ b/{path}"]
    body_lines = [ln for ln in hunk.lines if ln != ""]
    return "\n".join([*header_lines, hunk.header, *body_lines]) + "\n"


async def stage_hunk(cwd: Path, change: FileChange, hunk: DiffHunk) -> tuple[bool, str]:
    """Stage an unstaged hunk or unstage a staged hunk cleanly using git apply --cached."""
    if change.untracked:
        return await stage_file(cwd, change.path)
    root = await _resolve_root(cwd)
    patch = build_hunk_patch(hunk, change.path)
    if hunk.section == "staged":
        rc, _, err = await _run_git_stdin(
            root, patch, "apply", "--cached", "--reverse", "--recount", "-"
        )
        if rc == 0:
            return True, f"Unstaged hunk in {change.path}"
        return False, err.strip() or f"Failed to unstage hunk in {change.path}"
    rc, _, err = await _run_git_stdin(root, patch, "apply", "--cached", "--recount", "-")
    if rc == 0:
        return True, f"Staged hunk in {change.path}"
    return False, err.strip() or f"Failed to stage hunk in {change.path}"


async def revert_hunk(cwd: Path, change: FileChange, hunk: DiffHunk) -> tuple[bool, str]:
    """Revert a single hunk from the worktree (or from index + worktree when staged)."""
    if change.untracked:
        return False, "Untracked file: use 'x' to delete the whole file."
    root = await _resolve_root(cwd)
    patch = build_hunk_patch(hunk, change.path)
    if hunk.section == "staged":
        rc, _, err = await _run_git_stdin(
            root, patch, "apply", "--cached", "--reverse", "--recount", "-"
        )
        if rc != 0:
            return False, err.strip() or f"Failed to revert staged hunk in {change.path}"
        wt_rc, _, _ = await _run_git_stdin(root, patch, "apply", "--reverse", "--recount", "-")
        if wt_rc == 0:
            return True, f"Reverted staged hunk in {change.path}"
        return True, f"Unstaged hunk in {change.path} (worktree has overlapping local edits)"
    rc, _, err = await _run_git_stdin(root, patch, "apply", "--reverse", "--recount", "-")
    if rc == 0:
        return True, f"Reverted hunk in {change.path}"
    return False, err.strip() or f"Failed to revert hunk in {change.path}"


def _worktrees_base_dir() -> Path:
    override = os.environ.get("AGWRAP_CONFIG_DIR")
    if override:
        return Path(override).expanduser() / "worktrees"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "agwrap" / "worktrees"


async def create_session_worktree(
    cwd: Path, name_hint: str
) -> tuple[bool, Path | None, str | None, str]:
    """Create an isolated Git worktree and agwrap/<slug> branch outside the repo tree."""
    root = await _resolve_root(cwd)
    rc, top_out, _ = await _run_git(cwd, "rev-parse", "--show-toplevel")
    if rc != 0 or not top_out.strip():
        return False, None, None, "Not in a Git repository: cannot create a worktree."
    if not await _has_head(root):
        return False, None, None, "No HEAD commit yet: make an initial commit before using a worktree."

    raw_slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", (name_hint or "").strip()).strip("-.").lower()
    base_slug = (raw_slug or "session")[:32]
    repo_hash = hashlib.sha1(str(root).encode("utf-8")).hexdigest()[:8]
    repo_wt_dir = _worktrees_base_dir() / f"{root.name}-{repo_hash}"
    repo_wt_dir.mkdir(parents=True, exist_ok=True)

    slug = base_slug
    idx = 1
    while True:
        branch = f"agwrap/{slug}"
        wt_path = repo_wt_dir / slug
        b_rc, _, _ = await _run_git(root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
        if b_rc != 0 and not wt_path.exists():
            break
        idx += 1
        slug = f"{base_slug}-{idx}"

    w_rc, _, err = await _run_git(root, "worktree", "add", "-b", branch, str(wt_path), "HEAD")
    if w_rc != 0:
        return False, None, None, err.strip() or f"Failed to create worktree {branch}"
    return True, wt_path.resolve(), branch, f"Worktree created: {branch} ({wt_path})"


async def list_repo_worktrees(cwd: Path) -> list[dict[str, str]]:
    """List Git worktrees attached to this repository."""
    root = await _resolve_root(cwd)
    rc, out, _ = await _run_git(root, "worktree", "list", "--porcelain")
    if rc != 0 or not out.strip():
        return []
    entries: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for line in out.splitlines():
        stripped = line.strip()
        if not stripped:
            if cur:
                entries.append(cur)
                cur = {}
            continue
        if stripped.startswith("worktree "):
            cur["path"] = stripped[len("worktree ") :].strip()
        elif stripped.startswith("HEAD "):
            cur["head"] = stripped[len("HEAD ") :].strip()
        elif stripped.startswith("branch "):
            ref = stripped[len("branch ") :].strip()
            cur["branch"] = ref.removeprefix("refs/heads/")
        elif stripped == "detached":
            cur["branch"] = "HEAD (detached)"
    if cur:
        entries.append(cur)
    return entries


async def remove_session_worktree(
    repo_root: Path,
    wt_path: Path,
    branch: str | None = None,
    *,
    force: bool = False,
) -> tuple[bool, str]:
    """Remove an isolated worktree checkout and clean up its agwrap/<slug> branch."""
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(wt_path))
    rc, _, err = await _run_git(repo_root, *args)
    if rc != 0:
        return False, err.strip() or f"Failed to remove worktree {wt_path}"
    await _run_git(repo_root, "worktree", "prune")
    if branch and branch.startswith("agwrap/"):
        del_flag = "-D" if force else "-d"
        await _run_git(repo_root, "branch", del_flag, branch)
    return True, f"Worktree removed ({branch or wt_path.name})"


async def merge_worktree_branch(repo_root: Path, branch: str) -> tuple[bool, str]:
    """Merge a worktree branch into the main repository checkout cleanly."""
    clean_branch = (branch or "").strip()
    if not clean_branch:
        return False, "No worktree branch associated with this session."
    state = await get_repo_state(repo_root)
    if any(not f.untracked for f in state.files):
        return (
            False,
            "Main repository has uncommitted changes: commit or stash before merging.",
        )
    rc, out, err = await _run_git(repo_root, "merge", "--no-edit", clean_branch)
    if rc == 0:
        msg = out.strip().splitlines()[-1] if out.strip() else f"Merged {clean_branch}"
        return True, f"Merge OK · {msg}"
    return False, err.strip() or out.strip() or f"Merge conflict while merging {clean_branch}"


async def get_publish_info(cwd: Path) -> GitPublishInfo:
    """Inspect current Git branch, remote/upstream, and ahead/behind commit counts."""
    rc, top_out, _ = await _run_git(cwd, "rev-parse", "--show-toplevel")
    if rc != 0 or not top_out.strip():
        return GitPublishInfo(
            is_git_repo=False,
            root=None,
            branch="no-git",
            detached=False,
            unborn=True,
            remote=None,
            upstream=None,
            ahead=0,
            behind=0,
        )

    root = Path(top_out.strip()).resolve()
    has_head = await _has_head(root)
    unborn = not has_head

    b_rc, b_out, _ = await _run_git(root, "branch", "--show-current")
    cur_branch = b_out.strip() if b_rc == 0 else ""
    if not cur_branch and unborn:
        s_rc, s_out, _ = await _run_git(root, "symbolic-ref", "--short", "HEAD")
        if s_rc == 0:
            cur_branch = s_out.strip()
    detached = bool(has_head and not cur_branch)
    branch = cur_branch or ("HEAD (detached)" if has_head else "main")

    upstream: str | None = None
    remote: str | None = None
    ahead = 0
    behind = 0

    up_rc, up_out, _ = await _run_git(
        root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"
    )
    if up_rc == 0 and up_out.strip():
        upstream = up_out.strip()
        remote = upstream.split("/", 1)[0]
        ab_rc, ab_out, _ = await _run_git(
            root, "rev-list", "--left-right", "--count", "@{u}...HEAD"
        )
        if ab_rc == 0 and ab_out.strip():
            parts = ab_out.strip().split()
            if len(parts) == 2:
                if parts[0].isdigit():
                    behind = int(parts[0])
                if parts[1].isdigit():
                    ahead = int(parts[1])
    else:
        r_rc, r_out, _ = await _run_git(root, "remote")
        if r_rc == 0 and r_out.strip():
            remotes = [ln.strip() for ln in r_out.splitlines() if ln.strip()]
            remote = "origin" if "origin" in remotes else (remotes[0] if remotes else None)
        if has_head:
            c_rc, c_out, _ = await _run_git(
                root, "rev-list", "--count", "HEAD", "--not", "--remotes"
            )
            if c_rc == 0 and c_out.strip().isdigit():
                ahead = int(c_out.strip())

    return GitPublishInfo(
        is_git_repo=True,
        root=root,
        branch=branch,
        detached=detached,
        unborn=unborn,
        remote=remote,
        upstream=upstream,
        ahead=ahead,
        behind=behind,
    )


async def stage_all_changes(cwd: Path) -> tuple[bool, str]:
    """Stage all modified, deleted, and untracked files in the repository."""
    root = await _resolve_root(cwd)
    rc, _, err = await _run_git(root, "add", "-A")
    if rc == 0:
        return True, "All changes staged"
    return False, err.strip() or "git add -A failed"


async def commit_changes(
    cwd: Path,
    message: str,
    *,
    stage_all: bool = False,
) -> tuple[bool, str, str | None]:
    """Commit staged (or all) changes in the Git repository."""
    clean_msg = message.strip()
    if not clean_msg:
        return False, "Empty commit message.", None
    root = await _resolve_root(cwd)
    if stage_all:
        ok_stage, stage_msg = await stage_all_changes(root)
        if not ok_stage:
            return False, stage_msg, None

    if await _has_head(root):
        rc_q, _, _ = await _run_git(root, "diff", "--cached", "--quiet")
        if rc_q == 0:
            return False, "No staged changes to commit.", None
    else:
        _, st_out, _ = await _run_git(root, "status", "--porcelain=v1")
        has_staged = any(
            len(line) >= 2 and line[0] not in (" ", "?") for line in st_out.splitlines()
        )
        if not has_staged:
            return False, "No staged changes to commit.", None

    rc, out, err = await _run_git(root, "commit", "-m", clean_msg)
    if rc != 0:
        return False, err.strip() or out.strip() or "Git commit failed.", None

    s_rc, sha_out, _ = await _run_git(root, "rev-parse", "--short", "HEAD")
    sha = sha_out.strip() if s_rc == 0 and sha_out.strip() else None
    first_line = clean_msg.splitlines()[0]
    prefix = f"Commit {sha} created" if sha else "Commit created"
    return True, f"{prefix}: {first_line}", sha


async def push_branch(
    cwd: Path,
    *,
    set_upstream_if_missing: bool = True,
) -> tuple[bool, str]:
    """Push current branch non-interactively to its upstream or primary remote."""
    info = await get_publish_info(cwd)
    if not info.is_git_repo or info.root is None:
        return False, "Not in a Git repository."
    if info.detached:
        return False, "Detached HEAD: switch to a branch before pushing."
    if info.unborn:
        return False, "No commits to push."
    if info.upstream is None and not info.remote:
        return False, "No Git remote configured (git remote add origin <url>)."

    if info.upstream:
        args = ["push"]
    elif set_upstream_if_missing and info.remote and info.branch:
        args = ["push", "-u", info.remote, info.branch]
    else:
        args = ["push"]

    push_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    rc, out, err = await _run_git(info.root, *args, env=push_env, stdin_devnull=True)
    target = info.upstream or f"{info.remote}/{info.branch}"
    if rc == 0:
        combined = out + "\n" + err
        if "Everything up-to-date" in combined:
            return True, f"Already up-to-date on {target}"
        return True, f"Pushed → {target}"
    return False, err.strip() or out.strip() or f"Push failed to {target}"


async def commit_and_push(
    cwd: Path,
    message: str,
    *,
    stage_all: bool = False,
    push: bool = True,
) -> tuple[bool, str]:
    """Optionally stage and commit changes, then push to the remote branch."""
    if message.strip():
        ok_c, c_msg, _ = await commit_changes(cwd, message, stage_all=stage_all)
        if not ok_c:
            return False, c_msg
        if not push:
            return True, c_msg
        ok_p, p_msg = await push_branch(cwd)
        if not ok_p:
            return False, f"{c_msg} · ⚠ Push failed: {p_msg}"
        return True, f"{c_msg} · {p_msg}"
    if push:
        return await push_branch(cwd)
    return False, "Commit message required."


_DIFF_SYNTAX_STYLE = get_style_by_name("monokai")
_DIFF_ADDED_BG = "#0c1f14"
_DIFF_ADDED_EMPH_BG = "#173c26"
_DIFF_REMOVED_BG = "#261113"
_DIFF_REMOVED_EMPH_BG = "#471c20"
_MAX_HIGHLIGHT_CHARS = 200_000
_MAX_HIGHLIGHT_LINE_LEN = 4_000

_EXTRA_BASENAME_ALIASES: dict[str, str] = {
    "cargo.lock": "toml",
    "uv.lock": "toml",
    "poetry.lock": "toml",
    "pnpm-lock.yaml": "yaml",
    ".env": "bash",
}

_EXTRA_EXT_ALIASES: dict[str, str] = {
    ".tcss": "css",
    ".svelte": "html",
    ".mdx": "markdown",
    ".jsonl": "json",
    ".ndjson": "json",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".sql": "sql",
}


@lru_cache(maxsize=256)
def _resolve_lexer_for_name(basename: str) -> Lexer | None:
    low = basename.lower()
    alias = _EXTRA_BASENAME_ALIASES.get(low)
    if alias is None and low.startswith(".env."):
        alias = "bash"
    if alias is None:
        alias = _EXTRA_EXT_ALIASES.get(Path(low).suffix)
    try:
        if alias is not None:
            lexer = get_lexer_by_name(alias, stripnl=False, ensurenl=False)
        else:
            lexer = get_lexer_for_filename(basename, stripnl=False, ensurenl=False)
    except ClassNotFound:
        return None
    if isinstance(lexer, TextLexer):
        return None
    return lexer


def _resolve_lexer_for_path(file_path: str | None) -> Lexer | None:
    if not file_path:
        return None
    basename = Path(file_path).name
    if not basename:
        return None
    return _resolve_lexer_for_name(basename)


def detect_diff_language(file_path: str | None) -> str | None:
    """Return a concise language display name for a diff path, or None for plain text."""
    lexer = _resolve_lexer_for_path(file_path)
    return lexer.name if lexer is not None else None


@lru_cache(maxsize=512)
def _token_to_rich_style(
    token_type: _TokenType,
    bgcolor: str | None,
    fallback_fg: str,
) -> Style:
    try:
        spec = _DIFF_SYNTAX_STYLE.style_for_token(token_type)
    except KeyError:
        spec = {}
    raw_fg = spec.get("color")
    fg = f"#{raw_fg}" if raw_fg else fallback_fg
    return Style(
        color=fg,
        bgcolor=bgcolor,
        bold=bool(spec.get("bold")),
        italic=bool(spec.get("italic")),
        underline=bool(spec.get("underline")),
    )


def _extract_diff_header_path(line: str) -> str | None:
    if line.startswith(("+++ ", "--- ")):
        raw = line[4:].split("\t", 1)[0].strip()
        if not raw or raw == "/dev/null":
            return None
        raw = _unquote_git_path(raw)
        if raw.startswith(("a/", "b/")):
            raw = raw[2:]
        return raw or None
    if line.startswith("diff --git "):
        rest = line[len("diff --git ") :].strip()
        match = re.search(r'\s(?:"?b/(.+?)"?)$', rest)
        if match:
            raw = match.group(1)
            if rest.endswith('"') and not raw.startswith('"'):
                raw = f'"{raw}"'
            return _unquote_git_path(raw) or None
    return None


def _tokenize_code_lines(
    code_lines: list[str],
    lexer: Lexer,
) -> list[list[tuple[str, _TokenType]]] | None:
    if not code_lines:
        return []
    total_chars = sum(len(s) for s in code_lines)
    if total_chars > _MAX_HIGHLIGHT_CHARS or any(len(s) > _MAX_HIGHLIGHT_LINE_LEN for s in code_lines):
        return None
    clean_lines = [s.replace("\r", "") if "\r" in s else s for s in code_lines]
    joined = "\n".join(clean_lines)
    per_line: list[list[tuple[str, _TokenType]]] = [[]]
    for tok, val in lexer.get_tokens(joined):
        if "\n" not in val:
            if val:
                per_line[-1].append((val, tok))
            continue
        parts = val.split("\n")
        for p_idx, part in enumerate(parts):
            if part:
                per_line[-1].append((part, tok))
            if p_idx < len(parts) - 1:
                per_line.append([])
    if len(per_line) != len(code_lines):
        return None
    return per_line


def _compute_intraline_highlights(body_lines: list[str]) -> dict[int, list[tuple[int, int]]]:
    ranges: dict[int, list[tuple[int, int]]] = {}
    i = 0
    total = len(body_lines)
    while i < total:
        if not body_lines[i].startswith("-"):
            i += 1
            continue
        del_start = i
        while i < total and body_lines[i].startswith("-"):
            i += 1
        del_end = i
        add_start = i
        while i < total and body_lines[i].startswith("+"):
            i += 1
        add_end = i
        n = del_end - del_start
        if n == (add_end - add_start) and 1 <= n <= 8:
            for offset in range(n):
                old_idx = del_start + offset
                new_idx = add_start + offset
                old_code = body_lines[old_idx][1:]
                new_code = body_lines[new_idx][1:]
                if not old_code or not new_code or len(old_code) > 300 or len(new_code) > 300:
                    continue
                matcher = difflib.SequenceMatcher(None, old_code, new_code, autojunk=False)
                if matcher.ratio() < 0.4:
                    continue
                old_spans = [
                    (i1, i2)
                    for tag, i1, i2, _j1, _j2 in matcher.get_opcodes()
                    if tag in ("replace", "delete") and i2 > i1
                ]
                new_spans = [
                    (j1, j2)
                    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes()
                    if tag in ("replace", "insert") and j2 > j1
                ]
                if old_spans:
                    ranges[old_idx] = old_spans
                if new_spans:
                    ranges[new_idx] = new_spans
    return ranges


def _build_highlighted_code_text(
    code: str,
    tokens: list[tuple[str, _TokenType]] | None,
    *,
    bgcolor: str | None,
    fallback_fg: str,
    emph_ranges: list[tuple[int, int]] | None = None,
    emph_bg: str | None = None,
) -> Text:
    segment = Text()
    if tokens is not None:
        for val, tok in tokens:
            segment.append(val, style=_token_to_rich_style(tok, bgcolor, fallback_fg))
    elif code:
        segment.append(code, style=Style(color=fallback_fg, bgcolor=bgcolor))
    if emph_ranges and emph_bg and segment.plain:
        emph_style = Style(bgcolor=emph_bg)
        max_len = len(segment.plain)
        for start, end in emph_ranges:
            clamped_start = max(0, min(start, max_len))
            clamped_end = max(clamped_start, min(end, max_len))
            if clamped_end > clamped_start:
                segment.stylize(emph_style, clamped_start, clamped_end)
    return segment


def render_diff_with_hunks(
    diff_text: str,
    *,
    active_hunk_idx: int = -1,
    commented_hunks: set[int] | None = None,
    file_path: str | None = None,
) -> tuple[Text, list[int]]:
    """Render unified diff with syntax highlighting, intraline emphasis, and dual line numbers."""
    rendered = Text(no_wrap=False)
    hunk_lines: list[int] = []
    lines = diff_text.splitlines()
    old_ln = 0
    new_ln = 0
    current_path: str | None = file_path
    pending_old_path: str | None = None

    idx = 0
    total_lines = len(lines)
    while idx < total_lines:
        line = lines[idx]
        suffix = "\n" if idx < total_lines - 1 else ""
        if line == "":
            if suffix:
                rendered.append(suffix)
            idx += 1
            continue

        if line.startswith("=== ["):
            rendered.append(line + suffix, style="bold #e4e4e7")
            idx += 1
            continue

        if line.startswith(("diff --git ", "index ", "new file", "deleted file", "--- ", "+++ ")):
            if line.startswith("diff --git "):
                pending_old_path = None
                parsed_path = _extract_diff_header_path(line)
                current_path = parsed_path or file_path
            elif line.startswith("--- "):
                pending_old_path = _extract_diff_header_path(line)
            elif line.startswith("+++ "):
                parsed_path = _extract_diff_header_path(line)
                if parsed_path:
                    current_path = parsed_path
                elif pending_old_path:
                    current_path = pending_old_path
            rendered.append(line + suffix, style="#52525b")
            idx += 1
            continue

        match = _HUNK_HEADER_RE.match(line)
        if match:
            old_ln = int(match.group(1))
            new_ln = int(match.group(3))
            hunk_ord = len(hunk_lines)
            hunk_lines.append(idx)
            if hunk_ord == active_hunk_idx:
                rendered.append("▸ " + line, style="bold #c4b5fd")
            else:
                rendered.append(line, style="bold #d4d4d8")
            if commented_hunks and hunk_ord in commented_hunks:
                rendered.append("  ◈ review", style="bold #a78bfa")
            if suffix:
                rendered.append(suffix)

            body_start = idx + 1
            body_end = body_start
            while body_end < total_lines:
                nxt = lines[body_end]
                if nxt == "" or nxt.startswith(
                    ("=== [", "diff --git ", "index ", "new file", "deleted file", "--- ", "+++ ")
                ):
                    break
                if _HUNK_HEADER_RE.match(nxt):
                    break
                body_end += 1

            body_lines = lines[body_start:body_end]
            lexer = _resolve_lexer_for_path(current_path)
            tok_by_k: dict[int, list[tuple[str, _TokenType]]] = {}
            if lexer is not None and body_lines:
                old_map: list[int] = []
                old_code: list[str] = []
                new_map: list[int] = []
                new_code: list[str] = []
                has_old_edit = False
                has_new_edit = False
                for k, b_line in enumerate(body_lines):
                    if b_line.startswith("-"):
                        old_map.append(k)
                        old_code.append(b_line[1:])
                        has_old_edit = True
                    elif b_line.startswith("+"):
                        new_map.append(k)
                        new_code.append(b_line[1:])
                        has_new_edit = True
                    elif b_line.startswith("\\") or (
                        b_line.startswith("... (") and b_line.endswith("truncated)")
                    ):
                        continue
                    else:
                        code_part = b_line[1:] if b_line.startswith(" ") else b_line
                        old_map.append(k)
                        old_code.append(code_part)
                        new_map.append(k)
                        new_code.append(code_part)

                if has_old_edit:
                    old_tokens = _tokenize_code_lines(old_code, lexer)
                    if old_tokens is not None:
                        for k_pos, tks in zip(old_map, old_tokens):
                            if body_lines[k_pos].startswith("-"):
                                tok_by_k[k_pos] = tks

                if has_new_edit or new_code:
                    new_tokens = _tokenize_code_lines(new_code, lexer)
                    if new_tokens is not None:
                        for k_pos, tks in zip(new_map, new_tokens):
                            if not body_lines[k_pos].startswith("-"):
                                tok_by_k[k_pos] = tks

            intraline = _compute_intraline_highlights(body_lines)
            for k, b_line in enumerate(body_lines):
                g_idx = body_start + k
                b_suffix = "\n" if g_idx < total_lines - 1 else ""
                if b_line.startswith("+"):
                    gutter = f"     {new_ln:>4} │ "
                    new_ln += 1
                    rendered.append(gutter, style=f"#52525b on {_DIFF_ADDED_BG}")
                    rendered.append("+", style=f"bold #4ade80 on {_DIFF_ADDED_BG}")
                    rendered.append_text(
                        _build_highlighted_code_text(
                            b_line[1:],
                            tok_by_k.get(k),
                            bgcolor=_DIFF_ADDED_BG,
                            fallback_fg="#86efac",
                            emph_ranges=intraline.get(k),
                            emph_bg=_DIFF_ADDED_EMPH_BG,
                        )
                    )
                    if b_suffix:
                        rendered.append(b_suffix)
                elif b_line.startswith("-"):
                    gutter = f"{old_ln:>4}      │ "
                    old_ln += 1
                    rendered.append(gutter, style=f"#52525b on {_DIFF_REMOVED_BG}")
                    rendered.append("-", style=f"bold #f87171 on {_DIFF_REMOVED_BG}")
                    rendered.append_text(
                        _build_highlighted_code_text(
                            b_line[1:],
                            tok_by_k.get(k),
                            bgcolor=_DIFF_REMOVED_BG,
                            fallback_fg="#fca5a5",
                            emph_ranges=intraline.get(k),
                            emph_bg=_DIFF_REMOVED_EMPH_BG,
                        )
                    )
                    if b_suffix:
                        rendered.append(b_suffix)
                elif b_line.startswith("\\"):
                    rendered.append("          │ ", style="#52525b")
                    rendered.append(b_line + b_suffix, style="#52525b")
                elif b_line.startswith("... (") and b_line.endswith("truncated)"):
                    rendered.append("          │ ", style="#52525b")
                    rendered.append(b_line + b_suffix, style="italic #71717a")
                else:
                    gutter = f"{old_ln:>4} {new_ln:>4} │ "
                    old_ln += 1
                    new_ln += 1
                    rendered.append(gutter, style="#52525b")
                    if b_line.startswith(" "):
                        rendered.append(" ", style="#52525b")
                        ctx_code = b_line[1:]
                    else:
                        ctx_code = b_line
                    rendered.append_text(
                        _build_highlighted_code_text(
                            ctx_code,
                            tok_by_k.get(k),
                            bgcolor=None,
                            fallback_fg="#d4d4d8",
                        )
                    )
                    if b_suffix:
                        rendered.append(b_suffix)

            idx = body_end
            continue

        rendered.append(line + suffix, style="#a1a1aa")
        idx += 1

    return rendered, hunk_lines


def render_diff_rich(diff_text: str, *, file_path: str | None = None) -> Text:
    """Render unified diff text into a styled Rich Text object."""
    text, _ = render_diff_with_hunks(diff_text, file_path=file_path)
    return text
