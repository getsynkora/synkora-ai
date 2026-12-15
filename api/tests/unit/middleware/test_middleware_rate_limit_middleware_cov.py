"""Unit tests for the ASGI dispatch paths of src/middleware/rate_limit_middleware.py."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.middleware.rate_limit_middleware import RateLimitMiddleware


class _Collector:
    def __init__(self):
        self.messages = []

    async def __call__(self, message):
        self.messages.append(message)

    @property
    def status(self):
        return self.messages[0]["status"]

    @property
    def headers(self):
        return {k.decode().lower(): v.decode() for k, v in self.messages[0]["headers"]}


async def _receive():
    return {"type": "http.request", "body": b"", "more_body": False}


def _scope(path="/api/v1/things", method="GET", headers=None, **extra):
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": headers or [],
        "client": ("9.9.9.9", 1111),
        "server": ("testserver", 80),
        "scheme": "http",
    }
    scope.update(extra)
    return scope


def _result(allowed=True, remaining=5, retry_after=0.0):
    result = MagicMock()
    result.allowed = allowed
    result.remaining = remaining
    result.retry_after = retry_after
    result.to_headers.return_value = {"X-RateLimit-Remaining": str(remaining), "X-RateLimit-Reset": "60"}
    return result


@pytest.fixture
def limiter():
    limiter = MagicMock()
    limiter.check = AsyncMock(return_value=_result())
    with patch("src.middleware.rate_limit_middleware.get_rate_limiter", return_value=limiter):
        yield limiter


class _App:
    def __init__(self):
        self.calls = 0

    async def __call__(self, scope, receive, send):
        self.calls += 1
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": [(b"x-app", b"1")]})
            await send({"type": "http.response.body", "body": b"ok"})


async def test_non_http_scope_is_not_limited(limiter):
    app = _App()
    await RateLimitMiddleware(app)({"type": "lifespan"}, _receive, _Collector())
    assert app.calls == 1
    limiter.check.assert_not_awaited()


async def test_disabled_middleware_passes_through(limiter):
    app, send = _App(), _Collector()
    await RateLimitMiddleware(app, enabled=False)(_scope(), _receive, send)
    assert send.status == 200
    assert "x-ratelimit-remaining" not in send.headers
    limiter.check.assert_not_awaited()


async def test_options_requests_are_skipped(limiter):
    app, send = _App(), _Collector()
    await RateLimitMiddleware(app)(_scope(method="OPTIONS"), _receive, send)
    assert app.calls == 1
    limiter.check.assert_not_awaited()


async def test_excluded_paths_are_skipped(limiter):
    app, send = _App(), _Collector()
    await RateLimitMiddleware(app)(_scope(path="/api/v1/docs"), _receive, send)
    assert send.status == 200
    limiter.check.assert_not_awaited()


async def test_custom_key_func_uses_single_bucket(limiter):
    app, send = _App(), _Collector()
    mw = RateLimitMiddleware(app, default_requests=7, default_window=30, key_func=lambda request: "custom-key")
    await mw(_scope(path="/api/v1/things"), _receive, send)
    limiter.check.assert_awaited_once_with(
        key="custom-key:/api/v1/things", max_requests=7, window=30, fail_closed=False
    )
    assert send.status == 200
    assert send.headers["x-ratelimit-remaining"] == "5"
    assert send.headers["x-app"] == "1"


async def test_rate_limited_request_gets_429(limiter):
    limiter.check.return_value = _result(allowed=False, remaining=0, retry_after=12.5)
    app, send = _App(), _Collector()
    await RateLimitMiddleware(app)(_scope(), _receive, send)
    assert app.calls == 0
    assert send.status == 429
    body = json.loads(b"".join(m.get("body", b"") for m in send.messages[1:]))
    assert body == {
        "code": "rate_limit_exceeded",
        "message": "Too many requests. Please slow down.",
        "retry_after": 12.5,
    }
    assert send.headers["x-ratelimit-remaining"] == "0"


async def test_credential_request_reports_tightest_bucket(limiter):
    limiter.check.side_effect = [_result(remaining=50), _result(remaining=3)]
    app, send = _App(), _Collector()
    headers = [(b"x-api-key", b"sk_live_abcdefghijklmnop")]
    await RateLimitMiddleware(app)(_scope(path="/api/v1/agents/123", headers=headers), _receive, send)
    assert limiter.check.await_count == 2
    keys = [call.kwargs["key"] for call in limiter.check.await_args_list]
    # the client-IP bucket is per route, not per id in the path
    assert ":shared:/api/v1/agents/{id}" in keys[0]
    assert keys[1].startswith("apikey:")
    assert "sk_live_abcdefghijklmnop" not in keys[1]
    assert send.headers["x-ratelimit-remaining"] == "3"


def test_credential_key_falls_back_to_request_state(limiter):
    mw = RateLimitMiddleware(_App())
    request = SimpleNamespace(headers={}, state=SimpleNamespace(user_id=None, tenant_id="t-1"))
    assert mw._credential_key(request) == "tenant:t-1"
    request = SimpleNamespace(headers={}, state=SimpleNamespace(user_id="u-1", tenant_id="t-1"))
    assert mw._credential_key(request) == "user:u-1"
    request = SimpleNamespace(headers={"Authorization": "short"}, state=SimpleNamespace())
    assert mw._credential_key(request) is None
