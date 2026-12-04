"""Serverless invocations expire after 5 minutes; check_task fails closed on unknown ownership."""

import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.execution_backends.base import invocation_timestamp_is_fresh

pytestmark = pytest.mark.unit

SECRET = "test-invocation-secret"


def _event(task_id: str, age_seconds: float) -> dict:
    timestamp = (datetime.now(UTC) - timedelta(seconds=age_seconds)).isoformat()
    signature = hmac.new(SECRET.encode(), f"{task_id}:{timestamp}".encode(), hashlib.sha256).hexdigest()
    return {"task_id": task_id, "task_type": "agent_task", "timestamp": timestamp, "signature": signature}


@pytest.mark.parametrize(
    "age,fresh", [(0, True), (240, True), (-30, True), (301, False), (86400, False), (-600, False)]
)
def test_timestamp_window(age, fresh):
    timestamp = (datetime.now(UTC) - timedelta(seconds=age)).isoformat()
    assert invocation_timestamp_is_fresh(timestamp) is fresh


@pytest.mark.parametrize("value", ["", None, "ts", "2026-04-26T00:00:00", 1714089600, "9999-99-99T00:00:00+00:00"])
def test_malformed_or_naive_timestamps_are_rejected(value):
    assert invocation_timestamp_is_fresh(value) is False


def test_lambda_handler_rejects_replayed_invocation(monkeypatch):
    monkeypatch.setenv("LAMBDA_INVOCATION_SECRET", SECRET)
    from src.handlers.lambda_handler import handler

    with patch("src.tasks.scheduled_tasks.execute_scheduled_task", return_value={"status": "ok"}) as run:
        stale = handler(_event("t-1", 3600), None)
        future = handler(_event("t-1", -3600), None)
        run.assert_not_called()
        fresh = handler(_event("t-1", 5), None)
    assert stale["statusCode"] == 403 and future["statusCode"] == 403
    assert fresh["statusCode"] == 200
    run.assert_called_once_with("t-1")


def test_cloud_run_handler_rejects_replayed_invocation(monkeypatch):
    monkeypatch.setenv("CLOUD_RUN_INVOCATION_SECRET", SECRET)
    from src.handlers.cloud_run_handler import _process_task

    with patch("src.tasks.scheduled_tasks.execute_scheduled_task", return_value={"status": "ok"}) as run:
        old = _event("t-2", 3600)
        status, body = _process_task("t-2", "agent_task", old["timestamp"], old["signature"])
        assert (status, body) == (403, "Invocation expired")
        run.assert_not_called()
        new = _event("t-2", 5)
        status, _ = _process_task("t-2", "agent_task", new["timestamp"], new["signature"])
    assert status == 200


def test_do_functions_handler_rejects_replayed_invocation(monkeypatch):
    monkeypatch.setenv("DO_FUNCTIONS_INVOCATION_SECRET", SECRET)
    monkeypatch.setenv("SYNKORA_DIRECT_EXECUTION", "true")
    from src.handlers.do_functions_handler import main

    with patch("src.tasks.scheduled_tasks.execute_scheduled_task", return_value={"status": "ok"}) as run:
        stale = main(_event("t-3", 3600))
        run.assert_not_called()
        fresh = main(_event("t-3", 5))
    assert stale["statusCode"] == 403
    assert fresh["statusCode"] == 200


# --- check_task ownership ---------------------------------------------------------------------


def _redis(value=None, error: Exception | None = None):
    redis = MagicMock()
    redis.get = AsyncMock(return_value=value, side_effect=error)
    return patch("src.config.redis.get_redis_async", return_value=redis)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [None, "", "other-tenant", b"other-tenant"])
async def test_check_task_denies_when_ownership_is_missing_or_foreign(stored):
    from src.services.agents.internal_tools.spawn_agent_tool import internal_check_task

    with _redis(stored), patch("celery.result.AsyncResult") as async_result:
        result = await internal_check_task(task_id="task-1", tenant_id="tenant-1")
    assert result["success"] is False and result["status"] == "not_found"
    async_result.assert_not_called()


@pytest.mark.asyncio
async def test_check_task_denies_without_tenant_or_when_redis_is_down():
    from src.services.agents.internal_tools.spawn_agent_tool import internal_check_task

    with _redis("tenant-1"), patch("celery.result.AsyncResult") as async_result:
        no_tenant = await internal_check_task(task_id="task-1")
    with _redis(error=ConnectionError("redis down")), patch("celery.result.AsyncResult") as async_result_2:
        redis_down = await internal_check_task(task_id="task-1", tenant_id="tenant-1")
    assert no_tenant["success"] is False and redis_down["success"] is False
    async_result.assert_not_called()
    async_result_2.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["tenant-1", b"tenant-1"])
async def test_check_task_allows_the_owning_tenant(stored):
    from src.services.agents.internal_tools.spawn_agent_tool import internal_check_task

    celery_result = MagicMock(state="SUCCESS")
    celery_result.successful.return_value = True
    celery_result.result = {"success": True, "result": "done"}
    with _redis(stored), patch("celery.result.AsyncResult", return_value=celery_result):
        result = await internal_check_task(task_id="task-1", tenant_id="tenant-1")
    assert result["success"] is True and result["result"] == "done"
