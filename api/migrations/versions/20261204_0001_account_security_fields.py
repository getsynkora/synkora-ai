"""Accounts: verified-email marker and two-step email change (pending_email + hashed token)."""

import sqlalchemy as sa
from alembic import op

revision = "20261204_0001"
down_revision = "20261202_0001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("accounts", sa.Column("email_verified_at", sa.String(50), nullable=True))
    op.add_column("accounts", sa.Column("pending_email", sa.String(255), nullable=True))
    op.add_column("accounts", sa.Column("pending_email_token", sa.String(255), nullable=True))
    op.add_column("accounts", sa.Column("pending_email_expires_at", sa.String(50), nullable=True))
    op.create_index("ix_accounts_pending_email", "accounts", ["pending_email"])
    op.create_index("ix_accounts_pending_email_token", "accounts", ["pending_email_token"])

    # Existing active password accounts went through the sign-up verification link, so their
    # address counts as verified. Accounts with an outstanding verification link, and accounts
    # without a password (social / SSO), stay unverified until they next prove the address.
    op.execute(
        """
        UPDATE accounts
        SET email_verified_at = to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"')
        WHERE status = 'ACTIVE'
          AND password_hash IS NOT NULL
          AND password_hash <> ''
          AND email_verification_token IS NULL
        """
    )


def downgrade():
    op.drop_index("ix_accounts_pending_email_token", table_name="accounts")
    op.drop_index("ix_accounts_pending_email", table_name="accounts")
    op.drop_column("accounts", "pending_email_expires_at")
    op.drop_column("accounts", "pending_email_token")
    op.drop_column("accounts", "pending_email")
    op.drop_column("accounts", "email_verified_at")
