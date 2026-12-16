"""Channels, bots, approvals and telephony: tenant binding, role gates and hostile input."""

import inspect
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from src.models import AccountRole
from src.models.agent_approval import ApprovalStatus
from src.services.human_approval_service import HumanApprovalService

pytestmark = pytest.mark.unit


def _sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))


def _params(stmt) -> list:
    return list(stmt.compile(dialect=postgresql.dialect()).params.values())


def _result(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _route(router, endpoint_name: str):
    matches = [r for r in router.routes if getattr(r, "endpoint", None) and r.endpoint.__name__ == endpoint_name]
    assert matches, endpoint_name
    return matches[0]


def _required_roles(route) -> list[AccountRole]:
    roles = []
    for dep in route.dependant.dependencies:
        if dep.call.__name__ == "check_role":
            roles += [c.cell_contents for c in dep.call.__closure__ or () if isinstance(c.cell_contents, AccountRole)]
    return roles


def _approval(**overrides):
    values = {
        "id": uuid4(),
        "agent_id": uuid4(),
        "tenant_id": uuid4(),
        "agent_name": "Agent",
        "tool_name": "send_email",
        "tool_args": {"to": "a@example.com"},
        "tool_args_hash": "h",
        "task_id": uuid4(),
        "conversation_id": None,
        "status": ApprovalStatus.PENDING,
        "notification_channel": "slack",
        "notification_ref": {"slack_bot_id": str(uuid4()), "channel_id": "C1", "message_ts": "1.2"},
        "expires_at": datetime.now(UTC) + timedelta(minutes=30),
        "responded_at": None,
        "responded_by": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def approvals(db):
    service = HumanApprovalService(db)
    service._store_execution_token = AsyncMock()
    service._fire_approved_run = AsyncMock()
    service._fire_feedback_run = AsyncMock()
    service._update_slack_message_if_applicable = AsyncMock()
    return service


# ---------------------------------------------------------------------------
# An approval can only be answered for its own tenant (and, from Slack, its own bot)
# ---------------------------------------------------------------------------


class TestRespondToApprovalIsTenantBound:
    def test_tenant_is_a_required_argument(self):
        param = inspect.signature(HumanApprovalService.respond_to_approval).parameters["tenant_id"]
        assert param.default is inspect.Parameter.empty

    async def test_call_without_tenant_is_refused(self, approvals, db):
        with pytest.raises(TypeError):
            await approvals.respond_to_approval(uuid4(), "approved", None, db)
        with pytest.raises(ValueError, match="tenant_id is required"):
            await approvals.respond_to_approval(uuid4(), "approved", None, db, tenant_id=None)
        db.execute.assert_not_awaited()
        approvals._fire_approved_run.assert_not_awaited()

    async def test_lookup_filters_on_tenant_agent_and_channel(self, approvals, db):
        db.execute.return_value = _result(None)
        tenant_id, agent_id, approval_id = uuid4(), uuid4(), uuid4()

        with pytest.raises(ValueError, match="not found"):
            await approvals.respond_to_approval(
                approval_id, "approved", None, db, tenant_id=tenant_id, agent_id=agent_id, channel="slack"
            )

        stmt = db.execute.call_args.args[0]
        sql = _sql(stmt)
        assert "agent_approval_requests.tenant_id =" in sql
        assert "agent_approval_requests.agent_id =" in sql
        assert "agent_approval_requests.notification_channel =" in sql
        assert {approval_id, tenant_id, agent_id, "slack"} <= set(_params(stmt))
        approvals._store_execution_token.assert_not_awaited()
        approvals._fire_approved_run.assert_not_awaited()

    async def test_dashboard_lookup_always_carries_the_tenant(self, approvals, db):
        approval = _approval()
        db.execute.return_value = _result(approval)

        result = await approvals.respond_to_approval(approval.id, "approved", None, db, tenant_id=approval.tenant_id)

        assert result["status"] == "approved"
        sql = _sql(db.execute.call_args.args[0])
        assert "agent_approval_requests.tenant_id =" in sql
        assert "notification_channel =" not in sql  # the dashboard may answer any channel's approval
        approvals._fire_approved_run.assert_awaited_once_with(approval)

    async def test_garbage_approval_id_is_not_found(self, approvals, db):
        with pytest.raises(ValueError, match="not found"):
            await approvals.respond_to_approval("' OR 1=1 --", "approved", None, db, tenant_id=uuid4())
        db.execute.assert_not_awaited()


class TestSlackButtonIsBoundToItsBot:
    @staticmethod
    def _payload(approval_id, action="hitl_approve", **extra):
        return {
            "type": "block_actions",
            "user": {"id": "U1"},
            "actions": [{"action_id": action, "value": approval_id}],
            **extra,
        }

    @staticmethod
    def _event_service():
        from src.services.slack.slack_event_service import SlackEventService

        service = SlackEventService.__new__(SlackEventService)
        service.db_session = AsyncMock()
        return service

    async def test_event_mode_passes_the_receiving_bots_tenant_and_agent(self):
        service = self._event_service()
        bot = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), agent_id=uuid4())
        approval_id = str(uuid4())

        with patch("src.services.human_approval_service.HumanApprovalService") as svc_cls:
            svc_cls.return_value.respond_to_approval = AsyncMock(return_value={"status": "approved"})
            result = await service.process_interaction(bot, self._payload(approval_id))

        assert result == {"status": "ok"}
        svc_cls.return_value.respond_to_approval.assert_awaited_once_with(
            approval_id,
            "approved",
            feedback_text=None,
            db=service.db_session,
            responded_by="U1",
            tenant_id=bot.tenant_id,
            agent_id=bot.agent_id,
            channel="slack",
        )

    async def test_event_mode_other_tenants_approval_is_not_released(self):
        """Tenant B's bot receives a (self-signed) click carrying tenant A's approval id."""
        service = self._event_service()
        service.db_session.execute.return_value = _result(None)  # no such approval for bot B's tenant/agent
        bot_b = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), agent_id=uuid4())
        victim_approval_id = str(uuid4())

        with (
            patch.object(HumanApprovalService, "_fire_approved_run", new_callable=AsyncMock) as fire,
            patch.object(HumanApprovalService, "_store_execution_token", new_callable=AsyncMock) as token,
            patch.object(HumanApprovalService, "post_slack_ephemeral", new_callable=AsyncMock) as post,
        ):
            result = await service.process_interaction(
                bot_b, self._payload(victim_approval_id, response_url="https://hooks.slack.com/actions/x")
            )

        assert result == {"status": "ok"}
        stmt = service.db_session.execute.call_args.args[0]
        assert {bot_b.tenant_id, bot_b.agent_id, "slack"} <= set(_params(stmt))
        fire.assert_not_awaited()
        token.assert_not_awaited()
        post.assert_not_awaited()  # nothing about the victim's approval is echoed back
        service.db_session.commit.assert_not_awaited()

    async def test_socket_mode_passes_the_receiving_bots_tenant_and_agent(self):
        from src.services.slack.slack_socket_service import SlackSocketService

        class _App:
            def __init__(self):
                self.actions = {}

            def event(self, _name):
                return lambda fn: fn

            def action(self, name):
                def register(fn):
                    self.actions[name] = fn
                    return fn

                return register

        SlackSocketService._active_handlers = {}
        service = SlackSocketService(AsyncMock())
        bot = MagicMock(id=uuid4(), tenant_id=uuid4(), agent_id=uuid4())
        app = _App()
        service._register_event_handlers(app, bot)
        session = AsyncMock()

        @asynccontextmanager
        async def session_cm():
            yield session

        approval_id = str(uuid4())
        with (
            patch("src.core.database.get_async_session_factory", return_value=lambda: session_cm()),
            patch("src.services.human_approval_service.HumanApprovalService") as svc_cls,
        ):
            svc_cls.return_value.respond_to_approval = AsyncMock(return_value={})
            await app.actions["hitl_reject"](AsyncMock(), self._payload(approval_id, "hitl_reject"), AsyncMock())

        svc_cls.return_value.respond_to_approval.assert_awaited_once_with(
            approval_id,
            "rejected",
            feedback_text=None,
            db=session,
            responded_by="U1",
            tenant_id=bot.tenant_id,
            agent_id=bot.agent_id,
            channel="slack",
        )

    async def test_socket_mode_unknown_approval_is_ignored(self):
        from src.services.slack.slack_socket_service import SlackSocketService

        SlackSocketService._active_handlers = {}
        service = SlackSocketService(AsyncMock())
        session = AsyncMock()
        session.execute.return_value = _result(None)

        @asynccontextmanager
        async def session_cm():
            yield session

        with (
            patch("src.core.database.get_async_session_factory", return_value=lambda: session_cm()),
            patch.object(HumanApprovalService, "_fire_approved_run", new_callable=AsyncMock) as fire,
            patch.object(HumanApprovalService, "post_slack_ephemeral", new_callable=AsyncMock) as post,
        ):
            await service._handle_hitl_button(
                self._payload(str(uuid4()), response_url="https://hooks.slack.com/actions/x"),
                decision="approved",
                tenant_id=uuid4(),
                agent_id=uuid4(),
            )

        fire.assert_not_awaited()
        post.assert_not_awaited()


