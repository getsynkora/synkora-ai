"""Unit tests for TelegramBotManager (bot lifecycle operations)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.agent import Agent
from src.models.telegram_bot import TelegramBot
from src.services.telegram import telegram_bot_manager as mod
from src.services.telegram.telegram_bot_manager import TelegramBotManager

VALID = {"success": True, "bot_username": "new_bot", "bot_id": 4242}
INVALID = {"success": False, "error": "Unauthorized"}


def _bot(**overrides):
    bot = MagicMock()
    bot.id = uuid4()
    bot.agent_id = uuid4()
    bot.tenant_id = uuid4()
    bot.bot_name = "Bot"
    bot.bot_username = "old_bot"
    bot.telegram_bot_id = 1
    bot.bot_token = "enc-old"
    bot.use_webhook = False
    bot.webhook_url = None
    bot.webhook_secret = "enc-secret"
    bot.is_active = True
    bot.connection_status = "disconnected"
    bot.last_connected_at = None
    bot.last_error = None
    bot.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    bot.updated_at = datetime(2026, 1, 2, tzinfo=UTC)
    for key, value in overrides.items():
        setattr(bot, key, value)
    return bot


@pytest.fixture
def db():
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    return session


@pytest.fixture
def manager(db):
    with (
        patch.object(mod, "get_redis", return_value=MagicMock()),
        patch.object(mod, "BotDeploymentService") as deployment_cls,
        patch.object(mod, "TelegramWebhookService") as webhook_cls,
    ):
        deployment = MagicMock()
        deployment.activate_telegram_bot = AsyncMock(return_value={"success": True, "assigned_worker": "w1"})
        deployment.deactivate_telegram_bot = AsyncMock(return_value={"success": True})
        deployment_cls.return_value = deployment
        webhook = MagicMock()
        webhook.setup_webhook = AsyncMock(return_value=True)
        webhook.remove_webhook = AsyncMock(return_value=True)
        webhook_cls.return_value = webhook
        yield TelegramBotManager(db, webhook_base_url="https://api.example.com")


@pytest.fixture(autouse=True)
def _no_sleep_and_fake_crypto():
    with (
        patch("asyncio.sleep", AsyncMock()) as sleep,
        patch.object(mod, "encrypt_value", side_effect=lambda v: f"enc:{v}"),
    ):
        yield sleep


class TestCreateBot:
    async def test_creates_bot_with_generated_webhook_secret(self, manager, db):
        agent_id, tenant_id, creator = uuid4(), uuid4(), uuid4()
        with (
            patch.object(mod.TelegramAuth, "validate_token", AsyncMock(return_value=VALID)) as validate,
            patch("src.services.telegram.telegram_webhook_service.generate_webhook_secret", return_value="gen"),
        ):
            bot = await manager.create_bot(agent_id, tenant_id, "My Bot", "123:abc", created_by=creator)

        validate.assert_awaited_once_with("123:abc")
        assert isinstance(bot, TelegramBot)
        assert bot.agent_id == agent_id
        assert bot.tenant_id == tenant_id
        assert bot.bot_name == "My Bot"
        assert bot.bot_username == "new_bot"
        assert bot.telegram_bot_id == 4242
        assert bot.bot_token == "enc:123:abc"
        assert bot.webhook_secret == "enc:gen"
        assert bot.use_webhook is False
        assert bot.connection_status == "disconnected"
        assert bot.created_by == creator
        db.add.assert_called_once_with(bot)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(bot)

    async def test_keeps_supplied_webhook_secret(self, manager):
        with patch.object(mod.TelegramAuth, "validate_token", AsyncMock(return_value=VALID)):
            bot = await manager.create_bot(
                uuid4(), uuid4(), "B", "t", use_webhook=True, webhook_url="https://h/x", webhook_secret="mine"
            )
        assert bot.webhook_secret == "enc:mine"
        assert bot.use_webhook is True
        assert bot.webhook_url == "https://h/x"

    async def test_invalid_token_rolls_back_and_raises(self, manager, db):
        with (
            patch.object(mod.TelegramAuth, "validate_token", AsyncMock(return_value=INVALID)),
            pytest.raises(ValueError, match="Invalid bot token: Unauthorized"),
        ):
            await manager.create_bot(uuid4(), uuid4(), "B", "bad")
        db.rollback.assert_awaited_once()
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_commit_failure_rolls_back_and_raises(self, manager, db):
        db.commit.side_effect = RuntimeError("db down")
        with (
            patch.object(mod.TelegramAuth, "validate_token", AsyncMock(return_value=VALID)),
            pytest.raises(RuntimeError, match="db down"),
        ):
            await manager.create_bot(uuid4(), uuid4(), "B", "t", webhook_secret="s")
        db.rollback.assert_awaited_once()


class TestUpdateBot:
    async def test_not_found_raises_and_rolls_back(self, manager, db):
        db.get.return_value = None
        with pytest.raises(ValueError, match="not found"):
            await manager.update_bot(uuid4(), bot_name="x")
        db.rollback.assert_awaited_once()

    async def test_updates_simple_fields(self, manager, db):
        bot = _bot()
        db.get.return_value = bot
        result = await manager.update_bot(
            bot.id, bot_name="Renamed", use_webhook=True, webhook_url="https://h/w", webhook_secret="s2", is_active=True
        )
        assert result is bot
        assert bot.bot_name == "Renamed"
        assert bot.use_webhook is True
        assert bot.webhook_url == "https://h/w"
        assert bot.webhook_secret == "enc:s2"
        assert bot.is_active is True
        assert bot.bot_token == "enc-old"
        assert bot.updated_at > datetime(2026, 1, 2, tzinfo=UTC)
        manager.deployment_service.deactivate_telegram_bot.assert_not_awaited()
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(bot)

    async def test_empty_webhook_secret_does_not_clear_existing(self, manager, db):
        bot = _bot()
        db.get.return_value = bot
        await manager.update_bot(bot.id, webhook_secret="")
        assert bot.webhook_secret == "enc-secret"

    async def test_token_update_on_running_bot_stops_and_restarts(self, manager, db, _no_sleep_and_fake_crypto):
        bot = _bot(connection_status="connected")
        db.get.return_value = bot
        manager.start_bot = AsyncMock(return_value=True)
        with patch.object(mod.TelegramAuth, "validate_token", AsyncMock(return_value=VALID)):
            result = await manager.update_bot(bot.id, bot_token="999:new")

        assert result is bot
        manager.deployment_service.deactivate_telegram_bot.assert_awaited_once_with(bot.id)
        assert bot.bot_token == "enc:999:new"
        assert bot.bot_username == "new_bot"
        assert bot.telegram_bot_id == 4242
        manager.start_bot.assert_awaited_once_with(bot.id)
        assert _no_sleep_and_fake_crypto.await_count == 2

    async def test_token_update_on_stopped_bot_does_not_restart(self, manager, db):
        bot = _bot()
        db.get.return_value = bot
        manager.start_bot = AsyncMock()
        with patch.object(mod.TelegramAuth, "validate_token", AsyncMock(return_value=VALID)):
            await manager.update_bot(bot.id, bot_token="999:new")
        manager.deployment_service.deactivate_telegram_bot.assert_not_awaited()
        manager.start_bot.assert_not_awaited()
        assert bot.bot_token == "enc:999:new"

    async def test_invalid_new_token_raises_and_keeps_old_token(self, manager, db):
        bot = _bot()
        db.get.return_value = bot
        with (
            patch.object(mod.TelegramAuth, "validate_token", AsyncMock(return_value={"success": False})),
            pytest.raises(ValueError, match="Invalid bot token: Unknown error"),
        ):
            await manager.update_bot(bot.id, bot_token="bad")
        assert bot.bot_token == "enc-old"
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()

    async def test_deactivating_connected_bot_stops_worker(self, manager, db):
        bot = _bot(connection_status="connected")
        db.get.return_value = bot
        await manager.update_bot(bot.id, is_active=False)
        assert bot.is_active is False
        manager.deployment_service.deactivate_telegram_bot.assert_awaited_once_with(bot.id)


class TestDeleteBot:
    async def test_not_found_returns_false(self, manager, db):
        db.get.return_value = None
        assert await manager.delete_bot(uuid4()) is False
        manager.deployment_service.deactivate_telegram_bot.assert_not_awaited()

    async def test_soft_deletes_and_stops_bot(self, manager, db):
        bot = _bot(connection_status="connected", deleted_at=None)
        db.get.return_value = bot
        assert await manager.delete_bot(bot.id) is True
        manager.deployment_service.deactivate_telegram_bot.assert_awaited_once_with(bot.id)
        assert bot.deleted_at is not None
        assert bot.is_active is False
        assert bot.connection_status == "disconnected"
        db.commit.assert_awaited_once()

    async def test_failure_rolls_back_and_returns_false(self, manager, db):
        db.get.return_value = _bot()
        manager.deployment_service.deactivate_telegram_bot.side_effect = RuntimeError("redis down")
        assert await manager.delete_bot(uuid4()) is False
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()


class TestGetAndListBots:
    async def test_get_bot_delegates_to_session(self, manager, db):
        bot = _bot()
        db.get.return_value = bot
        assert await manager.get_bot(bot.id) is bot
        db.get.assert_awaited_once_with(TelegramBot, bot.id)

    async def test_list_bots_applies_all_filters(self, manager, db):
        bots = [_bot(), _bot()]
        result = MagicMock()
        result.scalars.return_value.all.return_value = bots
        db.execute.return_value = result
        tenant_id, agent_id = uuid4(), uuid4()

        assert await manager.list_bots(tenant_id=tenant_id, agent_id=agent_id, is_active=False) == bots

        sql = str(db.execute.await_args.args[0])
        assert "telegram_bots.deleted_at IS NULL" in sql
        assert "telegram_bots.tenant_id =" in sql
        assert "telegram_bots.agent_id =" in sql
        assert "telegram_bots.is_active =" in sql

    async def test_list_bots_without_filters_only_excludes_deleted(self, manager, db):
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        db.execute.return_value = result
        assert await manager.list_bots() == []
        where = str(db.execute.await_args.args[0]).split("WHERE", 1)[1]
        assert "deleted_at IS NULL" in where
        assert "tenant_id" not in where
        assert "is_active" not in where


class TestStartBot:
    async def test_not_found_returns_false(self, manager, db):
        db.get.return_value = None
        assert await manager.start_bot(uuid4()) is False

    async def test_webhook_mode_uses_explicit_base_url(self, manager, db):
        bot = _bot(use_webhook=True)
        db.get.return_value = bot
        assert await manager.start_bot(bot.id, webhook_base_url="https://override.example.com") is True
        manager.webhook_service.setup_webhook.assert_awaited_once_with(bot, "https://override.example.com")
        manager.deployment_service.activate_telegram_bot.assert_not_awaited()

    async def test_webhook_mode_falls_back_to_constructor_base_url(self, manager, db):
        bot = _bot(use_webhook=True)
        db.get.return_value = bot
        manager.webhook_service.setup_webhook.return_value = False
        assert await manager.start_bot(bot.id) is False
        manager.webhook_service.setup_webhook.assert_awaited_once_with(bot, "https://api.example.com")

    async def test_webhook_mode_without_base_url_fails(self, manager, db):
        db.get.return_value = _bot(use_webhook=True)
        manager.webhook_base_url = None
        assert await manager.start_bot(uuid4()) is False
        manager.webhook_service.setup_webhook.assert_not_awaited()

    async def test_polling_mode_activates_via_worker_pool(self, manager, db):
        bot = _bot()
        db.get.return_value = bot
        assert await manager.start_bot(bot.id) is True
        manager.deployment_service.activate_telegram_bot.assert_awaited_once_with(bot.id)

    async def test_polling_mode_activation_failure(self, manager, db):
        db.get.return_value = _bot()
        manager.deployment_service.activate_telegram_bot.return_value = {"success": False, "error": "no workers"}
        assert await manager.start_bot(uuid4()) is False


class TestStopBot:
    async def test_webhook_mode_removes_webhook(self, manager, db):
        bot = _bot(use_webhook=True)
        db.get.return_value = bot
        manager.webhook_service.remove_webhook.return_value = True
        assert await manager.stop_bot(bot.id) is True
        manager.webhook_service.remove_webhook.assert_awaited_once_with(bot)
        manager.deployment_service.deactivate_telegram_bot.assert_not_awaited()

    async def test_polling_mode_deactivates(self, manager, db):
        bot = _bot()
        db.get.return_value = bot
        assert await manager.stop_bot(bot.id) is True
        manager.deployment_service.deactivate_telegram_bot.assert_awaited_once_with(bot.id)

    async def test_polling_mode_result_without_success_is_false(self, manager, db):
        db.get.return_value = None
        manager.deployment_service.deactivate_telegram_bot.return_value = {}
        assert await manager.stop_bot(uuid4()) is False

    async def test_polling_mode_error_returns_false(self, manager, db):
        db.get.return_value = _bot()
        manager.deployment_service.deactivate_telegram_bot.side_effect = RuntimeError("boom")
        assert await manager.stop_bot(uuid4()) is False


class TestRestartBot:
    async def test_webhook_mode_stops_then_starts(self, manager, db):
        bot = _bot(use_webhook=True)
        db.get.return_value = bot
        manager.stop_bot = AsyncMock(return_value=True)
        manager.start_bot = AsyncMock(return_value=True)
        assert await manager.restart_bot(bot.id) is True
        manager.stop_bot.assert_awaited_once_with(bot.id)
        manager.start_bot.assert_awaited_once_with(bot.id)

    async def test_polling_mode_uses_worker_pool_restart(self, manager, db):
        from src.bot_worker.redis_state import BotType

        bot = _bot()
        db.get.return_value = bot
        manager.deployment_service.restart_bot.return_value = {"success": True}
        assert await manager.restart_bot(bot.id) is True
        manager.deployment_service.restart_bot.assert_called_once_with(str(bot.id), BotType.TELEGRAM)

    async def test_error_returns_false(self, manager, db):
        db.get.side_effect = RuntimeError("db down")
        assert await manager.restart_bot(uuid4()) is False


class TestGetBotStatus:
    async def test_not_found(self, manager, db):
        db.get.return_value = None
        assert await manager.get_bot_status(uuid4()) == {"error": "Bot not found"}

    async def test_returns_combined_status(self, manager, db):
        connected_at = datetime(2026, 3, 4, 5, 6, tzinfo=UTC)
        bot = _bot(connection_status="connected", last_connected_at=connected_at, last_error="old error")
        agent = MagicMock(agent_name="Helper")
        db.get.side_effect = lambda model, _id: bot if model is TelegramBot else agent
        manager.deployment_service.get_bot_status.return_value = {
            "is_deployed": True,
            "assigned_worker": "w7",
            "worker_healthy": True,
        }

        status = await manager.get_bot_status(bot.id)

        manager.deployment_service.get_bot_status.assert_called_once_with(str(bot.id))
        db.get.assert_any_await(Agent, bot.agent_id)
        assert status == {
            "bot_id": str(bot.id),
            "bot_name": "Bot",
            "bot_username": "old_bot",
            "telegram_bot_id": 1,
            "agent_id": str(bot.agent_id),
            "agent_name": "Helper",
            "use_webhook": False,
            "is_active": True,
            "connection_status": "connected",
            "is_running": True,
            "assigned_worker": "w7",
            "worker_healthy": True,
            "last_connected_at": connected_at.isoformat(),
            "last_error": "old error",
            "created_at": bot.created_at.isoformat(),
            "updated_at": bot.updated_at.isoformat(),
        }

    async def test_missing_agent_and_undeployed_bot(self, manager, db):
        bot = _bot()
        db.get.side_effect = lambda model, _id: bot if model is TelegramBot else None
        manager.deployment_service.get_bot_status.return_value = {}
        status = await manager.get_bot_status(bot.id)
        assert status["agent_name"] is None
        assert status["is_running"] is False
        assert status["assigned_worker"] is None
        assert status["last_connected_at"] is None


class TestStartAllAndValidate:
    async def test_start_all_active_bots_counts_outcomes(self, manager):
        running = _bot(connection_status="connected")
        ok = _bot()
        bad = _bot(connection_status="error")
        tenant_id = uuid4()
        manager.list_bots = AsyncMock(return_value=[running, ok, bad])
        manager.start_bot = AsyncMock(side_effect=lambda bot_id: bot_id == ok.id)

        stats = await manager.start_all_active_bots(tenant_id=tenant_id)

        manager.list_bots.assert_awaited_once_with(tenant_id=tenant_id, is_active=True)
        assert manager.start_bot.await_count == 2
        assert stats == {"total": 3, "started": 1, "failed": 1, "already_running": 1}

    async def test_validate_token_delegates_to_auth(self, manager):
        with patch.object(mod.TelegramAuth, "test_token", AsyncMock(return_value={"valid": True})) as test_token:
            assert await manager.validate_token("123:abc") == {"valid": True}
        test_token.assert_awaited_once_with("123:abc")
