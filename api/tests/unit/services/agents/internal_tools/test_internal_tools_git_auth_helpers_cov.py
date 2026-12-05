"""Coverage tests for github_auth_helper and gitlab_auth_helper."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.services.agents.internal_tools import github_auth_helper as gh
from src.services.agents.internal_tools import gitlab_auth_helper as gl

RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"


def _github_client(token="ghs_tok"):
    auth = SimpleNamespace(token=token)
    requester = SimpleNamespace(_Requester__auth=auth)
    return SimpleNamespace(_Github__requester=requester)


class TestGithubTokenFromContext:
    async def test_no_context_returns_none(self):
        assert await gh.get_github_token_from_context(None) is None

    async def test_extracts_token_from_client(self):
        ctx = MagicMock()
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_github_client = AsyncMock(return_value=_github_client("abc"))
            token = await gh.get_github_token_from_context(ctx, "my_tool", owner="o", repo="r")
        assert token == "abc"
        resolver_cls.assert_called_once_with(ctx)
        resolver_cls.return_value.get_github_client.assert_awaited_once_with("my_tool", owner="o", repo="r")

    async def test_no_client_returns_none(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_github_client = AsyncMock(return_value=None)
            assert await gh.get_github_token_from_context(MagicMock()) is None

    async def test_client_without_requester_returns_none(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_github_client = AsyncMock(return_value=SimpleNamespace())
            assert await gh.get_github_token_from_context(MagicMock()) is None

    async def test_requester_without_auth_returns_none(self):
        client = SimpleNamespace(_Github__requester=SimpleNamespace())
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_github_client = AsyncMock(return_value=client)
            assert await gh.get_github_token_from_context(MagicMock()) is None

    async def test_auth_without_token_returns_none(self):
        client = SimpleNamespace(_Github__requester=SimpleNamespace(_Requester__auth=SimpleNamespace()))
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_github_client = AsyncMock(return_value=client)
            assert await gh.get_github_token_from_context(MagicMock()) is None

    async def test_resolver_error_returns_none(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_github_client = AsyncMock(side_effect=RuntimeError("boom"))
            assert await gh.get_github_token_from_context(MagicMock()) is None


class TestGithubInjectAndPrepare:
    def test_inject_token(self):
        assert (
            gh.inject_token_into_url("https://github.com/u/r.git", "T") == "https://x-access-token:T@github.com/u/r.git"
        )

    def test_inject_parse_failure_returns_original(self):
        with patch.object(gh, "urlparse", side_effect=ValueError("bad")):
            assert gh.inject_token_into_url("https://github.com/u/r.git", "T") == "https://github.com/u/r.git"

    async def test_prepare_converts_ssh_and_injects(self):
        with patch.object(gh, "get_github_token_from_context", AsyncMock(return_value="T")) as get_tok:
            url, used = await gh.prepare_authenticated_git_url("git@github.com:u/r.git", MagicMock(), "t", "u", "r")
        assert used is True
        assert url == "https://x-access-token:T@github.com/u/r.git"
        assert get_tok.await_args.kwargs == {"owner": "u", "repo": "r"}

    async def test_prepare_without_token(self):
        url, used = await gh.prepare_authenticated_git_url("https://github.com/u/r.git")
        assert (url, used) == ("https://github.com/u/r.git", False)


class TestGitlabHelper:
    async def test_no_context(self):
        assert await gl.get_gitlab_token_from_context(None) == (None, None)

    async def test_token_and_base_url_returned(self):
        ctx = MagicMock()
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_gitlab_token = AsyncMock(return_value=("tok", "https://gl.example.com"))
            result = await gl.get_gitlab_token_from_context(ctx, "gitlab_x")
        assert result == ("tok", "https://gl.example.com")
        resolver_cls.assert_called_once_with(ctx)
        resolver_cls.return_value.get_gitlab_token.assert_awaited_once_with("gitlab_x")

    async def test_no_token_passthrough(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_gitlab_token = AsyncMock(return_value=(None, None))
            assert await gl.get_gitlab_token_from_context(MagicMock()) == (None, None)

    async def test_resolver_error(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_gitlab_token = AsyncMock(side_effect=RuntimeError("boom"))
            assert await gl.get_gitlab_token_from_context(MagicMock()) == (None, None)

    def test_inject_parse_failure_returns_original(self):
        with patch.object(gl, "urlparse", side_effect=ValueError("bad")):
            assert gl.inject_token_into_url("https://gitlab.com/u/r.git", "T") == "https://gitlab.com/u/r.git"

    async def test_prepare_injects_oauth2(self):
        with patch.object(gl, "get_gitlab_token_from_context", AsyncMock(return_value=("T", None))):
            url, used = await gl.prepare_authenticated_gitlab_url("git@gitlab.com:u/r.git", MagicMock())
        assert (url, used) == ("https://oauth2:T@gitlab.com/u/r.git", True)
