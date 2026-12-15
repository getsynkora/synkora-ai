"""Additional coverage tests for the data sources controller."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import src.controllers.data_sources as ds_module
from src.controllers.data_sources import (
    _require_allowed_docker_host,
    build_data_source_response,
    get_connector,
    get_default_tenant,
    router,
)
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.data_source import DataSourceStatus, DataSourceType, SyncStatus
from src.services.data_sources.config_secrets import ConfigSecretError

MOD = "src.controllers.data_sources"


def _res(one=None, items=()):
    """Build a mock SQLAlchemy result."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = one
    result.scalar_one.return_value = one
    result.scalars.return_value.all.return_value = list(items)
    return result


def _ds(tenant_id, **kwargs):
    ds = MagicMock()
    ds.id = kwargs.get("id", 7)
    ds.tenant_id = tenant_id
    ds.knowledge_base_id = kwargs.get("knowledge_base_id", 1)
    ds.name = kwargs.get("name", "Source")
    ds.type = kwargs.get("type", DataSourceType.SLACK)
    ds.config = kwargs.get("config", {})
    ds.status = kwargs.get("status", DataSourceStatus.ACTIVE)
    ds.sync_enabled = True
    ds.last_sync_at = kwargs.get("last_sync_at")
    ds.last_error = None
    ds.total_documents = 3
    ds.created_at = datetime.now(UTC)
    ds.updated_at = datetime.now(UTC)
    ds.oauth_app = kwargs.get("oauth_app")
    ds.oauth_app_id = kwargs.get("oauth_app_id")
    ds.slack_bot_id = kwargs.get("slack_bot_id")
    return ds


def _oauth_app(provider="slack", access_token=None, api_token=None):
    app = MagicMock()
    app.id = 5
    app.app_name = "My App"
    app.provider = provider
    app.access_token = access_token
    app.api_token = api_token
    return app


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
    app.dependency_overrides[ds_module._require_admin] = lambda: None  # caller is a workspace admin
    app.dependency_overrides[get_current_account] = lambda: account
    return TestClient(app), tenant_id, db, account


def _body(ds_type="SLACK", **extra):
    return {"name": "Src", "type": ds_type, "knowledge_base_id": 1, **extra}


class TestHelpers:
    def test_build_response_includes_oauth_app(self):
        tenant_id = uuid.uuid4()
        ds = _ds(tenant_id, oauth_app=_oauth_app(), last_sync_at=datetime(2024, 1, 1, tzinfo=UTC))

        response = build_data_source_response(ds)

        assert response.oauth_app.id == 5
        assert response.oauth_app.app_name == "My App"
        assert response.oauth_app.provider == "slack"
        assert response.last_sync_at.startswith("2024-01-01")

    async def test_get_default_tenant_existing(self):
        db = AsyncMock()
        tenant = MagicMock()
        tenant.id = uuid.uuid4()
        db.execute.return_value = _res(tenant)

        assert await get_default_tenant(db) == tenant.id
        db.commit.assert_not_awaited()

    async def test_get_default_tenant_creates_one(self):
        db = AsyncMock()
        db.add = MagicMock()
        db.execute.return_value = _res(None)

        await get_default_tenant(db)

        created = db.add.call_args[0][0]
        assert created.name == "Default Tenant"
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(created)

    @pytest.mark.parametrize(
        ("ds_type", "cls_name"),
        [
            (DataSourceType.SLACK, "SlackConnector"),
            (DataSourceType.GMAIL, "GmailConnector"),
            (DataSourceType.GITHUB, "GitHubConnector"),
            (DataSourceType.GITLAB, "GitLabConnector"),
            (DataSourceType.TELEGRAM, "TelegramConnector"),
            (DataSourceType.DATADOG, "DatadogConnector"),
            (DataSourceType.DATABRICKS, "DatabricksConnector"),
            (DataSourceType.DOCKER_LOGS, "DockerLogsConnector"),
            (DataSourceType.NOTION, "NotionConnector"),
            (DataSourceType.CONFLUENCE, "ConfluenceConnector"),
            (DataSourceType.JIRA, "JiraConnector"),
            (DataSourceType.CLICKUP, "ClickUpConnector"),
            (DataSourceType.LINEAR, "LinearConnector"),
        ],
    )
    def test_get_connector_dispatch(self, ds_type, cls_name):
        ds = MagicMock()
        ds.type = ds_type
        db = MagicMock()
        with patch.object(ds_module, cls_name) as cls:
            connector = get_connector(ds, db)

        cls.assert_called_once_with(ds, db)
        assert connector is cls.return_value

    def test_get_connector_unsupported(self):
        ds = MagicMock()
        ds.type = DataSourceType.MANUAL
        with pytest.raises(ValueError, match="Unsupported data source type"):
            get_connector(ds, MagicMock())

    async def test_require_allowed_docker_host_rejects(self):
        with patch(f"{MOD}.docker_host_error", return_value="host not allowed") as check:
            with pytest.raises(HTTPException) as exc:
                await _require_allowed_docker_host({"host": "unix:///var/run/docker.sock"})

        assert exc.value.status_code == 400
        assert exc.value.detail == "host not allowed"
        check.assert_called_once_with("unix:///var/run/docker.sock")

    async def test_require_allowed_docker_host_allows(self):
        with patch(f"{MOD}.docker_host_error", return_value=None):
            assert await _require_allowed_docker_host({"host": "tcp://remote:2375"}) is None


