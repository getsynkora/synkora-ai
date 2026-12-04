"""Unit tests for src/middleware/timing_middleware.py."""

import logging

from src.middleware.timing_middleware import RequestTimingMiddleware


def _http_scope(**extra):
    scope = {"type": "http", "method": "GET", "path": "/api/v1/agents", "headers": []}
    scope.update(extra)
    return scope


async def _receive():
    return {"type": "http.request", "body": b"", "more_body": False}


class _Collector:
    def __init__(self):
        self.messages = []

    async def __call__(self, message):
        self.messages.append(message)


def _make_app(status=200, timing=None):
    async def app(scope, receive, send):
        if timing:
            scope["state"]["_timing"].update(timing)
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"ok"})

    return app


async def test_non_http_scope_passes_through_untouched():
    seen = {}

    async def app(scope, receive, send):
        seen["scope"] = scope

    scope = {"type": "websocket"}
    await RequestTimingMiddleware(app)(scope, _receive, _Collector())
    assert seen["scope"] is scope
    assert "state" not in scope


async def test_adds_request_id_and_server_timing_headers(caplog):
    send = _Collector()
    scope = _http_scope()
    mw = RequestTimingMiddleware(_make_app(timing={"auth": 9.44, "db_queries": 3, "note": "skip-me"}))

    with caplog.at_level(logging.DEBUG, logger="src.middleware.timing_middleware"):
        await mw(scope, _receive, send)

    start, body = send.messages
    headers = dict(start["headers"])
    assert headers[b"content-type"] == b"text/plain"
    assert headers[b"x-request-id"].decode() == scope["state"]["_request_id"]
    assert len(scope["state"]["_request_id"]) == 8
    server_timing = headers[b"server-timing"].decode()
    assert server_timing.startswith("total;dur=")
    assert "auth;dur=9.4" in server_timing
    assert "db_queries;dur=3.0" in server_timing
    assert "note" not in server_timing
    assert body == {"type": "http.response.body", "body": b"ok"}
    assert any(r.message.startswith("REQUEST rid=") for r in caplog.records)
    assert not any("SLOW_REQUEST" in r.message for r in caplog.records)


async def test_slow_request_is_logged_with_breakdown(caplog):
    send = _Collector()
    mw = RequestTimingMiddleware(_make_app(status=503, timing={"handler": 210.04, "count": 7}), slow_threshold_ms=0.0)

    with caplog.at_level(logging.WARNING, logger="src.middleware.timing_middleware"):
        await mw(_http_scope(state={"existing": True}), _receive, send)

    slow = [r.getMessage() for r in caplog.records if "SLOW_REQUEST" in r.getMessage()]
    assert len(slow) == 1
    assert "GET /api/v1/agents" in slow[0]
    assert "status=503" in slow[0]
    assert "handler=210.0ms" in slow[0]
    assert "count=7" in slow[0]


async def test_slow_request_without_breakdown(caplog):
    mw = RequestTimingMiddleware(_make_app(), slow_threshold_ms=0.0)
    with caplog.at_level(logging.WARNING, logger="src.middleware.timing_middleware"):
        await mw(_http_scope(), _receive, _Collector())
    assert any("(no breakdown available)" in r.getMessage() for r in caplog.records)
