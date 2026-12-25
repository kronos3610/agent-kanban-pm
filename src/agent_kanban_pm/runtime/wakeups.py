"""Commit hints that wake background workers. Workers always re-read durable rows after waking.

PostgreSQL delivers hints across processes with LISTEN/NOTIFY. SQLite has no
such channel, so a commit wakes only workers in the same process (the server
process runs every worker); any other process is found by the consumers' short
poll. ``stats["listener_connected"]`` is 1 only while a PostgreSQL listener is
attached, and consumers poll faster when it is 0.
"""

import asyncio
import logging
from collections import defaultdict

from sqlalchemy import event, text
from sqlalchemy.orm import Session

from agent_kanban_pm.runtime.concurrency import stats

logger = logging.getLogger(__name__)
_channels = defaultdict(dict)
_PENDING = "kanban_wakeups"  # Session.info key: channels to wake when the transaction commits
_LOGS = {
    "agent_activities",
    "task_logs",
    "agent_approvals",
    "agent_checkpoints",
    "orchestration_decisions",
    "server_logs",
}
_NOTIFY = {
    channel: text(f"SELECT pg_notify('{channel}', current_schema())")
    for channel in ("kanban_events", "kanban_launches", "kanban_logs")
}
NOTIFY_LOGS = _NOTIFY["kanban_logs"]


def _is_postgresql(bind) -> bool:
    return getattr(getattr(bind, "dialect", None), "name", "") == "postgresql"


def _wake(loop, channel) -> bool:
    ticket = _channels[loop].pop(channel, None)
    if ticket:
        ticket.set()
    return ticket is not None


@event.listens_for(Session, "after_flush")
def notify(session, _context):
    inserted = {obj.__tablename__ for obj in session.new if hasattr(obj, "__tablename__")}
    changed = inserted | {
        obj.__tablename__ for obj in (*session.dirty, *session.deleted) if hasattr(obj, "__tablename__")
    }
    channels = []
    if "outbox_events" in inserted:
        channels.append("kanban_events")
    if "launch_requests" in inserted:
        channels.append("kanban_launches")
    if changed & _LOGS:
        channels.append("kanban_logs")
    if not channels:
        return
    if _is_postgresql(session.get_bind()):
        for channel in channels:
            session.connection().execute(_NOTIFY[channel])
    else:
        session.info.setdefault(_PENDING, set()).update(channels)


@event.listens_for(Session, "after_commit")
def wake_after_commit(session):
    channels = session.info.pop(_PENDING, None)
    if not channels:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # a synchronous caller; its consumers poll
    for channel in channels:
        if _wake(loop, channel):
            stats["notifications"] += 1


@event.listens_for(Session, "after_soft_rollback")
def forget_after_rollback(session, previous_transaction):
    if previous_transaction.parent is None:
        session.info.pop(_PENDING, None)


async def notify_logs(db):
    """Tell log followers that rows were written through *db*; they see them once it commits."""
    if _is_postgresql(db.get_bind()):
        await db.execute(NOTIFY_LOGS)
    else:
        db.sync_session.info.setdefault(_PENDING, set()).add("kanban_logs")


def signal(channel):
    """Take a ticket before querying so commits during the query aren't lost."""
    loop = asyncio.get_running_loop()
    return _channels[loop].setdefault(channel, asyncio.Event())


async def wait(ticket, seconds):
    try:
        async with asyncio.timeout(seconds):
            await ticket.wait()
    except TimeoutError:
        pass


async def listen(ready=None):
    """Attach a PostgreSQL LISTEN connection.

    On SQLite there is nothing to attach: in-process wakeups work from the
    first commit, so *ready* is set at once and the call returns.
    """
    from agent_kanban_pm.db import engine

    if not _is_postgresql(engine):
        if ready is not None:
            ready.set()
        return
    import psycopg
    import psycopg.sql

    loop = asyncio.get_running_loop()
    args, params = engine.dialect.create_connect_args(engine.url)
    params.setdefault("connect_timeout", 5)
    params["autocommit"] = True
    try:
        while True:
            try:
                async with await psycopg.AsyncConnection.connect(*args, **params) as conn:
                    schema = (await (await conn.execute("SELECT current_schema()")).fetchone())[0]
                    for channel in ("kanban_events", "kanban_launches", "kanban_logs"):
                        await conn.execute(psycopg.sql.SQL("LISTEN {}").format(psycopg.sql.Identifier(channel)))
                    stats["listener_connected"] = 1
                    if ready is not None:
                        ready.set()
                    async for notice in conn.notifies():
                        if notice.payload == schema:
                            _wake(loop, notice.channel)
                            stats["notifications"] += 1
            except Exception:
                stats["listener_connected"] = 0
                logger.warning("Database listener unavailable, polling until reconnect", exc_info=True)
                await asyncio.sleep(5)
    finally:
        stats["listener_connected"] = 0
        _channels.pop(loop, None)
