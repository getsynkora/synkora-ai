"""Unit tests for src/services/agents/agent_trace_service.py (Elasticsearch and DB fully mocked)."""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from src.services.agents import agent_trace_service as mod

TENANT_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()
CONV_ID = uuid.uuid4()
MSG_ID = uuid.uuid4()
START = datetime(2026, 1, 1, tzinfo=UTC)
END = datetime(2026, 1, 8, tzinfo=UTC)
INDEX = "agent-trace-test"


def _settings(enabled=True):
    return SimpleNamespace(
        agent_trace_enabled=enabled,
        agent_trace_index=INDEX,
        elasticsearch_url="http://es:9200",
        elasticsearch_username="elastic",
        elasticsearch_password="pw",
    )


@pytest.fixture
def settings():
    fake = _settings()
    with patch("src.config.settings.settings", fake):
        yield fake


@pytest.fixture
def fired(settings):
    events = []
    with patch.object(mod, "_fire_index_event", side_effect=events.append):
        yield events


@pytest.fixture
def es(settings):
    client = MagicMock()
    client.search = AsyncMock()
    client.index = AsyncMock()
    with patch.object(mod, "_get_es_client", AsyncMock(return_value=client)):
        yield client


def _v(value):
    return {"value": value}


class TestClientAndPlumbing:
    async def test_get_es_client_is_created_once(self, settings, monkeypatch):
        monkeypatch.setattr(mod, "_es_client", None)
        with (
            patch("elasticsearch.AsyncElasticsearch") as es_cls,
            patch.object(mod, "elasticsearch_tls_options", return_value={"verify_certs": False}),
        ):
            first = await mod._get_es_client()
            second = await mod._get_es_client()
        assert first is es_cls.return_value
        assert second is first
        es_cls.assert_called_once_with(
            ["http://es:9200"], basic_auth=("elastic", "pw"), verify_certs=False, request_timeout=5
        )

    def test_reset_trace_client(self, monkeypatch):
        monkeypatch.setattr(mod, "_es_client", object())
        mod.reset_trace_client()
        assert mod._es_client is None

    async def test_index_event_writes_document(self, es):
        await mod._index_event({"event_type": "user_message"})
        es.index.assert_awaited_once_with(index=INDEX, document={"event_type": "user_message"})

    async def test_index_event_swallows_errors(self, es):
        es.index.side_effect = ConnectionError("down")
        assert await mod._index_event({"event_type": "user_message"}) is None
        es.index.assert_awaited_once()

    async def test_fire_index_event_and_flush(self, monkeypatch):
        monkeypatch.setattr(mod, "_trace_bg_tasks", set())
        index = AsyncMock()
        with patch.object(mod, "_index_event", index):
            mod._fire_index_event({"a": 1})
            assert len(mod._trace_bg_tasks) == 1
            await mod.flush_trace_tasks()
        index.assert_awaited_once_with({"a": 1})
        await asyncio.sleep(0)
        assert not mod._trace_bg_tasks

    async def test_flush_without_pending_tasks(self, monkeypatch):
        monkeypatch.setattr(mod, "_trace_bg_tasks", set())
        assert not mod._trace_bg_tasks
        assert await mod.flush_trace_tasks() is None

    def test_fire_index_event_without_loop_never_raises(self):
        index = MagicMock(return_value=None)
        with patch.object(mod, "_index_event", index):
            assert mod._fire_index_event({"a": 1}) is None
        index.assert_called_once_with({"a": 1})

    async def test_safe_search_generic_failure_is_503(self):
        client = MagicMock()
        client.search = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(HTTPException) as exc:
            await mod._safe_es_search(client, INDEX, {"size": 0})
        assert exc.value.status_code == 503

    async def test_safe_search_returns_response(self):
        client = MagicMock()
        client.search = AsyncMock(return_value={"hits": {"hits": []}})
        assert await mod._safe_es_search(client, INDEX, {"size": 0}) == {"hits": {"hits": []}}
        client.search.assert_awaited_once_with(index=INDEX, body={"size": 0})


class TestTruncateToPreview:
    def test_none(self):
        assert mod._truncate_to_preview(None) is None

    def test_short_value(self):
        assert mod._truncate_to_preview({"a": 1}) == '{"a": 1}'

    def test_long_value_is_truncated(self):
        preview = json.loads(mod._truncate_to_preview("x" * 2000))
        assert preview["_truncated"] is True
        assert len(preview["preview"]) == mod._PREVIEW_MAX_BYTES
        assert preview["total_chars"] == 2002

    def test_unserialisable_value(self):
        circular: dict = {}
        circular["self"] = circular
        assert "_error" in json.loads(mod._truncate_to_preview(circular))


