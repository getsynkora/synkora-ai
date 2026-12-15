"""Additional coverage tests for the custom tools controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.controllers import custom_tools as ct_module
from src.controllers.custom_tools import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

MOD = "src.controllers.custom_tools"
SCHEMA = {"openapi": "3.0.0", "info": {"title": "Pets", "version": "1"}, "paths": {}}
SCHEMA_INFO = {
    "title": "Pets",
    "description": "Pet API",
    "server_url": "https://api.pets.test",
    "operation_count": 2,
}
NOW = datetime(2025, 5, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _caller_is_tenant_admin(monkeypatch):
    """Changing custom tools needs the ADMIN role; these tests call as a tenant admin."""
    from src.services.auth_service import AuthService

    monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))


def _result(scalar=None, items=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar
    res.scalars.return_value.all.return_value = items or []
    return res


def _tool(tenant_id, **overrides):
    data = {
        "id": uuid.uuid4(),
        "tenant_id": tenant_id,
        "name": "Pets",
        "description": "d",
        "openapi_schema": SCHEMA,
        "server_url": "https://api.pets.test",
        "auth_type": "none",
        "auth_config": {},
        "enabled": True,
        "icon": None,
        "tags": None,
        "created_at": NOW,
        "updated_at": NOW,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    tenant_id = uuid.uuid4()
    db = AsyncMock()
    db.add = MagicMock()
    account = MagicMock()
    account.id = uuid.uuid4()

    async def _db():
        yield db

    async def _refresh(obj):
        obj.id = obj.id or uuid.uuid4()
        obj.created_at = NOW
        obj.updated_at = NOW

    db.refresh.side_effect = _refresh

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: account

    redis = AsyncMock()
    redis.incr.return_value = 1
    with (
        patch(f"{MOD}.OpenAPIParser") as parser_cls,
        patch(f"{MOD}.ToolExecutor") as executor_cls,
        patch(f"{MOD}.encrypt_value", side_effect=lambda v: f"enc:{v}"),
        patch(f"{MOD}.fetch_public_url", new_callable=AsyncMock) as fetch,
        patch("src.config.redis.get_redis_async", return_value=redis) as get_redis,
        patch("src.services.activity.activity_log_service.ActivityLogService.queue_activity") as queue_activity,
    ):
        parser = parser_cls.return_value
        parser.get_schema_info.return_value = dict(SCHEMA_INFO)
        parser.get_available_operations.return_value = []
        executor = executor_cls.return_value
        executor.execute = AsyncMock(return_value={"ok": 1})
        executor.test_connection = AsyncMock(return_value={"success": True})
        response = MagicMock()
        response.json.return_value = dict(SCHEMA)
        fetch.return_value = response
        yield SimpleNamespace(
            client=TestClient(app),
            tenant_id=tenant_id,
            db=db,
            account=account,
            parser_cls=parser_cls,
            parser=parser,
            executor_cls=executor_cls,
            executor=executor,
            fetch=fetch,
            fetch_response=response,
            redis=redis,
            get_redis=get_redis,
            queue_activity=queue_activity,
        )


async def test_audit_log_never_raises():
    with patch(
        "src.services.activity.activity_log_service.ActivityLogService.queue_activity",
        side_effect=RuntimeError("queue down"),
    ) as queue:
        result = await ct_module._audit_log(AsyncMock(), uuid.uuid4(), uuid.uuid4(), "create", "custom_tool")
    assert result is None
    queue.assert_called_once()
    assert queue.call_args.kwargs["details"] == {}


class TestCreate:
    BODY = {"name": "Pets", "openapi_schema": SCHEMA}

    def test_only_non_empty_strings_are_encrypted(self, ctx):
        ctx.db.execute.return_value = _result(None)
        body = {**self.BODY, "auth_config": {"token": "secret", "retries": 3, "empty": ""}}
        resp = ctx.client.post("/custom-tools", json=body)
        assert resp.status_code == 201
        created = ctx.db.add.call_args[0][0]
        assert created.auth_config == {"token": "enc:secret", "retries": 3, "empty": ""}
        assert created.server_url == "https://api.pets.test"
        assert resp.json()["operation_count"] == 2
        audit = ctx.queue_activity.call_args.kwargs
        assert audit["action"] == "create"
        assert audit["details"] == {"name": "Pets"}

    def test_schema_without_openapi_keys_rejected(self, ctx):
        resp = ctx.client.post("/custom-tools", json={"name": "Pets", "openapi_schema": {"foo": 1}})
        assert resp.status_code == 400
        assert "Invalid OpenAPI schema" in resp.json()["detail"]
        ctx.db.add.assert_not_called()

    def test_unexpected_error_rolls_back(self, ctx):
        ctx.db.execute.return_value = _result(None)
        ctx.db.commit.side_effect = RuntimeError("db down")
        resp = ctx.client.post("/custom-tools", json=self.BODY)
        assert resp.status_code == 500
        ctx.db.rollback.assert_awaited_once()


class TestImportFromUrl:
    URL = "/custom-tools/import-url"

    def test_requires_https(self, ctx):
        resp = ctx.client.post(self.URL, json={"url": "http://specs.test/openapi.json"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "OpenAPI imports require HTTPS"
        ctx.fetch.assert_not_called()

    def test_success_uses_schema_title(self, ctx):
        ctx.db.execute.return_value = _result(None)
        resp = ctx.client.post(
            self.URL,
            json={
                "url": "https://specs.test/openapi.json",
                "auth_type": "bearer",
                "auth_config": {"token": "t", "n": 1},
            },
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["name"] == "Pets"
        assert body["description"] == "Pet API"
        assert body["server_url"] == "https://api.pets.test"
        assert body["operation_count"] == 2
        created = ctx.db.add.call_args[0][0]
        assert created.tenant_id == ctx.tenant_id
        assert created.auth_config == {"token": "enc:t", "n": 1}
        ctx.fetch.assert_awaited_once_with(
            "https://specs.test/openapi.json", timeout=30, max_bytes=5 * 1024 * 1024, https_only=True
        )

    def test_explicit_name_overrides_title(self, ctx):
        ctx.db.execute.return_value = _result(None)
        resp = ctx.client.post(
            self.URL, json={"url": "https://specs.test/openapi.json", "name": "Mine", "description": "My desc"}
        )
        assert resp.status_code == 201
        assert resp.json()["name"] == "Mine"
        assert resp.json()["description"] == "My desc"

    @pytest.mark.parametrize(
        "error",
        [httpx.ConnectError("refused"), ValueError("blocked private address"), TimeoutError("slow"), OSError("dns")],
    )
    def test_fetch_failure(self, ctx, error):
        ctx.fetch.side_effect = error
        resp = ctx.client.post(self.URL, json={"url": "https://specs.test/openapi.json"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Unable to import a valid public OpenAPI document"
        ctx.db.add.assert_not_called()

    def test_http_error_status(self, ctx):
        request = httpx.Request("GET", "https://specs.test/openapi.json")
        ctx.fetch_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "404", request=request, response=httpx.Response(404, request=request)
        )
        resp = ctx.client.post(self.URL, json={"url": "https://specs.test/openapi.json"})
        assert resp.status_code == 400

    @pytest.mark.parametrize("payload", [["not", "a", "dict"], {"hello": "world"}])
    def test_not_an_openapi_document(self, ctx, payload):
        ctx.fetch_response.json.return_value = payload
        resp = ctx.client.post(self.URL, json={"url": "https://specs.test/openapi.json"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "URL does not point to a valid OpenAPI/Swagger schema"

    def test_duplicate_name(self, ctx):
        ctx.db.execute.return_value = _result(_tool(ctx.tenant_id))
        resp = ctx.client.post(self.URL, json={"url": "https://specs.test/openapi.json"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Custom tool with name 'Pets' already exists"
        ctx.db.add.assert_not_called()

    def test_unexpected_error_rolls_back(self, ctx):
        ctx.db.execute.side_effect = RuntimeError("db down")
        resp = ctx.client.post(self.URL, json={"url": "https://specs.test/openapi.json"})
        assert resp.status_code == 500
        ctx.db.rollback.assert_awaited_once()


class TestReadErrors:
    def test_list_error(self, ctx):
        ctx.db.execute.side_effect = RuntimeError("db down")
        assert ctx.client.get("/custom-tools").status_code == 500

    def test_get_error(self, ctx):
        ctx.db.execute.side_effect = RuntimeError("db down")
        assert ctx.client.get(f"/custom-tools/{uuid.uuid4()}").status_code == 500

    def test_operations_not_found(self, ctx):
        ctx.db.execute.return_value = _result(None)
        resp = ctx.client.get(f"/custom-tools/{uuid.uuid4()}/operations")
        assert resp.status_code == 404

    def test_operations_error(self, ctx):
        ctx.db.execute.return_value = _result(_tool(ctx.tenant_id))
        ctx.parser.get_available_operations.side_effect = RuntimeError("bad schema")
        resp = ctx.client.get(f"/custom-tools/{uuid.uuid4()}/operations")
        assert resp.status_code == 500


class TestUpdate:
    def test_updates_every_field(self, ctx):
        tool = _tool(ctx.tenant_id)
        ctx.db.execute.side_effect = [_result(tool), _result(None)]
        ctx.parser.get_available_operations.return_value = [{}, {}, {}]
        new_schema = {"openapi": "3.1.0", "paths": {}}
        resp = ctx.client.patch(
            f"/custom-tools/{tool.id}",
            json={
                "name": "Renamed",
                "description": "new desc",
                "openapi_schema": new_schema,
                "server_url": "https://v2.pets.test",
                "auth_type": "bearer",
                "auth_config": {"token": "abc", "port": 443},
                "icon": "paw",
                "tags": ["animals"],
                "enabled": False,
            },
        )
        assert resp.status_code == 200
        assert tool.name == "Renamed"
        assert tool.description == "new desc"
        assert tool.openapi_schema == new_schema
        assert tool.server_url == "https://v2.pets.test"
        assert tool.auth_type == "bearer"
        assert tool.auth_config == {"token": "enc:abc", "port": 443}
        assert tool.icon == "paw"
        assert tool.tags == ["animals"]
        assert tool.enabled is False
        ctx.db.commit.assert_awaited_once()
        body = resp.json()
        assert body["operation_count"] == 3
        assert body["enabled"] is False

    def test_invalid_schema_rejected(self, ctx):
        tool = _tool(ctx.tenant_id)
        ctx.db.execute.return_value = _result(tool)
        ctx.parser.get_schema_info.side_effect = ValueError("no paths")
        resp = ctx.client.put(f"/custom-tools/{tool.id}", json={"openapi_schema": {"bad": True}})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid OpenAPI schema: no paths"
        assert tool.openapi_schema == SCHEMA
        ctx.db.commit.assert_not_called()

    def test_unexpected_error_rolls_back(self, ctx):
        ctx.db.execute.return_value = _result(_tool(ctx.tenant_id))
        ctx.db.commit.side_effect = RuntimeError("db down")
        resp = ctx.client.patch(f"/custom-tools/{uuid.uuid4()}", json={"icon": "x"})
        assert resp.status_code == 500
        ctx.db.rollback.assert_awaited_once()


class TestDelete:
    def test_success_is_audited(self, ctx):
        tool = _tool(ctx.tenant_id)
        ctx.db.execute.return_value = _result(tool)
        resp = ctx.client.delete(f"/custom-tools/{tool.id}")
        assert resp.status_code == 204
        ctx.db.delete.assert_awaited_once_with(tool)
        audit = ctx.queue_activity.call_args.kwargs
        assert audit["action"] == "delete"
        assert audit["resource_id"] == tool.id

    def test_error_rolls_back(self, ctx):
        ctx.db.execute.return_value = _result(_tool(ctx.tenant_id))
        ctx.db.delete.side_effect = RuntimeError("fk violation")
        resp = ctx.client.delete(f"/custom-tools/{uuid.uuid4()}")
        assert resp.status_code == 500
        ctx.db.rollback.assert_awaited_once()
        ctx.queue_activity.assert_not_called()


class TestTestEndpoint:
    def test_not_found(self, ctx):
        ctx.db.execute.return_value = _result(None)
        resp = ctx.client.post(f"/custom-tools/{uuid.uuid4()}/test", json={})
        assert resp.status_code == 404

    def test_executor_error_is_reported_in_body(self, ctx):
        ctx.db.execute.return_value = _result(_tool(ctx.tenant_id))
        ctx.executor.test_connection.side_effect = RuntimeError("connection refused")
        resp = ctx.client.post(f"/custom-tools/{uuid.uuid4()}/test", json={})
        assert resp.status_code == 200
        assert resp.json() == {"success": False, "error": "connection refused"}


class TestRateLimit:
    async def test_first_call_sets_window(self, ctx):
        tenant_id = uuid.uuid4()
        await ct_module._check_custom_tool_rate_limit(tenant_id)
        ctx.redis.incr.assert_awaited_once_with(f"rate:custom_tool:{tenant_id}")
        ctx.redis.expire.assert_awaited_once_with(f"rate:custom_tool:{tenant_id}", 60)

    async def test_later_calls_do_not_reset_window(self, ctx):
        ctx.redis.incr.return_value = 50
        await ct_module._check_custom_tool_rate_limit(uuid.uuid4())
        ctx.redis.expire.assert_not_called()

    async def test_limit_exceeded(self, ctx):
        ctx.redis.incr.return_value = 101
        with pytest.raises(HTTPException) as exc:
            await ct_module._check_custom_tool_rate_limit(uuid.uuid4())
        assert exc.value.status_code == 429

    async def test_fails_open_without_redis(self, ctx):
        ctx.get_redis.return_value = None
        assert await ct_module._check_custom_tool_rate_limit(uuid.uuid4()) is None
        ctx.redis.incr.assert_not_called()

    async def test_fails_open_on_redis_error(self, ctx):
        ctx.redis.incr.side_effect = RuntimeError("redis down")
        assert await ct_module._check_custom_tool_rate_limit(uuid.uuid4()) is None


class TestExecute:
    def test_rate_limited(self, ctx):
        ctx.redis.incr.return_value = 101
        resp = ctx.client.post(f"/custom-tools/{uuid.uuid4()}/execute", json={"operation_id": "listPets"})
        assert resp.status_code == 429
        ctx.db.execute.assert_not_called()

    def test_not_found(self, ctx):
        ctx.db.execute.return_value = _result(None)
        resp = ctx.client.post(f"/custom-tools/{uuid.uuid4()}/execute", json={"operation_id": "listPets"})
        assert resp.status_code == 404
        ctx.executor.execute.assert_not_called()

    def test_success_passes_auth_to_executor(self, ctx):
        tool = _tool(ctx.tenant_id, auth_type="bearer", auth_config={"token": "enc:t"})
        ctx.db.execute.return_value = _result(tool)
        resp = ctx.client.post(
            f"/custom-tools/{tool.id}/execute", json={"operation_id": "listPets", "parameters": {"limit": 2}}
        )
        assert resp.status_code == 200
        assert resp.json() == {"success": True, "operation_id": "listPets", "result": {"ok": 1}}
        ctx.executor_cls.assert_called_once_with(parser=ctx.parser, auth_type="bearer", auth_config={"token": "enc:t"})
        ctx.executor.execute.assert_awaited_once_with("listPets", {"limit": 2})

    def test_executor_error_is_500(self, ctx):
        ctx.db.execute.return_value = _result(_tool(ctx.tenant_id))
        ctx.executor.execute.side_effect = RuntimeError("upstream exploded")
        resp = ctx.client.post(f"/custom-tools/{uuid.uuid4()}/execute", json={"operation_id": "listPets"})
        assert resp.status_code == 500
