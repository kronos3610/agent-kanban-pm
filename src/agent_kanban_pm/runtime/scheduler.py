"""One server consumes durable launch requests; MCP only writes intent."""

import asyncio
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from agent_kanban_pm.db import async_session_maker
from agent_kanban_pm.models import AgentSession, Entity, LaunchRequest, Project, Stage, Task, task_assignments
from agent_kanban_pm.runtime.concurrency import run_ordered

logger = logging.getLogger(__name__)

MAX_ERROR_ATTEMPTS = 5  # launch raised each time
MAX_UNEXPLAINED_ATTEMPTS = 20  # nothing started and the launcher gave no reason
MAX_WAIT_SECONDS = 120  # backoff ceiling while waiting for capacity


async def request_launch(payload):
    data = payload["data"]
    async with async_session_maker() as db:
        if await db.scalar(select(LaunchRequest.id).where(LaunchRequest.event_id == payload["event_id"])):
            return
        task = await db.get(Task, data["task_id"])
        agent = await db.get(Entity, data["entity_id"])
        if not task or not agent:
            return
        # Assigning a backlog card is planning. Only Start queues execution.
        stage_id = data.get("stage_id", task.stage_id)
        stage = await db.get(Stage, stage_id) if stage_id else None
        if stage and stage.key == "backlog":
            return
        db.add(
            LaunchRequest(
                event_id=payload["event_id"],
                task_id=task.id,
                agent_id=agent.id,
                actor_id=payload.get("entity_id"),
                role=data.get("role"),
                stage_id=stage_id,
                source_session_id=data.get("source_session_id"),
                override_reason=data.get("override_reason"),
            )
        )
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()


async def _claim_launches():
    now = datetime.now(UTC)
    stale = now - timedelta(seconds=60)
    token = uuid.uuid4().hex
    async with async_session_maker() as db:
        ids = list(
            (
                await db.execute(
                    select(LaunchRequest.id)
                    .where(
                        LaunchRequest.status.in_(["queued", "blocked", "reserved", "starting"]),
                        or_(LaunchRequest.retry_at.is_(None), LaunchRequest.retry_at <= now),
                        or_(LaunchRequest.claimed_at.is_(None), LaunchRequest.claimed_at < stale),
                    )
                    .order_by(LaunchRequest.id)
                    .with_for_update(skip_locked=True)
                    .limit(20)
                )
            ).scalars()
        )
        claimed = []
        for request_id in ids:
            result = await db.execute(
                update(LaunchRequest)
                .where(
                    LaunchRequest.id == request_id,
                    LaunchRequest.status.in_(["queued", "blocked", "reserved", "starting"]),
                    or_(LaunchRequest.claimed_at.is_(None), LaunchRequest.claimed_at < stale),
                )
                .values(claimed_at=now, claim_token=token)
            )
            if result.rowcount == 1:
                claimed.append(request_id)
        await db.commit()
    return claimed, token


async def _renew_launch_claim(request_ids: list[int], token: str):
    while True:
        await asyncio.sleep(20)
        try:
            async with async_session_maker() as db:
                await db.execute(
                    update(LaunchRequest)
                    .where(
                        LaunchRequest.id.in_(request_ids),
                        LaunchRequest.claim_token == token,
                    )
                    .values(claimed_at=datetime.now(UTC))
                )
                await db.commit()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Launch claim renewal failed; continuing", exc_info=True)


async def _release_unprocessed_launch_claims(request_ids: list[int], token: str):
    if not request_ids:
        return
    try:
        async with async_session_maker() as db:
            await db.execute(
                update(LaunchRequest)
                .where(
                    LaunchRequest.id.in_(request_ids),
                    LaunchRequest.claim_token == token,
                )
                .values(claimed_at=None, claim_token=None)
            )
            await db.commit()
    except Exception:
        logger.warning("Failed releasing launch claims during shutdown", exc_info=True)


