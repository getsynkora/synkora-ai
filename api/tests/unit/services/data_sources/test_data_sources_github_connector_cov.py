"""Coverage tests for the GitHub data source connector."""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src.services.data_sources import github_connector as mod
from src.services.data_sources.github_connector import GitHubConnector


class FakeResponse:
    def __init__(self, json_data=None, status_code=200, text=""):
        self._json = json_data
        self.status_code = status_code
        self.text = text

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=httpx.Request("GET", "https://example.test"),
                response=httpx.Response(self.status_code),
            )


class FakeClient:
    """Queue-driven stand-in for httpx.AsyncClient."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.init_kwargs = []

    def __call__(self, *args, **kwargs):
        self.init_kwargs.append(kwargs)
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _next(self, method, url, kwargs):
        self.calls.append((method, url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def get(self, url, **kwargs):
        return self._next("GET", url, kwargs)

    async def post(self, url, **kwargs):
        return self._next("POST", url, kwargs)

    async def request(self, method=None, url=None, **kwargs):
        return self._next(method, url, kwargs)


@pytest.fixture
def use_client(monkeypatch):
    def _install(*responses):
        client = FakeClient(responses)
        monkeypatch.setattr(mod.httpx, "AsyncClient", client)
        return client

    return _install


def make_ds(**overrides):
    base = {
        "access_token_encrypted": None,
        "oauth_app_id": None,
        "oauth_app": None,
        "config": {},
        "name": "gh",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def make_app(**overrides):
    base = {"auth_method": "oauth", "api_token": None, "access_token": None, "client_id": "42", "client_secret": "enc"}
    base.update(overrides)
    return SimpleNamespace(**base)


def make_connector(**overrides):
    return GitHubConnector(make_ds(**overrides), AsyncMock())


@pytest.fixture(autouse=True)
def fake_decrypt(monkeypatch):
    monkeypatch.setattr(mod, "decrypt_value", lambda v: f"dec:{v}")


class TestAccessToken:
    def test_init_defaults(self):
        c = make_connector()
        assert c.base_url == "https://api.github.com"
        assert c._cached_installation_token is None

    async def test_direct_token(self):
        c = make_connector(access_token_encrypted="tok")
        assert await c._get_access_token() == "dec:tok"

    async def test_github_app_token_is_cached(self):
        c = make_connector(oauth_app_id="a", oauth_app=make_app(auth_method="github_app"))
        c._get_github_app_token = AsyncMock(return_value="inst-token")
        assert await c._get_access_token() == "inst-token"
        assert await c._get_access_token() == "inst-token"
        c._get_github_app_token.assert_awaited_once()

    async def test_api_token(self):
        c = make_connector(oauth_app_id="a", oauth_app=make_app(auth_method="api_token", api_token="pat"))
        assert await c._get_access_token() == "dec:pat"

    async def test_api_token_missing(self):
        c = make_connector(oauth_app_id="a", oauth_app=make_app(auth_method="api_token"))
        with pytest.raises(ValueError, match="No API token configured"):
            await c._get_access_token()

    async def test_oauth_token(self):
        c = make_connector(oauth_app_id="a", oauth_app=make_app(access_token="oat"))
        assert await c._get_access_token() == "dec:oat"

    async def test_oauth_token_missing(self):
        c = make_connector(oauth_app_id="a", oauth_app=make_app())
        with pytest.raises(ValueError, match="No OAuth access token available"):
            await c._get_access_token()

    async def test_nothing_configured(self):
        with pytest.raises(ValueError, match="No access token configured"):
            await make_connector()._get_access_token()


class TestAppJwt:
    async def test_missing_app_id(self):
        with pytest.raises(ValueError, match="App ID not configured"):
            await make_connector()._generate_app_jwt(make_app(client_id=None))

    async def test_missing_private_key(self):
        with pytest.raises(ValueError, match="private key not configured"):
            await make_connector()._generate_app_jwt(make_app(client_secret=None))

    async def test_encodes_rs256_jwt(self, monkeypatch):
        monkeypatch.setattr(mod, "normalize_pem_private_key", lambda v: f"pem:{v}")
        with patch("jwt.encode", return_value="signed") as enc:
            assert await make_connector()._generate_app_jwt(make_app()) == "signed"
        payload, key = enc.call_args.args
        assert key == "pem:dec:enc"
        assert payload["iss"] == "42"
        assert payload["exp"] - payload["iat"] == 660
        assert enc.call_args.kwargs == {"algorithm": "RS256"}


class TestGithubAppToken:
    def _connector(self, repositories):
        c = make_connector(config={"repositories": repositories})
        c._generate_app_jwt = AsyncMock(return_value="jwt")
        return c

    async def test_no_repositories(self):
        with pytest.raises(ValueError, match="No repositories configured"):
            await self._connector([])._get_github_app_token(make_app())

    async def test_no_config(self):
        c = make_connector(config=None)
        c._generate_app_jwt = AsyncMock(return_value="jwt")
        with pytest.raises(ValueError, match="No repositories configured"):
            await c._get_github_app_token(make_app())

    async def test_string_without_slash(self):
        with pytest.raises(ValueError, match="Invalid repository format: justname"):
            await self._connector(["justname"])._get_github_app_token(make_app())

    async def test_invalid_type(self):
        with pytest.raises(ValueError, match="Invalid repository config: 7"):
            await self._connector([7])._get_github_app_token(make_app())

    async def test_dict_missing_owner(self):
        with pytest.raises(ValueError, match="cannot look up GitHub App installation"):
            await self._connector([{"name": "r"}])._get_github_app_token(make_app())

    async def test_not_installed(self, use_client):
        use_client(FakeResponse(status_code=404))
        with pytest.raises(ValueError, match="not installed on o/r"):
            await self._connector(["o/r"])._get_github_app_token(make_app())

    async def test_installation_lookup_error(self, use_client):
        use_client(FakeResponse(status_code=500, text="boom"))
        with pytest.raises(ValueError, match="Failed to look up GitHub App installation for o/r: boom"):
            await self._connector(["o/r"])._get_github_app_token(make_app())

    async def test_token_exchange_error(self, use_client):
        use_client(FakeResponse({"id": 9}), FakeResponse(status_code=403, text="denied"))
        with pytest.raises(ValueError, match="Failed to get GitHub App installation token: denied"):
            await self._connector([{"owner": "o", "name": "r"}])._get_github_app_token(make_app())

    async def test_success(self, use_client):
        client = use_client(FakeResponse({"id": 9}), FakeResponse({"token": "ghs_x"}, status_code=201))
        token = await self._connector([{"owner": "o", "name": "r"}])._get_github_app_token(make_app())
        assert token == "ghs_x"
        assert client.calls[0][1] == "https://api.github.com/repos/o/r/installation"
        assert client.calls[1][:2] == ("POST", "https://api.github.com/app/installations/9/access_tokens")
        assert client.calls[1][2]["headers"]["Authorization"] == "Bearer jwt"


class TestRequestsAndConnection:
    async def test_make_request(self, use_client):
        client = use_client(FakeResponse({"login": "me"}))
        c = make_connector(access_token_encrypted="tok")
        assert await c._make_request("GET", "/user", params={"a": 1}) == {"login": "me"}
        method, url, kwargs = client.calls[0]
        assert (method, url) == ("GET", "https://api.github.com/user")
        assert kwargs["headers"]["Authorization"] == "Bearer dec:tok"
        assert kwargs["params"] == {"a": 1}

    async def test_make_request_raises_on_http_error(self, use_client):
        use_client(FakeResponse(status_code=401))
        with pytest.raises(httpx.HTTPStatusError):
            await make_connector(access_token_encrypted="tok")._make_request("GET", "/user")

    async def test_connect_with_token(self):
        c = make_connector()
        c._make_request = AsyncMock(return_value={})
        assert await c.connect() is True
        c._make_request.assert_awaited_once_with("GET", "/user")

    async def test_connect_failure(self):
        c = make_connector()
        c._make_request = AsyncMock(side_effect=RuntimeError("nope"))
        assert await c.connect() is False

    async def test_connect_github_app(self, use_client):
        client = use_client(FakeResponse({"name": "app"}))
        c = make_connector(oauth_app_id="a", oauth_app=make_app(auth_method="github_app"))
        c._generate_app_jwt = AsyncMock(return_value="jwt")
        assert await c.connect() is True
        assert client.calls[0][1] == "https://api.github.com/app"

    async def test_connect_github_app_http_error(self, use_client):
        use_client(FakeResponse(status_code=401))
        c = make_connector(oauth_app_id="a", oauth_app=make_app(auth_method="github_app"))
        c._generate_app_jwt = AsyncMock(return_value="jwt")
        assert await c.connect() is False

    async def test_disconnect_is_noop(self):
        assert await make_connector().disconnect() is None

    async def test_test_connection_user(self):
        c = make_connector()
        c._make_request = AsyncMock(return_value={"login": "octo", "name": "Octo", "email": "o@x.io"})
        result = await c.test_connection()
        assert result == {
            "success": True,
            "message": "Connected as octo",
            "user": {"login": "octo", "name": "Octo", "email": "o@x.io"},
        }

    async def test_test_connection_github_app(self, use_client):
        use_client(FakeResponse({"name": "MyApp", "id": 5, "slug": "my-app"}))
        c = make_connector(oauth_app_id="a", oauth_app=make_app(auth_method="github_app"))
        c._generate_app_jwt = AsyncMock(return_value="jwt")
        result = await c.test_connection()
        assert result["success"] is True
        assert result["message"] == "Connected as GitHub App: MyApp"
        assert result["app"] == {"name": "MyApp", "id": 5, "slug": "my-app"}

    async def test_test_connection_failure(self):
        c = make_connector()
        c._make_request = AsyncMock(side_effect=RuntimeError("bad creds"))
        assert await c.test_connection() == {"success": False, "error": "bad creds"}


class TestFetchDocuments:
    def _stub(self, c):
        c._sync_readme = AsyncMock(return_value=[{"id": "readme"}])
        c._sync_issues = AsyncMock(return_value=[{"id": "issue"}])
        c._sync_pull_requests = AsyncMock(return_value=[{"id": "pr"}])
        c._sync_discussions = AsyncMock(return_value=[{"id": "disc"}])
        c._sync_code_files = AsyncMock(return_value=[{"id": "code"}])

    async def test_single_string_repository(self):
        c = make_connector(config={"repositories": "o/r"})
        self._stub(c)
        docs = await c.fetch_documents()
        assert [d["id"] for d in docs] == ["readme", "issue", "pr"]
        c._sync_readme.assert_awaited_once_with("o", "r")
        c._sync_discussions.assert_not_awaited()
        c._sync_code_files.assert_not_awaited()

    async def test_invalid_entries_are_skipped(self):
        c = make_connector(config={"repositories": ["noslash", 5, {"owner": "o"}]})
        self._stub(c)
        assert await c.fetch_documents() == []
        c._sync_readme.assert_not_awaited()

    async def test_all_sync_flags_with_dict_repo(self):
        c = make_connector(
            config={
                "repositories": [{"owner": "o", "name": "r", "paths": ["a.py"]}],
                "sync_issues": False,
                "sync_pull_requests": False,
                "sync_discussions": True,
                "sync_code": True,
            }
        )
        self._stub(c)
        docs = await c.fetch_documents()
        assert [d["id"] for d in docs] == ["readme", "disc", "code"]
        c._sync_code_files.assert_awaited_once_with("o", "r", ["a.py"])
        c._sync_issues.assert_not_awaited()

    async def test_limit_stops_early(self):
        c = make_connector(config={"repositories": ["o/a", "o/b"]})
        self._stub(c)
        docs = await c.fetch_documents(limit=2)
        assert [d["id"] for d in docs] == ["readme", "issue"]
        assert c._sync_readme.await_count == 1

    async def test_no_config(self):
        c = make_connector(config=None)
        assert await c.fetch_documents() == []
        assert await c.get_document_count() == 0

    async def test_document_count_and_required_fields(self):
        c = make_connector(config={"repositories": ["o/a", "o/b"]})
        assert await c.get_document_count() == 302
        assert c.get_required_config_fields() == ["repositories"]


class TestSyncHelpers:
    async def test_create_document(self):
        doc = await make_connector()._create_document("T", "body", {"repository": "o/r", "type": "issue"})
        assert doc["id"].startswith("o/r_issue_")
        assert doc["text"] == "body"
        assert doc["metadata"] == {"title": "T", "source": "github", "repository": "o/r", "type": "issue"}

    async def test_sync_readme(self):
        c = make_connector()
        c._make_request = AsyncMock(
            return_value={"content": base64.b64encode(b"# Hello").decode(), "path": "README.md", "html_url": "u"}
        )
        docs = await c._sync_readme("o", "r")
        assert len(docs) == 1
        assert docs[0]["text"] == "# Hello"
        assert docs[0]["metadata"]["title"] == "o/r - README"
        assert docs[0]["metadata"]["path"] == "README.md"

    async def test_sync_readme_failure(self):
        c = make_connector()
        c._make_request = AsyncMock(side_effect=RuntimeError("404"))
        assert await c._sync_readme("o", "r") == []

    async def test_sync_issues(self):
        issues = [
            {"pull_request": {}, "title": "skip me"},
            {
                "title": "Bug",
                "state": "open",
                "created_at": "2024-01-01",
                "user": {"login": "alice"},
                "body": "It breaks",
                "comments": 1,
                "number": 3,
                "html_url": "https://gh/3",
                "labels": [{"name": "bug"}],
            },
            {
                "title": "Quiet",
                "state": "closed",
                "created_at": "2024-01-02",
                "user": {"login": "bob"},
                "number": 4,
                "html_url": "https://gh/4",
            },
        ]
        comments = [{"user": {"login": "carol"}, "created_at": "2024-01-03", "body": "+1"}]
        c = make_connector()
        c._make_request = AsyncMock(side_effect=[issues, comments])
        docs = await c._sync_issues("o", "r")
        assert [d["metadata"]["issue_number"] for d in docs] == [3, 4]
        assert "It breaks" in docs[0]["text"]
        assert "**carol** (2024-01-03):\n+1" in docs[0]["text"]
        assert docs[0]["metadata"]["labels"] == ["bug"]
        assert "## Comments" not in docs[1]["text"]
        assert docs[1]["metadata"]["labels"] == []
        assert c._make_request.await_args_list[1].args == ("GET", "/repos/o/r/issues/3/comments")

    async def test_sync_issues_failure(self):
        c = make_connector()
        c._make_request = AsyncMock(side_effect=RuntimeError("rate limited"))
        assert await c._sync_issues("o", "r") == []

    async def test_sync_pull_requests(self):
        prs = [
            {
                "title": "Feature",
                "state": "open",
                "created_at": "2024-02-01",
                "user": {"login": "dan"},
                "base": {"ref": "main"},
                "head": {"ref": "feat"},
                "body": "Adds a thing",
                "number": 8,
                "html_url": "https://gh/pr/8",
            },
            {
                "title": "No body",
                "state": "closed",
                "created_at": "2024-02-02",
                "user": {"login": "eve"},
                "base": {"ref": "main"},
                "head": {"ref": "fix"},
                "number": 9,
                "html_url": "https://gh/pr/9",
            },
        ]
        c = make_connector()
        c._make_request = AsyncMock(return_value=prs)
        docs = await c._sync_pull_requests("o", "r")
        assert [d["metadata"]["title"] for d in docs] == ["PR #8: Feature", "PR #9: No body"]
        assert "**Base:** main <- **Head:** feat" in docs[0]["text"]
        assert "Adds a thing" in docs[0]["text"]
        assert docs[1]["metadata"]["head_branch"] == "fix"
        assert docs[1]["metadata"]["type"] == "pull_request"

    async def test_sync_pull_requests_failure(self):
        c = make_connector()
        c._make_request = AsyncMock(side_effect=RuntimeError("x"))
        assert await c._sync_pull_requests("o", "r") == []

    async def test_sync_discussions_not_implemented(self):
        assert await make_connector()._sync_discussions("o", "r") == []

    async def test_sync_code_files(self):
        file_data = {"content": base64.b64encode(b"print(1)").decode(), "html_url": "u", "size": 8}
        c = make_connector()
        c._make_request = AsyncMock(side_effect=[[{"name": "dir-entry"}], file_data, RuntimeError("missing")])
        docs = await c._sync_code_files("o", "r", ["src", "a.py", "gone.py"])
        assert len(docs) == 1
        assert docs[0]["text"] == "print(1)"
        assert docs[0]["metadata"]["path"] == "a.py"
        assert docs[0]["metadata"]["size"] == 8
        assert docs[0]["metadata"]["title"] == "o/r/a.py"

    async def test_sync_code_files_non_iterable_paths(self):
        assert await make_connector()._sync_code_files("o", "r", None) == []
