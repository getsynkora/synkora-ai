"""Security follow-ups: webhook signature flag behaviour; KB vector_db_config save checks."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from src.controllers.knowledge_bases import _require_admin as kb_require_admin
from src.controllers.knowledge_bases import router as kb_router
from src.core.database import get_async_db
from src.middleware.agent_api_auth import knowledge_read, knowledge_write
from src.middleware.auth_middleware import get_current_tenant_id
from src.services.knowledge_base.vector_db_config_guard import VectorDBConfigError, validate_vector_db_config
from src.services.webhooks.webhook_processor import WebhookProcessor

# ---------------------------------------------------------------------------
# 7. Webhook signatures are verified whenever the webhook's verify_signature flag is on
# ---------------------------------------------------------------------------


def _webhook(provider, verify_flag):
    return SimpleNamespace(
        id=uuid.uuid4(),
        provider=provider,
        secret="encrypted",
        is_active=True,
        event_types=None,
        config={"verify_signature": verify_flag},
        success_count=0,
        failure_count=0,
    )


class TestWebhookSignatureEnforcement:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider", ["github", "sentry", "custom"])
    async def test_flag_off_is_respected(self, provider):
        processor = WebhookProcessor(AsyncMock())
        with (
            patch.object(WebhookProcessor, "verify_signature", return_value=False) as verify,
            patch.object(WebhookProcessor, "should_process_event", return_value=False),
            patch("src.services.webhooks.webhook_processor.ProviderParser"),
        ):
            result = await processor.process_webhook(_webhook(provider, False), b"{}", {}, {})
        verify.assert_not_called()
        assert result["status"] == "skipped"

    @pytest.mark.asyncio
    async def test_unsigned_provider_flag_on_still_verified(self):
        processor = WebhookProcessor(AsyncMock())
        with (
            patch.object(WebhookProcessor, "verify_signature", return_value=False),
            patch.object(WebhookProcessor, "_record_failed_event", AsyncMock()),
        ):
            with pytest.raises(HTTPException) as exc:
                await processor.process_webhook(_webhook("sentry", True), b"{}", {}, {})
        assert exc.value.status_code == 401


# ---------------------------------------------------------------------------
# 8. vector_db_config destination + collection-name checks
# ---------------------------------------------------------------------------


def _db(taken=False):
    db = AsyncMock()
    result = MagicMock()
    result.first.return_value = (1,) if taken else None
    db.execute = AsyncMock(return_value=result)
    return db


class TestVectorDBConfigGuard:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "config",
        [
            {"url": "http://169.254.169.254:6333"},
            {"url": "http://user:pw@qdrant.example.com"},
            {"url": "file:///etc/passwd"},
            {"host": "169.254.169.254", "port": 6333},
        ],
    )
    async def test_bad_destination_rejected(self, config):
        with pytest.raises(VectorDBConfigError) as exc:
            await validate_vector_db_config(_db(), config)
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_unchanged_destination_on_update_not_rechecked(self):
        config = {"url": "http://169.254.169.254:6333"}
        await validate_vector_db_config(_db(), dict(config), kb_id=3, previous_config=dict(config))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["kb-1", "kb_42"])
    async def test_default_form_rejected_on_create(self, name):
        with pytest.raises(VectorDBConfigError) as exc:
            await validate_vector_db_config(_db(), {"collection_name": name})
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_other_kb_default_rejected_on_update_own_allowed(self):
        with pytest.raises(VectorDBConfigError):
            await validate_vector_db_config(_db(), {"index_name": "kb_7"}, kb_id=5, previous_config={})
        await validate_vector_db_config(_db(), {"collection_name": "kb-5"}, kb_id=5, previous_config={})

    @pytest.mark.asyncio
    async def test_name_used_by_other_kb_conflicts(self):
        db = _db(taken=True)
        with pytest.raises(VectorDBConfigError) as exc:
            await validate_vector_db_config(db, {"collection_name": "shared"}, kb_id=5, previous_config={})
        assert exc.value.status_code == 409
        sql = str(db.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
        assert "->>" in sql and "!=" in sql

    @pytest.mark.asyncio
    async def test_unchanged_name_on_update_allowed_without_query(self):
        db = _db(taken=True)
        await validate_vector_db_config(
            db, {"collection_name": "shared"}, kb_id=5, previous_config={"collection_name": "shared"}
        )
        db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_free_name_allowed(self):
        await validate_vector_db_config(_db(), {"collection_name": "my-docs"})


@pytest.fixture
def kb_client():
    app = FastAPI()
    app.include_router(kb_router)
    db = AsyncMock()
    db.add = MagicMock()

    async def _get_db():
        yield db

    tenant_id = uuid.uuid4()
    app.dependency_overrides[get_async_db] = _get_db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[knowledge_read] = lambda: tenant_id
    app.dependency_overrides[knowledge_write] = lambda: tenant_id
    app.dependency_overrides[kb_require_admin] = lambda: None  # caller is a workspace admin
    return TestClient(app), db


class TestKnowledgeBaseControllerChecks:
    def _create(self, client, vector_db_config):
        return client.post(
            "/knowledge-bases",
            json={"name": "KB", "vector_db_config": vector_db_config},
        )

    def test_create_rejects_metadata_url(self, kb_client):
        client, db = kb_client
        resp = self._create(client, {"url": "http://169.254.169.254:6333"})
        assert resp.status_code == 400
        db.add.assert_not_called()

    def test_create_rejects_default_form_name(self, kb_client):
        client, db = kb_client
        resp = self._create(client, {"collection_name": "kb-1"})
        assert resp.status_code == 400
        db.add.assert_not_called()

    def test_create_conflicting_name_409(self, kb_client):
        client, db = kb_client
        result = MagicMock()
        result.first.return_value = (9,)
        db.execute = AsyncMock(return_value=result)
        resp = self._create(client, {"collection_name": "taken", "url": "https://34.120.0.1:6333"})
        assert resp.status_code == 409
        db.add.assert_not_called()

    def test_update_rejects_other_kb_name(self, kb_client):
        client, db = kb_client
        kb = MagicMock()
        kb.id = 5
        kb.vector_db_config = {}
        result = MagicMock()
        result.scalar_one_or_none.return_value = kb
        db.execute = AsyncMock(return_value=result)
        resp = client.put("/knowledge-bases/5", json={"vector_db_config": {"collection_name": "kb_8"}})
        assert resp.status_code == 400
        kb.set_vector_db_config_encrypted.assert_not_called()


class TestPlatformToolKbCreate:
    @pytest.mark.asyncio
    async def test_platform_tool_rejects_reserved_name(self):
        from src.services.agents.internal_tools import platform_tools

        db = _db()
        db.add = MagicMock()
        ctx = SimpleNamespace(tenant_id=uuid.uuid4(), db_session=db)
        with patch.object(platform_tools, "_tenant_admin_error", AsyncMock(return_value=None)):
            result = await platform_tools.platform_create_knowledge_base(
                name="KB", vector_db_config={"collection_name": "kb-3"}, runtime_context=ctx
            )
        assert result["success"] is False
        db.add.assert_not_called()
