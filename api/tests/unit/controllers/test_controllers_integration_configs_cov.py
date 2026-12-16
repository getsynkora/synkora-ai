"""Additional coverage tests for the integration configs controller."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.integration_configs import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

BASE = "/console/api/integration-configs"
MOD = "src.controllers.integration_configs"


def _config(tenant_id, **kwargs):
    config = MagicMock()
    config.id = uuid.uuid4()
    config.tenant_id = tenant_id
    config.integration_type = kwargs.get("integration_type", "email")
    config.provider = "smtp"
    config.is_active = True
    config.is_default = False
    config.is_platform_config = kwargs.get("is_platform_config", False)
    config.created_at = datetime.now(UTC)
    config.updated_at = None
    return config


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    db = AsyncMock()
    tenant_id = uuid.uuid4()
    account = MagicMock()
    account.id = uuid.uuid4()
    account.email = "owner@example.com"

    async def mock_db():
        yield db

    app.dependency_overrides[get_async_db] = mock_db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: account
    with (
        patch(f"{MOD}.IntegrationConfigService") as service_cls,
        patch(f"{MOD}.PermissionService") as permission_cls,
        patch(f"{MOD}.EmailService") as email_cls,
    ):
        service = AsyncMock()
        service_cls.return_value = service
        permission = AsyncMock()
        # Regular tenant member: every permission except the platform-owner one.
        permission.check_permission.side_effect = lambda **kw: kw["resource"] != "platform"
        permission_cls.return_value = permission
        email = AsyncMock()
        email_cls.return_value = email
        yield TestClient(app), tenant_id, account, service, permission, email


class TestListAndGet:
    def test_list_hides_platform_configs_from_non_owners(self, ctx):
        client, tenant_id, _, service, _, _ = ctx
        tenant_config = _config(tenant_id)
        service.list_configs.return_value = [
            tenant_config,
            _config(None),
            _config(tenant_id, is_platform_config=True),
        ]

        response = client.get(BASE)

        assert response.status_code == 200
        data = response.json()
        assert [c["id"] for c in data] == [str(tenant_config.id)]
        assert data[0]["updated_at"] is None

    def test_get_platform_config_denied_for_non_owner(self, ctx):
        client, _, _, service, _, _ = ctx
        service.get_config.return_value = _config(None, is_platform_config=True)

        response = client.get(f"{BASE}/{uuid.uuid4()}")

        assert response.status_code == 403
        assert "Only Platform Owners can read platform configurations" in response.json()["detail"]
        service.get_config_data.assert_not_awaited()

    def test_get_platform_config_allowed_for_owner(self, ctx):
        client, _, _, service, permission, _ = ctx
        permission.check_permission.side_effect = None
        permission.check_permission.return_value = True
        config = _config(None, is_platform_config=True)
        service.get_config.return_value = config
        service.get_config_data.return_value = {"host": "smtp.example.com"}

        response = client.get(f"{BASE}/{config.id}")

        assert response.status_code == 200
        body = response.json()
        assert body["is_platform_config"] is True
        assert body["config_data"]["host"] == "smtp.example.com"


class TestCreateUpdateDelete:
    def test_create_value_error_is_400(self, ctx):
        client, _, _, service, _, _ = ctx
        service.create_config.side_effect = ValueError("Unsupported provider")

        response = client.post(BASE, json={"integration_type": "email", "provider": "nope", "config_data": {"a": 1}})

        assert response.status_code == 400
        assert response.json()["detail"] == "Unsupported provider"

    def test_update_other_tenant_forbidden(self, ctx):
        client, _, _, service, _, _ = ctx
        service.get_config.return_value = _config(uuid.uuid4())

        response = client.put(f"{BASE}/{uuid.uuid4()}", json={"is_active": False})

        assert response.status_code == 403
        assert response.json()["detail"] == "Unauthorized"
        service.update_config.assert_not_awaited()

    def test_update_value_error_is_400(self, ctx):
        client, tenant_id, _, service, _, _ = ctx
        service.get_config.return_value = _config(tenant_id)
        service.update_config.side_effect = ValueError("No stored value for masked secret")

        response = client.put(f"{BASE}/{uuid.uuid4()}", json={"config_data": {"password": "****"}})

        assert response.status_code == 400
        assert response.json()["detail"] == "No stored value for masked secret"

    def test_update_returning_nothing_is_500(self, ctx):
        client, tenant_id, _, service, _, _ = ctx
        service.get_config.return_value = _config(tenant_id)
        service.update_config.return_value = None

        response = client.put(f"{BASE}/{uuid.uuid4()}", json={"is_default": True})

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to update configuration"

    def test_delete_other_tenant_forbidden(self, ctx):
        client, _, _, service, _, _ = ctx
        service.get_config.return_value = _config(uuid.uuid4())

        response = client.delete(f"{BASE}/{uuid.uuid4()}")

        assert response.status_code == 403
        service.delete_config.assert_not_awaited()

    def test_delete_failure_is_500(self, ctx):
        client, tenant_id, _, service, _, _ = ctx
        service.get_config.return_value = _config(tenant_id)
        service.delete_config.return_value = False

        response = client.delete(f"{BASE}/{uuid.uuid4()}")

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to delete configuration"


class TestTesting:
    def test_specific_config_not_found(self, ctx):
        client, _, _, service, _, email = ctx
        service.get_config.return_value = None

        response = client.post(f"{BASE}/{uuid.uuid4()}/test", json={})

        assert response.status_code == 404
        email.test_connection.assert_not_awaited()

    def test_specific_config_other_tenant_forbidden(self, ctx):
        client, _, _, service, _, email = ctx
        service.get_config.return_value = _config(uuid.uuid4())

        response = client.post(f"{BASE}/{uuid.uuid4()}/test", json={})

        assert response.status_code == 403
        email.test_connection.assert_not_awaited()

    def test_specific_platform_config_denied_for_non_owner(self, ctx):
        client, _, _, service, _, email = ctx
        service.get_config.return_value = _config(None, is_platform_config=True)

        response = client.post(f"{BASE}/{uuid.uuid4()}/test", json={})

        assert response.status_code == 403
        email.test_connection.assert_not_awaited()

    def test_active_config_uses_account_email_by_default(self, ctx):
        client, tenant_id, account, service, _, email = ctx
        service.get_active_config.return_value = _config(tenant_id)
        email.test_connection.return_value = {"success": True, "message": "sent"}

        response = client.post(f"{BASE}/test", json={})

        assert response.status_code == 200
        assert response.json() == {"success": True, "message": "sent"}
        email.test_connection.assert_awaited_once_with(tenant_id=tenant_id, test_email=account.email)

    def test_active_config_uses_supplied_email(self, ctx):
        client, tenant_id, _, service, _, email = ctx
        service.get_active_config.return_value = _config(tenant_id)
        email.test_connection.return_value = {"success": False, "message": "refused"}

        response = client.post(f"{BASE}/test", json={"test_email": "qa@example.com"})

        assert response.json()["success"] is False
        email.test_connection.assert_awaited_once_with(tenant_id=tenant_id, test_email="qa@example.com")
