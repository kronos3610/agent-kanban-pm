"""Kanban CLI — start the board, set up agents, and manage roles.

Usage:
    kanban                    # Start the board (finds your agent CLI, opens the browser)
    kanban init               # Choose the agent that does your tasks
    kanban doctor             # Check the assigned agent CLIs can launch
    kanban agents list        # Show installed adapters
    kanban daemon start       # Start manager daemon
    kanban daemon status      # Check daemon status
    kanban daemon stop        # Stop manager daemon
    kanban run                # Same as `kanban`; add --supervisor for standing role sessions
    kanban roles list         # Show role assignments
    kanban roles assign <role> <agent>  # Assign agent to role
    kanban roles start        # Start all role agents
    kanban roles stop         # Stop all role agents
    kanban roles status       # Show role session status
"""

import argparse
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from agent_kanban_pm.runtime.adapter_loader import discover_popular_clis, load_all_adapters
from agent_kanban_pm.runtime.handoff_protocol import (
    STATUS_TEMPLATE,
    available_handoff_agents,
    build_handoff_instructions,
    ensure_instruction_aliases,
    profile_for_agent,
    read_status_file,
)
from agent_kanban_pm.runtime.model_catalog import model_choices
from agent_kanban_pm.runtime.model_selection import configured_defaults
from agent_kanban_pm.runtime.preferences import (
    AUTONOMY_AUTO,
    AUTONOMY_SUPERVISED,
    PREFERENCES_PATH,
    AgentRole,
    ManagerConfig,
    Preferences,
    RoleAssignment,
    RoleConfig,
    load_preferences,
    save_preferences,
)


def _ask(prompt, default=""):
    """input() that takes the default on an empty answer or a closed stdin (pipes, CI)."""
    try:
        answer = input(prompt).strip()
    except EOFError:
        return default
    return answer or default


def _resolve_adapter(choice, adapters):
    """Match a typed number, adapter name or display name; None when nothing matches."""
    if not choice:
        return None
    if choice.isdigit():
        index = int(choice) - 1
        return adapters[index] if 0 <= index < len(adapters) else None
    lowered = choice.lower()
    return next((a for a in adapters if lowered in (a.name.lower(), a.display_name.lower())), None)


_OPTIONAL_ROLES = [
    ("orchestrator", "Orchestrator", "splits big requests into cards and routes them (used by `kanban chat`)"),
    ("ui", "UI", "frontend views and UX polish"),
    ("architecture", "Architecture", "design notes and architectural fit"),
    ("test", "Test", "writes and runs tests"),
    ("diff_review", "Diff review", "reviews diffs for risk before they merge"),
    ("git_pr", "Git/PR", "branches, commits, pushes and opens pull requests"),
]


def cmd_init(args):
    """Pick the agent that does your tasks. Everything else is optional."""
    from agent_kanban_pm.runtime.adapter_loader import copy_bundled_adapters
    from agent_kanban_pm.runtime.bootstrap import NO_AGENT_HELP, detect_installed_agents, pick_worker

    copy_bundled_adapters()
    adapters = [a for a in load_all_adapters() if not a.deprecated]
    if not adapters:
        print("No adapters found. Make sure you have agent YAMLs in ~/.kanban/agents/")
        sys.exit(1)
    installed = detect_installed_agents(adapters)
    interactive = not args.yes

    print("Agent Kanban PM setup\n")
    if not installed:
        print(NO_AGENT_HELP)
        print("\nSETUP INCOMPLETE: no worker was assigned.")
        sys.exit(1)

    print("Agent CLIs found on this machine:")
    for index, adapter in enumerate(installed, 1):
        print(f"  {index}. {adapter.display_name} ({adapter.invoke.command})")
    missing = [a.invoke.command for a in adapters if a not in installed]
    if missing:
        print(f"Not installed: {', '.join(missing)}")

    prefs = load_preferences() or Preferences()
    existing = prefs.get_role_assignments().get("worker")
    default_worker = next((a for a in installed if existing and a.name == existing.agent), None) or pick_worker(
        installed
    )
    print()
    answer = _ask(f"Which agent should do your tasks? [{default_worker.display_name}]: ") if interactive else ""
    worker = _resolve_adapter(answer, installed) or default_worker
    if answer and worker is default_worker and _resolve_adapter(answer, installed) is None:
        print(f"  '{answer}' is not one of the installed agents; using {worker.display_name}.")

    autonomy = AUTONOMY_SUPERVISED
    if interactive:
        print("\nBy default the agent asks before it writes files or runs commands, and the request")
        print("appears on the board for you to approve. Automatic mode never asks: it runs with the")
        print("CLI's bypass flags (worktrees still keep its changes on a separate branch).")
        if _ask("Let the agent run without asking? [y/N]: ", "n").lower() in ("y", "yes"):
            autonomy = AUTONOMY_AUTO

    assigned = {"worker": RoleAssignment(agent=worker.name, mode="headless", autonomy=autonomy)}
    if interactive and _ask("\nSet up more roles (reviewer, tester, ...)? [y/N]: ", "n").lower() in ("y", "yes"):
        print("Optional. Press Enter to skip a role.")
        for role_key, label, description in _OPTIONAL_ROLES:
            choice = _ask(f"  {label} - {description} [skip]: ")
            picked = _resolve_adapter(choice, installed)
            if picked:
                assigned[role_key] = RoleAssignment(agent=picked.name, mode="headless", autonomy=autonomy)
            elif choice:
                print(f"    '{choice}' is not an installed agent; skipping {label}.")

    for role_key, chosen in assigned.items():
        previous = prefs.get_role_assignments().get(role_key)
        keep = (
            previous.model_copy(update={"autonomy": autonomy}) if previous and previous.agent == chosen.agent else None
        )
        prefs.set_role_assignment(role_key, keep or chosen)
        assigned[role_key] = keep or chosen
    if "orchestrator" in assigned:
        orchestrator = assigned["orchestrator"]
        prefs.manager = ManagerConfig(agent=orchestrator.agent, model="default", mode=orchestrator.mode)
    save_preferences(prefs)

    print("\nSETUP COMPLETE")
    names = {a.name: a.display_name for a in adapters}
    for role_key, assignment in assigned.items():
        print(f"  {role_key:<14} {names.get(assignment.agent, assignment.agent)} (approvals: {assignment.autonomy})")
    print(f"  Saved to {PREFERENCES_PATH}")
    print("\nNext: run `kanban` to start the board, or `kanban doctor` to check the CLI first.")


