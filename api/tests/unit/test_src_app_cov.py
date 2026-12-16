"""Coverage tests for src/app.py (application factory, lifespan, middleware, handlers)."""

import asyncio
import json
import logging
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import src.app as app_mod
from src.core.database import get_async_db
from src.core.errors import BadRequestError

_TOUCHED_LOGGERS = [
    "",
    "sqlalchemy.pool",
    "sqlalchemy.pool.base",
    "slack_sdk",
    "slack_sdk.socket_mode",
    "slack_sdk.socket_mode.aiohttp",
    "slack_sdk.socket_mode.builtin",
    "slack_sdk.web.async_client",
    "slack_sdk.web.base_client",
    "LiteLLM",
    "LiteLLM Router",
    "LiteLLM Proxy",
]


@pytest.fixture
def restore_logging():
    """Snapshot and restore logger state mutated by setup_logging()/lifespan()."""
    snapshot = {}
    for name in _TOUCHED_LOGGERS:
        lg = logging.getLogger(name)
        snapshot[name] = (lg.level, list(lg.handlers), list(lg.filters))
    yield
    for name, (level, handlers, filters) in snapshot.items():
        lg = logging.getLogger(name)
        lg.setLevel(level)
        lg.handlers[:] = handlers
        lg.filters[:] = filters


def _settings(**overrides):
    s = MagicMock()
    s.is_development = False
    s.is_production = False
    s.app_env = "test"
    s.app_debug = False
    s.app_version = "9.9.9"
    s.sentry_dsn = None
    s.sentry_environment = None
    s.audit_chain_secret = "secret"
    s.redis_url = "redis://localhost:6379/0"
    s.encryption_key = "enc-key"
    s.cors_origins = ["https://app.example.com"]
    s.rate_limit_enabled = True
    s.metrics_auth_token = None
    for key, value in overrides.items():
        setattr(s, key, value)
    return s


# --------------------------------------------------------------------------
# RequestSizeLimitMiddleware
# --------------------------------------------------------------------------


def _http_scope(path="/api/v1/thing", content_length=None, client=("1.2.3.4", 1234)):
    headers = []
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    return {"type": "http", "method": "POST", "path": path, "headers": headers, "client": client}


class _Sender:
    def __init__(self):
        self.messages = []

    async def __call__(self, message):
        self.messages.append(message)

    @property
    def status(self):
        return next(m["status"] for m in self.messages if m["type"] == "http.response.start")

    @property
    def body(self):
        return json.loads(b"".join(m.get("body", b"") for m in self.messages if m["type"] == "http.response.body"))


def _receiver(*bodies):
    queue = [{"type": "http.request", "body": b, "more_body": i < len(bodies) - 1} for i, b in enumerate(bodies)]

    async def receive():
        return queue.pop(0) if queue else {"type": "http.disconnect"}

    return receive


