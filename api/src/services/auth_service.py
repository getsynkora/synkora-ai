"""
Authentication service.

Handles user authentication, password hashing, and JWT token management.
"""

import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import bcrypt
import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.models import (
    Account,
    AccountRole,
    AccountStatus,
    Tenant,
    TenantAccountJoin,
    TenantPlan,
    TenantStatus,
)
from src.models.role import Role
from src.models.subscription_plan import PlanTier
from src.services.billing.subscription_service import SubscriptionService
from src.services.i18n import DEFAULT_LANGUAGE, normalize_interface_language
from src.services.integrations.email_service import EmailService

logger = logging.getLogger(__name__)

# Session restriction claims (see AuthService.session_claims)
SSO_TENANT_CLAIM = "sso_tid"
MFA_SETUP_CLAIM = "mfa_setup"

SSO_PINNED_MESSAGE = (
    "This session was opened with your organization's single sign-on and is limited to that workspace. "
    "Sign in with your password or another sign-in method to do this."
)
SSO_PINNED_SWITCH_MESSAGE = (
    "This session was opened with your organization's single sign-on and is limited to that workspace. "
    "Sign in with your password or another sign-in method to access other workspaces."
)

# Public mailbox providers: nobody "owns" these domains, so a workspace can never claim one.
PUBLIC_EMAIL_DOMAINS = frozenset(
    {
        "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "passport.com",
        "icloud.com", "me.com", "mac.com", "proton.me", "protonmail.com", "protonmail.ch", "pm.me",
        "aol.com", "aim.com", "mail.com", "email.com", "zoho.com", "zohomail.com", "qq.com", "foxmail.com",
        "163.com", "126.com", "yeah.net", "sina.com", "sina.cn", "sohu.com", "139.com", "189.cn", "aliyun.com",
        "naver.com", "daum.net", "hanmail.net", "rediffmail.com", "mail.ru", "inbox.ru", "list.ru", "bk.ru",
        "rambler.ru", "fastmail.com", "fastmail.fm", "hey.com", "tutanota.com", "tutanota.de", "tuta.io",
        "tuta.com", "hushmail.com", "ymail.com", "rocketmail.com", "web.de", "t-online.de", "freenet.de",
        "orange.fr", "wanadoo.fr", "free.fr", "laposte.net", "libero.it", "virgilio.it", "seznam.cz",
        "wp.pl", "o2.pl", "interia.pl", "onet.pl", "comcast.net", "verizon.net", "att.net", "sbcglobal.net",
        "bellsouth.net", "cox.net", "charter.net", "earthlink.net", "btinternet.com", "sky.com", "duck.com",
        "mailinator.com", "guerrillamail.com", "yopmail.com", "10minutemail.com", "temp-mail.org",
    }
)  # fmt: skip
# Providers with one domain per country (yahoo.co.uk, gmx.de, outlook.fr, ...)
_PUBLIC_EMAIL_FAMILIES = frozenset({"yahoo", "gmx", "yandex", "hotmail", "outlook", "live", "googlemail", "zoho"})


class EmailNotVerifiedError(Exception):
    """The password is right, but the account is still waiting for its first email verification."""


def is_public_email_domain(domain: str | None) -> bool:
    """True for public mailbox providers (gmail.com, yahoo.*, ...), whose domain no workspace may claim."""
    domain = (domain or "").strip().strip(".").lower()
    if not domain:
        return False
    if any(domain == d or domain.endswith(f".{d}") for d in PUBLIC_EMAIL_DOMAINS):
        return True
    labels = domain.split(".")
    return labels[0] in _PUBLIC_EMAIL_FAMILIES or (len(labels) > 2 and labels[-3] in _PUBLIC_EMAIL_FAMILIES)


def email_domain(email: str | None) -> str:
    """Lower-cased domain part of an email address ('' when there is none)."""
    email = (email or "").strip().lower()
    return email.rsplit("@", 1)[-1] if "@" in email else ""


def verified_email_on_domain(account, domain: str) -> bool:
    """True when the account's current email is on ``domain`` and its ownership has been proven."""
    return bool(
        domain
        and getattr(account, "email_verified_at", None)
        and str(getattr(account, "status", "")) == AccountStatus.ACTIVE
        and email_domain(account.email) == domain.lower()
    )


