"""Coverage tests for the Notion data source connector."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.services.data_sources import notion_connector as mod
from src.services.data_sources.notion_connector import NotionConnector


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

    def _next(self, method, url, kwargs):
        # Snapshot JSON bodies: the connector mutates and reuses the same dict across pages.
        snapshot = {k: (dict(v) if isinstance(v, dict) else v) for k, v in kwargs.items()}
        self.calls.append((method, url, snapshot))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def get(self, url, **kwargs):
        return self._next("GET", url, kwargs)

    async def post(self, url, **kwargs):
        return self._next("POST", url, kwargs)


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
    ds = SimpleNamespace(config=config if config is not None else {}, access_token_encrypted=token, name="notion")
    return NotionConnector(ds, AsyncMock())


def title_page(page_id, title, **extra):
    return {"id": page_id, "properties": {"Name": {"type": "title", "title": [{"plain_text": title}]}}, **extra}


class TestTokenAndConnection:
    def test_required_fields_and_headers(self):
        c = make_connector()
        c._token = "secret"
        assert c.get_required_config_fields() == []
        assert c._headers() == {
            "Authorization": "Bearer secret",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json",
        }

    async def test_token_sources(self):
        assert await make_connector(token="enc")._get_token() == "dec:enc"
        assert await make_connector({"internal_token_encrypted": "gAAAAAq"})._get_token() == "dec:gAAAAAq"
        assert await make_connector({"internal_token": "secret_plain"})._get_token() == "secret_plain"

    async def test_token_missing(self):
        with pytest.raises(ValueError, match="No Notion token configured"):
            await make_connector()._get_token()

    async def test_connect_success(self, use_client):
        client = use_client(FakeResponse({"name": "Bot"}))
        c = make_connector(token="enc")
        assert await c.connect() is True
        assert c._token == "dec:enc"
        assert client.calls[0][1] == "https://api.notion.com/v1/users/me"
        assert client.init_kwargs[0]["headers"]["Authorization"] == "Bearer dec:enc"

    async def test_connect_failure(self, use_client):
        use_client(FakeResponse(status_code=401))
        assert await make_connector(token="enc").connect() is False

    async def test_disconnect(self):
        c = make_connector()
        c._token = "x"
        await c.disconnect()
        assert c._token == ""

    async def test_test_connection_success(self, use_client):
        use_client(FakeResponse({"name": "Bot"}), FakeResponse({"name": "Bot", "type": "bot"}))
        c = make_connector(token="enc")
        assert await c.test_connection() == {
            "success": True,
            "message": "Connection successful",
            "details": {"user": "Bot", "type": "bot"},
        }
        assert c._token == ""

    async def test_test_connection_not_connected(self):
        assert await make_connector().test_connection() == {
            "success": False,
            "message": "Failed to connect",
            "details": {},
        }

    async def test_test_connection_exception(self, use_client):
        use_client(FakeResponse({"name": "Bot"}), RuntimeError("users down"))
        result = await make_connector(token="enc").test_connection()
        assert result == {"success": False, "message": "users down", "details": {}}


class TestSearchAndPages:
    async def test_search_paginates_and_filters_by_since(self, use_client):
        client = use_client(
            FakeResponse(
                {
                    "results": [
                        {"id": "old", "last_edited_time": "2023-01-01T00:00:00"},
                        {"id": "new", "last_edited_time": "2024-06-01T00:00:00"},
                    ],
                    "has_more": True,
                    "next_cursor": "c1",
                }
            ),
            FakeResponse({"results": [{"id": "undated"}], "has_more": False}),
        )
        pages = await make_connector({"max_page_size": 2})._search_all_pages(datetime(2024, 1, 1))
        assert [p["id"] for p in pages] == ["new", "undated"]
        assert client.calls[0][2]["json"] == {"filter": {"value": "page", "property": "object"}, "page_size": 2}
        assert client.calls[1][2]["json"]["start_cursor"] == "c1"

    async def test_search_failure_returns_partial(self, use_client):
        use_client(FakeResponse(status_code=500))
        assert await make_connector()._search_all_pages(None) == []

    async def test_document_count(self):
        c = make_connector()
        c._search_all_pages = AsyncMock(return_value=[{"id": "a"}, {"id": "b"}])
        assert await c.get_document_count() == 2

    async def test_get_page(self, use_client):
        client = use_client(FakeResponse({"id": "p1"}))
        assert await make_connector()._get_page("p1") == {"id": "p1"}
        assert client.calls[0][1] == "https://api.notion.com/v1/pages/p1"

    async def test_get_page_failure(self, use_client):
        use_client(FakeResponse(status_code=404))
        assert await make_connector()._get_page("p1") is None

    async def test_get_page_content_paginates(self, use_client):
        client = use_client(
            FakeResponse(
                {
                    "results": [
                        {
                            "type": "paragraph",
                            "paragraph": {"rich_text": [{"plain_text": "Hello "}, {"plain_text": "world"}]},
                        },
                        {"type": "divider", "divider": {}},
                    ],
                    "has_more": True,
                    "next_cursor": "c2",
                }
            ),
            FakeResponse({"results": [{"type": "code", "code": {"text": [{"plain_text": "x = 1"}]}}]}),
        )
        content = await make_connector()._get_page_content("p1")
        assert content == "Hello world\nx = 1"
        assert client.calls[0][2]["params"] == {"page_size": 100}
        assert client.calls[1][2]["params"] == {"page_size": 100, "start_cursor": "c2"}

    async def test_get_page_content_error(self, use_client):
        use_client(RuntimeError("net"))
        assert await make_connector()._get_page_content("p1") == ""

    def test_extract_block_text(self):
        c = make_connector()
        assert c._extract_block_text({}) == ""
        assert c._extract_block_text({"type": "heading_1", "heading_1": {"rich_text": [{"plain_text": "H"}]}}) == "H"


class TestPageToDocument:
    async def test_with_children(self):
        c = make_connector()
        c._get_page_content = AsyncMock(return_value="Body text")
        page = title_page("p1", "Roadmap", url="https://notion.so/p1", archived=True, created_time="t0")
        page["properties"]["Status"] = {"type": "select"}
        doc = await c._page_to_document(page, include_children=True)
        assert doc["id"] == "notion_page_p1"
        assert doc["title"] == "Roadmap"
        assert doc["content"] == "Roadmap\n\nBody text"
        assert doc["external_url"] == "https://notion.so/p1"
        assert doc["metadata"] == {"source": "notion", "type": "page", "page_id": "p1", "archived": True}
        assert doc["source_created_at"] == "t0"

    async def test_without_children(self):
        c = make_connector()
        c._get_page_content = AsyncMock()
        doc = await c._page_to_document(title_page("p1", "Title only"), include_children=False)
        assert doc["content"] == "Title only"
        c._get_page_content.assert_not_awaited()

    async def test_untitled_with_body_uses_page_id(self):
        c = make_connector()
        c._get_page_content = AsyncMock(return_value="Body")
        doc = await c._page_to_document({"id": "p2", "properties": None}, include_children=True)
        assert doc["title"] == "p2"
        assert doc["content"] == "Body"

    async def test_empty_page_returns_none(self):
        c = make_connector()
        c._get_page_content = AsyncMock(return_value="")
        assert await c._page_to_document({"id": "p3"}, include_children=True) is None


class TestQueryDatabase:
    async def test_paginates_and_tags_rows(self, use_client):
        client = use_client(
            FakeResponse({"results": [{"id": "r1"}, {"id": "empty"}], "has_more": True, "next_cursor": "c1"}),
            FakeResponse({"results": [{"id": "r2"}]}),
        )
        c = make_connector()

        async def to_doc(page, include_children):
            if page["id"] == "empty":
                return None
            return {"id": page["id"], "metadata": {"type": "page"}}

        c._page_to_document = to_doc
        rows = await c._query_database("db1", datetime(2024, 1, 1))
        assert [r["id"] for r in rows] == ["r1", "r2"]
        assert rows[0]["metadata"] == {"type": "database_row", "database_id": "db1"}
        assert client.calls[0][1] == "https://api.notion.com/v1/databases/db1/query"
        assert client.calls[0][2]["json"]["filter"] == {
            "timestamp": "last_edited_time",
            "last_edited_time": {"on_or_after": "2024-01-01T00:00:00"},
        }
        assert client.calls[1][2]["json"]["start_cursor"] == "c1"

    async def test_failure(self, use_client):
        client = use_client(FakeResponse(status_code=400))
        assert await make_connector()._query_database("db1", None) == []
        assert "filter" not in client.calls[0][2]["json"]


class TestFetchDocuments:
    async def test_databases_and_specific_pages(self):
        c = make_connector({"database_ids": ["db1"], "page_ids": ["p1", "missing", "blank"], "include_children": False})
        c._query_database = AsyncMock(return_value=[{"id": "row"}])
        c._get_page = AsyncMock(side_effect=[{"id": "p1"}, None, {"id": "blank"}])
        c._page_to_document = AsyncMock(side_effect=[{"id": "doc-p1"}, None])
        c._search_all_pages = AsyncMock()
        docs = await c.fetch_documents()
        assert [d["id"] for d in docs] == ["row", "doc-p1"]
        c._search_all_pages.assert_not_awaited()
        c._page_to_document.assert_any_await({"id": "p1"}, False)
        assert c._page_to_document.await_count == 2

    async def test_search_with_limit(self):
        c = make_connector()
        c._search_all_pages = AsyncMock(return_value=[{"id": "a"}, {"id": "b"}, {"id": "c"}])
        c._page_to_document = AsyncMock(side_effect=[{"id": "da"}, {"id": "db"}, {"id": "dc"}])
        docs = await c.fetch_documents(limit=2)
        assert [d["id"] for d in docs] == ["da", "db"]
        assert c._page_to_document.await_count == 2
        c._page_to_document.assert_any_await({"id": "a"}, True)
