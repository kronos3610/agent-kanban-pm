"""One-line explanations for database start-up problems.

This module imports no driver and creates no engine, so the CLI can use it
even when ``agent_kanban_pm.db`` itself cannot be imported (a malformed
``DATABASE_URL`` or a missing PostgreSQL driver).

Typical use from a command that boots the server::

    from agent_kanban_pm.db_errors import DatabaseSetupError, preflight

    try:
        preflight()
    except DatabaseSetupError as exc:
        sys.exit(str(exc))
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

POSTGRES_EXTRA = 'pip install "agent-kanban-pm[postgres]"'
USE_SQLITE = "or unset DATABASE_URL to use the built-in SQLite database"


class DatabaseSetupError(RuntimeError):
    """The configured database cannot be used. ``str(exc)`` says why and how to fix it."""


def redact_url(url) -> str:
    """Return *url* with any password hidden, safe to print or log."""
    from sqlalchemy.engine import make_url

    try:
        return make_url(str(url)).render_as_string(hide_password=True)
    except Exception:
        return "<unparseable DATABASE_URL>"


def _chain(exc):
    """Yield *exc* and everything it wraps, without looping on cycles."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def _sqlite_path(url) -> str:
    from sqlalchemy.engine import make_url

    try:
        return make_url(str(url)).database or "the SQLite database"
    except Exception:
        return "the SQLite database"


def _first_line(exc) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0].strip()


def _describe_sqlite(err, url) -> str | None:
    path = _sqlite_path(url)
    text = str(err).lower()
    if "unable to open" in text:
        return (
            f"Cannot open the SQLite database {path}. Check that its folder exists and is writable, "
            "or set DATABASE_URL to another path."
        )
    if "locked" in text:
        return (
            f"The SQLite database {path} is locked by another process. Stop the other Kanban server "
            "using it, or set DATABASE_URL to a different file."
        )
    if "readonly" in text or "read-only" in text:
        return f"The SQLite database {path} is read-only. Fix its permissions or set DATABASE_URL to another path."
    if "not a database" in text or "malformed" in text:
        return (
            f"{path} is not a valid SQLite database (corrupt or not a Kanban file). "
            "Restore a backup or choose another DATABASE_URL."
        )
    return None


def _describe_one(err, url) -> str | None:
    if isinstance(err, DatabaseSetupError):
        return str(err)
    module = type(err).__module__.split(".")[0]
    name = type(err).__name__
    if isinstance(err, ModuleNotFoundError):
        driver = (err.name or "").split(".")[0]
        if driver == "psycopg":
            return (
                "DATABASE_URL points to PostgreSQL but the psycopg driver is not installed. "
                f"Install it with {POSTGRES_EXTRA}, {USE_SQLITE}."
            )
        if driver == "aiosqlite":
            return (
                "The SQLite driver 'aiosqlite' is not installed. Reinstall with: pip install --upgrade agent-kanban-pm"
            )
    if module == "sqlalchemy" and name in {"NoSuchModuleError", "ArgumentError"}:
        return (
            "DATABASE_URL is not a valid database URL. Use sqlite:///path/to/kanban.db "
            f"or postgresql://user:password@host/dbname, {USE_SQLITE}."
        )
    if module == "psycopg" and name == "OperationalError":
        return f"Cannot connect to PostgreSQL ({_first_line(err)}). Start the server, fix DATABASE_URL, {USE_SQLITE}."
    if module == "sqlite3" and name in {"OperationalError", "DatabaseError"}:
        return _describe_sqlite(err, url)
    return None


def describe_connection_error(exc: BaseException, url: str | None = None) -> str | None:
    """Explain a database start-up failure in one line, or return ``None`` if it is not one.

    Recognises a missing PostgreSQL driver, an unreachable PostgreSQL server, a
    malformed ``DATABASE_URL`` and the common SQLite file problems (cannot open,
    locked, read-only, not a database). *url* defaults to ``$DATABASE_URL``.
    The message never contains the password.
    """
    url = url or os.getenv("DATABASE_URL") or ""
    return next((message for err in _chain(exc) if (message := _describe_one(err, url))), None)


async def _ping(engine) -> None:
    from sqlalchemy import text

    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


def preflight() -> None:
    """Open the configured database once and raise ``DatabaseSetupError`` with a fix if that fails.

    Call this before starting the server so a user sees one actionable line
    instead of a traceback. For SQLite it creates the database file's folder.
    Run it outside an event loop (it uses ``asyncio.run``).
    """
    try:
        from agent_kanban_pm import db

        if db.IS_SQLITE and db.engine.url.database not in {None, "", ":memory:"}:
            folder = Path(db.engine.url.database).expanduser().parent
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise DatabaseSetupError(
                    f"Cannot create the folder {folder} for the SQLite database ({exc.strerror}). "
                    "Fix its permissions or set DATABASE_URL to another path."
                ) from exc
        asyncio.run(_ping(db.engine))
    except DatabaseSetupError:
        raise
    except Exception as exc:
        message = describe_connection_error(exc)
        if message is None:
            raise
        raise DatabaseSetupError(message) from exc
