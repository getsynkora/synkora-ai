"""Unit tests for the ClickUp data source connector (httpx fully faked)."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import src.services.data_sources.clickup_connector as mod
from src.services.data_sources.clickup_connector import ClickUpConnector, _ms_to_iso

BASE = "https://api.clickup.com/api/v2"


def _resp(payload=None, error=None):
    resp = MagicMock()
    resp.json.return_value = payload or {}
    resp.raise_for_status.side_effect = error
    return resp


class FakeHttp:
    """Replaces httpx.AsyncClient; routes GETs through `handler(url, params)` and records calls."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.client_kwargs = []

    def __call__(self, **kwargs):
        self.client_kwargs.append(kwargs)
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None):
        self.calls.append((url, dict(params) if params else None))
        result = self.handler(url, params)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def fake_http(monkeypatch):
    def install(handler):
        fake = FakeHttp(handler)
        monkeypatch.setattr(httpx, "AsyncClient", fake)
        return fake

    return install


def _connector(config=None, access_token=None):
    ds = MagicMock()
    ds.config = {"team_id": "team1", **(config or {})}
    ds.access_token_encrypted = access_token
    connector = ClickUpConnector(ds, AsyncMock())
    connector._token = "tok"
    return connector


class TestAuth:
    def test_required_fields(self):
        assert _connector().get_required_config_fields() == ["team_id"]

    async def test_token_prefers_oauth_access_token(self):
        connector = _connector(access_token="enc-oauth")
        with patch.object(mod, "decrypt_value", return_value="oauth-plain") as decrypt:
            assert await connector._get_token() == "oauth-plain"
        decrypt.assert_called_once_with("enc-oauth")

    async def test_plain_api_token_is_used_as_is(self):
        connector = _connector({"api_token": "pk_123"})
        with patch.object(mod, "decrypt_value") as decrypt:
            assert await connector._get_token() == "pk_123"
        decrypt.assert_not_called()

    async def test_fernet_api_token_is_decrypted(self):
        connector = _connector({"api_token_encrypted": "gAAAAAabc"})
        with patch.object(mod, "decrypt_value", return_value="pk_plain") as decrypt:
            assert await connector._get_token() == "pk_plain"
        decrypt.assert_called_once_with("gAAAAAabc")

    async def test_no_auth_raises(self):
        with pytest.raises(ValueError, match="No ClickUp auth configured"):
            await _connector()._get_token()

    def test_headers_carry_token(self):
        assert _connector()._headers() == {"Authorization": "tok", "Content-Type": "application/json"}


class TestConnect:
    async def test_connect_success(self, fake_http):
        http = fake_http(lambda url, params: _resp({"user": {"username": "ann"}}))
        connector = _connector({"api_token": "pk_1"})

        assert await connector.connect() is True
        assert connector._token == "pk_1"
        assert http.calls == [(f"{BASE}/user", None)]
        assert http.client_kwargs[0]["headers"]["Authorization"] == "pk_1"

    async def test_connect_http_error_returns_false(self, fake_http):
        fake_http(lambda url, params: _resp(error=RuntimeError("401")))
        assert await _connector({"api_token": "pk_1"}).connect() is False

    async def test_connect_without_credentials_returns_false(self, fake_http):
        http = fake_http(lambda url, params: _resp())
        assert await _connector().connect() is False
        assert http.calls == []

    async def test_disconnect_clears_token(self):
        connector = _connector()
        await connector.disconnect()
        assert connector._token == ""

    async def test_test_connection_success(self, fake_http):
        fake_http(lambda url, params: _resp({"user": {"username": "ann", "email": "ann@example.com"}}))
        connector = _connector({"api_token": "pk_1"})

        result = await connector.test_connection()

        assert result == {
            "success": True,
            "message": "Connection successful",
            "details": {"username": "ann", "email": "ann@example.com"},
        }
        assert connector._token == ""

    async def test_test_connection_when_connect_fails(self):
        connector = _connector()
        connector.connect = AsyncMock(return_value=False)
        assert await connector.test_connection() == {"success": False, "message": "Failed to connect", "details": {}}

    async def test_test_connection_exception(self):
        connector = _connector()
        connector.connect = AsyncMock(side_effect=RuntimeError("kaboom"))
        assert await connector.test_connection() == {"success": False, "message": "kaboom", "details": {}}


