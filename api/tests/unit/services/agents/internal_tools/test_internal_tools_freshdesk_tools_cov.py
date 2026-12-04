"""Coverage tests for Freshdesk internal tools."""

from __future__ import annotations

import base64
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import freshdesk_tools as ft

MOD = "src.services.agents.internal_tools.freshdesk_tools"
RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"
CREDS = {"subdomain": "acme", "api_key": "k1"}


def _http_client(status_code: int = 200, payload=None):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload
    client = MagicMock()
    client.request = AsyncMock(return_value=response)
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=client)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    return factory, client, response


class TestTypesafeClient:
    async def test_no_runtime_context(self):
        assert await ft._get_typesafe_client(None) is None

    async def test_no_credentials(self):
        with patch(RESOLVER) as resolver:
            resolver.return_value.get_typesafe_credentials = AsyncMock(return_value=None)
            assert await ft._get_typesafe_client(MagicMock()) is None

    async def test_builds_client(self):
        with (
            patch(RESOLVER) as resolver,
            patch("src.core.typesafe_client.make_typesafe_client", return_value="client") as make,
        ):
            resolver.return_value.get_typesafe_credentials = AsyncMock(return_value={"api_key": "x"})
            assert await ft._get_typesafe_client(MagicMock()) == "client"
        make.assert_called_once_with({"api_key": "x"})

    async def test_resolver_error_returns_none(self):
        with patch(RESOLVER) as resolver:
            resolver.return_value.get_typesafe_credentials = AsyncMock(side_effect=RuntimeError("boom"))
            assert await ft._get_typesafe_client(MagicMock()) is None


class TestCredentials:
    async def test_missing_context(self):
        with pytest.raises(ValueError, match="No runtime context"):
            await ft._get_freshdesk_credentials(None, "tool")

    async def test_not_configured(self):
        with patch(RESOLVER) as resolver:
            resolver.return_value.get_freshdesk_credentials = AsyncMock(return_value=None)
            with pytest.raises(ValueError, match="not configured"):
                await ft._get_freshdesk_credentials(MagicMock(), "tool")

    async def test_returns_creds(self):
        with patch(RESOLVER) as resolver:
            resolver.return_value.get_freshdesk_credentials = AsyncMock(return_value=CREDS)
            assert await ft._get_freshdesk_credentials(MagicMock(), "tool") == CREDS
            resolver.return_value.get_freshdesk_credentials.assert_awaited_once_with("tool")


class TestMakeRequest:
    async def test_returns_json_with_basic_auth(self):
        factory, client, response = _http_client(200, {"id": 5})
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            result = await ft._make_freshdesk_request("GET", "/tickets", CREDS, params={"a": 1})
        assert result == {"id": 5}
        kwargs = client.request.await_args.kwargs
        assert kwargs["url"] == "https://acme.freshdesk.com/api/v2/tickets"
        assert kwargs["headers"]["Authorization"] == "Basic " + base64.b64encode(b"k1:X").decode()
        assert kwargs["params"] == {"a": 1}
        response.raise_for_status.assert_called_once()

    async def test_no_content(self):
        factory, _, _ = _http_client(204)
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            assert await ft._make_freshdesk_request("DELETE", "/tickets/1", CREDS) == {}


