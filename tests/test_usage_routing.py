from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

from fastapi.testclient import TestClient
from sqlalchemy import select

import tests_helper
from agent_kanban_pm.app import app
from agent_kanban_pm.db import async_session_maker
from agent_kanban_pm.models import (
    AgentSession,
    AgentSessionStatus,
    ApprovalStatus,
    Entity,
    EntityType,
    Project,
    Role,
    UsageRecord,
)
from agent_kanban_pm.runtime.routing import RouteCandidate, choose_route
from agent_kanban_pm.runtime.usage_collectors import _collect_claude, _collect_codex


def test_ordered_routing_keeps_primary_when_quota_is_unknown():
    decision = choose_route(
        [RouteCandidate("claude"), RouteCandidate("codex")],
        available={"claude": True, "codex": True},
        used_percent={"claude": None, "codex": 10},
    )
    assert decision.agent == "claude"
    assert "quota unavailable" in decision.reason


def test_ordered_routing_uses_explicit_fallback_when_primary_is_low():
    decision = choose_route(
        [RouteCandidate("claude"), RouteCandidate("copilot", "gpt-5")],
        available={"claude": True, "copilot": True},
        used_percent={"claude": 96, "copilot": 25},
        min_headroom_percent=10,
    )
    assert decision.agent == "copilot"
    assert decision.model == "gpt-5"
    assert decision.rejected == ("claude: 4.0% headroom",)


def test_headroom_routing_selects_most_available_configured_agent():
    decision = choose_route(
        [RouteCandidate("claude"), RouteCandidate("codex"), RouteCandidate("copilot")],
        available={"claude": True, "codex": True, "copilot": True},
        used_percent={"claude": 70, "codex": 20, "copilot": 40},
        strategy="headroom",
    )
    assert decision.agent == "codex"


