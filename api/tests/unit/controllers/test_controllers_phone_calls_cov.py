"""Coverage for the phone calls controller: Vapi webhook guards and the management endpoints."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.config.settings import settings
from src.controllers import phone_calls
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.auth_service import AuthService
from src.services.phone.phone_config_service import PhoneNumberAgentNotFoundError, PhoneNumberConflictError

TENANT_ID = uuid.uuid4()
ACCOUNT_ID = uuid.uuid4()
WEBHOOK = "/api/v1/phone/webhook/vapi"
SECRET = {"x-vapi-secret": "s3cret"}


def _scalar(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _scalars(values):
    result = MagicMock()
    result.scalars.return_value.all.return_value = values
    return result


@pytest.fixture
def check_permission(monkeypatch):
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(AuthService, "check_permission", check)
    return check


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def config_service():
    with patch.object(phone_calls, "PhoneConfigService") as service:
        for name in (
            "list_phone_numbers",
            "add_phone_number",
            "remove_phone_number",
            "save_vapi_credential",
            "has_credential",
            "save_phone_config",
            "get_vapi_api_key",
            "register_webhook_with_vapi",
        ):
            setattr(service, name, AsyncMock())
        yield service


@pytest.fixture
def client(db, config_service, check_permission):
    app = FastAPI()
    app.include_router(phone_calls.public_router)
    app.include_router(phone_calls.router)
    app.include_router(phone_calls.agent_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=ACCOUNT_ID)
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    return TestClient(app)


class TestVapiWebhook:
    @pytest.fixture
    def provider(self, monkeypatch):
        mock = MagicMock()
        mock._find_phone_number = AsyncMock(return_value=None)
        mock._find_agent_by_assistant_id = AsyncMock(return_value=None)
        mock.verify_signature = MagicMock(return_value=True)
        mock.handle_webhook = AsyncMock(return_value={"handled": True})
        monkeypatch.setattr(phone_calls, "get_call_provider", lambda name: mock)
        return mock

    def _agent(self, **overrides):
        fields = {
            "id": uuid.uuid4(),
            "is_active": True,
            "phone_config": {"webhook_secret": "s3cret", "vapi_assistant_id": "asst-1"},
        }
        fields.update(overrides)
        return SimpleNamespace(**fields)

    def test_invalid_json(self, client, provider, db):
        resp = client.post(WEBHOOK, content=b"{nope", headers=SECRET)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid JSON"
        db.execute.assert_not_called()

    @pytest.mark.parametrize("payload", [["a list"], {"message": "text"}, {"message": {"call": "not-a-dict"}}])
    def test_payload_without_a_call_object(self, client, provider, db, payload):
        resp = client.post(WEBHOOK, json=payload, headers=SECRET)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid call payload"
        db.execute.assert_not_called()

    @pytest.mark.parametrize("call", [{}, {"id": 42}, {"id": "x" * 256}])
    def test_invalid_call_id(self, client, provider, db, call):
        resp = client.post(WEBHOOK, json={"message": {"call": call}}, headers=SECRET)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid call ID"
        db.execute.assert_not_called()

    def test_unregistered_phone_number_is_refused(self, client, provider, db):
        db.execute.side_effect = [MagicMock(), _scalar(None)]
        payload = {"message": {"type": "call-started", "call": {"id": "c1", "phoneNumber": {"number": "+15550001"}}}}
        resp = client.post(WEBHOOK, json=payload, headers=SECRET)
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Unknown webhook integration"
        provider._find_phone_number.assert_awaited_once_with("+15550001", db, None)
        provider.handle_webhook.assert_not_called()

    def test_call_that_routes_to_no_agent_is_refused(self, client, provider, db):
        db.execute.side_effect = [MagicMock(), _scalar(None)]
        payload = {"message": {"type": "call-started", "call": {"id": "c1", "assistantId": "asst-1"}}}
        resp = client.post(WEBHOOK, json=payload, headers=SECRET)
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Unknown webhook integration"
        provider.handle_webhook.assert_not_called()

    def test_inactive_agent_is_refused(self, client, provider, db):
        provider._find_agent_by_assistant_id.return_value = self._agent(is_active=False)
        db.execute.side_effect = [MagicMock(), _scalar(None)]
        payload = {"message": {"type": "call-started", "call": {"id": "c1", "assistantId": "asst-1"}}}
        resp = client.post(WEBHOOK, json=payload, headers=SECRET)
        assert resp.status_code == 401
        provider.verify_signature.assert_not_called()

    def test_assistant_mismatch_is_refused(self, client, provider, db):
        provider._find_agent_by_assistant_id.return_value = self._agent()
        db.execute.side_effect = [MagicMock(), _scalar(None)]
        payload = {"message": {"type": "call-started", "call": {"id": "c1", "assistantId": "asst-other"}}}
        resp = client.post(WEBHOOK, json=payload, headers=SECRET)
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Webhook assistant mismatch"
        provider.handle_webhook.assert_not_called()

    def test_repeated_call_started_is_acknowledged_without_reprocessing(self, client, provider, db):
        agent = self._agent()
        db.execute.side_effect = [MagicMock(), _scalar(SimpleNamespace(agent_id=agent.id))]
        db.get.return_value = agent
        payload = {"message": {"type": "call-started", "call": {"id": "c1", "assistantId": "asst-1"}}}
        provider._find_agent_by_assistant_id.return_value = agent
        resp = client.post(WEBHOOK, json=payload, headers=SECRET)
        assert resp.status_code == 200
        assert resp.json() == {}
        provider.handle_webhook.assert_not_called()

    def test_event_for_a_call_that_never_started_is_404(self, client, provider, db):
        provider._find_agent_by_assistant_id.return_value = self._agent()
        db.execute.side_effect = [MagicMock(), _scalar(None)]
        payload = {"message": {"type": "end-of-call-report", "call": {"id": "c1", "assistantId": "asst-1"}}}
        resp = client.post(WEBHOOK, json=payload, headers=SECRET)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Unknown call"
        provider.handle_webhook.assert_not_called()

    def test_new_call_on_a_registered_number_is_handled(self, client, provider, db):
        agent = self._agent()
        provider._find_phone_number.return_value = SimpleNamespace(agent_id=agent.id)
        db.execute.side_effect = [MagicMock(), _scalar(None)]
        db.get.return_value = agent
        payload = {
            "message": {
                "type": "call-started",
                "call": {"id": "c1", "assistantId": "asst-1", "phoneNumber": {"number": "+15550001"}},
            }
        }
        resp = client.post(WEBHOOK, json=payload, headers=SECRET)
        assert resp.status_code == 200
        assert resp.json() == {"handled": True}
        provider._find_phone_number.assert_awaited_once_with("+15550001", db, "asst-1")
        assert provider.verify_signature.call_args.args[1:] == ({"x-vapi-secret": "s3cret"}, "s3cret")
        assert provider.handle_webhook.await_args.args[0] == payload


class TestPhoneNumbers:
    def test_list(self, client, config_service, db):
        number = MagicMock()
        number.to_dict.return_value = {"phone_number": "+15550001"}
        config_service.list_phone_numbers.return_value = [number]
        resp = client.get("/api/v1/phone/numbers")
        assert resp.status_code == 200
        assert resp.json() == [{"phone_number": "+15550001"}]
        config_service.list_phone_numbers.assert_awaited_once_with(TENANT_ID, db)

    def test_add(self, client, config_service, db):
        agent_id = uuid.uuid4()
        config_service.add_phone_number.return_value.to_dict = MagicMock(return_value={"id": "n1"})
        resp = client.post("/api/v1/phone/numbers", json={"phone_number": "+15550001", "agent_id": str(agent_id)})
        assert resp.status_code == 201
        assert resp.json() == {"id": "n1"}
        config_service.add_phone_number.assert_awaited_once_with(
            tenant_id=TENANT_ID, agent_id=agent_id, phone_number="+15550001", provider="vapi", db=db
        )

    def test_add_for_unknown_agent(self, client, config_service):
        config_service.add_phone_number.side_effect = PhoneNumberAgentNotFoundError()
        resp = client.post("/api/v1/phone/numbers", json={"phone_number": "+15550001", "agent_id": str(uuid.uuid4())})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Agent not found"

    def test_add_number_in_use(self, client, config_service):
        config_service.add_phone_number.side_effect = PhoneNumberConflictError("already active elsewhere")
        resp = client.post("/api/v1/phone/numbers", json={"phone_number": "+15550001", "agent_id": str(uuid.uuid4())})
        assert resp.status_code == 409
        assert resp.json()["detail"] == "already active elsewhere"

    def test_remove(self, client, config_service, db):
        number_id = uuid.uuid4()
        config_service.remove_phone_number.return_value = True
        resp = client.delete(f"/api/v1/phone/numbers/{number_id}")
        assert resp.status_code == 204
        config_service.remove_phone_number.assert_awaited_once_with(number_id, TENANT_ID, db)

    def test_remove_unknown_number(self, client, config_service):
        config_service.remove_phone_number.return_value = False
        resp = client.delete(f"/api/v1/phone/numbers/{uuid.uuid4()}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Phone number not found"


class TestCalls:
    def _call(self, conversation_id=None):
        call = MagicMock()
        call.conversation_id = conversation_id
        call.to_dict.return_value = {"id": "call-1"}
        return call

    def test_list_calls(self, client, db):
        db.execute.return_value = _scalars([self._call(), self._call()])
        resp = client.get(f"/api/v1/phone/calls?agent_id={uuid.uuid4()}&page=2&page_size=5")
        assert resp.status_code == 200
        assert resp.json() == [{"id": "call-1"}, {"id": "call-1"}]
        statement = db.execute.await_args.args[0]
        compiled = statement.compile()
        assert list(compiled.params.values()).count(5) == 2  # LIMIT 5 and OFFSET 5 (page 2)
        assert "agent_id" in str(compiled)

    def test_get_unknown_call(self, client, db):
        db.execute.return_value = _scalar(None)
        resp = client.get(f"/api/v1/phone/calls/{uuid.uuid4()}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Call not found"

    def test_get_call_without_conversation(self, client, db):
        db.execute.return_value = _scalar(self._call())
        resp = client.get(f"/api/v1/phone/calls/{uuid.uuid4()}")
        assert resp.status_code == 200
        assert resp.json() == {"id": "call-1"}
        assert db.execute.await_count == 1

    def test_get_call_includes_transcript(self, client, db):
        created = datetime(2026, 1, 1, tzinfo=UTC)
        messages = [
            SimpleNamespace(role="user", content="hello", created_at=created),
            SimpleNamespace(role="assistant", content="hi", created_at=None),
        ]
        db.execute.side_effect = [_scalar(self._call(conversation_id=uuid.uuid4())), _scalars(messages)]
        resp = client.get(f"/api/v1/phone/calls/{uuid.uuid4()}")
        assert resp.status_code == 200
        assert resp.json()["messages"] == [
            {"role": "user", "content": "hello", "created_at": created.isoformat()},
            {"role": "assistant", "content": "hi", "created_at": None},
        ]


class TestCredentials:
    def test_save(self, client, config_service, db):
        resp = client.post("/api/v1/phone/credentials", json={"provider": "vapi", "api_key": "key-1"})
        assert resp.status_code == 201
        assert resp.json() == {"status": "saved"}
        config_service.save_vapi_credential.assert_awaited_once_with(TENANT_ID, "key-1", db)

    def test_unsupported_provider(self, client, config_service):
        resp = client.post("/api/v1/phone/credentials", json={"provider": "twilio", "api_key": "key-1"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Unsupported provider"
        config_service.save_vapi_credential.assert_not_called()

    @pytest.mark.parametrize("configured", [True, False])
    def test_check(self, client, config_service, db, configured):
        config_service.has_credential.return_value = configured
        resp = client.get("/api/v1/phone/credentials")
        assert resp.json() == {"provider": "vapi", "configured": configured}
        config_service.has_credential.assert_awaited_once_with(TENANT_ID, "vapi", db)


class TestAgentPhoneConfig:
    def test_get_unknown_agent(self, client, db):
        db.execute.return_value = _scalar(None)
        resp = client.get("/api/v1/agents/missing/phone-config")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Agent not found"

    def test_admin_reads_the_webhook_secret(self, client, db, check_permission):
        db.execute.return_value = _scalar(SimpleNamespace(phone_config={"enabled": True, "webhook_secret": "s3cret"}))
        resp = client.get("/api/v1/agents/bot/phone-config")
        assert resp.json() == {"enabled": True, "webhook_secret": "s3cret"}

    def test_non_admin_gets_a_masked_secret(self, client, db, check_permission):
        check_permission.return_value = False
        agent = SimpleNamespace(phone_config={"enabled": True, "webhook_secret": "s3cret"})
        db.execute.return_value = _scalar(agent)
        resp = client.get("/api/v1/agents/bot/phone-config")
        assert resp.json() == {"enabled": True, "webhook_secret": "********"}
        assert agent.phone_config["webhook_secret"] == "s3cret"  # the stored config is not changed

    def test_agent_without_phone_config(self, client, db, check_permission):
        db.execute.return_value = _scalar(SimpleNamespace(phone_config=None))
        resp = client.get("/api/v1/agents/bot/phone-config")
        assert resp.json() == {}
        check_permission.assert_not_called()

    def test_save_unknown_agent(self, client, db, config_service):
        db.execute.return_value = _scalar(None)
        resp = client.put("/api/v1/agents/missing/phone-config", json={"enabled": True})
        assert resp.status_code == 404
        config_service.save_phone_config.assert_not_called()

    def test_save_disabled_config_does_not_contact_vapi(self, client, db, config_service):
        agent = SimpleNamespace(id=uuid.uuid4())
        db.execute.return_value = _scalar(agent)
        resp = client.put("/api/v1/agents/bot/phone-config", json={"enabled": False, "greeting": "Hello"})
        assert resp.status_code == 200
        assert resp.json()["greeting"] == "Hello"
        assert "vapi_assistant_id" not in resp.json()
        config_service.save_phone_config.assert_awaited_once()
        assert config_service.save_phone_config.await_args.args[:2] == (agent.id, TENANT_ID)
        config_service.get_vapi_api_key.assert_not_called()

    def test_save_enabled_without_api_key(self, client, db, config_service):
        db.execute.return_value = _scalar(SimpleNamespace(id=uuid.uuid4()))
        config_service.get_vapi_api_key.return_value = None
        resp = client.put("/api/v1/agents/bot/phone-config", json={"enabled": True})
        assert resp.status_code == 200
        config_service.register_webhook_with_vapi.assert_not_called()
        assert config_service.save_phone_config.await_count == 1

    def test_save_enabled_without_base_url(self, client, db, config_service, monkeypatch):
        monkeypatch.setattr(settings, "app_base_url", "")
        db.execute.return_value = _scalar(SimpleNamespace(id=uuid.uuid4()))
        config_service.get_vapi_api_key.return_value = "key-1"
        resp = client.put("/api/v1/agents/bot/phone-config", json={"enabled": True})
        assert resp.status_code == 200
        config_service.register_webhook_with_vapi.assert_not_called()

    def test_save_enabled_registers_the_assistant(self, client, db, config_service, monkeypatch):
        monkeypatch.setattr(settings, "app_base_url", "https://app.example.com")
        agent = SimpleNamespace(id=uuid.uuid4())
        db.execute.return_value = _scalar(agent)
        config_service.get_vapi_api_key.return_value = "key-1"
        config_service.register_webhook_with_vapi.return_value = "asst-9"
        resp = client.put("/api/v1/agents/bot/phone-config", json={"enabled": True})
        assert resp.status_code == 200
        assert resp.json()["vapi_assistant_id"] == "asst-9"
        config_service.register_webhook_with_vapi.assert_awaited_once_with("bot", "key-1", "https://app.example.com")
        assert config_service.save_phone_config.await_count == 2
        assert config_service.save_phone_config.await_args.args[2]["vapi_assistant_id"] == "asst-9"

    def test_save_enabled_when_registration_returns_nothing(self, client, db, config_service, monkeypatch):
        monkeypatch.setattr(settings, "app_base_url", "https://app.example.com")
        db.execute.return_value = _scalar(SimpleNamespace(id=uuid.uuid4()))
        config_service.get_vapi_api_key.return_value = "key-1"
        config_service.register_webhook_with_vapi.return_value = None
        resp = client.put("/api/v1/agents/bot/phone-config", json={"enabled": True})
        assert resp.status_code == 200
        assert "vapi_assistant_id" not in resp.json()
        assert config_service.save_phone_config.await_count == 1
