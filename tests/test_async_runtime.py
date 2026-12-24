"""Concurrency, isolation, and PostgreSQL commit boundaries."""

import asyncio
import gzip
from contextlib import suppress
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from agent_kanban_pm.db import async_session_maker, init_db
from agent_kanban_pm.events import EventBus
from agent_kanban_pm.models import LaunchRequest, Project, ServerLog, Task, task_assignments
from agent_kanban_pm.runtime import scheduler, wakeups
from agent_kanban_pm.runtime.assignment_launcher import AssignmentLauncher
from agent_kanban_pm.runtime.concurrency import run_ordered, stats
from agent_kanban_pm.runtime.transcripts import BufferedTranscript
from agent_kanban_pm.ws import ConnectionManager
from test_reliability_boundaries import seed_task


async def test_bounded_monitor_preserves_resource_order():
    busy = set()
    seen = []
    peak = 0

    async def monitor(n):
        nonlocal peak
        assert n % 12 not in busy
        busy.add(n % 12)
        peak = max(peak, len(busy))
        await asyncio.sleep(0.002)
        seen.append(n)
        busy.remove(n % 12)

    await run_ordered(((n, (n % 12,)) for n in range(120)), monitor, limit=8, name="test")
    assert peak == 8
    assert stats["test_active"] == stats["test_waiting"] == 0
    for i in range(12):
        assert [n for n in seen if n % 12 == i] == list(range(i, 120, 12))


async def test_cancel_reclaims_worker_slots():
    started = asyncio.Event()

    async def slow(_):
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(run_ordered(((n, (n % 3,)) for n in range(20)), slow, limit=2, name="cancel"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stats["cancel_active"] == stats["cancel_waiting"] == 0


async def test_socket_overflow_only_disconnects_slow_client():
    class Socket:
        def __init__(self, slow=False):
            self.slow = slow
            self.received = []
            self.closed = asyncio.Event()

        async def accept(self):
            pass

        async def send_json(self, message):
            if self.slow:
                await asyncio.Event().wait()
            self.received.append(message)

        async def close(self, code, reason):
            assert code == 1013
            self.closed.set()

    manager = ConnectionManager()
    fast, slow = Socket(), Socket(True)
    await manager.connect(fast)
    await manager.connect(slow, 1)
    async with asyncio.timeout(2):
        for i in range(100):
            await manager.broadcast_to_project({"seq": i}, 1)
        await slow.closed.wait()
    assert manager.all_connections == {fast}
    assert fast.received == [{"seq": i} for i in range(100)]
    assert not manager.writers


async def test_only_committed_log_changes_wake_sse():
    await init_db()
    ready = asyncio.Event()
    listener = asyncio.create_task(wakeups.listen(ready))
    try:
        async with asyncio.timeout(5):
            await ready.wait()
            ticket = wakeups.signal("kanban_logs")
            async with async_session_maker() as db:
                db.add(ServerLog(created_at=datetime.now(UTC), severity="info", logger="test", message="rollback"))
                await db.flush()
                await db.rollback()
                await asyncio.sleep(0.1)
                assert not ticket.is_set()
                db.add(ServerLog(created_at=datetime.now(UTC), severity="info", logger="test", message="commit"))
                await db.commit()
            await ticket.wait()
            assert not wakeups.signal("kanban_logs").is_set()
    finally:
        listener.cancel()
        with suppress(asyncio.CancelledError):
            await listener


async def test_scheduler_isolates_skip_reasons_and_shared_workspaces(tmp_path, monkeypatch):
    targets = {}
    for name in ("shared", "shared", "independent"):
        task_id, owner = await seed_task()
        async with async_session_maker() as db:
            task = await db.get(Task, task_id)
            project = await db.get(Project, task.project_id)
            project.path = str(tmp_path / name)
            await db.execute(task_assignments.insert().values(task_id=task_id, entity_id=owner))
            event = EventBus().enqueue(db, "task_assigned", {"task_id": task_id, "entity_id": owner})
            await db.flush()
            row = LaunchRequest(task_id=task_id, agent_id=owner, stage_id=task.stage_id, event_id=event.id)
            db.add(row)
            await db.commit()
            targets[row.id] = task_id
    first, second, third = targets.values()
    started = []
    finished = []
    barrier = asyncio.Barrier(2)

    async def attempt(self, task_id, *args, **kwargs):
        if task_id not in targets.values():
            return
        started.append(task_id)
        self.last_skip = (f"blocked {task_id}", False)
        if task_id != second:
            await barrier.wait()
        finished.append(task_id)

    monkeypatch.setattr(AssignmentLauncher, "_launch_for_assignment", attempt)
    async with asyncio.timeout(5):
        await scheduler.dispatch_launches(AssignmentLauncher())
    assert set(started[:2]) == {first, third}
    assert finished.index(first) < finished.index(second)
    async with async_session_maker() as db:
        rows = (await db.scalars(select(LaunchRequest).where(LaunchRequest.id.in_(list(targets))))).all()
        assert all(r.last_error == f"blocked {r.task_id}" and not r.claim_token for r in rows)


def test_buffered_transcript_preserves_split_secrets(tmp_path):
    path = tmp_path / "test.gz"
    stream = BufferedTranscript(path)
    for n in range(150):
        stream.write(f"{n} token=part".encode())
        stream.write(b"two\n")
    stream.finish()
    assert gzip.decompress(path.read_bytes()).decode().splitlines() == [f"{n} token=[REDACTED]" for n in range(150)]


@pytest.mark.parametrize("worker", ["scheduler", "outbox"])
async def test_shutdown_during_renewal_cleanup(monkeypatch, worker):
    """Stopping a worker while a lease task exits must still stop the parent."""
    started, cleaning, released = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def claim():
        return [17], "lease"

    async def renew(ids, token):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await asyncio.Event().wait()

    async def dispatch(*args):
        await started.wait()

    async def release(ids, token):
        assert (ids, token) == ([17], "lease")
        released.set()

    if worker == "scheduler":
        monkeypatch.setattr(scheduler, "_claim_launches", claim)
        monkeypatch.setattr(scheduler, "_renew_launch_claim", renew)
        monkeypatch.setattr(scheduler, "_dispatch_one", dispatch)
        monkeypatch.setattr(scheduler, "_release_unprocessed_launch_claims", release)
        work = scheduler.dispatch_launches(object())
    else:
        from agent_kanban_pm.models import OutboxEvent

        await init_db()
        bus = EventBus()
        async with async_session_maker() as db:
            event = bus.enqueue(db, "shutdown_test", {})
            event.claim_token = "lease"
            await db.commit()

        async def claim_event():
            return [event.id], "lease"

        monkeypatch.setattr(bus, "_claim_pending", claim_event)
        monkeypatch.setattr(bus, "_renew_claim", renew)
        monkeypatch.setattr(bus, "_handle_event", dispatch)
        work = bus.dispatch_pending()

    async with asyncio.timeout(3):
        task = asyncio.create_task(work)
        await cleaning.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        if worker == "scheduler":
            assert released.is_set()
        else:
            async with async_session_maker() as db:
                pending = await db.get(OutboxEvent, event.id)
                assert pending.claim_token is None and pending.delivered_at is None
                await db.delete(pending)
                await db.commit()
