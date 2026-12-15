"""Coverage tests for src/tasks/load_testing_tasks.py."""

import csv
import io
import json
import sys
import types
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from celery.exceptions import MaxRetriesExceededError

from src.models.load_test import LoadTestStatus
from src.models.monitoring_integration import MonitoringProvider
from src.models.test_result import MetricType
from src.models.test_run import TestRunStatus
from src.tasks import load_testing_tasks as lt

MOD = "src.tasks.load_testing_tasks"
RUN_ID = "11111111-1111-1111-1111-111111111111"


def _file_service_module(file_service):
    """Stand-in for the lazily imported storage module; sys.modules is restored on exit."""
    module = types.ModuleType("src.services.storage.file_service")
    module.get_file_service = MagicMock(return_value=file_service)
    return patch.dict(sys.modules, {"src.services.storage.file_service": module})


def _fn(task):
    """Unbound function behind a bind=True task."""
    return task.run.__func__


def _db(*first_results, all_result=None):
    """Sync session mock whose query chain yields first_results in order."""
    db = MagicMock()
    query = db.query.return_value
    query.filter.return_value = query
    query.order_by.return_value = query
    query.first.side_effect = list(first_results)
    query.all.return_value = all_result if all_result is not None else []
    return db


def _run(**overrides):
    run = MagicMock()
    run.id = uuid.UUID(RUN_ID)
    run.load_test_id = uuid.uuid4()
    run.tenant_id = uuid.uuid4()
    run.status = TestRunStatus.COMPLETED
    run.started_at = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    run.completed_at = datetime(2026, 1, 1, 10, 5, tzinfo=UTC)
    run.duration_seconds = 300
    run.summary_metrics = {"http_reqs": 10, "p95": 1.5, "skipped": None}
    run.peak_vus = 5
    run.total_requests = 10
    run.error_message = None
    run.k6_script = "export default function () {}"
    for key, value in overrides.items():
        setattr(run, key, value)
    return run


