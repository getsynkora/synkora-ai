"""Additional unit tests for GoogleDriveConnector (error paths, pagination, content decoding)."""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.data_source import DataSource
from src.services.data_sources.google_drive_connector import GoogleDriveConnector

DOWNLOADER = "googleapiclient.http.MediaIoBaseDownload"


def _file(file_id="f1", name="Notes", mime="text/plain", **extra):
    return {"id": file_id, "name": name, "mimeType": mime, **extra}


@pytest.fixture
def connector():
    ds = MagicMock(spec=DataSource)
    ds.id = 7
    provider = MagicMock(client_id="client-id", client_secret="client-secret")
    return GoogleDriveConnector(ds, AsyncMock(spec=AsyncSession), provider)


@pytest.fixture
def service(connector):
    connector.service = MagicMock()
    return connector.service


@pytest.fixture
def needs_connect(connector):
    """Connector whose connect() installs a fresh mocked Drive service."""
    installed = MagicMock()

    async def _connect():
        connector.service = installed
        return True

    connector.connect = AsyncMock(side_effect=_connect)
    return installed


def _download(content: bytes):
    """Patch MediaIoBaseDownload so that it writes `content` into the buffer it is given."""

    def factory(fh, _request):
        fh.write(content)
        downloader = MagicMock()
        downloader.next_chunk.return_value = (None, True)
        return downloader

    return patch(DOWNLOADER, side_effect=factory)


class TestConnection:
    async def test_disconnect(self, connector, service):
        await connector.disconnect()
        assert connector.service is None

    async def test_test_connection_connects_and_reports_user(self, connector, needs_connect):
        needs_connect.about.return_value.get.return_value.execute.return_value = {
            "user": {"emailAddress": "ada@example.com", "displayName": "Ada"},
            "storageQuota": {"usage": "10", "limit": "100"},
        }

        result = await connector.test_connection()

        connector.connect.assert_awaited_once()
        needs_connect.about.return_value.get.assert_called_once_with(fields="user,storageQuota")
        assert result == {
            "success": True,
            "message": "Successfully connected as ada@example.com",
            "details": {"email": "ada@example.com", "name": "Ada", "quota_used": "10", "quota_limit": "100"},
        }

    async def test_test_connection_failure(self, connector):
        connector.connect = AsyncMock(side_effect=ValueError("No OAuth token found for Google Drive"))

        result = await connector.test_connection()

        assert result == {
            "success": False,
            "message": "Connection failed: No OAuth token found for Google Drive",
            "details": {"error": "No OAuth token found for Google Drive"},
        }

    async def test_validate_connection_connects_first(self, connector, needs_connect):
        needs_connect.about.return_value.get.return_value.execute.return_value = {"user": {"emailAddress": "a@b.c"}}
        assert await connector.validate_connection() is True
        connector.connect.assert_awaited_once()

    def test_required_config_fields(self, connector):
        assert connector.get_required_config_fields() == ["oauth_token_id"]


