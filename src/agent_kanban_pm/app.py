import asyncio
import getpass
import logging
import os
import re
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.orm.exc import StaleDataError

from agent_kanban_pm.adapters import register_adapters
from agent_kanban_pm.db import async_session_maker, engine, init_db
from agent_kanban_pm.events import EventType, event_bus
from agent_kanban_pm.models import Entity, EntityType, Role
from agent_kanban_pm.routers import agent_activity, cli_models, entities, logs, projects, stages, tasks, ui, websockets
from agent_kanban_pm.runtime._version import __version__
from agent_kanban_pm.runtime.adapter_loader import init_adapter_registry
from agent_kanban_pm.runtime.assignment_launcher import assignment_launcher
from agent_kanban_pm.runtime.instance import get_api_base, get_port
from agent_kanban_pm.runtime.paths import static_dir
from agent_kanban_pm.runtime.session_streamer import session_streamer_loop
from agent_kanban_pm.services.tasks import TaskReferenceError

logger = logging.getLogger(__name__)


async def _ensure_local_owner():
    """Bootstrap the single local human owner from env / OS user.

    Local-first install has exactly one human — the person running the
    server. Idempotent: no-op if any active OWNER human already exists.
    """

    def _git_config(key: str) -> str:
        try:
            import subprocess

            return subprocess.run(["git", "config", key], capture_output=True, text=True).stdout.strip() or ""
        except Exception:
            return ""

    git_name, git_email = await asyncio.gather(
        asyncio.to_thread(_git_config, "user.name"),
        asyncio.to_thread(_git_config, "user.email"),
    )
    name = os.getenv("KANBAN_USER_NAME") or git_name or getpass.getuser() or "Local User"
    email = os.getenv("KANBAN_USER_EMAIL") or git_email or None

    async with async_session_maker() as db:
        existing = await db.execute(
            select(Entity)
            .filter(
                Entity.entity_type == EntityType.HUMAN,
                Entity.role == Role.OWNER,
                Entity.is_active == True,  # noqa: E712  (SQLAlchemy column comparison)
            )
            .limit(1)
        )
        if existing.scalar_one_or_none():
            return

        owner = Entity(
            name=name,
            entity_type=EntityType.HUMAN,
            email=email,
            role=Role.OWNER,
            is_active=True,
        )
        db.add(owner)
        await db.commit()
        logger.info("Bootstrapped local owner: %s", name)


async def _expire_orphaned_approvals() -> int:
    """Close approval requests nobody can answer any more.

    A prompt whose session has ended, or a role-level prompt left over from an
    earlier run, would otherwise sit in "Needs me" forever.
    """
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import or_, update

    from agent_kanban_pm.models import AgentApproval, AgentApprovalStatus, AgentSession

    now = datetime.now(UTC)
    ended_sessions = select(AgentSession.id).where(AgentSession.ended_at.is_not(None))
    async with async_session_maker() as db:
        result = await db.execute(
            update(AgentApproval)
            .where(
                AgentApproval.status == AgentApprovalStatus.PENDING,
                or_(
                    AgentApproval.session_id.in_(ended_sessions),
                    (AgentApproval.session_id.is_(None)) & (AgentApproval.requested_at < now - timedelta(hours=24)),
                ),
            )
            .values(
                status=AgentApprovalStatus.EXPIRED,
                update_version=AgentApproval.update_version + 1,
                resolved_at=now,
                response_message="Expired: the session that asked is no longer running",
            )
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            update(AgentApproval)
            .where(AgentApproval.prompt_slot.is_not(None), AgentApproval.session_id.in_(ended_sessions))
            .values(prompt_slot=None, delivery_state="uncertain", delivery_at=now)
        )
        await db.commit()
    if result.rowcount:
        logger.info("Expired %s approval request(s) with no live session", result.rowcount)
    return result.rowcount or 0


