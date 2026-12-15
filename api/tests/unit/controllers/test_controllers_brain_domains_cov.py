"""Coverage tests for the Company Brain domains controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.brain_domains import _require_admin, router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

MOD = "src.controllers.brain_domains"


def _domain(tenant_id, **overrides):
    now = datetime.now(UTC)
    data = {
        "id": uuid.uuid4(),
        "tenant_id": tenant_id,
        "name": "Sales",
        "slug": "sales",
        "description": None,
        "rerank_weight": 1.0,
        "is_active": True,
        "knowledge_base_id": None,
        "created_at": now,
        "updated_at": now,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _kb_result(found):
    res = MagicMock()
    res.scalar_one_or_none.return_value = 1 if found else None
    return res


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    tenant_id = uuid.uuid4()
    db = AsyncMock()

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[_require_admin] = lambda: None  # caller is a workspace admin
    app.dependency_overrides[get_current_account] = lambda: MagicMock()
    return SimpleNamespace(client=TestClient(app), tenant_id=tenant_id, db=db)


def test_list_domains(ctx):
    with patch(f"{MOD}.list_domains", new=AsyncMock(return_value=[_domain(ctx.tenant_id)])) as list_mock:
        resp = ctx.client.get("/brain/domains")
    assert resp.status_code == 200
    assert [d["slug"] for d in resp.json()] == ["sales"]
    list_mock.assert_awaited_once_with(ctx.tenant_id, ctx.db)


def test_create_domain_conflict(ctx):
    with (
        patch("src.services.company_brain.domain_service.get_domain_by_slug", new=AsyncMock(return_value=object())),
        patch(f"{MOD}.create_domain", new=AsyncMock()) as create,
    ):
        resp = ctx.client.post("/brain/domains", json={"name": "Sales", "slug": "sales"})
    assert resp.status_code == 409
    assert "sales" in resp.json()["detail"]
    create.assert_not_called()


def test_create_domain_foreign_kb_rejected(ctx):
    ctx.db.execute.return_value = _kb_result(False)
    with (
        patch("src.services.company_brain.domain_service.get_domain_by_slug", new=AsyncMock(return_value=None)),
        patch(f"{MOD}.create_domain", new=AsyncMock()) as create,
    ):
        resp = ctx.client.post("/brain/domains", json={"name": "Sales", "slug": "sales", "knowledge_base_id": 7})
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Knowledge base not found"
    create.assert_not_called()


def test_create_domain_success(ctx):
    ctx.db.execute.return_value = _kb_result(True)
    created = _domain(ctx.tenant_id, knowledge_base_id=7)
    with (
        patch("src.services.company_brain.domain_service.get_domain_by_slug", new=AsyncMock(return_value=None)),
        patch(f"{MOD}.create_domain", new=AsyncMock(return_value=created)) as create,
    ):
        resp = ctx.client.post(
            "/brain/domains", json={"name": "Sales", "slug": "sales", "knowledge_base_id": 7, "rerank_weight": 2.5}
        )
    assert resp.status_code == 201
    assert resp.json()["knowledge_base_id"] == 7
    create.assert_awaited_once_with(
        tenant_id=ctx.tenant_id,
        name="Sales",
        slug="sales",
        description=None,
        rerank_weight=2.5,
        is_active=True,
        knowledge_base_id=7,
        db=ctx.db,
    )


def test_get_domain_found_and_missing(ctx):
    domain = _domain(ctx.tenant_id)
    with patch(f"{MOD}.get_domain", new=AsyncMock(return_value=domain)) as get:
        resp = ctx.client.get(f"/brain/domains/{domain.id}")
        assert resp.status_code == 200
        assert resp.json()["id"] == str(domain.id)
        get.assert_awaited_once_with(domain.id, ctx.tenant_id, ctx.db)
    with patch(f"{MOD}.get_domain", new=AsyncMock(return_value=None)):
        resp = ctx.client.get(f"/brain/domains/{uuid.uuid4()}")
        assert resp.status_code == 404


def test_update_domain_missing(ctx):
    with (
        patch(f"{MOD}.get_domain", new=AsyncMock(return_value=None)),
        patch(f"{MOD}.update_domain", new=AsyncMock()) as update,
    ):
        resp = ctx.client.patch(f"/brain/domains/{uuid.uuid4()}", json={"name": "New"})
    assert resp.status_code == 404
    update.assert_not_called()


def test_update_domain_success_only_sends_set_fields(ctx):
    domain = _domain(ctx.tenant_id)
    updated = _domain(ctx.tenant_id, name="New")
    with (
        patch(f"{MOD}.get_domain", new=AsyncMock(return_value=domain)),
        patch(f"{MOD}.update_domain", new=AsyncMock(return_value=updated)) as update,
    ):
        resp = ctx.client.patch(f"/brain/domains/{domain.id}", json={"name": "New"})
    assert resp.status_code == 200
    assert resp.json()["name"] == "New"
    update.assert_awaited_once_with(domain, {"name": "New"}, ctx.db)
    ctx.db.execute.assert_not_called()  # no KB id supplied, so no tenant KB lookup


def test_delete_domain(ctx):
    domain = _domain(ctx.tenant_id)
    with (
        patch(f"{MOD}.get_domain", new=AsyncMock(return_value=domain)),
        patch(f"{MOD}.delete_domain", new=AsyncMock()) as delete,
    ):
        resp = ctx.client.delete(f"/brain/domains/{domain.id}")
    assert resp.status_code == 204
    delete.assert_awaited_once_with(domain, ctx.db)


def test_delete_domain_missing(ctx):
    with (
        patch(f"{MOD}.get_domain", new=AsyncMock(return_value=None)),
        patch(f"{MOD}.delete_domain", new=AsyncMock()) as delete,
    ):
        resp = ctx.client.delete(f"/brain/domains/{uuid.uuid4()}")
    assert resp.status_code == 404
    delete.assert_not_called()


@pytest.mark.parametrize("found,expected", [(True, 200), (False, 404)])
def test_assign_source(ctx, found, expected):
    domain_id = uuid.uuid4()
    with patch(f"{MOD}.assign_data_source", new=AsyncMock(return_value=found)) as assign:
        resp = ctx.client.post("/brain/domains/assign-source", json={"data_source_id": 3, "domain_id": str(domain_id)})
    assert resp.status_code == expected
    if found:
        assert resp.json() == {"ok": True}
    else:
        assert resp.json()["detail"] == "Data source not found"
    assign.assert_awaited_once_with(data_source_id=3, domain_id=domain_id, tenant_id=ctx.tenant_id, db=ctx.db)
