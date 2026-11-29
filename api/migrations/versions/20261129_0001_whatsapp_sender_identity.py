"""WhatsApp bots: Meta app secret for webhook signatures, and verified sender identity through a linked widget."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261129_0001"
down_revision = "20261127_0001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "whatsapp_bots",
        sa.Column(
            "app_secret",
            sa.Text(),
            nullable=True,
            comment="Encrypted Meta app secret; when set, webhook calls must carry a valid signature",
        ),
    )
    op.add_column(
        "whatsapp_bots",
        sa.Column(
            "identity_widget_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="Widget whose identity secret verifies senders and signs their MCP tokens",
        ),
    )
    op.create_foreign_key(
        "fk_whatsapp_bots_identity_widget_id",
        "whatsapp_bots",
        "agent_widgets",
        ["identity_widget_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column(
        "whatsapp_bots",
        sa.Column(
            "identity_token_url",
            sa.String(500),
            nullable=True,
            comment="POST endpoint returning a sender's identity token for their phone",
        ),
    )
    op.add_column(
        "whatsapp_bots",
        sa.Column(
            "identity_token_headers",
            sa.Text(),
            nullable=True,
            comment="Encrypted JSON of headers for the identity token endpoint (e.g. X-Api-Key)",
        ),
    )


def downgrade():
    op.drop_column("whatsapp_bots", "identity_token_headers")
    op.drop_column("whatsapp_bots", "identity_token_url")
    op.drop_constraint("fk_whatsapp_bots_identity_widget_id", "whatsapp_bots", type_="foreignkey")
    op.drop_column("whatsapp_bots", "identity_widget_id")
    op.drop_column("whatsapp_bots", "app_secret")
