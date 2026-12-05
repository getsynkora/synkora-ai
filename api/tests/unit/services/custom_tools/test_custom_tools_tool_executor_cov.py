"""Additional ToolExecutor tests: destination pinning, SSRF blocking and redirect handling."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import src.services.custom_tools.tool_executor as mod
from src.services.custom_tools.openapi_parser import OpenAPIParser
from src.services.custom_tools.tool_executor import ToolExecutor

URL = "https://api.example.com/api/test"


def _response(status=200, location=None, data=None):
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {"location": location} if location else {}
    resp.json.return_value = data if data is not None else {"ok": True}
    return resp


def _executor(method="GET", server_url="https://api.example.com", url=URL):
    parser = MagicMock(spec=OpenAPIParser)
    parser.server_url = server_url
    parser.get_tool_definition.return_value = {
        "operation_id": "op",
        "method": method,
        "path": "/api/test",
        "parameters": [{"name": "q", "in": "query", "required": False}],
        "request_body": {"required": False},
    }
    parser.validate_parameters.return_value = (True, [])
    parser.build_request_url.return_value = url
    return ToolExecutor(parser=parser, auth_type="none", auth_config={}, timeout=30)


@pytest.fixture
def client():
    fake = MagicMock()
    for verb in ("get", "post", "put", "patch", "delete"):
        setattr(fake, verb, AsyncMock(return_value=_response()))

    @asynccontextmanager
    async def _pinned(_url, timeout):
        yield fake

    with (
        patch.object(mod, "pinned_client", _pinned),
        patch.object(mod, "validate_url", return_value=(True, None)) as validate,
    ):
        fake.validate = validate
        yield fake


class TestDestinationChecks:
    async def test_malformed_destination_rejected(self, client):
        result = await _executor(url="https://api.example.com:notaport/x").execute("op", {})
        assert result == {"success": False, "error": "Invalid tool destination"}
        client.get.assert_not_awaited()

    async def test_other_origin_rejected_before_any_request(self, client):
        result = await _executor(url="https://evil.example.net/api/test").execute("op", {})
        assert result == {"success": False, "error": "Tool destination must match the configured API origin"}
        client.validate.assert_not_called()
        client.get.assert_not_awaited()

    async def test_ssrf_validation_failure(self, client):
        client.validate.return_value = (False, "private address")
        result = await _executor().execute("op", {})
        assert result == {"success": False, "error": "URL validation failed: private address"}
        client.validate.assert_called_once_with(
            URL, allowed_schemes=["http", "https"], block_private_ips=True, resolve_dns=True
        )
        client.get.assert_not_awaited()


class TestRedirects:
    async def test_same_origin_redirect_followed_without_original_query(self, client):
        client.get.side_effect = [_response(307, location="/api/v2/test?x=1"), _response(200, data={"v": 2})]

        result = await _executor().execute("op", {"q": "1"})

        assert result["success"] is True
        assert result["data"] == {"v": 2}
        first, second = client.get.await_args_list
        assert first.args == (URL,)
        assert first.kwargs["params"] == {"q": "1"}
        assert second.args == ("https://api.example.com/api/v2/test?x=1",)
        assert second.kwargs["params"] is None

    async def test_redirect_without_location_is_returned_as_is(self, client):
        client.get.side_effect = [_response(302)]
        result = await _executor().execute("op", {})
        assert result["success"] is True
        assert result["status_code"] == 302
        assert client.get.await_count == 1

    async def test_cross_origin_redirect_not_followed(self, client):
        client.get.side_effect = [_response(302, location="https://evil.example.net/steal")]
        result = await _executor().execute("op", {})
        assert result == {
            "success": False,
            "status_code": 302,
            "error": "Tool API redirected to another origin; cross-origin redirects are not followed",
        }
        assert client.get.await_count == 1

    @pytest.mark.parametrize("status", [301, 302, 303])
    async def test_post_redirect_switches_to_get_without_body(self, client, status):
        client.post.return_value = _response(status, location="/api/result")
        client.get.return_value = _response(200, data={"done": True})

        result = await _executor(method="POST").execute("op", {"body": {"a": 1}})

        assert result["data"] == {"done": True}
        assert client.post.await_args.kwargs["json"] == {"a": 1}
        client.get.assert_awaited_once()
        assert client.get.await_args.args == ("https://api.example.com/api/result",)
        assert "json" not in client.get.await_args.kwargs

    async def test_post_307_keeps_method_and_body(self, client):
        client.post.side_effect = [_response(307, location="/api/other"), _response(200)]
        await _executor(method="POST").execute("op", {"body": {"a": 1}})
        assert client.post.await_count == 2
        assert client.post.await_args.kwargs["json"] == {"a": 1}
        client.get.assert_not_awaited()

    async def test_too_many_redirects(self, client):
        client.get.return_value = _response(302, location="/api/test")
        result = await _executor().execute("op", {})
        assert result == {"success": False, "error": "Too many redirects"}
        assert client.get.await_count == mod._MAX_REDIRECTS + 1
