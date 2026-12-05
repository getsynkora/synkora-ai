"""Coverage tests for src/bot_worker/health_server.py."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot_worker.health_server import HealthServer


@pytest.fixture
def worker():
    w = MagicMock()
    w.worker_id = "worker-1"
    w.uptime_seconds = 12.3456
    w.is_shutting_down = False
    w.is_ready = True
    w.active_bot_count = 3
    w.capacity = 100
    w._active_bots = {
        "a": {"type": "slack"},
        "b": {"type": "slack"},
        "c": {"type": "telegram"},
    }
    return w


async def test_start_registers_routes_and_starts_site(worker):
    server = HealthServer(worker, port=9999)
    runner = MagicMock()
    runner.setup = AsyncMock()
    site = MagicMock()
    site.start = AsyncMock()

    with (
        patch("src.bot_worker.health_server.web.AppRunner", return_value=runner) as runner_cls,
        patch("src.bot_worker.health_server.web.TCPSite", return_value=site) as site_cls,
    ):
        await server.start()

    runner_cls.assert_called_once_with(server._app)
    runner.setup.assert_awaited_once()
    site_cls.assert_called_once_with(runner, "0.0.0.0", 9999)
    site.start.assert_awaited_once()
    paths = {r.resource.canonical for r in server._app.router.routes()}
    assert {"/healthz", "/readyz", "/metrics"} <= paths


async def test_stop_cleans_up_site_and_runner(worker):
    server = HealthServer(worker)
    server._site = MagicMock(stop=AsyncMock())
    server._runner = MagicMock(cleanup=AsyncMock())

    await server.stop()

    server._site.stop.assert_awaited_once()
    server._runner.cleanup.assert_awaited_once()


async def test_stop_without_start_is_safe(worker):
    server = HealthServer(worker)

    await server.stop()

    assert server._site is None
    assert server._runner is None


async def test_healthz(worker):
    resp = await HealthServer(worker)._healthz(MagicMock())

    assert resp.status == 200
    assert json.loads(resp.text) == {"status": "healthy", "worker_id": "worker-1", "uptime_seconds": 12.3456}


async def test_readyz_ready(worker):
    resp = await HealthServer(worker)._readyz(MagicMock())

    assert resp.status == 200
    assert json.loads(resp.text) == {"status": "ready", "worker_id": "worker-1", "active_bots": 3, "capacity": 100}


async def test_readyz_shutting_down(worker):
    worker.is_shutting_down = True

    resp = await HealthServer(worker)._readyz(MagicMock())

    assert resp.status == 503
    assert json.loads(resp.text)["status"] == "shutting_down"


async def test_readyz_not_ready(worker):
    worker.is_ready = False

    resp = await HealthServer(worker)._readyz(MagicMock())

    assert resp.status == 503
    assert json.loads(resp.text) == {"status": "not_ready", "worker_id": "worker-1"}


async def test_metrics(worker):
    resp = await HealthServer(worker)._metrics(MagicMock())

    assert resp.status == 200
    assert resp.content_type == "text/plain"
    text = resp.text
    assert 'bot_worker_info{worker_id="worker-1"} 1' in text
    assert 'bot_worker_active_bots{worker_id="worker-1"} 3' in text
    assert 'bot_worker_capacity{worker_id="worker-1"} 100' in text
    assert 'bot_worker_uptime_seconds{worker_id="worker-1"} 12.35' in text
    assert 'bot_worker_bots_by_type{worker_id="worker-1",type="slack"} 2' in text
    assert 'bot_worker_bots_by_type{worker_id="worker-1",type="telegram"} 1' in text
    assert text.endswith("\n")
