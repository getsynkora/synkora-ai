"""Coverage for the platform engineer agent controller (status, LLM config read/upsert)."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.platform_agent import PLATFORM_ENGINEER_AGENT_NAME, router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.auth_service import AuthService

TENANT_ID = uuid.uuid4()
AGENT = SimpleNamespace(id=uuid.uuid4())
RESTRICTIONS = "src.services.billing.plan_restriction_service.PlanRestrictionService"
LLM = "src.controllers.platform_agent.LLMConfigService"
PAYLOAD = {"name": "main", "provider": "openai", "model_name": "gpt-4o"}


def _scalar(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _config(**overrides):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    fields = {
        "id": uuid.uuid4(),
        "agent_id": AGENT.id,
        "tenant_id": TENANT_ID,
        "name": "main",
        "provider": "openai",
        "model_name": "gpt-4o",
        "api_base": None,
        "temperature": 0.7,
        "max_tokens": None,
        "top_p": None,
        "additional_params": {},
        "is_default": True,
        "display_order": 0,
        "enabled": True,
        "routing_rules": None,
        "routing_weight": None,
        "created_at": now,
        "updated_at": now,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


@pytest.fixture(autouse=True)
def admin_role(monkeypatch):
    monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def restrictions():
    with patch(RESTRICTIONS) as cls:
        instance = AsyncMock()
        instance.check_feature_access.return_value = True
        instance.get_tenant_plan.return_value = SimpleNamespace(tier=SimpleNamespace(value="PRO"))
        cls.return_value = instance
        yield instance


@pytest.fixture
def llm():
    with patch(LLM) as service:
        service.get_agent_configs = AsyncMock(return_value=[])
        service.update_config = AsyncMock()
        service.create_config = AsyncMock()
        yield service


@pytest.fixture
def client(db, restrictions, llm):
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4())
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    return TestClient(app)


class TestStatus:
    def test_agent_not_seeded(self, client, db, restrictions):
        restrictions.get_tenant_plan.return_value = None
        restrictions.check_feature_access.return_value = False
        db.execute.return_value = _scalar(None)
        resp = client.get("/status")
        assert resp.status_code == 200
        assert resp.json() == {
            "has_access": False,
            "is_configured": False,
            "agent_name": PLATFORM_ENGINEER_AGENT_NAME,
            "provider": None,
            "model_name": None,
            "plan_tier": "FREE",
        }
        restrictions.check_feature_access.assert_awaited_once_with(TENANT_ID, "platform_engineer_agent")

    def test_configured_agent(self, client, db):
        db.execute.side_effect = [
            _scalar(AGENT),
            _scalar(SimpleNamespace(api_key="enc", provider="anthropic", model_name="claude")),
        ]
        resp = client.get("/status")
        body = resp.json()
        assert body["has_access"] is True
        assert body["is_configured"] is True
        assert (body["provider"], body["model_name"], body["plan_tier"]) == ("anthropic", "claude", "PRO")

    def test_agent_without_llm_config(self, client, db):
        db.execute.side_effect = [_scalar(AGENT), _scalar(None)]
        body = client.get("/status").json()
        assert body["is_configured"] is False
        assert body["provider"] is None

    def test_config_without_key_is_not_configured(self, client, db):
        db.execute.side_effect = [
            _scalar(AGENT),
            _scalar(SimpleNamespace(api_key="", provider="openai", model_name="gpt-4o")),
        ]
        body = client.get("/status").json()
        assert body["is_configured"] is False
        assert body["provider"] == "openai"


class TestGetLLMConfig:
    def test_null_when_agent_missing(self, client, db, llm):
        db.execute.return_value = _scalar(None)
        resp = client.get("/llm-config")
        assert resp.status_code == 200
        assert resp.json() is None
        llm.get_agent_configs.assert_not_called()

    def test_null_when_no_config(self, client, db, llm):
        db.execute.return_value = _scalar(AGENT)
        resp = client.get("/llm-config")
        assert resp.json() is None
        llm.get_agent_configs.assert_awaited_once_with(session=db, agent_id=AGENT.id, tenant_id=TENANT_ID)

    def test_returns_first_config(self, client, db, llm):
        first = _config(name="first")
        llm.get_agent_configs.return_value = [first, _config(name="second")]
        db.execute.return_value = _scalar(AGENT)
        resp = client.get("/llm-config")
        assert resp.json()["name"] == "first"
        assert resp.json()["id"] == str(first.id)
        assert "api_key" not in resp.json()


class TestUpsertLLMConfig:
    def test_plan_without_access_is_403(self, client, restrictions, llm, db):
        restrictions.check_feature_access.return_value = False
        resp = client.post("/llm-config", json=PAYLOAD)
        assert resp.status_code == 403
        llm.create_config.assert_not_called()
        db.commit.assert_not_called()

    def test_missing_agent_is_404(self, client, db, llm):
        db.execute.return_value = _scalar(None)
        resp = client.post("/llm-config", json=PAYLOAD)
        assert resp.status_code == 404
        llm.create_config.assert_not_called()

    def test_creates_when_no_config_exists(self, client, db, llm):
        db.execute.return_value = _scalar(AGENT)
        llm.create_config.return_value = _config()
        with patch("src.controllers.agents.llm_configs.invalidate_agent_llm_cache") as invalidate:
            resp = client.post("/llm-config", json={**PAYLOAD, "api_key": "sk-1"})
        assert resp.status_code == 200
        kwargs = llm.create_config.await_args.kwargs
        assert kwargs["api_key"] == "sk-1"
        assert kwargs["is_default"] is True
        assert kwargs["agent_id"] == AGENT.id
        assert kwargs["tenant_id"] == TENANT_ID
        db.commit.assert_awaited_once()
        invalidate.assert_called_once_with(PLATFORM_ENGINEER_AGENT_NAME, str(TENANT_ID))

    def test_create_without_key_stores_empty_key(self, client, db, llm):
        db.execute.return_value = _scalar(AGENT)
        llm.create_config.return_value = _config()
        with patch("src.controllers.agents.llm_configs.invalidate_agent_llm_cache"):
            resp = client.post("/llm-config", json=PAYLOAD)
        assert resp.status_code == 200
        assert llm.create_config.await_args.kwargs["api_key"] == ""

    def test_update_keeps_stored_key_when_endpoint_unchanged(self, client, db, llm):
        existing = _config()
        db.execute.return_value = _scalar(AGENT)
        llm.get_agent_configs.return_value = [existing]
        llm.update_config.return_value = _config(model_name="gpt-4.1")
        with patch("src.controllers.agents.llm_configs.invalidate_agent_llm_cache"):
            resp = client.post("/llm-config", json={**PAYLOAD, "model_name": "gpt-4.1"})
        assert resp.status_code == 200
        assert resp.json()["model_name"] == "gpt-4.1"
        kwargs = llm.update_config.await_args.kwargs
        assert kwargs["config_id"] == existing.id
        assert kwargs["model_name"] == "gpt-4.1"
        assert "api_key" not in kwargs
        llm.create_config.assert_not_called()

    @pytest.mark.parametrize("change", [{"provider": "anthropic"}, {"api_base": "https://other.example/v1"}])
    def test_changing_endpoint_without_key_is_refused(self, client, db, llm, change):
        db.execute.return_value = _scalar(AGENT)
        llm.get_agent_configs.return_value = [_config()]
        resp = client.post("/llm-config", json={**PAYLOAD, **change})
        assert resp.status_code == 400
        assert "Re-enter the API key" in resp.json()["detail"]
        llm.update_config.assert_not_called()
        db.commit.assert_not_called()

    def test_changing_provider_with_new_key_updates_key(self, client, db, llm):
        db.execute.return_value = _scalar(AGENT)
        llm.get_agent_configs.return_value = [_config()]
        llm.update_config.return_value = _config(provider="anthropic")
        with patch("src.controllers.agents.llm_configs.invalidate_agent_llm_cache"):
            resp = client.post("/llm-config", json={**PAYLOAD, "provider": "anthropic", "api_key": "sk-new"})
        assert resp.status_code == 200
        assert llm.update_config.await_args.kwargs["api_key"] == "sk-new"
        assert llm.update_config.await_args.kwargs["provider"] == "anthropic"

    def test_cache_invalidation_failure_does_not_fail_the_request(self, client, db, llm):
        db.execute.return_value = _scalar(AGENT)
        llm.create_config.return_value = _config()
        with patch(
            "src.controllers.agents.llm_configs.invalidate_agent_llm_cache", side_effect=RuntimeError("redis down")
        ):
            resp = client.post("/llm-config", json={**PAYLOAD, "api_key": "sk-1"})
        assert resp.status_code == 200
        db.commit.assert_awaited_once()