class TestFireEvents:
    def test_disabled_tracing_emits_nothing(self):
        events = []
        common = {"tenant_id": TENANT_ID, "agent_id": AGENT_ID, "conversation_id": CONV_ID, "sequence": 1}
        with (
            patch("src.config.settings.settings", _settings(enabled=False)),
            patch.object(mod, "_fire_index_event", side_effect=events.append),
        ):
            mod.fire_user_message(
                **common, message_id=MSG_ID, content="hi", conversation_name="c", conversation_status="ACTIVE"
            )
            mod.fire_llm_call(
                **common,
                model="m",
                call_index=0,
                input_tokens=1,
                output_tokens=1,
                cost_usd=0.0,
                latency_ms=1,
                response_preview=None,
                status="ok",
                error=None,
            )
            mod.fire_tool_pruning(
                **common,
                turn_index=0,
                tool_results_count=1,
                tool_results_pruned=1,
                data_bearing_pruned=0,
                chars_saved=1,
                estimated_tokens_saved=1,
                original_chars=2,
                pruned_chars=1,
            )
            mod.fire_tool_call(
                **common,
                tool_name="t",
                success=True,
                duration_ms=1,
                retry_count=0,
                args=None,
                result=None,
                error_message=None,
            )
            mod.fire_assistant_message(
                **common,
                message_id=MSG_ID,
                content_preview="x",
                total_input_tokens=1,
                total_output_tokens=1,
                total_cost_usd=0.0,
                total_latency_ms=1,
            )
        assert events == []

    def test_user_message(self, fired):
        mod.fire_user_message(
            tenant_id=TENANT_ID,
            agent_id=AGENT_ID,
            conversation_id=CONV_ID,
            message_id=MSG_ID,
            content="h" * 5000,
            conversation_name="Chat",
            conversation_status="ACTIVE",
            sequence=3,
        )
        (event,) = fired
        assert event["event_type"] == "user_message"
        assert event["tenant_id"] == str(TENANT_ID)
        assert event["agent_id"] == str(AGENT_ID)
        assert event["conversation_id"] == str(CONV_ID)
        assert event["message_id"] == str(MSG_ID)
        assert len(event["content"]) == 3000
        assert event["sequence"] == 3
        assert datetime.fromisoformat(event["timestamp"]).tzinfo is not None

    def test_user_message_without_optional_ids(self, fired):
        mod.fire_user_message(
            tenant_id=TENANT_ID,
            agent_id=None,
            conversation_id=None,
            message_id=None,
            content="hi",
            conversation_name="Chat",
            conversation_status="ACTIVE",
            sequence=1,
        )
        assert (fired[0]["agent_id"], fired[0]["conversation_id"], fired[0]["message_id"]) == (None, None, None)

    def test_llm_call_truncates_payloads(self, fired):
        mod.fire_llm_call(
            tenant_id=TENANT_ID,
            agent_id=AGENT_ID,
            conversation_id=CONV_ID,
            model="gpt-4o",
            call_index=2,
            input_tokens=10,
            output_tokens=20,
            cost_usd=0.01,
            latency_ms=300,
            response_preview="r" * 4000,
            status="ok",
            error=None,
            sequence=4,
            system_prompt="s" * 30000,
            messages_json="m" * 20000,
            tools_json="t" * 40000,
            cache_read_tokens=None,
            cache_creation_tokens=7,
            context_utilization_pct=42.5,
        )
        (event,) = fired
        assert event["event_type"] == "llm_call"
        assert event["model"] == "gpt-4o"
        assert len(event["response_preview"]) == 3000
        assert len(event["system_prompt"]) == 20000
        assert len(event["messages_json"]) == 16000
        assert len(event["tools_json"]) == 32000
        assert event["cache_read_tokens"] == 0
        assert event["cache_creation_tokens"] == 7
        assert event["context_utilization_pct"] == 42.5
        assert event["llm_status"] == "ok"

    def test_llm_call_minimal(self, fired):
        mod.fire_llm_call(
            tenant_id=TENANT_ID,
            agent_id=None,
            conversation_id=None,
            model="gpt-4o",
            call_index=0,
            input_tokens=1,
            output_tokens=2,
            cost_usd=0.0,
            latency_ms=5,
            response_preview=None,
            status="error",
            error="rate limited",
            sequence=1,
        )
        (event,) = fired
        assert event["response_preview"] == ""
        assert event["system_prompt"] is None
        assert event["messages_json"] is None
        assert event["tools_json"] is None
        assert event["llm_error"] == "rate limited"
        assert event["agent_id"] is None

    def test_tool_pruning(self, fired):
        mod.fire_tool_pruning(
            tenant_id=TENANT_ID,
            agent_id=None,
            conversation_id=CONV_ID,
            sequence=9,
            turn_index=2,
            tool_results_count=10,
            tool_results_pruned=4,
            data_bearing_pruned=1,
            chars_saved=4000,
            estimated_tokens_saved=1000,
            original_chars=9000,
            pruned_chars=5000,
        )
        (event,) = fired
        assert event["event_type"] == "tool_pruning"
        assert event["agent_id"] is None
        assert event["tool_results_pruned"] == 4
        assert event["estimated_tokens_saved"] == 1000
        assert event["pruned_chars"] == 5000

    def _tool_call(self, **kw):
        base = {
            "tenant_id": TENANT_ID,
            "agent_id": AGENT_ID,
            "conversation_id": CONV_ID,
            "tool_name": "search",
            "success": True,
            "duration_ms": 12,
            "retry_count": 0,
            "args": {"q": "x"},
            "result": {"hits": 3},
            "error_message": None,
            "sequence": 5,
        }
        base.update(kw)
        mod.fire_tool_call(**base)

    def test_tool_call_small_payload(self, fired):
        self._tool_call()
        (event,) = fired
        assert event["event_type"] == "tool_call"
        assert event["args"] == '{"q": "x"}'
        assert event["result"] == '{"hits": 3}'
        assert event["success"] is True

    def test_tool_call_without_args_or_result(self, fired):
        self._tool_call(args=None, result=None, agent_id=None, conversation_id=None)
        assert fired[0]["args"] is None
        assert fired[0]["result"] is None
        assert fired[0]["agent_id"] is None

    def test_successful_result_truncated_at_2000(self, fired):
        self._tool_call(result="x" * 5000, args={"blob": "y" * 5000})
        preview = json.loads(fired[0]["result"])
        assert preview["_truncated"] is True
        assert len(preview["preview"]) == 2000
        assert preview["total_chars"] == 5002
        assert len(fired[0]["args"]) == 2048

    def test_failed_result_keeps_more_context(self, fired):
        self._tool_call(success=False, result="x" * 5000, error_message="boom")
        assert fired[0]["result"] == json.dumps("x" * 5000)
        assert fired[0]["error_message"] == "boom"
        self._tool_call(success=False, result="x" * 9000)
        assert len(json.loads(fired[1]["result"])["preview"]) == 8000

    def test_unserialisable_args_and_result(self, fired):
        circular: dict = {}
        circular["self"] = circular
        self._tool_call(args=circular, result=circular)
        assert fired[0]["args"].startswith("{'self'")
        assert "_error" in json.loads(fired[0]["result"])

    def test_assistant_message(self, fired):
        mod.fire_assistant_message(
            tenant_id=TENANT_ID,
            agent_id=AGENT_ID,
            conversation_id=CONV_ID,
            message_id=None,
            content_preview="a" * 4000,
            total_input_tokens=10,
            total_output_tokens=20,
            total_cost_usd=0.5,
            total_latency_ms=900,
            sequence=6,
        )
        (event,) = fired
        assert event["event_type"] == "assistant_message"
        assert event["message_id"] is None
        assert len(event["content_preview"]) == 3000
        assert event["total_cost_usd"] == 0.5
        assert event["total_latency_ms"] == 900


