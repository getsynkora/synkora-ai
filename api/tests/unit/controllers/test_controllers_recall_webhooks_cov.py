"""Coverage for the Recall.ai webhook controller: secrets lookup, verification, routing and event handlers."""

import asyncio
import sys
import types
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.config.settings import settings
from src.controllers import recall_webhooks as webhooks
from src.core.database import get_async_db

URL = "/api/webhooks/recall"
HEADERS = {"webhook-id": "msg-1"}
AGENT_ID = str(uuid.uuid4())


def _scalars(values):
    result = MagicMock()
    result.scalars.return_value.all.return_value = values
    result.scalars.return_value.first.return_value = values[0] if values else None
    return result


def _scalar(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


class TestStatusMessage:
    def test_known_status(self):
        assert webhooks._get_status_message("done", "abcdefgh12345") == (
            "[Bot abcdefgh...] Meeting recording is complete! Transcript and recording are now available."
        )

    def test_unknown_status_falls_back_to_the_code(self):
        assert webhooks._get_status_message("weird", "bot-1") == "[Bot bot-1...] Bot status: weird"


class TestStoreMeetingNotification:
    async def test_without_the_notification_model_nothing_is_stored(self, monkeypatch):
        monkeypatch.delitem(sys.modules, "src.models.agent_notification", raising=False)
        db = AsyncMock()
        db.add = MagicMock()
        await webhooks._store_meeting_notification(db, AGENT_ID, "bot", "status_change", "done", "msg")
        db.add.assert_not_called()
        db.flush.assert_not_called()

    def _install_model(self, monkeypatch):
        created = []

        class AgentNotification:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)
                created.append(self)

        module = types.ModuleType("src.models.agent_notification")
        module.AgentNotification = AgentNotification
        monkeypatch.setitem(sys.modules, "src.models.agent_notification", module)
        return created

    async def test_notification_is_added_and_flushed(self, monkeypatch):
        created = self._install_model(monkeypatch)
        db = AsyncMock()
        db.add = MagicMock()
        await webhooks._store_meeting_notification(db, AGENT_ID, "bot-9", "status_change", "done", "all done")
        assert len(created) == 1
        notification = created[0]
        db.add.assert_called_once_with(notification)
        db.flush.assert_awaited_once()
        assert notification.agent_id == AGENT_ID
        assert notification.notification_type == "recall_meeting"
        assert notification.title == "Meeting Update: done"
        assert notification.message == "all done"
        assert notification.metadata == {"bot_id": "bot-9", "event_type": "status_change", "status": "done"}

    async def test_flush_failure_propagates(self, monkeypatch):
        self._install_model(monkeypatch)
        db = AsyncMock()
        db.add = MagicMock()
        db.flush.side_effect = RuntimeError("db down")
        with pytest.raises(RuntimeError, match="db down"):
            await webhooks._store_meeting_notification(db, AGENT_ID, "bot", "status_change", "done", "msg")


class TestSecretFromApp:
    def test_plain_secret(self):
        assert webhooks._secret_from_app(SimpleNamespace(config={"webhook_secret": "whsec_x"})) == "whsec_x"

    def test_encrypted_secret_is_decrypted(self, monkeypatch):
        monkeypatch.setattr(webhooks, "decrypt_value", lambda value: "whsec_" + value[4:])
        assert webhooks._secret_from_app(SimpleNamespace(config={"webhook_secret": "enc:abc"})) == "whsec_abc"

    @pytest.mark.parametrize("config", [None, {}, "not-a-dict", {"webhook_secret": ""}, {"other": 1}])
    def test_missing_secret_is_none(self, config):
        assert webhooks._secret_from_app(SimpleNamespace(config=config)) is None


class TestGetWebhookSecret:
    async def test_environment_secret_wins(self, monkeypatch):
        monkeypatch.setattr(settings, "recall_webhook_secret", "whsec_env")
        db = AsyncMock()
        assert await webhooks._get_webhook_secret(db) == "whsec_env"
        db.execute.assert_not_called()

    async def test_falls_back_to_the_platform_oauth_app(self, monkeypatch):
        monkeypatch.setattr(settings, "recall_webhook_secret", None)
        db = AsyncMock()
        db.execute.return_value = _scalars([SimpleNamespace(config={"webhook_secret": "whsec_app"})])
        assert await webhooks._get_webhook_secret(db) == "whsec_app"

    async def test_no_platform_app(self, monkeypatch):
        monkeypatch.setattr(settings, "recall_webhook_secret", None)
        db = AsyncMock()
        db.execute.return_value = _scalars([])
        assert await webhooks._get_webhook_secret(db) is None

    async def test_database_error_is_treated_as_no_secret(self, monkeypatch):
        monkeypatch.setattr(settings, "recall_webhook_secret", None)
        db = AsyncMock()
        db.execute.side_effect = RuntimeError("down")
        assert await webhooks._get_webhook_secret(db) is None


