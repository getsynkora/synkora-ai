"""Coverage tests for salesforce_tools.py."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import salesforce_tools as sf

MOD = "src.services.agents.internal_tools.salesforce_tools"
RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"
CREDS = {"instance_url": "https://acme.my.salesforce.com/", "access_token": "tok"}


def _http_client(response):
    client = MagicMock()
    client.request = AsyncMock(return_value=response)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx, client


class TestGetTypesafeClient:
    async def test_no_runtime_context(self):
        assert await sf._get_typesafe_client(None) is None

    async def test_no_credentials(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_typesafe_credentials = AsyncMock(return_value=None)
            assert await sf._get_typesafe_client(MagicMock()) is None

    async def test_builds_client(self):
        with (
            patch(RESOLVER) as resolver_cls,
            patch("src.core.typesafe_client.make_typesafe_client", return_value="client") as make,
        ):
            resolver_cls.return_value.get_typesafe_credentials = AsyncMock(return_value={"api_key": "k"})
            assert await sf._get_typesafe_client(MagicMock()) == "client"
        make.assert_called_once_with({"api_key": "k"})

    async def test_resolver_error_returns_none(self):
        with patch(RESOLVER, side_effect=RuntimeError("boom")):
            assert await sf._get_typesafe_client(MagicMock()) is None


class TestGetCredentials:
    async def test_requires_runtime_context(self):
        with pytest.raises(ValueError, match="No runtime context"):
            await sf._get_salesforce_credentials(None, "tool")

    async def test_missing_credentials(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_salesforce_credentials = AsyncMock(return_value=None)
            with pytest.raises(ValueError, match="not configured"):
                await sf._get_salesforce_credentials(MagicMock(), "tool")

    async def test_returns_credentials(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_salesforce_credentials = AsyncMock(return_value=CREDS)
            assert await sf._get_salesforce_credentials(MagicMock(), "tool") == CREDS
        resolver_cls.return_value.get_salesforce_credentials.assert_awaited_once_with("tool")


class TestMakeRequest:
    async def test_returns_json_and_builds_url(self):
        # The instance URL is the tenant's, so the call goes through the guarded request.
        response = MagicMock(status_code=200, content=b"{}")
        response.json.return_value = {"records": [1]}
        with patch(f"{MOD}.guarded_request", AsyncMock(return_value=response)) as guarded:
            result = await sf._make_salesforce_request("GET", "/query", CREDS, params={"q": "x"})
        assert result == {"records": [1]}
        assert guarded.await_args.args == ("GET", "https://acme.my.salesforce.com/services/data/v59.0/query")
        kwargs = guarded.await_args.kwargs
        assert kwargs["headers"]["Authorization"] == "Bearer tok"
        assert kwargs["params"] == {"q": "x"}
        response.raise_for_status.assert_called_once()

    async def test_empty_body_returns_empty_dict(self):
        response = MagicMock(status_code=204, content=b"")
        with patch(f"{MOD}.guarded_request", AsyncMock(return_value=response)):
            assert await sf._make_salesforce_request("PATCH", "/sobjects/Case/1", CREDS, json_data={}) == {}
        response.json.assert_not_called()

    async def test_soql_returns_records(self):
        with patch(f"{MOD}._make_salesforce_request", AsyncMock(return_value={"records": [{"Id": "1"}]})) as req:
            assert await sf._soql(CREDS, "SELECT Id FROM Case") == [{"Id": "1"}]
        req.assert_awaited_once_with("GET", "/query", CREDS, params={"q": "SELECT Id FROM Case"})


class TestCreateSalesforceCase:
    async def test_existing_contact_attached(self):
        with (
            patch(f"{MOD}._soql", AsyncMock(return_value=[{"Id": "C1"}])),
            patch(f"{MOD}._make_salesforce_request", AsyncMock(return_value={"id": "500"})) as req,
        ):
            result = await sf.create_salesforce_case(
                "https://x.sf.com/", "tok", "Subj", "Desc", priority="urgent", contact_email="a@b.c"
            )
        assert result == {
            "id": "500",
            "subject": "Subj",
            "status": "New",
            "priority": "High",
            "url": "https://x.sf.com/lightning/r/Case/500/view",
        }
        assert req.await_args.kwargs["json_data"]["ContactId"] == "C1"

    async def test_new_contact_created(self):
        req = AsyncMock(side_effect=[{"id": "C9"}, {"id": "501"}])
        with patch(f"{MOD}._soql", AsyncMock(return_value=[])), patch(f"{MOD}._make_salesforce_request", req):
            result = await sf.create_salesforce_case(
                "https://x.sf.com", "tok", "S", "D", priority="weird", contact_email="a@b.c", contact_name="Ada"
            )
        assert result["priority"] == "Medium"
        contact_call, case_call = req.await_args_list
        assert contact_call.args[:2] == ("POST", "/sobjects/Contact")
        assert contact_call.kwargs["json_data"] == {"FirstName": "Ada", "LastName": "Unknown", "Email": "a@b.c"}
        assert case_call.kwargs["json_data"]["ContactId"] == "C9"

    async def test_contact_lookup_failure_is_non_fatal(self):
        with (
            patch(f"{MOD}._soql", AsyncMock(side_effect=RuntimeError("soql down"))),
            patch(f"{MOD}._make_salesforce_request", AsyncMock(return_value={"id": "502"})) as req,
        ):
            result = await sf.create_salesforce_case("https://x.sf.com", "tok", "S", "D", contact_email="a@b.c")
        assert result["id"] == "502"
        assert "ContactId" not in req.await_args.kwargs["json_data"]


class TestInternalTools:
    async def test_create_case_success(self):
        with (
            patch(f"{MOD}._get_salesforce_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}.create_salesforce_case", AsyncMock(return_value={"id": "1"})) as create,
        ):
            result = await sf.internal_create_salesforce_case("S", "D", runtime_context=MagicMock())
        assert result == {"success": True, "case": {"id": "1"}}
        assert create.await_args.kwargs["access_token"] == "tok"

    async def test_create_case_error(self):
        result = await sf.internal_create_salesforce_case("S", "D")
        assert result["success"] is False
        assert "No runtime context" in result["error"]

    async def test_update_case_success(self):
        with (
            patch(f"{MOD}._get_salesforce_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_salesforce_request", AsyncMock(return_value={})) as req,
        ):
            result = await sf.internal_update_salesforce_case(
                "500", status="Closed", priority="normal", subject="New", description="Body", runtime_context=object()
            )
        assert result == {
            "success": True,
            "case_id": "500",
            "updated_fields": ["Status", "Priority", "Subject", "Description"],
        }
        req.assert_awaited_once_with(
            "PATCH",
            "/sobjects/Case/500",
            CREDS,
            json_data={"Status": "Closed", "Priority": "Medium", "Subject": "New", "Description": "Body"},
        )

    async def test_update_case_no_fields(self):
        with patch(f"{MOD}._get_salesforce_credentials", AsyncMock(return_value=CREDS)):
            result = await sf.internal_update_salesforce_case("500", runtime_context=object())
        assert result == {"success": False, "error": "No fields to update provided"}

    async def test_update_case_error(self):
        with (
            patch(f"{MOD}._get_salesforce_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_salesforce_request", AsyncMock(side_effect=RuntimeError("403"))),
        ):
            result = await sf.internal_update_salesforce_case("500", status="Closed", runtime_context=object())
        assert result == {"success": False, "error": "403"}

    async def test_add_comment_success(self):
        with (
            patch(f"{MOD}._get_salesforce_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._make_salesforce_request", AsyncMock(return_value={"id": "cm1"})) as req,
        ):
            result = await sf.internal_add_salesforce_case_comment("500", "hi", is_published=False, runtime_context=1)
        assert result == {"success": True, "comment_id": "cm1"}
        assert req.await_args.kwargs["json_data"] == {"ParentId": "500", "CommentBody": "hi", "IsPublished": False}

    async def test_add_comment_error(self):
        result = await sf.internal_add_salesforce_case_comment("500", "hi")
        assert result["success"] is False

    async def test_list_cases_filters_by_triage(self):
        records = [
            {"Id": "1", "CaseNumber": "001", "Subject": "Keep", "Status": "New"},
            {"Id": "2", "CaseNumber": "002", "Subject": "Drop", "Status": "New"},
        ]
        note = MagicMock()
        note.to_dict.return_value = {"kept": 1}

        async def fake_triage(client, items, query_context=""):
            assert client is None
            assert query_context == "New"
            assert items[0]["title"] == "Case 001: Keep"
            return [items[0]], note

        with (
            patch(f"{MOD}._get_salesforce_credentials", AsyncMock(return_value=CREDS)),
            patch(f"{MOD}._soql", AsyncMock(return_value=records)) as soql,
            patch(f"{MOD}._get_typesafe_client", AsyncMock(return_value=None)),
            patch("src.services.agents.internal_tools.issue_triage.triage_issues", fake_triage),
        ):
            result = await sf.internal_list_salesforce_cases(status="New", max_results=500, runtime_context=object())
        assert result["success"] is True
        assert result["total"] == 1
        assert result["cases"][0]["id"] == "1"
        assert result["cases"][0]["url"] == "https://acme.my.salesforce.com/1"
        assert result["triage"] == {"kept": 1}
        query = soql.await_args.args[1]
        assert "WHERE Status = 'New'" in query
        assert query.endswith("LIMIT 200")

    async def test_list_cases_error(self):
        result = await sf.internal_list_salesforce_cases()
        assert result["success"] is False
        assert "No runtime context" in result["error"]