def test_base_filter():
    assert mod._base_filter(TENANT_ID, AGENT_ID, START, END) == [
        {"term": {"tenant_id": str(TENANT_ID)}},
        {"term": {"agent_id": str(AGENT_ID)}},
        {"range": {"timestamp": {"gte": START.isoformat(), "lte": END.isoformat()}}},
    ]


class TestOverview:
    async def test_overview(self, es):
        es.search.return_value = {
            "aggregations": {
                "total_sessions": _v(4),
                "llm_stats": {
                    "count": _v(12),
                    "input_tokens": _v(1000.0),
                    "output_tokens": _v(500.0),
                    "cost": _v(0.2),
                    "avg_latency": _v(850.6),
                },
                "tool_stats": {"total": _v(8), "failed": {"count": _v(2)}, "avg_duration": _v(40.2)},
            }
        }
        result = await mod.get_overview(TENANT_ID, AGENT_ID, START, END)
        assert result == {
            "total_sessions": 4,
            "total_requests": 12,
            "total_tokens": 1500,
            "input_tokens": 1000,
            "output_tokens": 500,
            "avg_latency_ms": 850,
            "total_cost_usd": 0.2,
            "avg_cost_per_session": 0.05,
            "failure_rate": 0.25,
            "total_tool_calls": 8,
            "failed_tool_calls": 2,
            "avg_tool_duration_ms": 40,
            "period_start": START.isoformat(),
            "period_end": END.isoformat(),
        }
        kwargs = es.search.await_args.kwargs
        assert kwargs["index"] == INDEX
        assert kwargs["body"]["query"]["bool"]["filter"] == mod._base_filter(TENANT_ID, AGENT_ID, START, END)

    async def test_overview_without_data(self, es):
        es.search.return_value = {
            "aggregations": {
                "total_sessions": _v(0),
                "llm_stats": {
                    "count": _v(0),
                    "input_tokens": _v(None),
                    "output_tokens": _v(None),
                    "cost": _v(None),
                    "avg_latency": _v(None),
                },
                "tool_stats": {"total": _v(0), "failed": {"count": _v(0)}, "avg_duration": _v(None)},
            }
        }
        result = await mod.get_overview(TENANT_ID, AGENT_ID, START, END)
        assert result["total_tokens"] == 0
        assert result["avg_cost_per_session"] == 0.0
        assert result["failure_rate"] == 0.0