# ---------------------------------------------------------------------------
# response_url: only Slack's own hooks host
# ---------------------------------------------------------------------------


class TestSlackResponseUrl:
    @pytest.fixture
    def http(self):
        with patch("httpx.AsyncClient") as cls:
            client = AsyncMock()
            cls.return_value.__aenter__.return_value = client
            yield cls, client

    @pytest.mark.parametrize(
        "url",
        [
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost:6379/",
            "http://hooks.slack.com/actions/T1/1/x",  # not https
            "https://hooks.slack.com.attacker.example/x",
            "https://attacker.example/hooks.slack.com",
            "https://hooks.slack.com@attacker.example/x",
            "https://user:pw@hooks.slack.com/x",
            "https://hooks.slack.com:8443/x",
            "https://slack.com/x",
            "//hooks.slack.com/x",
            "",
            None,
        ],
    )
    async def test_other_hosts_are_never_contacted(self, http, url):
        cls, client = http
        await HumanApprovalService.post_slack_ephemeral(url, "note")
        cls.assert_not_called()
        client.post.assert_not_awaited()

    async def test_slack_hook_is_posted_without_following_redirects(self, http):
        cls, client = http
        url = "https://hooks.slack.com/actions/T1/123/abc"
        await HumanApprovalService.post_slack_ephemeral(url, "note")
        assert cls.call_args.kwargs["follow_redirects"] is False
        client.post.assert_awaited_once_with(url, json={"text": "note", "replace_original": False})