class TestExecuteLoadTest:
    def _patches(self, db, executor):
        return (
            patch(f"{MOD}.SessionLocal", return_value=db),
            patch("src.services.load_testing.k6_generator.K6ScriptGenerator"),
            patch("src.services.load_testing.k6_executor.K6Executor", return_value=executor),
            patch(f"{MOD}._publish_event"),
            patch(f"{MOD}._store_metric"),
            patch(f"{MOD}.export_metrics_to_monitoring"),
            patch("asyncio.set_event_loop"),
        )

    def test_success_updates_run_and_triggers_export(self):
        run, load_test = _run(status=TestRunStatus.PENDING), MagicMock()
        db = _db(run, load_test)
        executor = MagicMock()

        async def execute_docker(on_metrics):
            on_metrics({"metric": "vus", "value": 3})
            return {"summary": {"raw": 1}}

        executor.execute_docker = execute_docker
        executor.parse_summary.return_value = {"vus_max": 12, "http_reqs": 340}
        p_session, p_gen, p_exec, p_pub, p_store, p_export, p_loop = self._patches(db, executor)
        with p_session, p_gen as gen, p_exec, p_pub as publish, p_store as store, p_export as export, p_loop:
            gen.return_value.generate.return_value = "SCRIPT"
            result = _fn(lt.execute_load_test)(MagicMock(), RUN_ID)

        assert result == {
            "success": True,
            "test_run_id": RUN_ID,
            "status": "completed",
            "summary_metrics": {"vus_max": 12, "http_reqs": 340},
        }
        assert run.k6_script == "SCRIPT"
        assert run.status == TestRunStatus.COMPLETED
        assert run.peak_vus == 12
        assert run.total_requests == 340
        assert run.error_message is None
        assert load_test.status == LoadTestStatus.READY
        store.assert_called_once_with(db, RUN_ID, {"metric": "vus", "value": 3})
        events = [c.args[1].get("event") for c in publish.call_args_list]
        assert events == ["started", None, "completed"]
        export.delay.assert_called_once_with(RUN_ID)
        db.close.assert_called_once()

    def test_executor_error_marks_run_failed(self):
        run, load_test = _run(status=TestRunStatus.PENDING), MagicMock()
        db = _db(run, load_test)
        executor = MagicMock()
        executor.execute_docker = AsyncMock(return_value={"error": "k6 crashed"})
        p_session, p_gen, p_exec, p_pub, p_store, p_export, p_loop = self._patches(db, executor)
        with p_session, p_gen as gen, p_exec, p_pub, p_store, p_export, p_loop:
            gen.return_value.generate.return_value = "SCRIPT"
            result = _fn(lt.execute_load_test)(MagicMock(), RUN_ID)
        assert result["success"] is True
        assert result["status"] == "failed"
        assert result["summary_metrics"] == {}
        assert run.error_message == "k6 crashed"
        assert run.peak_vus == 0
        executor.parse_summary.assert_not_called()

    def test_missing_test_run_returns_error_and_publishes(self):
        db = _db(None, None)
        with patch(f"{MOD}.SessionLocal", return_value=db), patch(f"{MOD}._publish_event") as publish:
            result = _fn(lt.execute_load_test)(MagicMock(), RUN_ID)
        assert result == {"success": False, "error": f"Test run {RUN_ID} not found"}
        assert publish.call_args.args[1]["event"] == "error"
        db.commit.assert_not_called()
        db.close.assert_called_once()

    def test_missing_load_test_marks_run_failed(self):
        run = _run(status=TestRunStatus.PENDING)
        db = _db(run, None, run, None)
        with patch(f"{MOD}.SessionLocal", return_value=db), patch(f"{MOD}._publish_event"):
            result = _fn(lt.execute_load_test)(MagicMock(), RUN_ID)
        assert result == {"success": False, "error": f"Load test {run.load_test_id} not found"}
        assert run.status == TestRunStatus.FAILED
        assert run.error_message == result["error"]
        db.commit.assert_called_once()

    def test_generator_failure_resets_load_test_to_ready(self):
        run, load_test = _run(status=TestRunStatus.PENDING), MagicMock()
        db = _db(run, load_test, run, load_test)
        with (
            patch(f"{MOD}.SessionLocal", return_value=db),
            patch(f"{MOD}._publish_event"),
            patch("src.services.load_testing.k6_generator.K6ScriptGenerator", side_effect=RuntimeError("bad scenario")),
        ):
            result = _fn(lt.execute_load_test)(MagicMock(), RUN_ID)
        assert result == {"success": False, "error": "bad scenario"}
        assert run.status == TestRunStatus.FAILED
        assert load_test.status == LoadTestStatus.READY

    def test_invalid_uuid_failure_in_cleanup_is_swallowed(self):
        db = _db()
        with patch(f"{MOD}.SessionLocal", return_value=db), patch(f"{MOD}._publish_event") as publish:
            result = _fn(lt.execute_load_test)(MagicMock(), "not-a-uuid")
        assert result["success"] is False
        assert "badly formed" in result["error"]
        publish.assert_called_once()
        db.close.assert_called_once()


class TestCancelLoadTest:
    def test_cancels_and_resets_load_test(self):
        run, load_test = _run(status=TestRunStatus.RUNNING), MagicMock()
        db = _db(run, load_test)
        with (
            patch(f"{MOD}.SessionLocal", return_value=db),
            patch(f"{MOD}._publish_event") as publish,
            patch("subprocess.run") as sub_run,
        ):
            result = _fn(lt.cancel_load_test)(MagicMock(), RUN_ID)
        assert result == {"success": True, "test_run_id": RUN_ID}
        assert sub_run.call_args.args[0] == ["docker", "stop", f"k6-{RUN_ID}"]
        assert run.status == TestRunStatus.CANCELLED
        assert load_test.status == LoadTestStatus.READY
        assert publish.call_args.args[1]["event"] == "cancelled"
        db.commit.assert_called_once()
        db.close.assert_called_once()

    def test_docker_failure_does_not_block_cancellation(self):
        run = _run(status=TestRunStatus.RUNNING, load_test_id=None)
        db = _db(run)
        with (
            patch(f"{MOD}.SessionLocal", return_value=db),
            patch(f"{MOD}._publish_event"),
            patch("subprocess.run", side_effect=FileNotFoundError("docker")),
        ):
            result = _fn(lt.cancel_load_test)(MagicMock(), RUN_ID)
        assert result["success"] is True
        assert run.status == TestRunStatus.CANCELLED

    def test_missing_run(self):
        db = _db(None)
        with patch(f"{MOD}.SessionLocal", return_value=db):
            result = _fn(lt.cancel_load_test)(MagicMock(), RUN_ID)
        assert result == {"success": False, "error": f"Test run {RUN_ID} not found"}
        db.close.assert_called_once()


