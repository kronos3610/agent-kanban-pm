"""Isolated browser-to-CLI smoke tests for first-time project setup.

Two variants follow the same checklist (choose folder -> pick your worker -> create a
task -> Start) against a real server whose ``claude`` is a shell stub:

* the default plain board must start the worker without ever asking for an override;
* strict workflow keeps its override dialogs on the same path.

Results are read through the app's HTTP API, never through the database, so the tests
work on whichever database backend the harness provides.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Locator, Page, expect, sync_playwright

pytestmark = pytest.mark.e2e
_ROOT = Path(__file__).resolve().parents[2]

# Records (across page reloads) every time the workflow-override dialog is shown.
_WATCH_OVERRIDE_DIALOG = """
new MutationObserver(() => {
  const dialog = document.getElementById('done-override-modal');
  if (dialog && dialog.getAttribute('aria-hidden') === 'false') sessionStorage.setItem('override-dialog-seen', '1');
}).observe(document, {subtree: true, attributes: true, attributeFilter: ['aria-hidden', 'style']});
"""


def _database_url() -> str:
    """The server's own throwaway database. The one place that knows the test harness backend."""
    import pg_support

    return pg_support.isolated_url()


@dataclass
class FirstRunServer:
    base_url: str
    workspace: Path
    marker: Path
    api: httpx.Client
    headers: dict[str, str]


