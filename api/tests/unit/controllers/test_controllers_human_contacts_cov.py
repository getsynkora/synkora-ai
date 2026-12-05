"""Unit tests for the human contacts controller."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.human_contacts import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id


def _contact(tenant_id, **kwargs):
    contact = MagicMock()
    contact.id = uuid.uuid4()
    contact.tenant_id = tenant_id
    contact.name = kwargs.get("name", "Ada")
    contact.email = "ada@example.com"
    contact.slack_user_id = None
    contact.slack_workspace_id = None
    contact.whatsapp_number = None
    contact.account_id = kwargs.get("account_id")
    contact.preferred_channel = "email"
    contact.timezone = "UTC"
    contact.notification_preferences = "all"
    contact.is_active = kwargs.get("is_active", True)
    contact.get_available_channels.return_value = ["email"]
    contact.created_at = datetime(2024, 3, 1, tzinfo=UTC)
    contact.updated_at = datetime(2024, 3, 2, tzinfo=UTC)
    return contact


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    db = AsyncMock()
    tenant_id = uuid.uuid4()
    account = MagicMock()
    account.id = uuid.uuid4()

    async def mock_db():
        yield db

    app.dependency_overrides[get_async_db] = mock_db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: account
    with (
        patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)),
        patch("src.controllers.human_contacts.HumanContactService") as service_cls,
    ):
        service = AsyncMock()
        service_cls.return_value = service
        yield TestClient(app), tenant_id, db, service


class TestList:
    def test_list(self, ctx):
        client, tenant_id, _, service = ctx
        account_id = uuid.uuid4()
        service.list_contacts.return_value = [_contact(tenant_id, account_id=account_id)]

        response = client.get("/human-contacts?active_only=false&search=ada")

        assert response.status_code == 200
        item = response.json()[0]
        assert item["name"] == "Ada"
        assert item["account_id"] == str(account_id)
        assert item["available_channels"] == ["email"]
        assert item["created_at"].startswith("2024-03-01")
        service.list_contacts.assert_awaited_once_with(tenant_id=tenant_id, active_only=False, search="ada")

    def test_list_error(self, ctx):
        client, _, _, service = ctx
        service.list_contacts.side_effect = RuntimeError("boom")

        response = client.get("/human-contacts")

        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"


class TestCreate:
    def test_create(self, ctx):
        client, tenant_id, _, service = ctx
        account_id = uuid.uuid4()
        service.create_contact.return_value = _contact(tenant_id)

        response = client.post(
            "/human-contacts",
            json={"name": "Ada", "email": "ada@example.com", "account_id": str(account_id)},
        )

        assert response.status_code == 201
        assert response.json()["account_id"] is None
        kwargs = service.create_contact.await_args.kwargs
        assert kwargs["tenant_id"] == tenant_id
        assert kwargs["account_id"] == account_id
        assert kwargs["preferred_channel"] == "email"
        assert kwargs["notification_preferences"] == "all"

    def test_create_value_error_is_400(self, ctx):
        client, _, _, service = ctx
        service.create_contact.side_effect = ValueError("At least one contact method is required")

        response = client.post("/human-contacts", json={"name": "Ada"})

        assert response.status_code == 400
        assert response.json()["detail"] == "At least one contact method is required"

    def test_create_error_rolls_back(self, ctx):
        client, _, db, service = ctx
        service.create_contact.side_effect = RuntimeError("boom")

        response = client.post("/human-contacts", json={"name": "Ada"})

        assert response.status_code == 500
        db.rollback.assert_awaited_once()


class TestGet:
    def test_get(self, ctx):
        client, tenant_id, _, service = ctx
        contact = _contact(tenant_id)
        service.get_contact.return_value = contact

        response = client.get(f"/human-contacts/{contact.id}")

        assert response.status_code == 200
        assert response.json()["id"] == str(contact.id)
        service.get_contact.assert_awaited_once_with(contact.id)

    def test_get_other_tenant_is_404(self, ctx):
        client, _, _, service = ctx
        service.get_contact.return_value = _contact(uuid.uuid4())

        response = client.get(f"/human-contacts/{uuid.uuid4()}")

        assert response.status_code == 404

    def test_get_missing_is_404(self, ctx):
        client, _, _, service = ctx
        service.get_contact.return_value = None

        assert client.get(f"/human-contacts/{uuid.uuid4()}").status_code == 404

    def test_get_invalid_id(self, ctx):
        client, _, _, service = ctx

        response = client.get("/human-contacts/not-a-uuid")

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid contact ID format"
        service.get_contact.assert_not_awaited()

    def test_get_error(self, ctx):
        client, _, _, service = ctx
        service.get_contact.side_effect = RuntimeError("boom")

        assert client.get(f"/human-contacts/{uuid.uuid4()}").status_code == 500


class TestUpdate:
    def test_update_converts_account_id(self, ctx):
        client, tenant_id, _, service = ctx
        contact = _contact(tenant_id, name="Grace")
        account_id = uuid.uuid4()
        service.update_contact.return_value = contact

        response = client.put(f"/human-contacts/{contact.id}", json={"name": "Grace", "account_id": str(account_id)})

        assert response.status_code == 200
        assert response.json()["name"] == "Grace"
        service.update_contact.assert_awaited_once_with(
            contact_id=contact.id, tenant_id=tenant_id, name="Grace", account_id=account_id
        )

    def test_update_not_found(self, ctx):
        client, _, _, service = ctx
        service.update_contact.return_value = None

        response = client.put(f"/human-contacts/{uuid.uuid4()}", json={"is_active": False})

        assert response.status_code == 404
        assert response.json()["detail"] == "Contact not found"

    def test_update_invalid_id(self, ctx):
        client, _, _, service = ctx

        response = client.put("/human-contacts/nope", json={"name": "x"})

        assert response.status_code == 400
        service.update_contact.assert_not_awaited()

    def test_update_error_rolls_back(self, ctx):
        client, _, db, service = ctx
        service.update_contact.side_effect = RuntimeError("boom")

        response = client.put(f"/human-contacts/{uuid.uuid4()}", json={"name": "x"})

        assert response.status_code == 500
        db.rollback.assert_awaited_once()


class TestDelete:
    def test_delete(self, ctx):
        client, tenant_id, _, service = ctx
        contact_id = uuid.uuid4()
        service.delete_contact.return_value = True

        response = client.delete(f"/human-contacts/{contact_id}")

        assert response.status_code == 204
        service.delete_contact.assert_awaited_once_with(contact_id=contact_id, tenant_id=tenant_id)

    def test_delete_not_found(self, ctx):
        client, _, _, service = ctx
        service.delete_contact.return_value = False

        assert client.delete(f"/human-contacts/{uuid.uuid4()}").status_code == 404

    def test_delete_invalid_id(self, ctx):
        client, _, _, _ = ctx

        response = client.delete("/human-contacts/nope")

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid contact ID format"

    def test_delete_error_rolls_back(self, ctx):
        client, _, db, service = ctx
        service.delete_contact.side_effect = RuntimeError("boom")

        response = client.delete(f"/human-contacts/{uuid.uuid4()}")

        assert response.status_code == 500
        db.rollback.assert_awaited_once()


class TestDeactivate:
    def test_deactivate(self, ctx):
        client, tenant_id, _, service = ctx
        contact = _contact(tenant_id, is_active=False)
        service.deactivate_contact.return_value = contact

        response = client.post(f"/human-contacts/{contact.id}/deactivate")

        assert response.status_code == 200
        assert response.json()["is_active"] is False
        service.deactivate_contact.assert_awaited_once_with(contact_id=contact.id, tenant_id=tenant_id)

    def test_deactivate_not_found(self, ctx):
        client, _, _, service = ctx
        service.deactivate_contact.return_value = None

        assert client.post(f"/human-contacts/{uuid.uuid4()}/deactivate").status_code == 404

    def test_deactivate_invalid_id(self, ctx):
        client, _, _, _ = ctx

        assert client.post("/human-contacts/nope/deactivate").status_code == 400

    def test_deactivate_error_rolls_back(self, ctx):
        client, _, db, service = ctx
        service.deactivate_contact.side_effect = RuntimeError("boom")

        response = client.post(f"/human-contacts/{uuid.uuid4()}/deactivate")

        assert response.status_code == 500
        db.rollback.assert_awaited_once()