def _integration(provider, export_settings=None):
    integration = MagicMock()
    integration.id = uuid.uuid4()
    integration.provider = provider
    integration.export_settings = export_settings
    integration.get_config.return_value = {"k": "v"}
    return integration


class TestExportMetricsToMonitoring:
    def test_no_integrations(self):
        db = _db(_run(), all_result=[])
        with patch(f"{MOD}.SessionLocal", return_value=db):
            result = _fn(lt.export_metrics_to_monitoring)(MagicMock(), RUN_ID)
        assert result == {"success": True, "exports": []}
        db.close.assert_called_once()

    def test_dispatches_per_provider_and_records_sync_status(self):
        datadog = _integration(MonitoringProvider.DATADOG, {"auto_export": True})
        otlp = _integration(MonitoringProvider.OPENTELEMETRY)
        grafana = _integration(MonitoringProvider.GRAFANA_CLOUD)
        webhook = _integration(MonitoringProvider.WEBHOOK)
        unsupported = _integration(MonitoringProvider.SLACK)
        disabled = _integration(MonitoringProvider.DATADOG, {"auto_export": False})
        broken = _integration(MonitoringProvider.DATADOG)
        broken.get_config.side_effect = RuntimeError("cannot decrypt")
        run = _run()
        db = _db(run, all_result=[datadog, otlp, grafana, webhook, unsupported, disabled, broken])
        with (
            patch(f"{MOD}.SessionLocal", return_value=db),
            patch(f"{MOD}._export_to_datadog", return_value={"success": True, "metrics_sent": 2}) as dd,
            patch(f"{MOD}._export_to_otlp", return_value={"success": True}) as ot,
            patch(f"{MOD}._export_to_grafana", return_value={"success": False, "error": "HTTP 500"}) as gr,
            patch(f"{MOD}._export_to_webhook", return_value={"success": True}) as wh,
        ):
            result = _fn(lt.export_metrics_to_monitoring)(MagicMock(), RUN_ID)

        assert result["success"] is True
        exports = result["exports"]
        assert [e["provider"] for e in exports] == [
            "datadog",
            "opentelemetry",
            "grafana_cloud",
            "webhook",
            "slack",
            "datadog",
        ]
        assert exports[0]["metrics_sent"] == 2
        assert exports[4]["error"] == f"Unsupported provider: {MonitoringProvider.SLACK}"
        assert exports[5] == {
            "integration_id": str(broken.id),
            "provider": "datadog",
            "success": False,
            "error": "cannot decrypt",
        }
        dd.assert_called_once_with(run, {"k": "v"}, {"auto_export": True})
        ot.assert_called_once()
        gr.assert_called_once()
        wh.assert_called_once()
        assert datadog.sync_status == "success"
        assert grafana.sync_status == "failed"
        assert grafana.sync_error == "HTTP 500"
        disabled.get_config.assert_called_once()
        db.commit.assert_called_once()

    def test_missing_run_retries(self):
        db = _db(None)
        task_self = MagicMock()
        task_self.retry.return_value = RuntimeError("retry-sentinel")
        with patch(f"{MOD}.SessionLocal", return_value=db), pytest.raises(RuntimeError, match="retry-sentinel"):
            _fn(lt.export_metrics_to_monitoring)(task_self, RUN_ID)
        assert str(task_self.retry.call_args.kwargs["exc"]) == f"Test run {RUN_ID} not found"
        db.close.assert_called_once()

    def test_max_retries_returns_error(self):
        db = _db(None)
        task_self = MagicMock()
        task_self.retry.side_effect = MaxRetriesExceededError()
        with patch(f"{MOD}.SessionLocal", return_value=db):
            result = _fn(lt.export_metrics_to_monitoring)(task_self, RUN_ID)
        assert result == {"success": False, "error": f"Test run {RUN_ID} not found"}


