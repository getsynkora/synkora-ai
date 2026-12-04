"""Coverage tests for remote_agent_tool.py."""

import json
import socket
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from src.config import settings
from src.services.agents.internal_tools import remote_agent_tool as mod

APP_BASE = "https://app.synkora.test"
PUBLIC_ADDR = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
PRIVATE_ADDR = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))]


@pytest.fixture(autouse=True)
def _app_base(monkeypatch):
    monkeypatch.setattr(settings, "app_base_url", APP_BASE)


def _resp(status=200, payload=None, text="", bad_json=False):
    r = MagicMock()
    r.status_code = status
    r.text = text
    if bad_json:
        r.json.side_effect = json.JSONDecodeError("bad", "doc", 0)
    else:
        r.json.return_value = payload if payload is not None else {}
    return r


def _patch_client(monkeypatch, responses=None, exc=None):
    client = MagicMock()
    client.post = AsyncMock(side_effect=exc or responses)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=cm)
    monkeypatch.setattr(mod, "pinned_client", factory)
    return client, factory


class TestOriginHelpers:
    def test_malformed_url_is_not_same_origin(self):
        assert mod._same_origin_as_app_base("https://app.synkora.test:notaport/x", APP_BASE) is False

    def test_default_ports(self):
        assert mod._default_port("https") == 443
        assert mod._default_port("http") == 80
        assert mod._default_port("ftp") is None

    def test_explicit_default_port_matches(self):
        assert mod._same_origin_as_app_base("https://app.synkora.test:443/x", APP_BASE) is True
        assert mod._same_origin_as_app_base("http://app.synkora.test/x", APP_BASE) is False


class TestIsUrlSafe:
    def test_public_host_allowed(self, monkeypatch):
        monkeypatch.setattr(mod.socket, "getaddrinfo", lambda *a, **k: PUBLIC_ADDR)
        assert mod._is_url_safe("https://agents.example.com/api/a2a/agents/1") is True

    def test_private_ip_blocked(self, monkeypatch):
        monkeypatch.setattr(mod.socket, "getaddrinfo", lambda *a, **k: PRIVATE_ADDR)
        assert mod._is_url_safe("https://internal.example.com/x") is False

    def test_non_http_scheme_blocked(self):
        assert mod._is_url_safe("ftp://example.com/x") is False

    def test_missing_hostname_blocked(self):
        assert mod._is_url_safe("http:///path") is False

    def test_credentials_in_url_blocked(self):
        assert mod._is_url_safe("https://user:pw@example.com/x") is False

    def test_dns_failure_blocked(self, monkeypatch):
        def _fail(*_a, **_k):
            raise socket.gaierror("no such host")

        monkeypatch.setattr(mod.socket, "getaddrinfo", _fail)
        assert mod._is_url_safe("https://nope.invalid/x") is False

    def test_unexpected_error_blocked(self, monkeypatch):
        def _fail(*_a, **_k):
            raise RuntimeError("resolver crashed")

        monkeypatch.setattr(mod.socket, "getaddrinfo", _fail)
        assert mod._is_url_safe("https://example.com/x") is False


class TestCallRemoteAgent:
    async def test_requires_endpoint_and_message(self):
        expected = {"success": False, "error": "endpoint_url and message are required"}
        assert await mod.call_remote_agent("", "hi") == expected
        assert await mod.call_remote_agent("https://x", "") == expected

    async def test_ssrf_blocked(self, monkeypatch):
        monkeypatch.setattr(mod, "_is_url_safe", lambda url: False)
        result = await mod.call_remote_agent("http://10.0.0.1/a", "hi")
        assert result == {"success": False, "error": "Endpoint URL is not allowed (SSRF protection): http://10.0.0.1/a"}

    async def test_a2a_rewrites_app_base_and_sets_auth(self, monkeypatch):
        payload = {"result": {"id": "task-1", "artifacts": [{"parts": [{"type": "text", "text": "hello"}]}]}}
        client, factory = _patch_client(monkeypatch, [_resp(payload=payload)])
        result = await mod.call_remote_agent(
            f"{APP_BASE}/api/a2a/agents/1", "hi", api_key="sk", conversation_id="conv-1", timeout_seconds=999
        )
        assert result == {"success": True, "result": "hello", "task_id": "task-1"}
        factory.assert_called_once_with(
            "http://synkora-api:5001/api/a2a/agents/1", timeout=300, private_hosts={"synkora-api"}
        )
        call = client.post.await_args
        assert call.args[0] == "http://synkora-api:5001/api/a2a/agents/1"
        assert call.kwargs["headers"] == {"Content-Type": "application/json", "Authorization": "Bearer sk"}
        body = call.kwargs["json"]
        assert body["method"] == "message/send"
        assert body["params"]["contextId"] == "conv-1"
        assert body["params"]["message"]["parts"] == [{"type": "text", "text": "hi"}]

    async def test_external_url_gets_no_private_hosts(self, monkeypatch):
        monkeypatch.setattr(mod, "_is_url_safe", lambda url: True)
        _client, factory = _patch_client(monkeypatch, [_resp(payload={"result": {}})])
        result = await mod.call_remote_agent("https://agents.example.com/a", "hi")
        assert result == {"success": True, "result": "", "task_id": None}
        factory.assert_called_once_with("https://agents.example.com/a", timeout=60, private_hosts=set())

    async def test_timeout(self, monkeypatch):
        _patch_client(monkeypatch, exc=httpx.TimeoutException("slow"))
        result = await mod.call_remote_agent(f"{APP_BASE}/a", "hi", timeout_seconds=5)
        assert result == {"success": False, "error": "Request timed out after 5s"}

    async def test_generic_error(self, monkeypatch):
        _patch_client(monkeypatch, exc=RuntimeError("connection reset"))
        result = await mod.call_remote_agent(f"{APP_BASE}/a", "hi", protocol="mcp")
        assert result == {"success": False, "error": "connection reset"}


