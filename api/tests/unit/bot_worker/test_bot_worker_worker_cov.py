"""Additional unit tests for src/bot_worker/worker.py (lifecycle, bot start/stop, background loops)."""

import asyncio
import base64
import json
import sys
import tempfile
import threading
import time
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot_worker.config import BotWorkerConfig
from src.bot_worker.consistent_hash import ConsistentHash
from src.bot_worker.redis_state import BotEvent, BotEventType, BotType
from src.bot_worker.worker import BotWorker
from src.models.slack_bot import SlackBot
from src.models.telegram_bot import TelegramBot
from src.models.whatsapp_bot import WhatsAppBot

MOD = "src.bot_worker.worker"


class _SessionCM:
    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *args):
        return False


@pytest.fixture
def worker():
    config = BotWorkerConfig(worker_id="worker-a", worker_capacity=5, startup_jitter_max=0.0)
    with patch("src.services.agents.agent_manager.AgentManager"):
        w = BotWorker(config=config, redis_client=MagicMock())
    w.redis_state = MagicMock()
    w._health_server = MagicMock()
    w._health_server.start = AsyncMock()
    w._health_server.stop = AsyncMock()
    return w


@pytest.fixture
def db():
    session = MagicMock()
    session.get = AsyncMock(return_value=None)
    session.commit = AsyncMock()
    session.execute = AsyncMock()
    return session


@pytest.fixture
def session_factory(db):
    with patch(f"{MOD}.get_async_session_factory", return_value=lambda: _SessionCM(db)):
        yield db


@pytest.fixture
def no_sleep():
    with patch(f"{MOD}.asyncio.sleep", new=AsyncMock()) as sleep:
        yield sleep


def _own_ring(worker):
    ring = ConsistentHash(replicas=3)
    ring.add_node(worker.worker_id)
    worker._hash_ring = ring


class TestBotCache:
    async def test_returns_fresh_cached_entry_without_db(self, worker):
        worker._bot_cache["b1"] = ({"id": "x"}, time.time())
        with patch(f"{MOD}.get_async_session_factory") as factory:
            assert await worker._get_cached_bot_data("b1", SlackBot) == {"id": "x"}
        factory.assert_not_called()

    async def test_returns_none_when_bot_missing(self, worker, session_factory):
        bot_id = str(uuid.uuid4())
        assert await worker._get_cached_bot_data(bot_id, SlackBot) is None
        assert bot_id not in worker._bot_cache

    async def test_loads_and_caches_slack_bot(self, worker, session_factory):
        bot_id = str(uuid.uuid4())
        bot = MagicMock(bot_name="S", slack_app_id="A1", slack_bot_token="bt", slack_app_token="at", is_active=True)
        session_factory.get.return_value = bot
        # stale entry must be refreshed
        worker._bot_cache[bot_id] = ({"stale": True}, time.time() - 1000)

        data = await worker._get_cached_bot_data(bot_id, SlackBot)

        assert data["bot_name"] == "S"
        assert data["slack_app_id"] == "A1"
        assert data["slack_bot_token"] == "bt"
        assert data["slack_app_token"] == "at"
        assert data["is_active"] is True
        assert worker._bot_cache[bot_id][0] is data
        session_factory.get.assert_awaited_once_with(SlackBot, uuid.UUID(bot_id))

    async def test_loads_telegram_bot_fields(self, worker, session_factory):
        bot_id = str(uuid.uuid4())
        session_factory.get.return_value = MagicMock(bot_name="T", bot_token="tok", bot_username="tg_user")

        data = await worker._get_cached_bot_data(bot_id, TelegramBot)

        assert data["bot_token"] == "tok"
        assert data["bot_username"] == "tg_user"
        assert "slack_app_id" not in data

    async def test_other_bot_class_gets_only_base_fields(self, worker, session_factory):
        bot_id = str(uuid.uuid4())
        session_factory.get.return_value = MagicMock()
        data = await worker._get_cached_bot_data(bot_id, WhatsAppBot)
        assert set(data) == {"id", "agent_id", "is_active"}

    def test_invalidate_removes_entry(self, worker):
        worker._bot_cache["b1"] = ({}, 0.0)
        worker._invalidate_bot_cache("b1")
        worker._invalidate_bot_cache("missing")
        assert worker._bot_cache == {}


class TestProperties:
    def test_state_properties(self, worker):
        assert worker.active_bot_count == 0
        assert worker.is_ready is False
        assert worker.is_shutting_down is False
        assert worker.uptime_seconds == 0.0
        worker._active_bots["a"] = {}
        worker._started_at = time.time() - 10
        worker._is_ready = True
        worker._is_shutting_down = True
        assert worker.active_bot_count == 1
        assert worker.is_ready is True
        assert worker.is_shutting_down is True
        assert worker.uptime_seconds >= 10


class TestStartStop:
    async def test_start_registers_and_spawns_tasks_then_stop_cleans_up(self, worker, no_sleep):
        async def forever():
            await asyncio.Event().wait()

        worker._rebuild_hash_ring = AsyncMock()
        worker._claim_assigned_bots = AsyncMock()
        worker._heartbeat_loop = forever
        worker._event_listener_loop = forever
        worker._command_listener_loop = forever
        worker._dead_worker_check_loop = AsyncMock()
        worker._stop_all_bots = AsyncMock()
        worker.redis_state.get_latest_event_id.return_value = "42-0"

        await worker.start()

        assert worker.is_ready is True
        assert worker._last_event_id == "42-0"
        assert worker._started_at is not None
        worker._health_server.start.assert_awaited_once()
        worker.redis_state.register_worker.assert_called_once_with("worker-a", 5)
        worker._rebuild_hash_ring.assert_awaited_once()
        worker._claim_assigned_bots.assert_awaited_once()
        tasks = [
            worker._heartbeat_task,
            worker._event_listener_task,
            worker._command_listener_task,
            worker._dead_worker_check_task,
        ]
        assert all(isinstance(t, asyncio.Task) for t in tasks)

        await worker.stop()

        assert worker.is_ready is False
        assert worker.is_shutting_down is True
        assert all(t.done() for t in tasks)
        assert worker._heartbeat_task.cancelled()
        worker._stop_all_bots.assert_awaited_once()
        worker.redis_state.unregister_worker.assert_called_once_with("worker-a")
        worker._health_server.stop.assert_awaited_once()

    async def test_stop_without_tasks(self, worker):
        worker._stop_all_bots = AsyncMock()
        await worker.stop()
        worker._stop_all_bots.assert_awaited_once()
        worker.redis_state.unregister_worker.assert_called_once_with("worker-a")


