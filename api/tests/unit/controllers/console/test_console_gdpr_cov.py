"""Coverage tests for the GDPR console controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.console.gdpr import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import (
    get_current_account,
    get_current_tenant_id,
    get_token_payload,
    require_unpinned_session,
)
from src.services.auth_service import AuthService


def _result(scalar):
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar
    return res


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    tenant_id = uuid.uuid4()
    account = MagicMock()
    account.id = uuid.uuid4()
    db = AsyncMock()
    db.add = MagicMock()

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: account
    app.dependency_overrides[require_unpinned_session] = lambda: None
    app.dependency_overrides[get_token_payload] = lambda: {"fid": "family-1"}
    # Erasure needs re-authentication; these tests are about what happens after it succeeded
    with (
        patch.object(AuthService, "register_credential_attempt", new=AsyncMock()),
        patch.object(AuthService, "clear_credential_attempts", new=AsyncMock()),
        patch.object(AuthService, "verify_reauthentication", new=AsyncMock(return_value=True)) as reauth,
        patch("src.services.session_service.SessionService.is_fresh_session", return_value=False),
    ):
        yield SimpleNamespace(client=TestClient(app), tenant_id=tenant_id, account=account, db=db, reauth=reauth)


def test_export_data_queues_task(ctx):
    with patch("src.tasks.gdpr_tasks.export_account_data") as task:
        resp = ctx.client.post("/export-data")
    assert resp.status_code == 202
    body = resp.json()
    assert body["message"].startswith("Export started")
    uuid.UUID(body["request_id"])
    task.delay.assert_called_once_with(str(ctx.account.id), str(ctx.tenant_id), body["request_id"])


def test_erase_data_refused_without_reauthentication(ctx):
    ctx.reauth.return_value = False
    with patch("src.tasks.gdpr_tasks.erase_account_data") as task:
        resp = ctx.client.post("/erase-data")
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "reauthentication_required"
    task.delay.assert_not_called()
    ctx.db.add.assert_not_called()


def test_erase_data_rate_limited(ctx):
    existing = SimpleNamespace(id=uuid.uuid4(), status="processing")
    ctx.db.execute.return_value = _result(existing)
    with patch("src.tasks.gdpr_tasks.erase_account_data") as task:
        resp = ctx.client.post("/erase-data")
    assert resp.status_code == 429
    assert str(existing.id) in resp.json()["detail"]
    task.delay.assert_not_called()
    ctx.db.add.assert_not_called()


def test_erase_data_creates_processing_record_then_dispatches(ctx):
    ctx.db.execute.return_value = _result(None)
    created_at = datetime(2025, 3, 1, tzinfo=UTC)
    order = []

    async def _refresh(obj):
        obj.id = uuid.uuid4()
        obj.created_at = created_at

    ctx.db.refresh.side_effect = _refresh
    ctx.db.commit.side_effect = lambda: order.append("commit")
    with patch("src.tasks.gdpr_tasks.erase_account_data") as task:
        task.delay.side_effect = lambda *a: order.append("dispatch")
        resp = ctx.client.post("/erase-data")
    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "processing"
    assert body["account_id"] == str(ctx.account.id)
    assert body["created_at"] == created_at.isoformat()
    assert body["completed_at"] is None
    record = ctx.db.add.call_args[0][0]
    assert record.tenant_id == ctx.tenant_id
    assert record.requested_by == ctx.account.id
    task.delay.assert_called_once_with(str(ctx.account.id), str(ctx.tenant_id), str(ctx.account.id))
    assert order == ["commit", "dispatch"]  # row is committed before the worker can start


def test_erasure_status_not_found(ctx):
    ctx.db.execute.return_value = _result(None)
    resp = ctx.client.get("/erase-data")
    assert resp.status_code == 404


def test_erasure_status_completed(ctx):
    created = datetime(2025, 3, 1, tzinfo=UTC)
    completed = datetime(2025, 3, 2, tzinfo=UTC)
    erasure = SimpleNamespace(
        id=uuid.uuid4(),
        account_id=ctx.account.id,
        status="completed",
        created_at=created,
        completed_at=completed,
        error_message=None,
        erased_summary='{"messages": 3}',
    )
    ctx.db.execute.return_value = _result(erasure)
    resp = ctx.client.get("/erase-data")
    assert resp.status_code == 200
    assert resp.json() == {
        "id": str(erasure.id),
        "account_id": str(ctx.account.id),
        "status": "completed",
        "created_at": created.isoformat(),
        "completed_at": completed.isoformat(),
        "error_message": None,
        "erased_summary": '{"messages": 3}',
    }
