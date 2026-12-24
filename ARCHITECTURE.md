# Agent Kanban PM architecture

Agent Kanban PM runs on one trusted machine. A FastAPI process schedules
local CLI agents, a PostgreSQL database records their work, and Git worktrees
hold the changes under review. The browser can disconnect without stopping a
task. The server can restart and recover durable requests, but a live terminal
still depends on its runner.

Three questions have different answers throughout the system.

| Question | Evidence |
| --- | --- |
| Who should work on this task? | The assignment, role configuration and stage policy |
| What is running now? | An open agent session, its lease and the runner's actual state |
| Can the card advance? | A validated handoff and the evidence required for the current revision |

For installation and operator commands, see the [README](README.md).
For implementation details, follow the source links in each section.

## Processes and ownership

![Agent Kanban PM system architecture](docs/architecture.svg)

<details>
<summary>Compact process flow</summary>

```mermaid
flowchart TB
    UI["Browser"] <-->|"HTTP, WebSocket, SSE"| API["FastAPI server"]
    CLI["Orchestrator and specialist CLIs"] -->|"REST"| API
    CLI -->|"Tool calls"| MCP["MCP server"]
    API --> S["Shared application services"]
    MCP --> S
    S --> DB[("PostgreSQL")]
    DB -->|"Committed events"| R["Server background workers"]
    R -->|"Sessions, handoffs, usage"| DB
    R -->|"Launch and observe"| T["tmux or native PTY"]
    T --> CLI
    CLI --> W["Task worktree"]
    R -->|"Verify revision"| W
    R -->|"Check pull request"| GH["GitHub"]
```

</details>

The **human** sets project intent, configures roles, resolves sensitive
prompts and makes required review decisions. The **orchestrator** splits and
prioritizes work, assigns specialists and escalates exceptions. **Specialists**
produce changes, tests, review findings or pull requests. The **server**
enforces admission and transition rules even when the orchestrator is offline.

[FastAPI](src/agent_kanban_pm/app.py) and the
[MCP server](src/agent_kanban_pm/mcp/server.py) can both access the database.
They share [application services](src/agent_kanban_pm/services), although some
rules still live in individual handlers. Only the HTTP server runs the
assignment scheduler. An MCP assignment can therefore be durable before
any process starts.

## From assignment to a running agent

```mermaid
sequenceDiagram
    participant A as REST or MCP handler
    participant D as PostgreSQL
    participant E as Event dispatcher
    participant S as Scheduler
    participant L as Assignment launcher
    A->>D: Commit assignment and TASK_ASSIGNED event
    E->>D: Claim the committed event
    E->>S: Request launch with event ID
    S->>D: Persist LaunchRequest once per event
    S->>D: Claim due requests
    S->>L: Attempt admission
    alt Capacity available and assignment valid
        L->>D: Record session and lease
        L->>L: Start the local CLI
    else Capacity unavailable
        S->>D: Schedule another attempt
    end
```

1. **Commit intent.** Domain handlers use
   [event_bus.enqueue](src/agent_kanban_pm/events.py) inside the mutation's
   transaction. A rollback discards both the change and its notification.
   Standalone publication uses its own transaction.
2. **Dispatch the event.** The dispatcher claims due `OutboxEvent` rows and
   records successful channels in `OutboxDelivery`. A failed channel can retry.
   A crash between a side effect and its receipt can repeat that effect, so
   consumers must tolerate redelivery. `PendingEvent` holds notifications for
   offline agents separately.
3. **Admit work.** The [scheduler](src/agent_kanban_pm/runtime/scheduler.py)
   deduplicates requests by event ID. The
   [launcher](src/agent_kanban_pm/runtime/assignment_launcher.py) checks the
   assignment and capacity, prepares the workspace and starts the selected
   adapter. Capacity waits use backoff. Repeated launch errors have a retry limit.
4. **Observe execution.** The [streamer](src/agent_kanban_pm/runtime/session_streamer.py)
   captures activity and checks prompts and handoffs. Terminal output can be
   sampled. A quiet pane or a process exit alone cannot complete the card.

Both queues claim rows with `FOR UPDATE SKIP LOCKED`. The row locks end
at commit. Claim tokens and renewal timestamps track ownership while work
runs outside the transaction. Before reserving a session the launcher takes
transaction-scoped advisory locks for the project and agent, in that order,
and rechecks capacity. Assigning a Backlog card records ownership without
queuing a launch until Start moves it into a runnable stage.