class TestHashRingAndClaims:
    async def test_rebuild_hash_ring_includes_peers_and_self(self, worker):
        worker.redis_state.get_healthy_workers.return_value = ["worker-b"]
        await worker._rebuild_hash_ring()
        assert "worker-a" in worker._hash_ring
        assert "worker-b" in worker._hash_ring
        assert len(worker._hash_ring) == 2
        worker.redis_state.get_healthy_workers.assert_called_once_with(worker.config.heartbeat_timeout)

    async def test_claim_assigned_bots_starts_each_owned_bot(self, worker, session_factory, no_sleep):
        _own_ring(worker)
        worker._get_all_active_bot_ids = AsyncMock(return_value=["b1", "b2"])
        worker._claim_and_start_bot = AsyncMock(return_value=True)

        await worker._claim_assigned_bots()

        assert sorted(c.args[0] for c in worker._claim_and_start_bot.await_args_list) == ["b1", "b2"]
        assert no_sleep.await_count == 2

    async def test_claim_assigned_bots_stops_when_shutting_down(self, worker, session_factory, no_sleep):
        _own_ring(worker)
        worker._get_all_active_bot_ids = AsyncMock(return_value=["b1"])
        worker._claim_and_start_bot = AsyncMock()
        worker._is_shutting_down = True

        await worker._claim_assigned_bots()

        worker._claim_and_start_bot.assert_not_awaited()

    async def test_claim_and_start_skips_when_lock_lost(self, worker, db):
        worker.redis_state.try_claim_bot_lock.return_value = False
        worker._start_bot = AsyncMock()

        assert await worker._claim_and_start_bot("b1", db) is False

        worker._start_bot.assert_not_awaited()
        worker.redis_state.release_bot_lock.assert_not_called()

    async def test_claim_and_start_releases_lock_after_start(self, worker, db):
        worker.redis_state.try_claim_bot_lock.return_value = True
        worker._start_bot = AsyncMock(return_value=True)

        assert await worker._claim_and_start_bot("b1", db) is True

        worker.redis_state.try_claim_bot_lock.assert_called_once_with("b1", "worker-a")
        worker._start_bot.assert_awaited_once_with("b1", db)
        worker.redis_state.release_bot_lock.assert_called_once_with("b1")

    async def test_claim_and_start_releases_lock_on_error(self, worker, db):
        worker.redis_state.try_claim_bot_lock.return_value = True
        worker._start_bot = AsyncMock(side_effect=RuntimeError("boom"))

        with pytest.raises(RuntimeError):
            await worker._claim_and_start_bot("b1", db)

        worker.redis_state.release_bot_lock.assert_called_once_with("b1")

    async def test_get_all_active_bot_ids_merges_three_bot_types(self, worker, db):
        s1, t1, w1 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        db.execute.side_effect = [[(s1,)], [(t1,)], [(w1,)]]

        assert await worker._get_all_active_bot_ids(db) == [str(s1), str(t1), str(w1)]
        assert db.execute.await_count == 3

    async def test_release_and_orphan_claims(self, worker, session_factory):
        _own_ring(worker)
        worker._active_bots = {"running": {}}
        worker._get_all_active_bot_ids = AsyncMock(
            return_value=["running", "unassigned", "mine", "healthy-peer", "dead-peer"]
        )
        assignments = {
            "unassigned": None,
            "mine": ("worker-a", BotType.SLACK),
            "healthy-peer": ("worker-b", BotType.SLACK),
            "dead-peer": ("worker-dead", BotType.SLACK),
        }
        worker.redis_state.get_bot_assignment.side_effect = lambda b: assignments[b]
        worker.redis_state.get_healthy_workers.return_value = ["worker-a", "worker-b"]
        worker._claim_and_start_bot = AsyncMock(return_value=True)

        await worker._claim_orphaned_bots()

        claimed = sorted(c.args[0] for c in worker._claim_and_start_bot.await_args_list)
        assert claimed == ["dead-peer", "mine", "unassigned"]


class TestStartBot:
    async def test_already_running_returns_true(self, worker, db):
        worker._active_bots["b1"] = {}
        assert await worker._start_bot("b1", db) is True
        db.get.assert_not_awaited()

    async def test_at_capacity_returns_false(self, worker, db):
        worker.capacity = 1
        worker._active_bots["other"] = {}
        assert await worker._start_bot(str(uuid.uuid4()), db) is False
        db.get.assert_not_awaited()

    async def test_dispatches_to_slack(self, worker, db):
        bot = MagicMock()
        db.get.side_effect = [bot]
        worker._start_slack_bot = AsyncMock(return_value=True)
        assert await worker._start_bot(str(uuid.uuid4()), db) is True
        worker._start_slack_bot.assert_awaited_once_with(bot)

    async def test_dispatches_to_telegram(self, worker, db):
        bot = MagicMock()
        db.get.side_effect = [None, bot]
        worker._start_telegram_bot = AsyncMock(return_value=True)
        assert await worker._start_bot(str(uuid.uuid4()), db) is True
        worker._start_telegram_bot.assert_awaited_once_with(bot)

    async def test_dispatches_to_whatsapp_device_link(self, worker, db):
        bot = MagicMock(connection_type="device_link")
        db.get.side_effect = [None, None, bot]
        worker._start_whatsapp_bot = AsyncMock(return_value=True)
        assert await worker._start_bot(str(uuid.uuid4()), db) is True
        worker._start_whatsapp_bot.assert_awaited_once_with(bot)

    async def test_non_device_link_whatsapp_is_not_started(self, worker, db):
        db.get.side_effect = [None, None, MagicMock(connection_type="cloud_api")]
        worker._start_whatsapp_bot = AsyncMock()
        assert await worker._start_bot(str(uuid.uuid4()), db) is False
        worker._start_whatsapp_bot.assert_not_awaited()

    async def test_unknown_bot_returns_false(self, worker, db):
        assert await worker._start_bot(str(uuid.uuid4()), db) is False
        assert db.get.await_count == 3


