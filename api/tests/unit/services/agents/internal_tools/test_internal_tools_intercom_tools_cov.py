"""Coverage tests for Intercom internal tools."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import intercom_tools as it

MOD = "src.services.agents.internal_tools.intercom_tools"
RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"
CREDS = {"access_token": "tok"}


def _http_client(status_code: int = 200, payload=None):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload
    client = MagicMock()
    client.request = AsyncMock(return_value=response)
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=client)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    return factory, client


class TestTypesafeClient:
    async def test_no_runtime_context(self):
        assert await it._get_typesafe_client(None) is None

    async def test_no_credentials(self):
        with patch(RESOLVER) as resolver:
            resolver.return_value.get_typesafe_credentials = AsyncMock(return_value=None)
            assert await it._get_typesafe_client(MagicMock()) is None

    async def test_builds_client(self):
        with (
            patch(RESOLVER) as resolver,
            patch("src.core.typesafe_client.make_typesafe_client", return_value="client"),
        ):
            resolver.return_value.get_typesafe_credentials = AsyncMock(return_value={"api_key": "x"})
            assert await it._get_typesafe_client(MagicMock()) == "client"

    async def test_error_returns_none(self):
        with patch(RESOLVER, side_effect=RuntimeError("boom")):
            assert await it._get_typesafe_client(MagicMock()) is None


class TestCredentials:
    async def test_missing_context(self):
        with pytest.raises(ValueError, match="No runtime context"):
            await it._get_intercom_credentials(None, "tool")

    async def test_not_configured(self):
        with patch(RESOLVER) as resolver:
            resolver.return_value.get_intercom_credentials = AsyncMock(return_value=None)
            with pytest.raises(ValueError, match="not configured"):
                await it._get_intercom_credentials(MagicMock(), "tool")

    async def test_returns_creds(self):
        with patch(RESOLVER) as resolver:
            resolver.return_value.get_intercom_credentials = AsyncMock(return_value=CREDS)
            assert await it._get_intercom_credentials(MagicMock(), "tool") == CREDS


class TestMakeRequest:
    async def test_returns_json(self):
        factory, client = _http_client(200, {"ok": 1})
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            assert await it._make_intercom_request("GET", "/admins", CREDS) == {"ok": 1}
        kwargs = client.request.await_args.kwargs
        assert kwargs["url"] == "https://api.intercom.io/admins"
        assert kwargs["headers"]["Authorization"] == "Bearer tok"
        assert kwargs["headers"]["Intercom-Version"] == "2.11"

    async def test_no_content(self):
        factory, _ = _http_client(204)
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            assert await it._make_intercom_request("POST", "/x", CREDS) == {}


class TestFindOrCreateContact:
    async def test_found(self):
        req = AsyncMock(return_value={"data": [{"id": "c1"}]})
        with patch(f"{MOD}._make_intercom_request", req):
            assert await it._find_or_create_contact(CREDS, "a@b.c") == "c1"
        assert req.await_count == 1

    async def test_created_with_name(self):
        req = AsyncMock(side_effect=[{"data": []}, {"id": "c2"}])
        with patch(f"{MOD}._make_intercom_request", req):
            assert await it._find_or_create_contact(CREDS, "a@b.c", "Ann") == "c2"
        assert req.await_args.kwargs["json_data"] == {"role": "user", "email": "a@b.c", "name": "Ann"}

    async def test_error_returns_none(self):
        with patch(f"{MOD}._make_intercom_request", AsyncMock(side_effect=RuntimeError("x"))):
            assert await it._find_or_create_contact(CREDS, "a@b.c") is None


class TestCreateConversation:
    async def test_no_contact(self):
        result = await it.create_intercom_conversation("tok", "hi")
        assert result == {"id": None, "note": "No contact resolved, conversation not created"}

    async def test_admin_initiated(self):
        req = AsyncMock(side_effect=[{"admins": [{"id": 77}]}, {"conversation_id": "cv1"}])
        with (
            patch(f"{MOD}._find_or_create_contact", AsyncMock(return_value="c1")),
            patch(f"{MOD}._make_intercom_request", req),
        ):
            result = await it.create_intercom_conversation("tok", "hi", contact_email="a@b.c")
        assert result == {"id": "cv1", "contact_id": "c1"}
        body = req.await_args.kwargs["json_data"]
        assert body["from"] == {"type": "admin", "id": "77"}
        assert body["to"] == {"type": "user", "id": "c1"}

    async def test_fallback_when_admin_lookup_fails(self):
        req = AsyncMock(side_effect=[RuntimeError("admins"), {"id": "m1"}])
        with (
            patch(f"{MOD}._find_or_create_contact", AsyncMock(return_value="c1")),
            patch(f"{MOD}._make_intercom_request", req),
        ):
            result = await it.create_intercom_conversation("tok", "hi", contact_email="a@b.c")
        assert result == {"id": "m1", "contact_id": "c1"}
        assert req.await_args.kwargs["json_data"] == {"type": "user", "id": "c1", "body": "hi"}

    async def test_message_failure(self):
        req = AsyncMock(side_effect=[{"admins": []}, RuntimeError("send failed")])
        with (
            patch(f"{MOD}._find_or_create_contact", AsyncMock(return_value="c1")),
            patch(f"{MOD}._make_intercom_request", req),
        ):
            result = await it.create_intercom_conversation("tok", "hi", contact_email="a@b.c")
        assert result == {"id": None, "note": "send failed"}

    async def test_internal_success(self):
        with (
            patch(f"{MOD}._get_intercom_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}.create_intercom_conversation", AsyncMock(return_value={"id": "cv"})) as create,
        ):
            result = await it.internal_create_intercom_conversation("hi", "a@b.c", "Ann", runtime_context=MagicMock())
        assert result == {"success": True, "conversation": {"id": "cv"}}
        create.assert_awaited_once_with(
            access_token="tok", message_body="hi", contact_email="a@b.c", contact_name="Ann"
        )

    async def test_internal_error(self):
        result = await it.internal_create_intercom_conversation("hi")
        assert result["success"] is False
        assert "No runtime context" in result["error"]


class TestReplyAndClose:
    async def test_reply_success(self):
        req = AsyncMock(side_effect=[{"admins": [{"id": 1}]}, {"id": "cv", "state": "open"}])
        with (
            patch(f"{MOD}._get_intercom_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_intercom_request", req),
        ):
            result = await it.internal_reply_intercom_conversation("cv", "hello", runtime_context=MagicMock())
        assert result["success"] is True
        assert result["conversation"]["url"].endswith("/conversation/cv")
        assert req.await_args.args[1] == "/conversations/cv/reply"
        assert req.await_args.kwargs["json_data"]["admin_id"] == "1"

    async def test_reply_no_admin(self):
        with (
            patch(f"{MOD}._get_intercom_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_intercom_request", AsyncMock(return_value={"admins": []})),
        ):
            result = await it.internal_reply_intercom_conversation("cv", "hello", runtime_context=MagicMock())
        assert result == {"success": False, "error": "No Intercom admin found to reply as"}

    async def test_reply_error(self):
        result = await it.internal_reply_intercom_conversation("cv", "hello")
        assert result["success"] is False

    async def test_close_success(self):
        req = AsyncMock(side_effect=[{"admins": [{"id": 2}]}, {"id": "cv", "state": "closed", "open": False}])
        with (
            patch(f"{MOD}._get_intercom_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_intercom_request", req),
        ):
            result = await it.internal_close_intercom_conversation("cv", runtime_context=MagicMock())
        assert result["success"] is True
        assert result["conversation"]["state"] == "closed"
        assert req.await_args.kwargs["json_data"] == {"message_type": "close", "type": "admin", "admin_id": "2"}

    async def test_close_no_admin(self):
        with (
            patch(f"{MOD}._get_intercom_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_intercom_request", AsyncMock(return_value={})),
        ):
            result = await it.internal_close_intercom_conversation("cv", runtime_context=MagicMock())
        assert result == {"success": False, "error": "No Intercom admin found"}

    async def test_close_error(self):
        result = await it.internal_close_intercom_conversation("cv")
        assert result["success"] is False


class TestList:
    async def test_all_state_omits_filter(self):
        req = AsyncMock(return_value={"conversations": [{"id": "1", "title": "", "state": "open"}]})
        with (
            patch(f"{MOD}._get_intercom_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_intercom_request", req),
            patch(f"{MOD}._get_typesafe_client", AsyncMock(return_value=None)),
        ):
            result = await it.internal_list_intercom_conversations(
                state="all", max_results=999, runtime_context=MagicMock()
            )
        assert result["success"] is True
        assert result["total"] == 1
        assert req.await_args.kwargs["params"] == {"per_page": 150}

    async def test_error(self):
        result = await it.internal_list_intercom_conversations()
        assert result["success"] is False