class TestCreate:
    def test_docker_host_rejected(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(MagicMock())
        with patch(f"{MOD}.docker_host_error", return_value="blocked"):
            response = client.post("/data-sources", json=_body("DOCKER_LOGS", config={"host": "x"}))

        assert response.status_code == 400
        assert response.json()["detail"] == "blocked"

    def test_oauth_app_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.side_effect = [_res(MagicMock()), _res(None)]

        response = client.post("/data-sources", json=_body(oauth_app_id=5))

        assert response.status_code == 404
        assert response.json()["detail"] == "OAuth app not found"

    def test_oauth_provider_mismatch(self, ctx):
        client, _, db, _ = ctx
        db.execute.side_effect = [_res(MagicMock()), _res(_oauth_app("github"))]

        response = client.post("/data-sources", json=_body(oauth_app_id=5))

        assert response.status_code == 400
        assert "does not match" in response.json()["detail"]

    def test_oauth_not_connected(self, ctx):
        client, _, db, _ = ctx
        db.execute.side_effect = [_res(MagicMock()), _res(_oauth_app()), _res(None)]

        response = client.post("/data-sources", json=_body(oauth_app_id=5))

        assert response.status_code == 400
        assert "haven't connected" in response.json()["detail"]

    def test_oauth_duplicate_rejected(self, ctx):
        client, tenant_id, db, _ = ctx
        existing = _ds(tenant_id, name="Existing", oauth_app_id=5)
        db.execute.side_effect = [
            _res(MagicMock()),
            _res(_oauth_app(access_token="tok")),
            _res(None),
            _res(items=[existing]),
        ]

        response = client.post("/data-sources", json=_body(oauth_app_id=5))

        assert response.status_code == 409
        assert "'Existing'" in response.json()["detail"]

    def test_oauth_success_stores_account_and_active_status(self, ctx):
        client, tenant_id, db, account = ctx
        created = _ds(tenant_id, name="Src", oauth_app=_oauth_app())
        db.execute.side_effect = [
            _res(MagicMock()),
            _res(_oauth_app()),
            _res(MagicMock()),  # personal token
            _res(items=[]),
            _res(created),
        ]

        response = client.post("/data-sources", json=_body(oauth_app_id=5, config={"channels": ["a"]}))

        assert response.status_code == 201
        assert response.json()["oauth_app"]["id"] == 5
        added = db.add.call_args[0][0]
        assert added.config["connected_by_account_id"] == str(account.id)
        assert added.status == DataSourceStatus.ACTIVE
        assert added.sync_enabled is True

    def test_invalid_slack_bot_id(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(MagicMock())

        response = client.post("/data-sources", json=_body(slack_bot_id="not-a-uuid"))

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid slack_bot_id"

    def test_slack_bot_with_non_slack_type(self, ctx):
        client, _, db, _ = ctx
        db.execute.side_effect = [_res(MagicMock()), _res(MagicMock())]

        response = client.post("/data-sources", json=_body("GITHUB", slack_bot_id=str(uuid.uuid4())))

        assert response.status_code == 400
        assert "type=SLACK" in response.json()["detail"]

    @pytest.mark.parametrize(
        ("ds_type", "config", "existing_config"),
        [
            ("NOTION", {"internal_token": "tok"}, {"internal_token_encrypted": "enc"}),
            ("CONFLUENCE", {"pat": "tok"}, {"pat_encrypted": "enc"}),
            ("CONFLUENCE", {"api_token": "tok", "email": "a@b.c"}, {"api_token_encrypted": "enc"}),
            ("LINEAR", {"api_key": "tok"}, {"api_key_encrypted": "enc"}),
        ],
    )
    def test_direct_token_duplicate_rejected(self, ctx, ds_type, config, existing_config):
        client, tenant_id, db, _ = ctx
        existing = _ds(tenant_id, name="Dup", config=existing_config)
        db.execute.side_effect = [_res(MagicMock()), _res(items=[existing])]

        with patch("src.services.agents.security.decrypt_value", return_value="tok") as decrypt:
            response = client.post("/data-sources", json=_body(ds_type, config=config))

        assert response.status_code == 409
        decrypt.assert_called_once_with("enc")
        db.add.assert_not_called()

    @pytest.mark.parametrize(
        ("ds_type", "config", "encrypted_key", "expect_active"),
        [
            ("NOTION", {"internal_token": "tok"}, "internal_token_encrypted", True),
            ("CONFLUENCE", {"pat": "tok"}, "pat_encrypted", True),
            ("CONFLUENCE", {"api_token": "tok", "email": "a@b.c"}, "api_token_encrypted", True),
            ("LINEAR", {"api_key": "tok"}, "api_key_encrypted", True),
            ("NOTION", {}, None, False),
            ("CONFLUENCE", {"api_token": "tok"}, None, False),
            ("LINEAR", {}, None, False),
        ],
    )
    def test_direct_auth_token_encrypted(self, ctx, ds_type, config, encrypted_key, expect_active):
        client, tenant_id, db, _ = ctx
        # Existing source whose token cannot be decrypted is not treated as a duplicate.
        existing = _ds(
            tenant_id,
            config={
                "internal_token_encrypted": "bad",
                "pat_encrypted": "bad",
                "api_key_encrypted": "bad",
            },
        )
        created = _ds(tenant_id, type=DataSourceType(ds_type))
        db.execute.side_effect = [_res(MagicMock()), _res(items=[existing]), _res(created)]

        with (
            patch("src.services.agents.security.decrypt_value", side_effect=ValueError("bad token")),
            patch("src.services.agents.security.encrypt_value", side_effect=lambda v: f"enc:{v}"),
            patch(f"{MOD}.encrypt_config_secrets", side_effect=lambda c: c),
        ):
            response = client.post("/data-sources", json=_body(ds_type, config=config))

        assert response.status_code == 201
        added = db.add.call_args[0][0]
        for plaintext_key in ("internal_token", "pat", "api_token", "api_key"):
            assert plaintext_key not in added.config
        if encrypted_key:
            assert added.config[encrypted_key] == "enc:tok"
        expected = DataSourceStatus.ACTIVE if expect_active else DataSourceStatus.INACTIVE
        assert added.status == expected

    def test_unexpected_error_rolls_back(self, ctx):
        client, _, db, _ = ctx
        db.execute.side_effect = RuntimeError("db down")

        response = client.post("/data-sources", json=_body())

        assert response.status_code == 500
        db.rollback.assert_awaited_once()


class TestCrudErrors:
    def test_list_error(self, ctx):
        client, _, db, _ = ctx
        db.execute.side_effect = RuntimeError("boom")

        assert client.get("/data-sources").status_code == 500

    def test_get_error(self, ctx):
        client, _, db, _ = ctx
        db.execute.side_effect = RuntimeError("boom")

        assert client.get("/data-sources/1").status_code == 500

    def test_update_rejects_secret_misuse(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id))

        with patch(f"{MOD}.merge_config_update", side_effect=ConfigSecretError("re-enter the secret")):
            response = client.put("/data-sources/7", json={"config": {"host": "x"}})

        assert response.status_code == 400
        assert response.json()["detail"] == "re-enter the secret"
        db.commit.assert_not_awaited()

    def test_update_docker_host_rejected(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id, type=DataSourceType.DOCKER_LOGS))

        with (
            patch(f"{MOD}.merge_config_update", return_value={"host": "bad"}),
            patch(f"{MOD}.docker_host_error", return_value="nope"),
        ):
            response = client.put("/data-sources/7", json={"config": {"host": "bad"}})

        assert response.status_code == 400
        assert response.json()["detail"] == "nope"

    def test_update_moves_direct_auth_secret_and_sync_flag(self, ctx):
        client, tenant_id, db, _ = ctx
        ds = _ds(tenant_id, type=DataSourceType.NOTION)
        db.execute.return_value = _res(ds)

        with patch(f"{MOD}.merge_config_update", return_value={"internal_token": "cipher", "page": "p"}):
            response = client.put(
                "/data-sources/7", json={"name": "Renamed", "config": {"page": "p"}, "sync_enabled": False}
            )

        assert response.status_code == 200
        assert ds.config == {"internal_token_encrypted": "cipher", "page": "p"}
        assert ds.name == "Renamed"
        assert ds.sync_enabled is False
        db.commit.assert_awaited_once()

    def test_update_error_rolls_back(self, ctx):
        client, _, db, _ = ctx
        db.execute.side_effect = RuntimeError("boom")

        response = client.put("/data-sources/7", json={"name": "x"})

        assert response.status_code == 500
        db.rollback.assert_awaited_once()

    def test_delete_error_rolls_back(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id))
        db.delete.side_effect = RuntimeError("fk")

        response = client.delete("/data-sources/7")

        assert response.status_code == 500
        db.rollback.assert_awaited_once()


