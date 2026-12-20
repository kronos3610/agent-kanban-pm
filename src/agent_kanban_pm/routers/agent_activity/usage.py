import logging
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_kanban_pm.auth import get_current_entity
from agent_kanban_pm.db import get_db
from agent_kanban_pm.models import (
    AgentSession,
    Entity,
    EntityType,
    QuotaSnapshot,
    UsageRecord,
)

logger = logging.getLogger(__name__)
router = APIRouter()


class UsageReport(BaseModel):
    model: str | None = None
    provider: str | None = None
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cache_read_tokens: int | None = Field(default=None, ge=0)
    cache_write_tokens: int | None = Field(default=None, ge=0)
    reasoning_tokens: int | None = Field(default=None, ge=0)
    cost_usd: float | None = Field(default=None, ge=0)
    cost_source: Literal["reported", "priced"] | None = None
    source: Literal["reported", "transcript", "db", "pane"] = "reported"
    external_session_id: str = Field(default="session", min_length=1, max_length=255)
    attribution: Literal["exact", "approximate"] = "exact"


class QuotaReport(BaseModel):
    cli: str = Field(min_length=1, max_length=100)
    plan_type: str | None = Field(default=None, max_length=100)
    window: str = Field(default="primary", min_length=1, max_length=50)
    used_percent: float = Field(ge=0, le=100)
    window_minutes: int | None = Field(default=None, ge=1)
    resets_at: datetime | None = None
    source: Literal["reported", "transcript", "db", "pane"] = "reported"


def _dt(value):
    return value.isoformat() if value else None


def _quota_payload(row: QuotaSnapshot) -> dict:
    now = datetime.now(UTC).replace(tzinfo=None)
    reset = row.resets_at
    if reset is not None and reset.tzinfo is not None:
        reset = reset.astimezone(UTC).replace(tzinfo=None)
    stale = reset is not None and reset <= now
    return {
        "id": row.id,
        "agent_id": row.agent_id,
        "cli": row.cli,
        "plan_type": row.plan_type,
        "window": row.window,
        "used_percent": row.used_percent,
        "remaining_percent": max(0.0, 100.0 - row.used_percent),
        "window_minutes": row.window_minutes,
        "resets_at": _dt(row.resets_at),
        "source": row.source,
        "observed_at": _dt(row.observed_at),
        "stale": stale,
    }


def _require_authenticated(entity: Entity | None) -> Entity:
    if not entity:
        raise HTTPException(status_code=401, detail="Authentication required")
    return entity


async def _latest_quota_payloads(db: AsyncSession) -> list[dict]:
    ranked = select(
        QuotaSnapshot,
        func.row_number()
        .over(
            partition_by=(QuotaSnapshot.cli, QuotaSnapshot.window),
            order_by=(desc(QuotaSnapshot.observed_at), desc(QuotaSnapshot.id)),
        )
        .label("rn"),
    ).subquery()
    rows = (
        (
            await db.execute(
                select(QuotaSnapshot)
                .join(ranked, QuotaSnapshot.id == ranked.c.id)
                .where(ranked.c.rn == 1)
                .order_by(QuotaSnapshot.cli, QuotaSnapshot.window)
            )
        )
        .scalars()
        .all()
    )
    return [_quota_payload(row) for row in rows]