class TestTenantWebhookSecrets:
    async def test_only_apps_with_a_secret_are_returned(self):
        tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
        db = AsyncMock()
        db.execute.return_value = _scalars(
            [
                SimpleNamespace(config={"webhook_secret": "whsec_a"}, tenant_id=tenant_a),
                SimpleNamespace(config={}, tenant_id=uuid.uuid4()),
                SimpleNamespace(config=None, tenant_id=uuid.uuid4()),
                SimpleNamespace(config={"webhook_secret": "whsec_b"}, tenant_id=tenant_b),
            ]
        )
        assert await webhooks._get_tenant_webhook_secrets(db) == [("whsec_a", tenant_a), ("whsec_b", tenant_b)]

    async def test_database_error_returns_empty(self):
        db = AsyncMock()
        db.execute.side_effect = RuntimeError("down")
        assert await webhooks._get_tenant_webhook_secrets(db) == []


class TestVerifyAndIdentify:
    @pytest.fixture
    def secrets(self, monkeypatch):
        def install(platform, tenants, valid):
            monkeypatch.setattr(webhooks, "_get_webhook_secret", AsyncMock(return_value=platform))
            monkeypatch.setattr(webhooks, "_get_tenant_webhook_secrets", AsyncMock(return_value=tenants))
            verify = MagicMock(side_effect=lambda payload, headers, secret: secret == valid)
            monkeypatch.setattr(webhooks.RecallService, "verify_webhook_signature", verify)
            return verify

        return install

    async def test_no_secret_configured_at_all(self, secrets):
        verify = secrets(None, [], None)
        assert await webhooks._verify_and_identify(AsyncMock(), b"{}", {}) is False
        verify.assert_not_called()

    async def test_platform_secret_matches(self, secrets):
        secrets("whsec_p", [("whsec_t", uuid.uuid4())], "whsec_p")
        assert await webhooks._verify_and_identify(AsyncMock(), b"{}", {}) == ("whsec_p", None)

    async def test_tenant_secret_identifies_the_tenant(self, secrets):
        tenant = uuid.uuid4()
        secrets("whsec_p", [("whsec_other", uuid.uuid4()), ("whsec_t", tenant)], "whsec_t")
        assert await webhooks._verify_and_identify(AsyncMock(), b"{}", {}) == ("whsec_t", tenant)

    async def test_no_secret_verifies(self, secrets):
        secrets(None, [("whsec_t", uuid.uuid4())], "whsec_none")
        assert await webhooks._verify_and_identify(AsyncMock(), b"{}", {}) is None


class TestAgentInTenant:
    async def test_no_agent_id(self):
        db = AsyncMock()
        assert await webhooks._agent_in_tenant(db, None, uuid.uuid4()) is False
        db.execute.assert_not_called()

    async def test_malformed_agent_id(self):
        db = AsyncMock()
        assert await webhooks._agent_in_tenant(db, "not-a-uuid", uuid.uuid4()) is False
        db.execute.assert_not_called()

    @pytest.mark.parametrize("found,expected", [(uuid.uuid4(), True), (None, False)])
    async def test_lookup(self, found, expected):
        db = AsyncMock()
        db.execute.return_value = _scalar(found)
        assert await webhooks._agent_in_tenant(db, AGENT_ID, uuid.uuid4()) is expected


