"""Unit tests for the ASGI behaviour of src/middleware/security_middleware.py."""

import json

from src.middleware.security_middleware import InputSanitizationMiddleware, SecurityHeadersMiddleware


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


def _receiver(*chunks):
    """Build a receive callable yielding the given body chunks; records how often it was awaited."""
    queue = [
        {"type": "http.request", "body": chunk, "more_body": i < len(chunks) - 1} for i, chunk in enumerate(chunks)
    ]
    state = {"calls": 0}

    async def receive():
        state["calls"] += 1
        if queue:
            return queue.pop(0)
        return {"type": "http.disconnect"}

    receive.state = state
    return receive


class _EchoApp:
    """Downstream app that drains the request body and records it."""

    def __init__(self):
        self.called = False
        self.body = b""

    async def __call__(self, scope, receive, send):
        self.called = True
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            self.body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": [(b"x-app", b"1")]})
        await send({"type": "http.response.body", "body": b"done"})


def _scope(method="POST", content_type=b"application/json", **extra):
    headers = [(b"content-type", content_type)] if content_type is not None else []
    scope = {"type": "http", "method": method, "path": "/x", "headers": headers, "client": ("10.0.0.1", 1234)}
    scope.update(extra)
    return scope


class TestSecurityHeadersMiddleware:
    async def test_non_http_passthrough(self):
        scope = {"type": "lifespan"}
        seen = []

        async def lifespan_app(s, receive, send):
            seen.append(s)

        await SecurityHeadersMiddleware(lifespan_app)(scope, _receiver(), _Collector())
        assert seen == [scope]
        assert "state" not in scope

    async def test_adds_security_headers_and_nonce(self):
        send = _Collector()
        scope = _scope(method="GET")
        await SecurityHeadersMiddleware(_EchoApp())(scope, _receiver(b""), send)

        nonce = scope["state"]["csp_nonce"]
        assert nonce
        headers = dict(send.messages[0]["headers"])
        assert headers[b"x-app"] == b"1"
        assert headers[b"x-frame-options"] == b"DENY"
        assert headers[b"x-content-type-options"] == b"nosniff"
        assert headers[b"server"] == b"web"
        assert headers[b"cross-origin-opener-policy"] == b"same-origin"
        assert f"'nonce-{nonce}'".encode() in headers[b"content-security-policy"]
        assert b"strict-transport-security" not in headers
        # body messages pass through unchanged
        assert send.messages[1] == {"type": "http.response.body", "body": b"done"}

    async def test_nonce_is_unique_per_request(self):
        s1, s2 = _scope(method="GET"), _scope(method="GET")
        mw = SecurityHeadersMiddleware(_EchoApp())
        await mw(s1, _receiver(b""), _Collector())
        await mw(s2, _receiver(b""), _Collector())
        assert s1["state"]["csp_nonce"] != s2["state"]["csp_nonce"]


class TestInputSanitizationMiddlewareAsgi:
    async def test_non_http_passthrough(self):
        seen = []

        async def app(scope, receive, send):
            seen.append(scope["type"])

        await InputSanitizationMiddleware(app)({"type": "websocket"}, _receiver(), _Collector())
        assert seen == ["websocket"]

    async def test_get_requests_are_not_scanned(self):
        app = _EchoApp()
        receive = _receiver(b'{"name": "<script>alert(1)</script>"}')
        send = _Collector()
        await InputSanitizationMiddleware(app)(_scope(method="GET"), receive, send)
        assert send.status == 200
        assert app.called is True

    async def test_non_json_content_type_is_not_scanned(self):
        app = _EchoApp()
        send = _Collector()
        receive = _receiver(b"<script>alert(1)</script>")
        await InputSanitizationMiddleware(app)(_scope(content_type=b"text/plain"), receive, send)
        assert send.status == 200
        assert app.body == b"<script>alert(1)</script>"

    async def test_xss_in_top_level_field_is_rejected(self):
        app = _EchoApp()
        send = _Collector()
        receive = _receiver(b'{"name": "<script>alert(1)</script>"}')
        await InputSanitizationMiddleware(app)(_scope(), receive, send)
        assert send.status == 400
        assert send.json == {
            "error": "Input validation failed",
            "detail": "Content contains script injection attempts",
        }
        assert app.called is False

    async def test_xss_rejected_when_client_unknown(self):
        app = _EchoApp()
        send = _Collector()
        receive = _receiver(b'{"url": "javascript:alert(1)"}')
        await InputSanitizationMiddleware(app)(_scope(client=None), receive, send)
        assert send.status == 400
        assert app.called is False

    async def test_clean_body_is_replayed_in_full_across_chunks(self):
        app = _EchoApp()
        send = _Collector()
        receive = _receiver(b'{"name": ', b'"hello"}')
        await InputSanitizationMiddleware(app)(_scope(method="PUT"), receive, send)
        assert send.status == 200
        assert app.body == b'{"name": "hello"}'

    async def test_skipped_fields_and_nested_values_are_not_scanned(self):
        app = _EchoApp()
        send = _Collector()
        payload = {
            "system_prompt": "explain <script> tags",
            "messages": [{"content": "<iframe src=x>"}],
            "name": "safe",
        }
        await InputSanitizationMiddleware(app)(_scope(method="PATCH"), _receiver(json.dumps(payload).encode()), send)
        assert send.status == 200
        assert json.loads(app.body) == payload

    async def test_empty_body_passes_through(self):
        app = _EchoApp()
        send = _Collector()
        await InputSanitizationMiddleware(app)(_scope(), _receiver(b""), send)
        assert send.status == 200
        assert app.body == b""

    async def test_non_json_body_falls_back_to_raw_scan(self):
        app = _EchoApp()
        send = _Collector()
        await InputSanitizationMiddleware(app)(_scope(), _receiver(b"not json <embed src=x>"), send)
        assert send.status == 400
        assert app.called is False

    async def test_large_body_scan_stops_at_limit_and_remaining_chunks_reach_app(self):
        app = _EchoApp()
        send = _Collector()
        first = b"a" * InputSanitizationMiddleware._SCAN_LIMIT
        tail = b"<script>late</script>"
        receive = _receiver(first, tail)
        await InputSanitizationMiddleware(app)(_scope(), receive, send)
        # Only the first chunk was buffered for scanning; the tail is streamed straight to the app.
        assert send.status == 200
        assert app.body == first + tail

    async def test_scan_errors_do_not_block_request(self, monkeypatch):
        app = _EchoApp()
        send = _Collector()
        mw = InputSanitizationMiddleware(app)

        def boom(_body):
            raise RuntimeError("scanner exploded")

        monkeypatch.setattr(mw, "_extract_scannable_strings", boom)
        await mw(_scope(), _receiver(b'{"name": "<script>"}'), send)
        assert send.status == 200
        assert app.body == b'{"name": "<script>"}'


class TestExtractScannableStrings:
    def test_dict_returns_top_level_strings_only(self):
        mw = InputSanitizationMiddleware(None)
        body = json.dumps({"a": "x", "b": 1, "c": ["y"], "description": "skip", "d": {"e": "z"}})
        assert mw._extract_scannable_strings(body) == ["x"]

    def test_json_string_root(self):
        assert InputSanitizationMiddleware(None)._extract_scannable_strings('"hello"') == ["hello"]

    def test_array_root_and_invalid_json_return_raw_body(self):
        mw = InputSanitizationMiddleware(None)
        assert mw._extract_scannable_strings('["a"]') == ['["a"]']
        assert mw._extract_scannable_strings("{oops") == ["{oops"]