class TestStartSlackBot:
    @pytest.fixture
    def slack_patches(self):
        handler = MagicMock()
        handler.start_async = AsyncMock()
        web_client = MagicMock()
        web_client.auth_test = AsyncMock(return_value={"team_id": "T1", "team": "Acme"})
        with (
            patch("slack_bolt.adapter.socket_mode.async_handler.AsyncSocketModeHandler", return_value=handler) as h_cls,
            patch("slack_bolt.async_app.AsyncApp") as app_cls,
            patch("slack_sdk.web.async_client.AsyncWebClient", return_value=web_client) as web_cls,
            patch(f"{MOD}.decrypt_value", side_effect=lambda v: f"dec-{v}"),
        ):
            yield {"handler": handler, "h_cls": h_cls, "app_cls": app_cls, "web": web_client, "web_cls": web_cls}

    async def test_starts_and_detects_workspace(self, worker, session_factory, slack_patches):
        slack_bot = MagicMock(
            id=uuid.uuid4(), slack_bot_token="bt", slack_app_token="at", slack_workspace_id=None, bot_name="S"
        )
        db_bot = MagicMock()
        session_factory.get.return_value = db_bot
        worker._register_slack_handlers = MagicMock()
        bot_id = str(slack_bot.id)

        assert await worker._start_slack_bot(slack_bot) is True
        await asyncio.sleep(0)

        slack_patches["web_cls"].assert_called_once_with(token="dec-bt")
        assert slack_bot.slack_workspace_id == "T1"
        assert slack_bot.slack_workspace_name == "Acme"
        slack_patches["app_cls"].assert_called_once_with(token="dec-bt")
        slack_patches["h_cls"].assert_called_once_with(slack_patches["app_cls"].return_value, "dec-at")
        worker._register_slack_handlers.assert_called_once_with(slack_patches["app_cls"].return_value, slack_bot)
        slack_patches["handler"].start_async.assert_awaited_once()
        assert worker._slack_handlers[bot_id] is slack_patches["handler"]
        assert bot_id in worker._slack_tasks
        assert worker._active_bots[bot_id]["type"] == "slack"
        worker.redis_state.assign_bot.assert_called_once_with(bot_id, "worker-a", BotType.SLACK)
        assert db_bot.slack_workspace_id == "T1"
        assert db_bot.assigned_worker_id == "worker-a"
        assert db_bot.connection_status == "connected"
        assert db_bot.worker_connected_at.tzinfo is None
        assert session_factory.commit.await_count == 2

    async def test_workspace_detection_failure_is_non_fatal(self, worker, session_factory, slack_patches):
        slack_patches["web"].auth_test.side_effect = RuntimeError("slack down")
        slack_bot = MagicMock(id=uuid.uuid4(), slack_workspace_id=None, bot_name="S")
        worker._register_slack_handlers = MagicMock()

        assert await worker._start_slack_bot(slack_bot) is True
        await asyncio.sleep(0)

        assert slack_bot.slack_workspace_id is None
        # bot row not found in DB -> nothing committed
        session_factory.commit.assert_not_awaited()

    async def test_known_workspace_skips_auth_test(self, worker, session_factory, slack_patches):
        slack_bot = MagicMock(id=uuid.uuid4(), slack_workspace_id="T9", bot_name="S")
        worker._register_slack_handlers = MagicMock()

        assert await worker._start_slack_bot(slack_bot) is True
        await asyncio.sleep(0)

        slack_patches["web_cls"].assert_not_called()

    async def test_failure_returns_false(self, worker):
        slack_bot = MagicMock(id=uuid.uuid4())
        with patch(f"{MOD}.decrypt_value", side_effect=ValueError("bad key")):
            assert await worker._start_slack_bot(slack_bot) is False
        assert worker._active_bots == {}
        worker.redis_state.assign_bot.assert_not_called()


class TestStartTelegramBot:
    async def test_starts_application(self, worker, session_factory):
        tg_bot = MagicMock(id=uuid.uuid4(), bot_token="tok", bot_name="T")
        bot_id = str(tg_bot.id)
        application = MagicMock()
        application.initialize = AsyncMock()
        db_bot = MagicMock()
        session_factory.get.return_value = db_bot
        worker._register_telegram_handlers = MagicMock()
        worker._run_telegram_polling = AsyncMock()

        with (
            patch("telegram.ext.Application") as app_cls,
            patch(f"{MOD}.decrypt_value", return_value="plain-token"),
        ):
            app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.build.return_value = (
                application
            )
            assert await worker._start_telegram_bot(tg_bot) is True
            await asyncio.sleep(0)

        app_cls.builder.return_value.token.assert_called_once_with("plain-token")
        application.initialize.assert_awaited_once()
        worker._register_telegram_handlers.assert_called_once_with(application, tg_bot)
        worker._run_telegram_polling.assert_awaited_once_with(application, tg_bot)
        assert worker._telegram_apps[bot_id] is application
        assert worker._active_bots[bot_id]["type"] == "telegram"
        worker.redis_state.assign_bot.assert_called_once_with(bot_id, "worker-a", BotType.TELEGRAM)
        assert db_bot.connection_status == "connected"
        assert db_bot.assigned_worker_id == "worker-a"
        session_factory.commit.assert_awaited_once()

    async def test_missing_db_row_does_not_commit(self, worker, session_factory):
        tg_bot = MagicMock(id=uuid.uuid4())
        application = MagicMock()
        application.initialize = AsyncMock()
        worker._register_telegram_handlers = MagicMock()
        worker._run_telegram_polling = AsyncMock()
        with patch("telegram.ext.Application") as app_cls, patch(f"{MOD}.decrypt_value", return_value="t"):
            app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.build.return_value = (
                application
            )
            assert await worker._start_telegram_bot(tg_bot) is True
            await asyncio.sleep(0)
        session_factory.commit.assert_not_awaited()

    async def test_failure_returns_false(self, worker):
        tg_bot = MagicMock(id=uuid.uuid4())
        with patch(f"{MOD}.decrypt_value", side_effect=ValueError("bad")):
            assert await worker._start_telegram_bot(tg_bot) is False
        assert worker._telegram_apps == {}


class _FakeThread:
    """Records the thread target instead of running it."""

    instances: list["_FakeThread"] = []

    def __init__(self, target=None, daemon=None, name=None):
        self.target = target
        self.daemon = daemon
        self.name = name
        self.started = False
        _FakeThread.instances.append(self)

    def start(self):
        self.started = True


class _FakeNeonizeClient:
    def __init__(self, db_path):
        self.db_path = db_path
        self.handlers = {}
        self.connected = False

    def event(self, ev):
        def deco(fn):
            self.handlers[ev] = fn
            return fn

        return deco

    def connect(self):
        self.connected = True


def _wa_event(from_me=False, chat="123@s.whatsapp.net"):
    evt = MagicMock()
    evt.Info.MessageSource.IsFromMe = from_me
    evt.Info.MessageSource.Chat = chat
    return evt


