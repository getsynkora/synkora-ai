"""Unit tests for the K6 executor (subprocesses fully mocked)."""

import json
import os
import subprocess
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.load_testing import k6_executor as mod
from src.services.load_testing.k6_executor import K6Executor, K6ExecutorFactory


def _proc(lines, returncode=0, stderr=b""):
    proc = MagicMock()

    async def _stdout():
        for line in lines:
            yield line

    proc.stdout = _stdout()
    proc.wait = AsyncMock(return_value=returncode)
    proc.returncode = returncode
    proc.stderr.read = AsyncMock(return_value=stderr)
    return proc


def _line(obj):
    return (json.dumps(obj) + "\n").encode()


POINT = {"type": "Point", "metric": "http_reqs", "data": {"time": "t1", "value": 1, "tags": {"a": "b"}}}
METRIC = {"type": "Metric", "metric": "http_reqs", "data": {"type": "counter"}}


@pytest.fixture
def exec_calls():
    calls = {}

    def install(proc):
        async def fake_exec(*cmd, **kwargs):
            calls["cmd"] = list(cmd)
            calls["kwargs"] = kwargs
            return proc

        return patch("asyncio.create_subprocess_exec", fake_exec)

    calls["install"] = install
    return calls


class TestWriteScript:
    def test_writes_script_into_private_dir(self):
        import shutil

        script_dir, script_path = K6Executor(uuid4(), "export default function(){}")._write_script()
        try:
            assert os.path.dirname(script_path) == script_dir
            assert os.path.basename(script_path) == "script.js"
            with open(script_path) as f:
                assert f.read() == "export default function(){}"
        finally:
            shutil.rmtree(script_dir, ignore_errors=True)


class TestExecuteLocal:
    async def test_streams_metrics_and_points(self, exec_calls):
        seen = []
        proc = _proc([_line(METRIC), b"\n", _line(POINT), _line({"type": "Other"}), b"plain log line\n"])
        executor = K6Executor(uuid4(), "script")
        with exec_calls["install"](proc):
            results = await executor.execute_local(on_metrics=seen.append)

        cmd = exec_calls["cmd"]
        assert cmd[:4] == ["k6", "run", "--out", "json=-"]
        assert cmd[4].endswith("script.js")
        assert not os.path.exists(os.path.dirname(cmd[4]))
        assert results["error"] is None
        assert results["summary"] is None
        assert len(results["metrics"]) == 1
        assert results["metrics"][0]["metric"] == "http_reqs"
        assert results["metrics"][0]["data"] == {"type": "counter"}
        assert seen[0] is results["metrics"][0]
        assert seen[1] == {"timestamp": "t1", "metric": "http_reqs", "value": 1, "tags": {"a": "b"}}
        proc.wait.assert_awaited_once()

    async def test_works_without_callback(self, exec_calls):
        executor = K6Executor(uuid4(), "script")
        with exec_calls["install"](_proc([_line(METRIC), _line(POINT), b'{"broken json\n'])):
            results = await executor.execute_local()
        assert len(results["metrics"]) == 1
        assert results["summary"] is None

    async def test_nonzero_exit_reports_stderr(self, exec_calls):
        executor = K6Executor(uuid4(), "script")
        with exec_calls["install"](_proc([], returncode=99, stderr=b"script error")):
            results = await executor.execute_local()
        assert results["error"] == "script error"

    async def test_nonzero_exit_without_stderr(self, exec_calls):
        executor = K6Executor(uuid4(), "script")
        with exec_calls["install"](_proc([], returncode=1, stderr=b"")):
            results = await executor.execute_local()
        assert results["error"] == "Unknown error"

    async def test_cancelled_run_stops_reading_and_ignores_exit_code(self, exec_calls):
        seen = []
        executor = K6Executor(uuid4(), "script")
        executor._cancelled = True
        with exec_calls["install"](_proc([_line(POINT)], returncode=137, stderr=b"killed")):
            results = await executor.execute_local(on_metrics=seen.append)
        assert seen == []
        assert results["error"] is None

    async def test_script_dir_removed_when_spawn_fails(self):
        executor = K6Executor(uuid4(), "script")
        created = {}
        real_write = executor._write_script

        def tracking_write():
            created["dir"], path = real_write()
            return created["dir"], path

        with (
            patch.object(executor, "_write_script", tracking_write),
            patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError("k6"))),
            pytest.raises(FileNotFoundError),
        ):
            await executor.execute_local()
        assert not os.path.exists(created["dir"])


