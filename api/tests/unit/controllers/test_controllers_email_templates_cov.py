"""Unit tests for the email templates controller."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.email_templates import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.email_template import EmailTemplateType


def _res(one=None, items=()):
    result = MagicMock()
    result.scalar_one_or_none.return_value = one
    result.scalars.return_value.all.return_value = list(items)
    return result


def _template(**kwargs):
    tmpl = MagicMock()
    tmpl.id = kwargs.get("id", uuid.uuid4())
    tmpl.name = kwargs.get("name", "Welcome")
    tmpl.description = "desc"
    tmpl.template_type = EmailTemplateType.CUSTOM_HTML
    tmpl.builtin_name = None
    tmpl.html_content = "<p>hi</p>"
    tmpl.external_provider = None
    tmpl.external_template_id = None
    tmpl.external_config = None
    tmpl.preview_html = None
    tmpl.is_active = True
    tmpl.created_at = datetime(2024, 1, 2, tzinfo=UTC)
    tmpl.updated_at = None
    return tmpl


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    db = AsyncMock()
    db.add = MagicMock()
    tenant_id = uuid.uuid4()
    account = MagicMock()
    account.id = uuid.uuid4()

    async def mock_db():
        yield db

    app.dependency_overrides[get_async_db] = mock_db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: account
    with patch(
        "src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)
    ) as check:
        yield TestClient(app), tenant_id, db, check


class TestTemplateCrud:
    def test_list(self, ctx):
        client, _, db, _ = ctx
        tmpl = _template()
        db.execute.return_value = _res(items=[tmpl])

        response = client.get("/email-templates")

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body["data"][0]["id"] == str(tmpl.id)
        assert body["data"][0]["created_at"].startswith("2024-01-02")
        assert body["data"][0]["updated_at"] is None

    def test_create(self, ctx):
        client, tenant_id, db, _ = ctx

        response = client.post(
            "/email-templates",
            json={"name": "Promo", "template_type": "CUSTOM_HTML", "html_content": "<b>x</b>"},
        )

        assert response.status_code == 201
        created = db.add.call_args[0][0]
        assert created.tenant_id == tenant_id
        assert created.name == "Promo"
        assert created.template_type == EmailTemplateType.CUSTOM_HTML
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(created)
        assert response.json()["data"]["html_content"] == "<b>x</b>"

    def test_create_requires_admin(self, ctx):
        client, _, db, check = ctx
        check.return_value = False

        response = client.post("/email-templates", json={"name": "Promo"})

        assert response.status_code == 403
        db.add.assert_not_called()

    def test_get(self, ctx):
        client, _, db, _ = ctx
        tmpl = _template(name="Found")
        db.execute.return_value = _res(tmpl)

        response = client.get(f"/email-templates/{tmpl.id}")

        assert response.status_code == 200
        assert response.json()["data"]["name"] == "Found"

    def test_get_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        response = client.get(f"/email-templates/{uuid.uuid4()}")

        assert response.status_code == 404
        assert response.json()["detail"] == "Template not found"

    def test_update_only_sets_provided_fields(self, ctx):
        client, _, db, _ = ctx
        tmpl = _template()
        db.execute.return_value = _res(tmpl)

        response = client.put(f"/email-templates/{tmpl.id}", json={"name": "Renamed", "is_active": False})

        assert response.status_code == 200
        assert tmpl.name == "Renamed"
        assert tmpl.is_active is False
        assert tmpl.html_content == "<p>hi</p>"
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(tmpl)

    def test_update_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        response = client.put(f"/email-templates/{uuid.uuid4()}", json={"name": "x"})

        assert response.status_code == 404
        db.commit.assert_not_awaited()

    def test_delete_is_soft(self, ctx):
        client, _, db, _ = ctx
        tmpl = _template()
        db.execute.return_value = _res(tmpl)

        response = client.delete(f"/email-templates/{tmpl.id}")

        assert response.status_code == 200
        assert response.json() == {"success": True, "message": "Template deleted"}
        assert tmpl.is_active is False
        db.delete.assert_not_called()
        db.commit.assert_awaited_once()

    def test_delete_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        assert client.delete(f"/email-templates/{uuid.uuid4()}").status_code == 404


class TestAgentAssignment:
    def test_get_agent_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        response = client.get("/agents/my-agent/email-template")

        assert response.status_code == 404
        assert response.json()["detail"] == "Agent not found"

    def test_get_no_assignment(self, ctx):
        client, _, db, _ = ctx
        agent = MagicMock()
        agent.email_template_id = None
        db.execute.return_value = _res(agent)

        response = client.get("/agents/my-agent/email-template")

        assert response.json() == {"success": True, "data": None}
        db.execute.assert_awaited_once()

    def test_get_assigned_template(self, ctx):
        client, _, db, _ = ctx
        tmpl = _template()
        agent = MagicMock()
        agent.email_template_id = tmpl.id
        db.execute.side_effect = [_res(agent), _res(tmpl)]

        response = client.get("/agents/my-agent/email-template")

        assert response.json()["data"]["id"] == str(tmpl.id)

    def test_get_assigned_template_missing(self, ctx):
        client, _, db, _ = ctx
        agent = MagicMock()
        agent.email_template_id = uuid.uuid4()
        db.execute.side_effect = [_res(agent), _res(None)]

        response = client.get("/agents/my-agent/email-template")

        assert response.json() == {"success": True, "data": None}

    def test_assign(self, ctx):
        client, _, db, _ = ctx
        tmpl = _template()
        agent = MagicMock()
        db.execute.side_effect = [_res(agent), _res(tmpl)]

        response = client.put("/agents/my-agent/email-template", json={"email_template_id": str(tmpl.id)})

        assert response.status_code == 200
        assert agent.email_template_id == tmpl.id
        assert response.json()["message"] == "Template assigned"
        db.commit.assert_awaited_once()

    def test_assign_agent_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        response = client.put("/agents/my-agent/email-template", json={"email_template_id": str(uuid.uuid4())})

        assert response.status_code == 404
        assert response.json()["detail"] == "Agent not found"

    def test_assign_template_not_found(self, ctx):
        client, _, db, _ = ctx
        agent = MagicMock()
        agent.email_template_id = None
        db.execute.side_effect = [_res(agent), _res(None)]

        response = client.put("/agents/my-agent/email-template", json={"email_template_id": str(uuid.uuid4())})

        assert response.status_code == 404
        assert response.json()["detail"] == "Template not found or inactive"
        assert agent.email_template_id is None
        db.commit.assert_not_awaited()

    def test_remove(self, ctx):
        client, _, db, _ = ctx
        agent = MagicMock()
        agent.email_template_id = uuid.uuid4()
        db.execute.return_value = _res(agent)

        response = client.delete("/agents/my-agent/email-template")

        assert response.json() == {"success": True, "message": "Template assignment removed"}
        assert agent.email_template_id is None
        db.commit.assert_awaited_once()

    def test_remove_agent_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        assert client.delete("/agents/my-agent/email-template").status_code == 404
