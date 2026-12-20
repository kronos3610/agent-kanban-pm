"""Role Supervisor.

Manages headless agent processes in separate tmux sessions per the
7-role taxonomy defined in AGENTS.md. Each role runs as its own
process with its own heartbeat, session, and terminal stream.

The supervisor is opt-in (`kanban run --supervisor`, or `kanban roles start`).
Task work does not need it: the server launches one session per assigned task.
When started it:
1. Reads role assignments from preferences.yaml
2. Resolves each role's adapter spec from the registry
3. Spawns each agent in a tmux session with proper env vars
4. Monitors session health, restarts on failure
5. Captures terminal output per task/session
"""

import json
import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from agent_kanban_pm.runtime.adapter_loader import (
    AdapterSpec,
    load_all_adapters,
    standalone_assignment_to_adapter,
)
from agent_kanban_pm.runtime.instance import get_mcp_config_dir, get_tmux_prefix
from agent_kanban_pm.runtime.preferences import (
    RoleAssignment,
    load_preferences,
)
from agent_kanban_pm.runtime.process_launcher import (
    capture_pane,
    has_session,
    kill_session,
    runner_available,
    send_prompt_reply,
    send_text,
    start_session,
)

logger = logging.getLogger(__name__)

TMUX_SESSION_PREFIX = "kanban"

# Prompt patterns are now loaded from agent_kanban_pm.runtime.prompt_patterns which
# merges builtin, adapter YAML, and user-defined patterns.
from agent_kanban_pm.runtime.prompt_patterns import deliver_if_current, detect_prompt  # noqa: E402


@dataclass
class ManagedSession:
    role: str
    agent: str
    tmux_session: str
    pid: int | None = None
    process: subprocess.Popen | None = None
    adapter: AdapterSpec | None = None
    restart_count: int = 0
    last_seen: float = 0.0
    entity_id: int | None = None
    agent_session_id: int | None = None
    project_id: int | None = None
    pending_approval_id: int | None = None
    prompt_reconciled: bool = False
    last_pane_signature: str | None = None


def tmux_capture_pane(session_name: str, lines: int = 50) -> str:
    """Capture the last N lines from a session."""
    return capture_pane(session_name, lines)


def tmux_send_text(session_name: str, text: str, press_enter: bool = True) -> None:
    """Send literal text to a session, optionally followed by Enter."""
    send_text(session_name, text, press_enter)


def tmux_available() -> bool:
    return runner_available()


def _tmux_session_prefix():
    return get_tmux_prefix()


def tmux_session_name(role: str) -> str:
    return f"{_tmux_session_prefix()}-{role}"


def tmux_kill(session_name: str) -> bool:
    return kill_session(session_name)


def tmux_is_running(session_name: str) -> bool:
    return has_session(session_name)


def build_env_for_role(
    role: str,
    assignment: RoleAssignment,
    adapter: AdapterSpec,
    api_base: str,
) -> dict[str, str]:
    env = os.environ.copy()
    env["KANBAN_AGENT_NAME"] = adapter.name
    env["KANBAN_AGENT_ROLE"] = role
    env["KANBAN_API_BASE"] = api_base
    if adapter.auth.env_var and adapter.auth.env_var in os.environ:
        pass
    return env


