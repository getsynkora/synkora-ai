"""Unit tests for eval feedback_service and outcome_service (Elasticsearch + Langfuse mocked)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.config.settings import settings
from src.services.eval import feedback_service, outcome_service

LANGFUSE = "src.services.observability.langfuse_service.langfuse_service"


async def _drain(tasks: set) -> None:
    pending = list(tasks)
    if pending:
        await asyncio.gather(*pending)


@pytest.fixture
def feedback_es(monkeypatch):
    client = AsyncMock()
    monkeypatch.setattr(feedback_service, "_get_es_client", AsyncMock(return_value=client))
    return client


@pytest.fixture
def outcome_es(monkeypatch):
    client = AsyncMock()
    monkeypatch.setattr(outcome_service, "_get_es_client", AsyncMock(return_value=client))
    return client


@pytest.mark.parametrize(("module", "timeout"), [(feedback_service, 5), (outcome_service, 5)])
class TestGetEsClient:
    async def test_creates_and_caches_client(self, monkeypatch, module, timeout):
        monkeypatch.setattr(module, "_es_client", None)
        with patch("elasticsearch.AsyncElasticsearch") as es_cls:
            first = await module._get_es_client()
            second = await module._get_es_client()

        assert first is es_cls.return_value
        assert second is first
        es_cls.assert_called_once()
        assert es_cls.call_args.kwargs["request_timeout"] == timeout

    async def test_returns_existing_client(self, monkeypatch, module, timeout):
        sentinel = object()
        monkeypatch.setattr(module, "_es_client", sentinel)
        assert await module._get_es_client() is sentinel


class TestFeedback:
    async def test_index_feedback_uses_composite_doc_id(self, feedback_es):
        event = {"tenant_id": "t", "agent_id": "a", "message_id": "m", "rating": 1}
        await feedback_service._index_feedback(event)
        feedback_es.index.assert_awaited_once_with(index=settings.agent_feedback_index, id="t:a:m", document=event)

    async def test_index_feedback_swallows_es_errors(self, feedback_es):
        feedback_es.index.side_effect = RuntimeError("es down")
        with patch.object(feedback_service.logger, "warning") as warn:
            await feedback_service._index_feedback({"tenant_id": "t", "agent_id": "a", "message_id": "m"})
        warn.assert_called_once()

    async def test_fire_event_schedules_background_index(self, feedback_es):
        event = {"tenant_id": "t", "agent_id": "a", "message_id": "m"}
        feedback_service._fire_feedback_event(event)
        await _drain(feedback_service._feedback_bg_tasks)
        feedback_es.index.assert_awaited_once()
        await asyncio.sleep(0)
        assert not feedback_service._feedback_bg_tasks

    def test_fire_event_never_raises_when_scheduling_fails(self, monkeypatch):
        monkeypatch.setattr(feedback_service, "_index_feedback", MagicMock(return_value=None))
        monkeypatch.setattr(feedback_service.asyncio, "create_task", MagicMock(side_effect=RuntimeError("no loop")))
        with patch.object(feedback_service.logger, "warning") as warn:
            feedback_service._fire_feedback_event({"message_id": "m"})
        warn.assert_called_once()

    @pytest.mark.parametrize(("rating", "expected"), [(1, 1.0), (-1, 0.0)])
    def test_record_feedback_scores_langfuse_trace(self, monkeypatch, rating, expected):
        fired = MagicMock()
        monkeypatch.setattr(feedback_service, "_fire_feedback_event", fired)
        agent_id, tenant_id = uuid4(), uuid4()

        with patch(LANGFUSE) as langfuse:
            feedback_service.record_feedback(
                message_id="m1",
                agent_id=agent_id,
                tenant_id=tenant_id,
                channel="slack",
                rating=rating,
                comment="nice",
                trace_id="trace-1",
            )

        event = fired.call_args.args[0]
        assert event["message_id"] == "m1"
        assert event["agent_id"] == str(agent_id)
        assert event["tenant_id"] == str(tenant_id)
        assert event["channel"] == "slack"
        assert event["rating"] == rating
        assert event["trace_id"] == "trace-1"
        langfuse.score_generation.assert_called_once_with(
            trace_id="trace-1", name="user_feedback", value=expected, comment="nice"
        )

    def test_record_feedback_without_trace_skips_langfuse(self, monkeypatch):
        fired = MagicMock()
        monkeypatch.setattr(feedback_service, "_fire_feedback_event", fired)
        with patch(LANGFUSE) as langfuse:
            feedback_service.record_feedback(
                message_id="m1", agent_id=uuid4(), tenant_id=uuid4(), channel="widget", rating=1
            )
        fired.assert_called_once()
        langfuse.score_generation.assert_not_called()

    def test_record_feedback_tolerates_langfuse_failure(self, monkeypatch):
        fired = MagicMock()
        monkeypatch.setattr(feedback_service, "_fire_feedback_event", fired)
        with patch(LANGFUSE) as langfuse, patch.object(feedback_service.logger, "warning") as warn:
            langfuse.score_generation.side_effect = RuntimeError("langfuse down")
            feedback_service.record_feedback(
                message_id="m1", agent_id=uuid4(), tenant_id=uuid4(), channel="widget", rating=1, trace_id="t"
            )
        fired.assert_called_once()
        warn.assert_called_once()


class TestOutcomeIndexing:
    async def test_index_outcome_uses_conversation_doc_id(self, outcome_es):
        event = {"tenant_id": "t", "agent_id": "a", "conversation_id": "c"}
        await outcome_service._index_outcome(event)
        outcome_es.index.assert_awaited_once_with(index=settings.agent_outcomes_index, id="t:a:c", document=event)

    async def test_index_outcome_swallows_es_errors(self, outcome_es):
        outcome_es.index.side_effect = RuntimeError("es down")
        with patch.object(outcome_service.logger, "warning") as warn:
            await outcome_service._index_outcome({"tenant_id": "t", "agent_id": "a", "conversation_id": "c"})
        warn.assert_called_once()

    async def test_fire_event_schedules_background_index(self, outcome_es):
        outcome_service._fire_outcome_event({"tenant_id": "t", "agent_id": "a", "conversation_id": "c"})
        await _drain(outcome_service._outcome_bg_tasks)
        outcome_es.index.assert_awaited_once()

    def test_fire_event_never_raises_when_scheduling_fails(self, monkeypatch):
        monkeypatch.setattr(outcome_service, "_index_outcome", MagicMock(return_value=None))
        monkeypatch.setattr(outcome_service.asyncio, "create_task", MagicMock(side_effect=RuntimeError("no loop")))
        with patch.object(outcome_service.logger, "warning") as warn:
            outcome_service._fire_outcome_event({"conversation_id": "c"})
        warn.assert_called_once()


class TestScoreConversation:
    def test_no_events_is_unknown(self):
        outcome, signals = outcome_service._score_conversation([])
        assert outcome == "unknown"
        assert signals == {
            "user_message_count": 0,
            "tool_call_count": 0,
            "failed_tool_count": 0,
            "tool_error_rate": 0.0,
            "llm_call_count": 0,
            "re_ask_count": 0,
        }

    def test_majority_tool_failures_is_failure(self):
        events = [
            {"event_type": "tool_call", "success": False},
            {"event_type": "tool_call", "success": False},
            {"event_type": "tool_call", "success": True},
        ]
        outcome, signals = outcome_service._score_conversation(events)
        assert outcome == "failure"
        assert signals["failed_tool_count"] == 2
        assert signals["tool_error_rate"] == 0.667

    def test_repeated_short_follow_ups_is_partial(self):
        events = [
            {"event_type": "user_message", "content": "x" * 100},
            {"event_type": "user_message", "content": "again?"},
            {"event_type": "user_message", "content": "still wrong"},
        ]
        outcome, signals = outcome_service._score_conversation(events)
        assert outcome == "partial"
        assert signals["re_ask_count"] == 2

    def test_some_tool_errors_is_partial(self):
        events = [
            {"event_type": "tool_call", "success": False},
            {"event_type": "tool_call"},
            {"event_type": "tool_call"},
        ]
        assert outcome_service._score_conversation(events)[0] == "partial"

    def test_clean_conversation_is_success(self):
        events = [
            {"event_type": "user_message", "content": "hello"},
            {"event_type": "llm_call"},
            {"event_type": "tool_call", "success": True},
        ]
        outcome, signals = outcome_service._score_conversation(events)
        assert outcome == "success"
        assert signals["llm_call_count"] == 1


class TestScoreLangfuse:
    @pytest.mark.parametrize(
        ("outcome", "value"), [("success", 1.0), ("partial", 0.5), ("failure", 0.0), ("unknown", 0.5), ("odd", 0.5)]
    )
    def test_maps_outcome_to_score(self, outcome, value):
        with patch(LANGFUSE) as langfuse:
            outcome_service._score_langfuse("trace-1", outcome)
        langfuse.score_generation.assert_called_once_with(
            trace_id="trace-1", name="session_outcome", value=value, comment=outcome
        )

    def test_tolerates_langfuse_failure(self):
        with patch(LANGFUSE) as langfuse, patch.object(outcome_service.logger, "warning") as warn:
            langfuse.score_generation.side_effect = RuntimeError("down")
            outcome_service._score_langfuse("trace-1", "success")
        warn.assert_called_once()


class TestInferOutcome:
    async def test_scores_events_and_fires_implicit_outcome(self, outcome_es, monkeypatch):
        fired = MagicMock()
        score = MagicMock()
        monkeypatch.setattr(outcome_service, "_fire_outcome_event", fired)
        monkeypatch.setattr(outcome_service, "_score_langfuse", score)
        outcome_es.search.return_value = {
            "hits": {"hits": [{"_source": {"event_type": "user_message", "content": "hi"}}]}
        }
        tenant_id, agent_id, conversation_id = uuid4(), uuid4(), uuid4()

        await outcome_service.infer_outcome(
            tenant_id=tenant_id, agent_id=agent_id, conversation_id=conversation_id, trace_id="trace-1"
        )

        search = outcome_es.search.call_args.kwargs
        assert search["index"] == settings.agent_trace_index
        assert {"term": {"conversation_id.keyword": str(conversation_id)}} in search["body"]["query"]["bool"]["filter"]
        event = fired.call_args.args[0]
        assert event["outcome"] == "success"
        assert event["source"] == "implicit"
        assert event["conversation_id"] == str(conversation_id)
        assert event["implicit_signals"]["user_message_count"] == 1
        score.assert_called_once_with("trace-1", "success")

    async def test_without_trace_id_skips_langfuse(self, outcome_es, monkeypatch):
        fired = MagicMock()
        score = MagicMock()
        monkeypatch.setattr(outcome_service, "_fire_outcome_event", fired)
        monkeypatch.setattr(outcome_service, "_score_langfuse", score)
        outcome_es.search.return_value = {"hits": {"hits": []}}

        await outcome_service.infer_outcome(tenant_id=uuid4(), agent_id=uuid4(), conversation_id=uuid4())

        assert fired.call_args.args[0]["outcome"] == "unknown"
        score.assert_not_called()

    async def test_es_failure_is_swallowed(self, outcome_es, monkeypatch):
        fired = MagicMock()
        monkeypatch.setattr(outcome_service, "_fire_outcome_event", fired)
        outcome_es.search.side_effect = RuntimeError("es down")

        with patch.object(outcome_service.logger, "warning") as warn:
            await outcome_service.infer_outcome(tenant_id=uuid4(), agent_id=uuid4(), conversation_id=uuid4())

        fired.assert_not_called()
        warn.assert_called_once()


class TestRecordExplicitOutcome:
    @pytest.mark.parametrize(("helpful", "outcome"), [(True, "success"), (False, "failure")])
    def test_fires_event_and_scores_trace(self, monkeypatch, helpful, outcome):
        fired = MagicMock()
        score = MagicMock()
        monkeypatch.setattr(outcome_service, "_fire_outcome_event", fired)
        monkeypatch.setattr(outcome_service, "_score_langfuse", score)
        conversation_id = uuid4()

        outcome_service.record_explicit_outcome(
            conversation_id=conversation_id, agent_id=uuid4(), tenant_id=uuid4(), helpful=helpful, trace_id="tr"
        )

        event = fired.call_args.args[0]
        assert event["outcome"] == outcome
        assert event["source"] == "explicit"
        assert event["explicit_rating"] is helpful
        assert event["conversation_id"] == str(conversation_id)
        score.assert_called_once_with("tr", outcome)

    def test_without_trace_skips_langfuse(self, monkeypatch):
        fired = MagicMock()
        score = MagicMock()
        monkeypatch.setattr(outcome_service, "_fire_outcome_event", fired)
        monkeypatch.setattr(outcome_service, "_score_langfuse", score)

        outcome_service.record_explicit_outcome(
            conversation_id=uuid4(), agent_id=uuid4(), tenant_id=uuid4(), helpful=True
        )

        fired.assert_called_once()
        score.assert_not_called()
