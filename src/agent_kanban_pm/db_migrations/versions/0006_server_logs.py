"""Persist structured server events, including on upgraded installations."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("server_logs"):
        op.create_table(
            "server_logs",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("severity", sa.String(12), nullable=False),
            sa.Column("logger", sa.String(200), nullable=False),
            sa.Column("message", sa.Text, nullable=False),
        )
        op.create_index("ix_server_logs_created_at", "server_logs", ["created_at"])


def downgrade():
    op.drop_table("server_logs")