async def _ok_response(send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


class TestRequestSizeLimitMiddleware:
    async def test_non_http_scope_passes_through(self):
        inner = AsyncMock()
        scope, receive, send = {"type": "websocket"}, AsyncMock(), AsyncMock()

        await app_mod.RequestSizeLimitMiddleware(inner)(scope, receive, send)

        inner.assert_awaited_once_with(scope, receive, send)

    async def test_content_length_over_limit_returns_413(self):
        inner = AsyncMock()
        send = _Sender()
        scope = _http_scope(content_length=app_mod.MAX_REQUEST_BODY_SIZE + 1)

        await app_mod.RequestSizeLimitMiddleware(inner)(scope, _receiver(), send)

        inner.assert_not_awaited()
        assert send.status == 413
        assert send.body["error"] == "Request body too large"
        assert send.body["max_size_bytes"] == app_mod.MAX_REQUEST_BODY_SIZE

    async def test_content_length_over_limit_without_client(self):
        send = _Sender()
        scope = _http_scope(content_length=app_mod.MAX_REQUEST_BODY_SIZE + 1, client=None)

        await app_mod.RequestSizeLimitMiddleware(AsyncMock())(scope, _receiver(), send)

        assert send.status == 413

    async def test_upload_paths_get_50mb_limit(self):
        send = _Sender()
        inner = AsyncMock()
        mw = app_mod.RequestSizeLimitMiddleware(inner)

        # 20MB is over the default limit but under the upload limit
        await mw(_http_scope("/api/v1/files/upload", content_length=20 * 1024 * 1024), _receiver(), send)
        inner.assert_awaited_once()

        await mw(_http_scope("/api/v1/files/upload", content_length=51 * 1024 * 1024), _receiver(), send)
        assert send.status == 413
        assert send.body["max_size_bytes"] == 50 * 1024 * 1024
        assert send.body["detail"] == "Maximum request size is 50MB"

    async def test_invalid_content_length_is_ignored(self):
        send = _Sender()

        async def inner(scope, receive, send):
            message = await receive()
            assert message["body"] == b"abc"
            await _ok_response(send)

        await app_mod.RequestSizeLimitMiddleware(inner)(_http_scope(content_length="abc"), _receiver(b"abc"), send)

        assert send.status == 200

    async def test_streamed_body_over_limit_rejected(self):
        send = _Sender()

        async def inner(scope, receive, send):
            while True:
                await receive()

        with patch.object(app_mod, "MAX_REQUEST_BODY_SIZE", 5):
            await app_mod.RequestSizeLimitMiddleware(inner)(_http_scope(), _receiver(b"abc", b"defg"), send)

        assert send.status == 413
        assert send.body == {"detail": "Request body too large"}

    async def test_handler_swallowing_size_error_still_gets_413(self):
        send = _Sender()
        seen = []

        async def inner(scope, receive, send):
            try:
                await receive()
            except HTTPException as exc:
                seen.append(exc.status_code)
            # A second read after the limit tripped must fail too
            with pytest.raises(HTTPException):
                await receive()
            await _ok_response(send)

        with patch.object(app_mod, "MAX_REQUEST_BODY_SIZE", 2):
            await app_mod.RequestSizeLimitMiddleware(inner)(_http_scope(), _receiver(b"abcdef"), send)

        assert seen == [413]
        starts = [m for m in send.messages if m["type"] == "http.response.start"]
        assert len(starts) == 1
        assert starts[0]["status"] == 413

    async def test_unrelated_app_error_propagates(self):
        async def inner(scope, receive, send):
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            await app_mod.RequestSizeLimitMiddleware(inner)(_http_scope(), _receiver(), _Sender())

    async def test_small_body_passes_through(self):
        send = _Sender()

        async def inner(scope, receive, send):
            assert (await receive())["body"] == b"ok"
            assert (await receive())["type"] == "http.disconnect"
            await _ok_response(send)

        await app_mod.RequestSizeLimitMiddleware(inner)(_http_scope(content_length=2), _receiver(b"ok"), send)

        assert send.status == 200


# --------------------------------------------------------------------------
# lifespan
# --------------------------------------------------------------------------


class _Lifespan:
    """Patches every external dependency touched by lifespan()."""

    def __init__(self, settings):
        self.settings = settings
        self.session = MagicMock()
        self.session.execute = AsyncMock()
        session_cm = MagicMock()
        session_cm.__aenter__ = AsyncMock(return_value=self.session)
        session_cm.__aexit__ = AsyncMock(return_value=False)
        self.session_factory = MagicMock(return_value=session_cm)
        self.redis = MagicMock()
        self.redis.keys = AsyncMock(return_value=[])
        self.redis.delete = AsyncMock()
        self.connection_manager = MagicMock()
        self.connection_manager.start_redis_subscriber = AsyncMock()
        self.connection_manager.stop_redis_subscriber = AsyncMock()
        self.connection_manager.ping_connections = AsyncMock(return_value=0)
        self.agent_cache = MagicMock()
        self.agent_cache.start_invalidation_subscriber = AsyncMock()
        self.agent_cache.stop_invalidation_subscriber = AsyncMock()
        self.mcp = MagicMock()
        self.mcp.close_all = AsyncMock()
        self.mocks: dict[str, MagicMock] = {}
        self._stack = ExitStack()

    def _p(self, name, target, **kwargs):
        self.mocks[name] = self._stack.enter_context(patch(target, **kwargs))

    def __enter__(self):
        import litellm

        self._stack.enter_context(patch.object(litellm, "suppress_debug_info", litellm.suppress_debug_info))
        self._stack.enter_context(patch.object(litellm, "set_verbose", litellm.set_verbose))
        self._stack.enter_context(patch.object(app_mod, "settings", self.settings))
        self._p("setup_logging", "src.app.setup_logging")
        self._p("init_db", "src.app.init_db")
        self._p("session_factory", "src.core.database.get_async_session_factory", return_value=self.session_factory)
        self._p("get_redis_async", "src.config.redis.get_redis_async", return_value=self.redis)
        self._p("setup_agent_trace", "src.services.agents.agent_trace_setup.setup_agent_trace", new_callable=AsyncMock)
        self._p("set_encryption_key", "src.services.agents.security.set_encryption_key")
        self._p("connection_manager", "src.core.websocket.connection_manager", new=self.connection_manager)
        self._p("ws_auth", "src.services.websocket_auth_service.setup_websocket_authorization")
        self._p("get_agent_cache", "src.services.cache.agent_cache_service.get_agent_cache")
        self.mocks["get_agent_cache"].return_value = self.agent_cache
        self._p("mcp", "src.services.mcp.mcp_client_manager", new=self.mcp)
        self._p("close_async_db", "src.core.database.close_async_db", new_callable=AsyncMock)
        self._p("close_db", "src.core.database.close_db")
        self._p("close_redis", "src.config.redis.close_redis")
        self._p("close_redis_async", "src.config.redis.close_redis_async", new_callable=AsyncMock)
        self._p("close_vector_db_pool", "src.services.performance.connection_pool.close_vector_db_pool")
        self._p("close_all_clients", "src.core.http_client.close_all_clients", new_callable=AsyncMock)
        self._p("close_http_clients", "src.services.oauth.http_client.close_http_clients", new_callable=AsyncMock)
        self._p("close_llm_client_pool", "src.services.performance.llm_client_pool.close_llm_client_pool")
        # Capture the WS ping-loop coroutine instead of scheduling a real 30s-sleep task.
        self._p("create_task", "asyncio.create_task")
        self._p("warm_pool", "src.core.database.warm_async_pool", new=AsyncMock(return_value=5))
        self._p("keep_pool_warm", "src.core.database.keep_async_pool_warm", new=MagicMock())
        return self

    def __exit__(self, *exc):
        coro = self.ping_loop_coro
        if coro is not None and asyncio.iscoroutine(coro) and coro.cr_frame is not None:
            coro.close()
        return self._stack.__exit__(*exc)

    @property
    def ping_loop_coro(self):
        call = self.mocks["create_task"].call_args
        return call.args[0] if call else None


@pytest.fixture
def lifespan_env(restore_logging):
    with _Lifespan(_settings()) as env:
        yield env


class TestLifespan:
    async def test_startup_and_shutdown_happy_path(self, lifespan_env):
        env = lifespan_env
        env.redis.keys.return_value = ["conversation_lane:1", "conversation_lane:2"]

        async with app_mod.lifespan(MagicMock()):
            env.mocks["setup_logging"].assert_called_once()
            env.mocks["init_db"].assert_called_once()
            env.mocks["warm_pool"].assert_awaited_once()
            env.redis.keys.assert_awaited_once_with("conversation_lane:*")
            env.redis.delete.assert_awaited_once_with("conversation_lane:1", "conversation_lane:2")
            env.mocks["setup_agent_trace"].assert_awaited_once()
            env.mocks["set_encryption_key"].assert_called_once_with(b"enc-key")
            env.connection_manager.start_redis_subscriber.assert_awaited_once()
            # the task that keeps database connections warm, and the WebSocket ping loop
            assert env.mocks["create_task"].call_count == 2
            env.mocks["keep_pool_warm"].assert_called_once_with()
            env.mocks["ws_auth"].assert_called_once()
            env.agent_cache.start_invalidation_subscriber.assert_awaited_once()
            env.mocks["close_db"].assert_not_called()

        env.agent_cache.stop_invalidation_subscriber.assert_awaited_once()
        env.connection_manager.stop_redis_subscriber.assert_awaited_once()
        env.mcp.close_all.assert_awaited_once()
        env.mocks["close_async_db"].assert_awaited_once()
        env.mocks["close_db"].assert_called_once()
        env.mocks["close_redis"].assert_called_once()
        env.mocks["close_redis_async"].assert_awaited_once()
        env.mocks["close_vector_db_pool"].assert_called_once()
        env.mocks["close_all_clients"].assert_awaited_once()
        env.mocks["close_http_clients"].assert_awaited_once()
        env.mocks["close_llm_client_pool"].assert_called_once()

    async def test_startup_disables_litellm_debug(self, lifespan_env):
        import litellm

        async with app_mod.lifespan(MagicMock()):
            assert litellm.suppress_debug_info is True
            assert litellm.set_verbose is False
            assert logging.getLogger("LiteLLM").level == logging.WARNING

    async def test_no_stale_lane_keys_means_no_delete(self, lifespan_env):
        async with app_mod.lifespan(MagicMock()):
            lifespan_env.redis.delete.assert_not_awaited()

    async def test_init_db_skipped_outside_dev_and_test(self, lifespan_env):
        lifespan_env.settings.app_env = "staging"

        async with app_mod.lifespan(MagicMock()):
            lifespan_env.mocks["init_db"].assert_not_called()

    async def test_ws_ping_loop_pings_and_survives_errors(self, lifespan_env):
        env = lifespan_env
        env.connection_manager.ping_connections.side_effect = [3, 0, RuntimeError("ws down")]

        async with app_mod.lifespan(MagicMock()):
            coro = env.ping_loop_coro
            sleep = AsyncMock(side_effect=[None, None, None, asyncio.CancelledError()])
            with patch("asyncio.sleep", sleep), pytest.raises(asyncio.CancelledError):
                await coro

        assert env.connection_manager.ping_connections.await_count == 3
        sleep.assert_awaited_with(30)

    async def test_non_critical_startup_failures_do_not_abort(self, lifespan_env):
        env = lifespan_env
        env.mocks["warm_pool"].side_effect = RuntimeError("db down")
        env.mocks["get_redis_async"].side_effect = RuntimeError("redis down")
        env.mocks["setup_agent_trace"].side_effect = RuntimeError("es down")
        env.connection_manager.start_redis_subscriber.side_effect = RuntimeError("ws down")
        env.mocks["ws_auth"].side_effect = RuntimeError("auth down")
        env.agent_cache.start_invalidation_subscriber.side_effect = RuntimeError("cache down")
        entered = False

        async with app_mod.lifespan(MagicMock()):
            entered = True
            # The security-critical step must still have run
            env.mocks["set_encryption_key"].assert_called_once_with(b"enc-key")
            env.mocks["create_task"].assert_not_called()

        assert entered

    async def test_shutdown_failures_do_not_stop_remaining_cleanup(self, lifespan_env):
        env = lifespan_env
        env.agent_cache.stop_invalidation_subscriber.side_effect = RuntimeError("x")
        env.connection_manager.stop_redis_subscriber.side_effect = RuntimeError("x")
        env.mcp.close_all.side_effect = RuntimeError("x")
        env.mocks["close_async_db"].side_effect = RuntimeError("x")
        env.mocks["close_redis"].side_effect = RuntimeError("x")
        env.mocks["close_vector_db_pool"].side_effect = RuntimeError("x")
        env.mocks["close_all_clients"].side_effect = RuntimeError("x")
        env.mocks["close_http_clients"].side_effect = RuntimeError("x")
        env.mocks["close_llm_client_pool"].side_effect = RuntimeError("x")

        async with app_mod.lifespan(MagicMock()):
            pass

        # Every cleanup step was still attempted despite earlier failures
        env.mocks["close_async_db"].assert_awaited_once()
        env.mocks["close_db"].assert_not_called()  # skipped: same try block as the failed async close
        env.mocks["close_redis"].assert_called_once()
        env.mocks["close_vector_db_pool"].assert_called_once()
        env.mocks["close_all_clients"].assert_awaited_once()
        env.mocks["close_http_clients"].assert_awaited_once()
        env.mocks["close_llm_client_pool"].assert_called_once()

    async def test_production_requires_audit_chain_secret(self, lifespan_env):
        lifespan_env.settings.is_production = True
        lifespan_env.settings.audit_chain_secret = ""

        with pytest.raises(RuntimeError, match="AUDIT_CHAIN_SECRET must be set in production"):
            async with app_mod.lifespan(MagicMock()):
                pytest.fail("lifespan must not start")

        lifespan_env.mocks["set_encryption_key"].assert_not_called()

    async def test_production_requires_redis_tls(self, lifespan_env, monkeypatch):
        monkeypatch.delenv("ALLOW_INSECURE_REDIS", raising=False)
        lifespan_env.settings.is_production = True

        with pytest.raises(RuntimeError, match=r"NOT using TLS in production \(URL scheme: 'redis://'\)"):
            async with app_mod.lifespan(MagicMock()):
                pytest.fail("lifespan must not start")

    async def test_production_insecure_redis_allowed_with_override(self, lifespan_env, monkeypatch):
        monkeypatch.setenv("ALLOW_INSECURE_REDIS", "TRUE")
        lifespan_env.settings.is_production = True

        async with app_mod.lifespan(MagicMock()):
            lifespan_env.mocks["set_encryption_key"].assert_called_once()

    async def test_production_rediss_url_accepted(self, lifespan_env, monkeypatch):
        monkeypatch.delenv("ALLOW_INSECURE_REDIS", raising=False)
        lifespan_env.settings.is_production = True
        lifespan_env.settings.redis_url = "rediss://cache:6380/0"

        async with app_mod.lifespan(MagicMock()):
            lifespan_env.mocks["set_encryption_key"].assert_called_once_with(b"enc-key")


# --------------------------------------------------------------------------
# create_app
# --------------------------------------------------------------------------


@pytest.fixture
def factory_patches():
    with (
        patch.object(app_mod, "register_routers") as register_routers,
        patch.object(app_mod, "setup_logging") as setup_logging,
        patch.object(app_mod.sentry_sdk, "init") as sentry_init,
    ):
        yield {"register_routers": register_routers, "setup_logging": setup_logging, "sentry_init": sentry_init}


def _cors_origins(app):
    cors = next(m for m in app.user_middleware if m.cls is app_mod.DynamicCORSMiddleware)
    return cors.kwargs["dashboard_origins"]


class TestCreateApp:
    def test_builds_app_with_middleware_stack(self, factory_patches):
        with patch.object(app_mod, "settings", _settings()):
            app = app_mod.create_app()

        assert isinstance(app, FastAPI)
        assert app.docs_url == "/api/v1/docs"
        assert app.openapi_url == "/api/v1/openapi.json"
        classes = [m.cls for m in app.user_middleware]
        assert app_mod.RequestSizeLimitMiddleware in classes
        assert app_mod.RateLimitMiddleware in classes
        assert app_mod.SecurityHeadersMiddleware in classes
        assert _cors_origins(app) == ["https://app.example.com"]
        rate_limit = next(m for m in app.user_middleware if m.cls is app_mod.RateLimitMiddleware)
        assert rate_limit.kwargs == {"enabled": True, "default_requests": 100, "default_window": 60}
        factory_patches["register_routers"].assert_called_once_with(app)
        factory_patches["setup_logging"].assert_called_once()
        factory_patches["sentry_init"].assert_not_called()

    def test_production_hides_docs(self, factory_patches):
        with patch.object(app_mod, "settings", _settings(is_production=True)):
            app = app_mod.create_app()

        assert app.docs_url is None
        assert app.redoc_url is None
        assert app.openapi_url is None

    def test_sentry_initialised_when_dsn_configured(self, factory_patches, monkeypatch):
        monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "0.5")
        settings = _settings(sentry_dsn="https://key@sentry.example/1", app_debug=True, app_env="staging")

        with patch.object(app_mod, "settings", settings):
            app_mod.create_app()

        kwargs = factory_patches["sentry_init"].call_args.kwargs
        assert kwargs["dsn"] == "https://key@sentry.example/1"
        assert kwargs["environment"] == "staging"
        assert kwargs["traces_sample_rate"] == 0.5
        assert kwargs["profiles_sample_rate"] == 1.0
        assert kwargs["send_default_pii"] is False

    @pytest.mark.parametrize("configured", [[], ["*"]])
    def test_development_falls_back_to_localhost_cors(self, factory_patches, configured):
        with patch.object(app_mod, "settings", _settings(cors_origins=configured, is_development=True)):
            app = app_mod.create_app()

        origins = _cors_origins(app)
        assert "http://localhost:3005" in origins
        assert "*" not in origins
        assert len(origins) == 6

    def test_non_development_wildcard_cors_becomes_empty(self, factory_patches):
        with patch.object(app_mod, "settings", _settings(cors_origins=["*"], is_development=False)):
            app = app_mod.create_app()

        assert _cors_origins(app) == []


