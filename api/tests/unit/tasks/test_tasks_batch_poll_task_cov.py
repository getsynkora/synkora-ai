"""Coverage tests for src/tasks/batch_poll_task.py."""

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.tasks import batch_poll_task
from src.tasks.batch_poll_task import _poll_batches_async, _resolve_api_key, poll_llm_batches

GET_CLIENT = "src.services.agents.llm_batch_client.get_batch_client"


class _Retry(Exception):
    pass


@pytest.fixture(autouse=True)
def _clear_event_loop():
    """poll_llm_batches installs (then closes) its own loop as the current one."""
    yield
    asyncio.set_event_loop(None)


def _factory(db):
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


def _db_with_rows(rows):
    db = MagicMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()
    return db


def _row(batch_id="b1", flags=None, **kw):
    base = {"batch_id": batch_id, "batch_status": "pending"} if batch_id else {"batch_status": "pending"}
    return SimpleNamespace(
        id=uuid.uuid4(),
        optimization_flags=base if flags is None else flags,
        provider=kw.get("provider", "openai"),
        model_name="gpt-4o",
        agent_id=uuid.uuid4(),
        input_tokens=0,
        output_tokens=0,
    )


class TestTaskWrapper:
    def test_runs_async_implementation(self):
        with patch.object(batch_poll_task, "_poll_batches_async", new=AsyncMock()) as impl:
            assert poll_llm_batches.run() is None
        impl.assert_awaited_once_with()

    def test_failure_retries_with_countdown(self):
        with (
            patch.object(batch_poll_task, "_poll_batches_async", new=AsyncMock(side_effect=RuntimeError("db"))),
            patch.object(poll_llm_batches, "retry", side_effect=_Retry()) as retry,
            pytest.raises(_Retry),
        ):
            poll_llm_batches.run()
        assert retry.call_args.kwargs["countdown"] == 300
        assert str(retry.call_args.kwargs["exc"]) == "db"


class TestPollBatches:
    async def test_no_pending_rows_returns_without_commit(self):
        db = _db_with_rows([])
        with patch("src.core.database.create_celery_async_session", return_value=_factory(db)):
            await _poll_batches_async()
        db.commit.assert_not_awaited()

    async def test_updates_rows_by_batch_status(self):
        completed = _row("b-done")
        failed = _row("b-failed")
        still_running = _row("b-running")
        no_batch_id = _row(None)
        null_flags = _row(flags=None)
        null_flags.optimization_flags = None
        no_key = _row("b-nokey")
        no_client = _row("b-noclient", provider="unknown")
        broken = _row("b-broken")
        rows = [completed, failed, still_running, no_batch_id, null_flags, no_key, no_client, broken]
        db = _db_with_rows(rows)

        async def resolve(_db, row):
            return None if row is no_key else "sk-key"

        polls = {
            "b-done": (
                "completed",
                [SimpleNamespace(input_tokens=10, output_tokens=4), SimpleNamespace(input_tokens=5, output_tokens=1)],
            ),
            "b-failed": ("expired", None),
            "b-running": ("in_progress", None),
        }

        async def poll(batch_id):
            if batch_id == "b-broken":
                raise RuntimeError("api error")
            return polls[batch_id]

        client = MagicMock()
        client.poll = poll

        def get_client(provider, api_key, model):
            assert (api_key, model) == ("sk-key", "gpt-4o")
            return None if provider == "unknown" else client

        with (
            patch("src.core.database.create_celery_async_session", return_value=_factory(db)),
            patch.object(batch_poll_task, "_resolve_api_key", new=resolve),
            patch(GET_CLIENT, side_effect=get_client),
        ):
            await _poll_batches_async()

        assert (completed.input_tokens, completed.output_tokens) == (15, 5)
        assert completed.optimization_flags == {"batch_id": "b-done", "batch_status": "completed"}
        assert failed.optimization_flags == {"batch_id": "b-failed", "batch_status": "expired"}
        for untouched in (still_running, no_key, no_client, broken):
            assert untouched.optimization_flags["batch_status"] == "pending"
        assert null_flags.optimization_flags is None
        db.commit.assert_awaited_once()


class TestResolveApiKey:
    async def test_no_agent_id(self):
        db = MagicMock()
        db.execute = AsyncMock()
        assert await _resolve_api_key(db, SimpleNamespace(agent_id=None)) is None
        db.execute.assert_not_awaited()

    async def test_decrypts_default_config_key(self):
        db = MagicMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = SimpleNamespace(api_key="enc-key")
        db.execute = AsyncMock(return_value=result)
        with patch("src.services.agents.security.decrypt_value", return_value="plain") as decrypt:
            assert await _resolve_api_key(db, SimpleNamespace(agent_id=uuid.uuid4())) == "plain"
        decrypt.assert_called_once_with("enc-key")

    async def test_no_config_or_empty_key(self):
        db = MagicMock()
        result = MagicMock()
        result.scalar_one_or_none.side_effect = [None, SimpleNamespace(api_key=None)]
        db.execute = AsyncMock(return_value=result)
        row = SimpleNamespace(agent_id=uuid.uuid4())
        assert await _resolve_api_key(db, row) is None
        assert await _resolve_api_key(db, row) is None

    async def test_lookup_error_returns_none(self):
        db = MagicMock()
        db.execute = AsyncMock(side_effect=RuntimeError("db"))
        assert await _resolve_api_key(db, SimpleNamespace(agent_id=uuid.uuid4())) is None
