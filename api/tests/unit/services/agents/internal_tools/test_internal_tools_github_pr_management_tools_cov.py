"""Coverage tests for github_pr_management_tools."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.agents.internal_tools import github_pr_management_tools as mod

AUTH = "src.services.agents.internal_tools.github_auth_helper.get_github_token_from_context"

PR = {
    "number": 3,
    "state": "open",
    "title": "My PR",
    "body": "desc",
    "html_url": "https://github.com/o/r/pull/3",
    "base": {"ref": "main"},
    "requested_reviewers": [{"login": "rev"}],
    "requested_teams": [{"slug": "core"}],
}


def _status_error(status, json_body=None, text="x"):
    response = MagicMock(status_code=status, text=text)
    response.json.return_value = json_body or {}
    return httpx.HTTPStatusError(f"HTTP {status}", request=MagicMock(), response=response)


@pytest.fixture
def token():
    with patch.object(mod, "_get_github_token", AsyncMock(return_value="tok")) as m:
        yield m


@pytest.fixture
def request_mock():
    with patch.object(mod, "_make_github_request", AsyncMock(return_value=dict(PR))) as m:
        yield m


class TestGetToken:
    async def test_config_tool_name(self):
        with patch(AUTH, AsyncMock(return_value="t")) as get_tok:
            assert await mod._get_github_token({"c": 1}, {"_tool_name": "custom"}, owner="o", repo="r") == "t"
        get_tok.assert_awaited_once_with({"c": 1}, tool_name="custom", owner="o", repo="r")

    async def test_fallback_and_missing_token(self):
        with patch(AUTH, AsyncMock(return_value=None)) as get_tok, pytest.raises(ValueError, match="token not found"):
            await mod._get_github_token({}, {})
        assert get_tok.await_args.kwargs["tool_name"] == "github_pr_management_tools"


class TestMakeRequest:
    async def test_json_response(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {"ok": 1}
        client = MagicMock()
        client.request = AsyncMock(return_value=response)
        with patch("src.core.http_client.get_http_client", return_value=client) as get_client:
            result = await mod._make_github_request("POST", "/z", "tok", json_data={"a": 1})
        assert result == {"ok": 1}
        get_client.assert_called_once_with(key="github_api", timeout=30.0)
        kwargs = client.request.await_args.kwargs
        assert kwargs["url"] == "https://api.github.com/z"
        assert kwargs["json"] == {"a": 1}
        assert kwargs["headers"]["Authorization"] == "Bearer tok"
        response.raise_for_status.assert_called_once()

    async def test_no_content(self):
        client = MagicMock()
        client.request = AsyncMock(return_value=MagicMock(status_code=204))
        with patch("src.core.http_client.get_http_client", return_value=client):
            assert await mod._make_github_request("DELETE", "/z", "tok") is None


FAILING_CALLS = [
    (mod.internal_github_merge_pr, ("o", "r", 3)),
    (mod.internal_github_close_pr, ("o", "r", 3)),
    (mod.internal_github_reopen_pr, ("o", "r", 3)),
    (mod.internal_github_update_pr, ("o", "r", 3, "t")),
    (mod.internal_github_request_reviewers, ("o", "r", 3, ["rev"])),
    (mod.internal_github_remove_reviewers, ("o", "r", 3, ["rev"])),
    (mod.internal_github_add_labels, ("o", "r", 3, ["bug"])),
    (mod.internal_github_remove_label, ("o", "r", 3, "bug")),
    (mod.internal_github_update_branch, ("o", "r", 3)),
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


class TestMergePr:
    async def test_merge_success(self, token, request_mock):
        request_mock.return_value = {"merged": True, "sha": "abc", "message": "Merged"}
        result = await mod.internal_github_merge_pr(
            "o", "r", 3, commit_title="T", commit_message="M", merge_method="squash"
        )
        assert result == {"success": True, "merged": True, "sha": "abc", "message": "Merged"}
        request_mock.assert_awaited_once_with(
            "PUT",
            "/repos/o/r/pulls/3/merge",
            "tok",
            json_data={"merge_method": "squash", "commit_title": "T", "commit_message": "M"},
        )

    async def test_merge_default_message(self, token, request_mock):
        request_mock.return_value = {}
        result = await mod.internal_github_merge_pr("o", "r", 3)
        assert result["merged"] is True
        assert result["message"] == "Pull request #3 merged successfully"

    async def test_invalid_merge_method(self, token, request_mock):
        result = await mod.internal_github_merge_pr("o", "r", 3, merge_method="fast-forward")
        assert result["success"] is False
        assert "Invalid merge_method" in result["error"]
        request_mock.assert_not_awaited()

    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            (405, "Pull request is not mergeable. It may have conflicts or require reviews."),
            (409, "Merge conflict or head branch was modified."),
            (500, "HTTP 500"),
        ],
    )
    async def test_merge_http_errors(self, token, request_mock, status, expected):
        request_mock.side_effect = _status_error(status)
        result = await mod.internal_github_merge_pr("o", "r", 3)
        assert result == {"success": False, "error": expected}


class TestPrState:
    async def test_close_pr(self, token, request_mock):
        request_mock.return_value = dict(PR, state="closed")
        result = await mod.internal_github_close_pr("o", "r", 3)
        assert result["pr"] == {"number": 3, "state": "closed", "title": "My PR", "html_url": PR["html_url"]}
        assert result["message"] == "Pull request #3 closed successfully"
        request_mock.assert_awaited_once_with("PATCH", "/repos/o/r/pulls/3", "tok", json_data={"state": "closed"})

    async def test_reopen_pr(self, token, request_mock):
        result = await mod.internal_github_reopen_pr("o", "r", 3)
        assert result["pr"]["state"] == "open"
        assert result["message"] == "Pull request #3 reopened successfully"
        request_mock.assert_awaited_once_with("PATCH", "/repos/o/r/pulls/3", "tok", json_data={"state": "open"})

    async def test_update_pr(self, token, request_mock):
        result = await mod.internal_github_update_pr(
            "o", "r", 3, title="T", body="B", base="dev", maintainer_can_modify=False
        )
        assert result["pr"]["base_branch"] == "main"
        assert result["message"] == "Pull request #3 updated successfully"
        assert request_mock.await_args.kwargs["json_data"] == {
            "title": "T",
            "body": "B",
            "base": "dev",
            "maintainer_can_modify": False,
        }

    async def test_update_pr_no_fields(self, token, request_mock):
        result = await mod.internal_github_update_pr("o", "r", 3)
        assert result["success"] is False
        assert result["error"].startswith("No fields to update")
        request_mock.assert_not_awaited()


class TestReviewersAndLabels:
    async def test_request_reviewers(self, token, request_mock):
        result = await mod.internal_github_request_reviewers("o", "r", 3, reviewers=["rev"], team_reviewers=["core"])
        assert result["pr"]["requested_reviewers"] == ["rev"]
        assert result["pr"]["requested_teams"] == ["core"]
        request_mock.assert_awaited_once_with(
            "POST",
            "/repos/o/r/pulls/3/requested_reviewers",
            "tok",
            json_data={"reviewers": ["rev"], "team_reviewers": ["core"]},
        )

    async def test_request_reviewers_requires_input(self, token, request_mock):
        result = await mod.internal_github_request_reviewers("o", "r", 3)
        assert result == {"success": False, "error": "Provide at least one reviewer or team_reviewer"}
        request_mock.assert_not_awaited()

    async def test_remove_reviewers(self, token, request_mock):
        result = await mod.internal_github_remove_reviewers("o", "r", 3, reviewers=["rev"], team_reviewers=["core"])
        assert result == {"success": True, "message": "Reviewers removed from PR #3"}
        assert request_mock.await_args.args[0] == "DELETE"
        assert request_mock.await_args.kwargs["json_data"] == {"reviewers": ["rev"], "team_reviewers": ["core"]}

    async def test_remove_reviewers_requires_input(self, token, request_mock):
        result = await mod.internal_github_remove_reviewers("o", "r", 3)
        assert result["success"] is False
        request_mock.assert_not_awaited()

    async def test_add_labels(self, token, request_mock):
        request_mock.return_value = [{"name": "bug"}, {"name": "p1"}]
        result = await mod.internal_github_add_labels("o", "r", 3, ["bug", "p1"])
        assert result == {"success": True, "labels": ["bug", "p1"], "message": "Labels added to #3"}

    async def test_add_labels_unexpected_shape(self, token, request_mock):
        request_mock.return_value = {"message": "odd"}
        result = await mod.internal_github_add_labels("o", "r", 3, ["bug"])
        assert result["labels"] == []

    async def test_remove_label_url_encodes(self, token, request_mock):
        result = await mod.internal_github_remove_label("o", "r", 3, "help wanted/now")
        assert result == {"success": True, "message": "Label 'help wanted/now' removed from #3"}
        request_mock.assert_awaited_once_with("DELETE", "/repos/o/r/issues/3/labels/help%20wanted%2Fnow", "tok")

    async def test_update_branch(self, token, request_mock):
        request_mock.return_value = {"message": "Updating", "url": "u"}
        result = await mod.internal_github_update_branch("o", "r", 3, expected_head_sha="abc")
        assert result == {"success": True, "message": "Updating", "url": "u"}
        assert request_mock.await_args.kwargs["json_data"] == {"expected_head_sha": "abc"}

    async def test_update_branch_defaults(self, token, request_mock):
        request_mock.return_value = {}
        result = await mod.internal_github_update_branch("o", "r", 3)
        assert result == {"success": True, "message": "Branch updated for PR #3", "url": None}
        assert request_mock.await_args.kwargs["json_data"] == {}


class TestCreatePr:
    @pytest.fixture
    def auth(self):
        with patch(AUTH, AsyncMock(return_value="tok")) as m:
            yield m

    async def test_no_token(self):
        with patch(AUTH, AsyncMock(return_value=None)):
            result = await mod.internal_github_create_pr("o", "r", "T", "feature")
        assert result["success"] is False
        assert "No GitHub token available" in result["error"]

    async def test_success(self, auth, request_mock):
        request_mock.return_value = {"html_url": "u", "number": 9, "state": "open", "draft": True}
        result = await mod.internal_github_create_pr("o", "r", "T", "feature", base_branch="dev", body="B", draft=True)
        assert result == {
            "success": True,
            "pr_url": "u",
            "pr_number": 9,
            "message": "Successfully created PR #9",
            "state": "open",
            "draft": True,
        }
        request_mock.assert_awaited_once_with(
            "POST",
            "/repos/o/r/pulls",
            "tok",
            json_data={"title": "T", "head": "feature", "base": "dev", "body": "B", "draft": True},
        )
        assert auth.await_args.kwargs == {"tool_name": "internal_github_create_pr", "owner": "o", "repo": "r"}

    async def test_already_exists_returns_existing(self, auth, request_mock):
        err = _status_error(422, {"errors": [{"message": "A pull request already exists for o:feature."}]})
        request_mock.side_effect = [err, [{"html_url": "existing", "number": 4}]]
        result = await mod.internal_github_create_pr("o", "r", "T", "feature")
        assert result == {
            "success": True,
            "pr_url": "existing",
            "pr_number": 4,
            "message": "PR already exists: #4",
            "already_existed": True,
        }
        assert request_mock.await_args.kwargs["params"] == {"head": "o:feature", "base": "main", "state": "open"}

    async def test_already_exists_but_lookup_empty(self, auth, request_mock):
        err = _status_error(422, {"errors": [{"message": "A pull request already exists"}]})
        request_mock.side_effect = [err, []]
        result = await mod.internal_github_create_pr("o", "r", "T", "feature")
        assert result == {"success": False, "error": "GitHub API error: A pull request already exists"}

    async def test_422_other_validation_error(self, auth, request_mock):
        request_mock.side_effect = _status_error(422, {"errors": [{"message": "No commits"}, {"code": "x"}]})
        result = await mod.internal_github_create_pr("o", "r", "T", "feature")
        assert result["success"] is False
        assert result["error"] == "GitHub API error: No commits; {'code': 'x'}"

    async def test_422_without_errors_uses_message(self, auth, request_mock):
        request_mock.side_effect = _status_error(422, {"message": "Validation Failed"})
        result = await mod.internal_github_create_pr("o", "r", "T", "feature")
        assert result == {"success": False, "error": "GitHub API error: Validation Failed"}

    async def test_other_status_with_body(self, auth, request_mock):
        request_mock.side_effect = _status_error(403, {"message": "Forbidden"})
        result = await mod.internal_github_create_pr("o", "r", "T", "feature")
        assert result == {"success": False, "error": "GitHub API error (403): Forbidden"}

    async def test_other_status_empty_body(self, auth, request_mock):
        request_mock.side_effect = _status_error(502, text="")
        result = await mod.internal_github_create_pr("o", "r", "T", "feature")
        assert result == {"success": False, "error": "GitHub API error (502): HTTP 502"}

    async def test_unexpected_error(self, auth, request_mock):
        request_mock.side_effect = RuntimeError("boom")
        result = await mod.internal_github_create_pr("o", "r", "T", "feature")
        assert result == {"success": False, "error": "boom"}


class TestFindExistingPr:
    async def test_returns_first(self, request_mock):
        request_mock.return_value = [{"number": 1}, {"number": 2}]
        assert await mod._find_existing_pr("o", "r", "h", "main", "tok") == {"number": 1}

    async def test_none_when_empty(self, request_mock):
        request_mock.return_value = []
        assert await mod._find_existing_pr("o", "r", "h", "main", "tok") is None

    async def test_none_on_error(self, request_mock):
        request_mock.side_effect = RuntimeError("x")
        assert await mod._find_existing_pr("o", "r", "h", "main", "tok") is None
