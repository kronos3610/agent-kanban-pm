# Agent Kanban PM

Local-first Kanban project management for humans and headless CLI agents.

[Website](https://raman369ai.github.io/agent-kanban-pm/) ·
[Getting started](https://raman369ai.github.io/agent-kanban-pm/getting-started/) ·
[PyPI](https://pypi.org/project/agent-kanban-pm/)

Status: stable release (`0.10.0`) for local, single-user development.
The local runtime, board UI, per-task agent sessions, and MCP surface work and
are covered by tests, including a database upgrade path. It is a single-operator
tool by design: one shared token guards the local server, so do not expose it to
an untrusted network or share an instance with people you would not give shell
access.

Agent Kanban PM is free forever and open source under the MIT license. There is
no paid plan, hosted dependency, account requirement, or usage fee.

The version in this checkout can be newer than the latest published package;
use the matching Git tag when you need to reproduce a particular release.

> **Upgrading from 0.9.0 or earlier?** Storage moved from SQLite to PostgreSQL.
> Import your data before you start the new server, as described in
> [Upgrade an existing SQLite installation](#upgrade-an-existing-sqlite-installation).

The server stores state, starts assigned local agents, streams terminal output,
and advances cards through the standard execution/review handoff. The selected
orchestrator agent still owns planning, task splitting, assignment strategy,
and escalation decisions. See [ARCHITECTURE.md](ARCHITECTURE.md) for the
system diagram.

## Requirements

- Python ≥ 3.11
- PostgreSQL (local installation or Docker Compose)
- Linux or macOS. On Windows, use WSL; the local process runtime relies on
  Unix PTY/process semantics.
- `git`
- Recommended: `tmux` for detachable terminal sessions. If `tmux` is not
  available, the runtime uses its native PTY subprocess fallback.
- At least one CLI agent (Claude Code, Antigravity CLI, Codex, OpenCode, Aider, etc.)
- Optional: `gh` for GitHub PR/issue/review sync

| Platform | Status |
|---|---|
| Linux | CI-tested on Python 3.11, 3.12, and 3.13 |
| macOS | CI-tested on Python 3.12 |
| Windows | Use WSL; native Windows is not supported |

## Set up PostgreSQL

Agent Kanban PM requires a dedicated PostgreSQL database per running instance.
Use a database you own with permission to create tables and types. The default
`postgresql:///kanban` uses the current OS account and a local Unix socket.
With a configured local PostgreSQL installation, run `createdb kanban` once.

Alternatively, from a source checkout, start the bundled [Compose service](compose.yaml).
Generate a password once and retain it privately for the life of the volume.

```bash
export POSTGRES_PASSWORD="$(openssl rand -hex 24)"
export DATABASE_URL="postgresql://kanban:${POSTGRES_PASSWORD}@127.0.0.1:55432/kanban"
docker compose up -d --wait postgres
```

Without a checkout (a `pipx` or `pip` install), run the same image directly:

```bash
export POSTGRES_PASSWORD="$(openssl rand -hex 24)"
docker run -d --name kanban-postgres \
  -e POSTGRES_USER=kanban -e POSTGRES_DB=kanban -e POSTGRES_PASSWORD="$POSTGRES_PASSWORD" \
  -p 127.0.0.1:55432:5432 -v kanban-postgres:/var/lib/postgresql/data postgres:17
export DATABASE_URL="postgresql://kanban:${POSTGRES_PASSWORD}@127.0.0.1:55432/kanban"
```

Keep these variables in your shell or a private, untracked `.env` in the
launch directory. Use the same `DATABASE_URL` for the server, CLI and MCP.
Use a separate URL for concurrent worktrees. The Compose port binds to
loopback. `docker compose down` retains the database volume.

### Upgrade an existing SQLite installation

Stop the previous server and any writers first. Keep the original database
and a backup. Install the new release with the migration extra, which adds
`kanban-import-sqlite`. **Import before starting the new server** because
startup creates tables in an empty schema.

```bash
pip install --upgrade "agent-kanban-pm[migration]"   # from a checkout: pip install -e ".[migration]"
kanban-import-sqlite --dry-run /path/to/kanban.db
kanban-import-sqlite /path/to/kanban.db
kanban run
```

Version 0.9.0 and earlier kept the database at
`~/.kanban/instances/<instance>/kanban.db` (list them with
`ls ~/.kanban/instances/*/kanban.db`). If a `kanban.db` already sat in the
directory where you ran `kanban run`, or `KANBAN_DEV` was set, that file in the
working directory was used instead, and `DATABASE_URL` overrode both. Create an
empty PostgreSQL database for the import first (`createdb kanban`, or the
Docker commands above).

The importer opens the source read-only, upgrades a temporary snapshot,
copies application rows, restores task relationships and ID sequences, and
checks row counts. It refuses a populated destination. A dry run rolls back
all PostgreSQL changes. Legacy snapshot upgrades apply the historical
orphan cleanup rules. Check the board, approvals and usage before resuming work.

To roll back before new writes, stop the server and restart the previous
release against the original SQLite database. After new writes, preserve
PostgreSQL data first. There is no automatic reverse migration.

## Install

[Set up PostgreSQL](#set-up-postgresql) first, then install the CLI. `pipx` and
`uvx` need no virtual environment; recent Debian and Ubuntu releases refuse a
bare `pip install` outside one.

```bash
pipx install agent-kanban-pm
kanban init
kanban run
```

Or run from an ephemeral environment without installing the CLI:

```bash
uvx --from agent-kanban-pm kanban init
uvx --from agent-kanban-pm kanban run
```

Or with `pip`, inside a virtual environment:

```bash
python -m venv .venv && . .venv/bin/activate
pip install agent-kanban-pm
kanban init
```

From source:

```bash
git clone https://github.com/Raman369AI/agent-kanban-pm.git
cd agent-kanban-pm
python -m venv .venv && . .venv/bin/activate
pip install -e .                  # or ".[dev]" to work on the code, see Development
kanban init
```

## Run

```bash
kanban run                # server + UI; an agent starts when you start a task
kanban run --supervisor   # also keep a standing orchestrator session open
kanban doctor             # check that each assigned agent CLI can be launched
```

`kanban run` does not open any agent session by itself. Add `--supervisor` for
a standing orchestrator, and `--all-roles` with it for one session per role.

`kanban run` prints the URL it chose. It uses port 8000 when you start it from
the primary git worktree of a checkout and that port is free. From any other
directory (a linked worktree, or a folder that is not a git repository) it
starts from a port between 8000 and 8099 derived from the directory path, and
moves up if that port is taken. Set `KANBAN_PORT` to pin one. Below, `<port>`
is the port it printed.

- UI: `http://localhost:<port>/ui/projects`
- API docs: `http://localhost:<port>/docs`. Open the UI first: the docs, like
  every non-page route, need the token that the UI stores in a cookie (see
  [UI & token security](#ui--token-security)).

`kanban init`, `kanban doctor` and `kanban run` check that PostgreSQL is
reachable. If it is not, `kanban run` stops before it starts the server and
says why (server not running, database missing, wrong login, no answer within
five seconds) and what to do about it.

`kanban init` asks for an orchestrator and, optionally, an agent for each
role. It lists every supported agent whether or not it is installed; run
`kanban doctor` afterwards to see which ones can launch. Pressing Enter at
every prompt configures only the orchestrator (Antigravity CLI). Add a worker
in **Agents & roles**, or with `kanban roles assign worker <agent>`, before you
start a task.

## Using the UI

1. Open **Projects**, create a project, and choose its workspace folder in
   the setup guide.
2. Open **Agents & roles** to configure an available worker. Use **New task**
   to create one card, assign one active agent, then choose **Start**. The card
   shows the latest agent activity while **Activity** provides the full session
   and whether execution is queued, running, blocked, or failed.
3. Open a task card to read its description, change its stage, inspect output,
   or answer a pending approval. The dashboard's **Needs attention** list and
   the board's **Needs me** filter take you directly to tasks waiting for a
   decision.
4. After a verified handoff, move the card to Review if required. Open its **Reviews** tab,
   read the diff, then choose **Accept and merge** or write a note and choose
   **Send back**.
5. Use **Plan work** to add several cards at once: one line per card. A single
   line becomes a single card. Review and edit the proposed cards,
   remove or deselect any you do not want, then choose **Create selected
   tasks**. Canceling the preview creates nothing.

## Board controls

Click a card to open its task panel. Its link includes the task ID, so it
can be shared or bookmarked; browser Back closes the panel. Overview shows the
current task and execution state, while the other tabs contain approvals,
activity, terminal output, logs, and reviews. The task's terminal preview and
the Activity workbench show a short, de-duplicated Focused view by default;
the workbench's **Raw output** button reveals the recent captured entries.
Live output keeps your scroll position while you read. An edit draft stays
intact during a live refresh; if someone else changes the task, saving reports
the conflict.

The bell lists all pending approvals in request order. New requests wait
while you review the current one. Resolving it opens the next request.
Closing a dialog keeps its note in this tab until you reload or the request
is resolved. Reconnecting refreshes the queue from the server.

For interactive terminals, the supervisor checks the prompt again before
sending a decision. Notes stay in the approval record. Acknowledgement means
the prompt cleared after a reply, which cannot prove the command succeeded.
If a write is uncertain or the same prompt remains after 20 seconds, check
the terminal before responding to the new request. A standing role waits
for a single matching active session to avoid guessing across projects.

Search by task title, ID, or #ID. Filters for **Needs me**, **Blocked**,
**Running**, **Unassigned**, agent, and priority use pending approvals and the
latest durable agent session where relevant. Matching counts and **Clear
filters** distinguish an empty project from a filter with no results. The
connection label shows when data is refreshing or reconnecting and returns to
**Live** after a successful refresh.

Cards can be moved by drag-and-drop, the stage selector in the task panel,
or keyboard. Press `Tab` until a card is focused, then use `Left Arrow` or
`Right Arrow` to move it to the adjacent stage. Dialogs keep focus inside,
close with `Escape`, and restore focus to their opener.

**Board view** and **List view** are remembered across reloads. Choose
**White** or **Night** and set density under **Appearance**. A rejected move
returns the card to its original stage and shows the server's reason.

##  CLI

```bash
kanban roles list                                 # show role assignments
kanban roles assign worker opencode --mode headless # assign a role
kanban agents discover                            # find local CLIs
kanban sheet                                      # compact status
kanban audit                                      # what agents ran, and how
kanban audit --auto --commands                    # only unsupervised runs
kanban handoff status --workspace .               # inspect worktree state
kanban doctor                                     # are the agent CLIs launchable?
kanban worktrees list                             # task worktrees, size and state
kanban worktrees prune                            # delete those whose task is done
```

`kanban doctor` checks that PostgreSQL is reachable, then runs each assigned
CLI's `--version` and `--help` (it never sends a prompt) and warns when an
adapter passes a flag the CLI no longer lists. `kanban worktrees prune` asks
before deleting, keeps anything with uncommitted changes, and leaves folders it
cannot tie to this database alone unless you pass `--force`.

A launch that cannot start (no workspace folder, no adapter, a role that does
not run in the task's stage, or five failed attempts) stops as **failed** and
shows its reason on the card with a **Retry** button. Waiting for a free slot
is not a failure and keeps its place in the queue.

## Per-task execution

Each Kanban task that's assigned to an agent runs in its own background process
session. `tmux` is used when available; otherwise the runtime falls back to a
native PTY subprocess manager. Terminal output is captured into `AgentActivity`
so the board workbench can show live progress without attaching to the shell.

For git projects, each task runs in an isolated worktree under
`~/.kanban/worktrees/project-{id}/task-{id}-{agent}` on a branch named
`kanban/task-{id}-{agent}`. The branch is started from the project's detected
base ref (`origin/HEAD`, then `origin/main`/`origin/master`, then a local
`main`/`master`).

Before each session starts the launcher:

1. Fetches the base ref when an `origin` remote exists.
2. Rebases the task branch onto the base so parallel tasks don't drift from
   mainline.
3. Records the result (`rebased onto ...`, `skipped (uncommitted changes)`,
   `aborted (conflicts)`, etc.) as an `AgentActivity` you can audit from the
   board.

If the project directory is not a git worktree, the agent runs in the project
folder directly with no git isolation.

## Stage handoff

The default board stages are Backlog, To Do, In Progress, Review, and Done.
A worker assignment can start from To Do or In Progress. A successful run
requires a verified handoff through `POST /agents/sessions/{id}/handoff` or
`STATUS.md`. A zero process exit alone leaves the card in place and the run
is marked failed. Commit implementation changes before handing off.

New projects require an explicit human or orchestrator move into Review and
Done. For automatic transitions, disable `requires_orchestrator_move` on each
destination you want to automate. Required outputs, independent review and
critical-change decisions still apply. Entering Review queues its configured
roles when assigned in `~/.kanban/preferences.yaml`. The default Review roles
are `test`, `diff_review` and `git_pr`.

An open GitHub PR can finish the Git/PR session while the task stays in Review.
The server waits 60 seconds between polling passes. It verifies the destination
and reviewed revision again before recording a merge. Automatic completion
requires all gates to pass. Request Git/PR again if the PR is rejected.

Task worktrees remain available after a session ends so reviewers and Git
handoffs can inspect uncommitted changes. Automatic cleanup never removes a
dirty worktree.

Open a task's **Reviews** tab to inspect its Git changes file by file. The
preview includes committed, staged, unstaged, and untracked text changes from
the task worktree. If the worktree is gone, it shows committed task-branch
changes or a saved review snapshot when available. An empty task branch cannot
reconstruct uncommitted changes from a removed worktree. Pending saved reviews
have **Approve** and **Reject** actions with optional notes. That decision
records an opinion on the saved patch only.

**Your decision**, at the top of the same tab, is what finishes a task:

- **Accept and merge** uses the latest implementation preview. Refresh it
  after changes to the task, branch or destination. The server commits pending
  implementation changes, excluding runtime files, then merges the reviewed
  revision into the displayed destination. It preserves existing merge work
  and keeps the task worktree if there are ignored or staged files left.
  Cleanup runs after the board records completion. A merge conflict leaves
  the task branch available for resolution. For a task without a Git branch,
  choose **Mark done without merging** when available, or move the card manually with a reason.
- **Send back** needs a note. The note is added to the task, the card returns
  to In Progress, and the agent that did the work is started again with the
  note in its prompt.

Both are refused while an agent session is still running on the task.

Handoff follows each stage's `workflow_key` (`backlog`, `to_do`,
`in_progress`, `review`, `done`), not its label, so stages can be renamed
freely: a Done column relabelled "Shipped" still completes the tasks moved into
it. The key is derived from the name when a stage is created and is kept when it
is renamed; pass `workflow_key` when creating a custom stage to give it workflow
meaning. Stages with no recognised key leave a moved task's status unchanged.

The database session is the durable handoff source of truth. `STATUS.md` is
an optional, agent-readable input and can be deleted with the worktree after
its verified contents are recorded. The streamer checks for a submitted
handoff before it handles an exited process. An exit without a verified
handoff records an error and leaves the card in its current stage. The assignment launcher runs one agent session at a time in a
non-Git workspace so tasks cannot overwrite a shared handoff.

Chat planning records its decisions and cards in the database without writing
to `STATUS.md`.

An explicit handoff uses `POST /agents/sessions/{id}/handoff` with
`project_id`, `task_id`, the session's `run_token`, `state`, and a
non-empty `summary`, plus the named `outputs` produced by the run. The
`run_token` is what ties the handoff to its session.

## Bundled agent adapters

Each adapter is a YAML file describing how to launch one CLI. `kanban init`
copies the bundled set into `~/.kanban/agents/`, and you can drop your own
file there without touching Python.

| Adapter | Command | Status |
|---|---|---|
| `claude` | `claude` | Supported |
| `copilot` | `copilot` | Supported |
| `cursor` | `cursor-agent` | Supported |
| `antigravity` | `agy` | Supported — Google's current CLI |
| `codex` | `codex` | Supported |
| `opencode` | `opencode` | Supported |
| `aider` | `aider` | Supported |
| `qwen` | `qwen` | New — flags from the published reference, not yet run live |
| `goose` | `goose run` / `goose session` | New — as above; approvals follow `GOOSE_MODE` |
| `droid` | `droid` | New — as above; supervised only |

### Token dashboard and fallback routing

The project Activity workbench includes a **Usage** tab with per-agent input,
output, reasoning, cache, cost, and account-quota headroom. Agents or local
collectors report cumulative counters to `POST /agents/sessions/{id}/usage`
and account quota to `POST /agents/quota`; repeat reports update the same
ledger row instead of double-counting it. Usage and quota endpoints never
store prompts or response content.

Dashboard and workbench cards list **Observed** model IDs from session
telemetry, including switches during a run. **CLI default** comes from readable
local CLI settings at refresh time. **Configured** and **Requested** reflect
role choices and session requests. These settings never substitute for an
observed model when calculating cost. A CLI that reports no model and has no
readable preference shows “Model unreported”.

Collectors check running sessions about every 30 seconds, retry shortly after
exit and scan up to 30 missed sessions on startup. The dashboard shows coverage.
New managed Codex jobs carry a public correlation ID in the prompt. Claude jobs
use a session UUID. Workspace and time matches are approximate. Ambiguous matches
stay unavailable. A repeated external ID is updated in place. When multiple
sources describe a session, explicit token reports take precedence. Among local
observations, exact attribution wins, followed by database, transcript and
terminal sources. Include cache tokens in input and reasoning tokens in output. Use one stable external ID
per component or the default `session` for an overall total.

#### Telemetry API

Use the existing Kanban instance authentication. Managed tasks receive
`KANBAN_USAGE_URL`, `KANBAN_AGENT_ID`, `KANBAN_SESSION_ID` and `KANBAN_API_BASE`.
Set `X-Entity-ID` to the agent ID when reporting. The run token is separate
from API authentication. Never include prompts, commands or credentials in a report.

| Endpoint | Purpose |
|---|---|
| `GET /clis/models` | List known CLI tools, installation status, discovery results and editable choices |
| `GET /clis/{cli}/models` | Get one catalog by tool name or command, such as `antigravity` or `agy` |
| `PUT /clis/{cli}/models` | Replace human-configured model IDs for a tool, preserving discovered and adapter IDs |
| `GET /agents/{agent_id}/models` | Available, observed, requested, role-configured, CLI default and adapter-declared models |
| `GET /agents/{agent_id}/capabilities` | Roles, modes, capabilities, model selection and available telemetry |
| `POST /agents/sessions/{session_id}/usage` | Cumulative snapshot or one immutable usage event |
| `GET /agents/usage` | Current totals, coverage, model IDs, quota and costs |
| `GET /agents/usage/stream` | Server-sent `usage` events containing complete snapshots |
| `POST /agents/quota`, `GET /agents/quota` | Account quota observations and latest windows |
| `GET /pricing` | Dated standard USD rates per million tokens, including applicable context tiers |

### Configure CLI models

Open **Agents & roles → Configure CLI models**, select a tool, and enter
one custom model ID per line. Save the list, then open **Configure roles**
to pin a model for a role. **CLI default** lets the CLI choose the model.
You can configure tools before installation or their first session.

Codex and Claude read local model caches. Antigravity and OpenCode use
`agy models` and `opencode models` with a 60-second cache. Other tools
use adapter declarations and the IDs you enter. Availability depends on
the provider account. The catalog does not test a model by sending a prompt.

The authenticated CLI endpoints work without an agent ID. For example,
send the following JSON to `PUT /clis/claude/models` to replace its custom
list. Send `{"custom_models":[]}` to clear it.

```json
{"custom_models": ["sonnet", "opus"]}
```

When no native flag is known, include `"model_flag":"--model"` or
`"model_flag":"-m"` only if the CLI supports that argument. The flag and
custom list are replaced together. This setting applies to future launches.
A catalog update never rewrites an existing role assignment.

The CLI catalog's `models` includes the default option. On the usage and
agent model endpoints, `models` means observed IDs. `available_models` lists
named options separately from usage and pricing.

Usage totals and the stream accept `agent_id`, `project_id` and `task_id` filters.
Model discovery accepts project and task filters. Each new stream starts with a
snapshot. Replace the previous snapshot on receipt. Dashboard and project
WebSockets signal `agent_usage_updated` after a write commits. Clients refetch
the ledger on that signal, on reconnect and periodically for reconciliation.

For a CLI hook that reports one provider request at a time, send a JSON body
like this to `KANBAN_USAGE_URL` using the provider request ID as `event_id`.

```json
{"mode":"delta","event_id":"turn-42","model":"gpt-5.4","input_tokens":120,"cache_read_tokens":30,"output_tokens":25,"reasoning_tokens":5}
```

The example contributes 145 tokens. Replaying it returns the original row with
`changed: false`. Reusing that ID with different data returns HTTP 409.
For cumulative snapshots omit `mode` and `event_id`. Cumulative token counts
cannot decrease. Choose one reporting mode per session. Include `cost_usd`
when available. The server estimates supported model costs otherwise.

| CLI | Local telemetry |
|---|---|
| Codex, Claude | JSONL usage events. Codex also reports quota windows. |
| Antigravity (agy) | Read-only conversation metadata and `agy usage --json`. The tightest reported bucket represents CLI-wide quota. |
| OpenCode | Local session counters and reported cost |
| Copilot | Shutdown events with model metrics |
| Goose | Accumulated counters where available |
| Crush, Aider | Cumulative session cost where available |
| Cursor, Continue, other CLIs | Structured terminal result with usage or explicit session report |

The app keeps reported USD separate from estimates. The bundled
[price table](src/agent_kanban_pm/runtime/pricing.py) uses standard short-context
text rates checked on 2026-12-20 against [OpenAI](https://developers.openai.com/api/docs/pricing/),
[Anthropic](https://platform.claude.com/docs/en/about-claude/pricing),
[Gemini](https://ai.google.dev/gemini-api/docs/pricing) and
[Google Cloud](https://cloud.google.com/model-garden/pricing). The table is
local and updates with the code. Individual request telemetry can account for
supported long-context rates and one-hour Claude cache writes. Session totals
alone use short-context rates and five-minute cache writes. Estimates exclude
subscriptions, discounts, premium tiers, media, tools and taxes. A session with
an unsupported model and no reported charge stays unpriced.
A missing report never implies free usage.

Fallback routing is opt-in per role in `~/.kanban/preferences.yaml`:

```yaml
roles:
  worker:
    agent: claude
    model: default
    fallbacks:
      - agent: copilot
        model: default
      - agent: codex
        model: default
    routing:
      strategy: ordered       # ordered or headroom
      min_headroom_percent: 10
```

Only listed fallbacks are eligible. With `ordered`, the primary stays selected
until its reported headroom is below the threshold. With `headroom`, the agent
with the most reported capacity is selected. If the primary's quota is unknown,
it remains selected; missing telemetry never causes a silent switch. Routing
decisions are written to the task log and orchestration decision trail.

### Gemini CLI is retired

Google shut Gemini CLI down for consumer accounts on 2026-06-18 and replaced
it with **Antigravity CLI** (`agy`). The `gemini` adapter has been removed;
if a role still names it, reassign that role:

```bash
kanban roles assign worker antigravity --mode headless
```

One behaviour worth knowing: `agy --print` writes nothing when its stdout is a
pipe, so the orchestrator chat runs it on a pseudo-terminal
(`chat_designer.requires_tty: true` in the adapter). Task sessions were
already unaffected, since they run under tmux or a PTY.

## Autonomy & approval

Agents run **supervised** by default: the CLI keeps its approval prompts, and
risky actions (file writes, shell commands, git, network) surface in the
Kanban approval queue for a human or the orchestrator. Selectable CLI menus
also enter the queue. For Claude's optional browser setup, **Approve** opens
the extension installation page; **Reject** continues without browser tools.
The agent stays blocked until the request is resolved.

Auto mode is an explicit per-role opt-in. Set `autonomy: auto` on a role in
`~/.kanban/preferences.yaml` (or answer `y` at the autonomy prompt in
`kanban init`, or pass `--autonomy auto` to `kanban roles assign`). The
launcher then appends the adapter's bypass flags — `claude
--permission-mode bypassPermissions`, `agy --dangerously-skip-permissions`,
`codex --dangerously-bypass-approvals-and-sandbox`, `opencode --auto`,
`aider --yes-always`, declared as `task_command.auto_args` in the adapter YAML
— so the agent never pauses to ask. A per-task worktree isolates the task's
repository files; the database activity log records the launched command and
session, while a verified `STATUS.md` can supply a handoff summary.
Critical review and approval records can still be created through the
REST/MCP surfaces when an agent or human needs an explicit audit gate.

## Auditing what agents did

Every agent start is written to an append-only activity log with the resolved
command line, the workspace and branch, and the autonomy the session ran under.
When an agent does something surprising, that record is what tells you what
actually executed.

```bash
kanban audit                        # recent activity, oldest first
kanban audit --task 42              # one task's trail
kanban audit --auto                 # only sessions that ran with approvals off
kanban audit --commands             # only entries that recorded a command
kanban audit --since 24 --json      # last 24h, machine readable
```

`kanban audit` reads the database directly, so it still works when the server
is not running. The same data is available over HTTP at `GET /agents/activity`
(filters: `agent_id`, `project_id`, `task_id`, `session_id`, `activity_type`,
`has_command`, `limit`), which requires the Kanban token like every other API
route.

### Logs and terminal transcripts

Open **Logs** at `/ui/logs` to search activity, task history, approval requests
and resolutions, decisions, checkpoints and server diagnostics. Pause live
updates to inspect older events. Export NDJSON includes every matching event.
Use **Terminal transcripts** to download compressed text from new managed
tmux and PTY runs. Only the session filter applies to these downloads.
Earlier runs retain whatever history was already recorded.

Transcripts live under `$KANBAN_DATA_HOME/transcripts` (normally
`~/.kanban/transcripts`, or `$XDG_DATA_HOME/agent-kanban-pm/transcripts`).
Set these environment variables before starting Kanban.

| Setting | Default | Effect |
| --- | --- | --- |
| `KANBAN_TRANSCRIPTS` | 1 | Set to 0 to disable new transcript files. |
| `KANBAN_LOG_RETENTION_DAYS` | 0 | Positive days expire server events and agent activity, including CLI audit entries. |
| `KANBAN_TRANSCRIPT_RETENTION_DAYS` | 0 | Positive days expire transcript files by last modification. |

Check `GET /logs/runtime` as a human operator for worker activity, queue
depth, notification status and event loop lag. See the
[concurrency and recovery guide](ARCHITECTURE.md#concurrency-and-recovery)
for worker limits and fallback intervals.

Zero days keeps history indefinitely. Cleanup runs at startup and hourly.
Task logs, approval records, decisions and checkpoints are independent of this
cleanup. Common credentials are masked in the viewer, exports, new server
events and transcripts. Redaction is best effort. Treat files and downloads
as sensitive. Existing database records are unchanged by masking.

## UI & token security

The server binds to loopback and authenticates every non-page request with a
per-instance token (`~/.kanban/token`, owner-only `0600`). Browser pages
receive the token as an `HttpOnly`, `SameSite=strict` cookie; mutations
authenticated by that cookie must also send the `X-CSRF-Token` header
embedded in each page (wired automatically via a `fetch` wrapper in
`base.html`). CLI and supervisor processes use the `X-Kanban-Token` header,
which does not need the CSRF token. Requests with a non-loopback `Host`
header are rejected before routing (DNS-rebinding defense); extend with
`KANBAN_ALLOWED_HOSTS` if you deliberately serve a LAN hostname.

## MCP Identity

CLI agents connect through `agent_kanban_pm.mcp.server` using local process identity:

```bash
KANBAN_AGENT_NAME=codex KANBAN_AGENT_ROLE=worker kanban-mcp
```

`KANBAN_AGENT_NAME` must match an adapter entity loaded from
`~/.kanban/agents/`.

Task agents are shown a short tool list (read the task, comment, report
status, request approval, move the task, request a diff review). The
orchestrator also gets the planning and assignment tools. Set
`KANBAN_MCP_TOOLS=all` to list every tool; unlisted tools remain callable.

## Identity

- The human who runs the install is the caller of every request by default.
- An agent process calling HTTP may send `X-Entity-ID` so its actions are
  attributed to it.
- Roles are labels that route work to an agent. They are not permission
  levels; the per-instance token is the only gate. One rule remains: an agent
  cannot approve its own approval request or its own diff review.
- Agents: `KANBAN_AGENT_NAME` env var
- Local-first, single-user. No auth server.

## Roles and adapters

Adapters are YAML files in `~/.kanban/agents/`. Adding a tool requires no
Python changes. Role assignments live in `~/.kanban/preferences.yaml`; the
standard roles are `orchestrator`, `ui`, `architecture`, `worker`, `test`,
`diff_review`, and `git_pr`.

Roles can also be edited from the board under **Advanced → Team roles**: each
role, custom roles included, has its own agent, model, session mode, and
approval setting, and saving one role leaves the others' unsaved edits alone.
Options the editor does not show, such as `owns` or `prompt_flag`, are kept on
save. The chosen model is passed to task and role sessions through the
adapter's `model_flag`; `default` and `<adapter>-default` mean the CLI's own
default, so no flag is sent.

## Development

Tests create and remove random schemas in `KANBAN_TEST_DATABASE_URL`
(default `postgresql:///postgres`). Use a test database with schema creation
privileges. For the Compose service use the separate `postgres` database
with the same credentials. The suite ignores the application database URL.

Install the regular development tools and run the fast checks:

```bash
pip install -e ".[dev]"
ruff check src tests && ruff format --check src tests
pre-commit install            # once: run the checks on every commit
pytest
python -m build
twine check dist/*
```

Browser regressions are an optional extra. They start an isolated local server
and cover drag-and-drop, keyboard movement, task editing, detailed error toasts,
dialog focus, approval resolution, board layout preferences, renamed stages, and
the role editor in Chromium:

```bash
pip install -e ".[dev,e2e]"
python -m playwright install chromium
pytest tests/e2e
```

Task creation and lifecycle updates shared by REST, browser UI, and MCP belong
in `agent_kanban_pm/services/tasks.py`. Routers should retain only transport
concerns such as authentication, response formatting, commits, and event
publication. This keeps stage/parent validation and transition rules consistent
across every interface.

Board behaviour and styling live in `data/static/js/board/*.js` (classic scripts loaded in order),
`data/static/js/role-settings.js`, and `data/static/css/board.css`; the
shared application polish layer lives in `data/static/css/app-polish.css`, and
the `kanban_board.html` template holds markup only.

Package data is served from `agent_kanban_pm/data/`; the historical root-level
`agents/`, `mcp_configs/`, `static/`, and `templates/` folders are not part of
the packaged runtime.

## Roadmap

Version `0.9.0` gives Review an ending (Accept and merge, or Send back with a
note), removes the role-based permission layer, stops launches that cannot
start instead of retrying them, and adds `kanban doctor` and
`kanban worktrees`. Schema changes are now Alembic revisions.
The next architectural work is to review service boundaries for projects,
sessions, approvals, and transitions, and to retire coordination tables that
nothing acts on.

Usage accounting, quota-aware model routing, and cross-CLI task continuation
are planned separately in [usage-routing.md](docs/plans/usage-routing.md).

## Security

See [SECURITY.md](SECURITY.md) for the supported threat model and private vulnerability reporting.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Release maintainers should also follow [RELEASING.md](RELEASING.md).

## License

MIT
