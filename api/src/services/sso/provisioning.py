"""Account resolution shared by the SAML and OIDC sign-in flows.

SECURITY: an IdP is configured by a tenant admin, so its assertions are only
trusted for that tenant. Just-in-time provisioning may create a brand-new
account, but must never attach an existing account (which may belong to other
tenants, or be a platform admin) to the IdP's tenant — otherwise any tenant
admin could assert someone else's email and receive that person's session.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

NOT_A_MEMBER_MESSAGE = (
    "An account with this email already exists but is not a member of this workspace. "
    "Ask a workspace admin to invite you, then sign in with SSO again."
)


async def resolve_sso_account(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    email: str,
    name: str,
    *,
    jit: bool,
    provider: str,
):
    """Return the account allowed to sign in to ``tenant_id`` for ``email``.

    - An existing account may sign in only if it is already a member of the tenant.
    - A missing account is created (and joined to the tenant) only when JIT is enabled.

    Raises:
        ValueError: with a user-facing message when sign-in must be refused.
    """
    from sqlalchemy import func

    from src.models.tenant import Account, AccountRole, AccountStatus, TenantAccountJoin

    email = email.lower().strip()
    # Case-insensitive, so a differently-cased existing address is never duplicated by JIT
    result = await db.execute(
        select(Account).where(func.lower(Account.email) == email).order_by(Account.created_at).limit(1)
    )
    account = result.scalar_one_or_none()

    if account is None:
        if not jit:
            raise ValueError(f"Account {email!r} not found and auto-provisioning is disabled for this tenant")
        account = Account(
            name=name,
            email=email,
            password_hash="",  # No password for SSO-only accounts
            status=AccountStatus.ACTIVE,
        )
        db.add(account)
        await db.flush()
        db.add(TenantAccountJoin(tenant_id=tenant_id, account_id=account.id, role=AccountRole.NORMAL))
        await db.flush()
        logger.info("%s JIT: created account %s in tenant %s", provider, account.id, tenant_id)
        return account

    result = await db.execute(
        select(TenantAccountJoin).where(
            TenantAccountJoin.account_id == account.id,
            TenantAccountJoin.tenant_id == tenant_id,
        )
    )
    if result.scalar_one_or_none() is None:
        if not jit:
            raise ValueError(f"Account {email!r} is not a member of this tenant and auto-provisioning is disabled")
        logger.warning(
            "%s SSO: refused sign-in of existing account %s into tenant %s (not a member)",
            provider,
            account.id,
            tenant_id,
        )
        raise ValueError(NOT_A_MEMBER_MESSAGE)

    return account