async def _heartbeat_sweeper():
    """Background task: mark stale heartbeats as idle and emit AGENT_DISCONNECTED.

    Uses per-adapter heartbeat_interval when available (from adapter YAML
    reporting.heartbeat_interval), falling back to 60s global default.
    """
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import select

    from agent_kanban_pm.models import AgentHeartbeat, AgentSession, AgentSessionStatus, AgentStatusType, Entity
    from agent_kanban_pm.runtime.adapter_loader import load_all_adapters

    # Build per-agent staleness thresholds from adapter specs
    adapter_thresholds = {}
    global_default = 60
    try:
        for spec in await asyncio.to_thread(load_all_adapters):
            interval = spec.reporting.heartbeat_interval if spec.reporting else 30
            threshold = max(interval * 2, global_default)  # 2x interval, at least 60s
            adapter_thresholds[spec.name] = threshold
    except Exception as exc:
        logger.warning("Failed to load adapter specs for heartbeat thresholds: %s", exc)

    while True:
        try:
            await asyncio.sleep(30)  # Check every 30 seconds
            await _expire_orphaned_approvals()

            async with async_session_maker() as db:
                idle_result = await db.execute(
                    select(AgentHeartbeat).filter(
                        AgentHeartbeat.status_type == AgentStatusType.IDLE,
                        AgentHeartbeat.task_id.is_not(None),
                    )
                )
                for idle_heartbeat in idle_result.scalars().all():
                    active_result = await db.execute(
                        select(AgentSession).filter(
                            AgentSession.agent_id == idle_heartbeat.agent_id,
                            AgentSession.task_id == idle_heartbeat.task_id,
                            AgentSession.ended_at.is_(None),
                            AgentSession.status.in_(
                                [
                                    AgentSessionStatus.ACTIVE,
                                    AgentSessionStatus.BLOCKED,
                                    AgentSessionStatus.STARTING,
                                ]
                            ),
                        )
                    )
                    if not active_result.scalars().first():
                        idle_heartbeat.task_id = None

                # Single JOIN query to fetch heartbeats with entity names
                result = await db.execute(
                    select(AgentHeartbeat, Entity.name)
                    .filter(AgentHeartbeat.status_type != AgentStatusType.IDLE)
                    .join(Entity, AgentHeartbeat.agent_id == Entity.id)
                )
                rows = result.all()

                stale_agent_ids = []
                for heartbeat, agent_name in rows:
                    threshold = adapter_thresholds.get(agent_name, global_default)
                    stale_time = (datetime.now(UTC) - timedelta(seconds=threshold)).replace(tzinfo=None)
                    if heartbeat.updated_at and heartbeat.updated_at < stale_time:
                        stale_agent_ids.append(heartbeat.agent_id)

                latest_active_by_agent = {}
                if stale_agent_ids:
                    active_sessions = (
                        (
                            await db.execute(
                                select(AgentSession)
                                .filter(
                                    AgentSession.agent_id.in_(stale_agent_ids),
                                    AgentSession.ended_at.is_(None),
                                    AgentSession.status.in_(
                                        [
                                            AgentSessionStatus.ACTIVE,
                                            AgentSessionStatus.BLOCKED,
                                            AgentSessionStatus.STARTING,
                                        ]
                                    ),
                                )
                                .order_by(AgentSession.agent_id, AgentSession.last_seen_at.desc())
                            )
                        )
                        .scalars()
                        .all()
                    )
                    for sess in active_sessions:
                        latest_active_by_agent.setdefault(sess.agent_id, sess)

                for heartbeat, agent_name in rows:
                    threshold = adapter_thresholds.get(agent_name, global_default)
                    stale_time = (datetime.now(UTC) - timedelta(seconds=threshold)).replace(tzinfo=None)

                    if heartbeat.updated_at and heartbeat.updated_at < stale_time:
                        active_session = latest_active_by_agent.get(heartbeat.agent_id)
                        if active_session:
                            status_type = (
                                AgentStatusType.WAITING
                                if active_session.status == AgentSessionStatus.BLOCKED
                                else AgentStatusType.WORKING
                            )
                            heartbeat.task_id = active_session.task_id
                            heartbeat.status_type = status_type
                            heartbeat.message = (
                                f"Active task session #{active_session.id} for task {active_session.task_id}"
                            )
                            heartbeat.updated_at = datetime.now(UTC)
                            event_bus.enqueue(
                                db,
                                EventType.AGENT_STATUS_UPDATED.value,
                                {
                                    "agent_id": heartbeat.agent_id,
                                    "session_id": active_session.id,
                                    "project_id": active_session.project_id,
                                    "task_id": active_session.task_id,
                                    "status_type": status_type.value,
                                    "message": heartbeat.message,
                                    "workspace_path": active_session.workspace_path,
                                },
                                project_id=active_session.project_id,
                                entity_id=heartbeat.agent_id,
                            )
                            continue

                        heartbeat.status_type = AgentStatusType.IDLE
                        heartbeat.task_id = None
                        heartbeat.message = "Cleared stale heartbeat"
                        heartbeat.updated_at = datetime.now(UTC)
                        logger.info(
                            f"Heartbeat staleness: agent_id={heartbeat.agent_id} name={agent_name} threshold={threshold}s"
                        )

                await db.commit()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Heartbeat sweeper error: {e}")