class AuthService:
    """Service for handling authentication operations."""

    @staticmethod
    def hash_password(password: str) -> str:
        """
        Hash a password using bcrypt.

        Args:
            password: Plain text password

        Returns:
            Hashed password string
        """
        salt = bcrypt.gensalt(rounds=12)
        hashed = bcrypt.hashpw(password.encode("utf-8"), salt)
        return hashed.decode("utf-8")

    @staticmethod
    def verify_password(password: str, hashed_password: str) -> bool:
        """
        Verify a password against its hash.

        Args:
            password: Plain text password to verify
            hashed_password: Hashed password to compare against

        Returns:
            True if password matches, False otherwise
        """
        return bcrypt.checkpw(password.encode("utf-8"), hashed_password.encode("utf-8"))

    # JWT issuer and audience — read from settings so operators can override them.
    # Access via AuthService.jwt_issuer / AuthService.jwt_audience (properties).
    @staticmethod
    def _jwt_issuer() -> str:
        return settings.jwt_issuer

    @staticmethod
    def _jwt_audience() -> str:
        return settings.jwt_audience

    # Keep these as class-level shortcuts for backward compatibility in tests.
    JWT_ISSUER = "synkora-api"  # default; real value comes from settings
    JWT_AUDIENCE = "synkora-app"  # default; real value comes from settings

    @staticmethod
    def generate_access_token(
        account_id: uuid.UUID,
        tenant_id: uuid.UUID | None = None,
        role: AccountRole | None = None,
        token_version: int = 0,
        auth_version: int = 0,
        family_id: str | None = None,
        session_claims: dict | None = None,
    ) -> str:
        """
        Generate a JWT access token.

        Args:
            account_id: Account UUID
            tenant_id: Optional tenant UUID for multi-tenancy
            role: Optional role for the account in the tenant
            token_version: Token version for revocation tracking
            family_id: Refresh-token family (session) this token belongs to
            session_claims: Session restrictions (see session_claims()) copied onto the token

        Returns:
            JWT access token string
        """
        now = datetime.now(UTC)
        payload = {
            "sub": str(account_id),
            "iat": now,
            "exp": now + timedelta(seconds=settings.jwt_access_token_expires),
            "type": "access",
            "iss": settings.jwt_issuer,
            "aud": settings.jwt_audience,
            "av": auth_version,  # Durable account credential version
            "ver": token_version,  # Token version for revocation
        }

        if tenant_id:
            payload["tenant_id"] = str(tenant_id)
        if role:
            payload["role"] = role.value
        if family_id:
            # Identifies the current session so "revoke other sessions" can spare it
            payload["fid"] = family_id
        payload.update(AuthService.session_claims(session_claims))

        from src.services.security.jwt_keys import get_signing_key

        return jwt.encode(payload, get_signing_key(settings), algorithm=settings.jwt_algorithm)

    @staticmethod
    def session_claims(payload: dict | None) -> dict:
        """
        The session restrictions carried by a token, copied to every token of that session.

        - sso_tid: the session was created by this tenant's SAML/OIDC IdP and is pinned to it.
        - mfa_setup: the session may only be used to set up two-factor authentication.
        """
        claims: dict = {}
        if payload and payload.get(SSO_TENANT_CLAIM):
            claims[SSO_TENANT_CLAIM] = str(payload[SSO_TENANT_CLAIM])
        if payload and payload.get(MFA_SETUP_CLAIM) is True:
            claims[MFA_SETUP_CLAIM] = True
        return claims

    @staticmethod
    def generate_refresh_token(
        account_id: uuid.UUID,
        family_id: str | None = None,
        token_version: int = 0,
        auth_version: int = 0,
        session_claims: dict | None = None,
    ) -> str:
        """
        Generate a JWT refresh token with rotation support.

        Args:
            account_id: Account UUID
            family_id: Token family ID for rotation tracking
            token_version: Token version for revocation tracking

        Returns:
            JWT refresh token string
        """
        now = datetime.now(UTC)
        payload = {
            "sub": str(account_id),
            "iat": now,
            "exp": now + timedelta(seconds=settings.jwt_refresh_token_expires),
            "type": "refresh",
            "iss": settings.jwt_issuer,
            "aud": settings.jwt_audience,
            "av": auth_version,  # Durable account credential version
            "ver": token_version,  # Token version for revocation
        }

        # Add family_id for refresh token rotation
        if family_id:
            payload["fid"] = family_id
        payload.update(AuthService.session_claims(session_claims))

        from src.services.security.jwt_keys import get_signing_key

        return jwt.encode(payload, get_signing_key(settings), algorithm=settings.jwt_algorithm)

    @staticmethod
    def validate_account_auth_version(payload: dict, account: Account) -> None:
        version = payload.get("av", 0)
        current = account.auth_version or 0
        if type(version) is not int or version != current:
            raise ValueError("Session predates a password reset; please sign in again")

    @staticmethod
    async def generate_2fa_temp_token(account_id: uuid.UUID | str, via: str = "password") -> str:
        """
        Issue the short-lived (5 minutes) challenge token of a sign-in that still needs its
        second factor. The token is stored in Redis as ``2fa_pending:{token}`` bound to the
        account; it carries no session by itself.

        Raises:
            HTTPException(503): Redis is unavailable (no in-memory fallback, fail closed).
        """
        import json

        from fastapi import HTTPException, status

        from src.config.redis import get_redis_async

        redis_client = get_redis_async()
        if not redis_client:
            logger.warning("SECURITY: Redis unavailable for 2FA token storage")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentication service temporarily unavailable. Please try again later.",
            )

        temp_token = secrets.token_urlsafe(32)
        await redis_client.setex(
            f"2fa_pending:{temp_token}",
            300,  # 5 minutes TTL
            json.dumps({"account_id": str(account_id), "via": via}),
        )
        return temp_token

    @staticmethod
    def verify_totp(account: Account, code: str | None) -> bool:
        """
        Check a 6-digit TOTP code against the account's authenticator secret.

        The secret is stored encrypted, so it is decrypted here; a secret that cannot be
        decrypted never verifies (fail closed).
        """
        stored = getattr(account, "two_factor_secret", None)
        code = (code or "").strip()
        if not stored or len(code) != 6 or not code.isdigit():
            return False
        try:
            import pyotp

            from src.services.agents.security import decrypt_value

            return bool(pyotp.TOTP(decrypt_value(stored)).verify(code, valid_window=1))
        except Exception:
            logger.error("Could not verify the TOTP code of account %s", getattr(account, "id", None))
            return False

    # Guesses of a second factor / current password allowed per account before a lock-out
    CREDENTIAL_MAX_ATTEMPTS = 5
    CREDENTIAL_ATTEMPT_WINDOW = 900  # seconds

    @staticmethod
    async def register_credential_attempt(account_id: uuid.UUID | str, scope: str) -> None:
        """
        Count one attempt to prove a credential (TOTP / backup code, or the current password
        on a sensitive action) for this ACCOUNT, and refuse once the limit is reached.

        The counter is keyed on the account, not on a session or challenge token, so starting
        a new sign-in does not hand out fresh guesses. Fails closed without Redis.

        Raises:
            HTTPException: 429 when locked out, 503 when the counter is unavailable.
        """
        from fastapi import HTTPException, status

        from src.config.redis import get_redis_async

        key = f"credential_attempts:{scope}:{account_id}"
        try:
            redis_client = get_redis_async()
            if not redis_client:
                raise RuntimeError("Redis unavailable")
            attempts = int(await redis_client.incr(key))
            if attempts == 1:
                await redis_client.expire(key, AuthService.CREDENTIAL_ATTEMPT_WINDOW)
        except Exception:
            logger.warning("SECURITY: attempt counter unavailable for account %s (%s)", account_id, scope)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentication service temporarily unavailable. Please try again later.",
            ) from None
        if attempts > AuthService.CREDENTIAL_MAX_ATTEMPTS:
            logger.warning("SECURITY: too many %s attempts for account %s", scope, account_id)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many attempts. Please wait 15 minutes before trying again.",
            )

    @staticmethod
    async def clear_credential_attempts(account_id: uuid.UUID | str, scope: str) -> None:
        """Forget the counted attempts after the credential was proven."""
        from src.config.redis import get_redis_async

        try:
            redis_client = get_redis_async()
            if redis_client:
                await redis_client.delete(f"credential_attempts:{scope}:{account_id}")
        except Exception:
            logger.debug("Could not clear credential attempts", exc_info=True)

    @staticmethod
    async def verify_reauthentication(
        db: AsyncSession,
        account: Account,
        *,
        password: str | None = None,
        code: str | None = None,
        session_is_fresh: bool = False,
    ) -> bool:
        """
        Re-authenticate the signed-in user before a sensitive action, so a stolen access
        token alone is not enough: the current password, or a TOTP / backup code. An account
        that has neither (social sign-in without 2FA) must have signed in very recently.
        """
        if password and account.password_hash and AuthService.verify_password(password, account.password_hash):
            return True
        code = (code or "").strip()
        if code and _has_totp(account):
            if AuthService.verify_totp(account, code):
                return True
            if await AuthService.consume_backup_code(account.id, code, db):
                return True
        if not account.password_hash and not _has_totp(account):
            return session_is_fresh
        return False

    @staticmethod
    def decode_token(token: str, verify_audience: bool = True) -> dict:
        """
        Decode and validate a JWT token.

        SECURITY: Validates issuer and audience claims to prevent
        token confusion attacks. No backwards compatibility for tokens
        without proper claims - they must re-authenticate.

        Args:
            token: JWT token string
            verify_audience: Whether to verify audience claim (default True)

        Returns:
            Decoded token payload

        Raises:
            jwt.InvalidTokenError: If token is invalid or expired
        """
        options = {}
        kwargs = {
            "algorithms": [settings.jwt_algorithm],
            "issuer": settings.jwt_issuer,
        }

        if verify_audience:
            kwargs["audience"] = settings.jwt_audience
        else:
            options["verify_aud"] = False

        from src.services.security.jwt_keys import get_verification_key

        return jwt.decode(
            token,
            get_verification_key(settings),
            options=options,
            **kwargs,
        )

    # SECURITY: Account lockout configuration
    _LOCKOUT_THRESHOLD = 5  # Lock (email, client IP) after 5 failed attempts
    # Higher per-email ceiling across all IPs: an attacker on one IP can no longer lock the
    # victim out, while distributed guessing against one account is still capped.
    _GLOBAL_LOCKOUT_THRESHOLD = 50
    _LOCKOUT_WINDOW = 900  # 15 minutes window
    _LOCKOUT_DURATION = 1800  # 30 minutes lockout

    @staticmethod
    def _get_redis_client():
        """
        Get Redis client for account lockout tracking.

        Returns None if Redis is unavailable — callers must handle None gracefully.
        Lockout tracking degrades silently rather than blocking all logins.
        """
        try:
            from src.config.redis import get_redis

            redis = get_redis()
            return redis
        except Exception as e:
            logger.warning(f"SECURITY: Redis unavailable for account lockout tracking (degraded mode): {e}")
            return None

    @staticmethod
    def _lockout_keys(email: str, client_ip: str | None) -> list[tuple[str, int]]:
        """Redis keys and thresholds: per (email, IP) when the IP is known, plus per email."""
        email_key = f"auth:lockout:{email.lower()}"
        if not client_ip:
            return [(email_key, AuthService._LOCKOUT_THRESHOLD)]
        return [
            (f"{email_key}:ip:{client_ip}", AuthService._LOCKOUT_THRESHOLD),
            (email_key, AuthService._GLOBAL_LOCKOUT_THRESHOLD),
        ]

    @staticmethod
    async def _check_account_lockout(email: str, client_ip: str | None = None) -> tuple[bool, str | None]:
        """
        Check if account is locked due to too many failed attempts.

        SECURITY: Uses Redis for distributed tracking. If Redis is unavailable,
        fails open (allows login) with a warning — lockout is a security enhancement,
        not a hard gate. A Redis outage must not prevent all logins (denial-of-service).

        Returns:
            Tuple of (is_locked, message)
        """
        import asyncio
        import time

        redis_client = AuthService._get_redis_client()
        if redis_client is None:
            # Redis unavailable — skip lockout check, allow login
            return False, None

        try:
            now = time.time()

            # Use Redis sorted set for sliding window tracking
            hour_ago = now - AuthService._LOCKOUT_WINDOW

            for redis_key, threshold in AuthService._lockout_keys(email, client_ip):
                # SECURITY: Offload synchronous Redis calls to a thread to avoid
                # blocking the async event loop.
                await asyncio.to_thread(redis_client.zremrangebyscore, redis_key, 0, hour_ago)
                attempt_count = await asyncio.to_thread(redis_client.zcard, redis_key)

                if attempt_count >= threshold:
                    # Get most recent attempt timestamp
                    recent = await asyncio.to_thread(redis_client.zrange, redis_key, -1, -1, withscores=True)
                    if recent:
                        last_attempt = recent[0][1]
                        if (now - last_attempt) < AuthService._LOCKOUT_DURATION:
                            remaining = int(AuthService._LOCKOUT_DURATION - (now - last_attempt))
                            # Emit audit log on the first lockout tick (attempt_count == threshold)
                            if attempt_count == threshold:
                                AuthService._notify_lockout(account_id=None, ip=client_ip)
                            return (
                                True,
                                f"Account locked due to too many failed attempts. Try again in {remaining // 60} minutes.",
                            )
                        else:
                            # Lockout expired, clear attempts
                            await asyncio.to_thread(redis_client.delete, redis_key)

            return False, None

        except Exception as e:
            logger.error(f"SECURITY DEGRADED: Account lockout Redis unavailable — brute force protection disabled: {e}")
            try:
                from src.services.performance.metrics import SECURITY_DEGRADED_TOTAL

                SECURITY_DEGRADED_TOTAL.labels(feature="account_lockout").inc()
            except Exception:
                pass
            return False, None

    @staticmethod
    async def _record_failed_attempt(email: str, client_ip: str | None = None) -> None:
        """
        Record a failed login attempt.

        SECURITY: Uses Redis for distributed tracking. Fails silently if Redis
        is unavailable — a Redis outage must not break the auth flow.
        """
        import asyncio
        import time

        redis_client = AuthService._get_redis_client()
        if redis_client is None:
            return

        try:
            now = time.time()
            key = email.lower()

            for redis_key, threshold in AuthService._lockout_keys(email, client_ip):
                # SECURITY: Offload synchronous Redis calls to a thread to avoid
                # blocking the async event loop.
                await asyncio.to_thread(redis_client.zadd, redis_key, {str(now): now})
                await asyncio.to_thread(redis_client.expire, redis_key, AuthService._LOCKOUT_WINDOW + 60)

                # Emit lockout alert when threshold is crossed
                attempt_count = await asyncio.to_thread(redis_client.zcard, redis_key)
                if attempt_count >= threshold:
                    AuthService._notify_lockout(account_id=key, ip=client_ip)

        except Exception as e:
            logger.error(f"SECURITY DEGRADED: Account lockout Redis unavailable — brute force protection disabled: {e}")
            try:
                from src.services.performance.metrics import SECURITY_DEGRADED_TOTAL

                SECURITY_DEGRADED_TOTAL.labels(feature="account_lockout").inc()
            except Exception:
                pass

    @staticmethod
    def _notify_lockout(account_id: str | None, ip: str | None) -> None:
        """
        Emit a warning-level audit log when an account is locked out.

        This is a stub; extend to send email/Slack alerts in production.
        """
        logger.warning("Account locked: account_id=%s ip=%s", account_id, ip)

    @staticmethod
    async def _clear_failed_attempts(email: str, client_ip: str | None = None) -> None:
        """Clear failed attempts on successful login."""
        import asyncio

        redis_keys = [k for k, _ in AuthService._lockout_keys(email, client_ip)]

        try:
            redis_client = AuthService._get_redis_client()
            if redis_client is None:
                return
            # SECURITY: Offload synchronous Redis call to a thread to avoid
            # blocking the async event loop.
            await asyncio.to_thread(redis_client.delete, *redis_keys)
        except Exception as e:
            # Non-critical operation - log but don't fail login
            logger.warning(f"Failed to clear login attempts: {e}")

    @staticmethod
    async def authenticate(db: AsyncSession, email: str, password: str, client_ip: str | None = None) -> Account | None:
        """
        Authenticate a user with email and password.

        Args:
            db: Async database session
            email: User email
            password: Plain text password
            client_ip: Client IP; lockout is tracked per (email, IP) plus a higher per-email ceiling

        Returns:
            Account object if authentication successful, None otherwise

        Raises:
            ValueError: If account is locked due to too many failed attempts
        """
        # SECURITY: Check if account is locked
        is_locked, lock_message = await AuthService._check_account_lockout(email, client_ip)
        if is_locked:
            raise ValueError(lock_message)

        result = await db.execute(select(Account).filter_by(email=email))
        account = result.scalar_one_or_none()

        if not account:
            await AuthService._record_failed_attempt(email, client_ip)
            return None

        if not account.password_hash:
            await AuthService._record_failed_attempt(email, client_ip)
            return None

        if not AuthService.verify_password(password, account.password_hash):
            await AuthService._record_failed_attempt(email, client_ip)
            return None

        # Check if account is active
        if account.status != AccountStatus.ACTIVE:
            # Said only after the right password, so it tells nothing to someone guessing addresses.
            # Any other inactive account (disabled, suspended, deleted) gets the plain refusal.
            if AuthService.awaiting_email_verification(account):
                raise EmailNotVerifiedError()
            return None

        # Clear failed attempts on successful login
        await AuthService._clear_failed_attempts(email, client_ip)
        return account

    @staticmethod
    async def register(
        db: AsyncSession,
        email: str,
        password: str,
        name: str,
        tenant_name: str | None = None,
        interface_language: str | None = None,
    ) -> tuple[Account, Tenant]:
        """
        Register a new user and optionally create a tenant.

        Args:
            db: Async database session
            email: User email
            password: Plain text password
            name: User name
            tenant_name: Optional tenant name (creates new tenant if provided)
            interface_language: Language the person signed up in; ignored if not supported

        Returns:
            Tuple of (Account, Tenant)

        Raises:
            ValueError: If email already exists
        """
        # Check if email already exists
        result = await db.execute(select(Account).filter_by(email=email))
        existing = result.scalar_one_or_none()
        if existing:
            raise ValueError("Email already registered")

        # Create account as INACTIVE - user needs to verify email first
        account = Account(
            name=name,
            email=email,
            password_hash=AuthService.hash_password(password),
            status=AccountStatus.INACTIVE,
            interface_language=normalize_interface_language(interface_language) or DEFAULT_LANGUAGE,
        )
        db.add(account)
        await db.flush()

        # Create tenant if name provided
        if tenant_name:
            logger.info(f"Creating tenant with name: {tenant_name}")
            tenant = Tenant(
                name=tenant_name,
                plan=TenantPlan.FREE,
                status=TenantStatus.ACTIVE,
            )
            db.add(tenant)
            await db.flush()
            logger.info(f"Tenant created with ID: {tenant.id}")

            # Get the owner role - try different name variations
            logger.info("Looking for owner role...")

            # First try "Owner" (capitalized - as per seed script)
            result = await db.execute(select(Role).filter_by(name="Owner", tenant_id=None, is_system=True))
            owner_role = result.scalar_one_or_none()

            if owner_role:
                logger.info(f"Found platform-wide 'Owner' role: {owner_role.id}")
            else:
                # Try lowercase "owner"
                result = await db.execute(select(Role).filter_by(name="owner", tenant_id=None, is_system=True))
                owner_role = result.scalar_one_or_none()

                if owner_role:
                    logger.info(f"Found platform-wide 'owner' role: {owner_role.id}")
                else:
                    # List all available roles for debugging
                    result = await db.execute(select(Role).filter_by(tenant_id=None, is_system=True))
                    all_roles = list(result.scalars().all())
                    logger.warning(
                        f"No owner role found! Available system roles: {[(r.name, r.id) for r in all_roles]}"
                    )

            # Add account as owner of tenant with role_id
            logger.info(f"Creating tenant membership for account {account.id} in tenant {tenant.id}")
            membership = TenantAccountJoin(
                tenant_id=tenant.id,
                account_id=account.id,
                role=AccountRole.OWNER,  # Keep for backward compatibility
                role_id=owner_role.id if owner_role else None,
            )
            db.add(membership)
            logger.info(f"Tenant membership created with role_id: {membership.role_id}")

            # Permissions are automatically available through the role_id relationship
            if owner_role:
                logger.info(f"Owner role assigned - permissions will be available through role_id: {owner_role.id}")
            else:
                logger.error("Cannot assign permissions - no owner role found!")
        else:
            # Create a default personal tenant
            logger.info(f"Creating default personal tenant for user: {name}")
            tenant = Tenant(
                name=f"{name}'s Workspace",
                plan=TenantPlan.FREE,
                status=TenantStatus.ACTIVE,
            )
            db.add(tenant)
            await db.flush()
            logger.info(f"Default tenant created with ID: {tenant.id}")

            # Get the owner role - try different name variations
            logger.info("Looking for owner role...")

            # First try "Owner" (capitalized - as per seed script)
            result = await db.execute(select(Role).filter_by(name="Owner", tenant_id=None, is_system=True))
            owner_role = result.scalar_one_or_none()

            if owner_role:
                logger.info(f"Found platform-wide 'Owner' role: {owner_role.id}")
            else:
                # Try lowercase "owner"
                result = await db.execute(select(Role).filter_by(name="owner", tenant_id=None, is_system=True))
                owner_role = result.scalar_one_or_none()

                if owner_role:
                    logger.info(f"Found platform-wide 'owner' role: {owner_role.id}")
                else:
                    # List all available roles for debugging
                    result = await db.execute(select(Role).filter_by(tenant_id=None, is_system=True))
                    all_roles = list(result.scalars().all())
                    logger.warning(
                        f"No owner role found! Available system roles: {[(r.name, r.id) for r in all_roles]}"
                    )

            # Add account as owner of tenant with role_id
            logger.info(f"Creating tenant membership for account {account.id} in tenant {tenant.id}")
            membership = TenantAccountJoin(
                tenant_id=tenant.id,
                account_id=account.id,
                role=AccountRole.OWNER,  # Keep for backward compatibility
                role_id=owner_role.id if owner_role else None,
            )
            db.add(membership)
            logger.info(f"Tenant membership created with role_id: {membership.role_id}")

            # Permissions are automatically available through the role_id relationship
            if owner_role:
                logger.info(f"Owner role assigned - permissions will be available through role_id: {owner_role.id}")
            else:
                logger.error("Cannot assign permissions - no owner role found!")

        await db.commit()
        await db.refresh(account)
        await db.refresh(tenant)

        # Create free subscription for the new tenant
        try:
            subscription_service = SubscriptionService(db)
            free_plan = await subscription_service.get_plan_by_tier(PlanTier.FREE)
            if free_plan:
                await subscription_service.create_subscription(tenant_id=tenant.id, plan_id=free_plan.id)
        except Exception as e:
            # Log error but don't fail registration if subscription creation fails
            logger.error(f"Failed to create free subscription for tenant {tenant.id}: {e}")

        # SECURITY: domain-based workspace auto-join happens only after the email address
        # is verified (see verify_email), never for an unverified sign-up.

        return account, tenant

    @staticmethod
    async def auto_assign_domain_tenant(db: AsyncSession, account: Account) -> Tenant | None:
        """
        Join a VERIFIED email address to the workspace that claimed its domain.

        Only accounts whose email ownership has been proven (email_verified_at) are joined,
        always with the NORMAL role. The claim is honoured only while an owner of the
        claiming workspace has a VERIFIED email on that domain and the domain is not a
        public mailbox provider, so a workspace cannot capture another organisation's
        sign-ups by claiming its domain. Never raises; returns the joined tenant.
        """
        domain = email_domain(account.email)
        if not domain or is_public_email_domain(domain) or not verified_email_on_domain(account, domain):
            return None

        try:
            result = await db.execute(
                select(Tenant).filter(
                    Tenant.domain == domain,
                    Tenant.auto_assign_domain_users == "true",
                    Tenant.status == TenantStatus.ACTIVE,
                )
            )
            company_tenant = result.scalar_one_or_none()
            if company_tenant is None:
                return None

            result = await db.execute(
                select(Account)
                .join(TenantAccountJoin, TenantAccountJoin.account_id == Account.id)
                .filter(TenantAccountJoin.tenant_id == company_tenant.id, TenantAccountJoin.role == AccountRole.OWNER)
            )
            if not any(verified_email_on_domain(owner, domain) for owner in result.scalars().all()):
                logger.warning(
                    "Domain auto-join skipped: no owner of tenant %s has a verified @%s email",
                    company_tenant.id,
                    domain,
                )
                return None

            result = await db.execute(
                select(TenantAccountJoin).filter_by(tenant_id=company_tenant.id, account_id=account.id)
            )
            if result.scalar_one_or_none() is not None:
                return None

            result = await db.execute(select(Role).filter_by(name="Member", tenant_id=None, is_system=True))
            member_role = result.scalar_one_or_none()
            if not member_role:
                result = await db.execute(select(Role).filter_by(name="member", tenant_id=None, is_system=True))
                member_role = result.scalar_one_or_none()

            db.add(
                TenantAccountJoin(
                    tenant_id=company_tenant.id,
                    account_id=account.id,
                    role=AccountRole.NORMAL,
                    role_id=member_role.id if member_role else None,
                    joined_at=datetime.now(UTC).isoformat(),
                )
            )
            await db.commit()
            logger.info("Auto-assigned account %s to company tenant %s", account.id, company_tenant.id)
            return company_tenant
        except Exception as e:
            logger.error(f"Error auto-assigning user to company tenant: {e}")
            return None

    @staticmethod
    async def get_account_tenants(db: AsyncSession, account_id: uuid.UUID) -> list[dict]:
        """
        Get all tenants for an account with their roles.

        Args:
            db: Async database session
            account_id: Account UUID

        Returns:
            List of dicts with tenant info and role
        """
        from sqlalchemy.orm import selectinload

        # Workspaces a platform admin suspended are left out, so sign-in never opens one
        result = await db.execute(
            select(TenantAccountJoin)
            .join(Tenant, Tenant.id == TenantAccountJoin.tenant_id)
            .where(TenantAccountJoin.account_id == account_id, Tenant.status == TenantStatus.ACTIVE)
            .options(selectinload(TenantAccountJoin.tenant))
            .order_by(TenantAccountJoin.created_at, TenantAccountJoin.id)
        )
        memberships = list(result.scalars().all())

        return [
            {
                "tenant_id": str(membership.tenant_id),
                "tenant_name": membership.tenant.name,
                "role": membership.role.value,
                "is_owner": membership.is_owner,
                "is_admin": membership.is_admin,
                "can_edit": membership.can_edit,
            }
            for membership in memberships
        ]

    @staticmethod
    async def check_permission(
        db: AsyncSession,
        account_id: uuid.UUID,
        tenant_id: uuid.UUID,
        required_role: AccountRole,
    ) -> bool:
        """
        Check if an account has the required role in a tenant.

        Args:
            db: Async database session
            account_id: Account UUID
            tenant_id: Tenant UUID
            required_role: Minimum required role

        Returns:
            True if account has permission, False otherwise
        """
        # Platform admins bypass all tenant role checks
        account_result = await db.execute(select(Account).filter_by(id=account_id))
        account = account_result.scalar_one_or_none()
        if account and str(account.is_platform_admin).lower() == "true":
            return True

        result = await db.execute(select(TenantAccountJoin).filter_by(account_id=account_id, tenant_id=tenant_id))
        membership = result.scalar_one_or_none()

        if not membership:
            return False

        # Role hierarchy: OWNER > ADMIN > EDITOR > NORMAL
        role_hierarchy = {
            AccountRole.OWNER: 4,
            AccountRole.ADMIN: 3,
            AccountRole.EDITOR: 2,
            AccountRole.NORMAL: 1,
        }

        return role_hierarchy.get(membership.role, 0) >= role_hierarchy.get(required_role, 0)

    @staticmethod
    def generate_reset_token() -> str:
        """
        Generate a secure random token for password reset.

        Returns:
            Random token string
        """
        return secrets.token_urlsafe(32)

    @staticmethod
    def hash_token(token: str) -> str:
        """
        Hash a token for secure storage.

        SECURITY: Tokens should be hashed before storage to prevent
        database-level attacks. Uses SHA-256 since tokens are already
        high-entropy random values (no need for bcrypt's computational cost).

        Args:
            token: The plaintext token

        Returns:
            Hashed token string
        """
        import hashlib

        return hashlib.sha256(token.encode()).hexdigest()

    @staticmethod
    def generate_verification_token() -> str:
        """
        Generate a secure random token for email verification.

        Returns:
            Random token string
        """
        return secrets.token_urlsafe(32)

    @staticmethod
    async def request_password_reset(db: AsyncSession, email: str) -> tuple["Account", str] | None:
        """
        Generate a password reset token for an account.

        Args:
            db: Async database session
            email: User email

        Returns:
            (account, reset_token) tuple if a reset link may be sent, None otherwise
        """
        result = await db.execute(select(Account).filter_by(email=email))
        account = result.scalar_one_or_none()

        if not account:
            return None

        # SECURITY: SCIM-provisioned accounts use SSO exclusively and must not
        # be able to set a local password via the reset flow. Refused the same way as an
        # unknown address, so the answer does not reveal that the account exists.
        if await AuthService._is_scim_managed(db, account):
            logger.info(f"Password reset not sent for SCIM-managed account {account.id}")
            return None

        # Generate reset token
        reset_token = AuthService.generate_reset_token()

        # Set token expiration (1 hour from now)
        expires_at = datetime.now(UTC) + timedelta(hours=1)

        # SECURITY: Store hashed token to prevent database-level attacks
        account.reset_token = AuthService.hash_token(reset_token)
        account.reset_token_expires_at = expires_at.isoformat()

        await db.commit()
        await db.refresh(account)

        return account, reset_token

    @staticmethod
    async def _is_scim_managed(db: AsyncSession, account: Account) -> bool:
        """
        True while a workspace still provisions this account through SCIM.

        Once every workspace has removed it (no membership, no suspended SCIM profile) the
        address must not stay unusable for its real owner, so the reset flow opens again.
        """
        if getattr(account, "auth_provider", None) != "scim":
            return False
        from src.models.scim_membership import SCIMMembership

        result = await db.execute(select(TenantAccountJoin.id).filter_by(account_id=account.id).limit(1))
        if result.scalar_one_or_none() is not None:
            return True
        result = await db.execute(select(SCIMMembership.id).filter_by(account_id=account.id).limit(1))
        return result.scalar_one_or_none() is not None

    @staticmethod
    async def _drop_unproven_provider_links(db: AsyncSession, account: Account) -> int:
        """Remove social sign-in links whose provider never verified the account's email address."""
        from src.models.social_auth_provider import AccountProvider
        from src.services.social_auth.account_linking_service import AccountLinkingService

        email = (account.email or "").strip().lower()
        result = await db.execute(select(AccountProvider).filter_by(account_id=account.id))
        dropped = 0
        for link in result.scalars().all():
            metadata = link.provider_metadata if isinstance(link.provider_metadata, dict) else {}
            proven = (
                AccountLinkingService._is_email_verified(metadata)
                and (link.provider_email or "").strip().lower() == email
            )
            if not proven:
                await db.delete(link)
                dropped += 1
        if dropped:
            logger.warning(
                "Password reset removed %d unverified social sign-in link(s) of account %s", dropped, account.id
            )
        return dropped

    @staticmethod
    async def reset_password(db: AsyncSession, token: str, new_password: str) -> Account | None:
        """
        Reset password using a reset token.

        Args:
            db: Async database session
            token: Password reset token
            new_password: New password to set

        Returns:
            Account if successful, None if token invalid or expired
        """
        # SECURITY: Hash the incoming token and compare with stored hash
        token_hash = AuthService.hash_token(token)
        result = await db.execute(select(Account).filter_by(reset_token=token_hash).with_for_update())
        account = result.scalar_one_or_none()

        if not account:
            return None

        # SECURITY: SCIM-provisioned accounts use SSO exclusively and must not
        # be able to set a local password via the reset flow.
        if await AuthService._is_scim_managed(db, account):
            raise ValueError("This account is managed via SSO/SCIM and cannot reset its password directly.")

        # Check if token is expired
        if account.reset_token_expires_at:
            expires_at = datetime.fromisoformat(account.reset_token_expires_at)
            if datetime.now(UTC) > expires_at:
                return None

        # SECURITY: Enforce password history — reject the last 12 reused passwords
        history: list[str] = getattr(account, "password_history", None) or []
        for old_hash in history:
            try:
                if bcrypt.checkpw(new_password.encode("utf-8"), old_hash.encode("utf-8")):
                    raise ValueError("You cannot reuse any of your last 12 passwords")
            except ValueError:
                raise
            except Exception:
                pass  # Corrupt hash entry — skip silently

        # Update password and clear reset token
        new_hash = AuthService.hash_password(new_password)
        account.password_hash = new_hash
        account.auth_version = (account.auth_version or 0) + 1
        account.reset_token = None
        account.reset_token_expires_at = None
        # The reset link is only ever emailed to the account's address, so using it proves ownership:
        # the same proof as the verification link, so it activates the same accounts and no others.
        # Without this, a new account whose owner resets the password before verifying is marked
        # verified but stays inactive, and neither sign-in nor a verification link works any more.
        activated = AuthService.awaiting_email_verification(account)
        if activated:
            account.status = AccountStatus.ACTIVE
            account.email_verification_token = None
        account.email_verified_at = datetime.now(UTC).isoformat()
        if getattr(account, "auth_provider", None) == "scim":
            # Only reachable once no workspace provisions this account any more: it is now
            # an ordinary account of the person who owns the mailbox.
            account.auth_provider = "local"
        # Whoever holds the mailbox now owns the account. A social sign-in that was attached
        # without the provider proving this address may belong to someone who registered the
        # address first, so it must not survive the owner's recovery.
        await AuthService._drop_unproven_provider_links(db, account)

        # Prepend new hash to history, keep only 12 most recent
        updated_history = [new_hash] + history
        account.password_history = updated_history[:12]

        # Revoke before committing the reset. A failed revocation must not report
        # successful account recovery or consume the reset token.
        from src.services.security.token_blacklist import TokenBlacklistService

        try:
            revoked = TokenBlacklistService().blacklist_all_account_tokens(account.id)
            if not revoked:
                raise RuntimeError("Session revocation unavailable")
        except Exception:
            await db.rollback()
            raise RuntimeError("Password reset is temporarily unavailable; please retry") from None

        await db.commit()
        await db.refresh(account)

        if activated:
            await AuthService._after_first_verification(db, account)

        return account

    @staticmethod
    def awaiting_email_verification(account: Account) -> bool:
        """True only for a newly registered account that has never been verified or used.

        SECURITY: INACTIVE is also the status of an account disabled for dormancy, so the
        status alone is not enough: such an account has been verified or has signed in before.
        """
        return account.status == AccountStatus.INACTIVE and not account.email_verified_at and not account.last_login_at

    @staticmethod
    def may_receive_verification_email(account: Account) -> bool:
        """A verification link is only for an active account or one still waiting for its first verification.

        SECURITY: a suspended, disabled or deleted account must not be able to request one.
        """
        return account.status == AccountStatus.ACTIVE or AuthService.awaiting_email_verification(account)

    @staticmethod
    async def send_verification_email(
        db: AsyncSession, account_id: uuid.UUID, base_url: str = "https://synkora.ai"
    ) -> dict:
        """
        Generate verification token and send verification email.

        Args:
            db: Async database session
            account_id: Account UUID
            base_url: Base URL for verification link

        Returns:
            Dict with success status and message
        """
        result = await db.execute(select(Account).filter_by(id=account_id))
        account = result.scalar_one_or_none()

        if not account:
            return {"success": False, "message": "Account not found."}

        if not AuthService.may_receive_verification_email(account):
            logger.warning(f"Verification email refused for account {account.id}: account is not active")
            return {"success": False, "message": "Account is not awaiting verification."}

        # Generate verification token
        verification_token = AuthService.generate_verification_token()

        # SECURITY: Store hashed token to prevent database-level attacks
        account.email_verification_token = AuthService.hash_token(verification_token)
        account.email_verification_sent_at = datetime.now(UTC).isoformat()

        await db.commit()
        await db.refresh(account)

        # Send verification email (with the UNHASHED token - user needs this)
        email_service = EmailService(db)

        # Get tenant_id from account's first tenant membership
        tenant_id = None
        result = await db.execute(select(TenantAccountJoin).filter_by(account_id=account.id).limit(1))
        membership = result.scalars().first()
        if membership:
            tenant_id = membership.tenant_id

        result = await email_service.send_verification_email(
            to_email=account.email, verification_token=verification_token, tenant_id=tenant_id, base_url=base_url
        )

        if result["success"]:
            return {"success": True, "message": "Verification email sent successfully."}
        else:
            logger.error(f"Failed to send verification email: {result['message']}")
            return {"success": False, "message": "Failed to send verification email. Please try again later."}

    @staticmethod
    async def verify_email(db: AsyncSession, token: str) -> Account | None:
        """
        Verify email using a verification token.

        Args:
            db: Async database session
            token: Email verification token

        Returns:
            Account if successful, None if token invalid
        """
        # SECURITY: Hash the incoming token and compare with stored hash
        token_hash = AuthService.hash_token(token)
        result = await db.execute(select(Account).filter_by(email_verification_token=token_hash))
        account = result.scalar_one_or_none()

        if not account:
            # The same link format confirms a requested email change (sent to the new address)
            return await AuthService.confirm_email_change(db, token)

        # SECURITY: Check verification link expiry (72 hours)
        if account.email_verification_sent_at:
            sent_at = (
                datetime.fromisoformat(account.email_verification_sent_at)
                if isinstance(account.email_verification_sent_at, str)
                else account.email_verification_sent_at
            )
            if hasattr(sent_at, "tzinfo") and sent_at.tzinfo is None:
                sent_at = sent_at.replace(tzinfo=UTC)
            if datetime.now(UTC) > sent_at + timedelta(hours=72):
                return {
                    "error": "verification_link_expired",
                    "message": "This verification link has expired. Please request a new one.",
                }

        # SECURITY: verification proves ownership of the mailbox, nothing more. It activates an
        # account that is still waiting for its first verification; it must never lift a
        # suspension or bring back a disabled or deleted account.
        awaiting = AuthService.awaiting_email_verification(account)
        if account.status != AccountStatus.ACTIVE and not awaiting:
            logger.warning(f"Email verification refused for account {account.id}: status {account.status}")
            account.email_verification_token = None
            await db.commit()
            return None

        account.email_verification_token = None
        account.email_verified_at = datetime.now(UTC).isoformat()
        if awaiting:
            account.status = AccountStatus.ACTIVE

        await db.commit()
        await db.refresh(account)

        await AuthService._after_first_verification(db, account)

        return account

    @staticmethod
    async def _after_first_verification(db: AsyncSession, account: Account) -> None:
        """What follows proof of mailbox ownership: the domain workspace claim and the welcome email."""
        # Email ownership is now proven — honour a verified-owner domain claim
        await AuthService.auto_assign_domain_tenant(db, account)

        # Queue welcome email
        try:
            from src.tasks.email_tasks import send_welcome_email_task
            from src.utils.config_helper import get_app_base_url

            base_url = await get_app_base_url(db)
            send_welcome_email_task.delay(account_id=str(account.id), base_url=base_url)
            logger.info(f"Welcome email task queued for account {account.id}")
        except Exception as e:
            logger.error(f"Failed to queue welcome email: {e}")

    EMAIL_CHANGE_TTL_HOURS = 24

    @staticmethod
    async def email_in_use(db: AsyncSession, email: str, exclude_account_id: uuid.UUID | None = None) -> bool:
        """Case-insensitive: is ``email`` another account's address or its unexpired pending address?"""
        from sqlalchemy import and_, func, or_

        wanted = email.strip().lower()
        stmt = select(Account.id).where(
            or_(
                func.lower(Account.email) == wanted,
                and_(
                    func.lower(Account.pending_email) == wanted,
                    Account.pending_email_expires_at > datetime.now(UTC).isoformat(),
                ),
            )
        )
        if exclude_account_id is not None:
            stmt = stmt.where(Account.id != exclude_account_id)
        result = await db.execute(stmt.limit(1))
        return result.scalar_one_or_none() is not None

    @staticmethod
    async def request_email_change(db: AsyncSession, account: Account, new_email: str) -> str:
        """
        Start a two-step email change: remember the new address and return the confirmation token.

        ``account.email`` is NOT changed here; it changes only in confirm_email_change, once the
        link sent to the new address is opened. The caller commits and sends the emails.

        Raises:
            ValueError: if the address belongs to (or is pending for) another account
        """
        new_email = new_email.strip()
        if await AuthService.email_in_use(db, new_email, exclude_account_id=account.id):
            raise ValueError("This email address cannot be used")

        token = AuthService.generate_verification_token()
        account.pending_email = new_email
        account.pending_email_token = AuthService.hash_token(token)
        account.pending_email_expires_at = (
            datetime.now(UTC) + timedelta(hours=AuthService.EMAIL_CHANGE_TTL_HOURS)
        ).isoformat()
        return token

    @staticmethod
    async def confirm_email_change(db: AsyncSession, token: str) -> Account | dict | None:
        """
        Complete an email change with the token sent to the new address.

        Returns:
            The account on success, None for an unknown token, or the same
            ``verification_link_expired`` error dict verify_email returns.
        """
        if not token:
            return None
        result = await db.execute(
            select(Account).filter_by(pending_email_token=AuthService.hash_token(token)).with_for_update()
        )
        account = result.scalar_one_or_none()
        if not account or not account.pending_email:
            return None

        expired = True
        if account.pending_email_expires_at:
            expires_at = datetime.fromisoformat(account.pending_email_expires_at)
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            expired = datetime.now(UTC) > expires_at
        new_email = account.pending_email
        # The address may have been taken while the link was outstanding
        taken = not expired and await AuthService.email_in_use(db, new_email, exclude_account_id=account.id)

        account.pending_email = None
        account.pending_email_token = None
        account.pending_email_expires_at = None
        if expired or taken or account.status != AccountStatus.ACTIVE:
            await db.commit()
            return {
                "error": "verification_link_expired",
                "message": "This confirmation link has expired or can no longer be used. Please request the change again.",
            }

        old_email = account.email
        account.email = new_email
        account.email_verified_at = datetime.now(UTC).isoformat()
        await db.commit()
        await db.refresh(account)
        logger.info("Email change confirmed for account %s (was %s)", account.id, old_email)

        try:
            from src.config.redis import get_redis_async

            redis = get_redis_async()
            if redis:
                await redis.delete(f"me:{account.id}")
        except Exception:
            logger.debug("Could not clear cached /auth/me", exc_info=True)

        # The new address is proven — honour a verified-owner domain claim for it
        await AuthService.auto_assign_domain_tenant(db, account)
        return account

    @staticmethod
    async def generate_backup_codes(account_id: uuid.UUID, db: AsyncSession) -> list[str]:
        """
        Generate 8 single-use 2FA backup/recovery codes.

        SECURITY: Only the SHA-256 hashes are stored; plaintext codes are returned
        exactly once and must be saved by the user.

        Args:
            account_id: Account UUID
            db: Async database session

        Returns:
            List of 8 plaintext backup codes (shown to user once)
        """
        import hashlib as _hashlib

        result = await db.execute(select(Account).filter_by(id=account_id))
        account = result.scalar_one_or_none()
        if not account:
            raise ValueError("Account not found")

        codes = [secrets.token_hex(5).upper() for _ in range(8)]
        hashed = [_hashlib.sha256(c.encode()).hexdigest() for c in codes]

        account.two_factor_backup_codes = hashed
        await db.commit()

        return codes

    @staticmethod
    async def consume_backup_code(account_id: uuid.UUID, code: str, db: AsyncSession) -> bool:
        """
        Check and consume a 2FA backup code.

        SECURITY: Uses constant-time hash comparison; removes code after first use
        to prevent replay.

        Args:
            account_id: Account UUID
            code: Plaintext backup code supplied by the user
            db: Async database session

        Returns:
            True if code was valid and has been consumed, False otherwise
        """
        import hashlib as _hashlib

        result = await db.execute(select(Account).filter_by(id=account_id))
        account = result.scalar_one_or_none()
        if not account or not account.two_factor_backup_codes:
            return False

        stored: list[str] = account.two_factor_backup_codes if isinstance(account.two_factor_backup_codes, list) else []

        code_hash = _hashlib.sha256(code.upper().encode()).hexdigest()

        # Constant-time check across all stored hashes to prevent timing oracle
        matched_index = None
        for i, h in enumerate(stored):
            if secrets.compare_digest(h, code_hash):
                matched_index = i
                break

        if matched_index is None:
            return False

        # Consume the code (remove it so it cannot be reused)
        stored.pop(matched_index)
        account.two_factor_backup_codes = stored
        await db.commit()

        logger.info(f"2FA backup code consumed for account {account_id}")

        # SECURITY AUDIT: log every backup-code use so operators can detect abuse
        try:
            from src.models import TenantAccountJoin
            from src.services.activity.activity_log_service import ActivityLogService

            tenant_id = None
            result = await db.execute(select(TenantAccountJoin).filter_by(account_id=account_id).limit(1))
            membership = result.scalars().first()
            if membership:
                tenant_id = membership.tenant_id

            ActivityLogService.queue_activity(
                tenant_id=tenant_id,
                account_id=account_id,
                action="mfa_backup_code_used",
                resource_type="account",
                resource_id=account_id,
            )
        except Exception as _audit_exc:
            logger.warning(f"Failed to write mfa_backup_code_used audit log: {_audit_exc}")

        return True