class TestListDiscovery:
    async def test_explicit_list_ids_short_circuit(self, fake_http):
        http = fake_http(lambda url, params: _resp())
        connector = _connector({"list_ids": ["l1", "l2"], "space_ids": ["s1"]})
        assert await connector._get_all_lists() == [{"id": "l1"}, {"id": "l2"}]
        assert http.calls == []

    async def test_team_spaces_lists_and_folder_lists(self, fake_http):
        def handler(url, params):
            if url == f"{BASE}/team/team1/space":
                return _resp({"spaces": [{"id": "s1"}]})
            if url == f"{BASE}/space/s1/list":
                return _resp({"lists": [{"id": "l1"}]})
            if url == f"{BASE}/space/s1/folder":
                return _resp({"folders": [{"lists": [{"id": "l2"}, {"id": "l3"}]}, {}]})
            raise AssertionError(url)

        http = fake_http(handler)
        lists = await _connector()._get_all_lists()

        assert [lst["id"] for lst in lists] == ["l1", "l2", "l3"]
        assert all(params == {"archived": False} for _, params in http.calls)

    async def test_configured_space_ids_skip_team_lookup(self, fake_http):
        http = fake_http(lambda url, params: _resp({"lists": [{"id": "x"}], "folders": []}))
        lists = await _connector({"space_ids": ["s9"]})._get_all_lists()
        assert lists == [{"id": "x"}]
        assert [url for url, _ in http.calls] == [f"{BASE}/space/s9/list", f"{BASE}/space/s9/folder"]

    async def test_space_lookup_failure_returns_empty(self, fake_http):
        fake_http(lambda url, params: RuntimeError("net"))
        assert await _connector()._get_space_ids("team1") == []

    async def test_lists_in_space_failure_returns_empty(self, fake_http):
        fake_http(lambda url, params: _resp(error=RuntimeError("500")))
        assert await _connector()._get_lists_in_space("s1") == []


class TestTasks:
    async def test_pagination_and_since_filter(self, fake_http):
        pages = {0: [{"id": "t1"}, {"id": "t2"}], 1: [{"id": "t3"}]}
        http = fake_http(lambda url, params: _resp({"tasks": pages[params["page"]]}))
        since = datetime(2024, 1, 1, tzinfo=UTC)

        tasks = await _connector({"max_per_page": 2})._fetch_list_tasks("l1", since, include_subtasks=False)

        assert [t["id"] for t in tasks] == ["t1", "t2", "t3"]
        assert [params["page"] for _, params in http.calls] == [0, 1]
        first_params = http.calls[0][1]
        assert first_params["subtasks"] == "false"
        assert first_params["date_updated_gt"] == int(since.timestamp() * 1000)
        assert http.calls[0][0] == f"{BASE}/list/l1/task"

    async def test_fetch_error_stops_and_returns_collected(self, fake_http):
        fake_http(lambda url, params: RuntimeError("timeout"))
        assert await _connector()._fetch_list_tasks("l1", None, True) == []

    async def test_comments_skip_blank_and_map_fields(self, fake_http):
        comments = [
            {"id": 1, "comment_text": "LGTM", "user": {"username": "bob", "email": "b@x.io"}, "date": "1700000000000"},
            {"id": 2, "comment_text": "   "},
            {"id": 3, "comment_text": None},
        ]
        http = fake_http(lambda url, params: _resp({"comments": comments}))

        docs = await _connector()._fetch_task_comments("t1")

        assert http.calls == [(f"{BASE}/task/t1/comment", None)]
        assert len(docs) == 1
        doc = docs[0]
        assert doc["id"] == "clickup_comment_1"
        assert doc["external_id"] == "1"
        assert doc["content"] == "LGTM"
        assert doc["metadata"] == {
            "source": "clickup",
            "type": "comment",
            "task_id": "t1",
            "author": "bob",
            "author_email": "b@x.io",
        }
        assert doc["source_created_at"] == datetime.fromtimestamp(1700000000, tz=UTC).isoformat()

    async def test_comments_error_returns_empty(self, fake_http):
        fake_http(lambda url, params: _resp(error=RuntimeError("403")))
        assert await _connector()._fetch_task_comments("t1") == []

    def test_task_to_document_full(self):
        task = {
            "id": "t1",
            "name": "Fix bug",
            "description": "Details here",
            "url": "https://app.clickup.com/t/t1",
            "status": {"status": "open"},
            "priority": {"priority": "high"},
            "list": {"name": "Sprint"},
            "space": {"name": "Eng"},
            "assignees": [{"username": "ann"}, {}],
            "tags": [{"name": "bug"}],
            "creator": {"username": "bob"},
            "date_created": 1700000000000,
            "date_updated": "bad",
        }
        doc = _connector()._task_to_document(task)

        assert doc["id"] == "clickup_task_t1"
        assert doc["title"] == "Fix bug"
        assert doc["content"] == "Fix bug\n\nDetails here"
        assert doc["external_url"] == "https://app.clickup.com/t/t1"
        assert doc["metadata"]["status"] == "open"
        assert doc["metadata"]["priority"] == "high"
        assert doc["metadata"]["list"] == "Sprint"
        assert doc["metadata"]["space"] == "Eng"
        assert doc["metadata"]["assignees"] == ["ann", ""]
        assert doc["metadata"]["tags"] == ["bug"]
        assert doc["metadata"]["creator"] == "bob"
        assert doc["source_created_at"] == datetime.fromtimestamp(1700000000, tz=UTC).isoformat()
        assert doc["source_updated_at"] is None

    def test_task_to_document_minimal(self):
        doc = _connector()._task_to_document({"id": "t2", "name": "Only name", "description": None})
        assert doc["content"] == "Only name"
        assert doc["metadata"]["status"] is None
        assert doc["metadata"]["assignees"] == []
        assert doc["source_created_at"] is None