def build_command_for_role(
    adapter: AdapterSpec,
    assignment: RoleAssignment,
    role: str,
    api_base: str,
    mcp_config_path: Path | None = None,
) -> list:
    cmd_path = shutil.which(adapter.invoke.command)
    if not cmd_path:
        raise FileNotFoundError(f"CLI tool not found: {adapter.invoke.command}")

    args = [cmd_path]
    if mcp_config_path and adapter.invoke.mcp_flag:
        args.extend([adapter.invoke.mcp_flag, str(mcp_config_path)])
    elif (adapter.protocol == "mcp" and adapter.invoke.mcp_flag) or (
        adapter.protocol == "stdio" and adapter.invoke.mcp_flag
    ):
        args.append(adapter.invoke.mcp_flag)

    model = assignment.model or (adapter.models[0].id if adapter.models else None)
    from agent_kanban_pm.runtime.model_selection import model_arguments

    args.extend(model_arguments(adapter, model))

    is_auto = getattr(assignment, "autonomy", "supervised") == "auto"

    # An adapter that declares role_command has said exactly how it starts as a
    # persistent service, so take it verbatim; task_command describes a one-shot
    # task run and does not survive having its prompt removed.
    if adapter.role_command is not None:
        role_args = list(adapter.role_command.args)
        if is_auto:
            role_args.extend(adapter.role_command.auto_args)
        for arg in role_args:
            if arg not in args:
                args.append(arg)
        return args

    # Otherwise fall back to filtering task_command, which works for adapters
    # whose task args are plain flags.
    # Bypass/yolo flags live in task_command.auto_args and are added only when
    # this role's assignment explicitly opts into autonomy: auto.
    if adapter.task_command:
        extra_args = list(adapter.task_command.args)
        if is_auto:
            extra_args.extend(adapter.task_command.auto_args)

        def _is_task_placeholder(value: str) -> bool:
            return "{prompt}" in value or "{workspace}" in value

        index = 0
        while index < len(extra_args):
            arg = extra_args[index]
            following = extra_args[index + 1] if index + 1 < len(extra_args) else None
            index += 1
            # Persistent roles run as background services, so they receive no
            # task prompt or workspace. Dropping the placeholder on its own
            # would leave the flag that introduces it with nothing to consume:
            # `claude ... --add-dir` exits with "argument missing" and the role
            # never starts. Drop the flag together with its placeholder value.
            if _is_task_placeholder(arg):
                continue
            if arg in ["--print", "-p"]:
                continue
            if arg.startswith("-") and following is not None and _is_task_placeholder(following):
                index += 1
                continue
            if arg not in args:
                args.append(arg)

    return args


def generate_mcp_config_for_role(
    adapter: AdapterSpec,
    role: str,
    api_base: str,
) -> Path:
    config_dir = get_mcp_config_dir()
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / f"kanban_mcp_{role}.json"

    config = {
        "mcpServers": {
            "kanban": {
                "command": sys.executable,
                "args": ["-m", "agent_kanban_pm.mcp.server"],
                "env": {
                    "KANBAN_AGENT_NAME": adapter.name,
                    "KANBAN_AGENT_ROLE": role,
                    "KANBAN_API_BASE": api_base,
                },
            }
        }
    }

    config_path.write_text(json.dumps(config, indent=2))
    return config_path


def spawn_role_in_tmux(
    role: str,
    assignment: RoleAssignment,
    adapter: AdapterSpec,
    api_base: str,
    workspace_path: str | None = None,
    task_prompt: str | None = None,
) -> ManagedSession:
    session_name = tmux_session_name(role)
    env = build_env_for_role(role, assignment, adapter, api_base)
    mcp_config_path = generate_mcp_config_for_role(adapter, role, api_base)
    args = build_command_for_role(adapter, assignment, role, api_base, mcp_config_path)

    cwd = workspace_path or os.getcwd()
    if task_prompt:
        args.extend(["-p", task_prompt])

    if tmux_available():
        start_session(
            session_name=session_name,
            cwd=cwd,
            args=args,
            env=env,
            kill_existing=True,
        )

        from agent_kanban_pm.runtime.pty_manager import pty_manager

        proc = pty_manager.get_session_process(session_name)

        logger.info(f"Spawned role '{role}' (agent={adapter.name}) in session '{session_name}'")
        return ManagedSession(
            role=role,
            agent=adapter.name,
            tmux_session=session_name,
            pid=proc.pid if proc else None,
            process=proc,
            adapter=adapter,
            last_seen=time.time(),
        )

    raise RuntimeError("No execution runner available.")