# ---------------------------------------------------------------------------
# Ids from approval_channel_config are only used within the approval's tenant
# ---------------------------------------------------------------------------


class TestApprovalChannelConfigIds:
    @pytest.fixture
    def http(self):
        with patch("httpx.AsyncClient") as cls:
            client = AsyncMock()
            cls.return_value.__aenter__.return_value = client
            yield cls, client

    async def test_whatsapp_bot_of_another_tenant_is_not_used(self, db, http):
        cls, _client = http
        db.execute.return_value = _result(None)  # the bot id exists only in another tenant
        approval = _approval(notification_channel="whatsapp")
        victim_bot_id = str(uuid4())

        await HumanApprovalService(db)._send_whatsapp_business(
            approval, {"bot_id": victim_bot_id, "to_phone": "+15550001"}
        )

        stmt = db.execute.call_args.args[0]
        assert "whatsapp_bots.tenant_id =" in _sql(stmt)
        assert approval.tenant_id in _params(stmt)
        db.get.assert_not_awaited()  # never loaded by id alone
        cls.assert_not_called()

    async def test_whatsapp_bot_of_own_tenant_still_sends(self, db, http):
        _cls, client = http
        db.execute.return_value = _result(SimpleNamespace(access_token="tok", phone_number_id="PN1"))
        with patch("src.services.agents.security.decrypt_value", return_value="plain"):
            await HumanApprovalService(db)._send_whatsapp_business(
                _approval(), {"bot_id": str(uuid4()), "to_phone": "+15550001"}
            )
        assert client.post.call_args.args[0] == "https://graph.facebook.com/v21.0/PN1/messages"

    async def test_whatsapp_invalid_bot_id_is_refused(self, db, http):
        cls, _client = http
        await HumanApprovalService(db)._send_whatsapp_business(_approval(), {"bot_id": "nope", "to_phone": "+1"})
        db.execute.assert_not_awaited()
        cls.assert_not_called()

    async def test_whatsapp_web_session_of_another_tenant_is_not_used(self, db):
        approval = _approval(notification_channel="whatsapp_web")
        with patch("src.services.whatsapp.whatsapp_web_service.WhatsAppWebService") as web:
            web.session_belongs_to.return_value = False
            await HumanApprovalService(db)._send_whatsapp_web(approval, {"session_id": "victim", "to_phone": "+1"})

        web.session_belongs_to.assert_called_once_with("victim", approval.tenant_id)
        web.return_value.send_text_message.assert_not_called()

    async def test_whatsapp_web_own_session_still_sends(self, db):
        with patch("src.services.whatsapp.whatsapp_web_service.WhatsAppWebService") as web:
            web.session_belongs_to.return_value = True
            await HumanApprovalService(db)._send_whatsapp_web(_approval(), {"session_id": "mine", "to_phone": "+1"})
        assert web.return_value.send_text_message.call_args.args[:2] == ("mine", "+1")

    async def test_chat_prompt_is_not_written_into_a_foreign_conversation(self, db):
        db.scalar.return_value = None  # the conversation is not one of this agent's
        approval = _approval(notification_channel="chat")

        await HumanApprovalService(db)._send_chat(approval, {"conversation_id": str(uuid4())})

        stmt = db.scalar.call_args.args[0]
        sql = _sql(stmt)
        assert "conversations.agent_id =" in sql
        assert "agents.tenant_id =" in sql
        assert {approval.agent_id, approval.tenant_id} <= set(_params(stmt))
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_chat_prompt_is_written_into_the_agents_own_conversation(self, db):
        conversation_id = uuid4()
        db.scalar.return_value = conversation_id
        await HumanApprovalService(db)._send_chat(_approval(), {"conversation_id": str(conversation_id)})
        assert db.add.call_args.args[0].conversation_id == conversation_id

    async def test_slack_bots_are_loaded_within_the_approvals_tenant(self, db):
        db.execute.return_value = _result(None)
        approval = _approval(status=ApprovalStatus.APPROVED)
        service = HumanApprovalService(db)

        assert await service._send_slack(approval, {"channel_id": "C1"}) == {}
        assert "slack_bots.tenant_id =" in _sql(db.execute.call_args.args[0])

        await service._update_slack_message(approval)
        assert "slack_bots.tenant_id =" in _sql(db.execute.call_args.args[0])
        db.get.assert_not_awaited()


