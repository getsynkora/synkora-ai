"""Coverage tests for github_repo_tools."""

import base64
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.agents.internal_tools import github_repo_tools as mod

AUTH = "src.services.agents.internal_tools.github_auth_helper.get_github_token_from_context"

B64_HELLO = base64.b64encode(b"hello").decode()
B64_BINARY = base64.b64encode(b"\xff\xfe\xfd").decode()

REPO = {
    "id": 1,
    "name": "r",
    "full_name": "o/r",
    "description": "d",
    "private": False,
    "html_url": "https://github.com/o/r",
    "clone_url": "https://github.com/o/r.git",
    "ssh_url": "git@github.com:o/r.git",
    "default_branch": "main",
    "language": "Python",
    "topics": ["ai"],
    "visibility": "public",
    "fork": False,
    "forks_count": 2,
    "stargazers_count": 3,
    "watchers_count": 4,
    "open_issues_count": 5,
    "size": 6,
    "created_at": "c",
    "updated_at": "u",
    "pushed_at": "p",
    "has_issues": True,
    "has_wiki": False,
    "has_pages": False,
    "archived": False,
    "disabled": False,
    "license": {"name": "MIT"},
    "owner": {"login": "o", "type": "Organization", "html_url": "https://github.com/o"},
}

FILE = {
    "name": "a.py",
    "path": "src/a.py",
    "sha": "s",
    "size": 5,
    "html_url": "h",
    "download_url": "d",
    "content": B64_HELLO,
    "encoding": "base64",
    "type": "file",
}


@pytest.fixture
def token():
    with patch.object(mod, "_get_github_token", AsyncMock(return_value="tok")) as m:
        yield m


@pytest.fixture
def request_mock():
    with patch.object(mod, "_make_github_request", AsyncMock(return_value=dict(REPO))) as m:
        yield m


class TestGetToken:
    async def test_config_tool_name(self):
        with patch(AUTH, AsyncMock(return_value="t")) as get_tok:
            assert await mod._get_github_token({"c": 1}, {"_tool_name": "custom"}, owner="o", repo="r") == "t"
        get_tok.assert_awaited_once_with({"c": 1}, tool_name="custom", owner="o", repo="r")

    async def test_fallback_and_missing_token(self):
        with patch(AUTH, AsyncMock(return_value=None)) as get_tok, pytest.raises(ValueError, match="token not found"):
            await mod._get_github_token({})
        assert get_tok.await_args.kwargs["tool_name"] == "github_repo_tools"


class TestMakeRequest:
    def _patch_client(self, response):
        client = MagicMock()
        client.request = AsyncMock(return_value=response)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=client)
        cm.__aexit__ = AsyncMock(return_value=False)
        return patch.object(mod.httpx, "AsyncClient", return_value=cm), client

    async def test_no_content(self):
        patcher, _ = self._patch_client(MagicMock(status_code=204))
        with patcher:
            assert await mod._make_github_request("DELETE", "/x", "tok") is None

    async def test_raw_accept_returns_text(self):
        response = MagicMock(status_code=200, text="raw body")
        patcher, client = self._patch_client(response)
        with patcher:
            result = await mod._make_github_request("GET", "/x", "tok", accept="application/vnd.github.raw")
        assert result == "raw body"
        assert client.request.await_args.kwargs["headers"]["Accept"] == "application/vnd.github.raw"