def test_codex_collector_extracts_only_numeric_telemetry(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    workspace = str(tmp_path / "worktree")
    log_dir = tmp_path / ".codex" / "sessions" / "2026" / "09" / "20"
    log_dir.mkdir(parents=True)
    events = [
        {"type": "session_meta", "payload": {"id": "codex-run", "cwd": workspace, "private": "never store"}},
        {"type": "turn_context", "payload": {"model": "gpt-test", "prompt": "secret"}},
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": 120,
                        "cached_input_tokens": 30,
                        "output_tokens": 25,
                        "reasoning_output_tokens": 5,
                    }
                },
                "rate_limits": {"primary": {"used_percent": 76, "window_minutes": 300, "resets_at": 1_800_000_000}},
            },
        },
    ]
    (log_dir / "rollout-test.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    now = datetime.now(UTC).replace(tzinfo=None)
    snapshot = _collect_codex(workspace, now, now)
    assert snapshot.external_session_id == "codex-run"
    assert snapshot.model == "gpt-test"
    assert snapshot.input_tokens == 120
    assert snapshot.cache_read_tokens == 30
    assert snapshot.quotas[0]["used_percent"] == 76
    assert not hasattr(snapshot, "prompt")


def test_claude_collector_sums_assistant_usage(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    workspace = str(tmp_path / "worktree")
    log_dir = tmp_path / ".claude" / "projects" / "demo"
    log_dir.mkdir(parents=True)
    events = [
        {"type": "user", "cwd": workspace, "sessionId": "claude-run", "message": "secret"},
        {
            "type": "assistant",
            "cwd": workspace,
            "sessionId": "claude-run",
            "message": {
                "model": "claude-test",
                "content": "private",
                "usage": {"input_tokens": 10, "output_tokens": 4, "cache_read_input_tokens": 2},
            },
        },
        {
            "type": "assistant",
            "cwd": workspace,
            "sessionId": "claude-run",
            "message": {
                "model": "claude-test",
                "usage": {"input_tokens": 7, "output_tokens": 3, "cache_creation_input_tokens": 5},
            },
        },
    ]
    (log_dir / "session.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    now = datetime.now(UTC).replace(tzinfo=None)
    snapshot = _collect_claude(workspace, now, now)
    assert snapshot.external_session_id == "claude-run"
    assert snapshot.input_tokens == 17
    assert snapshot.output_tokens == 7
    assert snapshot.cache_read_tokens == 2
    assert snapshot.cache_write_tokens == 5


def test_claude_prices_cached_input_once_and_ignores_synthetic_messages(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    path = tmp_path / "projects" / "example" / "claude-test.jsonl"
    path.parent.mkdir(parents=True)
    event = {"type": "assistant", "cwd": str(tmp_path), "sessionId": "claude-test"}
    message = {
        "id": "answer",
        "model": "claude-fable-5-2",
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_read_input_tokens": 1000,
            "cache_creation_input_tokens": 50,
            "cache_creation": {"ephemeral_1h_input_tokens": 10},
        },
    }
    messages = [
        message,
        message,
        {"id": "placeholder", "model": "<synthetic>", "usage": {"input_tokens": 0, "output_tokens": 0}},
    ]
    path.write_text("".join(json.dumps({**event, "message": m}) + "\n" for m in messages))
    now = datetime.now(UTC)
    row = _collect_claude(str(tmp_path), now, now, binding="claude-test")
    assert row.input_tokens + row.cache_read_tokens + row.cache_write_tokens == 1150
    assert row.output_tokens == 20
    assert row.cost_source == "priced"
    assert row.cost_usd == (100 * 8 + 20 * 40 + 1000 * 0.2 + 40 * 10 + 10 * 16) / 1_000_000


def test_usage_reports_are_authenticated_and_idempotent(tmp_path):
    with TestClient(app) as client:
        owner, headers = tests_helper.local_owner_headers(client)

        async def seed():
            async with async_session_maker() as db:
                agent = Entity(
                    name="usage-agent",
                    entity_type=EntityType.AGENT,
                    role=Role.WORKER,
                    is_active=True,
                )
                project = Project(
                    name="Usage project",
                    path=str(tmp_path),
                    creator_id=owner["id"],
                    approval_status=ApprovalStatus.APPROVED,
                )
                retired = Entity(name="gemini", entity_type=EntityType.AGENT, role=Role.WORKER, is_active=False)
                db.add_all([agent, project, retired])
                await db.flush()
                run = AgentSession(
                    agent_id=agent.id,
                    project_id=project.id,
                    workspace_path=str(tmp_path),
                    assigned_role="worker",
                    status=AgentSessionStatus.DONE,
                    ended_at=datetime.now(UTC),
                )
                db.add(run)
                db.add(
                    AgentSession(
                        agent_id=retired.id,
                        project_id=project.id,
                        workspace_path=str(tmp_path),
                        status=AgentSessionStatus.DONE,
                        ended_at=datetime.now(UTC),
                    )
                )
                await db.commit()
                return project.id, run.id

        project_id, session_id = asyncio.run(seed())
        first = client.post(
            f"/agents/sessions/{session_id}/usage",
            headers=headers,
            json={"input_tokens": 100, "output_tokens": 20, "model": "model-a"},
        )
        assert first.status_code == 200, first.text
        second = client.post(
            f"/agents/sessions/{session_id}/usage",
            headers=headers,
            json={"input_tokens": 150, "output_tokens": 30, "model": "model-a"},
        )
        assert second.status_code == 200, second.text
        assert second.json()["id"] == first.json()["id"]

        quota = client.post(
            "/agents/quota",
            headers=headers,
            json={"cli": "usage-agent", "used_percent": 82, "window": "primary"},
        )
        assert quota.status_code == 201, quota.text

        rows = client.get(f"/agents/usage?project_id={project_id}", headers=headers).json()
        assert "gemini" not in {item["cli"] for item in rows}
        row = next(item for item in rows if item["cli"] == "usage-agent")
        assert row["input_tokens"] == 150
        assert row["output_tokens"] == 30
        assert row["total_tokens"] == 180
        assert row["quota"]["remaining_percent"] == 18

        async def count_records():
            async with async_session_maker() as db:
                return len(
                    (await db.execute(select(UsageRecord).where(UsageRecord.session_id == session_id))).scalars().all()
                )

        assert asyncio.run(count_records()) == 1

        # A second telemetry source must not duplicate a cumulative session total.
        url = f"/agents/sessions/{session_id}/usage"
        for source in ("reported", "transcript"):
            result = client.post(
                url,
                headers=headers,
                json={
                    "source": source,
                    "model": "gpt-5.4",
                    "input_tokens": 1000000,
                    "cache_read_tokens": 200000,
                    "output_tokens": 100000,
                    "reasoning_tokens": 60000,
                },
            )
            assert result.status_code == 200

        def usage():
            return next(
                r
                for r in client.get(f"/agents/usage?project_id={project_id}", headers=headers).json()
                if r["cli"] == "usage-agent"
            )

        record = usage()
        assert record["total_tokens"] == 1100000
        assert record["cost_source"] == "priced"
        assert record["cost_usd"] == 3.55
        assert record["sources"] == ["reported"]
        assert client.post(url, headers=headers, json={"cost_usd": 0.25}).status_code == 200
        assert usage()["total_tokens"] == 1100000
        assert usage()["reported_cost_usd"] == 0.25
        assert usage()["estimated_cost_usd"] is None

        # A delayed client cannot silently replace a newer cumulative measurement.
        assert client.post(url, headers=headers, json={"input_tokens": 120}).status_code == 409
        assert client.post(url, headers=headers, json={"reasoning_tokens": 150000}).status_code == 409
        assert client.post(url, headers=headers, json={"prompt": "not telemetry"}).status_code == 422
        assert client.post(url, headers=headers, json={"input_tokens": 2**63}).status_code == 422
        assert client.post(url, headers=headers, json={"cost_usd": 0.25}).json()["changed"] is False
        assert usage()["total_tokens"] == 1100000
        aid = record["agent_id"]
        assert client.get(f"/agents/{aid}/models?project_id={project_id}", headers=headers).json()["models"] == [
            "gpt-5.4",
            "model-a",
        ]
        assert client.get(f"/agents/{aid}/models?project_id=99999999", headers=headers).json()["models"] == []
        assert client.get(f"/agents/{owner['id']}/capabilities", headers=headers).status_code == 404
        price = client.get("/pricing", headers=headers).json()
        assert price["rates"]["gpt-5.4"]["long_context_above"] == 272000
        assert price["rates"]["claude-sonnet-4-6"]["write_1h"] == 6


def test_native_telemetry_and_rates():
    from agent_kanban_pm.runtime.native_usage import agy_generation, pane_usage, parse_quota
    from agent_kanban_pm.runtime.pricing import estimate

    # generation { usage { uncached:20, out:10, cached:5, thinking:4, answer:6 }, model }
    generation = b"\x22\x0a\x10\x14\x18\x0a\x28\x05\x48\x04\x50\x06\x9a\x01\x0dgemini-4-neon"
    blob = b"\x0a" + bytes([len(generation)]) + generation
    assert agy_generation(blob) == ("gemini-4-neon", 25, 10, 5, 4)
    assert agy_generation(blob[:-1]) is None
    assert agy_generation(b"") is None
    assert estimate("gemini-4-neon", 25, 10, 5) == 0.00021075
    assert estimate("anthropic/claude-sonnet-4-6", 1000000, 1000000, 100000, 100000) == 17.805
    assert estimate("default", 123, 15) is None
    assert estimate("gpt-6.3-astra", 1000000, 1000000, request_input=300000) == 76
    assert estimate("gpt-6.3-astra", 1000000, 1000000) == 48
    assert estimate("claude-opus-5-5", 1000000, 0, 0, 1000000, hour_writes=1000000) == 8
    assert estimate("gpt-5.4", 5, 1, 6) is None
    buckets = [
        {"id": "gemini-5h", "remaining_fraction": 0.25, "window": "5h"},
        {"id": "gemini-weekly", "remaining_fraction": 0.4, "window": "weekly"},
    ]
    quotas = parse_quota({"command": {"data": {"groups": [{"buckets": buckets}]}}})
    assert quotas[-1]["window"] == "primary"
    assert quotas[-1]["used_percent"] == 75
    assert pane_usage("aider", ["Tokens: 1k sent. Cost: $0.10 message, $0.25 session."]) == {"cost_usd": 0.25}
    assert pane_usage("continue", ["Tokens: 20"]) is None


def test_codex_live_binding_and_reconciliation(tmp_path, monkeypatch):
    from agent_kanban_pm.runtime.usage_collectors import collect_session_usage

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "sessions").mkdir()
    marker = "Kanban usage ID: 00000000-0000-0000-0000-000000000001"

    def write(name, count, tag):
        events = [
            {"type": "session_meta", "payload": {"cwd": str(tmp_path), "id": name}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": tag}},
            {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"input_tokens": count, "output_tokens": 10, "reasoning_output_tokens": 4}
                    },
                },
            },
        ]
        (tmp_path / "sessions" / f"rollout-{name}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))

    with TestClient(app) as client:
        owner, headers = tests_helper.local_owner_headers(client)

        async def seed():
            async with async_session_maker() as db:
                agent = Entity(name="codex", entity_type=EntityType.AGENT, role=Role.WORKER)
                project = Project(
                    name="live", path=str(tmp_path), creator_id=owner["id"], approval_status=ApprovalStatus.APPROVED
                )
                db.add_all([agent, project])
                await db.flush()
                run = AgentSession(
                    agent_id=agent.id,
                    project_id=project.id,
                    workspace_path=str(tmp_path),
                    status=AgentSessionStatus.ACTIVE,
                    launch_spec_json=json.dumps({"args": ["codex", marker]}),
                )
                db.add(run)
                await db.flush()
                ids = project.id, run.id
                await db.commit()
                return ids

        pid, sid = asyncio.run(seed())
        (tmp_path / "models_cache.json").write_text(
            json.dumps(
                {"models": [{"slug": "catalog-only", "visibility": "list"}, {"slug": "hidden", "visibility": "hide"}]}
            )
        )
        write("correct", 50, marker)
        write("other", 9999, "unrelated")
        now = datetime.now(UTC)
        assert _collect_codex(str(tmp_path), now, now) is None
        for n in (50, 100, 100):
            write("correct", n, marker)
            asyncio.run(collect_session_usage(sid))
            usage = client.get(f"/agents/usage?project_id={pid}", headers=headers).json()
            item = next(r for r in usage if r["cli"] == "codex")
            assert item["total_tokens"] == n + 10
            assert item["approximate_sessions"] == 0
            assert item["token_sessions"] == 1
            assert item["models"] == ["gpt-5.4"]

        config = tmp_path / "config.toml"
        for model in ("future-1", "future-2"):
            config.write_text(f'model = "{model}"\n')
            usage = client.get(f"/agents/usage?project_id={pid}", headers=headers).json()
            item = next(r for r in usage if r["cli"] == "codex")
            assert item["default_model"] == model
            assert item["models"] == ["gpt-5.4"]
        with (tmp_path / "sessions" / "rollout-correct.jsonl").open("a") as transcript:
            transcript.write(json.dumps({"type": "turn_context", "payload": {"model": "future-live"}}) + "\n")
        asyncio.run(collect_session_usage(sid))
        usage = client.get(f"/agents/usage?project_id={pid}", headers=headers).json()
        item = next(r for r in usage if r["cli"] == "codex")
        assert item["models"] == ["future-live", "gpt-5.4"]
        assert item["available_models"] == ["catalog-only"]
        catalog = client.get(f"/agents/{item['agent_id']}/models?project_id={pid}", headers=headers).json()
        assert catalog["models"] == item["models"]
        assert catalog["available_models"] == item["available_models"]
        assert catalog["adapter_models"] == []
        assert item["total_tokens"] == 110
        sessions = client.get(f"/agents/sessions?project_id={pid}", headers=headers).json()
        assert next(s for s in sessions if s["id"] == sid)["observed_models"] == item["models"]


def test_sqlite_readers_and_copilot(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    from agent_kanban_pm.runtime.pricing import estimate
    from agent_kanban_pm.runtime.usage_collectors import _collect

    now = datetime.now(UTC)
    workspace = str(tmp_path)
    monkeypatch.setenv("XDG_DATA_HOME", workspace)
    monkeypatch.setenv("HOME", workspace)

    def seed(name, schema, values):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE " + schema)
            db.execute(
                "INSERT INTO " + schema.split("(")[0] + " VALUES (" + ",".join("?" for _ in values) + ")", values
            )
            db.commit()

    seed(
        "opencode/opencode.db",
        "session(id,directory,parent_id,time_created,model,cost,tokens_input,tokens_output,tokens_cache_read,tokens_cache_write,tokens_reasoning)",
        ("abc", workspace, None, now.timestamp() * 1000, '{"modelID":"gpt-5.4"}', 0.31, 10, 20, 30, 40, 5),
    )
    row = _collect("opencode", workspace, now, now)
    assert (row.input_tokens, row.output_tokens, row.cost_usd, row.model) == (80, 25, 0.31, "gpt-5.4")
    assert _collect("opencode", workspace + "x", now, now) is None
    with closing(sqlite3.connect(tmp_path / "opencode/opencode.db")) as db:
        db.execute("CREATE TABLE message(session_id,data)")
        for model in ("actual-a", "actual-b"):
            db.execute("INSERT INTO message VALUES(?,?)", ("abc", json.dumps({"role": "assistant", "modelID": model})))
        db.commit()
    assert _collect("opencode", workspace, now, now).observed_models == ["actual-a", "actual-b"]
    seed(
        "goose/sessions/sessions.db",
        "sessions(id,working_dir,created_at,accumulated_input_tokens,accumulated_output_tokens)",
        ("goose", workspace, now.isoformat(), 42, 7),
    )
    assert _collect("goose", workspace, now, now).input_tokens == 42
    seed(".crush/crush.db", "sessions(id,parent_session_id,created_at,cost)", ("crush", None, now.timestamp(), 0.87))
    assert _collect("crush", workspace, now, now).cost_usd == 0.87
    path = tmp_path / ".copilot/session-state/test/events.jsonl"
    path.parent.mkdir(parents=True)
    events = [
        {"type": "session.start", "data": {"context": {"cwd": workspace}}},
        {
            "type": "session.shutdown",
            "data": {
                "modelMetrics": {
                    "claude-sonnet-5": {
                        "usage": {"inputTokens": 90, "outputTokens": 15, "reasoningTokens": 6, "cacheReadTokens": 30}
                    }
                }
            },
        },
    ]
    path.write_text("".join(json.dumps(event) + "\n" for event in events))
    row = _collect("copilot", workspace, now, now)
    assert row.model == "claude-sonnet-5"
    assert row.input_tokens + row.output_tokens == 105
    assert row.attribution == "approximate"
    for cli in ("cursor", "continue", "unknown"):
        assert _collect(cli, workspace, now, now) is None
    assert estimate("gemini-3.8-flash", 1000000, 1000000, observed=datetime(2026, 12, 31, tzinfo=UTC)) == 4.5
    assert estimate("gemini-3.8-flash", 1000000, 1000000, observed=datetime(2027, 1, 1, tzinfo=UTC)) == 9