class TestStartWhatsAppBot:
    @pytest.fixture
    def wa_env(self, monkeypatch, tmp_path):
        _FakeThread.instances = []
        session_dir = tmp_path / "neonize_session"

        def fake_mkdtemp(prefix=""):
            session_dir.mkdir()
            return str(session_dir)

        monkeypatch.setattr(tempfile, "mkdtemp", fake_mkdtemp)
        real_thread = threading.Thread

        def thread_factory(*args, **kwargs):
            # Only intercept the worker's WhatsApp thread; executor threads must stay real.
            if str(kwargs.get("name", "")).startswith("wa-"):
                return _FakeThread(*args, **kwargs)
            return real_thread(*args, **kwargs)

        monkeypatch.setattr(threading, "Thread", thread_factory)

        class MessageEv:
            pass

        clients: list[_FakeNeonizeClient] = []

        def new_client(db_path):
            client = _FakeNeonizeClient(db_path)
            clients.append(client)
            return client

        events_mod = types.ModuleType("neonize.events")
        events_mod.MessageEv = MessageEv
        client_mod = types.ModuleType("neonize.client")
        client_mod.NewClient = new_client
        pkg = types.ModuleType("neonize")
        pkg.events = events_mod
        pkg.client = client_mod
        monkeypatch.setitem(sys.modules, "neonize", pkg)
        monkeypatch.setitem(sys.modules, "neonize.events", events_mod)
        monkeypatch.setitem(sys.modules, "neonize.client", client_mod)

        import src.services.whatsapp.whatsapp_device_link_manager as mgr

        process = MagicMock(return_value="coro-sentinel")
        monkeypatch.setattr(mgr, "_MESSAGE_EV_CANDIDATES", ("MessageEv",))
        monkeypatch.setattr(mgr, "_extract_text", lambda evt: evt.text)
        monkeypatch.setattr(mgr, "_extract_sender_phone", lambda evt: evt.sender)
        monkeypatch.setattr(mgr, "_extract_sender_jid_server", lambda evt: "s.whatsapp.net")
        monkeypatch.setattr(mgr, "_process_message_async", process)
        return types.SimpleNamespace(
            session_dir=session_dir,
            events_mod=events_mod,
            client_mod=client_mod,
            message_ev=MessageEv,
            clients=clients,
            process=process,
            mgr=mgr,
        )

    @staticmethod
    def _bot(payload=b"sqlite-bytes"):
        session = json.dumps({"session_db": base64.b64encode(payload).decode()})
        return MagicMock(id=uuid.uuid4(), agent_id=uuid.uuid4(), session_data=session, bot_name="WA")

    async def test_empty_session_data_returns_false(self, worker):
        with patch(f"{MOD}.decrypt_value", return_value=""):
            assert await worker._start_whatsapp_bot(self._bot()) is False
        assert worker._active_bots == {}

    async def test_unparseable_session_data_returns_false(self, worker):
        with patch(f"{MOD}.decrypt_value", return_value="not-json"):
            assert await worker._start_whatsapp_bot(self._bot()) is False
        assert worker._whatsapp_clients == {}

    async def test_start_writes_session_and_registers(self, worker, session_factory, wa_env):
        bot = self._bot()
        bot_id = str(bot.id)
        db_bot = MagicMock()
        session_factory.get.return_value = db_bot

        with patch(f"{MOD}.decrypt_value", side_effect=lambda v: v):
            assert await worker._start_whatsapp_bot(bot) is True

        assert (wa_env.session_dir / "session.db").read_bytes() == b"sqlite-bytes"
        thread = _FakeThread.instances[0]
        assert thread.started is True
        assert thread.daemon is True
        assert thread.name == f"wa-{bot_id[:8]}"
        assert worker._whatsapp_clients[bot_id]["thread"] is thread
        assert worker._whatsapp_clients[bot_id]["session_dir"] == str(wa_env.session_dir)
        assert worker._active_bots[bot_id]["type"] == "whatsapp"
        worker.redis_state.assign_bot.assert_called_once_with(bot_id, "worker-a", BotType.WHATSAPP)
        assert db_bot.connection_status == "connected"
        session_factory.commit.assert_awaited_once()

    async def test_thread_body_connects_routes_messages_and_cleans_up(self, worker, session_factory, wa_env):
        bot = self._bot()
        bot_id = str(bot.id)
        with patch(f"{MOD}.decrypt_value", side_effect=lambda v: v):
            await worker._start_whatsapp_bot(bot)
        session_factory.commit.assert_not_awaited()  # no DB row found

        _FakeThread.instances[0].target()

        client = wa_env.clients[0]
        assert client.connected is True
        assert client.db_path == str(wa_env.session_dir / "session.db")
        # after the blocking connect() returns the bot is fully torn down
        assert bot_id not in worker._whatsapp_clients
        assert bot_id not in worker._active_bots
        assert not wa_env.session_dir.exists()

        on_message = client.handlers[wa_env.message_ev]
        with patch(f"{MOD}.asyncio.run_coroutine_threadsafe") as run_ts:
            # own message and group/newsletter messages are ignored
            on_message(client, _wa_event(from_me=True))
            on_message(client, _wa_event(chat="555@g.us"))
            on_message(client, _wa_event(chat="555@newsletter"))
            # missing text is ignored
            empty = _wa_event()
            empty.text, empty.sender = "", "15551234"
            on_message(client, empty)
            run_ts.assert_not_called()

            good = _wa_event()
            good.text, good.sender = "hello", "15551234"
            on_message(client, good)

        wa_env.process.assert_called_once_with(client, bot_id, str(bot.agent_id), "15551234", "s.whatsapp.net", "hello")
        run_ts.assert_called_once()
        assert run_ts.call_args.args[0] == "coro-sentinel"

    async def test_message_handler_tolerates_broken_events(self, worker, session_factory, wa_env):
        bot = self._bot()
        with patch(f"{MOD}.decrypt_value", side_effect=lambda v: v):
            await worker._start_whatsapp_bot(bot)
        _FakeThread.instances[0].target()
        on_message = wa_env.clients[0].handlers[wa_env.message_ev]

        class _NoInfo:
            """Event whose Info access fails; text extraction still works."""

            text = "hi"
            sender = "1555"

            @property
            def Info(self):  # noqa: N802
                raise AttributeError("no info")

        with patch(f"{MOD}.asyncio.run_coroutine_threadsafe") as run_ts:
            on_message(wa_env.clients[0], _NoInfo())
            run_ts.assert_called_once()

            # extractor failure is swallowed by the handler's outer guard
            class _Unreadable(_NoInfo):
                @property
                def text(self):
                    raise RuntimeError("bad evt")

            run_ts.reset_mock()
            on_message(wa_env.clients[0], _Unreadable())
            run_ts.assert_not_called()

    async def test_thread_body_without_message_event_class(self, worker, session_factory, wa_env):
        del wa_env.events_mod.MessageEv
        bot = self._bot()
        with patch(f"{MOD}.decrypt_value", side_effect=lambda v: v):
            await worker._start_whatsapp_bot(bot)

        _FakeThread.instances[0].target()

        client = wa_env.clients[0]
        assert client.handlers == {}
        assert client.connected is True

    async def test_thread_body_client_error_still_cleans_up(self, worker, session_factory, wa_env):
        wa_env.client_mod.NewClient = MagicMock(side_effect=RuntimeError("neonize broke"))
        bot = self._bot()
        bot_id = str(bot.id)
        with patch(f"{MOD}.decrypt_value", side_effect=lambda v: v):
            await worker._start_whatsapp_bot(bot)

        _FakeThread.instances[0].target()

        assert bot_id not in worker._whatsapp_clients
        assert bot_id not in worker._active_bots
        assert not wa_env.session_dir.exists()

    async def test_thread_body_import_error_removes_session_dir(self, worker, session_factory, wa_env, monkeypatch):
        monkeypatch.setitem(sys.modules, "neonize.client", None)  # makes the import raise ImportError
        bot = self._bot()
        bot_id = str(bot.id)
        with patch(f"{MOD}.decrypt_value", side_effect=lambda v: v):
            await worker._start_whatsapp_bot(bot)

        _FakeThread.instances[0].target()

        assert wa_env.clients == []
        assert not wa_env.session_dir.exists()
        # early return: tracking entries are left for _stop_bot to clear
        assert bot_id in worker._active_bots