class TestLinkOAuthApp:
    def test_data_source_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        response = client.post("/data-sources/7/link-oauth-app", json={"oauth_app_id": 5})

        assert response.status_code == 404
        assert response.json()["detail"] == "Data source not found"

    def test_oauth_app_not_found(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.side_effect = [_res(_ds(tenant_id)), _res(None)]

        response = client.post("/data-sources/7/link-oauth-app", json={"oauth_app_id": 5})

        assert response.status_code == 404
        assert response.json()["detail"] == "OAuth app not found"

    def test_provider_mismatch(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.side_effect = [_res(_ds(tenant_id)), _res(_oauth_app("gitlab"))]

        response = client.post("/data-sources/7/link-oauth-app", json={"oauth_app_id": 5})

        assert response.status_code == 400
        assert "does not match" in response.json()["detail"]

    def test_not_connected(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.side_effect = [_res(_ds(tenant_id)), _res(_oauth_app()), _res(None)]

        response = client.post("/data-sources/7/link-oauth-app", json={"oauth_app_id": 5})

        assert response.status_code == 400
        assert "haven't connected" in response.json()["detail"]

    def test_success_with_company_token(self, ctx):
        client, tenant_id, db, account = ctx
        ds = _ds(tenant_id, config={"channels": ["x"]}, status=DataSourceStatus.INACTIVE)
        db.execute.side_effect = [_res(ds), _res(_oauth_app(api_token="company")), _res(None), _res(ds)]

        response = client.post("/data-sources/7/link-oauth-app", json={"oauth_app_id": 5})

        assert response.status_code == 200
        assert ds.oauth_app_id == 5
        assert ds.config == {"channels": ["x"], "connected_by_account_id": str(account.id)}
        assert ds.status == DataSourceStatus.ACTIVE
        db.commit.assert_awaited_once()

    def test_error_rolls_back(self, ctx):
        client, _, db, _ = ctx
        db.execute.side_effect = RuntimeError("boom")

        response = client.post("/data-sources/7/link-oauth-app", json={"oauth_app_id": 5})

        assert response.status_code == 500
        db.rollback.assert_awaited_once()


class TestOAuthUrlAndCallback:
    def test_oauth_url_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        assert client.get("/data-sources/7/oauth-url").status_code == 404

    def test_oauth_url_success(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id))
        connector = MagicMock()
        connector.get_oauth_url.return_value = "https://auth.example/x"

        with patch(f"{MOD}.get_connector", return_value=connector):
            response = client.get("/data-sources/7/oauth-url")

        assert response.status_code == 200
        assert response.json() == {"oauth_url": "https://auth.example/x"}

    def test_oauth_url_unsupported(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id))
        connector = MagicMock()
        connector.get_oauth_url.return_value = None

        with patch(f"{MOD}.get_connector", return_value=connector):
            response = client.get("/data-sources/7/oauth-url")

        assert response.status_code == 400
        assert "OAuth not supported" in response.json()["detail"]

    def test_oauth_url_error(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id))

        with patch(f"{MOD}.get_connector", side_effect=ValueError("unsupported")):
            response = client.get("/data-sources/7/oauth-url")

        assert response.status_code == 500

    def test_callback_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        assert client.post("/data-sources/7/oauth-callback?code=abc").status_code == 404

    def test_callback_success(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id))
        connector = MagicMock()
        connector.handle_oauth_callback = AsyncMock(return_value={"success": True, "message": "ok"})

        with patch(f"{MOD}.get_connector", return_value=connector):
            response = client.post("/data-sources/7/oauth-callback?code=abc")

        assert response.status_code == 200
        assert response.json() == {"success": True, "message": "ok"}
        connector.handle_oauth_callback.assert_awaited_once_with("abc")

    def test_callback_failure(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id))
        connector = MagicMock()
        connector.handle_oauth_callback = AsyncMock(return_value={"success": False, "message": "bad code"})

        with patch(f"{MOD}.get_connector", return_value=connector):
            response = client.post("/data-sources/7/oauth-callback?code=abc")

        assert response.status_code == 400
        assert response.json()["detail"] == "bad code"

    def test_callback_error(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id))
        connector = MagicMock()
        connector.handle_oauth_callback = AsyncMock(side_effect=RuntimeError("boom"))

        with patch(f"{MOD}.get_connector", return_value=connector):
            response = client.post("/data-sources/7/oauth-callback?code=abc")

        assert response.status_code == 500