# ---------------------------------------------------------------------------
# Role gates
# ---------------------------------------------------------------------------


def test_bot_and_telephony_management_routes_require_admin():
    from src.controllers import phone_calls, slack_bots, telegram_bots, whatsapp_bots

    gated = [
        (slack_bots.router, "start_slack_bot"),
        (slack_bots.router, "stop_slack_bot"),
        (slack_bots.router, "restart_slack_bot"),
        (telegram_bots.router, "start_telegram_bot"),
        (telegram_bots.router, "stop_telegram_bot"),
        (telegram_bots.router, "restart_telegram_bot"),
        (phone_calls.router, "save_credential"),
        (phone_calls.router, "add_phone_number"),
        (phone_calls.router, "remove_phone_number"),
        (whatsapp_bots.whatsapp_router, "start_qr_session"),
    ]
    for router, name in gated:
        assert _required_roles(_route(router, name)) == [AccountRole.ADMIN], name

    # Read-only siblings stay open to every member.
    for router, name in [
        (slack_bots.router, "get_slack_bot_status"),
        (telegram_bots.router, "get_telegram_bot_status"),
        (phone_calls.router, "list_phone_numbers"),
        (phone_calls.router, "check_credentials"),
    ]:
        assert _required_roles(_route(router, name)) == [], name