def _session_bucket(key, meta=None, model=None, ts=1.0):
    return {
        "key": key,
        "first_ts": {"value": ts, "value_as_string": "2026-01-02T00:00:00Z"},
        "total_input": _v(100.0),
        "total_output": _v(50.0),
        "total_cost": _v(0.3),
        "msg_count": {"c": _v(2)},
        "meta": {"top": {"hits": {"hits": [{"_source": meta}] if meta is not None else []}}},
        "model_hit": {"top": {"hits": {"hits": [{"_source": {"model": model}}] if model else []}}},
    }


class TestSessions:
    async def test_sessions_page(self, es):
        buckets = [
            _session_bucket("c1", meta={"conversation_name": "First", "conversation_status": "CLOSED"}, model="gpt-4o"),
            _session_bucket("c2", ts=None),
            _session_bucket("c3", meta={}),
        ]
        es.search.return_value = {"aggregations": {"total_sessions": _v(3), "by_conversation": {"buckets": buckets}}}
        result = await mod.get_sessions(TENANT_ID, AGENT_ID, START, END, page=1, page_size=2)
        assert result["total"] == 3
        assert result["total_pages"] == 2
        assert result["page"] == 1
        assert result["page_size"] == 2
        assert result["sessions"] == [
            {
                "id": "c1",
                "name": "First",
                "status": "CLOSED",
                "model_name": "gpt-4o",
                "total_tokens": 150,
                "cost_usd": 0.3,
                "message_count": 2,
                "created_at": "2026-01-02T00:00:00Z",
            },
            {
                "id": "c2",
                "name": "Conversation",
                "status": "ACTIVE",
                "model_name": None,
                "total_tokens": 150,
                "cost_usd": 0.3,
                "message_count": 2,
                "created_at": None,
            },
        ]

    async def test_second_page_and_defaults(self, es):
        buckets = [_session_bucket("c1"), _session_bucket("c2"), _session_bucket("c3", meta={})]
        es.search.return_value = {"aggregations": {"total_sessions": _v(3), "by_conversation": {"buckets": buckets}}}
        result = await mod.get_sessions(TENANT_ID, AGENT_ID, START, END, page=2, page_size=2)
        assert [s["id"] for s in result["sessions"]] == ["c3"]
        assert result["sessions"][0]["name"] == "Conversation"
        assert result["sessions"][0]["status"] == "ACTIVE"

    async def test_no_sessions(self, es):
        es.search.return_value = {"aggregations": {"total_sessions": _v(0), "by_conversation": {"buckets": []}}}
        result = await mod.get_sessions(TENANT_ID, AGENT_ID, START, END)
        assert result == {"sessions": [], "total": 0, "page": 1, "page_size": 20, "total_pages": 1}


class TestDistributions:
    async def test_token_distribution(self, es):
        es.search.return_value = {
            "aggregations": {
                "by_model": {
                    "buckets": [
                        {
                            "key": "gpt-4o",
                            "input_tokens": _v(600.0),
                            "output_tokens": _v(300.0),
                            "cost": _v(0.09),
                            "calls": _v(3),
                        },
                        {
                            "key": "haiku",
                            "input_tokens": _v(None),
                            "output_tokens": _v(None),
                            "cost": _v(None),
                            "calls": _v(0),
                        },
                    ]
                },
                "total_input": _v(600.0),
                "total_output": _v(None),
            }
        }
        result = await mod.get_token_distribution(TENANT_ID, AGENT_ID, START, END)
        assert result == {
            "by_model": [
                {"model_name": "gpt-4o", "tokens": 900, "cost_usd": 0.09, "calls": 3},
                {"model_name": "haiku", "tokens": 0, "cost_usd": 0.0, "calls": 0},
            ],
            "prompt_vs_completion": {"input_tokens": 600, "output_tokens": 0},
        }
        filters = es.search.await_args.kwargs["body"]["query"]["bool"]["filter"]
        assert {"term": {"event_type": "llm_call"}} in filters

    async def test_tool_analytics(self, es):
        es.search.return_value = {
            "aggregations": {
                "by_tool": {
                    "buckets": [
                        {
                            "key": "search",
                            "doc_count": 8,
                            "success_count": {"c": _v(6)},
                            "failure_count": {"c": _v(2)},
                            "avg_duration": _v(120.6),
                            "max_duration": _v(900.0),
                            "total_retries": _v(3.0),
                        },
                        {
                            "key": "noop",
                            "doc_count": 0,
                            "success_count": {"c": _v(0)},
                            "failure_count": {"c": _v(0)},
                            "avg_duration": _v(None),
                            "max_duration": _v(None),
                            "total_retries": _v(None),
                        },
                    ]
                },
                "total_failures": {"count": _v(2)},
            }
        }
        result = await mod.get_tool_analytics(TENANT_ID, AGENT_ID, START, END)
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

    async def test_tool_analytics_without_calls(self, es):
        es.search.return_value = {"aggregations": {"by_tool": {"buckets": []}, "total_failures": {"count": _v(0)}}}
        result = await mod.get_tool_analytics(TENANT_ID, AGENT_ID, START, END)
        assert result == {"tools": [], "total_calls": 0, "total_failures": 0, "overall_success_rate": 1.0}


