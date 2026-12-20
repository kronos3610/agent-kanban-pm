"""Isolate test processes in random schemas, never use the application DATABASE_URL."""

import os
import uuid

import psycopg
from sqlalchemy.engine import make_url

_admin = make_url(os.environ.get("KANBAN_TEST_DATABASE_URL", "postgresql:///postgres")).set(drivername="postgresql")
_schemas = []


def dsn(url):
    return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False).replace("+", "%20")


def isolated_url():
    schema = "kanban_test_" + uuid.uuid4().hex
    with psycopg.connect(dsn(_admin)) as conn:
        conn.execute(psycopg.sql.SQL("CREATE SCHEMA {}").format(psycopg.sql.Identifier(schema)))
    _schemas.append(schema)
    return (
        _admin.set(drivername="postgresql+psycopg")
        .update_query_dict({"options": "-c search_path=" + schema})
        .render_as_string(hide_password=False)
    )


def cleanup():
    with psycopg.connect(dsn(_admin)) as conn:
        for schema in _schemas:
            conn.execute(psycopg.sql.SQL("DROP SCHEMA {} CASCADE").format(psycopg.sql.Identifier(schema)))
    _schemas.clear()
