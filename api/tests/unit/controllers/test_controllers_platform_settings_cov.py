"""Extra coverage for the platform settings controller: Stripe settings, key rotation, workspace search."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers import platform_settings
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account

BASE = "/platform-settings"
ROTATE = "src.tasks.key_rotation_task.rotate_encryption_keys"


def _settings(enabled="true", publishable="pk_test_1"):
    return SimpleNamespace(stripe_enabled=enabled, stripe_publishable_key=publishable)


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def account():
    return SimpleNamespace(id=uuid4(), is_platform_admin=True)


@pytest.fixture
def service():
    with patch.object(platform_settings, "PlatformSettingsService") as cls:
        instance = AsyncMock()
        instance.is_stripe_configured.return_value = True
        cls.return_value = instance
        yield instance


@pytest.fixture
def client(db, account, service):
    app = FastAPI()
    app.include_router(platform_settings.router)
    app.dependency_overrides[get_async_db] = lambda: db
    app.dependency_overrides[get_current_account] = lambda: account
    return TestClient(app)


class TestStripeSettings:
    def test_non_admin_is_refused(self, client, account, service):
        account.is_platform_admin = "false"
        resp = client.get(BASE)
        assert resp.status_code == 403
        service.get_settings.assert_not_called()

    def test_get_settings(self, client, service):
        service.get_settings.return_value = _settings()
        resp = client.get(BASE)
        assert resp.status_code == 200
        assert resp.json() == {
            "stripe_enabled": True,
            "stripe_configured": True,
            "stripe_publishable_key": "pk_test_1",
        }

    def test_get_settings_when_disabled_and_unconfigured(self, client, service):
        service.get_settings.return_value = _settings(enabled="false", publishable=None)
        service.is_stripe_configured.return_value = False
        assert client.get(BASE).json() == {
            "stripe_enabled": False,
            "stripe_configured": False,
            "stripe_publishable_key": None,
        }

    def test_update_keys_never_returns_the_secrets(self, client, service):
        service.update_stripe_keys.return_value = _settings(enabled="false", publishable="pk_new")
        resp = client.put(
            f"{BASE}/stripe-keys",
            json={"secret_key": "sk_secret", "publishable_key": "pk_new", "webhook_secret": "whsec_1"},
        )
        assert resp.status_code == 200
        assert resp.json()["stripe_publishable_key"] == "pk_new"
        assert "sk_secret" not in resp.text
        assert "whsec_1" not in resp.text
        service.update_stripe_keys.assert_awaited_once_with(
            secret_key="sk_secret", publishable_key="pk_new", webhook_secret="whsec_1"
        )

    def test_enable(self, client, service):
        service.enable_stripe.return_value = _settings()
        resp = client.post(f"{BASE}/stripe/enable")
        assert resp.status_code == 200
        assert resp.json()["stripe_enabled"] is True

    def test_enable_without_keys_is_400(self, client, service):
        service.enable_stripe.side_effect = ValueError("Stripe keys are not configured")
        resp = client.post(f"{BASE}/stripe/enable")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Stripe keys are not configured"

    def test_disable(self, client, service):
        service.disable_stripe.return_value = _settings(enabled="false")
        resp = client.post(f"{BASE}/stripe/disable")
        assert resp.status_code == 200
        assert resp.json()["stripe_enabled"] is False
        service.disable_stripe.assert_awaited_once()

    def test_connection_test(self, client, service):
        service.test_stripe_connection.return_value = {"success": True, "account_id": "acct_1", "country": "US"}
        resp = client.post(f"{BASE}/stripe/test")
        assert resp.status_code == 200
        assert resp.json() == {
            "success": True,
            "account_id": "acct_1",
            "account_name": None,
            "country": "US",
            "currency": None,
            "error": None,
        }

    def test_connection_test_without_keys_is_400(self, client, service):
        service.test_stripe_connection.side_effect = ValueError("Stripe is not configured")
        resp = client.post(f"{BASE}/stripe/test")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Stripe is not configured"

    def test_clear_keys(self, client, service):
        service.clear_stripe_keys.return_value = _settings(enabled="false", publishable=None)
        service.is_stripe_configured.return_value = False
        resp = client.delete(f"{BASE}/stripe-keys")
        assert resp.status_code == 200
        assert resp.json() == {"stripe_enabled": False, "stripe_configured": False, "stripe_publishable_key": None}
        service.clear_stripe_keys.assert_awaited_once()


class TestKeyRotation:
    @pytest.mark.parametrize("path,dry_run", [("start", False), ("dry-run", True)])
    def test_task_is_enqueued(self, client, path, dry_run):
        with patch(ROTATE) as task:
            task.delay.return_value = SimpleNamespace(id="task-123")
            resp = client.post(f"{BASE}/key-rotation/{path}")
        assert resp.status_code == 200
        assert resp.json()["task_id"] == "task-123"
        assert resp.json()["status"] == "queued"
        task.delay.assert_called_once_with(dry_run=dry_run)

    @pytest.mark.parametrize(
        "path,detail",
        [
            ("start", "Failed to enqueue key rotation task: broker down"),
            ("dry-run", "Failed to enqueue key rotation dry-run task: broker down"),
        ],
    )
    def test_enqueue_failure_is_500(self, client, path, detail):
        with patch(ROTATE) as task:
            task.delay.side_effect = RuntimeError("broker down")
            resp = client.post(f"{BASE}/key-rotation/{path}")
        assert resp.status_code == 500
        assert resp.json()["detail"] == detail


class TestWorkspaceSearch:
    def _tenant(self):
        return SimpleNamespace(
            id=uuid4(),
            name="Acme",
            status="ACTIVE",
            external_billing=False,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    def _rows(self, scalars=None, pairs=None):
        result = MagicMock()
        result.scalars.return_value.all.return_value = scalars or []
        result.all.return_value = pairs or []
        return result

    def test_search_by_text_does_not_match_on_id(self, client, db):
        tenant = self._tenant()
        owner = SimpleNamespace(id=uuid4(), name="Ana", email="ana@acme.test", status="ACTIVE")
        db.execute.side_effect = [self._rows(scalars=[tenant]), self._rows(pairs=[(tenant.id, owner)])]
        resp = client.get(f"{BASE}/workspaces", params={"search": "ac%me_"})
        assert resp.status_code == 200
        assert resp.json()[0]["name"] == "Acme"
        assert resp.json()[0]["owner"]["email"] == "ana@acme.test"
        compiled = db.execute.await_args_list[0].args[0].compile()
        # LIKE wildcards typed by the admin are stripped; a non-UUID term adds no id comparison
        assert "%acme%" in compiled.params.values()
        assert "external_billing" not in str(compiled).split("WHERE", 1)[1]

    def test_search_by_uuid_also_matches_the_id(self, client, db):
        tenant = self._tenant()
        db.execute.side_effect = [self._rows(scalars=[tenant]), self._rows()]
        resp = client.get(f"{BASE}/workspaces", params={"search": str(tenant.id)})
        assert resp.status_code == 200
        assert resp.json()[0]["owner"] is None
        compiled = db.execute.await_args_list[0].args[0].compile()
        assert tenant.id in compiled.params.values()
