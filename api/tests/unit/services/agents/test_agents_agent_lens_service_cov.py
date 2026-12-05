"""Unit tests for src/services/agents/agent_lens_service.py (database fully mocked)."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents import agent_lens_service as lens

TENANT_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()
START = datetime(2026, 1, 1, tzinfo=UTC)
END = datetime(2026, 1, 8, tzinfo=UTC)


def _res(scalar=None, one=None, rows=None, scalars=None, scalar_one_or_none=None):
    res = MagicMock()
    res.scalar.return_value = scalar
    res.one.return_value = one
    res.all.return_value = rows or []
    res.scalars.return_value.all.return_value = scalars or []
    res.scalar_one_or_none.return_value = scalar_one_or_none
    return res


def _db(*results):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=list(results))
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.delete = AsyncMock()
    return db


COST_SUMMARY = {"total_calls": 12, "total_input_tokens": 1000, "total_output_tokens": 500, "total_cost_usd": 0.1234567}


class TestTruncateResult:
    def test_none(self):
        assert lens._truncate_result(None) is None

    def test_small_dict_is_kept(self):
        assert lens._truncate_result({"ok": True}) == {"ok": True}

    def test_small_non_dict_is_wrapped(self):
        assert lens._truncate_result([1, 2]) == {"value": [1, 2]}
        assert lens._truncate_result("text") == {"value": "text"}

    def test_large_result_is_truncated(self):
        result = lens._truncate_result({"data": "x" * 5000})
        assert result["_truncated"] is True
        assert len(result["preview"]) == lens._RESULT_MAX_BYTES

    def test_unserialisable_result_falls_back_to_str(self):
        circular: dict = {}
        circular["self"] = circular
        result = lens._truncate_result(circular)
        assert result["_truncated"] is True
        assert result["preview"].startswith("{'self'")


class TestPersistToolCall:
    def _factory(self, session):
        return patch("src.core.database.get_async_session_factory", return_value=MagicMock(return_value=session))

    async def test_persists_row(self):
        session = MagicMock()
        session.commit = AsyncMock()
        session.close = AsyncMock()
        with self._factory(session):
            await lens._persist_tool_call({"tenant_id": TENANT_ID, "tool_name": "search", "success": True})
        row = session.add.call_args.args[0]
        assert row.tool_name == "search"
        assert row.tenant_id == TENANT_ID
        session.commit.assert_awaited_once()
        session.close.assert_awaited_once()

    async def test_commit_failure_rolls_back_and_closes(self):
        session = MagicMock()
        session.commit = AsyncMock(side_effect=RuntimeError("db down"))
        session.rollback = AsyncMock()
        session.close = AsyncMock()
        with self._factory(session):
            await lens._persist_tool_call({"tenant_id": TENANT_ID, "tool_name": "search"})
        session.rollback.assert_awaited_once()
        session.close.assert_awaited_once()

    async def test_rollback_and_close_failures_are_swallowed(self):
        session = MagicMock()
        session.commit = AsyncMock(side_effect=RuntimeError("db down"))
        session.rollback = AsyncMock(side_effect=RuntimeError("still down"))
        session.close = AsyncMock(side_effect=RuntimeError("really down"))
        with self._factory(session):
            assert await lens._persist_tool_call({"tenant_id": TENANT_ID, "tool_name": "search"}) is None


class TestFirePersistToolCall:
    def _kwargs(self, **kw):
        base = {
            "tenant_id": TENANT_ID,
            "agent_id": AGENT_ID,
            "conversation_id": None,
            "message_id": None,
            "tool_name": "search",
            "tool_args": {"q": "x"},
            "tool_result": "found",
            "success": True,
            "duration_ms": 12,
            "retry_count": 0,
            "error_message": None,
        }
        base.update(kw)
        return base

    async def test_disabled_does_nothing(self):
        persist = AsyncMock()
        with (
            patch("src.config.settings.get_settings", return_value=SimpleNamespace(agent_lens_enabled=False)),
            patch.object(lens, "_persist_tool_call", persist),
        ):
            lens._fire_persist_tool_call(**self._kwargs())
            await asyncio.sleep(0)
        persist.assert_not_called()

    async def test_schedules_background_persist(self, monkeypatch):
        monkeypatch.setattr(lens, "_lens_bg_tasks", set())
        persist = AsyncMock()
        with (
            patch("src.config.settings.get_settings", return_value=SimpleNamespace(agent_lens_enabled=True)),
            patch.object(lens, "_persist_tool_call", persist),
        ):
            lens._fire_persist_tool_call(**self._kwargs())
            tasks = list(lens._lens_bg_tasks)
            assert len(tasks) == 1
            await asyncio.gather(*tasks)
        data = persist.call_args.args[0]
        assert data["tool_name"] == "search"
        assert data["tool_result"] == {"value": "found"}
        assert data["duration_ms"] == 12
        await asyncio.sleep(0)
        assert not lens._lens_bg_tasks

    def test_scheduling_errors_are_swallowed(self):
        # No running event loop: asyncio.create_task raises, which must never reach the caller.
        persist = MagicMock(return_value=None)
        with (
            patch("src.config.settings.get_settings", return_value=SimpleNamespace(agent_lens_enabled=True)),
            patch.object(lens, "_persist_tool_call", persist),
        ):
            assert lens._fire_persist_tool_call(**self._kwargs()) is None
        persist.assert_called_once()


class TestParseRange:
    @pytest.mark.parametrize(
        ("value", "delta"),
        [
            ("24h", timedelta(hours=24)),
            ("7d", timedelta(days=7)),
            ("30d", timedelta(days=30)),
            ("90d", timedelta(days=90)),
            ("garbage", timedelta(days=7)),
        ],
    )
    def test_ranges(self, value, delta):
        start, end = lens._parse_range(value)
        assert end - start == delta
        assert end.tzinfo is UTC


class TestOverview:
    async def test_session_stats(self):
        db = _db(_res(scalar=4), _res(scalar=1.2345))
        assert await lens._query_session_stats(db, TENANT_ID, AGENT_ID, START, END) == {
            "total_sessions": 4,
            "avg_latency_ms": 1234,
        }
        assert db.execute.await_count == 2

    async def test_session_stats_empty(self):
        db = _db(_res(scalar=None), _res(scalar=None))
        assert await lens._query_session_stats(db, TENANT_ID, AGENT_ID, START, END) == {
            "total_sessions": 0,
            "avg_latency_ms": 0,
        }

    async def test_tool_stats(self):
        db = _db(_res(one=SimpleNamespace(total=10, failed=2, avg_duration=153.7)))
        assert await lens._query_tool_stats(db, TENANT_ID, AGENT_ID, START, END) == {
            "total_tool_calls": 10,
            "failed_tool_calls": 2,
            "avg_tool_duration_ms": 153,
            "failure_rate": 0.2,
        }

    async def test_tool_stats_empty(self):
        db = _db(_res(one=SimpleNamespace(total=0, failed=None, avg_duration=None)))
        stats = await lens._query_tool_stats(db, TENANT_ID, AGENT_ID, START, END)
        assert stats == {"total_tool_calls": 0, "failed_tool_calls": 0, "avg_tool_duration_ms": 0, "failure_rate": 0.0}

    async def test_get_overview_combines_sources(self):
        db = MagicMock()
        tool_stats = {"total_tool_calls": 8, "failed_tool_calls": 1, "avg_tool_duration_ms": 40, "failure_rate": 0.125}
        with (
            patch.object(
                lens, "_query_session_stats", AsyncMock(return_value={"total_sessions": 4, "avg_latency_ms": 900})
            ),
            patch.object(lens, "_query_tool_stats", AsyncMock(return_value=tool_stats)),
            patch(
                "src.services.billing.llm_cost_service.get_cost_summary", AsyncMock(return_value=COST_SUMMARY)
            ) as cost,
        ):
            overview = await lens.get_overview(db, TENANT_ID, AGENT_ID, START, END)
        cost.assert_awaited_once_with(db, TENANT_ID, START, END, agent_id=AGENT_ID)
        assert overview == {
            "total_sessions": 4,
            "total_requests": 12,
            "total_tokens": 1500,
            "input_tokens": 1000,
            "output_tokens": 500,
            "avg_latency_ms": 900,
            "total_cost_usd": 0.123457,
            "avg_cost_per_session": 0.030864,
            "failure_rate": 0.125,
            "total_tool_calls": 8,
            "failed_tool_calls": 1,
            "avg_tool_duration_ms": 40,
            "period_start": START.isoformat(),
            "period_end": END.isoformat(),
        }

    async def test_get_overview_without_sessions(self):
        tool_stats = {"total_tool_calls": 0, "failed_tool_calls": 0, "avg_tool_duration_ms": 0, "failure_rate": 0.0}
        with (
            patch.object(
                lens, "_query_session_stats", AsyncMock(return_value={"total_sessions": 0, "avg_latency_ms": 0})
            ),
            patch.object(lens, "_query_tool_stats", AsyncMock(return_value=tool_stats)),
            patch("src.services.billing.llm_cost_service.get_cost_summary", AsyncMock(return_value=COST_SUMMARY)),
        ):
            overview = await lens.get_overview(MagicMock(), TENANT_ID, AGENT_ID, START, END)
        assert overview["avg_cost_per_session"] == 0.0


class TestSessions:
    async def test_paginated_sessions(self):
        conv_id = uuid.uuid4()
        rows = [
            SimpleNamespace(
                id=conv_id,
                name="Chat 1",
                status="ACTIVE",
                model_name="gpt-4",
                total_tokens=1234,
                cost_usd=0.5,
                message_count=6,
                created_at=START,
            ),
            SimpleNamespace(
                id=uuid.uuid4(),
                name=None,
                status="ACTIVE",
                model_name=None,
                total_tokens=None,
                cost_usd=None,
                message_count=None,
                created_at=None,
            ),
        ]
        db = _db(_res(scalar=41), _res(rows=rows))
        result = await lens.get_sessions(db, TENANT_ID, AGENT_ID, START, END, page=2, page_size=20)
        assert result["total"] == 41
        assert result["page"] == 2
        assert result["page_size"] == 20
        assert result["total_pages"] == 3
        assert result["sessions"][0] == {
            "id": str(conv_id),
            "name": "Chat 1",
            "status": "ACTIVE",
            "model_name": "gpt-4",
            "total_tokens": 1234,
            "cost_usd": 0.5,
            "message_count": 6,
            "created_at": START.isoformat(),
        }
        assert result["sessions"][1]["total_tokens"] == 0
        assert result["sessions"][1]["cost_usd"] == 0.0
        assert result["sessions"][1]["created_at"] is None
        rows_query = db.execute.await_args_list[1].args[0]
        assert rows_query._limit_clause.value == 20
        assert rows_query._offset_clause.value == 20

    async def test_page_and_page_size_are_clamped(self):
        db = _db(_res(scalar=None), _res(rows=[]))
        result = await lens.get_sessions(db, TENANT_ID, AGENT_ID, START, END, page=0, page_size=1000)
        assert result == {"sessions": [], "total": 0, "page": 1, "page_size": 100, "total_pages": 1}
        rows_query = db.execute.await_args_list[1].args[0]
        assert rows_query._limit_clause.value == 100
        assert rows_query._offset_clause.value == 0


class TestSessionDetail:
    async def test_unknown_conversation(self):
        db = _db(_res(scalar_one_or_none=None))
        assert await lens.get_session_detail(db, TENANT_ID, AGENT_ID, uuid.uuid4()) == {}
        assert db.execute.await_count == 1

    async def test_merged_timeline(self):
        conv_id = uuid.uuid4()
        conv = SimpleNamespace(name="Chat", status="ACTIVE", created_at=START)
        user_msg = SimpleNamespace(
            id=uuid.uuid4(),
            created_at=START + timedelta(seconds=1),
            role="USER",
            content="hi",
            token_count=1,
            message_metadata=None,
            status="COMPLETED",
            error=None,
        )
        assistant_msg = SimpleNamespace(
            id=uuid.uuid4(),
            created_at=START + timedelta(seconds=5),
            role="ASSISTANT",
            content="hello",
            token_count=2,
            message_metadata={"timing": {"total_time": 1.5}, "usage": {"input_tokens": 10, "output_tokens": 20}},
            status="COMPLETED",
            error=None,
        )
        ok_tool = SimpleNamespace(
            id=uuid.uuid4(),
            created_at=START + timedelta(seconds=3),
            tool_name="search",
            tool_args={"q": "x"},
            tool_result={"value": 1},
            success=True,
            duration_ms=40,
            retry_count=0,
            error_message=None,
        )
        failed_tool = SimpleNamespace(
            id=uuid.uuid4(),
            created_at=None,
            tool_name="fetch",
            tool_args=None,
            tool_result=None,
            success=False,
            duration_ms=None,
            retry_count=2,
            error_message="timeout",
        )
        db = _db(
            _res(scalar_one_or_none=conv),
            _res(scalars=[user_msg, assistant_msg]),
            _res(scalars=[ok_tool, failed_tool]),
            _res(one=SimpleNamespace(input_tokens=10, output_tokens=20, cost_usd=0.02)),
        )

        detail = await lens.get_session_detail(db, TENANT_ID, AGENT_ID, conv_id)

        assert detail["conversation_id"] == str(conv_id)
        assert detail["name"] == "Chat"
        assert detail["created_at"] == START.isoformat()
        assert detail["message_count"] == 2
        assert detail["total_tokens"] == 30
        assert detail["input_tokens"] == 10
        assert detail["output_tokens"] == 20
        assert detail["total_cost_usd"] == 0.02
        assert detail["total_tool_calls"] == 2
        assert detail["failed_tool_calls"] == 1
        # events without a timestamp sort first, the rest chronologically
        order = [(e["event_type"], e.get("tool_name") or e.get("role")) for e in detail["timeline"]]
        assert order == [("tool_call", "fetch"), ("message", "USER"), ("tool_call", "search"), ("message", "ASSISTANT")]
        assistant_event = detail["timeline"][-1]
        assert assistant_event["latency_ms"] == 1500
        assert assistant_event["input_tokens"] == 10
        assert assistant_event["output_tokens"] == 20
        user_event = detail["timeline"][1]
        assert user_event["latency_ms"] is None
        assert user_event["input_tokens"] is None

    async def test_empty_session(self):
        conv = SimpleNamespace(name=None, status="ACTIVE", created_at=None)
        db = _db(
            _res(scalar_one_or_none=conv),
            _res(scalars=[]),
            _res(scalars=[]),
            _res(one=SimpleNamespace(input_tokens=None, output_tokens=None, cost_usd=None)),
        )
        detail = await lens.get_session_detail(db, TENANT_ID, AGENT_ID, uuid.uuid4())
        assert detail["timeline"] == []
        assert detail["created_at"] is None
        assert detail["total_tokens"] == 0
        assert detail["total_cost_usd"] == 0.0


class TestDistributions:
    async def test_token_distribution(self):
        rows = [
            SimpleNamespace(model_name="gpt-4", tokens=900, cost_usd=0.09, calls=3),
            SimpleNamespace(model_name="haiku", tokens=None, cost_usd=None, calls=None),
        ]
        db = _db(_res(rows=rows))
        with patch("src.services.billing.llm_cost_service.get_cost_summary", AsyncMock(return_value=COST_SUMMARY)):
            result = await lens.get_token_distribution(db, TENANT_ID, AGENT_ID, START, END)
        assert result == {
            "by_model": [
                {"model_name": "gpt-4", "tokens": 900, "cost_usd": 0.09, "calls": 3},
                {"model_name": "haiku", "tokens": 0, "cost_usd": 0.0, "calls": 0},
            ],
            "prompt_vs_completion": {"input_tokens": 1000, "output_tokens": 500},
        }

    async def test_tool_analytics(self):
        rows = [
            SimpleNamespace(
                tool_name="search",
                total_calls=8,
                success_count=6,
                failure_count=2,
                avg_duration_ms=120.6,
                max_duration_ms=900,
                total_retries=3,
            ),
            SimpleNamespace(
                tool_name="noop",
                total_calls=0,
                success_count=None,
                failure_count=None,
                avg_duration_ms=None,
                max_duration_ms=None,
                total_retries=None,
            ),
        ]
        db = _db(_res(rows=rows))
        result = await lens.get_tool_analytics(db, TENANT_ID, AGENT_ID, START, END)
        assert result["total_calls"] == 8
        assert result["total_failures"] == 2
        assert result["overall_success_rate"] == 0.75
        assert result["tools"][0] == {
            "tool_name": "search",
            "total_calls": 8,
            "success_count": 6,
            "failure_count": 2,
            "success_rate": 0.75,
            "avg_duration_ms": 120,
            "max_duration_ms": 900,
            "total_retries": 3,
        }
        assert result["tools"][1]["success_rate"] == 1.0

    async def test_tool_analytics_without_calls(self):
        result = await lens.get_tool_analytics(_db(_res(rows=[])), TENANT_ID, AGENT_ID, START, END)
        assert result == {"tools": [], "total_calls": 0, "total_failures": 0, "overall_success_rate": 1.0}


def _alert(**kw):
    defaults = {
        "id": uuid.uuid4(),
        "agent_id": AGENT_ID,
        "name": "High failure rate",
        "metric": "failure_rate",
        "condition": "gt",
        "threshold": 5,
        "window_minutes": 15,
        "notify_method": "email",
        "notify_config": {"to": "ops@example.com"},
        "is_active": True,
        "last_triggered_at": None,
        "created_at": START,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


class TestAlerts:
    def test_alert_to_dict(self):
        alert = _alert(last_triggered_at=END)
        data = lens._alert_to_dict(alert)
        assert data["id"] == str(alert.id)
        assert data["agent_id"] == str(AGENT_ID)
        assert data["threshold"] == 5.0
        assert isinstance(data["threshold"], float)
        assert data["last_triggered_at"] == END.isoformat()
        assert data["created_at"] == START.isoformat()
        assert lens._alert_to_dict(_alert(created_at=None))["created_at"] is None

    async def test_get_alerts(self):
        alerts = [_alert(name="a"), _alert(name="b")]
        db = _db(_res(scalars=alerts))
        result = await lens.get_alerts(db, TENANT_ID, AGENT_ID)
        assert [a["name"] for a in result] == ["a", "b"]

    async def test_create_alert(self):
        db = _db()
        data = {"name": "Slow", "metric": "latency", "condition": "gt", "threshold": 2000, "window_minutes": 5}
        result = await lens.create_alert(db, TENANT_ID, AGENT_ID, data)
        created = db.add.call_args.args[0]
        assert created.tenant_id == TENANT_ID
        assert created.agent_id == AGENT_ID
        assert created.name == "Slow"
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(created)
        assert result["name"] == "Slow"
        assert result["threshold"] == 2000.0

    async def test_update_alert(self):
        alert = _alert()
        db = _db(_res(scalar_one_or_none=alert))
        result = await lens.update_alert(db, TENANT_ID, alert.id, {"threshold": 9, "is_active": False})
        assert alert.threshold == 9
        assert alert.is_active is False
        assert result["threshold"] == 9.0
        db.commit.assert_awaited_once()

    async def test_update_missing_alert(self):
        db = _db(_res(scalar_one_or_none=None))
        assert await lens.update_alert(db, TENANT_ID, uuid.uuid4(), {"threshold": 9}) is None
        db.commit.assert_not_awaited()

    async def test_delete_alert(self):
        alert = _alert()
        db = _db(_res(scalar_one_or_none=alert))
        assert await lens.delete_alert(db, TENANT_ID, alert.id) is True
        db.delete.assert_awaited_once_with(alert)
        db.commit.assert_awaited_once()

    async def test_delete_missing_alert(self):
        db = _db(_res(scalar_one_or_none=None))
        assert await lens.delete_alert(db, TENANT_ID, uuid.uuid4()) is False
        db.delete.assert_not_awaited()
