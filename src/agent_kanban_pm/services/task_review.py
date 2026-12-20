"""Preview, land, then clean up an explicitly reviewed task branch."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from sqlalchemy import func, select

from agent_kanban_pm.models import AgentSession, Entity
from agent_kanban_pm.runtime.workspaces import ownership_path, owns_workspace
from agent_kanban_pm.services.git_diff import MAX_DIFF_CHARS


class TaskMergeError(RuntimeError):
    """The task could not be safely landed."""


async def implementation_session(db, task_id):
    """Use the same implementation for display and acceptance, even if its diff is empty."""
    row = (
        await db.execute(
            select(AgentSession, Entity)
            .join(Entity, AgentSession.agent_id == Entity.id)
            .where(
                AgentSession.task_id == task_id,
                func.coalesce(AgentSession.assigned_role, "worker").notin_(("test", "diff_review", "git_pr")),
            )
            .order_by(AgentSession.id.desc())
            .limit(1)
        )
    ).first()
    return (row[0], row[1]) if row else (None, None)


def _git(path, *args: str, env=None, check=True):
    try:
        result = subprocess.run(
            ["git", "-C", str(path), *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=60,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TaskMergeError(f"Could not complete git {args[0]}. Inspect the checkout before retrying.") from exc
    if check and result.returncode:
        raise TaskMergeError(result.stderr.strip() or f"git {args[0]} failed")
    return result


def _value(path, *args: str, env=None):
    return _git(path, *args, env=env).stdout.strip()


def _runtime_files(worktree):
    names = ["STATUS.md"]
    for alias in ("CLAUDE.md", "CODEX.md"):
        link = worktree / alias
        if link.is_symlink() and link.resolve() == (worktree / "AGENTS.md").resolve():
            names.append(alias)
    return names


def _idle(repo):
    git_dir = Path(_value(repo, "rev-parse", "--absolute-git-dir"))
    for marker in (
        "MERGE_HEAD",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "rebase-apply",
        "rebase-merge",
        "sequencer",
        "BISECT_START",
        "index.lock",
    ):
        if (git_dir / marker).exists():
            raise TaskMergeError(f"Finish the existing Git operation ({marker}) before accepting.")


def _identity(project, worktree, branch):
    target = _value(project, "branch", "--show-current")
    if not target or target == branch:
        raise TaskMergeError("Check out the destination branch in the project first.")
    head = _value(project, "rev-parse", "--verify", f"refs/heads/{branch}")
    common = _value(project, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if (
        worktree
        and worktree.exists()
        and (
            worktree == project
            or _value(worktree, "rev-parse", "--show-toplevel") != str(worktree)
            or _value(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir") != common
            or _value(worktree, "branch", "--show-current") != branch
        )
    ):
        raise TaskMergeError("The workspace does not match this project's task branch.")
    return {
        "repository": common,
        "target": target,
        "base": _value(project, "rev-parse", "HEAD"),
        "branch": branch,
        "head": head,
        "workspace": str(worktree) if worktree and worktree.exists() else None,
    }


def _prepare(project, worktree, branch, index, *, preview):
    identity = _identity(project, worktree, branch)
    env = dict(os.environ, GIT_INDEX_FILE=str(index))
    if preview:
        # Preview must leave both the user's index and object store untouched.
        objects = index.parent / "objects"
        objects.mkdir()
        env.update(
            GIT_OBJECT_DIRECTORY=str(objects),
            GIT_ALTERNATE_OBJECT_DIRECTORIES=str(Path(identity["repository"]) / "objects"),
        )
    if identity["workspace"]:
        _idle(worktree)
        paths = [".", *(f":(exclude,top){name}" for name in _runtime_files(worktree))]
        _git(worktree, "read-tree", identity["head"], env=env)
        _git(worktree, "add", "-A", "--", *paths, env=env)
        identity["tree"] = _value(worktree, "write-tree", env=env)
    else:
        identity["tree"] = _value(project, "rev-parse", identity["head"] + "^{tree}")
    return identity, env


def landing_preview(project_path, workspace_path, branch):
    project = Path(project_path).resolve()
    worktree = Path(workspace_path).resolve() if workspace_path else None
    with tempfile.TemporaryDirectory() as tmp:
        identity, env = _prepare(project, worktree, branch, Path(tmp) / "index", preview=True)
        base = _value(project, "merge-base", identity["base"], identity["head"])
        patch = _git(
            project, "diff", "--no-ext-diff", "--no-textconv", "--no-color", base, identity["tree"], env=env
        ).stdout
        if len(patch) > MAX_DIFF_CHARS:
            raise TaskMergeError("The patch is too large to accept here. Review and merge it in Git.")
        return {
            "diff": patch,
            "branch": branch,
            "base_ref": identity["target"],
            "base_revision": base,
            "source": "worktree" if identity["workspace"] else "branch",
            "landing": identity,
        }


def _commit_pending(worktree, identity, env, message):
    paths = [".", *(f":(exclude,top){name}" for name in _runtime_files(worktree))]
    staged = _value(worktree, "diff", "--cached", "--name-only", "-z", "--no-renames", "--", *paths)
    unstaged = _value(worktree, "diff", "--name-only", "-z", "--no-renames", "--", *paths)
    if staged and unstaged and set(staged.split("\0")[:-1]).intersection(unstaged.split("\0")[:-1]):
        raise TaskMergeError("Resolve partially staged files in the task workspace before accepting.")
    if (
        _value(worktree, "rev-parse", "HEAD") != identity["head"]
        or _value(worktree, "branch", "--show-current") != identity["branch"]
    ):
        raise TaskMergeError("The task branch changed. Refresh the diff.")
    _git(worktree, "commit", "-m", message, env=env)
    if _value(worktree, "rev-parse", "HEAD^{tree}") != identity["tree"]:
        raise TaskMergeError("Commit hooks changed the reviewed tree. Refresh the diff before accepting.")
    # Only refresh the implementation paths after a successful temporary-index commit.
    _git(worktree, "reset", "-q", "HEAD", "--", *paths)
    return _value(worktree, "rev-parse", "HEAD")


def _merge(project, identity, head, message):
    _idle(project)
    if (
        _value(project, "rev-parse", "HEAD") != identity["base"]
        or _value(project, "branch", "--show-current") != identity["target"]
        or _value(project, "status", "--porcelain", "--untracked-files=no")
    ):
        raise TaskMergeError("The destination changed or has uncommitted edits. Review it first.")
    result = _git(project, "merge", "--no-overwrite-ignore", "--no-ff", "--no-edit", "-m", message, head, check=False)
    if result.returncode:
        pending = _git(project, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", check=False)
        if (
            pending.returncode == 0
            and pending.stdout.strip() == head
            and _value(project, "rev-parse", "HEAD") == identity["base"]
        ):
            _git(project, "merge", "--abort")
        if _value(project, "rev-parse", "HEAD") != identity["base"] or _value(
            project, "status", "--porcelain", "--untracked-files=no"
        ):
            raise TaskMergeError("Merge failed. Inspect the project checkout before continuing.")
        _idle(project)
        raise TaskMergeError(
            f"Merge failed; nothing was changed in the project checkout. {(result.stderr or result.stdout)[-600:]}"
        )


def land_task_branch(project_path, workspace_path, branch, *, task_id, title, expected):
    project = Path(project_path).resolve()
    worktree = Path(workspace_path).resolve() if workspace_path else None
    _idle(project)
    if _value(project, "status", "--porcelain", "--untracked-files=no"):
        raise TaskMergeError("Commit or stash changes in the destination before accepting.")
    with tempfile.TemporaryDirectory() as tmp:
        identity, env = _prepare(project, worktree, branch, Path(tmp) / "index", preview=False)
        if identity != expected:
            raise TaskMergeError("The reviewed work or destination changed. Refresh the diff before accepting.")
        head = identity["head"]
        pending = identity["tree"] != _value(project, "rev-parse", head + "^{tree}")
        if pending:
            head = _commit_pending(worktree, identity, env, f"Task #{task_id}: {title}"[:200])
    count = int(_value(project, "rev-list", "--count", f"{identity['base']}..{head}"))
    if count:
        _merge(project, identity, head, f"Merge task #{task_id}: {title}"[:200])
    return {
        "merged": bool(count),
        "target": identity["target"],
        "commits": count,
        "revision": _value(project, "rev-parse", "HEAD"),
        "head": head,
        "committed_pending": pending,
        "worktree_removed": False,
        "branch_deleted": False,
        "reason": "Task commits are already on the destination" if not count else None,
    }


def cleanup_landing(project_path, expected, result):
    """Only remove the exact landed checkout after the board transaction commits."""
    project = Path(project_path).resolve()
    branch = expected["branch"]
    worktree = Path(expected["workspace"]) if expected["workspace"] else None
    current = _identity(project, worktree, branch)
    if (
        current["head"] != result["head"]
        or current["base"] != result["revision"]
        or current["repository"] != expected["repository"]
    ):
        return
    if worktree:
        if not owns_workspace(str(project), worktree):
            return
        _idle(worktree)
        status = _git(worktree, "status", "--porcelain", "-z", "--untracked-files=all", "--ignored").stdout
        runtime = _runtime_files(worktree)
        if any(line[:3] != "?? " or line[3:] not in runtime for line in status.split("\0") if line):
            return
        _git(project, "worktree", "remove", "--force", str(worktree))
        result["worktree_removed"] = True
        ownership_path(worktree).unlink(missing_ok=True)
    result["branch_deleted"] = _git(project, "branch", "-d", branch, check=False).returncode == 0


def describe_landing(result):
    if result["merged"]:
        count = result["commits"]
        return f"Merged {count} commit{'s' if count != 1 else ''} into {result['target']} at {result['revision']}."
    return result["reason"] + "."
