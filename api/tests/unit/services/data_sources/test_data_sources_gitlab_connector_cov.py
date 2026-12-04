"""Coverage tests for the GitLab data source connector."""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.services.data_sources import gitlab_connector as mod
from src.services.data_sources.gitlab_connector import GitLabConnector


class FakeResponse:
    def __init__(self, json_data=None, status_code=200):
        self._json = json_data
        self.status_code = status_code

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise http_error(self.status_code)


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def request(self, **kwargs):
        self.calls.append(kwargs)
        return self.responses.pop(0)


def http_error(status):
    return httpx.HTTPStatusError(
        f"HTTP {status}", request=httpx.Request("GET", "https://example.test"), response=httpx.Response(status)
    )


def make_ds(**overrides):
    base = {"access_token_encrypted": None, "oauth_app_id": None, "oauth_app": None, "config": {}, "name": "gl"}
    base.update(overrides)
    return SimpleNamespace(**base)


def make_app(**overrides):
    base = {"auth_method": "oauth", "api_token": None, "access_token": None}
    base.update(overrides)
    return SimpleNamespace(**base)


def make_connector(**overrides):
    return GitLabConnector(make_ds(**overrides), AsyncMock())


def b64(text):
    return base64.b64encode(text.encode()).decode()


@pytest.fixture(autouse=True)
def fake_decrypt(monkeypatch):
    monkeypatch.setattr(mod, "decrypt_value", lambda v: f"dec:{v}")


class TestInitAndAuth:
    def test_default_base_url(self):
        assert make_connector().base_url == "https://gitlab.com/api/v4"
        assert make_connector(config=None).base_url == "https://gitlab.com/api/v4"

    def test_self_hosted_base_url(self):
        c = make_connector(config={"base_url": "https://git.corp.local/"})
        assert c.base_url == "https://git.corp.local/api/v4"

    async def test_direct_token(self):
        assert await make_connector(access_token_encrypted="t")._get_access_token() == "dec:t"

    async def test_api_token(self):
        c = make_connector(oauth_app_id="a", oauth_app=make_app(auth_method="api_token", api_token="pat"))
        assert await c._get_access_token() == "dec:pat"
        assert c._get_auth_method() == "api_token"

    async def test_api_token_missing(self):
        c = make_connector(oauth_app_id="a", oauth_app=make_app(auth_method="api_token"))
        with pytest.raises(ValueError, match="No API token configured"):
            await c._get_access_token()

    async def test_oauth_token(self):
        c = make_connector(oauth_app_id="a", oauth_app=make_app(auth_method=None, access_token="oat"))
        assert await c._get_access_token() == "dec:oat"
        assert c._get_auth_method() == "oauth"

    async def test_oauth_token_missing(self):
        c = make_connector(oauth_app_id="a", oauth_app=make_app())
        with pytest.raises(ValueError, match="No OAuth access token available"):
            await c._get_access_token()

    async def test_nothing_configured(self):
        c = make_connector()
        assert c._get_auth_method() == "oauth"
        with pytest.raises(ValueError, match="No access token configured for GitLab"):
            await c._get_access_token()


class TestRequestsAndConnection:
    async def test_make_request_bearer(self, monkeypatch):
        client = FakeClient([FakeResponse({"username": "me"})])
        monkeypatch.setattr(mod.httpx, "AsyncClient", client)
        c = make_connector(access_token_encrypted="t")
        assert await c._make_request("GET", "/user", params={"p": 1}) == {"username": "me"}
        call = client.calls[0]
        assert call["url"] == "https://gitlab.com/api/v4/user"
        assert call["headers"] == {"Authorization": "Bearer dec:t"}
        assert call["params"] == {"p": 1}

    async def test_make_request_private_token(self, monkeypatch):
        client = FakeClient([FakeResponse([])])
        monkeypatch.setattr(mod.httpx, "AsyncClient", client)
        c = make_connector(oauth_app_id="a", oauth_app=make_app(auth_method="api_token", api_token="pat"))
        assert await c._make_request("GET", "/projects") == []
        assert client.calls[0]["headers"] == {"PRIVATE-TOKEN": "dec:pat"}

    async def test_make_request_http_error(self, monkeypatch):
        monkeypatch.setattr(mod.httpx, "AsyncClient", FakeClient([FakeResponse(status_code=403)]))
        with pytest.raises(httpx.HTTPStatusError):
            await make_connector(access_token_encrypted="t")._make_request("GET", "/user")

    async def test_connect(self):
        c = make_connector(access_token_encrypted="t")
        c._make_request = AsyncMock(return_value={})
        assert await c.connect() is True
        c._make_request.assert_awaited_once_with("GET", "/user")

    async def test_connect_without_token_fails(self):
        c = make_connector()
        c._make_request = AsyncMock()
        assert await c.connect() is False
        c._make_request.assert_not_awaited()

    async def test_disconnect_is_noop(self):
        assert await make_connector().disconnect() is None

    async def test_test_connection(self):
        c = make_connector()
        c._make_request = AsyncMock(return_value={"username": "root", "name": "Admin", "email": "r@x.io"})
        assert await c.test_connection() == {
            "success": True,
            "message": "Connected as root",
            "user": {"username": "root", "name": "Admin", "email": "r@x.io"},
        }

    async def test_test_connection_failure(self):
        c = make_connector()
        c._make_request = AsyncMock(side_effect=RuntimeError("unauthorized"))
        assert await c.test_connection() == {"success": False, "error": "unauthorized"}


