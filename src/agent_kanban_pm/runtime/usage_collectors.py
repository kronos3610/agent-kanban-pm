"""Defensive, numeric-only usage collection from local CLI telemetry.

Collectors never persist prompts, responses, tool inputs, or source content.
Unknown and changed log shapes produce no record instead of a false zero.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import or_, select, update

from agent_kanban_pm.db import async_session_maker
from agent_kanban_pm.models import AgentSession, Entity, QuotaSnapshot, UsageRecord
from agent_kanban_pm.runtime import native_usage
from agent_kanban_pm.runtime.adapter_loader import RETIRED_CLIS
from agent_kanban_pm.runtime.pricing import estimate

logger = logging.getLogger(__name__)


@dataclass
class CollectedUsage:
    source: str
    external_session_id: str
    model: str | None = None
    cost_usd: float | None = None
    cost_source: str | None = None
    attribution: str = "approximate"
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None
    quotas: list[dict] = field(default_factory=list)


def _number(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and 0 <= value < 2**63 and math.isfinite(value):
        return int(value)
    return None


def _parse_reset(value) -> datetime | None:
    if isinstance(value, (int, float)):
        # Some CLIs report seconds, others milliseconds.
        if value > 10_000_000_000:
            value /= 1000
        try:
            return datetime.fromtimestamp(value, UTC).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).astimezone(UTC).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _in_window(event, start, end):
    stamp = _parse_reset(event.get("timestamp"))
    return stamp is None or start.replace(tzinfo=None) - timedelta(seconds=1) <= stamp <= end.replace(
        tzinfo=None
    ) + timedelta(seconds=5)


def _recent_files(root: Path, pattern: str, started_at: datetime, ended_at: datetime) -> list[Path]:
    if not root.exists():
        return []
    start = started_at.replace(tzinfo=UTC).timestamp() - 1
    end = ended_at.replace(tzinfo=UTC).timestamp() + 30
    candidates = []
    try:
        for path in root.glob(pattern):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if start <= mtime <= end:
                candidates.append((mtime, path))
    except OSError:
        return []
    return [path for _mtime, path in sorted(candidates, reverse=True)[:200]]


def _collect_codex(
    workspace: str,
    started_at: datetime,
    ended_at: datetime,
    *,
    excluded_ids: set[str] | None = None,
    binding: str | None = None,
) -> CollectedUsage | None:
    files = _recent_files(
        Path(os.getenv("CODEX_HOME", Path.home() / ".codex")) / "sessions", "**/rollout-*.jsonl", started_at, ended_at
    )
    found = None
    for path in files:
        matched = False
        external_id = path.stem
        models = set()
        bound = False
        turn_model = None
        price = 0.0
        totals = None
        quotas: list[dict] = []
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for raw in handle:
                    try:
                        event = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    payload = event.get("payload") if isinstance(event, dict) else None
                    if not isinstance(payload, dict):
                        continue
                    if binding and payload.get("type") == "user_message" and binding in str(payload.get("message", "")):
                        bound = True
                    if event.get("type") == "session_meta":
                        if not binding and not _in_window(event, started_at, ended_at):
                            break
                        if payload.get("cwd") != workspace:
                            break
                        candidate_id = str(payload.get("id") or external_id)
                        if excluded_ids and candidate_id in excluded_ids:
                            matched = False
                            break
                        matched = True
                        external_id = candidate_id
                    elif matched and event.get("type") == "turn_context" and payload.get("model"):
                        turn_model = str(payload["model"])
                        models.add(turn_model)
                    elif matched and payload.get("type") == "token_count":
                        info = payload.get("info") or {}
                        if not isinstance(info, dict):
                            continue
                        candidate = info.get("total_token_usage")
                        if isinstance(candidate, dict) and candidate != totals:
                            turn = info.get("last_token_usage")
                            if not isinstance(turn, dict) or not all(
                                _number(turn.get(k)) is not None
                                and _number(candidate.get(k)) == turn[k] + (_number((totals or {}).get(k)) or 0)
                                for k in ("input_tokens", "output_tokens")
                            ):
                                price = None
                            elif price is not None:
                                cost = estimate(
                                    turn_model,
                                    turn["input_tokens"],
                                    turn["output_tokens"],
                                    _number(turn.get("cached_input_tokens")),
                                    request_input=turn["input_tokens"],
                                )
                                price = price + cost if cost is not None else None
                            totals = candidate
                        rate_limits = payload.get("rate_limits") or info.get("rate_limits") or {}
                        if isinstance(rate_limits, dict) and rate_limits:
                            quotas = []
                            observed = _parse_reset(event.get("timestamp")) or datetime.fromtimestamp(
                                path.stat().st_mtime, UTC
                            ).replace(tzinfo=None)
                            for window, value in rate_limits.items():
                                if not isinstance(value, dict) or not isinstance(
                                    value.get("used_percent"), (int, float)
                                ):
                                    continue
                                if not 0 <= value["used_percent"] <= 100:
                                    continue
                                quotas.append(
                                    {
                                        "observed_at": observed,
                                        "window": str(window),
                                        "used_percent": float(value["used_percent"]),
                                        "window_minutes": _number(value.get("window_minutes")),
                                        "resets_at": _parse_reset(value.get("resets_at")),
                                        "plan_type": rate_limits.get("plan_type")
                                        or payload.get("plan_type")
                                        or info.get("plan_type"),
                                    }
                                )
        except OSError:
            continue
        if (
            matched
            and (not binding or bound)
            and isinstance(totals, dict)
            and any(_number(totals.get(k)) is not None for k in ("input_tokens", "output_tokens"))
        ):
            if found:
                return None  # Multiple plausible sessions, never pick the newest.
            found = CollectedUsage(
                attribution="exact" if binding else "approximate",
                cost_usd=price,
                cost_source="priced" if price is not None else None,
                source="transcript",
                external_session_id=external_id,
                model=next(iter(models)) if len(models) == 1 else None,
                input_tokens=_number(totals.get("input_tokens")),
                output_tokens=_number(totals.get("output_tokens")),
                cache_read_tokens=_number(totals.get("cached_input_tokens")),
                reasoning_tokens=_number(totals.get("reasoning_output_tokens")),
                quotas=quotas,
            )
    return found


def _collect_claude(
    workspace: str,
    started_at: datetime,
    ended_at: datetime,
    *,
    excluded_ids: set[str] | None = None,
    binding: str | None = None,
) -> CollectedUsage | None:
    files = _recent_files(
        Path(os.getenv("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "projects", "**/*.jsonl", started_at, ended_at
    )
    found = None
    for path in files:
        matched = False
        external_id = path.stem
        models = set()
        seen = set()
        totals = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        observations = 0
        price = 0.0
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for raw in handle:
                    try:
                        event = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(event, dict) or event.get("cwd") != workspace:
                        continue
                    if not binding and not _in_window(event, started_at, ended_at):
                        matched = False
                        break
                    candidate_id = str(event.get("sessionId") or event.get("session_id") or external_id)
                    if excluded_ids and candidate_id in excluded_ids:
                        matched = False
                        break
                    matched = True
                    external_id = candidate_id
                    if binding and binding != candidate_id:
                        break
                    if event.get("type") != "assistant":
                        continue
                    message = event.get("message") or {}
                    usage = message.get("usage") if isinstance(message, dict) else None
                    if not isinstance(usage, dict) or message.get("model") == "<synthetic>":
                        continue
                    if not any(_number(usage.get(k)) is not None for k in ("input_tokens", "output_tokens")):
                        continue
                    if message.get("id"):
                        if message["id"] in seen:
                            continue
                        seen.add(message["id"])
                    observations += 1
                    if message.get("model"):
                        models.add(str(message["model"]))
                    reads = _number(usage.get("cache_read_input_tokens")) or 0
                    writes = _number(usage.get("cache_creation_input_tokens")) or 0
                    hour_writes = _number((usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens")) or 0
                    count = (_number(usage.get("input_tokens")) or 0) + reads + writes
                    cost = estimate(
                        message.get("model"),
                        count,
                        _number(usage.get("output_tokens")),
                        reads,
                        writes,
                        hour_writes=hour_writes,
                    )
                    price = price + cost if price is not None and cost is not None else None
                    totals["input"] += _number(usage.get("input_tokens")) or 0
                    totals["output"] += _number(usage.get("output_tokens")) or 0
                    totals["cache_read"] += _number(usage.get("cache_read_input_tokens")) or 0
                    totals["cache_write"] += _number(usage.get("cache_creation_input_tokens")) or 0
        except OSError:
            continue
        if matched and observations:
            if found:
                return None  # Multiple plausible sessions, never pick the newest.
            found = CollectedUsage(
                attribution="exact" if binding else "approximate",
                source="transcript",
                external_session_id=external_id,
                model=next(iter(models)) if len(models) == 1 else None,
                cost_usd=price,
                cost_source="priced" if price is not None else None,
                input_tokens=totals["input"],
                output_tokens=totals["output"],
                cache_read_tokens=totals["cache_read"],
                cache_write_tokens=totals["cache_write"],
            )
    return found


_READERS = {
    "opencode": native_usage.opencode,
    "antigravity": native_usage.antigravity,
    "agy": native_usage.antigravity,
    "copilot": native_usage.copilot,
    "goose": native_usage.goose,
    "crush": native_usage.crush,
}


def _collect(cli, workspace, started_at, ended_at, *, excluded_ids=None, binding=None):
    if cli in ("codex", "claude"):
        reader = _collect_codex if cli == "codex" else _collect_claude
        return reader(workspace, started_at, ended_at, excluded_ids=excluded_ids, binding=binding)
    if cli not in _READERS or not workspace:
        return None
    try:
        matches = [
            (cid, values)
            for cid, values in _READERS[cli](workspace, started_at, ended_at)
            if cid not in (excluded_ids or ())
        ]
    except (OSError, sqlite3.Error):
        return None
    if len(matches) != 1:
        return None
    cid, values = matches[0]
    return CollectedUsage("transcript" if cli == "copilot" else "db", cid, **values)


def _binding(cli, spec):
    args = json.loads(spec or "{}").get("args", [])
    if cli == "claude" and "--session-id" in args:
        return args[args.index("--session-id") + 1]
    if cli == "codex":
        for arg in args:
            if match := re.search(r"Kanban usage ID: [0-9a-f-]{36}\s*$", arg):
                return match[0].strip()
    return None


async def _snapshot(db, session, cli, end):
    from agent_kanban_pm.models import AgentActivity

    binding = _binding(cli, session.launch_spec_json)
    if cli not in (*_READERS, "codex", "claude"):
        chunks = await db.scalars(
            select(AgentActivity.message)
            .where(AgentActivity.session_id == session.id, AgentActivity.source == "tmux_pane")
            .order_by(AgentActivity.id.desc())
            .limit(10)
        )
        values = native_usage.pane_usage(
            cli, (line.strip() for chunk in chunks for line in reversed(chunk.splitlines()))
        )
        return CollectedUsage("pane", f"pane-{session.id}", **values) if values else None
    if not binding:
        overlap = await db.scalar(
            select(AgentSession.id)
            .where(
                AgentSession.id != session.id,
                AgentSession.agent_id == session.agent_id,
                AgentSession.workspace_path == session.workspace_path,
                AgentSession.started_at <= end,
                or_(AgentSession.ended_at.is_(None), AgentSession.ended_at >= session.started_at),
            )
            .limit(1)
        )
        if overlap:
            return None
    db.expunge(session)
    await db.close()  # Do not hold a read transaction while scanning the filesystem.
    return await asyncio.to_thread(_collect, cli, session.workspace_path, session.started_at, end, binding=binding)


async def _persist(db, sid, cli, snapshot):
    # Serialize claims before checking whether another task already owns the CLI session.
    await db.execute(update(AgentSession).where(AgentSession.id == sid).values(last_seen_at=AgentSession.last_seen_at))
    session = await db.get(AgentSession, sid)
    if not session:
        return
    rows = (
        await db.scalars(
            select(UsageRecord).where(
                UsageRecord.cli == cli,
                UsageRecord.source == snapshot.source,
                or_(UsageRecord.session_id == sid, UsageRecord.external_session_id == snapshot.external_session_id),
            )
        )
    ).all()
    if any(row.session_id != sid or row.external_session_id != snapshot.external_session_id for row in rows):
        return
    record = (
        rows[0]
        if rows
        else UsageRecord(
            session_id=sid,
            task_id=session.task_id,
            project_id=session.project_id,
            agent_id=session.agent_id,
            role=session.assigned_role,
            cli=cli,
            source=snapshot.source,
            external_session_id=snapshot.external_session_id,
        )
    )
    if rows and any(
        (getattr(record, key) or 0) > (getattr(snapshot, key) or 0) for key in ("input_tokens", "output_tokens")
    ):
        return
    if (
        rows
        and record.cost_source == "reported"
        and record.cost_usd is not None
        and (snapshot.cost_source == "priced" or snapshot.cost_usd is None)
    ):
        snapshot.cost_usd = record.cost_usd
        snapshot.cost_source = "reported"
    for key in (
        "model",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "attribution",
        "cost_usd",
    ):
        setattr(record, key, getattr(snapshot, key))
    record.cost_source = (snapshot.cost_source or "reported") if record.cost_usd is not None else None
    record.captured_at = datetime.now(UTC)
    db.add(record)
    if snapshot.model:
        session.resolved_model = snapshot.model
    for quota in snapshot.quotas:
        latest = await db.scalar(
            select(QuotaSnapshot)
            .where(QuotaSnapshot.cli == cli, QuotaSnapshot.window == quota["window"])
            .order_by(QuotaSnapshot.observed_at.desc())
            .limit(1)
        )
        if latest and latest.observed_at >= quota["observed_at"]:
            continue
        db.add(QuotaSnapshot(agent_id=session.agent_id, cli=cli, source=snapshot.source, **quota))
    await db.commit()


async def collect_session_usage(session_id: int):
    """Reconcile live or final counters without affecting the runner."""
    try:
        async with async_session_maker() as db:
            session = await db.get(AgentSession, session_id)
            if not session or not session.started_at:
                return
            cli = await db.scalar(select(Entity.name).where(Entity.id == session.agent_id))
            if not cli or cli.lower() in RETIRED_CLIS:
                return
            snapshot = await _snapshot(db, session, cli, session.ended_at or datetime.now(UTC))
        if snapshot:
            async with async_session_maker() as db:
                await _persist(db, session_id, cli, snapshot)
    except Exception:
        logger.warning("Usage collection unavailable for session %s", session_id)


async def sweep_usage():
    async with async_session_maker() as db:
        sessions = (
            await db.execute(
                select(AgentSession.id, Entity.name, AgentSession.agent_id, AgentSession.ended_at)
                .join(Entity, Entity.id == AgentSession.agent_id)
                .where(
                    or_(
                        AgentSession.ended_at.is_(None),
                        AgentSession.ended_at >= datetime.now(UTC) - timedelta(seconds=90),
                    )
                )
            )
        ).all()
    for sid, _, _, _ in sessions:
        await collect_session_usage(sid)
    async with async_session_maker() as db:
        agy_agents = (
            await db.execute(
                select(Entity.name, Entity.id).where(
                    Entity.name.in_(("agy", "antigravity")), Entity.is_active.is_(True)
                )
            )
        ).all()
        for cli, aid in agy_agents:
            recent = await db.scalar(
                select(QuotaSnapshot.id)
                .where(
                    QuotaSnapshot.cli == cli,
                    QuotaSnapshot.window == "primary",
                    QuotaSnapshot.observed_at >= datetime.now(UTC) - timedelta(minutes=5),
                )
                .limit(1)
            )
            if recent:
                continue
            await db.close()
            await _refresh_agy(cli, aid)


async def _refresh_agy(cli, aid):
    try:
        quotas = await asyncio.to_thread(native_usage.agy_quota)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
        return
    async with async_session_maker() as db:
        for quota in quotas:
            db.add(QuotaSnapshot(agent_id=aid, cli=cli, source="reported", observed_at=datetime.now(UTC), **quota))
        await db.commit()


async def recover_usage():
    # One bounded pass for sessions missed during an upgrade or server shutdown.
    async with async_session_maker() as db:
        missing = list(
            await db.scalars(
                select(AgentSession.id)
                .join(Entity, Entity.id == AgentSession.agent_id)
                .where(
                    AgentSession.ended_at.is_not(None),
                    Entity.name.in_([*_READERS, "codex", "claude"]),
                    ~select(UsageRecord.id).where(UsageRecord.session_id == AgentSession.id).exists(),
                )
                .order_by(AgentSession.ended_at.desc())
                .limit(30)
            )
        )
    for sid in missing:
        await collect_session_usage(sid)


async def usage_sweeper():
    first = True
    while True:
        try:
            await sweep_usage()
            if first:
                first = False
                await recover_usage()
        except Exception:
            logger.warning("Usage sweep unavailable")
        await asyncio.sleep(30)
