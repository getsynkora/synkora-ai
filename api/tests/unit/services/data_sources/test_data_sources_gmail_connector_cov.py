"""Additional unit tests for GmailConnector (error paths, attachments, KB sync, OAuth)."""

import base64
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.data_source import DataSource
from src.services.data_sources.gmail_connector import GmailConnector

MODULE = "src.services.data_sources.gmail_connector"
DECRYPT = "src.services.agents.security.decrypt_value"


class FakeHttpError(Exception):
    """Stand-in for googleapiclient's HttpError (which needs a real HTTP response to build)."""

    reason = "Forbidden"


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


@pytest.fixture(autouse=True)
def http_error():
    with patch(f"{MODULE}.HttpError", FakeHttpError):
        yield


@pytest.fixture
def db():
    return AsyncMock(spec=AsyncSession)


@pytest.fixture
def connector(db):
    ds = MagicMock(spec=DataSource)
    ds.access_token_encrypted = "encrypted_token"
    ds.config = {}
    ds.tenant_id = "tenant-123"
    ds.id = 42
    return GmailConnector(ds, db)


@pytest.fixture
def service(connector):
    connector.service = MagicMock()
    return connector.service


def _raw_message(msg_id="m1", parts=None):
    payload = {"headers": [{"name": "Subject", "value": "Hi"}, {"name": "From", "value": "a@x.com"}]}
    if parts is None:
        payload["body"] = {"data": _b64("plain body")}
    else:
        payload["parts"] = parts
    return {"id": msg_id, "internalDate": "1700000000000", "threadId": "t1", "labelIds": ["INBOX"], "payload": payload}


def _email(msg_id="m1"):
    return {
        "id": msg_id,
        "text": "Body",
        "metadata": {"timestamp": "2025-03-10T12:00:00", "from": "a@x.com", "to": "b@x.com", "subject": "Hi"},
    }


class TestConnect:
    @pytest.mark.parametrize("decrypted", ["", "   "])
    async def test_empty_decrypted_token(self, connector, decrypted):
        with patch(DECRYPT, return_value=decrypted), patch(f"{MODULE}.build") as build:
            assert await connector.connect() is False
        build.assert_not_called()

    async def test_credentials_not_json(self, connector):
        with patch(DECRYPT, return_value="not-json"), patch(f"{MODULE}.build") as build:
            assert await connector.connect() is False
        build.assert_not_called()
        assert connector.service is None

    async def test_unexpected_error(self, connector):
        with patch(DECRYPT, side_effect=RuntimeError("bad key")):
            assert await connector.connect() is False


class TestTestConnection:
    async def test_connects_first_and_reports_failure(self, connector):
        connector.connect = AsyncMock(return_value=False)
        result = await connector.test_connection()
        assert result == {"success": False, "message": "Failed to connect to Gmail", "details": {}}
        connector.connect.assert_awaited_once()

    async def test_http_error(self, connector, service):
        service.users.return_value.getProfile.return_value.execute.side_effect = FakeHttpError("403")
        result = await connector.test_connection()
        assert result["success"] is False
        assert result["message"] == "Gmail API error: Forbidden"

    async def test_unexpected_error(self, connector, service):
        service.users.return_value.getProfile.return_value.execute.side_effect = RuntimeError("timeout")
        result = await connector.test_connection()
        assert result == {"success": False, "message": "Unexpected error: timeout", "details": {"error": "timeout"}}


