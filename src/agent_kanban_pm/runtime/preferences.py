"""Preferences loader for ~/.kanban/preferences.yaml.

Supports the 7-role taxonomy from AGENTS.md:
  orchestrator, ui, architecture, worker, test, diff_review, git_pr

Legacy `manager` and `workers` keys are auto-migrated to the new shape.
"""

import os
import re
import tempfile
import time
from enum import Enum
from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, Field

logger = __import__("logging").getLogger(__name__)

PREFERENCES_PATH = Path.home() / ".kanban" / "preferences.yaml"


class AgentRole(str, Enum):
    ORCHESTRATOR = "orchestrator"
    UI = "ui"
    ARCHITECTURE = "architecture"
    WORKER = "worker"
    TEST = "test"
    DIFF_REVIEW = "diff_review"
    GIT_PR = "git_pr"


AUTONOMY_SUPERVISED = "supervised"
AUTONOMY_AUTO = "auto"
_AUTONOMY_MODES = {AUTONOMY_SUPERVISED, AUTONOMY_AUTO}


class RoutingFallback(BaseModel):
    agent: str
    model: str | None = None


class RoutingConfig(BaseModel):
    """Opt-in routing policy for a role's explicitly listed agents."""

    strategy: str = "ordered"
    min_headroom_percent: float = 10.0


class RoleAssignment(BaseModel):
    agent: str
    mode: str = "headless"
    model: str | None = None
    models: list[str] = Field(default_factory=list)
    command: str | None = None
    display_name: str | None = None
    protocol: str = "stdio"
    capabilities: list[str] = Field(default_factory=list)
    prompt_flag: str | None = None
    chat_stdin: bool | None = None
    chat_timeout_seconds: int | None = None
    owns: list[str] = Field(default_factory=list)
    review_only: bool = False
    fallbacks: list[RoutingFallback] = Field(default_factory=list)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    # "supervised" (default): the CLI keeps its approval prompts and risky
    # actions surface in the Kanban approval queue. "auto": the launcher adds
    # the adapter's bypass flags (task_command.auto_args, e.g.
    # --permission-mode bypassPermissions) so the agent never pauses to ask.
    autonomy: str = AUTONOMY_SUPERVISED

    @property
    def is_standalone_cli(self) -> bool:
        """True when this role directly names a local CLI instead of an adapter."""
        return self.command is not None

    @property
    def is_auto(self) -> bool:
        return self.autonomy == AUTONOMY_AUTO


class RoleConfig(BaseModel):
    orchestrator: RoleAssignment | None = None
    ui: RoleAssignment | None = None
    architecture: RoleAssignment | None = None
    worker: RoleAssignment | None = None
    test: RoleAssignment | None = None
    diff_review: RoleAssignment | None = None
    git_pr: RoleAssignment | None = None


class WorkerConfig(BaseModel):
    agent: str
    roles: list[str] = Field(default_factory=lambda: ["worker"])


class AutonomyConfig(BaseModel):
    require_approval_for: list[str] = Field(default_factory=lambda: ["project_create", "agent_add"])
    auto_approve: list[str] = Field(default_factory=lambda: ["task_move", "task_assign", "comment"])


class SchedulingConfig(BaseModel):
    """Conservative defaults for local agent execution.

    The runtime should feel predictable before it feels autonomous: one active
    implementation task per project, and one active task per agent.
    """

    project_parallel_limit: int = 1
    agent_active_task_limit: int = 1
    allow_parallel_review: bool = True
    allow_parallel_implementation: bool = False


class WorkflowConfig(BaseModel):
    """Board workflow policy.

    The default is a plain Kanban board: a human moves cards freely and a
    worker's finished handoff moves its card on to Review. Strict mode is an
    opt-in that enforces the stage policies (required outputs such as a plan
    and a test plan, diff review before Done, orchestrator-only moves) and
    asks for an override reason when a human skips one.
    """

    strict: bool = False


class ManagerConfig(BaseModel):
    agent: str
    model: str
    mode: str = "auto"


