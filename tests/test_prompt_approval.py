"""Interactive CLI menus must become actionable Kanban approvals."""

import pytest
from sqlalchemy import select

from agent_kanban_pm.db import async_session_maker, init_db
from agent_kanban_pm.models import (
    AgentApproval,
    AgentApprovalStatus,
    AgentSession,
    AgentSessionStatus,
    ApprovalStatus,
    ApprovalType,
    Entity,
    EntityType,
    Project,
    Role,
    Task,
    TaskStatus,
)
from agent_kanban_pm.runtime import process_launcher, role_supervisor, session_streamer
from agent_kanban_pm.runtime.prompt_patterns import (
    approval_message,
    detect_prompt,
    prompt_identity,
)

CHROME_PANE = """● Skill(claude-in-chrome)
  ⎿  Initializing…
────────────────────────────────────────────────────────────────────────────────
 Claude wants to use your browser

  This task could use your Chrome browser. The Claude in Chrome extension lets
  Claude navigate sites, click buttons, and fill forms in your existing
  session.

    Install extension  Opens the install page in Chrome
  ❯ Not now            Continue without browser tools
    Don't ask again    Revisit anytime with /chrome
"""


def test_browser_menu_is_detected_by_both_supervisors():
    expected = ("external_access", "keys:Up,Enter", "keys:Enter")
    for detector in (detect_prompt, role_supervisor.detect_prompt):
        detection = detector(CHROME_PANE)
        assert detection is not None
        assert detection[1:] == expected
        assert "Claude wants to use your browser" in detection[0]
    selected_install = CHROME_PANE.replace("    Install extension", "  ❯ Install extension").replace(
        "  ❯ Not now", "    Not now"
    )
    assert detect_prompt(selected_install)[1:] == ("external_access", "keys:Enter", "keys:Down,Enter")
    assert prompt_identity(detect_prompt(selected_install)[0]) == prompt_identity(detection[0])
    assert detect_prompt("● Running tests\n❯\n  auto mode on") is None
    unfamiliar = "Choose how to proceed\n    Try again\n  ❯ Wait here\n    Cancel\n"
    assert detect_prompt(unfamiliar)[1:] == ("other", "keys:Enter", "keys:Escape")
    assert "Approve selects the highlighted choice" in approval_message(unfamiliar, "other")


def test_menu_reply_uses_keys_not_literal_text(monkeypatch):
    sent = []
    monkeypatch.setattr(process_launcher, "tmux_available", lambda: True)
    monkeypatch.setattr(
        process_launcher.subprocess,
        "run",
        lambda args, **kwargs: sent.append(args),
    )
    process_launcher.send_prompt_reply("worker-pane", "keys:Up,Enter")
    process_launcher.send_prompt_reply("worker-pane", "keys:Enter")
    assert sent == [
        ["tmux", "send-keys", "-t", "worker-pane", "Up", "Enter"],
        ["tmux", "send-keys", "-t", "worker-pane", "Enter"],
    ]
    with pytest.raises(ValueError):
        process_launcher.send_prompt_reply("worker-pane", "keys:run-shell-command")


