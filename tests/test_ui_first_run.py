"""First-run UI behaviour: one-click Start, strict-workflow switch, typed folder paths, retry."""

import asyncio
import re
import uuid

import pytest
from fastapi.testclient import TestClient

import tests_helper
from agent_kanban_pm.app import app
from agent_kanban_pm.db import async_session_maker
from agent_kanban_pm.models import LaunchRequest
from agent_kanban_pm.routers import ui
from agent_kanban_pm.runtime import preferences


def _worker_payload(*, installed=True, agent="first-run-worker"):
    async def payload():
        roles = [
            {
                "role": "worker",
                "agent": agent,
                "display_name": "First Run Worker",
                "command": "worker-cli",
                "model": "default",
                "mode": "headless",
                "autonomy": "supervised",
                "installed": installed,
            }
        ]
        return {"roles": roles, "candidates": [], "role_names": ["worker"]}

    return payload


async def _no_roles():
    return {"roles": [], "candidates": [], "role_names": ["worker"]}


def _backlog_task(client, headers, title="One click task"):
    project = client.post("/projects", json={"name": f"First run {uuid.uuid4().hex[:6]}"}, headers=headers)
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    stages = {s["name"]: s["id"] for s in client.get(f"/projects/{project_id}").json()["stages"]}
    created = client.post(
        "/ui/tasks/create",
        json={"project_id": project_id, "stage_id": stages["Backlog"], "title": title},
        headers=headers,
    )
    assert created.status_code == 200, created.text
    return project_id, created.json()["task"]["id"], f"/ui/projects/{project_id}/board"


def _register_agent(client, headers):
    created = client.post(
        "/entities/register/agent",
        json={"name": f"first-run-agent-{uuid.uuid4().hex[:8]}", "entity_type": "agent"},
        headers=headers,
    )
    assert created.status_code in (200, 201), created.text
    return created.json()


def _assign(client, headers, task_id, entity_id):
    response = client.post(
        f"/ui/tasks/{task_id}/assign", json={"entity_id": entity_id, "action": "assign"}, headers=headers
    )
    assert response.status_code == 200, response.text


# --- one-click Start for the lone worker -------------------------------------------------


def test_backlog_card_with_lone_worker_offers_one_click_start(monkeypatch, tmp_path):
    monkeypatch.setattr(ui.roles, "_role_assignment_payload", _worker_payload())
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        project_id, task_id, board_url = _backlog_task(client, headers)
        folder = client.patch(f"/ui/projects/{project_id}/edit", json={"path": str(tmp_path)}, headers=headers)
        assert folder.status_code == 200, folder.text
        html = client.get(board_url).text

        assert 'data-start-state="default_worker"' in html
        assert 'data-start-agent-name="first-run-worker"' in html
        assert 'aria-label="Start for task One click task"' in html
        assert f"startTask({task_id}, this, 'default_worker')" in html
        assert "Assign agent" not in html
        # The checklist reads "Start", not "Move to To Do" then "Assign worker".
        assert f"startTask({task_id},this)" in html
        assert "Ready: Start queues your task for First Run Worker" in html
        assert "moveToTodo(" not in html
        assert "Move to To Do" not in html


def test_lone_worker_start_assigns_through_assign_role_then_moves():
    with TestClient(app) as client:
        js = client.get("/static/js/board/task-actions.js").text
        assert "'/ui/tasks/' + taskId + '/assign-role'" in js
        assert "role: 'worker'" in js
        assert "startState === 'default_worker'" in js
        panel = client.get("/static/js/board/task-panel.js").text
        assert "default_worker" in panel  # the task panel offers the same Start action


def test_start_state_without_an_installed_worker_still_asks_for_assignment(monkeypatch):
    for payload in (_worker_payload(installed=False), _no_roles):
        monkeypatch.setattr(ui.roles, "_role_assignment_payload", payload)
        with TestClient(app) as client:
            _, headers = tests_helper.local_owner_headers(client)
            _, _, board_url = _backlog_task(client, headers)
            html = client.get(board_url).text
            assert 'data-start-state="needs_assignment"' in html
            assert 'aria-label="Assign agent for task One click task"' in html
            assert "default_worker" not in html


