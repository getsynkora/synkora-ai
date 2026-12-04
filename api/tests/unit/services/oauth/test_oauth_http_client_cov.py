"""Coverage tests for src/services/oauth/http_client.py."""

import sys
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from src.services.oauth import http_client as hc


def _status_error(status):
    response = MagicMock()
    response.status_code = status
    return httpx.HTTPStatusError("err", request=MagicMock(), response=response)


@pytest.fixture
def sleep(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr(hc.asyncio, "sleep", mock)
    return mock


@pytest.fixture
def clean_globals(monkeypatch):
    monkeypatch.setattr(hc, "_httpx_client", None)
    monkeypatch.setattr(hc, "_aiohttp_session", None)


class TestHelpers:
    def test_is_retryable_error(self):
        assert hc.is_retryable_error(httpx.ReadTimeout("t")) is True
        assert hc.is_retryable_error(httpx.ConnectError("c")) is True
        assert hc.is_retryable_error(_status_error(503)) is True
        assert hc.is_retryable_error(_status_error(404)) is False
        assert hc.is_retryable_error(ValueError("x")) is False

    def test_calculate_backoff_delay(self, monkeypatch):
        monkeypatch.setattr(hc.random, "uniform", lambda low, high: high)
        assert hc.calculate_backoff_delay(0, base_delay=1.0, max_delay=30.0, jitter=0.5) == 1.5
        assert hc.calculate_backoff_delay(2, base_delay=1.0, max_delay=30.0, jitter=0.5) == 6.0
        # capped at max_delay before jitter
        assert hc.calculate_backoff_delay(10, base_delay=1.0, max_delay=30.0, jitter=0.5) == 45.0
        monkeypatch.setattr(hc.random, "uniform", lambda low, high: low * 3)
        assert hc.calculate_backoff_delay(0, base_delay=1.0, jitter=0.5) == 0

    def test_default_timeout_and_limits(self):
        timeout = hc.get_default_timeout()
        assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (10.0, 30.0, 30.0, 10.0)
        limits = hc.get_connection_limits()
        assert (limits.max_connections, limits.max_keepalive_connections, limits.keepalive_expiry) == (100, 20, 30.0)


class TestWithRetry:
    async def test_returns_on_first_success(self, sleep):
        func = AsyncMock(return_value="ok")
        func.__name__ = "func"
        assert await hc.with_retry()(func)(1, a=2) == "ok"
        func.assert_awaited_once_with(1, a=2)
        sleep.assert_not_awaited()

    async def test_retries_retryable_then_succeeds(self, sleep):
        func = AsyncMock(side_effect=[httpx.ConnectError("c"), _status_error(502), "ok"])
        func.__name__ = "func"
        assert await hc.with_retry(max_retries=3)(func)() == "ok"
        assert func.await_count == 3
        assert sleep.await_count == 2

    async def test_non_retryable_raises_immediately(self, sleep):
        func = AsyncMock(side_effect=ValueError("bad"))
        func.__name__ = "func"
        with pytest.raises(ValueError, match="bad"):
            await hc.with_retry()(func)()
        func.assert_awaited_once()
        sleep.assert_not_awaited()

    async def test_raises_after_max_retries(self, sleep):
        func = AsyncMock(side_effect=httpx.ReadTimeout("slow"))
        func.__name__ = "func"
        with pytest.raises(httpx.ReadTimeout):
            await hc.with_retry(max_retries=2)(func)()
        assert func.await_count == 3
        assert sleep.await_count == 2

    async def test_negative_max_retries_hits_safety_net(self, sleep):
        func = AsyncMock(return_value="never")
        func.__name__ = "func"
        with pytest.raises(RuntimeError, match="Unexpected retry loop exit"):
            await hc.with_retry(max_retries=-1)(func)()
        func.assert_not_awaited()


class TestSharedClients:
    async def test_get_httpx_client_is_singleton(self, monkeypatch, clean_globals):
        created = MagicMock()
        factory = MagicMock(return_value=created)
        monkeypatch.setattr(hc.httpx, "AsyncClient", factory)
        assert await hc.get_httpx_client() is created
        assert await hc.get_httpx_client() is created
        factory.assert_called_once()
        kwargs = factory.call_args.kwargs
        assert kwargs["http2"] is True
        assert kwargs["follow_redirects"] is True

    async def test_get_aiohttp_session_is_singleton(self, monkeypatch, clean_globals):
        import aiohttp

        connector = MagicMock()
        session = MagicMock()
        connector_factory = MagicMock(return_value=connector)
        session_factory = MagicMock(return_value=session)
        monkeypatch.setattr(aiohttp, "TCPConnector", connector_factory)
        monkeypatch.setattr(aiohttp, "ClientSession", session_factory)
        assert await hc.get_aiohttp_session() is session
        assert await hc.get_aiohttp_session() is session
        session_factory.assert_called_once()
        assert session_factory.call_args.kwargs["connector"] is connector
        assert connector_factory.call_args.kwargs["limit"] == hc.MAX_CONNECTIONS

    async def test_get_aiohttp_session_without_aiohttp(self, monkeypatch, clean_globals):
        monkeypatch.setitem(sys.modules, "aiohttp", None)
        assert await hc.get_aiohttp_session() is None
        assert hc._aiohttp_session is None

    async def test_close_http_clients(self, monkeypatch):
        client = MagicMock(aclose=AsyncMock())
        session = MagicMock(close=AsyncMock())
        monkeypatch.setattr(hc, "_httpx_client", client)
        monkeypatch.setattr(hc, "_aiohttp_session", session)
        await hc.close_http_clients()
        client.aclose.assert_awaited_once()
        session.close.assert_awaited_once()
        assert hc._httpx_client is None
        assert hc._aiohttp_session is None

    async def test_close_http_clients_when_nothing_open(self, clean_globals):
        await hc.close_http_clients()
        assert hc._httpx_client is None
        assert hc._aiohttp_session is None


def _response(status):
    response = MagicMock()
    response.status_code = status
    return response


class TestHTTPClientMixin:
    def _mixin(self, monkeypatch, side_effect):
        client = MagicMock()
        client.request = AsyncMock(side_effect=side_effect)
        monkeypatch.setattr(hc, "get_httpx_client", AsyncMock(return_value=client))
        return hc.HTTPClientMixin(), client

    async def test_no_retry_passes_through_with_timeout(self, monkeypatch, sleep):
        bad = _response(503)
        mixin, client = self._mixin(monkeypatch, [bad])
        assert await mixin._request("GET", "https://x", retry=False, timeout=5.0) is bad
        client.request.assert_awaited_once_with("GET", "https://x", timeout=5.0)
        sleep.assert_not_awaited()

    async def test_success_first_try(self, monkeypatch, sleep):
        ok = _response(200)
        mixin, client = self._mixin(monkeypatch, [ok])
        assert await mixin._get("https://x", headers={"a": "b"}) is ok
        client.request.assert_awaited_once_with("GET", "https://x", headers={"a": "b"})

    async def test_retries_on_retryable_status(self, monkeypatch, sleep):
        ok = _response(200)
        mixin, client = self._mixin(monkeypatch, [_response(429), _response(503), ok])
        assert await mixin._post("https://x") is ok
        assert client.request.await_count == 3
        assert sleep.await_count == 2

    async def test_returns_last_retryable_response(self, monkeypatch, sleep):
        last = _response(500)
        mixin, client = self._mixin(monkeypatch, [_response(500), last])
        assert await mixin._request("PUT", "https://x", max_retries=1) is last
        assert client.request.await_count == 2
        assert sleep.await_count == 1

    async def test_retries_on_connect_error_then_succeeds(self, monkeypatch, sleep):
        ok = _response(204)
        mixin, client = self._mixin(monkeypatch, [httpx.ConnectError("c"), ok])
        assert await mixin._delete("https://x") is ok
        assert client.request.await_args.args == ("DELETE", "https://x")
        assert sleep.await_count == 1

    async def test_raises_after_exhausting_retries(self, monkeypatch, sleep):
        mixin, client = self._mixin(monkeypatch, httpx.ReadTimeout("slow"))
        with pytest.raises(httpx.ReadTimeout):
            await mixin._put("https://x", max_retries=1)
        assert client.request.await_count == 2
        assert sleep.await_count == 1

    async def test_negative_max_retries_hits_safety_net(self, monkeypatch, sleep):
        mixin, client = self._mixin(monkeypatch, [_response(200)])
        with pytest.raises(RuntimeError, match="Unexpected retry loop exit"):
            await mixin._request("GET", "https://x", max_retries=-1)
        client.request.assert_not_awaited()
