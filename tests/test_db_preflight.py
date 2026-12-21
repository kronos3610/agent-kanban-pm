"""The PostgreSQL preflight names the fix for common setup mistakes and never prints the password."""

import argparse
import os
import socket
import subprocess
import uuid

import psycopg
import pytest
from sqlalchemy.engine import make_url

from agent_kanban_pm import cli
from agent_kanban_pm.runtime import db_preflight, doctor
from agent_kanban_pm.runtime.db_preflight import DatabaseCheck, check_database
from agent_kanban_pm.runtime.instance import normalize_database_url

SECRET = "s3cr3t-pw-do-not-print"


def _unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _everything_shown(check: DatabaseCheck) -> str:
    return f"{check.target}\n{check.message}\n{check.hint}\n{check.line()}\n{check.report()}"


def _connect_raises(monkeypatch, error: Exception) -> None:
    def refuse(*args, **kwargs):
        raise error

    monkeypatch.setattr(db_preflight.psycopg, "connect", refuse)


def test_unreachable_server_says_how_to_start_it():
    port = _unused_port()

    check = check_database(f"postgresql://kanban:{SECRET}@127.0.0.1:{port}/kanban", timeout=2)

    assert not check.ok
    assert check.target == f"127.0.0.1:{port}/kanban"
    assert "Connection refused" in check.message
    assert "docker compose up -d --wait postgres" in check.hint
    assert SECRET not in _everything_shown(check)


def test_reachable_database_passes():
    check = check_database(timeout=10)  # conftest points DATABASE_URL at the test database

    assert check.ok, check.report()
    assert check.target.endswith(f"/{make_url(os.environ['DATABASE_URL']).database}")
    assert check.line() == f"PostgreSQL: connected to {check.target}"


def test_missing_database_names_createdb():
    name = "kanban_missing_" + uuid.uuid4().hex[:8]
    url = make_url(os.environ["DATABASE_URL"]).set(database=name)

    check = check_database(url.render_as_string(hide_password=False), timeout=10)

    assert not check.ok
    assert f'database "{name}" does not exist' in check.message
    assert f"createdb {name}" in check.hint


@pytest.mark.parametrize(
    ("driver_message", "message", "hint"),
    [
        (
            'connection failed: connection to server at "db", port 5432 failed: FATAL:  password authentication failed for user "kanban"',
            'password authentication failed for user "kanban"',
            "user and password in DATABASE_URL",
        ),
        (
            'connection failed: connection to server at "db", port 5432 failed: FATAL:  role "bob" does not exist',
            'role "bob" does not exist',
            "user and password in DATABASE_URL",
        ),
        (
            'connection failed: connection to server at "db", port 5432 failed: FATAL:  no pg_hba.conf entry for host "1.2.3.4"',
            'no pg_hba.conf entry for host "1.2.3.4"',
            "user and password in DATABASE_URL",
        ),
        (
            'connection failed: connection to server at "db", port 5432 failed: FATAL:  database "kanban" does not exist',
            'database "kanban" does not exist',
            "createdb kanban",
        ),
        ("connection failed: connection timeout expired", "connection timeout expired", "No answer within 3s"),
        (
            'connection failed: connection to server at "db", port 5432 failed: Connection refused\n\tIs the server running?',
            'connection to server at "db", port 5432 failed: Connection refused',
            "Start PostgreSQL",
        ),
        (
            'connection failed: could not translate host name "db" to address: Name or service not known',
            'could not translate host name "db" to address: Name or service not known',
            "Start PostgreSQL",
        ),
        ("something unexpected", "something unexpected", "Check DATABASE_URL and that PostgreSQL is running"),
    ],
)
def test_failures_are_classified(monkeypatch, driver_message, message, hint):
    _connect_raises(monkeypatch, psycopg.OperationalError(driver_message))

    check = check_database("postgresql://kanban:pw@db:5432/kanban", timeout=3)

    assert not check.ok
    assert check.message == message
    assert hint in check.hint


@pytest.mark.parametrize(
    ("error", "hint"),
    [
        (psycopg.errors.InvalidCatalogName("odd words"), "createdb kanban"),
        (psycopg.errors.InvalidPassword("odd words"), "user and password in DATABASE_URL"),
        (psycopg.errors.InvalidAuthorizationSpecification("odd words"), "user and password in DATABASE_URL"),
    ],
)
def test_server_error_codes_are_classified_without_matching_text(monkeypatch, error, hint):
    _connect_raises(monkeypatch, error)

    check = check_database("postgresql://kanban:pw@db:5432/kanban")

    assert hint in check.hint


def test_password_is_redacted_if_a_driver_ever_echoes_it(monkeypatch):
    _connect_raises(monkeypatch, psycopg.OperationalError(f"weird failure for {SECRET}"))

    check = check_database(f"postgresql://kanban:{SECRET}@db:5432/kanban")

    assert "weird failure for ***" in check.message
    assert SECRET not in _everything_shown(check)