class TestGenerateTestReport:
    def _point(self, percentile=None):
        point = MagicMock()
        point.timestamp = datetime(2026, 1, 1, 10, 1, tzinfo=UTC)
        point.metric_type = MetricType.VUS
        point.metric_value = 4.0
        point.percentile = percentile
        point.tags = {"scenario": "a"}
        return point

    def test_json_report_with_time_series_and_script(self):
        run = _run()
        db = _db(run, all_result=[self._point(), self._point(MagicMock(value="p95"))])
        file_service = MagicMock()
        file_service.upload_text_content.return_value = "https://files/report.json"
        with (
            patch(f"{MOD}.SessionLocal", return_value=db),
            _file_service_module(file_service),
        ):
            result = lt.generate_test_report.run(RUN_ID, include_k6_script=True)
        upload = file_service.upload_text_content.call_args.kwargs
        report = json.loads(upload["content"])
        assert report["test_run_id"] == RUN_ID
        assert report["k6_script"] == run.k6_script
        assert report["time_series"][0] == {
            "timestamp": "2026-01-01T10:01:00+00:00",
            "metric_type": "vus",
            "value": 4.0,
            "percentile": None,
            "tags": {"scenario": "a"},
        }
        assert report["time_series"][1]["percentile"] == "p95"
        assert upload["filename"] == f"load-test-report-{RUN_ID}.json"
        assert upload["content_type"] == "application/json"
        assert upload["tenant_id"] == str(run.tenant_id)
        assert result["download_url"] == "https://files/report.json"
        assert result["format"] == "json"
        assert result["file_size"] == len(upload["content"])
        db.close.assert_called_once()

    def test_csv_report_without_time_series(self):
        run = _run(started_at=None, completed_at=None)
        db = _db(run)
        file_service = MagicMock()
        with (
            patch(f"{MOD}.SessionLocal", return_value=db),
            _file_service_module(file_service),
        ):
            result = lt.generate_test_report.run(RUN_ID, format="csv", include_time_series=False)
        upload = file_service.upload_text_content.call_args.kwargs
        assert upload["content_type"] == "text/csv"
        assert upload["filename"].endswith(".csv")
        assert "Test Run Report" in upload["content"]
        assert "Time Series Data" not in upload["content"]
        assert result["format"] == "csv"

    def test_unknown_format_falls_back_to_json(self):
        db = _db(_run())
        file_service = MagicMock()
        with (
            patch(f"{MOD}.SessionLocal", return_value=db),
            _file_service_module(file_service),
        ):
            result = lt.generate_test_report.run(RUN_ID, format="pdf", include_time_series=False)
        upload = file_service.upload_text_content.call_args.kwargs
        assert upload["filename"].endswith(".json")
        assert json.loads(upload["content"])["status"] == "completed"
        assert result["format"] == "pdf"

    def test_missing_run_raises(self):
        db = _db(None)
        with patch(f"{MOD}.SessionLocal", return_value=db), pytest.raises(ValueError, match="not found"):
            lt.generate_test_report.run(RUN_ID)
        db.close.assert_called_once()


class TestCleanupOldTestResults:
    def test_deletes_results_and_runs(self):
        db = MagicMock()
        db.query.return_value.filter.return_value.delete.side_effect = [40, 3]
        with patch(f"{MOD}.SessionLocal", return_value=db):
            result = lt.cleanup_old_test_results.run(days=7)
        assert result == {"success": True, "deleted_results": 40, "deleted_runs": 3}
        db.commit.assert_called_once()
        db.close.assert_called_once()

    def test_failure_rolls_back(self):
        db = MagicMock()
        db.query.return_value.filter.return_value.delete.side_effect = RuntimeError("locked")
        with patch(f"{MOD}.SessionLocal", return_value=db):
            result = lt.cleanup_old_test_results.run()
        assert result == {"success": False, "error": "locked"}
        db.rollback.assert_called_once()
        db.close.assert_called_once()