class TestRunTelegramPolling:
    @staticmethod
    def _app():
        app = MagicMock()
        app.start = AsyncMock()
        app.stop = AsyncMock()
        app.shutdown = AsyncMock()
        app.updater.start_polling = AsyncMock()
        app.updater.stop = AsyncMock()
        app.updater.running = True
        app.running = True
        return app

    async def test_polls_until_shutdown_then_cleans_up(self, worker):
        app = self._app()
        tg_bot = MagicMock(id=uuid.uuid4())
        bot_id = str(tg_bot.id)
        worker._active_bots[bot_id] = {"type": "telegram"}
        worker._telegram_apps[bot_id] = app

        async def fake_sleep(_):
            worker._is_shutting_down = True

        with patch(f"{MOD}.asyncio.sleep", new=AsyncMock(side_effect=fake_sleep)) as sleep:
            await worker._run_telegram_polling(app, tg_bot)

        sleep.assert_awaited_once_with(1)
        app.start.assert_awaited_once()
        app.updater.start_polling.assert_awaited_once()
        assert app.updater.start_polling.await_args.kwargs["drop_pending_updates"] is False
        app.updater.stop.assert_awaited_once()
        app.stop.assert_awaited_once()
        app.shutdown.assert_awaited_once()

    async def test_no_cleanup_when_app_already_removed(self, worker):
        app = self._app()
        await worker._run_telegram_polling(app, MagicMock(id=uuid.uuid4()))
        app.start.assert_awaited_once()
        app.shutdown.assert_not_awaited()

    async def test_start_error_and_cleanup_error_are_swallowed(self, worker):
        app = self._app()
        app.start.side_effect = RuntimeError("conflict")
        app.updater.running = False
        app.running = False
        app.shutdown.side_effect = RuntimeError("shutdown failed")
        tg_bot = MagicMock(id=uuid.uuid4())
        worker._telegram_apps[str(tg_bot.id)] = app

        await worker._run_telegram_polling(app, tg_bot)

        app.updater.start_polling.assert_not_awaited()
        app.updater.stop.assert_not_awaited()
        app.stop.assert_not_awaited()
        app.shutdown.assert_awaited_once()


class _FakeSlackApp:
    def __init__(self):
        self.handlers = {}

    def event(self, name):
        def deco(fn):
            self.handlers[name] = fn
            return fn

        return deco


class TestSlackHandlers:
    @pytest.fixture
    def registered(self, worker, session_factory):
        app = _FakeSlackApp()
        slack_bot = MagicMock(id=uuid.uuid4())
        with patch("src.services.slack.slack_socket_service.SlackSocketService") as svc_cls:
            svc_cls.return_value._handle_message = AsyncMock()
            worker._register_slack_handlers(app, slack_bot)
            yield app, slack_bot, svc_cls, session_factory

    async def test_app_mention_dispatches_with_fresh_bot(self, worker, registered):
        app, slack_bot, svc_cls, db = registered
        fresh = MagicMock()
        db.get.return_value = fresh
        say, client = MagicMock(), MagicMock()

        await app.handlers["app_mention"]({"channel": "C1", "user": "U1", "text": "hi", "ts": "1.0"}, say, client)

        db.get.assert_awaited_once_with(SlackBot, slack_bot.id)
        svc_cls.assert_called_once_with(db, agent_manager=worker._shared_agent_manager)
        svc_cls.return_value._handle_message.assert_awaited_once_with(
            slack_bot=fresh,
            channel_id="C1",
            user_id="U1",
            text="hi",
            message_ts="1.0",
            thread_ts=None,
            say=say,
            client=client,
        )

    async def test_app_mention_missing_bot_is_ignored(self, registered):
        app, _, svc_cls, _ = registered
        await app.handlers["app_mention"]({"channel": "C1", "user": "U1", "text": "hi"}, MagicMock(), MagicMock())
        svc_cls.assert_not_called()

    @pytest.mark.parametrize(
        "event",
        [
            {"subtype": "bot_message", "channel": "D1"},
            {"bot_id": "B1", "channel": "D1"},
            {"subtype": "message_changed", "channel": "D1"},
            {"subtype": "channel_join", "channel": "D1"},
            {"channel": "C1", "channel_type": "channel", "user": "U1"},
        ],
    )
    async def test_message_events_that_are_ignored(self, registered, event):
        app, _, svc_cls, db = registered
        await app.handlers["message"](event, MagicMock(), MagicMock())
        db.get.assert_not_awaited()
        svc_cls.assert_not_called()

    async def test_dm_message_dispatches(self, registered):
        app, _, svc_cls, db = registered
        fresh = MagicMock()
        db.get.return_value = fresh
        say, client = MagicMock(), MagicMock()

        await app.handlers["message"]({"channel": "D123", "user": "U1", "ts": "2.0", "thread_ts": "1.5"}, say, client)

        svc_cls.return_value._handle_message.assert_awaited_once_with(
            slack_bot=fresh,
            channel_id="D123",
            user_id="U1",
            text="",
            message_ts="2.0",
            thread_ts="1.5",
            say=say,
            client=client,
        )

    async def test_dm_message_missing_bot_is_ignored(self, registered):
        app, _, svc_cls, db = registered
        await app.handlers["message"]({"channel": "X1", "channel_type": "im", "user": "U1"}, MagicMock(), MagicMock())
        db.get.assert_awaited_once()
        svc_cls.assert_not_called()


