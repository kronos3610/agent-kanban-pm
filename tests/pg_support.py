"""Test database backends. Never use the application's DATABASE_URL.

``KANBAN_TEST_BACKEND`` picks the backend for the whole run:

* ``sqlite`` (default) - every ``isolated_url()`` is a fresh file in a temp directory.
* ``postgresql`` - every ``isolated_url()`` is a fresh schema in the database named
  by ``KANBAN_TEST_DATABASE_URL`` (default ``postgresql:///postgres``); needs the
  ``postgres`` extra and a reachable server.

Tests that only make sense on PostgreSQL (``pg_notify``, advisory locks, importing
into PostgreSQL) use ``requires_postgresql`` and are skipped on SQLite.
"""

import os
import tempfile
import uuid
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine, make_url

BACKEND = os.environ.get("KANBAN_TEST_BACKEND", "sqlite").strip().lower()
if BACKEND not in {"sqlite", "postgresql"}:
    raise pytest.UsageError(f"KANBAN_TEST_BACKEND must be 'sqlite' or 'postgresql', not {BACKEND!r}")
IS_POSTGRESQL = BACKEND == "postgresql"
requires_postgresql = pytest.mark.skipif(
    not IS_POSTGRESQL, reason="needs a PostgreSQL server (KANBAN_TEST_BACKEND=postgresql)"
)

_admin = make_url(os.environ.get("KANBAN_TEST_DATABASE_URL", "postgresql:///postgres")).set(drivername="postgresql")
_schemas = []
_sqlite_dir = tempfile.TemporaryDirectory(prefix="agent-kanban-pm-tests-")


def _sqlite_pragmas(dbapi_connection, _record):
    """Engines the tests build themselves behave like the application's SQLite engine."""
    if "sqlite" not in type(dbapi_connection).__module__:
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA busy_timeout=10000")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


if not IS_POSTGRESQL:
    event.listen(Engine, "connect", _sqlite_pragmas)


def dsn(url):
    return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False).replace("+", "%20")


def sqlite_url(name=None):
    """A new, empty SQLite database file URL (async driver)."""
    return f"sqlite+aiosqlite:///{Path(_sqlite_dir.name) / (name or 'kanban-' + uuid.uuid4().hex + '.db')}"


def isolated_url():
    """A URL for a database nobody else uses, on the backend this run tests."""
    if not IS_POSTGRESQL:
        return sqlite_url()
    import psycopg
    import psycopg.sql

    schema = "kanban_test_" + uuid.uuid4().hex
    with psycopg.connect(dsn(_admin)) as conn:
        conn.execute(psycopg.sql.SQL("CREATE SCHEMA {}").format(psycopg.sql.Identifier(schema)))
    _schemas.append(schema)
    return (
        _admin.set(drivername="postgresql+psycopg")
        .update_query_dict({"options": "-c search_path=" + schema})
        .render_as_string(hide_password=False)
    )


def cleanup():
    if _schemas:
        import psycopg
        import psycopg.sql

        with psycopg.connect(dsn(_admin)) as conn:
            for schema in _schemas:
                conn.execute(psycopg.sql.SQL("DROP SCHEMA {} CASCADE").format(psycopg.sql.Identifier(schema)))
        _schemas.clear()
    _sqlite_dir.cleanup()
