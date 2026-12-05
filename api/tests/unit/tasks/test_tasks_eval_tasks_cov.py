"""Coverage tests for src/tasks/eval_tasks.py."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.config.settings import settings
from src.tasks.eval_tasks import run_eval_dataset_task

AGENT = str(uuid.uuid4())
TENANT = str(uuid.uuid4())
JUDGE = "src.services.eval.judge_service"


def _factory(db):
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


def _run():
    return run_eval_dataset_task.run(run_id="r1", dataset_id="d1", agent_id=AGENT, tenant_id=TENANT)


def test_runs_eval_dataset_with_parsed_ids():
    db = MagicMock()
    with (
        patch("src.core.database.get_async_session_factory", return_value=_factory(db)),
        patch(f"{JUDGE}.run_eval_dataset", new=AsyncMock()) as run_eval,
    ):
        assert _run() is None
    run_eval.assert_awaited_once_with(
        run_id="r1", dataset_id="d1", agent_id=uuid.UUID(AGENT), tenant_id=uuid.UUID(TENANT), db=db
    )


def test_failure_marks_run_failed_in_es_and_reraises():
    es = MagicMock()
    es.update = AsyncMock()
    with (
        patch("src.core.database.get_async_session_factory", return_value=_factory(MagicMock())),
        patch(f"{JUDGE}.run_eval_dataset", new=AsyncMock(side_effect=RuntimeError("judge down"))),
        patch(f"{JUDGE}._get_es_client", new=AsyncMock(return_value=es)),
        pytest.raises(RuntimeError, match="judge down"),
    ):
        _run()
    es.update.assert_awaited_once_with(
        index=settings.agent_eval_runs_index, id="run:r1", body={"doc": {"status": "failed"}}
    )


def test_original_error_raised_even_if_es_update_fails():
    get_es = AsyncMock(side_effect=ConnectionError("es down"))
    with (
        patch("src.core.database.get_async_session_factory", return_value=_factory(MagicMock())),
        patch(f"{JUDGE}.run_eval_dataset", new=AsyncMock(side_effect=RuntimeError("judge down"))),
        patch(f"{JUDGE}._get_es_client", new=get_es),
        pytest.raises(RuntimeError, match="judge down"),
    ):
        _run()
    get_es.assert_awaited_once()