@contextmanager
def _first_run_server(tmp_path: Path, *, strict: bool) -> Iterator[FirstRunServer]:
    """A fresh server with no roles configured, a fake ``claude`` on PATH and its own tmux server."""
    real_tmux = shutil.which("tmux")
    if not real_tmux:
        pytest.skip("tmux is needed for the isolated CLI smoke test")

    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    bin_dir = tmp_path / "bin"
    for directory in (home, workspace, bin_dir):
        directory.mkdir()
    marker = tmp_path / "worker-started.txt"
    socket_name = "phase2-smoke-" + uuid.uuid4().hex[:10]

    # The wrapper gives this test its own tmux server; cleanup cannot touch
    # existing local agent sessions.
    tmux_wrapper = bin_dir / "tmux"
    tmux_wrapper.write_text(
        f'#!/bin/sh\nexec "{real_tmux}" -L {socket_name} "$@"\n',
        encoding="utf-8",
    )
    tmux_wrapper.chmod(0o755)
    worker = bin_dir / "claude"
    worker.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$KANBAN_AGENT_NAME" > "$PHASE2_MARKER"\nsleep 45\n',
        encoding="utf-8",
    )
    worker.chmod(0o755)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": _database_url(),
            "HOME": str(home),
            "PATH": str(bin_dir) + os.pathsep + env.get("PATH", ""),
            "PHASE2_MARKER": str(marker),
            "KANBAN_TESTING": "1",
            "KANBAN_STRICT_WORKFLOW": "1" if strict else "0",
            "KANBAN_REGISTER_ALL_ADAPTERS": "0",
            "KANBAN_ACTIVE_WORKSPACE": str(workspace),
            "KANBAN_API_BASE": base_url,
            "PYTHONPATH": str(_ROOT / "src") + os.pathsep + env.get("PYTHONPATH", ""),
        }
    )

    log_path = tmp_path / "server.log"
    with log_path.open("w+", encoding="utf-8") as log:
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "agent_kanban_pm.app:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=_ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            with httpx.Client(base_url=base_url, timeout=10, trust_env=False) as api:
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    assert server.poll() is None, "Smoke server exited during startup"
                    try:
                        if api.get("/health").status_code == 200:
                            break
                    except httpx.HTTPError:
                        time.sleep(0.15)
                else:
                    pytest.fail("Smoke server did not become healthy")
                owner = api.get("/entities/me")
                owner.raise_for_status()
                yield FirstRunServer(
                    base_url=base_url,
                    workspace=workspace,
                    marker=marker,
                    api=api,
                    headers={"X-Entity-ID": str(owner.json()["id"])},
                )
        except Exception:
            log.flush()
            print("Smoke server log tail:\n" + log_path.read_text(encoding="utf-8")[-4500:])
            raise
        finally:
            subprocess.run(
                [real_tmux, "-L", socket_name, "kill-server"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            server.terminate()
            try:
                server.wait(timeout=8)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
            # kill-server can leave the (dead) socket file behind; it is ours, so remove it.
            tmux_dir = Path(env.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}"
            (tmux_dir / socket_name).unlink(missing_ok=True)


def _wait_for(read: Callable[[], object], what: str, timeout: float = 20):
    """Poll ``read`` until it returns something truthy."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = read()
        if value:
            return value
        time.sleep(0.15)
    pytest.fail(f"Timed out waiting for {what}")


def _create_project(server: FirstRunServer) -> int:
    created = server.api.post("/projects", json={"name": "Isolated Phase 2 UI smoke"}, headers=server.headers)
    created.raise_for_status()
    return created.json()["id"]


def _choose_folder(page: Page, checklist: Locator, workspace: Path) -> None:
    checklist.locator("#step-choose-folder").get_by_role("button", name="Choose folder").click()
    picker = page.get_by_role("dialog", name="Select Project Folder")
    expect(picker).to_be_visible()
    picker.locator("#folder-picker-current").fill(str(workspace))
    picker.get_by_role("button", name="Go").click()
    expect(picker.locator("#folder-picker-current")).to_have_value(str(workspace))
    picker.get_by_role("button", name="Use This Folder").click()
    page.get_by_role("dialog", name="Edit Project").get_by_role("button", name="Save").click()
    expect(checklist.locator("#step-choose-folder")).to_have_class("setup-step-item step-complete")


def _pick_worker(page: Page, checklist: Locator, agent: str = "claude") -> None:
    checklist.locator("#step-configure-worker").get_by_role("button", name="Configure global worker role").click()
    team = page.get_by_role("dialog", name="Global agent roles")
    expect(team).to_be_visible()
    # The worker leads the dialog; every other role is tucked away.
    expect(team.locator("#role-agent-worker")).to_be_visible()
    expect(team.locator(".role-settings-advanced")).not_to_have_attribute("open", "")
    expect(team.locator("#role-agent-ui")).to_be_hidden()
    save = team.get_by_role("button", name="Save changes")
    expect(save).to_be_disabled()
    team.locator("#role-agent-worker").select_option(agent)
    expect(save).to_be_enabled()
    save.click()
    expect(team.get_by_role("status")).to_have_text("Saved")
    team.get_by_role("button", name="Close team dialog").click()
    expect(checklist.locator("#step-configure-worker")).to_have_class("setup-step-item step-complete")


def _create_first_task(page: Page, checklist: Locator, title: str) -> None:
    checklist.locator("#step-create-task").get_by_role("button", name="New task").click()
    task_dialog = page.get_by_role("dialog", name="New task")
    expect(task_dialog).to_be_visible()
    task_dialog.locator("#task-form-title").fill(title)
    task_dialog.get_by_role("button", name="Create task").click()
    expect(checklist.locator("#step-create-task")).to_have_class("setup-step-item step-complete")


def _assert_worker_session(server: FirstRunServer, project_id: int) -> None:
    """The stub worker ran as ``claude`` and the app reports an active session in the project folder."""
    _wait_for(server.marker.exists, "the worker CLI to start", timeout=15)
    assert server.marker.read_text(encoding="utf-8").strip() == "claude"

    def active_session():
        sessions = server.api.get("/agents/sessions", params={"project_id": project_id}).json()
        return next((s for s in sessions if s["status"] == "active"), None)

    session = _wait_for(active_session, "an active agent session")
    assert session["task_id"] is not None
    assert session["workspace_path"] == str(server.workspace)


@contextmanager
def _board_page(server: FirstRunServer, project_id: int) -> Iterator[Page]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.set_default_timeout(10000)
            page.add_init_script(_WATCH_OVERRIDE_DIALOG)
            page.goto(f"{server.base_url}/ui/projects/{project_id}/board")
            yield page
        finally:
            browser.close()


def test_first_task_starts_without_overrides(tmp_path: Path):
    with _first_run_server(tmp_path, strict=False) as server:
        project_id = _create_project(server)
        with _board_page(server, project_id) as page:
            checklist = page.locator("#project-setup-checklist")
            _choose_folder(page, checklist, server.workspace)
            _pick_worker(page, checklist)
            _create_first_task(page, checklist, "Smoke worker task")

            start_step = checklist.locator("#step-start-work")
            expect(start_step).to_contain_text("Ready: Start queues your task")
            card_start = page.locator(".task-start-button")
            expect(card_start).to_have_text("Start")
            expect(page.locator(".kanban-task-revamp")).to_have_attribute("data-start-state", "default_worker")
            start_step.get_by_role("button", name="Start", exact=True).click()

            expect(page.locator("#toast")).to_contain_text("Task queued for claude")
            expect(start_step).to_have_class("setup-step-item step-complete", timeout=20000)
            _assert_worker_session(server, project_id)

            assert page.evaluate("sessionStorage.getItem('override-dialog-seen')") is None, (
                "The default board must never ask for a workflow override"
            )
            expect(page.locator("#done-override-modal")).to_be_hidden()


def test_first_task_with_strict_workflow(tmp_path: Path):
    with _first_run_server(tmp_path, strict=True) as server:
        project_id = _create_project(server)
        with _board_page(server, project_id) as page:
            checklist = page.locator("#project-setup-checklist")
            _choose_folder(page, checklist, server.workspace)
            _pick_worker(page, checklist)
            _create_first_task(page, checklist, "Strict worker task")

            start_step = checklist.locator("#step-start-work")
            start_step.get_by_role("button", name="Start", exact=True).click()
            # Strict mode guards the move out of Backlog, then starting the worker.
            move_override = page.get_by_role("dialog", name="Override workflow gate?")
            expect(move_override).to_be_visible()
            move_override.locator("#done-override-reason").fill("Queue the first configured task for its worker.")
            move_override.locator("#done-override-submit").click()
            start_override = page.get_by_role("dialog", name="Start work anyway?")
            expect(start_override).to_be_visible()
            start_override.locator("#done-override-reason").fill(
                "Start this manually created task without planning artifacts."
            )
            start_override.locator("#done-override-submit").click()

            expect(start_step).to_have_class("setup-step-item step-complete", timeout=20000)
            _assert_worker_session(server, project_id)
            assert page.evaluate("sessionStorage.getItem('override-dialog-seen')") == "1"