class TestConnectionAndSync:
    def test_test_connection_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        assert client.post("/data-sources/7/test-connection").status_code == 404

    def test_test_connection_docker_host_blocked(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id, type=DataSourceType.DOCKER_LOGS, config=None))

        with patch(f"{MOD}.docker_host_error", return_value="blocked") as check:
            response = client.post("/data-sources/7/test-connection")

        assert response.status_code == 400
        check.assert_called_once_with(None)

    def test_test_connection_error(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id))
        connector = MagicMock()
        connector.test_connection = AsyncMock(side_effect=RuntimeError("timeout"))

        with patch(f"{MOD}.get_connector", return_value=connector):
            response = client.post("/data-sources/7/test-connection")

        assert response.status_code == 500

    def test_trigger_sync_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        assert client.post("/data-sources/7/sync").status_code == 404

    def test_trigger_sync_unsyncable_type(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id, type=DataSourceType.MANUAL))

        response = client.post("/data-sources/7/sync")

        assert response.status_code == 400
        assert "nothing to trigger" in response.json()["detail"]

    def test_trigger_sync_already_running(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.side_effect = [_res(_ds(tenant_id)), _res(MagicMock())]

        response = client.post("/data-sources/7/sync")

        assert response.status_code == 409
        db.add.assert_not_called()

    def test_trigger_sync_dispatches_full_sync(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.side_effect = [_res(_ds(tenant_id, name="Slack KB")), _res(None)]
        db.add.side_effect = lambda job: setattr(job, "id", 42)

        with patch("src.tasks.data_source_tasks.sync_data_source_task.delay") as delay:
            response = client.post("/data-sources/7/sync?incremental=false")

        assert response.status_code == 202
        assert response.json() == {"job_id": "42", "status": "started", "message": "Sync job started for Slack KB"}
        delay.assert_called_once_with(data_source_id=7, sync_job_id=42, full_sync=True)
        job = db.add.call_args[0][0]
        assert job.status == SyncStatus.IN_PROGRESS
        assert job.tenant_id == tenant_id

    def test_trigger_sync_error(self, ctx):
        client, _, db, _ = ctx
        db.execute.side_effect = RuntimeError("boom")

        assert client.post("/data-sources/7/sync").status_code == 500

    def test_sync_status_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        assert client.get("/data-sources/7/sync-status").status_code == 404

    def test_sync_status_error(self, ctx):
        client, _, db, _ = ctx
        db.execute.side_effect = RuntimeError("boom")

        assert client.get("/data-sources/7/sync-status").status_code == 500

    def test_sync_history_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        assert client.get("/data-sources/7/sync-history").status_code == 404

    def test_sync_history_error(self, ctx):
        client, _, db, _ = ctx
        db.execute.side_effect = RuntimeError("boom")

        assert client.get("/data-sources/7/sync-history").status_code == 500

    def test_sync_history_maps_jobs(self, ctx):
        client, tenant_id, db, _ = ctx
        job = MagicMock()
        job.id = 11
        job.started_at = None
        job.completed_at = datetime(2024, 5, 1, tzinfo=UTC)
        job.status = SyncStatus.COMPLETED
        job.documents_processed = 4
        job.documents_added = 2
        job.documents_updated = 1
        job.documents_deleted = 1
        job.documents_failed = 0
        job.error_message = None
        db.execute.side_effect = [_res(_ds(tenant_id)), _res(items=[job])]

        response = client.get("/data-sources/7/sync-history")

        assert response.status_code == 200
        item = response.json()[0]
        assert item["id"] == 11
        assert item["status"] == SyncStatus.COMPLETED.value
        assert item["completed_at"].startswith("2024-05-01")
        assert item["started_at"]  # falls back to "now" when the job has no start time
        assert item["documents_processed"] == 4


class TestStreamHealth:
    def test_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        assert client.get("/data-sources/7/stream-health").status_code == 404

    def test_no_knowledge_base(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id, knowledge_base_id=None))

        response = client.get("/data-sources/7/stream-health")

        assert response.status_code == 400
        assert "not linked" in response.json()["detail"]

    def test_reports_group_stats(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id, knowledge_base_id=3))
        redis = MagicMock()
        redis.xlen = AsyncMock(return_value=12)
        redis.xinfo_groups = AsyncMock(
            return_value=[
                {"name": b"other", "pending": 99, "consumers": 9},
                {"name": b"kb_embedder", "pending": 4, "consumers": 2},
            ]
        )
        settings = MagicMock()
        settings.api_base_url = "https://api.example.com/"

        with (
            patch("src.config.redis.get_redis_async", return_value=redis),
            patch("src.config.settings.get_settings", return_value=settings),
        ):
            response = client.get("/data-sources/7/stream-health")

        assert response.status_code == 200
        assert response.json() == {
            "stream_key": "kb_ingest:3:slack",
            "stream_length": 12,
            "pending_count": 4,
            "consumer_group": "kb_embedder",
            "consumers": 2,
            "webhook_url": "https://api.example.com/api/webhooks/kb/3/slack",
            "is_stream_active": True,
        }
        redis.xlen.assert_awaited_once_with("kb_ingest:3:slack")

    def test_redis_failures_default_to_zero(self, ctx):
        client, tenant_id, db, _ = ctx
        db.execute.return_value = _res(_ds(tenant_id, knowledge_base_id=3))
        redis = MagicMock()
        redis.xlen = AsyncMock(side_effect=RuntimeError("no stream"))
        redis.xinfo_groups = AsyncMock(side_effect=RuntimeError("no group"))
        settings = MagicMock()
        settings.api_base_url = "http://localhost:5001"

        with (
            patch("src.config.redis.get_redis_async", return_value=redis),
            patch("src.config.settings.get_settings", return_value=settings),
        ):
            response = client.get("/data-sources/7/stream-health")

        assert response.status_code == 200
        data = response.json()
        assert data["stream_length"] == 0
        assert data["pending_count"] == 0
        assert data["consumers"] == 0
        assert data["is_stream_active"] is False