@router.post("/sessions/{session_id}/usage")
async def report_session_usage(
    session_id: int,
    report: UsageReport,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    """Upsert cumulative counters so re-reporting never double-counts."""
    current_entity = _require_authenticated(current_entity)
    agent_session = await db.get(AgentSession, session_id)
    if not agent_session:
        raise HTTPException(status_code=404, detail="Session not found")
    entity = await db.get(Entity, agent_session.agent_id)
    record = await db.scalar(
        select(UsageRecord).where(
            UsageRecord.session_id == session_id,
            UsageRecord.source == report.source,
            UsageRecord.external_session_id == report.external_session_id,
        )
    )
    values = report.model_dump()
    if record is None:
        record = UsageRecord(
            session_id=session_id,
            task_id=agent_session.task_id,
            project_id=agent_session.project_id,
            agent_id=agent_session.agent_id,
            role=agent_session.assigned_role,
            cli=entity.name if entity else f"agent-{agent_session.agent_id}",
            **values,
        )
        db.add(record)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            agent_session = await db.get(AgentSession, session_id)
            record = await db.scalar(
                select(UsageRecord).where(
                    UsageRecord.session_id == session_id,
                    UsageRecord.source == report.source,
                    UsageRecord.external_session_id == report.external_session_id,
                )
            )
            if record is None:
                raise
            for key, value in values.items():
                setattr(record, key, value)
            record.captured_at = datetime.now(UTC)
    else:
        for key, value in values.items():
            setattr(record, key, value)
        record.captured_at = datetime.now(UTC)
    if report.model and agent_session is not None:
        agent_session.resolved_model = report.model
    await db.commit()
    await db.refresh(record)
    return {"id": record.id, "session_id": session_id, "captured_at": _dt(record.captured_at)}


@router.post("/quota", status_code=status.HTTP_201_CREATED)
async def report_agent_quota(
    report: QuotaReport,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    current_entity = _require_authenticated(current_entity)
    if current_entity.entity_type == EntityType.AGENT and current_entity.name != report.cli:
        raise HTTPException(status_code=403, detail="Agents can only report their own quota")
    agent = await db.scalar(
        select(Entity).where(
            Entity.entity_type == EntityType.AGENT,
            Entity.name == report.cli,
        )
    )
    snapshot = QuotaSnapshot(
        agent_id=agent.id if agent else None,
        **report.model_dump(),
        observed_at=datetime.now(UTC),
    )
    db.add(snapshot)
    await db.commit()
    await db.refresh(snapshot)
    return _quota_payload(snapshot)


@router.get("/quota")
async def get_agent_quota(
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    _require_authenticated(current_entity)
    return await _latest_quota_payloads(db)


@router.get("/usage")
async def get_agent_usage(
    project_id: int | None = None,
    task_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    """Return authenticated, dashboard-ready per-agent token totals."""
    _require_authenticated(current_entity)
    filters = []
    if project_id is not None:
        filters.append(UsageRecord.project_id == project_id)
    if task_id is not None:
        filters.append(UsageRecord.task_id == task_id)

    agg_rows = (
        await db.execute(
            select(
                UsageRecord.cli,
                func.count(func.distinct(UsageRecord.session_id)).label("sessions"),
                func.sum(func.coalesce(UsageRecord.input_tokens, 0)).label("input_tokens"),
                func.sum(func.coalesce(UsageRecord.output_tokens, 0)).label("output_tokens"),
                func.sum(func.coalesce(UsageRecord.cache_read_tokens, 0)).label("cache_read_tokens"),
                func.sum(func.coalesce(UsageRecord.cache_write_tokens, 0)).label("cache_write_tokens"),
                func.sum(func.coalesce(UsageRecord.reasoning_tokens, 0)).label("reasoning_tokens"),
                func.count(UsageRecord.input_tokens).label("c_in"),
                func.count(UsageRecord.output_tokens).label("c_out"),
                func.count(UsageRecord.cache_read_tokens).label("c_cr"),
                func.count(UsageRecord.cache_write_tokens).label("c_cw"),
                func.count(UsageRecord.reasoning_tokens).label("c_rs"),
                func.sum(func.coalesce(UsageRecord.cost_usd, 0.0)).label("cost_usd"),
                func.count(UsageRecord.cost_usd).label("has_cost"),
            )
            .where(*filters)
            .group_by(UsageRecord.cli)
        )
    ).all()
    meta_rows = (
        await db.execute(select(UsageRecord.cli, UsageRecord.role, UsageRecord.model).where(*filters).distinct())
    ).all()

    from agent_kanban_pm.runtime.preferences import load_preferences

    configured: dict[str, set[str]] = {}
    routing: dict[str, list[dict]] = {}
    prefs = load_preferences()
    if prefs:
        for role, assignment in prefs.get_role_assignments().items():
            configured.setdefault(assignment.agent, set()).add(role)
            candidates = [assignment.agent] + [item.agent for item in assignment.fallbacks]
            if assignment.fallbacks:
                for priority, cli in enumerate(candidates):
                    routing.setdefault(cli, []).append(
                        {
                            "role": role,
                            "strategy": assignment.routing.strategy,
                            "priority": priority,
                            "primary": priority == 0,
                        }
                    )
            for fallback in assignment.fallbacks:
                configured.setdefault(fallback.agent, set()).add(role)
    for row in agg_rows:
        configured.setdefault(row.cli, set())

    def empty(cli, roles=()):
        return {
            "cli": cli,
            "roles": set(roles),
            "sessions": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "reasoning_tokens": 0,
            "cost_usd": 0.0,
            "has_cost": False,
            "tracked": False,
            "models": set(),
            "routing": routing.get(cli, []),
        }

    totals = {cli: empty(cli, roles) for cli, roles in configured.items()}
    for row in agg_rows:
        item = totals.setdefault(row.cli, empty(row.cli))
        item["sessions"] = int(row.sessions or 0)
        item["input_tokens"] = int(row.input_tokens or 0)
        item["output_tokens"] = int(row.output_tokens or 0)
        item["cache_read_tokens"] = int(row.cache_read_tokens or 0)
        item["cache_write_tokens"] = int(row.cache_write_tokens or 0)
        item["reasoning_tokens"] = int(row.reasoning_tokens or 0)
        item["tracked"] = any((row.c_in, row.c_out, row.c_cr, row.c_cw, row.c_rs))
        item["cost_usd"] = float(row.cost_usd or 0.0)
        item["has_cost"] = bool(row.has_cost)
    for cli, role, model in meta_rows:
        item = totals.setdefault(cli, empty(cli))
        if role:
            item["roles"].add(role)
        if model:
            item["models"].add(model)

    quotas = {
        row["cli"]: row for row in await _latest_quota_payloads(db) if row["window"] == "primary" and not row["stale"]
    }
    result = []
    for cli in sorted(totals):
        item = totals[cli]
        item["roles"] = sorted(item["roles"])
        item["models"] = sorted(item["models"])
        item["total_tokens"] = item["input_tokens"] + item["output_tokens"] + item["reasoning_tokens"]
        item["cost_usd"] = round(item["cost_usd"], 6) if item.pop("has_cost") else None
        item["quota"] = quotas.get(cli)
        result.append(item)
    return result
