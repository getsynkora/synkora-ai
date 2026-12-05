"""Tests for the tool-registry wrappers that carry real logic (not just argument forwarding)."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.agents.tool_registrations import browser_tools_registry
from src.services.agents.tool_registrations.document_tools_registry import register_document_tools
from src.services.agents.tool_registrations.email_tools_registry import register_email_tools
from src.services.agents.tool_registrations.recall_tools_registry import register_recall_tools

TENANT_ID = uuid.UUID("11111111-2222-3333-4444-555555555555")


def _wrappers(register_fn) -> dict:
    registry = MagicMock()
    register_fn(registry)
    return {call.kwargs["name"]: call.kwargs["function"] for call in registry.register_tool.call_args_list}


# ---------------------------------------------------------------------------
# browser: session scoping
# ---------------------------------------------------------------------------


class TestBrowserResolveSessionId:
    def _ctx(self, **overrides):
        base = {"tenant_id": TENANT_ID, "conversation_id": "conv-1", "agent_id": "agent-1", "user_id": "user-1"}
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_requires_runtime_context(self):
        with pytest.raises(ValueError, match="Verified tenant context is required"):
            browser_tools_registry._resolve_session_id({}, None)

    def test_requires_tenant_id(self):
        with pytest.raises(ValueError, match="Verified tenant context is required"):
            browser_tools_registry._resolve_session_id({}, self._ctx(tenant_id=None))

    def test_is_deterministic_and_opaque(self):
        first = browser_tools_registry._resolve_session_id({"session_id": "work"}, self._ctx())
        second = browser_tools_registry._resolve_session_id({"session_id": "work"}, self._ctx())
        assert first == second
        assert first.startswith("scoped-")
        assert "work" not in first
        assert len(first) == len("scoped-") + 64

    def test_missing_label_is_the_default_session(self):
        assert browser_tools_registry._resolve_session_id(
            {}, self._ctx()
        ) == browser_tools_registry._resolve_session_id({"session_id": "default"}, self._ctx())

    @pytest.mark.parametrize(
        "override",
        [
            {"tenant_id": uuid.UUID(int=9)},
            {"conversation_id": "conv-2"},
            {"agent_id": "agent-2"},
            {"user_id": "user-2"},
        ],
    )
    def test_same_label_is_isolated_per_principal(self, override):
        kwargs = {"session_id": "shared-label"}
        assert browser_tools_registry._resolve_session_id(
            kwargs, self._ctx()
        ) != browser_tools_registry._resolve_session_id(kwargs, self._ctx(**override))

    def test_missing_conversation_falls_back_to_background_scope(self):
        no_conversation = browser_tools_registry._resolve_session_id({}, self._ctx(conversation_id=None))
        background = browser_tools_registry._resolve_session_id({}, self._ctx(conversation_id="background"))
        assert no_conversation == background

    async def test_interactive_wrapper_refuses_to_run_without_tenant(self, monkeypatch):
        from src.services.agents.internal_tools import browser_interactive

        navigate = AsyncMock()
        monkeypatch.setattr(browser_interactive, "internal_browser_navigate", navigate)
        wrappers = _wrappers(browser_tools_registry.register_browser_tools)

        with pytest.raises(ValueError, match="Verified tenant context is required"):
            await wrappers["internal_browser_navigate"](config=None, url="https://example.com")
        navigate.assert_not_awaited()


# ---------------------------------------------------------------------------
# recall: meeting bot gating
# ---------------------------------------------------------------------------


class TestRecallSendBotWrapper:
    @pytest.fixture
    def send_bot(self, monkeypatch):
        from src.services.agents.internal_tools import recall_tools

        mock = AsyncMock(return_value={"success": True, "bot_id": "bot-1"})
        monkeypatch.setattr(recall_tools, "internal_recall_send_bot", mock)
        return mock

    @staticmethod
    def _ctx(metadata):
        return SimpleNamespace(agent=SimpleNamespace(agent_metadata=metadata))

    @pytest.mark.parametrize(
        "metadata",
        [None, {}, {"voice_meetings_config": None}, {"voice_meetings_config": {"meeting_bot": {"enabled": False}}}],
    )
    async def test_rejected_when_meeting_bot_not_enabled(self, send_bot, metadata):
        wrapper = _wrappers(register_recall_tools)["internal_recall_send_bot"]

        result = await wrapper(config={"_runtime_context": self._ctx(metadata)}, meeting_url="https://meet/x")

        assert result["success"] is False
        assert "not enabled" in result["error"]
        send_bot.assert_not_awaited()

    async def test_configured_bot_name_wins_over_model_argument(self, send_bot):
        wrapper = _wrappers(register_recall_tools)["internal_recall_send_bot"]
        ctx = self._ctx({"voice_meetings_config": {"meeting_bot": {"enabled": True, "bot_name": "Notetaker"}}})
        config = {"_runtime_context": ctx}

        result = await wrapper(config=config, meeting_url="https://meet/x", bot_name="Model Pick", join_at="soon")

        assert result == {"success": True, "bot_id": "bot-1"}
        send_bot.assert_awaited_once_with(
            meeting_url="https://meet/x", bot_name="Notetaker", join_at="soon", runtime_context=ctx, config=config
        )

    async def test_model_bot_name_used_when_none_configured(self, send_bot):
        wrapper = _wrappers(register_recall_tools)["internal_recall_send_bot"]
        ctx = self._ctx({"voice_meetings_config": {"meeting_bot": {"enabled": True}}})

        await wrapper(config={"_runtime_context": ctx}, meeting_url="https://meet/x", bot_name="Model Pick")

        assert send_bot.await_args.kwargs["bot_name"] == "Model Pick"

    async def test_without_runtime_context_uses_default_bot_name(self, send_bot):
        wrapper = _wrappers(register_recall_tools)["internal_recall_send_bot"]

        await wrapper(config=None, meeting_url="https://meet/x")

        assert send_bot.await_args.kwargs["bot_name"] == "AI Assistant"
        assert send_bot.await_args.kwargs["runtime_context"] is None


# ---------------------------------------------------------------------------
# document: required content
# ---------------------------------------------------------------------------


class TestDocumentPdfWrapper:
    @pytest.mark.parametrize("kwargs", [{}, {"content": None}])
    async def test_missing_content_is_reported_without_calling_tool(self, monkeypatch, kwargs):
        from src.services.agents.internal_tools import document_tools

        generate = AsyncMock()
        monkeypatch.setattr(document_tools, "internal_generate_pdf", generate)
        wrapper = _wrappers(register_document_tools)["internal_generate_pdf"]

        result = await wrapper(config={}, **kwargs)

        assert result["success"] is False
        assert result["error"] == "Missing required parameter: 'content'"
        generate.assert_not_awaited()


# ---------------------------------------------------------------------------
# email: redacted recipient + stored newsletter body resolution
# ---------------------------------------------------------------------------


class TestSendEmailWrapper:
    BODY_KEY = f"email_body:{TENANT_ID}:0123456789abcdef"

    @pytest.fixture
    def send_email(self, monkeypatch):
        from src.services.agents.internal_tools import email_tools

        mock = AsyncMock(return_value={"success": True})
        monkeypatch.setattr(email_tools, "internal_send_email", mock)
        return mock

    @pytest.fixture
    def redis(self, monkeypatch):
        client = MagicMock()
        client.get = AsyncMock(return_value=None)
        client.delete = AsyncMock()
        monkeypatch.setattr("src.config.redis.get_redis_async", lambda: client)
        return client

    @pytest.fixture
    def s3(self, monkeypatch):
        storage = MagicMock()
        storage.download_file.side_effect = lambda key: f"bytes:{key}".encode()
        monkeypatch.setattr("src.services.storage.s3_storage.get_s3_storage", lambda: storage)
        return storage

    @staticmethod
    def _ctx(shared_state=None, tenant_id=TENANT_ID):
        return SimpleNamespace(shared_state=shared_state, tenant_id=tenant_id)

    @staticmethod
    def _wrapper():
        return _wrappers(register_email_tools)["internal_send_email"]

    async def test_plain_call_forwards_arguments_unchanged(self, send_email, redis):
        ctx = self._ctx()
        config = {"_runtime_context": ctx}

        result = await self._wrapper()(
            config=config, to_email="a@b.co", subject="Hi", body="plain text", cc=["c@d.co"], from_name="Bot"
        )

        assert result == {"success": True}
        send_email.assert_awaited_once_with(
            to_email="a@b.co",
            subject="Hi",
            body="plain text",
            html=False,
            from_email=None,
            from_name="Bot",
            cc=["c@d.co"],
            bcc=None,
            runtime_context=ctx,
            config=config,
        )
        redis.get.assert_not_awaited()

    async def test_redacted_recipient_resolved_from_task_config(self, send_email, redis):
        ctx = self._ctx(shared_state={"task_config": {"recipient_email": "real@user.io"}})

        await self._wrapper()(config={"_runtime_context": ctx}, to_email="[EMAIL_REDACTED]", subject="s", body="b")

        assert send_email.await_args.kwargs["to_email"] == "real@user.io"

    @pytest.mark.parametrize("shared_state", [None, {}, {"task_config": {}}, {"task_config": {"other": "x"}}])
    async def test_redacted_recipient_left_as_is_when_unresolvable(self, send_email, redis, shared_state):
        ctx = self._ctx(shared_state=shared_state)

        await self._wrapper()(config={"_runtime_context": ctx}, to_email="[EMAIL_REDACTED]", subject="s", body="b")

        assert send_email.await_args.kwargs["to_email"] == "[EMAIL_REDACTED]"

    async def test_redacted_recipient_without_runtime_context(self, send_email, redis):
        await self._wrapper()(config=None, to_email="[EMAIL_REDACTED]", subject="s", body=None)

        assert send_email.await_args.kwargs["to_email"] == "[EMAIL_REDACTED]"
        assert send_email.await_args.kwargs["body"] is None

    async def test_stored_body_is_expanded_with_tenant_attachments(self, send_email, redis, s3):
        redis.get.return_value = json.dumps(
            {
                "html": "<h1>News</h1>",
                "pdf_s3_key": f"newsletters/{TENANT_ID}/issue.pdf",
                "image_s3_key": f"newsletters/{TENANT_ID}/issue.jpg",
            }
        )
        ctx = self._ctx()

        await self._wrapper()(
            config={"_runtime_context": ctx, "x": 1}, to_email="a@b.co", subject="s", body=self.BODY_KEY
        )

        sent = send_email.await_args.kwargs
        assert sent["body"] == "<h1>News</h1>"
        assert sent["html"] is True
        assert sent["config"]["apply_branding"] is False
        assert sent["config"]["x"] == 1
        assert sent["config"]["attachments"] == [
            {
                "filename": "newsletter.pdf",
                "content": f"bytes:newsletters/{TENANT_ID}/issue.pdf".encode(),
                "content_type": "application/pdf",
            },
            {
                "filename": "newsletter-preview.jpg",
                "content": f"bytes:newsletters/{TENANT_ID}/issue.jpg".encode(),
                "content_type": "image/jpeg",
            },
        ]
        redis.get.assert_awaited_once_with(self.BODY_KEY)
        redis.delete.assert_awaited_once_with(self.BODY_KEY)

    async def test_stored_body_skips_foreign_and_failing_attachments(self, send_email, redis, s3):
        redis.get.return_value = json.dumps(
            {
                "html": "<p>x</p>",
                "pdf_s3_key": "newsletters/some-other-tenant/issue.pdf",
                "image_s3_key": f"newsletters/{TENANT_ID}/issue.jpg",
            }
        )
        s3.download_file.side_effect = RuntimeError("s3 down")

        await self._wrapper()(
            config={"_runtime_context": {"tenant_id": str(TENANT_ID)}},
            to_email="a@b.co",
            subject="s",
            body=self.BODY_KEY,
        )

        sent = send_email.await_args.kwargs
        assert sent["body"] == "<p>x</p>"
        assert sent["config"]["attachments"] is None
        s3.download_file.assert_called_once_with(f"newsletters/{TENANT_ID}/issue.jpg")

    async def test_stored_body_key_of_another_tenant_is_sent_literally(self, send_email, redis):
        ctx = self._ctx(tenant_id=uuid.UUID(int=7))
        config = {"_runtime_context": ctx}

        await self._wrapper()(config=config, to_email="a@b.co", subject="s", body=self.BODY_KEY)

        sent = send_email.await_args.kwargs
        assert sent["body"] == self.BODY_KEY
        assert sent["html"] is False
        assert sent["config"] is config
        redis.get.assert_not_awaited()

    @pytest.mark.parametrize("raw", [None, json.dumps(["not", "a", "dict"]), json.dumps({"html": ""}), "{not json"])
    async def test_unusable_stored_payload_falls_back_to_literal_body(self, send_email, redis, raw):
        redis.get.return_value = raw

        await self._wrapper()(
            config={"_runtime_context": self._ctx()}, to_email="a@b.co", subject="s", body=self.BODY_KEY, html=True
        )

        sent = send_email.await_args.kwargs
        assert sent["body"] == self.BODY_KEY
        assert sent["html"] is True
        assert "attachments" not in sent["config"]
        redis.delete.assert_not_awaited()

    async def test_stored_body_without_files_has_no_attachments(self, send_email, redis, s3):
        redis.get.return_value = json.dumps({"html": "<p>only html</p>"})

        await self._wrapper()(
            config={"_runtime_context": self._ctx()}, to_email="a@b.co", subject="s", body=self.BODY_KEY
        )

        sent = send_email.await_args.kwargs
        assert sent["body"] == "<p>only html</p>"
        assert sent["config"]["attachments"] is None
        s3.download_file.assert_not_called()
