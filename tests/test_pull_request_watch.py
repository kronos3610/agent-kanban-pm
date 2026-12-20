"""A pull request merged after the Git/PR handoff still completes the task."""

import json

import pytest
from sqlalchemy import select

from agent_kanban_pm.db import async_session_maker
from agent_kanban_pm.models import AgentSessionStatus, DiffReview, DiffReviewStatus, Task, TaskLog, TaskStatus
from agent_kanban_pm.runtime import pull_request_watch
from agent_kanban_pm.runtime.assignment_launcher import AssignmentLauncher
from agent_kanban_pm.runtime.integration_evidence import IntegrationEvidenceError, PullRequestRejectedError
from agent_kanban_pm.runtime.review_gate import completion_gate_status, pull_request_state
from test_lifecycle_chain import chain, finish  # noqa: F401  (imported for its side effects or fixtures)


def _observed(state):
    def verify(workspace, artifacts, expected):
        evidence = {
            "kind": "pull_request",
            "provider": "github",
            "url": artifacts[0]["url"],
            "external_id": "42",
            "state": state,
            "head_revision": expected,
            "verified_at": "2026-09-19T00:00:01Z",
        }
        if state == "merged":
            evidence["merged_at"] = "2026-09-19T00:00:00Z"
        return evidence

    return verify


def _raises(error):
    def verify(workspace, artifacts, expected):
        raise error

    return verify


async def _hand_off_open_pull_request(chain, monkeypatch):
    """Run the whole chain, with the Git/PR role handing off a pull request nobody has merged yet."""
    task_id, agent_id, agent_name, stages, _launches = chain
    monkeypatch.setattr("agent_kanban_pm.runtime.integration_evidence.verify_pull_request_handoff", _observed("open"))
    launcher = AssignmentLauncher()
    worker = await finish(await launcher.launch_for_assignment(task_id, agent_id, "worker"), agent_name)
    await finish(await launcher.launch_for_assignment(task_id, agent_id, "test"), agent_name)
    async with async_session_maker() as db:
        from agent_kanban_pm.services.coordination import review_evidence

        snapshot = await review_evidence(db, worker.project_id, task_id)
        db.add(
            DiffReview(
                project_id=worker.project_id,
                task_id=task_id,
                work_revision=worker.work_revision,
                diff_content=snapshot["diff"],
                diff_sha256=snapshot["diff_sha256"],
                file_paths=snapshot["file_paths"],
                status=DiffReviewStatus.APPROVED,
            )
        )
        await db.commit()
    await finish(await launcher.launch_for_assignment(task_id, agent_id, "diff_review"), agent_name)
    return await finish(await launcher.launch_for_assignment(task_id, agent_id, "git_pr"), agent_name)


async def _gate(task_id, key):
    async with async_session_maker() as db:
        status = await completion_gate_status(db, await db.get(Task, task_id))
    return status, next(item for item in status["gates"] if item["key"] == key)


@pytest.mark.asyncio
async def test_open_pull_request_finishes_the_session_and_holds_the_task_in_review(chain, monkeypatch):
    task_id, _agent_id, _agent_name, stages, _launches = chain
    git = await _hand_off_open_pull_request(chain, monkeypatch)

    assert git.status == AgentSessionStatus.DONE
    assert pull_request_state(git) == "open"
    async with async_session_maker() as db:
        assert (await db.get(Task, task_id)).stage_id == stages[2]
    status, merged_gate = await _gate(task_id, "pull_request_merged")
    assert merged_gate["state"] == "waiting"
    assert "open" in merged_gate["detail"]
    assert status["blocker"] == "Waiting for the pull request to be merged on GitHub"