class TestCreateTicket:
    async def test_with_email(self):
        req = AsyncMock(return_value={"id": 9, "subject": "S", "description_text": "D"})
        with patch(f"{MOD}._make_freshdesk_request", req):
            ticket = await ft.create_freshdesk_ticket(
                "acme", "k1", "S", "D", requester_email="a@b.c", priority="urgent"
            )
        body = req.await_args.kwargs["json_data"]
        assert body["email"] == "a@b.c"
        assert body["priority"] == 4
        assert body["tags"] == ["ai_handoff"]
        assert "name" not in body
        assert ticket["url"] == "https://acme.freshdesk.com/a/tickets/9"

    async def test_without_email_uses_placeholder_name(self):
        req = AsyncMock(return_value={"id": 1})
        with patch(f"{MOD}._make_freshdesk_request", req):
            await ft.create_freshdesk_ticket("acme", "k1", "S", "D", priority="bogus", tags=["x"])
        body = req.await_args.kwargs["json_data"]
        assert body["name"] == "Support Request"
        assert body["priority"] == 2
        assert body["tags"] == ["x"]

    async def test_internal_success(self):
        with (
            patch(f"{MOD}._get_freshdesk_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}.create_freshdesk_ticket", AsyncMock(return_value={"id": 3})) as create,
        ):
            result = await ft.internal_create_freshdesk_ticket("S", "D", runtime_context=MagicMock())
        assert result == {"success": True, "ticket": {"id": 3}}
        assert create.await_args.kwargs["subdomain"] == "acme"

    async def test_internal_failure(self):
        result = await ft.internal_create_freshdesk_ticket("S", "D")
        assert result["success"] is False
        assert "No runtime context" in result["error"]


class TestUpdateTicket:
    async def test_all_fields(self):
        req = AsyncMock(return_value={"id": 7})
        with (
            patch(f"{MOD}._get_freshdesk_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_freshdesk_request", req),
        ):
            result = await ft.internal_update_freshdesk_ticket(
                7, status="resolved", priority="high", subject="New", tags=[], runtime_context=MagicMock()
            )
        assert result["success"] is True
        assert result["ticket"]["id"] == 7
        assert req.await_args.args[:2] == ("PUT", "/tickets/7")
        assert req.await_args.kwargs["json_data"] == {"status": 4, "priority": 3, "subject": "New", "tags": []}

    async def test_no_updates(self):
        with patch(f"{MOD}._get_freshdesk_credentials", AsyncMock(return_value=CREDS)):
            result = await ft.internal_update_freshdesk_ticket(7, runtime_context=MagicMock())
        assert result == {"success": False, "error": "No fields to update provided"}

    async def test_error(self):
        with (
            patch(f"{MOD}._get_freshdesk_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_freshdesk_request", AsyncMock(side_effect=RuntimeError("api down"))),
        ):
            result = await ft.internal_update_freshdesk_ticket(7, status="open", runtime_context=MagicMock())
        assert result == {"success": False, "error": "api down"}


class TestReplyAndList:
    async def test_reply_success(self):
        req = AsyncMock(return_value={"id": 44})
        with (
            patch(f"{MOD}._get_freshdesk_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_freshdesk_request", req),
        ):
            result = await ft.internal_add_freshdesk_reply(2, "hello", runtime_context=MagicMock())
        assert result == {"success": True, "conversation_id": 44}
        assert req.await_args.args[1] == "/tickets/2/reply"
        assert req.await_args.kwargs["json_data"] == {"body": "hello"}

    async def test_reply_error(self):
        result = await ft.internal_add_freshdesk_reply(2, "hello")
        assert result["success"] is False

    async def test_list_with_status_filter(self):
        req = AsyncMock(return_value=[{"id": 1, "subject": "A"}])
        with (
            patch(f"{MOD}._get_freshdesk_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_freshdesk_request", req),
            patch(f"{MOD}._get_typesafe_client", AsyncMock(return_value=None)),
        ):
            result = await ft.internal_list_freshdesk_tickets(
                status="open", max_results=500, runtime_context=MagicMock()
            )
        assert result["success"] is True
        assert result["total"] == 1
        assert req.await_args.kwargs["params"]["filter"] == "open"
        assert req.await_args.kwargs["params"]["per_page"] == 100

    async def test_list_non_list_payload(self):
        with (
            patch(f"{MOD}._get_freshdesk_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_freshdesk_request", AsyncMock(return_value={"unexpected": True})),
            patch(f"{MOD}._get_typesafe_client", AsyncMock(return_value=None)),
        ):
            result = await ft.internal_list_freshdesk_tickets(runtime_context=MagicMock())
        assert result["tickets"] == []
        assert result["total"] == 0

    async def test_list_error(self):
        result = await ft.internal_list_freshdesk_tickets()
        assert result["success"] is False
        assert "No runtime context" in result["error"]
