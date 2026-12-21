"""Check that the configured agent CLIs can actually be launched.

Agent CLIs rename and drop flags between releases. A stale flag in an adapter
makes every session for that agent exit within milliseconds, which looks like
"the agent errored" on the board. These checks name the real cause.

Nothing here starts an agent or sends a prompt: only ``--version`` and
``--help`` are run.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass
class Finding:
    level: str
    message: str


@dataclass
class RoleReport:
    role: str
    agent: str
    command: str
    findings: list[Finding] = field(default_factory=list)

    @property
    def level(self) -> str:
        levels = {f.level for f in self.findings}
        return FAIL if FAIL in levels else WARN if WARN in levels else OK


def _run(argv: list[str], timeout: int = 15) -> tuple[int | None, str]:
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        return result.returncode, (result.stdout + "\n" + result.stderr).strip()
    except subprocess.TimeoutExpired:
        return None, f"no answer within {timeout}s"
    except OSError as exc:
        return None, str(exc)


@lru_cache(maxsize=64)
def _help_text(path: str, mtime: float) -> str | None:
    code, text = _run([path, "--help"])
    return text if code == 0 and text else None


def cli_help(path: str) -> str | None:
    try:
        return _help_text(path, os.path.getmtime(path))
    except OSError:
        return None


def long_flags(args: Iterable[str]) -> list[str]:
    """The ``--flag`` names in an argument template, without values."""
    flags = []
    for arg in args:
        match = re.match(r"^(--[A-Za-z0-9][A-Za-z0-9-]*)", str(arg))
        if match and match.group(1) not in flags:
            flags.append(match.group(1))
    return flags


def unknown_flags(command: str, args: Iterable[str]) -> list[str]:
    """Flags the CLI's own ``--help`` does not mention. Empty if help is unavailable."""
    path = shutil.which(command)
    if not path:
        return []
    text = cli_help(path)
    if not text:
        return []
    return [
        flag for flag in long_flags(args) if not re.search(rf"(?<![A-Za-z0-9-]){re.escape(flag)}(?![A-Za-z0-9-])", text)
    ]


def check_role(role: str, assignment, adapter) -> RoleReport:
    command = adapter.invoke.command
    report = RoleReport(role=role, agent=assignment.agent, command=command)
    path = shutil.which(command)
    if not path:
        report.findings.append(Finding(FAIL, f"`{command}` is not on PATH"))
        return report

    info_flag = adapter.invoke.info_flag or "--version"
    code, text = _run([path, info_flag])
    first_line = text.splitlines()[0][:100] if text else ""
    if code == 0:
        report.findings.append(Finding(OK, f"{path} ({first_line or 'runs'})"))
    else:
        report.findings.append(
            Finding(
                FAIL,
                f"`{command} {info_flag}` failed: {first_line or 'no output'}",
            )
        )
        return report

    autonomy = getattr(assignment, "autonomy", "supervised")
    checks = [("task", list(adapter.task_command.args))]
    if autonomy == "auto":
        checks.append(("auto mode", list(adapter.task_command.auto_args)))
    if cli_help(path) is None:
        report.findings.append(Finding(WARN, f"`{command} --help` gave no output, so its flags could not be checked"))
    for label, args in checks:
        missing = unknown_flags(command, args)
        if missing:
            report.findings.append(
                Finding(
                    WARN,
                    f"{label} flags not listed by `{command} --help`: {', '.join(missing)}. "
                    f"If sessions exit immediately, update ~/.kanban/agents/{adapter.name}.yaml",
                )
            )

    model = getattr(assignment, "model", None)
    from agent_kanban_pm.runtime.model_catalog import model_choices
    from agent_kanban_pm.runtime.model_selection import selection_flag

    known = set(model_choices(adapter))
    if (
        selection_flag(adapter)
        and model
        and model != "default"
        and not model.endswith("-default")
        and known
        and model not in known
    ):
        report.findings.append(
            Finding(
                WARN,
                f"model `{model}` is not in the adapter's model list ({', '.join(sorted(known))})",
            )
        )
    return report


def run_doctor() -> tuple[list[Finding], list[RoleReport]]:
    from agent_kanban_pm.runtime.adapter_loader import load_all_adapters, standalone_assignment_to_adapter
    from agent_kanban_pm.runtime.preferences import load_preferences

    general: list[Finding] = []
    for tool, needed in (("git", True), ("tmux", False)):
        path = shutil.which(tool)
        if path:
            general.append(Finding(OK, f"{tool}: {path}"))
        elif needed:
            general.append(Finding(FAIL, f"{tool} is not installed; task worktrees and merging need it"))
        else:
            general.append(Finding(WARN, f"{tool} is not installed; sessions use the built-in PTY runner"))

    prefs = load_preferences()
    if not prefs:
        general.append(Finding(FAIL, "No preferences found. Run: kanban init"))
        return general, []
    adapters = {a.name: a for a in load_all_adapters()}
    reports = []
    for role, assignment in prefs.get_role_assignments().items():
        if not assignment or not assignment.agent:
            continue
        adapter = adapters.get(assignment.agent)
        if adapter is None:
            try:
                adapter = standalone_assignment_to_adapter(role, assignment)
            except Exception as exc:
                report = RoleReport(role=role, agent=assignment.agent, command="-")
                report.findings.append(Finding(FAIL, f"no adapter named `{assignment.agent}`: {exc}"))
                reports.append(report)
                continue
        reports.append(check_role(role, assignment, adapter))
    if not reports:
        general.append(Finding(WARN, "No roles are assigned. Run: kanban roles assign worker <agent>"))
    elif not any(report.role == "worker" for report in reports):
        general.append(
            Finding(WARN, "No worker role is assigned, so no task can start. Run: kanban roles assign worker <agent>")
        )
    return general, reports
