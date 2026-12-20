# Architecture

Agent Kanban PM is a local-first coordination runtime for human and CLI-agent
project work. The server records durable state, exposes REST/WebSocket/MCP
interfaces, starts assigned local agents, streams their terminal output, and
applies deterministic lifecycle rules such as session completion and standard
stage handoff. The orchestrator agent owns planning, task splitting, assignment
strategy, and escalation decisions.

## Runtime

```text
┌──────────────────────────────────────────────────────────────────┐
│ Local machine                                                     │
│                                                                  │
│  ┌───────────────┐        REST / WS          ┌─────────────────┐ │
│  │ Browser UI    │◄────────────────────────►│ FastAPI server   │ │
│  └───────────────┘                           │ + SQLite        │ │
│                                              └───────┬─────────┘ │
│  ┌───────────────┐          MCP / REST               │ events    │
│  │ Orchestrator  │◄──────────────────────────────────┘ state     │
│  │ CLI agent     │                                               │
│  └───────┬───────┘                                               │
│          │ creates cards, assigns roles, records decisions        │
│          ▼                                                       │
│  ┌─────────────────────────────────────────────────────────────┐ │
│  │ Assignment launcher + session streamer                      │ │
│  │ tmux when available, native PTY fallback otherwise           │ │
│  └───────┬────────────┬───────────────┬──────────────┬────────┘ │
│          ▼            ▼               ▼              ▼          │
│       Worker          UI          Test/Review       Git/PR       │
│       agent         agent            agents         agent        │
│          │            │               │              │          │
│          └── per-task git worktrees + submitted handoffs ───────┘
└──────────────────────────────────────────────────────────────────┘
```

## Data Flow

```text
Human request
  │
  ▼
Board chat / task API
  │
  ▼
Orchestrator agent plans work
  │
  ├─► creates or updates cards
  ├─► assigns a role/agent
  └─► records decisions
        │
        ▼
TASK_ASSIGNED event, committed to the SQLite outbox
        │
        ▼
Scheduler records a durable launch request and admits it when capacity allows
        │
        ▼
Assignment launcher starts task session
  │
  ├─► creates/reuses per-task git worktree and branch
  ├─► rebases from detected base ref when possible
  ├─► starts CLI in tmux or PTY fallback
  └─► writes run-scoped STATUS.md handoff file
        │
        ▼
Session streamer watches terminal + verified STATUS.md / submitted handoffs
  │
  ├─► writes terminal output to AgentActivity
  ├─► updates AgentHeartbeat / AgentCheckpoint
  ├─► captures approval prompts into AgentApproval
  └─► after durable handoff submission:
        ├─ worker complete: move To Do/In Progress -> Review
        ├─ start the Review-stage roles in turn: test, diff_review, git_pr
        ├─ git_pr hands off a pull request; the server verifies it on GitHub
        │    (head is the reviewed revision, right repository and branch)
        └─ Review -> Done only when every required completion gate passes
```

Completion gates, evaluated in `runtime/review_gate.py`: implementation
handoff, test result, diff review, human decision, pull request supplied, and
pull request merged. A pull request that is still open completes the Git/PR
session and leaves the card in Review. `runtime/pull_request_watch.py` then
asks GitHub once a minute, records the merge or rejection, and moves the card
to Done when the remaining gates pass.

## State Model

```text
Project
  ├─ Stage: Backlog, To Do, In Progress, Review, Done
  ├─ Task: status, stage, assignees, optimistic version
  ├─ StagePolicy: expected roles, outputs, review mode
  ├─ DiffReview: recorded review verdict for a task's changes
  └─ ProjectWorkspace: local repo/workspace roots

Agent session
  ├─ AgentSession: durable process/session row
  ├─ AgentHeartbeat: current agent state
  ├─ AgentActivity: append-only terminal/tool/activity feed
  ├─ AgentCheckpoint: restart context and terminal tail
  ├─ AgentApproval: durable approval prompt queue
  ├─ AgentSession handoff fields: durable, run-scoped completion record
  ├─ TaskLease: one active claim per task, guarding duplicate launches
  ├─ UsageRecord / QuotaSnapshot: per-agent tokens, cost and quota headroom
  └─ STATUS.md: optional worktree-local handoff input and readable notes

Delivery
  ├─ OutboxEvent / OutboxDelivery: committed events awaiting dispatch
  ├─ LaunchRequest: durable intent to start a session
  └─ PendingEvent: events held for agents that are not connected
```

## Boundaries

```text
Server/runtime owns:
  state, events, API/MCP surfaces, sessions, terminal streams, approval queue,
  per-task worktree setup, launch/rebase bookkeeping, and deterministic stage
  handoff after a session reports completion

Orchestrator owns:
  routing strategy, task splitting, role/agent assignment, prioritization,
  escalation, and non-standard card movement decisions

Specialist agents own:
  bounded implementation, UI work, testing, review, Git/PR actions, and accurate
  STATUS.md handoff updates

Human owns:
  project intent, role configuration, sensitive approvals, final review, and
  release decisions
```

## Trust and Security Model

