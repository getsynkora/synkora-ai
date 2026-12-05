"""Coverage tests for the Linear data source connector."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.services.data_sources import linear_connector as mod
from src.services.data_sources.linear_connector import LinearConnector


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
                request=httpx.Request("POST", "https://example.test"),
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

    async def post(self, url, **kwargs):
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
    ds = SimpleNamespace(config=config if config is not None else {}, access_token_encrypted=token, name="linear")
    return LinearConnector(ds, AsyncMock())


class TestTokenAndConnection:
    def test_required_fields_and_headers(self):
        c = make_connector()
        c._token = "lin_key"
        assert c.get_required_config_fields() == []
        assert c._headers() == {"Authorization": "lin_key", "Content-Type": "application/json"}

    async def test_token_from_access_token(self):
        assert await make_connector(token="enc")._get_token() == "dec:enc"

    async def test_token_from_encrypted_api_key(self):
        assert await make_connector({"api_key_encrypted": "gAAAAAabc"})._get_token() == "dec:gAAAAAabc"

    async def test_token_from_plain_api_key(self):
        assert await make_connector({"api_key": "lin_api_plain"})._get_token() == "lin_api_plain"

    async def test_token_missing(self):
        with pytest.raises(ValueError, match="No Linear token configured"):
            await make_connector()._get_token()

    async def test_connect_success(self, use_client):
        client = use_client(FakeResponse({"data": {"viewer": {"id": "u1", "name": "Ann"}}}))
        c = make_connector(token="enc")
        assert await c.connect() is True
        assert c._token == "dec:enc"
        assert client.calls[0][0] == "https://api.linear.app/graphql"
        assert client.init_kwargs[0]["headers"]["Authorization"] == "dec:enc"

    async def test_connect_failure(self, use_client):
        use_client(FakeResponse(status_code=401))
        assert await make_connector(token="enc").connect() is False

    async def test_connect_without_token(self):
        assert await make_connector().connect() is False

    async def test_disconnect(self):
        c = make_connector()
        c._token = "x"
        await c.disconnect()
        assert c._token == ""

    async def test_test_connection_success(self, use_client):
        use_client(
            FakeResponse({"data": {"viewer": {"id": "u1"}}}),
            FakeResponse({"data": {"viewer": {"name": "Ann", "email": "ann@x.io"}}}),
        )
        c = make_connector(token="enc")
        assert await c.test_connection() == {
            "success": True,
            "message": "Connection successful",
            "details": {"name": "Ann", "email": "ann@x.io"},
        }
        assert c._token == ""

    async def test_test_connection_not_connected(self):
        assert await make_connector().test_connection() == {
            "success": False,
            "message": "Failed to connect",
            "details": {},
        }

    async def test_test_connection_exception(self, use_client):
        use_client(FakeResponse({"data": {"viewer": {}}}), RuntimeError("viewer down"))
        result = await make_connector(token="enc").test_connection()
        assert result == {"success": False, "message": "viewer down", "details": {}}


class TestGraphQL:
    async def test_gql_returns_data(self, use_client):
        client = use_client(FakeResponse({"data": {"teams": {"nodes": []}}}))
        data = await make_connector()._gql("query Q", {"first": 1})
        assert data == {"teams": {"nodes": []}}
        assert client.calls[0][1]["json"] == {"query": "query Q", "variables": {"first": 1}}

    async def test_gql_without_variables(self, use_client):
        client = use_client(FakeResponse({}))
        assert await make_connector()._gql("query Q") == {}
        assert client.calls[0][1]["json"] == {"query": "query Q"}

    async def test_gql_raises_on_errors(self, use_client):
        use_client(FakeResponse({"errors": [{"message": "bad field"}]}))
        with pytest.raises(RuntimeError, match="Linear GraphQL errors"):
            await make_connector()._gql("query Q")

    async def test_gql_http_error(self, use_client):
        use_client(FakeResponse(status_code=500))
        with pytest.raises(httpx.HTTPStatusError):
            await make_connector()._gql("query Q")

    async def test_list_teams(self):
        c = make_connector()
        c._gql = AsyncMock(return_value={"teams": {"nodes": [{"id": "t1"}]}})
        assert await c._list_teams() == [{"id": "t1"}]


class TestTeamIssues:
    async def test_paginates_and_filters(self):
        c = make_connector({"max_page_size": 1000})
        c._gql = AsyncMock(
            side_effect=[
                {
                    "issues": {
                        "nodes": [{"id": "i1", "identifier": "ENG-1", "title": "One"}],
                        "pageInfo": {"hasNextPage": True, "endCursor": "cur1"},
                    }
                },
                {"issues": {"nodes": [{"id": "i2", "title": "Two"}], "pageInfo": {"hasNextPage": False}}},
            ]
        )
        docs = await c._fetch_team_issues("t1", datetime(2024, 1, 2, 3, 4, 5))
        assert [d["external_id"] for d in docs] == ["i1", "i2"]
        first_vars = c._gql.await_args_list[0].args[1]
        assert first_vars["first"] == 250
        assert first_vars["filter"] == {
            "teamId": {"eq": "t1"},
            "updatedAt": {"gte": "2024-01-02T03:04:05.000Z"},
            "archivedAt": {"null": True},
        }
        assert "after" not in first_vars
        assert c._gql.await_args_list[1].args[1]["after"] == "cur1"

    async def test_include_archived(self):
        c = make_connector({"include_archived": True})
        c._gql = AsyncMock(return_value={"issues": {"nodes": [], "pageInfo": {}}})
        assert await c._fetch_team_issues("t1", None) == []
        variables = c._gql.await_args.args[1]
        assert variables == {"filter": {"teamId": {"eq": "t1"}}, "first": 50}

    async def test_gql_failure_stops(self):
        c = make_connector()
        c._gql = AsyncMock(side_effect=RuntimeError("boom"))
        assert await c._fetch_team_issues("t1", None) == []
        c._gql.assert_awaited_once()


class TestIssueToDocument:
    def test_full_issue(self):
        issue = {
            "id": "i1",
            "identifier": "ENG-42",
            "title": "Fix crash",
            "description": "Stack trace attached",
            "state": {"name": "In Progress", "type": "started"},
            "priority": 2,
            "priorityLabel": "High",
            "assignee": {"name": "Ann", "email": "ann@x.io"},
            "creator": {"email": "bob@x.io"},
            "team": {"id": "t1", "key": "ENG"},
            "project": {"id": "p1", "name": "Stability"},
            "labels": {"nodes": [{"name": "bug"}, {"name": ""}]},
            "comments": {
                "nodes": [
                    {"user": {"name": "Cy"}, "createdAt": "2024-02-03T10:00:00Z", "body": "Repro'd"},
                    {"user": None, "body": "anon"},
                ]
            },
            "url": "https://linear.app/x/ENG-42",
            "createdAt": "2024-02-01",
            "updatedAt": "2024-02-04",
        }
        doc = make_connector()._issue_to_document(issue)
        assert doc["id"] == "linear_issue_i1"
        assert doc["title"] == "ENG-42: Fix crash"
        lines = doc["content"].split("\n")
        assert lines[0] == "# ENG-42: Fix crash"
        assert "Status: In Progress" in lines
        assert "Priority: High" in lines
        assert "Assignee: Ann (ann@x.io)" in lines
        assert "Project: Stability" in lines
        assert "Labels: bug" in lines
        assert "Stack trace attached" in lines
        assert "**Cy** (2024-02-03): Repro'd" in lines
        assert "**unknown** (): anon" in lines
        assert doc["metadata"] == {
            "source": "linear",
            "type": "issue",
            "issue_id": "i1",
            "identifier": "ENG-42",
            "status": "In Progress",
            "state_type": "started",
            "priority": 2,
            "team_id": "t1",
            "team_key": "ENG",
            "project_id": "p1",
            "assignee_email": "ann@x.io",
            "creator_email": "bob@x.io",
            "labels": ["bug"],
        }
        assert doc["external_url"] == "https://linear.app/x/ENG-42"

    def test_minimal_issue(self):
        doc = make_connector()._issue_to_document({"id": "i9", "title": "Bare", "state": None, "labels": None})
        assert doc["title"] == "Bare"
        assert doc["content"] == "# : Bare"
        assert doc["metadata"]["labels"] == []
        assert doc["metadata"]["priority"] == 0
        assert doc["metadata"]["project_id"] == ""


class TestFetchDocuments:
    async def test_configured_team_ids(self):
        c = make_connector({"team_ids": ["t1", "t2"]})
        c._fetch_team_issues = AsyncMock(side_effect=[[{"id": "a"}], [{"id": "b"}, {"id": "c"}]])
        c._list_teams = AsyncMock()
        since = datetime(2024, 1, 1)
        docs = await c.fetch_documents(since=since, limit=2)
        assert [d["id"] for d in docs] == ["a", "b"]
        assert [call.args for call in c._fetch_team_issues.await_args_list] == [("t1", since), ("t2", since)]
        c._list_teams.assert_not_awaited()

    async def test_all_teams(self):
        c = make_connector()
        c._list_teams = AsyncMock(return_value=[{"id": "t1"}, {"id": "t2"}])
        c._fetch_team_issues = AsyncMock(side_effect=[[{"id": "a"}], [{"id": "b"}]])
        docs = await c.fetch_documents()
        assert [d["id"] for d in docs] == ["a", "b"]

    async def test_document_count(self):
        c = make_connector()
        c._list_teams = AsyncMock(return_value=[{"id": "t1"}, {"id": "t2"}])
        c._fetch_team_issues = AsyncMock(side_effect=[[{"id": "a"}], [{"id": "b"}, {"id": "c"}]])
        assert await c.get_document_count() == 3
