"""Unit tests for the serverless entry points in src/handlers/."""

import io
import json
from unittest.mock import MagicMock, patch

import pytest

from src.handlers import cloud_run_handler, do_functions_handler, lambda_handler

SECRET = "s" * 40
RUN_TASK = "src.tasks.scheduled_tasks.execute_scheduled_task"
FRESH = "src.services.agents.execution_backends.base.invocation_timestamp_is_fresh"
CR_VERIFY = "src.services.agents.execution_backends.cloud_run_backend.CloudRunBackend.verify_signature"
DO_VERIFY = "src.services.agents.execution_backends.do_functions_backend.DOFunctionsBackend.verify_signature"
LAMBDA_VERIFY = "src.services.agents.execution_backends.lambda_backend.LambdaBackend.verify_signature"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    # Handlers write SYNKORA_DIRECT_EXECUTION into os.environ; registering it here restores it afterwards.
    for name in (
        "SYNKORA_DIRECT_EXECUTION",
        "CLOUD_RUN_INVOCATION_SECRET",
        "DO_FUNCTIONS_INVOCATION_SECRET",
        "LAMBDA_INVOCATION_SECRET",
        "TASK_ID",
        "TASK_TYPE",
        "DISPATCH_TIMESTAMP",
        "INVOCATION_SIGNATURE",
    ):
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# Cloud Run
# ---------------------------------------------------------------------------


class TestCloudRunProcessTask:
    def test_no_secret_fails_closed(self):
        with patch(RUN_TASK) as run:
            assert cloud_run_handler._process_task("t1", "agent_task", "ts", "sig") == (
                503,
                "Invocation secret not configured",
            )
        run.assert_not_called()

    def test_missing_signature(self, monkeypatch):
        monkeypatch.setenv("CLOUD_RUN_INVOCATION_SECRET", SECRET)
        with patch(RUN_TASK) as run:
            assert cloud_run_handler._process_task("t1", "agent_task", "ts", "") == (
                403,
                "Missing invocation signature",
            )
        run.assert_not_called()

    def test_invalid_signature(self, monkeypatch):
        monkeypatch.setenv("CLOUD_RUN_INVOCATION_SECRET", SECRET)
        with patch(CR_VERIFY, return_value=False) as verify, patch(RUN_TASK) as run:
            assert cloud_run_handler._process_task("t1", "agent_task", "ts", "bad") == (
                403,
                "Invalid invocation signature",
            )
        verify.assert_called_once_with("t1", "ts", "bad", SECRET)
        run.assert_not_called()

    def test_stale_timestamp(self, monkeypatch):
        monkeypatch.setenv("CLOUD_RUN_INVOCATION_SECRET", SECRET)
        with patch(CR_VERIFY, return_value=True), patch(FRESH, return_value=False), patch(RUN_TASK) as run:
            assert cloud_run_handler._process_task("t1", "agent_task", "ts", "sig") == (403, "Invocation expired")
        run.assert_not_called()

    def test_success_sets_direct_execution(self, monkeypatch):
        import os

        monkeypatch.setenv("CLOUD_RUN_INVOCATION_SECRET", SECRET)
        with (
            patch(CR_VERIFY, return_value=True),
            patch(FRESH, return_value=True),
            patch(RUN_TASK, return_value={"status": "ok"}) as run,
        ):
            status, body = cloud_run_handler._process_task("t1", "agent_task", "ts", "sig")
            assert os.environ["SYNKORA_DIRECT_EXECUTION"] == "true"
        assert (status, json.loads(body)) == (200, {"status": "ok"})
        run.assert_called_once_with("t1")

    def test_task_failure_returns_500(self, monkeypatch):
        monkeypatch.setenv("CLOUD_RUN_INVOCATION_SECRET", SECRET)
        with (
            patch(CR_VERIFY, return_value=True),
            patch(FRESH, return_value=True),
            patch(RUN_TASK, side_effect=RuntimeError("task blew up")),
        ):
            assert cloud_run_handler._process_task("t1", "agent_task", "ts", "sig") == (500, "task blew up")


def _make_handler(path="/run", body=None, headers=None):
    handler = cloud_run_handler._Handler.__new__(cloud_run_handler._Handler)
    raw = json.dumps(body).encode() if body is not None else b""
    handler.path = path
    handler.headers = {"Content-Length": str(len(raw))} if raw else {}
    if headers:
        handler.headers.update(headers)
    handler.rfile = io.BytesIO(raw)
    handler.wfile = io.BytesIO()
    handler.send_response = MagicMock()
    handler.send_header = MagicMock()
    handler.end_headers = MagicMock()
    return handler