class RoleSupervisor:
    def __init__(self, api_base: str = ""):
        if api_base:
            self.api_base = api_base
        else:
            from agent_kanban_pm.runtime.instance import get_api_base

            self.api_base = get_api_base()
        self.sessions: dict[str, ManagedSession] = {}
        self._running = False

    def start(self, only_roles: list[str] | None = None):
        """Open standing sessions; ``only_roles`` limits which roles get one."""
        prefs = load_preferences()
        if not prefs:
            logger.error("No preferences found. Run: kanban init")
            return

        adapters = {a.name: a for a in load_all_adapters()}
        role_assignments = prefs.get_role_assignments()

        if not role_assignments:
            logger.warning("No role assignments configured. Only starting manager daemon.")
            return

        for role_name, assignment in role_assignments.items():
            if only_roles is not None and role_name not in only_roles:
                continue
            adapter = adapters.get(assignment.agent)
            if not adapter:
                adapter = standalone_assignment_to_adapter(role_name, assignment)

            if not shutil.which(adapter.invoke.command):
                logger.warning(f"CLI '{adapter.invoke.command}' for role '{role_name}' not found in PATH. Skipping.")
                continue

            session = spawn_role_in_tmux(
                role=role_name,
                assignment=assignment,
                adapter=adapter,
                api_base=self.api_base,
            )
            session.entity_id = self._resolve_agent_entity_id(adapter.name)
            if session.entity_id is None:
                logger.warning(
                    f"Could not resolve entity_id for adapter '{adapter.name}'. "
                    "Will retry approval binding on the next prompt."
                )
            self.sessions[role_name] = session

        self._running = True
        logger.info(f"Role supervisor started with {len(self.sessions)} sessions.")

    def stop(self):
        self._running = False
        for role_name, session in self.sessions.items():
            if tmux_available() and session.tmux_session:
                tmux_kill(session.tmux_session)
                logger.info(f"Killed tmux session for role '{role_name}'")
            elif session.process:
                session.process.terminate()
                logger.info(f"Terminated process for role '{role_name}' (pid={session.pid})")
        self.sessions.clear()

    def status(self) -> dict:
        result = {}
        for role_name, session in self.sessions.items():
            alive = False
            if tmux_available() and session.tmux_session:
                alive = tmux_is_running(session.tmux_session)
            elif session.process:
                alive = session.process.poll() is None

            result[role_name] = {
                "agent": session.agent,
                "tmux_session": session.tmux_session,
                "alive": alive,
                "restart_count": session.restart_count,
                "pid": session.pid,
            }
        return result

    def restart(self, role_name: str):
        prefs = load_preferences()
        if not prefs:
            return

        adapters = {a.name: a for a in load_all_adapters()}
        role_assignments = prefs.get_role_assignments()
        assignment = role_assignments.get(role_name)
        if not assignment:
            logger.error(f"No assignment for role '{role_name}'")
            return

        adapter = adapters.get(assignment.agent)
        if not adapter:
            adapter = standalone_assignment_to_adapter(role_name, assignment)

        old_session = self.sessions.get(role_name)
        if old_session:
            if tmux_available() and old_session.tmux_session:
                tmux_kill(old_session.tmux_session)
            elif old_session.process:
                old_session.process.terminate()

        session = spawn_role_in_tmux(
            role=role_name,
            assignment=assignment,
            adapter=adapter,
            api_base=self.api_base,
        )
        session.entity_id = self._resolve_agent_entity_id(adapter.name)
        if session.entity_id is None:
            logger.warning(
                f"Could not resolve entity_id for adapter '{adapter.name}'. "
                "Will retry approval binding on the next prompt."
            )
        session.restart_count = (old_session.restart_count if old_session else 0) + 1
        self.sessions[role_name] = session
        logger.info(f"Restarted role '{role_name}' (restart count: {session.restart_count})")

    def wait(self):
        try:
            while self._running:
                time.sleep(2)
                self._check_health()
                self._poll_prompts_and_resume()
        except KeyboardInterrupt:
            logger.info("Supervisor interrupted. Stopping all sessions.")
            self.stop()

    def _check_health(self):
        for role_name, session in list(self.sessions.items()):
            alive = False
            if tmux_available() and session.tmux_session:
                alive = tmux_is_running(session.tmux_session)
            elif session.process:
                alive = session.process.poll() is None

            if not alive and self._running:
                if session.restart_count >= 5:
                    logger.error(f"Role '{role_name}' exceeded max restarts (5); leaving stopped.")
                    continue
                backoff = min(60, 2**session.restart_count)
                logger.warning(f"Role '{role_name}' session died. Restarting in {backoff}s...")
                time.sleep(backoff)
                try:
                    self.restart(role_name)
                except Exception as exc:
                    logger.error(f"Failed to restart role '{role_name}': {exc}")

    # -----------------------------------------------------------------
    # Approval queue integration
    # -----------------------------------------------------------------

    def _api_request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        entity_id: int | None = None,
    ) -> dict | None:
        url = f"{self.api_base.rstrip('/')}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)  # noqa: S310
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if entity_id is not None:
            req.add_header("X-Entity-ID", str(entity_id))
        try:
            from agent_kanban_pm.runtime.instance import get_auth_token

            req.add_header("X-Kanban-Token", get_auth_token())
        except Exception:
            pass
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
                payload = resp.read().decode("utf-8")
                return json.loads(payload) if payload else {}
        except urllib.error.HTTPError as exc:
            logger.debug(f"Approval API {method} {path} -> HTTP {exc.code}")
        except (urllib.error.URLError, OSError) as exc:
            logger.debug(f"Approval API {method} {path} unreachable: {exc}")
        except json.JSONDecodeError:
            logger.debug(f"Approval API {method} {path} returned non-JSON")
        return None

    def _resolve_agent_entity_id(self, agent_name: str) -> int | None:
        result = self._api_request("GET", "/entities?entity_type=agent")
        if not isinstance(result, list):
            return None
        for item in result:
            if item.get("name") == agent_name:
                return int(item["id"])
        return None

    def _refresh_project_binding(self, session: ManagedSession) -> None:
        """Do not guess across projects or attach a standing role to a managed task runner."""
        if session.entity_id is None:
            session.entity_id = self._resolve_agent_entity_id(session.agent)
        if session.entity_id is None:
            return
        records = self._api_request(
            "GET", f"/agents/sessions?agent_id={session.entity_id}&active_only=true&standing_only=true&limit=2"
        )
        if not isinstance(records, list) or len(records) != 1:
            logger.warning("Waiting for an unambiguous session for %s", session.role)
            return
        session.agent_session_id = records[0]["id"]
        session.project_id = records[0]["project_id"]

    def _poll_prompts_and_resume(self):
        for session in list(self.sessions.values()):
            try:
                if session.tmux_session and tmux_is_running(session.tmux_session):
                    self._poll_prompt(session)
            except Exception:
                logger.exception("Could not check prompt for role %s", session.role)

    def _poll_prompt(self, session):
        pane = tmux_capture_pane(session.tmux_session, lines=200)
        if not pane.strip():
            return
        detection = detect_prompt(pane)
        if not detection:
            session.last_pane_signature = None
            if session.prompt_reconciled and session.pending_approval_id is None:
                return
        if detection and detection[1] == "system":
            prefs = load_preferences()
            if prefs and prefs.autonomy_for_role(session.role) == "auto":
                if session.last_pane_signature != detection[0]:
                    session.last_pane_signature = detection[0]
                    deliver_if_current(
                        session.tmux_session, detection, "approved", tmux_capture_pane, detect_prompt, send_prompt_reply
                    )
                if not session.pending_approval_id:
                    return
                detection = None
        if detection:
            session.last_pane_signature = None
        if session.agent_session_id is None:
            self._refresh_project_binding(session)
            session.prompt_reconciled = session.agent_session_id is None
        if session.agent_session_id is None or session.entity_id is None:
            return
        path = f"/agents/sessions/{session.agent_session_id}/terminal-prompt"
        body = {"role": session.role, "approval_id": session.pending_approval_id}
        if detection:
            body.update(prompt=detection[0], kind=detection[1])
        result = self._api_request("POST", path, body, entity_id=session.entity_id)
        if result is None:
            return
        session.prompt_reconciled = True
        session.pending_approval_id = result.get("id")
        if result.get("ended"):
            session.agent_session_id = None
            session.project_id = None
        if detection and result.get("decision"):
            outcome = deliver_if_current(
                session.tmux_session, detection, result["decision"], tmux_capture_pane, detect_prompt, send_prompt_reply
            )
            self._api_request(
                "POST",
                path,
                {"role": session.role, "approval_id": result["id"], "outcome": outcome},
                entity_id=session.entity_id,
            )
