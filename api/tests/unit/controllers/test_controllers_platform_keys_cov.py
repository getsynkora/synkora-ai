"""Extra coverage for the platform keys controller: list, regenerate, update, delete and audit logging."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers import platform_keys
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.auth_service import AuthService

TENANT = uuid4()
ACCOUNT = SimpleNamespace(id=uuid4())
BASE = "/api/v1/platform-keys"


def _row(**fields):
    values = {
        "id": uuid4(),
        "key_name": "Integration",
        "key_prefix": "sk_live_old_prefix_xx",
        "api_key": "old-hash",
        "permissions": ["billing:read"],
        "is_active": True,
        "last_used_at": None,
        "created_by": None,
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        "updated_at": None,
    }
    values.update(fields)
    return SimpleNamespace(**values)


@pytest.fixture(autouse=True)
def admin_role(monkeypatch):
    monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))


@pytest.fixture
def audit():
    with patch.object(platform_keys.ActivityLogService, "queue_activity") as log:
        yield log


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def client(db, audit):
    app = FastAPI()
    app.include_router(platform_keys.router)
    app.dependency_overrides[get_async_db] = lambda: db
    app.dependency_overrides[get_current_account] = lambda: ACCOUNT
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT
    return TestClient(app)


def test_list_returns_keys_and_the_permissions_that_can_be_granted(client, db):
    key = _row(permissions=None)
    db.scalars = AsyncMock(return_value=MagicMock(all=MagicMock(return_value=[key])))
    resp = client.get(BASE)
    assert resp.status_code == 200
    body = resp.json()
    assert body["keys"] == [
        {
            "id": str(key.id),
            "name": "Integration",
            "key_prefix": "sk_live_old_prefix_xx",
            "permissions": [],
            "is_active": True,
            "last_used_at": None,
            "created_by": None,
            "created_at": "2026-01-01T00:00:00Z",
        }
    ]
    assert set(body["available_permissions"]) == set(platform_keys.PLATFORM_KEY_PERMISSIONS)
    assert "api_key" not in body["keys"][0]


def test_regenerate_replaces_the_secret_and_shows_it_once(client, db, audit):
    key = _row()
    db.scalar = AsyncMock(return_value=key)
    plain = "sk_live_" + "n" * 40
    with patch.object(platform_keys.AgentApiKeyService, "generate_api_key", return_value=(plain, "new-hash")):
        resp = client.post(f"{BASE}/{key.id}/regenerate")
    assert resp.status_code == 200
    assert resp.json()["api_key"] == plain
    assert resp.json()["key_prefix"] == plain[:20]
    assert key.api_key == "new-hash"
    assert key.key_prefix == plain[:20]
    assert key.updated_at is not None
    db.commit.assert_awaited_once()
    assert audit.call_args.kwargs["action"] == "platform_key.regenerated"
    assert audit.call_args.kwargs["resource_id"] == key.id
    assert plain not in str(audit.call_args.kwargs["details"])


def test_regenerate_unknown_key_is_404(client, db, audit):
    db.scalar = AsyncMock(return_value=None)
    resp = client.post(f"{BASE}/{uuid4()}/regenerate")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Platform key not found"
    db.commit.assert_not_called()
    audit.assert_not_called()


def test_update_renames_and_deactivates(client, db, audit):
    key = _row()
    db.scalar = AsyncMock(return_value=key)
    resp = client.patch(f"{BASE}/{key.id}", json={"name": "Renamed", "is_active": False})
    assert resp.status_code == 200
    assert (key.key_name, key.is_active) == ("Renamed", False)
    assert resp.json()["name"] == "Renamed"
    assert resp.json()["is_active"] is False
    assert "api_key" not in resp.json()
    db.commit.assert_awaited_once()
    assert audit.call_args.kwargs["action"] == "platform_key.updated"
    assert audit.call_args.kwargs["details"]["name"] == "Renamed"


def test_update_with_empty_body_keeps_name_and_state(client, db):
    key = _row()
    db.scalar = AsyncMock(return_value=key)
    resp = client.patch(f"{BASE}/{key.id}", json={})
    assert resp.status_code == 200
    assert (key.key_name, key.is_active) == ("Integration", True)


def test_delete_removes_the_key_and_logs_it(client, db, audit):
    key = _row()
    db.scalar = AsyncMock(return_value=key)
    resp = client.delete(f"{BASE}/{key.id}", headers={"User-Agent": "u" * 400})
    assert resp.status_code == 204
    db.delete.assert_awaited_once_with(key)
    db.commit.assert_awaited_once()
    logged = audit.call_args.kwargs
    assert logged["action"] == "platform_key.deleted"
    assert logged["tenant_id"] == TENANT
    assert logged["account_id"] == ACCOUNT.id
    assert logged["resource_type"] == "platform_key"
    assert len(logged["user_agent"]) == 255
    assert logged["ip_address"] == "testclient"


def test_an_audit_failure_never_blocks_the_change(client, db, audit):
    key = _row()
    db.scalar = AsyncMock(return_value=key)
    audit.side_effect = RuntimeError("queue down")
    resp = client.delete(f"{BASE}/{key.id}")
    assert resp.status_code == 204
    db.delete.assert_awaited_once_with(key)
