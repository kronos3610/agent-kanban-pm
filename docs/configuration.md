# Configuration

Almost everything works without configuration. This page lists what you can
change: the role assignments in `~/.kanban/preferences.yaml`, the scheduling
limits, the optional strict workflow, and the environment variables.

## Where things live

| What | Where |
| --- | --- |
| Role assignments and workflow settings | `~/.kanban/preferences.yaml` |
| Agent adapters (YAML, one per CLI) | `~/.kanban/agents/` (copied from the bundled set on start) |
| Per-instance auth token (owner-only, `0600`) | `~/.kanban/token` |
| Task worktrees | `~/.kanban/worktrees/project-<id>/task-<id>-<agent>` |
| Database, transcripts, MCP configs | the **data home**, below |

The **data home** is `$KANBAN_DATA_HOME` if set, else
`$XDG_DATA_HOME/agent-kanban-pm` if `XDG_DATA_HOME` is set, else `~/.kanban`.
It holds `instances/<instance-id>/kanban.db` (see [database](database.md)),
`instances/<instance-id>/mcp/` and `transcripts/`.

## Roles and `preferences.yaml`

A **role** names a job and the agent that does it. You only need `worker`; the
other standard roles are `orchestrator`, `ui`, `architecture`, `test`,
`diff_review` and `git_pr`. Roles are routing labels, not permission levels:
the per-instance token is the only gate. `kanban` creates the file and the
`worker` entry on first run; edit it by hand, with `kanban roles assign`, or on
the **Agents & roles** page (the worker first, the rest under **Advanced**).

```yaml
roles:
  worker:
    agent: claude          # an adapter name from ~/.kanban/agents/
    mode: headless
    model: default         # "default" and "<adapter>-default" send no model flag
    autonomy: supervised   # or "auto", see security-and-audit.md
  test:                    # optional
    agent: codex
custom_roles:              # optional: your own role names (2-40 chars, a-z 0-9 _)
  docs_writer:
    agent: opencode
scheduling:
  project_parallel_limit: 1          # concurrent tasks per project
  agent_active_task_limit: 1         # concurrent tasks per agent
  allow_parallel_review: true
  allow_parallel_implementation: false
workflow:
  strict: false                      # see "Strict workflow"
```