def _tg_update(text="hello", is_bot=False):
    update = MagicMock()
    update.message.text = text
    update.message.message_id = 77
    update.effective_chat.id = 10
    update.effective_chat.type = "private"
    update.effective_chat.title = None
    update.effective_user.id = 20
    update.effective_user.username = "bob"
    update.effective_user.first_name = "Bob"
    update.effective_user.last_name = "B"
    update.effective_user.is_bot = is_bot
    return update


class TestTelegramHandlers:
    @pytest.fixture
    def registered(self, worker, session_factory):
        application = MagicMock()
        tg_bot = MagicMock(id=uuid.uuid4())
        with patch("src.services.telegram.telegram_polling_service.TelegramPollingService") as svc_cls:
            svc_cls.return_value._handle_message = AsyncMock()
            worker._register_telegram_handlers(application, tg_bot)
            handlers = [c.args[0] for c in application.add_handler.call_args_list]
            yield handlers, tg_bot, svc_cls, session_factory

    def test_registers_start_command_and_text_handler(self, registered):
        from telegram.ext import CommandHandler, MessageHandler

        handlers, _, _, _ = registered
        assert isinstance(handlers[0], CommandHandler)
        assert "start" in handlers[0].commands
        assert isinstance(handlers[1], MessageHandler)

    async def test_start_command_dispatches(self, worker, registered):
        handlers, tg_bot, svc_cls, db = registered
        fresh = MagicMock()
        db.get.return_value = fresh
        update, context = _tg_update(), MagicMock()

        await handlers[0].callback(update, context)

        db.get.assert_awaited_once_with(TelegramBot, tg_bot.id)
        svc_cls.assert_called_once_with(db, agent_manager=worker._shared_agent_manager)
        kwargs = svc_cls.return_value._handle_message.await_args.kwargs
        assert kwargs["telegram_bot"] is fresh
        assert kwargs["text"] == "/start"
        assert kwargs["is_start_command"] is True
        assert kwargs["chat_id"] == 10
        assert kwargs["user_id"] == 20
        assert kwargs["message_id"] == 77
        assert kwargs["context"] is context

    async def test_start_command_without_message_or_bot(self, registered):
        handlers, _, svc_cls, db = registered
        # bot missing in DB
        await handlers[0].callback(_tg_update(), MagicMock())
        svc_cls.assert_not_called()

        # message absent -> message_id None
        db.get.return_value = MagicMock()
        update = _tg_update()
        update.message = None
        await handlers[0].callback(update, MagicMock())
        assert svc_cls.return_value._handle_message.await_args.kwargs["message_id"] is None

        # no chat -> nothing happens
        svc_cls.return_value._handle_message.reset_mock()
        update = _tg_update()
        update.effective_chat = None
        await handlers[0].callback(update, MagicMock())
        svc_cls.return_value._handle_message.assert_not_awaited()

    async def test_text_message_dispatches(self, registered):
        handlers, _, svc_cls, db = registered
        fresh = MagicMock()
        db.get.return_value = fresh

        await handlers[1].callback(_tg_update(text="what's up"), MagicMock())

        kwargs = svc_cls.return_value._handle_message.await_args.kwargs
        assert kwargs["telegram_bot"] is fresh
        assert kwargs["text"] == "what's up"
        assert kwargs["user_name"] == "bob"
        assert kwargs["message_id"] == 77
        assert "is_start_command" not in kwargs

    async def test_text_message_guards(self, registered):
        handlers, _, svc_cls, db = registered
        callback = handlers[1].callback

        no_text = _tg_update(text=None)
        no_user = _tg_update()
        no_user.effective_user = None
        from_bot = _tg_update(is_bot=True)
        for update in (no_text, no_user, from_bot):
            await callback(update, MagicMock())
        db.get.assert_not_awaited()

        # bot row missing
        await callback(_tg_update(), MagicMock())
        db.get.assert_awaited_once()
        svc_cls.assert_not_called()


