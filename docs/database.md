# Database

Agent Kanban PM stores its state in **SQLite** by default: no server to
install, nothing to configure. **PostgreSQL** is an opt-in for people who
already run it or want the database off the local disk. Both are supported by
the same models, migrations and tests.

## SQLite (default)

`kanban` prints where it stores data on start (`Database: SQLite (…)`). The
default file is:

```
<data home>/instances/<instance-id>/kanban.db
```

- The **data home** is `$KANBAN_DATA_HOME`, else `$XDG_DATA_HOME/agent-kanban-pm`
  if `XDG_DATA_HOME` is set, else `~/.kanban`.
- The **instance id** is the name of the project root (the Git repository root
  of the folder you started `kanban` in, otherwise the folder itself; shortened
  to 16 characters) plus four hex digits hashed from its full path, for example
  `my-app-3f9a`. **Each folder you start `kanban` from therefore has its own
  board.** If the board looks empty, check that you started it from the same
  folder; or pin the location with `DATABASE_URL`, or the id with
  `KANBAN_INSTANCE_ID`. `KANBAN_PROJECT_ROOT` overrides the folder.
- A `kanban.db` that already exists in the working directory is still used (and
  `KANBAN_DEV=1` forces `./kanban.db`), so databases created by older releases
  keep working in place.
- `DATABASE_URL=sqlite:///path/to/kanban.db` chooses any file. It must name a
  file; an in-memory database would be empty on every connection.

The database runs in WAL mode, so you will see `kanban.db-wal`, `kanban.db-shm`
and `kanban.db.init.lock` beside it. The server, the CLI and MCP processes can
use it at the same time; schema setup is serialized with a file lock. The schema
is created, or upgraded in place (including databases written by earlier
releases), when the server starts. If an upgrade has to remove orphaned rows
left by an old release, it first writes `kanban.pre-orphan-purge-<time>.db`
beside the database.

### Backups

Stop the server and copy the three `kanban.db*` files, or take a consistent copy
while it runs:

```bash
sqlite3 /path/to/kanban.db ".backup '/path/to/backup.db'"
```

Copying only `kanban.db` while the server is writing can miss recent changes.
Back up `<data home>/transcripts` separately: transcripts are files, not
database rows. Worktrees under `~/.kanban/worktrees` hold uncommitted agent work.

## PostgreSQL (opt-in)

Install the driver and point `DATABASE_URL` at an **empty** database that you own
and that may create tables and types. Use a dedicated database per running
instance (and a separate URL for concurrent worktrees).

```bash
pip install "agent-kanban-pm[postgres]"      # or run with: uvx --from "agent-kanban-pm[postgres]" agent-kanban-pm
createdb kanban                              # once, with a local PostgreSQL installation
export DATABASE_URL="postgresql:///kanban"   # your OS account over the local socket
kanban
```

Use the same `DATABASE_URL` for the server, the CLI and MCP; put it in your shell
or in a private, untracked `.env` in the launch directory. Both `postgresql://`
and `postgres://` URLs are accepted. Without the driver, or with an unreachable
server, `kanban` stops with one line that says so and how to go back to SQLite
(unset `DATABASE_URL`).

### With Docker Compose

From a source checkout, the bundled [Compose service](../compose.yaml) runs
PostgreSQL bound to loopback. Generate a password once and keep it privately for
the life of the volume:

```bash
export POSTGRES_PASSWORD="$(openssl rand -hex 24)"
export DATABASE_URL="postgresql://kanban:${POSTGRES_PASSWORD}@127.0.0.1:55432/kanban"
docker compose up -d --wait postgres
```

`docker compose down` retains the database volume. The port is `KANBAN_PG_PORT`
(default 55432).

## Moving a SQLite board to PostgreSQL

Stop the server and any other writers first, and keep the SQLite file; the
importer never modifies it. **Import before starting the server on PostgreSQL**,
because starting it creates tables in an empty schema and the importer refuses a
populated destination.

```bash
pip install "agent-kanban-pm[postgres]"
export DATABASE_URL="postgresql://user:password@localhost/kanban"   # the empty target
kanban-import-sqlite --dry-run /path/to/kanban.db    # verify everything, then roll back
kanban-import-sqlite /path/to/kanban.db
kanban
```

The importer opens the source read-only, upgrades a temporary snapshot of it,
copies application rows, restores task relationships and ID sequences, and
checks row counts. A dry run rolls back all PostgreSQL changes. Snapshots from
before schema versioning get the historical orphan cleanup rules. Check the
board, approvals and usage before resuming work.

To roll back before any new writes, stop the server, unset `DATABASE_URL` and
start again against the original SQLite file. After new writes, preserve the
PostgreSQL data first. There is no automatic reverse migration.

PostgreSQL data is not in the data home: back it up with `pg_dump`, and back up
`<data home>/transcripts` as above. Some agent CLIs keep their own usage in local
SQLite files, which the [telemetry collectors](telemetry-api.md#what-each-cli-reports-locally)
open read-only; that is separate from the board's database.

## Schema changes

The schema is versioned with Alembic. Contributors: see
[development](development.md#changing-the-database-schema).
