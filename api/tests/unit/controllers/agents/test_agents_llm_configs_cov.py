"""Coverage tests for the agent LLM configuration controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.controllers.agents import llm_configs as mod
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.auth_service import AuthService

TENANT_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()
CONFIG_ID = uuid.uuid4()
NOW = datetime(2026, 1, 1, tzinfo=UTC)
ZERO_TENANT = "00000000-0000-0000-0000-000000000000"


def _one(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _agent(tenant_id=TENANT_ID):
    return SimpleNamespace(id=AGENT_ID, tenant_id=tenant_id, slug="my-agent")


def _config(agent_id=AGENT_ID, **kw):
    defaults = {
        "id": CONFIG_ID,
        "agent_id": agent_id,
        "tenant_id": TENANT_ID,
        "name": "Primary",
        "provider": "openai",
        "model_name": "gpt-4o",
        "api_base": "https://internal.example",
        "temperature": 0.5,
        "max_tokens": 100,
        "top_p": 1.0,
        "additional_params": {"header": "secret"},
        "is_default": True,
        "display_order": 0,
        "enabled": True,
        "routing_rules": {"intent": "code"},
        "routing_weight": 1.0,
        "created_at": NOW,
        "updated_at": NOW,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def service():
    with patch.object(mod, "LLMConfigService") as svc:
        for name in (
            "create_config",
            "get_agent_configs",
            "get_config",
            "update_config",
            "delete_config",
            "set_default_config",
            "reorder_configs",
        ):
            setattr(svc, name, AsyncMock())
        yield svc


@pytest.fixture
def invalidate():
    with patch.object(mod, "invalidate_agent_llm_cache") as m:
        yield m


@pytest.fixture
def client(db, monkeypatch, service, invalidate):
    app = FastAPI()
    app.include_router(mod.router)
    app.include_router(mod.providers_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))
    return TestClient(app)


class TestInvalidateAgentLlmCache:
    def _patches(self, redis, manager, pool):
        cache = MagicMock()
        cache._agent_config_key.return_value = "cfg-key"
        cache._build_key.return_value = "llm_configs:*:my-agent"
        return cache, (
            patch.object(mod, "get_agent_cache", return_value=cache),
            patch("src.config.redis.get_redis", return_value=redis),
            patch("src.services.agents.agent_manager.AgentManager", return_value=manager),
            patch("src.services.performance.llm_client_pool.get_llm_client_pool", return_value=pool),
        )

    def test_deletes_keys_unregisters_and_evicts(self):
        redis = MagicMock()
        redis.scan_iter.return_value = ["llm_configs:t:my-agent"]
        manager = MagicMock()
        manager.registry.__contains__.return_value = True
        # Tenant-scoped unregister misses, the platform (zero-UUID) fallback succeeds
        manager.registry.unregister.side_effect = [KeyError("my-agent"), None]
        pool = MagicMock()
        cache, patches = self._patches(redis, manager, pool)
        with patches[0], patches[1], patches[2], patches[3]:
            mod.invalidate_agent_llm_cache("my-agent", "tenant-1", provider="openai", model_name="gpt-4o")

        cache._agent_config_key.assert_called_once_with("my-agent", "tenant-1")
        redis.scan_iter.assert_called_once_with("llm_configs:*:my-agent")
        redis.delete.assert_called_once_with("cfg-key", "llm_configs:t:my-agent")
        assert [c.args for c in manager.registry.unregister.call_args_list] == [
            ("my-agent", "tenant-1"),
            ("my-agent", ZERO_TENANT),
        ]
        pool.evict_by_model.assert_called_once_with("openai", "gpt-4o")

    def test_without_redis_and_unregistered_agent(self):
        manager = MagicMock()
        manager.registry.__contains__.return_value = False
        pool = MagicMock()
        _, patches = self._patches(None, manager, pool)
        with patches[0], patches[1], patches[2], patches[3]:
            mod.invalidate_agent_llm_cache("my-agent", "tenant-1")
        manager.registry.unregister.assert_not_called()
        pool.evict_by_model.assert_not_called()

    def test_failures_are_swallowed(self):
        redis = MagicMock()
        redis.scan_iter.side_effect = RuntimeError("redis down")
        with (
            patch.object(mod, "get_agent_cache", return_value=MagicMock()),
            patch("src.config.redis.get_redis", return_value=redis),
            patch("src.services.agents.agent_manager.AgentManager", side_effect=RuntimeError("no manager")),
            patch(
                "src.services.performance.llm_client_pool.get_llm_client_pool", side_effect=RuntimeError("no pool")
            ) as get_pool,
        ):
            assert mod.invalidate_agent_llm_cache("my-agent", "t", provider="openai", model_name="gpt-4o") is None
        redis.delete.assert_not_called()
        get_pool.assert_called_once()


class TestGetAgentByNameOrId:
    async def test_uuid_falls_back_to_public(self, db):
        agent = _agent()
        db.execute.side_effect = [_one(None), _one(agent)]
        assert await mod.get_agent_by_name_or_id(str(AGENT_ID), TENANT_ID, db) is agent
        assert db.execute.await_count == 2

    async def test_uuid_private_only(self, db):
        db.execute.return_value = _one(None)
        with pytest.raises(HTTPException) as exc:
            await mod.get_agent_by_name_or_id(str(AGENT_ID), TENANT_ID, db, allow_public=False)
        assert exc.value.status_code == 404
        assert db.execute.await_count == 1

    async def test_slug_falls_back_to_public(self, db):
        agent = _agent()
        db.execute.side_effect = [_one(None), _one(agent)]
        assert await mod.get_agent_by_name_or_id("my-agent", TENANT_ID, db) is agent

    async def test_slug_not_found(self, db):
        db.execute.return_value = _one(None)
        with pytest.raises(HTTPException) as exc:
            await mod.get_agent_by_name_or_id("my-agent", TENANT_ID, db)
        assert exc.value.status_code == 404
        assert db.execute.await_count == 2


class TestProviderEndpoints:
    def test_list_providers(self, client):
        resp = client.get("/api/v1/llm-providers")
        assert resp.status_code == 200
        providers = resp.json()
        assert providers
        assert {"provider_id", "provider_name", "model_count"} <= set(providers[0])

    def _models(self):
        return [
            {"name": "a", "is_open_source": True, "cost_input_per_1m": 0.5, "speed_tier": "slow", "quality_score": 7},
            {"name": "b", "is_open_source": False, "cost_input_per_1m": 5, "speed_tier": "fast", "quality_score": 9.5},
            {
                "name": "c",
                "is_open_source": False,
                "cost_input_per_1m": None,
                "speed_tier": None,
                "quality_score": None,
            },
        ]

    @pytest.mark.parametrize(
        "params,expected",
        [
            ({}, ["b", "a", "c"]),
            ({"filter": "open_source"}, ["a"]),
            ({"filter": "cheap"}, ["a"]),
            ({"filter": "fast"}, ["b"]),
            ({"filter": "quality"}, ["b"]),
            ({"sort_by": "cost"}, ["a", "b", "c"]),
            ({"sort_by": "speed"}, ["b", "a", "c"]),
        ],
    )
    def test_compare(self, client, params, expected):
        with patch.object(mod, "get_all_models_for_comparison", return_value=self._models()):
            resp = client.get("/api/v1/llm-providers/compare", params=params)
        assert resp.status_code == 200
        assert [m["name"] for m in resp.json()] == expected

    def test_get_provider(self, client):
        provider_id = mod.get_all_providers()[0].provider_id
        resp = client.get(f"/api/v1/llm-providers/{provider_id}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["provider_id"] == provider_id
        assert isinstance(body["models"], list)

        assert client.get("/api/v1/llm-providers/does-not-exist").status_code == 404

    def test_list_provider_models(self, client):
        provider = next(p for p in mod.get_all_providers() if p.models)
        resp = client.get(f"/api/v1/llm-providers/{provider.provider_id}/models")
        assert resp.status_code == 200
        assert len(resp.json()) == len(provider.models)
        assert "model_name" in resp.json()[0]

    def test_list_provider_models_empty_and_unknown(self, client):
        with (
            patch.object(mod, "get_provider_models", return_value=[]),
            patch.object(mod, "get_provider_preset", return_value=MagicMock()),
        ):
            resp = client.get("/api/v1/llm-providers/custom/models")
            assert resp.status_code == 200
            assert resp.json() == []

        assert client.get("/api/v1/llm-providers/does-not-exist/models").status_code == 404


class TestConfigEndpoints:
    BASE = "/my-agent/llm-configs"
    ONE = f"/my-agent/llm-configs/{CONFIG_ID}"

    def test_create_failure_rolls_back(self, client, db, service):
        db.execute.return_value = _one(_agent())
        service.create_config.side_effect = RuntimeError("duplicate")
        resp = client.post(self.BASE, json={"name": "n", "provider": "openai", "model_name": "gpt-4o", "api_key": "k"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Failed to create LLM configuration"
        db.rollback.assert_awaited_once()

    def test_list_strips_sensitive_fields_for_public_viewers(self, client, db, service):
        # Not found in the caller's tenant, found as another tenant's public agent
        db.execute.side_effect = [_one(None), _one(_agent(tenant_id=uuid.uuid4()))]
        service.get_agent_configs.return_value = [_config()]
        resp = client.get(self.BASE)
        assert resp.status_code == 200
        item = resp.json()[0]
        assert item["api_base"] is None
        assert item["additional_params"] == {}
        assert item["routing_rules"] is None
        assert item["model_name"] == "gpt-4o"

    def test_get_config_of_other_agent_is_404(self, client, db, service):
        db.execute.return_value = _one(_agent())
        service.get_config.return_value = _config(agent_id=uuid.uuid4())
        assert client.get(self.ONE).status_code == 404

    def test_get_config_owner_sees_everything(self, client, db, service):
        db.execute.return_value = _one(_agent())
        service.get_config.return_value = _config()
        body = client.get(self.ONE).json()
        assert body["api_base"] == "https://internal.example"
        assert body["routing_rules"] == {"intent": "code"}

    def test_update(self, client, db, service, invalidate):
        db.execute.return_value = _one(_agent())
        service.get_config.return_value = None
        assert client.patch(self.ONE, json={"name": "x"}).status_code == 404

        service.get_config.return_value = _config()
        service.update_config.return_value = _config(name="x")
        resp = client.patch(self.ONE, json={"name": "x"})
        assert resp.status_code == 200
        assert resp.json()["name"] == "x"
        assert service.update_config.await_args.kwargs["name"] == "x"
        invalidate.assert_called_once_with("my-agent", str(TENANT_ID), provider="openai", model_name="gpt-4o")

        service.update_config.side_effect = RuntimeError("boom")
        resp = client.patch(self.ONE, json={"name": "x"})
        assert resp.status_code == 400
        db.rollback.assert_awaited_once()

    def test_delete(self, client, db, service, invalidate):
        db.execute.return_value = _one(_agent())
        service.get_config.return_value = None
        assert client.delete(self.ONE).status_code == 404

        service.get_config.return_value = _config()
        assert client.delete(self.ONE).status_code == 204
        service.delete_config.assert_awaited_once_with(session=db, config_id=CONFIG_ID, tenant_id=TENANT_ID)
        invalidate.assert_called_once_with("my-agent", str(TENANT_ID))

        service.delete_config.side_effect = ValueError("cannot delete the only config")
        assert client.delete(self.ONE).status_code == 400

        service.delete_config.side_effect = RuntimeError("db down")
        assert client.delete(self.ONE).status_code == 500
        assert db.rollback.await_count == 2

    def test_set_default(self, client, db, service, invalidate):
        url = f"{self.ONE}/set-default"
        db.execute.return_value = _one(_agent())
        service.get_config.return_value = None
        assert client.post(url).status_code == 404

        service.get_config.return_value = _config()
        service.set_default_config.return_value = _config(is_default=True)
        resp = client.post(url)
        assert resp.status_code == 200
        assert resp.json()["is_default"] is True
        invalidate.assert_called_once_with("my-agent", str(TENANT_ID))

        service.set_default_config.side_effect = RuntimeError("boom")
        resp = client.post(url)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Failed to set default LLM configuration"

    def test_reorder(self, client, db, service):
        url = f"{self.BASE}/reorder"
        orders = [{"id": str(CONFIG_ID), "display_order": 1}]
        db.execute.return_value = _one(_agent())
        cfg = _config(display_order=1)
        service.reorder_configs.return_value = [cfg]

        resp = client.post(url, json={"config_orders": orders})
        assert resp.status_code == 200
        assert resp.json()[0]["display_order"] == 1
        service.reorder_configs.assert_awaited_once_with(
            session=db, agent_id=AGENT_ID, tenant_id=TENANT_ID, config_orders=orders
        )
        db.refresh.assert_awaited_once_with(cfg)

        service.reorder_configs.side_effect = RuntimeError("boom")
        resp = client.post(url, json={"config_orders": orders})
        assert resp.status_code == 400
        db.rollback.assert_awaited_once()
