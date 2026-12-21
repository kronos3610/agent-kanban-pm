"""Check that PostgreSQL is reachable before the server needs it.

Without this check, ``kanban run`` starts uvicorn and the first connection
attempt ends in a SQLAlchemy traceback. Here one short-lived connection turns
the usual setup mistakes (server not running, database missing, wrong login)
into a sentence that names the fix.

The check only runs ``SELECT 1``. It never writes, and the password is kept out
of every field of the result.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

import psycopg
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

DEFAULT_TIMEOUT = 5.0
_POSTGRES_PORT = 5432
_SETUP = "see README: Set up PostgreSQL"
# libpq reports connection-time failures as text without a SQLSTATE, so the
# classifier matches the server's wording. The SQLSTATE test is a second chance.
_MISSING_DATABASE = re.compile(r'database "[^"]*" does not exist')
_REJECTED_LOGIN = re.compile(r'authentication failed|no pg_hba\.conf entry|role "[^"]*" does not exist')
_UNREACHABLE = re.compile(
    r"connection refused|no such file or directory|could not translate host name"
    r"|name or service not known|network is unreachable"
)
_SQLSTATE_MISSING_DATABASE = "3D000"
_SQLSTATE_REJECTED_LOGIN = frozenset({"28000", "28P01"})


@dataclass(frozen=True)
class DatabaseCheck:
    """Outcome of one reachability check.

    Attributes:
        ok: True when a connection was made and ``SELECT 1`` ran.
        target: Where the check connected, written without the password.
        message: What happened, in one line.
        hint: What to do next. Empty when ``ok`` is true.
    """

    ok: bool
    target: str
    message: str
    hint: str = ""

    def line(self) -> str:
        """Return the result as one line, for lists such as ``kanban doctor``."""
        if self.ok:
            return f"PostgreSQL: connected to {self.target}"
        return f"PostgreSQL ({self.target}): {self.message}. {self.hint}"

    def report(self) -> str:
        """Return the failure as a short block of text for a terminal."""
        return f"Cannot use PostgreSQL ({self.target})\n  {self.message}\n  {self.hint}"


def _connection_parameters(url: URL) -> dict[str, str | int]:
    """Translate a SQLAlchemy URL into libpq keywords, as the psycopg dialect does."""
    parts = {
        "host": url.host,
        "port": url.port,
        "dbname": url.database,
        "user": url.username,
        "password": url.password,
    }
    params: dict[str, str | int] = {key: value for key, value in parts.items() if value is not None}
    for key, value in url.query.items():
        params[key] = value if isinstance(value, str) else value[-1]
    return params


def _describe(params: dict[str, str | int]) -> str:
    """Name the server and database without the password."""
    host = str(params.get("host", ""))
    database = params.get("dbname", "")
    if not host:
        return f"local socket, database {database}"
    if host.startswith("/"):
        return f"local socket {host}, database {database}"
    return f"{host}:{params.get('port', _POSTGRES_PORT)}/{database}"


def _explain(exc: psycopg.Error) -> str:
    """Return the driver's own explanation as one line."""
    lines = str(exc).strip().splitlines()
    text = " ".join((lines[0] if lines else type(exc).__name__).split())
    for prefix in ("connection failed: ", "connection is bad: "):
        text = text.removeprefix(prefix)
    if "FATAL:" in text:  # the server's words alone; the host is already in the target
        text = text.partition("FATAL:")[2].strip()
    return text.rstrip(".")


def _redact(text: str, password: object) -> str:
    """Blank whole-word copies of the password. libpq does not echo it; this is a second line of defence."""
    if not password:
        return text
    return re.sub(rf"(?<!\w){re.escape(str(password))}(?!\w)", "***", text)


def _failure(exc: psycopg.Error, params: dict[str, str | int], target: str, timeout: float) -> DatabaseCheck:
    """Classify a connection error and say what to do about it."""
    message = _explain(exc)
    lowered = message.lower()
    state = exc.sqlstate
    if state == _SQLSTATE_MISSING_DATABASE or _MISSING_DATABASE.search(lowered):
        name = shlex.quote(str(params.get("dbname", "")))
        hint = f"Create it with: createdb {name} ({_SETUP})."
    elif state in _SQLSTATE_REJECTED_LOGIN or _REJECTED_LOGIN.search(lowered):
        hint = "Check the user and password in DATABASE_URL."
    elif "timeout expired" in lowered:
        hint = f"No answer within {timeout:g}s. Check the host and port in DATABASE_URL and any firewall."
    elif _UNREACHABLE.search(lowered):
        hint = (
            "Start PostgreSQL, or point DATABASE_URL at a running server. "
            f"From a source checkout: docker compose up -d --wait postgres ({_SETUP})."
        )
    else:
        hint = f"Check DATABASE_URL and that PostgreSQL is running ({_SETUP})."
    return DatabaseCheck(ok=False, target=target, message=_redact(message, params.get("password")), hint=hint)


def check_database(url: str | None = None, timeout: float = DEFAULT_TIMEOUT) -> DatabaseCheck:
    """Connect to the configured PostgreSQL database and run ``SELECT 1``.

    Args:
        url: A SQLAlchemy URL. Defaults to the URL the server will use, which
            honours ``DATABASE_URL`` and a ``.env`` file in the working directory.
        timeout: Seconds to wait for the connection before giving up.

    Returns:
        A result that never contains the password.
    """
    from agent_kanban_pm.runtime.instance import get_database_url, normalize_database_url

    try:
        normalized = get_database_url() if url is None else normalize_database_url(url)
        params = _connection_parameters(make_url(normalized))
    except (ValueError, ArgumentError):
        return DatabaseCheck(
            ok=False,
            target="DATABASE_URL",
            message="DATABASE_URL is not a PostgreSQL URL",
            hint=(
                "Use postgresql://USER:PASSWORD@HOST:PORT/DATABASE. To move an old SQLite file, "
                "use kanban-import-sqlite (see README: Upgrade an existing SQLite installation)."
            ),
        )
    target = _describe(params)
    try:
        with psycopg.connect(**params, connect_timeout=max(1, round(timeout))) as connection:
            connection.execute("SELECT 1")
    except psycopg.Error as exc:
        return _failure(exc, params, target, timeout)
    return DatabaseCheck(ok=True, target=target, message="connected")
