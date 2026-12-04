"""Unit tests for src/services/agents/internal_tools/zoho_crm_tools.py."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import zoho_crm_tools as zc

MOD = "src.services.agents.internal_tools.zoho_crm_tools"
RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"
CREDS = {"access_token": "tok", "data_center": "eu"}


@pytest.fixture
def creds():
    with patch(f"{MOD}._get_zoho_crm_credentials", AsyncMock(return_value=dict(CREDS))) as mock:
        yield mock


@pytest.fixture
def request_mock():
    with patch(f"{MOD}._make_zoho_request", new_callable=AsyncMock) as mock:
        yield mock


@pytest.fixture
def no_typesafe():
    with patch(f"{MOD}._get_typesafe_client", AsyncMock(return_value=None)) as mock:
        yield mock


def _http(response):
    client = MagicMock()
    client.request = AsyncMock(return_value=response)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm, client


class TestGetTypesafeClient:
    async def test_none_without_runtime_context(self):
        assert await zc._get_typesafe_client(None) is None

    async def test_none_without_credentials(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_typesafe_credentials = AsyncMock(return_value={})
            assert await zc._get_typesafe_client(MagicMock()) is None

    async def test_builds_client(self):
        with patch(RESOLVER) as resolver_cls, patch("src.core.typesafe_client.make_typesafe_client") as make_client:
            resolver_cls.return_value.get_typesafe_credentials = AsyncMock(return_value={"api_key": "k"})
            result = await zc._get_typesafe_client(MagicMock())

        assert result is make_client.return_value
        make_client.assert_called_once_with({"api_key": "k"})

    async def test_none_on_exception(self):
        with patch(RESOLVER, side_effect=RuntimeError("boom")):
            assert await zc._get_typesafe_client(MagicMock()) is None


class TestGetCredentials:
    async def test_requires_runtime_context(self):
        with pytest.raises(ValueError, match="No runtime context"):
            await zc._get_zoho_crm_credentials(None, "tool")

    async def test_returns_credentials(self):
        ctx = MagicMock()
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_zoho_crm_credentials = AsyncMock(return_value=CREDS)
            result = await zc._get_zoho_crm_credentials(ctx, "my_tool")

        assert result == CREDS
        resolver_cls.assert_called_once_with(ctx)
        resolver_cls.return_value.get_zoho_crm_credentials.assert_awaited_once_with("my_tool")

    async def test_raises_when_missing(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_zoho_crm_credentials = AsyncMock(return_value=None)
            with pytest.raises(ValueError, match="not configured"):
                await zc._get_zoho_crm_credentials(MagicMock(), "tool")


class TestMakeZohoRequest:
    async def test_uses_data_center_and_token(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {"data": [1]}
        cm, client = _http(response)
        with patch(f"{MOD}.httpx.AsyncClient", return_value=cm):
            result = await zc._make_zoho_request("GET", "/Leads", CREDS, params={"per_page": 5})

        assert result == {"data": [1]}
        kwargs = client.request.await_args.kwargs
        assert kwargs["url"] == "https://www.zohoapis.eu/crm/v3/Leads"
        assert kwargs["headers"]["Authorization"] == "Zoho-oauthtoken tok"
        assert kwargs["params"] == {"per_page": 5}
        response.raise_for_status.assert_called_once()

    async def test_default_data_center_and_204(self):
        response = MagicMock(status_code=204)
        cm, client = _http(response)
        with patch(f"{MOD}.httpx.AsyncClient", return_value=cm):
            result = await zc._make_zoho_request("PUT", "/Leads/1", {"access_token": "t"}, json_data={"data": []})

        assert result == {}
        assert client.request.await_args.kwargs["url"] == "https://www.zohoapis.com/crm/v3/Leads/1"
        assert client.request.await_args.kwargs["json"] == {"data": []}
        response.json.assert_not_called()


class TestFormatRecord:
    def test_name_fallbacks_and_fields(self):
        record = {
            "id": "1",
            "Deal_Name": "Big deal",
            "Mobile": "555",
            "Owner": {"name": "Ann"},
            "$state": "save",
            "Stage": "Won",
        }
        result = zc._format_record(record)
        assert result["name"] == "Big deal"
        assert result["phone"] == "555"
        assert result["owner"] == "Ann"
        assert result["fields"] == {"Deal_Name": "Big deal", "Mobile": "555", "Stage": "Won"}

    def test_empty_record(self):
        result = zc._format_record({})
        assert result["name"] == ""
        assert result["owner"] is None
        assert result["fields"] == {}


class TestSearchRecords:
    async def test_success(self, creds, request_mock, no_typesafe):
        request_mock.return_value = {"data": [{"id": "1", "Full_Name": "Ann", "Email": "a@x.co"}]}

        result = await zc.internal_search_zoho_crm_records("Leads", "ann", max_results=999, runtime_context=MagicMock())

        assert result["success"] is True
        assert result["module"] == "Leads"
        assert result["total"] == 1
        assert result["records"][0]["name"] == "Ann"
        assert result["triage"]["applied"] is False
        request_mock.assert_awaited_once_with("GET", "/Leads/search", CREDS, params={"word": "ann", "per_page": 200})

    async def test_error(self):
        result = await zc.internal_search_zoho_crm_records("Leads", "ann")
        assert result["success"] is False
        assert "No runtime context" in result["error"]


class TestGetRecord:
    async def test_found(self, creds, request_mock):
        request_mock.return_value = {"data": [{"id": "9", "Account_Name": "Acme"}]}

        result = await zc.internal_get_zoho_crm_record("Accounts", "9", runtime_context=MagicMock())

        assert result["success"] is True
        assert result["record"]["name"] == "Acme"
        request_mock.assert_awaited_once_with("GET", "/Accounts/9", CREDS)

    async def test_not_found(self, creds, request_mock):
        request_mock.return_value = {}
        result = await zc.internal_get_zoho_crm_record("Accounts", "9", runtime_context=MagicMock())
        assert result == {"success": False, "error": "Record 9 not found in Accounts"}

    async def test_error(self, creds, request_mock):
        request_mock.side_effect = RuntimeError("bad")
        result = await zc.internal_get_zoho_crm_record("Accounts", "9", runtime_context=MagicMock())
        assert result == {"success": False, "error": "bad"}


class TestListRecords:
    async def test_with_sort(self, creds, request_mock, no_typesafe):
        request_mock.return_value = {"data": [{"id": "1", "Name": "A"}, {"id": "2", "Name": "B"}]}

        result = await zc.internal_list_zoho_crm_records(
            "Deals", max_results=5, sort_by="Modified_Time", sort_order="asc", runtime_context=MagicMock()
        )

        assert result["success"] is True
        assert result["total"] == 2
        request_mock.assert_awaited_once_with(
            "GET", "/Deals", CREDS, params={"per_page": 5, "sort_by": "Modified_Time", "sort_order": "asc"}
        )

    async def test_without_sort(self, creds, request_mock, no_typesafe):
        request_mock.return_value = {}

        result = await zc.internal_list_zoho_crm_records("Deals", runtime_context=MagicMock())

        assert result["records"] == []
        assert request_mock.await_args.kwargs["params"] == {"per_page": 20}

    async def test_error(self, creds, request_mock):
        request_mock.side_effect = RuntimeError("bad")
        result = await zc.internal_list_zoho_crm_records("Deals", runtime_context=MagicMock())
        assert result == {"success": False, "error": "bad"}


class TestCreateRecord:
    async def test_success(self, creds, request_mock):
        request_mock.return_value = {
            "data": [{"status": "success", "message": "record added", "details": {"id": "55"}}]
        }
        fields = {"Last_Name": "Smith"}

        result = await zc.internal_create_zoho_crm_record("Leads", fields, runtime_context=MagicMock())

        assert result == {"success": True, "module": "Leads", "record_id": "55", "message": "record added"}
        request_mock.assert_awaited_once_with("POST", "/Leads", CREDS, json_data={"data": [fields]})

    async def test_empty_response_is_failure(self, creds, request_mock):
        request_mock.return_value = {"data": []}
        result = await zc.internal_create_zoho_crm_record("Leads", {}, runtime_context=MagicMock())
        assert result == {"success": False, "module": "Leads", "record_id": None, "message": ""}

    async def test_error(self, creds, request_mock):
        request_mock.side_effect = RuntimeError("bad")
        result = await zc.internal_create_zoho_crm_record("Leads", {}, runtime_context=MagicMock())
        assert result == {"success": False, "error": "bad"}


class TestUpdateRecord:
    async def test_success(self, creds, request_mock):
        request_mock.return_value = {"data": [{"status": "success", "message": "record updated"}]}

        result = await zc.internal_update_zoho_crm_record("Deals", "7", {"Stage": "Won"}, runtime_context=MagicMock())

        assert result == {"success": True, "module": "Deals", "record_id": "7", "message": "record updated"}
        request_mock.assert_awaited_once_with(
            "PUT", "/Deals/7", CREDS, json_data={"data": [{"id": "7", "Stage": "Won"}]}
        )

    async def test_api_reports_error_status(self, creds, request_mock):
        request_mock.return_value = {"data": [{"status": "error", "message": "invalid data"}]}
        result = await zc.internal_update_zoho_crm_record("Deals", "7", {}, runtime_context=MagicMock())
        assert result["success"] is False
        assert result["message"] == "invalid data"

    async def test_error(self, creds, request_mock):
        request_mock.side_effect = RuntimeError("bad")
        result = await zc.internal_update_zoho_crm_record("Deals", "7", {}, runtime_context=MagicMock())
        assert result == {"success": False, "error": "bad"}


class TestAddNote:
    async def test_success(self, creds, request_mock):
        request_mock.return_value = {"data": [{"status": "success", "message": "ok", "details": {"id": "n1"}}]}

        result = await zc.internal_add_zoho_crm_note("Contacts", "3", "Title", "Body", runtime_context=MagicMock())

        assert result == {"success": True, "note_id": "n1", "record_id": "3", "module": "Contacts", "message": "ok"}
        request_mock.assert_awaited_once_with(
            "POST",
            "/Notes",
            CREDS,
            json_data={
                "data": [
                    {
                        "Note_Title": "Title",
                        "Note_Content": "Body",
                        "Parent_Id": {"id": "3", "module": {"api_name": "Contacts"}},
                    }
                ]
            },
        )

    async def test_error(self, creds, request_mock):
        request_mock.side_effect = RuntimeError("bad")
        result = await zc.internal_add_zoho_crm_note("Contacts", "3", "T", "B", runtime_context=MagicMock())
        assert result == {"success": False, "error": "bad"}