class TestCloudRunHttpHandler:
    def test_unknown_path_is_404(self):
        handler = _make_handler(path="/other")
        with patch.object(cloud_run_handler, "_process_task") as process:
            handler.do_POST()
        handler.send_response.assert_called_once_with(404)
        handler.end_headers.assert_called_once()
        process.assert_not_called()

    def test_missing_fields_is_400(self):
        handler = _make_handler(body={"task_id": "t1"})
        with patch.object(cloud_run_handler, "_process_task") as process:
            handler.do_POST()
        handler.send_response.assert_called_once_with(400)
        assert handler.wfile.getvalue() == b"Missing task_id or task_type"
        process.assert_not_called()

    def test_empty_body_without_env_is_400(self):
        handler = _make_handler()
        handler.do_POST()
        handler.send_response.assert_called_once_with(400)

    def test_body_fields_are_forwarded(self):
        handler = _make_handler(
            body={"task_id": "t1", "task_type": "agent_task", "timestamp": "ts", "signature": "sig"}
        )
        with patch.object(cloud_run_handler, "_process_task", return_value=(200, '{"ok": true}')) as process:
            handler.do_POST()
        process.assert_called_once_with("t1", "agent_task", "ts", "sig")
        handler.send_response.assert_called_once_with(200)
        handler.send_header.assert_called_once_with("Content-Type", "application/json")
        assert handler.wfile.getvalue() == b'{"ok": true}'

    def test_env_fallback_when_body_empty(self, monkeypatch):
        monkeypatch.setenv("TASK_ID", "env-task")
        monkeypatch.setenv("TASK_TYPE", "database_query")
        monkeypatch.setenv("DISPATCH_TIMESTAMP", "env-ts")
        monkeypatch.setenv("INVOCATION_SIGNATURE", "env-sig")
        handler = _make_handler()
        with patch.object(cloud_run_handler, "_process_task", return_value=(403, "Invocation expired")) as process:
            handler.do_POST()
        process.assert_called_once_with("env-task", "database_query", "env-ts", "env-sig")
        handler.send_response.assert_called_once_with(403)
        assert handler.wfile.getvalue() == b"Invocation expired"

    def test_log_message_goes_to_logger(self):
        handler = _make_handler()
        with patch.object(cloud_run_handler.logger, "info") as info:
            handler.log_message("%s -> %d", "POST /run", 200)
        info.assert_called_once_with("POST /run -> 200")


# ---------------------------------------------------------------------------
# DigitalOcean Functions
# ---------------------------------------------------------------------------


def _args(**overrides):
    base = {"task_id": "t1", "task_type": "agent_task", "timestamp": "ts", "signature": "sig"}
    base.update(overrides)
    return base