async def _pending_event_sweeper(ttl_hours: int = 6, interval_seconds: int = 600):
    """Background task: purge stale PendingEvent rows.

    Consumed events (consumed_at IS NOT NULL) are deleted after 1 hour.
    Unconsumed events are deleted after `ttl_hours` (default 6) as a safety net
    for agents that went offline without draining their queue.
    """
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import and_, delete, or_

    from agent_kanban_pm.models import PendingEvent

    while True:
        try:
            await asyncio.sleep(interval_seconds)
            now = datetime.now(UTC).replace(tzinfo=None)
            consumed_cutoff = now - timedelta(hours=1)
            unconsumed_cutoff = now - timedelta(hours=ttl_hours)
            async with async_session_maker() as db:
                stmt = delete(PendingEvent).where(
                    or_(
                        and_(
                            PendingEvent.consumed_at.isnot(None),
                            PendingEvent.consumed_at < consumed_cutoff,
                        ),
                        and_(
                            PendingEvent.consumed_at.is_(None),
                            PendingEvent.created_at < unconsumed_cutoff,
                        ),
                    )
                )
                result = await db.execute(stmt)
                if result.rowcount:
                    await db.commit()
                    logger.info("Purged %d stale PendingEvent rows", result.rowcount)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"PendingEvent sweeper error: {e}")


async def _orphaned_session_sweeper(staleness_seconds: int = 300, interval_seconds: int = 120):
    """Background task: mark vanished, stale AgentSession rows as ERROR.

    A session is considered orphaned if:
      - ended_at is NULL (still marked active)
      - last_seen_at is older than staleness_seconds
      - Its runner no longer exists (if command was set)
    """
    from datetime import UTC, datetime, timedelta

    from agent_kanban_pm.models import AgentSession, AgentSessionStatus, Entity
    from agent_kanban_pm.runtime.assignment_launcher import _tmux_session_name
    from agent_kanban_pm.runtime.process_launcher import kill_session, session_state
    from agent_kanban_pm.runtime.session_streamer import _finalize_failed_session
    from agent_kanban_pm.runtime.task_runner import receipt_state, runner_name

    while True:
        try:
            await asyncio.sleep(interval_seconds)
            cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=staleness_seconds)
            async with async_session_maker() as db:
                result = await db.execute(
                    select(AgentSession, Entity.name)
                    .outerjoin(Entity, AgentSession.agent_id == Entity.id)
                    .filter(
                        AgentSession.ended_at.is_(None),
                        AgentSession.last_seen_at < cutoff,
                    )
                )
                candidates = result.all()

            cleaned = 0
            for session, agent_name in candidates:
                if session.task_id is None and session.launch_spec_json:
                    tmux_name = runner_name(session, "")
                    if tmux_name:
                        await asyncio.to_thread(kill_session, tmux_name)
                    if await _finalize_failed_session(session, "", None, "Task was deleted while session was active."):
                        cleaned += 1
                    continue

                if session.command and session.task_id and agent_name:
                    if session.launch_spec_json and session.status == AgentSessionStatus.STARTING:
                        continue
                    tmux_name = runner_name(
                        session, await asyncio.to_thread(_tmux_session_name, agent_name, session.task_id)
                    )
                    state = await asyncio.to_thread(receipt_state, session)
                    if state is None or state.status == "missing":
                        state = await asyncio.to_thread(session_state, tmux_name)
                    if state.status != "missing":
                        continue

                if await _finalize_failed_session(
                    session, "", None, "Orphaned session timed out with no active runner."
                ):
                    cleaned += 1

            if cleaned:
                logger.info("Marked %d vanished orphaned sessions as ERROR (stale >%ds)", cleaned, staleness_seconds)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Orphaned session sweeper error: {e}")