The [database constraints](src/agent_kanban_pm/models.py) allow one open
session and one active lease **per task and agent pair**. A launch request
can be linked to at most one session. These constraints alone do not prevent
different agents from working on the same task. Task versions guard against
conflicting card edits.

## Concurrency and recovery

One server consumes the durable queues. The scheduler renews the entire
claimed batch while up to four independent launches run. Requests sharing
an agent, project or canonical project directory wait for earlier requests
in the batch. Direct admission and recovery still use the launcher lock.
Each scheduled launch owns its result and skip reason. The database
capacity check and reservation locks remain the final admission check.

The monitor processes up to eight sessions concurrently, keeping sessions
with a shared task or agent in ID order within each sweep. Usage collection
runs up to four jobs at once. Slow operations can still extend a sweep.
Blocking CLI probes, Git commands and configuration changes run in workers.
The command-line supervisors run in separate processes.

PostgreSQL commit notifications wake the outbox dispatcher, launch scheduler
and log streams. The listener uses one dedicated connection and filters by
schema. Payloads contain the schema name only. The application publishes
hints when it flushes relevant ORM changes or writes a server log batch.
Direct SQL, missed notifications and reconnects rely on reconciliation.
The outbox checks every two seconds and the scheduler checks every second
for retries. No approval or launch decision relies on receiving a hint.

WebSocket broadcasts enqueue updates in order for each client. A blocked
send has five seconds to complete. Clients that fall behind by more than
64 queued messages disconnect with code 1013 and must refresh on reconnect.
Durable outbox delivery to a WebSocket means local dispatch, without a
remote acknowledgement.

## From implementation to Done

The standard board uses Backlog, To Do, In Progress, Review and Done.
[Stage policies](src/agent_kanban_pm/runtime/stage_policy.py) determine which
roles run, what they must submit and where human intervention is required.

```mermaid
flowchart LR
    I["Implementation"] -->|"Validated handoff"| R["Review"]
    R --> G{"All required gates pass?"}
    G -->|Yes| D["Done"]
    G -->|No| B["Stay in Review"]
    B -->|"New evidence or decision"| G
```

A worker submits a run-specific handoff. The streamer can also import a
[validated STATUS.md](src/agent_kanban_pm/runtime/handoff_protocol.py) from
the worktree when it matches the session. The durable record on `AgentSession`
contains the state, summary, outputs, artifacts and receipt time.

Review roles such as `test`, `diff_review` and `git_pr` run according to
the project's policy. The [review gate](src/agent_kanban_pm/runtime/review_gate.py)
matches completed reviews to both the current implementation session and its
Git revision. A passing test for a previous revision cannot satisfy a new
handoff. The gate also checks required roles, actor permissions, review
decisions and integration evidence. Reopening work follows a separate path.

**A finished Git/PR session can leave a card in Review.** The server
[verifies the submitted PR](src/agent_kanban_pm/runtime/integration_evidence.py)
against GitHub and the reviewed revision. When a merge is required, the
[PR watcher](src/agent_kanban_pm/runtime/pull_request_watch.py) rechecks open
requests every 60 seconds by default.

| GitHub result | Server action |
| --- | --- |
| Still open or temporarily unreadable | Keep the card in Review and check again later |
| Rejected evidence | Record the reason so the operator can request a replacement PR |
| Verified merge | Recheck the task version, stage and implementation identity, then evaluate advancement again |

## Approvals and terminal delivery

A **terminal approval** authorizes a particular prompt. A **review decision**
controls whether work can advance. Approving a command does not pass a review gate.

Agents can request approval explicitly through `POST /agents/approvals`.
For supervised terminal sessions, the runtime also
[recognizes prompts](src/agent_kanban_pm/runtime/prompt_patterns.py) from
captured text. Detection depends on the CLI's output format. An unfamiliar
prompt can remain visible in the terminal without appearing in the queue.

1. [Prompt reconciliation](src/agent_kanban_pm/services/prompt_delivery.py)
   associates one current prompt with a terminal slot, blocks the session
   and queues an approval event. Repeated observations reuse the pending row.
2. The [approval API](src/agent_kanban_pm/routers/agent_activity/approvals.py)
   lists requests and records a decision through
   `PATCH /agents/approvals/{approval_id}/resolve`. A version check prevents
   two operators from resolving the same pending request concurrently.