@pytest.mark.parametrize(
    ("decision", "expected_reply"),
    [
        (AgentApprovalStatus.APPROVED, "keys:Up,Enter"),
        (AgentApprovalStatus.REJECTED, "keys:Enter"),
    ],
)
@pytest.mark.asyncio
async def test_browser_menu_is_queued_once_and_decision_resumes_cli(tmp_path, monkeypatch, decision, expected_reply):
    await init_db()
    session_streamer.reset_streamer()
    sent = []
    pane_text = [CHROME_PANE]

    async def no_publish(*args, **kwargs):
        return None

    async def no_completion(*args, **kwargs):
        return None

    monkeypatch.setattr(session_streamer.event_bus, "publish", no_publish)
    monkeypatch.setattr(session_streamer, "_tmux_has_session", lambda _: True)
    monkeypatch.setattr(session_streamer, "capture_pane", lambda *args, **kwargs: pane_text[0])
    monkeypatch.setattr(session_streamer, "_completion_for_session", no_completion)
    monkeypatch.setattr(
        session_streamer,
        "send_prompt_reply",
        lambda pane, reply: sent.append((pane, reply)),
    )

    async with async_session_maker() as db:
        owner = Entity(name="browser-prompt-owner", entity_type=EntityType.HUMAN, role=Role.OWNER)
        agent = Entity(name="browser-prompt-agent", entity_type=EntityType.AGENT, role=Role.WORKER)
        db.add_all([owner, agent])
        await db.flush()
        project = Project(
            name="browser prompt project",
            creator_id=owner.id,
            approval_status=ApprovalStatus.APPROVED,
            path=str(tmp_path),
        )
        db.add(project)
        await db.flush()
        task = Task(
            title="Review in browser",
            project_id=project.id,
            status=TaskStatus.IN_PROGRESS,
            created_by=owner.id,
        )
        db.add(task)
        await db.flush()
        session = AgentSession(
            agent_id=agent.id,
            project_id=project.id,
            task_id=task.id,
            workspace_path=str(tmp_path),
            status=AgentSessionStatus.ACTIVE,
            command="claude",
        )
        db.add(session)
        await db.commit()
        session_id = session.id

    async with async_session_maker() as db:
        session = await db.get(AgentSession, session_id)
    await session_streamer._stream_one_session(session, "browser-prompt-agent")
    await session_streamer._stream_one_session(session, "browser-prompt-agent")

    async with async_session_maker() as db:
        rows = (await db.execute(select(AgentApproval).where(AgentApproval.session_id == session_id))).scalars().all()
        assert len(rows) == 1
        approval = rows[0]
        assert approval.approval_type == ApprovalType.EXTERNAL_ACCESS
        assert approval.status == AgentApprovalStatus.PENDING
        assert "Approve opens the browser extension" in approval.message
        assert (await db.get(AgentSession, session_id)).status == AgentSessionStatus.BLOCKED
        approval.status = decision
        approval.response_message = "Human note must not be typed into the menu"
        await db.commit()

    await session_streamer._stream_one_session(session, "browser-prompt-agent")
    assert sent == [(session_streamer._tmux_session_name("browser-prompt-agent", task.id), expected_reply)]
    await session_streamer._stream_one_session(session, "browser-prompt-agent")
    assert len(sent) == 1  # A resolved decision is not replayed every poll.

    pane_text[0] = "● Running tests\n❯\n  auto mode on"
    await session_streamer._stream_one_session(session, "browser-prompt-agent")
    async with async_session_maker() as db:
        assert (await db.get(AgentApproval, approval.id)).delivery_state == "acknowledged"
        assert (await db.get(AgentSession, session_id)).status == AgentSessionStatus.ACTIVE
    pane_text[0] = CHROME_PANE
    await session_streamer._stream_one_session(session, "browser-prompt-agent")
    async with async_session_maker() as db:
        approvals = (
            (await db.execute(select(AgentApproval).where(AgentApproval.session_id == session_id))).scalars().all()
        )
        assert len(approvals) == 2
        assert approvals[-1].status == AgentApprovalStatus.PENDING
        approvals[-1].status = AgentApprovalStatus.APPROVED
        await db.commit()

    # After a server restart, a resolved decision must not authorize the menu
    # again if it is still on screen.
    session_streamer.reset_streamer()
    await session_streamer._stream_one_session(session, "browser-prompt-agent")
    async with async_session_maker() as db:
        approvals = (
            (await db.execute(select(AgentApproval).where(AgentApproval.session_id == session_id))).scalars().all()
        )
        assert len(approvals) == 3
        assert approvals[-1].status == AgentApprovalStatus.PENDING
    assert len(sent) == 1
    session_streamer.reset_streamer()


def test_idle_claude_input_box_is_not_a_menu():
    idle = (
        " ▐▛███▛█   Claude Code v2.1.278\n"
        "▝▜██████▀  Opus 5 · Claude Pro\n"
        "  ▝▝ ▝▝    ~/Desktop/project\n"
        "  tmux detected · scroll with PgUp/PgDn\n"
        "──────────────────────────────────────────────── ↯ ─\n"
        '❯ Try "fix typecheck errors"\n'
        "────────────────────────────────────────────────────\n"
        "  ⏵⏵ auto mode on (shift+tab to cycle) · ← for agents\n"
    )
    assert detect_prompt(idle) is None


def test_changed_menu_and_cancel_never_send_keys():
    from agent_kanban_pm.runtime.prompt_patterns import deliver_if_current

    sent = []
    prompt = "Choose one\n  ❯ Wait here\n    Continue"
    changed = "Choose one\n    Wait here\n  ❯ Continue"
    for pane, decision in [(changed, "approved"), (prompt, "cancelled"), ("", "rejected")]:
        result = deliver_if_current(
            "role",
            detect_prompt(prompt),
            decision,
            lambda *args, pane=pane, **kwargs: pane,
            detect_prompt,
            lambda *args: sent.append(args),
        )
        assert result == "uncertain"
    assert not sent
    assert detect_prompt(CHROME_PANE + "● Running tests") is None


