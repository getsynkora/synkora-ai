"""Unit tests for the Company Brain Redis Streams producer."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.company_brain.ingestion.stream_producer import StreamProducer, _stream_key

SETTINGS = "src.config.settings.get_settings"


@pytest.fixture
def redis():
    client = MagicMock()
    client.xadd = AsyncMock()
    client.xlen = AsyncMock(return_value=12)
    client.xpending = AsyncMock(return_value={"pending": 4})
    return client


@pytest.fixture
def producer(redis):
    p = StreamProducer()
    p._redis = redis
    return p


def test_stream_key_lowercases_source_type():
    assert _stream_key(5, "Slack") == "kb_ingest:5:slack"


class TestConfig:
    async def test_get_redis_is_lazy_and_cached(self):
        sentinel = object()
        producer = StreamProducer()
        with patch("src.config.redis.get_redis_async", return_value=sentinel) as factory:
            assert await producer._get_redis() is sentinel
            assert await producer._get_redis() is sentinel
        factory.assert_called_once()

    def test_max_len_from_settings(self):
        with patch(SETTINGS, return_value=SimpleNamespace(company_brain_stream_maxlen=77)):
            assert StreamProducer()._max_len() == 77

    def test_max_len_default(self):
        with patch(SETTINGS, return_value=SimpleNamespace()):
            assert StreamProducer()._max_len() == 500_000

    @pytest.mark.parametrize(("backend", "expected"), [("redis_streams", True), ("celery_only", False)])
    def test_use_streams(self, backend, expected):
        with patch(SETTINGS, return_value=SimpleNamespace(company_brain_queue_backend=backend)):
            assert StreamProducer()._use_streams() is expected


class TestPush:
    async def test_empty_documents(self, producer, redis):
        assert await producer.push(1, "t", "slack", []) == {"queued": 0, "skipped": 0}
        redis.xadd.assert_not_awaited()

    async def test_push_to_stream_counts_failures(self, producer, redis):
        redis.xadd.side_effect = [None, RuntimeError("boom")]
        docs = [{"id": "a", "content": "x"}, {"id": "b", "content": "y"}]
        settings = SimpleNamespace(company_brain_queue_backend="redis_streams", company_brain_stream_maxlen=10)
        with patch(SETTINGS, return_value=settings):
            out = await producer.push(1, "t", "Slack", docs)

        assert out == {"queued": 1, "skipped": 1}
        first = redis.xadd.await_args_list[0]
        assert first.args[0] == "kb_ingest:1:slack"
        assert first.args[1] == {
            "kb_id": "1",
            "tenant_id": "t",
            "source_type": "Slack",
            "payload": json.dumps(docs[0]),
        }
        assert first.kwargs == {"maxlen": 10, "approximate": True}

    async def test_celery_backend_dispatches_task(self, producer, redis):
        docs = [{"id": "a"}, {"id": "b"}]
        with (
            patch(SETTINGS, return_value=SimpleNamespace(company_brain_queue_backend="celery_only")),
            patch("src.tasks.company_brain_tasks.kb_process_batch_task") as task,
        ):
            out = await producer.push(1, "t", "slack", docs)

        assert out == {"queued": 2, "skipped": 0}
        task.delay.assert_called_once_with(kb_id=1, tenant_id="t", source_type="slack", documents=docs)
        redis.xadd.assert_not_awaited()

    async def test_celery_dispatch_failure_marks_all_skipped(self, producer):
        with patch("src.tasks.company_brain_tasks.kb_process_batch_task") as task:
            task.delay.side_effect = RuntimeError("broker down")
            out = await producer._push_via_celery(1, "t", "slack", [{"id": "a"}, {"id": "b"}, {"id": "c"}])
        assert out == {"queued": 0, "skipped": 3}


class TestMonitoring:
    async def test_stream_length(self, producer, redis):
        assert await producer.stream_length(1, "slack") == 12
        redis.xlen.assert_awaited_once_with("kb_ingest:1:slack")

    async def test_stream_length_error(self, producer, redis):
        redis.xlen.side_effect = RuntimeError("boom")
        assert await producer.stream_length(1, "slack") == -1

    async def test_pending_count(self, producer, redis):
        assert await producer.pending_count(1, "slack") == 4
        redis.xpending.assert_awaited_once_with("kb_ingest:1:slack", "kb_embedder")

    async def test_pending_count_non_dict_reply(self, producer, redis):
        redis.xpending.return_value = [0, None, None, []]
        assert await producer.pending_count(1, "slack") == 0

    async def test_pending_count_error(self, producer, redis):
        redis.xpending.side_effect = RuntimeError("boom")
        assert await producer.pending_count(1, "slack") == -1