class TestFetchDocuments:
    def _stub(self, c):
        c._sync_readme = AsyncMock(return_value=[{"id": "readme"}])
        c._sync_issues = AsyncMock(return_value=[{"id": "issue"}])
        c._sync_merge_requests = AsyncMock(return_value=[{"id": "mr"}])
        c._sync_code_files = AsyncMock(return_value=[{"id": "code"}])

    async def test_single_string_project(self):
        c = make_connector(config={"projects": "grp/proj"})
        self._stub(c)
        docs = await c.fetch_documents()
        assert [d["id"] for d in docs] == ["readme", "issue", "mr"]
        c._sync_readme.assert_awaited_once_with("grp%2Fproj", "grp/proj")
        c._sync_code_files.assert_not_awaited()

    async def test_dict_projects_and_code_sync(self):
        c = make_connector(
            config={
                "projects": [{"path": "g/p", "paths": ["a.py"]}, {"namespace": "ns", "name": "n"}],
                "sync_issues": False,
                "sync_merge_requests": False,
                "sync_code": True,
            }
        )
        self._stub(c)
        docs = await c.fetch_documents()
        assert [d["id"] for d in docs] == ["readme", "code", "readme", "code"]
        assert c._sync_code_files.await_args_list[0].args == ("g%2Fp", "g/p", ["a.py"])
        assert c._sync_code_files.await_args_list[1].args == ("ns%2Fn", "ns/n", [])
        c._sync_issues.assert_not_awaited()

    async def test_invalid_projects_skipped(self):
        c = make_connector(config={"projects": [12, ""]})
        self._stub(c)
        assert await c.fetch_documents() == []
        c._sync_readme.assert_not_awaited()

    async def test_limit(self):
        c = make_connector(config={"projects": ["a/b", "c/d"]})
        self._stub(c)
        docs = await c.fetch_documents(limit=2)
        assert [d["id"] for d in docs] == ["readme", "issue"]
        assert c._sync_readme.await_count == 1

    async def test_count_and_required_fields(self):
        c = make_connector(config={"projects": ["a/b", "c/d", "e/f"]})
        assert await c.get_document_count() == 453
        assert c.get_required_config_fields() == ["projects"]