class TestStopBot:
    async def test_unknown_bot_is_a_no_op(self, worker):
        assert await worker._stop_bot("nope") is True
        worker.redis_state.unassign_bot.assert_not_called()

    async def test_stops_slack_bot_and_cancels_task(self, worker):
        async def forever():
            await asyncio.Event().wait()

        task = asyncio.create_task(forever())
        await asyncio.sleep(0)
        handler = MagicMock()
        handler.close_async = AsyncMock()
        worker._active_bots["s1"] = {"type": "slack"}
        worker._slack_tasks["s1"] = task
        worker._slack_handlers["s1"] = handler

        assert await worker._stop_bot("s1") is True

        assert task.cancelled()
        handler.close_async.assert_awaited_once()
        assert worker._active_bots == {}
        assert worker._slack_handlers == {}
        assert worker._slack_tasks == {}
        worker.redis_state.unassign_bot.assert_called_once_with("s1")

    async def test_slack_close_error_is_ignored(self, worker):
        handler = MagicMock()
        handler.close_async = AsyncMock(side_effect=RuntimeError("socket closed"))
        worker._active_bots["s1"] = {"type": "slack"}
        worker._slack_handlers["s1"] = handler

        assert await worker._stop_bot("s1") is True
        assert "s1" not in worker._active_bots

    async def test_stops_telegram_bot(self, worker):
        app = MagicMock()
        app.updater.running = True
        app.updater.stop = AsyncMock()
        app.running = True
        app.stop = AsyncMock()
        app.shutdown = AsyncMock()
        worker._active_bots["t1"] = {"type": "telegram"}
        worker._telegram_apps["t1"] = app

        assert await worker._stop_bot("t1") is True

        app.updater.stop.assert_awaited_once()
        app.stop.assert_awaited_once()
        app.shutdown.assert_awaited_once()
        assert worker._telegram_apps == {}
        worker.redis_state.unassign_bot.assert_called_once_with("t1")

    async def test_stops_whatsapp_bot_and_removes_session_dir(self, worker, tmp_path):
        session_dir = tmp_path / "wa"
        session_dir.mkdir()
        client = MagicMock()
        client.disconnect.side_effect = RuntimeError("already closed")
        worker._active_bots["w1"] = {"type": "whatsapp"}
        worker._whatsapp_clients["w1"] = {"client": client, "session_dir": str(session_dir)}

        assert await worker._stop_bot("w1") is True

        client.disconnect.assert_called_once()
        assert not session_dir.exists()
        assert worker._whatsapp_clients == {}
        assert worker._active_bots == {}

    async def test_error_still_clears_tracking(self, worker):
        async def forever():
            await asyncio.Event().wait()

        task = asyncio.create_task(forever())
        app = MagicMock()
        app.updater = None
        app.running = False
        app.shutdown = AsyncMock(side_effect=RuntimeError("shutdown failed"))
        worker._active_bots["t1"] = {"type": "telegram"}
        worker._telegram_apps["t1"] = app
        worker._slack_tasks["t1"] = task
        worker._slack_handlers["t1"] = MagicMock()
        worker._whatsapp_clients["t1"] = {}

        assert await worker._stop_bot("t1") is False

        assert worker._active_bots == {}
        assert worker._slack_handlers == {}
        assert worker._slack_tasks == {}
        assert worker._telegram_apps == {}
        assert worker._whatsapp_clients == {}
        worker.redis_state.unassign_bot.assert_not_called()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def test_stop_all_bots(self, worker):
        worker._active_bots = {"a": {"type": "x"}, "b": {"type": "y"}}
        await worker._stop_all_bots()
        assert worker._active_bots == {}
        assert worker.redis_state.unassign_bot.call_count == 2


class TestBackgroundLoops:
    async def test_heartbeat_loop_sends_and_survives_errors(self, worker):
        worker._active_bots["b"] = {}
        worker.redis_state.send_heartbeat.side_effect = [None, RuntimeError("redis down")]
        calls = []

        async def fake_sleep(delay):
            calls.append(delay)
            if len(calls) == 2:
                worker._is_shutting_down = True

        with patch(f"{MOD}.asyncio.sleep", new=AsyncMock(side_effect=fake_sleep)):
            await worker._heartbeat_loop()

        assert worker.redis_state.send_heartbeat.call_count == 2
        worker.redis_state.send_heartbeat.assert_called_with("worker-a", 1)
        assert calls == [worker.config.heartbeat_interval] * 2

    async def test_event_listener_processes_events_and_tracks_last_id(self, worker):
        event = BotEvent(BotEventType.ACTIVATE, "b1", BotType.SLACK, 1.0)
        worker.redis_state.read_bot_events.return_value = [("1-0", event), ("2-0", event)]

        async def handle(_evt):
            if worker._handle_bot_event.await_count == 2:
                worker._is_shutting_down = True

        worker._handle_bot_event = AsyncMock(side_effect=handle)

        await worker._event_listener_loop()

        assert worker._last_event_id == "2-0"
        assert worker._handle_bot_event.await_count == 2
        worker.redis_state.read_bot_events.assert_called_once_with(last_id="0", count=10, block=1000)

    async def test_event_listener_backs_off_on_error(self, worker):
        worker.redis_state.read_bot_events.side_effect = RuntimeError("redis down")

        async def fake_sleep(_):
            worker._is_shutting_down = True

        with patch(f"{MOD}.asyncio.sleep", new=AsyncMock(side_effect=fake_sleep)) as sleep:
            await worker._event_listener_loop()

        sleep.assert_awaited_once_with(1)

    async def test_command_listener_dispatches_messages(self, worker):
        pubsub = MagicMock()
        pubsub.get_message.side_effect = [
            None,
            {"type": "subscribe", "data": 1},
            {"type": "message", "data": json.dumps({"action": "stop_bot", "bot_id": "b1"})},
        ]
        worker.redis_state.subscribe_to_commands.return_value = pubsub

        async def handle(_cmd):
            worker._is_shutting_down = True

        worker._handle_command = AsyncMock(side_effect=handle)

        await worker._command_listener_loop()

        worker.redis_state.subscribe_to_commands.assert_called_once_with("worker-a")
        worker._handle_command.assert_awaited_once_with({"action": "stop_bot", "bot_id": "b1"})
        pubsub.close.assert_called_once()

    async def test_command_listener_backs_off_on_bad_payload(self, worker):
        pubsub = MagicMock()
        pubsub.get_message.return_value = {"type": "message", "data": "{not json"}
        worker.redis_state.subscribe_to_commands.return_value = pubsub
        worker._handle_command = AsyncMock()

        async def fake_sleep(_):
            worker._is_shutting_down = True

        with patch(f"{MOD}.asyncio.sleep", new=AsyncMock(side_effect=fake_sleep)) as sleep:
            await worker._command_listener_loop()

        sleep.assert_awaited_once_with(1)
        worker._handle_command.assert_not_awaited()
        pubsub.close.assert_called_once()

    async def test_dead_worker_loop_unregisters_and_rebalances(self, worker):
        worker.redis_state.get_dead_workers.return_value = ["worker-x", "worker-y"]
        worker._rebuild_hash_ring = AsyncMock()
        worker._claim_orphaned_bots = AsyncMock()

        async def release():
            worker._is_shutting_down = True

        worker._release_unowned_bots = AsyncMock(side_effect=release)

        with patch(f"{MOD}.asyncio.sleep", new=AsyncMock()) as sleep:
            await worker._dead_worker_check_loop()

        sleep.assert_awaited_once_with(15)
        assert sorted(c.args[0] for c in worker.redis_state.unregister_worker.call_args_list) == [
            "worker-x",
            "worker-y",
        ]
        worker._rebuild_hash_ring.assert_awaited_once()
        worker._claim_orphaned_bots.assert_awaited_once()
        worker._release_unowned_bots.assert_awaited_once()

    async def test_dead_worker_loop_survives_errors(self, worker):
        worker.redis_state.get_dead_workers.return_value = []
        worker._claim_orphaned_bots = AsyncMock()
        worker._release_unowned_bots = AsyncMock()

        async def rebuild():
            worker._is_shutting_down = True
            raise RuntimeError("redis down")

        worker._rebuild_hash_ring = AsyncMock(side_effect=rebuild)

        with patch(f"{MOD}.asyncio.sleep", new=AsyncMock()):
            await worker._dead_worker_check_loop()

        worker.redis_state.unregister_worker.assert_not_called()
        worker._claim_orphaned_bots.assert_not_awaited()


