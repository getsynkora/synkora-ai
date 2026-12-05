"""Coverage tests for the Telegram data source connector."""

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.data_sources import telegram_connector as mod
from src.services.data_sources.telegram_connector import TelegramConnector


class FakeResponse:
    def __init__(self, json_data=None, status_code=200, text=""):
        self._json = json_data
        self.status_code = status_code
        self.text = text

    def json(self):
        return self._json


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


def make_connector(config=None, token=None):
    ds = SimpleNamespace(
        config=config, access_token_encrypted=token, tenant_id="tenant-1", id="ds-1", name="tg", last_sync_at=None
    )
    db = AsyncMock()
    db.add = MagicMock()
    return TelegramConnector(ds, db)


def connected(config=None):
    c = make_connector(config)
    c.bot_token = "123:abc"
    c.bot_info = {"id": 1, "username": "my_bot", "first_name": "My Bot", "can_join_groups": True}
    return c


def update(update_id, text="hello", **message):
    base = {
        "message_id": update_id * 10,
        "chat": {"id": -5, "type": "group", "title": "Team"},
        "from": {"id": 7, "username": "ann", "first_name": "Ann", "last_name": "Lee"},
        "date": 1_700_000_000,
        "text": text,
    }
    base.update(message)
    return {"update_id": update_id, "message": base}


def message_data(chat_type="group", **meta):
    metadata = {
        "chat_id": -5,
        "chat_type": chat_type,
        "chat_title": "Team",
        "message_id": 10,
        "user_id": 7,
        "user_name": "ann",
        "user_display": "Ann Lee",
        "timestamp": "2024-01-02T03:04:05",
    }
    metadata.update(meta)
    return {"id": "tg_-5_10", "text": "hello", "metadata": metadata}


class TestConnect:
    def test_init(self):
        c = make_connector()
        assert c.bot_token is None
        assert c.bot_info is None

    async def test_connect_with_config_token(self, use_client):
        client = use_client(FakeResponse({"ok": True, "result": {"username": "my_bot"}}))
        c = make_connector({"bot_token": "123:abc"})
        assert await c.connect() is True
        assert c.bot_token == "123:abc"
        assert c.bot_info == {"username": "my_bot"}
        assert client.calls[0][0] == "https://api.telegram.org/bot123:abc/getMe"

    async def test_connect_with_encrypted_token(self, use_client):
        use_client(FakeResponse({"ok": True, "result": {"username": "enc_bot"}}))
        c = make_connector(None, token="enc")
        with patch("src.services.agents.security.decrypt_value", return_value="999:zzz") as dec:
            assert await c.connect() is True
        dec.assert_called_once_with("enc")
        assert c.bot_token == "999:zzz"

    async def test_connect_without_token(self):
        assert await make_connector({}).connect() is False

    async def test_connect_rejected_token(self, use_client):
        use_client(FakeResponse({"ok": False}, text="Unauthorized"))
        c = make_connector({"bot_token": "bad"})
        assert await c.connect() is False
        assert c.bot_token is None

    async def test_connect_http_error_status(self, use_client):
        use_client(FakeResponse(status_code=401, text="Unauthorized"))
        assert await make_connector({"bot_token": "bad"}).connect() is False

    async def test_connect_exception(self, use_client):
        use_client(RuntimeError("network"))
        assert await make_connector({"bot_token": "123:abc"}).connect() is False

    async def test_disconnect(self):
        c = connected()
        await c.disconnect()
        assert c.bot_token is None
        assert c.bot_info is None


class TestTestConnection:
    async def test_already_connected(self):
        result = await connected().test_connection()
        assert result["success"] is True
        assert result["message"] == "Successfully connected to Telegram bot @my_bot"
        assert result["details"] == {
            "bot_id": 1,
            "username": "my_bot",
            "first_name": "My Bot",
            "can_join_groups": True,
            "can_read_all_group_messages": False,
        }

    async def test_connect_fails(self):
        c = make_connector({})
        result = await c.test_connection()
        assert result["success"] is False
        assert "check your bot token" in result["message"]

    async def test_unexpected_error(self):
        c = make_connector({})
        c.connect = AsyncMock(return_value=True)  # bot_info stays None -> attribute error inside
        result = await c.test_connection()
        assert result["success"] is False
        assert result["message"].startswith("Unexpected error:")
        assert "error" in result["details"]