def test_assignees_take_priority_over_the_default_worker(monkeypatch):
    monkeypatch.setattr(ui.roles, "_role_assignment_payload", _worker_payload())
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        _, task_id, board_url = _backlog_task(client, headers)

        first = _register_agent(client, headers)
        _assign(client, headers, task_id, first["id"])
        assert 'data-start-state="eligible"' in client.get(board_url).text

        second = _register_agent(client, headers)
        _assign(client, headers, task_id, second["id"])
        assert 'data-start-state="choose_agent"' in client.get(board_url).text


# --- strict workflow switch --------------------------------------------------------------


@pytest.fixture
def preferences_file(tmp_path, monkeypatch):
    """A throwaway preferences.yaml and no environment override."""
    path = tmp_path / "preferences.yaml"
    monkeypatch.setattr(preferences, "PREFERENCES_PATH", path)
    monkeypatch.setattr(preferences, "_cache", None)
    monkeypatch.setattr(preferences, "_cache_ts", 0.0)
    monkeypatch.setattr(preferences, "_cache_mtime", 0.0)
    monkeypatch.delenv(preferences.STRICT_WORKFLOW_ENV, raising=False)
    return path


def test_workflow_mode_defaults_to_plain_and_a_human_can_switch_it(preferences_file):
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        assert client.get("/ui/api/workflow").json() == {"strict": False, "forced_by_env": False}

        on = client.post("/ui/api/workflow", json={"strict": True}, headers=headers)
        assert on.status_code == 200, on.text
        assert on.json() == {"strict": True, "forced_by_env": False}
        assert client.get("/ui/api/workflow").json()["strict"] is True
        assert "strict: true" in preferences_file.read_text(encoding="utf-8")

        off = client.post("/ui/api/workflow", json={"strict": False}, headers=headers)
        assert off.json() == {"strict": False, "forced_by_env": False}
        assert client.get("/ui/api/workflow").json()["strict"] is False


def test_workflow_mode_forced_by_the_environment_cannot_be_changed(preferences_file, monkeypatch):
    monkeypatch.setenv(preferences.STRICT_WORKFLOW_ENV, "1")
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        assert client.get("/ui/api/workflow").json() == {"strict": True, "forced_by_env": True}
        refused = client.post("/ui/api/workflow", json={"strict": False}, headers=headers)
        assert refused.status_code == 409
        assert preferences.STRICT_WORKFLOW_ENV in refused.json()["detail"]
        assert not preferences_file.exists()


@pytest.mark.parametrize("body", [{"strict": "yes"}, {"strict": 1}, {"strict": None}, {}, ["strict"]])
def test_workflow_mode_rejects_non_boolean_values(preferences_file, body):
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        response = client.post("/ui/api/workflow", json=body, headers=headers)
        assert response.status_code == 422
        assert "true or false" in response.json()["detail"]
        assert not preferences_file.exists()


def test_agents_cannot_change_the_workflow_mode(preferences_file):
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        agent = _register_agent(client, headers)
        response = client.post("/ui/api/workflow", json={"strict": True}, headers={"x-entity-id": str(agent["id"])})
        assert response.status_code == 403
        assert client.get("/ui/api/workflow").json()["strict"] is False


# --- typed or pasted project folders -----------------------------------------------------


def _create_project(client, headers, path):
    return client.post(
        "/ui/projects/create", json={"name": f"Typed {uuid.uuid4().hex[:6]}", "path": path}, headers=headers
    )


def test_project_create_accepts_a_typed_directory(tmp_path):
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        folder = tmp_path / "typed"
        folder.mkdir()
        created = _create_project(client, headers, f"  {folder}  ")
        assert created.status_code == 200, created.text
        assert created.json()["path"] == str(folder)
        # The folder is optional: the setup checklist asks for it later.
        assert _create_project(client, headers, "").json()["path"] is None


def test_project_create_expands_a_home_relative_path(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "work").mkdir()
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        created = _create_project(client, headers, "~/work")
        assert created.status_code == 200, created.text
        assert created.json()["path"] == str(tmp_path / "work")


def test_project_create_explains_a_missing_or_relative_folder(tmp_path):
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        missing = _create_project(client, headers, str(tmp_path / "nope"))
        assert missing.status_code == 422
        assert missing.json()["detail"] == f"Folder not found: {tmp_path / 'nope'}"

        a_file = tmp_path / "file.txt"
        a_file.write_text("x", encoding="utf-8")
        assert "Folder not found" in _create_project(client, headers, str(a_file)).json()["detail"]

        relative = _create_project(client, headers, "projects/demo")
        assert relative.status_code == 422
        assert relative.json()["detail"].startswith("Use a full path")
        assert "projects/demo" in relative.json()["detail"]


