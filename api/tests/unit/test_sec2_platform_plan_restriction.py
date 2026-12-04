"""Plan restriction middleware: allowlisted CORS on its own responses, and one create at a time per tenant."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.middleware import plan_restriction_middleware as module
from src.middleware.plan_restriction_middleware import PlanRestrictionMiddleware, create_cors_json_response


class TestCorsOnMiddlewareResponses:
    @pytest.fixture(autouse=True)
    def _origins(self):
        with patch.object(type(module.settings), "cors_origins", ["https://app.example.com"]):
            yield

    def test_an_allowlisted_origin_is_echoed_with_credentials(self):
        response = create_cors_json_response("https://app.example.com", 403, {})
        assert response.headers["access-control-allow-origin"] == "https://app.example.com"
        assert response.headers["access-control-allow-credentials"] == "true"
        assert response.headers["vary"] == "Origin"

    @pytest.mark.parametrize("origin", ["https://evil.example", "null", "*", None, ""])
    def test_any_other_origin_gets_no_cors_headers(self, origin):
        response = create_cors_json_response(origin, 403, {})
        assert "access-control-allow-origin" not in response.headers
        assert "access-control-allow-credentials" not in response.headers

    def test_a_wildcard_in_the_config_never_allows_credentials(self):
        with (
            patch.object(type(module.settings), "cors_origins", ["*"]),
            patch.object(type(module.settings), "is_development", False),
        ):
            assert module._allowed_cors_origin("https://evil.example") is None

    def test_development_falls_back_to_the_local_frontends_only(self):
        with (
            patch.object(type(module.settings), "cors_origins", []),
            patch.object(type(module.settings), "is_development", True),
        ):
            assert module._allowed_cors_origin("http://localhost:3005") == "http://localhost:3005"
            assert module._allowed_cors_origin("https://evil.example") is None


class FakeRedis:
    def __init__(self):
        self.store = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def eval(self, script, numkeys, key, token):
        if self.store.get(key) == token:
            del self.store[key]
            return 1
        return 0


class TestCreateLock:
    def test_only_the_collection_endpoints_are_locked(self):
        assert module._is_create_route("/api/v1/agents")
        assert module._is_create_route("/api/v1/agents/")
        assert module._is_create_route("/api/v1/teams/invite")
        assert not module._is_create_route("/api/v1/agents/my-agent/chat")
        assert not module._is_create_route("/api/v1/knowledge-bases/123/documents")

    async def test_the_lock_is_per_tenant_and_resource_and_released_by_its_owner_only(self):
        redis = FakeRedis()
        tenant = uuid4()
        with patch("src.config.redis.get_redis_async", return_value=redis):
            first = await module._acquire_create_lock(tenant, "agent")
            other_resource = await module._acquire_create_lock(tenant, "widget")
            other_tenant = await module._acquire_create_lock(uuid4(), "agent")
        assert first and other_resource and other_tenant
        await module._release_create_lock((redis, first[1], "someone-else"))
        assert first[1] in redis.store
        await module._release_create_lock(first)
        assert first[1] not in redis.store

    async def test_without_redis_the_request_proceeds_unlocked(self):
        with patch("src.config.redis.get_redis_async", return_value=None):
            assert await module._acquire_create_lock(uuid4(), "agent") is None
        await module._release_create_lock(None)

    async def test_a_wait_that_runs_out_proceeds_instead_of_blocking_the_tenant(self):
        redis = FakeRedis()
        tenant = uuid4()
        with (
            patch("src.config.redis.get_redis_async", return_value=redis),
            patch.object(module, "_CREATE_LOCK_WAIT_SECONDS", 0.1),
        ):
            assert await module._acquire_create_lock(tenant, "agent")
            assert await module._acquire_create_lock(tenant, "agent") is None

    async def test_parallel_creates_for_one_tenant_run_one_at_a_time(self):
        """The count and the handler's insert of one request finish before the next request counts."""
        redis = FakeRedis()
        tenant = uuid4()
        created = []  # rows "inserted" by the handler
        limit = 1
        order = []

        async def check(self_or_none=None):
            return None

        class FakeRestrictions:
            def __init__(self, db):
                pass

            async def check_subscription_validity(self, tenant_id):
                return None

            async def enforce_agent_limit(self, tenant_id):
                order.append("count")
                await asyncio.sleep(0)
                if len(created) >= limit:
                    raise module.PlanRestrictionError("Agent limit reached")

            async def enforce_feature_access(self, tenant_id, feature):
                return None

        async def app(scope, receive, send):
            await asyncio.sleep(0.01)  # the insert commits some time after the count
            created.append(1)
            order.append("insert")
            await send({"type": "http.response.start", "status": 201, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        db = MagicMock()
        db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None)))
        db.close = AsyncMock()
        session_cm = MagicMock()
        session_cm.__aenter__ = AsyncMock(return_value=db)
        session_cm.__aexit__ = AsyncMock(return_value=False)

        async def request():
            statuses = []

            async def send(message):
                if message["type"] == "http.response.start":
                    statuses.append(message["status"])

            scope = {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/agents",
                "headers": [(b"authorization", b"Bearer token")],
                "query_string": b"",
            }
            await PlanRestrictionMiddleware(app)(scope, AsyncMock(), send)
            return statuses[0]

        with (
            patch("src.config.redis.get_redis_async", return_value=redis),
            patch.object(module, "extract_tenant_id_from_request", return_value=tenant),
            patch.object(module, "get_async_session_factory", return_value=lambda: session_cm),
            patch.object(module, "PlanRestrictionService", FakeRestrictions),
        ):
            statuses = await asyncio.gather(*[request() for _ in range(5)])

        assert sorted(statuses) == [201, 403, 403, 403, 403]
        assert len(created) == limit
        assert order[:2] == ["count", "insert"]
        assert not redis.store  # every lock was released