class TestActivation:
    def test_activate_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        assert client.post("/data-sources/7/activate").status_code == 404

    def test_activate_requires_signing_secret(self, ctx):
        client, tenant_id, db, _ = ctx
        ds = _ds(tenant_id, config=None, status=DataSourceStatus.INACTIVE)
        db.execute.return_value = _res(ds)

        response = client.post("/data-sources/7/activate")

        assert response.status_code == 400
        assert "signing_secret" in response.json()["detail"]
        assert ds.status == DataSourceStatus.INACTIVE

    def test_activate_success(self, ctx):
        client, tenant_id, db, _ = ctx
        ds = _ds(tenant_id, config={"signing_secret": "cipher"}, status=DataSourceStatus.INACTIVE)
        db.execute.return_value = _res(ds)

        response = client.post("/data-sources/7/activate")

        assert response.status_code == 200
        assert ds.status == DataSourceStatus.ACTIVE
        assert response.json()["status"] == DataSourceStatus.ACTIVE.value
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(ds)

    def test_deactivate_not_found(self, ctx):
        client, _, db, _ = ctx
        db.execute.return_value = _res(None)

        assert client.post("/data-sources/7/deactivate").status_code == 404

    def test_deactivate_success(self, ctx):
        client, tenant_id, db, _ = ctx
        ds = _ds(tenant_id)
        db.execute.return_value = _res(ds)

        response = client.post("/data-sources/7/deactivate")

        assert response.status_code == 200
        assert ds.status == DataSourceStatus.INACTIVE
        assert response.json()["status"] == DataSourceStatus.INACTIVE.value
        db.commit.assert_awaited_once()