class TestPublishEvent:
    def test_publishes_json_to_run_channel(self):
        redis = MagicMock()
        with patch("src.config.redis.get_redis", return_value=redis):
            lt._publish_event("abc", {"event": "started"})
        redis.publish.assert_called_once_with("test_run:abc:results", '{"event": "started"}')

    def test_redis_failure_swallowed(self):
        with patch("src.config.redis.get_redis", side_effect=RuntimeError("down")) as get_redis:
            lt._publish_event("abc", {"event": "started"})
        get_redis.assert_called_once()


class _Session:
    """Plain object so hasattr(db, '_metric_count') behaves like a real session."""

    def __init__(self):
        self.added = []
        self.commits = 0

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1


class TestStoreMetric:
    @pytest.mark.parametrize(
        "data",
        [{}, {"metric": "unknown_metric", "value": 1}, {"metric": "vus"}],
    )
    def test_ignores_incomplete_or_unknown_metrics(self, data):
        db = _Session()
        lt._store_metric(db, RUN_ID, data)
        assert db.added == []

    def test_stores_point_with_parsed_timestamp(self):
        db = _Session()
        lt._store_metric(
            db,
            RUN_ID,
            {"metric": "http_req_duration", "value": "12.5", "timestamp": "2026-01-01T00:00:00Z", "tags": {"a": "b"}},
        )
        (row,) = db.added
        assert row.metric_type == MetricType.HTTP_REQ_DURATION
        assert row.metric_value == 12.5
        assert row.timestamp == datetime(2026, 1, 1, tzinfo=UTC)
        assert row.test_run_id == uuid.UUID(RUN_ID)
        assert row.tags == {"a": "b"}
        assert db._metric_count == 1
        assert db.commits == 0

    def test_commits_every_hundred_points(self):
        db = _Session()
        db._metric_count = 99
        explicit = datetime(2026, 2, 2, tzinfo=UTC)
        lt._store_metric(db, RUN_ID, {"metric": "vus", "value": 2, "timestamp": explicit})
        assert db._metric_count == 100
        assert db.commits == 1
        assert db.added[0].timestamp == explicit

    def test_defaults_timestamp_to_now(self):
        db = _Session()
        lt._store_metric(db, RUN_ID, {"metric": "ttft", "value": 0.2})
        assert db.added[0].timestamp.tzinfo is UTC

    def test_bad_value_is_swallowed(self):
        db = _Session()
        lt._store_metric(db, RUN_ID, {"metric": "vus", "value": "not-a-number"})
        assert db.added == []


class TestMonitoringExportRequest:
    def test_returns_response(self):
        response = MagicMock(status_code=200)
        with patch(
            "src.services.security.monitoring_http.monitoring_request", new=AsyncMock(return_value=response)
        ) as req:
            assert lt._monitoring_export_request("POST", "https://x", timeout=5) is response
        req.assert_awaited_once_with("POST", "https://x", timeout=5)

    def test_failure_is_sanitised(self):
        with (
            patch(
                "src.services.security.monitoring_http.monitoring_request",
                new=AsyncMock(side_effect=RuntimeError("internal host 10.0.0.1 refused")),
            ),
            pytest.raises(ValueError, match="Monitoring connection failed") as exc_info,
        ):
            lt._monitoring_export_request("POST", "https://x")
        assert "10.0.0.1" not in str(exc_info.value)