3. For approval or rejection, the observer claims delivery and checks the
   live prompt again before sending keys. A changed prompt retires the old
   request. An ambiguous write must not be replayed automatically.
4. If the same prompt persists beyond the 20-second acknowledgement window,
   the observer can request a fresh decision with a warning. Inspect the
   terminal first. A cleared prompt confirms only that the display changed.

## Models, usage and cost

The [telemetry API](src/agent_kanban_pm/routers/agent_activity/usage.py)
separates what an adapter supports, what a user selected and what a session
actually used. The dashboard and project workbench read the same aggregates.

| Endpoint | Purpose |
| --- | --- |
| `GET /agents/{agent_id}/capabilities` | Inspect adapter roles, modes, model selection and available collectors |
| `GET /agents/{agent_id}/models` | Compare observed, requested, configured, default and adapter-declared models |
| `POST /agents/sessions/{session_id}/usage` | Submit cumulative counters or individual usage events |
| `GET /agents/usage` | Read per-agent totals and coverage, optionally scoped by project, task or agent |
| `GET /agents/usage/stream` | Receive an initial snapshot and refreshed snapshots over server-sent events |
| `GET /agents/quota` and `POST /agents/quota` | Read recent quota snapshots or report available capacity |
| `GET /pricing` | Inspect the versioned USD rates used for estimates |

### How a model becomes visible

The [CLI catalog API](src/agent_kanban_pm/routers/cli_models.py) addresses
tools by name before they have an agent entity or session. The
[shared catalog](src/agent_kanban_pm/runtime/model_catalog.py) combines
adapter declarations, local discoveries and human-supplied IDs for the
role editor, validation, CLI and usage views.

Codex and Claude read local caches. Antigravity and OpenCode use fixed
model-list commands with a five-second timeout and 60-second cache.
Background usage reads reuse command results without running model-list
commands. A failed refresh retains the last successful command results.
Antigravity checks whether the installed version supports `--model`.

Human edits replace the per-tool file in `~/.kanban/model-catalog/` atomically.
The [settings schema](src/agent_kanban_pm/runtime/model_settings.py) only
accepts model IDs and an optional model flag. The role assignment remains
separate. Clearing the catalog leaves previous selections visible and
preserves historical usage evidence.

[Model selection](src/agent_kanban_pm/runtime/model_selection.py) reads local
CLI preferences and builds launch arguments when the adapter supports a
model flag. A default selection leaves the choice to the CLI. Reading local
preferences does not query a provider's entire catalog.

For example, a role may request model A while a CLI reports models A and B
during one run. The session retains both in `observed_models` and clears
`resolved_model`, which represents a single observed identity. The models
endpoint returns observed IDs in `models`. A configured default alone cannot
establish which model handled a request.

### How totals are calculated

- **Collect.** [Local collectors](src/agent_kanban_pm/runtime/usage_collectors.py)
  read sources such as Codex and Claude transcripts, Antigravity's local
  database and supported terminal counters. Agents can also report directly.
- **Reconcile.** The [shared writer](src/agent_kanban_pm/services/telemetry.py)
  serializes updates per session. Cumulative counters cannot decrease.
  Delta events use unique event IDs. An identical retry is harmless, while
  conflicting reuse or mixing reporting modes returns HTTP 409.
- **Aggregate.** Deltas take precedence. Otherwise the API prefers rows with
  token data, then explicit reports, exact attribution and source priority.
  A session total supersedes components from the selected source. Input and
  output stay separate. Claude transcript cache reads and writes count toward
  input, and reasoning tokens are a breakdown of output.
- **Price.** A reported session charge takes precedence over estimates.
  [Pricing rules](src/agent_kanban_pm/runtime/pricing.py) use known models,
  token counts and applicable rates. Reported and estimated USD amounts stay
  separate. Check `partial_cost`, `partial_tokens` and session coverage before
  treating a total as complete. An unknown price is not evidence of free use.
- **Refresh.** After commit, WebSocket notifications signal changes and SSE
  subscribers receive fresh snapshots. Updates can coalesce. Reconnecting
  reads the latest stored totals without replaying individual events.

## Logs and observability