The statements in this section and the following consistency/recovery sections
are required architectural invariants. Some hardening work is still planned,
as summarized in the README roadmap; these are not claims that every item is
already implemented.

The supported topology is a single-user process on one trusted local machine.
The HTTP server should bind to loopback by default. The browser, server, and
locally launched agent processes are separate trust boundaries even when they
share an OS account:

- REST, UI mutation, and WebSocket access require the per-instance token.
- Human identity headers select an application identity; they are not a
  substitute for transport authentication.
- MCP agent identity comes from launcher-controlled environment variables and
  must be revalidated against active database state on every privileged call.
- Worktrees isolate Git branches, not the host filesystem, credentials,
  network, or arbitrary shell commands. Supervised agent permissions are the
  safe default; automatic approval must be an explicit user choice.
- The browser token cookie is `HttpOnly` + `SameSite=strict`;
  cookie-authenticated mutations require the per-page `X-CSRF-Token` header,
  and requests with a non-loopback Host header are rejected before routing —
  together these harden the UI against hostile webpages and DNS rebinding.

Remote multi-user hosting, untrusted OS users, and multiple server replicas are
not supported by the current SQLite/local-process architecture.

## Consistency and Event Semantics

SQLite is the durable source of truth. Events are written to a SQLite outbox
(`events.py`) by REST and MCP producers alike and dispatched by the one HTTP
server; they are notifications of committed state, not an independent source
of truth. Event handlers must be idempotent because delivery can be repeated
during retries or recovery. Launches follow the same pattern: the scheduler
records a `LaunchRequest` before anything starts, so MCP only writes intent.

- State changes and their audit records should commit in one transaction.
- Events should be published only after the corresponding commit succeeds.
- Assignment admission must atomically enforce active lease/session invariants;
  check-then-create logic alone is insufficient under concurrent events.
- Task optimistic versions protect conflicting card edits. Session and lease
  uniqueness constraints protect duplicate launches.
- Terminal activity is append-only and may be sampled; task, session, lease,
  checkpoint, and handoff state determine lifecycle decisions.

The current runtime is designed for one server process. The outbox makes
events durable, but supporting multiple processes or hosts would still require
distributed locking and a process runner that is not held only in local
memory.

## Failure and Recovery

On startup and periodically while running, the supervisor reconciles durable
session state with tmux/native PTY processes and worktree handoff files.
Recovery must be safe to repeat:

- A missing process with an active session becomes stopped or failed; it must
  not be silently treated as completed.
- A stale heartbeat or lease is released only after confirming that its runner
  is gone or its expiry policy has been met.
- `STATUS.md` advances a task only when it is valid, belongs to the expected
  task/session, and explicitly reports a handoff-ready terminal state.
- Git fetch/rebase conflicts are recorded as activity and leave the task in a
  recoverable blocked state; destructive conflict resolution is never implied.
- Launch retries reuse or reconcile the existing task worktree and session
  identity rather than creating parallel duplicates.
- Database engines, streamers, and PTY/tmux watchers are closed during
  application shutdown before the event loop exits.

If reconciliation cannot determine whether work completed, the task remains in
its current stage and is surfaced for human/orchestrator review.

## Operational Constraints

- Deployment: one FastAPI server, one SQLite database, one local process-runner
  host, and any number of bounded agent sessions within configured limits.
- Supported runtime: Unix-like systems with Git; tmux is preferred and native
  PTY is the fallback. Windows requires WSL until a native runner exists.
- Git and tmux/PTY operations must not block the asyncio event loop or execute
  while a long-lived database transaction is open.
- SQLite WAL and a busy timeout reduce contention but do not replace explicit
  transaction boundaries and uniqueness constraints.
- The database and instance configuration belong in a user data directory in
  installed mode. Source-checkout-relative state is a development behavior.

## Architectural Evolution

The code is a single `agent_kanban_pm` package, and schema changes go through
Alembic migrations in `db_migrations/`. Shared service modules in `services/`
hold task, project, review, coordination and prompt-delivery rules. The
remaining step is to finish moving business rules out of individual REST and
MCP handlers into those services, and to keep subprocess execution in async
subprocesses or worker threads outside database transactions.

## Package Layout

```text
src/agent_kanban_pm/app.py           FastAPI app, middleware, background loops
src/agent_kanban_pm/cli/             `kanban` entrypoint, local commands, planning chat
src/agent_kanban_pm/routers/         REST, UI, agent-activity and WebSocket routes
src/agent_kanban_pm/services/        shared task, project, review and prompt-delivery rules
src/agent_kanban_pm/runtime/         scheduler, launcher, streamer, supervisor, review gates,
                                     pull-request evidence and watch, adapters, usage collectors
src/agent_kanban_pm/mcp/             MCP server, tool schemas and per-area handlers
src/agent_kanban_pm/events.py        durable SQLite outbox and event dispatch
src/agent_kanban_pm/models.py / schemas.py   database and API contracts
src/agent_kanban_pm/db.py / db_migrations/   engine setup and Alembic migrations
src/agent_kanban_pm/data/            packaged templates, static files, agent adapters, MCP configs
```
