"""Chat protection: people blocked from chatting with an assistant.

A block is by one of the ways a chat knows the person (user id, phone number, ...), is made by an operator or
automatically after repeated message-limit hits, and stays as a record after it ends.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261221_0001"
down_revision = "20261215_0001"
branch_labels = None
depends_on = None


def upgrade():
    # The bot worker creates missing tables when it starts, and it can start on a new version before this runs
    inspector = sa.inspect(op.get_bind())
    if "chat_user_blocks" not in inspector.get_table_names():
        op.create_table(
            "chat_user_blocks",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column(
                "agent_id",
                postgresql.UUID(as_uuid=True),
                nullable=False,
                comment="Assistant the person may not chat with",
            ),
            sa.Column(
                "conversation_id",
                postgresql.UUID(as_uuid=True),
                nullable=True,
                comment="Conversation the block was made from",
            ),
            sa.Column(
                "subject_kind", sa.String(20), nullable=False, comment="user, phone, slack, telegram, teams or session"
            ),
            sa.Column(
                "subject_value",
                sa.String(255),
                nullable=False,
                comment="The id of that kind, as the chat channel gives it",
            ),
            sa.Column(
                "subject_key",
                sa.String(64),
                nullable=False,
                comment="Hash of kind and value; what a chat is checked by",
            ),
            sa.Column("display_name", sa.String(255), nullable=True),
            sa.Column(
                "reason",
                sa.String(20),
                nullable=False,
                comment="operator (blocked by a person) or rate_limit (automatic)",
            ),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column(
                "blocked_by",
                sa.String(255),
                nullable=True,
                comment="Account or API key that blocked; null when automatic",
            ),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True, comment="Null: until lifted"),
            sa.Column("lifted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("lifted_by", sa.String(255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    indexes = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("chat_user_blocks")}
    if "ix_chat_user_blocks_agent_subject" not in indexes:
        op.create_index("ix_chat_user_blocks_agent_subject", "chat_user_blocks", ["agent_id", "subject_key"])


def downgrade():
    op.drop_index("ix_chat_user_blocks_agent_subject", table_name="chat_user_blocks")
    op.drop_table("chat_user_blocks")