class TestHandleBotEvent:
    @staticmethod
    def _event(event_type):
        return BotEvent(event_type, "b1", BotType.TELEGRAM, 1.0)

    @pytest.fixture
    def handlers(self, worker, session_factory):
        worker._claim_and_start_bot = AsyncMock(return_value=True)
        worker._stop_bot = AsyncMock(return_value=True)
        return worker

    async def test_activate_claims_bot(self, handlers, session_factory):
        _own_ring(handlers)
        await handlers._handle_bot_event(self._event(BotEventType.ACTIVATE))
        handlers._claim_and_start_bot.assert_awaited_once_with("b1", session_factory)
        handlers._stop_bot.assert_not_awaited()

    async def test_deactivate_stops_bot(self, handlers):
        _own_ring(handlers)
        await handlers._handle_bot_event(self._event(BotEventType.DEACTIVATE))
        handlers._stop_bot.assert_awaited_once_with("b1")
        handlers._claim_and_start_bot.assert_not_awaited()

    async def test_restart_stops_then_starts(self, handlers, session_factory, no_sleep):
        _own_ring(handlers)
        await handlers._handle_bot_event(self._event(BotEventType.RESTART))
        handlers._stop_bot.assert_awaited_once_with("b1")
        no_sleep.assert_awaited_once_with(1)
        handlers._claim_and_start_bot.assert_awaited_once_with("b1", session_factory)

    async def test_ignores_bots_owned_by_other_workers(self, handlers):
        ring = ConsistentHash(replicas=3)
        ring.add_node("worker-b")
        handlers._hash_ring = ring
        await handlers._handle_bot_event(self._event(BotEventType.ACTIVATE))
        handlers._claim_and_start_bot.assert_not_awaited()

    async def test_empty_ring_is_rebuilt_first(self, handlers):
        handlers.redis_state.get_healthy_workers.return_value = []
        await handlers._handle_bot_event(self._event(BotEventType.ACTIVATE))
        # the rebuild always re-adds this worker, so the event is handled
        assert "worker-a" in handlers._hash_ring
        handlers._claim_and_start_bot.assert_awaited_once()

    async def test_skips_when_ring_still_empty_after_rebuild(self, handlers):
        handlers._rebuild_hash_ring = AsyncMock()
        await handlers._handle_bot_event(self._event(BotEventType.ACTIVATE))
        handlers._rebuild_hash_ring.assert_awaited_once()
        handlers._claim_and_start_bot.assert_not_awaited()
        handlers._stop_bot.assert_not_awaited()


class TestHandleCommand:
    @pytest.fixture
    def handlers(self, worker, session_factory):
        worker._claim_and_start_bot = AsyncMock(return_value=True)
        worker._stop_bot = AsyncMock(return_value=True)
        return worker

    async def test_start_bot(self, handlers, session_factory):
        await handlers._handle_command({"action": "start_bot", "bot_id": "b1"})
        handlers._claim_and_start_bot.assert_awaited_once_with("b1", session_factory)

    async def test_stop_bot(self, handlers):
        await handlers._handle_command({"action": "stop_bot", "bot_id": "b1"})
        handlers._stop_bot.assert_awaited_once_with("b1")
        handlers._claim_and_start_bot.assert_not_awaited()

    async def test_restart_bot(self, handlers, session_factory, no_sleep):
        await handlers._handle_command({"action": "restart_bot", "bot_id": "b1"})
        handlers._stop_bot.assert_awaited_once_with("b1")
        handlers._claim_and_start_bot.assert_awaited_once_with("b1", session_factory)
        no_sleep.assert_awaited_once_with(1)

    @pytest.mark.parametrize("command", [{"action": "dance", "bot_id": "b1"}, {"action": "start_bot"}, {}])
    async def test_unknown_or_incomplete_commands_do_nothing(self, handlers, command):
        await handlers._handle_command(command)
        handlers._stop_bot.assert_not_awaited()
        handlers._claim_and_start_bot.assert_not_awaited()


class TestTelegramConcurrency:
    """A polling bot must not make every user wait for the reply to whoever wrote before them."""

    @pytest.fixture
    def text_handler(self, worker, session_factory):
        running = {"now": 0, "most": 0, "order": []}

        async def handle(**kwargs):
            running["now"] += 1
            running["most"] = max(running["most"], running["now"])
            await asyncio.sleep(0.02)
            running["order"].append(kwargs["text"])
            running["now"] -= 1

        application = MagicMock()
        session_factory.get.return_value = MagicMock()  # the bot row each handler loads on its own session
        with patch("src.services.telegram.telegram_polling_service.TelegramPollingService") as svc_cls:
            svc_cls.return_value._handle_message = AsyncMock(side_effect=handle)
            worker._register_telegram_handlers(application, MagicMock(id=uuid.uuid4()))
            yield application.add_handler.call_args_list[1].args[0].callback, running

    def _update(self, chat_id, text):
        update = _tg_update(text=text)
        update.effective_chat.id = chat_id
        return update

    async def test_different_chats_are_answered_side_by_side(self, text_handler):
        callback, running = text_handler
        await asyncio.gather(*(callback(self._update(chat, f"m{chat}"), MagicMock()) for chat in (1, 2, 3)))
        assert running["most"] == 3

    async def test_messages_from_one_chat_keep_their_order(self, text_handler):
        callback, running = text_handler
        await asyncio.gather(*(callback(self._update(7, f"m{i}"), MagicMock()) for i in range(3)))
        assert running["most"] == 1
        assert running["order"] == ["m0", "m1", "m2"]

    async def test_the_application_is_built_to_handle_updates_concurrently(self, worker, session_factory):
        tg_bot = MagicMock(id=uuid.uuid4())
        worker._register_telegram_handlers = MagicMock()
        worker._run_telegram_polling = AsyncMock()
        application = MagicMock(initialize=AsyncMock())
        with patch("telegram.ext.Application") as app_cls, patch(f"{MOD}.decrypt_value", return_value="t"):
            builder = app_cls.builder.return_value.token.return_value
            builder.concurrent_updates.return_value.build.return_value = application
            await worker._start_telegram_bot(tg_bot)
        builder.concurrent_updates.assert_called_once_with(32)
