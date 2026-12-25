"""First-run behaviour that needs no server: CLI detection, `kanban init`, the bare command, the port, failure text."""

import subprocess
import sys

import pytest

from agent_kanban_pm import cli
from agent_kanban_pm.runtime import bootstrap, instance, preferences
from agent_kanban_pm.runtime.adapter_loader import copy_bundled_adapters, load_all_adapters
from agent_kanban_pm.runtime.failure_hints import explain_exit, last_output
from agent_kanban_pm.runtime.preferences import Preferences, RoleAssignment, RoleConfig


@pytest.fixture
def home_prefs(monkeypatch, tmp_path):
    """Point preferences.yaml at a throwaway file and start with no cached copy."""
    path = tmp_path / "preferences.yaml"
    monkeypatch.setattr(preferences, "PREFERENCES_PATH", path)
    monkeypatch.setattr(preferences, "_cache", None)
    copy_bundled_adapters()
    return path


def only_installed(monkeypatch, *commands):
    """Pretend exactly these commands are on PATH."""
    monkeypatch.setattr(
        bootstrap.shutil, "which", lambda command, *a, **kw: f"/usr/bin/{command}" if command in commands else None
    )


# --- detection and the automatic worker --------------------------------------------------------------


def test_detection_prefers_claude_and_skips_clis_that_are_not_installed(monkeypatch, home_prefs):
    only_installed(monkeypatch, "agy", "codex", "claude", "aider")
    names = [adapter.name for adapter in bootstrap.detect_installed_agents()]
    assert names == ["claude", "codex", "aider", "antigravity"]
    only_installed(monkeypatch, "codex")
    assert [adapter.name for adapter in bootstrap.detect_installed_agents()] == ["codex"]
    only_installed(monkeypatch)
    assert bootstrap.detect_installed_agents() == []


def test_first_run_assigns_the_best_installed_cli_as_the_only_role(monkeypatch, home_prefs):
    only_installed(monkeypatch, "agy", "claude", "opencode")
    result = bootstrap.ensure_worker()
    assert result.status == "assigned" and result.agent.name == "claude"
    saved = preferences.load_preferences()
    assert set(saved.get_role_assignments()) == {"worker"}
    assert saved.get_role_assignments()["worker"].agent == "claude"
    assert saved.manager is None
    assert saved.workflow.strict is False


def test_an_existing_worker_is_never_replaced(monkeypatch, home_prefs):
    preferences.save_preferences(Preferences(roles=RoleConfig(worker=RoleAssignment(agent="opencode"))))
    only_installed(monkeypatch, "claude", "opencode")
    result = bootstrap.ensure_worker()
    assert result.status == "already_configured" and result.agent.name == "opencode"
    assert preferences.load_preferences().get_role_assignments()["worker"].agent == "opencode"


def test_other_roles_survive_the_automatic_worker(monkeypatch, home_prefs):
    preferences.save_preferences(Preferences(roles=RoleConfig(git_pr=RoleAssignment(agent="codex"))))
    only_installed(monkeypatch, "claude", "codex")
    assert bootstrap.ensure_worker().status == "assigned"
    assignments = preferences.load_preferences().get_role_assignments()
    assert assignments["worker"].agent == "claude" and assignments["git_pr"].agent == "codex"


def test_nothing_installed_writes_nothing_and_says_so(monkeypatch, home_prefs):
    only_installed(monkeypatch)
    result = bootstrap.ensure_worker()
    assert result.status == "no_agent_found" and result.agent is None
    assert not home_prefs.exists()
    assert "No supported agent CLI" in bootstrap.NO_AGENT_HELP


# --- kanban init -------------------------------------------------------------------------------------


def run_cli(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["kanban", *argv])
    cli.main()


def test_init_with_all_defaults_assigns_an_installed_worker(monkeypatch, home_prefs, capsys):
    only_installed(monkeypatch, "agy", "claude")
    run_cli(monkeypatch, "init", "--yes")
    out = capsys.readouterr().out
    assert "SETUP COMPLETE" in out and "Claude" in out
    saved = preferences.load_preferences()
    assert saved.get_role_assignments()["worker"].agent == "claude"
    assert saved.manager is None  # the orchestrator is optional now


def test_init_refuses_to_report_success_when_no_cli_is_installed(monkeypatch, home_prefs, capsys):
    only_installed(monkeypatch)
    with pytest.raises(SystemExit) as stopped:
        run_cli(monkeypatch, "init", "--yes")
    assert stopped.value.code == 1
    out = capsys.readouterr().out
    assert "SETUP INCOMPLETE" in out and "SETUP COMPLETE" not in out
    assert not home_prefs.exists()


def test_init_keeps_settings_it_does_not_ask_about(monkeypatch, home_prefs):
    preferences.save_preferences(Preferences(workflow=preferences.WorkflowConfig(strict=True)))
    only_installed(monkeypatch, "claude")
    run_cli(monkeypatch, "init", "--yes")
    assert preferences.load_preferences().workflow.strict is True


def test_init_survives_a_closed_stdin(monkeypatch, home_prefs):
    """Piped or CI use: EOF on every prompt means 'take the default', not a crash."""
    only_installed(monkeypatch, "claude")
    monkeypatch.setattr("builtins.input", lambda *_: (_ for _ in ()).throw(EOFError()))
    run_cli(monkeypatch, "init")
    assert preferences.load_preferences().get_role_assignments()["worker"].agent == "claude"


def test_init_can_pick_a_different_installed_cli(monkeypatch, home_prefs):
    only_installed(monkeypatch, "claude", "codex")
    answers = iter(["codex", "", ""])  # worker, autonomy default, no more roles
    monkeypatch.setattr("builtins.input", lambda *_: next(answers))
    run_cli(monkeypatch, "init")
    assert preferences.load_preferences().get_role_assignments()["worker"].agent == "codex"


