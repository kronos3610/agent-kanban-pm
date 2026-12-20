"""Persist prompt occupancy and terminal delivery independently of human decisions."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {col["name"] for col in sa.inspect(op.get_bind()).get_columns("agent_approvals")}
    for name, kind in (
        ("prompt_slot", sa.String(255)),
        ("delivery_state", sa.String(32)),
        ("delivery_at", sa.DateTime()),
    ):
        if name not in columns:
            op.add_column("agent_approvals", sa.Column(name, kind, nullable=True))
    op.create_index(
        "uq_agent_approvals_prompt_slot", "agent_approvals", ["prompt_slot"], unique=True, if_not_exists=True
    )


def downgrade() -> None:
    op.drop_index("uq_agent_approvals_prompt_slot", table_name="agent_approvals")
    for name in ("delivery_at", "delivery_state", "prompt_slot"):
        op.drop_column("agent_approvals", name)
