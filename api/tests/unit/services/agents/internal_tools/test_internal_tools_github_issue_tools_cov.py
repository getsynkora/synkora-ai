"""Coverage tests for github_issue_tools."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import github_issue_tools as mod

AUTH = "src.services.agents.internal_tools.github_auth_helper.get_github_token_from_context"
TRIAGE = "src.services.agents.internal_tools.issue_triage.triage_issues"


def _issue(number=1, **extra):
    data = {
        "number": number,
        "title": f"Issue {number}",
        "body": "text",
        "state": "open",
        "state_reason": None,
        "html_url": f"https://github.com/o/r/issues/{number}",
        "repository_url": "https://api.github.com/repos/o/r",
        "labels": [{"name": "bug"}],
        "assignees": [{"login": "dev"}],
        "user": {"login": "octo"},
        "created_at": "2024-01-01",
        "updated_at": "2024-01-02",
        "closed_at": None,
        "comments": 4,
    }
    data.update(extra)
    return data


@pytest.fixture
def token():
    with patch.object(mod, "_get_github_token", AsyncMock(return_value="tok")) as m:
        yield m


@pytest.fixture
def request_mock():
    with patch.object(mod, "_make_github_request", AsyncMock(return_value=_issue())) as m:
        yield m


@pytest.fixture
def triage():
    """Triage mock that keeps everything it is given."""
    note = MagicMock()
    note.to_dict.return_value = {"applied": False}

    async def _keep_all(_client, items, query_context=None):
        return list(items), note

    with (
        patch(TRIAGE, AsyncMock(side_effect=_keep_all)) as m,
        patch.object(mod, "_get_typesafe_client", AsyncMock(return_value=None)),
    ):
        yield m


class TestGetToken:
    async def test_returns_token_with_config_tool_name(self):
        with patch(AUTH, AsyncMock(return_value="t")) as get_tok:
            assert await mod._get_github_token({"c": 1}, {"_tool_name": "custom"}, owner="o", repo="r") == "t"
        get_tok.assert_awaited_once_with({"c": 1}, tool_name="custom", owner="o", repo="r")

    async def test_fallback_name_and_missing_token_raises(self):
        with patch(AUTH, AsyncMock(return_value=None)) as get_tok, pytest.raises(ValueError, match="token not found"):
            await mod._get_github_token({}, None)
        assert get_tok.await_args.kwargs["tool_name"] == "github_issue_tools"


class TestMakeRequest:
    def _patch_client(self, response):
        client = MagicMock()
        client.request = AsyncMock(return_value=response)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=client)
        cm.__aexit__ = AsyncMock(return_value=False)
        return patch.object(mod.httpx, "AsyncClient", return_value=cm), client

    async def test_json_response(self):
        response = MagicMock(status_code=200)
        response.json.return_value = [1, 2]
        patcher, client = self._patch_client(response)
        with patcher:
            assert await mod._make_github_request("GET", "/y", "tok", params={"p": 1}) == [1, 2]
        kwargs = client.request.await_args.kwargs
        assert kwargs["method"] == "GET"
        assert kwargs["url"] == "https://api.github.com/y"
        assert kwargs["headers"]["Authorization"] == "Bearer tok"

    async def test_no_content(self):
        patcher, _ = self._patch_client(MagicMock(status_code=204))
        with patcher:
            assert await mod._make_github_request("DELETE", "/y", "tok") is None


class TestTypesafeClient:
    async def test_no_context(self):
        assert await mod._get_typesafe_client(None) is None

    async def test_no_credentials(self):
        with patch("src.services.agents.credential_resolver.CredentialResolver") as resolver_cls:
            resolver_cls.return_value.get_typesafe_credentials = AsyncMock(return_value=None)
            assert await mod._get_typesafe_client(MagicMock()) is None

    async def test_builds_client(self):
        creds = {"api_key": "k"}
        with (
            patch("src.services.agents.credential_resolver.CredentialResolver") as resolver_cls,
            patch("src.core.typesafe_client.make_typesafe_client", return_value="client") as make,
        ):
            resolver_cls.return_value.get_typesafe_credentials = AsyncMock(return_value=creds)
            assert await mod._get_typesafe_client(MagicMock()) == "client"
        make.assert_called_once_with(creds)

    async def test_error_returns_none(self):
        with patch("src.services.agents.credential_resolver.CredentialResolver", side_effect=RuntimeError("x")):
            assert await mod._get_typesafe_client(MagicMock()) is None


FAILING_CALLS = [
    (mod.internal_github_create_issue, ("o", "r", "t")),
    (mod.internal_github_get_issue, ("o", "r", 1)),
    (mod.internal_github_list_issues, ("o", "r")),
    (mod.internal_github_update_issue, ("o", "r", 1, "t")),
    (mod.internal_github_close_issue, ("o", "r", 1)),
    (mod.internal_github_reopen_issue, ("o", "r", 1)),
    (mod.internal_github_assign_issue, ("o", "r", 1, ["a"])),
    (mod.internal_github_unassign_issue, ("o", "r", 1, ["a"])),
    (mod.internal_github_lock_issue, ("o", "r", 1)),
    (mod.internal_github_unlock_issue, ("o", "r", 1)),
    (mod.internal_github_search_issues, ("q",)),
]


@pytest.mark.parametrize(("func", "args"), FAILING_CALLS)
async def test_missing_token_reported_as_error(func, args):
    with patch(AUTH, AsyncMock(return_value=None)):
        result = await func(*args, runtime_context={})
    assert result["success"] is False
    assert "GitHub token not found" in result["error"]


@pytest.mark.parametrize(("func", "args"), FAILING_CALLS)
async def test_api_failure_reported_as_error(func, args, token):
    with patch.object(mod, "_make_github_request", AsyncMock(side_effect=RuntimeError("api down"))):
        result = await func(*args)
    assert result == {"success": False, "error": "api down"}


class TestIssueOperations:
    async def test_create_issue_with_optionals(self, token, request_mock):
        result = await mod.internal_github_create_issue(
            "o", "r", "T", body="B", labels=["bug"], assignees=["dev"], milestone=3
        )
        assert result["success"] is True
        assert result["issue"]["labels"] == ["bug"]
        assert result["issue"]["assignees"] == ["dev"]
        assert result["message"] == "Issue #1 created successfully"
        request_mock.assert_awaited_once_with(
            "POST",
            "/repos/o/r/issues",
            "tok",
            json_data={"title": "T", "body": "B", "labels": ["bug"], "assignees": ["dev"], "milestone": 3},
        )

    async def test_create_issue_minimal_payload(self, token, request_mock):
        await mod.internal_github_create_issue("o", "r", "T")
        assert request_mock.await_args.kwargs["json_data"] == {"title": "T", "body": ""}

    async def test_get_issue(self, token, request_mock):
        request_mock.return_value = _issue(5, milestone={"title": "v1"}, pull_request={})
        result = await mod.internal_github_get_issue("o", "r", 5)
        assert result["issue"]["milestone"] == "v1"
        assert result["issue"]["is_pull_request"] is True
        assert result["issue"]["comments"] == 4
        request_mock.assert_awaited_once_with("GET", "/repos/o/r/issues/5", "tok")

    async def test_get_issue_without_milestone(self, token, request_mock):
        result = await mod.internal_github_get_issue("o", "r", 1)
        assert result["issue"]["milestone"] is None
        assert result["issue"]["is_pull_request"] is False

    async def test_list_issues_filters_prs_and_passes_params(self, token, request_mock, triage):
        request_mock.return_value = [_issue(1), _issue(2, pull_request={}), _issue(3)]
        result = await mod.internal_github_list_issues(
            "o", "r", labels="bug", assignee="dev", creator="octo", mentioned="me", per_page=200, page=2
        )
        assert result["success"] is True
        assert [i["number"] for i in result["issues"]] == [1, 3]
        assert result["count"] == 2
        assert result["triage"] == {"applied": False}
        assert request_mock.await_args.kwargs["params"] == {
            "state": "open",
            "sort": "created",
            "direction": "desc",
            "per_page": 100,
            "page": 2,
            "labels": "bug",
            "assignee": "dev",
            "creator": "octo",
            "mentioned": "me",
        }
        assert triage.await_args.kwargs["query_context"] == "o/r open"

    async def test_list_issues_applies_triage_selection(self, token, request_mock):
        request_mock.return_value = [_issue(1), _issue(2)]
        note = MagicMock()
        note.to_dict.return_value = {"applied": True}
        kept = [{"title": "#2: Issue 2", "summary": "Issue 2"}]
        with (
            patch(TRIAGE, AsyncMock(return_value=(kept, note))),
            patch.object(mod, "_get_typesafe_client", AsyncMock(return_value="client")),
        ):
            result = await mod.internal_github_list_issues("o", "r")
        assert [i["number"] for i in result["issues"]] == [2]
        assert result["triage"] == {"applied": True}

    async def test_list_issues_non_list_response(self, token, request_mock, triage):
        request_mock.return_value = {"message": "odd"}
        result = await mod.internal_github_list_issues("o", "r")
        assert result["issues"] == []
        assert result["count"] == 0

    async def test_update_issue_all_fields(self, token, request_mock):
        result = await mod.internal_github_update_issue(
            "o",
            "r",
            1,
            title="T",
            body="B",
            state="closed",
            state_reason="completed",
            labels=[],
            assignees=["a"],
            milestone=0,
        )
        assert result["message"] == "Issue #1 updated successfully"
        assert request_mock.await_args.kwargs["json_data"] == {
            "title": "T",
            "body": "B",
            "state": "closed",
            "state_reason": "completed",
            "labels": [],
            "assignees": ["a"],
            "milestone": None,
        }

    async def test_update_issue_keeps_nonzero_milestone(self, token, request_mock):
        await mod.internal_github_update_issue("o", "r", 1, milestone=4)
        assert request_mock.await_args.kwargs["json_data"] == {"milestone": 4}

    async def test_update_issue_nothing_to_update(self, token, request_mock):
        result = await mod.internal_github_update_issue("o", "r", 1)
        assert result == {"success": False, "error": "No fields to update"}
        request_mock.assert_not_awaited()

    async def test_close_issue(self, token, request_mock):
        result = await mod.internal_github_close_issue("o", "r", 1, state_reason="not_planned")
        assert result["success"] is True
        assert request_mock.await_args.kwargs["json_data"] == {"state": "closed", "state_reason": "not_planned"}

    async def test_reopen_issue(self, token, request_mock):
        result = await mod.internal_github_reopen_issue("o", "r", 1)
        assert result["success"] is True
        assert request_mock.await_args.kwargs["json_data"] == {"state": "open", "state_reason": "reopened"}

    async def test_assign_issue(self, token, request_mock):
        result = await mod.internal_github_assign_issue("o", "r", 1, ["dev"])
        assert result["issue"]["assignees"] == ["dev"]
        assert result["message"] == "Assignees added to issue #1"
        request_mock.assert_awaited_once_with(
            "POST", "/repos/o/r/issues/1/assignees", "tok", json_data={"assignees": ["dev"]}
        )

    async def test_unassign_issue(self, token, request_mock):
        request_mock.return_value = _issue(1, assignees=[])
        result = await mod.internal_github_unassign_issue("o", "r", 1, ["dev"])
        assert result["issue"]["assignees"] == []
        assert result["message"] == "Assignees removed from issue #1"
        assert request_mock.await_args.args[0] == "DELETE"

    async def test_lock_issue_with_reason(self, token, request_mock):
        result = await mod.internal_github_lock_issue("o", "r", 1, lock_reason="spam")
        assert result == {"success": True, "message": "Issue #1 locked successfully"}
        request_mock.assert_awaited_once_with(
            "PUT", "/repos/o/r/issues/1/lock", "tok", json_data={"lock_reason": "spam"}
        )

    async def test_lock_issue_without_reason_sends_no_body(self, token, request_mock):
        await mod.internal_github_lock_issue("o", "r", 1)
        assert request_mock.await_args.kwargs["json_data"] is None

    async def test_unlock_issue(self, token, request_mock):
        result = await mod.internal_github_unlock_issue("o", "r", 1)
        assert result == {"success": True, "message": "Issue #1 unlocked successfully"}
        request_mock.assert_awaited_once_with("DELETE", "/repos/o/r/issues/1/lock", "tok")

    async def test_search_issues(self, token, request_mock, triage):
        request_mock.return_value = {"total_count": 9, "items": [_issue(1), _issue(2, pull_request={})]}
        result = await mod.internal_github_search_issues("is:open bug", sort="updated", order="asc", per_page=150)
        assert result["total_count"] == 9
        assert [i["is_pull_request"] for i in result["items"]] == [False, True]
        assert request_mock.await_args.kwargs["params"] == {
            "q": "is:open bug",
            "per_page": 100,
            "page": 1,
            "sort": "updated",
            "order": "asc",
        }
        assert triage.await_args.kwargs["query_context"] == "is:open bug"

    async def test_search_issues_without_sort(self, token, request_mock, triage):
        request_mock.return_value = {"items": []}
        result = await mod.internal_github_search_issues("q")
        assert result["items"] == []
        assert result["total_count"] == 0
        assert "sort" not in request_mock.await_args.kwargs["params"]
