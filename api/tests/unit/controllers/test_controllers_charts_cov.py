"""Additional coverage tests for the charts controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.controllers.charts import ChartCreate, ChartUpdate, _check_xss, router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id


def _result(scalar):
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar
    return res


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    tenant_id = uuid.uuid4()
    db = AsyncMock()
    db.add = MagicMock()

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: MagicMock()
    return SimpleNamespace(client=TestClient(app), tenant_id=tenant_id, db=db)


def _create_body(**overrides):
    body = {
        "agent_id": str(uuid.uuid4()),
        "title": "Revenue",
        "chart_type": "bar",
        "library": "chartjs",
        "config": {},
        "data": {},
    }
    body.update(overrides)
    return body


class TestXssValidation:
    def test_nested_payload_reports_path(self):
        with pytest.raises(ValueError, match=r"field 'series\[1\]\.label'"):
            _check_xss({"series": [{"label": "ok"}, {"label": "<script>alert(1)</script>"}]})

    def test_safe_structure_passes(self):
        assert _check_xss({"a": ["x", 1, {"b": "plain text"}]}) is None

    def test_create_rejects_unsafe_title(self):
        with pytest.raises(ValidationError, match="Potentially unsafe content detected"):
            ChartCreate(**_create_body(title="<iframe src=x>"))

    def test_update_rejects_unsafe_description(self):
        with pytest.raises(ValidationError, match="Potentially unsafe content detected"):
            ChartUpdate(description="javascript:alert(1)")

    def test_create_rejects_unsafe_config_via_api(self, ctx):
        resp = ctx.client.post("/charts", json=_create_body(config={"title": {"text": "<img src=x onerror=1>"}}))
        assert resp.status_code == 422
        ctx.db.execute.assert_not_called()


def test_create_chart_for_foreign_agent_is_404(ctx):
    ctx.db.execute.return_value = _result(None)
    resp = ctx.client.post("/charts", json=_create_body())
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Agent not found"
    ctx.db.add.assert_not_called()


def test_update_chart_description(ctx):
    now = datetime.now(UTC)
    chart = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=ctx.tenant_id,
        agent_id=uuid.uuid4(),
        conversation_id=None,
        message_id=None,
        title="Revenue",
        description=None,
        chart_type="bar",
        library="chartjs",
        config={},
        data={},
        query=None,
        created_at=now,
        updated_at=now,
    )
    ctx.db.execute.return_value = _result(chart)
    resp = ctx.client.patch(f"/charts/{chart.id}", json={"description": "Quarterly numbers"})
    assert resp.status_code == 200
    assert chart.description == "Quarterly numbers"
    assert chart.title == "Revenue"
    assert resp.json()["description"] == "Quarterly numbers"
    ctx.db.commit.assert_awaited_once()
