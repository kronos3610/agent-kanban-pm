"""Search existing domain history and structured server events on a common timeline."""

import asyncio
import json
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import Integer, String, case, cast, func, literal, select, union_all

from agent_kanban_pm.auth import get_current_entity
from agent_kanban_pm.db import async_session_maker, get_db
from agent_kanban_pm.models import (
    AgentActivity,
    AgentApproval,
    AgentCheckpoint,
    AgentSession,
    Entity,
    EntityType,
    OrchestrationDecision,
    Project,
    ServerLog,
    Task,
    TaskLog,
)
from agent_kanban_pm.routers.ui._common import templates
from agent_kanban_pm.runtime import wakeups
from agent_kanban_pm.runtime.concurrency import stats
from agent_kanban_pm.runtime.transcripts import FILE_NAME, archive_dir, redact
from agent_kanban_pm.services.observability import archives, retention_days

router = APIRouter()
PRIVATE = {"Cache-Control": "private, no-store"}


async def human(response: Response, actor: Entity = Depends(get_current_entity), db=Depends(get_db)):
    if actor.entity_type != EntityType.HUMAN:
        raise HTTPException(403, "Log access requires a human operator")
    response.headers.update(PRIVATE)
    await db.close()


@router.get("/ui/logs", include_in_schema=False)
async def page(request: Request):
    return templates.TemplateResponse(request, "logs.html", {"request": request}, headers=PRIVATE)


def timeline():
    def row(source, model, stamp, message, kind, project=None, task=None, agent=None, session=None, level=None):  # noqa: PLR0913, PLR0917
        def number(value):
            return literal(None, Integer) if value is None else value

        return select(
            literal(source).label("source"),
            model.id.label("id"),
            stamp.label("time"),
            message.label("message"),
            cast(kind, String).label("kind"),
            number(project).label("project_id"),
            number(task).label("task_id"),
            number(agent).label("agent_id"),
            number(session).label("session_id"),
            (literal("info") if level is None else level).label("severity"),
        )

    a = AgentActivity
    p = AgentApproval
    c = AgentCheckpoint
    d = OrchestrationDecision
    t = TaskLog
    s = ServerLog
    return union_all(
        row("server", s, s.created_at, s.message, s.logger, level=s.severity),
        row(
            "agent",
            a,
            a.created_at,
            a.message,
            a.activity_type,
            a.project_id,
            a.task_id,
            a.agent_id,
            a.session_id,
            case((cast(a.activity_type, String) == "ERROR", "error"), else_="info"),
        ),
        row(
            "task",
            t,
            t.created_at,
            t.message,
            t.log_type,
            Task.project_id,
            t.task_id,
            level=case((func.lower(t.log_type).in_(["error", "warning"]), func.lower(t.log_type)), else_="info"),
        )
        .select_from(t)
        .join(Task, Task.id == t.task_id),
        row(
            "approval",
            p,
            p.requested_at,
            func.concat_ws(" · ", p.title, p.message),
            literal("requested"),
            p.project_id,
            p.task_id,
            p.agent_id,
            p.session_id,
        ),
        row(
            "approval",
            p,
            p.resolved_at,
            func.concat_ws(" · ", p.title, p.response_message),
            p.status,
            p.project_id,
            p.task_id,
            p.agent_id,
            p.session_id,
            case((cast(p.status, String).in_(["REJECTED", "EXPIRED"]), "warning"), else_="info"),
        ).where(p.resolved_at.is_not(None)),
        row("decision", d, d.created_at, d.rationale, d.decision_type, d.project_id, agent=d.manager_agent_id),
        row(
            "checkpoint",
            c,
            c.updated_at,
            c.summary,
            literal("checkpoint"),
            c.project_id,
            c.task_id,
            c.agent_id,
            c.session_id,
        ),
    ).subquery()


