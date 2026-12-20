"""Land or return a reviewed task.

Accepting a task is the one place where the board changes the user's Git
history: the task branch is merged into the branch checked out in the project
folder. A merge that cannot complete is aborted, so a failed accept leaves the
project exactly as it was.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


class TaskMergeError(RuntimeError):
    """The task branch could not be landed; the project was left unchanged."""


def _git(path: str | Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _is_repo(path: Path) -> bool:
    return path.is_dir() and _git(path, "rev-parse", "--git-dir").returncode == 0


def _runtime_files(worktree: Path) -> list[str]:
    """Files the runtime writes into a worktree; never part of the work product."""
    names = ["STATUS.md"]
    for alias in ("CLAUDE.md", "CODEX.md"):
        link = worktree / alias
        if link.is_symlink() and link.resolve() == (worktree / "AGENTS.md").resolve():
            names.append(alias)
    return names


def _commit_pending_work(worktree: Path, message: str) -> bool:
    """Commit what the agent left uncommitted. Returns True if a commit was made."""
    excludes = [f":(exclude){name}" for name in _runtime_files(worktree)]
    added = _git(worktree, "add", "-A", "--", ".", *excludes)
    if added.returncode != 0:
        raise TaskMergeError(f"Could not stage the task's changes: {added.stderr.strip()}")
    if _git(worktree, "diff", "--cached", "--quiet").returncode == 0:
        return False
    committed = _git(worktree, "commit", "-m", message)
    if committed.returncode != 0:
        _git(worktree, "reset", "-q")
        raise TaskMergeError(
            "Could not commit the task's uncommitted changes: " + (committed.stderr.strip() or committed.stdout.strip())
        )
    return True


def land_task_branch(
    project_path: str,
    workspace_path: str | None,
    branch: str,
    *,
    task_id: int,
    title: str,
) -> dict:
    """Merge a task branch into the project's checked-out branch and clean up.

    Returns a dict describing what happened. Raises TaskMergeError when the
    work cannot be landed; in that case the project checkout is unchanged.
    """
    result = {
        "merged": False,
        "target": None,
        "commits": 0,
        "revision": None,
        "committed_pending": False,
        "worktree_removed": False,
        "branch_deleted": False,
        "reason": None,
    }
    if not shutil.which("git"):
        result["reason"] = "git is not installed"
        return result
    project = Path(project_path).resolve()
    if not _is_repo(project):
        result["reason"] = "The project folder is not a Git repository; the agent worked in it directly"
        return result

    worktree = Path(workspace_path).resolve() if workspace_path else None
    live_worktree = bool(
        worktree
        and worktree != project
        and worktree.is_dir()
        and _git(worktree, "rev-parse", "--show-toplevel").stdout.strip() == str(worktree)
        and _git(worktree, "branch", "--show-current").stdout.strip() == branch
    )
    if live_worktree:
        result["committed_pending"] = _commit_pending_work(
            worktree,
            f"Task #{task_id}: {title}"[:200],
        )

    if _git(project, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
        result["reason"] = "The task has no branch; there is nothing to merge"
        return result

    target = _git(project, "branch", "--show-current").stdout.strip()
    if not target:
        raise TaskMergeError(
            "The project folder is not on a branch (detached HEAD). Check out the branch "
            "that should receive the work, then accept again."
        )
    if target == branch:
        raise TaskMergeError("The project folder has the task branch checked out; switch to your main branch first.")
    result["target"] = target

    ahead = _git(project, "rev-list", "--count", f"{target}..{branch}").stdout.strip()
    result["commits"] = int(ahead) if ahead.isdigit() else 0
    if result["commits"]:
        merge = _git(
            project,
            "merge",
            "--no-ff",
            "--no-edit",
            "-m",
            f"Merge task #{task_id}: {title}"[:200],
            branch,
        )
        if merge.returncode != 0:
            detail = (merge.stdout.strip() + "\n" + merge.stderr.strip()).strip()
            if _git(project, "rev-parse", "--verify", "--quiet", "MERGE_HEAD").returncode == 0:
                _git(project, "merge", "--abort")
            raise TaskMergeError(
                f"Could not merge {branch} into {target}; nothing was changed. "
                f"Git said: {detail[-600:] or 'merge failed'}"
            )
        result["merged"] = True
    else:
        result["reason"] = f"{branch} has no commits that {target} lacks"
    result["revision"] = _git(project, "rev-parse", "HEAD").stdout.strip() or None

    # The work is on the target branch now, so the worktree and branch are spare copies.
    if live_worktree:
        leftovers = _git(worktree, "status", "--porcelain", "--untracked-files=all").stdout.splitlines()
        runtime = set(_runtime_files(worktree))
        if all(line[3:] in runtime for line in leftovers):
            removed = _git(project, "worktree", "remove", "--force", str(worktree))
            result["worktree_removed"] = removed.returncode == 0
            if result["worktree_removed"]:
                from agent_kanban_pm.runtime.workspaces import ownership_path

                ownership_path(worktree).unlink(missing_ok=True)
    _git(project, "worktree", "prune")
    result["branch_deleted"] = _git(project, "branch", "-d", branch).returncode == 0
    return result


def describe_landing(result: dict) -> str:
    if result["merged"]:
        count = result["commits"]
        text = f"Merged {count} commit{'s' if count != 1 else ''} into {result['target']}"
        if result["worktree_removed"]:
            text += " and removed the task worktree"
        return text + "."
    return (result.get("reason") or "Nothing to merge") + "."
