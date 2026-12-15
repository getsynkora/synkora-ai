"""Agent API keys: record the account that created (or last regenerated) each key.

Lets a member's keys be switched off when the member is removed from the tenant. Keys that exist before this
migration keep a null creator and are not affected by later removals.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261215_0001"
down_revision = "20261204_0001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "agent_api_keys",
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="Account that created or last regenerated the key; its keys are revoked when it leaves the tenant",
        ),
    )
    op.create_foreign_key(
        "agent_api_keys_created_by_fkey",
        "agent_api_keys",
        "accounts",
        ["created_by"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_agent_api_keys_created_by", "agent_api_keys", ["created_by"])


def downgrade():
    op.drop_index("ix_agent_api_keys_created_by", table_name="agent_api_keys")
    op.drop_constraint("agent_api_keys_created_by_fkey", "agent_api_keys", type_="foreignkey")
    op.drop_column("agent_api_keys", "created_by")