def cmd_agents_list(args):
    adapters = load_all_adapters()
    if not adapters:
        print("No adapters found in ~/.kanban/agents/")
        return

    print(f"{'Name':<20} {'Display Name':<25} {'Roles':<20} {'Default Model':<24} {'Active'}")
    print("-" * 110)
    defaults = configured_defaults([a.name for a in adapters])
    for a in adapters:
        available = shutil.which(a.invoke.command) is not None
        status = "deprecated" if a.deprecated else "yes" if available else "no (CLI missing)"
        default_model = defaults.get(a.name) or (a.models[0].id if a.models else "default")
        available_ids = model_choices(a)
        print(f"{a.name:<20} {a.display_name:<25} {', '.join(a.roles):<20} {default_model:<24} {status}")
        if len(available_ids) > 1:
            print("  Models: " + ", ".join(available_ids))


def cmd_agents_discover(args):
    """Check common CLI tools without adding them to the registry."""
    results = discover_popular_clis()
    print("Detected local CLI tools (read-only scan; nothing is registered):")
    print(f"{'Command':<18} {'Display Name':<22} {'Installed':<10} Path")
    print("-" * 90)
    for item in results:
        installed = "yes" if item.installed else "no"
        print(f"{item.command:<18} {item.display_name:<22} {installed:<10} {item.path or '-'}")


def cmd_daemon(args):
    from agent_kanban_pm.runtime.manager_daemon import start_manager_daemon

    start_manager_daemon()


def cmd_daemon_status(args):
    from agent_kanban_pm.runtime.manager_daemon import daemon_status

    status = daemon_status()
    print(f"Manager daemon: {'running' if status['running'] else 'stopped'}")
    if status.get("pid"):
        print(f"  PID: {status['pid']}")
    if status.get("uptime_seconds"):
        print(f"  Uptime: {status['uptime_seconds']}s")
    print(f"  {status['message']}")


def cmd_daemon_stop(args):
    from agent_kanban_pm.runtime.manager_daemon import daemon_stop

    result = daemon_stop()
    print(f"{'OK' if result['success'] else 'ERROR'}: {result['message']}")


def _database_label(url):
    """A short, password-free description of where the board keeps its data."""
    from sqlalchemy.engine import make_url

    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite":
        return f"SQLite ({parsed.database})"
    where = f"{parsed.host}:{parsed.port}" if parsed.host and parsed.port else (parsed.host or "local socket")
    return f"PostgreSQL ({where}/{parsed.database})"


def _wait_for_server(proc, port, host="127.0.0.1", timeout=40.0):
    """Poll /health until the server answers. False if it exits or never answers."""
    import urllib.error
    import urllib.request

    deadline = time.monotonic() + timeout
    url = f"http://{host}:{port}/health"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            time.sleep(0.25)
    return False


def _open_browser(url):
    """Open the board in the default browser when there is one to open. Never raises."""
    if os.getenv("KANBAN_NO_BROWSER", "").lower() in {"1", "true", "yes", "on"}:
        return False
    if sys.platform.startswith("linux") and not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        return False  # webbrowser would fall back to a text browser inside this terminal
    try:
        import webbrowser

        return webbrowser.open(url)
    except Exception:
        return False


def cmd_run(args):
    """Start the board: find the agent CLIs, make one the worker, serve the UI and open it."""
    if sys.platform == "win32":
        raise SystemExit("kanban run is supported on Linux and macOS. On Windows, run it inside WSL.")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)  # the banner must appear when piped to a file or `tee`
    from agent_kanban_pm.db_errors import DatabaseSetupError, preflight
    from agent_kanban_pm.runtime.instance import get_api_base, get_instance_info

    host = args.host or "127.0.0.1"
    try:
        info = get_instance_info(host=host)
        preflight()  # one readable line when the database is unreachable, not a traceback
    except DatabaseSetupError as exc:
        raise SystemExit(f"error: {exc}") from None
    default_port = info["port"]

    port = args.port or default_port
    api_base = args.api_base or get_api_base(port)
    with_supervisor = bool(getattr(args, "supervisor", False) or getattr(args, "all_roles", False))
    all_roles = bool(getattr(args, "all_roles", False))

    from agent_kanban_pm.runtime.adapter_loader import copy_bundled_adapters
    from agent_kanban_pm.runtime.bootstrap import NO_AGENT_HELP, ensure_worker

    copy_bundled_adapters()
    bootstrap = ensure_worker()

    print("=" * 60)
    print("KANBAN LOCAL RUNTIME")
    print("=" * 60)
    print(f"Port:        {port}")
    print(f"Database:    {_database_label(info['database_url'])}")
    if bootstrap.status == "assigned":
        print(f"Worker:      {bootstrap.agent.display_name} (found `{bootstrap.agent.invoke.command}` on PATH)")
    elif bootstrap.status == "already_configured" and bootstrap.agent is not None:
        installed = shutil.which(bootstrap.agent.invoke.command) is not None
        suffix = "" if installed else f"  <-- `{bootstrap.agent.invoke.command}` is not on PATH; run `kanban doctor`"
        print(f"Worker:      {bootstrap.agent.display_name}{suffix}")
    if port != 8000 and not args.port:
        print(f"Note:        port 8000 is unavailable here (in use, or a secondary git worktree); using {port}")
    print("=" * 60)
    if bootstrap.status == "no_agent_found":
        print(NO_AGENT_HELP + "\n")

    server_proc = None
    supervisor = None

    def _cleanup():
        if supervisor:
            supervisor.stop()
        if server_proc and server_proc.poll() is None:
            server_proc.terminate()
            try:
                server_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server_proc.kill()

    def _shutdown(signum=None, frame=None):
        print("\nShutting down...")
        _cleanup()
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    print(f"Starting server on {host}:{port}...")
    env = os.environ.copy()
    env["KANBAN_PORT"] = str(port)
    env["KANBAN_API_BASE"] = api_base
    if "DATABASE_URL" not in env:
        env["DATABASE_URL"] = info["database_url"]
    server_proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "agent_kanban_pm.app:app", "--host", host, "--port", str(port)],
        stdout=sys.stdout,
        stderr=sys.stderr,
        env=env,
    )

    probe_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host  # noqa: S104  (compared, not bound)
    if not _wait_for_server(server_proc, port, probe_host):
        if server_proc.poll() is not None:
            print(f"ERROR: the server exited during startup (code {server_proc.returncode}). The log above says why.")
        else:
            print("ERROR: the server did not answer on /health within 40 seconds.")
        _cleanup()
        sys.exit(1)

    ui_url = f"http://localhost:{port}"
    print(f"Server started (PID {server_proc.pid})")

    if with_supervisor:
        from agent_kanban_pm.runtime.role_supervisor import RoleSupervisor

        supervisor = RoleSupervisor(api_base=api_base)
        supervisor.start(only_roles=None if all_roles else ["orchestrator"])

        if supervisor.sessions:
            print(f"\nRole sessions started ({len(supervisor.sessions)}):")
            for role_name, session in supervisor.sessions.items():
                session_info = session.tmux_session or f"PID {session.pid}"
                print(f"  {role_name:16s} -> {session.agent} ({session_info})")

            if shutil.which("tmux"):
                print(f"\nAttach to sessions with: tmux attach -t {info['tmux_prefix']}-<role>")
                print("List all sessions:      tmux list-sessions")
        else:
            print("\nNo role sessions configured. Run 'kanban init' for setup.")

        monitor_thread = threading.Thread(target=supervisor.wait, daemon=True)
        monitor_thread.start()

    print(f"\n{'=' * 60}")
    print("Kanban is ready.")
    print(f"  Open: {ui_url}")
    print("  Create a project, add a task, press Start.  Ctrl+C stops the board.")
    print(f"{'=' * 60}")
    if not args.no_browser and _open_browser(ui_url):
        print(f"Opened {ui_url} in your browser.")

    try:
        server_proc.wait()
    except KeyboardInterrupt:
        _shutdown()
    finally:
        _cleanup()