Each role can carry `agent`, `mode`, `model`, `models`, `autonomy`,
`fallbacks` and `routing` (see [agents](agents.md#fallback-routing)), plus
options the editor does not show such as `owns` or `prompt_flag`, which are
kept when you save from the UI. The chosen model reaches task and role sessions
through the adapter's `model_flag`. The legacy `manager` and `workers` keys are
migrated automatically. A top-level `autonomy:` block
(`require_approval_for`, `auto_approve`) is accepted for compatibility, but the
runtime does not read it; the per-role `autonomy` is what controls approvals.

By default one implementation task runs per project and one task per agent at a
time; tasks that cannot start yet wait in the queue rather than fail. To run
implementation tasks in parallel, set `allow_parallel_implementation: true`,
raise `project_parallel_limit`, and raise `agent_active_task_limit` or assign
more than one agent. Review roles (`test`, `diff_review`, `git_pr`) may run in
parallel unless `allow_parallel_review` is false.

## Strict workflow

By default the board is plain: people and agents move cards freely, a worker's
verified handoff moves its card to Review, and nothing demands a plan, a
test plan or a review before Done. The automatic hand-offs still wait for work
that is genuinely in flight: a configured reviewer that has not finished, a
review of an older revision, or a pull request that is still open. Reviewers
you never assigned are not waited for.

**Strict workflow** is an opt-in that enforces each stage's policy:

- required outputs before a card leaves a stage (by default Backlog: task split
  and role hints; To Do: implementation plan, acceptance criteria and test
  plan; In Progress: code changes and a status summary; Review: test result,
  diff-review result and a final summary);
- moves into stages that require an explicit orchestrator or human move, and
  stages that require a human review decision;
- completing review before a card can be marked Done, with review evidence
  matched to the current revision;
- an **override reason** when a human moves past one of these gates. The reason
  is recorded; a **Retry** of a launch never supplies one for you.

Enable it in any one of three ways:

| Way | Notes |
| --- | --- |
| `workflow: {strict: true}` in `~/.kanban/preferences.yaml` | Persistent |
| **Agents & roles → Advanced → Strict workflow** switch | Writes the same setting. Only a human can change it |
| `KANBAN_STRICT_WORKFLOW=1` in the server's environment | Overrides the file. `0`, `false`, `no` or `off` forces strict mode off. While it is set the UI switch is read-only |

Boards that depended on the pre-0.10 gates (task split and role hints in
Backlog, a plan and test plan in To Do) must turn strict mode on to get them
back. The stage policies themselves are unchanged; they are simply not
enforced until strict mode is on.

## Environment variables

Set these before starting `kanban`. A `.env` file in the working directory is
also read for `DATABASE_URL`; [`.env.example`](../.env.example) lists the rest.

### Server and instance

| Variable | Default | Effect |
| --- | --- | --- |
| `KANBAN_PORT` | `8000`, else next free port | Force the port, no probing. `--port` does the same |
| `KANBAN_API_BASE` | `http://localhost:<port>` | URL the CLI and agents use to reach the API |
| `KANBAN_INSTANCE_ID` | `<folder>-<4 hex>` from the project root | Pin the instance tag that names the database folder, tmux prefix and, in a secondary worktree, the port |
| `KANBAN_PROJECT_ROOT` | Git root of the working directory, else the directory | Folder that identifies the instance |
| `KANBAN_DATA_HOME` | `~/.kanban` | Move the database, transcripts and MCP configs |
| `KANBAN_NO_BROWSER` | unset | `1` never opens a browser (also skipped on headless Linux) |
| `KANBAN_ALLOWED_HOSTS` | `localhost`, `127.0.0.1` | Extra `Host` header values, comma-separated, if you deliberately serve a LAN name |
| `KANBAN_USER_NAME`, `KANBAN_USER_EMAIL` | `git config`, then the OS user | Name of the local owner entity, created on first start |
| `KANBAN_DEV` | unset | `1` uses `./kanban.db` in the working directory |
| `SQLALCHEMY_ECHO` | `0` | `1` logs every SQL statement |

The default port is 8000. A second `git worktree` of the same repository starts
from a port hashed into 8000-8099 so two boards can run side by side; either
way the next free port is used if the first choice is taken, and the URL is
printed on start.

### Database

| Variable | Default | Effect |
| --- | --- | --- |
| `DATABASE_URL` | per-project SQLite file | `sqlite:///path/to/kanban.db`, or `postgresql://user:password@host/dbname` for PostgreSQL (needs `pip install "agent-kanban-pm[postgres]"`) |

### Workflow and scheduling

| Variable | Default | Effect |
| --- | --- | --- |
| `KANBAN_STRICT_WORKFLOW` | unset | See [Strict workflow](#strict-workflow) |
| `KANBAN_PROJECT_PARALLEL_LIMIT` | `scheduling.project_parallel_limit` | Override the per-project concurrency limit |
| `KANBAN_AGENT_ACTIVE_TASK_LIMIT` | `scheduling.agent_active_task_limit` | Override the per-agent limit |
| `KANBAN_REGISTER_ALL_ADAPTERS` | unset | `1` creates an agent entity for every adapter, not only for those assigned to a role |

### Logs and transcripts

| Variable | Default | Effect |
| --- | --- | --- |
| `KANBAN_TRANSCRIPTS` | `1` | `0` stops writing new terminal transcript files |
| `KANBAN_LOG_RETENTION_DAYS` | `0` | A positive number expires server events and agent activity, including CLI audit entries |
| `KANBAN_TRANSCRIPT_RETENTION_DAYS` | `0` | A positive number expires transcript files by last modification |

Zero keeps history indefinitely. See [security and audit](security-and-audit.md#logs-and-terminal-transcripts).

### Agent and MCP identity

| Variable | Effect |
| --- | --- |
| `KANBAN_AGENT_NAME`, `KANBAN_AGENT_ROLE` | Who `kanban-mcp` acts as; the name must match an adapter in `~/.kanban/agents/` |
| `KANBAN_ENTITY_ID` | Entity `kanban chat` acts as |
| `KANBAN_MCP_TOOLS` | `all` lists every MCP tool (unlisted tools stay callable) |
| `KANBAN_ALLOW_PRIVATE_WEBHOOKS` | `1` allows webhook URLs on private addresses |

Managed tasks also receive `KANBAN_API_BASE`, `KANBAN_AGENT_ID`,
`KANBAN_SESSION_ID`, `KANBAN_USAGE_URL` and `KANBAN_RUN_TOKEN`, set by the
launcher (see the [telemetry API](telemetry-api.md)).

### Development

`KANBAN_TEST_BACKEND` (`sqlite`, the default, or `postgresql`),
`KANBAN_TEST_DATABASE_URL`, `KANBAN_ACTIVE_WORKSPACE` and `KANBAN_PACKAGE_ROOT`
are for contributors; see [development](development.md).
