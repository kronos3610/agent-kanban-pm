"""Complete Review cards whose pull request is merged after the agent handed off.

A git_pr session may hand off a pull request that is still open, because a
human usually merges it. That session is finished and nothing else would look
at GitHub again, so this loop asks until the pull request is merged or can no
longer complete the task.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy import update as sa_update

from agent_kanban_pm.db import async_session_maker
from agent_kanban_pm.events import EventType, event_bus
from agent_kanban_pm.models import AgentSession, AgentSessionStatus, Stage, Task, TaskLog
from agent_kanban_pm.runtime.integration_evidence import (
    IntegrationEvidenceError,
    PullRequestRejectedError,
    verify_pull_request_handoff,
)
from agent_kanban_pm.runtime.review_gate import implementation_for_task, pull_request_state

logger = logging.getLogger(__name__)


async def _current(db, task, session):
    source = await implementation_for_task(db, task.id)
    if not source or source.id != session.source_session_id or source.work_revision != session.work_revision:
        return False
    latest = await db.scalar(
        select(AgentSession.id)
        .where(
            AgentSession.task_id == task.id,
            AgentSession.assigned_role == "git_pr",
            AgentSession.source_session_id == source.id,
        )
        .order_by(AgentSession.id.desc())
        .limit(1)
    )
    return latest == session.id


async def _awaiting_merge() -> list[tuple[AgentSession, int]]:
    """Finished git_pr sessions that still stand for a task in Review with an open pull request."""
    async with async_session_maker() as db:
        rows = (
            await db.execute(
                select(AgentSession, Task)
                .join(Task, Task.id == AgentSession.task_id)
                .join(Stage, Stage.id == Task.stage_id)
                .where(
                    AgentSession.status == AgentSessionStatus.DONE,
                    AgentSession.assigned_role == "git_pr",
                    AgentSession.handoff_artifacts_json.like('%"open"%'),
                    Stage.workflow_key == "review",
                )
                .order_by(AgentSession.id.desc())
            )
        ).all()
        waiting, seen_tasks = [], set()
        for session, task in rows:
            if task.id in seen_tasks or pull_request_state(session) != "open":
                continue
            if await _current(db, task, session):
                seen_tasks.add(task.id)
                waiting.append((session, task.version))
        return waiting


async def _record(session: AgentSession, version: int, artifact: dict, message: str, log_type: str) -> bool:
    """Store the newly observed artifact and, once merged, let the card advance."""
    from agent_kanban_pm.runtime.session_streamer import _advance_task_after_session

    async with async_session_maker() as db:
        claimed = await db.execute(
            sa_update(AgentSession)
            .where(
                AgentSession.id == session.id,
                AgentSession.handoff_artifacts_json == session.handoff_artifacts_json,
            )
            .values(handoff_artifacts_json=json.dumps([artifact]))
        )
        if claimed.rowcount != 1:
            await db.rollback()
            return False
        row = await db.get(AgentSession, session.id)
        task = await db.get(Task, row.task_id)
        stage = await db.get(Stage, task.stage_id) if task and task.stage_id else None
        if not stage or stage.key != "review" or task.version != version or not await _current(db, task, row):
            await db.rollback()
            return False
        db.add(TaskLog(task_id=task.id, log_type=log_type, message=message))
        if artifact["state"] == "merged":
            await _advance_task_after_session(db, row, task)
        event_bus.enqueue(
            db,
            EventType.TASK_UPDATED.value,
            {"task_id": task.id, "title": task.title, "status": task.status.value, "stage_id": task.stage_id},
            project_id=task.project_id,
            entity_id=session.agent_id,
        )
        await db.commit()
        return True


async def refresh_open_pull_requests() -> int:
    """Ask GitHub about every open pull request a card is waiting on. Returns how many changed."""
    changed = 0
    for session, version in await _awaiting_merge():
        try:
            changed += await _refresh_session(session, version)
        except Exception:
            logger.exception("Could not refresh PR session #%s", session.id)
    return changed


async def _refresh_session(session, version):
    submitted = [item for item in json.loads(session.handoff_artifacts_json or "[]") if isinstance(item, dict)]
    try:
        observed = await asyncio.to_thread(
            verify_pull_request_handoff, session.workspace_path, submitted, session.work_revision
        )
    except PullRequestRejectedError as exc:
        rejected = {
            **next(item for item in submitted if item.get("kind") == "pull_request"),
            "state": "rejected",
            "detail": str(exc),
            "verified_at": datetime.now(UTC).isoformat(),
        }
        message = f"Pull request can no longer complete this task: {exc}. Request Git/PR again to replace it."
        return await _record(session, version, rejected, message, "error")
    except IntegrationEvidenceError as exc:
        # GitHub or the workspace could not be read; the next pass asks again.
        logger.info("Could not check the pull request for session #%s: %s", session.id, exc)
        return False
    if observed["state"] == "merged":
        message = f"GitHub confirmed pull request #{observed['external_id']} merged at the reviewed revision."
        return await _record(session, version, observed, message, "handoff")
    return False


async def pull_request_watch_loop(poll_seconds: int = 60):
    """Background task: notice merges that happen after a git_pr handoff."""
    while True:
        try:
            await asyncio.sleep(poll_seconds)
            await refresh_open_pull_requests()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Pull request watch pass failed")
