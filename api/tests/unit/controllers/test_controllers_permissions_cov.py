"""Additional unit tests for the permissions controller: error handling and denied paths."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.permissions import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    db = AsyncMock()
    account = MagicMock(id=uuid.uuid4())
    tenant_id = uuid.uuid4()

    async def mock_db():
        yield db

    app.dependency_overrides[get_async_db] = mock_db
    app.dependency_overrides[get_current_account] = lambda: account
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id

    with patch("src.controllers.permissions.PermissionService") as service_cls:
        service = AsyncMock()
        service_cls.return_value = service
        yield MagicMock(client=TestClient(app), db=db, account=account, tenant_id=tenant_id, service=service)


def _membership_result(role_value=None):
    result = MagicMock()
    if role_value is None:
        result.scalar_one_or_none.return_value = None
    else:
        result.scalar_one_or_none.return_value = MagicMock(role=MagicMock(value=role_value))
    return result


class TestListPermissions:
    def test_service_failure_is_500(self, ctx):
        ctx.service.get_all_permissions.side_effect = RuntimeError("db down")

        response = ctx.client.get("/permissions")

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to list permissions"


class TestRolePermissions:
    def test_role_missing_from_db_returns_no_permissions(self, ctx):
        ctx.db.execute.return_value = _membership_result(None)

        response = ctx.client.get("/permissions/roles/ADMIN")

        assert response.status_code == 200
        assert response.json() == {"role": "ADMIN", "permissions": []}
        ctx.service.get_role_permissions.assert_not_awaited()

    def test_db_failure_is_500(self, ctx):
        ctx.db.execute.side_effect = RuntimeError("db down")

        response = ctx.client.get("/permissions/roles/ADMIN")

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to get role permissions"


class TestUserPermissions:
    def test_service_failure_is_500(self, ctx):
        ctx.service.get_user_permissions.side_effect = RuntimeError("db down")

        response = ctx.client.get(f"/permissions/users/{uuid.uuid4()}")

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to get user permissions"

    def test_my_permissions_failure_is_500(self, ctx):
        ctx.db.execute.side_effect = RuntimeError("db down")

        response = ctx.client.get("/permissions/me")

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to get current user permissions"

    def test_my_permissions_defaults_to_normal_role_without_membership(self, ctx):
        ctx.db.execute.return_value = _membership_result(None)
        ctx.service.get_user_permissions.return_value = ["agents.read"]

        response = ctx.client.get("/permissions/me")

        assert response.status_code == 200
        assert response.json() == {
            "account_id": str(ctx.account.id),
            "role": "NORMAL",
            "role_permissions": ["agents.read"],
            "custom_permissions": [],
            "effective_permissions": ["agents.read"],
        }
        ctx.service.get_user_permissions.assert_awaited_once_with(ctx.account.id, ctx.tenant_id)


class TestCheckPermission:
    def test_service_failure_is_500(self, ctx):
        ctx.service.check_permission.side_effect = RuntimeError("db down")

        response = ctx.client.post("/permissions/check", json={"permission": "agents.read"})

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to check permission"

    def test_denied_permission_reports_reason(self, ctx):
        ctx.service.check_permission.return_value = False

        response = ctx.client.post("/permissions/check", json={"permission": "agents.delete"})

        assert response.status_code == 200
        assert response.json() == {"has_permission": False, "reason": "Permission denied"}
        ctx.service.check_permission.assert_awaited_once_with(ctx.account.id, ctx.tenant_id, "agents", "delete")


@pytest.mark.parametrize(("action", "service_method"), [("grant", "grant_permission"), ("revoke", "revoke_permission")])
class TestGrantRevoke:
    def test_requires_manage_permissions(self, ctx, action, service_method):
        ctx.service.check_permission.return_value = False

        response = ctx.client.post(f"/permissions/users/{uuid.uuid4()}/{action}", json={"permission": "agents.read"})

        assert response.status_code == 403
        assert response.json()["detail"] == f"Insufficient permissions to {action} permissions"
        ctx.service.check_permission.assert_awaited_once_with(
            ctx.account.id, ctx.tenant_id, "team", "manage_permissions"
        )
        getattr(ctx.service, service_method).assert_not_awaited()

    def test_success_returns_updated_permissions(self, ctx, action, service_method):
        target = uuid.uuid4()
        ctx.service.check_permission.return_value = True
        getattr(ctx.service, service_method).return_value = True
        ctx.service.get_user_permissions.return_value = ["agents.read"]
        ctx.db.execute.return_value = _membership_result("EDITOR")

        response = ctx.client.post(f"/permissions/users/{target}/{action}", json={"permission": "agents.read"})

        assert response.status_code == 200
        assert response.json() == {
            "account_id": str(target),
            "role": "EDITOR",
            "role_permissions": ["agents.read"],
            "custom_permissions": [],
            "effective_permissions": ["agents.read"],
        }
        getattr(ctx.service, service_method).assert_awaited_once_with(target, ctx.tenant_id, "agents.read")

    def test_user_not_in_tenant_is_404(self, ctx, action, service_method):
        ctx.service.check_permission.return_value = True
        getattr(ctx.service, service_method).return_value = False

        response = ctx.client.post(f"/permissions/users/{uuid.uuid4()}/{action}", json={"permission": "agents.read"})

        assert response.status_code == 404
        assert response.json()["detail"] == "User not found in tenant"

    def test_value_error_is_400(self, ctx, action, service_method):
        ctx.service.check_permission.return_value = True
        getattr(ctx.service, service_method).side_effect = ValueError("Unknown permission: agents.fly")

        response = ctx.client.post(f"/permissions/users/{uuid.uuid4()}/{action}", json={"permission": "agents.fly"})

        assert response.status_code == 400
        assert response.json()["detail"] == "Unknown permission: agents.fly"

    def test_unexpected_error_is_500(self, ctx, action, service_method):
        ctx.service.check_permission.return_value = True
        getattr(ctx.service, service_method).side_effect = RuntimeError("db down")

        response = ctx.client.post(f"/permissions/users/{uuid.uuid4()}/{action}", json={"permission": "agents.read"})

        assert response.status_code == 500
        assert response.json()["detail"] == f"Failed to {action} permission"
