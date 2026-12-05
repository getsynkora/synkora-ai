"""Coverage tests for the proxy configs controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers import proxy_configs as px
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.proxy_config import ProxyProvider

TENANT_ID = uuid.uuid4()
NOW = datetime(2025, 3, 1, tzinfo=UTC)


def _config(**overrides):
    data = {
        "id": uuid.uuid4(),
        "tenant_id": TENANT_ID,
        "name": "Mock OpenAI",
        "provider": ProxyProvider.OPENAI,
        "api_key_prefix": "sk-proxy-abcd",
        "api_key_hash": "oldhash",
        "mock_config": {"latency_ms": 5},
        "rate_limit": 100,
        "is_active": True,
        "usage_count": 3,
        "total_tokens_generated": 900,
        "created_at": NOW,
        "updated_at": NOW,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    result.scalars.return_value.all.return_value = []
    session.execute = AsyncMock(return_value=result)
    return session


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(px.router)

    async def _db():
        yield db

    account = MagicMock()
    account.id = uuid.uuid4()
    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: account

    with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)):
        yield TestClient(app, raise_server_exceptions=False)


def _found(db, config):
    db.execute.return_value.scalar_one_or_none.return_value = config


class TestCreate:
    def test_success(self, client, db):
        async def _refresh(obj):
            obj.id = uuid.uuid4()
            obj.usage_count = 0
            obj.total_tokens_generated = 0
            obj.created_at = NOW
            obj.updated_at = NOW

        db.refresh.side_effect = _refresh

        resp = client.post("/proxy/configs", json={"name": "Mock", "provider": "anthropic", "rate_limit": 50})

        assert resp.status_code == 201
        data = resp.json()
        assert data["name"] == "Mock"
        assert data["provider"] == "anthropic"
        assert data["rate_limit"] == 50
        assert data["is_active"] is True
        assert data["api_key"].startswith("sk-proxy-")
        assert data["tenant_id"] == str(TENANT_ID)
        added = db.add.call_args.args[0]
        assert added.provider == ProxyProvider.ANTHROPIC
        assert added.api_key_hash
        assert added.api_key_hash != data["api_key"]
        db.commit.assert_awaited_once()

    def test_invalid_provider(self, client, db):
        resp = client.post("/proxy/configs", json={"name": "Mock", "provider": "nope"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid provider: nope"
        db.add.assert_not_called()

    def test_error_rolls_back(self, client, db):
        db.commit.side_effect = RuntimeError("db")
        resp = client.post("/proxy/configs", json={"name": "Mock"})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Internal server error"
        db.rollback.assert_awaited_once()


class TestList:
    def test_list_with_filter(self, client, db):
        configs = [_config(), _config(name="Second", mock_config=None)]
        db.execute.return_value.scalars.return_value.all.return_value = configs
        resp = client.get("/proxy/configs?is_active=true")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 2
        assert [i["name"] for i in data["items"]] == ["Mock OpenAI", "Second"]
        assert data["items"][1]["mock_config"] == {}
        assert "is_active" in str(db.execute.call_args.args[0])

    def test_list_empty(self, client):
        resp = client.get("/proxy/configs")
        assert resp.status_code == 200
        assert resp.json() == {"items": [], "total": 0}

    def test_list_error(self, client, db):
        db.execute.side_effect = RuntimeError("db")
        resp = client.get("/proxy/configs")
        assert resp.status_code == 500


class TestGet:
    def test_success(self, client, db):
        config = _config()
        _found(db, config)
        resp = client.get(f"/proxy/configs/{config.id}")
        assert resp.status_code == 200
        assert resp.json()["id"] == str(config.id)
        assert resp.json()["provider"] == "openai"
        assert "api_key" not in resp.json()

    def test_not_found(self, client):
        resp = client.get(f"/proxy/configs/{uuid.uuid4()}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Proxy configuration not found"

    def test_error(self, client, db):
        db.execute.side_effect = RuntimeError("db")
        resp = client.get(f"/proxy/configs/{uuid.uuid4()}")
        assert resp.status_code == 500


class TestUpdate:
    def test_update_all_fields(self, client, db):
        config = _config()
        _found(db, config)

        resp = client.put(
            f"/proxy/configs/{config.id}",
            json={"name": "New", "provider": "google", "mock_config": {}, "rate_limit": 7, "is_active": False},
        )

        assert resp.status_code == 200
        assert config.name == "New"
        assert config.provider == ProxyProvider.GOOGLE
        assert isinstance(config.mock_config, dict)
        assert config.rate_limit == 7
        assert config.is_active is False
        assert resp.json()["provider"] == "google"
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(config)

    def test_update_nothing_keeps_values(self, client, db):
        config = _config()
        _found(db, config)
        resp = client.put(f"/proxy/configs/{config.id}", json={})
        assert resp.status_code == 200
        assert config.name == "Mock OpenAI"
        assert config.rate_limit == 100

    def test_invalid_provider(self, client, db):
        config = _config()
        _found(db, config)
        resp = client.put(f"/proxy/configs/{config.id}", json={"provider": "bogus"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid provider: bogus"
        assert config.provider == ProxyProvider.OPENAI
        db.commit.assert_not_called()

    def test_not_found(self, client):
        resp = client.put(f"/proxy/configs/{uuid.uuid4()}", json={"name": "x"})
        assert resp.status_code == 404

    def test_error_rolls_back(self, client, db):
        _found(db, _config())
        db.commit.side_effect = RuntimeError("db")
        resp = client.put(f"/proxy/configs/{uuid.uuid4()}", json={"name": "x"})
        assert resp.status_code == 500
        db.rollback.assert_awaited_once()


class TestDelete:
    def test_success(self, client, db):
        config = _config()
        _found(db, config)
        resp = client.delete(f"/proxy/configs/{config.id}")
        assert resp.status_code == 204
        db.delete.assert_awaited_once_with(config)
        db.commit.assert_awaited_once()

    def test_not_found(self, client, db):
        resp = client.delete(f"/proxy/configs/{uuid.uuid4()}")
        assert resp.status_code == 404
        db.delete.assert_not_called()

    def test_error_rolls_back(self, client, db):
        _found(db, _config())
        db.delete.side_effect = RuntimeError("db")
        resp = client.delete(f"/proxy/configs/{uuid.uuid4()}")
        assert resp.status_code == 500
        db.rollback.assert_awaited_once()

    def test_forbidden_without_admin_role(self, client, db):
        _found(db, _config())
        with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=False)):
            resp = client.delete(f"/proxy/configs/{uuid.uuid4()}")
        assert resp.status_code == 403
        db.delete.assert_not_called()


class TestRegenerateKey:
    def test_success(self, client, db):
        config = _config()
        _found(db, config)
        resp = client.post(f"/proxy/configs/{config.id}/regenerate-key")
        assert resp.status_code == 200
        data = resp.json()
        assert data["api_key"].startswith("sk-proxy-")
        assert config.api_key_hash != "oldhash"
        assert data["api_key_prefix"] == config.api_key_prefix
        assert config.api_key_prefix != "sk-proxy-abcd"
        db.commit.assert_awaited_once()

    def test_not_found(self, client):
        resp = client.post(f"/proxy/configs/{uuid.uuid4()}/regenerate-key")
        assert resp.status_code == 404

    def test_error_rolls_back(self, client, db):
        _found(db, _config())
        db.commit.side_effect = RuntimeError("db")
        resp = client.post(f"/proxy/configs/{uuid.uuid4()}/regenerate-key")
        assert resp.status_code == 500
        db.rollback.assert_awaited_once()


class TestUsage:
    def test_success(self, client, db):
        config = _config()
        _found(db, config)
        values = {
            f"proxy:{config.id}:requests:hour": b"4",
            f"proxy:{config.id}:requests:day": b"20",
            f"proxy:{config.id}:errors:day": b"5",
        }
        redis = MagicMock()
        redis.get = AsyncMock(side_effect=lambda key: values.get(key))
        with patch("src.config.redis.get_redis_async", return_value=redis):
            resp = client.get(f"/proxy/configs/{config.id}/usage")
        assert resp.status_code == 200
        assert resp.json() == {
            "proxy_config_id": str(config.id),
            "total_requests": 3,
            "total_tokens": 900,
            "requests_last_hour": 4,
            "requests_last_day": 20,
            "error_rate": 0.25,
        }

    def test_no_redis_values(self, client, db):
        config = _config()
        _found(db, config)
        redis = MagicMock()
        redis.get = AsyncMock(return_value=None)
        with patch("src.config.redis.get_redis_async", return_value=redis):
            resp = client.get(f"/proxy/configs/{config.id}/usage")
        assert resp.status_code == 200
        assert resp.json()["requests_last_day"] == 0
        assert resp.json()["error_rate"] == 0.0

    def test_not_found(self, client):
        resp = client.get(f"/proxy/configs/{uuid.uuid4()}/usage")
        assert resp.status_code == 404

    def test_redis_error(self, client, db):
        _found(db, _config())
        redis = MagicMock()
        redis.get = AsyncMock(side_effect=RuntimeError("redis down"))
        with patch("src.config.redis.get_redis_async", return_value=redis):
            resp = client.get(f"/proxy/configs/{uuid.uuid4()}/usage")
        assert resp.status_code == 500