class TestFetchDocuments:
    async def test_query_built_from_since_and_config(self, connector, service):
        connector.data_source.config = {
            "labels": ["INBOX", "work"],
            "senders": ["a@x.com"],
            "include_spam": True,
            "include_trash": True,
        }
        messages = service.users.return_value.messages.return_value
        messages.list.return_value.execute.return_value = {}

        assert await connector.fetch_documents(since=datetime(2025, 3, 9), limit=900) == []
        messages.list.assert_called_once_with(
            userId="me", q="label:(INBOX OR work) after:2025/03/09 from:(a@x.com)", maxResults=500, pageToken=None
        )

    async def test_paginates_until_no_next_page(self, connector, service):
        messages = service.users.return_value.messages.return_value
        messages.list.return_value.execute.side_effect = [
            {"messages": [{"id": "m1"}], "nextPageToken": "page-2"},
            {"messages": [{"id": "m2"}]},
        ]
        messages.get.return_value.execute.side_effect = [_raw_message("m1"), _raw_message("m2")]

        docs = await connector.fetch_documents(since=datetime(2025, 3, 9))

        assert [d["id"] for d in docs] == ["m1", "m2"]
        assert docs[0]["text"] == "plain body"
        assert docs[0]["metadata"]["thread_id"] == "t1"
        assert docs[0]["metadata"]["labels"] == ["INBOX"]
        assert messages.list.call_args_list[1].kwargs["pageToken"] == "page-2"
        assert messages.list.call_args_list[0].kwargs["q"] == "after:2025/03/09 -in:spam -in:trash"

    async def test_unparseable_messages_are_skipped(self, connector, service):
        messages = service.users.return_value.messages.return_value
        messages.list.return_value.execute.return_value = {"messages": [{"id": "bad"}, {"id": "m2"}]}
        messages.get.return_value.execute.side_effect = [{"id": "bad"}, _raw_message("m2")]

        docs = await connector.fetch_documents()

        assert [d["id"] for d in docs] == ["m2"]

    async def test_http_error_returns_what_was_fetched(self, connector, service):
        service.users.return_value.messages.return_value.list.return_value.execute.side_effect = FakeHttpError("500")
        assert await connector.fetch_documents() == []

    def test_message_body_falls_back_to_html_part(self, connector):
        payload = {
            "parts": [
                {"mimeType": "application/pdf", "body": {}},
                {"mimeType": "text/html", "body": {"data": _b64("<p>html</p>")}},
                {"mimeType": "text/html", "body": {"data": _b64("<p>second</p>")}},
            ]
        }
        assert connector._get_message_body(payload) == "<p>html</p>"

    def test_message_body_prefers_plain_text_and_handles_empty(self, connector):
        payload = {
            "parts": [
                {"mimeType": "text/html", "body": {"data": _b64("<p>html</p>")}},
                {"mimeType": "text/plain", "body": {"data": _b64("plain")}},
            ]
        }
        assert connector._get_message_body(payload) == "plain"
        assert connector._get_message_body({"body": {}}) == ""
        assert connector._get_message_body({"parts": [{"mimeType": "text/plain", "body": {}}]}) == ""


class TestStorage:
    async def test_store_email_rolls_back_on_failure(self, connector, db):
        with patch(f"{MODULE}.S3StorageService") as s3_cls:
            s3_cls.return_value.upload_file.side_effect = RuntimeError("s3 down")
            result = await connector._store_email_to_s3_and_db(_email(), _raw_message())

        assert result is None
        db.rollback.assert_awaited_once()
        db.add.assert_not_called()

    async def test_store_attachment_uploads_and_persists(self, connector, db):
        attachment = {
            "id": "att1",
            "filename": "report.pdf",
            "mimeType": "application/pdf",
            "size": 7,
            "data": b"content",
        }
        with patch(f"{MODULE}.S3StorageService") as s3_cls, patch(f"{MODULE}.Document") as document_cls:
            s3 = s3_cls.return_value
            s3.generate_key.return_value = "tenant-123/gmail/report.pdf"
            s3.upload_file.return_value = {"bucket": "b", "key": "tenant-123/gmail/report.pdf", "url": "s3://b/k"}

            result = await connector._store_attachment_to_s3_and_db(attachment, "m1", "doc-1")

        assert result is document_cls.return_value
        key_kwargs = s3.generate_key.call_args.kwargs
        assert (key_kwargs["tenant_id"], key_kwargs["source_type"], key_kwargs["filename"]) == (
            "tenant-123",
            "GMAIL",
            "report.pdf",
        )
        s3.upload_file.assert_called_once_with(
            file_content=b"content",
            key="tenant-123/gmail/report.pdf",
            content_type="application/pdf",
            metadata={"email_id": "m1", "filename": "report.pdf", "size": "7"},
        )
        created = document_cls.call_args.kwargs
        assert created["external_id"] == "m1_attachment_att1"
        assert created["external_url"] == "https://mail.google.com/mail/u/0/#inbox/m1"
        assert created["s3_key"] == "tenant-123/gmail/report.pdf"
        assert created["file_size"] == 7
        db.add.assert_called_once_with(result)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(result)

    async def test_store_attachment_defaults_filename_and_content_type(self, connector):
        with patch(f"{MODULE}.S3StorageService") as s3_cls, patch(f"{MODULE}.Document"):
            s3_cls.return_value.upload_file.return_value = {"bucket": "b", "key": "k", "url": "u"}
            await connector._store_attachment_to_s3_and_db({"id": "att9", "data": b""}, "m1", "doc-1")

        assert s3_cls.return_value.generate_key.call_args.kwargs["filename"] == "attachment-att9"
        upload = s3_cls.return_value.upload_file.call_args.kwargs
        assert upload["content_type"] == "application/octet-stream"
        assert upload["metadata"]["size"] == "0"

    async def test_store_attachment_rolls_back_on_failure(self, connector, db):
        with patch(f"{MODULE}.S3StorageService", side_effect=RuntimeError("no s3 config")):
            result = await connector._store_attachment_to_s3_and_db({"id": "a", "data": b""}, "m1", "doc-1")

        assert result is None
        db.rollback.assert_awaited_once()