def cmd_roles_list(args):
    prefs = load_preferences()
    if not prefs:
        print("No preferences found. Run: kanban init")
        return

    assignments = prefs.get_role_assignments()
    adapters = {a.name: a for a in load_all_adapters()}

    print(f"{'Role':<16} {'Agent':<16} {'Display Name':<25} {'Mode':<12} {'Model':<24} {'Active'}")
    print("-" * 110)

    if not assignments:
        print("No role assignments configured.")
        return

    for role_name, assignment in assignments.items():
        adapter = adapters.get(assignment.agent)
        command = adapter.invoke.command if adapter else (assignment.command or assignment.agent)
        display = adapter.display_name if adapter else (assignment.display_name or assignment.agent)
        default_model = adapter.models[0].id if adapter and adapter.models else "default"
        model = assignment.model or default_model
        available = shutil.which(command) is not None
        status = "yes" if available else "no"
        print(f"{role_name:<16} {assignment.agent:<16} {display:<25} {assignment.mode:<12} {model:<24} {status}")


def cmd_roles_assign(args):
    prefs = load_preferences()
    if not prefs:
        prefs = Preferences(manager=ManagerConfig(agent=args.agent, model="default", mode="headless"))

    adapters = {a.name: a for a in load_all_adapters()}
    role_name = args.role
    valid_roles = [r.value for r in AgentRole]
    if role_name not in valid_roles:
        print(f"Invalid role '{role_name}'. Valid roles: {', '.join(valid_roles)}")
        return

    mode = args.mode or "headless"
    explicit_models = [m.strip() for m in (args.models or "").split(",") if m.strip()]
    selected_model = args.model
    adapter = adapters.get(args.agent)
    if adapter and adapter.deprecated:
        print(f"WARNING: '{adapter.display_name}' is deprecated.")
        if adapter.deprecation_note:
            print(f"  {' '.join(adapter.deprecation_note.split())}")
    command = args.command
    if not adapter:
        command = command or args.agent
        if not shutil.which(command):
            print(f"Agent '{args.agent}' is not a configured adapter and CLI '{command}' was not found on PATH.")
            print("Use 'kanban agents discover' to see common installed CLIs.")
            return
        assignment = RoleAssignment(
            agent=args.agent,
            mode=mode,
            model=selected_model or (explicit_models[0] if explicit_models else None),
            models=explicit_models,
            command=command,
            display_name=args.display_name or args.agent,
            protocol=args.protocol,
            capabilities=[role_name],
            prompt_flag=getattr(args, "prompt_flag", None),
            chat_stdin=getattr(args, "chat_stdin", None),
            chat_timeout_seconds=getattr(args, "chat_timeout", None),
        )
    else:
        available_models = model_choices(adapter)
        if selected_model and available_models and selected_model not in available_models:
            print(f"Model '{selected_model}' is not in adapter model list: {', '.join(available_models)}")
            return
        assignment = RoleAssignment(
            agent=args.agent,
            mode=mode,
            model=selected_model or (available_models[0] if available_models else None),
            models=[m.id for m in adapter.models],
            prompt_flag=getattr(args, "prompt_flag", None),
            chat_stdin=getattr(args, "chat_stdin", None),
            chat_timeout_seconds=getattr(args, "chat_timeout", None),
        )

    if args.autonomy:
        assignment.autonomy = args.autonomy

    if prefs.roles is None:
        prefs.roles = RoleConfig()

    setattr(prefs.roles, role_name, assignment)

    if role_name == "orchestrator" and prefs.manager is None:
        prefs.manager = ManagerConfig(
            agent=args.agent,
            model=assignment.model or "default",
            mode=mode,
        )

    save_preferences(prefs)
    display = adapter.display_name if adapter else (args.display_name or args.agent)
    source = "adapter" if adapter else f"standalone CLI: {command}"
    model_note = f", model: {assignment.model}" if assignment.model else ""
    print(
        f"Assigned '{display}' to role '{role_name}' "
        f"(mode: {mode}, autonomy: {assignment.autonomy}{model_note}, {source})"
    )