def test_standing_session_recovery_and_uncertain_delivery(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import tests_helper
    from agent_kanban_pm.app import app

    with TestClient(app) as client:
        _, owner = tests_helper.local_owner_headers(client)
        pid = client.post("/projects", json={"name": "Standing prompt", "path": str(tmp_path)}, headers=owner).json()[
            "id"
        ]
        aid = client.post(
            "/entities/register/agent", json={"name": "standing-agent", "entity_type": "agent"}, headers=owner
        ).json()["id"]
        headers = {"X-Entity-ID": str(aid)}
        created = client.post(f"/agents/{aid}/sessions", json={"project_id": pid}, headers=headers)
        assert created.status_code == 201, created.text
        sid = created.json()["id"]
        path = f"/agents/sessions/{sid}/terminal-prompt"
        assert client.post(path, json={"role": "worker"}, headers=owner).status_code == 404

        def api(method, url, body=None, entity_id=None):
            response = client.request(method, url, json=body, headers=headers)
            response.raise_for_status()
            return response.json()

        supervisor = role_supervisor.RoleSupervisor("http://testserver")
        monkeypatch.setattr(supervisor, "_api_request", api)
        pane = [CHROME_PANE]
        sent = []

        def fail_send(name, keys):
            sent.append(keys)
            raise OSError("uncertain write")

        monkeypatch.setattr(role_supervisor, "send_prompt_reply", fail_send)
        monkeypatch.setattr(role_supervisor, "tmux_capture_pane", lambda *args, **kwargs: pane[0])

        def start():
            session = role_supervisor.ManagedSession("worker", "standing-agent", "test", entity_id=aid)
            supervisor._poll_prompt(session)
            return session

        first = start().pending_approval_id
        assert first
        session = start()
        assert session.pending_approval_id == first
        client.patch(
            f"/agents/approvals/{first}/resolve", json={"decision": "approved"}, headers=owner
        ).raise_for_status()
        for _ in range(3):
            supervisor._poll_prompt(session)
        assert sent == ["keys:Up,Enter"]
        assert session.pending_approval_id != first
        queue = api("GET", f"/agents/approvals?project_id={pid}&all_pending=true&limit=0")
        assert [item["id"] for item in queue] == [session.pending_approval_id]
        assert "could not be confirmed" in queue[0]["message"]
        pane[0] = "Running..."
        assert start().pending_approval_id is None  # Recover a cleared prompt after restart.
        history = api("GET", f"/agents/approvals?project_id={pid}")
        assert [item["status"] for item in history] == ["expired", "approved"]
        assert history[1]["delivery_state"] == "uncertain"


@pytest.mark.asyncio
async def test_concurrent_observers_share_one_claim_and_timeout_requires_consent(tmp_path):
    import asyncio
    from datetime import UTC, datetime, timedelta

    from agent_kanban_pm.services.prompt_delivery import ACK_TIMEOUT, observe_prompt

    await init_db()
    async with async_session_maker() as db:
        agent = Entity(name="concurrent-agent", entity_type=EntityType.AGENT, role=Role.WORKER)
        db.add(agent)
        await db.flush()
        project = Project(name="Concurrent prompts", creator_id=agent.id, path=str(tmp_path))
        db.add(project)
        await db.flush()
        session = AgentSession(
            agent_id=agent.id, project_id=project.id, workspace_path=str(tmp_path), status=AgentSessionStatus.ACTIVE
        )
        db.add(session)
        await db.flush()
        sid, aid = session.id, agent.id
        await db.commit()

    async def observe(previous=None):
        async with async_session_maker() as db:
            result = await observe_prompt(
                db, sid, aid, f"role:{sid}:worker", "Run test? [y/N]", "shell_command", previous
            )
            await db.commit()
            return result

    left, right = await asyncio.gather(observe(), observe())
    assert left == right
    first = left["id"]
    async with async_session_maker() as db:
        row = await db.get(AgentApproval, first)
        row.status = AgentApprovalStatus.APPROVED
        await db.commit()
    results = await asyncio.gather(observe(first), observe(first))
    assert [r["decision"] for r in results if "decision" in r] == ["approved"]
    async with async_session_maker() as db:
        row = await db.get(AgentApproval, first)
        row.delivery_at = datetime.now(UTC) - ACK_TIMEOUT - timedelta(seconds=1)
        await db.commit()
    retry = await observe(first)
    assert "decision" not in retry
    assert retry["id"] != first
    assert await observe() == retry