class TestHandlers:
    @pytest.fixture
    def store(self, monkeypatch):
        mock = AsyncMock()
        monkeypatch.setattr(webhooks, "_store_meeting_notification", mock)
        return mock

    async def test_status_change_without_agent_stores_nothing(self, store):
        event = {"data": {"bot": {"id": "bot-12345678"}, "status": {"code": "done"}}}
        await webhooks._handle_bot_status_change(AsyncMock(), event, None)
        store.assert_not_called()

    async def test_status_change_notifies_the_agent(self, store):
        db = AsyncMock()
        event = {"data": {"bot": {"id": "bot-12345678"}, "status": {"code": "in_call_recording", "message": "m"}}}
        await webhooks._handle_bot_status_change(db, event, AGENT_ID)
        store.assert_awaited_once()
        kwargs = store.await_args.kwargs
        assert kwargs["db"] is db
        assert kwargs["agent_id"] == AGENT_ID
        assert kwargs["bot_id"] == "bot-12345678"
        assert kwargs["event_type"] == "status_change"
        assert kwargs["status"] == "in_call_recording"
        assert kwargs["message"] == "[Bot bot-1234...] Meeting bot is now recording the meeting."

    async def test_done_also_stores_a_meeting_complete_notification(self, store):
        event = {"data": {"bot": {"id": "bot-12345678"}, "status": {"code": "done"}}}
        await webhooks._handle_bot_status_change(AsyncMock(), event, AGENT_ID)
        assert [call.kwargs["event_type"] for call in store.await_args_list] == ["status_change", "meeting_complete"]
        assert "bot-12345678" in store.await_args_list[1].kwargs["message"]

    async def test_transcript_data_is_not_persisted(self):
        db = AsyncMock()
        event = {"data": {"data": {"participant": {"name": "Ann"}, "words": [{"text": "hi"}, {"text": "there"}]}}}
        assert await webhooks._handle_transcript_data(db, event, AGENT_ID) is None
        assert await webhooks._handle_transcript_data(db, {"data": {}}, AGENT_ID) is None
        assert db.mock_calls == []

    @pytest.mark.parametrize(
        "event_type,action", [("participant_events.join", "joined"), ("participant_events.leave", "left")]
    )
    async def test_participant_event_notifies_the_agent(self, store, event_type, action):
        event = {"event": event_type, "data": {"bot": {"id": "bot-1"}, "participant": {"name": "Ann"}}}
        await webhooks._handle_participant_event(AsyncMock(), event, AGENT_ID)
        kwargs = store.await_args.kwargs
        assert kwargs["event_type"] == f"participant_{action}"
        assert kwargs["status"] == action
        assert kwargs["message"] == f"Participant 'Ann' {action} the meeting."
        assert kwargs["bot_id"] == "bot-1"

    async def test_participant_event_without_agent_stores_nothing(self, store):
        await webhooks._handle_participant_event(AsyncMock(), {"event": "participant_events.join"}, None)
        store.assert_not_called()


