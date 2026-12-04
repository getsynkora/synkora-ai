"""Rate limiting: an unvalidated credential must never replace the client-IP bucket."""

import secrets
from unittest.mock import MagicMock, patch

import pytest

from src.middleware.rate_limit_middleware import RateLimitMiddleware
from src.services.performance.rate_limiter import RateLimiter, RateLimitResult


class FakeLimiter:
    """Counts per key in memory, like Redis would."""

    def __init__(self):
        self.counts: dict[str, int] = {}
        self.calls: list[tuple[str, int, bool]] = []

    async def check(self, key, max_requests=None, window=None, fail_closed=False):
        self.calls.append((key, max_requests, fail_closed))
        self.counts[key] = self.counts.get(key, 0) + 1
        allowed = self.counts[key] <= max_requests
        return RateLimitResult(
            allowed=allowed,
            remaining=max(0, max_requests - self.counts[key]),
            reset_time=0.0,
            retry_after=None if allowed else 1.0,
        )


async def _call(middleware, path, headers=None, client_ip="203.0.113.9", method="POST"):
    sent = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware.app = app
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": (client_ip, 1234),
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await middleware(scope, receive, send)
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


@pytest.fixture
def limiter():
    return FakeLimiter()


@pytest.fixture
def middleware(limiter):
    with patch("src.middleware.rate_limit_middleware.get_rate_limiter", return_value=limiter):
        return RateLimitMiddleware(MagicMock())


class TestRandomCredentialDoesNotOpenAFreshBucket:
    @pytest.mark.parametrize(
        "path",
        [
            "/console/api/auth/signin",
            "/console/api/auth/signup",
            "/console/api/auth/forgot-password",
            "/console/api/auth/reset-password",
            "/api/public/discount-codes/validate",
            "/api/public/agents/some-agent/checkout",
            "/api/v1/contact",
        ],
    )
    async def test_auth_sensitive_paths_are_limited_per_ip_whatever_header_is_sent(self, middleware, path):
        limit = middleware._sensitive_rule(path)[1]
        statuses = [
            await _call(middleware, path, headers={"X-API-Key": secrets.token_hex(16)}) for _ in range(limit + 3)
        ]
        assert statuses[:limit] == [200] * limit
        assert statuses[limit:] == [429] * 3

    async def test_random_bearer_tokens_are_bounded_too(self, middleware):
        statuses = [
            await _call(
                middleware, "/console/api/auth/signin", headers={"Authorization": f"Bearer {secrets.token_hex(16)}"}
            )
            for _ in range(12)
        ]
        assert statuses.count(429) == 2

    async def test_a_path_suffix_does_not_open_a_fresh_bucket(self, middleware):
        for _ in range(10):
            assert await _call(middleware, "/console/api/auth/signin") == 200
        assert await _call(middleware, "/console/api/auth/signin/") == 429

    async def test_sensitive_paths_keep_limiting_when_redis_is_down(self, middleware, limiter):
        await _call(middleware, "/console/api/auth/signin")
        await _call(middleware, "/api/v1/agents/x/chat", headers={"X-API-Key": "a-valid-looking-key-123"})
        by_key = {key: fail_closed for key, _, fail_closed in limiter.calls}
        assert by_key["ip:203.0.113.9:auth:signin"] is True
        assert not any(fc for key, fc in by_key.items() if "auth:signin" not in key)

    async def test_random_keys_on_a_general_path_share_one_ip_bucket(self, middleware):
        path = "/api/v1/some/resource"  # default 100/min; IP bucket = 100 x multiplier(20)
        statuses = [
            await _call(middleware, path, headers={"X-API-Key": secrets.token_hex(16)}, method="GET")
            for _ in range(2003)
        ]
        assert statuses.count(200) == 2000
        assert statuses[-3:] == [429] * 3


class TestLegitimateTrafficIsNotThrottledHarder:
    async def test_one_key_keeps_its_existing_per_key_limit(self, middleware):
        path = "/api/v1/agents/support/chat"  # 60/min per key, as before
        headers = {"X-API-Key": "customer-backend-key-0001"}
        statuses = [await _call(middleware, path, headers=headers) for _ in range(61)]
        assert statuses == [200] * 60 + [429]

    async def test_many_valid_keys_from_one_server_ip_each_get_the_full_limit(self, middleware):
        path = "/api/v1/agents/support/chat"
        for n in range(10):  # ten customers' keys behind one backend IP
            headers = {"X-API-Key": f"customer-backend-key-{n:04d}"}
            assert [await _call(middleware, path, headers=headers) for _ in range(60)] == [200] * 60

    async def test_requests_without_a_credential_use_the_plain_ip_bucket_as_before(self, middleware, limiter):
        await _call(middleware, "/api/v1/some/resource", method="GET")
        assert limiter.calls == [("ip:203.0.113.9:/api/v1/some/resource", 100, False)]

    async def test_same_key_from_two_ips_shares_the_per_key_bucket(self, middleware, limiter):
        headers = {"X-API-Key": "customer-backend-key-0001"}
        await _call(middleware, "/api/v1/x", headers=headers, client_ip="203.0.113.1")
        await _call(middleware, "/api/v1/x", headers=headers, client_ip="203.0.113.2")
        credential_keys = [k for k, _, _ in limiter.calls if k.startswith("apikey:")]
        assert len(credential_keys) == 2 and len(set(credential_keys)) == 1


class TestLimiterWithoutRedis:
    async def test_general_checks_still_fail_open(self):
        limiter = RateLimiter()
        with patch.object(limiter, "_get_redis", return_value=None):
            results = [await limiter.check("ip:1.2.3.4:/x", max_requests=2, window=60) for _ in range(5)]
        assert all(r.allowed for r in results)

    async def test_fail_closed_checks_are_limited_in_process(self):
        limiter = RateLimiter()
        with patch.object(limiter, "_get_redis", return_value=None):
            results = [
                await limiter.check("ip:1.2.3.4:auth:signin", max_requests=2, window=60, fail_closed=True)
                for _ in range(4)
            ]
        assert [r.allowed for r in results] == [True, True, False, False]
        assert results[-1].retry_after

    async def test_a_redis_error_also_falls_back_for_fail_closed_checks(self):
        limiter = RateLimiter()
        broken = MagicMock()
        broken.pipeline.side_effect = ConnectionError("down")
        with patch.object(limiter, "_get_redis", return_value=broken):
            closed = [await limiter.check("k", max_requests=1, window=60, fail_closed=True) for _ in range(2)]
            opened = [await limiter.check("k2", max_requests=1, window=60) for _ in range(2)]
        assert [r.allowed for r in closed] == [True, False]
        assert all(r.allowed for r in opened)

    def test_the_in_process_table_is_bounded(self):
        limiter = RateLimiter()
        limiter.LOCAL_MAX_KEYS = 5
        for n in range(20):
            limiter._check_local(f"k{n}", 1, 60)
        assert len(limiter._local) == 5
