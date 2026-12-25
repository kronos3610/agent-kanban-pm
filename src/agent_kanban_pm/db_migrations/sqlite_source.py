"""Upgrade only a private SQLite snapshot for the one-time importer."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent_kanban_pm import db_migrations


async def upgrade_snapshot(path):
    engine = create_async_engine("sqlite+aiosqlite:///" + str(path))
    async_session_maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("PRAGMA foreign_keys=ON"))
        await db_migrations.upgrade_sqlite(engine, async_session_maker)
    finally:
        await engine.dispose()