# --- the bare command --------------------------------------------------------------------------------


def test_no_command_starts_the_board(monkeypatch):
    started = []
    monkeypatch.setattr(cli, "cmd_run", started.append)
    run_cli(monkeypatch)
    assert len(started) == 1 and started[0].no_browser is False and started[0].port is None
    run_cli(monkeypatch, "--no-browser", "--port", "9001")
    assert started[1].no_browser is True and started[1].port == 9001
    run_cli(monkeypatch, "run", "--port", "9002")
    assert started[2].port == 9002


def test_python_dash_m_runs_the_same_command():
    result = subprocess.run(
        [sys.executable, "-m", "agent_kanban_pm", "--version"], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0 and result.stdout.startswith("kanban ")


def test_the_package_name_is_a_console_script():
    import tomllib
    from pathlib import Path

    scripts = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())["project"]["scripts"]
    assert scripts["agent-kanban-pm"] == scripts["kanban"] == "agent_kanban_pm.cli:main"


# --- the port ----------------------------------------------------------------------------------------


@pytest.fixture
def free_port_scan(monkeypatch):
    monkeypatch.delenv("KANBAN_PORT", raising=False)
    monkeypatch.delenv("KANBAN_PROJECT_ROOT", raising=False)
    monkeypatch.setattr(instance, "_WORKTREE_CACHE", {})
    monkeypatch.setattr(instance, "_find_available_port", lambda start, host="127.0.0.1": start)


def test_a_folder_that_is_not_a_git_repository_uses_port_8000(monkeypatch, tmp_path, free_port_scan):
    """It used to be treated as a secondary worktree, so the port came from a hash of the folder name."""
    monkeypatch.chdir(tmp_path)
    assert instance._is_primary_worktree() is True
    assert instance.get_port() == 8000


def test_a_git_repository_uses_port_8000_and_its_linked_worktree_does_not(monkeypatch, tmp_path, free_port_scan):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git = ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    linked = tmp_path / "linked"
    subprocess.run([*git, "worktree", "add", "-q", "-b", "side", str(linked)], check=True)
    monkeypatch.chdir(repo)
    assert instance.get_port() == 8000
    monkeypatch.setattr(instance, "_WORKTREE_CACHE", {})
    monkeypatch.chdir(linked)
    assert instance._is_primary_worktree() is False
    assert 8000 <= instance.get_port() < 8100


# --- why an agent stopped ----------------------------------------------------------------------------


def test_a_logged_out_cli_is_named_as_such_with_its_own_words():
    text = explain_exit("\x1b[31mNot logged in · Please run /login\x1b[0m\n", 1, agent="claude")
    assert text.startswith("claude is not signed in.")
    assert "Not logged in · Please run /login" in text
    assert "retry" in text


@pytest.mark.parametrize(
    "output",
    [
        "Invalid API key · Please run /login",
        "Error: not signed in. Run `codex login`.",
        "401 Unauthorized",
        "Your OAuth token has expired",
        "Missing API key: set OPENAI_API_KEY",
    ],
)
def test_common_signed_out_messages_are_recognised(output):
    assert "not signed in" in explain_exit(output, 1, agent="cli")


def test_other_failures_still_quote_the_last_output():
    text = explain_exit("compiling…\nerror: unknown flag --prompt\n", 2, agent="codex")
    assert text == "codex exited with status 2. Its last output: “compiling… / error: unknown flag --prompt”."


def test_usage_limits_are_named():
    assert "usage or billing limit" in explain_exit("429 rate limit exceeded", 1, agent="claude")


def test_silence_points_at_doctor():
    assert "kanban doctor" in explain_exit("", 127, agent="aider")
    assert "kanban doctor" in explain_exit("\n\n  \n", None, agent="aider")


def test_secrets_in_the_last_output_are_masked():
    text = explain_exit("Using key sk-ant-api03-abcdefghijklmnopqrstuvwxyz\nboom", 1, agent="claude")
    assert "abcdefghijklmnopqrstuvwxyz" not in text
    assert "[REDACTED]" in text


def test_the_archived_transcript_is_used_when_the_pane_is_gone(monkeypatch):
    monkeypatch.setattr("agent_kanban_pm.runtime.failure_hints.read_tail", lambda sid: "Please run /login\n")
    assert "not signed in" in explain_exit("", 1, agent="claude", session_id=7)


def test_only_the_tail_of_a_long_capture_is_kept():
    pane = "\n".join(f"line {i}" for i in range(500))
    tail = last_output(pane)
    assert tail.endswith("line 499") and "line 10 " not in tail and len(tail) <= 300


def test_the_installed_adapters_all_load_for_detection(home_prefs):
    assert {a.name for a in load_all_adapters()} >= {"claude", "codex", "opencode"}


# --- an unreachable database -------------------------------------------------------------------------


def test_an_unreachable_database_is_one_line_not_a_traceback(tmp_path):
    """A mistyped DATABASE_URL used to dump a Python traceback (and could echo the password)."""
    import os

    env = {k: v for k, v in os.environ.items() if k not in {"KANBAN_TESTING", "KANBAN_STRICT_WORKFLOW"}}
    env.update(
        HOME=str(tmp_path),
        DATABASE_URL="postgresql://kanban:hunter2@127.0.0.1:1/kanban",
        KANBAN_NO_BROWSER="1",
    )
    result = subprocess.run(
        [sys.executable, "-m", "agent_kanban_pm", "--port", "8123"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert output.startswith("error: Cannot connect to PostgreSQL"), output
    assert "unset DATABASE_URL" in output
    assert "Traceback" not in output
    assert "hunter2" not in output