The human operator API joins existing domain history with PostgreSQL
`server_logs` via a union. `GET /logs` pages through the timeline.
`/logs/stream` sends changed snapshots of the newest 75 matches over SSE.
It coalesces bursts over 250 ms and reconciles after 15 seconds of silence
(three seconds without a listener). It releases the connection between reads.
The operator endpoint `GET /logs/runtime` reports process-local queue and
worker counts, cumulative processing time in milliseconds, event loop lag,
notification activity and overload counters. Counters reset on restart and
unused counters may be absent.
`/logs/export` streams filtered NDJSON. Server diagnostics use a bounded
queue and batch inserts. Overload or database outages can lose events.
Access summaries omit query strings and skip log requests and health checks.

The PTY reader hands off output to a dedicated writer, waiting when its
64-chunk queue fills to avoid losing partial lines during masking.
That writer and a separate tmux pipe process capture new session or role output
as local gzip text. The tmux reader waits for a marker after the bootstrap
command. Both strip ANSI sequences, buffer partial lines for masking and
omit oversized unterminated lines over 1 MiB. This is a text record, not
a terminal replay. `/logs/transcripts` lists archives on the serving host.
Back up the data directory separately from PostgreSQL.

## Deployment and trust boundaries

Run one HTTP server and one local runner host. Git worktrees separate
branches while sharing the host's filesystem permissions, network and
credentials. Use supervised permissions unless automatic approval has been
explicitly chosen. The supported execution environment is Unix-like with
Git, preferably tmux, with native PTY fallback. Use WSL on Windows.

- [HTTP middleware](src/agent_kanban_pm/app.py) checks the Host header and
  authenticates JSON requests. API clients send the instance token through
  `X-Kanban-Token` or bearer authorization. Selected HTML page loads bootstrap
  an HttpOnly, SameSite-strict cookie. Cookie-authenticated mutations require
  `X-CSRF-Token`. Static assets and `/health` are public.
- [WebSocket routes](src/agent_kanban_pm/routers/websockets.py) check credentials
  before subscription. An identity header alone cannot authenticate a client.
- MCP uses launcher-provided identity and checks the active agent in the
  database. Protect the local account and instance files. This topology
  assumes trusted local users and does not support remote multi-tenant hosting.

## Recovery and troubleshooting

[Startup](src/agent_kanban_pm/app.py) initializes the
[database](src/agent_kanban_pm/db.py), applies
[migrations](src/agent_kanban_pm/db_migrations), initializes the local owner
and adapters, expires orphaned approvals and recovers legacy assignments.
Background workers dispatch events, schedule launches, observe sessions,
collect usage, check PRs and clean up stale records. Shutdown cancels these
workers, stops the event bus and closes webhook and database resources.

| Symptom | Inspect first | Regression coverage |
| --- | --- | --- |
| Assigned card has no terminal | Follow the event ID from `OutboxEvent` to `LaunchRequest`, then check admission, lease and runner state | [Reliability boundaries](tests/test_reliability_boundaries.py) |
| Session vanished after restart | Check the runner, heartbeat and checkpoint. The orphan sweeper can mark stale missing sessions as errors | [Run recovery](tests/test_run_recovery.py) |
| Agent appears blocked | Compare the live pane with the prompt slot, decision and delivery state before retrying | [Prompt approvals](tests/test_prompt_approval.py) |
| Worker finished but card did not move | Check the durable handoff, work revision and transition blocker in the task log | [Session completion](tests/test_session_streamer_completion.py) |
| PR merged but card remains in Review | Check the verified artifact, current revision, task version and remaining gates | [PR watcher](tests/test_pull_request_watch.py) |
| Model or charge missing | Compare observed IDs, selected source, attribution and price coverage | [Usage and routing](tests/test_usage_routing.py) |

The application uses PostgreSQL through SQLAlchemy and psycopg. Startup
serializes schema creation and Alembic upgrades with a transaction-scoped
advisory lock. Each instance needs its own database. The
[one-time importer](src/agent_kanban_pm/db_migrations/import_sqlite.py)
upgrades a private copy of an old SQLite database before populating an empty
PostgreSQL schema. Some agents still store their own usage in local SQLite
files. [Native readers](src/agent_kanban_pm/runtime/native_usage.py) open
these files read-only.

Keep transactions short,
especially around Git, CLI and network calls. Adding server replicas would
require coordinating runner ownership and live subscriptions across processes.
The durable outbox alone cannot provide that coordination.