def cmd_audit(args):
    """Print the agent audit trail: what ran, where, and under which autonomy.

    Reads the database directly rather than the HTTP API so the trail is still
    reachable when the server is down — which is exactly when someone is trying
    to work out what an agent did.
    """
    import asyncio
    import json as _json
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import desc, func, select

    from agent_kanban_pm.db import async_session_maker
    from agent_kanban_pm.models import AgentActivity, Entity

    async def _run():
        from agent_kanban_pm import db

        db.engine.echo = False

        query = select(AgentActivity).order_by(desc(AgentActivity.created_at))
        if args.project:
            query = query.filter(AgentActivity.project_id == args.project)
        if args.task:
            query = query.filter(AgentActivity.task_id == args.task)
        if args.session:
            query = query.filter(AgentActivity.session_id == args.session)
        if args.commands:
            query = query.filter(AgentActivity.command.isnot(None))
        if args.since:
            cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=args.since)
            query = query.filter(AgentActivity.created_at >= cutoff)
        if args.agent:
            wanted = args.agent.lower()
            query = query.filter(AgentActivity.agent_id.in_(select(Entity.id).where(func.lower(Entity.name) == wanted)))
        if args.auto:
            query = query.filter(func.json_extract(AgentActivity.payload_json, "$.autonomy") == AUTONOMY_AUTO)

        async with async_session_maker() as session:
            rows = (await session.execute(query.limit(args.limit))).scalars().all()
            agent_names = {entity.id: entity.name for entity in (await session.execute(select(Entity))).scalars().all()}

        def _autonomy(row) -> str:
            if not row.payload_json:
                return ""
            try:
                return _json.loads(row.payload_json).get("autonomy", "") or ""
            except (ValueError, TypeError):
                return ""

        if args.json:
            print(
                _json.dumps(
                    [
                        {
                            "id": r.id,
                            "created_at": r.created_at.isoformat() if r.created_at else None,
                            "agent": agent_names.get(r.agent_id, str(r.agent_id)),
                            "activity_type": r.activity_type.value if r.activity_type else None,
                            "source": r.source,
                            "project_id": r.project_id,
                            "task_id": r.task_id,
                            "session_id": r.session_id,
                            "autonomy": _autonomy(r) or None,
                            "workspace_path": r.workspace_path,
                            "command": r.command,
                            "message": r.message,
                        }
                        for r in rows
                    ],
                    indent=2,
                )
            )
            return

        if not rows:
            print("No matching activity recorded.")
            return

        # Newest-first is right for a query; oldest-first reads better as a trail.
        rows = list(reversed(rows))
        print(f"{len(rows)} entries (oldest first)\n")
        for r in rows:
            when = r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else "unknown"
            agent = agent_names.get(r.agent_id, f"entity:{r.agent_id}")
            kind = r.activity_type.value if r.activity_type else "?"
            autonomy = _autonomy(r)
            marker = "  [AUTO]" if autonomy == AUTONOMY_AUTO else ""
            scope = " ".join(
                part
                for part in (
                    f"project:{r.project_id}" if r.project_id else "",
                    f"task:{r.task_id}" if r.task_id else "",
                    f"session:{r.session_id}" if r.session_id else "",
                )
                if part
            )
            print(f"{when}  {agent:<14} {kind:<12}{marker}")
            if scope:
                print(f"    {scope}")
            print(f"    {r.message}")
            if r.workspace_path:
                print(f"    workspace: {r.workspace_path}")
            if r.command:
                print(f"    command:   {r.command}")
            print()

        auto_count = sum(1 for r in rows if _autonomy(r) == AUTONOMY_AUTO)
        if auto_count:
            print(f"{auto_count} of these ran with approval prompts disabled (autonomy: auto).")

    asyncio.run(_run())


def cmd_doctor(args):
    """Check that every assigned agent CLI can be launched."""
    from agent_kanban_pm.runtime.doctor import FAIL, OK, WARN, run_doctor

    marks = {OK: "ok  ", WARN: "warn", FAIL: "FAIL"}
    general, reports = run_doctor()
    print("Environment")
    for finding in general:
        print(f"  [{marks[finding.level]}] {finding.message}")
    if reports:
        print("\nRoles")
    for report in reports:
        print(f"  {report.role} -> {report.agent} [{marks[report.level].strip()}]")
        for finding in report.findings:
            print(f"      [{marks[finding.level]}] {finding.message}")
    levels = [f.level for f in general] + [r.level for r in reports]
    failed = levels.count(FAIL)
    warned = levels.count(WARN)
    print(f"\n{failed} failing, {warned} with warnings, {levels.count(OK)} ok.")
    if failed:
        sys.exit(1)


