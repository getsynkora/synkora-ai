"""Additional unit tests for llm_cost_service: pricing fallbacks, persistence, and analytics queries."""

import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.models.llm_token_usage import LLMTokenUsage
from src.services.billing import llm_cost_service as mod

ROUTER = "src.services.agents.routing.model_router"
COMPARISON = "src.services.agents.llm_provider_comparison_data"
START = datetime(2025, 1, 1, tzinfo=UTC)
END = datetime(2025, 2, 1, tzinfo=UTC)


class TestResolvePricingFallbacks:
    def test_override_with_input_rate_only(self):
        assert mod._resolve_pricing("anything", {"cost_per_1k_input": "0.5"}) == (0.5, None)

    def test_router_tables_unavailable(self, monkeypatch):
        monkeypatch.setitem(sys.modules, ROUTER, None)
        assert mod._resolve_pricing("gpt-4o", None) == (None, None)

    def test_comparison_data_unavailable_still_uses_builtins(self, monkeypatch):
        monkeypatch.setitem(sys.modules, COMPARISON, None)
        with (
            patch(f"{ROUTER}._BUILTIN_COSTS", {"my-model": 0.002}),
            patch(f"{ROUTER}._BUILTIN_OUTPUT_COSTS", {"my-model": 0.006}),
        ):
            assert mod._resolve_pricing("my-model-20250101", None) == (0.002, 0.006)

    def test_preset_pricing_used_when_no_builtin(self):
        presets = {"Acme-LLM": {"cost_input_per_1m": 2.0, "cost_output_per_1m": 8.0}}
        with patch(f"{ROUTER}._BUILTIN_COSTS", {}), patch(f"{COMPARISON}.MODEL_COMPARISON_DATA", presets):
            assert mod._resolve_pricing("acme-llm-large", None) == (0.002, 0.008)

    def test_builtin_input_with_preset_output_fallback(self):
        presets = {"my-model": {"cost_input_per_1m": 9.0, "cost_output_per_1m": 8.0}}
        with (
            patch(f"{ROUTER}._BUILTIN_COSTS", {"my-model": 0.001}),
            patch(f"{ROUTER}._BUILTIN_OUTPUT_COSTS", {}),
            patch(f"{COMPARISON}.MODEL_COMPARISON_DATA", presets),
        ):
            assert mod._resolve_pricing("my-model", None) == (0.001, 0.008)

    def test_preset_without_prices_is_unknown(self):
        presets = {"free-model": {"cost_input_per_1m": 0, "cost_output_per_1m": None}}
        with patch(f"{ROUTER}._BUILTIN_COSTS", {}), patch(f"{COMPARISON}.MODEL_COMPARISON_DATA", presets):
            assert mod._resolve_pricing("free-model", None) == (None, None)


def _session_factory(session):
    return patch("src.core.database.get_async_session_factory", return_value=MagicMock(return_value=session))


def _session():
    session = MagicMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.close = AsyncMock()
    return session


PAYLOAD = {
    "tenant_id": uuid4(),
    "provider": "openai",
    "model_name": "gpt-4o",
    "input_tokens": 10,
    "output_tokens": 5,
}


class TestPersistLlmUsage:
    async def test_writes_row_and_closes_session(self):
        session = _session()
        with _session_factory(session):
            await mod._persist_llm_usage(dict(PAYLOAD))

        row = session.add.call_args.args[0]
        assert isinstance(row, LLMTokenUsage)
        assert (row.provider, row.model_name, row.input_tokens, row.output_tokens) == ("openai", "gpt-4o", 10, 5)
        session.commit.assert_awaited_once()
        session.rollback.assert_not_awaited()
        session.close.assert_awaited_once()

    async def test_commit_failure_rolls_back_and_closes(self):
        session = _session()
        session.commit.side_effect = RuntimeError("db down")
        with _session_factory(session):
            await mod._persist_llm_usage(dict(PAYLOAD))

        session.rollback.assert_awaited_once()
        session.close.assert_awaited_once()

    async def test_rollback_and_close_failures_are_swallowed(self):
        session = _session()
        session.commit.side_effect = RuntimeError("db down")
        session.rollback.side_effect = RuntimeError("still down")
        session.close.side_effect = RuntimeError("really down")
        with _session_factory(session):
            assert await mod._persist_llm_usage(dict(PAYLOAD)) is None

        session.rollback.assert_awaited_once()
        session.close.assert_awaited_once()


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    return session


class TestCostSummary:
    async def test_aggregates_and_filters_by_agent(self, db):
        db.execute.return_value.one.return_value = SimpleNamespace(
            total_input_tokens=100,
            total_output_tokens=40,
            total_cache_read_tokens=None,
            total_cache_creation_tokens=7,
            total_cached_input_tokens=None,
            total_cost_usd=1.25,
            total_calls=3,
        )
        agent_id = uuid4()

        summary = await mod.get_cost_summary(db, uuid4(), START, END, agent_id=agent_id)

        assert summary == {
            "total_input_tokens": 100,
            "total_output_tokens": 40,
            "total_cache_read_tokens": 0,
            "total_cache_creation_tokens": 7,
            "total_cached_input_tokens": 0,
            "total_cost_usd": 1.25,
            "total_calls": 3,
            "period_start": START.isoformat(),
            "period_end": END.isoformat(),
        }
        query = db.execute.await_args.args[0]
        assert "llm_token_usages.agent_id" in str(query.whereclause)

    async def test_without_agent_filter_and_empty_period(self, db):
        db.execute.return_value.one.return_value = SimpleNamespace(
            total_input_tokens=None,
            total_output_tokens=None,
            total_cache_read_tokens=None,
            total_cache_creation_tokens=None,
            total_cached_input_tokens=None,
            total_cost_usd=None,
            total_calls=None,
        )

        summary = await mod.get_cost_summary(db, uuid4(), START, END)

        assert summary["total_cost_usd"] == 0.0
        assert summary["total_calls"] == 0
        assert "agent_id" not in str(db.execute.await_args.args[0].whereclause)


class TestCostByModel:
    async def test_rows_are_normalised(self, db):
        db.execute.return_value.all.return_value = [
            SimpleNamespace(
                provider="openai", model_name="gpt-4o", input_tokens=10, output_tokens=5, cost_usd=0.5, calls=2
            ),
            SimpleNamespace(
                provider="x", model_name="unknown", input_tokens=None, output_tokens=None, cost_usd=None, calls=None
            ),
        ]

        assert await mod.get_cost_by_model(db, uuid4(), START, END) == [
            {
                "provider": "openai",
                "model_name": "gpt-4o",
                "input_tokens": 10,
                "output_tokens": 5,
                "cost_usd": 0.5,
                "calls": 2,
            },
            {
                "provider": "x",
                "model_name": "unknown",
                "input_tokens": 0,
                "output_tokens": 0,
                "cost_usd": 0.0,
                "calls": 0,
            },
        ]


class TestSavingsEstimate:
    async def test_summary(self, db):
        db.execute.return_value.one.return_value = SimpleNamespace(
            actual_cost=2.5, total_calls=9, total_cached_tokens=300, response_cache_hits=4, batch_calls=None
        )

        assert await mod.get_savings_estimate(db, uuid4(), START, END) == {
            "actual_cost_usd": 2.5,
            "total_cached_tokens": 300,
            "response_cache_hits": 4,
            "batch_calls": 0,
            "total_calls": 9,
        }
