"""Async Git workspace inspector, diff parser, and Rich renderer."""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

from rich.text import Text

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")


@dataclass(frozen=True)
class DiffHunk:
    """Represents a parsed unified diff hunk (structured for future hunk-by-hunk actions)."""

    header: str
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: list[str] = field(default_factory=list)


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


def parse_hunks(diff_text: str) -> list[DiffHunk]:
    """Parse unified diff hunks from diff text."""
    hunks: list[DiffHunk] = []
    current_header: str | None = None
    old_start = old_count = new_start = new_count = 0
    current_lines: list[str] = []

    for line in diff_text.splitlines():
        match = _HUNK_HEADER_RE.match(line)
        if match:
            if current_header is not None:
                hunks.append(
                    DiffHunk(
                        header=current_header,
                        old_start=old_start,
                        old_count=old_count,
                        new_start=new_start,
                        new_count=new_count,
                        lines=current_lines,
                    )
                )
            current_header = line
            old_start = int(match.group(1))
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_start = int(match.group(3))
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            current_lines = []
        elif current_header is not None:
            if line.startswith(("diff --git ", "--- ", "+++ ", "=== ")):
                hunks.append(
                    DiffHunk(
                        header=current_header,
                        old_start=old_start,
                        old_count=old_count,
                        new_start=new_start,
                        new_count=new_count,
                        lines=current_lines,
                    )
                )
                current_header = None
                current_lines = []
            else:
                current_lines.append(line)

    if current_header is not None:
        hunks.append(
            DiffHunk(
                header=current_header,
                old_start=old_start,
                old_count=old_count,
                new_start=new_start,
                new_count=new_count,
                lines=current_lines,
            )
        )

    return hunks


async def _run_git(cwd: Path, *args: str) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await proc.communicate()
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
        raw = file_path.read_bytes()
    except OSError:
        return 0
    if b"\x00" in raw[:4096]:
        return 0
    text = raw.decode("utf-8", errors="replace")
    count = len(text.splitlines())
    return min(count, max_lines)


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
    unstaged_stats = _parse_numstat(unstaged_ns)
    staged_stats = _parse_numstat(staged_ns)

    files: list[FileChange] = []
    fp_hasher = hashlib.sha1()
    fp_hasher.update(branch.encode("utf-8"))
    fp_hasher.update(status_out.encode("utf-8"))
    fp_hasher.update(unstaged_ns.encode("utf-8"))
    fp_hasher.update(staged_ns.encode("utf-8"))

    for line in status_out.splitlines():
        if len(line) < 4:
            continue
        x, y = line[0], line[1]
        raw_path = line[3:]
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1]
        rel_path = _unquote_git_path(raw_path)

        untracked = x == "?" and y == "?"
        staged = not untracked and x not in (" ", "?")
        unstaged = not untracked and y not in (" ", "?")

        if untracked:
            status_code = "?"
            adds = _count_untracked_lines(root / rel_path)
            dels = 0
        else:
            status_code = y if y != " " else x
            u_add, u_del = unstaged_stats.get(rel_path, (0, 0))
            s_add, s_del = staged_stats.get(rel_path, (0, 0))
            adds = u_add + s_add
            dels = u_del + s_del

        full = root / rel_path
        try:
            st = full.stat()
            fp_hasher.update(f"{rel_path}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8"))
        except OSError:
            fp_hasher.update(f"{rel_path}:missing".encode("utf-8"))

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


async def get_file_diff(cwd: Path, change: FileChange) -> tuple[str, list[DiffHunk]]:
    """Build unified diff text and parsed hunks for a changed file."""
    rc, top_out, _ = await _run_git(cwd, "rev-parse", "--show-toplevel")
    root = Path(top_out.strip()) if rc == 0 and top_out.strip() else cwd

    if change.untracked:
        target = root / change.path
        try:
            raw = target.read_bytes()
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
    if change.unstaged:
        _, out, _ = await _run_git(root, "diff", "--no-color", "--", change.path)
        if out.strip():
            if change.staged:
                sections.append("=== [UNSTAGED WORKTREE] ===\n" + out.rstrip())
            else:
                sections.append(out.rstrip())

    if change.staged:
        _, out, _ = await _run_git(root, "diff", "--cached", "--no-color", "--", change.path)
        if out.strip():
            if change.unstaged:
                sections.append("=== [STAGED INDEX] ===\n" + out.rstrip())
            else:
                sections.append(out.rstrip())

    if not sections:
        return f"No textual diff available for {change.path}.", []

    combined = "\n\n".join(sections)
    return combined, parse_hunks(combined)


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


def render_diff_with_hunks(diff_text: str) -> tuple[Text, list[int]]:
    """Render unified diff with dual old/new line numbers and return hunk line indices."""
    rendered = Text(no_wrap=False)
    hunk_lines: list[int] = []
    lines = diff_text.splitlines()
    in_hunk = False
    old_ln = 0
    new_ln = 0

    for idx, line in enumerate(lines):
        suffix = "\n" if idx < len(lines) - 1 else ""
        if line.startswith("=== ["):
            in_hunk = False
            rendered.append(line + suffix, style="bold #c4b5fd on #2b2942")
            continue

        if line.startswith(("diff --git ", "index ", "new file", "deleted file", "--- ", "+++ ")):
            in_hunk = False
            rendered.append(line + suffix, style="#6c7a96")
            continue

        match = _HUNK_HEADER_RE.match(line)
        if match:
            in_hunk = True
            old_ln = int(match.group(1))
            new_ln = int(match.group(3))
            hunk_lines.append(idx)
            rendered.append(line + suffix, style="bold #5eead4 on #253342")
            continue

        if not in_hunk:
            rendered.append(line + suffix, style="#94a3b8")
            continue

        if line.startswith("+"):
            gutter = f"     {new_ln:>4} │ "
            new_ln += 1
            rendered.append(gutter, style="#6c7a96 on #1c352d")
            rendered.append(line + suffix, style="#6ee7b7 on #1c352d")
        elif line.startswith("-"):
            gutter = f"{old_ln:>4}      │ "
            old_ln += 1
            rendered.append(gutter, style="#6c7a96 on #3a222b")
            rendered.append(line + suffix, style="#fda4af on #3a222b")
        elif line.startswith("\\"):
            rendered.append("          │ ", style="#6c7a96")
            rendered.append(line + suffix, style="#6c7a96")
        else:
            gutter = f"{old_ln:>4} {new_ln:>4} │ "
            old_ln += 1
            new_ln += 1
            rendered.append(gutter, style="#6c7a96")
            rendered.append(line + suffix, style="#d8e1ee")

    return rendered, hunk_lines


def render_diff_rich(diff_text: str) -> Text:
    """Render unified diff text into a styled Rich Text object."""
    text, _ = render_diff_with_hunks(diff_text)
    return text