async def _dispatch_one(launcher, request_id, token):
    async with async_session_maker() as db:
        request = await db.get(LaunchRequest, request_id)
        if (
            request is None
            or request.claim_token != token
            or request.status not in {"queued", "blocked", "reserved", "starting"}
        ):
            return
    async with async_session_maker() as db:
        task = await db.get(Task, request.task_id)
        assigned = await db.scalar(
            select(task_assignments.c.entity_id).where(
                task_assignments.c.task_id == request.task_id, task_assignments.c.entity_id == request.agent_id
            )
        )
        existing = await db.scalar(select(AgentSession).where(AgentSession.launch_request_id == request.id))
        if not existing and (not task or not assigned or task.stage_id != request.stage_id):
            row = await db.get(LaunchRequest, request.id)
            if row:
                row.status = "cancelled"
                row.last_error = "Assignment removed or stage changed"
                row.claimed_at = None
                row.claim_token = None
                await db.commit()
            return
    error = None
    try:
        session_id = (
            await launcher.recover_launch(existing.id)
            if existing
            else await launcher.launch_for_assignment(
                request.task_id, request.agent_id, request.role, launch_request_id=request.id
            )
        )
    except BaseException as exc:
        if not isinstance(exc, Exception):
            raise
        session_id = None
        error = str(exc)
        logger.warning("Launch request %s blocked: %s", request.id, error)
    async with async_session_maker() as db:
        row = await db.get(LaunchRequest, request.id)
        if not row or row.claim_token != token:
            return
        row.attempts += 1
        # Recovery failures must not detach an already-reserved session.
        # Queue controls use this link to cancel or retry the reservation
        # without leaving an open STARTING session behind.
        if session_id is not None:
            row.session_id = session_id
        row.status = "started" if session_id else ("blocked" if error else "queued")
        skip_reason, skip_is_wait = getattr(launcher, "last_skip", None) or (None, True)
        if session_id:
            session = await db.get(AgentSession, session_id)
            if session and session.ended_at:
                row.status = "completed" if session.status.value == "done" else "failed"
                if row.status == "failed":
                    error = f"Session #{session_id} ended with an error; inspect its recorded outcome"
        row.last_error = error or (
            None if session_id else (skip_reason or "Waiting for capacity or runnable assignment")
        )
        row.claimed_at = None
        row.claim_token = None
        delay = 30 if error else min(MAX_WAIT_SECONDS, max(2, row.attempts * 2))
        row.retry_at = datetime.now(UTC) + timedelta(seconds=delay)
        # A request that cannot start must stop and say why, not spin.
        # Requests that already reserved a session keep their own recovery path.
        reserved_now = (
            None
            if session_id or existing
            else await db.scalar(
                select(AgentSession.id)
                .where(
                    AgentSession.launch_request_id == row.id,
                    AgentSession.ended_at.is_(None),
                )
                .limit(1)
            )
        )
        if not session_id and existing is None and reserved_now is None:
            give_up = None
            if error and row.attempts >= MAX_ERROR_ATTEMPTS:
                give_up = f"Gave up after {row.attempts} attempts: {error}"
            elif not error and skip_reason and not skip_is_wait:
                give_up = skip_reason
            elif not error and not skip_reason and row.attempts >= MAX_UNEXPLAINED_ATTEMPTS:
                give_up = f"Gave up after {row.attempts} attempts: nothing could be started for this assignment"
            if give_up:
                row.status = "failed"
                row.last_error = give_up
                row.retry_at = None
                logger.warning("Launch request %s failed: %s", row.id, give_up)
        await db.commit()


async def dispatch_launches(launcher):
    request_ids, token = await _claim_launches()
    if not request_ids:
        return
    renewal = asyncio.create_task(_renew_launch_claim(request_ids, token))
    try:
        if not hasattr(launcher, "independent_batch"):
            for request_id in request_ids:
                await _dispatch_one(launcher, request_id, token)
            return
        async with launcher.independent_batch() as isolated:
            async with async_session_maker() as db:
                rows = (
                    await db.execute(
                        select(LaunchRequest.id, LaunchRequest.agent_id, Task.project_id, Project.path)
                        .join(Task, Task.id == LaunchRequest.task_id)
                        .join(Project, Project.id == Task.project_id)
                        .where(LaunchRequest.id.in_(request_ids))
                        .order_by(LaunchRequest.id)
                    )
                ).all()
            paths = await asyncio.to_thread(lambda: [os.path.realpath(r.path) if r.path else None for r in rows])
            jobs = [
                (r.id, (("agent", r.agent_id), ("project", r.project_id), ("path", path)))
                for r, path in zip(rows, paths, strict=True)
            ]

            async def dispatch(request_id):
                await _dispatch_one(isolated(), request_id, token)

            await run_ordered(jobs, dispatch, limit=4, name="launch")
    finally:
        renewal.cancel()
        try:
            # Collect the child's cancellation without suppressing scheduler shutdown.
            await asyncio.gather(renewal, return_exceptions=True)
        finally:
            await _release_unprocessed_launch_claims(request_ids, token)


