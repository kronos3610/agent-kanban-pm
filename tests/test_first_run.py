"""A clean install gets from `kanban` to a running agent: no database server, no setup wizard, no overrides.

These tests start the real command in a throwaway HOME with a stand-in `claude` on PATH and drive the
board over HTTP the way the UI does. They guard the path a new user takes:

    kanban  ->  worker detected and assigned  ->  project + task  ->  Start  ->  the agent is running
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest

_ROOT = Path(__file__).resolve().parents[1]

# The first line any agent CLI prints when it is not signed in.
_LOGGED_OUT = "Not logged in · Please run /login"

_FAKE_CLAUDE = """#!/bin/sh
case "$1" in
  --version) echo "1.0.0 (Fake Claude)"; exit 0 ;;
  --help) echo "Usage: claude [options] [prompt]"; echo "  --model <model>"; echo "  --add-dir <dirs...>"; exit 0 ;;
esac
{behaviour}
"""
_RUNS = 'printf "%s\\n" "$KANBAN_AGENT_NAME" > "$FIRST_RUN_MARKER"\nsleep 60'
_LOGGED_OUT_RUN = f'echo "{_LOGGED_OUT}"\nexit 1'


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Board:
    """A real `kanban` process serving a brand-new SQLite database under a throwaway HOME."""

    def __init__(self, tmp_path: Path, behaviour: str):
        real_tmux = shutil.which("tmux")
        if not real_tmux:
            pytest.skip("tmux is needed to launch agents")
        self.tmp = tmp_path
        self.home = tmp_path / "home"
        self.workspace = tmp_path / "workspace"
        self.cwd = tmp_path / "elsewhere"  # deliberately not a git repository
        self.marker = tmp_path / "worker-started.txt"
        bin_dir = tmp_path / "bin"
        for directory in (self.home, self.workspace, self.cwd, bin_dir):
            directory.mkdir()
        self.tmux_socket = "first-run-" + uuid.uuid4().hex[:10]
        self.real_tmux = real_tmux
        # The wrapper gives this test its own tmux server so cleanup cannot touch the developer's sessions.
        tmux = bin_dir / "tmux"
        tmux.write_text(f'#!/bin/sh\nexec "{real_tmux}" -L {self.tmux_socket} "$@"\n', encoding="utf-8")
        tmux.chmod(0o755)
        claude = bin_dir / "claude"
        claude.write_text(_FAKE_CLAUDE.format(behaviour=behaviour), encoding="utf-8")
        claude.chmod(0o755)

        # The server mints this on the first authenticated request; a client that has to call it first
        # would be racing the server, so the test brings its own.
        self.token = uuid.uuid4().hex
        (self.home / ".kanban").mkdir(mode=0o700)
        token_file = self.home / ".kanban" / "token"
        token_file.write_text(self.token, encoding="utf-8")
        token_file.chmod(0o600)

        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        env = os.environ.copy()
        for name in (
            "DATABASE_URL",  # a clean install has no database configuration at all
            "KANBAN_STRICT_WORKFLOW",  # the shipped default is what is under test
            "KANBAN_TESTING",  # keep the real token authentication
            "KANBAN_REGISTER_ALL_ADAPTERS",
            "XDG_DATA_HOME",
            "KANBAN_DATA_HOME",
            "KANBAN_PORT",
            "KANBAN_API_BASE",
            "KANBAN_PROJECT_ROOT",
            "KANBAN_INSTANCE_ID",
        ):
            env.pop(name, None)
        env.update(
            {
                "HOME": str(self.home),
                "PATH": str(bin_dir) + os.pathsep + env.get("PATH", ""),
                "FIRST_RUN_MARKER": str(self.marker),
                "KANBAN_NO_BROWSER": "1",
                "PYTHONPATH": str(_ROOT / "src") + os.pathsep + env.get("PYTHONPATH", ""),
            }
        )
        self.env = env
        self.log_path = tmp_path / "kanban.log"
        self._log = self.log_path.open("w+", encoding="utf-8")
        self.process = subprocess.Popen(
            [sys.executable, "-m", "agent_kanban_pm", "--port", str(self.port)],
            cwd=self.cwd,
            env=env,
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )
        self.api = httpx.Client(base_url=self.base_url, timeout=15, trust_env=False)

    def log(self) -> str:
        self._log.flush()
        return self.log_path.read_text(encoding="utf-8")

    def wait_until_ready(self) -> None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            assert self.process.poll() is None, "kanban exited during startup:\n" + self.log()
            try:
                if self.api.get("/health").status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        else:
            pytest.fail("kanban did not become healthy:\n" + self.log())
        self.api.headers["Authorization"] = f"Bearer {self.token}"

    def start_first_task(self) -> tuple[int, int]:
        """Do what a new user does on the board: project, task, Start. Returns (project_id, task_id)."""
        project = self.api.post("/projects", json={"name": "First run", "path": str(self.workspace)})
        project.raise_for_status()
        project_id = project.json()["id"]
        stages = {
            s["name"].lower().replace(" ", "_"): s["id"]
            for s in self.api.get(f"/projects/{project_id}").json()["stages"]
        }
        task = self.api.post(
            "/tasks", json={"title": "Say hello", "project_id": project_id, "stage_id": stages["backlog"]}
        )
        task.raise_for_status()
        task_id = task.json()["id"]
        # The UI's Start: put the worker on the card, then move it to To Do. Neither call carries an
        # override reason, and neither may ask for one.
        assigned = self.api.post(f"/ui/tasks/{task_id}/assign-role", json={"role": "worker"})
        assert assigned.status_code == 200, assigned.text
        moved = self.api.patch(f"/ui/tasks/{task_id}/move", json={"stage_id": stages["to_do"]})
        assert moved.status_code == 200, moved.text
        return project_id, task_id

    def close(self) -> None:
        self.api.close()
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        subprocess.run(
            [self.real_tmux, "-L", self.tmux_socket, "kill-server"],
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        # kill-server can leave the (dead) socket file behind; it is ours, so remove it.
        tmux_dir = Path(self.env.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}"
        (tmux_dir / self.tmux_socket).unlink(missing_ok=True)
        self._log.close()


@pytest.fixture
def make_board(tmp_path):
    boards = []

    def make(behaviour: str) -> Board:
        board = Board(tmp_path, behaviour)
        boards.append(board)
        board.wait_until_ready()
        return board

    yield make
    for board in boards:
        board.close()


def _wait_for(condition, *, seconds, describe):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.2)
    pytest.fail(f"Timed out waiting for {describe}")


def test_clean_install_runs_an_agent_without_overrides(make_board):
    board = make_board(_RUNS)

    log = board.log()
    assert "SQLite" in log, log
    assert "Worker:      Claude" in log and "found `claude` on PATH" in log, log
    assert "Traceback" not in log
    # No preferences existed: the worker was assigned for the user, and nothing else was.
    prefs = (board.home / ".kanban" / "preferences.yaml").read_text(encoding="utf-8")
    assert "worker:" in prefs and "agent: claude" in prefs
    assert "orchestrator" not in prefs
    assert board.api.get("/ui/api/workflow").json()["strict"] is False

    project_id, task_id = board.start_first_task()

    _wait_for(board.marker.exists, seconds=30, describe="the worker CLI to start")
    assert board.marker.read_text(encoding="utf-8").strip() == "claude"
    session = _wait_for(
        lambda: next((s for s in board.api.get("/agents/sessions", params={"project_id": project_id}).json()), None),
        seconds=15,
        describe="an agent session",
    )
    assert session["task_id"] == task_id
    assert str(session["workspace_path"]) == str(board.workspace)
    task = board.api.get(f"/tasks/{task_id}").json()
    assert task["status"] == "in_progress"


def test_logged_out_agent_says_so_on_the_card(make_board):
    board = make_board(_LOGGED_OUT_RUN)
    project_id, task_id = board.start_first_task()

    def failed_launch():
        rows = board.api.get("/agents/launch-requests", params={"project_id": project_id}).json()
        return next((row for row in rows if row["task_id"] == task_id and row["status"] == "failed"), None)

    row = _wait_for(failed_launch, seconds=60, describe="the launch to fail")
    # Not just "CLI exited with status 1": the CLI's own words and what to do about it.
    assert "not signed in" in row["last_error"]
    assert "Please run /login" in row["last_error"]
    assert "status 1" not in row["last_error"] or "Please run /login" in row["last_error"]