class TestSyncHelpers:
    async def test_create_document(self):
        doc = await make_connector()._create_document("T", "body", {"project": "g/p", "type": "issue"})
        assert doc["id"].startswith("g/p_issue_")
        assert doc["text"] == "body"
        assert doc["metadata"]["source"] == "gitlab"
        assert doc["metadata"]["title"] == "T"

    async def test_sync_readme_falls_through_404(self):
        c = make_connector()
        c._make_request = AsyncMock(
            side_effect=[http_error(404), {"content": b64("Read me"), "file_path": "README.rst", "blob_id": "abc"}]
        )
        docs = await c._sync_readme("g%2Fp", "g/p")
        assert len(docs) == 1
        assert docs[0]["text"] == "Read me"
        assert docs[0]["metadata"]["path"] == "README.rst"
        assert docs[0]["metadata"]["url"] == "abc"
        assert c._make_request.await_args_list[1].args[1] == "/projects/g%2Fp/repository/files/README.rst"

    async def test_sync_readme_none_found(self):
        c = make_connector()
        c._make_request = AsyncMock(side_effect=http_error(404))
        assert await c._sync_readme("g%2Fp", "g/p") == []
        assert c._make_request.await_count == 4

    async def test_sync_readme_other_http_error(self):
        c = make_connector()
        c._make_request = AsyncMock(side_effect=http_error(500))
        assert await c._sync_readme("g%2Fp", "g/p") == []
        assert c._make_request.await_count == 1

    async def test_sync_issues(self):
        issues = [
            {
                "title": "Bug",
                "state": "opened",
                "created_at": "2024-01-01",
                "author": {"username": "alice"},
                "description": "Broken",
                "user_notes_count": 2,
                "iid": 1,
                "web_url": "https://gl/1",
                "labels": ["bug"],
            },
            {
                "title": "Notes fail",
                "state": "closed",
                "created_at": "2024-01-02",
                "author": {"username": "bob"},
                "user_notes_count": 1,
                "iid": 2,
                "web_url": "https://gl/2",
            },
            {
                "title": "Plain",
                "state": "closed",
                "created_at": "2024-01-03",
                "author": {"username": "cy"},
                "iid": 3,
                "web_url": "https://gl/3",
            },
        ]
        notes = [
            {"system": True, "author": {"username": "bot"}, "created_at": "x", "body": "changed label"},
            {"author": {"username": "carol"}, "created_at": "2024-01-04", "body": "Confirmed"},
        ]
        c = make_connector()
        c._make_request = AsyncMock(side_effect=[issues, notes, RuntimeError("notes down")])
        docs = await c._sync_issues("g%2Fp", "g/p")
        assert [d["metadata"]["issue_iid"] for d in docs] == [1, 2, 3]
        assert "Broken" in docs[0]["text"]
        assert "**carol** (2024-01-04):\nConfirmed" in docs[0]["text"]
        assert "changed label" not in docs[0]["text"]
        assert docs[0]["metadata"]["labels"] == ["bug"]
        assert "## Comments" not in docs[1]["text"]
        assert docs[2]["metadata"]["title"] == "Issue #3: Plain"

    async def test_sync_issues_failure(self):
        c = make_connector()
        c._make_request = AsyncMock(side_effect=RuntimeError("x"))
        assert await c._sync_issues("g%2Fp", "g/p") == []

    async def test_sync_merge_requests(self):
        mrs = [
            {
                "title": "Feat",
                "state": "merged",
                "created_at": "2024-03-01",
                "author": {"username": "dan"},
                "target_branch": "main",
                "source_branch": "feat",
                "description": "Adds feat",
                "iid": 5,
                "web_url": "https://gl/mr/5",
            },
            {
                "title": "Empty",
                "state": "opened",
                "created_at": "2024-03-02",
                "author": {"username": "eve"},
                "target_branch": "main",
                "source_branch": "wip",
                "iid": 6,
                "web_url": "https://gl/mr/6",
            },
        ]
        c = make_connector()
        c._make_request = AsyncMock(return_value=mrs)
        docs = await c._sync_merge_requests("g%2Fp", "g/p")
        assert [d["metadata"]["title"] for d in docs] == ["MR !5: Feat", "MR !6: Empty"]
        assert "**Target Branch:** main <- **Source Branch:** feat" in docs[0]["text"]
        assert "Adds feat" in docs[0]["text"]
        assert docs[1]["metadata"]["source_branch"] == "wip"
        assert docs[1]["metadata"]["type"] == "merge_request"

    async def test_sync_merge_requests_failure(self):
        c = make_connector()
        c._make_request = AsyncMock(side_effect=RuntimeError("x"))
        assert await c._sync_merge_requests("g%2Fp", "g/p") == []

    async def test_sync_code_files(self):
        c = make_connector()
        c._make_request = AsyncMock(side_effect=[{"content": b64("x = 1"), "size": 5}, RuntimeError("missing")])
        docs = await c._sync_code_files("g%2Fp", "g/p", ["src/a.py", "gone.py"])
        assert len(docs) == 1
        assert docs[0]["text"] == "x = 1"
        assert docs[0]["metadata"]["path"] == "src/a.py"
        assert docs[0]["metadata"]["size"] == 5
        assert c._make_request.await_args_list[0].args[1] == "/projects/g%2Fp/repository/files/src%2Fa.py"

    async def test_sync_code_files_non_iterable_paths(self):
        assert await make_connector()._sync_code_files("g%2Fp", "g/p", None) == []
