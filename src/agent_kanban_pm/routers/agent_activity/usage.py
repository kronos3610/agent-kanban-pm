import asyncio
import json
import logging
from collections import Counter, defaultdict
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_kanban_pm.auth import get_current_entity
from agent_kanban_pm.db import async_session_maker, get_db
from agent_kanban_pm.models import (
    AgentSession,
    Entity,
    EntityType,
    QuotaSnapshot,
    UsageRecord,
)
from agent_kanban_pm.runtime.adapter_loader import RETIRED_CLIS
from agent_kanban_pm.runtime.model_catalog import catalog_snapshot, cli_catalog
from agent_kanban_pm.runtime.model_selection import model_id
from agent_kanban_pm.services import telemetry

logger = logging.getLogger(__name__)
router = APIRouter()


class UsageReport(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    mode: Literal["cumulative", "delta"] = "cumulative"
    event_id: str | None = Field(default=None, min_length=1, max_length=240, pattern=r"^[a-zA-Z0-9._:-]+$")
    model: str | None = Field(default=None, max_length=200)
    provider: str | None = Field(default=None, max_length=100)
    input_tokens: int | None = Field(default=None, ge=0, le=2**63 - 1)
    output_tokens: int | None = Field(default=None, ge=0, le=2**63 - 1)
    cache_read_tokens: int | None = Field(default=None, ge=0, le=2**63 - 1)
    cache_write_tokens: int | None = Field(default=None, ge=0, le=2**63 - 1)
    reasoning_tokens: int | None = Field(default=None, ge=0, le=2**63 - 1)
    cost_usd: float | None = Field(default=None, ge=0)
    cost_source: Literal["reported", "priced"] | None = None
    source: Literal["reported", "transcript", "db", "pane"] = "reported"
    external_session_id: str = Field(default="session", min_length=1, max_length=255)
    attribution: Literal["exact", "approximate"] = "exact"

    @model_validator(mode="after")
    def validate_event(self):
        if self.mode == "delta":
            if not self.event_id or self.source != "reported" or self.external_session_id != "session":
                raise ValueError("Delta reports require event_id and use the default source and session")
            if all(getattr(self, k) is None for k in (*telemetry.COUNTERS, "cost_usd")):
                raise ValueError("Delta must include a count or cost")
        elif self.event_id is not None:
            raise ValueError("event_id is only valid for delta reports")
        if (
            self.input_tokens is not None
            and (self.cache_read_tokens or 0) + (self.cache_write_tokens or 0) > self.input_tokens
        ):
            raise ValueError("Cache counts must be included in input_tokens")
        if self.output_tokens is not None and (self.reasoning_tokens or 0) > self.output_tokens:
            raise ValueError("Reasoning must be included in output_tokens")
        return self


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
    """Upsert cumulative counters or report one immutable delta per event ID."""
    current_entity = _require_authenticated(current_entity)
    agent_session = await db.get(AgentSession, session_id)
    if not agent_session:
        raise HTTPException(status_code=404, detail="Session not found")
    if current_entity.entity_type == EntityType.AGENT and current_entity.id != agent_session.agent_id:
        raise HTTPException(status_code=403, detail="Agents can only report their own usage")
    entity = await _agent(db, agent_session.agent_id)
    delta = report.mode == "delta"
    values = report.model_dump(exclude={"mode", "event_id", "source", "external_session_id"}, exclude_unset=not delta)
    if report.cost_usd is not None:
        values["cost_source"] = report.cost_source or "reported"
    try:
        record, changed = await telemetry.write_usage(
            db,
            session_id,
            entity.name,
            "delta" if delta else report.source,
            "event:" + report.event_id if delta else report.external_session_id,
            values,
        )
    except telemetry.UsageConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"id": record.id, "session_id": session_id, "captured_at": _dt(record.captured_at), "changed": changed}