class TestExporters:
    def test_datadog_sends_series(self):
        run = _run()
        with patch(f"{MOD}._monitoring_export_request", return_value=MagicMock(status_code=202)) as req:
            result = lt._export_to_datadog(run, {"api_key": "dd", "site": "datadoghq.eu"}, {"tags": ["env:test"]})
        assert result == {"success": True, "metrics_sent": 2}
        assert req.call_args.args == ("POST", "https://api.datadoghq.eu/api/v1/series")
        assert req.call_args.kwargs["headers"]["DD-API-KEY"] == "dd"
        series = req.call_args.kwargs["json"]["series"]
        assert series[0]["metric"] == "synkora.loadtest.http_reqs"
        assert series[0]["points"] == [[int(run.completed_at.timestamp()), 10.0]]
        assert series[0]["tags"] == ["env:test", f"test_run_id:{run.id}"]

    def test_datadog_http_error(self):
        run = _run(completed_at=None)
        with patch(f"{MOD}._monitoring_export_request", return_value=MagicMock(status_code=403)):
            result = lt._export_to_datadog(run, {}, {})
        assert result == {"success": False, "error": "Monitoring endpoint returned HTTP 403"}

    def test_datadog_no_metrics(self):
        with patch(f"{MOD}._monitoring_export_request") as req:
            result = lt._export_to_datadog(_run(summary_metrics=None), {}, {})
        assert result == {"success": True, "metrics_sent": 0}
        req.assert_not_called()

    @pytest.mark.parametrize(
        ("status", "expected"),
        [(200, {"success": True}), (500, {"success": False, "error": "Monitoring endpoint returned HTTP 500"})],
    )
    def test_otlp(self, status, expected):
        run = _run()
        with patch(f"{MOD}._monitoring_export_request", return_value=MagicMock(status_code=status)) as req:
            result = lt._export_to_otlp(run, {"endpoint": "https://otel", "headers": {"X-Key": "1"}}, {})
        assert result == expected
        assert req.call_args.args == ("POST", "https://otel/v1/metrics")
        assert req.call_args.kwargs["headers"]["X-Key"] == "1"
        metrics = req.call_args.kwargs["json"]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        assert [m["name"] for m in metrics] == ["loadtest.http_reqs", "loadtest.p95"]

    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            (204, {"success": True, "metrics_sent": 2}),
            (401, {"success": False, "error": "Monitoring endpoint returned HTTP 401"}),
        ],
    )
    def test_grafana(self, status, expected):
        run = _run()
        config = {"prometheus_url": "https://prom", "username": "u", "api_key": "k"}
        with patch(f"{MOD}._monitoring_export_request", return_value=MagicMock(status_code=status)) as req:
            result = lt._export_to_grafana(run, config, {"metric_prefix": "my.prefix"})
        assert result == expected
        assert req.call_args.kwargs["auth"] == ("u", "k")
        lines = req.call_args.kwargs["content"].decode().split("\n")
        assert lines[0] == f'my_prefix_http_reqs{{test_run_id="{run.id}"}} 10'

    def test_grafana_no_metrics(self):
        with patch(f"{MOD}._monitoring_export_request") as req:
            result = lt._export_to_grafana(_run(summary_metrics={}), {}, {})
        assert result == {"success": True, "metrics_sent": 0}
        req.assert_not_called()

    @pytest.mark.parametrize(
        ("status", "expected"),
        [(201, {"success": True}), (502, {"success": False, "error": "Monitoring endpoint returned HTTP 502"})],
    )
    def test_webhook(self, status, expected):
        run = _run()
        with patch(f"{MOD}._monitoring_export_request", return_value=MagicMock(status_code=status)) as req:
            result = lt._export_to_webhook(run, {"url": "https://hook", "method": "put"}, {})
        assert result == expected
        assert req.call_args.kwargs["method"] == "PUT"
        assert req.call_args.kwargs["url"] == "https://hook"
        payload = req.call_args.kwargs["json"]
        assert payload["test_run_id"] == RUN_ID
        assert payload["status"] == "completed"
        assert payload["started_at"] == run.started_at.isoformat()

    def test_webhook_rejects_unsafe_method(self):
        with patch(f"{MOD}._monitoring_export_request") as req:
            result = lt._export_to_webhook(_run(), {"url": "https://hook", "method": "GET"}, {})
        assert result == {"success": False, "error": "Unsupported webhook export method"}
        req.assert_not_called()


class TestGenerateCsv:
    def test_includes_summary_metrics_and_time_series(self):
        report = {
            "test_run_id": RUN_ID,
            "status": "completed",
            "started_at": "s",
            "completed_at": "c",
            "duration_seconds": 300,
            "peak_vus": 5,
            "total_requests": 10,
            "summary_metrics": {"p95": 1.5},
            "time_series": [
                {"timestamp": "t1", "metric_type": "vus", "value": 4.0, "percentile": None, "tags": {"a": "b"}},
            ],
        }
        rows = list(csv.reader(io.StringIO(lt._generate_csv(report))))
        assert ["Test Run ID", RUN_ID] in rows
        assert ["p95", "1.5"] in rows
        assert ["timestamp", "metric_type", "value", "percentile", "tags"] in rows
        assert rows[-1] == ["t1", "vus", "4.0", "", '{"a": "b"}']