class TestMemberCannotStopBots:
    @pytest.fixture
    def app_for(self, monkeypatch):
        from src.core.database import get_async_db
        from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
        from src.services.auth_service import AuthService

        self.tenant_id = uuid4()
        self.is_admin = False

        async def check_permission(_db, _account_id, _tenant_id, _role):
            return self.is_admin

        monkeypatch.setattr(AuthService, "check_permission", check_permission)

        def build(router):
            app = FastAPI()
            app.include_router(router)

            async def _db():
                yield AsyncMock()

            app.dependency_overrides[get_async_db] = _db
            app.dependency_overrides[get_current_tenant_id] = lambda: self.tenant_id
            app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid4())
            return TestClient(app)

        return build

    def test_slack_stop(self, app_for, monkeypatch):
        from src.controllers import slack_bots

        manager = MagicMock()
        manager.get_bot = AsyncMock(return_value=SimpleNamespace(tenant_id=self.tenant_id))
        manager.stop_bot = AsyncMock(return_value=True)
        monkeypatch.setattr(slack_bots, "SlackBotManager", lambda _db: manager)
        client = app_for(slack_bots.router)
        bot_id = uuid4()

        assert client.post(f"/slack-bots/{bot_id}/stop").status_code == 403
        manager.stop_bot.assert_not_awaited()

        self.is_admin = True
        assert client.post(f"/slack-bots/{bot_id}/stop").status_code == 200
        manager.stop_bot.assert_awaited_once_with(bot_id)

    def test_telegram_stop(self, app_for, monkeypatch):
        from src.controllers import telegram_bots

        manager = MagicMock()
        manager.get_bot = AsyncMock(return_value=SimpleNamespace(tenant_id=self.tenant_id, deleted_at=None))
        manager.stop_bot = AsyncMock(return_value=True)
        monkeypatch.setattr(telegram_bots, "TelegramBotManager", lambda _db: manager)
        client = app_for(telegram_bots.router)
        bot_id = uuid4()

        assert client.post(f"/telegram-bots/{bot_id}/stop").status_code == 403
        manager.stop_bot.assert_not_awaited()

        self.is_admin = True
        assert client.post(f"/telegram-bots/{bot_id}/stop").status_code == 200
        manager.stop_bot.assert_awaited_once_with(bot_id)

    def test_vapi_key_and_numbers(self, app_for, monkeypatch):
        from src.controllers import phone_calls

        save = AsyncMock()
        remove = AsyncMock(return_value=True)
        monkeypatch.setattr(phone_calls.PhoneConfigService, "save_vapi_credential", save)
        monkeypatch.setattr(phone_calls.PhoneConfigService, "remove_phone_number", remove)
        client = app_for(phone_calls.router)
        body = {"provider": "vapi", "api_key": "attacker-key"}
        number_id = uuid4()

        assert client.post("/api/v1/phone/credentials", json=body).status_code == 403
        assert client.delete(f"/api/v1/phone/numbers/{number_id}").status_code == 403
        save.assert_not_awaited()
        remove.assert_not_awaited()

        self.is_admin = True
        assert client.post("/api/v1/phone/credentials", json=body).status_code == 201
        assert client.delete(f"/api/v1/phone/numbers/{number_id}").status_code == 204
        save.assert_awaited_once()
        remove.assert_awaited_once()

    def test_whatsapp_qr_start(self, app_for, monkeypatch):
        from src.controllers import whatsapp_bots

        web = MagicMock()
        web.start_session = AsyncMock()
        monkeypatch.setattr(whatsapp_bots, "WhatsAppWebService", web)
        client = app_for(whatsapp_bots.whatsapp_router)

        response = client.post("/whatsapp-bots/qr/start", json={"agent_id": str(uuid4()), "bot_name": "B"})

        assert response.status_code == 403
        web.start_session.assert_not_awaited()


# ---------------------------------------------------------------------------
# WhatsApp QR stream: opened once, by whoever started the session
# ---------------------------------------------------------------------------