# --------------------------------------------------------------------------
# Error handlers
# --------------------------------------------------------------------------


def _error_app():
    app = FastAPI()
    app_mod.register_error_handlers(app)

    @app.get("/api-error")
    async def api_error():
        raise BadRequestError("bad thing", details={"field": "x"})

    @app.get("/value-error")
    async def value_error():
        raise ValueError("secret internals")

    @app.get("/http-error/{code}")
    async def http_error(code: int):
        raise HTTPException(status_code=code, detail="db password is hunter2")

    @app.get("/crash")
    async def crash():
        raise RuntimeError("stack details")

    return TestClient(app, raise_server_exceptions=False)


class TestErrorHandlers:
    def test_api_error_serialised(self):
        with patch.object(app_mod, "settings", _settings()):
            resp = _error_app().get("/api-error")

        assert resp.status_code == 400
        assert resp.json() == {
            "error": {"code": "bad_request", "message": "bad thing", "status": 400, "details": {"field": "x"}}
        }

    def test_value_error_exposes_message_outside_production(self):
        with patch.object(app_mod, "settings", _settings()):
            resp = _error_app().get("/value-error")

        assert resp.status_code == 400
        assert resp.json() == {"code": "value_error", "message": "secret internals", "status": 400}

    def test_value_error_sanitised_in_production(self):
        with patch.object(app_mod, "settings", _settings(is_production=True)):
            resp = _error_app().get("/value-error")

        assert resp.status_code == 400
        assert resp.json()["message"] == "Invalid input"

    def test_http_exception_detail_passthrough(self):
        with patch.object(app_mod, "settings", _settings(is_production=True)):
            resp = _error_app().get("/http-error/404")

        assert resp.status_code == 404
        assert resp.json() == {"detail": "db password is hunter2"}

    def test_http_5xx_detail_hidden_in_production(self):
        with patch.object(app_mod, "settings", _settings(is_production=True)):
            resp = _error_app().get("/http-error/503")

        assert resp.status_code == 503
        assert resp.json() == {"detail": "An internal server error occurred"}

    def test_http_5xx_detail_shown_outside_production(self):
        with patch.object(app_mod, "settings", _settings()):
            resp = _error_app().get("/http-error/500")

        assert resp.json() == {"detail": "db password is hunter2"}

    def test_generic_exception_outside_production(self):
        with (
            patch.object(app_mod, "settings", _settings()),
            patch.object(app_mod.sentry_sdk, "capture_exception") as cap,
        ):
            resp = _error_app().get("/crash")

        assert resp.status_code == 500
        assert resp.json() == {"code": "internal_error", "message": "stack details", "status": 500}
        cap.assert_not_called()

    def test_generic_exception_sanitised_and_reported_in_production(self):
        settings = _settings(is_production=True, sentry_dsn="https://k@sentry.example/1")
        with patch.object(app_mod, "settings", settings), patch.object(app_mod.sentry_sdk, "capture_exception") as cap:
            resp = _error_app().get("/crash")

        assert resp.status_code == 500
        assert resp.json()["message"] == "An internal error occurred"
        cap.assert_called_once()
        assert isinstance(cap.call_args.args[0], RuntimeError)


