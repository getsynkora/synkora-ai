"""
Session management service.

Handles user sessions, refresh tokens, and session tracking.
"""

import json
import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.models import Account
from src.services.auth_service import (
    MFA_SETUP_CLAIM,
    SSO_PINNED_SWITCH_MESSAGE,
    SSO_TENANT_CLAIM,
    AuthService,
    enforce_login_policies,
    select_login_tenant,
)
from src.services.security.token_blacklist import get_token_blacklist_service

logger = logging.getLogger(__name__)


class SessionService:
    """Service for managing user sessions."""

    @staticmethod
    async def create_session(
        db: AsyncSession,
        account: Account,
        tenant_id: uuid.UUID | None = None,
        family_id: str | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        sso_tenant_id: uuid.UUID | str | None = None,
        mfa_setup_required: bool = False,
    ) -> dict:
        """
        Create a new session for an account.

        Args:
            db: Async database session
            account: Account object
            tenant_id: Optional tenant ID for multi-tenancy
            family_id: Optional refresh token family ID for rotation
            ip_address: Optional client IP address for session metadata
            user_agent: Optional User-Agent string for session metadata
            sso_tenant_id: Set when the session was opened by that tenant's SAML/OIDC IdP.
                The session is then pinned to the tenant (no switching, no account-level actions).
            mfa_setup_required: The session may only be used to set up two-factor authentication.

        Returns:
            Dict with access_token, refresh_token, and expiry info
        """
        session_claims: dict = {}
        if sso_tenant_id:
            # SECURITY: an IdP is controlled by its tenant's admins, so it vouches for that tenant only
            session_claims[SSO_TENANT_CLAIM] = str(sso_tenant_id)
            tenant_id = uuid.UUID(str(sso_tenant_id))
        if mfa_setup_required:
            session_claims[MFA_SETUP_CLAIM] = True
            tenant_id = None

        # Get account's role in tenant if tenant_id provided
        role = None
        if tenant_id:
            from src.models import TenantAccountJoin

            stmt = select(TenantAccountJoin).filter_by(account_id=account.id, tenant_id=tenant_id)
            result = await db.execute(stmt)
            membership = result.scalar_one_or_none()
            if membership:
                role = membership.role

        # Get current token version for the account
        blacklist_service = get_token_blacklist_service()
        token_version = blacklist_service.get_account_token_version(account.id)

        # Generate new family_id if not provided (new login)
        if family_id is None:
            family_id = secrets.token_urlsafe(16)

        # Generate tokens with version and family
        access_token = AuthService.generate_access_token(
            account.id,
            tenant_id,
            role,
            token_version=token_version,
            auth_version=account.auth_version or 0,
            family_id=family_id,
            session_claims=session_claims,
        )
        refresh_token = AuthService.generate_refresh_token(
            account.id,
            family_id=family_id,
            token_version=token_version,
            auth_version=account.auth_version or 0,
            session_claims=session_claims,
        )

        # Store refresh token in family for rotation tracking.
        # Also persist session_created_at so refresh_session() can enforce
        # the absolute maximum session lifetime (JWT_MAX_SESSION_AGE_HOURS).
        refresh_token_hash = blacklist_service._hash_token(refresh_token)
        blacklist_service.store_refresh_token_family(account.id, family_id, refresh_token_hash)

        # Store session creation timestamp in Redis (keyed by family_id)
        _now_ts = datetime.now(UTC).timestamp()
        if not blacklist_service.store_session_created_at(account.id, family_id, _now_ts):
            raise ValueError("Session state could not be stored")

        # Store session metadata (ip, user-agent) so the sessions list endpoint
        # can surface per-device information without querying the DB.
        blacklist_service.store_session_metadata(
            account.id,
            family_id,
            ip_address=ip_address,
            user_agent=user_agent,
        )

        session_data = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "Bearer",
            "expires_in": settings.jwt_access_token_expires,
            "account_id": str(account.id),
            "tenant_id": str(tenant_id) if tenant_id else None,
        }
        if mfa_setup_required:
            session_data["mfa_setup_required"] = True
        return session_data

    @staticmethod
    async def refresh_session(
        db: AsyncSession,
        refresh_token: str,
        tenant_id: uuid.UUID | None = None,
        client_ip: str | None = None,
    ) -> dict:
        """
        Refresh a session using a refresh token with rotation.

        SECURITY: Implements refresh token rotation. Each refresh token can only
        be used once. If a token is reused, the entire family is invalidated
        (indicating potential token theft).

        Args:
            db: Async database session
            refresh_token: Refresh token string
            tenant_id: Optional tenant ID to preserve context (recommended)
            client_ip: Client IP, for the target workspace's IP allowlist

        The target workspace's login policies are re-evaluated on every refresh. An SSO-pinned
        session always stays in its IdP's workspace, whatever ``tenant_id`` asks for.

        Returns:
            Dict with new access_token and refresh_token

        Raises:
            ValueError: If refresh token is invalid, expired, or reused
            HTTPException: 403 when the workspace's login policies refuse the session
        """
        from fastapi import HTTPException

        blacklist_service = get_token_blacklist_service()

        try:
            # Check if token is blacklisted
            if blacklist_service.is_blacklisted(refresh_token):
                raise ValueError("Token has been revoked")

            # Decode refresh token
            payload = AuthService.decode_token(refresh_token)

            # Verify it's a refresh token
            if payload.get("type") != "refresh":
                raise ValueError("Invalid token type")

            # Get account
            account_id = uuid.UUID(payload["sub"])
            stmt = select(Account).filter_by(id=account_id)
            result = await db.execute(stmt)
            account = result.scalar_one_or_none()

            if not account or account.status != "ACTIVE":
                raise ValueError("Invalid or inactive account")

            AuthService.validate_account_auth_version(payload, account)

            # SECURITY: Validate token version
            token_version = payload.get("ver", 0)
            current_version = blacklist_service.get_account_token_version(account_id)
            if token_version < current_version:
                logger.warning(f"Stale token version for account {account_id}")
                raise ValueError("Token has been revoked")

            # SECURITY: Validate refresh token family (rotation check)
            family_id = payload.get("fid")
            if not family_id:
                raise ValueError("Refresh token family is missing; please log in again")
            if family_id:
                refresh_token_hash = blacklist_service._hash_token(refresh_token)
                if not blacklist_service.validate_refresh_token_family(account_id, family_id, refresh_token_hash):
                    # Token reuse detected - potential theft!
                    # Invalidate the entire family
                    logger.warning(
                        f"SECURITY: Refresh token reuse detected for account {account_id}, "
                        f"family {family_id}. Invalidating family."
                    )
                    blacklist_service.invalidate_refresh_token_family(account_id, family_id)
                    raise ValueError("Refresh token reuse detected. Please log in again.")

                # SECURITY: Enforce absolute maximum session lifetime.
                # Even with a valid refresh token, a session that started more than
                # JWT_MAX_SESSION_AGE_HOURS ago must require re-login.
                session_created_at_ts = blacklist_service.get_session_created_at(account_id, family_id)
                if session_created_at_ts is None:
                    raise ValueError("Session lifetime state is missing; please log in again")
                if session_created_at_ts is not None:
                    max_age_hours = settings.jwt_max_session_age_hours
                    session_age = datetime.now(UTC) - datetime.fromtimestamp(session_created_at_ts, tz=UTC)
                    if session_age > timedelta(hours=max_age_hours):
                        logger.warning(
                            f"SECURITY: Session age {session_age} exceeds max allowed "
                            f"{max_age_hours}h for account {account_id}. Forcing re-login."
                        )
                        blacklist_service.invalidate_refresh_token_family(account_id, family_id)
                        raise ValueError(
                            f"Session has exceeded the maximum lifetime of {max_age_hours} hours. Please log in again."
                        )

            from src.models import TenantAccountJoin

            sso_tenant_id = payload.get(SSO_TENANT_CLAIM)
            mfa_setup_required = False
            if sso_tenant_id:
                # SECURITY: a session opened by a tenant's IdP never leaves that tenant
                tenant_id = uuid.UUID(sso_tenant_id)
                stmt = select(TenantAccountJoin.id).filter_by(account_id=account_id, tenant_id=tenant_id)
                result = await db.execute(stmt)
                if result.scalar_one_or_none() is None:
                    raise ValueError("You are no longer a member of this workspace. Please log in again.")
                await enforce_login_policies(db, account, client_ip, tenant_id=tenant_id, sso_tenant_id=tenant_id)
            else:
                # SECURITY: only mint a tenant-scoped token for a workspace the account belongs to
                # and whose login policies (force_saml, mfa_required, IP allowlist) accept it.
                # A stale or foreign tenant_id falls back to another workspace of the account.
                tenant_id, mfa_setup_required = await select_login_tenant(
                    db, account, client_ip, preferred_tenant_id=tenant_id
                )

            # Blacklist the old refresh token (single use)
            blacklist_service.blacklist_token(refresh_token, settings.jwt_refresh_token_expires)

            # Create new session with same family (rotation)
            return await SessionService.create_session(
                db,
                account,
                tenant_id,
                family_id=family_id,
                sso_tenant_id=sso_tenant_id,
                mfa_setup_required=mfa_setup_required,
            )

        except (ValueError, HTTPException):
            raise
        except jwt.ExpiredSignatureError:
            # Expected when a user's refresh token has naturally expired — not an error.
            raise ValueError("Session expired. Please log in again.")
        except jwt.InvalidTokenError as e:
            logger.warning(f"Invalid refresh token: {e}")
            raise ValueError("Invalid session token. Please log in again.")
        except Exception as e:
            logger.error(f"Failed to refresh session: {e}")
            raise ValueError(f"Failed to refresh session: {str(e)}") from e

    @staticmethod
    async def revoke_session(db: AsyncSession, account_id: uuid.UUID, access_token: str | None = None) -> bool:
        """
        Revoke sessions for an account.

        If access_token is provided, only that specific token is blacklisted.
        Otherwise, all tokens for the account are invalidated by incrementing
        the account's token version.

        Args:
            db: Async database session
            account_id: Account UUID
            access_token: Optional specific token to revoke

        Returns:
            True if successful
        """
        blacklist_service = get_token_blacklist_service()

        try:
            # Verify account exists
            stmt = select(Account).filter_by(id=account_id)
            result = await db.execute(stmt)
            account = result.scalar_one_or_none()
            if not account:
                return False

            if access_token:
                # Blacklist the specific token
                blacklist_service.blacklist_token(access_token)
                logger.info(f"Session revoked for account {account_id}")
            else:
                # Revoke ALL tokens by incrementing version
                blacklist_service.blacklist_all_account_tokens(account_id)
                logger.info(f"All sessions revoked for account {account_id}")

            return True

        except Exception as e:
            logger.error(f"Failed to revoke session: {e}")
            return False

    @staticmethod
    async def validate_session(db: AsyncSession, access_token: str) -> dict | None:
        """
        Validate an access token and return session info.

        SECURITY: Checks token blacklist and version before accepting.

        Args:
            db: Async database session
            access_token: Access token string

        Returns:
            Dict with session info if valid, None otherwise
        """
        blacklist_service = get_token_blacklist_service()

        try:
            # SECURITY: Check if token is blacklisted
            if blacklist_service.is_blacklisted(access_token):
                logger.debug("Token is blacklisted")
                return None

            payload = AuthService.decode_token(access_token)

            # Verify it's an access token
            if payload.get("type") != "access":
                return None

            # Get account
            account_id = uuid.UUID(payload["sub"])
            stmt = select(Account).filter_by(id=account_id)
            result = await db.execute(stmt)
            account = result.scalar_one_or_none()

            if not account or account.status != "ACTIVE":
                return None

            AuthService.validate_account_auth_version(payload, account)

            # SECURITY: Validate token version
            token_version = payload.get("ver", 0)
            current_version = blacklist_service.get_account_token_version(account_id)
            if token_version < current_version:
                logger.debug(f"Token version {token_version} < current {current_version}")
                return None

            return {
                "account_id": str(account.id),
                "account_email": account.email,
                "account_name": account.name,
                "tenant_id": payload.get("tenant_id"),
                "role": payload.get("role"),
                "expires_at": datetime.fromtimestamp(payload["exp"]),
            }

        except Exception:
            return None

    @staticmethod
    async def switch_tenant(
        db: AsyncSession,
        account_id: uuid.UUID,
        tenant_id: uuid.UUID,
        family_id: str | None = None,
        session_claims: dict | None = None,
        client_ip: str | None = None,
    ) -> dict:
        """
        Switch the active tenant for a session.

        Args:
            db: Async database session
            account_id: Account UUID
            tenant_id: New tenant UUID
            session_claims: Decoded payload of the caller's current access token
            client_ip: Client IP, for the target workspace's IP allowlist

        Returns:
            Dict with new access_token for the tenant

        Raises:
            ValueError: If account doesn't have access to tenant, or the session is SSO-pinned elsewhere
            HTTPException: 403 when the target workspace's login policies refuse the session
        """
        from src.models import TenantAccountJoin

        # SECURITY: a session opened by tenant T's IdP is only trusted for T
        sso_tenant_id = (session_claims or {}).get(SSO_TENANT_CLAIM)
        if sso_tenant_id and str(sso_tenant_id) != str(tenant_id):
            raise ValueError(SSO_PINNED_SWITCH_MESSAGE)

        # Verify account has access to tenant
        stmt = select(TenantAccountJoin).filter_by(account_id=account_id, tenant_id=tenant_id)
        result = await db.execute(stmt)
        membership = result.scalar_one_or_none()

        if not membership:
            raise ValueError("Account does not have access to this tenant")

        # Get account
        stmt = select(Account).filter_by(id=account_id)
        result = await db.execute(stmt)
        account = result.scalar_one_or_none()
        if not account or account.status != "ACTIVE":
            raise ValueError("Invalid or inactive account")

        # SECURITY: the target workspace's own policies decide whether this session may enter it
        await enforce_login_policies(db, account, client_ip, tenant_id=tenant_id, sso_tenant_id=sso_tenant_id)

        # Generate new access token with tenant context
        access_token = AuthService.generate_access_token(
            account.id,
            tenant_id,
            membership.role,
            token_version=get_token_blacklist_service().get_account_token_version(account.id),
            auth_version=account.auth_version or 0,
            family_id=family_id,
            session_claims={SSO_TENANT_CLAIM: sso_tenant_id} if sso_tenant_id else None,
        )

        return {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": settings.jwt_access_token_expires,
            "tenant_id": str(tenant_id),
            "role": membership.role.value,
        }

    @staticmethod
    def is_fresh_session(account_id: uuid.UUID, family_id: str | None, max_age_seconds: int = 600) -> bool:
        """True when the session (refresh-token family) was opened by a sign-in in the last ``max_age_seconds``."""
        if not family_id:
            return False
        try:
            created_at = get_token_blacklist_service().get_session_created_at(account_id, family_id)
        except Exception:
            return False
        if created_at is None:
            return False
        return 0 <= datetime.now(UTC).timestamp() - float(created_at) <= max_age_seconds

    @staticmethod
    async def get_active_sessions_count(db: AsyncSession, account_id: uuid.UUID) -> int:
        """
        Get count of active sessions for an account.

        Args:
            db: Async database session
            account_id: Account UUID

        Returns:
            Number of active sessions (based on Redis family keys)
        """
        sessions = await SessionService.get_active_sessions(account_id)
        return len(sessions)

    @staticmethod
    async def get_active_sessions(account_id: uuid.UUID) -> list[dict]:
        """
        Return a list of active sessions (refresh-token families) for an account.

        Each entry has:
            family_id    – the refresh-token family identifier
            created_at   – ISO-8601 string (UTC) when the session was first created
            ip_address   – client IP recorded at login time (may be None)
            user_agent   – User-Agent recorded at login time (may be None)
            is_current   – always False here; caller sets it based on the JWT family

        Args:
            account_id: Account UUID

        Returns:
            List of session dicts
        """
        blacklist_service = get_token_blacklist_service()
        redis = blacklist_service.redis

        pattern = f"refresh:family:{account_id}:*"
        cursor = 0
        family_keys: list[str] = []
        while True:
            cursor, keys = redis.scan(cursor, match=pattern, count=200)
            family_keys.extend(k.decode() if isinstance(k, bytes) else k for k in keys)
            if cursor == 0:
                break

        sessions: list[dict] = []
        for key in family_keys:
            # key format: refresh:family:{account_id}:{family_id}
            parts = key.split(":")
            if len(parts) < 4:
                continue
            family_id = parts[3]

            # Session creation timestamp
            created_at_ts = blacklist_service.get_session_created_at(account_id, family_id)
            created_at: str | None = None
            if created_at_ts is not None:
                created_at = datetime.fromtimestamp(created_at_ts, tz=UTC).isoformat()

            # Per-session metadata (ip, user-agent)
            meta = blacklist_service.get_session_metadata(account_id, family_id)

            sessions.append(
                {
                    "family_id": family_id,
                    "created_at": created_at,
                    "ip_address": meta.get("ip_address"),
                    "user_agent": meta.get("user_agent"),
                    "is_current": False,  # caller must set this
                }
            )

        return sessions

    @staticmethod
    async def revoke_session_by_family(account_id: uuid.UUID, family_id: str) -> bool:
        """
        Revoke a specific session identified by its refresh-token family ID.

        Deletes the family key and its associated session metadata from Redis
        so the refresh token can no longer be used for rotation.

        Args:
            account_id: Account UUID
            family_id: Refresh-token family ID to revoke

        Returns:
            True if the family was found and invalidated, False if it did not exist
        """
        blacklist_service = get_token_blacklist_service()
        redis = blacklist_service.redis

        # Verify the family actually exists before claiming success
        family_key = f"refresh:family:{account_id}:{family_id}"
        exists = redis.exists(family_key)

        blacklist_service.invalidate_refresh_token_family(account_id, family_id)
        # Also remove stored session metadata
        meta_key = f"session:meta:{account_id}:{family_id}"
        redis.delete(meta_key)

        logger.info("Session family %s revoked for account %s", family_id, account_id)
        return bool(exists)
