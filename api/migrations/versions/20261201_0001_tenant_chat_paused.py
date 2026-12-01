"""Workspaces whose integrating platform switched AI chat off (tenants.chat_paused)."""

import sqlalchemy as sa
from alembic import op

revision = "20261201_0001"
down_revision = "20261129_0001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "tenants",
        sa.Column(
            "chat_paused",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
            comment="AI chat switched off through the API: every chat in the workspace is refused until resumed",
        ),
    )


def downgrade():
    op.drop_column("tenants", "chat_paused")
