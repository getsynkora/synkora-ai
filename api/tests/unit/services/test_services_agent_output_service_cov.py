"""Unit tests for src/services/agent_output_service.py (HTTP, email and DB mocked)."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models import AgentOutputDelivery, DeliveryStatus, OutputProvider
from src.services import agent_output_service as mod
from src.services.agent_output_service import (
    AgentOutputService,
    DiscordOutputProvider,
    EmailOutputProvider,
    MSTeamsOutputProvider,
    OutputFormatter,
    SlackOutputProvider,
    WebhookOutputProvider,
)

TENANT_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()


def _http_response(status_code=200, text="ok", json_data=None):
    response = MagicMock()
    response.status_code = status_code
    response.text = text
    response.json.return_value = json_data or {}
    return response


def _httpx_client(response):
    client = MagicMock()
    client.post = AsyncMock(return_value=response)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return client, ctx


# --------------------------------------------------------------------------- formatting


class TestOutputFormatter:
    def test_no_template_returns_response(self):
        assert OutputFormatter.format_output(None, "raw", {}) == "raw"
        assert OutputFormatter.format_output("", "raw", {}) == "raw"

    def test_template_rendering_with_context(self):
        rendered = OutputFormatter.format_output("[{{ agent_name }}] {{ response }}", "done", {"agent_name": "Bot"})
        assert rendered == "[Bot] done"

    def test_html_is_autoescaped(self):
        assert OutputFormatter.format_output("{{ response }}", "<b>x</b>", {}) == "&lt;b&gt;x&lt;/b&gt;"

    def test_template_errors_fall_back_to_raw_response(self):
        assert OutputFormatter.format_output("{% if %}", "raw", {}) == "raw"

    def test_sandbox_blocks_dangerous_attribute_access(self):
        template = "{{ response.__class__.__mro__[1].__subclasses__() }}"
        assert OutputFormatter.format_output(template, "raw", {}) == "raw"


class TestHtmlHelpers:
    def test_markdown_to_html(self):
        html = mod._markdown_to_html("# Title\n\n- a\n- b\n\n| h |\n|---|\n| c |")
        assert "<h1>Title</h1>" in html
        assert "<li>a</li>" in html
        assert "<table>" in html

    def test_email_wrapper_escapes_agent_name_and_subject(self):
        html = mod._build_agent_email_html("<p>body</p>", agent_name="<Bot>", subject='Report "Q1"')
        assert "<p>body</p>" in html
        assert "&lt;Bot&gt;" in html
        assert "<Bot>" not in html
        assert "<title>Report &quot;Q1&quot;</title>" in html


# --------------------------------------------------------------------------- providers


class TestSlackOutputProvider:
    async def _send(self, response, **kwargs):
        client, ctx = _httpx_client(response)
        with (
            patch.object(mod.httpx, "AsyncClient", return_value=ctx),
            patch.object(mod, "create_slack_blocks", return_value=[{"type": "section"}]) as blocks,
            patch.object(mod, "format_text_for_slack", return_value="x" * 300),
        ):
            result = await SlackOutputProvider.send(**kwargs)
        blocks.assert_called_once_with(kwargs["message"])
        return result, client

    async def test_requires_a_credential(self):
        with pytest.raises(ValueError, match="Either oauth_app or slack_bot"):
            await SlackOutputProvider.send(None, {"channel_id": "C1"}, "hi")

    async def test_requires_token(self):
        app = SimpleNamespace(auth_method="oauth", access_token=None, api_token=None)
        with pytest.raises(ValueError, match="No Slack token"):
            await SlackOutputProvider.send(app, {"channel_id": "C1"}, "hi")

    async def test_requires_channel(self):
        app = SimpleNamespace(auth_method="oauth", access_token="xoxb-1", api_token=None)
        with pytest.raises(ValueError, match="No channel_id"):
            await SlackOutputProvider.send(app, {}, "hi")

    async def test_oauth_access_token_is_used(self):
        app = SimpleNamespace(auth_method="oauth", access_token="xoxb-oauth", api_token="unused")
        response = _http_response(json_data={"ok": True, "ts": "171.1", "channel": "C1"})
        result, client = await self._send(response, oauth_app=app, config={"channel_id": "C1"}, message="hi")
        assert result == {"success": True, "message_ts": "171.1", "channel": "C1"}
        kwargs = client.post.await_args.kwargs
        assert client.post.await_args.args[0] == "https://slack.com/api/chat.postMessage"
        assert kwargs["headers"]["Authorization"] == "Bearer xoxb-oauth"
        assert kwargs["json"]["channel"] == "C1"
        assert kwargs["json"]["blocks"] == [{"type": "section"}]
        assert len(kwargs["json"]["text"]) == 150
        assert kwargs["json"]["unfurl_links"] is False

    async def test_api_token_auth_method(self):
        app = SimpleNamespace(auth_method="api_token", access_token="unused", api_token="xoxb-api")
        response = _http_response(json_data={"ok": True})
        _, client = await self._send(response, oauth_app=app, config={"channel_id": "C1"}, message="hi")
        assert client.post.await_args.kwargs["headers"]["Authorization"] == "Bearer xoxb-api"

    async def test_slack_bot_token_is_decrypted(self):
        bot = SimpleNamespace(slack_bot_token="encrypted")
        response = _http_response(json_data={"ok": True})
        with patch.object(mod, "decrypt_value", return_value="xoxb-bot") as decrypt:
            _, client = await self._send(
                response, oauth_app=None, config={"channel_id": "C1"}, message="hi", slack_bot=bot
            )
        decrypt.assert_called_once_with("encrypted")
        assert client.post.await_args.kwargs["headers"]["Authorization"] == "Bearer xoxb-bot"

    async def test_slack_bot_plaintext_token_fallback(self):
        bot = SimpleNamespace(slack_bot_token="xoxb-plain")
        response = _http_response(json_data={"ok": True})
        with patch.object(mod, "decrypt_value", side_effect=ValueError("not encrypted")):
            _, client = await self._send(
                response, oauth_app=None, config={"channel_id": "C1"}, message="hi", slack_bot=bot
            )
        assert client.post.await_args.kwargs["headers"]["Authorization"] == "Bearer xoxb-plain"

    async def test_slack_api_error_raises(self):
        app = SimpleNamespace(auth_method="oauth", access_token="xoxb-1", api_token=None)
        response = _http_response(json_data={"ok": False, "error": "channel_not_found"})
        with pytest.raises(Exception, match="Slack API error: channel_not_found"):
            await self._send(response, oauth_app=app, config={"channel_id": "C1"}, message="hi")


class TestEmailOutputProvider:
    def _email_service(self):
        service = MagicMock()
        service.send_email = AsyncMock(side_effect=lambda **kw: {"success": True, "to": kw["to_email"]})
        return service

    async def test_requires_recipients(self):
        with pytest.raises(ValueError, match="No recipients"):
            await EmailOutputProvider.send(None, {}, "hi", db=MagicMock())

    async def test_requires_db(self):
        with pytest.raises(ValueError, match="Database session required"):
            await EmailOutputProvider.send(None, {"recipients": ["a@b.c"]}, "hi")

    async def test_markdown_is_wrapped_in_default_template(self):
        service = self._email_service()
        db = MagicMock()
        config = {"recipients": ["a@b.c", "d@e.f"], "subject_template": "Daily", "agent_name": "Reporter"}
        with patch("src.services.integrations.email_service.EmailService", return_value=service) as service_cls:
            result = await EmailOutputProvider.send(
                None, config, "# Heading\n\n**bold** text", db=db, tenant_id=TENANT_ID
            )
        service_cls.assert_called_once_with(db)
        assert result["success"] is True
        assert result["recipients"] == ["a@b.c", "d@e.f"]
        assert [r["to"] for r in result["results"]] == ["a@b.c", "d@e.f"]
        assert result["message_id"].startswith("email_")
        kwargs = service.send_email.await_args_list[0].kwargs
        assert kwargs["subject"] == "Daily"
        assert kwargs["tenant_id"] == TENANT_ID
        assert "<h1>Heading</h1>" in kwargs["html_content"]
        assert "Generated by Reporter" in kwargs["html_content"]
        assert kwargs["text_content"] == "Heading\n\nbold text"

    async def test_html_message_is_not_converted(self):
        service = self._email_service()
        with (
            patch("src.services.integrations.email_service.EmailService", return_value=service),
            patch.object(mod, "_markdown_to_html") as to_html,
        ):
            await EmailOutputProvider.send(None, {"recipients": ["a@b.c"]}, "  <p>ready</p>", db=MagicMock())
        to_html.assert_not_called()
        kwargs = service.send_email.await_args.kwargs
        assert "<p>ready</p>" in kwargs["html_content"]
        assert kwargs["subject"] == "Agent Response"

    async def test_agent_email_template_is_applied(self):
        service = self._email_service()
        db = MagicMock()
        template = object()
        config = {"recipients": ["a@b.c"], "agent_id": str(AGENT_ID), "tenant_id": str(TENANT_ID)}
        with (
            patch("src.services.integrations.email_service.EmailService", return_value=service),
            patch(
                "src.services.email.email_template_apply_service.resolve_agent_email_template",
                AsyncMock(return_value=template),
            ) as resolve,
            patch(
                "src.services.email.email_template_apply_service.apply_template_to_html",
                AsyncMock(return_value=("<html>branded</html>", "ignored")),
            ) as apply,
        ):
            await EmailOutputProvider.send(None, config, "hello", db=db, tenant_id=TENANT_ID)
        resolve.assert_awaited_once_with(AGENT_ID, db, tenant_id=TENANT_ID)
        assert apply.await_args.args[1] is template
        assert apply.await_args.kwargs["tenant_id"] == TENANT_ID
        assert service.send_email.await_args.kwargs["html_content"] == "<html>branded</html>"

    async def test_template_failure_falls_back_to_default_wrapper(self):
        service = self._email_service()
        config = {"recipients": ["a@b.c"], "agent_id": str(AGENT_ID)}
        with (
            patch("src.services.integrations.email_service.EmailService", return_value=service),
            patch(
                "src.services.email.email_template_apply_service.resolve_agent_email_template",
                AsyncMock(side_effect=RuntimeError("template store down")),
            ),
        ):
            result = await EmailOutputProvider.send(None, config, "hello", db=MagicMock())
        assert result["success"] is True
        assert "Agent Output" in service.send_email.await_args.kwargs["html_content"]

    async def test_no_template_configured_uses_default_wrapper(self):
        service = self._email_service()
        config = {"recipients": ["a@b.c"], "agent_id": str(AGENT_ID)}
        with (
            patch("src.services.integrations.email_service.EmailService", return_value=service),
            patch(
                "src.services.email.email_template_apply_service.resolve_agent_email_template",
                AsyncMock(return_value=None),
            ),
            patch("src.services.email.email_template_apply_service.apply_template_to_html", AsyncMock()) as apply,
        ):
            await EmailOutputProvider.send(None, config, "hello", db=MagicMock())
        apply.assert_not_awaited()
        assert "Agent Output" in service.send_email.await_args.kwargs["html_content"]


class TestWebhookLikeProviders:
    async def test_webhook_requires_url(self):
        with pytest.raises(ValueError, match="No webhook URL"):
            await WebhookOutputProvider.send(None, {}, "hi")

    async def test_webhook_payload(self):
        request = AsyncMock(return_value=_http_response(status_code=202, text="y" * 800))
        config = {"url": "https://hooks.example/x", "method": "put", "headers": {"X-Key": "1"}}
        with patch("src.services.security.public_http.request_checked_url", request):
            result = await WebhookOutputProvider.send(None, config, "**Done** #1")
        assert result == {"success": True, "status_code": 202, "response_body": "y" * 500}
        assert request.await_args.args == ("PUT", "https://hooks.example/x")
        kwargs = request.await_args.kwargs
        assert kwargs["headers"] == {"X-Key": "1"}
        assert kwargs["json"]["message"]["markdown"] == "**Done** #1"
        assert kwargs["json"]["message"]["plain_text"] == "Done 1"
        assert "<strong>Done</strong>" in kwargs["json"]["message"]["html"]
        assert kwargs["json"]["timestamp"]

    async def test_webhook_http_error_propagates(self):
        response = _http_response(status_code=500)
        response.raise_for_status.side_effect = RuntimeError("500 Server Error")
        with patch("src.services.security.public_http.request_checked_url", AsyncMock(return_value=response)):
            with pytest.raises(RuntimeError, match="500 Server Error"):
                await WebhookOutputProvider.send(None, {"url": "https://hooks.example/x"}, "hi")

    async def test_discord_requires_webhook_url(self):
        with pytest.raises(ValueError, match="No Discord webhook_url"):
            await DiscordOutputProvider.send(None, {}, "hi")

    async def test_discord_truncates_to_2000_chars(self):
        request = AsyncMock(return_value=_http_response(status_code=204))
        with patch("src.services.security.public_http.request_checked_url", request):
            result = await DiscordOutputProvider.send(
                None, {"webhook_url": "https://discord.com/api/webhooks/1", "username": "Synk"}, "z" * 2500
            )
        assert result == {"success": True, "status_code": 204}
        assert request.await_args.args == ("POST", "https://discord.com/api/webhooks/1")
        assert request.await_args.kwargs["json"] == {"content": "z" * 2000, "username": "Synk"}

    async def test_discord_default_username(self):
        request = AsyncMock(return_value=_http_response())
        with patch("src.services.security.public_http.request_checked_url", request):
            await DiscordOutputProvider.send(None, {"webhook_url": "https://discord.com/api/webhooks/1"}, "hi")
        assert request.await_args.kwargs["json"]["username"] == "Agent"

    async def test_teams_requires_webhook_url(self):
        with pytest.raises(ValueError, match="No MS Teams webhook_url"):
            await MSTeamsOutputProvider.send(None, {}, "hi")

    async def test_teams_sends_adaptive_card(self):
        request = AsyncMock(return_value=_http_response(status_code=200))
        with patch("src.services.security.public_http.request_checked_url", request):
            result = await MSTeamsOutputProvider.send(None, {"webhook_url": "https://x.webhook.office.com/1"}, "hello")
        assert result == {"success": True, "status_code": 200}
        attachment = request.await_args.kwargs["json"]["attachments"][0]
        assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
        assert attachment["content"]["body"] == [{"type": "TextBlock", "text": "hello", "wrap": True}]


# --------------------------------------------------------------------------- service


def _scalar(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    res.scalars.return_value.all.return_value = value if isinstance(value, list) else []
    return res


class _Db:
    """Async session double that applies column defaults on flush like the real session does."""

    def __init__(self, *results):
        self.added = []
        self.execute = AsyncMock(side_effect=[_scalar(r) for r in results])
        self.commit = AsyncMock()
        self.add = self.added.append

    async def flush(self):
        for obj in self.added:
            if isinstance(obj, AgentOutputDelivery) and obj.attempt_count is None:
                obj.attempt_count = 0


def _output_config(provider=OutputProvider.WEBHOOK, **kw):
    defaults = {
        "id": uuid.uuid4(),
        "agent_id": AGENT_ID,
        "tenant_id": TENANT_ID,
        "provider": provider,
        "output_template": None,
        "oauth_app_id": None,
        "slack_bot_id": None,
        "config": {"url": "https://hooks.example/x"},
        "max_retries": 3,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _service(db, provider_result=None, provider_error=None):
    service = AgentOutputService(db)
    fake = MagicMock()
    fake.send = AsyncMock(
        return_value=provider_result or {"success": True, "message_id": "m-1"}, side_effect=provider_error
    )
    service.providers = dict.fromkeys(OutputProvider, fake)
    return service, fake


class TestGetEnabledOutputs:
    async def test_default_providers_registered(self):
        service = AgentOutputService(MagicMock())
        assert set(service.providers) == set(OutputProvider)
        assert isinstance(service.providers[OutputProvider.SLACK], SlackOutputProvider)

    @pytest.mark.parametrize(
        ("trigger", "expected", "unexpected"),
        [
            ("webhook", "send_on_webhook_trigger", "send_on_chat_completion"),
            ("chat", "send_on_chat_completion", "send_on_webhook_trigger"),
        ],
    )
    async def test_trigger_filter(self, trigger, expected, unexpected):
        configs = [_output_config()]
        db = _Db(configs)
        assert await AgentOutputService(db).get_enabled_outputs(AGENT_ID, trigger) == configs
        where = str(db.execute.await_args.args[0]).split("WHERE", 1)[1]
        assert expected in where
        assert unexpected not in where
        assert "is_enabled" in where

    async def test_other_trigger_only_filters_enabled(self):
        db = _Db([])
        assert await AgentOutputService(db).get_enabled_outputs(AGENT_ID, "manual") == []
        where = str(db.execute.await_args.args[0]).split("WHERE", 1)[1]
        assert "send_on" not in where


class TestSendOutputs:
    async def test_sends_to_every_enabled_output(self):
        service, _ = _service(_Db())
        configs = [_output_config(), _output_config()]
        event_id = uuid.uuid4()
        with (
            patch.object(service, "get_enabled_outputs", AsyncMock(return_value=configs)) as enabled,
            patch.object(service, "_send_single_output", AsyncMock(side_effect=["d1", "d2"])) as single,
        ):
            result = await service.send_outputs(AGENT_ID, "resp", {"k": 1}, event_id, trigger_type="chat")
        assert result == ["d1", "d2"]
        enabled.assert_awaited_once_with(AGENT_ID, "chat")
        assert single.await_args_list[0].args == (configs[0], "resp", {"k": 1}, event_id)

    async def test_webhook_delivery_success(self):
        db = _Db()
        service, provider = _service(db)
        config = _output_config(output_template="{{ agent_name }}: {{ response }}")
        event_id = uuid.uuid4()
        delivery = await service._send_single_output(config, "done", {"agent_name": "Bot"}, event_id)
        assert delivery in db.added
        assert delivery.status == DeliveryStatus.DELIVERED
        assert delivery.formatted_output == "Bot: done"
        assert delivery.raw_response == "done"
        assert delivery.attempt_count == 1
        assert delivery.webhook_event_id == event_id
        assert delivery.output_config_id == config.id
        assert delivery.provider_message_id == "m-1"
        assert delivery.delivered_at is not None
        provider.send.assert_awaited_once_with(None, config.config, "Bot: done")
        db.commit.assert_awaited_once()

    async def test_slack_delivery_uses_oauth_app_and_bot(self):
        oauth_app = SimpleNamespace(provider="Slack")
        bot = SimpleNamespace(slack_bot_token="t")
        db = _Db(oauth_app, bot)
        service, provider = _service(db, provider_result={"success": True, "message_ts": "171.5"})
        config = _output_config(
            OutputProvider.SLACK, oauth_app_id=7, slack_bot_id=uuid.uuid4(), config={"channel_id": "C1"}
        )
        delivery = await service._send_single_output(config, "hi", {})
        assert delivery.status == DeliveryStatus.DELIVERED
        assert delivery.provider_message_id == "171.5"
        provider.send.assert_awaited_once_with(oauth_app, {"channel_id": "C1"}, "hi", slack_bot=bot)

    async def test_email_delivery_adds_agent_context(self):
        db = _Db()
        service, provider = _service(db)
        config = _output_config(OutputProvider.EMAIL, config={"recipients": ["a@b.c"]})
        await service._send_single_output(config, "hi", {"agent_name": "Reporter"})
        args, kwargs = provider.send.await_args
        assert args[1] == {
            "recipients": ["a@b.c"],
            "agent_name": "Reporter",
            "agent_id": str(AGENT_ID),
            "tenant_id": str(TENANT_ID),
        }
        assert kwargs == {"db": db, "tenant_id": TENANT_ID}

    async def test_credential_from_other_tenant_fails_delivery(self):
        db = _Db(None)
        service, provider = _service(db)
        delivery = await service._send_single_output(_output_config(OutputProvider.SLACK, oauth_app_id=7), "hi", {})
        assert delivery.status == DeliveryStatus.FAILED
        assert delivery.error_message == "Output credential is unavailable in this tenant"
        assert delivery.error_details["error_type"] == "ValueError"
        provider.send.assert_not_awaited()
        db.commit.assert_awaited_once()

    async def test_credential_provider_mismatch_fails_delivery(self):
        db = _Db(SimpleNamespace(provider="github"))
        service, provider = _service(db)
        delivery = await service._send_single_output(_output_config(OutputProvider.SLACK, oauth_app_id=7), "hi", {})
        assert delivery.status == DeliveryStatus.FAILED
        assert delivery.error_message == "Output credential provider does not match"
        provider.send.assert_not_awaited()

    async def test_missing_slack_bot_fails_delivery(self):
        db = _Db(None)
        service, provider = _service(db)
        config = _output_config(OutputProvider.SLACK, slack_bot_id=uuid.uuid4())
        delivery = await service._send_single_output(config, "hi", {})
        assert delivery.status == DeliveryStatus.FAILED
        assert "unavailable in this tenant" in delivery.error_message
        provider.send.assert_not_awaited()

    async def test_unknown_provider_fails_delivery(self):
        db = _Db()
        service, _ = _service(db)
        service.providers = {}
        delivery = await service._send_single_output(_output_config(), "hi", {})
        assert delivery.status == DeliveryStatus.FAILED
        assert "Unknown provider" in delivery.error_message

    async def test_provider_exception_is_recorded(self):
        db = _Db()
        service, _ = _service(db, provider_error=ConnectionError("hook unreachable"))
        delivery = await service._send_single_output(_output_config(), "hi", {})
        assert delivery.status == DeliveryStatus.FAILED
        assert delivery.error_message == "hook unreachable"
        assert delivery.error_details["error_type"] == "ConnectionError"
        assert "Traceback" in delivery.error_details["traceback"]
        assert delivery.delivered_at is None


class TestRetryFailedDelivery:
    def _delivery(self, config, attempts=1):
        return SimpleNamespace(
            id=uuid.uuid4(),
            output_config=config,
            attempt_count=attempts,
            formatted_output="formatted",
            status=DeliveryStatus.FAILED,
            delivered_at=None,
            last_attempt_at=None,
            provider_response=None,
            provider_message_id=None,
            error_message=None,
            error_details=None,
        )

    async def test_delivery_not_found(self):
        db = _Db(None)
        service, _ = _service(db)
        delivery_id = uuid.uuid4()
        with pytest.raises(ValueError, match=f"Delivery {delivery_id} not found"):
            await service.retry_failed_delivery(delivery_id, tenant_id=TENANT_ID)
        assert TENANT_ID in db.execute.await_args.args[0].compile().params.values()

    async def test_max_retries_exceeded(self):
        delivery = self._delivery(_output_config(max_retries=2), attempts=2)
        service, provider = _service(_Db(delivery))
        with pytest.raises(ValueError, match=r"Max retries \(2\) exceeded"):
            await service.retry_failed_delivery(delivery.id)
        provider.send.assert_not_awaited()

    async def test_webhook_retry_success(self):
        config = _output_config()
        delivery = self._delivery(config)
        db = _Db(delivery)
        service, provider = _service(db)
        result = await service.retry_failed_delivery(delivery.id)
        assert result is delivery
        assert delivery.status == DeliveryStatus.DELIVERED
        assert delivery.attempt_count == 2
        assert delivery.provider_message_id == "m-1"
        provider.send.assert_awaited_once_with(None, config.config, "formatted")
        db.commit.assert_awaited_once()

    async def test_slack_retry_resolves_credentials(self):
        oauth_app = SimpleNamespace(provider="slack")
        bot = SimpleNamespace(slack_bot_token="t")
        config = _output_config(
            OutputProvider.SLACK, oauth_app_id=7, slack_bot_id=uuid.uuid4(), config={"channel_id": "C"}
        )
        delivery = self._delivery(config)
        service, provider = _service(_Db(delivery, oauth_app, bot), provider_result={"message_ts": "1.2"})
        await service.retry_failed_delivery(delivery.id)
        provider.send.assert_awaited_once_with(oauth_app, {"channel_id": "C"}, "formatted", slack_bot=bot)
        assert delivery.provider_message_id == "1.2"

    async def test_email_retry(self):
        config = _output_config(OutputProvider.EMAIL, config={"recipients": ["a@b.c"]})
        delivery = self._delivery(config)
        db = _Db(delivery)
        service, provider = _service(db)
        await service.retry_failed_delivery(delivery.id)
        args, kwargs = provider.send.await_args
        # The agent and tenant are taken from the output's own row, never from its stored config.
        expected = {"recipients": ["a@b.c"], "agent_id": str(config.agent_id), "tenant_id": str(config.tenant_id)}
        assert args == (None, expected, "formatted")
        assert kwargs == {"db": db, "tenant_id": TENANT_ID}
        assert delivery.status == DeliveryStatus.DELIVERED

    @pytest.mark.parametrize(
        ("lookups", "config_kwargs", "message"),
        [
            ([None], {"oauth_app_id": 7}, "unavailable in this tenant"),
            ([SimpleNamespace(provider="github")], {"oauth_app_id": 7}, "provider does not match"),
            ([None], {"slack_bot_id": uuid.uuid4()}, "unavailable in this tenant"),
        ],
    )
    async def test_retry_credential_problems_fail_delivery(self, lookups, config_kwargs, message):
        delivery = self._delivery(_output_config(OutputProvider.SLACK, **config_kwargs))
        service, provider = _service(_Db(delivery, *lookups))
        await service.retry_failed_delivery(delivery.id)
        assert delivery.status == DeliveryStatus.FAILED
        assert message in delivery.error_message
        assert delivery.attempt_count == 2
        provider.send.assert_not_awaited()

    async def test_retry_provider_error_is_recorded(self):
        delivery = self._delivery(_output_config())
        service, _ = _service(_Db(delivery), provider_error=TimeoutError("slow hook"))
        await service.retry_failed_delivery(delivery.id)
        assert delivery.status == DeliveryStatus.FAILED
        assert delivery.error_message == "slow hook"
        assert delivery.error_details["error_type"] == "TimeoutError"
