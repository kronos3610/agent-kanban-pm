# Contributing

Thanks for helping improve Agent Kanban PM.

1. Open an issue for substantial behavioral or schema changes.
2. Create a focused branch from `main`.
3. Install development dependencies with `pip install -e ".[dev]"`.
4. Set up [PostgreSQL](README.md#set-up-postgresql). Set `KANBAN_TEST_DATABASE_URL`
   to a test database with schema creation privileges and run
   `pytest --timeout=60 --timeout-method=thread`.
5. Run `pre-commit install` once. Every commit then runs Ruff (lint and
   format), whitespace and file checks, the lockfile check and a JavaScript
   syntax check. Run them by hand with `pre-commit run --all-files`, or only
   Ruff with `ruff check src tests && ruff format --check src tests`.
   Every Ruff rule is on; `[tool.ruff.lint]` in `pyproject.toml` lists the
   rules that are off and why. Prefer fixing a finding to adding `# noqa`.
6. Build with `python -m build` and validate with `twine check dist/*` for
   packaging or release-related changes.
7. Open a pull request explaining behavior, tests, compatibility, and migration
   impact.

Preserve the local-first, single-operator security boundary. New subprocess
work must not block the asyncio event loop or run while a database transaction
is held. Schema changes must include an idempotent upgrade test from an older
database.


## Changing the database schema

The schema is versioned with Alembic. A model change needs a revision:

```bash
uv run alembic revision --autogenerate -m "describe the change"
```

Review the generated file in `src/agent_kanban_pm/db_migrations/versions/`
and run the PostgreSQL tests in `tests/test_postgresql.py`. New installations
create tables from the models and stamp the Alembic head. Test upgrades from
the previous revision separately. Preserve the frozen pre-Alembic upgrade
chain in `db_migrations/legacy.py` for the SQLite importer. Its regression
tests live in `tests/test_db_upgrade.py`.
