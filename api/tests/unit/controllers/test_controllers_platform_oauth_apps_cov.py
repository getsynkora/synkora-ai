"""Coverage for the platform OAuth apps admin controller (CRUD, toggle, cascade to tenant clones)."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers import platform_oauth_apps
from src.controllers.platform_oauth_apps import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account

BASE = "/api/v1/admin/platform-oauth-apps"
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _app(**overrides):
    fields = {
        "id": 1,
        "provider": "slack",
        "app_name": "Slack",
        "auth_method": "oauth",
        "client_id": "cid",
        "client_secret": "enc:old",
        "redirect_uri": "https://x/cb",
        "scopes": ["a"],
        "is_active": True,
        "description": None,
        "config": None,
        "created_at": NOW,
        "updated_at": NOW,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _scalar(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _scalars(values):
    result = MagicMock()
    result.scalars.return_value.all.return_value = values
    return result


@pytest.fixture(autouse=True)
def fake_encrypt(monkeypatch):
    monkeypatch.setattr(platform_oauth_apps, "encrypt_value", lambda value: f"enc:{value}")


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def account():
    return SimpleNamespace(is_platform_admin=True)


@pytest.fixture
def client(db, account):
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: account
    return TestClient(app)


def test_non_platform_admin_is_refused(client, account, db):
    account.is_platform_admin = False
    resp = client.get(BASE)
    assert resp.status_code == 403
    db.execute.assert_not_called()


class TestList:
    def test_lists_apps_without_the_secret(self, client, db):
        db.execute.return_value = _scalars([_app(), _app(id=2, scopes=None, created_at=None, updated_at=None)])
        resp = client.get(BASE)
        assert resp.status_code == 200
        body = resp.json()
        assert [a["id"] for a in body] == [1, 2]
        assert all("client_secret" not in a for a in body)
        assert body[0]["created_at"] == NOW.isoformat()
        assert body[1]["scopes"] == []
        assert body[1]["created_at"] is None
        assert body[1]["updated_at"] is None

    def test_database_error_is_500(self, client, db):
        db.execute.side_effect = RuntimeError("down")
        resp = client.get(BASE)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list platform OAuth apps"


class TestCreate:
    PAYLOAD = {
        "provider": "GitHub",
        "app_name": "GH",
        "client_id": "cid",
        "client_secret": "s3cret",
        "redirect_uri": "https://x/cb",
        "scopes": ["repo"],
    }

    def test_creates_a_platform_app_with_encrypted_secret(self, client, db):
        resp = client.post(BASE, json=self.PAYLOAD)
        assert resp.status_code == 201
        created = db.add.call_args.args[0]
        assert created.provider == "github"
        assert created.is_platform_app is True
        assert created.tenant_id is None
        assert created.client_secret == "enc:s3cret"
        assert created.is_active is True
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(created)
        body = resp.json()
        assert body["provider"] == "github"
        assert body["scopes"] == ["repo"]
        assert "client_secret" not in body

    def test_commit_failure_rolls_back(self, client, db):
        db.commit.side_effect = RuntimeError("down")
        resp = client.post(BASE, json=self.PAYLOAD)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to create platform OAuth app"
        db.rollback.assert_awaited_once()


class TestUpdate:
    def test_unknown_app_is_404(self, client, db):
        db.execute.return_value = _scalar(None)
        resp = client.put(f"{BASE}/9", json={"app_name": "x"})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Platform OAuth app not found"
        db.commit.assert_not_called()

    def test_non_credential_fields_do_not_touch_clones(self, client, db):
        app = _app()
        db.execute.return_value = _scalar(app)
        resp = client.put(
            f"{BASE}/1",
            json={"app_name": "New", "auth_method": "api_token", "description": "d", "config": {"a": 1}},
        )
        assert resp.status_code == 200
        assert (app.app_name, app.auth_method, app.description, app.config) == ("New", "api_token", "d", {"a": 1})
        assert app.client_secret == "enc:old"
        assert db.execute.await_count == 1  # no clone lookup
        db.commit.assert_awaited_once()

    def test_blank_secret_keeps_the_existing_one(self, client, db):
        app = _app()
        db.execute.return_value = _scalar(app)
        resp = client.put(f"{BASE}/1", json={"client_secret": "   "})
        assert resp.status_code == 200
        assert app.client_secret == "enc:old"
        assert db.execute.await_count == 1

    def test_credential_changes_cascade_to_tenant_clones(self, client, db):
        app = _app()
        clones = [_app(id=10, client_id="old", scopes=["old"]), _app(id=11, client_id="old", scopes=["old"])]
        db.execute.side_effect = [_scalar(app), _scalars(clones)]
        resp = client.put(
            f"{BASE}/1",
            json={"client_id": "new", "client_secret": "fresh", "redirect_uri": "https://n/cb", "scopes": ["s"]},
        )
        assert resp.status_code == 200
        for row in [app, *clones]:
            assert row.client_id == "new"
            assert row.client_secret == "enc:fresh"
            assert row.redirect_uri == "https://n/cb"
            assert row.scopes == ["s"]
        assert resp.json()["client_id"] == "new"

    def test_cascade_only_changes_the_fields_that_were_sent(self, client, db):
        app = _app()
        clone = _app(id=10, client_id="clone-cid", redirect_uri="https://clone/cb", scopes=["old"])
        db.execute.side_effect = [_scalar(app), _scalars([clone])]
        resp = client.put(f"{BASE}/1", json={"scopes": ["s"]})
        assert resp.status_code == 200
        assert clone.scopes == ["s"]
        assert (clone.client_id, clone.client_secret, clone.redirect_uri) == (
            "clone-cid",
            "enc:old",
            "https://clone/cb",
        )

    def test_credential_change_without_clones(self, client, db):
        app = _app()
        db.execute.side_effect = [_scalar(app), _scalars([])]
        resp = client.put(f"{BASE}/1", json={"client_id": "new"})
        assert resp.status_code == 200
        assert app.client_id == "new"

    def test_unexpected_error_rolls_back(self, client, db):
        db.execute.return_value = _scalar(_app())
        db.commit.side_effect = RuntimeError("down")
        resp = client.put(f"{BASE}/1", json={"app_name": "x"})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to update platform OAuth app"
        db.rollback.assert_awaited_once()


class TestDelete:
    def test_deletes_the_app(self, client, db):
        app = _app()
        db.execute.return_value = _scalar(app)
        resp = client.delete(f"{BASE}/1")
        assert resp.status_code == 204
        db.delete.assert_awaited_once_with(app)
        db.commit.assert_awaited_once()

    def test_unknown_app_is_404(self, client, db):
        db.execute.return_value = _scalar(None)
        resp = client.delete(f"{BASE}/1")
        assert resp.status_code == 404
        db.delete.assert_not_called()

    def test_unexpected_error_rolls_back(self, client, db):
        db.execute.return_value = _scalar(_app())
        db.delete.side_effect = RuntimeError("fk")
        resp = client.delete(f"{BASE}/1")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to delete platform OAuth app"
        db.rollback.assert_awaited_once()


class TestToggle:
    @pytest.mark.parametrize("before", [True, False])
    def test_flips_is_active(self, client, db, before):
        app = _app(is_active=before)
        db.execute.return_value = _scalar(app)
        resp = client.patch(f"{BASE}/1/toggle")
        assert resp.status_code == 200
        assert app.is_active is (not before)
        assert resp.json()["is_active"] is (not before)
        db.commit.assert_awaited_once()

    def test_unknown_app_is_404(self, client, db):
        db.execute.return_value = _scalar(None)
        resp = client.patch(f"{BASE}/1/toggle")
        assert resp.status_code == 404

    def test_unexpected_error_rolls_back(self, client, db):
        db.execute.return_value = _scalar(_app())
        db.commit.side_effect = RuntimeError("down")
        resp = client.patch(f"{BASE}/1/toggle")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to toggle platform OAuth app"
        db.rollback.assert_awaited_once()
