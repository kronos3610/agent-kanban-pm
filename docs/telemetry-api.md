# Telemetry API

Agents and local collectors report token usage and account quota to the board,
which keeps one ledger per session. The [token dashboard](agents.md#token-dashboard)
reads it. Reports never need to include prompts or responses, and the endpoints
never store them.

Use the existing Kanban instance authentication (the per-instance token in
`~/.kanban/token`, sent as `X-Kanban-Token`). Managed tasks receive
`KANBAN_USAGE_URL`, `KANBAN_AGENT_ID`, `KANBAN_SESSION_ID` and `KANBAN_API_BASE`
in their environment. Set `X-Entity-ID` to the agent ID when reporting. The run
token (`KANBAN_RUN_TOKEN`) is separate from API authentication. Never include
prompts, commands or credentials in a report.

| Endpoint | Purpose |
| --- | --- |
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

Usage totals and the stream accept `agent_id`, `project_id` and `task_id`
filters. Model discovery accepts project and task filters. Each new stream
starts with a snapshot; replace the previous snapshot on receipt. Dashboard and
project WebSockets signal `agent_usage_updated` after a write commits. Clients
refetch the ledger on that signal, on reconnect and periodically for
reconciliation.

## Reporting usage

For cumulative snapshots omit `mode` and `event_id`. Cumulative token counts
cannot decrease. Choose one reporting mode per session. Include `cost_usd` when
available; the server estimates supported model costs otherwise.

For a CLI hook that reports one provider request at a time, send a JSON body
like this to `KANBAN_USAGE_URL`, using the provider request ID as `event_id`:

```json
{"mode":"delta","event_id":"turn-42","model":"gpt-5.4","input_tokens":120,"cache_read_tokens":30,"output_tokens":25,"reasoning_tokens":5}
```

The example contributes 145 tokens. Replaying it returns the original row with
`changed: false`. Reusing that ID with different data returns HTTP 409.

## What each CLI reports locally

| CLI | Local telemetry |
| --- | --- |
| Codex, Claude | JSONL usage events. Codex also reports quota windows |
| Antigravity (`agy`) | Read-only conversation metadata and `agy usage --json`. The tightest reported bucket represents CLI-wide quota |
| OpenCode | Local session counters and reported cost |
| Copilot | Shutdown events with model metrics |
| Goose | Accumulated counters where available |
| Aider | Cumulative session cost where available |
| Cursor and other CLIs | Structured terminal result with usage, or an explicit session report |

## Pricing

The app keeps reported USD separate from estimates. The bundled
[price table](../src/agent_kanban_pm/runtime/pricing.py) uses standard
short-context text rates checked on 2026-12-20 against
[OpenAI](https://developers.openai.com/api/docs/pricing/),
[Anthropic](https://platform.claude.com/docs/en/about-claude/pricing),
[Gemini](https://ai.google.dev/gemini-api/docs/pricing) and
[Google Cloud](https://cloud.google.com/model-garden/pricing). The table is
local and updates with the code. Individual request telemetry can account for
supported long-context rates and one-hour Claude cache writes; session totals
alone use short-context rates and five-minute cache writes. Estimates exclude
subscriptions, discounts, premium tiers, media, tools and taxes. A session with
an unsupported model and no reported charge stays unpriced. A missing report
never implies free usage.