# --------------------------------------------------------------------------
# Built-in endpoints registered by register_routers
# --------------------------------------------------------------------------


@pytest.fixture
def endpoints():
    settings = _settings()
    db = MagicMock()
    db.execute = AsyncMock()
    app = FastAPI()

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    with (
        patch.object(app_mod, "settings", settings),
        patch("src.router_registry.register_all_routers") as register_all,
    ):
        app_mod.register_routers(app)
        register_all.assert_called_once_with(app)
        yield TestClient(app), settings, db


class TestHealthEndpoints:
    def test_health(self, endpoints):
        client, _, _ = endpoints

        assert client.get("/health").json() == {"status": "healthy", "version": "9.9.9"}

    def test_live(self, endpoints):
        client, _, _ = endpoints

        assert client.get("/live").json() == {"status": "alive"}

    def test_ready_when_db_and_redis_ok(self, endpoints):
        client, _, db = endpoints
        redis = MagicMock()
        redis.ping = AsyncMock(return_value=True)

        with patch("src.config.redis.get_redis_async", return_value=redis):
            resp = client.get("/ready")

        assert resp.status_code == 200
        assert resp.json() == {"status": "ready", "checks": {"database": "ok", "redis": "ok"}}
        db.execute.assert_awaited_once()
        redis.ping.assert_awaited_once()

    def test_not_ready_when_db_and_redis_fail(self, endpoints):
        client, _, db = endpoints
        db.execute.side_effect = RuntimeError("db down")

        with patch("src.config.redis.get_redis_async", side_effect=RuntimeError("redis down")):
            resp = client.get("/ready")

        assert resp.status_code == 503
        assert resp.json()["detail"] == {"status": "not_ready", "checks": {"database": "error", "redis": "error"}}


