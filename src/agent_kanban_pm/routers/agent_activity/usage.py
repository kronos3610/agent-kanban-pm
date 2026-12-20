import logging
from datetime import UTC, datetime, timedelta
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
from agent_kanban_pm.runtime.adapter_loader import RETIRED_CLIS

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
    stale = reset <= now if reset else row.observed_at.replace(tzinfo=None) < now - timedelta(minutes=15)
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
    return [_quota_payload(row) for row in rows if row.cli.lower() not in RETIRED_CLIS]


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
    if current_entity.entity_type == EntityType.AGENT and current_entity.id != agent_session.agent_id:
        raise HTTPException(status_code=403, detail="Agents can only report their own usage")
    entity = await db.get(Entity, agent_session.agent_id)
    record = await db.scalar(
        select(UsageRecord).where(
            UsageRecord.session_id == session_id,
            UsageRecord.source == report.source,
            UsageRecord.external_session_id == report.external_session_id,
        )
    )
    values = report.model_dump(exclude_unset=True)
    values.update(source=report.source, external_session_id=report.external_session_id)
    if report.cost_usd is not None:
        values["cost_source"] = report.cost_source or "reported"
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


def _preferred(rows):
    """Use one source per session. A session total supersedes that source's components."""
    with_tokens = [r for r in rows if r.input_tokens is not None or r.output_tokens is not None]
    candidates = with_tokens or rows
    priority = {"reported": 4, "db": 3, "transcript": 2, "pane": 1}
    best = max(candidates, key=lambda r: (r.attribution == "exact", priority.get(r.source, 0), r.id))
    selected = [r for r in candidates if r.source == best.source]
    return [r for r in selected if r.external_session_id == "session"] or selected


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

    records = (await db.scalars(select(UsageRecord).where(*filters).order_by(UsageRecord.id))).all()
    session_query = select(Entity.name, func.count(AgentSession.id)).join(
        AgentSession, AgentSession.agent_id == Entity.id
    )
    if project_id is not None:
        session_query = session_query.where(AgentSession.project_id == project_id)
    if task_id is not None:
        session_query = session_query.where(AgentSession.task_id == task_id)
    counts = dict((await db.execute(session_query.group_by(Entity.name))).all())
    from agent_kanban_pm.runtime.preferences import load_preferences
    from agent_kanban_pm.runtime.pricing import AS_OF, estimate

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
    for cli in counts:
        configured.setdefault(cli, set())
    for record in records:
        configured.setdefault(record.cli, set())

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
            "reported_cost_usd": None,
            "estimated_cost_usd": None,
            "pricing_as_of": AS_OF,
            "total_sessions": counts.get(cli, 0),
            "approximate_sessions": 0,
            "priced_sessions": 0,
            "token_sessions": 0,
            "partial_cost": False,
            "partial_tokens": False,
            "sources": set(),
            "known": set(),
            "tracked": False,
            "models": set(),
            "routing": routing.get(cli, []),
        }

    totals = {cli: empty(cli, roles) for cli, roles in configured.items()}
    grouped = {}
    for record in records:
        grouped.setdefault(record.session_id, []).append(record)
    for rows in grouped.values():
        item = totals[rows[0].cli]
        item["sessions"] += 1
        selected = _preferred(rows)
        if any(row.attribution != "exact" for row in selected):
            item["approximate_sessions"] += 1
        token_seen = False
        costs = []
        for row in selected:
            if row.role:
                item["roles"].add(row.role)
            if row.model:
                item["models"].add(row.model)
            item["sources"].add(row.source)
            inputs = row.input_tokens
            if row.cli == "claude" and row.source == "transcript" and inputs is not None:
                inputs += (row.cache_read_tokens or 0) + (row.cache_write_tokens or 0)
            if inputs is not None:
                item["known"].add("input_tokens")
            item["input_tokens"] += inputs or 0
            for field in ("output_tokens", "reasoning_tokens", "cache_read_tokens", "cache_write_tokens"):
                if getattr(row, field) is not None:
                    item["known"].add(field)
                item[field] += getattr(row, field) or 0
            token_seen |= inputs is not None or row.output_tokens is not None
            item["partial_tokens"] |= inputs is None or row.output_tokens is None
            cost = row.cost_usd
            if cost is None:
                cost = estimate(
                    row.model,
                    inputs,
                    row.output_tokens,
                    row.cache_read_tokens,
                    row.cache_write_tokens,
                    observed=row.captured_at,
                )
            costs.append((cost, row.cost_usd is not None and row.cost_source != "priced"))
        # A separately reported session charge takes precedence over estimates.
        charges = [
            r
            for r in rows
            if r.external_session_id == "session" and r.cost_usd is not None and r.cost_source != "priced"
        ]
        if charges:
            costs = [(charges[-1].cost_usd, True)]
        item["token_sessions"] += int(token_seen)
        item["tracked"] |= token_seen
        item["priced_sessions"] += int(any(c is not None for c, _ in costs))
        for cost, reported in costs:
            if cost is None:
                item["partial_cost"] = True
                continue
            key = "reported_cost_usd" if reported else "estimated_cost_usd"
            item[key] = (item[key] or 0) + cost
            item["cost_usd"] += cost

    quotas = {
        row["cli"]: row for row in await _latest_quota_payloads(db) if row["window"] == "primary" and not row["stale"]
    }
    result = []
    for cli in sorted(totals):
        if cli.lower() in RETIRED_CLIS:
            continue
        item = totals[cli]
        item["roles"] = sorted(item["roles"])
        item["models"] = sorted(item["models"])
        item["total_tokens"] = item["input_tokens"] + item["output_tokens"]
        known = item.pop("known")
        for field in ("input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens", "cache_write_tokens"):
            if field not in known:
                item[field] = None
        if not item["tracked"]:
            item["total_tokens"] = None
        item["sources"] = sorted(item["sources"])
        item["partial_cost"] |= item["priced_sessions"] < item["total_sessions"]
        item["partial_tokens"] |= item["token_sessions"] < item["total_sessions"]
        item["cost_usd"] = round(item["cost_usd"], 9) if item["priced_sessions"] else None
        item["cost_source"] = (
            ("mixed" if item["estimated_cost_usd"] is not None else "reported")
            if item["reported_cost_usd"] is not None
            else ("priced" if item["estimated_cost_usd"] is not None else None)
        )
        item["quota"] = quotas.get(cli)
        result.append(item)
    return result
