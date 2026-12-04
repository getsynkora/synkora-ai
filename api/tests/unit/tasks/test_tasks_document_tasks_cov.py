"""Coverage tests for src/tasks/document_tasks.py."""

from unittest.mock import patch

import pytest

from src.tasks import document_tasks as doc
from src.tasks.document_tasks import cleanup_old_files, generate_embeddings, index_document, process_document


class _Retry(Exception):
    pass


def test_process_document_returns_placeholder_result():
    assert process_document.run("file-1", "tenant-1") == {"status": "success", "file_id": "file-1", "chunks_created": 0}


def test_process_document_retries_with_backoff_on_error():
    process_document.push_request(retries=2)
    try:
        with (
            patch.object(doc.logger, "info", side_effect=RuntimeError("boom")),
            patch.object(doc.random, "uniform", return_value=7.0),
            patch.object(process_document, "retry", side_effect=_Retry()) as retry,
            pytest.raises(_Retry),
        ):
            process_document.run("file-1", "tenant-1")
    finally:
        process_document.pop_request()
    assert retry.call_args.kwargs["countdown"] == 60 * 4 + 7.0
    assert str(retry.call_args.kwargs["exc"]) == "boom"


def test_generate_embeddings_counts_chunks():
    assert generate_embeddings.run(["a", "b", "c"], "file-1") == {"status": "success", "embeddings_created": 3}


def test_cleanup_old_files_placeholder():
    assert cleanup_old_files.run(days=7) == {"status": "success", "files_deleted": 0}


def test_index_document_returns_file_id():
    assert index_document.run("file-9", "tenant-1") == {"status": "success", "file_id": "file-9"}


@pytest.mark.parametrize(
    ("task", "args"),
    [
        (generate_embeddings, (["a"], "file-1")),
        (cleanup_old_files, (30,)),
        (index_document, ("file-1", "tenant-1")),
    ],
)
def test_errors_are_logged_and_reraised(task, args):
    with (
        patch.object(doc.logger, "info", side_effect=RuntimeError("boom")),
        patch.object(doc.logger, "error") as log_error,
        pytest.raises(RuntimeError, match="boom"),
    ):
        task.run(*args)
    log_error.assert_called_once()
    assert "boom" in log_error.call_args.args[0]