def _worktree_rows():
    """Describe every task worktree under ~/.kanban/worktrees."""
    import asyncio
    import re
    from pathlib import Path

    from sqlalchemy import select

    from agent_kanban_pm.db import async_session_maker
    from agent_kanban_pm.models import AgentSession, Project, Stage, Task
    from agent_kanban_pm.runtime.workspaces import owns_workspace

    root = Path.home() / ".kanban" / "worktrees"
    found = []
    if root.is_dir():
        for project_dir in sorted(root.glob("project-*")):
            for path in sorted(p for p in project_dir.iterdir() if p.is_dir()):
                project_match = re.fullmatch(r"project-(\d+)", project_dir.name)
                task_match = re.match(r"task-(\d+)-", path.name)
                found.append(
                    {
                        "path": path,
                        "project_id": int(project_match.group(1)) if project_match else None,
                        "task_id": int(task_match.group(1)) if task_match else None,
                    }
                )

    async def _facts():
        from agent_kanban_pm import db as db_module

        db_module.engine.echo = False
        async with async_session_maker() as db:
            projects = {p.id: p for p in (await db.execute(select(Project))).scalars()}
            tasks = {t.id: t for t in (await db.execute(select(Task))).scalars()}
            stages = {s.id: s for s in (await db.execute(select(Stage))).scalars()}
            active = {
                str(Path(p).resolve())
                for p in (
                    await db.execute(
                        select(AgentSession.workspace_path).where(
                            AgentSession.ended_at.is_(None), AgentSession.workspace_path.is_not(None)
                        )
                    )
                ).scalars()
            }
            return projects, tasks, stages, active

    projects, tasks, stages, active = asyncio.run(_facts())
    for row in found:
        path = row["path"]
        project = projects.get(row["project_id"])
        task = tasks.get(row["task_id"])
        if task is not None and project is not None and task.project_id != project.id:
            task = None
        stage = stages.get(task.stage_id) if task and task.stage_id else None
        status = (
            subprocess.run(
                ["git", "-C", str(path), "status", "--porcelain", "--untracked-files=all", "--ignored"],
                capture_output=True,
                text=True,
            )
            if shutil.which("git") and (path / ".git").exists()
            else None
        )
        if status is None or status.returncode != 0:
            changes = None
        else:
            changes = [line for line in status.stdout.splitlines() if line != "?? STATUS.md"]
        size = subprocess.run(["du", "-sk", str(path)], capture_output=True, text=True)
        row.update(
            {
                "project": project,
                "task": task,
                "running": str(path.resolve()) in active,
                "dirty": changes is None or bool(changes),
                "is_git": changes is not None,
                "size_mb": int(size.stdout.split()[0]) // 1024 if size.returncode == 0 and size.stdout else 0,
            }
        )
        # Worktree folders are shared by every Kanban database on this machine,
        # and project ids repeat across them. Trust a folder only when Git
        # confirms it is a worktree of this database's project.
        belongs = False
        if project is not None and project.path and row["is_git"]:

            def common_dir(where):
                out = subprocess.run(
                    ["git", "-C", str(where), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                    capture_output=True,
                    text=True,
                )
                return Path(out.stdout.strip()).resolve() if out.returncode == 0 and out.stdout.strip() else None

            mine = common_dir(project.path)
            belongs = mine is not None and mine == common_dir(path) and owns_workspace(project.path, path)
        row["belongs"] = belongs
        if row["running"]:
            row["state"] = "in use"
        elif not belongs:
            row["state"] = "not from this database"
        elif task is None:
            row["state"] = "orphaned (task deleted)"
        elif stage is not None and stage.key == "done":
            row["state"] = "task done"
        else:
            row["state"] = f"task in {stage.name if stage else 'no stage'}"
        row["spare"] = belongs and not row["running"] and (task is None or (stage is not None and stage.key == "done"))
    return found


def cmd_worktrees_list(args):
    rows = _worktree_rows()
    if not rows:
        print("No task worktrees under ~/.kanban/worktrees.")
        return
    print(f"{'Size':>8}  {'State':<28} {'Changes':<12} Path")
    print("-" * 100)
    for row in rows:
        changes = "not git" if not row["is_git"] else "uncommitted" if row["dirty"] else "clean"
        print(f"{row['size_mb']:>6}MB  {row['state']:<28} {changes:<12} {row['path']}")
    spare = [r for r in rows if r["spare"]]
    print(
        f"\n{len(rows)} worktree(s), {sum(r['size_mb'] for r in rows)} MB. "
        f"{len(spare)} no longer needed ({sum(r['size_mb'] for r in spare)} MB): kanban worktrees prune"
    )
    foreign = [r for r in rows if not r["belongs"] and not r["running"]]
    if foreign:
        print(
            f"{len(foreign)} not from this database ({sum(r['size_mb'] for r in foreign)} MB). They may belong to "
            "another Kanban instance or a deleted project; inspect them, then: kanban worktrees prune --force"
        )


def cmd_worktrees_prune(args):
    """Delete worktrees whose task is done or gone. Uncommitted work is kept unless --force."""
    from agent_kanban_pm.runtime.workspaces import ownership_path

    rows = [r for r in _worktree_rows() if not r["running"] and (r["spare"] or not r["belongs"])]
    targets = [r for r in rows if args.force or (r["spare"] and not r["dirty"])]
    kept = [r for r in rows if r not in targets]
    for row in kept:
        why = "not from this database" if not row["belongs"] else "uncommitted changes"
        print(f"keep    {row['path']}  ({why}; --force deletes it)")
    if not targets:
        print("Nothing to prune.")
        return
    for row in targets:
        print(f"delete  {row['path']}  ({row['size_mb']} MB, {row['state']})")
    if not args.yes:
        answer = input(f"Delete {len(targets)} worktree(s), {sum(r['size_mb'] for r in targets)} MB? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Nothing deleted.")
            return
    # Recheck after the confirmation prompt. A session may have started or edited files.
    refreshed = {r["path"]: r for r in _worktree_rows()}
    for target in targets:
        row = refreshed.get(target["path"])
        if not row or row["running"] or (not args.force and (row["dirty"] or not row["spare"])):
            print(f"keep    {target['path']}  (worktree changed)")
            continue
        path = row["path"]
        project = row["project"]
        removed = False
        if project is not None and project.path and row["is_git"]:
            removed = (
                subprocess.run(
                    ["git", "-C", project.path, "worktree", "remove", "--force", str(path)],
                    capture_output=True,
                    text=True,
                ).returncode
                == 0
            )
        if not removed and args.force and not row["is_git"] and not (path / ".git").exists():
            shutil.rmtree(path, ignore_errors=True)
            if project is not None and project.path and shutil.which("git"):
                subprocess.run(["git", "-C", project.path, "worktree", "prune"], capture_output=True)
        if not path.exists():
            ownership_path(path).unlink(missing_ok=True)
        print(f"deleted {path}" if not path.exists() else f"FAILED  {path}")


def cmd_sheet(args):
    """Print a clean local sheet of projects and agents."""
    import asyncio

    from sqlalchemy import select

    from agent_kanban_pm.db import async_session_maker
    from agent_kanban_pm.models import Entity, EntityType, Project, Task, task_assignments

    async def _run():
        from agent_kanban_pm import db

        db.engine.echo = False
        adapters = {a.name: a for a in load_all_adapters()}
        prefs = load_preferences()
        assignments = prefs.get_role_assignments() if prefs else {}
        role_agent_names = {assignment.agent for assignment in assignments.values()}
        adapter_names = set(adapters.keys())
        async with async_session_maker() as session:
            projects_result = await session.execute(select(Project).order_by(Project.id))
            projects = projects_result.scalars().all()
            agents_result = await session.execute(
                select(Entity).filter(Entity.entity_type == EntityType.AGENT).order_by(Entity.id)
            )
            agents = agents_result.scalars().all()
            task_result = await session.execute(select(Task))
            tasks = task_result.scalars().all()
            assignments_result = await session.execute(select(task_assignments))
            assignment_rows = assignments_result.fetchall()

        tasks_by_project = {}
        for task in tasks:
            tasks_by_project.setdefault(task.project_id, []).append(task)
        assigned_task_ids = {row.task_id for row in assignment_rows}

        visible_projects = projects if args.all else [p for p in projects if not p.is_demo]
        visible_agents = agents if args.all else [a for a in agents if a.name in role_agent_names]

        print("Projects")
        print(f"{'ID':<5} {'Tasks':<8} {'Assigned':<9} {'Path':<35} Name")
        print("-" * 100)
        for project in visible_projects:
            project_tasks = tasks_by_project.get(project.id, [])
            assigned_count = sum(1 for task in project_tasks if task.id in assigned_task_ids)
            print(
                f"{project.id:<5} "
                f"{len(project_tasks):<8} {assigned_count:<9} "
                f"{(project.path or '-')[:35]:<35} {project.name}"
            )

        hidden_projects = len(projects) - len(visible_projects)
        if hidden_projects:
            print(f"... hidden {hidden_projects} demo/rejected projects. Use --all to show them.")

        print("\nAgents")
        print(f"{'ID':<5} {'Name':<18} {'Role':<10} {'Active':<8} {'Source':<12} Skills")
        print("-" * 105)
        for agent in visible_agents:
            source = "role" if agent.name in role_agent_names else ("adapter" if agent.name in adapter_names else "db")
            print(
                f"{agent.id:<5} {agent.name:<18} {agent.role.value:<10} "
                f"{'yes' if agent.is_active else 'no':<8} {source:<12} {agent.skills or '-'}"
            )
        hidden_agents = len(agents) - len(visible_agents)
        if hidden_agents:
            print(f"... hidden {hidden_agents} non-role agents. Use --all to show them.")

        if assignments:
            print("\nRole Assignments")
            print(f"{'Role':<16} {'Agent':<18} {'Mode':<10} {'Model':<24} {'Available Models':<30} Source")
            print("-" * 120)
            for role_name, assignment in assignments.items():
                adapter = adapters.get(assignment.agent)
                models = model_choices(adapter) if adapter else assignment.models
                model = assignment.model or (models[0] if models else "default")
                source = f"standalone:{assignment.command}" if assignment.command else "adapter"
                print(
                    f"{role_name:<16} {assignment.agent:<18} {assignment.mode:<10} "
                    f"{model:<24} {', '.join(models) or '-':<30} {source}"
                )

    asyncio.run(_run())


def _default_port():
    from agent_kanban_pm.runtime.instance import get_port

    return get_port()


def _default_api_base(port=None):
    from agent_kanban_pm.runtime.instance import get_api_base

    return get_api_base(port)


def cmd_roles_start(args):
    from agent_kanban_pm.runtime.role_supervisor import RoleSupervisor

    api_base = args.api_base or _default_api_base()
    supervisor = RoleSupervisor(api_base=api_base)
    supervisor.start()

    if supervisor.sessions:
        print(f"Started {len(supervisor.sessions)} role sessions:")
        for role_name, session in supervisor.sessions.items():
            print(f"  {role_name}: {session.agent} ({session.tmux_session or f'PID {session.pid}'})")
    else:
        print("No sessions started. Check role assignments with: kanban roles list")

    print("Monitoring... Press Ctrl+C to stop.")
    try:
        supervisor.wait()
    except KeyboardInterrupt:
        supervisor.stop()


def cmd_roles_stop(args):
    from agent_kanban_pm.runtime.instance import get_tmux_prefix
    from agent_kanban_pm.runtime.role_supervisor import RoleSupervisor

    api_base = getattr(args, "api_base", None) or _default_api_base()
    supervisor = RoleSupervisor(api_base=api_base)
    supervisor.stop()

    if shutil.which("tmux"):
        prefix = get_tmux_prefix()
        result = subprocess.run(["tmux", "list-sessions"], capture_output=True, text=True)
        sessions = [line.split(":")[0] for line in result.stdout.strip().split("\n") if line]
        kanban_sessions = [s for s in sessions if s.startswith(prefix + "-")]
        for sn in kanban_sessions:
            subprocess.run(["tmux", "kill-session", "-t", sn], capture_output=True)
            print(f"Killed tmux session: {sn}")
        if not kanban_sessions:
            print("No kanban tmux sessions found.")
    else:
        print("tmux not available. Stopped tracked role sessions.")


def cmd_roles_status(args):
    from agent_kanban_pm.runtime.instance import get_tmux_prefix
    from agent_kanban_pm.runtime.role_supervisor import tmux_is_running

    prefs = load_preferences()
    if not prefs:
        print("No preferences found.")
        return

    assignments = prefs.get_role_assignments()
    prefix = get_tmux_prefix()
    has_tmux = bool(shutil.which("tmux"))

    print(f"{'Role':<16} {'Agent':<16} {'Tmux Session':<25} {'Alive'}")
    print("-" * 70)

    for role_name, assignment in assignments.items():
        tmux_name = f"{prefix}-{role_name}"
        if has_tmux:
            alive = tmux_is_running(tmux_name)
            label = tmux_name if alive else "not started"
            print(f"{role_name:<16} {assignment.agent:<16} {label:<25} {'yes' if alive else 'no'}")
        else:
            print(f"{role_name:<16} {assignment.agent:<16} {'not started':<25} unknown")


def cmd_handoff_status(args):
    workspace = Path(args.workspace).resolve()
    agents = args.agents or available_handoff_agents(adapters=load_all_adapters())
    print(f"Workspace: {workspace}")
    status_info = read_status_file(workspace)
    frontmatter = status_info["frontmatter"]
    print(f"STATUS.md: {status_info['path']}")
    if status_info["exists"]:
        print(f"State: {status_info['state'] or '-'}")
        print(f"Handoff ready: {'yes' if status_info['handoff_ready'] else 'no'}")
        print(f"Current agent: {frontmatter.get('current_agent') or '-'}")
        print(f"Task: {frontmatter.get('task_id') or '-'}")
        blockers = frontmatter.get("blockers") or "none"
        print(f"Blockers: {blockers}")
    else:
        print("State: missing STATUS.md")

    print(f"\n{'Agent':<14} {'Role':<24} {'Owns'}")
    print("-" * 72)
    for agent_name in agents:
        profile = profile_for_agent(agent_name)
        owns = ", ".join(profile.owns) if profile.owns else "STATUS.md only" if profile.review_only else "-"
        print(f"{profile.agent:<14} {profile.role:<24} {owns}")


def cmd_handoff_check(args):
    workspace = Path(args.workspace).resolve()
    profile = profile_for_agent(args.agent)
    status_info = read_status_file(workspace)
    if not status_info["exists"]:
        print(f"BLOCKED: missing {status_info['path']}")
        sys.exit(1)
    frontmatter = status_info["frontmatter"]
    current_agent = str(frontmatter.get("current_agent") or "").strip().lower()
    if current_agent and current_agent not in {args.agent.strip().lower(), profile.agent.lower()}:
        print(f"BLOCKED: current_agent={frontmatter.get('current_agent')} (expected {args.agent})")
        sys.exit(1)
    blockers = str(frontmatter.get("blockers") or "none").strip().lower()
    if blockers not in {"", "none"}:
        print(f"BLOCKED: blockers={frontmatter.get('blockers')}")
        sys.exit(1)
    state = status_info["state"]
    handoff_ready = status_info["handoff_ready"]
    if not handoff_ready and state not in {"assigned", "in_progress", "done"}:
        print(f"BLOCKED: state={state or 'missing'} handoff_ready=no")
        sys.exit(1)
    print(f"OK: state={state or '-'} handoff_ready={'yes' if handoff_ready else 'no'}")


def cmd_handoff_template(args):
    workspace = Path(args.workspace).resolve()
    if args.ensure_aliases:
        for alias, result in ensure_instruction_aliases(workspace).items():
            print(f"{alias}: {result}")
        return
    if args.instructions:
        print(build_handoff_instructions(args.agent, workspace))
        return
    print(STATUS_TEMPLATE.rstrip())


def _add_run_arguments(parser):
    parser.add_argument("--host", default="127.0.0.1", help="Server host")
    parser.add_argument("--port", type=int, default=None, help="Server port (default: 8000, or the next free port)")
    parser.add_argument("--api-base", default=None, help="API base URL (default: http://localhost:<port>)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open the board in a browser")
    parser.add_argument("--supervisor", action="store_true", help="Also keep a standing orchestrator session open")
    parser.add_argument(
        "--all-roles",
        action="store_true",
        help="With the supervisor, keep a standing session for every configured role",
    )
    parser.add_argument("--no-supervisor", action="store_true", help=argparse.SUPPRESS)


def main():
    from agent_kanban_pm.runtime._version import __version__

    parser = argparse.ArgumentParser(
        prog="kanban",
        description="Agent Kanban PM. Run with no command to start the board.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _add_run_arguments(parser)
    parser.set_defaults(func=cmd_run)
    subparsers = parser.add_subparsers(dest="command")

    init_parser = subparsers.add_parser("init", help="Choose the agent that does your tasks")
    init_parser.add_argument("--yes", "-y", action="store_true", help="Accept the detected defaults without asking")
    init_parser.set_defaults(func=cmd_init)

    agents_parser = subparsers.add_parser("agents", help="Manage agents")
    agents_sub = agents_parser.add_subparsers(dest="agents_cmd")
    agents_sub.add_parser("list", help="List installed adapters").set_defaults(func=cmd_agents_list)
    agents_sub.add_parser("discover", help="Check popular CLI tools without registering them").set_defaults(
        func=cmd_agents_discover
    )

    daemon_parser = subparsers.add_parser("daemon", help="Manage manager daemon")
    daemon_sub = daemon_parser.add_subparsers(dest="daemon_cmd")
    daemon_sub.add_parser("start", help="Start manager daemon").set_defaults(func=cmd_daemon)
    daemon_sub.add_parser("status", help="Check daemon status").set_defaults(func=cmd_daemon_status)
    daemon_sub.add_parser("stop", help="Stop manager daemon").set_defaults(func=cmd_daemon_stop)
    daemon_parser.set_defaults(func=cmd_daemon)

    run_parser = subparsers.add_parser("run", help="Start the board (the default when no command is given)")
    _add_run_arguments(run_parser)
    run_parser.set_defaults(func=cmd_run)

    roles_parser = subparsers.add_parser("roles", help="Manage role assignments")
    roles_sub = roles_parser.add_subparsers(dest="roles_cmd")

    roles_sub.add_parser("list", help="List role assignments").set_defaults(func=cmd_roles_list)

    roles_assign = roles_sub.add_parser("assign", help="Assign agent to role")
    roles_assign.add_argument(
        "role", help="Role name (orchestrator, ui, architecture, worker, test, diff_review, git_pr)"
    )
    roles_assign.add_argument("agent", help="Agent adapter name")
    roles_assign.add_argument("--mode", default="headless", help="Agent mode (supervised/auto/headless)")
    roles_assign.add_argument(
        "--autonomy",
        choices=[AUTONOMY_SUPERVISED, AUTONOMY_AUTO],
        default=None,
        help="Approval autonomy: 'supervised' (default, CLI keeps approval prompts) "
        "or 'auto' (launch with the adapter's bypass flags — use with care)",
    )
    roles_assign.add_argument("--model", help="Default model for this role")
    roles_assign.add_argument("--models", help="Comma-separated allowed model list for standalone CLI roles")
    roles_assign.add_argument("--command", help="Standalone CLI command to run when agent is not an adapter")
    roles_assign.add_argument("--display-name", help="Display name for a standalone CLI role")
    roles_assign.add_argument("--protocol", default="stdio", help="Protocol label for standalone CLI roles")
    roles_assign.add_argument("--prompt-flag", default=None, help="Chat designer prompt flag (default: -p)")
    roles_assign.add_argument(
        "--chat-stdin",
        action="store_true",
        default=None,
        help="Pass the chat designer prompt via stdin instead of an argument",
    )
    roles_assign.add_argument(
        "--chat-timeout", type=int, default=None, help="Chat designer subprocess timeout in seconds"
    )
    roles_assign.set_defaults(func=cmd_roles_assign)

    roles_start = roles_sub.add_parser("start", help="Start all role agents")
    roles_start.add_argument("--api-base", default=None, help="API base URL (default: auto-detected)")
    roles_start.set_defaults(func=cmd_roles_start)
    roles_sub.add_parser("stop", help="Stop all role agents").set_defaults(func=cmd_roles_stop)
    roles_status = roles_sub.add_parser("status", help="Show role session status")
    roles_status.add_argument("--api-base", default=None, help="API base URL (default: auto-detected)")
    roles_status.set_defaults(func=cmd_roles_status)

    handoff_parser = subparsers.add_parser("handoff", help="Inspect worktree-local STATUS.md handoffs")
    handoff_sub = handoff_parser.add_subparsers(dest="handoff_cmd")

    handoff_status = handoff_sub.add_parser("status", help="Show this worktree STATUS.md and available handoff roles")
    handoff_status.add_argument("--workspace", default=".", help="Current agent worktree path")
    handoff_status.add_argument("--agents", nargs="*", help="Agent names to include (default: all available)")
    handoff_status.set_defaults(func=cmd_handoff_status)

    handoff_check = handoff_sub.add_parser("check", help="Fail unless this worktree STATUS.md is usable")
    handoff_check.add_argument("agent", help="Current agent name")
    handoff_check.add_argument("--workspace", default=".", help="Current agent worktree path")
    handoff_check.set_defaults(func=cmd_handoff_check)

    handoff_template = handoff_sub.add_parser("template", help="Print the STATUS.md template or launch instructions")
    handoff_template.add_argument("--agent", default="codex", help="Agent name for --instructions")
    handoff_template.add_argument("--workspace", default=".", help="Current agent worktree path")
    handoff_template.add_argument("--instructions", action="store_true", help="Print full handoff instructions")
    handoff_template.add_argument(
        "--ensure-aliases", action="store_true", help="Create CLAUDE.md/CODEX.md symlinks to AGENTS.md"
    )
    handoff_template.set_defaults(func=cmd_handoff_template)

    audit_parser = subparsers.add_parser(
        "audit", help="Show the agent audit trail: what ran, where, under which autonomy"
    )
    audit_parser.add_argument("--project", type=int, help="Only this project id")
    audit_parser.add_argument("--task", type=int, help="Only this task id")
    audit_parser.add_argument("--session", type=int, help="Only this session id")
    audit_parser.add_argument("--agent", help="Only this agent name")
    audit_parser.add_argument("--since", type=float, metavar="HOURS", help="Only the last N hours")
    audit_parser.add_argument("--commands", action="store_true", help="Only entries that recorded a command line")
    audit_parser.add_argument("--auto", action="store_true", help="Only entries that ran with approvals disabled")
    audit_parser.add_argument("--limit", type=int, default=50, help="Maximum entries (default 50)")
    audit_parser.add_argument("--json", action="store_true", help="Emit JSON instead of text")
    audit_parser.set_defaults(func=cmd_audit)

    doctor_parser = subparsers.add_parser("doctor", help="Check that the assigned agent CLIs can be launched")
    doctor_parser.set_defaults(func=cmd_doctor)

    worktrees_parser = subparsers.add_parser("worktrees", help="List or delete task worktrees")
    worktrees_sub = worktrees_parser.add_subparsers(dest="worktrees_cmd")
    worktrees_sub.add_parser("list", help="Show every task worktree, its size and state").set_defaults(
        func=cmd_worktrees_list
    )
    worktrees_prune = worktrees_sub.add_parser("prune", help="Delete worktrees whose task is done or deleted")
    worktrees_prune.add_argument("--force", action="store_true", help="Also delete worktrees with uncommitted changes")
    worktrees_prune.add_argument("--yes", action="store_true", help="Do not ask for confirmation")
    worktrees_prune.set_defaults(func=cmd_worktrees_prune)
    worktrees_parser.set_defaults(func=cmd_worktrees_list)

    sheet_parser = subparsers.add_parser("sheet", help="Print a clean sheet of projects, agents, and role assignments")
    sheet_parser.add_argument("--all", action="store_true", help="Include test/demo database rows")
    sheet_parser.set_defaults(func=cmd_sheet)

    chat_parser = subparsers.add_parser(
        "chat",
        help="Interactive REPL: chat with the orchestrator to design backlog cards (AGENTS.md §10)",
    )
    chat_parser.add_argument("project_id", type=int, help="Project ID to add tasks to")
    chat_parser.add_argument(
        "--api-base",
        default=None,
        help="API base URL (default: $KANBAN_API_BASE or auto-detected)",
    )
    chat_parser.add_argument(
        "--entity-id",
        type=int,
        default=None,
        help="X-Entity-ID for the human caller (default: $KANBAN_ENTITY_ID or server fallback)",
    )

    def _cmd_chat(args):
        from agent_kanban_pm.cli.chat import cmd_chat as _run

        _run(args)

    chat_parser.set_defaults(func=_cmd_chat)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