class TestSyncToKnowledgeBase:
    async def test_stores_emails_and_attachments(self, connector, service, db):
        parts = [
            {"mimeType": "text/plain", "body": {"data": _b64("hello")}},
            {"mimeType": "application/pdf", "filename": "report.pdf", "body": {"attachmentId": "att1", "size": 3}},
            {"mimeType": "image/png", "filename": "broken.png", "body": {"attachmentId": "att2"}},
        ]
        messages = service.users.return_value.messages.return_value
        messages.get.return_value.execute.return_value = _raw_message("m1", parts=parts)
        messages.attachments.return_value.get.return_value.execute.return_value = {"data": _b64("pdf")}
        connector.fetch_documents = AsyncMock(return_value=[_email("m1")])
        email_doc, attachment_doc = MagicMock(id="doc-1"), MagicMock()
        connector._store_email_to_s3_and_db = AsyncMock(return_value=email_doc)
        connector._store_attachment_to_s3_and_db = AsyncMock(side_effect=[attachment_doc, None])

        result = await connector.sync_to_knowledge_base("kb-9", limit=5)

        assert result == {
            "success": True,
            "total_fetched": 1,
            "stored": 1,
            "attachments": 1,
            "failed": 0,
            "message": "Synced 1 emails and 1 attachments to knowledge base",
        }
        connector.fetch_documents.assert_awaited_once_with(since=None, limit=5)
        assert email_doc.knowledge_base_id == "kb-9"
        assert attachment_doc.knowledge_base_id == "kb-9"
        first_attachment = connector._store_attachment_to_s3_and_db.await_args_list[0].args
        assert first_attachment == (
            {"id": "att1", "filename": "report.pdf", "mimeType": "application/pdf", "size": 3, "data": b"pdf"},
            "m1",
            "doc-1",
        )
        messages.attachments.return_value.get.assert_any_call(userId="me", messageId="m1", id="att1")
        assert db.commit.await_count == 2

    async def test_counts_failed_emails(self, connector, service):
        messages = service.users.return_value.messages.return_value
        messages.get.return_value.execute.side_effect = [_raw_message("m1"), RuntimeError("gone"), _raw_message("m3")]
        connector.fetch_documents = AsyncMock(return_value=[_email("m1"), _email("m2"), _email("m3")])
        stored = MagicMock()
        connector._store_email_to_s3_and_db = AsyncMock(side_effect=[None, stored])

        result = await connector.sync_to_knowledge_base("kb-9")

        assert (result["stored"], result["failed"], result["attachments"]) == (1, 2, 0)
        assert result["total_fetched"] == 3
        assert stored.knowledge_base_id == "kb-9"

    async def test_connects_when_needed_and_reports_fetch_failure(self, connector):
        connector.connect = AsyncMock(return_value=False)

        result = await connector.sync_to_knowledge_base("kb-9")

        connector.connect.assert_awaited_once()
        assert result == {"success": False, "error": "Not connected to Gmail", "message": "Failed to sync emails"}


class TestMisc:
    async def test_document_count_without_service(self, connector):
        assert await connector.get_document_count() == 0

    async def test_document_count_http_error(self, connector, service):
        service.users.return_value.getProfile.return_value.execute.side_effect = FakeHttpError("403")
        assert await connector.get_document_count() == 0

    def test_required_config_fields(self, connector):
        assert connector.get_required_config_fields() == []

    def test_get_oauth_url(self, connector):
        with patch("src.services.oauth.gmail_oauth.GmailOAuth") as oauth_cls:
            oauth_cls.return_value.get_authorization_url.return_value = "https://accounts.google.com/o/oauth2"
            assert connector.get_oauth_url() == "https://accounts.google.com/o/oauth2"

        oauth_cls.return_value.get_authorization_url.assert_called_once_with(state="data_source_42")

    async def test_handle_oauth_callback_failure(self, connector, db):
        with patch("src.services.oauth.gmail_oauth.GmailOAuth") as oauth_cls:
            oauth_cls.return_value.exchange_code = AsyncMock(side_effect=RuntimeError("invalid_grant"))
            result = await connector.handle_oauth_callback("bad-code")

        oauth_cls.return_value.exchange_code.assert_awaited_once_with("bad-code")
        assert result == {"success": False, "message": "Failed to complete OAuth: invalid_grant"}
        db.commit.assert_not_awaited()