class TestQrStreamOpensOnce:
    @pytest.fixture
    def qr(self, monkeypatch):
        import src.controllers.whatsapp_bots as wa_mod

        web = MagicMock()
        web.get_status.return_value = "connected"
        web.get_phone_number.return_value = "+15550001"
        web.stop_session = AsyncMock()
        monkeypatch.setattr(wa_mod, "WhatsAppWebService", web)

        claimed: set[str] = set()
        redis = MagicMock()

        def _set(key, _value, nx=False, ex=None):
            assert nx and ex
            if key in claimed:
                return None
            claimed.add(key)
            return True

        redis.set.side_effect = _set
        self.redis = redis
        monkeypatch.setattr("src.config.redis.get_redis", lambda: self.redis)
        return wa_mod, web

    async def test_first_open_streams_and_a_second_open_is_refused(self, qr):
        wa_mod, web = qr
        session_id = str(uuid4())

        response = await wa_mod.stream_qr_session(session_id)
        chunks = [chunk async for chunk in response.body_iterator]
        assert "+15550001" in chunks[0]

        # Someone who learns the session id later (URL logs) gets neither the QR codes nor
        # the chance to cancel the link by disconnecting.
        with pytest.raises(HTTPException) as exc:
            await wa_mod.stream_qr_session(session_id)
        assert exc.value.status_code == 404
        web.stop_session.assert_not_awaited()

    async def test_unknown_session_is_refused_without_claiming(self, qr):
        wa_mod, web = qr
        web.get_status.return_value = "not_found"
        with pytest.raises(HTTPException) as exc:
            await wa_mod.stream_qr_session(str(uuid4()))
        assert exc.value.status_code == 404
        self.redis.set.assert_not_called()

    async def test_fails_closed_when_the_claim_cannot_be_recorded(self, qr):
        wa_mod, _web = qr
        self.redis = None
        with pytest.raises(HTTPException) as exc:
            await wa_mod.stream_qr_session(str(uuid4()))
        assert exc.value.status_code == 404

        self.redis = MagicMock()
        self.redis.set.side_effect = OSError("redis down")
        with pytest.raises(HTTPException):
            await wa_mod.stream_qr_session(str(uuid4()))


# ---------------------------------------------------------------------------
# Contact form: submitted values are text, never markup
# ---------------------------------------------------------------------------


class TestContactFormEscaping:
    @pytest.fixture
    def send(self, monkeypatch):
        from src.controllers import contact

        task = MagicMock()
        monkeypatch.setattr(contact, "send_email_task", task)
        app = FastAPI()
        app.include_router(contact.router)
        return TestClient(app), task

    def test_markup_in_every_field_is_escaped(self, send):
        client, task = send
        response = client.post(
            "/api/v1/contact",
            json={
                "name": '<img src="https://evil.example/pixel.png">',
                "email": "mallory@example.com",
                "subject": '"><a href="https://evil.example">Reset password</a>',
                "message": '<style>.footer{display:none}</style><a href="https://evil.example/login">Sign in</a>',
            },
        )

        assert response.status_code == 200
        html_body = task.delay.call_args.kwargs["html_body"]
        assert "evil.example" in html_body  # still shown, as text
        for raw in ("<img", '<a href="https://evil', "<style>.footer", '"><a'):
            assert raw not in html_body
        assert "&lt;img src=&quot;https://evil.example/pixel.png&quot;&gt;" in html_body
        assert "&lt;style&gt;.footer{display:none}&lt;/style&gt;" in html_body
        # The reply link cannot be broken out of either.
        href = html_body.split('<a href="', 1)[1].split('"', 1)[0]
        assert href.startswith("mailto:mallory@example.com?subject=Re%3A%20")
        assert "<" not in href and " " not in href

    def test_plain_submission_is_unchanged(self, send):
        client, task = send
        response = client.post(
            "/api/v1/contact",
            json={"name": "Ann Lee", "email": "ann@example.com", "subject": "Pricing", "message": "Hello, a question."},
        )

        assert response.status_code == 200
        kwargs = task.delay.call_args.kwargs
        assert '<div class="value">Ann Lee &lt;ann@example.com&gt;</div>' in kwargs["html_body"]
        assert '<div class="message-box">Hello, a question.</div>' in kwargs["html_body"]
        assert 'href="mailto:ann@example.com?subject=Re%3A%20Pricing"' in kwargs["html_body"]
        assert kwargs["subject"] == "[Contact Form] Pricing"


# ---------------------------------------------------------------------------
# Escalation notifications (dormant today): tenant filter and escaping
# ---------------------------------------------------------------------------