def _hit(es_id, **source):
    return {"_id": es_id, "_source": source}


SESSION_HITS = [
    _hit(
        "e1",
        event_type="user_message",
        timestamp="2026-01-02T00:00:00Z",
        sequence=1,
        content="How do I reset my password?",
        conversation_name="Password help",
        conversation_status="CLOSED",
    ),
    _hit(
        "e2",
        event_type="llm_call",
        timestamp="2026-01-02T00:00:01Z",
        sequence=2,
        model="gpt-4o",
        call_index=0,
        input_tokens=100,
        output_tokens=40,
        cost_usd=0.01,
        latency_ms=700,
        llm_status="ok",
        system_prompt="be nice",
        cache_read_tokens=30,
        context_utilization_pct=85,
    ),
    _hit("e3", event_type="tool_call", sequence=3, tool_name="kb_search", success=False, duration_ms=50, args="{}"),
    _hit("e4", event_type="tool_call", sequence=4, tool_name="kb_search", duration_ms=20, result="[]"),
    _hit(
        "e5",
        event_type="tool_pruning",
        sequence=5,
        turn_index=1,
        tool_results_count=4,
        tool_results_pruned=2,
        data_bearing_pruned=1,
        estimated_tokens_saved=300,
    ),
    _hit("e6", event_type="llm_call", sequence=6, model="gpt-4o", input_tokens=None, output_tokens=None, cost_usd=None),
    _hit(
        "e7",
        event_type="assistant_message",
        sequence=7,
        content_preview="Use the reset link.",
        total_input_tokens=100,
        total_output_tokens=40,
        total_latency_ms=1500,
    ),
    _hit("e8", event_type="mystery", sequence=8),
]


class TestSessionDetail:
    async def test_no_events(self, es):
        es.search.return_value = {"hits": {"hits": []}}
        assert await mod.get_session_detail(TENANT_ID, AGENT_ID, CONV_ID) is None
        filters = es.search.await_args.kwargs["body"]["query"]["bool"]["filter"]
        assert {"term": {"conversation_id": str(CONV_ID)}} in filters

    async def test_timeline_and_totals(self, es):
        es.search.return_value = {"hits": {"hits": SESSION_HITS}}
        detail = await mod.get_session_detail(TENANT_ID, AGENT_ID, CONV_ID)
        assert detail["conversation_id"] == str(CONV_ID)
        assert detail["name"] == "Password help"
        assert detail["status"] == "CLOSED"
        assert detail["created_at"] == "2026-01-02T00:00:00Z"
        assert detail["input_tokens"] == 100
        assert detail["output_tokens"] == 40
        assert detail["total_tokens"] == 140
        assert detail["total_cost_usd"] == 0.01
        assert detail["total_tool_calls"] == 2
        assert detail["failed_tool_calls"] == 1
        assert detail["message_count"] == 1
        timeline = detail["timeline"]
        assert [e["id"] for e in timeline] == [f"e{i}" for i in range(1, 9)]
        assert timeline[0]["role"] == "USER"
        assert timeline[0]["content"] == "How do I reset my password?"
        assert timeline[1]["model"] == "gpt-4o"
        assert timeline[1]["system_prompt_preview"] == "be nice"
        assert timeline[1]["status"] == "ok"
        assert timeline[2]["success"] is False
        assert timeline[2]["tool_args"] == "{}"
        assert timeline[3]["success"] is True
        assert timeline[3]["tool_result"] == "[]"
        assert timeline[3]["retry_count"] == 0
        assert timeline[4]["tool_results_pruned"] == 2
        assert timeline[6]["role"] == "ASSISTANT"
        assert timeline[6]["latency_ms"] == 1500
        assert timeline[7] == {"id": "e8", "event_type": "mystery", "timestamp": None, "sequence": 8}

    async def test_session_without_user_message_uses_defaults(self, es):
        es.search.return_value = {"hits": {"hits": [_hit("", event_type="tool_call", sequence=2, tool_name="t")]}}
        detail = await mod.get_session_detail(TENANT_ID, AGENT_ID, CONV_ID)
        assert detail["name"] == "Session"
        assert detail["status"] == "ACTIVE"
        assert detail["created_at"] is None
        assert detail["timeline"][0]["id"] == "tool_call-2"

    async def test_session_graph(self, es):
        es.search.return_value = {"hits": {"hits": SESSION_HITS}}
        graph = await mod.get_session_graph(TENANT_ID, AGENT_ID, CONV_ID)
        assert graph["conversation_id"] == str(CONV_ID)
        assert len(graph["nodes"]) == 8
        assert graph["edges"][0] == {"source": "e1", "target": "e2"}
        assert len(graph["edges"]) == 7

    async def test_session_graph_for_unknown_session(self, es):
        es.search.return_value = {"hits": {"hits": []}}
        assert await mod.get_session_graph(TENANT_ID, AGENT_ID, CONV_ID) is None


