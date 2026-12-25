"""Unit tests for src/middleware/cors_middleware.py."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.middleware import cors_middleware as mod
from src.middleware.cors_middleware import DynamicCORSMiddleware

DASHBOARD = "https://app.example.com"
WIDGET_KEY = "swk_" + "z" * 40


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

    @property
    def body(self):
        return b"".join(m.get("body", b"") for m in self.messages[1:])


async def _receive():
    return {"type": "http.request", "body": b"", "more_body": False}


async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": [(b"x-app", b"1")]})
    await send({"type": "http.response.body", "body": b"ok"})


def _scope(path="/api/v1/agents", method="GET", **headers):
    raw = [(k.replace("_", "-").lower().encode(), v.encode()) for k, v in headers.items()]
    return {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": raw,
        "server": ("testserver", 80),
        "scheme": "http",
    }


def _mw(**kw):
    kw.setdefault("dashboard_origins", [DASHBOARD])
    return DynamicCORSMiddleware(_ok_app, **kw)


async def _call(mw, scope):
    send = _Collector()
    await mw(scope, _receive, send)
    return send


def _session_factory(db=None):
    db = db or AsyncMock()
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return lambda: lambda: ctx


@pytest.fixture
def redis_async():
    redis = AsyncMock()
    redis.get.return_value = None
    with patch("src.config.redis.get_redis_async", return_value=redis):
        yield redis


class TestInit:
    @pytest.mark.parametrize("env", ["production", "PROD", "staging"])
    def test_wildcard_rejected_in_production_like_envs(self, monkeypatch, env):
        monkeypatch.setenv("APP_ENV", env)
        with pytest.raises(RuntimeError, match="explicit origins"):
            DynamicCORSMiddleware(_ok_app, dashboard_origins=["*"])

    def test_wildcard_allowed_in_development(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "development")
        mw = DynamicCORSMiddleware(_ok_app, dashboard_origins=["*"])
        assert mw._validate_dashboard_origin("https://anything.dev") == "*"
        assert mw.allow_methods == ["*"]
        assert mw.allow_headers == ["*"]


class TestSimpleRequests:
    async def test_non_http_scope_passes_through(self):
        seen = []

        async def app(scope, receive, send):
            seen.append(scope["type"])

        await DynamicCORSMiddleware(app)({"type": "websocket"}, _receive, _Collector())
        assert seen == ["websocket"]

    async def test_dashboard_origin_gets_credentialed_cors_headers(self):
        send = await _call(_mw(expose_headers=["X-Request-ID", "Server-Timing"]), _scope(origin=DASHBOARD))
        assert send.status == 200
        assert send.headers["access-control-allow-origin"] == DASHBOARD
        assert send.headers["access-control-allow-credentials"] == "true"
        assert send.headers["access-control-expose-headers"] == "X-Request-ID, Server-Timing"
        assert send.headers["x-app"] == "1"
        assert send.body == b"ok"

    async def test_unknown_origin_gets_no_cors_headers(self):
        send = await _call(_mw(), _scope(origin="https://evil.example"))
        assert send.status == 200
        assert "access-control-allow-origin" not in send.headers

    async def test_no_origin_header(self):
        send = await _call(_mw(), _scope())
        assert send.status == 200
        assert "access-control-allow-origin" not in send.headers

    async def test_wildcard_dashboard_never_sends_credentials(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "development")
        send = await _call(_mw(dashboard_origins=["*"]), _scope(origin="https://anything.dev"))
        assert send.headers["access-control-allow-origin"] == "*"
        assert "access-control-allow-credentials" not in send.headers

    async def test_public_open_route_reflects_origin_without_credentials(self):
        path = "/api/v1/public/typesafe-playground/abc/evaluate"
        send = await _call(_mw(), _scope(path=path, method="POST", origin="https://third.party"))
        assert send.headers["access-control-allow-origin"] == "https://third.party"
        assert "access-control-allow-credentials" not in send.headers

    async def test_widget_route_uses_widget_validation(self):
        mw = _mw()
        scope = _scope(
            path="/api/v1/widgets/chat", method="POST", origin="https://shop.io", x_widget_api_key=WIDGET_KEY
        )
        with patch.object(mw, "_validate_widget_origin", AsyncMock(return_value="https://shop.io")) as validate:
            send = await _call(mw, scope)
        validate.assert_awaited_once_with(WIDGET_KEY, "https://shop.io")
        assert send.headers["access-control-allow-origin"] == "https://shop.io"
        assert "access-control-allow-credentials" not in send.headers

    async def test_widget_key_on_non_widget_route_is_ignored(self):
        mw = _mw()
        scope = _scope(path="/api/v1/agents", origin="https://shop.io", x_widget_api_key=WIDGET_KEY)
        with patch.object(mw, "_validate_widget_origin", AsyncMock(return_value="https://shop.io")) as validate:
            send = await _call(mw, scope)
        validate.assert_not_awaited()
        assert "access-control-allow-origin" not in send.headers


@pytest.mark.parametrize(
    ("path", "public"),
    [
        ("/api/v1/widgets/sessions", True),
        ("/api/v1/widgets/sessions/abc", True),  # a user deleting one of their chats
        ("/api/v1/widgets/sessions/abc/close", True),
        ("/api/v1/widgets/usage", True),
        ("/api/v1/widgets/abc", False),  # managing a widget stays dashboard-only
        ("/api/v1/widgets/sessions/abc/messages", False),
    ],
)
def test_which_widget_routes_embedding_sites_may_call(path, public):
    request = SimpleNamespace(url=SimpleNamespace(path=path))
    assert DynamicCORSMiddleware._is_widget_route(request) is public


class TestPreflight:
    async def test_preflight_without_origin_is_forbidden(self):
        send = await _call(_mw(), _scope(method="OPTIONS"))
        assert send.status == 403
        assert send.body == b"Origin not allowed"

    async def test_preflight_unknown_origin_is_forbidden(self):
        send = await _call(_mw(), _scope(method="OPTIONS", origin="https://evil.example"))
        assert send.status == 403

    async def test_preflight_dashboard_origin_reflects_requested_headers(self):
        scope = _scope(
            method="OPTIONS",
            origin=DASHBOARD,
            access_control_request_method="DELETE",
            access_control_request_headers="authorization, x-custom",
        )
        send = await _call(_mw(max_age=120), scope)
        assert send.status == 200
        assert send.headers["access-control-allow-origin"] == DASHBOARD
        assert send.headers["access-control-max-age"] == "120"
        assert send.headers["access-control-allow-methods"] == "*"
        assert send.headers["access-control-allow-headers"] == "authorization, x-custom"

    async def test_preflight_disallowed_method(self):
        scope = _scope(method="OPTIONS", origin=DASHBOARD, access_control_request_method="DELETE")
        send = await _call(_mw(allow_methods=["GET", "POST"]), scope)
        assert send.status == 403
        assert send.body == b"Method not allowed"

    async def test_preflight_explicit_methods_and_headers(self):
        scope = _scope(
            method="OPTIONS",
            origin=DASHBOARD,
            access_control_request_method="POST",
            access_control_request_headers="x-anything",
        )
        send = await _call(_mw(allow_methods=["GET", "POST"], allow_headers=["Authorization", "Content-Type"]), scope)
        assert send.status == 200
        assert send.headers["access-control-allow-methods"] == "GET, POST"
        assert send.headers["access-control-allow-headers"] == "Authorization, Content-Type"

    async def test_widget_preflight_allows_any_origin_without_credentials(self):
        scope = _scope(
            path="/api/v1/widgets/config",
            method="OPTIONS",
            origin="https://shop.io",
            access_control_request_headers="Content-Type, X-Widget-API-Key",
        )
        send = await _call(_mw(), scope)
        assert send.status == 200
        assert send.headers["access-control-allow-origin"] == "https://shop.io"
        assert "access-control-allow-credentials" not in send.headers


class TestValidateWidgetOrigin:
    def _widget(self, allowed_domains):
        return SimpleNamespace(id=uuid.uuid4(), allowed_domains=allowed_domains)

    async def test_cached_allow_and_cached_deny_skip_db(self, redis_async):
        mw = _mw()
        factory = MagicMock()
        with patch.object(mod, "get_async_session_factory", factory):
            redis_async.get.return_value = "https://shop.io"
            assert await mw._validate_widget_origin(WIDGET_KEY, "https://shop.io") == "https://shop.io"
            redis_async.get.return_value = ""
            assert await mw._validate_widget_origin(WIDGET_KEY, "https://shop.io") is None
        factory.assert_not_called()
        cache_key = redis_async.get.await_args.args[0]
        assert cache_key.startswith("cors:widget:")
        assert WIDGET_KEY not in cache_key

    async def test_unknown_widget_is_denied_and_denial_cached(self, redis_async):
        mw = _mw()
        with (
            patch.object(mod, "get_async_session_factory", _session_factory()),
            patch("src.middleware.widget_auth.WidgetAuthMiddleware.validate_api_key", AsyncMock(return_value=None)),
        ):
            assert await mw._validate_widget_origin(WIDGET_KEY, "https://shop.io") is None
        key, ttl, value = redis_async.setex.await_args.args
        assert (ttl, value) == (mw._WIDGET_CORS_CACHE_TTL, "")
        assert key == redis_async.get.await_args.args[0]

    @pytest.mark.parametrize("domains", [None, [], ["*"]])
    async def test_unrestricted_widget_allows_origin(self, redis_async, domains):
        mw = _mw()
        validate = AsyncMock(return_value=self._widget(domains))
        with (
            patch.object(mod, "get_async_session_factory", _session_factory()),
            patch("src.middleware.widget_auth.WidgetAuthMiddleware.validate_api_key", validate),
        ):
            assert await mw._validate_widget_origin(WIDGET_KEY, "https://shop.io") == "https://shop.io"
        assert redis_async.setex.await_args.args[2] == "https://shop.io"

    async def test_restricted_widget_matches_allowed_domain(self, redis_async):
        mw = _mw()
        validate = AsyncMock(return_value=self._widget(["other.com", "*.shop.io"]))
        with (
            patch.object(mod, "get_async_session_factory", _session_factory()),
            patch("src.middleware.widget_auth.WidgetAuthMiddleware.validate_api_key", validate),
        ):
            assert await mw._validate_widget_origin(WIDGET_KEY, "https://a.shop.io") == "https://a.shop.io"
            assert await mw._validate_widget_origin(WIDGET_KEY, "https://evil.com") is None

    async def test_redis_failures_degrade_to_db_lookup(self):
        mw = _mw()
        validate = AsyncMock(return_value=self._widget([]))
        with (
            patch("src.config.redis.get_redis_async", side_effect=ConnectionError("down")),
            patch.object(mod, "get_async_session_factory", _session_factory()),
            patch("src.middleware.widget_auth.WidgetAuthMiddleware.validate_api_key", validate),
        ):
            assert await mw._validate_widget_origin(WIDGET_KEY, "https://shop.io") == "https://shop.io"
        validate.assert_awaited_once()

    async def test_db_error_denies_without_caching(self, redis_async):
        mw = _mw()
        validate = AsyncMock(side_effect=RuntimeError("db down"))
        with (
            patch.object(mod, "get_async_session_factory", _session_factory()),
            patch("src.middleware.widget_auth.WidgetAuthMiddleware.validate_api_key", validate),
        ):
            assert await mw._validate_widget_origin(WIDGET_KEY, "https://shop.io") is None
        redis_async.setex.assert_not_awaited()


class TestDomainHelpers:
    def test_extract_host(self):
        mw = _mw()
        assert mw._extract_host("https://shop.io:8443/path") == "shop.io:8443"
        assert mw._extract_host("shop.io/path") == "shop.io"

    @pytest.mark.parametrize(
        ("host", "allowed", "expected"),
        [
            ("shop.io", "shop.io", True),
            ("shop.io:3000", "shop.io", True),
            ("shop.io", "shop.io:3000", True),
            ("a.shop.io", "*.shop.io", True),
            ("shop.io:8080", "*.shop.io", True),
            ("evilshop.io", "*.shop.io", False),
            ("other.io", "shop.io", False),
        ],
    )
    def test_match_domain(self, host, allowed, expected):
        assert _mw()._match_domain(host, allowed) is expected

    def test_build_cors_headers_without_credentials(self):
        headers = dict(_mw(allow_credentials=False)._build_cors_headers(DASHBOARD))
        assert headers[b"access-control-allow-origin"] == DASHBOARD.encode()
        assert b"access-control-allow-credentials" not in headers