class TestEscalationNotifications:
    async def test_slack_bot_is_only_looked_up_in_the_contacts_tenant(self, monkeypatch):
        from sqlalchemy import select

        from src.models import SlackBot
        from src.services.roles import human_escalation_service as mod
        from src.services.roles.human_escalation_service import HumanEscalationService

        # The lookup names a column that does not exist today (so it never runs). Stand in a
        # model that has it, to inspect the query the code would run once that is repaired.
        stand_in = SimpleNamespace(
            workspace_id=SlackBot.slack_workspace_id,
            connection_status=SlackBot.connection_status,
            tenant_id=SlackBot.tenant_id,
        )
        monkeypatch.setattr("src.models.SlackBot", stand_in)
        monkeypatch.setattr(mod, "select", lambda _entity: select(SlackBot))
        db = MagicMock()
        db.execute = AsyncMock(return_value=_result(None))
        human = SimpleNamespace(tenant_id=uuid4(), slack_workspace_id="T-OTHER-TENANT", slack_user_id="U1")

        result = await HumanEscalationService(db)._send_slack_notification(human, "s", "m", "high", uuid4())

        assert result == {"success": False, "error": "No connected Slack bot for workspace"}
        stmt = db.execute.call_args.args[0]
        assert "slack_bots.tenant_id =" in _sql(stmt)
        assert human.tenant_id in _params(stmt)

    async def test_email_html_escapes_agent_and_user_text(self):
        from src.services.roles.human_escalation_service import HumanEscalationService

        escalation = SimpleNamespace(
            id=uuid4(),
            tenant_id=uuid4(),
            priority="high",
            reason="needs_approval",
            message='line one\n<a href="https://evil.example">click</a>',
            context_summary="<img src=x onerror=alert(1)>",
        )
        human = SimpleNamespace(email="ann@example.com")

        with patch("src.services.integrations.email_service.EmailService") as email_cls:
            email_cls.return_value.send_email = MagicMock(return_value={"success": True})
            await HumanEscalationService(MagicMock())._send_email_notification(
                human, "subject", "text", "<b>Apollo</b>", "<script>x</script>Bot", escalation
            )

        html_content = email_cls.return_value.send_email.call_args.kwargs["html_content"]
        for raw in ("<a href=", "<img src=x", "<b>Apollo</b>", "<script>x</script>"):
            assert raw not in html_content
        assert "line one<br>&lt;a href=&quot;https://evil.example&quot;&gt;click&lt;/a&gt;" in html_content
        assert "&lt;img src=x onerror=alert(1)&gt;" in html_content
        assert "&lt;b&gt;Apollo&lt;/b&gt;" in html_content


# ---------------------------------------------------------------------------
# Slack signing secret may not be empty
# ---------------------------------------------------------------------------


class TestSlackSigningSecret:
    @pytest.mark.parametrize("blank", ["", "   ", "\n"])
    def test_blank_secret_is_rejected_on_update_and_create(self, blank):
        from src.controllers.slack_bots import SlackBotCreate, SlackBotUpdate

        with pytest.raises(ValidationError):
            SlackBotUpdate(signing_secret=blank)
        with pytest.raises(ValidationError):
            SlackBotCreate(
                agent_id=uuid4(), bot_name="B", slack_app_id="A1", slack_bot_token="xoxb-1", signing_secret=blank
            )

    def test_real_or_omitted_secret_is_accepted(self):
        from src.controllers.slack_bots import SlackBotUpdate

        assert SlackBotUpdate(signing_secret="s3cret").signing_secret == "s3cret"
        assert SlackBotUpdate(bot_name="New name").signing_secret is None

    def test_update_route_refuses_blank_secret(self, monkeypatch):
        from src.controllers import slack_bots
        from src.core.database import get_async_db
        from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
        from src.services.auth_service import AuthService

        monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))
        manager = MagicMock()
        manager.update_bot = AsyncMock()
        monkeypatch.setattr(slack_bots, "SlackBotManager", lambda _db: manager)
        app = FastAPI()
        app.include_router(slack_bots.router)

        async def _db():
            yield AsyncMock()

        app.dependency_overrides[get_async_db] = _db
        app.dependency_overrides[get_current_tenant_id] = uuid4
        app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid4())

        response = TestClient(app).put(f"/slack-bots/{uuid4()}", json={"signing_secret": ""})

        assert response.status_code == 422
        manager.update_bot.assert_not_awaited()

    @pytest.mark.parametrize("stored_plaintext", ["", "  "])
    def test_verification_fails_closed_on_an_empty_stored_secret(self, stored_plaintext):
        """With an empty key the HMAC is computable by anyone, so even a 'valid' signature is refused."""
        import hashlib
        import hmac
        import time

        from src.services.slack import slack_event_service as mod

        service = mod.SlackEventService.__new__(mod.SlackEventService)
        bot = SimpleNamespace(id=uuid4(), signing_secret="ciphertext-of-empty")
        body = b'{"type":"event_callback"}'
        timestamp = str(int(time.time()))
        forged = (
            "v0=" + hmac.new(stored_plaintext.encode(), f"v0:{timestamp}:".encode() + body, hashlib.sha256).hexdigest()
        )

        with patch.object(mod, "decrypt_value", return_value=stored_plaintext):
            assert service.verify_request(bot, body, timestamp, forged) is False

    def test_verification_still_accepts_a_real_secret(self):
        import hashlib
        import hmac
        import time

        from src.services.slack import slack_event_service as mod

        service = mod.SlackEventService.__new__(mod.SlackEventService)
        bot = SimpleNamespace(id=uuid4(), signing_secret="ciphertext")
        body = b'{"type":"event_callback"}'
        timestamp = str(int(time.time()))
        signature = "v0=" + hmac.new(b"s3cret", f"v0:{timestamp}:".encode() + body, hashlib.sha256).hexdigest()

        with patch.object(mod, "decrypt_value", return_value="s3cret"):
            assert service.verify_request(bot, body, timestamp, signature) is True
            assert service.verify_request(bot, body, timestamp, "v0=" + "0" * 64) is False


