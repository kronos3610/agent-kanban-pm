"""Copy a SQLite Kanban database into an empty PostgreSQL schema.

Only needed to move to the optional PostgreSQL backend: SQLite is the default
storage and upgrades itself on start. Set DATABASE_URL to the PostgreSQL target
(``postgresql://user:password@host/dbname``), then run ``kanban-import-sqlite
path/to/kanban.db``. The source file is never modified.
"""

import argparse
import asyncio
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError

from agent_kanban_pm import db_migrations
from agent_kanban_pm.db_errors import DatabaseSetupError, describe_connection_error
from agent_kanban_pm.db_migrations import SCHEMA_LOCK
from agent_kanban_pm.db_migrations.sqlite_source import upgrade_snapshot
from agent_kanban_pm.models import Base


def _snapshot(source: Path, destination: Path):
    with closing(sqlite3.connect(source.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as original:
        tables = {r[0] for r in original.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"entities", "projects", "tasks"} <= tables:
            raise ValueError("Source is not a Kanban database")
        with closing(sqlite3.connect(destination)) as snapshot:
            original.backup(snapshot)
    asyncio.run(upgrade_snapshot(destination))


def _copy(source, target):
    target.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SCHEMA_LOCK})
    if inspect(target).get_table_names():
        raise ValueError("Destination must be empty. Import before starting Kanban.")
    target.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    Base.metadata.create_all(target)
    counts = {}
    parents = []
    # Read through SQLAlchemy to decode SQLite booleans, timestamps, JSON and enums.
    for table in Base.metadata.sorted_tables:
        count = 0
        for rows in source.execute(select(table)).mappings().partitions(500):
            batch = [dict(row) for row in rows]
            if table.name == "tasks":
                for row in batch:
                    if row["parent_task_id"] is not None:
                        parents.append({"task": row["id"], "parent": row["parent_task_id"]})
                        row["parent_task_id"] = None
            target.execute(table.insert(), batch)
            count += len(batch)
        if count != target.scalar(select(func.count()).select_from(table)):
            raise RuntimeError(f"Row count mismatch for {table.name}")
        counts[table.name] = count
        if "id" in table.c and count:
            maximum = target.scalar(select(func.max(table.c.id)))
            target.execute(
                text("SELECT setval(pg_get_serial_sequence(:name, 'id'), :value, true)"),
                {"name": table.name, "value": max(1, maximum)},
            )
    if parents:
        target.execute(text("UPDATE tasks SET parent_task_id=:parent WHERE id=:task"), parents)
    db_migrations.stamp(target)
    return counts


def import_sqlite(path: Path, url: str, *, dry_run=False):
    with tempfile.TemporaryDirectory(prefix="kanban-import-") as tmp:
        snapshot = Path(tmp) / "snapshot.db"
        _snapshot(path, snapshot)
        source = create_engine(URL.create("sqlite", database=str(snapshot)))
        target = create_engine(url, hide_parameters=True)
        try:
            with source.connect() as old, target.begin() as new:
                counts = _copy(old, new)
                if dry_run:
                    new.rollback()
                return counts
        finally:
            source.dispose()
            target.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", type=Path, help="SQLite Kanban database to copy from")
    parser.add_argument("--dry-run", action="store_true", help="Verify the entire import and roll back")
    args = parser.parse_args()
    try:
        from agent_kanban_pm.db import DATABASE_URL, IS_SQLITE
    except DatabaseSetupError as exc:
        parser.exit(1, f"{exc}\n")
    if IS_SQLITE:
        parser.exit(
            1,
            "Set DATABASE_URL to the empty PostgreSQL database to import into "
            "(postgresql://user:password@host/dbname). The default SQLite database needs no import.\n",
        )
    try:
        counts = import_sqlite(args.source, DATABASE_URL, dry_run=args.dry_run)
    except (OSError, ValueError, sqlite3.Error, SQLAlchemyError) as exc:
        hint = describe_connection_error(exc, DATABASE_URL)
        parser.exit(
            1,
            f"{hint or 'Import failed (' + type(exc).__name__ + '). Check source, PostgreSQL connection and empty target.'}\n",
        )
    action = "Verified and rolled back" if args.dry_run else "Imported"
    sys.stdout.write(f"{action} {sum(counts.values())} rows in {len(counts)} tables\n")


if __name__ == "__main__":
    main()
