"""Bounded, non-blocking capture of server diagnostics and opt-in retention."""

import asyncio
import logging
import os
import queue
import traceback
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, insert, select

from agent_kanban_pm.db import async_session_maker
from agent_kanban_pm.models import AgentActivity, AgentSession, ServerLog
from agent_kanban_pm.runtime.concurrency import stats
from agent_kanban_pm.runtime.transcripts import FILE_NAME, archive_dir, redact
from agent_kanban_pm.runtime.wakeups import NOTIFY_LOGS


def retention_days():
    def days(key):
        try:
            return max(0, min(36500, int(os.getenv(key, "0"))))
        except ValueError:
            return 0

    return {"logs": days("KANBAN_LOG_RETENTION_DAYS"), "transcripts": days("KANBAN_TRANSCRIPT_RETENTION_DAYS")}


def archives():
    root = archive_dir()
    return [p for p in root.glob("*.txt.gz") if FILE_NAME.fullmatch(p.name) and not p.is_symlink() and p.is_file()]


def _expire_files(cutoff, active):
    for path in archives():
        if path.name.startswith("session-") and int(path.name.split("-")[1]) in active:
            continue
        try:
            if path.stat().st_mtime < cutoff.timestamp():
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            continue


async def expire():
    days = retention_days()
    now = datetime.now(UTC)
    if days["logs"]:
        before = now - timedelta(days=days["logs"])
        async with async_session_maker() as db:
            for model in (ServerLog, AgentActivity):
                await db.execute(delete(model).where(model.created_at < before))
            await db.commit()
    if days["transcripts"]:
        async with async_session_maker() as db:
            active = set(await db.scalars(select(AgentSession.id).where(AgentSession.ended_at.is_(None))))
        await asyncio.to_thread(_expire_files, now - timedelta(days=days["transcripts"]), active)


def _mask(rows):
    for row in rows:
        row["message"] = redact(row["message"])[:16000]


class LogWriter(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.pending = queue.Queue(maxsize=2048)
        self.dropped = 0

    def emit(self, record):
        try:
            severity = record.levelname.lower()
            if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
                _, method, path, _, status = record.args
                path = path.partition("?")[0]
                if path.startswith(("/logs", "/static/", "/health")):
                    return
                severity = "error" if status >= 500 else "warning" if status >= 400 else "info"
                message = f"{method} {path} · HTTP {status}"
            else:
                message = record.getMessage()
            if record.exc_info:
                message += "\n" + "".join(traceback.format_exception(*record.exc_info, limit=12))
            self.pending.put_nowait(
                {
                    "created_at": datetime.fromtimestamp(record.created, UTC),
                    "logger": record.name[:200],
                    "severity": severity[:12],
                    "message": message[:64000],
                }
            )
        except Exception:
            self.dropped += 1

    async def flush_batch(self):
        rows = []
        while len(rows) < 200 and not self.pending.empty():
            rows.append(self.pending.get_nowait())
        stats["logs_queued"] = self.pending.qsize()
        if self.dropped:
            stats["logs_dropped"] += self.dropped
            rows.append(
                {
                    "created_at": datetime.now(UTC),
                    "logger": "kanban.logs",
                    "severity": "warning",
                    "message": f"{self.dropped} server log events were dropped",
                }
            )
            self.dropped = 0
        if rows:
            try:
                await asyncio.to_thread(_mask, rows)
                async with async_session_maker() as db:
                    await db.execute(insert(ServerLog), rows)
                    await db.execute(NOTIFY_LOGS)
                    await db.commit()
            except Exception:
                self.dropped += len(rows)

    async def run(self):
        next_cleanup = 0
        while True:
            await asyncio.sleep(0.5)
            if asyncio.get_running_loop().time() >= next_cleanup:
                next_cleanup = asyncio.get_running_loop().time() + 3600
                try:
                    await expire()
                except Exception:
                    logging.getLogger(__name__).exception("Log retention failed")
            await self.flush_batch()


@asynccontextmanager
async def server_logging():
    writer = LogWriter()
    app_logger = logging.getLogger("agent_kanban_pm")
    previous = app_logger.level
    app_logger.setLevel(logging.INFO)
    sources = [app_logger, logging.getLogger("uvicorn.error"), logging.getLogger("uvicorn.access")]
    for source in sources:
        source.addHandler(writer)
    worker = asyncio.create_task(writer.run())
    try:
        app_logger.info("Kanban server ready")
        yield
    finally:
        app_logger.info("Kanban server stopping")
        for source in sources:
            source.removeHandler(writer)
        app_logger.setLevel(previous)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        while not writer.pending.empty():
            await writer.flush_batch()
        writer.close()
