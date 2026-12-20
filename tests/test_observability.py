import gzip
import json
import logging
import os
import time
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

import tests_helper
from agent_kanban_pm.app import app
from agent_kanban_pm.db import async_session_maker
from agent_kanban_pm.models import ServerLog
from agent_kanban_pm.runtime.transcripts import Transcript, archive_path, redact
from agent_kanban_pm.services.observability import expire


def test_redacted_archive_and_log_readers(monkeypatch, tmp_path):
    monkeypatch.setenv("KANBAN_DATA_HOME", str(tmp_path))
    path = archive_path({"KANBAN_SESSION_ID": "42"})
    archive = Transcript(path)
    archive.write(b"running\nAPI_KEY=spl")
    label = b"PRIVATE KEY"
    archive.write(b"it-secret\n-----BEGIN " + label + b"-----\nabc123\n")
    archive.write(b"-----END " + label + b"-----\nfinished")
    archive.finish()
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        worker = client.post(
            "/entities/register/agent", headers=headers, json={"name": "logs-reader-test", "entity_type": "agent"}
        ).json()
        assert client.get("/logs", headers={"x-entity-id": str(worker["id"])}).status_code == 403
        logging.getLogger("agent_kanban_pm.check").error("Demo failure token=private-magic")

        for _ in range(25):
            result = client.get("/logs?source=server&severity=error&q=Demo%20failure", headers=headers)
            assert result.status_code == 200, result.text
            if result.json()["items"]:
                break
            time.sleep(0.1)
        assert result.json()["items"][0]["message"] == "Demo failure token=[REDACTED]"
        body = client.get("/logs/export?severity=error&q=Demo%20failure", headers=headers)
        assert json.loads(body.text.splitlines()[0]) == result.json()["items"][0]
        assert "private-magic" not in body.text
        assert client.get("/logs/transcripts?session_id=42", headers=headers).json()[0]["name"] == path.name
        data = gzip.decompress(client.get("/logs/transcripts/" + path.name, headers=headers).content)
        assert b"running" in data and b"finished" in data and b"split-secret" not in data and b"abc123" not in data
        assert client.get("/logs/transcripts/server.log", headers=headers).status_code == 404
        assert client.get("/logs", headers=headers).status_code == 200
    assert "supersecret" not in redact("postgresql://owner:supersecret@localhost/db Authorization: Bearer supersecret")


async def test_retention_opt_in(monkeypatch, tmp_path):
    monkeypatch.setenv("KANBAN_DATA_HOME", str(tmp_path))
    monkeypatch.delenv("KANBAN_LOG_RETENTION_DAYS", raising=False)
    from agent_kanban_pm.db import init_db

    await init_db()
    async with async_session_maker() as db:
        old = ServerLog(
            logger="test", severity="info", message="expired", created_at=datetime.now(UTC) - timedelta(days=4)
        )
        db.add(old)
        await db.commit()
    await expire()
    async with async_session_maker() as db:
        assert await db.get(ServerLog, old.id)
    path = archive_path({"KANBAN_SESSION_ID": "987654"})
    Transcript(path).write(b"hello\n")
    os.utime(path, (1, 1))
    monkeypatch.setenv("KANBAN_TRANSCRIPT_RETENTION_DAYS", "2")
    monkeypatch.setenv("KANBAN_LOG_RETENTION_DAYS", "2")
    await expire()
    async with async_session_maker() as db:
        assert not await db.get(ServerLog, old.id)
    assert not path.exists()
