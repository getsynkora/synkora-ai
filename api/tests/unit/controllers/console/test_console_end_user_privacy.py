"""The end-user data request endpoints: who may call them and what they record."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.console import end_user_privacy
from src.controllers.console.end_user_privacy import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.auth_service import AuthService
from src.services.privacy.end_user_data import AmbiguousEndUser, EndUser, Erased, StoredFilesNotErased


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    tenant_id = uuid.uuid4()
    account = MagicMock()
    account.id = uuid.uuid4()
    db = AsyncMock()

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: account
    log = AsyncMock()
    with (
        patch.object(AuthService, "check_permission", new=AsyncMock(return_value=True)) as is_admin,
        patch.object(end_user_privacy, "ActivityLogService", return_value=SimpleNamespace(log_activity=log)),
    ):
        yield SimpleNamespace(client=TestClient(app), tenant_id=tenant_id, account=account, is_admin=is_admin, log=log)


@pytest.mark.parametrize("path", ["/export-data", "/erase-data"])
def test_only_a_workspace_admin_may_call(ctx, path):
    ctx.is_admin.return_value = False
    with (
        patch.object(end_user_privacy, "export_end_user_data", new=AsyncMock()) as export,
        patch.object(end_user_privacy, "erase_end_user_data", new=AsyncMock()) as erase,
    ):
        resp = ctx.client.post(path, json={"external_user_id": "rider-1", "confirm": True})
    assert resp.status_code == 403
    export.assert_not_called()
    erase.assert_not_called()
    ctx.log.assert_not_called()


@pytest.mark.parametrize("path", ["/export-data", "/erase-data"])
def test_someone_must_be_named(ctx, path):
    assert ctx.client.post(path, json={"external_org_id": "org-1", "confirm": True}).status_code == 422


def test_export_is_limited_to_the_callers_workspace_and_recorded_without_the_identifier(ctx):
    export = {"conversations": [{"id": "c1"}], "truncated": False}
    with patch.object(end_user_privacy, "export_end_user_data", new=AsyncMock(return_value=export)) as service:
        resp = ctx.client.post("/export-data", json={"external_user_id": "rider-1", "phone": "+8801700000000"})
    assert resp.status_code == 200
    assert resp.json() == export
    assert service.await_args.args[1:] == (ctx.tenant_id, EndUser("rider-1", None, "+8801700000000"))
    logged = ctx.log.await_args.kwargs
    assert logged["action"] == "end_user_data_exported"
    assert logged["tenant_id"] == ctx.tenant_id and logged["account_id"] == ctx.account.id
    assert "rider-1" not in str(logged) and "8801700000000" not in str(logged)


def test_erasure_needs_an_explicit_confirmation(ctx):
    with patch.object(end_user_privacy, "erase_end_user_data", new=AsyncMock()) as service:
        resp = ctx.client.post("/erase-data", json={"external_user_id": "rider-1"})
    assert resp.status_code == 400
    service.assert_not_called()


def test_erasure_reports_counts_records_the_request_and_clears_the_cache(ctx):
    conversation_id = uuid.uuid4()
    erased = Erased(conversations=1, messages=4, files=2, conversation_ids=[conversation_id])
    cache = SimpleNamespace(invalidate=AsyncMock())
    with (
        patch.object(end_user_privacy, "erase_end_user_data", new=AsyncMock(return_value=erased)) as service,
        patch("src.services.cache.conversation_cache_service.get_conversation_cache", return_value=cache),
    ):
        resp = ctx.client.post("/erase-data", json={"external_user_id": "rider-1", "confirm": True})
    assert resp.status_code == 200
    assert resp.json() == {"conversations_erased": 1, "messages_erased": 4, "files_erased": 2}
    assert service.await_args.args[1:] == (ctx.tenant_id, EndUser("rider-1", None, None))
    logged = ctx.log.await_args.kwargs
    assert logged["action"] == "end_user_data_erased" and logged["commit"] is True
    assert "rider-1" not in str(logged)
    cache.invalidate.assert_awaited_once_with(str(conversation_id))


def test_a_user_id_under_two_organizations_is_refused_until_one_is_named(ctx):
    with patch.object(end_user_privacy, "erase_end_user_data", new=AsyncMock(side_effect=AmbiguousEndUser(2))):
        resp = ctx.client.post("/erase-data", json={"external_user_id": "rider-1", "confirm": True})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "organization_required"
    ctx.log.assert_not_called()


def test_a_storage_failure_erases_nothing_and_says_so(ctx):
    with patch.object(end_user_privacy, "erase_end_user_data", new=AsyncMock(side_effect=StoredFilesNotErased("x"))):
        resp = ctx.client.post("/erase-data", json={"external_user_id": "rider-1", "confirm": True})
    assert resp.status_code == 503
    ctx.log.assert_not_called()
