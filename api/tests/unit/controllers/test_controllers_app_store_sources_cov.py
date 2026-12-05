"""Additional coverage tests for the app store sources controller."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from src.controllers.app_store_sources import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_tenant_id

MOD = "src.controllers.app_store_sources"


def _result(scalar=None, items=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar
    res.scalars.return_value.all.return_value = items or []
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
    return SimpleNamespace(client=TestClient(app), tenant_id=tenant_id, db=db)


def _source(kb_id=None):
    return SimpleNamespace(id=uuid.uuid4(), knowledge_base_id=kb_id)


def test_create_failure_rolls_back(ctx):
    ctx.db.commit.side_effect = RuntimeError("db down")
    resp = ctx.client.post(
        "/app-store-sources", json={"store_type": "google_play", "app_id": "com.example", "app_name": "Example"}
    )
    assert resp.status_code == 500
    assert resp.json()["detail"] == "Failed to create app store source"
    ctx.db.rollback.assert_awaited_once()


def test_sync_failure_is_500(ctx):
    source = _source()
    ctx.db.execute.return_value = _result(source)
    with patch(f"{MOD}.get_connector", side_effect=RuntimeError("no connector")):
        resp = ctx.client.post(f"/app-store-sources/{source.id}/sync")
    assert resp.status_code == 500
    assert resp.json()["detail"] == "Failed to sync reviews"


class TestAnalyze:
    BODY = {"llm_api_key": "sk-test", "llm_provider": "anthropic", "llm_model": "claude", "limit": 25}

    def test_source_not_found(self, ctx):
        ctx.db.execute.return_value = _result(None)
        with patch(f"{MOD}.analyze_app_store_reviews") as task:
            resp = ctx.client.post(f"/app-store-sources/{uuid.uuid4()}/analyze", json=self.BODY)
        assert resp.status_code == 404
        task.delay.assert_not_called()

    def test_queues_analysis(self, ctx):
        source = _source()
        ctx.db.execute.return_value = _result(source)
        with patch(f"{MOD}.analyze_app_store_reviews") as task:
            resp = ctx.client.post(f"/app-store-sources/{source.id}/analyze", json=self.BODY)
        assert resp.status_code == 200
        assert resp.json()["status"] == "queued"
        task.delay.assert_called_once_with(
            source_id=str(source.id),
            tenant_id=str(ctx.tenant_id),
            llm_provider="anthropic",
            llm_model="claude",
            llm_api_key="sk-test",
            limit=25,
            only_unanalyzed=True,
        )

    def test_queue_failure(self, ctx):
        source = _source()
        ctx.db.execute.return_value = _result(source)
        with patch(f"{MOD}.analyze_app_store_reviews") as task:
            task.delay.side_effect = RuntimeError("broker down")
            resp = ctx.client.post(f"/app-store-sources/{source.id}/analyze", json=self.BODY)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to queue review analysis"


class TestInsights:
    def test_source_not_found(self, ctx):
        ctx.db.execute.return_value = _result(None)
        resp = ctx.client.get(f"/app-store-sources/{uuid.uuid4()}/insights")
        assert resp.status_code == 404

    def test_uses_kb_llm_config(self, ctx):
        source = _source(kb_id=5)
        kb = SimpleNamespace(llm_provider="openai", llm_model="gpt-4o", llm_api_key="enc-key")
        ctx.db.execute.side_effect = [_result(source), _result(kb)]
        with (
            patch(f"{MOD}.ReviewAnalysisService") as svc_cls,
            patch("src.services.agents.security.decrypt_value", return_value="sk-plain") as decrypt,
        ):
            svc = svc_cls.return_value
            svc.generate_insights = AsyncMock(return_value={"summary": "good"})
            resp = ctx.client.get(f"/app-store-sources/{source.id}/insights?limit=10")
        assert resp.status_code == 200
        assert resp.json() == {"summary": "good"}
        decrypt.assert_called_once_with("enc-key")
        llm_config = svc.initialize_llm_client.call_args[0][0]
        assert llm_config.provider == "openai"
        assert llm_config.model_name == "gpt-4o"
        assert llm_config.api_key == "sk-plain"
        svc.generate_insights.assert_awaited_once_with(app_store_source_id=source.id, limit=10)

    def test_kb_without_api_key_skips_llm_init(self, ctx):
        source = _source(kb_id=5)
        kb = SimpleNamespace(llm_provider="openai", llm_model="gpt-4o", llm_api_key=None)
        ctx.db.execute.side_effect = [_result(source), _result(kb)]
        with patch(f"{MOD}.ReviewAnalysisService") as svc_cls:
            svc = svc_cls.return_value
            svc.generate_insights = AsyncMock(return_value={"summary": "basic"})
            resp = ctx.client.get(f"/app-store-sources/{source.id}/insights")
        assert resp.status_code == 200
        svc.initialize_llm_client.assert_not_called()

    def test_generation_failure(self, ctx):
        source = _source()
        ctx.db.execute.return_value = _result(source)
        with patch(f"{MOD}.ReviewAnalysisService") as svc_cls:
            svc_cls.return_value.generate_insights = AsyncMock(side_effect=RuntimeError("llm down"))
            resp = ctx.client.get(f"/app-store-sources/{source.id}/insights")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to generate insights"


def test_list_reviews_applies_rating_and_sentiment_filters(ctx):
    source = _source()
    ctx.db.execute.side_effect = [_result(source), _result(items=[])]
    resp = ctx.client.get(f"/app-store-sources/{source.id}/reviews?min_rating=2&max_rating=4&sentiment=negative")
    assert resp.status_code == 200
    assert resp.json() == []
    stmt = ctx.db.execute.await_args_list[1].args[0]
    compiled = stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    sql = str(compiled)
    assert "rating >= 2" in sql
    assert "rating <= 4" in sql
    assert "sentiment = 'negative'" in sql
