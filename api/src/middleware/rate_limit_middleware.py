"""
Rate limiting middleware for FastAPI.

Provides request rate limiting with Redis backend for distributed
rate limiting across multiple application instances.

NOTE: Uses pure ASGI pattern instead of BaseHTTPMiddleware to avoid
TaskGroup cancellation issues with async database sessions.
"""

import hashlib
import logging
import re
from collections.abc import Callable

from starlette.requests import Request as StarletteRequest
from starlette.responses import JSONResponse
from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.config.settings import settings
from src.services.performance.rate_limiter import RateLimitResult, get_rate_limiter
from src.utils.ip_utils import get_client_ip

logger = logging.getLogger(__name__)


class RateLimitMiddleware:
    """
    Pure ASGI Rate limiting middleware for FastAPI.

    Uses pure ASGI pattern to avoid BaseHTTPMiddleware TaskGroup cancellation issues.

    Features:
    - Redis-backed distributed rate limiting
    - Configurable limits per endpoint
    - The client-IP bucket is per route (``/share/{token}``), not per concrete path, so trying many values of a
      path parameter is counted in one bucket. Paths that match no route share one bucket per IP.
    - Every request is counted against the client IP. A credential in the request is not validated yet when
      this middleware runs, so it can only ADD a second, per-credential bucket; it never replaces the IP one
      (otherwise a random ``X-API-Key`` per request would mean a fresh bucket per request).
    - Auth-sensitive paths are IP-keyed at their plain limit and keep limiting when Redis is down
    - Proper HTTP headers (X-RateLimit-*)
    """

    # Default limits
    DEFAULT_REQUESTS = 100
    DEFAULT_WINDOW = 60  # seconds

    # Endpoint-specific limits
    ENDPOINT_LIMITS = {
        # Auth endpoints — strict to limit brute-force and credential stuffing.
        # Account lockout (Redis-based) runs on top of this for additional protection.
        "/console/api/auth/signin": {"requests": 10, "window": 60},
        "/console/api/auth/login": {"requests": 10, "window": 60},
        "/console/api/auth/signup": {"requests": 5, "window": 60},
        "/console/api/auth/register": {"requests": 5, "window": 60},
        "/console/api/auth/forgot-password": {"requests": 5, "window": 60},
        "/console/api/auth/resend-verification": {"requests": 3, "window": 60},
        "/console/api/auth/verify-email": {"requests": 10, "window": 60},
        "/console/api/auth/refresh": {"requests": 20, "window": 60},
        # Chat endpoints - more restrictive
        "/api/v1/agents/": {"requests": 60, "window": 60},
        "/v1/chat/": {"requests": 30, "window": 60},
        # File upload - very restrictive
        "/console/api/files/upload": {"requests": 20, "window": 60},
        "/api/v1/files/upload": {"requests": 20, "window": 60},
        "/api/v1/data-analysis/upload": {"requests": 10, "window": 60},
        # Charts and data analysis - moderate (expensive JSONB + DB operations)
        "/api/v1/charts": {"requests": 60, "window": 60},
        "/api/v1/data-analysis/query-database": {"requests": 15, "window": 60},
        "/api/v1/data-analysis/query-data-source": {"requests": 15, "window": 60},
        "/api/v1/database-connections": {"requests": 20, "window": 60},
        "/api/v1/custom-tools": {"requests": 20, "window": 60},
        # Public webhook endpoints - moderate
        "/webhook/": {"requests": 100, "window": 60},
        # Health check - very permissive
        "/health": {"requests": 1000, "window": 60},
    }

    # Unauthenticated, abuse-prone endpoints (credential guessing, account/mail/checkout spam). Always limited per
    # client IP, on the rule's name rather than the exact path so a path suffix cannot open a fresh bucket, and
    # limited in-process when Redis is unavailable. (pattern, bucket name, requests, window)
    AUTH_SENSITIVE_RULES = [
        (re.compile(r"^/console/api/auth/(signin|login)(/|$)"), "auth:signin", 10, 60),
        (re.compile(r"^/console/api/auth/(signup|register)(/|$)"), "auth:signup", 5, 60),
        (re.compile(r"^/console/api/auth/forgot-password(/|$)"), "auth:forgot-password", 5, 60),
        (re.compile(r"^/console/api/auth/reset-password(/|$)"), "auth:reset-password", 10, 60),
        (re.compile(r"^/console/api/auth/resend-verification(/|$)"), "auth:resend-verification", 3, 60),
        (re.compile(r"^/console/api/auth/verify-email(/|$)"), "auth:verify-email", 10, 60),
        (re.compile(r"^/console/api/auth/refresh(/|$)"), "auth:refresh", 20, 60),
        (re.compile(r"^/console/api/auth/extension/token(/|$)"), "auth:extension-token", 20, 60),
        (re.compile(r"^/api/v1/auth/token-exchange(/|$)"), "auth:token-exchange", 20, 60),
        (re.compile(r"^/api/public/discount-codes/validate(/|$)"), "public:discount-validate", 20, 60),
        (re.compile(r"^/api/public/agents/checkout/token(/|$)"), "public:checkout-token", 30, 60),
        (re.compile(r"^/api/public/agents/[^/]+/checkout(/|$)"), "public:guest-checkout", 10, 60),
        (re.compile(r"^/api/v1/contact(/|$)"), "public:contact", 5, 60),
        # Widget chat creates the visitor's session. The widget key is public, so each visitor IP gets the
        # plain limit; the per-key bucket below still caps the widget as a whole, as before.
        (re.compile(r"^(/api/v1)?/widgets/chat$"), "widget:chat", 100, 60),
        # Reached without a session and guarded only by a token from an e-mail: guessing the token, or replaying
        # the request to change state, must stay limited when Redis is down.
        (re.compile(r"^/console/api/auth/confirm-email-change(/|$)"), "auth:confirm-email-change", 10, 60),
        (re.compile(r"^/api/v1/teams/invitations/accept(/|$)"), "team:invitation-accept", 10, 60),
        (re.compile(r"^/api/v1/agent-subscriptions/confirm(/|$)"), "public:subscription-confirm", 30, 60),
        (re.compile(r"^/unsubscribe(/|$)"), "public:unsubscribe", 30, 60),
        # Single sign-on. Each call costs an identity-provider round trip or a signature check, and the callbacks
        # take a code or assertion from the request. A whole company signs in from one address, so the limit is
        # well above what one office produces and far below what guessing or flooding needs.
        (re.compile(r"^/api/v1/sso/(okta|oidc)/login(/|$)"), "sso:login", 300, 60),
        (re.compile(r"^/api/v1/sso/(okta|oidc)/callback(/|$)"), "sso:callback", 300, 60),
        (re.compile(r"^/console/api/auth/saml/[^/]+/login(/|$)"), "sso:saml-login", 300, 60),
        (re.compile(r"^/console/api/auth/saml/[^/]+/(acs|slo)(/|$)"), "sso:saml-callback", 300, 60),
    ]

    # Inbound provider webhooks (Slack, Telegram, WhatsApp, Teams, generic agent webhooks). A provider delivers
    # for every bot from a handful of addresses, so these keep one bucket per bot (the concrete path) rather than
    # one per route, which would make all bots of a provider share a single limit.
    PROVIDER_WEBHOOK_ROUTE = re.compile(r"^/api/webhooks/|/webhook(/|$)")

    # Bucket for paths that match no route (scans for files and endpoints that do not exist)
    UNMATCHED_ROUTE_KEY = "unmatched"

    # Used only when the app's routes cannot be read: path segments that look like an id or a token
    _ID_SEGMENT = re.compile(
        r"^(\d+|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[A-Za-z0-9_\-.~=]{16,})$"
    )

    # Paths to exclude from rate limiting
    EXCLUDED_PATHS = [
        "/api/v1/docs",
        "/api/v1/redoc",
        "/api/v1/openapi.json",
        "/health",
        "/api/health",
        "/live",
        "/ready",
    ]

    def __init__(
        self,
        app: ASGIApp,
        default_requests: int = DEFAULT_REQUESTS,
        default_window: int = DEFAULT_WINDOW,
        enabled: bool = True,
        key_func: Callable[[StarletteRequest], str] | None = None,
    ):
        """
        Initialize rate limiting middleware.

        Args:
            app: ASGI application
            default_requests: Default max requests per window
            default_window: Default window size in seconds
            enabled: Whether rate limiting is enabled
            key_func: Optional custom function to extract rate limit key
        """
        self.app = app
        self.default_requests = default_requests
        self.default_window = default_window
        self.enabled = enabled
        self._custom_key_func = key_func
        self.key_func = key_func or self._default_key_func
        self.rate_limiter = get_rate_limiter()

        logger.info(
            f"Rate limit middleware initialized: enabled={enabled}, default={default_requests} req/{default_window}s"
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Skip if disabled
        if not self.enabled:
            await self.app(scope, receive, send)
            return

        # Create a request object for header access
        request = StarletteRequest(scope, receive, send)
        path = scope.get("path", "")
        method = scope.get("method", "GET")

        # Skip OPTIONS requests (CORS preflight)
        if method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        # Skip excluded paths
        if self._should_skip_path(path):
            await self.app(scope, receive, send)
            return

        # Get limits for this path
        max_requests, window = self._get_limit_for_path(path)

        if self._custom_key_func is not None:
            # A deployment that supplies its own key function keeps a single bucket on that key
            buckets = [(f"{self._custom_key_func(request)}:{path}", max_requests, window, False)]
        else:
            buckets = self._buckets_for(request, path, max_requests, window, self._route_key(scope, path))

        # Check every bucket (async — does not block the event loop). The request passes only if all allow it;
        # the headers report the bucket with the least room left.
        result: RateLimitResult | None = None
        for bucket_key, bucket_requests, bucket_window, fail_closed in buckets:
            checked = await self.rate_limiter.check(
                key=bucket_key,
                max_requests=bucket_requests,
                window=bucket_window,
                fail_closed=fail_closed,
            )
            if not checked.allowed:
                # Rate limited - return 429
                logger.warning(
                    f"Rate limit exceeded | key={bucket_key} path={path} method={method} "
                    f"limit={bucket_requests}/{bucket_window}s retry_after={checked.retry_after:.1f}s"
                )

                response = JSONResponse(
                    status_code=429,
                    content={
                        "code": "rate_limit_exceeded",
                        "message": "Too many requests. Please slow down.",
                        "retry_after": checked.retry_after,
                    },
                    headers=checked.to_headers(),
                )
                await response(scope, receive, send)
                return
            if result is None or checked.remaining < result.remaining:
                result = checked
        key = buckets[0][0]

        # Downgraded to DEBUG — at production volume this INFO log generated thousands
        # of log lines per minute and added measurable I/O overhead
        if path.startswith("/api/v1/agents/"):
            logger.debug(
                f"Rate limit OK | key={key} path={path} method={method} remaining={result.remaining}/{max_requests}"
            )

        # Add rate limit headers to response
        rate_limit_headers = [
            (header_name.lower().encode(), str(header_value).encode())
            for header_name, header_value in result.to_headers().items()
        ]

        async def send_with_rate_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.extend(rate_limit_headers)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_rate_headers)

    def _buckets_for(
        self, request: StarletteRequest, path: str, max_requests: int, window: int, route_key: str | None = None
    ) -> list[tuple[str, int, int, bool]]:
        """
        The buckets a request is counted against, as (key, max_requests, window, fail_closed).

        - Auth-sensitive path: the client IP at the rule's limit, kept working without Redis.
        - No credential: the client IP at the path's limit, per route.
        - With a credential: the credential at the path's limit (unchanged, so a valid key gets the same limit as
          before) plus the client IP at ``rate_limit_ip_burst_multiplier`` times that limit, per route, which is
          what bounds a client that sends a different made-up credential on every request.

        The client-IP buckets are keyed on ``route_key`` (see ``_route_key``), never on the concrete path: a path
        parameter (share token, session id, agent id) would otherwise give a fresh bucket per value.
        """
        if route_key is None:
            route_key = self._route_key(request.scope, path)
        ip_key = self._default_key_func(request)
        credential_key = self._credential_key(request)
        buckets: list[tuple[str, int, int, bool]] = []

        sensitive = self._sensitive_rule(path)
        if sensitive is not None:
            name, max_requests, window = sensitive
            buckets.append((f"{ip_key}:{name}", max_requests, window, True))
        elif credential_key is None:
            buckets.append((f"{ip_key}:{route_key}", max_requests, window, False))
        else:
            multiplier = max(1, int(settings.rate_limit_ip_burst_multiplier))
            buckets.append((f"{ip_key}:shared:{route_key}", max_requests * multiplier, window, False))

        if credential_key is not None:
            buckets.append((f"{credential_key}:{path}", max_requests, window, False))
        return buckets

    def _route_key(self, scope: Scope, path: str) -> str:
        """
        What the client-IP bucket is keyed on: the template of the route the request will be dispatched to
        (``/api/v1/public/share/{token}``), so every value of a path parameter lands in the same bucket.

        This middleware runs before routing, so the route is looked up here in the app's own route table, the same
        way the router will (first full match, else first match on the path alone). A path that matches no route
        gets one shared key. Provider webhooks keep their concrete path (see ``PROVIDER_WEBHOOK_ROUTE``).
        """
        routes = getattr(getattr(scope.get("app"), "router", None), "routes", None)
        if routes is None:
            # No route table to ask (the middleware is used on its own): collapse id-like segments instead
            template = "/".join("{id}" if self._ID_SEGMENT.match(segment) else segment for segment in path.split("/"))
        else:
            template = self._match_route(routes, scope)
            if template is None:
                return self.UNMATCHED_ROUTE_KEY
        if self.PROVIDER_WEBHOOK_ROUTE.search(template):
            return path
        return template

    def _match_route(self, routes, scope: Scope) -> str | None:
        """The path template of the route that matches the request, or None."""
        partial: str | None = None
        for route in routes:
            try:
                match, child_scope = route.matches(scope)
            except Exception:
                continue
            if match == Match.NONE:
                continue
            template = getattr(route, "path", None) or getattr(route, "path_format", None) or ""
            sub_routes = getattr(route, "routes", None)
            if sub_routes and match == Match.FULL:
                # A mounted app or router: its own routes decide, below the mount prefix
                inner = self._match_route(sub_routes, {**scope, **child_scope})
                return f"{template}{inner}" if inner is not None else f"{template}/*"
            if match == Match.FULL:
                return template
            if partial is None:
                partial = template  # path matches, method does not: still that route's bucket
        return partial

    def _sensitive_rule(self, path: str) -> tuple[str, int, int] | None:
        """(bucket name, max_requests, window) when the path is auth-sensitive."""
        for pattern, name, requests, window in self.AUTH_SENSITIVE_RULES:
            if pattern.match(path):
                return name, requests, window
        return None

    def _credential_key(self, request: StarletteRequest) -> str | None:
        """
        A key for the credential the request carries, or None. The credential has NOT been validated here, so
        this key may only be used for an additional bucket, never instead of the client-IP one.
        """
        # SHA-256 gives a stable, privacy-preserving key. Python's built-in hash() is randomized per process
        # (PYTHONHASHSEED) so it changes on every restart, which would reset per-key Redis counters.
        authorization = request.headers.get("Authorization", "")
        api_key = request.headers.get("X-API-Key") or (
            authorization[7:] if authorization[:7].lower() == "bearer " else authorization
        )
        if api_key and len(api_key) > 10:
            key_hash = hashlib.sha256(api_key.encode(), usedforsecurity=False).hexdigest()[:16]
            return f"apikey:{key_hash}"

        # Identity set on the request by an earlier (validating) layer, when there is one
        user_id = getattr(request.state, "user_id", None)
        if user_id:
            return f"user:{user_id}"
        tenant_id = getattr(request.state, "tenant_id", None)
        if tenant_id:
            return f"tenant:{tenant_id}"
        return None

    def _default_key_func(self, request: StarletteRequest) -> str:
        """
        The rate limit key every request is counted against: the client IP, resolved through trusted proxies only.

        Args:
            request: Starlette request

        Returns:
            Rate limit key
        """
        direct_ip = request.client.host if request.client else "unknown"
        client_ip = get_client_ip(
            direct_ip=direct_ip,
            forwarded_for=request.headers.get("X-Forwarded-For"),
            real_ip=request.headers.get("X-Real-IP"),
        )
        return f"ip:{client_ip}"

    def _get_limit_for_path(self, path: str) -> tuple[int, int]:
        """
        Get rate limit for a specific path.

        Args:
            path: Request path

        Returns:
            Tuple of (max_requests, window_seconds)
        """
        # Check endpoint-specific limits
        for prefix, limits in self.ENDPOINT_LIMITS.items():
            if path.startswith(prefix):
                return limits["requests"], limits["window"]

        return self.default_requests, self.default_window

    def _should_skip_path(self, path: str) -> bool:
        """Check if path should skip rate limiting."""
        for excluded in self.EXCLUDED_PATHS:
            if path.startswith(excluded):
                return True
        return False


def create_rate_limit_middleware(
    enabled: bool = True,
    default_requests: int = RateLimitMiddleware.DEFAULT_REQUESTS,
    default_window: int = RateLimitMiddleware.DEFAULT_WINDOW,
):
    """
    Factory function to create rate limit middleware.

    Usage:
        app.add_middleware(
            RateLimitMiddleware,
            **create_rate_limit_middleware(enabled=True)
        )

    Args:
        enabled: Whether to enable rate limiting
        default_requests: Default max requests per window
        default_window: Default window size in seconds

    Returns:
        Dictionary of middleware kwargs
    """
    return {
        "enabled": enabled,
        "default_requests": default_requests,
        "default_window": default_window,
    }