class TestFetchDocuments:
    async def test_connects_and_filters_by_since(self, connector, needs_connect):
        files = needs_connect.files.return_value
        files.list.return_value.execute.return_value = {"files": []}

        assert await connector.fetch_documents(since=datetime(2025, 3, 10, 8, 30)) == []

        connector.connect.assert_awaited_once()
        query = files.list.call_args.kwargs["q"]
        assert "modifiedTime > '2025-03-10T08:30:00'" in query
        assert query.endswith("trashed = false")
        assert files.list.call_args.kwargs["pageSize"] == 100

    async def test_skips_empty_and_broken_files_and_paginates(self, connector, service):
        files = service.files.return_value
        files.list.return_value.execute.side_effect = [
            {"files": [_file("empty"), {"id": "broken", "mimeType": "text/plain"}], "nextPageToken": "p2"},
            {"files": [_file("ok", owners=[{"displayName": "Ada", "emailAddress": "ada@x.com"}], size="12")]},
        ]
        connector._extract_file_content = AsyncMock(side_effect=["", "broken text", "real text"])

        docs = await connector.fetch_documents()

        assert len(docs) == 1
        assert docs[0]["id"] == "ok"
        assert docs[0]["text"] == "real text"
        assert docs[0]["metadata"]["author"] == "Ada"
        assert docs[0]["metadata"]["author_email"] == "ada@x.com"
        assert docs[0]["metadata"]["size"] == "12"
        assert files.list.call_args_list[1].kwargs["pageToken"] == "p2"

    async def test_limit_stops_early(self, connector, service):
        files = service.files.return_value
        files.list.return_value.execute.return_value = {
            "files": [_file("a"), _file("b"), _file("c")],
            "nextPageToken": "more",
        }
        connector._extract_file_content = AsyncMock(return_value="text")

        docs = await connector.fetch_documents(limit=2)

        assert [d["id"] for d in docs] == ["a", "b"]
        assert docs[0]["metadata"]["author"] == "Unknown"
        assert docs[0]["metadata"]["author_email"] == "unknown"
        files.list.assert_called_once()
        assert files.list.call_args.kwargs["pageSize"] == 2

    async def test_api_failure_propagates(self, connector, service):
        service.files.return_value.list.return_value.execute.side_effect = RuntimeError("quota exceeded")
        with pytest.raises(RuntimeError, match="quota exceeded"):
            await connector.fetch_documents()


class TestExtractFileContent:
    async def test_unsupported_workspace_type(self, connector, service):
        content = await connector._extract_file_content(_file(mime="application/vnd.google-apps.form"))
        assert content == ""
        service.files.return_value.export_media.assert_not_called()

    async def test_spreadsheet_exported_as_csv(self, connector, service):
        with _download(b"a,b\n1,2\n"):
            content = await connector._extract_file_content(_file(mime="application/vnd.google-apps.spreadsheet"))

        assert content == "a,b\n1,2"
        service.files.return_value.export_media.assert_called_once_with(fileId="f1", mimeType="text/csv")

    async def test_plain_and_other_types_are_decoded(self, connector, service):
        with _download(b"  hello \xff world  "):
            assert await connector._extract_file_content(_file(mime="text/markdown")) == "hello  world"
        with _download(b'{"k": 1}\n'):
            assert await connector._extract_file_content(_file(mime="application/json")) == '{"k": 1}'
        service.files.return_value.get_media.assert_called_with(fileId="f1")

    async def test_download_failure_returns_empty(self, connector, service):
        service.files.return_value.get_media.side_effect = RuntimeError("404")
        assert await connector._extract_file_content(_file()) == ""


class TestCountAndSearch:
    async def test_document_count_connects_first(self, connector, needs_connect):
        needs_connect.files.return_value.list.return_value.execute.return_value = {"files": [{"id": "1"}]}
        assert await connector.get_document_count() == 1
        connector.connect.assert_awaited_once()

    async def test_document_count_failure(self, connector, service):
        service.files.return_value.list.return_value.execute.side_effect = RuntimeError("boom")
        assert await connector.get_document_count() == 0

    async def test_search_escapes_query_and_skips_bad_results(self, connector, needs_connect):
        files = needs_connect.files.return_value
        files.list.return_value.execute.return_value = {
            "files": [_file("empty"), {"id": "broken", "mimeType": "text/plain"}, _file("hit", name="Plan")]
        }
        connector._extract_file_content = AsyncMock(side_effect=["", "text", "the plan"])

        docs = await connector.search_documents("it's a\\b", limit=5)

        connector.connect.assert_awaited_once()
        assert files.list.call_args.kwargs["q"].endswith("fullText contains 'it\\'s a\\\\b'")
        assert files.list.call_args.kwargs["pageSize"] == 5
        assert len(docs) == 1
        assert docs[0]["id"] == "hit"
        assert docs[0]["text"] == "the plan"
        assert docs[0]["metadata"]["title"] == "Plan"
        assert docs[0]["metadata"]["author"] == "Unknown"

    async def test_search_failure_returns_empty(self, connector, service):
        service.files.return_value.list.return_value.execute.side_effect = RuntimeError("boom")
        assert await connector.search_documents("anything") == []