class TestMetricsEndpoint:
    def test_metrics_open_outside_production_without_token(self, endpoints):
        client, _, _ = endpoints
        collector = MagicMock()
        collector.to_prometheus_format.return_value = "metric_a 1\n"

        with patch("src.services.performance.metrics.get_metrics_collector", return_value=collector):
            resp = client.get("/metrics")

        assert resp.status_code == 200
        assert resp.text == "metric_a 1\n"
        assert resp.headers["content-type"].startswith("text/plain")

    def test_metrics_denied_in_production_without_token(self, endpoints):
        client, settings, _ = endpoints
        settings.is_production = True

        resp = client.get("/metrics")

        assert resp.status_code == 403
        assert "METRICS_AUTH_TOKEN" in resp.json()["detail"]

    def test_metrics_requires_matching_bearer_token(self, endpoints):
        client, settings, _ = endpoints
        settings.metrics_auth_token = "tok"
        collector = MagicMock()
        collector.to_prometheus_format.return_value = "ok 1\n"

        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
        with patch("src.services.performance.metrics.get_metrics_collector", return_value=collector):
            resp = client.get("/metrics", headers={"Authorization": "Bearer tok"})
        assert resp.status_code == 200
        assert resp.text == "ok 1\n"


class TestPerformanceStatsEndpoint:
    URL = "/api/v1/stats/performance"

    def test_denied_in_production_without_token(self, endpoints):
        client, settings, _ = endpoints
        settings.is_production = True

        resp = client.get(self.URL)

        assert resp.status_code == 403
        assert "METRICS_AUTH_TOKEN" in resp.json()["detail"]

    def test_requires_matching_bearer_token(self, endpoints):
        client, settings, _ = endpoints
        settings.metrics_auth_token = "tok"

        resp = client.get(self.URL, headers={"Authorization": "Bearer nope"})

        assert resp.status_code == 401
        assert resp.json() == {"detail": "Performance stats access requires a valid bearer token."}

    def test_returns_sanitised_stats(self, endpoints):
        client, settings, _ = endpoints
        settings.metrics_auth_token = "tok"
        collector = MagicMock()
        collector.collect_all.return_value = {
            "nan": float("nan"),
            "pos_inf": float("inf"),
            "neg_inf": float("-inf"),
            "ok": 1.5,
            "nested": [float("nan"), 2.0, "text"],
        }
        limiter = MagicMock()
        limiter.get_status = AsyncMock(return_value={"remaining": 10})
        vector_pool = MagicMock()
        vector_pool.get_stats.return_value = {"size": 1}
        llm_pool = MagicMock()
        llm_pool.get_stats.return_value = {"clients": 2}

        with (
            patch("src.services.performance.metrics.get_metrics_collector", return_value=collector),
            patch("src.services.performance.circuit_breaker.get_all_circuit_breaker_stats", return_value={"cb": {}}),
            patch("src.services.performance.rate_limiter.get_rate_limiter", return_value=limiter),
            patch("src.services.performance.connection_pool.get_vector_db_pool", return_value=vector_pool),
            patch("src.services.performance.llm_client_pool.get_llm_client_pool", return_value=llm_pool),
        ):
            resp = client.get(self.URL, headers={"Authorization": "Bearer tok"})

        assert resp.status_code == 200
        assert resp.json() == {
            "metrics": {"nan": None, "pos_inf": 9999999999, "neg_inf": None, "ok": 1.5, "nested": [None, 2.0, "text"]},
            "circuit_breakers": {"cb": {}},
            "rate_limiter": {"remaining": 10},
            "vector_db_pool": {"size": 1},
            "llm_client_pool": {"clients": 2},
        }
        limiter.get_status.assert_awaited_once_with("global")


# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------


def _record(msg):
    return logging.LogRecord("sqlalchemy.pool", logging.ERROR, __file__, 1, msg, None, None)


class TestLogging:
    def test_connection_termination_filter(self):
        flt = app_mod.ConnectionTerminationFilter()

        assert flt.filter(_record("Exception terminating connection <asyncpg ...>")) is False
        assert flt.filter(_record("something else failed")) is True

    @pytest.mark.parametrize(("debug", "level"), [(True, logging.DEBUG), (False, logging.INFO)])
    def test_setup_logging(self, restore_logging, debug, level):
        with patch.object(app_mod, "settings", _settings(app_debug=debug)):
            app_mod.setup_logging()

        assert logging.getLogger().level == level
        for name in ("", "sqlalchemy.pool", "sqlalchemy.pool.base"):
            assert any(isinstance(f, app_mod.ConnectionTerminationFilter) for f in logging.getLogger(name).filters)
        assert logging.getLogger("slack_sdk").level == logging.WARNING
        assert logging.getLogger("slack_sdk.web.base_client").level == logging.WARNING
