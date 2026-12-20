"""Keep all observed model identifiers for sessions that switch models."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    if "observed_models" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("agent_sessions")}:
        op.add_column("agent_sessions", sa.Column("observed_models", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("agent_sessions", "observed_models")