def test_short_password_does_not_mangle_other_words(monkeypatch):
    _connect_raises(monkeypatch, psycopg.OperationalError("connection failed: connection timeout expired"))

    check = check_database("postgresql://kanban:x@db:5432/kanban")

    assert check.message == "connection timeout expired"


@pytest.mark.parametrize(
    "url",
    [
        "sqlite:///kanban.db",
        "postgresql+asyncpg://kanban:pw@127.0.0.1:5432/kanban",
        "postgresql://kanban:pw@127.0.0.1:5432",
        "not a url at all",
    ],
)
def test_other_urls_are_rejected_before_any_connection(monkeypatch, url):
    def must_not_connect(*args, **kwargs):
        raise AssertionError("connected")

    monkeypatch.setattr(db_preflight.psycopg, "connect", must_not_connect)

    check = check_database(url)

    assert not check.ok
    assert "not a PostgreSQL URL" in check.message
    assert "kanban-import-sqlite" in check.hint


def test_connection_parameters_keep_options_and_decode_the_password():
    url = make_url("postgresql://kanban:p%40ss@db:5433/app?options=-c%20search_path%3Dtest&sslmode=require")

    params = db_preflight._connection_parameters(url)

    assert params == {
        "host": "db",
        "port": 5433,
        "dbname": "app",
        "user": "kanban",
        "password": "p@ss",
        "options": "-c search_path=test",
        "sslmode": "require",
    }


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "postgresql+psycopg"])
def test_normalize_database_url_accepts_postgresql(scheme):
    assert normalize_database_url(f"{scheme}://u:p@h:5432/d") == "postgresql+psycopg://u:p@h:5432/d"


@pytest.mark.parametrize("raw", ["sqlite:///x.db", "postgresql://u:p@h/", "mysql://u:p@h/d"])
def test_normalize_database_url_rejects_everything_else(raw):
    with pytest.raises(ValueError, match="PostgreSQL"):
        normalize_database_url(raw)


def _failed_check(monkeypatch) -> DatabaseCheck:
    failed = DatabaseCheck(False, "db:5432/kanban", "Connection refused", "Start PostgreSQL.")
    monkeypatch.setattr(db_preflight, "check_database", lambda *args, **kwargs: failed)
    return failed


def test_run_stops_with_the_reason_before_starting_anything(monkeypatch, capsys):
    _failed_check(monkeypatch)

    def must_not_run(*args, **kwargs):
        raise AssertionError("continued past the failed check")

    launched = []
    real_popen = subprocess.Popen

    def tracking_popen(command, *args, **kwargs):  # git calls during setup still run
        launched.append(command)
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", tracking_popen)
    monkeypatch.setattr("agent_kanban_pm.runtime.adapter_loader.copy_bundled_adapters", must_not_run)
    args = argparse.Namespace(host=None, port=None, api_base=None, supervisor=False, all_roles=False)

    with pytest.raises(SystemExit) as stopped:
        cli.cmd_run(args)

    assert stopped.value.code == 1
    error = capsys.readouterr().err
    assert "ERROR: Cannot use PostgreSQL (db:5432/kanban)" in error
    assert "Connection refused" in error
    assert "Start PostgreSQL." in error
    assert "Traceback" not in error
    assert not any("uvicorn" in " ".join(map(str, command)) for command in launched)


@pytest.mark.parametrize("reachable", [True, False])
def test_doctor_lists_the_database_first_and_fails_when_it_is_down(monkeypatch, capsys, reachable):
    check = DatabaseCheck(reachable, "db:5432/kanban", "connected" if reachable else "Connection refused", "")
    monkeypatch.setattr(db_preflight, "check_database", lambda *args, **kwargs: check)
    monkeypatch.setattr(doctor, "run_doctor", lambda: ([doctor.Finding(doctor.OK, "git: /usr/bin/git")], []))

    if reachable:
        cli.cmd_doctor(argparse.Namespace())
    else:
        with pytest.raises(SystemExit) as stopped:
            cli.cmd_doctor(argparse.Namespace())
        assert stopped.value.code == 1

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Environment"
    expected = "[ok  ] PostgreSQL: connected to db:5432/kanban" if reachable else "[FAIL] PostgreSQL (db:5432/kanban)"
    assert expected in lines[1]
    assert "git: /usr/bin/git" in lines[2]


def test_init_warns_about_an_unreachable_database_but_still_finishes(monkeypatch, capsys):
    _failed_check(monkeypatch)
    monkeypatch.setattr("builtins.input", lambda *args: "")
    # The suite relies on there being no preferences file in its throwaway HOME.
    monkeypatch.setattr(cli, "save_preferences", lambda prefs: None)

    cli.cmd_init(argparse.Namespace())

    output = capsys.readouterr().out
    assert "SETUP COMPLETE" in output
    assert "WARNING: Cannot use PostgreSQL (db:5432/kanban)" in output
    assert "`kanban run` will not start until this is fixed." in output