async def _outbox_sweeper(ttl_hours: int = 24, interval_seconds: int = 3600):
    """Background task: purge delivered OutboxEvent rows older than ttl_hours."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import delete

    from agent_kanban_pm.models import OutboxEvent

    while True:
        try:
            await asyncio.sleep(interval_seconds)
            cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=ttl_hours)
            async with async_session_maker() as db:
                result = await db.execute(
                    delete(OutboxEvent).where(
                        OutboxEvent.delivered_at.is_not(None),
                        OutboxEvent.delivered_at < cutoff,
                    )
                )
                if result.rowcount:
                    await db.commit()
                    logger.info("Purged %d delivered OutboxEvent rows", result.rowcount)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Outbox sweeper error: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager for startup and shutdown events."""
    # Startup
    await init_db()
    # Prime SQLAlchemy async greenlet before starting background workers
    async with async_session_maker() as _session:
        pass
    # Bootstrap the single local human owner
    await _ensure_local_owner()
    await _expire_orphaned_approvals()
    # Sync adapter registry to DB entities
    await init_adapter_registry()
    # Start event bus background worker
    event_bus.start()
    # Register event adapters (WebSocket, Webhook broadcast)
    register_adapters()
    assignment_launcher.api_base = os.getenv("KANBAN_API_BASE") or await asyncio.to_thread(get_api_base)
    from agent_kanban_pm.runtime.scheduler import recover_legacy_assignments, request_launch, scheduler_loop

    event_bus.subscribe(EventType.TASK_ASSIGNED.value, request_launch)
    await recover_legacy_assignments(os.getenv("KANBAN_ACTIVE_WORKSPACE", os.getcwd()))
    scheduler_task = asyncio.create_task(scheduler_loop(assignment_launcher))
    # Start heartbeat staleness sweeper
    sweeper_task = asyncio.create_task(_heartbeat_sweeper())
    # Stream tmux pane output of per-task agent sessions into AgentActivity
    from agent_kanban_pm.runtime.usage_collectors import usage_sweeper

    usage_task = asyncio.create_task(usage_sweeper())
    streamer_task = asyncio.create_task(session_streamer_loop())
    # Purge stale PendingEvent rows for offline MCP agents
    event_sweeper_task = asyncio.create_task(_pending_event_sweeper())
    # Mark orphaned sessions as ERROR when runner is gone
    session_sweeper_task = asyncio.create_task(_orphaned_session_sweeper())
    outbox_sweeper_task = asyncio.create_task(_outbox_sweeper())
    # Complete Review cards whose open pull request has since been merged
    from agent_kanban_pm.runtime.pull_request_watch import pull_request_watch_loop

    pull_request_watch_task = asyncio.create_task(pull_request_watch_loop())
    from agent_kanban_pm.runtime import concurrency, wakeups
    from agent_kanban_pm.services.observability import server_logging

    listener = asyncio.create_task(wakeups.listen())
    lag_monitor = asyncio.create_task(concurrency.monitor_lag())
    async with server_logging():
        yield
    # Shutdown
    for t in (
        scheduler_task,
        sweeper_task,
        streamer_task,
        usage_task,
        event_sweeper_task,
        session_sweeper_task,
        outbox_sweeper_task,
        pull_request_watch_task,
        listener,
        lag_monitor,
    ):
        t.cancel()
        with suppress(asyncio.CancelledError):
            await t
    await event_bus.stop_async()
    event_bus.unsubscribe(EventType.TASK_ASSIGNED.value, request_launch)
    from agent_kanban_pm.adapters import webhook_adapter

    await webhook_adapter.close()
    await engine.dispose()


app = FastAPI(
    title="Agent Kanban Project Management API",
    description="A platform-agnostic project management system for humans and AI agents",
    version=__version__,
    lifespan=lifespan,
)


@app.exception_handler(StaleDataError)
async def stale_task_handler(request, exc):
    return JSONResponse(status_code=409, content={"detail": "Task changed concurrently; reload and retry."})


@app.exception_handler(PermissionError)
async def permission_handler(request, exc):
    return JSONResponse(status_code=403, content={"detail": str(exc)})


@app.exception_handler(TaskReferenceError)
async def reference_handler(request, exc):
    return JSONResponse(status_code=422, content={"detail": str(exc)})


# Mount static files
app.mount("/static", StaticFiles(directory=str(static_dir())), name="static")

_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_HTML_PAGE_RE = re.compile(r"^/(?:$|ui/(?:projects(?:/\d+/(?:board|workbench|git|settings))?|users|logs)/?$)")


