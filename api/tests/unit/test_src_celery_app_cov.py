"""Coverage tests for src/celery_app.py (DLQ + retry signal handlers)."""

import json
import logging
from unittest.mock import MagicMock, patch

import pytest

import src.celery_app as celery_mod


@pytest.fixture
def redis_client():
    with patch("src.config.redis.get_redis") as get_redis:
        yield get_redis.return_value, get_redis


@pytest.fixture
def failure_counter():
    with patch.object(celery_mod, "CELERY_TASK_FAILURES") as counter:
        yield counter


def _fail(sender=None, task_id="t-1", exception=None, args=(1, 2), kwargs=None, einfo="Traceback..."):
    celery_mod.handle_task_failure(
        sender=sender,
        task_id=task_id,
        exception=exception or ValueError("bad input"),
        args=args,
        kwargs=kwargs or {"k": "v"},
        traceback=None,
        einfo=einfo,
    )


class TestHandleTaskFailure:
    def test_stores_failure_record_in_dlq(self, redis_client, failure_counter):
        redis, _ = redis_client
        pipe = redis.pipeline.return_value
        sender = MagicMock()
        sender.name = "tasks.do_work"

        _fail(sender=sender)

        failure_counter.labels.assert_called_once_with(task_name="tasks.do_work")
        failure_counter.labels.return_value.inc.assert_called_once()
        key, mapping = pipe.zadd.call_args.args
        assert key == "celery:dlq"
        (payload, score), *_ = mapping.items()
        record = json.loads(payload)
        assert record["task_id"] == "t-1"
        assert record["task_name"] == "tasks.do_work"
        assert record["args"] == [1, 2]
        assert record["kwargs"] == {"k": "v"}
        assert record["exception_type"] == "ValueError"
        assert record["exception_message"] == "bad input"
        assert record["traceback"] == "Traceback..."
        assert isinstance(score, float)
        pipe.zremrangebyrank.assert_called_once_with("celery:dlq", 0, -(celery_mod.DLQ_MAX_ENTRIES + 1))
        pipe.execute.assert_called_once()

    def test_unknown_sender_no_einfo_and_truncation(self, redis_client, failure_counter):
        redis, _ = redis_client

        _fail(sender=None, exception=RuntimeError("x" * 900), einfo=None, args=(object(),))

        payload = next(iter(redis.pipeline.return_value.zadd.call_args.args[1]))
        record = json.loads(payload)
        assert record["task_name"] == "unknown"
        assert record["traceback"] is None
        assert len(record["exception_message"]) == 500
        # Non-JSON-serialisable args fall back to their string form
        assert isinstance(record["args"], str)
        assert "object object" in record["args"]

    def test_prometheus_failure_does_not_block_dlq_write(self, redis_client, failure_counter):
        redis, _ = redis_client
        failure_counter.labels.side_effect = RuntimeError("prom broken")

        _fail()

        redis.pipeline.return_value.execute.assert_called_once()

    def test_redis_unavailable_returns_without_storing(self, redis_client, failure_counter, caplog):
        _, get_redis = redis_client
        get_redis.return_value = None

        with caplog.at_level(logging.ERROR):
            _fail(task_id="t-9")

        failure_counter.labels.assert_not_called()
        assert "Redis unavailable, cannot store failed task t-9" in caplog.text

    def test_dlq_errors_are_swallowed(self, redis_client, failure_counter, caplog):
        _, get_redis = redis_client
        get_redis.side_effect = ConnectionError("no redis")

        with caplog.at_level(logging.ERROR):
            _fail(task_id="t-7")

        assert "DLQ: Error storing failed task t-7: no redis" in caplog.text


class TestHandleTaskRetry:
    def test_logs_retry_with_attempt_number(self, caplog):
        sender = MagicMock()
        sender.name = "tasks.flaky"
        request = MagicMock(retries=2, id="abc")

        with caplog.at_level(logging.WARNING):
            celery_mod.handle_task_retry(sender=sender, request=request, reason="timeout", einfo=None)

        assert "Celery task retry: tasks.flaky (id=abc, attempt=3): timeout" in caplog.text

    def test_logs_retry_without_sender_or_request(self, caplog):
        with caplog.at_level(logging.WARNING):
            celery_mod.handle_task_retry(sender=None, request=None, reason="boom", einfo=None)

        assert "Celery task retry: unknown (id=unknown, attempt=1): boom" in caplog.text


class TestSafeSerialize:
    def test_json_serialisable_returned_unchanged(self):
        obj = {"a": [1, 2, {"b": None}]}

        assert celery_mod._safe_serialize(obj) is obj

    def test_non_serialisable_stringified_and_truncated(self):
        class Big:
            def __repr__(self):
                return "z" * 5000

        result = celery_mod._safe_serialize(Big())

        assert result == "z" * 1000
