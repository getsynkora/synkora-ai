"""Coverage tests for the Jira data source connector."""

import base64
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.services.data_sources import jira_connector as mod
from src.services.data_sources.jira_connector import JiraConnector


class FakeResponse:
    def __init__(self, json_data=None, status_code=200):
        self._json = json_data
        self.status_code = status_code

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

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def use_client(monkeypatch):
    def _install(*responses):
        client = FakeClient(responses)
        monkeypatch.setattr(mod.httpx, "AsyncClient", client)
        return client

    return _install


@pytest.fixture(autouse=True)
def fake_decrypt(monkeypatch):
    monkeypatch.setattr(mod, "decrypt_value", lambda v: f"dec:{v}")


def make_connector(config=None, token=None):
    ds = SimpleNamespace(config=config if config is not None else {}, access_token_encrypted=token, name="jira")
    return JiraConnector(ds, AsyncMock())


def connected(config=None):
    c = make_connector(config)
    c._base_url = "https://jira.test"
    c._headers = {"Authorization": "Bearer t"}
    return c


class TestHeadersAndJql:
    def test_required_fields(self):
        assert make_connector().get_required_config_fields() == ["base_url"]

    async def test_bearer_headers(self):
        headers = await make_connector(token="enc")._build_headers()
        assert headers == {"Authorization": "Bearer dec:enc", "Content-Type": "application/json"}

    async def test_basic_headers_plain_token(self):
        headers = await make_connector({"api_token": "secret", "email": "a@b.io"})._build_headers()
        expected = base64.b64encode(b"a@b.io:secret").decode()
        assert headers["Authorization"] == f"Basic {expected}"

    async def test_basic_headers_encrypted_token(self):
        headers = await make_connector({"api_token_encrypted": "gAAAAAxyz", "email": "a@b.io"})._build_headers()
        expected = base64.b64encode(b"a@b.io:dec:gAAAAAxyz").decode()
        assert headers["Authorization"] == f"Basic {expected}"

    async def test_no_auth(self):
        with pytest.raises(ValueError, match="No Jira auth configured"):
            await make_connector({"api_token": "only-token"})._build_headers()

    def test_jql_default(self):
        assert make_connector()._build_jql(None) == "ORDER BY updated DESC"

    def test_jql_projects_and_since(self):
        c = make_connector({"project_keys": ["BE", "OPS"]})
        jql = c._build_jql(datetime(2024, 5, 6, 7, 8))
        assert jql == 'project in ("BE", "OPS") AND updated >= "2024-05-06 07:08" ORDER BY updated DESC'

    def test_jql_projects_only(self):
        assert make_connector({"project_keys": ["BE"]})._build_jql(None) == 'project in ("BE") ORDER BY updated DESC'


class TestConnection:
    async def test_connect_without_base_url(self):
        assert await make_connector().connect() is False

    async def test_connect_success(self, use_client):
        client = use_client(FakeResponse({"displayName": "Me"}))
        c = make_connector({"base_url": "https://jira.test/"}, token="enc")
        assert await c.connect() is True
        assert c._base_url == "https://jira.test"
        assert client.calls[0][0] == "https://jira.test/rest/api/3/myself"
        assert client.init_kwargs[0]["headers"]["Authorization"] == "Bearer dec:enc"

    async def test_connect_http_error(self, use_client):
        use_client(FakeResponse(status_code=401))
        assert await make_connector({"base_url": "https://jira.test"}, token="enc").connect() is False

    async def test_connect_no_auth(self):
        assert await make_connector({"base_url": "https://jira.test"}).connect() is False

    async def test_disconnect_clears_headers(self):
        c = connected()
        await c.disconnect()
        assert c._headers == {}

    async def test_test_connection_success(self, use_client):
        use_client(
            FakeResponse({"displayName": "Me"}),
            FakeResponse({"version": "9.1", "serverTitle": "Jira", "deploymentType": "Cloud"}),
        )
        c = make_connector({"base_url": "https://jira.test"}, token="enc")
        result = await c.test_connection()
        assert result == {
            "success": True,
            "message": "Connection successful",
            "details": {"version": "9.1", "server_title": "Jira", "deployment_type": "Cloud"},
        }
        assert c._headers == {}

    async def test_test_connection_not_connected(self):
        result = await make_connector().test_connection()
        assert result == {"success": False, "message": "Failed to connect", "details": {}}

    async def test_test_connection_exception(self, use_client):
        use_client(FakeResponse({"displayName": "Me"}), RuntimeError("server info down"))
        result = await make_connector({"base_url": "https://jira.test"}, token="enc").test_connection()
        assert result == {"success": False, "message": "server info down", "details": {}}


