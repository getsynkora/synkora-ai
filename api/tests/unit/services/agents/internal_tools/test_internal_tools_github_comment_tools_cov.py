"""Coverage tests for github_comment_tools."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.agents.internal_tools import github_comment_tools as mod

NO_TOKEN_ERR = "GitHub token not found. Please configure GitHub OAuth for this agent."

COMMENT = {
    "id": 7,
    "body": "hello",
    "user": {"login": "octo"},
    "created_at": "2024-01-01",
    "updated_at": "2024-01-02",
    "html_url": "https://github.com/o/r/issues/1#c7",
    "issue_url": "https://api.github.com/repos/o/r/issues/1",
    "path": "a.py",
    "line": 3,
    "side": "RIGHT",
    "in_reply_to_id": 5,
}


@pytest.fixture
def token():
    with patch.object(mod, "_get_github_token", AsyncMock(return_value="tok")) as m:
        yield m


@pytest.fixture
def no_token():
    with patch.object(mod, "_get_github_token", AsyncMock(return_value=None)) as m:
        yield m


@pytest.fixture
def request_mock():
    with patch.object(mod, "_make_github_request", AsyncMock(return_value=dict(COMMENT))) as m:
        yield m


def _client_returning(response):
    client = MagicMock()
    client.request = AsyncMock(return_value=response)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm, client


class TestGetToken:
    async def test_uses_tool_name_from_config(self):
        target = "src.services.agents.internal_tools.github_auth_helper.get_github_token_from_context"
        with patch(target, AsyncMock(return_value="t")) as get_tok:
            assert await mod._get_github_token({"x": 1}, {"_tool_name": "custom"}, owner="o", repo="r") == "t"
        get_tok.assert_awaited_once_with({"x": 1}, tool_name="custom", owner="o", repo="r")

    async def test_fallback_tool_name(self):
        target = "src.services.agents.internal_tools.github_auth_helper.get_github_token_from_context"
        with patch(target, AsyncMock(return_value=None)) as get_tok:
            assert await mod._get_github_token({}, None) is None
        assert get_tok.await_args.kwargs["tool_name"] == "github_comment_tools"


class TestMakeRequest:
    async def test_returns_json(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {"ok": True}
        cm, client = _client_returning(response)
        with patch.object(mod.httpx, "AsyncClient", return_value=cm):
            result = await mod._make_github_request("GET", "/x", "tok", params={"a": 1}, json_data={"b": 2})
        assert result == {"ok": True}
        kwargs = client.request.await_args.kwargs
        assert kwargs["url"] == "https://api.github.com/x"
        assert kwargs["headers"]["Authorization"] == "Bearer tok"
        assert kwargs["params"] == {"a": 1}
        assert kwargs["json"] == {"b": 2}
        response.raise_for_status.assert_called_once()

    async def test_204_returns_none(self):
        cm, _ = _client_returning(MagicMock(status_code=204))
        with patch.object(mod.httpx, "AsyncClient", return_value=cm):
            assert await mod._make_github_request("DELETE", "/x", "tok") is None

    async def test_http_error_propagates(self):
        response = MagicMock(status_code=404)
        response.raise_for_status.side_effect = httpx.HTTPStatusError("nf", request=MagicMock(), response=MagicMock())
        cm, _ = _client_returning(response)
        with patch.object(mod.httpx, "AsyncClient", return_value=cm), pytest.raises(httpx.HTTPStatusError):
            await mod._make_github_request("GET", "/x", "tok")


CALLS = [
    (mod.internal_github_post_issue_comment, ("o", "r", 1, "hi")),
    (mod.internal_github_update_comment, ("o", "r", 7, "hi")),
    (mod.internal_github_delete_comment, ("o", "r", 7)),
    (mod.internal_github_list_comments, ("o", "r", 1)),
    (mod.internal_github_get_comment, ("o", "r", 7)),
    (mod.internal_github_post_pr_review_comment, ("o", "r", 2, "hi", "sha", "a.py")),
    (mod.internal_github_reply_to_review_comment, ("o", "r", 2, 5, "hi")),
]


@pytest.mark.parametrize(("func", "args"), CALLS)
async def test_no_token_returns_error(func, args, no_token):
    result = await func(*args, config={"_tool_name": "t"}, runtime_context={})
    assert result == {"success": False, "error": NO_TOKEN_ERR}
    assert no_token.await_args.kwargs == {"owner": "o", "repo": "r"}


@pytest.mark.parametrize(("func", "args"), CALLS)
async def test_request_failure_returns_error(func, args, token):
    with patch.object(mod, "_make_github_request", AsyncMock(side_effect=RuntimeError("api down"))):
        result = await func(*args)
    assert result == {"success": False, "error": "api down"}


class TestSuccess:
    async def test_post_issue_comment(self, token, request_mock):
        result = await mod.internal_github_post_issue_comment("o", "r", 1, "hi")
        assert result["success"] is True
        assert result["comment"]["user"] == "octo"
        assert result["message"] == "Comment posted successfully on issue #1"
        request_mock.assert_awaited_once_with("POST", "/repos/o/r/issues/1/comments", "tok", json_data={"body": "hi"})

    async def test_update_comment(self, token, request_mock):
        result = await mod.internal_github_update_comment("o", "r", 7, "new")
        assert result["comment"]["id"] == 7
        assert result["message"] == "Comment 7 updated successfully"
        request_mock.assert_awaited_once_with("PATCH", "/repos/o/r/issues/comments/7", "tok", json_data={"body": "new"})

    async def test_delete_comment(self, token, request_mock):
        result = await mod.internal_github_delete_comment("o", "r", 7)
        assert result == {"success": True, "message": "Comment 7 deleted successfully"}
        request_mock.assert_awaited_once_with("DELETE", "/repos/o/r/issues/comments/7", "tok")

    async def test_list_comments(self, token, request_mock):
        request_mock.return_value = [dict(COMMENT), dict(COMMENT, id=8)]
        result = await mod.internal_github_list_comments("o", "r", 1, per_page=500, page=2)
        assert result["count"] == 2
        assert [c["id"] for c in result["comments"]] == [7, 8]
        assert result["page"] == 2
        assert request_mock.await_args.kwargs["params"] == {"per_page": 100, "page": 2}

    async def test_list_comments_non_list_result(self, token, request_mock):
        request_mock.return_value = {"message": "weird"}
        result = await mod.internal_github_list_comments("o", "r", 1)
        assert result["comments"] == []
        assert result["count"] == 0

    async def test_get_comment(self, token, request_mock):
        result = await mod.internal_github_get_comment("o", "r", 7)
        assert result["comment"]["issue_url"] == COMMENT["issue_url"]
        request_mock.assert_awaited_once_with("GET", "/repos/o/r/issues/comments/7", "tok")

    async def test_post_pr_review_comment_multiline(self, token, request_mock):
        result = await mod.internal_github_post_pr_review_comment(
            "o", "r", 2, "hi", "sha", "a.py", line=10, start_line=8, start_side="LEFT"
        )
        assert result["message"] == "Review comment posted on a.py"
        assert result["comment"]["line"] == 3
        assert request_mock.await_args.kwargs["json_data"] == {
            "body": "hi",
            "commit_id": "sha",
            "path": "a.py",
            "side": "RIGHT",
            "line": 10,
            "start_line": 8,
            "start_side": "LEFT",
        }

    async def test_post_pr_review_comment_minimal(self, token, request_mock):
        await mod.internal_github_post_pr_review_comment("o", "r", 2, "hi", "sha", "a.py", start_line=4)
        payload = request_mock.await_args.kwargs["json_data"]
        assert "line" not in payload
        assert payload["start_line"] == 4
        assert "start_side" not in payload

    async def test_reply_to_review_comment(self, token, request_mock):
        result = await mod.internal_github_reply_to_review_comment("o", "r", 2, 5, "re")
        assert result["comment"]["in_reply_to_id"] == 5
        assert result["message"] == "Reply posted to comment 5"
        request_mock.assert_awaited_once_with(
            "POST", "/repos/o/r/pulls/2/comments", "tok", json_data={"body": "re", "in_reply_to": 5}
        )
