import json
import logging
import os
from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from agent_kanban_pm.models import Base
from agent_kanban_pm.runtime import wakeups  # noqa: F401  # register transaction hooks
from agent_kanban_pm.runtime.instance import get_database_url

logger = logging.getLogger(__name__)
DATABASE_URL = get_database_url()
# CLI and MCP callers may run on different event loops.
engine = create_async_engine(
    DATABASE_URL,
    echo=os.getenv("SQLALCHEMY_ECHO", "").lower() in {"1", "true", "yes", "on"},
    poolclass=NullPool,
    connect_args={"options": "-c timezone=UTC " + make_url(DATABASE_URL).query.get("options", "")},
)
SCHEMA_LOCK = 712563020
async_session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_db():
    """Dependency for getting database session."""
    async with async_session_maker() as session:
        try:
            yield session
        finally:
            await session.close()


async def init_db():
    """Serialize startup across the HTTP server and MCP processes."""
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
            raise RuntimeError("Use an empty PostgreSQL schema or an existing Alembic-managed Kanban database.")
        async with AsyncSession(bind=conn) as session:
            await backfill_agent_connections(session)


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