@router.post("/quota", status_code=status.HTTP_201_CREATED)
async def report_agent_quota(
    report: QuotaReport,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    current_entity = _require_authenticated(current_entity)
    if report.cli.lower() in RETIRED_CLIS:
        raise HTTPException(status_code=404, detail="Agent not found")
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
    await telemetry.notify()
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
    deltas = [r for r in rows if r.source == "delta"]
    if deltas:
        return deltas
    with_tokens = [r for r in rows if r.input_tokens is not None or r.output_tokens is not None]
    candidates = with_tokens or rows
    priority = {"reported": 4, "db": 3, "transcript": 2, "pane": 1}
    best = max(
        candidates,
        key=lambda r: (r.source == "reported", r.attribution == "exact", priority.get(r.source, 0), r.id),
    )
    selected = [r for r in candidates if r.source == best.source]
    return [r for r in selected if r.external_session_id == "session"] or selected


@router.get("/usage")
async def get_agent_usage(
    project_id: int | None = None,
    task_id: int | None = None,
    agent_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    """Return authenticated, dashboard-ready per-agent token totals."""
    _require_authenticated(current_entity)
    filters = []
    if agent_id is not None:
        filters.append(UsageRecord.agent_id == agent_id)
    if project_id is not None:
        filters.append(UsageRecord.project_id == project_id)
    if task_id is not None:
        filters.append(UsageRecord.task_id == task_id)

    records = (await db.scalars(select(UsageRecord).where(*filters).order_by(UsageRecord.id))).all()
    session_query = select(
        Entity.name, AgentSession.model, AgentSession.resolved_model, AgentSession.observed_models
    ).join(AgentSession, AgentSession.agent_id == Entity.id)
    if agent_id is not None:
        session_query = session_query.where(AgentSession.agent_id == agent_id)
    if project_id is not None:
        session_query = session_query.where(AgentSession.project_id == project_id)
    if task_id is not None:
        session_query = session_query.where(AgentSession.task_id == task_id)
    counts = Counter()
    observed = defaultdict(set)
    requested = defaultdict(set)
    for cli, model, resolved, history in await db.execute(session_query):
        counts[cli] += 1
        observed[cli].update(m for value in [resolved, *(history or [])] if (m := model_id(value)))
        if not resolved and not history and model != cli + "-default" and (name := model_id(model)):
            requested[cli].add(name)
    from agent_kanban_pm.runtime.preferences import load_preferences
    from agent_kanban_pm.runtime.pricing import AS_OF, estimate

    configured: dict[str, set[str]] = {}
    role_models = defaultdict(set)
    routing: dict[str, list[dict]] = {}
    prefs = await asyncio.to_thread(load_preferences)
    if prefs:
        for role, assignment in prefs.get_role_assignments().items():
            for choice in [assignment, *assignment.fallbacks]:
                if choice.model != choice.agent + "-default" and (name := model_id(choice.model)):
                    role_models[choice.agent].add(name)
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

    identities = dict(
        (await db.execute(select(Entity.name, Entity.id).where(Entity.entity_type == EntityType.AGENT))).all()
    )
    if agent_id is not None:
        agent = await _agent(db, agent_id)
        configured.setdefault(agent.name, set())
    defaults, available = await asyncio.to_thread(catalog_snapshot, tuple(configured))

    def empty(cli, roles=()):
        return {
            "cli": cli,
            "agent_id": identities.get(cli),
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
            "models": observed[cli],
            "requested_models": sorted(requested[cli]),
            "configured_models": sorted(role_models[cli]),
            "default_model": defaults.get(cli),
            "available_models": available.get(cli, []),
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
            if name := model_id(row.model):
                item["models"].add(name)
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
                    request_input=inputs if row.source == "delta" else None,
                )
            costs.append((cost, row.cost_usd is not None and row.cost_source != "priced"))
        # A separately reported session charge takes precedence over estimates.
        charges = [
            r
            for r in rows
            if r.source == "reported"
            and r.external_session_id == "session"
            and r.cost_usd is not None
            and r.cost_source != "priced"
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
        if cli.lower() in RETIRED_CLIS or (agent_id is not None and cli != agent.name):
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


async def _agent(db, agent_id):
    agent = await db.get(Entity, agent_id)
    if not agent or agent.entity_type != EntityType.AGENT or agent.name.lower() in RETIRED_CLIS:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


async def _adapter(name):
    from agent_kanban_pm.runtime.adapter_loader import load_all_adapters

    return next((adapter for adapter in await asyncio.to_thread(load_all_adapters) if adapter.name == name), None)


@router.get("/{agent_id}/models")
async def agent_models(
    agent_id: int,
    project_id: int | None = None,
    task_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    """Distinguish model IDs observed in the selected scope from current local preferences."""
    rows = await get_agent_usage(project_id, task_id, agent_id, db, current_entity)
    row = rows[0]
    catalog = await asyncio.to_thread(cli_catalog, row["cli"])
    if catalog:
        row["available_models"] = catalog[0]["available_models"]
    adapter = await _adapter(row["cli"])
    declared = (
        sorted({m.id for m in adapter.models if model_id(m.id) and m.id != adapter.name + "-default"})
        if adapter
        else []
    )
    return {
        k: row[k]
        for k in (
            "agent_id",
            "cli",
            "models",
            "requested_models",
            "configured_models",
            "default_model",
            "available_models",
        )
    } | {"adapter_models": declared}


@router.get("/{agent_id}/capabilities")
async def agent_capabilities(
    agent_id: int, db: AsyncSession = Depends(get_db), current_entity: Entity = Depends(get_current_entity)
):
    """Describe the installed adapter without exposing command arguments or credentials."""
    from agent_kanban_pm.runtime.usage_collectors import collector_type

    _require_authenticated(current_entity)
    agent = await _agent(db, agent_id)
    adapter = await _adapter(agent.name)
    catalog = await asyncio.to_thread(cli_catalog, agent.name)
    return {
        "agent_id": agent_id,
        "cli": agent.name,
        "active": agent.is_active,
        "capabilities": adapter.capabilities if adapter else [],
        "roles": adapter.roles if adapter else [],
        "modes": adapter.modes if adapter else [],
        "model_selection": bool(catalog and catalog[0]["model_selection"]),
        "telemetry": {
            "report_modes": ["cumulative", "delta"],
            "local_collector": collector_type(agent.name),
            "native_quota": agent.name in ("codex", "antigravity", "agy"),
        },
    }


@router.get("/usage/stream")
async def stream_usage(
    project_id: int | None = None,
    task_id: int | None = None,
    agent_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    """Server-sent full snapshots. Reconnect to resume from the latest ledger state."""
    _require_authenticated(current_entity)
    if agent_id is not None:
        await _agent(db, agent_id)
    await db.close()

    async def snapshots():
        async with aclosing(telemetry.changes(project_id)) as updates:
            async for changed in updates:
                if not changed:
                    yield ": keepalive\n\n"
                    continue
                async with async_session_maker() as reader:
                    rows = await get_agent_usage(project_id, task_id, agent_id, reader, current_entity)
                yield f"event: usage\ndata: {json.dumps(rows)}\n\n"

    return StreamingResponse(
        snapshots(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    )


pricing_router = APIRouter(tags=["pricing"])


@pricing_router.get("/pricing")
async def pricing(current_entity: Entity = Depends(get_current_entity)):
    """Versioned USD rates used to estimate text API cost."""
    from agent_kanban_pm.runtime.pricing import AS_OF, RATES, rate_for

    _require_authenticated(current_entity)
    now = datetime.now(UTC)
    rates = {}
    for name in sorted(RATES):
        rate = rate_for(name, observed=now)
        entry = rate._asdict()
        for limit in (100000, 200000, 272000):
            long = rate_for(name, observed=now, request_input=limit + 1)
            if long != rate:
                entry.update(long_context_above=limit, long_context=long._asdict())
                break
        if rate.write is not None:
            entry["write_1h"] = rate.input * 2
        rates[name] = entry
    return {"as_of": AS_OF, "currency": "USD", "unit": "per_million_tokens", "rates": rates}