class TestFetchDocuments:
    async def test_requires_connection(self):
        with pytest.raises(ConnectionError, match="Not connected to Telegram"):
            await make_connector({}).fetch_documents()

    async def test_fetches_and_tracks_offset(self, use_client):
        client = use_client(
            FakeResponse(
                {"ok": True, "result": [update(5), {"update_id": 6, "edited_message": {}}, update(8, text="bye")]}
            )
        )
        c = connected({"last_update_id": 4, "keep": "me"})
        docs = await c.fetch_documents()
        assert [d["id"] for d in docs] == ["tg_-5_50", "tg_-5_80"]
        assert client.calls[0][1]["params"] == {"offset": 5, "limit": 100, "timeout": 0}
        assert c.data_source.config == {"last_update_id": 8, "keep": "me"}
        c.db.commit.assert_awaited_once()

    async def test_first_fetch_has_no_offset_and_respects_limit(self, use_client):
        client = use_client(FakeResponse({"ok": True, "result": [update(1), update(2)]}))
        c = connected(None)
        docs = await c.fetch_documents(limit=1)
        assert len(docs) == 1
        assert client.calls[0][1]["params"] == {"limit": 1, "timeout": 0}
        assert c.data_source.config == {"last_update_id": 2}

    async def test_no_updates_does_not_commit(self, use_client):
        use_client(FakeResponse({"ok": True, "result": []}))
        c = connected({})
        assert await c.fetch_documents() == []
        c.db.commit.assert_not_awaited()

    async def test_api_not_ok(self, use_client):
        use_client(FakeResponse({"ok": False}))
        assert await connected({}).fetch_documents() == []

    async def test_non_200(self, use_client):
        use_client(FakeResponse(status_code=502))
        assert await connected({}).fetch_documents() == []

    async def test_exception_is_swallowed(self, use_client):
        use_client(RuntimeError("timeout"))
        assert await connected({}).fetch_documents() == []

    async def test_document_count(self, use_client):
        use_client(FakeResponse({"ok": True, "result": [update(1), update(2), update(3)]}))
        assert await connected({}).get_document_count() == 3


class TestProcessUpdate:
    def test_message(self):
        doc = make_connector()._process_update(update(3))
        assert doc["id"] == "tg_-5_30"
        assert doc["text"] == "hello"
        meta = doc["metadata"]
        assert meta["source"] == "TELEGRAM"
        assert meta["chat_title"] == "Team"
        assert meta["chat_type"] == "group"
        assert meta["user_display"] == "Ann Lee"
        assert meta["user_name"] == "ann"
        assert meta["update_id"] == 3
        assert meta["is_bot"] is False
        assert meta["timestamp"] == datetime.fromtimestamp(1_700_000_000).isoformat()

    def test_channel_post_fallbacks(self):
        post = {"message_id": 2, "chat": {"id": 9, "type": "channel", "username": "news"}, "text": "update", "date": 0}
        doc = make_connector()._process_update({"update_id": 1, "channel_post": post})
        assert doc["metadata"]["chat_title"] == "news"
        assert doc["metadata"]["user_display"] == ""
        assert doc["metadata"]["user_id"] is None

    def test_private_chat_title_and_username_display(self):
        msg = {"message_id": 1, "chat": {"id": 44}, "from": {"username": "solo"}, "text": "hi", "date": 0}
        doc = make_connector()._process_update({"message": msg})
        assert doc["metadata"]["chat_title"] == "Chat 44"
        assert doc["metadata"]["chat_type"] == "private"
        assert doc["metadata"]["user_display"] == "solo"

    def test_non_message_and_empty_text(self):
        c = make_connector()
        assert c._process_update({"update_id": 1}) is None
        assert c._process_update({"message": {"chat": {"id": 1}, "photo": []}}) is None


