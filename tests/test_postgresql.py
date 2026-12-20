"""PostgreSQL storage invariants, using only randomly generated test schemas."""

import asyncio

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import pg_support
from agent_kanban_pm import db, events
from agent_kanban_pm.db_migrations.import_sqlite import import_sqlite
from agent_kanban_pm.models import Base, Entity, EntityType, LaunchRequest, OutboxEvent, Task
from agent_kanban_pm.runtime import scheduler
from agent_kanban_pm.runtime.instance import get_database_url


def test_runtime_requires_postgresql(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///old.db")
    with pytest.raises(ValueError, match="PostgreSQL"):
        get_database_url()
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/test")
    assert get_database_url() == "postgresql+psycopg://localhost/test"


async def test_concurrent_startup_and_schema(monkeypatch):
    engine = create_async_engine(pg_support.isolated_url())
    monkeypatch.setattr(db, "engine", engine)
    try:
        await asyncio.gather(db.init_db(), db.init_db())
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM alembic_version")) == 1
            assert await conn.run_sync(lambda c: compare_metadata(MigrationContext.configure(c), Base.metadata)) == []
    finally:
        await engine.dispose()


async def test_dispatchers_skip_locked_rows(monkeypatch):
    engine = create_async_engine(pg_support.isolated_url())
    factory = async_sessionmaker(engine)
    monkeypatch.setattr(events, "async_session_maker", factory)
    monkeypatch.setattr(scheduler, "async_session_maker", factory)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(Entity.__table__.insert().values(name="test", entity_type=EntityType.AGENT))
            await conn.execute(Task.__table__.insert().values(title="work"))
            for i in [1, 2]:
                await conn.execute(OutboxEvent.__table__.insert().values(payload="{}"))
                await conn.execute(LaunchRequest.__table__.insert().values(task_id=1, agent_id=1, event_id=i))
        async with factory() as holder:
            for model in [OutboxEvent, LaunchRequest]:
                await holder.scalar(select(model.id).where(model.id == 1).with_for_update())
            async with asyncio.timeout(5):
                assert (await events.EventBus()._claim_pending())[0] == [2]
                assert (await scheduler._claim_launches())[0] == [2]
        assert (await events.EventBus()._claim_pending())[0] == [1]
        assert (await scheduler._claim_launches())[0] == [1]
    finally:
        await engine.dispose()


def test_import_preserves_references_and_sequences(tmp_path):
    path = tmp_path / "source.db"
    source = create_engine(f"sqlite:///{path}")
    try:
        with source.begin() as conn:
            Base.metadata.create_all(conn)
            from agent_kanban_pm import db_migrations

            db_migrations.stamp(conn)
            conn.execute(Task.__table__.insert().values(id=1, title="child", parent_task_id=42))
            conn.execute(Task.__table__.insert().values(id=42, title="parent"))
    finally:
        source.dispose()
    before = path.read_bytes()
    url = pg_support.isolated_url()
    target = create_engine(url)
    try:
        assert import_sqlite(path, url, dry_run=True)["tasks"] == 2
        assert inspect(target).get_table_names() == []
        assert import_sqlite(path, url)["tasks"] == 2
        with target.begin() as conn:
            assert conn.scalar(select(Task.parent_task_id).where(Task.id == 1)) == 42
            assert conn.scalar(Task.__table__.insert().values(title="next").returning(Task.id)) == 43
        with pytest.raises(ValueError, match="empty"):
            import_sqlite(path, url)
        assert path.read_bytes() == before
    finally:
        target.dispose()
