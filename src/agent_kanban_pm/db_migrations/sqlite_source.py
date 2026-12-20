"""Upgrade only a private SQLite snapshot for the one-time importer."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent_kanban_pm import db_migrations
from agent_kanban_pm.db_migrations.legacy import run_legacy_migrations
from agent_kanban_pm.models import Base


async def upgrade_snapshot(path):
    engine = create_async_engine("sqlite+aiosqlite:///" + str(path))
    async_session_maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("PRAGMA foreign_keys=ON"))
            state = await conn.run_sync(db_migrations.detect_state)

        if state == "empty":
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await conn.run_sync(db_migrations.stamp, "head")
        elif state == "legacy":
            # Pre-Alembic database: add any new tables, run the frozen chain, then
            # adopt Alembic at the baseline and apply anything newer.
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            await run_legacy_migrations(engine, async_session_maker)
            async with engine.begin() as conn:
                await conn.run_sync(db_migrations.stamp, db_migrations.BASELINE_REVISION)
                await conn.run_sync(db_migrations.upgrade)
        else:
            async with engine.begin() as conn:
                await conn.run_sync(db_migrations.upgrade)

    finally:
        await engine.dispose()