class Preferences(BaseModel):
    manager: ManagerConfig | None = None
    workers: list[WorkerConfig] = Field(default_factory=list)
    roles: RoleConfig | None = None
    custom_roles: dict[str, RoleAssignment] = Field(default_factory=dict)
    autonomy: AutonomyConfig = Field(default_factory=AutonomyConfig)
    scheduling: SchedulingConfig = Field(default_factory=SchedulingConfig)
    workflow: WorkflowConfig = Field(default_factory=WorkflowConfig)

    def get_roles(self) -> RoleConfig:
        if self.roles:
            return self.roles
        migrated = RoleConfig()
        if self.manager:
            migrated.orchestrator = RoleAssignment(
                agent=self.manager.agent,
                mode=self.manager.mode,
                model=self.manager.model,
            )
        for w in self.workers:
            for r in w.roles:
                ra = RoleAssignment(agent=w.agent, mode="headless")
                if r == "worker":
                    if migrated.worker is None:
                        migrated.worker = ra
                elif r == "ui":
                    migrated.ui = ra
                elif r == "architecture":
                    migrated.architecture = ra
                elif r == "test":
                    migrated.test = ra
                elif r == "diff_review":
                    migrated.diff_review = ra
                elif r == "git_pr":
                    migrated.git_pr = ra
        return migrated

    def get_role_assignments(self) -> dict[str, RoleAssignment]:
        rc = self.get_roles()
        assignments = {}
        for field_name in RoleConfig.model_fields:
            ra = getattr(rc, field_name)
            if ra is not None:
                assignments[field_name] = ra
        assignments.update(self.custom_roles)
        return assignments

    def set_role_assignment(self, role_name: str, assignment: RoleAssignment) -> None:
        validate_role_name(role_name)
        if role_name in RoleConfig.model_fields:
            if self.roles is None:
                self.roles = RoleConfig()
            setattr(self.roles, role_name, assignment)
        else:
            self.custom_roles[role_name] = assignment

    def autonomy_for_role(self, role_name: str | None) -> str:
        """Return the autonomy mode for *role_name* ("supervised" unless the
        role assignment explicitly opts into "auto").

        Unknown or missing values fall back to supervised: a typo in
        preferences.yaml must never silently unlock bypass-approval flags.
        """
        if not role_name:
            return AUTONOMY_SUPERVISED
        assignment = self.get_role_assignments().get(role_name)
        if not assignment:
            return AUTONOMY_SUPERVISED
        return assignment.autonomy if assignment.autonomy in _AUTONOMY_MODES else AUTONOMY_SUPERVISED


def validate_role_name(role_name: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,39}", role_name or ""):
        raise ValueError("Role must be 2-40 chars: lowercase letters, numbers, underscores; start with a letter")
    return role_name


_cache: Optional["Preferences"] = None
_cache_ts: float = 0.0
_cache_mtime: float = 0.0
_CACHE_TTL: float = 5.0  # seconds


def load_preferences() -> Optional["Preferences"]:
    global _cache, _cache_ts, _cache_mtime
    if not PREFERENCES_PATH.exists():
        _cache = None
        return None
    try:
        current_mtime = PREFERENCES_PATH.stat().st_mtime
    except OSError:
        _cache = None
        return None
    now = time.monotonic()
    if _cache is not None and current_mtime == _cache_mtime and (now - _cache_ts) < _CACHE_TTL:
        return _cache
    try:
        with open(PREFERENCES_PATH, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        _cache = Preferences(**data)
        _cache_ts = now
        _cache_mtime = current_mtime
        return _cache
    except Exception as e:
        logger.error(f"Failed to load preferences: {e}")
        return None


def save_preferences(prefs: Preferences):
    global _cache, _cache_ts, _cache_mtime
    PREFERENCES_PATH.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=PREFERENCES_PATH.parent, delete=False) as f:
        pending = Path(f.name)
        try:
            yaml.safe_dump(prefs.model_dump(exclude_none=True), f, sort_keys=False, allow_unicode=True)
            f.close()
            pending.replace(PREFERENCES_PATH)
        finally:
            pending.unlink(missing_ok=True)
    _cache = prefs
    _cache_ts = time.monotonic()
    try:
        _cache_mtime = PREFERENCES_PATH.stat().st_mtime
    except OSError:
        _cache_mtime = 0.0
    logger.info(f"Preferences saved to {PREFERENCES_PATH}")


STRICT_WORKFLOW_ENV = "KANBAN_STRICT_WORKFLOW"
_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


def is_strict_workflow() -> bool:
    """True when the board enforces stage policies. Off unless explicitly enabled.

    ``KANBAN_STRICT_WORKFLOW`` overrides ``workflow.strict`` in preferences.yaml
    so a CI job or a one-off run can force either mode.
    """
    forced = os.getenv(STRICT_WORKFLOW_ENV, "").strip().lower()
    if forced in _TRUTHY:
        return True
    if forced in _FALSY:
        return False
    prefs = load_preferences()
    return bool(prefs and prefs.workflow.strict)


def set_strict_workflow(strict: bool) -> None:
    """Persist the strict-workflow switch, creating preferences.yaml if needed."""
    prefs = load_preferences() or Preferences()
    prefs.workflow = WorkflowConfig(strict=bool(strict))
    save_preferences(prefs)


def get_manager_agent_name() -> str | None:
    prefs = load_preferences()
    if not prefs:
        return None
    roles = prefs.get_roles()
    if roles.orchestrator:
        return roles.orchestrator.agent
    if prefs.manager:
        return prefs.manager.agent
    return None


def get_manager_mode() -> str:
    prefs = load_preferences()
    if not prefs:
        return "auto"
    roles = prefs.get_roles()
    if roles.orchestrator:
        return roles.orchestrator.mode
    if prefs.manager:
        return prefs.manager.mode
    return "auto"
