"""Public agents are listed (home page, Browse) only once a platform admin approves them (agents.listing_approved)."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_0001"
down_revision = "20261201_0001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "agents",
        sa.Column(
            "listing_approved",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
            comment="A platform admin approved this public agent for the public listings (home page, Browse)",
        ),
    )


def downgrade():
    op.drop_column("agents", "listing_approved")
