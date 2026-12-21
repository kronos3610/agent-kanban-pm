"""First-run guidance: the wizard defaults to a CLI that is installed, and both it and doctor say when no worker exists."""

import argparse

import pytest

from agent_kanban_pm import cli
from agent_kanban_pm.runtime import db_preflight, doctor, preferences
from agent_kanban_pm.runtime.db_preflight import DatabaseCheck


@pytest.fixture
def wizard(monkeypatch, capsys):
    """Run `kanban init` with scripted answers. Returns (run, saved_preferences)."""
    monkeypatch.setattr(db_preflight, "check_database", lambda *args, **kwargs: DatabaseCheck(True, "db/kanban", "ok"))
    saved = []
    # The suite relies on there being no preferences file in its throwaway HOME.
    monkeypatch.setattr(cli, "save_preferences", saved.append)

    def run(installed: set[str], answers: dict[str, str] | None = None) -> str:
        monkeypatch.setattr(cli, "_cli_installed", lambda adapter: adapter.name in installed)

        def answer(prompt: str) -> str:
            return next((reply for key, reply in (answers or {}).items() if key in prompt), "")

        monkeypatch.setattr("builtins.input", answer)
        cli.cmd_init(argparse.Namespace())
        return capsys.readouterr().out

    return run, saved


def test_agent_list_marks_what_is_installed(wizard):
    run, _ = wizard

    output = run({"claude"})

    claude = next(line for line in output.splitlines() if "Claude (Anthropic)" in line and "roles:" in line)
    aider = next(line for line in output.splitlines() if "Aider" in line and "roles:" in line)
    assert claude.endswith("[installed]")
    assert aider.endswith("[not installed]")


def test_orchestrator_defaults_to_an_installed_agent_not_the_first_listed(wizard):
    run, saved = wizard

    output = run({"claude"})  # Antigravity is listed before Claude but is not installed

    assert "Select orchestrator agent (default: Claude (Anthropic)):" in output
    assert saved[0].manager.agent == "claude"


def test_first_installed_candidate_wins_when_several_are_installed(wizard):
    run, saved = wizard

    run({"claude", "antigravity"})

    assert saved[0].manager.agent == "antigravity"  # listed first of the two


def test_explicit_choice_still_beats_the_default(wizard):
    run, saved = wizard

    run({"claude"}, {"Enter number or name": "antigravity"})

    assert saved[0].manager.agent == "antigravity"


def test_no_installed_orchestrator_is_called_out(wizard):
    run, _ = wizard

    output = run(set())

    assert "is installed." in output
    assert "The orchestrator cannot start until you install one of them." in output


def test_missing_worker_is_called_out_with_an_installed_suggestion(wizard):
    run, saved = wizard

    output = run({"claude"})

    assert "No worker agent is configured yet, so no task can start." in output
    assert "kanban roles assign worker claude" in output
    assert saved[0].workers == []


def test_missing_worker_without_any_installed_agent_uses_a_placeholder(wizard):
    run, _ = wizard

    assert "kanban roles assign worker <agent>" in run(set())


def test_configured_worker_gets_no_warning(wizard):
    run, saved = wizard

    output = run({"claude"}, {"Agent for worker": "claude"})

    assert "No worker agent is configured" not in output
    assert [w.agent for w in saved[0].workers] == ["claude"]


def _preferences(*roles: str) -> preferences.Preferences:
    assignments = {role: preferences.RoleAssignment(agent="claude") for role in roles}
    return preferences.Preferences(roles=preferences.RoleConfig(**assignments))


@pytest.mark.parametrize(
    ("roles", "warns"),
    [(("orchestrator",), True), (("orchestrator", "worker"), False), (("worker",), False)],
)
def test_doctor_warns_when_no_worker_is_assigned(monkeypatch, roles, warns):
    monkeypatch.setattr(preferences, "load_preferences", lambda: _preferences(*roles))
    monkeypatch.setattr(
        doctor, "check_role", lambda role, assignment, adapter: doctor.RoleReport(role, assignment.agent, "claude")
    )

    general, reports = doctor.run_doctor()

    warnings = [f.message for f in general if f.level == doctor.WARN and "No worker role is assigned" in f.message]
    assert bool(warnings) is warns
    assert {r.role for r in reports} == set(roles)
    if warns:
        assert "kanban roles assign worker <agent>" in warnings[0]


def test_doctor_keeps_its_message_when_nothing_is_assigned(monkeypatch):
    monkeypatch.setattr(preferences, "load_preferences", _preferences)

    general, reports = doctor.run_doctor()

    assert reports == []
    assert any(f.level == doctor.WARN and f.message.startswith("No roles are assigned") for f in general)
