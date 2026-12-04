"""Unit tests for BotDeploymentService (bot lifecycle through the worker pool; Redis and DB mocked)."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import src.services.bot_worker.bot_deployment_service as mod
from src.bot_worker.redis_state import BotEventType, BotType
from src.services.bot_worker.bot_deployment_service import BotDeploymentService

NOW = 1_000_000.0
BOT_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")
TENANT_ID = uuid.UUID("44444444-4444-4444-4444-444444444444")


def _db(*rows):
    """AsyncSession mock whose successive execute() calls yield the given rows."""
    results = []
    for row in rows:
        result = MagicMock()
        result.scalar_one_or_none.return_value = row
        results.append(result)
    db = MagicMock()
    db.execute = AsyncMock(side_effect=results)
    db.commit = AsyncMock()
    return db


@pytest.fixture
def state():
    with patch.object(mod, "BotRedisState") as cls, patch.object(mod.time, "time", return_value=NOW):
        yield cls.return_value


def _service(db=None):
    return BotDeploymentService(db or _db(), MagicMock(), heartbeat_timeout=30)


class TestActivateBot:
    def test_no_healthy_workers(self, state):
        state.get_healthy_workers.return_value = []
        result = _service().activate_bot("bot-1", BotType.SLACK)
        assert result == {"success": False, "error": "No healthy workers available", "bot_id": "bot-1"}
        state.get_healthy_workers.assert_called_once_with(30)
        state.publish_bot_event.assert_not_called()

    def test_publishes_activate_event(self, state):
        state.get_healthy_workers.return_value = ["w1"]
        state.publish_bot_event.return_value = "evt-1"

        result = _service().activate_bot("bot-1", BotType.TELEGRAM)

        assert result == {
            "success": True,
            "bot_id": "bot-1",
            "bot_type": "telegram",
            "assigned_worker": "w1",
            "event_id": "evt-1",
        }
        event = state.publish_bot_event.call_args.args[0]
        assert event.event_type == BotEventType.ACTIVATE
        assert (event.bot_id, event.bot_type, event.timestamp) == ("bot-1", BotType.TELEGRAM, NOW)


@pytest.mark.parametrize(
    ("method", "action", "event_type"),
    [("deactivate_bot", "stop_bot", BotEventType.DEACTIVATE), ("restart_bot", "restart_bot", BotEventType.RESTART)],
)
class TestDeactivateAndRestart:
    def test_assigned_bot_gets_direct_command(self, state, method, action, event_type):
        state.get_bot_assignment.return_value = ("w7", BotType.SLACK)

        result = getattr(_service(), method)("bot-1", BotType.SLACK)

        assert result == {"success": True, "bot_id": "bot-1", "bot_type": "slack"}
        state.send_worker_command.assert_called_once_with("w7", {"action": action, "bot_id": "bot-1"})
        state.publish_bot_event.assert_not_called()

    def test_unassigned_bot_gets_event(self, state, method, action, event_type):
        state.get_bot_assignment.return_value = None

        result = getattr(_service(), method)("bot-1", BotType.WHATSAPP)

        assert result == {"success": True, "bot_id": "bot-1", "bot_type": "whatsapp"}
        state.send_worker_command.assert_not_called()
        event = state.publish_bot_event.call_args.args[0]
        assert (event.event_type, event.bot_id, event.bot_type) == (event_type, "bot-1", BotType.WHATSAPP)


class TestGetBotStatus:
    def test_not_deployed(self, state):
        state.get_bot_assignment.return_value = None
        assert _service().get_bot_status("bot-1") == {
            "bot_id": "bot-1",
            "is_deployed": False,
            "assigned_worker": None,
            "bot_type": None,
        }

    @pytest.mark.parametrize(
        ("worker_info", "healthy"),
        [
            (SimpleNamespace(last_heartbeat=NOW - 5), True),
            (SimpleNamespace(last_heartbeat=NOW - 31), False),
            (None, False),
        ],
    )
    def test_deployed(self, state, worker_info, healthy):
        state.get_bot_assignment.return_value = ("w1", BotType.SLACK)
        state.get_worker_info.return_value = worker_info

        assert _service().get_bot_status("bot-1") == {
            "bot_id": "bot-1",
            "is_deployed": True,
            "assigned_worker": "w1",
            "bot_type": "slack",
            "worker_healthy": healthy,
        }
        state.get_worker_info.assert_called_once_with("w1")


class TestTenantOwnership:
    async def test_get_bot_filters_by_tenant(self, state):
        bot = object()
        db = _db(bot, bot)
        service = _service(db)

        assert await service._get_bot(mod.SlackBot, BOT_ID) is bot
        assert await service._get_bot(mod.SlackBot, BOT_ID, TENANT_ID) is bot

        unscoped, scoped = (str(call.args[0]) for call in db.execute.await_args_list)
        assert "tenant_id =" not in unscoped
        assert "tenant_id =" in scoped

    async def test_belongs_checks_only_requested_type(self, state):
        db = _db(object())
        assert await _service(db).bot_belongs_to_tenant(BOT_ID, TENANT_ID, BotType.TELEGRAM) is True
        assert db.execute.await_count == 1
        assert "telegram_bots" in str(db.execute.await_args.args[0])

    async def test_belongs_searches_all_types(self, state):
        db = _db(None, None, object())
        assert await _service(db).bot_belongs_to_tenant(BOT_ID, TENANT_ID) is True
        assert db.execute.await_count == 3

    async def test_does_not_belong(self, state):
        db = _db(None, None, None)
        assert await _service(db).bot_belongs_to_tenant(BOT_ID, TENANT_ID) is False


ACTIVATE_CASES = [
    ("activate_slack_bot", BotType.SLACK, "Slack bot not found"),
    ("activate_telegram_bot", BotType.TELEGRAM, "Telegram bot not found"),
    ("activate_whatsapp_bot", BotType.WHATSAPP, "WhatsApp bot not found"),
]
DEACTIVATE_CASES = [
    ("deactivate_slack_bot", BotType.SLACK, "Slack bot not found"),
    ("deactivate_telegram_bot", BotType.TELEGRAM, "Telegram bot not found"),
    ("deactivate_whatsapp_bot", BotType.WHATSAPP, "WhatsApp bot not found"),
]


class TestConvenienceMethods:
    @pytest.mark.parametrize(("method", "bot_type", "error"), ACTIVATE_CASES + DEACTIVATE_CASES)
    async def test_bot_not_found(self, state, method, bot_type, error):
        db = _db(None)
        assert await getattr(_service(db), method)(BOT_ID) == {"success": False, "error": error}
        db.commit.assert_not_awaited()
        state.publish_bot_event.assert_not_called()

    @pytest.mark.parametrize(("method", "bot_type", "error"), ACTIVATE_CASES)
    async def test_activate_marks_active_and_publishes(self, state, method, bot_type, error):
        bot = SimpleNamespace(is_active=False)
        db = _db(bot)
        service = _service(db)
        service.activate_bot = MagicMock(return_value={"success": True})

        assert await getattr(service, method)(BOT_ID) == {"success": True}

        assert bot.is_active is True
        db.commit.assert_awaited_once()
        service.activate_bot.assert_called_once_with(str(BOT_ID), bot_type)

    @pytest.mark.parametrize(("method", "bot_type", "error"), DEACTIVATE_CASES)
    async def test_deactivate_marks_disconnected_and_publishes(self, state, method, bot_type, error):
        bot = SimpleNamespace(is_active=True, connection_status="connected", assigned_worker_id="w1")
        db = _db(bot)
        service = _service(db)
        service.deactivate_bot = MagicMock(return_value={"success": True})

        assert await getattr(service, method)(BOT_ID) == {"success": True}

        assert bot.is_active is False
        assert bot.connection_status == "disconnected"
        if bot_type is not BotType.WHATSAPP:
            assert bot.assigned_worker_id is None
        db.commit.assert_awaited_once()
        service.deactivate_bot.assert_called_once_with(str(BOT_ID), bot_type)
