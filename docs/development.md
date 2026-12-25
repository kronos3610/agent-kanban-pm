# Development

```bash
git clone https://github.com/kronos3610/agent-kanban-pm.git
cd agent-kanban-pm
pip install -e ".[dev]"
kanban                     # run the board from your checkout
```

(`uv sync --locked` and `uv run kanban` work too.) Also see
[CONTRIBUTING.md](../CONTRIBUTING.md) and the [architecture](../ARCHITECTURE.md).

## Tests

The suite runs on **SQLite** by default, with no database server: every test
process gets throwaway database files in a temporary directory, and the suite
ignores your application `DATABASE_URL`. A few tests exercise a clean install
from `kanban` to a running agent (`tests/test_first_run.py`), with a fake agent
CLI and no overrides.

```bash
pytest --timeout=60 --timeout-method=thread
```

PostgreSQL-only behaviour (`LISTEN`/`NOTIFY`, advisory locks, the SQLite importer)
runs when you select that backend. The tests then create and remove random
schemas in `KANBAN_TEST_DATABASE_URL` (default `postgresql:///postgres`), so use
a database where your account may create schemas:

```bash
pip install -e ".[dev,postgres]"
KANBAN_TEST_BACKEND=postgresql KANBAN_TEST_DATABASE_URL=postgresql:///postgres pytest
```

For the Compose service from [database](database.md#with-docker-compose), use its
separate `postgres` database with the same credentials, for example
`postgresql://kanban:$POSTGRES_PASSWORD@127.0.0.1:55432/postgres`. Tests that
need PostgreSQL are skipped on SQLite.

The test session sets `KANBAN_STRICT_WORKFLOW=1` because most workflow-gate tests
exercise strict mode; tests of the plain default set it to `0` explicitly.

Quality checks:

```bash
ruff check src tests && ruff format --check src tests
pre-commit install            # once: run the checks on every commit
python -m build
twine check dist/*
```

Browser regressions are an optional extra. They start an isolated local server
and cover drag-and-drop, keyboard movement, task editing, detailed error toasts,
dialog focus, approval resolution, board layout preferences, renamed stages and
the role editor in Chromium:

```bash
pip install -e ".[dev,e2e]"
python -m playwright install chromium
pytest tests/e2e
```

## Code layout

Task creation and lifecycle updates shared by REST, the browser UI and MCP belong
in `agent_kanban_pm/services/tasks.py`. Routers keep only transport concerns such
as authentication, response formatting, commits and event publication, so stage
and parent validation and transition rules stay consistent across every
interface.

Board behaviour and styling live in `data/static/js/board/*.js` (classic scripts
loaded in order), `data/static/js/role-settings.js` and
`data/static/css/board.css`; the shared application polish layer is
`data/static/css/app-polish.css`, and `kanban_board.html` holds markup only.

Package data is served from `agent_kanban_pm/data/`; the historical root-level
`agents/`, `mcp_configs/`, `static/` and `templates/` folders are not part of the
packaged runtime.

## Changing the database schema

The schema is versioned with Alembic. A model change needs a revision:

```bash
uv run alembic revision --autogenerate -m "describe the change"
```

Review the generated file in `src/agent_kanban_pm/db_migrations/versions/` and
run the tests on both backends (`KANBAN_TEST_BACKEND=postgresql` for the second).
New databases are created from the models and stamped at the Alembic head;
existing ones are upgraded in place when the server starts. Test upgrades from
the previous revision separately. Preserve the frozen pre-Alembic upgrade chain
in `db_migrations/legacy.py`, which SQLite databases from before Alembic and the
SQLite-to-PostgreSQL importer rely on; its regression tests live in
`tests/test_db_upgrade.py`.

## Plans

Design notes for planned work live in [plans/](plans/):
[usage-routing.md](plans/usage-routing.md) covers usage accounting, quota-aware
model routing and cross-CLI task continuation.
