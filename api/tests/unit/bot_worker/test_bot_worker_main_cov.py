"""Coverage tests for src/bot_worker/main.py."""

import signal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot_worker import main as main_mod


@pytest.fixture
def config():
    cfg = MagicMock()
    cfg.worker_id = "worker-test"
    cfg.worker_capacity = 10
    cfg.health_port = 8080
    return cfg


@pytest.fixture
def worker():
    w = MagicMock()
    w.start = AsyncMock()
    w.stop = AsyncMock()
    w.is_shutting_down = True
    return w


@pytest.fixture
def patched_env(config, worker):
    """Patch every external dependency main() touches."""
    redis_client = MagicMock()
    loop = MagicMock()
    with (
        patch.object(main_mod, "BotWorkerConfig", return_value=config),
        patch.object(main_mod, "BotWorker", return_value=worker) as worker_cls,
        patch.object(main_mod.redis, "from_url", return_value=redis_client) as from_url,
        patch("src.core.database.init_db") as init_db,
        patch("src.services.agents.security.set_encryption_key") as set_key,
        patch.object(main_mod.asyncio, "get_running_loop", return_value=loop),
        patch.object(main_mod.asyncio, "sleep", new_callable=AsyncMock) as sleep,
    ):
        yield {
            "redis": redis_client,
            "from_url": from_url,
            "worker_cls": worker_cls,
            "init_db": init_db,
            "set_key": set_key,
            "loop": loop,
            "sleep": sleep,
        }


async def test_shutdown_stops_worker(worker):
    await main_mod.shutdown(worker, signal.SIGTERM)

    worker.stop.assert_awaited_once()


async def test_handle_signal_schedules_shutdown(worker):
    loop = MagicMock()

    main_mod.handle_signal(worker, loop, signal.SIGINT)

    loop.create_task.assert_called_once()
    coro = loop.create_task.call_args.args[0]
    await coro
    worker.stop.assert_awaited_once()


async def test_main_returns_1_when_redis_unavailable(patched_env, worker):
    patched_env["redis"].ping.side_effect = ConnectionError("down")

    assert await main_mod.main() == 1

    patched_env["init_db"].assert_not_called()
    patched_env["worker_cls"].assert_not_called()


async def test_main_happy_path(patched_env, worker, config):
    assert await main_mod.main() == 0

    assert patched_env["from_url"].call_args.kwargs == {"decode_responses": True, "max_connections": 10}
    patched_env["redis"].ping.assert_called_once()
    patched_env["init_db"].assert_called_once()
    patched_env["set_key"].assert_called_once()
    assert isinstance(patched_env["set_key"].call_args.args[0], bytes)
    patched_env["worker_cls"].assert_called_once_with(config, patched_env["redis"])
    registered = [c.args[0] for c in patched_env["loop"].add_signal_handler.call_args_list]
    assert registered == [signal.SIGTERM, signal.SIGINT]
    worker.start.assert_awaited_once()
    worker.stop.assert_not_awaited()
    patched_env["sleep"].assert_not_awaited()


async def test_main_loops_until_shutdown(patched_env, worker):
    worker.is_shutting_down = False

    async def _flip(_seconds):
        worker.is_shutting_down = True

    patched_env["sleep"].side_effect = _flip

    assert await main_mod.main() == 0
    patched_env["sleep"].assert_awaited_once_with(1)


async def test_main_signal_handler_invokes_handle_signal(patched_env, worker):
    await main_mod.main()

    handler = patched_env["loop"].add_signal_handler.call_args_list[0].args[1]
    with patch.object(main_mod, "shutdown", new=MagicMock(return_value="coro")) as shutdown:
        handler()

    shutdown.assert_called_once_with(worker, signal.SIGTERM)
    patched_env["loop"].create_task.assert_called_once_with("coro")


async def test_main_returns_1_and_stops_worker_on_start_error(patched_env, worker):
    worker.start.side_effect = RuntimeError("boom")

    assert await main_mod.main() == 1
    worker.stop.assert_awaited_once()


def test_run_exits_with_main_exit_code():
    def _fake_run(coro):
        coro.close()
        return 3

    with patch.object(main_mod.asyncio, "run", side_effect=_fake_run), pytest.raises(SystemExit) as exc:
        main_mod.run()

    assert exc.value.code == 3


def test_run_exits_zero_on_keyboard_interrupt():
    def _fake_run(coro):
        coro.close()
        raise KeyboardInterrupt

    with patch.object(main_mod.asyncio, "run", side_effect=_fake_run), pytest.raises(SystemExit) as exc:
        main_mod.run()

    assert exc.value.code == 0
