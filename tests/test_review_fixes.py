"""Regression tests covering fixes across Phases 1-5."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import tests_helper
from agent_kanban_pm.app import app

# ---------------------------------------------------------------------------
# Phase 1: Runtime & Concurrency fixes
# ---------------------------------------------------------------------------


def test_run_guard_proc_starttime_handles_spaces_and_parens(monkeypatch):
    from agent_kanban_pm.runtime import run_guard

    stat_line = "12345 (my (app) worker) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 987654321 0\n"
    monkeypatch.setattr(run_guard.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda self, encoding="utf-8": stat_line,
    )
    assert run_guard._process_identity(12345) == "987654321"


def test_handoff_status_frontmatter_coerces_none_and_blocks_symlink(tmp_path):
    from agent_kanban_pm.runtime.handoff_protocol import (
        StatusFrontmatter,
        read_status_file,
    )

    fm = StatusFrontmatter(
        state=None,
        handoff_ready=None,
        summary=None,
        outputs=None,
        artifacts=None,
        signals_to_next=None,
        blockers=None,
    )
    assert fm.state == "assigned"
    assert fm.handoff_ready is False
    assert fm.summary == ""
    assert fm.outputs == []
    assert fm.artifacts == []
    assert fm.signals_to_next == ""
    assert fm.blockers == "none"

    outside = tmp_path / "secret.md"
    outside.write_text("---\nstate: done\nsummary: leaked\n---\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "STATUS.md").symlink_to(outside)

    info = read_status_file(workspace)
    assert info["exists"] is False


def test_git_pr_and_completion_blocker_require_verified_pr_artifact():
    from agent_kanban_pm.db import async_session_maker
    from agent_kanban_pm.models import (
        AgentSession,
        AgentSessionStatus,
        StagePolicy,
    )
    from agent_kanban_pm.runtime.review_gate import completion_blocker

    with TestClient(app) as client:
        owner, headers = tests_helper.local_owner_headers(client)
        project = client.post("/projects", json={"name": "PR Gate Test"}, headers=headers).json()
        pid = project["id"]
        stages = {
            (s.get("workflow_key") or s["name"].lower().replace(" ", "_")): s
            for s in client.get(f"/projects/{pid}").json()["stages"]
        }
        review_stage = stages["review"]
        done_stage = stages["done"]

        agent = client.post(
            "/entities/register/agent",
            json={"name": f"PR Worker {pid}", "entity_type": "agent"},
            headers=headers,
        ).json()
        pr_agent = client.post(
            "/entities/register/agent",
            json={"name": f"PR Merger {pid}", "entity_type": "agent"},
            headers=headers,
        ).json()
        task = client.post(
            "/tasks",
            json={"title": "PR Gate Task", "project_id": pid, "stage_id": review_stage["id"]},
            headers=headers,
        ).json()

        async def _check_gate():
            from sqlalchemy import select

            from agent_kanban_pm.models import Entity, ReviewMode, Stage, Task

            async with async_session_maker() as db:
                t = await db.get(Task, task["id"])
                r_stage = await db.get(Stage, review_stage["id"])
                d_stage = await db.get(Stage, done_stage["id"])
                actor = await db.get(Entity, owner["id"])

                for st_id, st_key in ((done_stage["id"], "done"), (review_stage["id"], "review")):
                    pol = (
                        await db.execute(
                            select(StagePolicy).where(
                                StagePolicy.project_id == pid,
                                StagePolicy.stage_id == st_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if pol is None:
                        pol = StagePolicy(
                            project_id=pid,
                            stage_id=st_id,
                            stage_key=st_key,
                        )
                        db.add(pol)
                    pol.on_enter_roles_json = json.dumps(["git_pr"])
                    pol.required_outputs_json = json.dumps(["final_summary"])
                    pol.review_mode = ReviewMode.NONE
                    pol.requires_orchestrator_move = False

                from datetime import UTC, datetime

                now = datetime.now(UTC)
                src_sess = AgentSession(
                    agent_id=agent["id"],
                    project_id=pid,
                    task_id=task["id"],
                    workspace_path="/tmp/pr-gate-ws",
                    assigned_role="worker",
                    status=AgentSessionStatus.DONE,
                    ended_at=now,
                    work_revision="rev123",
                    handoff_summary="Implemented task",
                    handoff_received_at=now,
                )
                db.add(src_sess)
                await db.flush()

                pr_sess = AgentSession(
                    agent_id=pr_agent["id"],
                    project_id=pid,
                    task_id=task["id"],
                    workspace_path="/tmp/pr-gate-ws",
                    assigned_role="git_pr",
                    source_session_id=src_sess.id,
                    status=AgentSessionStatus.DONE,
                    ended_at=now,
                    work_revision="rev123",
                    handoff_summary="Attempted PR without merge",
                    handoff_outputs_json=json.dumps(["final_summary"]),
                    handoff_artifacts_json=json.dumps(
                        [{"kind": "pull_request", "state": "open", "head_revision": "rev123"}]
                    ),
                )
                pr_sess.handoff_received_at = now
                db.add(pr_sess)
                await db.commit()

                blocker = await completion_blocker(db, pr_sess, t, r_stage, d_stage, actor=actor)
                assert blocker == "Waiting for the pull request to be merged on GitHub"

                pr_sess.handoff_artifacts_json = json.dumps(
                    [
                        {
                            "kind": "pull_request",
                            "state": "merged",
                            "verified_at": now.isoformat(),
                            "head_revision": "rev123",
                        }
                    ]
                )
                await db.commit()
                assert await completion_blocker(db, pr_sess, t, r_stage, d_stage, actor=actor) is None

        asyncio.run(_check_gate())


def test_session_streamer_system_prompt_auto_accepted_and_unknown_type_fallback(monkeypatch):
    from agent_kanban_pm.db import async_session_maker
    from agent_kanban_pm.models import (
        AgentApproval,
        AgentSession,
        AgentSessionStatus,
        ApprovalType,
    )
    from agent_kanban_pm.runtime import preferences, session_streamer

    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        project = client.post("/projects", json={"name": "Prompt Fallback Test"}, headers=headers).json()
        pid = project["id"]
        stages = client.get(f"/projects/{pid}").json()["stages"]
        task = client.post(
            "/tasks",
            json={"title": "Prompt Task", "project_id": pid, "stage_id": stages[0]["id"]},
            headers=headers,
        ).json()
        agent = client.post(
            "/entities/register/agent",
            json={"name": f"Prompt Agent {pid}", "entity_type": "agent"},
            headers=headers,
        ).json()

        replies = []
        prompt_holder = {"detection": ("Accept disclaimer? [y/N]", "system", "y", "n")}
        monkeypatch.setattr(
            session_streamer,
            "_runner_state",
            lambda name: SimpleNamespace(status="running", exit_code=None),
        )
        monkeypatch.setattr(
            "agent_kanban_pm.runtime.task_runner.receipt_state",
            lambda s: SimpleNamespace(status="running", exit_code=None),
        )
        monkeypatch.setattr(session_streamer, "capture_pane", lambda name, lines=200: "Accept disclaimer? [y/N]")
        monkeypatch.setattr(session_streamer, "detect_prompt", lambda pane: prompt_holder["detection"])
        monkeypatch.setattr(session_streamer, "send_prompt_reply", lambda ts, rep: replies.append(rep))
        fake_prefs = preferences.Preferences(
            roles=preferences.RoleConfig(
                worker=preferences.RoleAssignment(agent="claude", mode="headless", autonomy=preferences.AUTONOMY_AUTO)
            )
        )
        monkeypatch.setattr(preferences, "load_preferences", lambda: fake_prefs)

        async def _exercise():
            from sqlalchemy import select

            async with async_session_maker() as db:
                sess = AgentSession(
                    agent_id=agent["id"],
                    project_id=pid,
                    task_id=task["id"],
                    workspace_path="/tmp/prompt-fallback-ws",
                    assigned_role="worker",
                    status=AgentSessionStatus.ACTIVE,
                )
                db.add(sess)
                await db.commit()
                await db.refresh(sess)

            # 1. System prompt in auto mode -> replies immediately, creates no AgentApproval row.
            await session_streamer._stream_one_session(sess, agent["name"])
            assert replies == ["y"]

            # 2. Unknown prompt type -> falls back cleanly to ApprovalType.OTHER
            prompt_holder["detection"] = ("Weird unknown prompt? [y/N]", "totally_unknown_kind", "y", "n")
            await session_streamer._stream_one_session(sess, agent["name"])
            async with async_session_maker() as db:
                rows = (
                    (await db.execute(select(AgentApproval).where(AgentApproval.session_id == sess.id))).scalars().all()
                )
                assert len(rows) == 1
                assert rows[0].approval_type == ApprovalType.OTHER

        asyncio.run(_exercise())


def test_assignment_launcher_resumes_blocked_launch_request_and_keeps_live_guard(tmp_path, monkeypatch):
    from agent_kanban_pm.db import async_session_maker
    from agent_kanban_pm.models import AgentSession, AgentSessionStatus, LaunchRequest, ProjectWorkspace
    from agent_kanban_pm.runtime import assignment_launcher, run_guard

    ws_dir = tmp_path / "ws_live"
    ws_dir.mkdir()
    receipt_file = tmp_path / "receipt.json"
    run_guard._write_receipt(
        receipt_file,
        {
            "status": "running",
            "child_pid": os.getpid(),
            "child_identity": run_guard._process_identity(os.getpid()),
            "exit_code": None,
        },
    )
    assert run_guard.execution_state(str(receipt_file)) == ("running", None)

    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        project = client.post(
            "/projects",
            json={"name": "Blocked Resume Project", "path": str(ws_dir)},
            headers=headers,
        ).json()
        pid = project["id"]
        stages = {
            (s.get("workflow_key") or s["name"].lower().replace(" ", "_")): s
            for s in client.get(f"/projects/{pid}").json()["stages"]
        }
        todo = stages["to_do"]
        agent = client.post(
            "/entities/register/agent",
            json={"name": f"Resume Worker {pid}", "entity_type": "agent"},
            headers=headers,
        ).json()
        task = client.post(
            "/tasks",
            json={"title": "Blocked Launch Task", "project_id": pid, "stage_id": todo["id"]},
            headers=headers,
        ).json()
        client.post(
            f"/tasks/{task['id']}/assign",
            json={"entity_id": agent["id"]},
            headers=headers,
        )

        started_cmds = []
        monkeypatch.setattr(
            assignment_launcher,
            "start_session",
            lambda **kw: started_cmds.append(kw),
        )
        monkeypatch.setattr(
            assignment_launcher,
            "session_state",
            lambda name: SimpleNamespace(status="missing"),
        )
        monkeypatch.setattr(
            "agent_kanban_pm.runtime.task_runner.receipt_state",
            lambda s: SimpleNamespace(status="missing", exit_code=None),
        )
        monkeypatch.setattr(
            "agent_kanban_pm.runtime.task_runner.guarded_args",
            lambda spec: ["echo", "ok"],
        )

        async def _verify():
            from sqlalchemy import select

            async with async_session_maker() as db:
                ws_row = (
                    await db.execute(select(ProjectWorkspace).where(ProjectWorkspace.project_id == pid))
                ).scalar_one_or_none()
                if ws_row is None:
                    db.add(ProjectWorkspace(project_id=pid, path=str(ws_dir), is_primary=True))

                lr = LaunchRequest(
                    event_id=990001 + pid,
                    task_id=task["id"],
                    agent_id=agent["id"],
                    role="worker",
                    stage_id=todo["id"],
                    status="blocked",
                    claim_token="blocked-claim-tok",
                )
                db.add(lr)
                await db.flush()

                sess = AgentSession(
                    agent_id=agent["id"],
                    project_id=pid,
                    task_id=task["id"],
                    workspace_path=str(ws_dir),
                    assigned_role="worker",
                    run_token="tok-resume",
                    status=AgentSessionStatus.STARTING,
                    launch_request_id=lr.id,
                    launch_spec_json=json.dumps(
                        {
                            "runner_name": f"kanban-resume-{pid}",
                            "tmux_session": f"kanban-resume-{pid}",
                            "command": "echo",
                            "args": ["ok"],
                            "stage_id": todo["id"],
                            "workspace": str(ws_dir),
                        }
                    ),
                )
                db.add(sess)
                await db.flush()
                lr.session_id = sess.id
                await db.commit()
                sid = sess.id

            resumed_id = await assignment_launcher.assignment_launcher._resume_reserved_session(sid)
            assert resumed_id == sid
            assert len(started_cmds) == 1

            async with async_session_maker() as db:
                updated_lr = await db.get(LaunchRequest, lr.id)
                updated_sess = await db.get(AgentSession, sid)
                assert updated_lr.status == "starting"
                assert updated_sess.status == AgentSessionStatus.ACTIVE

        asyncio.run(_verify())


# ---------------------------------------------------------------------------
# Phase 2: Database Integrity, Services & Adapters
# ---------------------------------------------------------------------------


def test_ui_and_mcp_project_creation_seed_stage_policies(tmp_path, monkeypatch):
    from sqlalchemy import select

    from agent_kanban_pm.db import async_session_maker
    from agent_kanban_pm.mcp.server import KanbanMCPServer
    from agent_kanban_pm.models import Entity, ProjectWorkspace, StagePolicy

    ws1 = tmp_path / "ui_ws"
    ws2 = tmp_path / "mcp_ws"
    ws1.mkdir()
    ws2.mkdir()

    with TestClient(app) as client:
        owner, headers = tests_helper.local_owner_headers(client)
        monkeypatch.setenv("KANBAN_AGENT_NAME", owner["name"])
        ui_proj = client.post(
            "/ui/projects/create",
            json={"name": "UI Seeded Project", "description": "d", "path": str(ws1)},
            headers=headers,
        )
        assert ui_proj.status_code == 200, ui_proj.text
        ui_pid = ui_proj.json()["id"]

        async def _check():
            async with async_session_maker() as db:
                owner_ent = await db.get(Entity, owner["id"])
                mcp = KanbanMCPServer()
                mcp.caller_entity = owner_ent
                mcp_res = await mcp._handle_create_project(
                    {"name": "MCP Seeded Project", "description": "d", "path": str(ws2)}
                )
                mcp_pid = mcp_res["project_id"]

                for pid in (ui_pid, mcp_pid):
                    policies = (
                        (await db.execute(select(StagePolicy).where(StagePolicy.project_id == pid))).scalars().all()
                    )
                    workspaces = (
                        (await db.execute(select(ProjectWorkspace).where(ProjectWorkspace.project_id == pid)))
                        .scalars()
                        .all()
                    )
                    assert len(policies) >= 4
                    assert len(workspaces) == 1

        asyncio.run(_check())


def test_cancel_launch_request_with_none_receipt_and_git_diff_fallback(monkeypatch, tmp_path):
    from agent_kanban_pm.db import async_session_maker
    from agent_kanban_pm.models import AgentSession, AgentSessionStatus, LaunchRequest
    from agent_kanban_pm.services import git_diff

    monkeypatch.setattr("agent_kanban_pm.runtime.task_runner.receipt_state", lambda s: None)

    ws_dir = tmp_path / "cancel_ws"
    ws_dir.mkdir()

    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        proj = client.post(
            "/projects", json={"name": "Cancel None Receipt", "path": str(ws_dir)}, headers=headers
        ).json()
        pid = proj["id"]
        stages = client.get(f"/projects/{pid}").json()["stages"]
        task = client.post(
            "/tasks",
            json={"title": "Cancel Task", "project_id": pid, "stage_id": stages[0]["id"]},
            headers=headers,
        ).json()
        agent = client.post(
            "/entities/register/agent",
            json={"name": f"Cancel Worker {pid}", "entity_type": "agent"},
            headers=headers,
        ).json()

        async def _create_lr() -> int:
            async with async_session_maker() as db:
                lr = LaunchRequest(
                    event_id=980001 + pid,
                    task_id=task["id"],
                    agent_id=agent["id"],
                    role="worker",
                    stage_id=stages[0]["id"],
                    status="reserved",
                )
                db.add(lr)
                await db.flush()
                sess = AgentSession(
                    agent_id=agent["id"],
                    project_id=pid,
                    task_id=task["id"],
                    workspace_path=str(ws_dir),
                    assigned_role="worker",
                    status=AgentSessionStatus.STARTING,
                    launch_request_id=lr.id,
                )
                db.add(sess)
                await db.flush()
                lr.session_id = sess.id
                await db.commit()
                return lr.id

        lr_id = asyncio.run(_create_lr())
        res = client.post(
            f"/agents/launch-requests/{lr_id}/cancel",
            json={"reason": "test none receipt"},
            headers=headers,
        )
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "cancelled"

        # Git diff fallback when merge-base fails in an empty/single-commit repo
        import subprocess

        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()

        def fake_git(path, *args, timeout=10):
            if args[:2] == ("rev-parse", "--path-format=absolute"):
                return subprocess.CompletedProcess(["git"], 0, str(repo_dir / ".git") + "\n", "")
            if args[:2] == ("rev-parse", "--verify"):
                return subprocess.CompletedProcess(["git"], 0, "deadbeef\n", "")
            if args[0] == "merge-base":
                return subprocess.CompletedProcess(["git"], 1, "", "fatal: Not a valid object name")
            if args[0] == "diff":
                return subprocess.CompletedProcess(["git"], 0, "", "")
            return subprocess.CompletedProcess(["git"], 0, "", "")

        monkeypatch.setattr(git_diff, "_git", fake_git)
        monkeypatch.setattr(git_diff, "_detect_base_ref", lambda path, cli="git": "main")
        diff_res = git_diff.read_task_git_diff(str(repo_dir), str(repo_dir), branch="task-1")
        assert diff_res is not None
        assert diff_res["base_revision"] == "refs/heads/task-1"


def test_delete_entity_returns_409_when_owning_project_or_comments():
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        agent = client.post(
            "/entities/register/agent",
            json={"name": "Owner Check Agent", "entity_type": "agent"},
            headers=headers,
        ).json()
        aid = agent["id"]
        proj = client.post(
            "/projects",
            json={"name": "Agent Owned Project"},
            headers={"x-entity-id": str(aid)},
        )
        assert proj.status_code == 201
        resp = client.delete(f"/entities/{aid}", headers=headers)
        assert resp.status_code == 409


# ---------------------------------------------------------------------------
# Phase 3: Security & Auth Hardening
# ---------------------------------------------------------------------------


def test_cookie_token_rejected_in_header_and_csrf_enforced(monkeypatch):
    from agent_kanban_pm.runtime.instance import get_auth_token, get_browser_cookie_token

    monkeypatch.delenv("KANBAN_TESTING", raising=False)
    with TestClient(app) as client:
        page = client.get("/")
        assert page.status_code == 200
        browser_tok = get_browser_cookie_token()
        master_tok = get_auth_token()
        assert browser_tok != master_tok

        # Browser cookie token MUST NOT work in X-Kanban-Token header
        r_bad = client.get("/tasks", headers={"X-Kanban-Token": browser_tok})
        assert r_bad.status_code == 401

        # Master token works in header
        client.cookies.clear()
        r_ok = client.get("/tasks", headers={"X-Kanban-Token": master_tok})
        assert r_ok.status_code == 200

        # Cookie-only POST without X-CSRF-Token returns 403
        owner = client.get("/entities/me", headers={"X-Kanban-Token": master_tok}).json()
        client.cookies.set("kanban-token", browser_tok)
        r_csrf_missing = client.post(
            "/ui/projects/create",
            json={"name": "No CSRF"},
            headers={"x-entity-id": str(owner["id"])},
        )
        assert r_csrf_missing.status_code == 403


def test_websocket_rejects_mismatched_origin(monkeypatch):
    from agent_kanban_pm.runtime.instance import get_browser_cookie_token

    monkeypatch.delenv("KANBAN_TESTING", raising=False)
    with TestClient(app) as client:
        client.cookies.set("kanban-token", get_browser_cookie_token())
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            client.websocket_connect("/ws/projects/1", headers={"origin": "https://evil.example.com"}),
        ):
            pass
        assert exc_info.value.code == 1008


def test_roles_assign_folders_run_token_and_ssrf(tmp_path):
    from agent_kanban_pm.adapters import WebhookAdapter

    ws_dir = tmp_path / "rbac_ws"
    ws_dir.mkdir()

    with TestClient(app) as client:
        _, owner_headers = tests_helper.local_owner_headers(client)
        proj = client.post(
            "/projects",
            json={"name": "RBAC Security Project", "path": str(ws_dir)},
            headers=owner_headers,
        ).json()
        pid = proj["id"]
        stages = client.get(f"/projects/{pid}").json()["stages"]
        task = client.post(
            "/tasks",
            json={"title": "RBAC Task", "project_id": pid, "stage_id": stages[0]["id"]},
            headers=owner_headers,
        ).json()
        worker = client.post(
            "/entities/register/agent",
            json={"name": f"RBAC Worker {pid}", "entity_type": "agent"},
            headers=owner_headers,
        ).json()

        worker_headers = {"x-entity-id": str(worker["id"])}

        # Agents cannot reconfigure role CLIs; commands must be bare executable names
        assert (
            client.post(
                "/ui/api/roles/assign",
                json={"role": "worker", "agent": "codex"},
                headers=worker_headers,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/ui/api/roles/assign",
                json={"role": "worker", "agent": "custom", "command": "/bin/sh"},
                headers=owner_headers,
            ).status_code
            == 422
        )

        # Folder browsing is for the human and stays inside HOME
        assert client.get("/ui/api/folders", headers=worker_headers).status_code == 403
        assert client.get("/ui/api/folders?path=/etc", headers=owner_headers).status_code == 403

        # run_token returned on POST create, omitted on GET
        created_sess = client.post(
            f"/agents/{worker['id']}/sessions",
            json={"project_id": pid, "task_id": task["id"], "workspace_path": str(ws_dir)},
            headers=worker_headers,
        )
        assert created_sess.status_code == 201, created_sess.text
        assert "run_token" in created_sess.json()
        sid = created_sess.json()["id"]
        assert "run_token" not in client.get(f"/agents/sessions/{sid}").json()
        assert all("run_token" not in s for s in client.get("/agents/sessions").json())

    # SSRF private/loopback IP blocked in WebhookAdapter
    adapter = WebhookAdapter()
    with pytest.raises(ValueError):
        asyncio.run(adapter.send_webhook("http://169.254.169.254/latest/meta-data", {}))
    with pytest.raises(ValueError):
        asyncio.run(adapter.send_webhook("http://127.0.0.1:8000/", {}))
    asyncio.run(adapter.close())


# ---------------------------------------------------------------------------
# Phase 5: CLI, Packaging & Audit fixes
# ---------------------------------------------------------------------------


def test_chat_designer_rejects_dependency_cycles():
    from agent_kanban_pm.cli.chat_designer import DesignerError, parse_plan_block

    cyclic = (
        '<plan>{"version":1,"summary":"cycle","questions":[],"tasks":['
        '{"title":"A","description":"d","priority":5,"depends_on":[1]},'
        '{"title":"B","description":"d","priority":5,"depends_on":[0]}'
        "]}</plan>"
    )
    with pytest.raises(DesignerError, match="cycle"):
        parse_plan_block(cyclic)


def test_open_project_resolves_entity_and_handles_root(monkeypatch):
    from agent_kanban_pm import open_project

    posts = []

    class _Resp:
        def __init__(self, payload, code=200):
            self._payload = payload
            self.status_code = code

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    def fake_get(url, **kwargs):
        if url.endswith("/entities/me"):
            return _Resp({"id": 7, "name": "owner"})
        return _Resp([])

    def fake_post(url, **kwargs):
        posts.append((url, kwargs))
        return _Resp({"id": 42, "name": kwargs["json"]["name"], "path": "/"})

    monkeypatch.setattr(open_project.httpx, "get", fake_get)
    monkeypatch.setattr(open_project.httpx, "post", fake_post)

    proj = open_project.get_or_create_project("/")
    assert proj["name"] == "/"
    assert posts[0][1]["headers"]["X-Entity-ID"] == "7"


def test_cmd_audit_applies_agent_filter_before_limit(capsys):
    from datetime import UTC, datetime, timedelta

    from agent_kanban_pm.cli import cmd_audit
    from agent_kanban_pm.db import async_session_maker
    from agent_kanban_pm.models import ActivityType, AgentActivity

    with TestClient(app) as client:
        _, owner_headers = tests_helper.local_owner_headers(client)
        a1 = client.post(
            "/entities/register/agent",
            json={"name": "audit-target-agent", "entity_type": "agent"},
            headers=owner_headers,
        ).json()
        a2 = client.post(
            "/entities/register/agent",
            json={"name": "audit-noise-agent", "entity_type": "agent"},
            headers=owner_headers,
        ).json()

        async def _seed():
            now = datetime.now(UTC).replace(tzinfo=None)
            async with async_session_maker() as db:
                db.add(
                    AgentActivity(
                        agent_id=a1["id"],
                        activity_type=ActivityType.ACTION,
                        message="older target entry",
                        created_at=now - timedelta(minutes=10),
                    )
                )
                for i in range(5):
                    db.add(
                        AgentActivity(
                            agent_id=a2["id"],
                            activity_type=ActivityType.ACTION,
                            message=f"newer noise {i}",
                            created_at=now - timedelta(minutes=i),
                        )
                    )
                await db.commit()

        asyncio.run(_seed())
        args = SimpleNamespace(
            project=None,
            task=None,
            session=None,
            commands=False,
            since=None,
            agent="audit-target-agent",
            auto=False,
            limit=2,
            json=True,
        )
        cmd_audit(args)
        out = json.loads(capsys.readouterr().out)
        assert len(out) >= 1
        assert any(row["message"] == "older target entry" for row in out)


def test_supervisor_agent_needs_independent_sign_off():
    from types import SimpleNamespace

    import pytest

    from agent_kanban_pm.auth import independent_supervisor
    from agent_kanban_pm.models import EntityType, Role
    from agent_kanban_pm.services.coordination import authorize_review_update

    actor = SimpleNamespace(id=23, entity_type=EntityType.AGENT, role=Role.MANAGER, is_active=True)
    assert not independent_supervisor(actor, 23)
    assert independent_supervisor(actor, 24)
    with pytest.raises(PermissionError):
        authorize_review_update(SimpleNamespace(requester_id=23, reviewer_id=23), actor)
    authorize_review_update(SimpleNamespace(requester_id=24, reviewer_id=None), actor)
