# Agent Kanban PM

A local-first Kanban board that runs your coding-agent CLIs for you. Put a task
on a card, press **Start**, and the board launches Claude Code, Codex, OpenCode
or another CLI in its own Git worktree, streams its terminal output, and waits
for you to review the diff and accept it or send it back. Everything runs on
your machine: no account, hosted service or paid plan. MIT licensed.

[Website](https://kronos3610.github.io/agent-kanban-pm/) ·
[Getting started](https://kronos3610.github.io/agent-kanban-pm/getting-started/) ·
[PyPI](https://pypi.org/project/agent-kanban-pm/) ·
[Docs](docs/README.md) ·
[Changelog](CHANGELOG.md)

Status: `0.10.0` release candidate for local, single-user development. The
latest release published on PyPI is `0.9.0`; see the [changelog](CHANGELOG.md)
for what changed. It is a single-operator tool by design: one token guards the
local server, so do not expose it to an untrusted network.

## Quickstart

```bash
uvx agent-kanban-pm                  # nothing to install except uv
# or: pipx run agent-kanban-pm
# or: pip install agent-kanban-pm && kanban
```

<!-- Remove this note when 0.10.0 final is on PyPI. -->
> **Release candidate.** PyPI's newest *stable* release is still `0.9.0`, which
> has no `agent-kanban-pm` command. To run `0.10.0rc1`, add `--prerelease allow`
> to `uvx` (`pip install --pre`, `pipx run --pip-args=--pre`) once it is
> published there, or install from a checkout:
>
> ```bash
> git clone https://github.com/kronos3610/agent-kanban-pm.git
> cd agent-kanban-pm && pip install -e . && kanban
> ```

You need Python 3.11+, `git`, and **one agent CLI that is installed and signed
in**, for example [Claude Code](https://claude.com/claude-code). Kanban never
signs in for you: start the CLI once in an ordinary terminal and finish its
sign-in there. Linux and macOS are supported; on Windows use WSL. `tmux` is
optional (without it, agents run in a built-in pseudo-terminal), and `gh` is
only needed for GitHub pull-request sync.

On first run `kanban` does this for you, with no database server and no setup
wizard:

1. Looks for installed agent CLIs on your `PATH` (`claude`, `codex`, `opencode`,
   `cursor-agent`, `copilot`, `qwen`, `goose`, `droid`, `aider`, `agy`, in that
   order of preference) and, if no worker is set, assigns the best one as the
   `worker`. An assignment you already made is never changed.
2. Creates the SQLite database and starts the server (default port `8000`, the
   next free port if that is taken).
3. Waits for the server's `/health` check, then opens the board in your
   browser. On a headless Linux machine, or with `--no-browser` /
   `KANBAN_NO_BROWSER=1`, it only prints the URL.

Then, in the browser (`http://localhost:8000`):

1. **Create a project** and choose its folder. Type or paste the path; a Git
   repository works best.
2. The setup checklist shows your **worker**. Change it under **Agents & roles**
   if you want a different CLI.
3. **Add a task**: a title and what you want done.
4. Press **Start** on the card. Watch the live output on the card, then review.

## How it works

- **Cards are tasks.** Each card has a description, stage, activity feed and
  history. Move cards by drag and drop, the stage selector or the keyboard.
- **Start launches a session.** The assigned CLI runs in the background under
  `tmux` or a built-in PTY. Output is captured onto the card, so you can close
  the browser and come back.
- **One worktree per task.** In a Git project each task runs on its own branch
  (`kanban/task-<id>-<agent>`) in its own worktree under `~/.kanban/worktrees`,
  so parallel tasks do not overwrite each other. A folder that is not a Git
  repository is used directly, without isolation.
- **Review and accept.** When the agent hands off, the card moves to Review.
  Open its **Reviews** tab, read the diff, then **Accept and merge** or **Send
  back** with a note that goes to the agent.
- **Supervised by default.** The CLI keeps its approval prompts, and risky
  actions appear in the board's approval queue (the bell). Auto mode, which
  never asks, is an explicit per-role opt-in.

## Strict workflow and optional roles

The board is **plain by default**: you move cards freely, and only the worker is
needed. Six more roles (`orchestrator`, `ui`, `architecture`, `test`,
`diff_review`, `git_pr`) are optional labels for routing work to other agents;
they live under **Agents & roles → Advanced** and can stay empty.

**Strict workflow** is an opt-in for teams that want gates: stages then require
their outputs (plan, acceptance criteria, test plan, review evidence), moves
into some stages are limited to a human or the orchestrator, and a human who
overrides a gate must give a reason. Turn it on with any one of:

```yaml
# ~/.kanban/preferences.yaml
workflow:
  strict: true
```

the **Strict workflow** switch in **Agents & roles → Advanced**, or the
environment variable `KANBAN_STRICT_WORKFLOW=1` (which wins over the file; `0`
forces it off). Details: [configuration](docs/configuration.md#strict-workflow).

## Database

Data lives in **SQLite**, with nothing to set up. The default file is
`<data home>/instances/<instance-id>/kanban.db`; the data home is `~/.kanban`
(or `$KANBAN_DATA_HOME`). The instance id comes from the folder you start
`kanban` in (its Git repository root, otherwise the folder itself), so run it
from the same place each time, or pin the file with `DATABASE_URL`. A
`kanban.db` already present in the working directory is still used.

PostgreSQL is optional:

```bash
pip install "agent-kanban-pm[postgres]"
export DATABASE_URL="postgresql://user:password@localhost/kanban"   # an empty database
kanban
```

To move an existing SQLite board into PostgreSQL, use `kanban-import-sqlite`
before starting the server. Steps, backups and Docker Compose:
[docs/database.md](docs/database.md).

## Troubleshooting

- **"`claude` is not signed in…" on the card.** The CLI exited asking you to
  log in. Open a terminal, run that CLI once, finish its sign-in, then press
  **Retry** on the card. The card shows the CLI's own last output.
- **Check your setup:** `kanban doctor` verifies `git`, `tmux` and that each
  assigned CLI is on `PATH` and starts with the flags the adapter passes. It
  never sends a prompt and cannot tell whether you are signed in.
- **"No supported agent CLI was found".** Install one of the CLIs above (or run
  `kanban agents discover`), then restart `kanban`, or assign one later under
  **Agents & roles**. `kanban init` is an optional wizard for the same choice.
- **Port in use.** `kanban` takes the next free port and prints the URL. Force
  one with `kanban --port 8123` or `KANBAN_PORT=8123`.
- **Database errors** print one line saying what to fix (a missing PostgreSQL
  driver, an unreachable server, a locked or unwritable SQLite file).
- **The board looks empty.** The default database belongs to the folder you
  started `kanban` in. Start it from the same folder, or set `DATABASE_URL`.
- **Logs.** Server output appears in the terminal running `kanban`. The board's
  **Logs** page (`/ui/logs`) searches activity, approvals and server events and
  exports them. Terminal transcripts are gzip text under
  `<data home>/transcripts`; `kanban audit` lists what each agent ran.

## Documentation

[docs/README.md](docs/README.md) is the index. The main pages:
[using the board](docs/using-the-board.md) ·
[CLI reference](docs/cli.md) ·
[configuration and environment variables](docs/configuration.md) ·
[agent adapters, models and routing](docs/agents.md) ·
[database](docs/database.md) ·
[stage handoff protocol](docs/handoff-protocol.md) ·
[security and audit](docs/security-and-audit.md) ·
[telemetry API](docs/telemetry-api.md) ·
[development](docs/development.md) ·
[architecture](ARCHITECTURE.md).

## Development

`pip install -e ".[dev]"` then `pytest` runs the suite on SQLite with no
database server. See [docs/development.md](docs/development.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Release maintainers should also follow
[RELEASING.md](RELEASING.md).

## Security

See [SECURITY.md](SECURITY.md) for the supported threat model and private
vulnerability reporting.

## License

MIT