class TestBuildSessionGraph:
    def test_labels_and_statuses(self):
        timeline = [
            {"id": "u", "event_type": "user_message", "content": "q" * 70, "sequence": 1},
            {
                "id": "l1",
                "event_type": "llm_call",
                "model": "gpt-4o",
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_read_tokens": 3,
                "context_utilization_pct": 90,
            },
            {"id": "l2", "event_type": "llm_call", "status": "error"},
            {"id": "l3", "event_type": "llm_call", "context_utilization_pct": 10},
            {"id": "t1", "event_type": "tool_call", "tool_name": "search", "duration_ms": 12, "success": False},
            {"id": "t2", "event_type": "tool_call"},
            {
                "id": "p1",
                "event_type": "tool_pruning",
                "tool_results_pruned": 2,
                "estimated_tokens_saved": 300,
                "data_bearing_pruned": 1,
            },
            {"id": "p2", "event_type": "tool_pruning"},
            {"id": "a", "event_type": "assistant_message", "content": "short"},
            {"event_type": "custom", "sequence": 10},
            {"sequence": 11},
        ]
        graph = mod._build_session_graph(timeline)
        nodes = {n["id"]: n for n in graph["nodes"]}
        assert nodes["u"]["label"] == "q" * 60 + "..."
        assert nodes["l1"]["label"] == "gpt-4o · 10in/5out tok · 3 cached"
        assert nodes["l1"]["status"] == "warning"
        assert nodes["l1"]["metadata"]["cache_read_tokens"] == 3
        assert nodes["l2"]["label"] == "LLM · 0in/0out tok"
        assert nodes["l2"]["status"] == "error"
        assert nodes["l3"]["status"] == "normal"
        assert nodes["t1"]["label"] == "search (12ms)"
        assert nodes["t1"]["status"] == "error"
        assert nodes["t1"]["metadata"]["success"] is False
        assert nodes["t2"]["label"] == "tool (0ms)"
        assert nodes["t2"]["status"] == "normal"
        assert nodes["p1"]["label"] == "Pruned 2 results · ~300 tok saved"
        assert nodes["p1"]["status"] == "warning"
        assert nodes["p1"]["metadata"]["estimated_tokens_saved"] == 300
        assert nodes["p2"]["status"] == "info"
        assert nodes["a"]["label"] == "short"
        assert nodes["custom-10"]["label"] == "custom"
        assert nodes["None-11"]["label"] == "unknown"
        assert nodes["None-11"]["metadata"] == {"timestamp": None, "sequence": 11}
        assert len(graph["edges"]) == len(timeline) - 1
        assert graph["edges"][-1] == {"source": "custom-10", "target": "None-11"}

    def test_empty_timeline(self):
        assert mod._build_session_graph([]) == {"nodes": [], "edges": []}