class TestCallA2A:
    async def test_http_error(self, monkeypatch):
        _patch_client(monkeypatch, [_resp(status=502, text="bad gateway")])
        result = await mod._call_a2a("https://x/a", "hi", None, {}, 10)
        assert result == {"success": False, "error": "Remote agent returned HTTP 502: bad gateway"}

    async def test_invalid_json(self, monkeypatch):
        _patch_client(monkeypatch, [_resp(bad_json=True)])
        result = await mod._call_a2a("https://x/a", "hi", None, {}, 10)
        assert result == {"success": False, "error": "Remote agent returned invalid JSON"}

    async def test_jsonrpc_error(self, monkeypatch):
        _patch_client(monkeypatch, [_resp(payload={"error": {"message": "denied", "code": -32000}})])
        result = await mod._call_a2a("https://x/a", "hi", None, {}, 10)
        assert result == {"success": False, "error": "denied (code=-32000)"}

    async def test_status_message_fallback(self, monkeypatch):
        payload = {
            "result": {
                "id": "t2",
                "artifacts": [{"parts": [{"type": "data"}]}],
                "status": {"message": {"parts": [{"type": "text", "text": "working"}, {"type": "file"}]}},
            }
        }
        client, _ = _patch_client(monkeypatch, [_resp(payload=payload)])
        result = await mod._call_a2a("https://x/a", "hi", None, {}, 10)
        assert result == {"success": True, "result": "working", "task_id": "t2"}
        assert "contextId" not in client.post.await_args.kwargs["json"]["params"]


class TestCallMcp:
    async def test_success(self, monkeypatch):
        payload = {
            "result": {"content": [{"type": "text", "text": "a"}, {"type": "image"}, {"type": "text", "text": "b"}]}
        }
        client, factory = _patch_client(monkeypatch, [_resp(), _resp(payload=payload)])
        result = await mod.call_remote_agent(f"{APP_BASE}/api/mcp/1", "hi", protocol="mcp", conversation_id="c9")
        assert result == {"success": True, "result": "a b"}
        init_call, tool_call = client.post.await_args_list
        assert init_call.kwargs["json"]["method"] == "initialize"
        assert init_call.kwargs["headers"]["MCP-Protocol-Version"] == "2025-06-18"
        assert tool_call.kwargs["json"]["method"] == "tools/call"
        assert tool_call.kwargs["json"]["params"] == {
            "name": "chat",
            "arguments": {"message": "hi", "conversation_id": "c9"},
        }
        assert factory.call_args.kwargs["private_hosts"] == {"synkora-api"}

    async def test_initialize_failure(self, monkeypatch):
        client, _ = _patch_client(monkeypatch, [_resp(status=401)])
        result = await mod._call_mcp("https://x/mcp", "hi", None, {}, 10)
        assert result == {"success": False, "error": "MCP initialize failed: HTTP 401"}
        assert client.post.await_count == 1

    async def test_tools_call_http_error(self, monkeypatch):
        _patch_client(monkeypatch, [_resp(), _resp(status=500, text="oops")])
        result = await mod._call_mcp("https://x/mcp", "hi", None, {}, 10)
        assert result == {"success": False, "error": "MCP tools/call failed: HTTP 500: oops"}

    async def test_invalid_json(self, monkeypatch):
        _patch_client(monkeypatch, [_resp(), _resp(bad_json=True)])
        result = await mod._call_mcp("https://x/mcp", "hi", None, {}, 10)
        assert result == {"success": False, "error": "MCP server returned invalid JSON"}

    async def test_jsonrpc_error(self, monkeypatch):
        _patch_client(monkeypatch, [_resp(), _resp(payload={"error": {"code": 7}})])
        result = await mod._call_mcp("https://x/mcp", "hi", None, {}, 10)
        assert result == {"success": False, "error": "Unknown error (code=7)"}