FAILING_CALLS = [
    (mod.internal_github_get_repo_info, ("o", "r")),
    (mod.internal_github_get_readme, ("o", "r")),
    (mod.internal_github_list_repo_contents, ("o", "r")),
    (mod.internal_github_get_file_content, ("o", "r", "a.py")),
    (mod.internal_github_search_code, ("q",)),
    (mod.internal_github_search_repos, ("q",)),
    (mod.internal_github_get_branches, ("o", "r")),
    (mod.internal_github_get_commits, ("o", "r")),
    (mod.internal_github_get_contributors, ("o", "r")),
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


class TestRepoInfoAndReadme:
    async def test_repo_info(self, token, request_mock):
        result = await mod.internal_github_get_repo_info("o", "r")
        assert result["success"] is True
        repo = result["repository"]
        assert repo["full_name"] == "o/r"
        assert repo["license"] == "MIT"
        assert repo["owner"] == {"login": "o", "type": "Organization", "html_url": "https://github.com/o"}
        request_mock.assert_awaited_once_with("GET", "/repos/o/r", "tok")

    async def test_repo_info_without_license(self, token, request_mock):
        request_mock.return_value = dict(REPO, license=None)
        result = await mod.internal_github_get_repo_info("o", "r")
        assert result["repository"]["license"] is None

    async def test_readme_decoded(self, token, request_mock):
        request_mock.return_value = {
            "name": "README.md",
            "path": "README.md",
            "sha": "s",
            "size": 5,
            "html_url": "h",
            "content": B64_HELLO,
        }
        result = await mod.internal_github_get_readme("o", "r", ref="dev")
        assert result["readme"]["content"] == "hello"
        request_mock.assert_awaited_once_with("GET", "/repos/o/r/readme", "tok", params={"ref": "dev"})

    async def test_readme_undecodable(self, token, request_mock):
        request_mock.return_value = {
            "name": "README",
            "path": "README",
            "sha": "s",
            "size": 3,
            "html_url": "h",
            "content": B64_BINARY,
        }
        result = await mod.internal_github_get_readme("o", "r")
        assert result["readme"]["content"] == "[Could not decode README content]"
        assert request_mock.await_args.kwargs["params"] == {}

    async def test_readme_empty_content(self, token, request_mock):
        request_mock.return_value = {"name": "README", "path": "README", "sha": "s", "size": 0, "html_url": "h"}
        result = await mod.internal_github_get_readme("o", "r")
        assert result["readme"]["content"] == ""

    async def test_readme_404_is_not_an_error(self, token, request_mock):
        request_mock.side_effect = httpx.HTTPStatusError("nf", request=MagicMock(), response=MagicMock(status_code=404))
        result = await mod.internal_github_get_readme("o", "r")
        assert result == {"success": True, "readme": None, "message": "No README found in repository"}

    async def test_readme_other_http_error(self, token, request_mock):
        request_mock.side_effect = httpx.HTTPStatusError(
            "server error", request=MagicMock(), response=MagicMock(status_code=500)
        )
        result = await mod.internal_github_get_readme("o", "r")
        assert result == {"success": False, "error": "server error"}


class TestContents:
    async def test_list_directory(self, token, request_mock):
        request_mock.return_value = [
            {"name": "src", "path": "src", "type": "dir", "sha": "1", "html_url": "h"},
            {
                "name": "a.py",
                "path": "a.py",
                "type": "file",
                "sha": "2",
                "size": 9,
                "html_url": "h",
                "download_url": "d",
            },
        ]
        result = await mod.internal_github_list_repo_contents("o", "r", ref="dev")
        assert result["type"] == "directory"
        assert result["count"] == 2
        assert result["items"][0]["size"] == 0
        assert result["items"][1]["download_url"] == "d"
        request_mock.assert_awaited_once_with("GET", "/repos/o/r/contents", "tok", params={"ref": "dev"})

    async def test_list_contents_single_file(self, token, request_mock):
        request_mock.return_value = dict(FILE)
        result = await mod.internal_github_list_repo_contents("o", "r", path="src/a.py")
        assert result["type"] == "file"
        assert result["file"]["content"] == "hello"
        assert result["file"]["path"] == "src/a.py"

    async def test_list_contents_binary_file(self, token, request_mock):
        request_mock.return_value = dict(FILE, content=B64_BINARY)
        result = await mod.internal_github_list_repo_contents("o", "r", path="img.png")
        assert result["file"]["content"] == "[Binary file or could not decode]"

    async def test_list_contents_unexpected_shape(self, token, request_mock):
        request_mock.return_value = None
        result = await mod.internal_github_list_repo_contents("o", "r", path="x")
        assert result == {"success": True, "type": "directory", "path": "x", "items": [], "count": 0}

    async def test_get_file_content(self, token, request_mock):
        request_mock.return_value = dict(FILE)
        result = await mod.internal_github_get_file_content("o", "r", "src/a.py", ref="dev")
        assert result["file"]["content"] == "hello"
        request_mock.assert_awaited_once_with("GET", "/repos/o/r/contents/src/a.py", "tok", params={"ref": "dev"})

    async def test_get_file_content_directory(self, token, request_mock):
        request_mock.return_value = [dict(FILE)]
        result = await mod.internal_github_get_file_content("o", "r", "src")
        assert result == {"success": False, "error": "Path 'src' is a directory, not a file"}

    async def test_get_file_content_binary(self, token, request_mock):
        request_mock.return_value = dict(FILE, content=B64_BINARY)
        result = await mod.internal_github_get_file_content("o", "r", "img.png")
        assert result["file"]["content"] == "[Binary file or could not decode]"

    async def test_get_file_content_non_base64_encoding(self, token, request_mock):
        request_mock.return_value = dict(FILE, encoding="none", content="")
        result = await mod.internal_github_get_file_content("o", "r", "big.bin")
        assert result["file"]["content"] == ""


class TestSearch:
    async def test_search_code_repo_scope(self, token, request_mock):
        request_mock.return_value = {
            "total_count": 1,
            "items": [
                {"name": "a.py", "path": "a.py", "sha": "s", "html_url": "h", "repository": {"full_name": "o/r"}}
            ],
        }
        result = await mod.internal_github_search_code(
            "foo", owner="o", repo="o/r", language="python", path="src", extension="py", per_page=500, page=3
        )
        assert result["total_count"] == 1
        assert result["items"][0]["repository"] == "o/r"
        assert result["items"][0]["score"] is None
        assert request_mock.await_args.kwargs["params"] == {
            "q": "foo repo:o/r language:python path:src extension:py",
            "per_page": 100,
            "page": 3,
        }

    async def test_search_code_owner_scope(self, token, request_mock):
        request_mock.return_value = {"items": []}
        result = await mod.internal_github_search_code("foo", owner="o")
        assert result["items"] == []
        assert result["total_count"] == 0
        assert request_mock.await_args.kwargs["params"]["q"] == "foo user:o"

    async def test_search_repos(self, token, request_mock):
        item = dict(REPO)
        request_mock.return_value = {"total_count": 2, "items": [item, dict(REPO, license=None, full_name="o/x")]}
        result = await mod.internal_github_search_repos("agents", language="python", sort="stars", order="asc")
        assert [i["license"] for i in result["items"]] == ["MIT", None]
        assert result["items"][0]["owner"] == "o"
        assert request_mock.await_args.kwargs["params"] == {
            "q": "agents language:python",
            "order": "asc",
            "per_page": 30,
            "page": 1,
            "sort": "stars",
        }

    async def test_search_repos_no_sort(self, token, request_mock):
        request_mock.return_value = {"items": []}
        await mod.internal_github_search_repos("agents")
        params = request_mock.await_args.kwargs["params"]
        assert params["q"] == "agents"
        assert "sort" not in params


class TestBranchesCommitsContributors:
    async def test_branches(self, token, request_mock):
        request_mock.return_value = [
            {"name": "main", "commit": {"sha": "a"}, "protected": True},
            {"name": "dev", "commit": {"sha": "b"}},
        ]
        result = await mod.internal_github_get_branches("o", "r", protected=True, per_page=200)
        assert result["branches"] == [
            {"name": "main", "sha": "a", "protected": True},
            {"name": "dev", "sha": "b", "protected": False},
        ]
        assert result["count"] == 2
        assert request_mock.await_args.kwargs["params"] == {"per_page": 100, "page": 1, "protected": "true"}

    async def test_branches_no_filter(self, token, request_mock):
        request_mock.return_value = {}
        result = await mod.internal_github_get_branches("o", "r")
        assert result["branches"] == []
        assert "protected" not in request_mock.await_args.kwargs["params"]

    async def test_commits(self, token, request_mock):
        commit = {
            "sha": "abc",
            "commit": {
                "message": "msg",
                "author": {"name": "A", "email": "a@x.io", "date": "d1"},
                "committer": {"name": "C", "date": "d2"},
            },
            "author": {"login": "alogin"},
            "committer": None,
            "html_url": "h",
            "parents": [{"sha": "p1"}],
        }
        request_mock.return_value = [commit, dict(commit, author=None, committer={"login": "clogin"}, parents=[])]
        result = await mod.internal_github_get_commits(
            "o", "r", sha="main", path="src", author="a", since="2024-01-01", until="2024-02-01"
        )
        first, second = result["commits"]
        assert first["author"]["login"] == "alogin"
        assert first["committer"]["login"] is None
        assert first["parents"] == ["p1"]
        assert second["author"]["login"] is None
        assert second["committer"]["login"] == "clogin"
        assert request_mock.await_args.kwargs["params"] == {
            "per_page": 30,
            "page": 1,
            "sha": "main",
            "path": "src",
            "author": "a",
            "since": "2024-01-01",
            "until": "2024-02-01",
        }

    async def test_commits_non_list(self, token, request_mock):
        request_mock.return_value = None
        result = await mod.internal_github_get_commits("o", "r")
        assert result["commits"] == []
        assert request_mock.await_args.kwargs["params"] == {"per_page": 30, "page": 1}

    async def test_contributors(self, token, request_mock):
        request_mock.return_value = [
            {"login": "a", "contributions": 10, "html_url": "h", "avatar_url": "av", "type": "User"}
        ]
        result = await mod.internal_github_get_contributors("o", "r", per_page=150, page=2)
        assert result["contributors"][0]["contributions"] == 10
        assert result["count"] == 1
        assert result["page"] == 2
        assert request_mock.await_args.kwargs["params"] == {"per_page": 100, "page": 2}
