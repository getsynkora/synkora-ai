"""Coverage tests for Mailisk internal tools."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.agents.internal_tools import mailisk_tools as mt

MOD = "src.services.agents.internal_tools.mailisk_tools"
FACTORY = "src.core.database.get_async_session_factory"
RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"
DECRYPT = "src.services.agents.security.decrypt_value"
SUFFIX = mt.MAILISK_DEFAULT_DOMAIN_SUFFIX
CTX = SimpleNamespace(agent_id=uuid.uuid4(), tenant_id=uuid.uuid4())
CONFIG = mt.MailiskConfig(api_key="key", namespace="ns", base_url="https://api.test/")


def _session_factory(*scalars):
    results = []
    for value in scalars:
        result = MagicMock()
        result.scalar_one_or_none.return_value = value
        results.append(result)
    db = MagicMock()
    db.execute = AsyncMock(side_effect=results)
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=db)
    session_cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=MagicMock(return_value=session_cm))


def _http_client(get):
    client = MagicMock()
    client.get = get
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=client)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    return factory, client


class TestPureHelpers:
    def test_normalize_namespace(self):
        assert mt._normalize_namespace(None) is None
        assert mt._normalize_namespace(f" MyNS{SUFFIX} ") == "myns"
        assert mt._normalize_namespace(SUFFIX) is None
        assert mt._normalize_namespace("Plain") == "plain"

    def test_slugify_local_part(self):
        assert mt._slugify_local_part("Sign Up!! Flow") == "sign-up-flow"
        assert mt._slugify_local_part("***") == "synkora"
        assert len(mt._slugify_local_part("a" * 100)) == 48

    def test_extract_local_part_and_namespace(self):
        assert mt._extract_local_part_and_namespace(None) == (None, None)
        assert mt._extract_local_part_and_namespace("no-at-sign") == (None, None)
        assert mt._extract_local_part_and_namespace("user@gmail.com") == ("user", None)
        assert mt._extract_local_part_and_namespace(f"@ns{SUFFIX}") == (None, None)
        assert mt._extract_local_part_and_namespace(f" user@ns{SUFFIX}") == ("user", "ns")
        assert mt._extract_local_part_and_namespace(f"user@{SUFFIX}") == ("user", None)

    def test_build_to_addr_prefix(self):
        assert mt._build_to_addr_prefix(f"user@ns{SUFFIX}", "ignored") == "user@"
        assert mt._build_to_addr_prefix("not-an-email", " pre ") == "pre"
        assert mt._build_to_addr_prefix(None, None) is None

    def test_parse_timeout_seconds(self):
        assert mt._parse_timeout_seconds(None) == 60.0
        assert mt._parse_timeout_seconds(10) == 1.0
        assert mt._parse_timeout_seconds(2500) == 2.5

    def test_extract_response_error(self):
        resp = MagicMock(status_code=400, text="raw body")
        resp.json.return_value = {"error": "bad namespace"}
        assert mt._extract_response_error(resp) == "bad namespace"

        resp.json.return_value = ["not", "a", "dict"]
        assert mt._extract_response_error(resp) == "raw body"

        resp.json.side_effect = ValueError("not json")
        resp.text = "  "
        assert mt._extract_response_error(resp) == "Mailisk request failed with status 400"

    def test_extract_payload_items(self):
        assert mt._extract_payload_items([1, 2]) == [1, 2]
        assert mt._extract_payload_items({"data": [3]}) == [3]
        assert mt._extract_payload_items({"data": "nope"}) == []
        assert mt._extract_payload_items("string") == []

    def test_normalize_email_record(self):
        record = mt._normalize_email_record(
            {"id": "e1", "from": {"address": "a@b.c", "name": "A"}, "to": [{"address": "x@y.z"}, {}], "subject": "Hi"}
        )
        assert record["from_address"] == "a@b.c"
        assert record["from_name"] == "A"
        assert record["to_addresses"] == ["x@y.z"]
        assert record["headers"] == {}
        assert record["attachments"] == []

    def test_extract_text_content(self):
        assert mt._extract_text_content("plain", "<p>Hello <b>World</b></p>") == "plain\nHello World"
        assert mt._extract_text_content(None, "<p></p>") == ""

    def test_extract_links(self):
        html = '<a href="https://a.test/verify?x=1&amp;y=2">v</a><a href="/relative">r</a>'
        links = mt._extract_links_from_email("see http://b.test/path).", html)
        assert links[0] == "https://a.test/verify?x=1&y=2"
        assert "http://b.test/path" in links
        assert all(link.startswith("http") for link in links)

    def test_extract_verification_code(self):
        assert mt._extract_verification_code(None, None) is None
        assert mt._extract_verification_code("Your code is 123456", None) == "123456"
        assert mt._extract_verification_code("PIN: AB-99", None, code_length=0, regex=r"[A-Z]{2}-\d{2}") == "AB-99"
        assert mt._extract_verification_code("otp 4821 now", None, code_length=6) == "4821"
        assert mt._extract_verification_code("no digits here", None) is None

    def test_pick_matching_link(self):
        links = ["http://app.test/verify", "https://other.test/x", "https://app.test/verify?t=1"]
        assert mt._pick_matching_link(links, domain_includes="APP.test") == "https://app.test/verify?t=1"
        assert mt._pick_matching_link(links, url_includes="VERIFY", prefer_https=False) == "http://app.test/verify"
        assert mt._pick_matching_link(["http://only.test"]) == "http://only.test"
        assert mt._pick_matching_link(links, domain_includes="missing") is None


# Mailisk's own API host; any other base URL goes through the guarded request instead of httpx.
VENDOR_CONFIG = mt.MailiskConfig(api_key="key", namespace="ns", base_url=mt.MAILISK_DEFAULT_BASE_URL)


class TestMailiskGet:
    async def test_success(self):
        response = MagicMock()
        response.json.return_value = {"data": []}
        factory, client = _http_client(AsyncMock(return_value=response))
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            result = await mt._mailisk_get(VENDOR_CONFIG, "/api/namespaces", params={"a": 1}, timeout_s=5.0)
        assert result == {"data": []}
        factory.assert_called_once_with(
            base_url=mt.MAILISK_DEFAULT_BASE_URL,
            headers={"Accept": "application/json", "X-Api-Key": "key"},
            timeout=5.0,
        )
        client.get.assert_awaited_once_with("/api/namespaces", params={"a": 1})

    async def test_timeout(self):
        factory, _ = _http_client(AsyncMock(side_effect=httpx.ReadTimeout("slow")))
        with patch(f"{MOD}.httpx.AsyncClient", factory), pytest.raises(ValueError, match="Timed out waiting"):
            await mt._mailisk_get(VENDOR_CONFIG, "/x")

    async def test_http_status_error(self):
        error_response = MagicMock(status_code=403, text="")
        error_response.json.return_value = {"message": "Forbidden namespace"}
        response = MagicMock()
        response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "403", request=MagicMock(), response=error_response
        )
        factory, _ = _http_client(AsyncMock(return_value=response))
        with patch(f"{MOD}.httpx.AsyncClient", factory), pytest.raises(ValueError, match="Forbidden namespace"):
            await mt._mailisk_get(VENDOR_CONFIG, "/x")


class TestResolveOauthApp:
    async def test_requires_agent_id(self):
        with pytest.raises(ValueError, match="require runtime context with agent_id"):
            await mt._resolve_mailisk_oauth_app(SimpleNamespace(agent_id=None), "tool")

    async def test_tool_not_linked(self):
        with (
            patch(FACTORY, _session_factory(None)),
            pytest.raises(ValueError, match="No Mailisk integration configured"),
        ):
            await mt._resolve_mailisk_oauth_app(CTX, "tool")

    async def test_no_active_app(self):
        tool = SimpleNamespace(oauth_app_id=uuid.uuid4())
        with (
            patch(FACTORY, _session_factory(tool, None)),
            patch(RESOLVER),
            pytest.raises(ValueError, match="No active Mailisk integration"),
        ):
            await mt._resolve_mailisk_oauth_app(CTX, "tool")

    async def test_success(self):
        tool = SimpleNamespace(oauth_app_id=uuid.uuid4())
        app = SimpleNamespace(id=1, provider="mailisk", is_active=True, is_default=False, api_token="enc", config=None)
        with patch(FACTORY, _session_factory(tool, app)), patch(RESOLVER):
            result = await mt._resolve_mailisk_oauth_app(CTX, "tool")
        assert result == {
            "id": 1,
            "provider": "mailisk",
            "is_active": True,
            "is_default": False,
            "api_token": "enc",
            "config": {},
        }


class TestResolveConfig:
    async def test_missing_api_key(self):
        with (
            patch(f"{MOD}._resolve_mailisk_oauth_app", AsyncMock(return_value={"config": {"namespace": "ns"}})),
            pytest.raises(ValueError, match="API key not configured"),
        ):
            await mt._resolve_mailisk_config(CTX, "tool")

    async def test_missing_namespace(self):
        app = {"api_token": "enc", "config": {}}
        with (
            patch(f"{MOD}._resolve_mailisk_oauth_app", AsyncMock(return_value=app)),
            patch(DECRYPT, return_value="plain"),
            pytest.raises(ValueError, match="namespace not configured"),
        ):
            await mt._resolve_mailisk_config(CTX, "tool")

    async def test_success_prefers_explicit_namespace(self):
        app = {"api_token": "enc", "config": {"namespace": "fromapp", "base_url": "https://custom.test/"}}
        with (
            patch(f"{MOD}._resolve_mailisk_oauth_app", AsyncMock(return_value=app)),
            patch(DECRYPT, return_value="plain"),
        ):
            resolved = await mt._resolve_mailisk_config(CTX, "tool", namespace=f"Explicit{SUFFIX}")
        assert resolved == mt.MailiskConfig(api_key="plain", namespace="explicit", base_url="https://custom.test")

    async def test_namespace_optional(self):
        app = {"api_token": "enc", "config": None}
        with (
            patch(f"{MOD}._resolve_mailisk_oauth_app", AsyncMock(return_value=app)),
            patch(DECRYPT, return_value="plain"),
        ):
            resolved = await mt._resolve_mailisk_config(CTX, "tool", require_namespace=False)
        assert resolved.namespace == ""
        assert resolved.base_url == mt.MAILISK_DEFAULT_BASE_URL.rstrip("/")


class TestListNamespaces:
    async def test_success(self):
        with (
            patch(f"{MOD}._resolve_mailisk_config", AsyncMock(return_value=CONFIG)) as resolve,
            patch(f"{MOD}._mailisk_get", AsyncMock(return_value={"data": [{"namespace": "ns"}]})) as get,
        ):
            result = await mt.internal_mailisk_list_namespaces(config={"_tool_name": "custom"}, runtime_context=CTX)
        resolve.assert_awaited_once_with(CTX, "custom", require_namespace=False)
        assert get.await_args.args == (CONFIG, "/api/namespaces")
        assert result == {
            "success": True,
            "count": 1,
            "namespaces": [{"namespace": "ns"}],
            "default_namespace": "ns",
        }

    async def test_error(self):
        result = await mt.internal_mailisk_list_namespaces(runtime_context=None)
        assert result["success"] is False
        assert "agent_id" in result["error"]


class TestGenerateTestEmail:
    async def test_success(self):
        with (
            patch(f"{MOD}._resolve_mailisk_config", AsyncMock(return_value=CONFIG)),
            patch(f"{MOD}.secrets.token_hex", return_value="abc123"),
        ):
            result = await mt.internal_mailisk_generate_test_email("Sign Up", runtime_context=CTX)
        assert result["success"] is True
        assert result["local_part"].startswith("sign-up-")
        assert result["local_part"].endswith("-abc123")
        assert result["email"] == f"{result['local_part']}@ns{SUFFIX}"
        assert result["domain"] == f"ns{SUFFIX}"
        assert result["to_addr_prefix"] == f"{result['local_part']}@"

    async def test_error(self):
        with patch(f"{MOD}._resolve_mailisk_config", AsyncMock(side_effect=ValueError("no namespace"))):
            result = await mt.internal_mailisk_generate_test_email(runtime_context=CTX)
        assert result == {"success": False, "error": "no namespace"}


class TestWaitForEmail:
    async def test_derives_namespace_and_builds_params(self):
        payload = {"data": [{"id": "e1", "subject": "Verify"}], "total_count": 5}
        with (
            patch(f"{MOD}._resolve_mailisk_config", AsyncMock(return_value=CONFIG)) as resolve,
            patch(f"{MOD}._mailisk_get", AsyncMock(return_value=payload)) as get,
        ):
            result = await mt.internal_mailisk_wait_for_email(
                recipient_email=f"user@ns{SUFFIX}",
                from_addr_includes="noreply",
                subject_includes="Verify",
                timeout_ms=5000,
                limit=10_000,
                runtime_context=CTX,
            )
        assert resolve.await_args.kwargs == {"namespace": "ns"}
        assert get.await_args.args == (CONFIG, "/api/emails/ns/inbox")
        params = get.await_args.kwargs["params"]
        assert params["limit"] == mt.MAILISK_EMAIL_LIMIT_MAX
        assert params["to_addr_prefix"] == "user@"
        assert params["from_addr_includes"] == "noreply"
        assert params["subject_includes"] == "Verify"
        assert params["wait"] == "true"
        assert get.await_args.kwargs["timeout_s"] == 5.0
        assert result["success"] is True
        assert result["count"] == 1
        assert result["total_count"] == 5
        assert result["latest_email"]["id"] == "e1"
        assert result["query"]["to_addr_prefix"] == "user@"

    async def test_list_payload_no_wait(self):
        with (
            patch(f"{MOD}._resolve_mailisk_config", AsyncMock(return_value=CONFIG)),
            patch(f"{MOD}._mailisk_get", AsyncMock(return_value=[])) as get,
        ):
            result = await mt.internal_mailisk_wait_for_email(wait=False, limit=0, runtime_context=CTX)
        params = get.await_args.kwargs["params"]
        assert params == {"limit": mt.MAILISK_EMAIL_LIMIT_MIN}
        assert result["total_count"] == 0
        assert result["latest_email"] is None

    async def test_error(self):
        with patch(f"{MOD}._resolve_mailisk_config", AsyncMock(side_effect=ValueError("nope"))):
            result = await mt.internal_mailisk_wait_for_email(runtime_context=CTX)
        assert result == {"success": False, "error": "nope"}


class TestWaitForVerificationCode:
    async def test_email_failure_passthrough(self):
        failure = {"success": False, "error": "x"}
        with patch(f"{MOD}.internal_mailisk_wait_for_email", AsyncMock(return_value=failure)):
            assert await mt.internal_mailisk_wait_for_verification_code(runtime_context=CTX) == failure

    async def test_no_email(self):
        with patch(
            f"{MOD}.internal_mailisk_wait_for_email", AsyncMock(return_value={"success": True, "latest_email": None})
        ):
            result = await mt.internal_mailisk_wait_for_verification_code(runtime_context=CTX)
        assert result == {"success": False, "error": "No matching email found."}

    async def test_no_code(self):
        email = {"text": "welcome aboard", "html": None}
        with patch(
            f"{MOD}.internal_mailisk_wait_for_email", AsyncMock(return_value={"success": True, "latest_email": email})
        ):
            result = await mt.internal_mailisk_wait_for_verification_code(runtime_context=CTX)
        assert result["success"] is False
        assert "no verification code" in result["error"]
        assert result["email"] is email

    async def test_code_found(self):
        email = {"text": None, "html": "<p>Your code: <b>654321</b></p>"}
        waited = {"success": True, "latest_email": email, "namespace": "ns"}
        with patch(f"{MOD}.internal_mailisk_wait_for_email", AsyncMock(return_value=waited)):
            result = await mt.internal_mailisk_wait_for_verification_code(runtime_context=CTX)
        assert result == {"success": True, "code": "654321", "code_length": 6, "namespace": "ns", "email": email}


class TestWaitForVerificationLink:
    async def test_email_failure_passthrough(self):
        failure = {"success": False, "error": "x"}
        with patch(f"{MOD}.internal_mailisk_wait_for_email", AsyncMock(return_value=failure)):
            assert await mt.internal_mailisk_wait_for_verification_link(runtime_context=CTX) == failure

    async def test_no_email(self):
        with patch(
            f"{MOD}.internal_mailisk_wait_for_email", AsyncMock(return_value={"success": True, "latest_email": None})
        ):
            result = await mt.internal_mailisk_wait_for_verification_link(runtime_context=CTX)
        assert result == {"success": False, "error": "No matching email found."}

    async def test_no_matching_link(self):
        email = {"text": "visit https://other.test/x", "html": None}
        with patch(
            f"{MOD}.internal_mailisk_wait_for_email", AsyncMock(return_value={"success": True, "latest_email": email})
        ):
            result = await mt.internal_mailisk_wait_for_verification_link(
                domain_includes="app.test", runtime_context=CTX
            )
        assert result["success"] is False
        assert result["links"] == ["https://other.test/x"]

    async def test_link_found(self):
        email = {"text": None, "html": '<a href="https://app.test/verify?t=1">Verify</a>'}
        waited = {"success": True, "latest_email": email, "namespace": "ns"}
        with patch(f"{MOD}.internal_mailisk_wait_for_email", AsyncMock(return_value=waited)):
            result = await mt.internal_mailisk_wait_for_verification_link(url_includes="verify", runtime_context=CTX)
        assert result["success"] is True
        assert result["link"] == "https://app.test/verify?t=1"
        assert result["namespace"] == "ns"
