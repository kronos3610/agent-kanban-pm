"""Bundled adapters must reach installs that were seeded by an older release.

copy_bundled_adapters() used to return early whenever the user directory held
any YAML, so a directory seeded once was frozen forever and every later adapter
fix — corrected CLI flags included — never arrived.
"""

import pytest
import yaml

from agent_kanban_pm.runtime import adapter_loader


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    bundled.mkdir()
    user.mkdir()
    monkeypatch.setattr(adapter_loader, "BUNDLED_ADAPTERS_DIR", bundled)
    monkeypatch.setattr(adapter_loader, "USER_ADAPTERS_DIR", user)
    return bundled, user


def _write(path, name, version, command):
    path.write_text(
        yaml.safe_dump(
            {
                "name": name,
                "display_name": name.title(),
                "version": version,
                "invoke": {"command": command},
            }
        ),
        encoding="utf-8",
    )


def test_a_newer_bundled_adapter_replaces_the_stale_local_copy(dirs):
    bundled, user = dirs
    _write(bundled / "demo.yaml", "demo", "1.1", "new-command")
    _write(user / "demo.yaml", "demo", "1.0", "old-command")

    adapter_loader.copy_bundled_adapters()

    refreshed = yaml.safe_load((user / "demo.yaml").read_text(encoding="utf-8"))
    assert refreshed["version"] == "1.1"
    assert refreshed["invoke"]["command"] == "new-command"


def test_the_replaced_copy_is_backed_up(dirs):
    bundled, user = dirs
    _write(bundled / "demo.yaml", "demo", "2.0", "new-command")
    _write(user / "demo.yaml", "demo", "1.0", "old-command")

    adapter_loader.copy_bundled_adapters()

    backup = user / "demo.yaml.bak-1.0"
    assert backup.exists()
    assert yaml.safe_load(backup.read_text(encoding="utf-8"))["invoke"]["command"] == "old-command"


def test_a_local_adapter_at_or_ahead_of_the_bundled_version_is_kept(dirs):
    bundled, user = dirs
    _write(bundled / "demo.yaml", "demo", "1.0", "bundled-command")
    _write(user / "demo.yaml", "demo", "1.4", "my-own-command")

    adapter_loader.copy_bundled_adapters()

    kept = yaml.safe_load((user / "demo.yaml").read_text(encoding="utf-8"))
    assert kept["invoke"]["command"] == "my-own-command"
    assert not (user / "demo.yaml.bak-1.4").exists()


def test_a_missing_adapter_is_still_installed(dirs):
    bundled, user = dirs
    _write(bundled / "demo.yaml", "demo", "1.0", "bundled-command")

    adapter_loader.copy_bundled_adapters()

    assert (user / "demo.yaml").exists()


def test_an_unparseable_local_file_is_treated_as_oldest(dirs):
    bundled, user = dirs
    _write(bundled / "demo.yaml", "demo", "1.0", "bundled-command")
    (user / "demo.yaml").write_text("{ not: valid: yaml", encoding="utf-8")

    adapter_loader.copy_bundled_adapters()

    assert yaml.safe_load((user / "demo.yaml").read_text(encoding="utf-8"))["version"] == "1.0"


def test_an_untouched_retired_stub_is_set_aside_and_stops_loading(dirs):
    _bundled, user = dirs
    _write(user / "crush.yaml", "crush", "1.0", "crush")

    adapter_loader.copy_bundled_adapters()

    assert not (user / "crush.yaml").exists()
    assert (user / "crush.yaml.bak-retired").exists()
    assert [adapter.name for adapter in adapter_loader.load_all_adapters()] == []


def test_a_retired_adapter_the_user_completed_is_kept(dirs):
    _bundled, user = dirs
    _write(user / "crush.yaml", "crush", "1.1", "crush")

    adapter_loader.copy_bundled_adapters()

    assert (user / "crush.yaml").exists()


def test_bundled_adapters_are_the_supported_set_and_all_can_run_a_task():
    bundled = sorted(adapter_loader.bundled_adapters_dir().glob("*.yaml"))
    specs = [adapter_loader.load_adapter(path) for path in bundled]

    assert [spec.name for spec in specs] == [
        "aider",
        "antigravity",
        "claude",
        "codex",
        "copilot",
        "cursor",
        "droid",
        "goose",
        "opencode",
        "qwen",
    ]
    assert all(spec.task_command is not None for spec in specs)


def test_the_goose_stub_is_replaced_by_the_working_adapter(dirs, monkeypatch):
    _bundled, user = dirs
    monkeypatch.setattr(adapter_loader, "BUNDLED_ADAPTERS_DIR", adapter_loader.bundled_adapters_dir())
    _write(user / "goose.yaml", "goose", "1.0", "goose")

    adapter_loader.copy_bundled_adapters()

    goose = adapter_loader.load_adapter(user / "goose.yaml")
    assert goose.task_command.args == ["run", "--interactive", "--text", "{prompt}"]
    assert goose.role_command.args == ["session"]


def test_new_adapters_pass_only_documented_flags():
    load = lambda name: adapter_loader.load_adapter(adapter_loader.bundled_adapters_dir() / f"{name}.yaml")  # noqa: E731
    qwen, droid = load("qwen"), load("droid")

    assert qwen.task_command.args == ["--prompt-interactive={prompt}"]
    assert qwen.task_command.auto_args == ["--approval-mode=yolo"]
    # Droid documents its autonomy and model flags for `droid exec` only.
    assert droid.invoke.model_flag is None
    assert droid.task_command.auto_args == []
    assert droid.modes == ["supervised"]
    assert droid.chat_designer.extra_args == ["exec"]


def test_codex_plans_through_exec_because_dash_p_is_its_profile_flag():
    codex = adapter_loader.load_adapter(adapter_loader.bundled_adapters_dir() / "codex.yaml")

    assert codex.chat_designer.prompt_flag == ""
    assert codex.chat_designer.extra_args == ["exec"]


def test_doctor_reports_flags_the_cli_no_longer_lists(tmp_path, monkeypatch):
    from agent_kanban_pm.runtime import doctor

    cli = tmp_path / "fakeagent"
    cli.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "fakeagent 2.0"; exit 0; fi\n'
        'echo "Usage: fakeagent [--prompt TEXT] [--auto-approve]"\n'
    )
    cli.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    doctor._help_text.cache_clear()

    assert doctor.unknown_flags("fakeagent", ["--prompt={prompt}", "--full-auto", "{workspace}"]) == ["--full-auto"]
    assert doctor.unknown_flags("fakeagent", ["--auto-approve"]) == []
    assert doctor.unknown_flags("not-installed-cli", ["--anything"]) == []