def test_project_edit_validates_typed_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "home-work").mkdir()
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        project_id = _create_project(client, headers, "").json()["id"]
        edit = f"/ui/projects/{project_id}/edit"

        ok = client.patch(edit, json={"path": str(tmp_path)}, headers=headers)
        assert ok.status_code == 200, ok.text
        assert client.get(f"/projects/{project_id}").json()["path"] == str(tmp_path)

        home = client.patch(edit, json={"path": "~/home-work"}, headers=headers)
        assert home.status_code == 200, home.text
        assert client.get(f"/projects/{project_id}").json()["path"] == str(tmp_path / "home-work")

        missing = client.patch(edit, json={"path": str(tmp_path / "gone")}, headers=headers)
        assert missing.status_code == 422
        assert missing.json()["detail"].startswith("Folder not found")
        relative = client.patch(edit, json={"path": "relative/dir"}, headers=headers)
        assert relative.status_code == 422
        assert relative.json()["detail"].startswith("Use a full path")
        # Rejected edits leave the saved folder alone.
        assert client.get(f"/projects/{project_id}").json()["path"] == str(tmp_path / "home-work")


def test_folder_fields_are_editable_and_say_how_to_fill_them():
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        _, _, board_url = _backlog_task(client, headers)
        project_id = int(board_url.split("/")[3])
        pages = {
            "/ui/projects": "project-path-input",
            board_url: "project-form-path",
            f"/ui/projects/{project_id}/settings": "settings-path",
        }
        for url, field_id in pages.items():
            html = client.get(url).text
            tag = re.search(r'<input[^>]*id="' + field_id + r'"[^>]*>', html, re.DOTALL)
            assert tag, f"{field_id} missing on {url}"
            assert "readonly" not in tag.group(0)
            assert "openFolderPicker" not in tag.group(0)  # typing, not clicking, edits the field
            assert "Paste a full path or click Browse" in html
            assert "openFolderPicker('" + field_id + "')" in html  # Browse stays
        for script in ("projects.js", "project-settings.js", "board/assign-project.js"):
            js = client.get(f"/static/js/{script}").text
            assert "folderPathProblem" in js and "isFolderPathError" in js


# --- retry never mints an override --------------------------------------------------------


def _blocked_launch(task_id, agent_id, override_reason):
    async def insert():
        async with async_session_maker() as db:
            request = LaunchRequest(
                event_id=900_000_000 + uuid.uuid4().int % 90_000_000,
                task_id=task_id,
                agent_id=agent_id,
                stage_id=None,
                status="blocked",
                attempts=1,
                last_error="Missing required outputs. A human override reason is required to continue",
                override_reason=override_reason,
            )
            db.add(request)
            await db.commit()
            return request.id

    return asyncio.run(insert())


def _override_reason_of(request_id):
    async def read():
        async with async_session_maker() as db:
            return (await db.get(LaunchRequest, request_id)).override_reason

    return asyncio.run(read())


def test_retry_does_not_mint_an_override_from_the_posted_reason():
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        _, task_id, _ = _backlog_task(client, headers)
        agent = _register_agent(client, headers)
        blocked = _blocked_launch(task_id, agent["id"], override_reason=None)

        retry = client.post(
            f"/agents/launch-requests/{blocked}/retry", json={"reason": "Retried from the board"}, headers=headers
        )
        assert retry.status_code == 200, retry.text
        assert retry.json()["id"] != blocked
        assert _override_reason_of(retry.json()["id"]) is None
        # The posted text is only a note on the new request.
        assert "Retried from the board" in retry.json()["last_error"]


def test_retry_keeps_the_override_a_person_originally_gave():
    with TestClient(app) as client:
        _, headers = tests_helper.local_owner_headers(client)
        _, task_id, _ = _backlog_task(client, headers)
        agent = _register_agent(client, headers)
        blocked = _blocked_launch(task_id, agent["id"], override_reason="Approved by the owner")

        retry = client.post(f"/agents/launch-requests/{blocked}/retry", json={"reason": "again"}, headers=headers)
        assert retry.status_code == 200, retry.text
        assert _override_reason_of(retry.json()["id"]) == "Approved by the owner"


def test_board_retry_button_sends_no_reason():
    with TestClient(app) as client:
        js = client.get("/static/js/board/task-actions.js").text
        assert "Retried from the board" not in js
