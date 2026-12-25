"""Alembic integration: schema versioning for SQLite (the default) and PostgreSQL.

``db.init_db`` brings the configured database to the current schema. A
database is in one of three states:

* ``empty``    - no tables. Built from the models with ``create_all`` and
  stamped at head. Revisions are never replayed on a new database, so a
  revision may assume the schema it upgrades from.
* ``legacy``   - tables exist but there is no ``alembic_version`` row (SQLite
  only: a database from before Alembic). The frozen pre-Alembic chain
  (``legacy.py``) runs, then the database is stamped with ``BASELINE_REVISION``
  and upgraded to head.
* ``managed``  - already under Alembic. Upgraded to head.

SQLite accepts all three states (``upgrade_sqlite``). PostgreSQL accepts only
``empty`` and ``managed``: data from an older SQLite file enters PostgreSQL
through ``kanban-import-sqlite``, which upgrades a private snapshot first.

Every schema change from now on is a revision in ``versions/``.
"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

BASELINE_REVISION = "0001"
SCHEMA_LOCK = 712563020  # PostgreSQL advisory lock key serializing schema setup and import
SCRIPT_LOCATION = Path(__file__).resolve().parent


def make_config(connection=None) -> Config:
    """Build an Alembic config that needs no ini file (works from a wheel)."""
    cfg = Config()
    cfg.set_main_option("script_location", str(SCRIPT_LOCATION))
    if connection is not None:
        cfg.attributes["connection"] = connection
    return cfg


def detect_state(connection) -> str:
    """Return ``empty``, ``legacy`` or ``managed`` for a sync connection."""
    names = set(inspect(connection).get_table_names())
    if "alembic_version" in names:
        if connection.execute(text("SELECT 1 FROM alembic_version LIMIT 1")).first():
            return "managed"
        names.discard("alembic_version")
    names.discard("sqlite_sequence")
    return "legacy" if names else "empty"


def stamp(connection, revision: str = "head") -> None:
    command.stamp(make_config(connection), revision)


def upgrade(connection, revision: str = "head") -> None:
    command.upgrade(make_config(connection), revision)


async def upgrade_sqlite(engine, session_maker) -> str:
    """Create or upgrade a SQLite database and return the state it was found in.

    Each step commits on its own, as SQLite DDL does, so run it under the
    caller's startup lock (``db._sqlite_init_lock``) when several processes
    may start at once.
    """
    from agent_kanban_pm.db_migrations.legacy import run_legacy_migrations
    from agent_kanban_pm.models import Base

    async with engine.begin() as conn:
        state = await conn.run_sync(detect_state)

    if state == "empty":
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(stamp, "head")
    elif state == "legacy":
        # Pre-Alembic database: add any new tables, run the frozen chain, then
        # adopt Alembic at the baseline and apply anything newer.
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await run_legacy_migrations(engine, session_maker)
        async with engine.begin() as conn:
            await conn.run_sync(stamp, BASELINE_REVISION)
            await conn.run_sync(upgrade)
    else:
        async with engine.begin() as conn:
            await conn.run_sync(upgrade)
    return state
