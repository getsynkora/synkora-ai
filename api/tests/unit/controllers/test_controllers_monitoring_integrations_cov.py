"""Coverage tests for the monitoring integrations controller."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers import monitoring_integrations as mod
from src.controllers.monitoring_integrations import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.monitoring_integration import MonitoringIntegration, MonitoringProvider

TENANT_ID = uuid.uuid4()


def _integration(provider=MonitoringProvider.DATADOG, **overrides):
    integration = MagicMock()
    integration.id = uuid.uuid4()
    integration.tenant_id = TENANT_ID
    integration.name = "My integration"
    integration.provider = provider
    integration.is_active = True
    integration.export_settings = {"interval": 10}
    integration.last_sync_at = None
    integration.sync_status = None
    integration.sync_error = None
    integration.created_at = datetime.now(UTC)
    integration.updated_at = datetime.now(UTC)
    integration.get_config.return_value = {}
    for key, value in overrides.items():
        setattr(integration, key, value)
    return integration


def _scalar_result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(router)

    async def mock_db():
        yield db

    account = MagicMock()
    account.id = uuid.uuid4()
    app.dependency_overrides[get_async_db] = mock_db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: account

    with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)):
        yield TestClient(app)


class TestCreate:
    def test_create_success(self, client, db):
        def _refresh(obj):
            obj.id = uuid.uuid4()
            obj.created_at = datetime.now(UTC)
            obj.updated_at = datetime.now(UTC)

        db.refresh.side_effect = _refresh

        with patch.object(MonitoringIntegration, "set_config") as set_config:
            response = client.post(
                "/monitoring",
                json={"name": "DD", "provider": "datadog", "config": {"api_key": "a", "app_key": "b"}},
            )

        assert response.status_code == 201
        body = response.json()
        assert body["name"] == "DD"
        assert body["provider"] == "datadog"
        assert body["is_active"] is True
        assert body["tenant_id"] == str(TENANT_ID)
        set_config.assert_called_once_with({"api_key": "a", "app_key": "b"})
        db.add.assert_called_once()
        db.commit.assert_awaited_once()

    def test_create_invalid_provider(self, client, db):
        response = client.post("/monitoring", json={"name": "x", "provider": "nope", "config": {}})
        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid provider: nope"
        db.add.assert_not_called()

    def test_create_missing_required_field(self, client, db):
        response = client.post("/monitoring", json={"name": "x", "provider": "datadog", "config": {"api_key": "a"}})
        assert response.status_code == 400
        assert response.json()["detail"] == "Missing required field: app_key"
        db.add.assert_not_called()

    def test_create_db_error_rolls_back(self, client, db):
        db.commit.side_effect = RuntimeError("boom")
        with patch.object(MonitoringIntegration, "set_config"):
            response = client.post(
                "/monitoring",
                json={"name": "DD", "provider": "datadog", "config": {"api_key": "a", "app_key": "b"}},
            )
        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"
        db.rollback.assert_awaited_once()

    def test_create_forbidden_without_role(self, client, db):
        with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=False)):
            response = client.post("/monitoring", json={"name": "x", "provider": "datadog", "config": {}})
        assert response.status_code == 403
        db.add.assert_not_called()


class TestListAndGet:
    def test_list_success(self, client, db):
        count_result = MagicMock()
        count_result.scalar.return_value = 2
        rows = MagicMock()
        rows.scalars.return_value.all.return_value = [_integration(), _integration(MonitoringProvider.SLACK)]
        db.execute.side_effect = [count_result, rows]

        response = client.get("/monitoring?page=2&page_size=5")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 2
        assert [i["provider"] for i in body["items"]] == ["datadog", "slack"]

    def test_list_count_none_defaults_to_zero(self, client, db):
        count_result = MagicMock()
        count_result.scalar.return_value = None
        rows = MagicMock()
        rows.scalars.return_value.all.return_value = []
        db.execute.side_effect = [count_result, rows]

        response = client.get("/monitoring")

        assert response.status_code == 200
        assert response.json() == {"items": [], "total": 0}

    def test_list_error(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        response = client.get("/monitoring")
        assert response.status_code == 500

    def test_get_success(self, client, db):
        integration = _integration()
        db.execute.return_value = _scalar_result(integration)
        response = client.get(f"/monitoring/{integration.id}")
        assert response.status_code == 200
        assert response.json()["id"] == str(integration.id)

    def test_get_not_found(self, client, db):
        db.execute.return_value = _scalar_result(None)
        response = client.get(f"/monitoring/{uuid.uuid4()}")
        assert response.status_code == 404
        assert response.json()["detail"] == "Monitoring integration not found"

    def test_get_error(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        response = client.get(f"/monitoring/{uuid.uuid4()}")
        assert response.status_code == 500


class TestUpdate:
    def test_update_all_fields(self, client, db):
        integration = _integration()
        db.execute.return_value = _scalar_result(integration)

        response = client.put(
            f"/monitoring/{integration.id}",
            json={"name": "Renamed", "config": {"k": "v"}, "export_settings": {"a": 1}, "is_active": False},
        )

        assert response.status_code == 200
        body = response.json()
        assert body["name"] == "Renamed"
        assert body["is_active"] is False
        assert body["export_settings"] == {"a": 1}
        integration.set_config.assert_called_once_with({"k": "v"})
        db.commit.assert_awaited_once()

    def test_update_no_fields_leaves_values(self, client, db):
        integration = _integration()
        db.execute.return_value = _scalar_result(integration)

        response = client.put(f"/monitoring/{integration.id}", json={})

        assert response.status_code == 200
        assert response.json()["name"] == "My integration"
        integration.set_config.assert_not_called()

    def test_update_not_found(self, client, db):
        db.execute.return_value = _scalar_result(None)
        response = client.put(f"/monitoring/{uuid.uuid4()}", json={"name": "x"})
        assert response.status_code == 404
        db.commit.assert_not_awaited()

    def test_update_error_rolls_back(self, client, db):
        db.execute.return_value = _scalar_result(_integration())
        db.commit.side_effect = RuntimeError("boom")
        response = client.put(f"/monitoring/{uuid.uuid4()}", json={"name": "x"})
        assert response.status_code == 500
        db.rollback.assert_awaited_once()


class TestDelete:
    def test_delete_success(self, client, db):
        integration = _integration()
        db.execute.return_value = _scalar_result(integration)
        response = client.delete(f"/monitoring/{integration.id}")
        assert response.status_code == 204
        db.delete.assert_awaited_once_with(integration)
        db.commit.assert_awaited_once()

    def test_delete_not_found(self, client, db):
        db.execute.return_value = _scalar_result(None)
        response = client.delete(f"/monitoring/{uuid.uuid4()}")
        assert response.status_code == 404
        db.delete.assert_not_awaited()

    def test_delete_error_rolls_back(self, client, db):
        db.execute.return_value = _scalar_result(_integration())
        db.delete.side_effect = RuntimeError("boom")
        response = client.delete(f"/monitoring/{uuid.uuid4()}")
        assert response.status_code == 500
        db.rollback.assert_awaited_once()


class TestConnectionEndpoint:
    @pytest.mark.parametrize(
        ("provider", "helper"),
        [
            (MonitoringProvider.DATADOG, "_test_datadog"),
            (MonitoringProvider.OPENTELEMETRY, "_test_otlp"),
            (MonitoringProvider.GRAFANA_CLOUD, "_test_grafana_cloud"),
            (MonitoringProvider.PROMETHEUS, "_test_prometheus"),
            (MonitoringProvider.WEBHOOK, "_test_webhook"),
            (MonitoringProvider.SLACK, "_test_slack"),
            (MonitoringProvider.PAGERDUTY, "_test_pagerduty"),
        ],
    )
    def test_dispatches_to_provider_helper(self, client, db, provider, helper):
        integration = _integration(provider)
        integration.get_config.return_value = {"x": 1}
        db.execute.return_value = _scalar_result(integration)

        with patch.object(mod, helper, new=AsyncMock(return_value=(True, "Connection successful", {"s": 200}))) as h:
            response = client.post(f"/monitoring/{integration.id}/test")

        assert response.status_code == 200
        assert response.json() == {"success": True, "message": "Connection successful", "details": {"s": 200}}
        h.assert_awaited_once_with({"x": 1}, tenant_id=TENANT_ID)
        assert integration.sync_status == "success"
        assert integration.sync_error is None
        db.commit.assert_awaited_once()

    def test_failure_records_sync_error(self, client, db):
        integration = _integration(MonitoringProvider.SLACK)
        db.execute.return_value = _scalar_result(integration)

        with patch.object(mod, "_test_slack", new=AsyncMock(return_value=(False, "Connection failed: HTTP 500", {}))):
            response = client.post(f"/monitoring/{integration.id}/test")

        assert response.status_code == 200
        assert response.json() == {"success": False, "message": "Connection failed: HTTP 500", "details": None}
        assert integration.sync_status == "failed"
        assert integration.sync_error == "Connection failed: HTTP 500"

    def test_unsupported_provider(self, client, db):
        unknown = MagicMock()
        unknown.value = "custom"
        integration = _integration(unknown)
        db.execute.return_value = _scalar_result(integration)

        response = client.post(f"/monitoring/{integration.id}/test")

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is False
        assert body["message"] == "Testing not supported for provider: custom"

    def test_not_found(self, client, db):
        db.execute.return_value = _scalar_result(None)
        response = client.post(f"/monitoring/{uuid.uuid4()}/test")
        assert response.status_code == 404

    def test_unexpected_error(self, client, db):
        integration = _integration()
        integration.get_config.side_effect = RuntimeError("decrypt failed")
        db.execute.return_value = _scalar_result(integration)
        response = client.post(f"/monitoring/{integration.id}/test")
        assert response.status_code == 500


class TestProviderSchemas:
    async def test_returns_schema_for_every_provider(self):
        schemas = await mod.get_provider_schemas()
        assert set(schemas) == {p.value for p in MonitoringProvider}
        assert schemas["datadog"]["required"] == ["api_key", "app_key"]


class TestConnectionHelpers:
    async def test_request_success(self):
        response = MagicMock(status_code=204)
        with patch.object(mod, "monitoring_request", new=AsyncMock(return_value=response)) as req:
            result = await mod._test_request("GET", "https://example.com", tenant_id=TENANT_ID, headers={"a": "b"})
        assert result == (True, "Connection successful", {"status_code": 204})
        req.assert_awaited_once_with("GET", "https://example.com", tenant_id=TENANT_ID, headers={"a": "b"})

    async def test_request_http_error(self):
        response = MagicMock(status_code=403)
        with patch.object(mod, "monitoring_request", new=AsyncMock(return_value=response)):
            result = await mod._test_request("GET", "https://example.com")
        assert result == (False, "Connection failed: HTTP 403", {})

    async def test_request_exception_is_sanitised(self):
        with patch.object(mod, "monitoring_request", new=AsyncMock(side_effect=RuntimeError("secret 10.0.0.1"))):
            result = await mod._test_request("GET", "https://example.com")
        assert result == (False, "Connection failed or destination is not permitted", {})

    async def test_datadog(self):
        with patch.object(mod, "_test_request", new=AsyncMock(return_value=(True, "ok", {}))) as req:
            result = await mod._test_datadog(
                {"api_key": "a", "app_key": "b", "site": "datadoghq.eu"}, tenant_id=TENANT_ID
            )
        assert result == (True, "ok", {})
        req.assert_awaited_once_with(
            "GET",
            "https://api.datadoghq.eu/api/v1/validate",
            tenant_id=TENANT_ID,
            headers={"DD-API-KEY": "a", "DD-APPLICATION-KEY": "b"},
        )

    async def test_otlp(self):
        with patch.object(mod, "_test_request", new=AsyncMock(return_value=(True, "ok", {}))) as req:
            await mod._test_otlp({"endpoint": "https://otel.example.com"}, tenant_id=TENANT_ID)
        req.assert_awaited_once_with("OPTIONS", "https://otel.example.com", tenant_id=TENANT_ID, headers={})

    async def test_grafana_cloud(self):
        with patch.object(mod, "_test_request", new=AsyncMock(return_value=(True, "ok", {}))) as req:
            await mod._test_grafana_cloud(
                {"prometheus_url": "https://prom.example.com/", "username": "u", "api_key": "k"}, tenant_id=TENANT_ID
            )
        req.assert_awaited_once_with(
            "GET", "https://prom.example.com/api/v1/query?query=up", tenant_id=TENANT_ID, auth=("u", "k")
        )

    async def test_prometheus_with_and_without_basic_auth(self):
        with patch.object(mod, "_test_request", new=AsyncMock(return_value=(True, "ok", {}))) as req:
            await mod._test_prometheus({"pushgateway_url": "https://push.example.com/"}, tenant_id=TENANT_ID)
            await mod._test_prometheus(
                {"pushgateway_url": "https://push.example.com", "basic_auth": {"username": "u", "password": "p"}}
            )
        first, second = req.await_args_list
        assert first.args == ("GET", "https://push.example.com/metrics")
        assert first.kwargs == {"tenant_id": TENANT_ID, "auth": None}
        assert second.kwargs == {"tenant_id": None, "auth": ("u", "p")}

    async def test_webhook_rejects_unsupported_method(self):
        with patch.object(mod, "_test_request", new=AsyncMock()) as req:
            result = await mod._test_webhook({"url": "https://hook.example.com", "method": "get"})
        assert result == (False, "Webhook tests support POST, PUT and PATCH only", {})
        req.assert_not_awaited()

    async def test_webhook_sends_test_payload(self):
        with patch.object(mod, "_test_request", new=AsyncMock(return_value=(True, "ok", {}))) as req:
            await mod._test_webhook({"url": "https://hook.example.com", "method": "put", "headers": {"h": "1"}})
        req.assert_awaited_once_with(
            "PUT",
            "https://hook.example.com",
            tenant_id=None,
            headers={"h": "1"},
            json={"test": True, "source": "synkora"},
        )

    async def test_slack(self):
        with patch.object(mod, "_test_request", new=AsyncMock(return_value=(True, "ok", {}))) as req:
            await mod._test_slack({"webhook_url": "https://hooks.slack.com/x"}, tenant_id=TENANT_ID)
        assert req.await_args.args == ("POST", "https://hooks.slack.com/x")
        assert "Synkora monitoring test" in req.await_args.kwargs["json"]["text"]

    async def test_pagerduty(self):
        with patch.object(mod, "_test_request", new=AsyncMock(return_value=(True, "ok", {}))) as req:
            await mod._test_pagerduty({"routing_key": "rk"}, tenant_id=TENANT_ID)
        assert req.await_args.args == ("POST", "https://events.pagerduty.com/v2/enqueue")
        payload = req.await_args.kwargs["json"]
        assert payload["routing_key"] == "rk"
        assert payload["event_action"] == "trigger"
