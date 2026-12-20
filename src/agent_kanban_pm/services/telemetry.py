"""Single writer for local observations and agent reports, with post-commit updates."""

import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy import or_, select, update

from agent_kanban_pm.models import AgentSession, QuotaSnapshot, UsageRecord
from agent_kanban_pm.runtime.model_selection import model_id
from agent_kanban_pm.ws import manager

logger = logging.getLogger(__name__)
COUNTERS = ("input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens", "cache_write_tokens")
_subscribers: dict[asyncio.Event, int | None] = {}


class UsageConflictError(ValueError):
    """A report would duplicate, overwrite or roll back another measurement."""


async def notify(project_id=None, session_id=None):
    """Coalesce updates for slow streams. Clients always reload committed state."""
    for signal, scope in tuple(_subscribers.items()):
        if project_id is None or scope is None or scope == project_id:
            signal.set()
    payload = {"event_type": "agent_usage_updated", "project_id": project_id, "data": {"session_id": session_id}}
    try:
        async with asyncio.timeout(2):
            if project_id is None:
                await manager.broadcast_to_all(payload)
            else:
                await manager.broadcast_to_project(payload, project_id)
    except Exception:
        logger.warning("Live usage notification failed; clients reconcile on refresh")


async def changes(project_id):
    """Send an initial snapshot on every connection. Never keep a DB transaction open."""
    signal = asyncio.Event()
    _subscribers[signal] = project_id
    try:
        yield True
        while True:
            try:
                await asyncio.wait_for(signal.wait(), timeout=15)
            except TimeoutError:
                yield False
            else:
                signal.clear()
                yield True
    finally:
        _subscribers.pop(signal, None)


async def write_usage(db, sid, cli, source, external_id, values, *, models=(), quotas=(), local=False):  # noqa: PLR0913
    """Serialize by session on SQLite and PostgreSQL before checking report identity."""
    await db.execute(update(AgentSession).where(AgentSession.id == sid).values(last_seen_at=AgentSession.last_seen_at))
    session = await db.get(AgentSession, sid, populate_existing=True)
    if not session:
        raise UsageConflictError("Session no longer exists")
    if local:
        # A CLI session belongs to a single task. Never rebind based on timestamps.
        other = await db.scalar(
            select(UsageRecord.id)
            .where(
                UsageRecord.cli == cli,
                UsageRecord.source == source,
                or_(UsageRecord.session_id == sid, UsageRecord.external_session_id == external_id),
                or_(UsageRecord.session_id != sid, UsageRecord.external_session_id != external_id),
            )
            .limit(1)
        )
        if other:
            return None, False
    if source in ("reported", "delta"):
        opposite = "reported" if source == "delta" else "delta"
        if await db.scalar(
            select(UsageRecord.id).where(UsageRecord.session_id == sid, UsageRecord.source == opposite).limit(1)
        ):
            raise UsageConflictError("Use one reporting mode per session")
    record = await db.scalar(
        select(UsageRecord).where(
            UsageRecord.session_id == sid, UsageRecord.source == source, UsageRecord.external_session_id == external_id
        )
    )
    if record and source == "delta":
        if any(getattr(record, k) != v for k, v in values.items()):
            raise UsageConflictError("Event ID already used with different telemetry")
        return record, False
    if record and any((values[k] or 0) < (getattr(record, k) or 0) for k in COUNTERS if k in values):
        if local:
            return record, False
        raise UsageConflictError("Cumulative token counts cannot decrease")
    if not local:
        counters = {k: values.get(k, getattr(record, k, None)) for k in COUNTERS}
        if (
            counters["input_tokens"] is not None
            and (counters["cache_read_tokens"] or 0) + (counters["cache_write_tokens"] or 0) > counters["input_tokens"]
        ):
            raise UsageConflictError("Cache counts exceed cumulative input")
        if counters["output_tokens"] is not None and (counters["reasoning_tokens"] or 0) > counters["output_tokens"]:
            raise UsageConflictError("Reasoning count exceeds cumulative output")
    if not record:
        record = UsageRecord(
            session_id=sid,
            task_id=session.task_id,
            project_id=session.project_id,
            agent_id=session.agent_id,
            role=session.assigned_role,
            cli=cli,
            source=source,
            external_session_id=external_id,
        )
        db.add(record)
    if (
        local
        and record.cost_source == "reported"
        and (values.get("cost_source") == "priced" or values.get("cost_usd") is None)
    ):
        values.pop("cost_usd", None)
        values.pop("cost_source", None)
    for k, v in values.items():
        setattr(record, k, v)
    names = {name for m in [*models, values.get("model"), session.resolved_model] if (name := model_id(m))}
    if names:
        session.observed_models = sorted(names.union(session.observed_models or []))
        session.resolved_model = session.observed_models[0] if len(session.observed_models) == 1 else None
    changed = record in db.new or db.is_modified(record) or db.is_modified(session)
    if changed:
        record.captured_at = datetime.now(UTC)
    quota_changed = False
    for quota in quotas:
        latest = await db.scalar(
            select(QuotaSnapshot.observed_at)
            .where(QuotaSnapshot.cli == cli, QuotaSnapshot.window == quota["window"])
            .order_by(QuotaSnapshot.observed_at.desc())
            .limit(1)
        )
        if latest and latest >= quota["observed_at"]:
            continue
        db.add(QuotaSnapshot(agent_id=session.agent_id, cli=cli, source=source, **quota))
        quota_changed = True
    await db.commit()
    if changed or quota_changed:
        await notify(None if quota_changed else session.project_id, sid)
    return record, changed
