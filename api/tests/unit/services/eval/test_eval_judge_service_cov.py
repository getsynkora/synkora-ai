"""Unit tests for the eval judge service (agent run, LLM judge, ES + Langfuse all mocked)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from elasticsearch import NotFoundError

from src.config.settings import settings
from src.services.eval import judge_service

RUNS_INDEX = settings.agent_eval_runs_index
LANGFUSE = "src.services.observability.langfuse_service.langfuse_service"
LLM_CLIENT = "src.services.agents.llm_client.MultiProviderLLMClient"


def _not_found():
    return NotFoundError("not found", MagicMock(), {})


def _result(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


@pytest.fixture
def es(monkeypatch):
    client = AsyncMock()
    monkeypatch.setattr(judge_service, "_get_es_client", AsyncMock(return_value=client))
    return client


class TestGetEsClient:
    async def test_creates_fresh_client_each_call(self):
        with patch("elasticsearch.AsyncElasticsearch", side_effect=lambda *a, **k: MagicMock()) as es_cls:
            first = await judge_service._get_es_client()
            second = await judge_service._get_es_client()

        assert first is not second
        assert es_cls.call_count == 2
        assert es_cls.call_args.args[0] == [settings.elasticsearch_url]
        assert es_cls.call_args.kwargs["request_timeout"] == 30


class TestRunAgentNonStreaming:
    @pytest.fixture
    def stream_cls(self):
        with (
            patch("src.services.agents.agent_manager.AgentManager"),
            patch("src.services.agents.agent_loader_service.AgentLoaderService"),
            patch("src.services.agents.chat_service.ChatService"),
            patch("src.services.agents.chat_stream_service.ChatStreamService") as cls,
        ):
            yield cls

    async def test_agent_not_found_returns_empty(self, stream_cls):
        db = AsyncMock()
        db.execute.return_value = _result(None)

        assert await judge_service._run_agent_non_streaming(uuid4(), uuid4(), "hi", db) == ""
        stream_cls.assert_not_called()

    async def test_joins_chunk_events_and_ignores_everything_else(self, stream_cls):
        db = AsyncMock()
        db.execute.return_value = _result(SimpleNamespace(slug="my-agent", agent_name="My Agent"))
        tenant_id = uuid4()
        captured = {}

        async def fake_stream(**kwargs):
            captured.update(kwargs)
            yield "data: " + json.dumps({"type": "start"})
            yield "data: " + json.dumps({"type": "chunk", "content": "Hello "})
            yield ": keep-alive"
            yield "data: {not json"
            yield "data: " + json.dumps({"type": "chunk"})
            yield "data: " + json.dumps({"type": "chunk", "content": "world"})

        stream_cls.return_value.stream_agent_response = fake_stream

        text = await judge_service._run_agent_non_streaming(uuid4(), tenant_id, "question", db)

        assert text == "Hello world"
        assert captured["agent_name"] == "my-agent"
        assert captured["message"] == "question"
        assert captured["tenant_id"] == tenant_id
        assert captured["trigger_source"] == "eval"
        assert captured["db"] is db

    async def test_falls_back_to_agent_name_without_slug(self, stream_cls):
        db = AsyncMock()
        db.execute.return_value = _result(SimpleNamespace(slug=None, agent_name="My Agent"))
        captured = {}

        async def fake_stream(**kwargs):
            captured.update(kwargs)
            yield "data: " + json.dumps({"type": "chunk", "content": "ok"})

        stream_cls.return_value.stream_agent_response = fake_stream

        assert await judge_service._run_agent_non_streaming(uuid4(), uuid4(), "q", db) == "ok"
        assert captured["agent_name"] == "My Agent"

    async def test_failure_returns_empty_string(self, stream_cls):
        db = AsyncMock()
        db.execute.side_effect = RuntimeError("db down")
        assert await judge_service._run_agent_non_streaming(uuid4(), uuid4(), "q", db) == ""


class TestCallJudge:
    @pytest.fixture
    def llm_config(self):
        return SimpleNamespace(provider="openai", model_name="agent-model", api_key="sk-test", api_base=None)

    async def test_no_llm_config(self):
        result = await judge_service._call_judge("in", "crit", "actual", None)
        assert result == {"score": 0.0, "passed": False, "reasoning": "No LLM config available"}

    async def test_parses_json_embedded_in_response(self, llm_config):
        with patch(LLM_CLIENT) as client_cls:
            client_cls.return_value.generate_content = AsyncMock(
                return_value='Sure! {"score": 0.9, "passed": true, "reasoning": "Meets criteria"} Thanks.'
            )
            result = await judge_service._call_judge("the input", "the criteria", "the actual", llm_config)

        assert result == {"score": 0.9, "passed": True, "reasoning": "Meets criteria"}
        config = client_cls.call_args.kwargs["config"]
        assert config.provider == "openai"
        assert config.api_key == "sk-test"
        assert config.model_name == (settings.eval_judge_model or "agent-model")
        prompt = client_cls.return_value.generate_content.call_args.args[0]
        assert "the input" in prompt
        assert "the criteria" in prompt
        assert "the actual" in prompt

    async def test_missing_fields_default(self, llm_config):
        with patch(LLM_CLIENT) as client_cls:
            client_cls.return_value.generate_content = AsyncMock(return_value="{}")
            result = await judge_service._call_judge("i", "c", "a", llm_config)
        assert result == {"score": 0.0, "passed": False, "reasoning": ""}

    async def test_response_without_json_is_a_failed_judgment(self, llm_config):
        with patch(LLM_CLIENT) as client_cls:
            client_cls.return_value.generate_content = AsyncMock(return_value="no json here")
            result = await judge_service._call_judge("i", "c", "a", llm_config)
        assert result == {"score": 0.0, "passed": False, "reasoning": "Judge call failed"}

    async def test_llm_error_is_a_failed_judgment(self, llm_config):
        with patch(LLM_CLIENT) as client_cls:
            client_cls.return_value.generate_content = AsyncMock(side_effect=RuntimeError("rate limited"))
            result = await judge_service._call_judge("i", "c", "a", llm_config)
        assert result == {"score": 0.0, "passed": False, "reasoning": "Judge call failed"}


class TestRunEvalDataset:
    @pytest.fixture
    def harness(self, es, monkeypatch):
        run_agent = AsyncMock(side_effect=["answer one", "x" * 3000])
        call_judge = AsyncMock(
            side_effect=[
                {"score": 0.9, "passed": True, "reasoning": "good"},
                {"score": 0.3, "passed": False, "reasoning": "bad"},
            ]
        )
        push = MagicMock()
        monkeypatch.setattr(judge_service, "_run_agent_non_streaming", run_agent)
        monkeypatch.setattr(judge_service, "_call_judge", call_judge)
        monkeypatch.setattr(judge_service, "_push_to_langfuse", push)
        return SimpleNamespace(es=es, run_agent=run_agent, call_judge=call_judge, push=push)

    async def test_runs_all_cases_and_writes_summary(self, harness):
        agent_id, tenant_id = uuid4(), uuid4()
        db = AsyncMock()
        llm_row = SimpleNamespace(provider="openai", model_name="gpt-x", api_key="enc", api_base="http://base")
        db.execute.side_effect = [_result(SimpleNamespace(id=agent_id)), _result(llm_row)]
        cases = [
            {"case_id": "c1", "input": "q1", "expected_criteria": "e1"},
            {"case_id": "c2", "input": "q2", "expected_criteria": "e2"},
        ]

        with (
            patch("src.services.eval.dataset_service.list_cases", AsyncMock(return_value=cases)) as list_cases,
            patch("src.services.agents.security.decrypt_value", return_value="sk-plain") as decrypt,
        ):
            await judge_service.run_eval_dataset(
                run_id="run-12345678", dataset_id="ds-1", agent_id=agent_id, tenant_id=tenant_id, db=db
            )

        list_cases.assert_awaited_once_with(dataset_id="ds-1", tenant_id=tenant_id)
        decrypt.assert_called_once_with("enc")

        # The judge receives the agent's decrypted default LLM config.
        judge_config = harness.call_judge.call_args_list[0].args[3]
        assert judge_config.provider == "openai"
        assert judge_config.model_name == "gpt-x"
        assert judge_config.api_key == "sk-plain"
        assert judge_config.api_base == "http://base"
        assert harness.call_judge.call_args_list[0].args[:3] == ("q1", "e1", "answer one")

        index_calls = [c.kwargs for c in harness.es.index.call_args_list]
        assert len(index_calls) == 4  # running marker, two results, final summary
        assert all(c["index"] == RUNS_INDEX for c in index_calls)

        running = index_calls[0]
        assert running["id"] == "run:run-12345678"
        assert running["document"]["status"] == "running"

        first, second = index_calls[1]["document"], index_calls[2]["document"]
        assert index_calls[1]["id"] == f"result:{first['result_id']}"
        assert first["case_id"] == "c1"
        assert first["passed"] == 1
        assert first["score"] == 0.9
        assert first["actual_output"] == "answer one"
        assert second["passed"] == 0
        assert len(second["actual_output"]) == 2000

        summary = index_calls[3]
        assert summary["id"] == "run:run-12345678"
        assert summary["document"]["status"] == "completed"
        assert summary["document"]["total_cases"] == 2
        assert summary["document"]["passed"] == 1
        assert summary["document"]["failed"] == 1
        assert summary["document"]["pass_rate"] == 0.5
        assert summary["document"]["avg_score"] == 0.6

        harness.push.assert_called_once_with("run-12345678", "ds-1", [first, second], agent_id)

    async def test_no_cases_and_missing_agent(self, harness):
        db = AsyncMock()
        db.execute.return_value = _result(None)

        with patch("src.services.eval.dataset_service.list_cases", AsyncMock(return_value=[])):
            await judge_service.run_eval_dataset(
                run_id="run-1", dataset_id="ds-1", agent_id=uuid4(), tenant_id=uuid4(), db=db
            )

        assert db.execute.await_count == 1
        harness.run_agent.assert_not_awaited()
        summary = harness.es.index.call_args_list[-1].kwargs["document"]
        assert summary["status"] == "completed"
        assert summary["total_cases"] == 0
        assert summary["pass_rate"] == 0.0
        assert summary["avg_score"] == 0.0
        assert summary["avg_latency_ms"] == 0

    async def test_agent_without_default_llm_config_passes_none_to_judge(self, harness):
        db = AsyncMock()
        db.execute.side_effect = [_result(SimpleNamespace()), _result(None)]
        cases = [{"case_id": "c1", "input": "q1", "expected_criteria": "e1"}]

        with patch("src.services.eval.dataset_service.list_cases", AsyncMock(return_value=cases)):
            await judge_service.run_eval_dataset(
                run_id="run-1", dataset_id="ds-1", agent_id=uuid4(), tenant_id=uuid4(), db=db
            )

        assert harness.call_judge.call_args.args[3] is None

    async def test_llm_config_without_api_key_is_not_decrypted(self, harness):
        db = AsyncMock()
        llm_row = SimpleNamespace(provider="ollama", model_name="llama", api_key=None, api_base=None)
        db.execute.side_effect = [_result(SimpleNamespace()), _result(llm_row)]
        cases = [{"case_id": "c1", "input": "q1", "expected_criteria": "e1"}]

        with (
            patch("src.services.eval.dataset_service.list_cases", AsyncMock(return_value=cases)),
            patch("src.services.agents.security.decrypt_value") as decrypt,
        ):
            await judge_service.run_eval_dataset(
                run_id="run-1", dataset_id="ds-1", agent_id=uuid4(), tenant_id=uuid4(), db=db
            )

        decrypt.assert_not_called()
        assert harness.call_judge.call_args.args[3].api_key is None


class TestPushToLangfuse:
    RESULTS = [
        {"input": "q1", "expected_criteria": "e1", "actual_output": "a1", "score": 0.9, "passed": 1},
        {"input": "q2", "expected_criteria": "e2", "actual_output": "a2", "score": 0.1, "passed": 0},
    ]

    def test_disabled_langfuse_is_noop(self):
        with patch(LANGFUSE) as langfuse:
            langfuse.is_enabled = False
            judge_service._push_to_langfuse("run-12345678", "dataset-123456", self.RESULTS, uuid4())
        langfuse._client.create_dataset.assert_not_called()

    def test_missing_client_is_noop(self):
        with patch(LANGFUSE) as langfuse:
            langfuse.is_enabled = True
            langfuse._client = None
            assert judge_service._push_to_langfuse("run-1", "dataset-1", self.RESULTS, uuid4()) is None

    def test_pushes_items_and_traces(self):
        agent_id = uuid4()
        with patch(LANGFUSE) as langfuse:
            langfuse.is_enabled = True
            client = langfuse._client
            judge_service._push_to_langfuse("run-12345678-rest", "dataset-123456", self.RESULTS, agent_id)

        dataset_name = f"agent-{agent_id}-dataset-"
        client.create_dataset.assert_called_once_with(name=dataset_name)
        assert client.create_dataset_item.call_count == 2
        client.create_dataset_item.assert_any_call(dataset_name=dataset_name, input="q1", expected_output="e1")
        trace = client.create_trace.call_args_list[0].kwargs
        assert trace["name"] == "eval-run-1234"
        assert trace["output"] == "a1"
        assert trace["metadata"] == {"score": 0.9, "passed": 1, "run_id": "run-12345678-rest"}
        client.create_dataset_item.return_value.link.assert_any_call("run-12345678-rest", "a2")

    def test_existing_dataset_and_item_errors_do_not_stop_the_push(self):
        with patch(LANGFUSE) as langfuse:
            langfuse.is_enabled = True
            client = langfuse._client
            client.create_dataset.side_effect = RuntimeError("already exists")
            client.create_dataset_item.side_effect = [RuntimeError("bad item"), MagicMock()]
            judge_service._push_to_langfuse("run-12345678", "dataset-123456", self.RESULTS, uuid4())

        assert client.create_dataset_item.call_count == 2
        assert client.create_trace.call_count == 1

    def test_unexpected_error_is_swallowed(self):
        class Broken:
            @property
            def is_enabled(self):
                raise RuntimeError("langfuse exploded")

        with patch(LANGFUSE, Broken()), patch.object(judge_service.logger, "warning") as warn:
            judge_service._push_to_langfuse("run-1", "dataset-1", self.RESULTS, uuid4())
        warn.assert_called_once()


class TestRunQueries:
    async def test_get_run_owned(self, es):
        tenant_id = uuid4()
        doc = {"run_id": "r1", "tenant_id": str(tenant_id)}
        es.get.return_value = {"_source": doc}
        assert await judge_service.get_run(run_id="r1", tenant_id=tenant_id) == doc
        es.get.assert_awaited_once_with(index=RUNS_INDEX, id="run:r1")

    async def test_get_run_other_tenant(self, es):
        es.get.return_value = {"_source": {"tenant_id": str(uuid4())}}
        assert await judge_service.get_run(run_id="r1", tenant_id=uuid4()) is None

    async def test_get_run_not_found(self, es):
        es.get.side_effect = _not_found()
        assert await judge_service.get_run(run_id="r1", tenant_id=uuid4()) is None

    async def test_list_runs(self, es):
        agent_id, tenant_id = uuid4(), uuid4()
        es.search.return_value = {"hits": {"hits": [{"_source": {"run_id": "r1"}}]}}

        assert await judge_service.list_runs(agent_id=agent_id, tenant_id=tenant_id) == [{"run_id": "r1"}]
        filters = es.search.call_args.kwargs["body"]["query"]["bool"]["filter"]
        assert {"term": {"agent_id.keyword": str(agent_id)}} in filters
        assert {"term": {"tenant_id.keyword": str(tenant_id)}} in filters
        assert {"term": {"doc_type.keyword": "run"}} in filters

    async def test_list_runs_missing_index(self, es):
        es.search.side_effect = _not_found()
        assert await judge_service.list_runs(agent_id=uuid4(), tenant_id=uuid4()) == []

    async def test_get_run_results(self, es):
        tenant_id = uuid4()
        es.search.return_value = {"hits": {"hits": [{"_source": {"case_id": "c1"}}, {"_source": {"case_id": "c2"}}]}}

        results = await judge_service.get_run_results(run_id="r1", tenant_id=tenant_id)

        assert results == [{"case_id": "c1"}, {"case_id": "c2"}]
        filters = es.search.call_args.kwargs["body"]["query"]["bool"]["filter"]
        assert {"term": {"run_id.keyword": "r1"}} in filters
        assert {"term": {"doc_type.keyword": "result"}} in filters

    async def test_get_run_results_missing_index(self, es):
        es.search.side_effect = _not_found()
        assert await judge_service.get_run_results(run_id="r1", tenant_id=uuid4()) == []
