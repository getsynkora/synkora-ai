"""Additional unit tests for the social auth config controller: admin gate and error paths."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.controllers.social_auth_config import require_provider_admin, router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_tenant_id
from src.models.tenant import TenantType

CREATE_BODY = {
    "provider_name": "google",
    "client_id": "cid",
    "client_secret": "secret",
    "redirect_uri": "https://app.example.com/cb",
}


def _db_with_tenant(tenant):
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = tenant
    db.execute.return_value = result
    return db


class TestRequireProviderAdmin:
    async def test_unknown_tenant_is_404(self):
        with pytest.raises(HTTPException) as exc:
            await require_provider_admin(uuid.uuid4(), SimpleNamespace(is_platform_admin=True), _db_with_tenant(None))

        assert exc.value.status_code == 404
        assert exc.value.detail == "Tenant not found"

    async def test_platform_tenant_requires_platform_admin(self):
        db = _db_with_tenant(SimpleNamespace(tenant_type=TenantType.PLATFORM))

        with pytest.raises(HTTPException) as exc:
            await require_provider_admin(uuid.uuid4(), SimpleNamespace(is_platform_admin="false"), db)

        assert exc.value.status_code == 403

    async def test_platform_admin_string_flag_is_accepted(self):
        db = _db_with_tenant(SimpleNamespace(tenant_type=TenantType.PLATFORM))

        assert await require_provider_admin(uuid.uuid4(), SimpleNamespace(is_platform_admin="true"), db) is None


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    db = AsyncMock()
    tenant_id = uuid.uuid4()

    async def mock_db():
        yield db

    app.dependency_overrides[get_async_db] = mock_db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[require_provider_admin] = lambda: None

    with patch("src.controllers.social_auth_config.SocialAuthProviderConfigService") as service_cls:
        service = AsyncMock()
        service_cls.return_value = service
        yield SimpleNamespace(client=TestClient(app), service=service, tenant_id=tenant_id)


class TestUnexpectedErrors:
    def test_create_unexpected_error_is_generic_500(self, ctx):
        ctx.service.create_provider.side_effect = RuntimeError("secret db detail")

        response = ctx.client.post("/api/v1/social-auth-config", json=CREATE_BODY)

        assert response.status_code == 500
        assert response.json()["detail"] == "An unexpected error occurred"
        assert ctx.service.create_provider.await_args.kwargs["tenant_id"] == ctx.tenant_id

    def test_update_unexpected_error_is_generic_500(self, ctx):
        ctx.service.update_provider.side_effect = RuntimeError("secret db detail")

        response = ctx.client.put("/api/v1/social-auth-config/google", json={"enabled": "false"})

        assert response.status_code == 500
        assert response.json()["detail"] == "An unexpected error occurred"
        kwargs = ctx.service.update_provider.await_args.kwargs
        assert kwargs["provider_name"] == "google"
        assert kwargs["enabled"] == "false"
