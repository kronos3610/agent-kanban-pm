"""PostgreSQL commit hints. Workers always re-read durable rows after waking."""

import asyncio
import logging
from collections import defaultdict

import psycopg
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from agent_kanban_pm.runtime.concurrency import stats

logger = logging.getLogger(__name__)
_channels = defaultdict(dict)
_LOGS = {
    "agent_activities",
    "task_logs",
    "agent_approvals",
    "agent_checkpoints",
    "orchestration_decisions",
    "server_logs",
}
NOTIFY_LOGS = text("SELECT pg_notify('kanban_logs', current_schema())")


@event.listens_for(Session, "after_flush")
def notify(session, _context):
    if session.get_bind().dialect.name != "postgresql":
        return
    inserted = {obj.__tablename__ for obj in session.new if hasattr(obj, "__tablename__")}
    changed = inserted | {
        obj.__tablename__ for obj in (*session.dirty, *session.deleted) if hasattr(obj, "__tablename__")
    }
    if "outbox_events" in inserted:
        session.connection().execute(text("SELECT pg_notify('kanban_events', current_schema())"))
    if "launch_requests" in inserted:
        session.connection().execute(text("SELECT pg_notify('kanban_launches', current_schema())"))
    if changed & _LOGS:
        session.connection().execute(NOTIFY_LOGS)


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
    from agent_kanban_pm.db import engine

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
                            ticket = _channels[loop].pop(notice.channel, None)
                            if ticket:
                                ticket.set()
                            stats["notifications"] += 1
            except Exception:
                stats["listener_connected"] = 0
                logger.warning("Database listener unavailable, polling until reconnect", exc_info=True)
                await asyncio.sleep(5)
    finally:
        stats["listener_connected"] = 0
        _channels.pop(loop, None)