def _has_totp(account) -> bool:
    enabled = getattr(account, "two_factor_enabled", False)
    if isinstance(enabled, str):
        enabled = enabled.lower() == "true"
    return bool(enabled) and bool(getattr(account, "two_factor_secret", None))


async def enforce_login_policies(
    db: AsyncSession,
    account: Account,
    client_ip: str | None,
    *,
    tenant_id: uuid.UUID | str,
    sso_tenant_id: uuid.UUID | str | None = None,
) -> None:
    """
    Apply ONE tenant's security policies before a session is issued for (or switched into) it.

    Policies are evaluated for the tenant the token will be scoped to, so one workspace's
    policy never locks an account out of its other workspaces.

    - force_saml: only a session opened by this tenant's own IdP (``sso_tenant_id``) may enter.
    - mfa_required: the account must have TOTP configured (it is then challenged at sign-in);
      a session opened by this tenant's IdP is exempt — MFA is the IdP's responsibility.
    - console_ip_allowlist: the client IP must match a non-empty allowlist (null / [] = no allowlist).

    Fails closed (503) if the policies cannot be read.

    Raises:
        HTTPException: 403 when a policy refuses the sign-in, 503 when policies are unavailable.
    """
    from fastapi import HTTPException, status

    from src.models.saml_config import SAMLConfig
    from src.services.agent_api.api_key_service import AgentApiKeyService

    tenant_id = uuid.UUID(str(tenant_id))
    via_tenant_sso = sso_tenant_id is not None and str(sso_tenant_id) == str(tenant_id)

    try:
        if not via_tenant_sso:
            saml_result = await db.execute(
                select(SAMLConfig.id)
                .filter(
                    SAMLConfig.tenant_id == tenant_id,
                    SAMLConfig.is_active.is_(True),
                    SAMLConfig.force_saml.is_(True),
                )
                .limit(1)
            )
            if saml_result.scalar_one_or_none() is not None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "saml_required",
                        "message": "This organization requires SAML SSO. Please sign in via your identity provider.",
                    },
                )

        tenant_result = await db.execute(select(Tenant).filter(Tenant.id == tenant_id))
        tenant = tenant_result.scalar_one_or_none()
        if tenant is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Workspace is not available")

        if not via_tenant_sso and str(tenant.mfa_required).lower() == "true" and not _has_totp(account):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "mfa_setup_required",
                    "message": "Your organization requires two-factor authentication. Please set up 2FA in your profile first.",
                },
            )

        allowlist = tenant.console_ip_allowlist
        if isinstance(allowlist, list | tuple) and len(allowlist) > 0:
            if not AgentApiKeyService._ip_matches_allowlist(client_ip or "", list(allowlist)):
                logger.warning("Login blocked by IP allowlist for tenant %s: client_ip=%s", tenant.id, client_ip)
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "ip_not_allowed",
                        "message": "Access denied: your IP address is not allowed for this workspace",
                    },
                )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error checking tenant %s login policies for account %s", tenant_id, account.id)
        raise HTTPException(status_code=503, detail="Authentication policy is temporarily unavailable")


