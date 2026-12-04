"""Unit tests for the SCIM 2.0 controller (Users, Groups stubs and token management)."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers import scim
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

SCIM_MEDIA = "application/scim+json"
ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"
AUTH = {"Authorization": "Bearer scim-token"}
USER = {"id": "u-1", "userName": "jane@example.com", "active": True}


@pytest.fixture
def tenant_id():
    return uuid.uuid4()


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def service(monkeypatch, tenant_id):
    """Replace every scim_service function the controller calls."""
    svc = MagicMock()
    svc.validate_scim_token = AsyncMock(return_value=MagicMock(tenant_id=tenant_id))
    for name in (
        "list_users",
        "create_user",
        "get_user",
        "update_user",
        "patch_user",
        "delete_user",
        "create_scim_token",
        "list_scim_tokens",
        "revoke_scim_token",
    ):
        setattr(svc, name, AsyncMock())
    monkeypatch.setattr(scim, "scim_service", svc)
    return svc


@pytest.fixture
def client(db, service):
    app = FastAPI()
    app.include_router(scim.scim_router)

    async def mock_db():
        yield db

    app.dependency_overrides[get_async_db] = mock_db
    return TestClient(app)


@pytest.fixture
def admin_client(db, service, tenant_id):
    """Client for the JWT-authenticated token management endpoints, as a tenant admin."""
    app = FastAPI()
    app.include_router(scim.scim_router)
    account = MagicMock(id=uuid.uuid4())

    async def mock_db():
        yield db

    app.dependency_overrides[get_async_db] = mock_db
    app.dependency_overrides[get_current_account] = lambda: account
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    with patch(
        "src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)
    ) as check:
        test_client = TestClient(app)
        test_client.check_permission = check
        yield test_client


class TestBearerAuth:
    def test_missing_header_is_401(self, client, service):
        response = client.get("/scim/v2/Users")

        assert response.status_code == 401
        service.validate_scim_token.assert_not_awaited()

    def test_non_bearer_scheme_is_401(self, client):
        response = client.get("/scim/v2/Users", headers={"Authorization": "Basic abc"})

        assert response.status_code == 401

    def test_unknown_token_is_404(self, client, service, db):
        service.validate_scim_token.return_value = None

        response = client.get("/scim/v2/Users", headers=AUTH)

        assert response.status_code == 404
        service.validate_scim_token.assert_awaited_once_with(db, "scim-token")
        service.list_users.assert_not_awaited()


class TestServiceProviderConfig:
    def test_is_public_and_advertises_capabilities(self, client):
        response = client.get("/scim/v2/ServiceProviderConfig")

        assert response.status_code == 200
        assert response.headers["content-type"].startswith(SCIM_MEDIA)
        body = response.json()
        assert body["patch"] == {"supported": True}
        assert body["bulk"]["supported"] is False
        assert body["filter"] == {"supported": True, "maxResults": 200}
        assert {r["name"]: r["supported"] for r in body["supportedResources"]} == {"User": True, "Group": False}


class TestUsers:
    def test_list_defaults(self, client, service, db, tenant_id):
        service.list_users.return_value = {"totalResults": 1, "Resources": [USER]}

        response = client.get("/scim/v2/Users", headers=AUTH)

        assert response.status_code == 200
        assert response.headers["content-type"].startswith(SCIM_MEDIA)
        assert response.json() == {"totalResults": 1, "Resources": [USER]}
        service.list_users.assert_awaited_once_with(db, tenant_id, start_index=1, count=100, filter_str=None)

    def test_list_clamps_pagination_and_passes_filter(self, client, service, db, tenant_id):
        service.list_users.return_value = {"totalResults": 0, "Resources": []}

        client.get(
            "/scim/v2/Users",
            params={"startIndex": "-5", "count": "5000", "filter": 'userName eq "jane@example.com"'},
            headers=AUTH,
        )

        service.list_users.assert_awaited_once_with(
            db, tenant_id, start_index=1, count=200, filter_str='userName eq "jane@example.com"'
        )

    def test_list_count_lower_bound(self, client, service):
        service.list_users.return_value = {}

        client.get("/scim/v2/Users", params={"startIndex": "7", "count": "0"}, headers=AUTH)

        assert service.list_users.await_args.kwargs["start_index"] == 7
        assert service.list_users.await_args.kwargs["count"] == 1

    def test_create_returns_201(self, client, service, db, tenant_id):
        service.create_user.return_value = USER

        response = client.post("/scim/v2/Users", json={"userName": "jane@example.com"}, headers=AUTH)

        assert response.status_code == 201
        assert response.json() == USER
        service.create_user.assert_awaited_once_with(db, tenant_id, {"userName": "jane@example.com"})

    def test_create_invalid_json_is_scim_400(self, client, service):
        response = client.post(
            "/scim/v2/Users", content=b"{not json", headers={**AUTH, "Content-Type": "application/json"}
        )

        assert response.status_code == 400
        assert response.json() == {"schemas": [ERROR_SCHEMA], "detail": "Invalid JSON body", "status": "400"}
        service.create_user.assert_not_awaited()

    def test_create_validation_error_is_scim_400(self, client, service):
        service.create_user.side_effect = ValueError("userName is required")

        response = client.post("/scim/v2/Users", json={}, headers=AUTH)

        assert response.status_code == 400
        assert response.headers["content-type"].startswith(SCIM_MEDIA)
        assert response.json()["detail"] == "userName is required"

    def test_get_user(self, client, service, db, tenant_id):
        service.get_user.return_value = USER

        response = client.get("/scim/v2/Users/u-1", headers=AUTH)

        assert response.status_code == 200
        assert response.json() == USER
        service.get_user.assert_awaited_once_with(db, tenant_id, "u-1")

    def test_get_user_not_found(self, client, service):
        service.get_user.return_value = None

        response = client.get("/scim/v2/Users/u-404", headers=AUTH)

        assert response.status_code == 404
        assert response.json() == {"schemas": [ERROR_SCHEMA], "detail": "User not found", "status": "404"}

    def test_replace_user(self, client, service, db, tenant_id):
        service.update_user.return_value = USER

        response = client.put("/scim/v2/Users/u-1", json={"active": False}, headers=AUTH)

        assert response.status_code == 200
        assert response.json() == USER
        service.update_user.assert_awaited_once_with(db, tenant_id, "u-1", {"active": False})

    def test_replace_user_invalid_json(self, client, service):
        response = client.put("/scim/v2/Users/u-1", content=b"<xml/>", headers=AUTH)

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid JSON body"
        service.update_user.assert_not_awaited()

    def test_replace_user_validation_error(self, client, service):
        service.update_user.side_effect = ValueError("bad email")

        response = client.put("/scim/v2/Users/u-1", json={}, headers=AUTH)

        assert response.status_code == 400
        assert response.json()["detail"] == "bad email"

    def test_replace_user_not_found(self, client, service):
        service.update_user.return_value = None

        response = client.put("/scim/v2/Users/u-404", json={}, headers=AUTH)

        assert response.status_code == 404
        assert response.json()["detail"] == "User not found"

    def test_patch_user(self, client, service, db, tenant_id):
        service.patch_user.return_value = USER
        ops = [{"op": "replace", "path": "active", "value": False}]

        response = client.patch("/scim/v2/Users/u-1", json={"Operations": ops}, headers=AUTH)

        assert response.status_code == 200
        assert response.json() == USER
        service.patch_user.assert_awaited_once_with(db, tenant_id, "u-1", ops)

    def test_patch_user_invalid_json(self, client, service):
        response = client.patch("/scim/v2/Users/u-1", content=b"nope", headers=AUTH)

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid JSON body"

    def test_patch_user_operations_must_be_list(self, client, service):
        response = client.patch("/scim/v2/Users/u-1", json={"Operations": {"op": "replace"}}, headers=AUTH)

        assert response.status_code == 400
        assert response.json()["detail"] == "Operations must be a list"
        service.patch_user.assert_not_awaited()

    def test_patch_user_validation_error(self, client, service):
        service.patch_user.side_effect = ValueError("unsupported op")

        response = client.patch("/scim/v2/Users/u-1", json={"Operations": []}, headers=AUTH)

        assert response.status_code == 400
        assert response.json()["detail"] == "unsupported op"

    def test_patch_user_not_found(self, client, service):
        service.patch_user.return_value = None

        response = client.patch("/scim/v2/Users/u-404", json={}, headers=AUTH)

        assert response.status_code == 404
        service.patch_user.assert_awaited_once()
        assert service.patch_user.await_args.args[3] == []

    def test_delete_user(self, client, service, db, tenant_id):
        service.delete_user.return_value = True

        response = client.delete("/scim/v2/Users/u-1", headers=AUTH)

        assert response.status_code == 204
        assert response.content == b""
        service.delete_user.assert_awaited_once_with(db, tenant_id, "u-1")

    def test_delete_user_not_found(self, client, service):
        service.delete_user.return_value = False

        response = client.delete("/scim/v2/Users/u-404", headers=AUTH)

        assert response.status_code == 404
        assert response.json()["detail"] == "User not found"


class TestGroups:
    def test_list_is_empty(self, client):
        response = client.get("/scim/v2/Groups", headers=AUTH)

        assert response.status_code == 200
        body = response.json()
        assert body["totalResults"] == 0
        assert body["Resources"] == []

    def test_get_is_404_with_group_id(self, client):
        response = client.get("/scim/v2/Groups/g-1", headers=AUTH)

        assert response.status_code == 404
        assert response.json() == {"schemas": [ERROR_SCHEMA], "detail": "Group g-1 not found.", "status": "404"}

    @pytest.mark.parametrize(("method", "path"), [("post", "/scim/v2/Groups"), ("put", "/scim/v2/Groups/g-1")])
    def test_writes_are_not_implemented(self, client, method, path):
        response = getattr(client, method)(path, headers=AUTH)

        assert response.status_code == 501
        assert response.json()["status"] == "501"

    def test_delete_is_not_implemented(self, client):
        response = client.delete("/scim/v2/Groups/g-1", headers=AUTH)

        assert response.status_code == 501

    def test_groups_require_bearer_token(self, client):
        assert client.get("/scim/v2/Groups").status_code == 401


def _token(**overrides):
    token = MagicMock()
    token.id = uuid.uuid4()
    token.description = "Okta provisioning"
    token.is_active = True
    token.created_at = datetime(2026, 1, 2, tzinfo=UTC)
    token.last_used_at = None
    for key, value in overrides.items():
        setattr(token, key, value)
    return token


class TestTokenManagement:
    def test_create_token_returns_plaintext_once(self, admin_client, service, db, tenant_id):
        token = _token()
        service.create_scim_token.return_value = ("plain-token", token)

        response = admin_client.post("/api/v1/scim/tokens", json={"description": "Okta provisioning"})

        assert response.status_code == 200
        assert response.json() == {
            "id": str(token.id),
            "token": "plain-token",
            "description": "Okta provisioning",
            "is_active": True,
            "created_at": "2026-01-02T00:00:00+00:00",
        }
        service.create_scim_token.assert_awaited_once_with(db, tenant_id, description="Okta provisioning")

    def test_create_token_without_body(self, admin_client, service, db, tenant_id):
        service.create_scim_token.return_value = ("plain-token", _token(description=None, created_at=None))

        response = admin_client.post("/api/v1/scim/tokens")

        assert response.status_code == 200
        assert response.json()["description"] is None
        assert response.json()["created_at"] is None
        service.create_scim_token.assert_awaited_once_with(db, tenant_id, description=None)

    def test_create_token_requires_admin(self, admin_client, service):
        admin_client.check_permission.return_value = False

        response = admin_client.post("/api/v1/scim/tokens", json={})

        assert response.status_code == 403
        service.create_scim_token.assert_not_awaited()

    def test_list_tokens_never_exposes_plaintext(self, admin_client, service, db, tenant_id):
        used = _token(last_used_at=datetime(2026, 2, 3, tzinfo=UTC))
        unused = _token(created_at=None, is_active=False)
        service.list_scim_tokens.return_value = [used, unused]

        response = admin_client.get("/api/v1/scim/tokens")

        assert response.status_code == 200
        assert response.json() == {
            "tokens": [
                {
                    "id": str(used.id),
                    "description": "Okta provisioning",
                    "is_active": True,
                    "last_used_at": "2026-02-03T00:00:00+00:00",
                    "created_at": "2026-01-02T00:00:00+00:00",
                },
                {
                    "id": str(unused.id),
                    "description": "Okta provisioning",
                    "is_active": False,
                    "last_used_at": None,
                    "created_at": None,
                },
            ]
        }
        service.list_scim_tokens.assert_awaited_once_with(db, tenant_id)

    def test_revoke_token(self, admin_client, service, db, tenant_id):
        token_id = uuid.uuid4()
        service.revoke_scim_token.return_value = True

        response = admin_client.delete(f"/api/v1/scim/tokens/{token_id}")

        assert response.status_code == 204
        service.revoke_scim_token.assert_awaited_once_with(db, tenant_id, token_id)

    def test_revoke_unknown_token_is_404(self, admin_client, service):
        service.revoke_scim_token.return_value = False

        response = admin_client.delete(f"/api/v1/scim/tokens/{uuid.uuid4()}")

        assert response.status_code == 404
        assert response.json()["detail"] == "SCIM token not found"
