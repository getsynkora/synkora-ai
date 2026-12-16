"""Unit tests for the Agent Lens observability controller."""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents import agent_lens as mod
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

TRACE = "src.services.agents.agent_trace_service"
PERIOD = {"period_start": "2026-01-01", "period_end": "2026-01-08"}


def _res(scalar=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    return result


@pytest.fixture
def ctx():
    db = AsyncMock()
    tenant_id = uuid.uuid4()
    agent = SimpleNamespace(id=uuid.uuid4(), created_by=None)
    db.execute.return_value = _res(agent)

    app = FastAPI()
    app.include_router(mod.router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4())

    with patch("src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=True)) as perm:
        yield SimpleNamespace(client=TestClient(app), db=db, tenant_id=tenant_id, agent=agent, perm=perm)


def _span_days(mock):
    start, end = mock.await_args.args[2:4]
    return (end - start) / timedelta(days=1)


def _alert(**kw):
    base = {
        "id": str(uuid.uuid4()),
        "agent_id": str(uuid.uuid4()),
        "name": "High failures",
        "metric": "failure_rate",
        "condition": "gt",
        "threshold": 0.5,
        "window_minutes": 60,
        "notify_method": "email",
        "is_active": True,
    }
    base.update(kw)
    return base


class TestHelpers:
    @pytest.mark.parametrize(("value", "days"), [("24h", 1), ("7d", 7), ("30d", 30), ("90d", 90), ("bogus", 7)])
    def test_parse_range(self, value, days):
        start, end = mod._parse_range(value)
        assert end - start == timedelta(days=days)

    def test_agent_not_found(self, ctx):
        ctx.db.execute.return_value = _res(None)
        resp = ctx.client.get("/bot/lens/overview")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Agent not found"


class TestRangeEndpoints:
    def test_overview(self, ctx):
        data = {
            "total_sessions": 3,
            "total_requests": 9,
            "total_tokens": 100,
            "input_tokens": 60,
            "output_tokens": 40,
            "avg_latency_ms": 120,
            "total_cost_usd": 1.5,
            "avg_cost_per_session": 0.5,
            "failure_rate": 0.1,
            "total_tool_calls": 4,
            "failed_tool_calls": 1,
            "avg_tool_duration_ms": 30,
            **PERIOD,
        }
        with patch(f"{TRACE}.get_overview", new=AsyncMock(return_value=data)) as fn:
            resp = ctx.client.get("/bot/lens/overview?range=bogus")
        assert resp.status_code == 200
        assert resp.json()["stats"]["total_sessions"] == 3
        assert resp.json()["period_end"] == "2026-01-08"
        assert fn.await_args.args[:2] == (ctx.tenant_id, ctx.agent.id)
        assert _span_days(fn) == 7

    def test_token_distribution(self, ctx):
        data = {
            "by_model": [{"model_name": "gpt", "tokens": 10, "cost_usd": 0.1, "calls": 2}],
            "prompt_vs_completion": {"input_tokens": 6, "output_tokens": 4},
        }
        with patch(f"{TRACE}.get_token_distribution", new=AsyncMock(return_value=data)) as fn:
            resp = ctx.client.get("/bot/lens/token-distribution?range=nope")
        assert resp.status_code == 200
        assert resp.json() == data
        assert _span_days(fn) == 7

    def test_sessions(self, ctx):
        data = {
            "sessions": [
                {"id": "s1", "name": "S", "status": "active", "total_tokens": 5, "cost_usd": 0.0, "message_count": 2}
            ],
            "total": 1,
            "page": 2,
            "page_size": 10,
            "total_pages": 1,
        }
        with patch(f"{TRACE}.get_sessions", new=AsyncMock(return_value=data)) as fn:
            resp = ctx.client.get("/bot/lens/sessions?range=zzz&page=2&page_size=10")
        assert resp.status_code == 200
        assert resp.json()["sessions"][0]["id"] == "s1"
        assert fn.await_args.kwargs == {"page": 2, "page_size": 10}
        assert _span_days(fn) == 7

    def test_tool_analytics(self, ctx):
        tool = {
            "tool_name": "search",
            "total_calls": 4,
            "success_count": 3,
            "failure_count": 1,
            "success_rate": 0.75,
            "avg_duration_ms": 10,
            "max_duration_ms": 20,
            "total_retries": 0,
        }
        data = {"tools": [tool], "total_calls": 4, "total_failures": 1, "overall_success_rate": 0.75}
        with patch(f"{TRACE}.get_tool_analytics", new=AsyncMock(return_value=data)) as fn:
            resp = ctx.client.get("/bot/lens/tool-analytics?range=x")
        assert resp.status_code == 200
        assert resp.json() == data
        assert _span_days(fn) == 7

    def test_tool_roi(self, ctx):
        tool = {
            "tool_name": "search",
            "total_calls": 4,
            "calls_per_session": 2.0,
            "sessions_with": 2,
            "sessions_without": 1,
            "error_rate": 0.0,
            "avg_cost_with": 0.2,
            "avg_cost_without": 0.1,
            "cost_impact_pct": 100.0,
            "avg_llm_calls_with": 3.0,
            "avg_llm_calls_without": 2.0,
            "completion_rate_with": 1.0,
            "completion_rate_without": 0.5,
            "completion_lift": 0.5,
            "verdict": "keep",
        }
        data = {"tools": [tool], "total_sessions": 3, **PERIOD}
        with patch(f"{TRACE}.get_tool_roi", new=AsyncMock(return_value=data)) as fn:
            resp = ctx.client.get("/bot/lens/tool-roi?range=x")
        assert resp.status_code == 200
        assert resp.json()["tools"][0]["verdict"] == "keep"
        assert _span_days(fn) == 7

    def test_compaction(self, ctx):
        data = {
            "total_sessions": 4,
            "sessions_with_pruning": 2,
            "pruning_rate": 0.5,
            "pruning_events_count": 3,
            "total_tokens_saved": 900,
            "avg_tokens_saved_per_session": 450.0,
            "data_bearing_pruned_total": 1,
            "total_results_pruned": 5,
            "total_results_evaluated": 10,
            "avg_pruning_ratio": 0.5,
            "trend": [{"date": "2026-01-02", "pruning_events": 3, "tokens_saved": 900, "data_bearing_pruned": 1}],
            **PERIOD,
        }
        with patch(f"{TRACE}.get_compaction_analytics", new=AsyncMock(return_value=data)) as fn:
            resp = ctx.client.get("/bot/lens/compaction?range=x")
        assert resp.status_code == 200
        assert resp.json() == data
        assert _span_days(fn) == 7

    def test_cache(self, ctx):
        data = {
            "total_llm_calls": 4,
            "total_input_tokens": 100,
            "total_cache_read_tokens": 50,
            "total_cache_creation_tokens": 10,
            "cache_hit_rate": 0.5,
            "estimated_savings_usd": 0.01,
            "avg_context_utilization_pct": 20.0,
            "max_context_utilization_pct": 85.0,
            "high_pressure_calls": 1,
            "trend": [
                {
                    "date": "2026-01-02",
                    "input_tokens": 100,
                    "cache_read_tokens": 50,
                    "cache_creation_tokens": 10,
                    "cache_hit_rate": 0.5,
                }
            ],
            **PERIOD,
        }
        with patch(f"{TRACE}.get_cache_analytics", new=AsyncMock(return_value=data)) as fn:
            resp = ctx.client.get("/bot/lens/cache?range=x")
        assert resp.status_code == 200
        assert resp.json() == data
        assert _span_days(fn) == 7

    def test_quality(self, ctx):
        data = {
            **PERIOD,
            "satisfaction": {
                "total_rated": 4,
                "thumbs_up": 3,
                "thumbs_down": 1,
                "satisfaction_rate": 0.75,
                "by_channel": [{"channel": "web", "satisfaction_rate": 0.75, "rated_count": 4}],
            },
            "outcomes": {
                "total_sessions": 4,
                "success": 2,
                "partial": 1,
                "failure": 1,
                "unknown": 0,
                "success_rate": 0.5,
                "explicit_rate": 0.25,
                "implicit_rate": 0.25,
            },
            "top_disliked_tools": [{"tool_name": "search", "dislike_rate": 0.5, "dislike_count": 1}],
        }
        with patch("src.services.eval.quality_query.get_quality_stats", new=AsyncMock(return_value=data)) as fn:
            resp = ctx.client.get("/bot/lens/quality?range=x")
        assert resp.status_code == 200
        assert resp.json() == data
        assert _span_days(fn) == 7


class TestSessionEndpoints:
    def test_detail_not_found(self, ctx):
        with patch(f"{TRACE}.get_session_detail", new=AsyncMock(return_value=None)):
            resp = ctx.client.get(f"/bot/lens/sessions/{uuid.uuid4()}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Session not found"

    def test_detail(self, ctx):
        session_id = uuid.uuid4()
        data = {
            "conversation_id": str(session_id),
            "name": "Session",
            "status": "active",
            "timeline": [{"event_type": "user_message", "id": "m1", "content": "hi"}],
            "total_tokens": 10,
            "input_tokens": 6,
            "output_tokens": 4,
            "total_cost_usd": 0.1,
            "total_tool_calls": 0,
            "failed_tool_calls": 0,
            "message_count": 1,
        }
        with patch(f"{TRACE}.get_session_detail", new=AsyncMock(return_value=data)) as fn:
            resp = ctx.client.get(f"/bot/lens/sessions/{session_id}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["created_at"] is None
        assert body["timeline"][0]["content"] == "hi"
        fn.assert_awaited_once_with(ctx.tenant_id, ctx.agent.id, session_id)

    def test_graph_not_found(self, ctx):
        with patch(f"{TRACE}.get_session_graph", new=AsyncMock(return_value={})):
            resp = ctx.client.get(f"/bot/lens/sessions/{uuid.uuid4()}/graph")
        assert resp.status_code == 404

    def test_graph(self, ctx):
        data = {
            "conversation_id": "c1",
            "nodes": [
                {"id": "n1", "event_type": "user_message", "label": "hi", "status": "normal"},
                {"id": "n2", "event_type": "llm_call", "label": "gpt", "status": "info"},
            ],
            "edges": [{"source": "n1", "target": "n2"}],
        }
        with patch(f"{TRACE}.get_session_graph", new=AsyncMock(return_value=data)):
            resp = ctx.client.get(f"/bot/lens/sessions/{uuid.uuid4()}/graph")
        assert resp.status_code == 200
        assert len(resp.json()["nodes"]) == 2
        assert resp.json()["edges"] == data["edges"]


class TestAlerts:
    def test_list(self, ctx):
        alert = _alert()
        with patch(f"{TRACE}.get_alerts", new=AsyncMock(return_value=[alert])) as fn:
            resp = ctx.client.get("/bot/lens/alerts")
        assert resp.status_code == 200
        assert resp.json()[0]["id"] == alert["id"]
        fn.assert_awaited_once_with(ctx.db, ctx.tenant_id, ctx.agent.id)

    def test_create(self, ctx):
        body = {"name": "High failures", "metric": "failure_rate", "condition": "gt", "threshold": 0.5}
        with patch(f"{TRACE}.create_alert", new=AsyncMock(return_value=_alert())) as fn:
            resp = ctx.client.post("/bot/lens/alerts", json=body)
        assert resp.status_code == 201
        assert resp.json()["name"] == "High failures"
        sent = fn.await_args.args[3]
        assert sent["window_minutes"] == 60
        assert sent["notify_method"] == "email"

    def test_create_requires_admin(self, ctx):
        ctx.perm.return_value = False
        body = {"name": "High failures", "metric": "failure_rate", "condition": "gt", "threshold": 0.5}
        with patch(f"{TRACE}.create_alert", new=AsyncMock()) as fn:
            resp = ctx.client.post("/bot/lens/alerts", json=body)
        assert resp.status_code == 403
        fn.assert_not_awaited()

    def test_update(self, ctx):
        alert_id = uuid.uuid4()
        with patch(f"{TRACE}.update_alert", new=AsyncMock(return_value=_alert(threshold=0.9))) as fn:
            resp = ctx.client.put(f"/bot/lens/alerts/{alert_id}", json={"threshold": 0.9})
        assert resp.status_code == 200
        assert resp.json()["threshold"] == 0.9
        fn.assert_awaited_once_with(ctx.db, ctx.tenant_id, alert_id, {"threshold": 0.9})

    def test_update_not_found(self, ctx):
        with patch(f"{TRACE}.update_alert", new=AsyncMock(return_value=None)):
            resp = ctx.client.put(f"/bot/lens/alerts/{uuid.uuid4()}", json={"name": "x"})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Alert not found"

    def test_delete(self, ctx):
        alert_id = uuid.uuid4()
        with patch(f"{TRACE}.delete_alert", new=AsyncMock(return_value=True)) as fn:
            resp = ctx.client.delete(f"/bot/lens/alerts/{alert_id}")
        assert resp.status_code == 204
        fn.assert_awaited_once_with(ctx.db, ctx.tenant_id, alert_id)

    def test_delete_not_found(self, ctx):
        with patch(f"{TRACE}.delete_alert", new=AsyncMock(return_value=False)):
            resp = ctx.client.delete(f"/bot/lens/alerts/{uuid.uuid4()}")
        assert resp.status_code == 404


class TestEvalHistory:
    def test_history_resolves_dataset_names(self, ctx):
        runs = [
            {
                "run_id": "r1",
                "dataset_id": "d1",
                "status": "completed",
                "total_cases": 2,
                "passed": 2,
                "pass_rate": 1.0,
            },
            {"run_id": "r2", "dataset_id": "d2"},
            {"run_id": "r3", "dataset_id": "d3"},
        ]
        get_dataset = AsyncMock(side_effect=[{"name": "Golden"}, None, RuntimeError("es down")])
        with (
            patch("src.services.eval.judge_service.list_runs", new=AsyncMock(return_value=runs)) as list_runs,
            patch("src.services.eval.dataset_service.get_dataset", new=get_dataset),
        ):
            resp = ctx.client.get("/bot/lens/eval-history")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 3
        assert [r["dataset_name"] for r in data["runs"]] == ["Golden", None, None]
        assert data["runs"][0]["pass_rate"] == 1.0
        assert data["runs"][1]["status"] == "unknown"
        assert data["runs"][1]["total_cases"] == 0
        list_runs.assert_awaited_once_with(agent_id=ctx.agent.id, tenant_id=ctx.tenant_id)
