"""Coverage tests for slack_tools.py: client resolution, error branches, DM callbacks, block healing."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from slack_sdk.errors import SlackApiError

from src.services.agents.internal_tools import slack_tools as slack

MOD = "src.services.agents.internal_tools.slack_tools"
RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"
TENANT = "11111111-1111-1111-1111-111111111111"


def _api_error(code="channel_not_found", **extra):
    return SlackApiError(message=code, response={"ok": False, "error": code, **extra})


@pytest.fixture
def client():
    mock = MagicMock()
    for name in (
        "conversations_history",
        "conversations_join",
        "conversations_info",
        "conversations_replies",
        "conversations_open",
        "conversations_create",
        "conversations_invite",
        "conversations_list",
        "users_info",
        "users_list",
        "users_lookupByEmail",
        "chat_postMessage",
        "search_messages",
        "reactions_add",
        "files_upload_v2",
        "files_upload",
    ):
        setattr(mock, name, AsyncMock(return_value={}))
    with patch(f"{MOD}._get_slack_client", AsyncMock(return_value=mock)):
        yield mock


@pytest.fixture
def triage():
    note = MagicMock()
    note.to_dict.return_value = {"triaged": False}

    async def passthrough(client, messages, source, query_context):
        passthrough.calls.append({"source": source, "query_context": query_context})
        return messages, note

    passthrough.calls = []
    with (
        patch(f"{MOD}.triage_slack_messages", passthrough),
        patch(f"{MOD}._get_typesafe_client", AsyncMock(return_value=None)),
    ):
        yield passthrough


class TestGetSlackClient:
    async def test_oauth_token_preferred(self):
        with patch(RESOLVER) as resolver_cls, patch(f"{MOD}.AsyncWebClient") as web_client:
            resolver_cls.return_value.get_slack_token = AsyncMock(return_value="xoxb-oauth")
            result = await slack._get_slack_client({"agent_id": "a1"}, {"_tool_name": "internal_slack_x"})
        assert result is web_client.return_value
        web_client.assert_called_once_with(token="xoxb-oauth")
        resolver_cls.return_value.get_slack_token.assert_awaited_once_with("internal_slack_x")

    async def _legacy(self, bot, resolver_side_effect=None):
        db = MagicMock()
        exec_result = MagicMock()
        exec_result.scalar_one_or_none.return_value = bot
        db.execute = AsyncMock(return_value=exec_result)

        async def fake_get_async_db():
            yield db

        with (
            patch(RESOLVER, side_effect=resolver_side_effect) as resolver_cls,
            patch(f"{MOD}.AsyncWebClient") as web_client,
            patch(f"{MOD}.get_async_db", fake_get_async_db),
            patch(f"{MOD}.decrypt_value", return_value="xoxb-legacy") as decrypt,
        ):
            resolver_cls.return_value.get_slack_token = AsyncMock(return_value=None)
            result = await slack._get_slack_client(SimpleNamespace(agent_id="a1"))
        return result, web_client, decrypt, resolver_cls

    async def test_falls_back_to_legacy_bot_with_default_tool_name(self):
        bot = MagicMock(slack_bot_token="encrypted")
        result, web_client, decrypt, resolver_cls = await self._legacy(bot)
        assert result is web_client.return_value
        decrypt.assert_called_once_with("encrypted")
        web_client.assert_called_once_with(token="xoxb-legacy")
        resolver_cls.return_value.get_slack_token.assert_awaited_once_with("slack")

    async def test_legacy_bot_used_when_oauth_lookup_raises(self):
        result, web_client, _, _ = await self._legacy(MagicMock(), resolver_side_effect=RuntimeError("no resolver"))
        assert result is web_client.return_value

    async def test_no_legacy_bot_returns_none(self):
        result, web_client, decrypt, _ = await self._legacy(None)
        assert result is None
        web_client.assert_not_called()
        decrypt.assert_not_called()

    async def test_db_failure_returns_none(self):
        def broken_db():
            raise RuntimeError("db down")

        with patch(RESOLVER) as resolver_cls, patch(f"{MOD}.get_async_db", broken_db):
            resolver_cls.return_value.get_slack_token = AsyncMock(return_value=None)
            assert await slack._get_slack_client({"agent_id": "a1"}, {}) is None


class TestSmallHelpers:
    async def test_typesafe_client_variants(self):
        assert await slack._get_typesafe_client(None) is None
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_typesafe_credentials = AsyncMock(return_value=None)
            assert await slack._get_typesafe_client({"agent_id": "a"}) is None
        with (
            patch(RESOLVER) as resolver_cls,
            patch("src.core.typesafe_client.make_typesafe_client", return_value="ts") as make,
        ):
            resolver_cls.return_value.get_typesafe_credentials = AsyncMock(return_value={"k": "v"})
            assert await slack._get_typesafe_client({"agent_id": "a"}) == "ts"
        make.assert_called_once_with({"k": "v"})
        with patch(RESOLVER, side_effect=RuntimeError("x")):
            assert await slack._get_typesafe_client({"agent_id": "a"}) is None

    def test_storage_tenant(self):
        assert slack._storage_tenant({"tenant_id": TENANT}, None) == TENANT
        assert slack._storage_tenant(None, {"_runtime_context": SimpleNamespace(tenant_id=TENANT)}) == TENANT
        assert slack._storage_tenant({"tenant_id": "not-a-uuid"}, None) is None
        assert slack._storage_tenant(None, None) is None

    def test_resolve_thread_ts_and_requesting_user_from_dict(self):
        ctx = {"shared_state": {"slack_thread_ts": "1.2", "slack_user_id": "U1"}}
        assert slack._resolve_thread_ts(None, ctx) == "1.2"
        assert slack._resolve_thread_ts("9.9", ctx) == "9.9"
        assert slack._get_requesting_slack_user_id(ctx) == "U1"
        assert slack._get_requesting_slack_user_id({"shared_state": None}) is None

    async def test_invite_swallows_already_in_channel_and_other_errors(self):
        api = MagicMock()
        api.conversations_invite = AsyncMock(side_effect=_api_error("already_in_channel"))
        await slack._invite_requesting_user(api, "C1", {"shared_state": {"slack_user_id": "U1"}})
        api.conversations_invite.assert_awaited_once_with(channel="C1", users="U1")
        api.conversations_invite = AsyncMock(side_effect=_api_error("cant_invite"))
        await slack._invite_requesting_user(api, "C1", {"shared_state": {"slack_user_id": "U1"}})
        api.conversations_invite.assert_awaited_once()

    async def test_invite_skipped_without_requesting_user(self):
        api = MagicMock()
        api.conversations_invite = AsyncMock()
        await slack._invite_requesting_user(api, "C1", {})
        api.conversations_invite.assert_not_awaited()


class TestListChannels:
    async def test_generic_error(self, client):
        client.conversations_list.side_effect = RuntimeError("net down")
        assert await slack.internal_slack_list_channels() == {"success": False, "error": "net down"}


class TestReadChannelMessages:
    async def test_auto_joins_when_not_in_channel(self, client, triage):
        client.conversations_history.side_effect = [
            _api_error("not_in_channel"),
            {
                "messages": [
                    {"text": "bot says", "bot_id": "B1", "ts": "3"},
                    {"text": "joined", "subtype": "channel_join", "ts": "2"},
                    {"text": "hello", "user": "U1", "ts": "1", "thread_ts": "0"},
                    {"text": "again", "user": "U1", "ts": "0"},
                    {"text": "who", "user": "U2", "ts": "-1"},
                ]
            },
        ]
        client.conversations_info.return_value = {"channel": {"name": "general"}}
        client.users_info.side_effect = [
            {"user": {"real_name": "Ada", "profile": {"display_name": "ada"}}},
            RuntimeError("lookup failed"),
        ]
        ctx = {"agent_id": "a1", "shared_state": {"query": "status"}}
        result = await slack.internal_slack_read_channel_messages("C1", hours_ago=2, runtime_context=ctx)
        assert result["success"] is True
        assert result["channel_name"] == "general"
        client.conversations_join.assert_awaited_once_with(channel="C1")
        assert client.conversations_history.await_args.kwargs["oldest"] is not None
        assert [m["text"] for m in result["messages"]] == ["who", "again", "hello", "bot says"]
        assert result["messages"][0]["user_name"] == "Unknown"
        assert result["messages"][2]["user_name"] == "Ada"
        assert result["messages"][2]["is_thread_reply"] is True
        assert result["messages"][3]["is_bot"] is True
        assert result["messages"][3]["user_name"] == "Bot"
        assert client.users_info.await_count == 2
        assert triage.calls == [{"source": "channel", "query_context": "status"}]

    async def test_dm_keeps_bot_message_subtype_but_drops_joins(self, client, triage):
        client.conversations_history.return_value = {
            "messages": [{"text": "b", "subtype": "bot_message", "ts": "2"}, {"subtype": "channel_leave", "ts": "1"}]
        }
        result = await slack.internal_slack_read_channel_messages("D1", runtime_context={"agent_id": "a"})
        assert [m["text"] for m in result["messages"]] == ["b"]
        assert result["messages"][0]["is_bot"] is True

    async def test_private_channel_cannot_auto_join(self, client):
        client.conversations_history.side_effect = _api_error("not_in_channel")
        client.conversations_join.side_effect = _api_error("method_not_supported_for_channel_type")
        result = await slack.internal_slack_read_channel_messages("C1")
        assert result["success"] is False
        assert "Cannot auto-join channel C1" in result["error"]

    async def test_other_error_after_join(self, client):
        client.conversations_history.side_effect = _api_error("not_in_channel")
        client.conversations_join.side_effect = _api_error("ratelimited")
        result = await slack.internal_slack_read_channel_messages("C1")
        assert result["success"] is False
        assert result["error"].startswith("Slack error after joining:")

    async def test_other_slack_error_is_reported(self, client):
        client.conversations_history.side_effect = _api_error("channel_not_found")
        result = await slack.internal_slack_read_channel_messages("C1")
        assert result["success"] is False
        assert "channel_not_found" in result["error"]
        client.conversations_join.assert_not_awaited()

    async def test_generic_error(self, client):
        client.conversations_history.side_effect = RuntimeError("boom")
        assert await slack.internal_slack_read_channel_messages("C1") == {"success": False, "error": "boom"}


class TestReadThread:
    async def test_reads_thread_with_user_cache(self, client, triage):
        client.conversations_replies.return_value = {
            "messages": [
                {"text": "parent", "user": "U1", "ts": "1"},
                {"text": "reply", "user": "U1", "ts": "2"},
                {"text": "other", "user": "U2", "ts": "3"},
            ]
        }
        client.users_info.side_effect = [{"user": {"name": "ada"}}, RuntimeError("nope")]
        ctx = {"agent_id": "a", "query": "what happened"}
        result = await slack.internal_slack_read_thread("C1", "1", runtime_context=ctx)
        assert result["success"] is True
        assert result["total_messages"] == 3
        assert result["messages"][0] == {
            "text": "parent",
            "user_id": "U1",
            "user_name": "ada",
            "timestamp": "1",
            "is_parent": True,
        }
        assert result["messages"][2]["user_name"] == "Unknown"
        assert client.users_info.await_count == 2
        assert triage.calls == [{"source": "thread", "query_context": "what happened"}]

    async def test_no_client(self):
        with patch(f"{MOD}._get_slack_client", AsyncMock(return_value=None)):
            result = await slack.internal_slack_read_thread("C1", "1")
        assert result == {"success": False, "error": "No Slack connection available"}

    async def test_slack_and_generic_errors(self, client):
        client.conversations_replies.side_effect = _api_error("thread_not_found")
        result = await slack.internal_slack_read_thread("C1", "1")
        assert result["success"] is False
        assert "thread_not_found" in result["error"]
        client.conversations_replies.side_effect = RuntimeError("boom")
        assert await slack.internal_slack_read_thread("C1", "1") == {"success": False, "error": "boom"}


class TestErrorBranches:
    @pytest.mark.parametrize("error", [_api_error("restricted"), RuntimeError("boom")])
    async def test_send_message(self, client, error):
        client.chat_postMessage.side_effect = error
        result = await slack.internal_slack_send_message("C1", "hi")
        assert result["success"] is False
        assert str(error) == result["error"]

    @pytest.mark.parametrize("error", [_api_error("is_archived"), RuntimeError("boom")])
    async def test_join_channel(self, client, error):
        client.conversations_join.side_effect = error
        result = await slack.internal_slack_join_channel("C1")
        assert result == {"success": False, "error": str(error)}

    async def test_create_channel_generic_error(self, client):
        client.conversations_create.side_effect = RuntimeError("boom")
        assert await slack.internal_slack_create_channel("new") == {"success": False, "error": "boom"}

    @pytest.mark.parametrize("error", [_api_error("not_allowed_token_type"), RuntimeError("boom")])
    async def test_search_messages(self, client, error):
        client.search_messages.side_effect = error
        result = await slack.internal_slack_search_messages("q", count=500)
        assert result == {"success": False, "error": str(error)}
        client.search_messages.assert_awaited_once_with(query="q", count=100)

    async def test_add_reaction_generic_error(self, client):
        client.reactions_add.side_effect = RuntimeError("boom")
        assert await slack.internal_slack_add_reaction("C1", "1.0", "eyes") == {"success": False, "error": "boom"}

    @pytest.mark.parametrize("error", [_api_error("missing_scope"), RuntimeError("boom")])
    async def test_find_user(self, client, error):
        client.users_list.side_effect = error
        assert await slack.internal_slack_find_user("ada") == {"success": False, "error": str(error)}

    async def test_find_user_email_lookup_failure_falls_back_to_name_search(self, client):
        client.users_lookupByEmail.side_effect = _api_error("users_not_found")
        client.users_list.return_value = {
            "members": [{"id": "U1", "name": "ada@example.com", "profile": {"email": "ada@example.com"}}]
        }
        result = await slack.internal_slack_find_user("ada@example.com")
        assert result["success"] is True
        assert result["user_id"] == "U1"

    @pytest.mark.parametrize("error", [_api_error("user_not_found"), RuntimeError("boom")])
    async def test_send_dm(self, client, error):
        client.conversations_open.side_effect = error
        assert await slack.internal_slack_send_dm("U1", "hi") == {"success": False, "error": str(error)}

    @pytest.mark.parametrize("error", [_api_error("invalid_auth"), RuntimeError("boom")])
    async def test_upload_file(self, client, error):
        client.files_upload_v2.side_effect = error
        result = await slack.internal_slack_upload_file("C1", "a.csv", file_content="a,b")
        assert result == {"success": False, "error": str(error)}


class TestSendDmCallback:
    async def _send(self, client, runtime_context, redis):
        client.conversations_open.return_value = {"channel": {"id": "D9"}}
        client.chat_postMessage.return_value = {"ts": "5.5"}
        with patch("src.config.redis.get_redis_async", return_value=redis):
            return await slack.internal_slack_send_dm(
                "U1", "hi", report_back_channel_id="C7", runtime_context=runtime_context
            )

    async def test_stores_callback_for_dict_context(self, client):
        redis = MagicMock()
        redis.set = AsyncMock()
        ctx = {"agent_id": "a1", "shared_state": {"slack_message_ts": "4.4"}}
        result = await self._send(client, ctx, redis)
        assert result["success"] is True
        assert result["message_ts"] == "5.5"
        key, payload = redis.set.await_args.args
        assert key == "slack:dm_callback:a1:D9"
        stored = json.loads(payload)
        assert stored["requester_channel_id"] == "C7"
        assert stored["request_message_ts"] == "4.4"
        assert redis.set.await_args.kwargs == {"ex": 604800}

    async def test_stores_callback_for_object_context(self, client):
        redis = MagicMock()
        redis.set = AsyncMock()
        ctx = SimpleNamespace(agent_id="a2", shared_state={"slack_message_ts": "7.7"})
        await self._send(client, ctx, redis)
        assert redis.set.await_args.args[0] == "slack:dm_callback:a2:D9"
        assert json.loads(redis.set.await_args.args[1])["request_message_ts"] == "7.7"

    async def test_redis_failure_does_not_fail_the_dm(self, client):
        redis = MagicMock()
        redis.set = AsyncMock(side_effect=RuntimeError("redis down"))
        result = await self._send(client, {"agent_id": "a1"}, redis)
        assert result["success"] is True
        assert result["message"] == "DM sent successfully"

    async def test_no_agent_id_skips_callback(self, client):
        redis = MagicMock()
        redis.set = AsyncMock()
        result = await self._send(client, {}, redis)
        assert result["success"] is True
        redis.set.assert_not_awaited()


class TestHealImageBlocks:
    async def test_other_errors_not_healed(self):
        assert (
            await slack._heal_unreachable_image_blocks([], _api_error("channel_not_found"), MagicMock(), "C1", None)
            is None
        )
        err = _api_error("invalid_blocks", errors=["unrelated problem"])
        assert await slack._heal_unreachable_image_blocks([], err, MagicMock(), "C1", None) is None

    async def test_storage_unavailable(self):
        err = _api_error("invalid_blocks", errors=["downloading image failed [json-pointer:/blocks/0/image_url]"])
        with patch(f"{MOD}.get_s3_storage", side_effect=RuntimeError("no s3")):
            assert await slack._heal_unreachable_image_blocks([{}], err, MagicMock(), "C1", None) is None

    async def test_heals_only_own_reachable_blocks(self):
        blocks = [
            {"type": "image", "image_url": "https://s3/own.png?sig=1", "alt_text": "Chart"},
            "not-a-dict",
            {"type": "image"},
            {"type": "image", "image_url": "https://s3/upload-fails.png"},
            {"type": "image", "image_url": "https://elsewhere/x.png"},
        ]
        err = _api_error(
            "invalid_blocks", errors=[f"failed [json-pointer:/blocks/{i}/image_url]" for i in (0, 1, 2, 3, 4, 9)]
        )
        s3 = MagicMock()
        s3.download_if_own_url = AsyncMock(side_effect=lambda url, tenant: None if "elsewhere" in url else b"png")

        def upload(**kwargs):
            if kwargs["filename"] != "own.png":
                raise RuntimeError("upload rejected")
            return {}

        api = MagicMock()
        api.files_upload_v2 = AsyncMock(side_effect=upload)
        with patch(f"{MOD}.get_s3_storage", return_value=s3):
            healed = await slack._heal_unreachable_image_blocks(blocks, err, api, "C1", "1.1", tenant=TENANT)
        assert healed == blocks[1:]
        ok_call = [c for c in api.files_upload_v2.await_args_list if c.kwargs["filename"] == "own.png"][0]
        assert ok_call.kwargs == {
            "channel": "C1",
            "content": b"png",
            "filename": "own.png",
            "title": "Chart",
            "thread_ts": "1.1",
        }
        assert s3.download_if_own_url.await_args.kwargs == {"tenant": TENANT}


class TestPostBlocks:
    async def test_invalid_json(self, client):
        result = await slack.internal_slack_post_blocks("C1", "{not json")
        assert result["success"] is False
        assert result["error"].startswith("Invalid blocks JSON:")

    async def test_blocks_must_be_array(self, client):
        result = await slack.internal_slack_post_blocks("C1", '{"type": "section"}')
        assert result == {"success": False, "error": "blocks must be a JSON array"}
        client.chat_postMessage.assert_not_awaited()

    async def test_generic_error(self, client):
        client.chat_postMessage.side_effect = RuntimeError("boom")
        assert await slack.internal_slack_post_blocks("C1", "[]") == {"success": False, "error": "boom"}


class TestUploadFile:
    async def test_title_and_comment_passed_and_legacy_sdk_fallback(self, client):
        client.files_upload_v2.side_effect = AttributeError("no v2")
        client.files_upload.return_value = {"file": {"id": "F1", "permalink": "https://slack/f"}}
        result = await slack.internal_slack_upload_file(
            "C1", "report.CSV", file_content="a,b", title="Report", initial_comment="Here you go"
        )
        assert result["success"] is True
        assert result["file_id"] == "F1"
        kwargs = client.files_upload.await_args.kwargs
        assert kwargs["channels"] == "C1"
        assert kwargs["title"] == "Report"
        assert kwargs["initial_comment"] == "Here you go"
        assert kwargs["filetype"] == "csv"
        assert kwargs["content"] == "a,b"
