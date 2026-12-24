# Security, approvals and audit

Agent Kanban PM is a local, single-operator tool: one human runs one server on a
trusted machine and binds it to loopback. Do not expose it to an untrusted
network or share an instance with people you would not give shell access. The
supported threat model and how to report a vulnerability are in
[SECURITY.md](../SECURITY.md).

## Autonomy and approval

Agents run **supervised** by default: the CLI keeps its approval prompts, and
risky actions (file writes, shell commands, git, network) surface in the Kanban
approval queue (the bell) for a human or the orchestrator. Selectable CLI menus
also enter the queue. For Claude's optional browser setup, **Approve** opens the
extension installation page and **Reject** continues without browser tools. The
agent stays blocked until the request is resolved.

Auto mode is an explicit per-role opt-in. Set `autonomy: auto` on a role in
`~/.kanban/preferences.yaml`, answer `y` at the autonomy prompt in
`kanban init`, or pass `--autonomy auto` to `kanban roles assign`. The launcher
then appends the adapter's bypass flags, declared as `task_command.auto_args`
in the adapter YAML, so the agent never pauses to ask. For example
`claude --permission-mode bypassPermissions`, `agy --dangerously-skip-permissions`,
`codex --dangerously-bypass-approvals-and-sandbox`, `opencode --auto` and
`aider --yes-always`. An adapter that declares no `auto_args` (Droid, Goose)
gets no extra flags in auto mode; Goose takes its approval mode from `GOOSE_MODE`.

A per-task worktree isolates the task's repository files from your checkout; it
does **not** sandbox the agent from the rest of your machine, your credentials
or the network. Auto mode grants the CLI everything your OS account can do.
The activity log records the launched command and session, and a verified
`STATUS.md` can supply a handoff summary. Critical review and approval records
can still be created through the REST and MCP surfaces when an agent or human
needs an explicit audit gate. A typo in `autonomy` falls back to supervised.

For interactive terminals, the supervisor checks the prompt again before
sending a decision. Notes stay in the approval record. Acknowledgement means the
prompt cleared after a reply, which cannot prove the command succeeded. If a
write is uncertain or the same prompt remains after 20 seconds, check the
terminal before responding to the new request. New requests wait while you
review the current one; resolving it opens the next. A standing role waits for a
single matching active session to avoid guessing across projects.

## Auditing what agents did

Every agent start is written to an append-only activity log with the resolved
command line, the workspace and branch, and the autonomy the session ran under.
When an agent does something surprising, that record tells you what actually
executed.

```bash
kanban audit                        # recent activity, oldest first
kanban audit --task 42              # one task's trail
kanban audit --auto                 # only sessions that ran with approvals off
kanban audit --commands             # only entries that recorded a command
kanban audit --since 24 --json      # last 24h, machine readable
```

`kanban audit` reads the database directly, so it works while the server is
stopped. The same data is available over HTTP at `GET /agents/activity`
(filters: `agent_id`, `project_id`, `task_id`, `session_id`, `activity_type`,
`has_command`, `limit`), which requires the Kanban token like every other API
route.

### Logs and terminal transcripts

Open **Logs** at `/ui/logs` to search activity, task history, approval requests
and resolutions, decisions, checkpoints and server diagnostics. Pause live
updates to inspect older events. Export NDJSON includes every matching event.
Use **Terminal transcripts** to download compressed text from new managed tmux
and PTY runs; only the session filter applies to these downloads. Earlier runs
keep whatever history was already recorded.

Transcripts live under `<data home>/transcripts` (normally
`~/.kanban/transcripts`, or `$KANBAN_DATA_HOME/transcripts`; see
[configuration](configuration.md#where-things-live)). Set these environment
variables before starting Kanban:

| Setting | Default | Effect |
| --- | --- | --- |
| `KANBAN_TRANSCRIPTS` | 1 | Set to 0 to disable new transcript files |
| `KANBAN_LOG_RETENTION_DAYS` | 0 | Positive days expire server events and agent activity, including CLI audit entries |
| `KANBAN_TRANSCRIPT_RETENTION_DAYS` | 0 | Positive days expire transcript files by last modification |

Zero days keeps history indefinitely. Cleanup runs at startup and hourly. Task
logs, approval records, decisions and checkpoints are independent of this
cleanup. Common credentials are masked in the viewer, exports, new server
events and transcripts. Redaction is best effort: treat files and downloads as
sensitive. Existing database records are unchanged by masking.

Check `GET /logs/runtime` as a human operator for worker activity, queue depth,
notification status and event loop lag. See the
[concurrency and recovery guide](../ARCHITECTURE.md#concurrency-and-recovery)
for worker limits and fallback intervals.

## UI and token security

The server binds to loopback and authenticates every non-page request with a
per-instance token (`~/.kanban/token`, owner-only `0600`). Browser pages receive
the token as an `HttpOnly`, `SameSite=strict` cookie; mutations authenticated by
that cookie must also send the `X-CSRF-Token` header embedded in each page
(wired automatically by a `fetch` wrapper in `base.html`). CLI and supervisor
processes use the `X-Kanban-Token` header, which does not need the CSRF token.
Requests with a non-loopback `Host` header are rejected before routing (a
DNS-rebinding defense); extend the list with `KANBAN_ALLOWED_HOSTS` if you
deliberately serve a LAN hostname.

## Identity and MCP

- The human who runs the install is the caller of every request by default.
  There is no login, no user accounts and no multi-user mode.
- An agent process calling HTTP may send `X-Entity-ID` so its actions are
  attributed to it.
- Roles are labels that route work to an agent. They are not permission levels;
  the per-instance token is the only gate. One rule remains: an agent cannot
  approve its own approval request or its own diff review.

CLI agents connect through the MCP server, `kanban-mcp`, using local process
identity:

```bash
KANBAN_AGENT_NAME=codex KANBAN_AGENT_ROLE=worker kanban-mcp
```

`KANBAN_AGENT_NAME` must match an adapter entity loaded from `~/.kanban/agents/`.
Task agents are shown a short tool list (read the task, comment, report status,
request approval, move the task, request a diff review); the orchestrator also
gets the planning and assignment tools. Set `KANBAN_MCP_TOOLS=all` to list every
tool; unlisted tools remain callable.
