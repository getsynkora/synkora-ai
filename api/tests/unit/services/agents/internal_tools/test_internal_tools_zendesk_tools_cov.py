"""Unit tests for src/services/agents/internal_tools/zendesk_tools.py."""

import base64
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import zendesk_tools as zt

MOD = "src.services.agents.internal_tools.zendesk_tools"
RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"
CREDS = {"subdomain": "acme", "auth_type": "oauth", "access_token": "tok"}


def _http_client(response):
    client = MagicMock()
    client.request = AsyncMock(return_value=response)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm, client


def _response(status_code=200, payload=None):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload if payload is not None else {}
    return response


@pytest.fixture
def creds():
    with patch(f"{MOD}._get_zendesk_credentials", AsyncMock(return_value=dict(CREDS))) as mock:
        yield mock


@pytest.fixture
def request_mock():
    with patch(f"{MOD}._make_zendesk_request", new_callable=AsyncMock) as mock:
        yield mock


@pytest.fixture
def no_typesafe():
    with patch(f"{MOD}._get_typesafe_client", AsyncMock(return_value=None)) as mock:
        yield mock


class TestGetZendeskCredentials:
    async def test_requires_runtime_context(self):
        with pytest.raises(ValueError, match="No runtime context"):
            await zt._get_zendesk_credentials(None, "tool")

    async def test_returns_resolver_credentials(self):
        ctx = MagicMock()
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_zendesk_credentials = AsyncMock(return_value=CREDS)
            result = await zt._get_zendesk_credentials(ctx, "my_tool")

        assert result == CREDS
        resolver_cls.assert_called_once_with(ctx)
        resolver_cls.return_value.get_zendesk_credentials.assert_awaited_once_with("my_tool")

    async def test_raises_when_not_configured(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_zendesk_credentials = AsyncMock(return_value=None)
            with pytest.raises(ValueError, match="not configured"):
                await zt._get_zendesk_credentials(MagicMock(), "tool")


class TestMakeZendeskRequest:
    async def test_oauth_bearer_request(self):
        response = _response(200, {"ticket": {"id": 1}})
        cm, client = _http_client(response)
        with patch(f"{MOD}.httpx.AsyncClient", return_value=cm):
            result = await zt._make_zendesk_request("GET", "/tickets/1.json", CREDS, params={"a": 1})

        assert result == {"ticket": {"id": 1}}
        kwargs = client.request.await_args.kwargs
        assert kwargs["method"] == "GET"
        assert kwargs["url"] == "https://acme.zendesk.com/api/v2/tickets/1.json"
        assert kwargs["headers"]["Authorization"] == "Bearer tok"
        assert kwargs["params"] == {"a": 1}
        assert kwargs["json"] is None
        response.raise_for_status.assert_called_once()

    async def test_api_token_basic_auth_and_204(self):
        response = _response(204)
        cm, client = _http_client(response)
        cfg = {"subdomain": "acme", "auth_type": "api_token", "email": "a@b.co", "api_token": "secret"}
        with patch(f"{MOD}.httpx.AsyncClient", return_value=cm):
            result = await zt._make_zendesk_request("PUT", "/x.json", cfg, json_data={"k": "v"})

        assert result == {}
        expected = base64.b64encode(b"a@b.co/token:secret").decode()
        kwargs = client.request.await_args.kwargs
        assert kwargs["headers"]["Authorization"] == f"Basic {expected}"
        assert kwargs["json"] == {"k": "v"}
        response.json.assert_not_called()

    async def test_propagates_http_errors(self):
        response = _response(500)
        response.raise_for_status.side_effect = RuntimeError("server error")
        cm, _ = _http_client(response)
        with patch(f"{MOD}.httpx.AsyncClient", return_value=cm), pytest.raises(RuntimeError, match="server error"):
            await zt._make_zendesk_request("GET", "/x.json", CREDS)


class TestFormatTicket:
    def test_normalizes_fields(self):
        result = zt._format_ticket({"id": 9, "subject": "Help", "status": "open", "tags": ["a"]}, "acme")
        assert result["id"] == 9
        assert result["subject"] == "Help"
        assert result["description"] == ""
        assert result["tags"] == ["a"]
        assert result["url"] == "https://acme.zendesk.com/agent/tickets/9"


class TestGetTypesafeClient:
    async def test_none_without_runtime_context(self):
        assert await zt._get_typesafe_client(None) is None

    async def test_none_without_credentials(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_typesafe_credentials = AsyncMock(return_value=None)
            assert await zt._get_typesafe_client(MagicMock()) is None

    async def test_builds_client_from_credentials(self):
        with patch(RESOLVER) as resolver_cls, patch("src.core.typesafe_client.make_typesafe_client") as make_client:
            resolver_cls.return_value.get_typesafe_credentials = AsyncMock(return_value={"api_key": "k"})
            result = await zt._get_typesafe_client(MagicMock())

        assert result is make_client.return_value
        make_client.assert_called_once_with({"api_key": "k"})

    async def test_none_when_resolver_raises(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_typesafe_credentials = AsyncMock(side_effect=RuntimeError("db down"))
            assert await zt._get_typesafe_client(MagicMock()) is None


class TestSearchTickets:
    async def test_builds_query_and_filters_non_tickets(self, creds, request_mock, no_typesafe):
        request_mock.return_value = {
            "results": [
                {"result_type": "ticket", "id": 1, "subject": "Login error", "description": "cannot log in"},
                {"result_type": "user", "id": 2, "name": "Bob"},
            ],
            "count": 2,
        }
        ctx = MagicMock()

        result = await zt.internal_search_zendesk_tickets(
            "login", status="open", priority="high", max_results=500, runtime_context=ctx
        )

        assert result["success"] is True
        assert [t["id"] for t in result["tickets"]] == [1]
        assert result["total"] == 2
        assert result["triage"]["applied"] is False
        creds.assert_awaited_once_with(ctx, "internal_search_zendesk_tickets")
        request_mock.assert_awaited_once_with(
            "GET",
            "/search.json",
            CREDS,
            params={"query": "type:ticket login status:open priority:high", "per_page": 100},
        )

    async def test_total_defaults_to_ticket_count(self, creds, request_mock, no_typesafe):
        request_mock.return_value = {"results": [{"result_type": "ticket", "id": 1, "subject": "A"}]}

        result = await zt.internal_search_zendesk_tickets("a", runtime_context=MagicMock())

        assert result["total"] == 1
        assert request_mock.await_args.kwargs["params"] == {"query": "type:ticket a", "per_page": 25}

    async def test_error_without_runtime_context(self):
        result = await zt.internal_search_zendesk_tickets("a")
        assert result["success"] is False
        assert "No runtime context" in result["error"]


class TestGetTicket:
    async def test_with_comments(self, creds, request_mock):
        request_mock.side_effect = [
            {"ticket": {"id": 5, "subject": "S"}},
            {"comments": [{"id": 11, "body": "hi", "public": False, "author_id": 3, "created_at": "t"}, {"id": 12}]},
        ]

        result = await zt.internal_get_zendesk_ticket(5, runtime_context=MagicMock())

        assert result["success"] is True
        assert result["ticket"]["id"] == 5
        assert result["comments"] == [
            {"id": 11, "body": "hi", "public": False, "author_id": 3, "created_at": "t"},
            {"id": 12, "body": "", "public": True, "author_id": None, "created_at": None},
        ]
        assert [c.args[1] for c in request_mock.await_args_list] == ["/tickets/5.json", "/tickets/5/comments.json"]

    async def test_without_comments(self, creds, request_mock):
        request_mock.return_value = {"ticket": {"id": 5}}

        result = await zt.internal_get_zendesk_ticket(5, include_comments=False, runtime_context=MagicMock())

        assert result == {"success": True, "ticket": zt._format_ticket({"id": 5}, "acme"), "comments": []}
        request_mock.assert_awaited_once()

    async def test_error(self, creds, request_mock):
        request_mock.side_effect = RuntimeError("404")
        result = await zt.internal_get_zendesk_ticket(5, runtime_context=MagicMock())
        assert result == {"success": False, "error": "404"}


class TestCreateTicket:
    async def test_all_optional_fields(self, creds, request_mock):
        request_mock.return_value = {"ticket": {"id": 77, "subject": "S"}}

        result = await zt.internal_create_zendesk_ticket(
            "S",
            "D",
            priority="urgent",
            ticket_type="incident",
            tags=["vip"],
            requester_email="c@d.co",
            assignee_id=4,
            runtime_context=MagicMock(),
        )

        assert result["success"] is True
        assert result["ticket"]["id"] == 77
        request_mock.assert_awaited_once_with(
            "POST",
            "/tickets.json",
            CREDS,
            json_data={
                "ticket": {
                    "subject": "S",
                    "comment": {"body": "D"},
                    "priority": "urgent",
                    "type": "incident",
                    "tags": ["vip"],
                    "requester": {"email": "c@d.co"},
                    "assignee_id": 4,
                }
            },
        )

    async def test_minimal_body(self, creds, request_mock):
        request_mock.return_value = {"ticket": {"id": 1}}

        await zt.internal_create_zendesk_ticket("S", "D", runtime_context=MagicMock())

        assert request_mock.await_args.kwargs["json_data"] == {
            "ticket": {"subject": "S", "comment": {"body": "D"}, "priority": "normal"}
        }

    async def test_error(self, creds, request_mock):
        request_mock.side_effect = RuntimeError("bad")
        result = await zt.internal_create_zendesk_ticket("S", "D", runtime_context=MagicMock())
        assert result == {"success": False, "error": "bad"}


class TestUpdateTicket:
    async def test_updates_all_fields(self, creds, request_mock):
        request_mock.return_value = {"ticket": {"id": 3, "status": "solved"}}

        result = await zt.internal_update_zendesk_ticket(
            3, status="solved", priority="low", subject="New", assignee_id=0, tags=[], runtime_context=MagicMock()
        )

        assert result["success"] is True
        assert result["ticket"]["status"] == "solved"
        request_mock.assert_awaited_once_with(
            "PUT",
            "/tickets/3.json",
            CREDS,
            json_data={
                "ticket": {"status": "solved", "priority": "low", "subject": "New", "assignee_id": 0, "tags": []}
            },
        )

    async def test_no_fields(self, creds, request_mock):
        result = await zt.internal_update_zendesk_ticket(3, runtime_context=MagicMock())
        assert result == {"success": False, "error": "No fields to update provided"}
        request_mock.assert_not_awaited()

    async def test_error(self, creds, request_mock):
        request_mock.side_effect = RuntimeError("bad")
        result = await zt.internal_update_zendesk_ticket(3, status="open", runtime_context=MagicMock())
        assert result == {"success": False, "error": "bad"}


class TestAddComment:
    async def test_adds_internal_comment(self, creds, request_mock):
        request_mock.return_value = {"ticket": {"id": 3}}

        result = await zt.internal_add_zendesk_comment(3, "note", public=False, runtime_context=MagicMock())

        assert result["success"] is True
        assert result["comment_added"] is True
        assert result["ticket"]["id"] == 3
        request_mock.assert_awaited_once_with(
            "PUT", "/tickets/3.json", CREDS, json_data={"ticket": {"comment": {"body": "note", "public": False}}}
        )

    async def test_error(self, creds, request_mock):
        request_mock.side_effect = RuntimeError("bad")
        result = await zt.internal_add_zendesk_comment(3, "note", runtime_context=MagicMock())
        assert result == {"success": False, "error": "bad"}


class TestListTickets:
    async def test_filtered_uses_search(self, creds, request_mock, no_typesafe):
        request_mock.return_value = {
            "results": [{"result_type": "ticket", "id": 1, "subject": "A"}, {"result_type": "organization"}],
        }

        result = await zt.internal_list_zendesk_tickets(
            status="open", assignee_id=8, max_results=10, runtime_context=MagicMock()
        )

        assert result["success"] is True
        assert [t["id"] for t in result["tickets"]] == [1]
        assert result["total"] == 1
        request_mock.assert_awaited_once_with(
            "GET", "/search.json", CREDS, params={"query": "type:ticket status:open assignee_id:8", "per_page": 10}
        )

    async def test_unfiltered_lists_tickets(self, creds, request_mock, no_typesafe):
        request_mock.return_value = {"tickets": [{"id": 1, "subject": "A"}, {"id": 2, "subject": "B"}], "count": 40}

        result = await zt.internal_list_zendesk_tickets(max_results=1000, runtime_context=MagicMock())

        assert [t["id"] for t in result["tickets"]] == [1, 2]
        assert result["total"] == 40
        assert result["triage"]["reason"] == "no_typesafe_credentials"
        request_mock.assert_awaited_once_with(
            "GET", "/tickets.json", CREDS, params={"per_page": 100, "sort_by": "updated_at", "sort_order": "desc"}
        )

    async def test_triage_drops_filtered_tickets(self, creds, request_mock, no_typesafe):
        request_mock.return_value = {"tickets": [{"id": 1, "subject": "Keep"}, {"id": 2, "subject": "Drop"}]}
        note = MagicMock()
        note.to_dict.return_value = {"applied": True}
        triage = AsyncMock(return_value=([{"title": "Keep", "summary": ""}], note))

        with patch("src.services.agents.internal_tools.issue_triage.triage_issues", triage):
            result = await zt.internal_list_zendesk_tickets(runtime_context=MagicMock())

        assert [t["subject"] for t in result["tickets"]] == ["Keep"]
        assert result["triage"] == {"applied": True}
        assert triage.await_args.kwargs["query_context"] == "status:any"

    async def test_error(self, creds, request_mock):
        request_mock.side_effect = RuntimeError("bad")
        result = await zt.internal_list_zendesk_tickets(runtime_context=MagicMock())
        assert result == {"success": False, "error": "bad"}


class TestGetUser:
    async def test_returns_user(self, creds, request_mock):
        request_mock.return_value = {"user": {"id": 6, "name": "Ann", "email": "ann@x.co", "role": "agent"}}

        result = await zt.internal_get_zendesk_user(6, runtime_context=MagicMock())

        assert result == {
            "success": True,
            "user": {
                "id": 6,
                "name": "Ann",
                "email": "ann@x.co",
                "role": "agent",
                "active": True,
                "created_at": None,
                "phone": None,
                "organization_id": None,
            },
        }
        request_mock.assert_awaited_once_with("GET", "/users/6.json", CREDS)

    async def test_error(self, creds, request_mock):
        request_mock.side_effect = RuntimeError("bad")
        result = await zt.internal_get_zendesk_user(6, runtime_context=MagicMock())
        assert result == {"success": False, "error": "bad"}
