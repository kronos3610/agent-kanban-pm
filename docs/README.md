# Documentation

Start with the [project README](../README.md): it gets a board running in a
minute. These pages hold everything else.

## Using Agent Kanban PM

| Page | What it covers |
| --- | --- |
| [Using the board](using-the-board.md) | Your first task, board controls, per-task sessions and Git worktrees |
| [Command-line reference](cli.md) | Every `kanban` command and flag, plus `kanban-mcp` and `kanban-import-sqlite` |
| [Configuration](configuration.md) | `preferences.yaml` (roles, scheduling), **strict workflow**, every environment variable, where files live |
| [Agents, models and routing](agents.md) | Bundled adapters, first-run worker detection, signing in, models, fallback routing, the token dashboard |
| [Database](database.md) | SQLite default, opt-in PostgreSQL, the SQLite-to-PostgreSQL import, backups |
| [Stage handoff and review](handoff-protocol.md) | The verified handoff, the `STATUS.md` protocol, Accept and merge, Send back |
| [Security, approvals and audit](security-and-audit.md) | Supervised vs auto mode, `kanban audit`, logs and transcripts, token and MCP identity |
| [Telemetry API](telemetry-api.md) | Reporting token usage and quota, endpoints, pricing |

## For contributors

| Page | What it covers |
| --- | --- |
| [Development](development.md) | Tests (SQLite by default, PostgreSQL optional), linting, code layout, schema changes |
| [Architecture](../ARCHITECTURE.md) | Processes, the launch and handoff paths, recovery |
| [Plans](plans/) | Design notes for planned work |
| [CONTRIBUTING](../CONTRIBUTING.md), [RELEASING](../RELEASING.md), [SECURITY](../SECURITY.md) | Contribution, release and vulnerability-reporting policy |
| [CHANGELOG](../CHANGELOG.md) | What changed in each release, including upgrade notes |

## What is next

The next architectural work is to review service boundaries for projects,
sessions, approvals and transitions, and to retire coordination tables that
nothing acts on. Usage accounting, quota-aware model routing and cross-CLI task
continuation are planned in [plans/usage-routing.md](plans/usage-routing.md).

The website, with shorter guides, is at
<https://kronos3610.github.io/agent-kanban-pm/>.