@pytest.mark.asyncio
async def test_merge_after_handoff_moves_the_task_to_done(chain, monkeypatch):
    task_id, _agent_id, _agent_name, stages, _launches = chain
    git = await _hand_off_open_pull_request(chain, monkeypatch)

    monkeypatch.setattr(pull_request_watch, "verify_pull_request_handoff", _observed("open"))
    assert await pull_request_watch.refresh_open_pull_requests() == 0
    async with async_session_maker() as db:
        assert (await db.get(Task, task_id)).stage_id == stages[2]

    monkeypatch.setattr(pull_request_watch, "verify_pull_request_handoff", _observed("merged"))
    assert await pull_request_watch.refresh_open_pull_requests() == 1
    async with async_session_maker() as db:
        task = await db.get(Task, task_id)
        assert task.stage_id == stages[3]
        assert task.status == TaskStatus.COMPLETED
        artifact = json.loads((await db.get(type(git), git.id)).handoff_artifacts_json)[0]
        assert artifact["state"] == "merged"
        assert artifact["head_revision"] == git.work_revision
        logs = [row.message for row in (await db.execute(select(TaskLog).where(TaskLog.task_id == task_id))).scalars()]
        assert any("confirmed pull request #42 merged" in message for message in logs)
    # Nothing is left to watch once the task is Done.
    assert await pull_request_watch.refresh_open_pull_requests() == 0


@pytest.mark.asyncio
async def test_failed_lookup_keeps_waiting_and_closed_pull_request_stops_the_watch(chain, monkeypatch):
    task_id, _agent_id, _agent_name, stages, _launches = chain
    git = await _hand_off_open_pull_request(chain, monkeypatch)

    monkeypatch.setattr(
        pull_request_watch, "verify_pull_request_handoff", _raises(IntegrationEvidenceError("GitHub is unreachable"))
    )
    assert await pull_request_watch.refresh_open_pull_requests() == 0
    async with async_session_maker() as db:
        assert pull_request_state(await db.get(type(git), git.id)) == "open"

    monkeypatch.setattr(
        pull_request_watch,
        "verify_pull_request_handoff",
        _raises(PullRequestRejectedError("The pull request was closed without being merged")),
    )
    assert await pull_request_watch.refresh_open_pull_requests() == 1
    async with async_session_maker() as db:
        assert (await db.get(Task, task_id)).stage_id == stages[2]
        assert pull_request_state(await db.get(type(git), git.id)) == "rejected"
    _status, merged_gate = await _gate(task_id, "pull_request_merged")
    assert merged_gate["state"] == "waiting"
    assert "closed without being merged" in merged_gate["detail"]
    assert await pull_request_watch.refresh_open_pull_requests() == 0

    previous_count = len(_launches)
    replacement = await AssignmentLauncher().launch_for_assignment(task_id, _agent_id, "git_pr")
    assert replacement and replacement != git.id
    assert len(_launches) == previous_count + 1


async def test_delayed_merge_preserves_reopened_task(chain, monkeypatch):
    task_id, _, _, stages, _ = chain
    git = await _hand_off_open_pull_request(chain, monkeypatch)
    session, version = next(pair for pair in await pull_request_watch._awaiting_merge() if pair[0].id == git.id)
    async with async_session_maker() as db:
        task = await db.get(Task, task_id)
        task.stage_id = stages[0]
        task.status = TaskStatus.PENDING
        await db.commit()
    observed = _observed("merged")("", json.loads(git.handoff_artifacts_json), git.work_revision)
    assert not await pull_request_watch._record(session, version, observed, "merged", "handoff")
    async with async_session_maker() as db:
        assert (await db.get(Task, task_id)).stage_id == stages[0]


async def test_one_bad_session_does_not_starve_next_card(monkeypatch):
    from types import SimpleNamespace

    async def waiting():
        return [(SimpleNamespace(id=1), 0), (SimpleNamespace(id=2), 0)]

    async def refresh(session, version):
        if session.id == 1:
            raise TimeoutError
        return True

    monkeypatch.setattr(pull_request_watch, "_awaiting_merge", waiting)
    monkeypatch.setattr(pull_request_watch, "_refresh_session", refresh)
    assert await pull_request_watch.refresh_open_pull_requests() == 1