class TestCompactionAndCache:
    async def test_compaction_analytics(self, es):
        es.search.return_value = {
            "aggregations": {
                "total_sessions": _v(10),
                "pruning_events": {
                    "count": _v(6),
                    "sessions_with_pruning": _v(4),
                    "total_tokens_saved": _v(1200.0),
                    "total_chars_saved": _v(4800.0),
                    "total_data_bearing_pruned": _v(2.0),
                    "avg_tokens_saved": _v(200.04),
                    "total_results_pruned": _v(5.0),
                    "total_results_evaluated": _v(20.0),
                    "trend": {
                        "buckets": [
                            {
                                "key_as_string": "2026-01-02T00:00:00.000Z",
                                "pruning_events": _v(6),
                                "tokens_saved": _v(1200.0),
                                "data_bearing_pruned": _v(None),
                            }
                        ]
                    },
                },
            }
        }
        result = await mod.get_compaction_analytics(TENANT_ID, AGENT_ID, START, END)
        assert result == {
            "total_sessions": 10,
            "sessions_with_pruning": 4,
            "pruning_rate": 0.4,
            "pruning_events_count": 6,
            "total_tokens_saved": 1200,
            "avg_tokens_saved_per_session": 200.0,
            "data_bearing_pruned_total": 2,
            "total_results_pruned": 5,
            "total_results_evaluated": 20,
            "avg_pruning_ratio": 0.25,
            "trend": [{"date": "2026-01-02", "pruning_events": 6, "tokens_saved": 1200, "data_bearing_pruned": 0}],
            "period_start": START.isoformat(),
            "period_end": END.isoformat(),
        }

    async def test_compaction_analytics_empty(self, es):
        es.search.return_value = {
            "aggregations": {
                "total_sessions": _v(0),
                "pruning_events": {
                    "count": _v(0),
                    "sessions_with_pruning": _v(0),
                    "total_tokens_saved": _v(None),
                    "total_chars_saved": _v(None),
                    "total_data_bearing_pruned": _v(None),
                    "avg_tokens_saved": _v(None),
                    "total_results_pruned": _v(None),
                    "total_results_evaluated": _v(None),
                    "trend": {"buckets": []},
                },
            }
        }
        result = await mod.get_compaction_analytics(TENANT_ID, AGENT_ID, START, END)
        assert result["pruning_rate"] == 0.0
        assert result["avg_pruning_ratio"] == 0.0
        assert result["trend"] == []

    async def test_cache_analytics(self, es):
        es.search.return_value = {
            "aggregations": {
                "total_llm_calls": _v(10),
                "total_input_tokens": _v(10000.0),
                "total_cache_read": _v(4000.0),
                "total_cache_creation": _v(500.0),
                "calls_with_cache_hit": {"count": _v(4)},
                "trend": {
                    "buckets": [
                        {
                            "key_as_string": "2026-01-02T00:00:00.000Z",
                            "input_tokens": _v(8000.0),
                            "cache_read": _v(4000.0),
                            "cache_creation": _v(500.0),
                        },
                        {
                            "key_as_string": "2026-01-03T00:00:00.000Z",
                            "input_tokens": _v(None),
                            "cache_read": _v(None),
                            "cache_creation": _v(None),
                        },
                    ]
                },
                "context_pressure": {
                    "avg_utilization": _v(41.236),
                    "max_utilization": _v(93.0),
                    "high_pressure": {"count": _v(2)},
                },
            }
        }
        result = await mod.get_cache_analytics(TENANT_ID, AGENT_ID, START, END)
        assert result["total_llm_calls"] == 10
        assert result["total_input_tokens"] == 10000
        assert result["total_cache_read_tokens"] == 4000
        assert result["total_cache_creation_tokens"] == 500
        assert result["cache_hit_rate"] == 0.4
        assert result["estimated_savings_usd"] == 0.0108
        assert result["avg_context_utilization_pct"] == 41.24
        assert result["max_context_utilization_pct"] == 93.0
        assert result["high_pressure_calls"] == 2
        assert result["trend"] == [
            {
                "date": "2026-01-02",
                "input_tokens": 8000,
                "cache_read_tokens": 4000,
                "cache_creation_tokens": 500,
                "cache_hit_rate": 0.5,
            },
            {
                "date": "2026-01-03",
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
                "cache_hit_rate": 0.0,
            },
        ]

    async def test_cache_analytics_without_calls(self, es):
        es.search.return_value = {
            "aggregations": {
                "total_llm_calls": _v(0),
                "total_input_tokens": _v(None),
                "total_cache_read": _v(None),
                "total_cache_creation": _v(None),
                "calls_with_cache_hit": {"count": _v(0)},
                "trend": {"buckets": []},
                "context_pressure": {
                    "avg_utilization": _v(None),
                    "max_utilization": _v(None),
                    "high_pressure": {"count": _v(0)},
                },
            }
        }
        result = await mod.get_cache_analytics(TENANT_ID, AGENT_ID, START, END)
        assert result["cache_hit_rate"] == 0.0
        assert result["estimated_savings_usd"] == 0.0
        assert result["avg_context_utilization_pct"] == 0.0


def _roi_session(key, llm_calls, cost, resolved):
    return {"key": key, "llm": {"count": _v(llm_calls), "cost": _v(cost)}, "resolved": {"count": _v(resolved)}}


def _roi_tool(name, calls, errors, session_ids):
    return {
        "key": name,
        "doc_count": calls,
        "error_count": {"count": _v(errors)},
        "sessions": {"buckets": [{"key": s} for s in session_ids]},
    }