def _policy_code(exc) -> str:
    return exc.detail.get("code", "") if isinstance(exc.detail, dict) else ""


async def select_login_tenant(
    db: AsyncSession,
    account: Account,
    client_ip: str | None,
    *,
    preferred_tenant_id: uuid.UUID | str | None = None,
) -> tuple[uuid.UUID | None, bool]:
    """
    Pick the workspace a new (non-SSO) session opens in: the first of the account's active
    workspaces — ``preferred_tenant_id`` first — whose login policies accept this sign-in.

    Returns:
        (tenant_id, mfa_setup_required). ``(None, False)`` for an account with no workspace.
        ``(None, True)`` when every workspace refuses and at least one only lacks 2FA setup:
        the caller issues a tenant-less session restricted to setting up 2FA.

    Raises:
        HTTPException: the preferred (else first) workspace's refusal when none accepts.
    """
    from fastapi import HTTPException

    try:
        tenants = await AuthService.get_account_tenants(db, account.id)
        tenant_ids = [str(t["tenant_id"]) for t in tenants]
    except Exception:
        # Fail closed: never issue a session when the workspaces (and their policies) cannot be read
        logger.exception("Error listing workspaces for login of account %s", account.id)
        raise HTTPException(status_code=503, detail="Authentication policy is temporarily unavailable")
    if not tenant_ids:
        return None, False
    if preferred_tenant_id is not None and str(preferred_tenant_id) in tenant_ids:
        tenant_ids.remove(str(preferred_tenant_id))
        tenant_ids.insert(0, str(preferred_tenant_id))

    errors: list[HTTPException] = []
    for tid in tenant_ids:
        try:
            await enforce_login_policies(db, account, client_ip, tenant_id=tid)
            return uuid.UUID(tid), False
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            errors.append(exc)

    if any(_policy_code(exc) == "mfa_setup_required" for exc in errors):
        return None, True
    raise errors[0]
