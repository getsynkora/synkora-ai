"""Coverage tests for HubSpot internal tools."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import hubspot_tools as ht

MOD = "src.services.agents.internal_tools.hubspot_tools"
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
        assert await ht._get_typesafe_client(None) is None

    async def test_no_credentials(self):
        with patch(RESOLVER) as resolver:
            resolver.return_value.get_typesafe_credentials = AsyncMock(return_value=None)
            assert await ht._get_typesafe_client(MagicMock()) is None

    async def test_builds_client(self):
        with (
            patch(RESOLVER) as resolver,
            patch("src.core.typesafe_client.make_typesafe_client", return_value="client"),
        ):
            resolver.return_value.get_typesafe_credentials = AsyncMock(return_value={"api_key": "x"})
            assert await ht._get_typesafe_client(MagicMock()) == "client"

    async def test_error_returns_none(self):
        with patch(RESOLVER, side_effect=RuntimeError("boom")):
            assert await ht._get_typesafe_client(MagicMock()) is None


class TestCredentials:
    async def test_missing_context(self):
        with pytest.raises(ValueError, match="No runtime context"):
            await ht._get_hubspot_credentials(None, "tool")

    async def test_not_configured(self):
        with patch(RESOLVER) as resolver:
            resolver.return_value.get_hubspot_credentials = AsyncMock(return_value={})
            with pytest.raises(ValueError, match="not configured"):
                await ht._get_hubspot_credentials(MagicMock(), "tool")

    async def test_returns_creds(self):
        with patch(RESOLVER) as resolver:
            resolver.return_value.get_hubspot_credentials = AsyncMock(return_value=CREDS)
            assert await ht._get_hubspot_credentials(MagicMock(), "tool") == CREDS


class TestMakeRequest:
    async def test_returns_json(self):
        factory, client = _http_client(200, {"id": "1"})
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            result = await ht._make_hubspot_request("GET", "/crm/v3/objects/tickets", CREDS)
        assert result == {"id": "1"}
        kwargs = client.request.await_args.kwargs
        assert kwargs["url"] == "https://api.hubapi.com/crm/v3/objects/tickets"
        assert kwargs["headers"]["Authorization"] == "Bearer tok"

    async def test_no_content(self):
        factory, _ = _http_client(204)
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            assert await ht._make_hubspot_request("PUT", "/x", CREDS) == {}


class TestCreateTicket:
    async def test_without_contact(self):
        req = AsyncMock(return_value={"id": "10", "properties": {"subject": "S"}})
        with patch(f"{MOD}._make_hubspot_request", req):
            ticket = await ht.create_hubspot_ticket("tok", "S", "C", priority="urgent")
        assert ticket["id"] == "10"
        assert ticket["subject"] == "S"
        props = req.await_args.kwargs["json_data"]["properties"]
        assert props["hs_ticket_priority"] == "HIGH"
        assert req.await_count == 1

    async def test_with_contact_associates(self):
        with (
            patch(f"{MOD}._make_hubspot_request", AsyncMock(return_value={"id": "10"})),
            patch(f"{MOD}._associate_contact_to_ticket", AsyncMock()) as assoc,
        ):
            await ht.create_hubspot_ticket("tok", "S", "C", contact_email="a@b.c")
        assoc.assert_awaited_once_with({"access_token": "tok"}, "10", "a@b.c")

    async def test_association_failure_is_swallowed(self):
        with (
            patch(f"{MOD}._make_hubspot_request", AsyncMock(return_value={"id": "10"})),
            patch(f"{MOD}._associate_contact_to_ticket", AsyncMock(side_effect=RuntimeError("x"))),
        ):
            ticket = await ht.create_hubspot_ticket("tok", "S", "C", contact_email="a@b.c")
        assert ticket["id"] == "10"


class TestAssociateContact:
    async def test_existing_contact(self):
        req = AsyncMock(side_effect=[{"results": [{"id": "c1"}]}, {}])
        with patch(f"{MOD}._make_hubspot_request", req):
            await ht._associate_contact_to_ticket(CREDS, "t1", "a@b.c")
        assert req.await_count == 2
        assert req.await_args.args[1] == "/crm/v4/objects/tickets/t1/associations/contacts/c1"

    async def test_creates_contact_when_search_fails(self):
        req = AsyncMock(side_effect=[RuntimeError("search"), {"id": "c2"}, {}])
        with patch(f"{MOD}._make_hubspot_request", req):
            await ht._associate_contact_to_ticket(CREDS, "t1", "a@b.c")
        assert req.await_args_list[1].kwargs["json_data"] == {"properties": {"email": "a@b.c"}}
        assert req.await_args.args[1].endswith("/contacts/c2")

    async def test_create_failure_returns_without_association(self):
        req = AsyncMock(side_effect=[{"results": []}, RuntimeError("create")])
        with patch(f"{MOD}._make_hubspot_request", req):
            assert await ht._associate_contact_to_ticket(CREDS, "t1", "a@b.c") is None
        assert req.await_count == 2

    async def test_created_contact_without_id(self):
        req = AsyncMock(side_effect=[{"results": []}, {}])
        with patch(f"{MOD}._make_hubspot_request", req):
            await ht._associate_contact_to_ticket(CREDS, "t1", "a@b.c")
        assert req.await_count == 2


class TestInternalTools:
    async def test_create_success(self):
        with (
            patch(f"{MOD}._get_hubspot_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}.create_hubspot_ticket", AsyncMock(return_value={"id": "1"})) as create,
        ):
            result = await ht.internal_create_hubspot_ticket("S", "C", runtime_context=MagicMock())
        assert result == {"success": True, "ticket": {"id": "1"}}
        assert create.await_args.kwargs["access_token"] == "tok"

    async def test_create_error(self):
        result = await ht.internal_create_hubspot_ticket("S", "C")
        assert result["success"] is False
        assert "No runtime context" in result["error"]

    async def test_update_all_fields(self):
        req = AsyncMock(return_value={"id": "5", "properties": {"subject": "N"}})
        with (
            patch(f"{MOD}._get_hubspot_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_hubspot_request", req),
        ):
            result = await ht.internal_update_hubspot_ticket(
                "5", subject="N", content="C", priority="low", pipeline_stage="3", runtime_context=MagicMock()
            )
        assert result["success"] is True
        assert result["ticket"]["subject"] == "N"
        assert req.await_args.kwargs["json_data"] == {
            "properties": {"subject": "N", "content": "C", "hs_ticket_priority": "LOW", "hs_pipeline_stage": "3"}
        }

    async def test_update_nothing(self):
        with patch(f"{MOD}._get_hubspot_credentials", AsyncMock(return_value=CREDS)):
            result = await ht.internal_update_hubspot_ticket("5", runtime_context=MagicMock())
        assert result == {"success": False, "error": "No fields to update provided"}

    async def test_update_error(self):
        with (
            patch(f"{MOD}._get_hubspot_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_hubspot_request", AsyncMock(side_effect=RuntimeError("nope"))),
        ):
            result = await ht.internal_update_hubspot_ticket("5", subject="N", runtime_context=MagicMock())
        assert result == {"success": False, "error": "nope"}

    async def test_list_error(self):
        result = await ht.internal_list_hubspot_tickets()
        assert result["success"] is False

    async def test_list_success(self):
        req = AsyncMock(return_value={"results": [{"id": "1", "properties": {"subject": "A"}}]})
        with (
            patch(f"{MOD}._get_hubspot_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_hubspot_request", req),
            patch(f"{MOD}._get_typesafe_client", AsyncMock(return_value=None)),
        ):
            result = await ht.internal_list_hubspot_tickets(max_results=1000, runtime_context=MagicMock())
        assert result["success"] is True
        assert result["total"] == 1
        assert req.await_args.kwargs["params"]["limit"] == 100
