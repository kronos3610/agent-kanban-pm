"""Add integrity unique indexes and missing foreign-key lookup indexes.

Revision ID: 0003
Revises: 0002
"""

from alembic import op
from sqlalchemy import text

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "sqlite":
        conn.execute(
            text(
                "DELETE FROM task_assignments "
                "WHERE rowid NOT IN ("
                "SELECT MIN(rowid) FROM task_assignments GROUP BY task_id, entity_id"
                ")"
            )
        )
        conn.execute(
            text(
                "DELETE FROM stage_policies "
                "WHERE id NOT IN ("
                "SELECT MIN(id) FROM stage_policies GROUP BY project_id, stage_id"
                ")"
            )
        )

    op.create_index(
        "uq_task_assignments_task_entity",
        "task_assignments",
        ["task_id", "entity_id"],
        unique=True,
        if_not_exists=True,
    )
    op.create_index(
        "uq_stage_policies_project_stage",
        "stage_policies",
        ["project_id", "stage_id"],
        unique=True,
        if_not_exists=True,
    )
    op.create_index(
        "ix_agent_sessions_source_session_id",
        "agent_sessions",
        ["source_session_id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_launch_requests_task_id",
        "launch_requests",
        ["task_id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_launch_requests_agent_id",
        "launch_requests",
        ["agent_id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_launch_requests_session_id",
        "launch_requests",
        ["session_id"],
        unique=False,
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_launch_requests_session_id", table_name="launch_requests", if_exists=True)
    op.drop_index("ix_launch_requests_agent_id", table_name="launch_requests", if_exists=True)
    op.drop_index("ix_launch_requests_task_id", table_name="launch_requests", if_exists=True)
    op.drop_index("ix_agent_sessions_source_session_id", table_name="agent_sessions", if_exists=True)
    op.drop_index("uq_stage_policies_project_stage", table_name="stage_policies", if_exists=True)
    op.drop_index("uq_task_assignments_task_entity", table_name="task_assignments", if_exists=True)