async def scheduler_loop(launcher):
    from agent_kanban_pm.runtime import wakeups

    while True:
        ticket = wakeups.signal("kanban_launches")
        try:
            await dispatch_launches(launcher)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scheduler reconciliation failed")
        await wakeups.wait(ticket, 1)


async def recover_legacy_assignments(workspace_path):
    """Reconcile runnable assignments with durable launch intent.

    An outbox row alone is not proof that the scheduler subscriber handled the
    assignment. Reuse a matching event when it has no LaunchRequest so a
    shutdown between commit and delivery cannot lose work or create a second
    intent when the original event is later drained.
    """
    import json

    from agent_kanban_pm.events import EventType, event_bus
    from agent_kanban_pm.models import OutboxEvent, Project, TaskStatus

    async with async_session_maker() as db:
        launches = list((await db.execute(select(LaunchRequest))).scalars())
        known = {(row.task_id, row.agent_id, row.stage_id) for row in launches}
        used_event_ids = {row.event_id for row in launches}
        assignment_events = {}
        for event_id, payload in (
            await db.execute(select(OutboxEvent.id, OutboxEvent.payload).order_by(OutboxEvent.id.desc()))
        ).all():
            event = json.loads(payload)
            data = event.get("data", {})
            if event.get("event_type") != EventType.TASK_ASSIGNED.value or event_id in used_event_ids:
                continue
            key = (data.get("task_id"), data.get("entity_id"), data.get("stage_id"))
            assignment_events.setdefault(key, (event_id, event, data))
        rows = (
            await db.execute(
                select(Task, task_assignments.c.entity_id)
                .join(task_assignments, Task.id == task_assignments.c.task_id)
                .join(Project, Project.id == Task.project_id)
                .join(Stage, Stage.id == Task.stage_id)
                .where(
                    Project.path == workspace_path,
                    Task.status.in_([TaskStatus.PENDING, TaskStatus.IN_PROGRESS, TaskStatus.BLOCKED]),
                    Stage.workflow_key.in_(["to_do", "in_progress"]),
                )
            )
        ).all()
        for task, agent_id in rows:
            key = (task.id, agent_id, task.stage_id)
            if key in known:
                continue
            active = await db.scalar(
                select(AgentSession.id)
                .where(
                    AgentSession.task_id == task.id,
                    AgentSession.agent_id == agent_id,
                    AgentSession.ended_at.is_(None),
                )
                .limit(1)
            )
            if active:
                continue
            existing_event = assignment_events.get(key)
            if existing_event is None:
                # Older events may predate stage_id in their payload. They are
                # still reusable when task and assignee identify one intent.
                existing_event = next(
                    (value for event_key, value in assignment_events.items() if event_key[:2] == key[:2]), None
                )
            if existing_event:
                event_id, event, data = existing_event
                db.add(
                    LaunchRequest(
                        event_id=event_id,
                        actor_id=event.get("entity_id"),
                        task_id=task.id,
                        agent_id=agent_id,
                        role=data.get("role"),
                        stage_id=task.stage_id,
                        source_session_id=data.get("source_session_id"),
                        override_reason=data.get("override_reason"),
                    )
                )
            else:
                event_bus.enqueue(
                    db,
                    EventType.TASK_ASSIGNED.value,
                    {"task_id": task.id, "entity_id": agent_id, "stage_id": task.stage_id},
                    project_id=task.project_id,
                )
            known.add(key)
        await db.commit()
