"""Accepting finished work lands it; sending it back restarts the agent."""

import asyncio
import json
import subprocess
import uuid
from datetime import UTC, datetime

from fastapi.testclient import TestClient
from sqlalchemy import select

import tests_helper
from agent_kanban_pm.app import app
from agent_kanban_pm.db import async_session_maker
from agent_kanban_pm.models import (
    AgentSession,
    AgentSessionStatus,
    Comment,
    OutboxEvent,
    Task,
)


def _git(path, *args):
    result = subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _repo(tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    (repo / "app.txt").write_text("one\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def _task_in_review(client, headers, repo, agent_name):
    agent = client.post(
        "/entities/register/agent",
        json={"name": agent_name, "entity_type": "agent"},
        headers=headers,
    ).json()
    project = client.post(
        "/projects",
        json={"name": f"Decisions {agent_name}", "path": str(repo)},
        headers=headers,
    ).json()
    stages = {s["workflow_key"]: s["id"] for s in client.get(f"/projects/{project['id']}").json()["stages"]}
    task = client.post(
        "/tasks",
        json={"title": "Add feature", "project_id": project["id"], "stage_id": stages["review"]},
        headers=headers,
    ).json()
    return agent, stages, task


async def _finished_session(task_id, agent_id, workspace):
    async with async_session_maker() as db:
        task = await db.get(Task, task_id)
        db.add(
            AgentSession(
                agent_id=agent_id,
                project_id=task.project_id,
                task_id=task_id,
                workspace_path=str(workspace),
                assigned_role="worker",
                status=AgentSessionStatus.DONE,
                ended_at=datetime.now(UTC),
                exit_code=0,
            )
        )
        await db.commit()


def _worktree(repo, tmp_path, task_id, agent_name):
    worktree = tmp_path / "worktree"
    _git(repo, "worktree", "add", "-q", "-b", f"kanban/task-{task_id}-{agent_name}", str(worktree))
    from agent_kanban_pm.runtime.workspaces import record_ownership

    record_ownership(str(repo), worktree)
    return worktree


def _preview(client, task):
    result = client.get(f"/agents/projects/{task['project_id']}/tasks/{task['id']}/git-diff").json()
    return {key: result[key] for key in ("landing", "session_id", "version")}


def test_accept_commits_merges_marks_done_and_removes_worktree(tmp_path):
    repo = _repo(tmp_path)
    agent_name = f"decider-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        agent, stages, task = _task_in_review(client, headers, repo, agent_name)
        worktree = _worktree(repo, tmp_path, task["id"], agent_name)
        (worktree / "feature.txt").write_text("uncommitted agent work\n")
        (worktree / "STATUS.md").write_text("runtime file\n")
        asyncio.run(_finished_session(task["id"], agent["id"], worktree))

        agent_attempt = client.post(
            f"/ui/tasks/{task['id']}/accept",
            json={},
            headers={"x-entity-id": str(agent["id"])},
        )
        assert agent_attempt.status_code == 403

        accepted = client.post(
            f"/ui/tasks/{task['id']}/accept", json={**_preview(client, task), "note": "ship it"}, headers=headers
        )
        assert accepted.status_code == 200, accepted.text
        landing = accepted.json()["landing"]
        assert landing["merged"]
        assert landing["target"] == "main"
        assert landing["committed_pending"]
        assert landing["worktree_removed"]
        assert landing["branch_deleted"]

        assert (repo / "feature.txt").read_text() == "uncommitted agent work\n"
        assert not (repo / "STATUS.md").exists()
        assert not worktree.exists()
        assert _git(repo, "status", "--porcelain") == ""
        assert client.get(f"/tasks/{task['id']}").json()["stage_id"] == stages["done"]

        again = client.post(f"/ui/tasks/{task['id']}/accept", json={}, headers=headers)
        assert again.status_code == 409


def test_accept_with_conflict_changes_nothing(tmp_path):
    repo = _repo(tmp_path)
    agent_name = f"decider-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        agent, stages, task = _task_in_review(client, headers, repo, agent_name)
        worktree = _worktree(repo, tmp_path, task["id"], agent_name)
        (worktree / "app.txt").write_text("agent version\n")
        _git(worktree, "commit", "-q", "-am", "agent change")
        (repo / "app.txt").write_text("my version\n")
        _git(repo, "commit", "-q", "-am", "my change")
        head = _git(repo, "rev-parse", "HEAD")
        asyncio.run(_finished_session(task["id"], agent["id"], worktree))

        refused = client.post(f"/ui/tasks/{task['id']}/accept", json=_preview(client, task), headers=headers)
        assert refused.status_code == 409
        assert "nothing was changed" in refused.json()["detail"]
        assert _git(repo, "rev-parse", "HEAD") == head
        assert _git(repo, "status", "--porcelain") == ""
        assert worktree.exists()
        assert client.get(f"/tasks/{task['id']}").json()["stage_id"] == stages["review"]


def test_send_back_requires_notes_and_restarts_the_agent(tmp_path):
    repo = _repo(tmp_path)
    agent_name = f"decider-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        agent, stages, task = _task_in_review(client, headers, repo, agent_name)
        asyncio.run(_finished_session(task["id"], agent["id"], tmp_path / "gone"))

        assert (
            client.post(
                f"/ui/tasks/{task['id']}/send-back",
                json={"notes": ""},
                headers=headers,
            ).status_code
            == 422
        )

        sent = client.post(
            f"/ui/tasks/{task['id']}/send-back",
            json={"notes": "Handle the empty input case"},
            headers=headers,
        )
        assert sent.status_code == 200, sent.text
        assert sent.json()["relaunched"] == agent_name
        assert client.get(f"/tasks/{task['id']}").json()["stage_id"] == stages["in_progress"]

    async def facts():
        async with async_session_maker() as db:
            comments = (await db.execute(select(Comment.content).where(Comment.task_id == task["id"]))).scalars().all()
            events = [json.loads(p) for p in (await db.execute(select(OutboxEvent.payload))).scalars()]
            return comments, events

    comments, events = asyncio.run(facts())
    assert any("Handle the empty input case" in text for text in comments)
    assert any(
        event.get("event_type") == "task_assigned"
        and event["data"].get("task_id") == task["id"]
        and event["data"].get("entity_id") == agent["id"]
        and event["data"].get("stage_id") == stages["in_progress"]
        for event in events
    )


def test_accept_preserves_an_unrelated_merge(tmp_path):
    repo = _repo(tmp_path)
    name = f"worker-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        agent, _, task = _task_in_review(client, headers, repo, name)
        worktree = _worktree(repo, tmp_path, task["id"], name)
        (worktree / "feature").write_text("agent")
        asyncio.run(_finished_session(task["id"], agent["id"], worktree))
        _git(repo, "switch", "-c", "other")
        (repo / "app.txt").write_text("other")
        _git(repo, "commit", "-am", "other")
        _git(repo, "switch", "main")
        (repo / "app.txt").write_text("main")
        _git(repo, "commit", "-am", "main")
        subprocess.run(["git", "-C", str(repo), "merge", "other"], check=False, capture_output=True)
        (repo / "app.txt").write_text("manual resolution")
        _git(repo, "add", "app.txt")
        before = _git(repo, "write-tree")
        merge_head = _git(repo, "rev-parse", "MERGE_HEAD")
        r = client.post(f"/ui/tasks/{task['id']}/accept", json=_preview(client, task), headers=headers)
        assert r.status_code == 409
        assert _git(repo, "rev-parse", "MERGE_HEAD") == merge_head
        assert _git(repo, "write-tree") == before
        assert (repo / "app.txt").read_text() == "manual resolution"


def test_accept_revalidates_preview_and_preserves_private_files(tmp_path):
    repo = _repo(tmp_path)
    name = f"worker-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        agent, _, task = _task_in_review(client, headers, repo, name)
        wt = _worktree(repo, tmp_path, task["id"], name)
        asyncio.run(_finished_session(task["id"], agent["id"], wt))
        (wt / "feature").write_text("one")
        preview = _preview(client, task)
        (wt / "feature").write_text("two")
        url = f"/ui/tasks/{task['id']}/accept"
        assert client.post(url, json=preview, headers=headers).status_code == 409
        assert not (repo / "feature").exists()
        (wt / ".gitignore").write_text("private.local\n")
        (wt / "private.local").write_text("notes")
        result = client.post(url, json=_preview(client, task), headers=headers)
        assert result.status_code == 200, result.text
        assert (wt / "private.local").read_text() == "notes"
        assert (repo / "feature").read_text() == "two"


def test_runtime_file_already_staged_stays_out_of_merge(tmp_path):
    from agent_kanban_pm.services.task_review import land_task_branch, landing_preview

    repo = _repo(tmp_path)
    wt = _worktree(repo, tmp_path, 1, "worker")
    (wt / "STATUS.md").write_text("runtime")
    _git(wt, "add", "STATUS.md")
    (wt / "feature").write_text("work")
    branch = "kanban/task-1-worker"
    preview = landing_preview(repo, wt, branch)
    land_task_branch(repo, wt, branch, task_id=1, title="test", expected=preview["landing"])
    assert not (repo / "STATUS.md").exists()
    assert _git(wt, "diff", "--cached", "--name-only") == "STATUS.md"


def test_critical_rename_retains_both_paths(tmp_path):
    from agent_kanban_pm.services.git_diff import read_task_git_diff

    repo = _repo(tmp_path)
    _git(repo, "mv", "app.txt", "auth.py")
    _git(repo, "commit", "-m", "base")
    wt = _worktree(repo, tmp_path, 1, "worker")
    _git(wt, "mv", "auth.py", "renamed ü.py")
    snapshot = read_task_git_diff(str(repo), str(wt))
    assert set(snapshot["file_paths"]) == {"auth.py", "renamed ü.py"}