class TestStoreMessage:
    def _s3(self):
        s3 = MagicMock()
        s3.generate_key.return_value = "tenant-1/TELEGRAM/key.json"
        s3.upload_file.return_value = {"bucket": "b", "key": "k", "url": "s3://b/k"}
        return s3

    async def test_stores_to_s3_and_db(self):
        c = connected({})
        s3 = self._s3()
        raw = {"message_id": 10, "text": "hello"}
        with (
            patch.object(mod, "S3StorageService", return_value=s3),
            patch.object(mod, "Document") as document_cls,
        ):
            result = await c._store_message_to_s3_and_db(message_data(), raw)

        assert result is document_cls.return_value
        key_kwargs = s3.generate_key.call_args.kwargs
        assert key_kwargs["tenant_id"] == "tenant-1"
        assert key_kwargs["filename"] == "message-tg_-5_10.json"
        assert key_kwargs["timestamp"] == datetime(2024, 1, 2, 3, 4, 5)
        upload = s3.upload_file.call_args.kwargs
        assert json.loads(upload["file_content"]) == raw
        assert upload["key"] == "tenant-1/TELEGRAM/key.json"
        assert upload["metadata"]["chat_id"] == "-5"
        doc_kwargs = document_cls.call_args.kwargs
        assert doc_kwargs["external_id"] == "tg_-5_10"
        assert doc_kwargs["external_url"] is None
        assert doc_kwargs["s3_key"] == "k"
        assert doc_kwargs["content"] == "hello"
        c.db.add.assert_called_once_with(document_cls.return_value)
        c.db.commit.assert_awaited_once()
        c.db.refresh.assert_awaited_once_with(document_cls.return_value)

    async def test_public_channel_url(self):
        c = connected({})
        with (
            patch.object(mod, "S3StorageService", return_value=self._s3()),
            patch.object(mod, "Document") as document_cls,
        ):
            await c._store_message_to_s3_and_db(message_data("channel", chat_username="news"), {})
            assert document_cls.call_args.kwargs["external_url"] == "https://t.me/news/10"
            await c._store_message_to_s3_and_db(message_data("channel"), {})
            assert document_cls.call_args.kwargs["external_url"] is None

    async def test_upload_failure_rolls_back(self):
        c = connected({})
        s3 = self._s3()
        s3.upload_file.side_effect = RuntimeError("s3 down")
        with patch.object(mod, "S3StorageService", return_value=s3):
            assert await c._store_message_to_s3_and_db(message_data(), {}) is None
        c.db.rollback.assert_awaited_once()
        c.db.add.assert_not_called()


class TestSyncToKnowledgeBase:
    async def test_counts_stored_and_failed(self):
        c = make_connector({})
        c.connect = AsyncMock(return_value=True)
        first, second = message_data(), message_data(message_id=11)
        c.fetch_documents = AsyncMock(return_value=[first, second])
        stored = MagicMock()
        c._store_message_to_s3_and_db = AsyncMock(side_effect=[stored, None])
        since = datetime(2024, 1, 1)

        result = await c.sync_to_knowledge_base("kb-1", since=since, limit=5)

        assert result == {
            "success": True,
            "total_fetched": 2,
            "stored": 1,
            "failed": 1,
            "message": "Synced 1 messages to knowledge base",
        }
        c.connect.assert_awaited_once()
        c.fetch_documents.assert_awaited_once_with(since=since, limit=5)
        assert stored.knowledge_base_id == "kb-1"
        raw = c._store_message_to_s3_and_db.await_args_list[0].args[1]
        assert raw["chat"] == {"id": -5, "type": "group", "title": "Team"}
        assert raw["from"] == {"id": 7, "username": "ann"}
        assert raw["date"] == int(datetime(2024, 1, 2, 3, 4, 5).timestamp())
        c.db.commit.assert_awaited_once()

    async def test_failure(self):
        c = connected({})
        c.fetch_documents = AsyncMock(side_effect=RuntimeError("fetch failed"))
        result = await c.sync_to_knowledge_base("kb-1")
        assert result == {"success": False, "error": "fetch failed", "message": "Failed to sync messages"}


class TestOAuthShims:
    def test_required_fields_and_oauth_url(self):
        c = make_connector({})
        assert c.get_required_config_fields() == ["bot_token"]
        assert c.get_oauth_url() is None

    async def test_callback_stores_validated_token(self):
        c = make_connector({"existing": 1})
        validated = {"success": True, "bot_id": 1, "bot_username": "my_bot"}
        with (
            patch(
                "src.services.oauth.telegram_auth.TelegramAuth.validate_token", AsyncMock(return_value=validated)
            ) as v,
            patch("src.services.agents.security.encrypt_value", return_value="enc-token") as enc,
        ):
            result = await c.handle_oauth_callback("123:abc")
        v.assert_awaited_once_with("123:abc")
        enc.assert_called_once_with("123:abc")
        assert result == {
            "success": True,
            "message": "Successfully connected to Telegram bot @my_bot",
            "bot_username": "my_bot",
        }
        assert c.data_source.access_token_encrypted == "enc-token"
        assert c.data_source.config == {"existing": 1, "bot_id": 1, "bot_username": "my_bot"}
        c.db.commit.assert_awaited_once()

    async def test_callback_invalid_token(self):
        c = make_connector({})
        with patch(
            "src.services.oauth.telegram_auth.TelegramAuth.validate_token",
            AsyncMock(return_value={"success": False, "error": "Invalid token"}),
        ):
            assert await c.handle_oauth_callback("bad") == {"success": False, "message": "Invalid token"}
        c.db.commit.assert_not_awaited()

    async def test_callback_exception(self):
        c = make_connector({})
        with patch(
            "src.services.oauth.telegram_auth.TelegramAuth.validate_token", AsyncMock(side_effect=RuntimeError("down"))
        ):
            result = await c.handle_oauth_callback("123:abc")
        assert result == {"success": False, "message": "Failed to validate token: down"}
