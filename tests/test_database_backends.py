"""SQLite is the default storage, PostgreSQL is opt-in: selection, behaviour and start-up errors.

Backend-neutral tests build their database with ``pg_support.isolated_url()`` and
therefore run on whichever backend the session tests. SQLite-specific tests make
their own file database, so they run in both sessions.
"""

import asyncio
import os
import sqlite3
import subprocess
import sys
import textwrap
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import pg_support
from agent_kanban_pm import db
from agent_kanban_pm.db_errors import DatabaseSetupError, describe_connection_error, redact_url
from agent_kanban_pm.models import Base, Entity, EntityType, OutboxEvent, Task, TaskLog
from agent_kanban_pm.runtime import instance, wakeups
from agent_kanban_pm.runtime.concurrency import stats
from agent_kanban_pm.runtime.instance import get_database_url

SRC_DIR = Path(__file__).resolve().parent.parent / "src"


def sqlite_engine(path):
    """An engine configured like the application's SQLite engine."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", poolclass=NullPool)
    event.listen(engine.sync_engine, "connect", db.set_sqlite_pragmas)
    return engine


def run_python(code, tmp_path, **env):
    """Run *code* in a clean interpreter inside *tmp_path* so nothing can open a repo database."""
    full = {**os.environ, "PYTHONPATH": str(SRC_DIR), **env}
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
        timeout=120,
        env=full,
        cwd=tmp_path,
        check=False,
    )


# --- Selecting the backend -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("sqlite:///data/kanban.db", "sqlite+aiosqlite:///data/kanban.db"),
        ("sqlite:////abs/path/kanban.db", "sqlite+aiosqlite:////abs/path/kanban.db"),
        ("sqlite+aiosqlite:////abs/kanban.db", "sqlite+aiosqlite:////abs/kanban.db"),
        ("sqlite+pysqlite:///kanban.db", "sqlite+aiosqlite:///kanban.db"),
        ("postgresql://localhost/test", "postgresql+psycopg://localhost/test"),
        ("postgres://me:p%40ss@db.example:5433/kanban?sslmode=require", None),
        ("postgresql+psycopg://localhost/test", "postgresql+psycopg://localhost/test"),
    ],
)
def test_database_url_selects_and_normalizes_the_backend(monkeypatch, given, expected):
    monkeypatch.setenv("DATABASE_URL", given)
    url = get_database_url()
    if expected is None:  # credentials and options survive the driver rewrite
        assert url == "postgresql+psycopg://me:p%40ss@db.example:5433/kanban?sslmode=require"
    else:
        assert url == expected


@pytest.mark.parametrize(
    "given",
    ["mysql://u@h/db", "postgresql://localhost", "sqlite://", "sqlite:///:memory:", "not a url"],
)
def test_database_url_rejects_what_it_cannot_use(monkeypatch, given):
    monkeypatch.setenv("DATABASE_URL", given)
    with pytest.raises(DatabaseSetupError, match="DATABASE_URL"):
        get_database_url()


def test_default_database_is_a_per_project_sqlite_file(monkeypatch, tmp_path):
    root = (tmp_path / "My Project").resolve()
    root.mkdir()
    data = (tmp_path / "data").resolve()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("KANBAN_DEV", raising=False)
    monkeypatch.setenv("KANBAN_DATA_HOME", str(data))
    monkeypatch.setenv("KANBAN_PROJECT_ROOT", str(root))
    monkeypatch.chdir(root)
    expected = data / "instances" / instance._derive_instance_id(str(root)) / "kanban.db"
    assert get_database_url() == f"sqlite+aiosqlite:///{expected}"
    assert expected.parent.is_dir()


def test_default_database_keeps_a_database_from_an_earlier_release(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("KANBAN_DEV", raising=False)
    monkeypatch.setenv("KANBAN_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("KANBAN_PROJECT_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kanban.db").touch()
    assert get_database_url() == "sqlite+aiosqlite:///./kanban.db"


def test_development_mode_keeps_the_database_in_the_working_directory(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("KANBAN_DEV", "1")
    monkeypatch.setenv("KANBAN_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)
    assert get_database_url() == "sqlite+aiosqlite:///./kanban.db"


def test_redact_url_hides_the_password():
    assert "hunter2" not in redact_url("postgresql://me:hunter2@db/kanban")
    assert redact_url("sqlite:///kanban.db") == "sqlite:///kanban.db"


# --- Timestamps are aware UTC on every backend ---------------------------------------------


async def test_datetimes_round_trip_as_aware_utc():
    engine = create_async_engine(pg_support.isolated_url(), poolclass=NullPool)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    moment = datetime(2020, 3, 4, 5, 6, 7, 123456, tzinfo=UTC)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with maker() as session:
            session.add_all(
                [
                    # The same instant given with an offset, as UTC, naive (taken as UTC) and defaulted.
                    Task(title="offset", created_at=moment.astimezone(timezone(timedelta(hours=5)))),
                    Task(title="utc", created_at=moment),
                    Task(title="naive", created_at=moment.replace(tzinfo=None)),
                    Task(title="later", created_at=moment + timedelta(hours=1)),
                    Task(title="default"),
                ]
            )
            await session.commit()
        async with maker() as session:
            rows = {t.title: t for t in (await session.scalars(select(Task))).all()}
            for title in ("offset", "utc", "naive", "default"):
                assert rows[title].created_at.utcoffset() == timedelta(0), title
            assert rows["offset"].created_at == rows["utc"].created_at == rows["naive"].created_at == moment
            assert rows["later"].created_at == moment + timedelta(hours=1)
            assert rows["utc"].completed_at is None
            age = datetime.now(UTC) - rows["default"].created_at  # aware minus aware: no TypeError
            assert timedelta(0) <= age < timedelta(minutes=5)
            ordered = (await session.scalars(select(Task.title).order_by(Task.created_at, Task.id))).all()
            assert ordered == ["offset", "utc", "naive", "later", "default"]
            newer = (
                await session.scalars(select(Task.title).where(Task.created_at > moment + timedelta(minutes=1)))
            ).all()
            assert sorted(newer) == ["default", "later"]
    finally:
        await engine.dispose()


# --- Schema setup --------------------------------------------------------------------------


async def test_concurrent_startup_creates_one_current_schema(monkeypatch):
    engine = create_async_engine(pg_support.isolated_url(), poolclass=NullPool)
    if engine.dialect.name == "sqlite":
        event.listen(engine.sync_engine, "connect", db.set_sqlite_pragmas)
    monkeypatch.setattr(db, "engine", engine)
    try:
        await asyncio.gather(db.init_db(), db.init_db())
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM alembic_version")) == 1
            assert await conn.run_sync(lambda c: compare_metadata(MigrationContext.configure(c), Base.metadata)) == []
    finally:
        await engine.dispose()


async def test_sqlite_startup_uses_wal_and_foreign_keys(monkeypatch, tmp_path):
    path = tmp_path / "kanban.db"
    engine = sqlite_engine(path)
    monkeypatch.setattr(db, "engine", engine)
    try:
        await db.init_db()
        await db.init_db()  # a second start finds a current database and changes nothing
        async with engine.connect() as conn:
            assert await conn.scalar(text("PRAGMA journal_mode")) == "wal"
            assert await conn.scalar(text("PRAGMA foreign_keys")) == 1
            assert await conn.scalar(text("PRAGMA busy_timeout")) == db.SQLITE_BUSY_TIMEOUT_MS
            assert await conn.scalar(text("SELECT count(*) FROM alembic_version")) == 1
    finally:
        await engine.dispose()
    assert (tmp_path / "kanban.db.init.lock").exists()


async def test_sqlite_init_lock_excludes_other_holders(monkeypatch, tmp_path):
    engine = sqlite_engine(tmp_path / "kanban.db")
    monkeypatch.setattr(db, "engine", engine)
    events = []

    async def holder(name, pause):
        async with db._sqlite_init_lock():
            events.append(f"{name} in")
            await asyncio.sleep(pause)
            events.append(f"{name} out")

    try:
        await asyncio.gather(holder("a", 0.3), holder("b", 0))
    finally:
        await engine.dispose()
    assert events in (["a in", "a out", "b in", "b out"], ["b in", "b out", "a in", "a out"])


async def test_sqlite_select_for_update_holds_the_write_lock(tmp_path):
    path = tmp_path / "kanban.db"
    engine = sqlite_engine(path)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with maker() as session:
            session.add(Entity(name="owner", entity_type=EntityType.HUMAN))
            await session.commit()

        def other_writer():
            other = sqlite3.connect(path, timeout=0.1)
            try:
                other.execute("UPDATE entities SET skills = 'x'")
                other.commit()
            finally:
                other.close()

        async with maker() as session:
            await session.get(Entity, 1)  # an ordinary read blocks nobody
            other_writer()
        async with maker() as session:
            await session.get(Entity, 1, with_for_update=True)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other_writer()
            await session.commit()
            other_writer()  # released at commit
        async with maker() as session:
            await session.scalar(select(Entity.id).with_for_update(skip_locked=True))  # pollers never lock
            other_writer()
    finally:
        await engine.dispose()


async def test_competing_sqlite_writers_all_succeed(tmp_path):
    """Many sessions reading then writing the same file: waits, never 'database is locked'."""
    engine = sqlite_engine(tmp_path / "kanban.db")
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with maker() as session:
            session.add_all([Entity(name="owner", entity_type=EntityType.HUMAN), Task(title="t")])
            await session.commit()

        async def worker(index):
            for step in range(15):
                async with maker() as session:
                    seen = await session.scalar(select(func.count()).select_from(TaskLog))
                    session.add(TaskLog(task_id=1, message=f"{index}-{step}-{seen}"))
                    await session.commit()
                async with maker() as session:
                    owner = await session.get(Entity, 1, with_for_update=True)
                    owner.skills = f"{index}-{step}"
                    await session.commit()

        await asyncio.wait_for(asyncio.gather(*(worker(i) for i in range(8))), 60)
        async with maker() as session:
            assert await session.scalar(select(func.count()).select_from(TaskLog)) == 8 * 15
    finally:
        await engine.dispose()


# --- Wakeups without LISTEN/NOTIFY ---------------------------------------------------------


async def test_sqlite_commits_wake_waiters_in_process(monkeypatch, tmp_path):
    engine = sqlite_engine(tmp_path / "kanban.db")
    monkeypatch.setattr(db, "engine", engine)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        ready = asyncio.Event()
        await wakeups.listen(ready)  # nothing to attach on SQLite: returns at once, ready
        assert ready.is_set()
        assert not stats["listener_connected"]
        ticket = wakeups.signal("kanban_events")
        async with maker() as session:
            session.add(OutboxEvent(payload="{}"))
            await session.flush()
            await session.rollback()
            await asyncio.sleep(0.05)
            assert not ticket.is_set()
            session.add(OutboxEvent(payload="{}"))
            await session.commit()
        await wakeups.wait(ticket, 1)
        assert ticket.is_set()
        # Log followers are woken by an explicit call, only once the rows are committed.
        logs = wakeups.signal("kanban_logs")
        async with maker() as session:
            await wakeups.notify_logs(session)
            assert not logs.is_set()
            await session.commit()
        assert logs.is_set()
    finally:
        await engine.dispose()


# --- Friendly start-up errors --------------------------------------------------------------


def test_a_missing_postgresql_driver_is_explained():
    message = describe_connection_error(ModuleNotFoundError("No module named 'psycopg'", name="psycopg"))
    assert "agent-kanban-pm[postgres]" in message
    assert "unset DATABASE_URL" in message
    assert "\n" not in message


def test_sqlite_file_problems_are_explained():
    url = "sqlite+aiosqlite:////data/kanban.db"
    cannot_open = describe_connection_error(sqlite3.OperationalError("unable to open database file"), url)
    assert "/data/kanban.db" in cannot_open
    assert "folder" in cannot_open
    assert "locked by another process" in describe_connection_error(sqlite3.OperationalError("database is locked"), url)
    assert "not a valid SQLite database" in describe_connection_error(
        sqlite3.DatabaseError("file is not a database"), url
    )
    assert describe_connection_error(ValueError("unrelated"), url) is None


def test_the_app_starts_without_psycopg_on_sqlite(tmp_path):
    """psycopg is an optional extra: nothing on the SQLite path may import it."""
    script = """
        import sys
        sys.modules["psycopg"] = None  # any import of the driver raises ImportError
        from fastapi.testclient import TestClient
        from agent_kanban_pm.app import app
        with TestClient(app, base_url="http://localhost:8000") as client:
            assert client.get("/health").status_code == 200, "health"
            assert client.get("/projects").status_code == 200, "projects"
        print("BOOT_OK")
    """
    result = run_python(
        script,
        tmp_path,
        DATABASE_URL=f"sqlite:///{tmp_path / 'kanban.db'}",
        KANBAN_DATA_HOME=str(tmp_path / "data"),
    )
    assert "BOOT_OK" in result.stdout, result.stderr[-2000:]
    assert (tmp_path / "kanban.db").exists()


def test_postgresql_without_its_driver_fails_with_one_line(tmp_path):
    script = """
        import sys
        sys.modules["psycopg"] = None
        from agent_kanban_pm.db_errors import DatabaseSetupError, preflight
        try:
            preflight()
        except DatabaseSetupError as exc:
            print("MESSAGE:", exc)
    """
    result = run_python(script, tmp_path, DATABASE_URL="postgresql://127.0.0.1/kanban")
    (line,) = [ln for ln in result.stdout.splitlines() if ln.startswith("MESSAGE:")]
    assert "agent-kanban-pm[postgres]" in line, result.stderr[-2000:]
    assert "Traceback" not in result.stdout + result.stderr


def test_unreachable_postgresql_fails_with_one_line(tmp_path):
    pytest.importorskip("psycopg")
    script = """
        from agent_kanban_pm.db_errors import DatabaseSetupError, preflight
        try:
            preflight()
        except DatabaseSetupError as exc:
            print("MESSAGE:", exc)
    """
    result = run_python(script, tmp_path, DATABASE_URL="postgresql://me:hunter2@127.0.0.1:1/kanban?connect_timeout=2")
    (line,) = [ln for ln in result.stdout.splitlines() if ln.startswith("MESSAGE:")]
    assert "Cannot connect to PostgreSQL" in line, result.stderr[-2000:]
    assert "unset DATABASE_URL" in line
    assert "hunter2" not in result.stdout + result.stderr


def test_an_unusable_sqlite_folder_fails_with_one_line(tmp_path):
    blocker = tmp_path / "plain-file"
    blocker.write_text("not a folder", encoding="utf-8")
    script = """
        from agent_kanban_pm.db_errors import DatabaseSetupError, preflight
        try:
            preflight()
        except DatabaseSetupError as exc:
            print("MESSAGE:", exc)
    """
    result = run_python(script, tmp_path, DATABASE_URL=f"sqlite:///{blocker / 'sub' / 'kanban.db'}")
    (line,) = [ln for ln in result.stdout.splitlines() if ln.startswith("MESSAGE:")]
    assert "Cannot create the folder" in line, result.stderr[-2000:]


def test_the_importer_refuses_a_sqlite_target(tmp_path):
    result = run_python(
        "import sys; sys.argv = ['kanban-import-sqlite', 'old.db']\n"
        "from agent_kanban_pm.db_migrations.import_sqlite import main; main()",
        tmp_path,
        DATABASE_URL=f"sqlite:///{tmp_path / 'target.db'}",
        KANBAN_DATA_HOME=str(tmp_path / "data"),
    )
    assert result.returncode == 1
    assert "PostgreSQL" in result.stderr
    assert "Traceback" not in result.stderr
