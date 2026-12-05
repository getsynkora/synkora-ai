"""Additional unit tests for the agent API keys controller (list by slug, full update, usage stats)."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agent_api_keys import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

BASE = "/api/v1/agent-api-keys"
NOW = datetime(2026, 11, 1, tzinfo=UTC)


def _key(**kw):
    base = {
        "id": uuid.uuid4(),
        "key_name": "Backend",
        "key_prefix": "sk_live_abcd",
        "agent_id": uuid.uuid4(),
        "permissions": ["chat"],
        "rate_limit_per_minute": 60,
        "rate_limit_per_hour": 1000,
        "rate_limit_per_day": 10000,
        "allowed_ips": None,
        "allowed_origins": None,
        "is_active": True,
        "expires_at": None,
        "last_used_at": None,
        "created_at": NOW,
        "updated_at": NOW,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _res(scalar=None, items=None, first=None, rows=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = items or []
    result.first.return_value = first
    result.all.return_value = rows or []
    return result


@pytest.fixture
def ctx():
    db = AsyncMock()
    db.add = MagicMock()
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4())
    app.dependency_overrides[get_current_tenant_id] = lambda: uuid.uuid4()

    with patch("src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=True)):
        yield SimpleNamespace(client=TestClient(app), db=db)


class TestListByAgentSlug:
    def test_unknown_slug_lists_nothing(self, ctx):
        ctx.db.execute.side_effect = [_res(None)]
        resp = ctx.client.get(f"{BASE}?agent_id=no-such-agent")
        assert resp.status_code == 200
        assert resp.json() == {"keys": [], "total": 0}
        assert ctx.db.execute.await_count == 1


class TestUpdate:
    def test_every_setting_can_be_updated(self, ctx):
        key = _key()
        ctx.db.execute.return_value = _res(key)
        body = {
            "key_name": "Renamed",
            "is_active": False,
            "permissions": ["chat", "read"],
            "rate_limit_per_minute": 10,
            "rate_limit_per_hour": 100,
            "rate_limit_per_day": 500,
            "allowed_ips": ["10.0.0.1"],
            "allowed_origins": ["https://app.example.com"],
            "expires_at": "2027-01-01T00:00:00Z",
        }
        resp = ctx.client.put(f"{BASE}/{key.id}", json=body)
        assert resp.status_code == 200
        data = resp.json()
        assert data["key_name"] == "Renamed"
        assert data["rate_limit_per_hour"] == 100
        assert data["rate_limit_per_day"] == 500
        assert data["allowed_ips"] == ["10.0.0.1"]
        assert data["allowed_origins"] == ["https://app.example.com"]
        assert key.is_active is False
        assert key.expires_at == datetime(2027, 1, 1, tzinfo=UTC)
        assert key.updated_at > NOW
        ctx.db.commit.assert_awaited_once()


class TestUsage:
    def test_usage_totals_and_per_endpoint_error_rate(self, ctx):
        key = _key()
        rows = [
            SimpleNamespace(endpoint="/chat", requests=4, avg_response_time=120.5, errors=1),
            SimpleNamespace(endpoint="/idle", requests=0, avg_response_time=None, errors=0),
        ]
        ctx.db.execute.side_effect = [
            _res(key),
            _res(first=SimpleNamespace(total_requests=4, total_tokens=900)),
            _res(rows=rows),
        ]
        resp = ctx.client.get(f"{BASE}/{key.id}/usage?days=7")
        assert resp.status_code == 200
        data = resp.json()
        assert data["overall"]["total_requests"] == 4
        assert data["overall"]["total_tokens"] == 900
        assert data["overall"]["total_cost"] == 0.0
        start = datetime.fromisoformat(data["overall"]["period_start"])
        end = datetime.fromisoformat(data["overall"]["period_end"])
        assert (end - start).days == 7
        assert data["by_endpoint"] == [
            {"endpoint": "/chat", "requests": 4, "avg_response_time_ms": 120.5, "error_rate": 0.25},
            {"endpoint": "/idle", "requests": 0, "avg_response_time_ms": 0.0, "error_rate": 0.0},
        ]

    def test_unused_key_reports_zeroes(self, ctx):
        key = _key()
        ctx.db.execute.side_effect = [
            _res(key),
            _res(first=SimpleNamespace(total_requests=None, total_tokens=None)),
            _res(rows=[]),
        ]
        data = ctx.client.get(f"{BASE}/{key.id}/usage").json()
        assert data["overall"]["total_requests"] == 0
        assert data["overall"]["total_tokens"] == 0
        assert data["by_endpoint"] == []