class TestCountsAndPages:
    async def test_document_count(self, use_client):
        client = use_client(FakeResponse({"total": 17}))
        assert await connected().get_document_count() == 17
        assert client.calls[0][1]["params"] == {"jql": "ORDER BY updated DESC", "maxResults": 0}

    async def test_document_count_error(self, use_client):
        use_client(FakeResponse(status_code=500))
        assert await connected().get_document_count() == 0

    async def test_fetch_issue_page(self, use_client):
        client = use_client(FakeResponse({"issues": [{"id": "1"}]}))
        assert await connected()._fetch_issue_page("JQL", 10, 25) == [{"id": "1"}]
        params = client.calls[0][1]["params"]
        assert (params["jql"], params["startAt"], params["maxResults"]) == ("JQL", 10, 25)
        assert "summary" in params["fields"]

    async def test_fetch_issue_page_error(self, use_client):
        use_client(RuntimeError("net"))
        assert await connected()._fetch_issue_page("JQL", 0, 5) == []

    async def test_fetch_comments(self, use_client):
        adf = {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Looks good"}]}]}
        client = use_client(
            FakeResponse(
                {
                    "comments": [
                        {
                            "id": "c1",
                            "body": adf,
                            "author": {"displayName": "Ann", "emailAddress": "ann@x.io"},
                            "created": "2024-01-01",
                            "updated": "2024-01-02",
                        },
                        {"id": "c2", "body": None},
                    ]
                }
            )
        )
        docs = await connected()._fetch_comments("100")
        assert client.calls[0][0] == "https://jira.test/rest/api/3/issue/100/comment"
        assert len(docs) == 1
        doc = docs[0]
        assert doc["id"] == "jira_comment_c1"
        assert doc["content"] == "Looks good"
        assert doc["metadata"]["author"] == "Ann"
        assert doc["metadata"]["author_email"] == "ann@x.io"
        assert doc["source_updated_at"] == "2024-01-02"

    async def test_fetch_comments_error(self, use_client):
        use_client(FakeResponse(status_code=404))
        assert await connected()._fetch_comments("100") == []


class TestDocuments:
    def test_issue_to_document(self):
        issue = {
            "id": "100",
            "key": "BE-1",
            "fields": {
                "summary": "Fix login",
                "description": "Users cannot log in",
                "project": {"key": "BE"},
                "status": {"name": "Open"},
                "priority": {"name": "High"},
                "issuetype": {"name": "Bug"},
                "assignee": {"displayName": "Ann", "emailAddress": "ann@x.io"},
                "reporter": None,
                "labels": ["auth"],
                "created": "2024-01-01",
                "updated": "2024-01-02",
            },
        }
        doc = connected()._issue_to_document(issue)
        assert doc["id"] == "jira_issue_100"
        assert doc["external_id"] == "BE-1"
        assert doc["content"] == "Fix login\n\nUsers cannot log in"
        assert doc["external_url"] == "https://jira.test/browse/BE-1"
        assert doc["metadata"]["assignee_email"] == "ann@x.io"
        assert doc["metadata"]["reporter"] is None
        assert doc["metadata"]["labels"] == ["auth"]
        assert doc["metadata"]["issue_type"] == "Bug"

    def test_issue_to_document_minimal(self):
        doc = connected()._issue_to_document({"id": "7", "fields": {"summary": "Only summary"}})
        assert doc["external_id"] == "7"
        assert doc["content"] == "Only summary"
        assert doc["metadata"]["project"] is None
        assert doc["metadata"]["labels"] == []

    def test_extract_text(self):
        c = make_connector()
        assert c._extract_text(None) == ""
        assert c._extract_text("plain") == "plain"
        adf = {
            "type": "doc",
            "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "Hello"}]},
                {"type": "paragraph", "content": [{"type": "text", "text": "world"}, {"type": "hardBreak"}]},
            ],
        }
        assert c._extract_text(adf) == "Hello world"
        assert c._extract_text([{"type": "text", "text": "a"}, [{"type": "text", "text": "b"}], 5]) == "a b"

    async def test_fetch_documents_paginates_with_comments(self):
        c = connected({"max_results_per_page": 2})
        page1 = [{"id": "1", "fields": {"summary": "A"}}, {"id": "2", "fields": {"summary": "B"}}]
        page2 = [{"id": "3", "fields": {"summary": "C"}}]
        c._fetch_issue_page = AsyncMock(side_effect=[page1, page2])
        c._fetch_comments = AsyncMock(side_effect=[[{"id": "jira_comment_x"}], [], []])
        docs = await c.fetch_documents()
        assert [d["id"] for d in docs] == ["jira_issue_1", "jira_comment_x", "jira_issue_2", "jira_issue_3"]
        assert [call.args[1] for call in c._fetch_issue_page.await_args_list] == [0, 2]

    async def test_fetch_documents_limit_and_no_comments(self):
        c = connected({"max_results_per_page": 2, "include_comments": False})
        page = [{"id": "1", "fields": {"summary": "A"}}, {"id": "2", "fields": {"summary": "B"}}]
        c._fetch_issue_page = AsyncMock(return_value=page)
        c._fetch_comments = AsyncMock()
        docs = await c.fetch_documents(limit=1)
        assert [d["id"] for d in docs] == ["jira_issue_1"]
        c._fetch_comments.assert_not_awaited()
        c._fetch_issue_page.assert_awaited_once()

    async def test_fetch_documents_empty(self):
        c = connected()
        c._fetch_issue_page = AsyncMock(return_value=[])
        assert await c.fetch_documents(since=datetime(2024, 1, 1)) == []
        assert 'updated >= "2024-01-01 00:00"' in c._fetch_issue_page.await_args.args[0]
