"""Real-auth Playwright end-to-end tests (KANBAN_TESTING disabled)."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

pytestmark = pytest.mark.e2e
_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def auth_server(tmp_path_factory: pytest.TempPathFactory):
    runtime_dir = tmp_path_factory.mktemp("auth-e2e-server")
    db_path = runtime_dir / "kanban_auth.db"
    home_path = runtime_dir / "home"
    home_path.mkdir()

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    env = os.environ.copy()
    env.pop("KANBAN_TESTING", None)
    env.update(
        {
            "DATABASE_URL": f"sqlite+aiosqlite:///{db_path}",
            "HOME": str(home_path),
            "KANBAN_PORT": str(port),
            "KANBAN_REGISTER_ALL_ADAPTERS": "0",
            "PYTHONPATH": str(_ROOT / "src") + os.pathsep + env.get("PYTHONPATH", ""),
        }
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "agent_kanban_pm.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=_ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Auth test server exited with {proc.returncode}")
        try:
            if httpx.get(f"{base_url}/health", timeout=0.5).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    else:
        proc.terminate()
        raise RuntimeError("Auth test server did not become ready within 30s")

    try:
        yield base_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_real_auth_cookie_csrf_websocket_and_xss(auth_server: str, tmp_path: Path):
    ws_dir = tmp_path / "e2e_ws"
    ws_dir.mkdir()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        page = context.new_page()

        # 1. Initial GET / sets HttpOnly SameSite=Strict kanban-token cookie
        resp = page.goto(f"{auth_server}/", wait_until="domcontentloaded")
        assert resp is not None
        assert resp.status == 200
        cookies = context.cookies()
        auth_cookie = next((c for c in cookies if c["name"] == "kanban-token"), None)
        assert auth_cookie is not None
        assert auth_cookie["httpOnly"] is True
        assert auth_cookie["sameSite"] == "Strict"

        # 2. Fetch local owner id via cookie-authenticated GET
        owner = page.evaluate("async () => (await window.fetch('/entities/me')).json()")
        owner_headers = {"x-entity-id": str(owner["id"])}

        # 3. Raw cookie-authenticated POST without X-CSRF-Token is rejected (403)
        raw_no_csrf = httpx.post(
            f"{auth_server}/ui/projects/create",
            json={"name": "Blocked No CSRF"},
            cookies={"kanban-token": auth_cookie["value"]},
            headers=owner_headers,
            timeout=5.0,
        )
        assert raw_no_csrf.status_code == 403

        # 4. Same-origin browser mutation via wrapped window.fetch succeeds (200)
        created_project = page.evaluate(
            """async ({wsPath, ownerId}) => {
                const res = await window.fetch('/ui/projects/create', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'x-entity-id': String(ownerId)},
                    body: JSON.stringify({
                        name: '<img src=x onerror="window.__xss=(window.__xss||0)+1">E2E',
                        description: 'Real auth project',
                        path: wsPath
                    })
                });
                return {status: res.status, body: await res.json()};
            }""",
            {"wsPath": str(ws_dir), "ownerId": owner["id"]},
        )
        assert created_project["status"] == 200, created_project
        project_id = created_project["body"]["id"]

        # Approve project and create an XSS-titled approval so board renders it
        xss_title = '<img src=x onerror="window.__xss=(window.__xss||0)+1">'
        setup_res = page.evaluate(
            """async ({pid, xssTitle, ownerId}) => {
                const hdrs = {'Content-Type': 'application/json', 'x-entity-id': String(ownerId)};
                const agentResp = await window.fetch('/entities/register/agent', {
                    method: 'POST',
                    headers: hdrs,
                    body: JSON.stringify({name: xssTitle, entity_type: 'agent'})
                });
                const agent = await agentResp.json();
                const projResp = await window.fetch('/projects/' + pid);
                const proj = await projResp.json();
                const taskResp = await window.fetch('/tasks', {
                    method: 'POST',
                    headers: hdrs,
                    body: JSON.stringify({
                        title: 'XSS Card',
                        project_id: pid,
                        stage_id: proj.stages[0].id
                    })
                });
                const task = await taskResp.json();
                const approvalResp = await window.fetch('/agents/approvals', {
                    method: 'POST',
                    headers: hdrs,
                    body: JSON.stringify({
                        project_id: pid,
                        task_id: task.id,
                        title: xssTitle,
                        message: xssTitle,
                        approval_type: 'shell_command',
                        agent_id: agent.id
                    })
                });
                return {approvalStatus: approvalResp.status, taskId: task.id};
            }""",
            {"pid": project_id, "xssTitle": xss_title, "ownerId": owner["id"]},
        )
        assert setup_res["approvalStatus"] == 201

        # 4. Navigate to board, verify same-origin WebSocket opens cleanly & XSS does not execute
        board_resp = page.goto(f"{auth_server}/ui/projects/{project_id}/board", wait_until="networkidle")
        assert board_resp is not None
        assert board_resp.status == 200

        ws_ok = page.evaluate(
            """(pid) => new Promise((resolve) => {
                const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
                const ws = new WebSocket(proto + '//' + location.host + '/ws/projects/' + pid);
                const timer = setTimeout(() => { try { ws.close(); } catch (e) {} resolve(false); }, 3000);
                ws.onopen = () => { clearTimeout(timer); ws.close(); resolve(true); };
                ws.onclose = (ev) => { if (ev.code === 1008) { clearTimeout(timer); resolve(false); } };
                ws.onerror = () => { clearTimeout(timer); resolve(false); };
            })""",
            project_id,
        )
        assert ws_ok is True

        # Check workbench & stage policy / approval escaping too
        wb_resp = page.goto(f"{auth_server}/ui/projects/{project_id}/workbench", wait_until="networkidle")
        assert wb_resp is not None
        assert wb_resp.status == 200
        page.click('button[data-tab="approvals"]')
        page.wait_for_selector(".approval-title", timeout=5000)
        assert page.evaluate("() => window.__xss === undefined") is True

        context.close()
        browser.close()