# ---------------------------------------------------------------------------
# Newsletter template name is part of the storage key
# ---------------------------------------------------------------------------


class TestNewsletterTemplateName:
    @pytest.fixture
    def upload(self, monkeypatch):
        from src.controllers import newsletter_templates
        from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

        self.tenant_id = str(uuid.uuid4())
        storage = MagicMock()
        monkeypatch.setattr("src.services.storage.s3_storage.get_s3_storage", lambda: storage)
        app = FastAPI()
        app.include_router(newsletter_templates.router)
        app.dependency_overrides[get_current_tenant_id] = lambda: self.tenant_id
        app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid4())
        client = TestClient(app)

        def _upload(name=None, filename="weekly.html"):
            params = {"name": name} if name is not None else {}
            return client.post(
                "/newsletter/templates", params=params, files={"file": (filename, b"<html></html>", "text/html")}
            )

        return _upload, storage

    @pytest.mark.parametrize(
        "name",
        [f"../{uuid.uuid4()}/x", "..", "a/b", "a\\b", "a.b", "x" * 65, "na me", "a%2Fb", "editorial"],
    )
    def test_names_that_could_leave_the_tenant_prefix_are_rejected(self, upload, name):
        _upload, storage = upload
        response = _upload(name=name)
        assert response.status_code == 422
        storage.upload_file.assert_not_called()

    def test_traversal_through_the_filename_is_rejected(self, upload):
        _upload, storage = upload
        assert _upload(filename="..html").status_code == 422
        assert _upload(filename="my.template.html").status_code == 422
        storage.upload_file.assert_not_called()

    def test_ordinary_names_are_stored_under_the_tenant(self, upload):
        _upload, storage = upload

        response = _upload(name="Weekly_digest-2")
        assert response.status_code == 200
        assert response.json()["s3_key"] == f"newsletter-templates/{self.tenant_id}/Weekly_digest-2.html"

        response = _upload()  # name taken from the file name
        assert response.status_code == 200
        assert storage.upload_file.call_args.kwargs["key"] == f"newsletter-templates/{self.tenant_id}/weekly.html"


class TestLinkedDeviceOutlivesItsSharedRecord:
    """A linked WhatsApp device keeps working after the short-lived shared QR record has expired."""

    def test_session_on_this_pod_still_belongs_to_its_tenant(self, monkeypatch):
        from src.services.whatsapp.whatsapp_web_service import WhatsAppWebService

        monkeypatch.setattr(WhatsAppWebService, "_redis_read", classmethod(lambda cls, sid: None))
        monkeypatch.setitem(WhatsAppWebService._local, "s-1", {"client": object(), "tenant_id": "tenant-a"})
        assert WhatsAppWebService.session_belongs_to("s-1", "tenant-a") is True
        assert WhatsAppWebService.session_belongs_to("s-1", "tenant-b") is False
        assert WhatsAppWebService.session_belongs_to("unknown", "tenant-a") is False