class TestReceiveWebhook:
    @pytest.fixture
    def db(self):
        session = AsyncMock()
        session.execute.return_value = _scalar("event-key")
        return session

    @pytest.fixture
    def limiter(self, monkeypatch):
        mock = MagicMock()
        mock.check = AsyncMock(return_value=SimpleNamespace(allowed=True))
        monkeypatch.setattr(webhooks, "get_rate_limiter", lambda: mock)
        return mock

    @pytest.fixture
    def verify(self, monkeypatch):
        mock = AsyncMock(return_value=("whsec_p", None))
        monkeypatch.setattr(webhooks, "_verify_and_identify", mock)
        return mock

    @pytest.fixture
    def handlers(self, monkeypatch):
        mocks = SimpleNamespace(status=AsyncMock(), transcript=AsyncMock(), participant=AsyncMock())
        monkeypatch.setattr(webhooks, "_handle_bot_status_change", mocks.status)
        monkeypatch.setattr(webhooks, "_handle_transcript_data", mocks.transcript)
        monkeypatch.setattr(webhooks, "_handle_participant_event", mocks.participant)
        return mocks

    @pytest.fixture
    def client(self, db, limiter, verify, handlers):
        app = FastAPI()
        app.include_router(webhooks.public_router)

        async def _db():
            yield db

        app.dependency_overrides[get_async_db] = _db
        return TestClient(app)

    def _event(self, event, agent_id=AGENT_ID):
        bot = {"id": "bot-1"}
        if agent_id:
            bot["metadata"] = {"synkora_agent_id": agent_id}
        return {"event": event, "data": {"bot": bot}}

    def test_rate_limited(self, client, limiter, verify):
        limiter.check.return_value = SimpleNamespace(allowed=False)
        resp = client.post(URL, json=self._event("bot.status_change"), headers=HEADERS)
        assert resp.status_code == 429
        assert "120 requests per minute" in resp.json()["detail"]
        assert limiter.check.await_args.kwargs["max_requests"] == 120
        verify.assert_not_called()

    def test_empty_body(self, client, verify):
        resp = client.post(URL, content=b"", headers=HEADERS)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Empty request body"
        verify.assert_not_called()

    def test_invalid_json(self, client, verify):
        resp = client.post(URL, content=b"{not json", headers=HEADERS)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid JSON payload"
        verify.assert_not_called()

    def test_no_secret_configured_is_503(self, client, verify, db):
        verify.return_value = False
        resp = client.post(URL, json=self._event("bot.status_change"), headers=HEADERS)
        assert resp.status_code == 503
        db.execute.assert_not_called()

    def test_bad_signature_is_401(self, client, verify, db):
        verify.return_value = None
        resp = client.post(URL, json=self._event("bot.status_change"), headers=HEADERS)
        assert resp.status_code == 401
        db.execute.assert_not_called()

    def test_duplicate_delivery_is_not_processed_again(self, client, db, handlers):
        db.execute.return_value = _scalar(None)
        resp = client.post(URL, json=self._event("bot.status_change"), headers=HEADERS)
        assert resp.status_code == 200
        assert resp.json() == {"status": "duplicate"}
        handlers.status.assert_not_called()
        db.rollback.assert_awaited_once()
        db.commit.assert_not_called()

    def test_status_change_is_dispatched_and_committed(self, client, db, handlers):
        event = self._event("bot.status_change")
        resp = client.post(URL, json=event, headers=HEADERS)
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok", "event": "bot.status_change"}
        handlers.status.assert_awaited_once_with(db, event, AGENT_ID)
        db.commit.assert_awaited_once()

    def test_transcript_data_is_dispatched(self, client, db, handlers):
        event = self._event("transcript.data")
        resp = client.post(URL, json=event, headers={"svix-id": "legacy-1"})
        assert resp.status_code == 200
        handlers.transcript.assert_awaited_once_with(db, event, AGENT_ID)

    @pytest.mark.parametrize("event_type", ["participant_events.join", "participant_events.leave"])
    def test_participant_events_are_dispatched(self, client, db, handlers, event_type):
        event = self._event(event_type)
        resp = client.post(URL, json=event, headers=HEADERS)
        assert resp.status_code == 200
        handlers.participant.assert_awaited_once_with(db, event, AGENT_ID)

    @pytest.mark.parametrize("event_type", ["transcript.partial_data", "something.else"])
    def test_events_without_a_handler_are_acknowledged(self, client, db, handlers, event_type):
        resp = client.post(URL, json=self._event(event_type), headers=HEADERS)
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok", "event": event_type}
        handlers.status.assert_not_called()
        handlers.transcript.assert_not_called()
        handlers.participant.assert_not_called()
        db.commit.assert_awaited_once()

    def test_tenant_signed_webhook_cannot_target_another_tenants_agent(self, client, db, verify, handlers, monkeypatch):
        tenant = uuid.uuid4()
        verify.return_value = ("whsec_t", tenant)
        in_tenant = AsyncMock(return_value=False)
        monkeypatch.setattr(webhooks, "_agent_in_tenant", in_tenant)
        event = self._event("bot.status_change")
        resp = client.post(URL, json=event, headers=HEADERS)
        assert resp.status_code == 200
        in_tenant.assert_awaited_once_with(db, AGENT_ID, tenant)
        handlers.status.assert_awaited_once_with(db, event, None)

    def test_tenant_signed_webhook_for_its_own_agent_is_routed(self, client, db, verify, handlers, monkeypatch):
        verify.return_value = ("whsec_t", uuid.uuid4())
        monkeypatch.setattr(webhooks, "_agent_in_tenant", AsyncMock(return_value=True))
        event = self._event("bot.status_change")
        resp = client.post(URL, json=event, headers=HEADERS)
        assert resp.status_code == 200
        handlers.status.assert_awaited_once_with(db, event, AGENT_ID)

    def test_handler_failure_rolls_back_and_asks_for_retry(self, client, db, handlers):
        handlers.status.side_effect = RuntimeError("boom")
        resp = client.post(URL, json=self._event("bot.status_change"), headers=HEADERS)
        assert resp.status_code == 503
        assert resp.json()["detail"] == "Webhook processing failed; please retry"
        db.rollback.assert_awaited_once()
        db.commit.assert_not_called()


class TestReceiveWebhookCancellation:
    """Non-Exception BaseExceptions must roll back and propagate instead of being turned into a 503."""

    def _request(self):
        request = MagicMock()
        request.client = None
        request.headers = {"webhook-id": "msg-1"}
        request.body = AsyncMock(return_value=b'{"event": "bot.status_change", "data": {"bot": {"id": "b"}}}')
        return request

    @pytest.fixture(autouse=True)
    def _wiring(self, monkeypatch):
        limiter = MagicMock()
        limiter.check = AsyncMock(return_value=SimpleNamespace(allowed=True))
        monkeypatch.setattr(webhooks, "get_rate_limiter", lambda: limiter)
        monkeypatch.setattr(webhooks, "_verify_and_identify", AsyncMock(return_value=("whsec_p", None)))

    @pytest.mark.parametrize("error", [asyncio.CancelledError, KeyboardInterrupt])
    async def test_base_exceptions_propagate_after_rollback(self, monkeypatch, error):
        monkeypatch.setattr(webhooks, "_handle_bot_status_change", AsyncMock(side_effect=error()))
        db = AsyncMock()
        db.execute.return_value = _scalar("event-key")
        with pytest.raises(error):
            await webhooks.receive_recall_webhook(self._request(), db)
        db.rollback.assert_awaited_once()
        db.commit.assert_not_called()
