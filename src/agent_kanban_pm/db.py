"""Database engine and startup.

SQLite is the zero-config default: one file per project under the user data
home (see ``runtime.instance.get_database_url``). Setting ``DATABASE_URL`` to a
``postgresql://`` URL opts into PostgreSQL, which needs the ``postgres`` extra.
Both are first-class: the same models, migrations and tests run on each.

Connection problems surface as ``db_errors.DatabaseSetupError`` with a one-line
fix; ``db_errors.describe_connection_error`` explains any other start-up error.
"""

import asyncio
import contextlib
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import event, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from agent_kanban_pm.db_errors import DatabaseSetupError, describe_connection_error
from agent_kanban_pm.db_migrations import SCHEMA_LOCK
from agent_kanban_pm.models import Base
from agent_kanban_pm.runtime import wakeups  # noqa: F401  # register transaction hooks
from agent_kanban_pm.runtime.instance import get_database_url

logger = logging.getLogger(__name__)
DATABASE_URL = get_database_url()
IS_SQLITE = DATABASE_URL.startswith("sqlite")
SQLITE_BUSY_TIMEOUT_MS = 10_000


def _create_engine():
    # CLI and MCP callers may run on different event loops, so connections are
    # never pooled across them.
    options = {"echo": os.getenv("SQLALCHEMY_ECHO", "").lower() in {"1", "true", "yes", "on"}, "poolclass": NullPool}
    if not IS_SQLITE:
        options["connect_args"] = {"options": "-c timezone=UTC " + make_url(DATABASE_URL).query.get("options", "")}
    try:
        return create_async_engine(DATABASE_URL, **options)
    except ModuleNotFoundError as exc:  # the psycopg driver is an optional extra
        message = describe_connection_error(exc, DATABASE_URL)
        if message is None:
            raise
        raise DatabaseSetupError(message) from exc


engine = _create_engine()
async_session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def set_sqlite_pragmas(dbapi_connection, _record=None):
    """Every SQLite connection: wait for other writers, enforce foreign keys, WAL-safe fsync."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA synchronous=NORMAL")
    except Exception as exc:
        logger.debug("Failed to set SQLite PRAGMAs: %s", exc)
    finally:
        with contextlib.suppress(Exception):
            cursor.close()


if IS_SQLITE:
    event.listen(engine.sync_engine, "connect", set_sqlite_pragmas)


@event.listens_for(Session, "do_orm_execute")
def _lock_for_update_on_sqlite(state):
    """Give ``SELECT ... FOR UPDATE`` its meaning on SQLite, which ignores the clause.

    Callers rely on the row lock to serialize a check followed by a write.
    SQLite has one writer at a time, so taking the write lock here (a no-op
    DELETE starts the write transaction) makes the later statements in this
    transaction see a database nobody else can change until commit. Queries
    that ask for ``skip_locked`` poll and claim with a conditional UPDATE
    instead, so they need no lock.
    """
    arg = getattr(state.statement, "_for_update_arg", None)
    if not state.is_select or arg is None or arg.skip_locked:
        return
    if state.session.get_bind().dialect.name == "sqlite":
        state.session.connection().exec_driver_sql("DELETE FROM entities WHERE 0")


async def get_db():
    """Dependency for getting database session."""
    async with async_session_maker() as session:
        try:
            yield session
        finally:
            await session.close()


@contextlib.asynccontextmanager
async def _sqlite_init_lock():
    """Serialize schema setup across the HTTP server, MCP processes and the CLI."""
    db_file = engine.url.database
    if not db_file or db_file == ":memory:":
        yield
        return
    try:
        import fcntl
    except ImportError:
        yield
        return
    lock_path = Path(db_file).with_name(f"{Path(db_file).name}.init.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+", encoding="utf-8")  # noqa: ASYNC230, SIM115  (lock held across the yield)
    try:
        await asyncio.to_thread(fcntl.flock, handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(Exception):
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


async def _init_sqlite():
    from agent_kanban_pm import db_migrations

    session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with _sqlite_init_lock():
        async with engine.begin() as conn:
            await conn.execute(text("PRAGMA journal_mode=WAL"))  # persists in the file; readers stop blocking writers
        await db_migrations.upgrade_sqlite(engine, session_maker)
        async with session_maker() as session:
            await backfill_agent_connections(session)
            await session.commit()


async def _init_postgresql():
    from agent_kanban_pm import db_migrations

    async with engine.begin() as conn:
        await conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SCHEMA_LOCK})
        state = await conn.run_sync(db_migrations.detect_state)
        if state == "empty":
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(db_migrations.stamp, "head")
        elif state == "managed":
            await conn.run_sync(db_migrations.upgrade)
        else:
            raise RuntimeError(
                "Use an empty PostgreSQL schema or an existing Alembic-managed Kanban database. "
                "To bring an old SQLite file over, run kanban-import-sqlite."
            )
        async with AsyncSession(bind=conn) as session:
            await backfill_agent_connections(session)


async def init_db():
    """Create or upgrade the schema (see ``agent_kanban_pm.db_migrations``).

    Safe to call from several processes at once: SQLite setup holds a file lock
    and PostgreSQL setup an advisory lock.
    """
    try:
        if engine.dialect.name == "sqlite":
            await _init_sqlite()
        else:
            await _init_postgresql()
    except DatabaseSetupError:
        raise
    except Exception as exc:
        message = describe_connection_error(exc, str(engine.url))
        if message is None:
            raise
        raise DatabaseSetupError(message) from exc


async def backfill_agent_connections(session):
    """Create MCP AgentConnection for any agent that doesn't have one yet."""
    from agent_kanban_pm.events import EventType
    from agent_kanban_pm.models import AgentConnection, ConnectionStatus, Entity, EntityType, ProtocolType

    # Find agents without any connection
    result = await session.execute(
        select(Entity).filter(Entity.entity_type == EntityType.AGENT, Entity.is_active == True)  # noqa: E712  (SQLAlchemy column comparison)
    )
    agents = result.scalars().all()
    all_events = [et.value for et in EventType]
    for agent in agents:
        conn_result = await session.execute(
            select(AgentConnection)
            .filter(AgentConnection.entity_id == agent.id)
            .order_by(AgentConnection.id.asc())
            .limit(1)
        )
        existing = conn_result.scalars().first()
        if not existing:
            connection = AgentConnection(
                entity_id=agent.id,
                protocol=ProtocolType.MCP,
                config=json.dumps({}),
                subscribed_events=json.dumps(all_events),
                subscribed_projects=None,
                status=ConnectionStatus.OFFLINE,
                last_seen=datetime.now(UTC),
            )
            session.add(connection)
            logger.info(f"Backfilled AgentConnection for agent '{agent.name}' (id={agent.id})")
    await session.flush()
