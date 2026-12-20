"""Worktree lifecycle operations for grind's parallel/sequential fan-out.

All functions use subprocess git commands against the actual filesystem.
This is intentional: git state is the unfakeable verification surface.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import NamedTuple


class WorktreeInfo(NamedTuple):
    path: Path
    branch: str
    head: str


class WorktreeMergeConflictError(RuntimeError):
    """Raised when a git merge produces conflicts that require operator resolution."""

    def __init__(self, branch: str, *, conflicts: list[str]):
        super().__init__(
            f"merge conflict merging branch {branch!r}; "
            f"conflicting files: {', '.join(conflicts[:5])}"
            + (" (and more)" if len(conflicts) > 5 else "")
        )
        self.branch = branch
        self.conflicts = conflicts


def worktrees_root(cwd: Path) -> Path:
    """Directory under which all grind worktrees are placed."""
    return cwd / ".grind" / "worktrees"


def worktree_path(cwd: Path, run_id: str, task_id: str) -> Path:
    return worktrees_root(cwd) / run_id / task_id


def worktree_branch(run_id: str, task_id: str) -> str:
    return f"grind/{run_id}/{task_id}"


def create_worktree(
    *, cwd: Path, run_id: str, task_id: str, start_point: str | None = None
) -> tuple[Path, str]:
    """Create a git worktree for a task and return (path, branch_name).

    The worktree is created at .grind/worktrees/<run_id>/<task_id>/ on a new
    branch grind/<run_id>/<task_id>.  When start_point is provided, the new
    branch is created from that commit/branch rather than from HEAD.

    Raises subprocess.CalledProcessError if git worktree add fails.
    """
    path = worktree_path(cwd, run_id, task_id)
    branch = worktree_branch(run_id, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)

    cmd = ["git", "worktree", "add", str(path), "-b", branch]
    if start_point is not None:
        cmd.append(start_point)
    subprocess.run(
        cmd,
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return path, branch


def get_head_sha(*, cwd: Path) -> str:
    """Return the current HEAD commit SHA for the given working directory."""
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def commit_worktree(*, worktree_path: Path, message: str) -> str | None:
    """Stage all changes in the worktree and commit them.

    Returns the commit SHA, or None if there was nothing to commit.
    """
    # Stage all changes.
    subprocess.run(
        ["git", "add", "-A"],
        cwd=str(worktree_path),
        check=True,
        capture_output=True,
        text=True,
    )
    # Check if there is anything to commit.
    status = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        cwd=str(worktree_path),
        capture_output=True,
    )
    if status.returncode == 0:
        # Nothing staged — nothing to commit.
        return None

    result = subprocess.run(
        ["git", "commit", "-m", message],
        cwd=str(worktree_path),
        check=True,
        capture_output=True,
        text=True,
    )
    # Extract SHA from "master 1234abc] message" line.
    for line in result.stdout.splitlines():
        parts = line.split()
        if parts and len(parts) >= 2:
            # Last word on the branch line before "]" is the short SHA.
            candidate = parts[-1].rstrip("]")
            if len(candidate) >= 6 and all(c in "0123456789abcdef" for c in candidate.lower()):
                return candidate
    return None


def merge_worktree_branch(*, cwd: Path, branch: str) -> None:
    """Merge a worktree branch into HEAD with a no-ff merge for auditability.

    Raises WorktreeMergeConflictError when the merge produces conflicts.
    """
    result = subprocess.run(
        ["git", "merge", "--no-ff", branch, "-m", f"grind: merge {branch}"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return

    # Collect conflicting files.
    conflict_result = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=U"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )
    conflicts = [line.strip() for line in conflict_result.stdout.splitlines() if line.strip()]
    if not conflicts:
        # Not a conflict — an actual git error.
        raise subprocess.CalledProcessError(
            result.returncode, ["git", "merge"], result.stdout, result.stderr
        )
    # Abort the failed merge so the repo is left clean for operator resolution.
    subprocess.run(["git", "merge", "--abort"], cwd=str(cwd), capture_output=True)
    raise WorktreeMergeConflictError(branch, conflicts=conflicts)


def abort_merge(*, cwd: Path) -> None:
    """Abort an in-progress merge.  No-op if no merge is in progress."""
    subprocess.run(
        ["git", "merge", "--abort"],
        cwd=str(cwd),
        capture_output=True,
    )


def remove_worktree(*, cwd: Path, worktree_path: Path, delete_branch: bool = True) -> None:
    """Remove a git worktree directory and optionally delete its branch.

    Silently ignores errors so cleanup never blocks run completion.
    """
    subprocess.run(
        ["git", "worktree", "remove", str(worktree_path), "--force"],
        cwd=str(cwd),
        capture_output=True,
    )
    if delete_branch:
        branch_dir = worktree_path.relative_to(cwd / ".grind" / "worktrees")
        run_id_part = branch_dir.parts[0] if branch_dir.parts else ""
        task_id_part = branch_dir.parts[1] if len(branch_dir.parts) > 1 else ""
        if run_id_part and task_id_part:
            branch = worktree_branch(run_id_part, task_id_part)
            subprocess.run(
                ["git", "branch", "-D", branch],
                cwd=str(cwd),
                capture_output=True,
            )


def cleanup_run_worktrees(*, cwd: Path, run_id: str) -> int:
    """Remove all worktrees for a run.  Returns count removed."""
    root = worktrees_root(cwd) / run_id
    if not root.exists():
        return 0
    removed = 0
    for task_dir in root.iterdir():
        if task_dir.is_dir():
            remove_worktree(cwd=cwd, worktree_path=task_dir, delete_branch=True)
            removed += 1
    # Prune stale worktree records from git's internal list.
    subprocess.run(["git", "worktree", "prune"], cwd=str(cwd), capture_output=True)
    return removed


def list_worktrees(*, cwd: Path) -> list[WorktreeInfo]:
    """Return git worktree list for the repo (excludes the main worktree)."""
    result = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return []

    worktrees: list[WorktreeInfo] = []
    current: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if not line.strip():
            if "worktree" in current and "HEAD" in current and "branch" in current:
                path = Path(current["worktree"])
                branch = current["branch"].removeprefix("refs/heads/")
                head = current["HEAD"]
                worktrees.append(WorktreeInfo(path=path, branch=branch, head=head))
            current = {}
        else:
            key, _, value = line.partition(" ")
            current[key] = value

    if "worktree" in current and "HEAD" in current and "branch" in current:
        path = Path(current["worktree"])
        branch = current["branch"].removeprefix("refs/heads/")
        head = current["HEAD"]
        worktrees.append(WorktreeInfo(path=path, branch=branch, head=head))

    # Return only non-main worktrees (grind/* branches).
    return [wt for wt in worktrees if wt.branch.startswith("grind/")]
