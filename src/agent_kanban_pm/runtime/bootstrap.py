"""First-run setup: use the agent CLIs that are already installed.

A fresh install used to need ``kanban init`` and its answers before anything
could run, and the wizard's defaults could pick a CLI that is not installed
(adapters were listed alphabetically, so "Antigravity" beat "Claude"). Here the
rule is simple and testable: look on PATH, prefer the well-known CLIs in a fixed
order, and make the best match the ``worker`` role if none is assigned yet.
Existing assignments are never changed.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field

from agent_kanban_pm.runtime.adapter_loader import AdapterSpec, load_all_adapters
from agent_kanban_pm.runtime.preferences import (
    Preferences,
    RoleAssignment,
    load_preferences,
    save_preferences,
)

# Most capable general-purpose coding CLIs first. Anything not listed follows
# alphabetically, so a newly added adapter still gets picked up.
PREFERRED_ORDER = (
    "claude",
    "codex",
    "opencode",
    "cursor",
    "copilot",
    "qwen",
    "goose",
    "droid",
    "aider",
    "antigravity",
)


@dataclass
class BootstrapResult:
    """What the first-run check found and did."""

    status: str  # "already_configured" | "assigned" | "no_agent_found"
    agent: AdapterSpec | None = None
    installed: list[AdapterSpec] = field(default_factory=list)


def detect_installed_agents(adapters: list[AdapterSpec] | None = None) -> list[AdapterSpec]:
    """Adapters whose CLI is on PATH, best first. Retired CLIs are never offered."""
    rank = {name: index for index, name in enumerate(PREFERRED_ORDER)}
    found = [
        adapter
        for adapter in (adapters if adapters is not None else load_all_adapters())
        if not adapter.deprecated and shutil.which(adapter.invoke.command)
    ]
    return sorted(found, key=lambda adapter: (rank.get(adapter.name, len(rank)), adapter.name))


def pick_worker(installed: list[AdapterSpec]) -> AdapterSpec | None:
    """The installed CLI that should do the work: one that declares the role, else the best any."""
    return next((a for a in installed if "worker" in a.roles), installed[0] if installed else None)


def ensure_worker() -> BootstrapResult:
    """Assign the best installed CLI as the worker when no worker is set.

    Adds only the missing ``worker`` assignment to preferences.yaml. It never
    replaces an existing assignment and never creates an orchestrator.
    """
    adapters = load_all_adapters()
    installed = detect_installed_agents(adapters)
    prefs = load_preferences()
    current = prefs.get_role_assignments().get("worker") if prefs else None
    if current:
        by_name = {a.name: a for a in adapters}
        return BootstrapResult("already_configured", by_name.get(current.agent), installed)
    chosen = pick_worker(installed)
    if chosen is None:
        return BootstrapResult("no_agent_found", None, installed)
    prefs = prefs or Preferences()
    prefs.set_role_assignment("worker", RoleAssignment(agent=chosen.name, mode="headless"))
    save_preferences(prefs)
    return BootstrapResult("assigned", chosen, installed)


NO_AGENT_HELP = (
    "No supported agent CLI was found on your PATH, so there is nothing to run tasks yet.\n"
    "Install one of: claude (Claude Code), codex, opencode, cursor-agent, copilot, qwen, goose, droid, aider.\n"
    "Then run `kanban doctor` to check it, or start the board anyway and assign a CLI later in Settings."
)