class TestDoFunctionsMain:
    def test_missing_fields(self):
        out = do_functions_handler.main({"task_id": "t1"})
        assert out == {"statusCode": 400, "body": json.dumps({"error": "Missing required fields"})}

    def test_no_secret_fails_closed(self):
        out = do_functions_handler.main(_args())
        assert out["statusCode"] == 503
        assert json.loads(out["body"]) == {"error": "Invocation secret not configured"}

    def test_missing_signature(self, monkeypatch):
        monkeypatch.setenv("DO_FUNCTIONS_INVOCATION_SECRET", SECRET)
        with patch(RUN_TASK) as run:
            out = do_functions_handler.main(_args(signature=""))
        assert out == {"statusCode": 403, "body": json.dumps({"error": "Missing invocation signature"})}
        run.assert_not_called()

    def test_invalid_signature(self, monkeypatch):
        monkeypatch.setenv("DO_FUNCTIONS_INVOCATION_SECRET", SECRET)
        with patch(DO_VERIFY, return_value=False) as verify, patch(RUN_TASK) as run:
            out = do_functions_handler.main(_args())
        assert out == {"statusCode": 403, "body": json.dumps({"error": "Invalid invocation signature"})}
        verify.assert_called_once_with("t1", "ts", "sig", SECRET)
        run.assert_not_called()

    def test_stale_timestamp(self, monkeypatch):
        monkeypatch.setenv("DO_FUNCTIONS_INVOCATION_SECRET", SECRET)
        with patch(DO_VERIFY, return_value=True), patch(FRESH, return_value=False):
            out = do_functions_handler.main(_args())
        assert out == {"statusCode": 403, "body": json.dumps({"error": "Invocation expired"})}

    def test_refuses_without_direct_execution_flag(self, monkeypatch):
        monkeypatch.setenv("DO_FUNCTIONS_INVOCATION_SECRET", SECRET)
        with patch(DO_VERIFY, return_value=True), patch(FRESH, return_value=True), patch(RUN_TASK) as run:
            out = do_functions_handler.main(_args())
        assert out == {"statusCode": 500, "body": json.dumps({"error": "SYNKORA_DIRECT_EXECUTION not set"})}
        run.assert_not_called()

    def test_success(self, monkeypatch):
        monkeypatch.setenv("DO_FUNCTIONS_INVOCATION_SECRET", SECRET)
        monkeypatch.setenv("SYNKORA_DIRECT_EXECUTION", "true")
        with (
            patch(DO_VERIFY, return_value=True),
            patch(FRESH, return_value=True),
            patch(RUN_TASK, return_value={"status": "done"}) as run,
        ):
            out = do_functions_handler.main(_args())
        assert out == {"statusCode": 200, "body": json.dumps({"status": "done"})}
        run.assert_called_once_with("t1")

    def test_task_failure(self, monkeypatch):
        monkeypatch.setenv("DO_FUNCTIONS_INVOCATION_SECRET", SECRET)
        monkeypatch.setenv("SYNKORA_DIRECT_EXECUTION", "true")
        with (
            patch(DO_VERIFY, return_value=True),
            patch(FRESH, return_value=True),
            patch(RUN_TASK, side_effect=RuntimeError("kaboom")),
        ):
            out = do_functions_handler.main(_args())
        assert out == {"statusCode": 500, "body": json.dumps({"error": "kaboom"})}


# ---------------------------------------------------------------------------
# AWS Lambda
# ---------------------------------------------------------------------------


class TestLambdaHandler:
    def test_missing_fields(self):
        assert lambda_handler.handler({"task_type": "agent_task"}, None) == {
            "statusCode": 400,
            "body": "Missing required fields",
        }

    def test_no_secret_fails_closed(self):
        assert lambda_handler.handler(_args(), None) == {
            "statusCode": 503,
            "body": "Invocation secret not configured",
        }

    def test_missing_signature(self, monkeypatch):
        monkeypatch.setenv("LAMBDA_INVOCATION_SECRET", SECRET)
        with patch(RUN_TASK) as run:
            out = lambda_handler.handler(_args(signature=""), None)
        assert out == {"statusCode": 403, "body": "Missing invocation signature"}
        run.assert_not_called()

    def test_invalid_signature(self, monkeypatch):
        monkeypatch.setenv("LAMBDA_INVOCATION_SECRET", SECRET)
        with patch(LAMBDA_VERIFY, return_value=False) as verify, patch(RUN_TASK) as run:
            out = lambda_handler.handler(_args(), None)
        assert out == {"statusCode": 403, "body": "Invalid invocation signature"}
        verify.assert_called_once_with("t1", "ts", "sig", SECRET)
        run.assert_not_called()

    def test_stale_timestamp(self, monkeypatch):
        monkeypatch.setenv("LAMBDA_INVOCATION_SECRET", SECRET)
        with patch(LAMBDA_VERIFY, return_value=True), patch(FRESH, return_value=False):
            assert lambda_handler.handler(_args(), None) == {"statusCode": 403, "body": "Invocation expired"}

    def test_success_sets_direct_execution(self, monkeypatch):
        import os

        monkeypatch.setenv("LAMBDA_INVOCATION_SECRET", SECRET)
        with (
            patch(LAMBDA_VERIFY, return_value=True),
            patch(FRESH, return_value=True),
            patch(RUN_TASK, return_value={"status": "ok"}) as run,
        ):
            out = lambda_handler.handler(_args(), None)
            assert os.environ["SYNKORA_DIRECT_EXECUTION"] == "true"
        assert out == {"statusCode": 200, "body": json.dumps({"status": "ok"})}
        run.assert_called_once_with("t1")

    def test_task_failure(self, monkeypatch):
        monkeypatch.setenv("LAMBDA_INVOCATION_SECRET", SECRET)
        with (
            patch(LAMBDA_VERIFY, return_value=True),
            patch(FRESH, return_value=True),
            patch(RUN_TASK, side_effect=ValueError("nope")),
        ):
            assert lambda_handler.handler(_args(), None) == {"statusCode": 500, "body": "nope"}
