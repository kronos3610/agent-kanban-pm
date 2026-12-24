# Agents, models and routing

An **adapter** is a YAML file that describes how to launch one agent CLI: its
command, how it takes a prompt and a model, which flags request automatic
approval, and which roles it can fill. Adding a tool needs no Python: drop a
file in `~/.kanban/agents/`.

## Bundled adapters

`kanban` copies the bundled set into `~/.kanban/agents/` on start (and
`kanban init` does too). A bundled adapter replaces your copy only when its
`version` field is newer, and the old file is kept as `*.yaml.bak-<version>`; a
local file with an equal or newer `version` is left alone, so bump the version
of an adapter you edit by hand.

| Adapter | Command | Status |
| --- | --- | --- |
| `claude` | `claude` | Supported |
| `codex` | `codex` | Supported |
| `opencode` | `opencode` | Supported |
| `cursor` | `cursor-agent` | Supported |
| `copilot` | `copilot` | Supported |
| `aider` | `aider` | Supported |
| `antigravity` | `agy` | Supported (Google's current CLI) |
| `qwen` | `qwen` | New: flags from the published reference, not yet run live |
| `goose` | `goose run` / `goose session` | New: as above; approvals follow `GOOSE_MODE` |
| `droid` | `droid` | New: as above; supervised only |

Kanban launches these CLIs; it does not install them or sign you in. Install
each according to its provider's instructions and **sign in once in a normal
terminal** before you start a task. If a CLI exits asking you to log in, the
card says so and quotes its last output; sign in, then press **Retry**.
`kanban doctor` checks that the CLI is installed and launchable. It cannot see
whether you are signed in.

### First-run worker detection

When `kanban` starts and no `worker` role is assigned, it looks for the CLIs
above on `PATH` and assigns the first of these that is installed, in this
order: `claude`, `codex`, `opencode`, `cursor`, `copilot`, `qwen`, `goose`,
`droid`, `aider`, `antigravity`. Any other installed adapter follows
alphabetically, and a CLI whose adapter is marked deprecated is never offered.
It adds only the missing `worker` assignment: an existing assignment is never
changed, and no orchestrator is created. With no CLI found, the board still
starts and says how to fix that. Change the worker at any time on **Agents &
roles**, with `kanban roles assign worker <agent>`, or with `kanban init`.

### Writing your own adapter

Copy a bundled file from `~/.kanban/agents/` and change `name`, `display_name`,
`invoke.command`, `task_command.args` (the argument template; `{prompt}` and
`{workspace}` are filled in), `task_command.auto_args` (the bypass flags used
only when a role's `autonomy` is `auto`), `models` and `roles`. Run
`kanban doctor` afterwards: it warns when an argument template passes a flag
the CLI's `--help` no longer lists. A CLI with no adapter can still fill a role
with `kanban roles assign <role> <name> --command <cli>`.

### Gemini CLI is retired

Google shut Gemini CLI down for consumer accounts on 2026-06-18 and replaced it
with **Antigravity CLI** (`agy`). The `gemini` adapter has been removed; if a
role still names it, reassign that role:

```bash
kanban roles assign worker antigravity --mode headless
```

`agy --print` writes nothing when its stdout is a pipe, so the orchestrator chat
runs it on a pseudo-terminal (`chat_designer.requires_tty: true` in the
adapter). Task sessions are unaffected, since they run under tmux or a PTY.

## Choosing models

Open **Agents & roles → Configure CLI models**, select a tool, and enter one
custom model ID per line. Save the list, then open **Configure roles** to pin a
model for a role. **CLI default** lets the CLI choose the model. You can
configure tools before installing them or running a first session.

Codex and Claude read local model caches. Antigravity and OpenCode use
`agy models` and `opencode models` with a 60-second cache. Other tools use
adapter declarations and the IDs you enter. Availability depends on the
provider account; the catalog never tests a model by sending a prompt.

The authenticated CLI endpoints work without an agent ID. To replace the custom
list for Claude, send this to `PUT /clis/claude/models`; send
`{"custom_models":[]}` to clear it:

```json
{"custom_models": ["sonnet", "opus"]}
```

When no native flag is known, include `"model_flag":"--model"` or
`"model_flag":"-m"` only if the CLI supports that argument. The flag and custom
list are replaced together. This applies to future launches; a catalog update
never rewrites an existing role assignment. The CLI catalog's `models` includes
the default option; on the usage and agent model endpoints, `models` means
observed IDs and `available_models` lists named options separately.

## Token dashboard

The project Activity workbench has a **Usage** tab with per-agent input,
output, reasoning, cache, cost and account-quota headroom. Agents or local
collectors report cumulative counters to `POST /agents/sessions/{id}/usage` and
account quota to `POST /agents/quota`; repeat reports update the same ledger
row instead of double-counting it. Usage and quota endpoints never store prompts
or response content. The endpoints are listed in the [telemetry API](telemetry-api.md).

Dashboard and workbench cards list **Observed** model IDs from session
telemetry, including switches during a run. **CLI default** comes from readable
local CLI settings at refresh time. **Configured** and **Requested** reflect role
choices and session requests. These settings never substitute for an observed
model when calculating cost. A CLI that reports no model and has no readable
preference shows "Model unreported".

Collectors check running sessions about every 30 seconds, retry shortly after
exit and scan up to 30 missed sessions on startup. The dashboard shows coverage.
New managed Codex jobs carry a public correlation ID in the prompt; Claude jobs
use a session UUID. Workspace and time matches are approximate, and ambiguous
matches stay unavailable. A repeated external ID is updated in place. When
several sources describe a session, explicit token reports take precedence.
Among local observations, exact attribution wins, followed by database,
transcript and terminal sources. Include cache tokens in input and reasoning
tokens in output. Use one stable external ID per component, or the default
`session` for an overall total.

## Fallback routing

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
it remains selected: missing telemetry never causes a silent switch. Routing
decisions are written to the task log and the orchestration decision trail.
Usage accounting, quota-aware routing and cross-CLI task continuation are
planned in [plans/usage-routing.md](plans/usage-routing.md).
