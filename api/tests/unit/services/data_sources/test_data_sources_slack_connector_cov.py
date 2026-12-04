"""Additional unit tests for SlackConnector (connection, fetching, sync, OAuth)."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from slack_sdk.errors import SlackApiError
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.data_source import DataSource
from src.services.data_sources.slack_connector import SlackConnector

MODULE = "src.services.data_sources.slack_connector"
DECRYPT = "src.services.agents.security.decrypt_value"


def _api_error(code="channel_not_found"):
    return SlackApiError(message=code, response={"error": code})


def _db_result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


@pytest.fixture
def db():
    return AsyncMock(spec=AsyncSession)


@pytest.fixture
def data_source():
    ds = MagicMock(spec=DataSource)
    ds.oauth_app_id = None
    ds.slack_bot_id = None
    ds.access_token_encrypted = None
    ds.oauth_app = None
    ds.config = {}
    ds.tenant_id = "tenant-123"
    ds.id = 11
    ds.name = "Slack Source"
    return ds


@pytest.fixture
def connector(data_source, db):
    return SlackConnector(data_source, db)


@pytest.fixture
def client(connector):
    connector.client = MagicMock()
    connector.client.users_info.return_value = {"user": {"real_name": "Ada"}}
    return connector.client


class TestConnect:
    async def test_connect_without_token(self, connector):
        connector._get_access_token = AsyncMock(return_value=None)
        assert await connector.connect() is False
        assert connector.client is None

    async def test_connect_success(self, connector):
        connector._get_access_token = AsyncMock(return_value="xoxb-1")
        with patch(f"{MODULE}.WebClient") as web_client:
            web_client.return_value.auth_test.return_value = {"team": "Acme"}
            assert await connector.connect() is True

        web_client.assert_called_once_with(token="xoxb-1")
        assert connector.client is web_client.return_value

    async def test_connect_slack_api_error(self, connector):
        connector._get_access_token = AsyncMock(return_value="xoxb-1")
        with patch(f"{MODULE}.WebClient") as web_client:
            web_client.return_value.auth_test.side_effect = _api_error("invalid_auth")
            assert await connector.connect() is False

    async def test_connect_unexpected_error(self, connector):
        connector._get_access_token = AsyncMock(side_effect=RuntimeError("db down"))
        assert await connector.connect() is False

    async def test_disconnect_clears_client(self, connector, client):
        await connector.disconnect()
        assert connector.client is None


class TestAccessTokenResolution:
    def test_try_decrypt_swallows_errors(self, connector):
        with patch(DECRYPT, side_effect=ValueError("bad padding")):
            assert connector._try_decrypt("enc", "label") is None

    async def test_bad_bot_token_falls_through_to_direct_token(self, connector, db):
        connector.data_source.slack_bot_id = "bot-1"
        connector.data_source.access_token_encrypted = "enc-direct"
        db.execute.return_value = _db_result(MagicMock(slack_bot_token="enc-bot"))

        with patch(DECRYPT, side_effect=[ValueError("corrupt"), "xoxb-direct"]):
            assert await connector._get_access_token() == "xoxb-direct"

    async def test_user_token_for_connected_account(self, connector, db):
        connector.data_source.oauth_app_id = 5
        connector.data_source.config = {"connected_by_account_id": str(uuid4())}
        db.execute.return_value = _db_result(MagicMock(access_token="enc-user"))

        with patch(DECRYPT, return_value="xoxp-user") as decrypt:
            assert await connector._get_access_token() == "xoxp-user"

        decrypt.assert_called_once_with("enc-user")
        db.execute.assert_awaited_once()

    async def test_invalid_account_id_skips_user_lookup(self, connector, db):
        connector.data_source.oauth_app_id = 5
        connector.data_source.config = {"connected_by_account_id": "not-a-uuid"}

        assert await connector._get_access_token() is None
        db.execute.assert_not_awaited()

    async def test_first_available_user_token_when_no_account(self, connector, db):
        connector.data_source.oauth_app_id = 5
        db.execute.return_value = _db_result(MagicMock(access_token="enc-any"))

        with patch(DECRYPT, return_value="xoxp-any"):
            assert await connector._get_access_token() == "xoxp-any"

    async def test_oauth_app_admin_token_is_last_resort(self, connector, db):
        connector.data_source.oauth_app_id = 5
        connector.data_source.oauth_app = MagicMock(access_token="enc-admin")
        db.execute.return_value = _db_result(None)

        with patch(DECRYPT, return_value="xoxb-admin") as decrypt:
            assert await connector._get_access_token() == "xoxb-admin"

        decrypt.assert_called_once_with("enc-admin")

    async def test_no_usable_credentials(self, connector, db):
        connector.data_source.oauth_app_id = 5
        connector.data_source.oauth_app = MagicMock(access_token=None)
        db.execute.return_value = _db_result(None)

        assert await connector._get_access_token() is None


class TestTestConnection:
    async def test_connects_first_and_reports_failure(self, connector):
        connector.connect = AsyncMock(return_value=False)
        result = await connector.test_connection()
        assert result == {"success": False, "message": "Failed to connect to Slack", "details": {}}

    async def test_success(self, connector, client):
        client.auth_test.return_value = {"team": "Acme", "user": "bot", "team_id": "T1", "user_id": "U1"}
        result = await connector.test_connection()
        assert result["success"] is True
        assert result["details"] == {"team": "Acme", "user": "bot", "team_id": "T1", "user_id": "U1"}

    async def test_slack_api_error(self, connector, client):
        client.auth_test.side_effect = _api_error("token_revoked")
        result = await connector.test_connection()
        assert result["success"] is False
        assert result["message"] == "Slack API error: token_revoked"

    async def test_unexpected_error(self, connector, client):
        client.auth_test.side_effect = RuntimeError("socket closed")
        result = await connector.test_connection()
        assert result == {
            "success": False,
            "message": "Unexpected error: socket closed",
            "details": {"error": "socket closed"},
        }


class TestFetchDocuments:
    async def test_requires_connection(self, connector):
        with pytest.raises(ConnectionError, match="Not connected to Slack"):
            await connector.fetch_documents()

    async def test_fetches_channel_messages_and_threads(self, connector, client):
        connector.data_source.config = {"channel_ids": ["C000000001"]}
        client.conversations_info.return_value = {"channel": {"name": "general", "is_member": True}}
        parent = {"id": "C000000001_1.0", "text": "parent", "metadata": {"thread_ts": "1.0"}}
        plain = {"id": "C000000001_2.0", "text": "plain", "metadata": {"thread_ts": None}}
        reply = {"id": "C000000001_3.0", "text": "reply", "metadata": {"thread_ts": "1.0"}}
        connector._fetch_channel_messages = AsyncMock(return_value=[parent, plain])
        connector._fetch_thread_replies = AsyncMock(return_value=[reply])
        since = datetime(2025, 1, 1, tzinfo=UTC)

        docs = await connector.fetch_documents(since=since)

        assert docs == [parent, plain, reply]
        connector._fetch_channel_messages.assert_awaited_once_with(
            "C000000001", "general", str(int(since.timestamp())), None
        )
        connector._fetch_thread_replies.assert_awaited_once_with("C000000001", "general", "1.0")
        client.conversations_join.assert_not_called()

    async def test_threads_can_be_disabled_and_limit_applies(self, connector, client):
        connector.data_source.config = {"channel_ids": ["C000000001"], "include_threads": False}
        client.conversations_info.return_value = {"channel": {"name": "general", "is_member": True}}
        messages = [{"id": str(i), "metadata": {"thread_ts": "1.0"}} for i in range(3)]
        connector._fetch_channel_messages = AsyncMock(return_value=messages)
        connector._fetch_thread_replies = AsyncMock()

        docs = await connector.fetch_documents(limit=2)

        assert docs == messages[:2]
        connector._fetch_thread_replies.assert_not_awaited()

    async def test_joins_channel_and_skips_unjoinable_or_failing_ones(self, connector, client):
        connector.data_source.config = {"channel_ids": ["C1", "C2", "C3"]}
        client.conversations_info.side_effect = [
            {"channel": {"name": "joinable"}},
            {"channel": {"name": "locked"}},
            _api_error("channel_not_found"),
        ]
        client.conversations_join.side_effect = [None, _api_error("method_not_supported_for_channel_type")]
        connector._fetch_channel_messages = AsyncMock(return_value=[{"id": "C1_1", "metadata": {}}])

        docs = await connector.fetch_documents()

        assert docs == [{"id": "C1_1", "metadata": {}}]
        assert client.conversations_join.call_count == 2
        connector._fetch_channel_messages.assert_awaited_once()

    async def test_channel_names_from_comma_separated_string(self, connector, client):
        connector.data_source.config = {"channels": " #general, random ,"}
        connector._resolve_channel_names = AsyncMock(return_value=[])

        with pytest.raises(ConnectionError, match="Could not find Slack channel\\(s\\): #general, random"):
            await connector.fetch_documents()

        connector._resolve_channel_names.assert_awaited_once_with(["#general", "random"])

    async def test_falls_back_to_all_channels(self, connector, client):
        connector.data_source.config = {"include_private": True}
        connector._get_all_channels = AsyncMock(return_value=[])

        assert await connector.fetch_documents() == []
        connector._get_all_channels.assert_awaited_once_with(True)


class TestChannelHelpers:
    async def test_resolve_channel_names_mixes_ids_and_names(self, connector, client):
        client.conversations_list.return_value = {
            "channels": [{"id": "C111111111", "name": "General"}, {"id": "C222222222", "name": "other"}]
        }

        resolved = await connector._resolve_channel_names(["C999999999", "#general"])

        assert resolved == ["C999999999", "C111111111"]
        client.conversations_list.assert_called_once_with(
            types="public_channel,private_channel", exclude_archived=True, limit=1000
        )

    async def test_resolve_channel_names_only_ids_skips_api(self, connector, client):
        assert await connector._resolve_channel_names(["G123456789"]) == ["G123456789"]
        client.conversations_list.assert_not_called()

    async def test_resolve_channel_names_api_error(self, connector, client):
        client.conversations_list.side_effect = _api_error()
        assert await connector._resolve_channel_names(["general"]) == []

    @pytest.mark.parametrize(
        ("include_private", "types"), [(False, "public_channel"), (True, "public_channel,private_channel")]
    )
    async def test_get_all_channels(self, connector, client, include_private, types):
        client.conversations_list.return_value = {"channels": [{"id": "C1"}, {"id": "C2"}]}

        assert await connector._get_all_channels(include_private) == ["C1", "C2"]
        client.conversations_list.assert_called_once_with(types=types, exclude_archived=True)

    async def test_get_all_channels_api_error(self, connector, client):
        client.conversations_list.side_effect = _api_error()
        assert await connector._get_all_channels() == []


class TestMessageFetching:
    async def test_channel_messages_paginate_and_skip_bots(self, connector, client):
        client.conversations_history.side_effect = [
            {
                "messages": [
                    {"ts": "1700000000.000100", "text": "hi", "user": "U1", "thread_ts": "1700000000.000100"},
                    {"ts": "1700000001.000100", "text": "beep", "subtype": "bot_message"},
                ],
                "has_more": True,
                "response_metadata": {"next_cursor": "cur-2"},
            },
            {"messages": [{"ts": "1700000002.000100", "user": "U2"}], "has_more": False},
        ]

        docs = await connector._fetch_channel_messages("C1", "general", "0")

        assert [d["id"] for d in docs] == ["C1_1700000000.000100", "C1_1700000002.000100"]
        assert docs[0]["text"] == "hi"
        assert docs[0]["metadata"] == {
            "source": "SLACK",
            "channel": "general",
            "channel_id": "C1",
            "user": "Ada",
            "user_id": "U1",
            "timestamp": datetime.fromtimestamp(1700000000.0001).isoformat(),
            "thread_ts": "1700000000.000100",
            "message_type": "message",
        }
        assert docs[1]["text"] == ""
        assert client.conversations_history.call_args_list[1].kwargs["cursor"] == "cur-2"
        assert client.conversations_history.call_args_list[0].kwargs == {
            "channel": "C1",
            "oldest": "0",
            "limit": 1000,
            "cursor": None,
        }

    async def test_channel_messages_include_bots_when_configured(self, connector, client):
        connector.data_source.config = {"include_bots": True}
        client.conversations_history.return_value = {
            "messages": [{"ts": "1700000001.0", "text": "beep", "subtype": "bot_message"}]
        }

        docs = await connector._fetch_channel_messages("C1", "general", "0")

        assert len(docs) == 1
        assert docs[0]["metadata"]["message_type"] == "bot_message"
        assert docs[0]["metadata"]["user"] == "Unknown"

    async def test_channel_messages_stop_at_limit_or_missing_cursor(self, connector, client):
        page = {"messages": [{"ts": "1700000001.0", "user": "U1"}], "has_more": True}
        client.conversations_history.return_value = page

        assert len(await connector._fetch_channel_messages("C1", "general", "0", limit=1)) == 1
        assert client.conversations_history.call_args.kwargs["limit"] == 1
        # has_more but no cursor: must not loop forever
        assert len(await connector._fetch_channel_messages("C1", "general", "0")) == 1
        assert client.conversations_history.call_count == 2

    async def test_channel_messages_api_error_returns_partial(self, connector, client):
        client.conversations_history.side_effect = _api_error("ratelimited")
        assert await connector._fetch_channel_messages("C1", "general", "0") == []

    async def test_thread_replies_skip_parent(self, connector, client):
        client.conversations_replies.return_value = {
            "messages": [{"ts": "1700000000.0", "text": "parent"}, {"ts": "1700000005.0", "text": "re", "user": "U1"}]
        }

        docs = await connector._fetch_thread_replies("C1", "general", "1700000000.0")

        client.conversations_replies.assert_called_once_with(channel="C1", ts="1700000000.0")
        assert len(docs) == 1
        assert docs[0]["id"] == "C1_1700000005.0"
        assert docs[0]["metadata"]["is_reply"] is True
        assert docs[0]["metadata"]["thread_ts"] == "1700000000.0"
        assert docs[0]["metadata"]["user"] == "Ada"

    async def test_thread_replies_api_error(self, connector, client):
        client.conversations_replies.side_effect = _api_error("thread_not_found")
        assert await connector._fetch_thread_replies("C1", "general", "1.0") == []

    @pytest.mark.parametrize(
        ("user", "expected"),
        [
            ({"real_name": "Ada L", "name": "ada"}, "Ada L"),
            ({"real_name": "", "display_name": "adal"}, "adal"),
            ({"name": "ada"}, "ada"),
            ({}, "U1"),
        ],
    )
    async def test_get_user_name_fallbacks(self, connector, client, user, expected):
        client.users_info.return_value = {"user": user}
        assert await connector._get_user_name("U1") == expected

    async def test_get_user_name_edge_cases(self, connector, client):
        assert await connector._get_user_name(None) == "Unknown"
        client.users_info.side_effect = _api_error("user_not_found")
        assert await connector._get_user_name("U404") == "U404"
        client.users_info.side_effect = None
        client.users_info.return_value = {}
        assert await connector._get_user_name("U405") == "U405"


def _message(msg_id="C1_1700000000.000100"):
    return {
        "id": msg_id,
        "text": "hello",
        "metadata": {
            "channel": "general",
            "channel_id": "C1",
            "user": "Ada",
            "user_id": "U1",
            "timestamp": "2025-03-10T12:00:00",
            "thread_ts": None,
            "message_type": "message",
        },
    }


class TestStorage:
    async def test_store_message_uploads_raw_json_and_persists_document(self, connector, db):
        with patch(f"{MODULE}.S3StorageService") as s3_cls, patch(f"{MODULE}.Document") as document_cls:
            s3 = s3_cls.return_value
            s3.generate_key.return_value = "tenant-123/slack/key.json"
            s3.upload_file.return_value = {"bucket": "b", "key": "tenant-123/slack/key.json", "url": "s3://b/k"}

            document = await connector._store_message_to_s3_and_db(_message(), {"ts": "1700000000.000100"})

        assert document is document_cls.return_value
        s3.generate_key.assert_called_once_with(
            tenant_id="tenant-123",
            source_type="SLACK",
            filename="message-C1_1700000000.000100.json",
            timestamp=datetime(2025, 3, 10, 12, 0),
        )
        upload = s3.upload_file.call_args.kwargs
        assert upload["key"] == "tenant-123/slack/key.json"
        assert upload["content_type"] == "application/json"
        assert b'"ts": "1700000000.000100"' in upload["file_content"]
        created = document_cls.call_args.kwargs
        assert created["external_id"] == "C1_1700000000.000100"
        assert created["external_url"] == "https://slack.com/archives/C1/p1700000000000100"
        assert created["s3_key"] == "tenant-123/slack/key.json"
        assert created["content"] == "hello"
        db.add.assert_called_once_with(document)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(document)

    async def test_store_message_rolls_back_on_failure(self, connector, db):
        with patch(f"{MODULE}.S3StorageService") as s3_cls:
            s3_cls.return_value.upload_file.side_effect = RuntimeError("s3 unavailable")
            document = await connector._store_message_to_s3_and_db(_message(), {"ts": "1.0"})

        assert document is None
        db.rollback.assert_awaited_once()
        db.add.assert_not_called()

    async def test_sync_to_knowledge_base_counts_stored_and_failed(self, connector, db):
        connector.connect = AsyncMock(return_value=True)
        first, second = _message("C1_1.0"), _message("C1_2.0")
        connector.fetch_documents = AsyncMock(return_value=[first, second])
        stored = MagicMock()
        connector._store_message_to_s3_and_db = AsyncMock(side_effect=[stored, None])

        result = await connector.sync_to_knowledge_base("kb-1", limit=10)

        connector.connect.assert_awaited_once()
        connector.fetch_documents.assert_awaited_once_with(since=None, limit=10)
        assert result == {
            "success": True,
            "total_fetched": 2,
            "stored": 1,
            "failed": 1,
            "message": "Synced 1 messages to knowledge base",
        }
        assert stored.knowledge_base_id == "kb-1"
        db.commit.assert_awaited_once()
        raw = connector._store_message_to_s3_and_db.await_args_list[0].args[1]
        assert raw == {
            "ts": "1.0",
            "text": "hello",
            "user": "U1",
            "type": "message",
            "subtype": "message",
            "channel": "C1",
            "thread_ts": None,
        }

    async def test_sync_to_knowledge_base_reports_errors(self, connector, client):
        connector.fetch_documents = AsyncMock(side_effect=ConnectionError("Not connected to Slack"))

        result = await connector.sync_to_knowledge_base("kb-1")

        assert result == {"success": False, "error": "Not connected to Slack", "message": "Failed to sync messages"}

    async def test_get_document_count(self, connector):
        connector.fetch_documents = AsyncMock(return_value=[{}, {}, {}])
        assert await connector.get_document_count() == 3

    def test_required_config_fields(self, connector):
        assert connector.get_required_config_fields() == []
        assert connector.validate_config() == {"valid": True, "errors": []}


class TestOAuth:
    def test_get_oauth_url(self, connector):
        with patch("src.services.oauth.slack_oauth.SlackOAuth") as oauth_cls:
            oauth_cls.return_value.get_authorization_url.return_value = "https://slack.com/oauth?x=1"
            assert connector.get_oauth_url() == "https://slack.com/oauth?x=1"

        oauth_cls.return_value.get_authorization_url.assert_called_once_with(state="data_source_11")

    async def test_handle_oauth_callback_success(self, connector, db):
        connector.data_source.config = {"channels": ["general"]}
        token_data = {"access_token": "xoxb-new", "team": {"id": "T1", "name": "Acme"}, "bot_user_id": "B1"}
        with (
            patch("src.services.oauth.slack_oauth.SlackOAuth") as oauth_cls,
            patch("src.services.agents.security.encrypt_value", return_value="enc-new") as encrypt,
        ):
            oauth_cls.return_value.exchange_code = AsyncMock(return_value=token_data)
            result = await connector.handle_oauth_callback("code-1")

        oauth_cls.return_value.exchange_code.assert_awaited_once_with("code-1")
        encrypt.assert_called_once_with("xoxb-new")
        assert result == {"success": True, "message": "Successfully connected to Slack", "team": "Acme"}
        assert connector.data_source.access_token_encrypted == "enc-new"
        assert connector.data_source.config == {
            "channels": ["general"],
            "team_id": "T1",
            "team_name": "Acme",
            "bot_user_id": "B1",
        }
        db.commit.assert_awaited_once()

    async def test_handle_oauth_callback_without_access_token(self, connector):
        connector.data_source.config = None
        with patch("src.services.oauth.slack_oauth.SlackOAuth") as oauth_cls:
            oauth_cls.return_value.exchange_code = AsyncMock(return_value={})
            result = await connector.handle_oauth_callback("code-1")

        assert result["success"] is True
        assert result["team"] is None
        assert connector.data_source.access_token_encrypted is None
        assert connector.data_source.config == {"team_id": None, "team_name": None, "bot_user_id": None}

    async def test_handle_oauth_callback_failure(self, connector, db):
        with patch("src.services.oauth.slack_oauth.SlackOAuth") as oauth_cls:
            oauth_cls.return_value.exchange_code = AsyncMock(side_effect=RuntimeError("invalid_code"))
            result = await connector.handle_oauth_callback("bad")

        assert result == {"success": False, "message": "Failed to complete OAuth: invalid_code"}
        db.commit.assert_not_awaited()