class TestFetchDocuments:
    async def test_tasks_and_comments_are_collected(self):
        connector = _connector()
        connector._get_all_lists = AsyncMock(return_value=[{"id": "l1"}, {"id": "l2"}])
        connector._fetch_list_tasks = AsyncMock(side_effect=[[{"id": "t1", "name": "A"}], [{"id": "t2", "name": "B"}]])
        connector._fetch_task_comments = AsyncMock(side_effect=[[{"id": "clickup_comment_1"}], []])
        since = datetime(2024, 5, 1, tzinfo=UTC)

        docs = await connector.fetch_documents(since=since)

        assert [d["id"] for d in docs] == ["clickup_task_t1", "clickup_comment_1", "clickup_task_t2"]
        connector._fetch_list_tasks.assert_any_await("l1", since, True)

    async def test_comments_disabled_and_limit_applied(self):
        connector = _connector({"include_comments": False, "include_subtasks": False})
        connector._get_all_lists = AsyncMock(return_value=[{"id": "l1"}])
        connector._fetch_list_tasks = AsyncMock(return_value=[{"id": f"t{i}", "name": "x"} for i in range(5)])
        connector._fetch_task_comments = AsyncMock()

        docs = await connector.fetch_documents(limit=2)

        assert [d["id"] for d in docs] == ["clickup_task_t0", "clickup_task_t1"]
        connector._fetch_task_comments.assert_not_awaited()
        connector._fetch_list_tasks.assert_awaited_once_with("l1", None, False)

    async def test_document_count_samples_lists_and_ignores_failures(self, fake_http):
        def handler(url, params):
            if url.endswith("/list/bad/task"):
                return RuntimeError("boom")
            return _resp({"tasks": [{}, {}]})

        http = fake_http(handler)
        connector = _connector({"list_ids": ["a", "bad", "b"]})

        assert await connector.get_document_count() == 4
        assert http.calls[0] == (f"{BASE}/list/a/task", {"subtasks": "true", "page": 0})


class TestMsToIso:
    def test_none(self):
        assert _ms_to_iso(None) is None

    def test_string_millis(self):
        assert _ms_to_iso("0") == "1970-01-01T00:00:00+00:00"

    def test_garbage(self):
        assert _ms_to_iso("not-a-number") is None
