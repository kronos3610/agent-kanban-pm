# Command-line reference

`pip install agent-kanban-pm` installs these commands. `kanban`, `kanban-cli`
and `agent-kanban-pm` are the same program, and `python -m agent_kanban_pm`
runs it too. `agent-kanban-pm` exists so that `uvx agent-kanban-pm` and
`pipx run agent-kanban-pm` work without `--from`.

| Command | Purpose |
| --- | --- |
| `kanban` / `kanban run` | Start the board (the default when no command is given) |
| `kanban init` | Optional wizard: pick the worker, optionally more roles |
| `kanban doctor` | Check that the assigned agent CLIs can be launched |
| `kanban agents list` / `discover` | Show adapters; scan for installed CLIs |
| `kanban roles …` | List, assign, start and stop role agents |
| `kanban sheet` | Compact status of projects, agents and assignments |
| `kanban audit` | What agents ran, where, and under which autonomy |
| `kanban worktrees list` / `prune` | Inspect and clean task worktrees |
| `kanban handoff …` | Inspect `STATUS.md` handoffs in a worktree |
| `kanban chat <project-id>` | Chat with the orchestrator to draft cards |
| `kanban daemon …` | Legacy manager daemon |
| `kanban-mcp` | The MCP server that agents connect to |
| `kanban-import-sqlite` | Copy a SQLite board into PostgreSQL ([database](database.md)) |

`kanban --version` prints the version. Every command that reads the database
uses the same database as the server started from that folder
([database](database.md#sqlite-default)).

## Start the board

```bash
kanban                    # find agent CLIs, assign a worker if none, start, open the browser
kanban run --no-browser   # same, but only print the URL
kanban run --port 8123    # force a port (default 8000, or the next free port)
kanban run --supervisor   # also keep a standing orchestrator session open
kanban run --all-roles    # with the supervisor, one standing session per configured role
```

| Flag | Meaning |
| --- | --- |
| `--host HOST` | Address to bind (default `127.0.0.1`). Keep it on loopback unless you know why not |
| `--port PORT` | Port to use (default `8000`, or the next free one) |
| `--api-base URL` | API base URL handed to agents (default `http://localhost:<port>`) |
| `--no-browser` | Do not open a browser. Also `KANBAN_NO_BROWSER=1` |
| `--supervisor` | Also keep a standing orchestrator session open |
| `--all-roles` | With `--supervisor`, keep a session for every configured role |

On start it copies the bundled agent adapters into `~/.kanban/agents/`, assigns
the best installed CLI as `worker` if none is set (see
[agents](agents.md#first-run-worker-detection)), prints the database, port and
worker, starts the server, waits for `/health` and opens the browser. It does
not open any agent session by itself: an agent starts when you start a task,
unless you pass `--supervisor`. `kanban run` needs Linux or macOS; on Windows run
it inside WSL.

- UI: `http://localhost:8000/ui/projects`
- API docs: `http://localhost:8000/docs`

(Replace `8000` with the port it printed if that was taken.)

## Set up agents

```bash
kanban init               # choose the worker; more roles are optional
kanban init --yes         # accept the detected defaults without asking
kanban agents list        # adapters, roles, default model, whether the CLI is installed
kanban agents discover    # scan PATH for common agent CLIs (registers nothing)
kanban roles list         # role assignments
kanban roles assign worker opencode --mode headless
kanban roles assign worker claude --autonomy auto
kanban roles start | stop | status
```

`kanban init` copies the bundled adapters, lists the CLIs it finds on `PATH`
(best first), asks which one should do your tasks, whether it may run without
asking for approval (default no), and whether to set up more roles. It exits
with an error if no CLI is installed. You never have to run it: `kanban`
assigns a worker by itself.

`kanban roles assign <role> <agent>` accepts the roles `orchestrator`, `ui`,
`architecture`, `worker`, `test`, `diff_review` and `git_pr`, and these options:

| Option | Meaning |
| --- | --- |
| `--mode` | `headless` (default), `supervised` or `auto` |
| `--autonomy supervised\|auto` | Approval autonomy; `auto` adds the adapter's bypass flags |
| `--model ID` | Model for this role (`default` lets the CLI choose) |
| `--models a,b` | Allowed models for a standalone CLI role |
| `--command CMD` | Run a CLI that has no adapter (also `--display-name`, `--protocol`) |
| `--prompt-flag`, `--chat-stdin`, `--chat-timeout` | How the planning chat passes its prompt |

An agent name that is not an adapter is accepted only if its command is on
`PATH`. `roles start`, `stop` and `status` manage the standing role sessions
(`--api-base` selects the server).

## Check, inspect, audit

```bash
kanban doctor                       # are the agent CLIs launchable?
kanban sheet [--all]                # compact status; --all includes test/demo rows
kanban audit                        # recent activity, oldest first
kanban audit --task 42              # one task's trail
kanban audit --auto --commands      # only unsupervised runs that recorded a command
kanban audit --since 24 --json      # last 24 hours, machine readable
kanban handoff status --workspace . # inspect a worktree's STATUS.md
```

`kanban doctor` checks `git` (required) and `tmux` (optional), then for each
assigned role whether its CLI is on `PATH`, answers its info flag
(`--version`), and lists every long flag the adapter passes in its `--help`.
It never sends a prompt, so it cannot tell whether you are signed in. It exits
with status 1 if anything fails.

`kanban audit` filters: `--project`, `--task`, `--session`, `--agent`,
`--since HOURS`, `--commands` (entries that recorded a command line), `--auto`
(sessions that ran with approvals off), `--limit` (default 50) and `--json`.
It reads the database directly, so it works while the server is stopped.

`kanban handoff` has three subcommands: `status` (show the worktree's
`STATUS.md` and the available handoff roles; `--workspace`, `--agents`),
`check <agent>` (exit non-zero unless `STATUS.md` is usable) and `template`
(print the template, or with `--instructions --agent <name>` the full launch
instructions, or `--ensure-aliases` to create `CLAUDE.md`/`CODEX.md` links to
`AGENTS.md`). See the [handoff protocol](handoff-protocol.md).

## Worktrees

```bash
kanban worktrees list     # task worktrees, size and state
kanban worktrees prune    # delete those whose task is done
```

`prune` asks before deleting and keeps anything with uncommitted changes.
Folders it cannot tie to this database are left alone unless you pass
`--force`; `--yes` skips the confirmation.

## Planning chat and other commands

`kanban chat <project-id>` opens an interactive session with the orchestrator
role to design backlog cards: commit, refine, edit or drop proposed cards, and
quitting saves a draft under `~/.kanban/chat/drafts/`. It needs an orchestrator
assigned (`kanban roles assign orchestrator <agent>`), and takes `--api-base`
and `--entity-id`.

`kanban daemon start|status|stop` is the older manager daemon. The role
supervisor behind `kanban run --supervisor` replaces it.

When a launch cannot start (no workspace folder, no adapter, a role that does
not run in the task's stage, or five failed attempts) the task stops as
**failed** and the card shows the reason with a **Retry** button. A CLI that
exits early is reported with its last output, for example that it is not
signed in. Waiting for a free slot is not a failure and keeps its place in the
queue.
