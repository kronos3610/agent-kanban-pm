# Contributing

Thanks for helping improve Agent Kanban PM.

1. Open an issue for substantial behavioral or schema changes.
2. Create a focused branch from `main`.
3. Install development dependencies with `pip install -e ".[dev]"`.
4. Run `pytest --timeout=60 --timeout-method=thread`. The suite uses throwaway
   SQLite files by default, so no database server is needed. If you touch
   storage, locking or notification code, also run it against PostgreSQL:
   `pip install -e ".[dev,postgres]"`, then
   `KANBAN_TEST_BACKEND=postgresql KANBAN_TEST_DATABASE_URL=postgresql:///postgres pytest`
   (a database where you may create schemas). See [docs/development.md](docs/development.md).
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
and run the tests on both backends (SQLite by default, then
`KANBAN_TEST_BACKEND=postgresql`, including `tests/test_postgresql.py`). New
installations create tables from the models and stamp the Alembic head; existing
SQLite and PostgreSQL databases are upgraded when the server starts. Test
upgrades from the previous revision separately. Preserve the frozen pre-Alembic
upgrade chain in `db_migrations/legacy.py`, which upgrades old SQLite databases
and the SQLite importer's snapshot. Its regression tests live in
`tests/test_db_upgrade.py`.
