"""Security follow-ups: Vapi phone-number lookup and phone-config secret exposure."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.phone_calls import agent_router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.voice.inbound.vapi_provider import VapiProvider


def _rows_result(rows):
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    return result


class TestVapiFindPhoneNumber:
    @pytest.mark.asyncio
    async def test_duplicate_numbers_do_not_raise_and_prefer_assistant_match(self):
        first = SimpleNamespace(agent_id=uuid.uuid4())
        second = SimpleNamespace(agent_id=uuid.uuid4())
        agents = {
            first.agent_id: SimpleNamespace(phone_config={"vapi_assistant_id": "asst_other"}),
            second.agent_id: SimpleNamespace(phone_config={"vapi_assistant_id": "asst_1"}),
        }
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_rows_result([first, second]))
        db.get = AsyncMock(side_effect=lambda _model, agent_id: agents[agent_id])

        found = await VapiProvider()._find_phone_number("+15550001111", db, "asst_1")

        assert found is second

    @pytest.mark.asyncio
    async def test_duplicate_numbers_without_assistant_pick_oldest(self):
        first, second = SimpleNamespace(agent_id=uuid.uuid4()), SimpleNamespace(agent_id=uuid.uuid4())
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_rows_result([first, second]))

        assert await VapiProvider()._find_phone_number("+15550001111", db, "") is first

    @pytest.mark.asyncio
    async def test_call_started_passes_assistant_id(self):
        provider = VapiProvider()
        with (
            patch.object(provider, "_find_phone_number", AsyncMock(return_value=None)) as find,
            patch.object(provider, "_find_agent_by_assistant_id", AsyncMock(return_value=None)),
        ):
            payload = {"message": {"call": {"id": "c1", "phoneNumber": {"number": "+1555"}, "assistantId": "asst_9"}}}
            try:
                await provider._handle_call_started(payload, AsyncMock())
            except Exception:
                pass
        find.assert_awaited_once()
        assert find.await_args.args[2] == "asst_9"


@pytest.fixture
def phone_client():
    app = FastAPI()
    app.include_router(agent_router)
    tenant_id = uuid.uuid4()
    account = SimpleNamespace(id=uuid.uuid4())
    db = AsyncMock()
    agent = SimpleNamespace(id=uuid.uuid4(), phone_config={"enabled": True, "webhook_secret": "s3cret"})
    result = MagicMock()
    result.scalar_one_or_none.return_value = agent
    db.execute = AsyncMock(return_value=result)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: account
    return TestClient(app), agent


class TestPhoneConfigSecret:
    def test_member_sees_masked_secret(self, phone_client):
        client, agent = phone_client
        with patch("src.controllers.phone_calls.AuthService.check_permission", AsyncMock(return_value=False)):
            resp = client.get("/api/v1/agents/my-agent/phone-config")
        assert resp.status_code == 200
        assert resp.json()["webhook_secret"] != "s3cret"
        assert resp.json()["enabled"] is True
        # The stored config is not mutated by masking.
        assert agent.phone_config["webhook_secret"] == "s3cret"

    def test_admin_sees_secret(self, phone_client):
        client, _ = phone_client
        with patch("src.controllers.phone_calls.AuthService.check_permission", AsyncMock(return_value=True)):
            resp = client.get("/api/v1/agents/my-agent/phone-config")
        assert resp.json()["webhook_secret"] == "s3cret"

    def test_put_requires_admin(self, phone_client):
        client, _ = phone_client
        with (
            patch("src.middleware.auth_middleware.AuthService.check_permission", AsyncMock(return_value=False)),
            patch("src.controllers.phone_calls.PhoneConfigService.save_phone_config", AsyncMock()) as save,
        ):
            resp = client.put("/api/v1/agents/my-agent/phone-config", json={"enabled": False})
        assert resp.status_code == 403
        save.assert_not_awaited()