class TestToolRoi:
    async def test_verdicts(self, es):
        sessions = [
            _roi_session("s1", 2, 0.10, 1),
            _roi_session("s2", 2, 0.10, 1),
            _roi_session("s3", 2, 0.10, 1),
            _roi_session("s4", 4, 0.05, 0),
            _roi_session("s5", 4, 0.05, 0),
            _roi_session("s6", 4, None, 1),
        ]
        tools = [
            _roi_tool("helpful", 3, 0, ["s1", "s2", "s3"]),
            _roi_tool("harmful", 3, 0, ["s4", "s5", "s1"]),
            _roi_tool("flaky", 10, 6, ["s1", "s2", "s3"]),
            _roi_tool("rare", 2, 0, ["s1", "ghost"]),
            _roi_tool("shaky", 10, 2, ["s1", "s2", "s3"]),
            _roi_tool("everywhere", 6, 0, ["s1", "s2", "s3", "s4", "s5", "s6"]),
            _roi_tool("unused", 0, 0, []),
        ]
        es.search.side_effect = [
            {"aggregations": {"total_sessions": _v(6), "by_session": {"buckets": sessions}}},
            {"aggregations": {"by_tool": {"buckets": tools}}},
        ]
        result = await mod.get_tool_roi(TENANT_ID, AGENT_ID, START, END)
        assert es.search.await_count == 2
        assert result["total_sessions"] == 6
        assert result["period_start"] == START.isoformat()
        by_name = {t["tool_name"]: t for t in result["tools"]}

        helpful = by_name["helpful"]
        assert helpful["verdict"] == "keep"
        assert helpful["sessions_with"] == 3
        assert helpful["sessions_without"] == 3
        assert helpful["calls_per_session"] == 1.0
        assert helpful["completion_rate_with"] == 1.0
        assert helpful["completion_rate_without"] == 0.3333
        assert helpful["completion_lift"] == 0.6667
        assert helpful["avg_cost_with"] == 0.1
        assert helpful["avg_cost_without"] == 0.033333
        assert helpful["cost_impact_pct"] == 2.0
        assert helpful["avg_llm_calls_with"] == 2.0
        assert helpful["avg_llm_calls_without"] == 4.0

        assert by_name["harmful"]["verdict"] == "remove"
        assert by_name["flaky"]["verdict"] == "remove"
        assert by_name["flaky"]["error_rate"] == 0.6
        assert by_name["rare"]["verdict"] == "neutral"
        assert by_name["shaky"]["verdict"] == "review"
        everywhere = by_name["everywhere"]
        assert everywhere["verdict"] == "keep"
        assert everywhere["sessions_without"] == 0
        assert everywhere["cost_impact_pct"] == 0.0
        unused = by_name["unused"]
        assert unused["verdict"] == "neutral"
        assert unused["error_rate"] == 0.0
        assert unused["calls_per_session"] == 0.0

    async def test_no_tools(self, es):
        es.search.side_effect = [
            {"aggregations": {"total_sessions": _v(0), "by_session": {"buckets": []}}},
            {"aggregations": {"by_tool": {"buckets": []}}},
        ]
        result = await mod.get_tool_roi(TENANT_ID, AGENT_ID, START, END)
        assert result["tools"] == []
        assert result["total_sessions"] == 0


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


def _db(result=None):
    db = MagicMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = result
    res.scalars.return_value.all.return_value = result if isinstance(result, list) else []
    db.execute = AsyncMock(return_value=res)
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.delete = AsyncMock()
    return db


class TestAlerts:
    def test_alert_to_dict(self):
        alert = _alert(last_triggered_at=END)
        data = mod._alert_to_dict(alert)
        assert data["id"] == str(alert.id)
        assert data["threshold"] == 5.0
        assert data["last_triggered_at"] == END.isoformat()
        assert mod._alert_to_dict(_alert(created_at=None))["created_at"] is None

    async def test_get_alerts(self):
        db = _db([_alert(name="a"), _alert(name="b")])
        assert [a["name"] for a in await mod.get_alerts(db, TENANT_ID, AGENT_ID)] == ["a", "b"]

    async def test_create_alert(self):
        db = _db()
        data = {"name": "Slow", "metric": "latency", "condition": "gt", "threshold": 2000, "window_minutes": 5}
        result = await mod.create_alert(db, TENANT_ID, AGENT_ID, data)
        created = db.add.call_args.args[0]
        assert created.tenant_id == TENANT_ID
        assert created.agent_id == AGENT_ID
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(created)
        assert result["name"] == "Slow"
        assert result["threshold"] == 2000.0

    async def test_update_alert(self):
        alert = _alert()
        db = _db(alert)
        result = await mod.update_alert(db, TENANT_ID, alert.id, {"threshold": 9, "is_active": False})
        assert alert.is_active is False
        assert result["threshold"] == 9.0
        db.commit.assert_awaited_once()

    async def test_update_missing_alert(self):
        db = _db(None)
        assert await mod.update_alert(db, TENANT_ID, uuid.uuid4(), {"threshold": 9}) is None
        db.commit.assert_not_awaited()

    async def test_delete_alert(self):
        alert = _alert()
        db = _db(alert)
        assert await mod.delete_alert(db, TENANT_ID, alert.id) is True
        db.delete.assert_awaited_once_with(alert)

    async def test_delete_missing_alert(self):
        db = _db(None)
        assert await mod.delete_alert(db, TENANT_ID, uuid.uuid4()) is False
        db.delete.assert_not_awaited()
