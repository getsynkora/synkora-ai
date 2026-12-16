"""Unit tests for the Confluence data source connector (httpx fully faked)."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import src.services.data_sources.confluence_connector as mod
from src.services.data_sources.confluence_connector import ConfluenceConnector, _strip_confluence_markup

BASE = "https://acme.atlassian.net/wiki"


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


def _connector(config=None, access_token=None, bearer="tok"):
    ds = MagicMock()
    ds.config = {"base_url": BASE + "/", **(config or {})}
    ds.access_token_encrypted = access_token
    connector = ConfluenceConnector(ds, AsyncMock())
    connector._bearer = bearer
    return connector


class TestConfig:
    def test_required_fields_and_defaults(self):
        connector = _connector()
        assert connector.get_required_config_fields() == ["base_url"]
        assert connector._base_url() == BASE
        assert connector._is_cloud() is True
        assert _connector({"is_cloud": False})._is_cloud() is False


class TestCredentials:
    async def test_oauth_token_has_priority(self):
        connector = _connector({"pat": "pat-1"}, access_token="enc", bearer=None)
        with patch.object(mod, "decrypt_value", return_value="oauth") as decrypt:
            await connector._resolve_credentials()
        decrypt.assert_called_once_with("enc")
        assert connector._bearer == "oauth"
        assert connector._auth is None

    async def test_plain_pat(self):
        connector = _connector({"pat": "pat-1"}, bearer=None)
        await connector._resolve_credentials()
        assert connector._bearer == "pat-1"

    async def test_encrypted_pat_is_decrypted(self):
        connector = _connector({"pat_encrypted": "gAAAAAxyz"}, bearer=None)
        with patch.object(mod, "decrypt_value", return_value="pat-plain"):
            await connector._resolve_credentials()
        assert connector._bearer == "pat-plain"

    async def test_email_and_api_token(self):
        connector = _connector({"api_token": "api-1", "email": "a@acme.io"}, bearer=None)
        await connector._resolve_credentials()
        assert connector._auth == ("a@acme.io", "api-1")
        assert connector._bearer is None

    async def test_encrypted_api_token(self):
        connector = _connector({"api_token_encrypted": "gAAAAAq", "email": "a@acme.io"}, bearer=None)
        with patch.object(mod, "decrypt_value", return_value="api-plain"):
            await connector._resolve_credentials()
        assert connector._auth == ("a@acme.io", "api-plain")

    async def test_api_token_without_email_is_rejected(self):
        connector = _connector({"api_token": "api-1"}, bearer=None)
        with pytest.raises(ValueError, match="No Confluence credentials configured"):
            await connector._resolve_credentials()


class TestBuildClient:
    async def test_bearer_client(self, fake_http):
        http = fake_http(lambda url, params: _resp())
        await _connector()._build_client()
        assert http.client_kwargs[0]["headers"]["Authorization"] == "Bearer tok"

    async def test_basic_auth_client(self, fake_http):
        http = fake_http(lambda url, params: _resp())
        connector = _connector(bearer=None)
        connector._auth = ("a@acme.io", "api-1")
        await connector._build_client()
        assert http.client_kwargs[0]["auth"] == ("a@acme.io", "api-1")
        assert "Authorization" not in http.client_kwargs[0]["headers"]

    async def test_no_credentials_raises(self):
        with pytest.raises(ValueError, match="No Confluence credentials configured"):
            await _connector(bearer=None)._build_client()


class TestConnect:
    async def test_connect_success(self, fake_http):
        http = fake_http(lambda url, params: _resp())
        connector = _connector({"pat": "pat-1"}, bearer=None)
        assert await connector.connect() is True
        assert http.calls == [(f"{BASE}/rest/api/space", {"limit": 1})]

    async def test_connect_http_error(self, fake_http):
        fake_http(lambda url, params: _resp(error=RuntimeError("401")))
        assert await _connector({"pat": "pat-1"}, bearer=None).connect() is False

    async def test_connect_without_credentials(self):
        assert await _connector(bearer=None).connect() is False

    async def test_disconnect_clears_credentials(self):
        connector = _connector()
        connector._auth = ("a", "b")
        await connector.disconnect()
        assert connector._bearer is None
        assert connector._auth is None

    async def test_test_connection_lists_space_keys(self, fake_http):
        http = fake_http(lambda url, params: _resp({"results": [{"key": "ENG"}, {"key": "OPS"}]}))
        connector = _connector({"pat": "pat-1"}, bearer=None)

        result = await connector.test_connection()

        assert result == {"success": True, "message": "Connection successful", "details": {"spaces": ["ENG", "OPS"]}}
        assert http.calls[-1] == (f"{BASE}/rest/api/space", {"limit": 5})
        assert connector._bearer is None

    async def test_test_connection_connect_fails(self):
        connector = _connector()
        connector.connect = AsyncMock(return_value=False)
        assert await connector.test_connection() == {"success": False, "message": "Failed to connect", "details": {}}

    async def test_test_connection_exception(self):
        connector = _connector()
        connector.connect = AsyncMock(side_effect=RuntimeError("kaboom"))
        assert await connector.test_connection() == {"success": False, "message": "kaboom", "details": {}}


class TestSpacesAndSearch:
    async def test_list_spaces_paginates_until_short_page(self, fake_http):
        pages = {
            0: {"results": [{"key": "A"}, {"key": "B"}], "size": 2},
            2: {"results": [{"key": "C"}], "size": 1},
        }
        http = fake_http(lambda url, params: _resp(pages[params["start"]]))

        spaces = await _connector({"max_page_size": 2})._list_spaces()

        assert [s["key"] for s in spaces] == ["A", "B", "C"]
        assert [p["start"] for _, p in http.calls] == [0, 2]
        assert http.calls[0][1]["type"] == "global"

    async def test_search_builds_cql_and_paginates(self, fake_http):
        pages = {0: [{"id": "1"}, {"id": "2"}], 2: []}
        http = fake_http(lambda url, params: _resp({"results": pages[params["start"]]}))
        since = datetime(2024, 3, 4, 5, 6, tzinfo=UTC)

        results = await _connector({"max_page_size": 2})._search_space_content("ENG", "page", since)

        assert [r["id"] for r in results] == ["1", "2"]
        url, params = http.calls[0]
        assert url == f"{BASE}/rest/api/content/search"
        assert params["cql"] == (
            'type=page AND space="ENG" AND lastModified > "2024-03-04 05:06" ORDER BY lastModified DESC'
        )
        assert params["expand"] == "body.storage,version,ancestors,space"
        assert len(http.calls) == 2

    async def test_search_without_since_and_error_returns_partial(self, fake_http):
        http = fake_http(lambda url, params: _resp(error=RuntimeError("500")))
        assert await _connector()._search_space_content("ENG", "blogpost", None) == []
        assert http.calls[0][1]["cql"] == 'type=blogpost AND space="ENG" ORDER BY lastModified DESC'

    async def test_fetch_space_includes_blogs_and_drops_empty_pages(self):
        connector = _connector()
        connector._search_space_content = AsyncMock(side_effect=[[{"id": "1", "title": "Page"}, {"id": "2"}], []])

        docs = await connector._fetch_space("ENG", None, include_blogs=True)

        assert [d["id"] for d in docs] == ["confluence_page_1"]
        assert [c.args[1] for c in connector._search_space_content.await_args_list] == ["page", "blogpost"]

    async def test_fetch_space_without_blogs(self):
        connector = _connector()
        connector._search_space_content = AsyncMock(return_value=[])
        assert await connector._fetch_space("ENG", None, include_blogs=False) == []
        connector._search_space_content.assert_awaited_once_with("ENG", "page", None)

    async def test_document_count_sums_pages_across_spaces(self):
        connector = _connector()
        connector._list_spaces = AsyncMock(return_value=[{"key": "A"}, {"key": "B"}])
        connector._search_space_content = AsyncMock(side_effect=[[1, 2], [3]])
        assert await connector.get_document_count() == 3


class TestPageToDocument:
    async def test_full_page(self):
        page = {
            "id": "42",
            "title": "Runbook",
            "type": "blogpost",
            "body": {"storage": {"value": "<p>Hello &amp; welcome</p>"}},
            "space": {"key": "ENG", "name": "Engineering"},
            "_links": {"base": "https://x.io/wiki", "webui": "/spaces/ENG/pages/42"},
            "version": {"when": "2024-02-02T00:00:00Z", "number": 7},
            "history": {"createdDate": "2024-01-01T00:00:00Z"},
        }
        doc = await _connector()._page_to_document(page)

        assert doc["id"] == "confluence_blogpost_42"
        assert doc["external_id"] == "42"
        assert doc["title"] == "Runbook"
        assert doc["content"] == "Runbook\n\nHello & welcome"
        assert doc["external_url"] == "https://x.io/wiki/spaces/ENG/pages/42"
        assert doc["metadata"] == {
            "source": "confluence",
            "type": "blogpost",
            "page_id": "42",
            "space_key": "ENG",
            "space_name": "Engineering",
            "version": 7,
        }
        assert doc["source_created_at"] == "2024-01-01T00:00:00Z"
        assert doc["source_updated_at"] == "2024-02-02T00:00:00Z"

    async def test_defaults_for_sparse_page(self):
        doc = await _connector()._page_to_document({"id": "9", "title": "T", "space": {"key": "OPS"}})
        assert doc["content"] == "T"
        assert doc["external_url"] == f"{BASE}/display/OPS/9"
        assert doc["metadata"]["version"] == 1
        assert doc["source_created_at"] is None

    async def test_body_without_title_uses_page_id_as_title(self):
        doc = await _connector()._page_to_document({"id": "9", "body": {"storage": {"value": "<p>text</p>"}}})
        assert doc["title"] == "9"
        assert doc["content"] == "text"

    async def test_empty_page_is_skipped(self):
        assert await _connector()._page_to_document({"id": "9"}) is None


class TestFetchDocuments:
    async def test_configured_space_keys(self):
        connector = _connector({"space_keys": ["A", "B"], "include_blogs": False})
        connector._fetch_space = AsyncMock(side_effect=[[{"id": 1}, {"id": 2}], [{"id": 3}]])
        connector._list_spaces = AsyncMock()

        docs = await connector.fetch_documents(limit=2)

        assert docs == [{"id": 1}, {"id": 2}]
        connector._list_spaces.assert_not_awaited()
        connector._fetch_space.assert_any_await("A", None, False)

    async def test_all_spaces_without_limit(self):
        connector = _connector()
        connector._list_spaces = AsyncMock(return_value=[{"key": "A"}, {"key": "B"}])
        connector._fetch_space = AsyncMock(side_effect=[[{"id": 1}], [{"id": 2}]])
        since = datetime(2024, 1, 1, tzinfo=UTC)

        assert await connector.fetch_documents(since=since) == [{"id": 1}, {"id": 2}]
        connector._fetch_space.assert_any_await("B", since, True)

    async def test_all_spaces_with_limit(self):
        connector = _connector()
        connector._list_spaces = AsyncMock(return_value=[{"key": "A"}])
        connector._fetch_space = AsyncMock(return_value=[{"id": 1}, {"id": 2}, {"id": 3}])
        assert await connector.fetch_documents(limit=2) == [{"id": 1}, {"id": 2}]


class TestStripMarkup:
    def test_strips_scripts_macros_tags_and_entities(self):
        html = (
            "<script>alert(1)</script><style>p{}</style>"
            '<ac:structured-macro ac:name="toc">junk</ac:structured-macro><ac:emoticon />'
            "<h1>Title</h1><p>a &lt;b&gt; &quot;c&quot; &#39;d&#39;&nbsp;e</p>line1<br/>line2"
        )
        assert _strip_confluence_markup(html) == "Title\na <b> \"c\" 'd' e\nline1\nline2"

    def test_collapses_whitespace(self):
        assert _strip_confluence_markup("<p>a</p><p></p><p></p><p></p><p>b    c</p>") == "a\n\nb c"