def filters(  # noqa: PLR0913, PLR0917
    q: str = Query("", max_length=200),
    source: Literal["server", "agent", "task", "approval", "decision", "checkpoint"] | None = None,
    severity: Literal["info", "warning", "error", "critical"] | None = None,
    project_id: int | None = None,
    task_id: int | None = None,
    agent_id: int | None = None,
    session_id: int | None = None,
    model: str = Query("", max_length=200),
    since: datetime | None = None,
    until: datetime | None = None,
):
    logs = timeline()
    fields = logs.c
    s = AgentSession
    query = (
        select(
            logs,
            Entity.name.label("agent"),
            Project.name.label("project"),
            s.observed_models,
            s.resolved_model,
            s.model.label("requested_model"),
        )
        .select_from(logs)
        .outerjoin(Entity, Entity.id == fields.agent_id)
        .outerjoin(Project, Project.id == fields.project_id)
        .outerjoin(s, s.id == fields.session_id)
    )
    for key, value in (
        ("source", source),
        ("severity", severity),
        ("project_id", project_id),
        ("task_id", task_id),
        ("agent_id", agent_id),
        ("session_id", session_id),
    ):
        if value is not None:
            query = query.where(fields[key] == value)
    if since:
        query = query.where(fields.time >= since)
    if until:
        query = query.where(fields.time <= until)
    if q.strip():
        query = query.where(
            func.concat_ws(" ", fields.message, fields.kind, Entity.name, Project.name).icontains(
                q.strip(), autoescape=True
            )
        )
    if model.strip():
        query = query.where(
            func.concat_ws(" ", s.model, s.resolved_model, cast(s.observed_models, String)).icontains(
                model.strip(), autoescape=True
            )
        )
    return query.order_by(fields.time.desc().nullslast(), fields.source, fields.id.desc(), fields.kind)


async def read(query, offset, limit):
    async with async_session_maker() as db:
        rows = (await db.execute(query.limit(limit).offset(offset))).mappings().all()
    return await asyncio.to_thread(lambda: [serialize(row) for row in rows])


def serialize(row):
    item = dict(row)
    item["time"] = item["time"].isoformat() if item["time"] else None
    for k, v in item.items():
        if isinstance(v, str):
            item[k] = redact(v)
    item["observed_models"] = [redact(x) for x in (item["observed_models"] or []) if isinstance(x, str)]
    return item


@router.get("/logs", dependencies=[Depends(human)])
async def logs(query=Depends(filters), offset: int = Query(0, ge=0), limit: int = Query(75, ge=1, le=200)):
    rows = await read(query, offset, limit + 1)
    return {"items": rows[:limit], "more": len(rows) > limit, "retention": retention_days()}


@router.get("/logs/stream", dependencies=[Depends(human)])
async def stream(query=Depends(filters)):
    async def snapshots():
        previous = None
        while True:
            ticket = wakeups.signal("kanban_logs")
            payload = await asyncio.to_thread(json.dumps, await logs(query, 0, 75), ensure_ascii=False)
            if payload != previous:
                yield f"data: {payload}\n\n"
                previous = payload
            else:
                yield ": heartbeat\n\n"
            await wakeups.wait(ticket, 15 if stats["listener_connected"] else 3)
            await asyncio.sleep(0.25)

    return StreamingResponse(
        snapshots(), media_type="text/event-stream", headers={**PRIVATE, "X-Accel-Buffering": "no"}
    )


@router.get("/logs/export", dependencies=[Depends(human)])
async def export(query=Depends(filters)):
    async def generate():
        async with async_session_maker() as db:
            cursor = await db.stream(query.execution_options(yield_per=250))
            async for batch in cursor.mappings().partitions(100):
                yield await asyncio.to_thread(_encode_batch, batch)

    return StreamingResponse(
        generate(),
        media_type="application/x-ndjson",
        headers={**PRIVATE, "Content-Disposition": 'attachment; filename="kanban-logs.ndjson"'},
    )


@router.get("/logs/transcripts", dependencies=[Depends(human)])
def transcripts(session_id: int | None = None):
    entries = []
    for path in archives():
        if session_id is not None and not path.name.startswith(f"session-{session_id}-"):
            continue
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        entries.append(
            {
                "name": path.name,
                "size": stat.st_size,
                "updated": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
            }
        )
    return sorted(entries, key=lambda entry: entry["updated"], reverse=True)


@router.get("/logs/transcripts/{name}", dependencies=[Depends(human)])
def transcript(name: str):
    path = archive_dir() / name
    if not FILE_NAME.fullmatch(name) or path.is_symlink() or not path.is_file():
        raise HTTPException(404, "Transcript not found")
    return FileResponse(path, filename=name, media_type="application/gzip", headers=PRIVATE)


@router.get("/logs/options", dependencies=[Depends(human)])
async def options():
    async with async_session_maker() as db:
        projects = (await db.execute(select(Project.id, Project.name).order_by(Project.name))).all()
        agents = (
            await db.execute(
                select(Entity.id, Entity.name).where(Entity.entity_type == EntityType.AGENT).order_by(Entity.name)
            )
        ).all()
        return {"project_id": [[i, redact(n)] for i, n in projects], "agent_id": [[i, redact(n)] for i, n in agents]}


def _encode_batch(batch):
    return "".join(json.dumps(serialize(row), ensure_ascii=False) + "\n" for row in batch)


@router.get("/logs/runtime", dependencies=[Depends(human)])
async def runtime_stats():
    return dict(stats)