def _unauthorized(detail: str = "Unauthorized: Invalid or missing Kanban Auth Token") -> JSONResponse:
    return JSONResponse(status_code=401, content={"detail": detail})


@app.middleware("http")
async def token_auth_middleware(request: Request, call_next):
    if os.getenv("KANBAN_TESTING") == "1":
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        return response

    path = request.url.path
    method = request.method.upper()

    # Exempt public, static, and websocket endpoints. WebSocket routes verify
    # the Kanban token themselves before subscribing (see routers/websockets.py).
    if path == "/health" or path.startswith(("/static", "/ws")):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        return response

    from agent_kanban_pm.runtime.instance import (
        get_auth_token,
        get_browser_cookie_token,
        get_csrf_token,
        tokens_match,
    )

    # Only explicit HTML page routes are exempt on safe GETs (so browser loads
    # receive the derived cookie). All JSON APIs — including /ui/api/* and
    # /ui/tasks/* — always require credentials.
    is_html_route = bool(_HTML_PAGE_RE.match(path))
    is_safe = method in _SAFE_METHODS
    token_required = not (is_html_route and is_safe)

    if token_required:
        expected_token = await asyncio.to_thread(get_auth_token)

        # Header credentials (X-Kanban-Token / Authorization) cannot be set by
        # a cross-origin webpage without passing CORS preflight, so they do
        # not need CSRF protection. Only the master token is accepted here.
        header_token = request.headers.get("x-kanban-token")
        auth_header = request.headers.get("authorization")
        if not header_token and auth_header:
            header_token = auth_header[7:] if auth_header.lower().startswith("bearer ") else auth_header

        if header_token:
            if not tokens_match(header_token, expected_token):
                return _unauthorized()
        else:
            cookie_token = request.cookies.get("kanban-token")
            browser_token = await asyncio.to_thread(get_browser_cookie_token)
            if not (tokens_match(cookie_token, browser_token) or tokens_match(cookie_token, expected_token)):
                return _unauthorized()
            # Cookie-only auth is ambient (browsers attach cookies to any
            # same-site request, including forged form posts), so mutations
            # must also present the per-page CSRF token.
            if not is_safe:
                csrf_header = request.headers.get("x-csrf-token", "")
                if not tokens_match(csrf_header, await asyncio.to_thread(get_csrf_token)):
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Forbidden: missing or invalid CSRF token"},
                    )

    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")

    # Set the derived browser auth cookie on HTML page loads so same-origin
    # browser calls authenticate automatically without exposing the raw master
    # token in Set-Cookie.
    if is_html_route and is_safe:
        response.set_cookie(
            key="kanban-token",
            value=await asyncio.to_thread(get_browser_cookie_token),
            path="/",
            samesite="strict",
            httponly=True,
        )

    return response


# CORS middleware runs outside token_auth_middleware so preflight OPTIONS
# requests are handled cleanly before auth checks.
_port = get_port()
_allowed_origins = [
    f"http://localhost:{_port}",
    f"http://127.0.0.1:{_port}",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Entity-ID", "X-CSRF-Token"],
)


# Reject requests with a non-loopback Host header before routing. Browsers
# will otherwise reach the loopback server for any domain whose DNS resolves
# to 127.0.0.1 (DNS rebinding). Added outermost so it runs before auth.
# Extra hosts can be whitelisted via KANBAN_ALLOWED_HOSTS (comma-separated).
if os.getenv("KANBAN_TESTING") != "1":
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    from agent_kanban_pm.runtime.instance import ALLOWED_HOSTS

    _extra_hosts = [h.strip() for h in os.getenv("KANBAN_ALLOWED_HOSTS", "").split(",") if h.strip()]
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=[*ALLOWED_HOSTS, *_extra_hosts],
        www_redirect=False,
    )

# Include routers
app.include_router(cli_models.router)
app.include_router(logs.router)
app.include_router(ui.router)
app.include_router(entities.router)
app.include_router(projects.router)
app.include_router(tasks.router)
app.include_router(stages.router)
app.include_router(websockets.router)
app.include_router(agent_activity.router)
app.include_router(agent_activity.usage.pricing_router)


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "healthy"}


if __name__ == "__main__":
    import uvicorn

    _default_port = get_port()
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("KANBAN_PORT", _default_port)))
