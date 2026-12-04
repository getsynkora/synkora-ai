"""Unit tests for src/middleware/plan_restriction_middleware.py (all I/O mocked)."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.middleware import plan_restriction_middleware as mod
from src.middleware.plan_restriction_middleware import PlanRestrictionMiddleware
from src.models.tenant import TenantType
from src.services.billing import PlanRestrictionError
from src.services.billing.plan_restriction_service import (
    SubscriptionCancelledError,
    SubscriptionExpiredError,
    SubscriptionSuspendedError,
)

TENANT_ID = uuid.uuid4()


class _Collector:
    def __init__(self):
        self.messages = []

    async def __call__(self, message):
        self.messages.append(message)

    @property
    def status(self):
        return self.messages[0]["status"]

    @property
    def json(self):
        return json.loads(b"".join(m.get("body", b"") for m in self.messages[1:]))


class _App:
    def __init__(self, error=None):
        self.calls = 0
        self.error = error

    async def __call__(self, scope, receive, send):
        self.calls += 1
        if self.error:
            raise self.error
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})


async def _receive():
    return {"type": "http.request", "body": b"", "more_body": False}


def _scope(path, method="GET", headers=None):
    return {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": headers or [],
        "server": ("testserver", 80),
        "scheme": "http",
    }


def _request(authorization=None):
    headers = {"Authorization": authorization} if authorization is not None else {}
    return SimpleNamespace(headers=headers)


class _Env:
    """Patches every collaborator of the middleware and exposes the mocks."""

    def __init__(self, tenant_type=None, cached=None, redis_available=True):
        self.db = AsyncMock()
        tenant_result = MagicMock()
        tenant = SimpleNamespace(tenant_type=tenant_type) if tenant_type is not None else None
        tenant_result.scalar_one_or_none.return_value = tenant
        self.db.execute.return_value = tenant_result
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=self.db)
        ctx.__aexit__ = AsyncMock(return_value=False)
        self.session_factory = MagicMock(return_value=MagicMock(return_value=ctx))

        self.service = MagicMock()
        self.service.check_subscription_validity = AsyncMock()
        self.service.enforce_feature_access = AsyncMock()
        self.service.enforce_agent_limit = AsyncMock()

        self.redis = AsyncMock() if redis_available else None
        if self.redis is not None:
            self.redis.get.return_value = cached
            self.redis.set.return_value = True

        self._patches = [
            patch.object(mod, "extract_tenant_id_from_request", return_value=TENANT_ID),
            patch.object(mod, "get_async_session_factory", self.session_factory),
            patch.object(mod, "PlanRestrictionService", return_value=self.service),
            patch("src.config.redis.get_redis_async", return_value=self.redis),
        ]

    def __enter__(self):
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False


async def _run(scope, app=None):
    app = app or _App()
    send = _Collector()
    await PlanRestrictionMiddleware(app)(scope, _receive, send)
    return app, send


# --------------------------------------------------------------------------- helpers


class TestExtractTenantId:
    def test_no_authorization_header(self):
        assert mod.extract_tenant_id_from_request(_request()) is None

    def test_too_many_parts(self):
        assert mod.extract_tenant_id_from_request(_request("Bearer a b")) is None

    def test_bare_token_is_accepted(self):
        payload = {"type": "access", "ver": 1, "tenant_id": str(TENANT_ID)}
        with patch.object(mod.AuthService, "decode_token", return_value=payload) as decode:
            assert mod.extract_tenant_id_from_request(_request("rawtoken")) == TENANT_ID
        decode.assert_called_once_with("rawtoken")

    def test_bearer_token(self):
        payload = {"type": "access", "tenant_id": str(TENANT_ID)}
        with patch.object(mod.AuthService, "decode_token", return_value=payload) as decode:
            assert mod.extract_tenant_id_from_request(_request("Bearer tok")) == TENANT_ID
        decode.assert_called_once_with("tok")

    @pytest.mark.parametrize(
        "payload",
        [
            {"type": "refresh", "tenant_id": str(TENANT_ID)},
            {"type": "access", "ver": "1", "tenant_id": str(TENANT_ID)},
            {"type": "access", mod.MFA_SETUP_CLAIM: True, "tenant_id": str(TENANT_ID)},
            {"type": "access", "tenant_id": str(TENANT_ID), mod.SSO_TENANT_CLAIM: str(uuid.uuid4())},
            {"type": "access"},
            {"type": "access", "tenant_id": "not-a-uuid"},
        ],
    )
    def test_tokens_that_do_not_name_a_tenant(self, payload):
        with patch.object(mod.AuthService, "decode_token", return_value=payload):
            assert mod.extract_tenant_id_from_request(_request("Bearer tok")) is None

    def test_sso_session_for_same_tenant(self):
        payload = {"type": "access", "tenant_id": str(TENANT_ID), mod.SSO_TENANT_CLAIM: str(TENANT_ID)}
        with patch.object(mod.AuthService, "decode_token", return_value=payload):
            assert mod.extract_tenant_id_from_request(_request("Bearer tok")) == TENANT_ID

    def test_undecodable_token(self):
        with patch.object(mod.AuthService, "decode_token", side_effect=mod.jwt.InvalidTokenError("bad")):
            assert mod.extract_tenant_id_from_request(_request("Bearer tok")) is None


class TestCorsResponse:
    def test_allowlisted_origin_is_echoed(self):
        fake_settings = SimpleNamespace(cors_origins=["https://app.example.com", "*"], is_development=False)
        with patch.object(mod, "settings", fake_settings):
            response = mod.create_cors_json_response("https://app.example.com", 403, {"success": False})
            other = mod.create_cors_json_response("https://evil.example", 403, {"success": False})
            wildcard = mod.create_cors_json_response("*", 403, {"success": False})
        assert response.status_code == 403
        assert response.headers["access-control-allow-origin"] == "https://app.example.com"
        assert response.headers["access-control-allow-credentials"] == "true"
        assert response.headers["vary"] == "Origin"
        assert "access-control-allow-origin" not in other.headers
        assert "access-control-allow-origin" not in wildcard.headers
        assert "access-control-allow-origin" not in mod.create_cors_json_response(None, 500, {}).headers

    def test_development_fallback_origins(self):
        dev = SimpleNamespace(cors_origins=["*"], is_development=True)
        prod = SimpleNamespace(cors_origins=[], is_development=False)
        with patch.object(mod, "settings", dev):
            assert mod._allowed_cors_origin("http://localhost:3005") == "http://localhost:3005"
            assert mod._allowed_cors_origin("https://app.example.com") is None
        with patch.object(mod, "settings", prod):
            assert mod._allowed_cors_origin("http://localhost:3005") is None


class TestCreateLock:
    async def test_no_redis_means_no_lock(self):
        with patch("src.config.redis.get_redis_async", return_value=None):
            assert await mod._acquire_create_lock(TENANT_ID, "agent") is None

    async def test_acquires_lock(self):
        redis = AsyncMock()
        redis.set.return_value = True
        with patch("src.config.redis.get_redis_async", return_value=redis):
            lock = await mod._acquire_create_lock(TENANT_ID, "agent")
        assert lock[0] is redis
        assert lock[1] == f"plan_create_lock:{TENANT_ID}:agent"
        redis.set.assert_awaited_once_with(lock[1], lock[2], nx=True, ex=mod._CREATE_LOCK_TTL_SECONDS)

    async def test_waits_then_acquires(self):
        redis = AsyncMock()
        redis.set.side_effect = [False, False, True]
        with (
            patch("src.config.redis.get_redis_async", return_value=redis),
            patch.object(mod.asyncio, "sleep", AsyncMock()) as sleep,
        ):
            lock = await mod._acquire_create_lock(TENANT_ID, "agent")
        assert lock is not None
        assert sleep.await_count == 2

    async def test_wait_runs_out(self):
        redis = AsyncMock()
        redis.set.return_value = False
        with (
            patch("src.config.redis.get_redis_async", return_value=redis),
            patch.object(mod, "_CREATE_LOCK_WAIT_SECONDS", -1),
            patch.object(mod.asyncio, "sleep", AsyncMock()) as sleep,
        ):
            assert await mod._acquire_create_lock(TENANT_ID, "agent") is None
        sleep.assert_not_awaited()

    async def test_redis_error_means_no_lock(self):
        redis = AsyncMock()
        redis.set.side_effect = ConnectionError("down")
        with patch("src.config.redis.get_redis_async", return_value=redis):
            assert await mod._acquire_create_lock(TENANT_ID, "agent") is None

    async def test_release(self):
        redis = AsyncMock()
        await mod._release_create_lock(None)
        await mod._release_create_lock((redis, "k", "tok"))
        redis.eval.assert_awaited_once_with(mod._RELEASE_CREATE_LOCK, 1, "k", "tok")
        redis.eval.side_effect = ConnectionError("down")
        assert await mod._release_create_lock((redis, "k", "tok")) is None

    async def test_cache_plan_check(self):
        redis = AsyncMock()
        with patch("src.config.redis.get_redis_async", return_value=redis):
            await mod._cache_plan_check("plan_check:x", [None, None, None])
        redis.setex.assert_awaited_once_with("plan_check:x", 300, "[null, null, null]")
        redis.setex.side_effect = ConnectionError("down")
        with patch("src.config.redis.get_redis_async", return_value=redis):
            assert await mod._cache_plan_check("plan_check:x", []) is None

    def test_is_create_route(self):
        assert mod._is_create_route("/api/v1/agents/") is True
        assert mod._is_create_route("/api/v1/agents/abc/clone") is False


# --------------------------------------------------------------------------- middleware


class TestPassThrough:
    async def test_non_http_scope(self):
        app = _App()
        await PlanRestrictionMiddleware(app)({"type": "websocket"}, _receive, _Collector())
        assert app.calls == 1

    async def test_unrestricted_path(self):
        with _Env() as env:
            app, send = await _run(_scope("/api/v1/profile"))
        assert send.status == 200
        env.session_factory.assert_not_called()

    @pytest.mark.parametrize(
        "path", ["/api/v1/agents/chat/stream", "/api/v1/agents/abc/tools", "/api/v1/agents/abc/clone"]
    )
    async def test_excluded_agent_sub_paths_are_not_resource_limited(self, path):
        with _Env() as env:
            app, send = await _run(_scope(path, "POST"))
        assert send.status == 200
        env.session_factory.assert_not_called()

    async def test_unauthenticated_request_is_left_to_auth_layer(self):
        with _Env() as env, patch.object(mod, "extract_tenant_id_from_request", return_value=None):
            app, send = await _run(_scope("/api/v1/agents", "POST"))
        assert send.status == 200
        env.session_factory.assert_not_called()


class TestFeatureAccess:
    async def test_cached_pass_skips_db(self):
        with _Env(cached="[null, null, null]") as env:
            app, send = await _run(_scope("/api/v1/activity-logs"))
        assert send.status == 200
        env.redis.get.assert_awaited_once_with(f"plan_check:{TENANT_ID}:audit_logs")
        env.session_factory.assert_not_called()

    async def test_cached_denial_is_enforced(self):
        cached = json.dumps(["Upgrade to use SSO", "FEATURE_NOT_AVAILABLE", "feature_access"])
        with _Env(cached=cached):
            app, send = await _run(_scope("/api/v1/sso/okta/config"))
        assert app.calls == 0
        assert send.status == 403
        assert send.json == {"success": False, "message": "Upgrade to use SSO", "error_code": "FEATURE_NOT_AVAILABLE"}

    async def test_platform_tenant_is_exempt_and_result_cached(self):
        with _Env(tenant_type=TenantType.PLATFORM) as env:
            app, send = await _run(_scope("/api/v1/analytics/advanced"))
        assert send.status == 200
        env.service.check_subscription_validity.assert_not_awaited()
        key, ttl, value = env.redis.setex.await_args.args
        assert key == f"plan_check:{TENANT_ID}:advanced_analytics"
        assert json.loads(value) == [None, None, None]
        env.db.close.assert_awaited_once()

    async def test_feature_allowed_and_cached(self):
        with _Env(redis_available=False) as env:
            app, send = await _run(_scope("/api/v1/agents/abc/webhooks"))
        assert send.status == 200
        env.service.check_subscription_validity.assert_awaited_once_with(TENANT_ID)
        env.service.enforce_feature_access.assert_awaited_once_with(TENANT_ID, "webhooks")

    async def test_feature_denied(self):
        with _Env() as env:
            env.service.enforce_feature_access.side_effect = PlanRestrictionError("Custom domains need Pro")
            app, send = await _run(_scope("/api/v1/agents/abc/domains"))
        assert app.calls == 0
        assert send.status == 403
        assert send.json["error_code"] == "FEATURE_NOT_AVAILABLE"
        assert send.json["message"] == "Custom domains need Pro"
        assert json.loads(env.redis.setex.await_args.args[2])[2] == "feature_access"

    async def test_redis_read_error_falls_back_to_db(self):
        with _Env() as env:
            env.redis.get.side_effect = ConnectionError("down")
            app, send = await _run(_scope("/api/v1/activity-logs"))
        assert send.status == 200
        env.service.enforce_feature_access.assert_awaited_once_with(TENANT_ID, "audit_logs")

    @pytest.mark.parametrize(
        ("error", "code"),
        [
            (SubscriptionExpiredError("expired!"), "SUBSCRIPTION_EXPIRED"),
            (SubscriptionCancelledError("cancelled!"), "SUBSCRIPTION_CANCELLED"),
            (SubscriptionSuspendedError("suspended!"), "SUBSCRIPTION_SUSPENDED"),
        ],
    )
    async def test_invalid_subscription_returns_402(self, error, code):
        with _Env() as env:
            env.service.check_subscription_validity.side_effect = error
            app, send = await _run(_scope("/api/v1/activity-logs"))
        assert app.calls == 0
        assert send.status == 402
        assert send.json == {"success": False, "message": str(error), "error_code": code}
        assert json.loads(env.redis.setex.await_args.args[2])[1] == code
        env.service.enforce_feature_access.assert_not_awaited()


class TestResourceLimits:
    async def test_create_within_limit_takes_and_releases_lock(self):
        with _Env() as env:
            app, send = await _run(_scope("/api/v1/agents", "POST"))
        assert send.status == 200
        env.service.enforce_agent_limit.assert_awaited_once_with(TENANT_ID)
        env.redis.set.assert_awaited_once()
        lock_key = env.redis.set.await_args.args[0]
        assert lock_key == f"plan_create_lock:{TENANT_ID}:agent"
        assert env.redis.eval.await_args.args[2] == lock_key
        # resource-limit checks are never served from or written to the cache
        env.redis.get.assert_not_awaited()
        env.redis.setex.assert_not_awaited()

    async def test_limit_reached_returns_403_and_releases_lock(self):
        with _Env() as env:
            env.service.enforce_agent_limit.side_effect = PlanRestrictionError("Agent limit reached")
            app, send = await _run(_scope("/api/v1/agents", "POST"))
        assert app.calls == 0
        assert send.status == 403
        assert send.json == {"success": False, "message": "Agent limit reached", "error_code": "PLAN_LIMIT_REACHED"}
        env.redis.eval.assert_awaited_once()

    @pytest.mark.parametrize(
        "error",
        [SubscriptionExpiredError("e"), SubscriptionCancelledError("c"), SubscriptionSuspendedError("s")],
    )
    async def test_invalid_subscription_on_create_is_not_cached(self, error):
        with _Env() as env:
            env.service.check_subscription_validity.side_effect = error
            app, send = await _run(_scope("/api/v1/agents", "POST"))
        assert send.status == 402
        env.redis.setex.assert_not_awaited()

    async def test_platform_tenant_create_is_not_cached(self):
        with _Env(tenant_type=TenantType.PLATFORM) as env:
            app, send = await _run(_scope("/api/v1/agents", "POST"))
        assert send.status == 200
        env.service.enforce_agent_limit.assert_not_awaited()
        env.redis.setex.assert_not_awaited()

    async def test_feature_denied_on_create_is_not_cached(self):
        with _Env() as env:
            env.service.enforce_knowledge_base_limit = AsyncMock()
            env.service.enforce_feature_access.side_effect = PlanRestrictionError("KBs need Pro")
            app, send = await _run(_scope("/api/v1/knowledge-bases", "POST"))
        assert send.status == 403
        assert send.json["error_code"] == "FEATURE_NOT_AVAILABLE"
        env.service.enforce_knowledge_base_limit.assert_awaited_once_with(TENANT_ID)
        env.redis.setex.assert_not_awaited()

    async def test_unexpected_error_fails_closed(self):
        with _Env() as env:
            env.service.check_subscription_validity.side_effect = RuntimeError("db exploded")
            app, send = await _run(_scope("/api/v1/agents", "POST"))
        assert app.calls == 0
        assert send.status == 500
        assert send.json["error_code"] == "SUBSCRIPTION_CHECK_FAILED"
        env.db.close.assert_awaited_once()
        env.redis.eval.assert_awaited_once()