class TestExecuteDocker:
    async def test_streams_points(self, exec_calls):
        seen = []
        run_id = uuid4()
        executor = K6Executor(run_id, "script", docker_image="grafana/k6:1.0")
        proc = _proc([_line(POINT), b"   \n", _line(METRIC), b"{not json\n", b"log\n"])
        with exec_calls["install"](proc), patch.object(mod, "_host_network_enabled", return_value=False):
            results = await executor.execute_docker(on_metrics=seen.append)

        cmd = exec_calls["cmd"]
        assert cmd[:5] == ["docker", "run", "--rm", "--name", f"k6-{run_id}"]
        assert "grafana/k6:1.0" in cmd
        assert "--network" not in cmd
        assert cmd[-1] == "/scripts/script.js"
        assert executor._container_id == f"k6-{run_id}"
        assert seen == [{"timestamp": "t1", "metric": "http_reqs", "value": 1, "tags": {"a": "b"}}]
        assert results == {"metrics": [], "summary": None, "error": None}

    async def test_no_callback(self, exec_calls):
        executor = K6Executor(uuid4(), "script")
        with (
            exec_calls["install"](_proc([_line(POINT)])),
            patch.object(mod, "_host_network_enabled", return_value=True),
        ):
            results = await executor.execute_docker()
        assert results["error"] is None
        assert exec_calls["cmd"][exec_calls["cmd"].index("--network") + 1] == "host"

    async def test_failure_reports_stderr(self, exec_calls):
        executor = K6Executor(uuid4(), "script")
        with (
            exec_calls["install"](_proc([], returncode=125, stderr=b"no such image")),
            patch.object(mod, "_host_network_enabled", return_value=False),
        ):
            results = await executor.execute_docker()
        assert results["error"] == "no such image"

    async def test_failure_without_stderr(self, exec_calls):
        executor = K6Executor(uuid4(), "script")
        with (
            exec_calls["install"](_proc([], returncode=1)),
            patch.object(mod, "_host_network_enabled", return_value=False),
        ):
            results = await executor.execute_docker()
        assert results["error"] == "Unknown error"

    async def test_cancelled_run(self, exec_calls):
        seen = []
        executor = K6Executor(uuid4(), "script")
        executor._cancelled = True
        with (
            exec_calls["install"](_proc([_line(POINT)], returncode=137)),
            patch.object(mod, "_host_network_enabled", return_value=False),
        ):
            results = await executor.execute_docker(on_metrics=seen.append)
        assert seen == []
        assert results["error"] is None


class TestCancel:
    async def test_cancel_without_process(self):
        executor = K6Executor(uuid4(), "script")
        with patch.object(mod.subprocess, "run") as run:
            await executor.cancel()
        assert executor._cancelled is True
        run.assert_not_called()

    async def test_cancel_terminates_process_and_stops_container(self):
        executor = K6Executor(uuid4(), "script")
        executor._process = MagicMock()
        executor._process.wait = AsyncMock(return_value=0)
        executor._container_id = "k6-abc"
        with patch.object(mod.subprocess, "run") as run:
            await executor.cancel()
        executor._process.terminate.assert_called_once_with()
        executor._process.kill.assert_not_called()
        run.assert_called_once_with(["docker", "stop", "k6-abc"], capture_output=True, timeout=10)

    async def test_cancel_kills_process_that_does_not_exit(self):
        executor = K6Executor(uuid4(), "script")
        executor._process = MagicMock()
        with patch.object(mod.asyncio, "wait_for", AsyncMock(side_effect=TimeoutError)):
            await executor.cancel()
        executor._process.terminate.assert_called_once_with()
        executor._process.kill.assert_called_once_with()

    async def test_cancel_tolerates_docker_stop_failure(self):
        executor = K6Executor(uuid4(), "script")
        executor._container_id = "k6-abc"
        with patch.object(mod.subprocess, "run", side_effect=subprocess.TimeoutExpired("docker", 10)) as run:
            await executor.cancel()
        run.assert_called_once()
        assert executor._cancelled is True


class TestParseSummaryAndFactory:
    def test_parse_summary(self):
        summary = {
            "metrics": {
                "http_req_duration": {
                    "values": {"med": 10, "p(95)": 95, "p(99)": 99, "avg": 20, "min": 1, "max": 200},
                },
                "http_reqs": {"values": {"count": 1000, "rate": 33.3}},
                "http_req_failed": {"values": {"rate": 0.02}},
                "vus_max": {"values": {"max": 50}},
                "iterations": {"values": {"count": 900}},
                "ttft": {"values": {"med": 5, "p(95)": 9}},
            }
        }
        parsed = K6Executor(uuid4(), "s").parse_summary(summary)
        assert parsed["http_req_duration_p50"] == 10
        assert parsed["http_req_duration_p95"] == 95
        assert parsed["http_req_duration_p99"] == 99
        assert parsed["http_req_duration_avg"] == 20
        assert parsed["http_req_duration_min"] == 1
        assert parsed["http_req_duration_max"] == 200
        assert parsed["http_reqs"] == 1000
        assert parsed["http_reqs_per_sec"] == 33.3
        assert parsed["http_req_failed"] == 0.02
        assert parsed["vus_max"] == 50
        assert parsed["iterations"] == 900
        assert parsed["ttft_p50"] == 5
        assert parsed["ttft_p95"] == 9
        assert parsed["data_received"] is None
        assert parsed["tokens_per_sec_avg"] is None

    def test_parse_summary_empty(self):
        parsed = K6Executor(uuid4(), "s").parse_summary({})
        assert set(parsed.values()) == {None}
        assert len(parsed) == 16

    def test_factory_creates_executor(self):
        run_id = uuid4()
        executor = K6ExecutorFactory.create(run_id, "script", execution_mode="local", callback_url="http://cb")
        assert isinstance(executor, K6Executor)
        assert executor.test_run_id == run_id
        assert executor.k6_script == "script"
        assert executor.callback_url == "http://cb"
        assert executor.docker_image == "grafana/k6:latest"
