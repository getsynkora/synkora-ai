"""Coverage-focused unit tests for src/services/slack/slack_bot_manager.py."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from slack_sdk.errors import SlackApiError
from sqlalchemy.ext.asyncio import AsyncSession

from src.services.slack import slack_bot_manager as sbm
from src.services.slack.slack_bot_manager import SlackBotManager


@pytest.fixture
def db():
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    return session


@pytest.fixture
def deployment():
    svc = MagicMock()
    svc.activate_slack_bot = AsyncMock(return_value={"success": True, "assigned_worker": "w1"})
    svc.deactivate_slack_bot = AsyncMock(return_value={"success": True})
    svc.get_bot_status = MagicMock(return_value={"is_deployed": True, "assigned_worker": "w1", "worker_healthy": True})
    svc.restart_bot = MagicMock(return_value={"success": True})
    return svc


@pytest.fixture
def manager(db, deployment):
    with (
        patch.object(sbm, "get_redis", return_value=MagicMock()),
        patch.object(sbm, "BotDeploymentService", return_value=deployment),
    ):
        return SlackBotManager(db)


@pytest.fixture(autouse=True)
def no_sleep():
    with patch("asyncio.sleep", new=AsyncMock()) as sleep:
        yield sleep


def _bot(mode="socket", status="connected", active=True, **extra):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    bot = SimpleNamespace(
        id=uuid4(),
        agent_id=uuid4(),
        tenant_id=uuid4(),
        bot_name="Bot",
        slack_bot_token="enc-bot",
        slack_app_token="enc-app",
        signing_secret=None,
        slack_bot_user_id="U0BOT",
        slack_workspace_id="T1",
        slack_workspace_name="Team",
        connection_mode=mode,
        connection_status=status,
        is_active=active,
        allow_external_shared_channels=False,
        webhook_url=None,
        last_connected_at=None,
        deleted_at=None,
        created_at=now,
        updated_at=now,
    )
    bot.is_socket_mode = mode == "socket"
    bot.is_event_mode = mode == "event"
    for key, value in extra.items():
        setattr(bot, key, value)
    return bot


class TestCreateBotValidation:
    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"connection_mode": "webhook"}, "Invalid connection mode"),
            ({"connection_mode": "socket", "slack_app_token": None}, "required for Socket Mode"),
            ({"connection_mode": "event", "signing_secret": None}, "Signing secret is required"),
        ],
    )
    async def test_invalid_configuration_is_rejected_and_rolled_back(self, manager, db, kwargs, message):
        with pytest.raises(ValueError, match=message):
            await manager.create_bot(
                agent_id=uuid4(), tenant_id=uuid4(), bot_name="B", slack_app_id="A1", slack_bot_token="xoxb", **kwargs
            )

        db.rollback.assert_awaited_once()
        db.add.assert_not_called()

    async def test_event_mode_bot_is_connected_and_gets_webhook_url(self, manager, db):
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=uuid4()))
        bot_id = uuid4()

        async def refresh(obj):
            obj.id = bot_id

        db.refresh.side_effect = refresh
        manager._fetch_bot_user_id = AsyncMock(return_value="U0NEW")
        manager._generate_webhook_url = MagicMock(return_value="https://hook")

        with patch.object(sbm, "encrypt_value", side_effect=lambda v: f"enc:{v}"):
            bot = await manager.create_bot(
                agent_id=uuid4(),
                tenant_id=uuid4(),
                bot_name="EventBot",
                slack_app_id="A1",
                slack_bot_token="xoxb",
                connection_mode="event",
                signing_secret="shh",
                allow_external_shared_channels=True,
            )

        assert bot.connection_status == "connected"
        assert bot.signing_secret == "enc:shh"
        assert bot.slack_bot_token == "enc:xoxb"
        assert bot.slack_app_token is None
        assert bot.slack_bot_user_id == "U0NEW"
        assert bot.allow_external_shared_channels is True
        assert bot.webhook_url == "https://hook"
        manager._generate_webhook_url.assert_called_once_with(bot_id)
        assert db.commit.await_count == 2


class TestFetchBotUserId:
    async def test_returns_user_id_from_auth_test(self, manager):
        with patch("slack_sdk.web.async_client.AsyncWebClient") as client_cls:
            client_cls.return_value.auth_test = AsyncMock(return_value={"user_id": "U0ME"})
            assert await manager._fetch_bot_user_id("xoxb-1") == "U0ME"

        client_cls.assert_called_once_with(token="xoxb-1")

    async def test_slack_error_returns_none(self, manager):
        with patch("slack_sdk.web.async_client.AsyncWebClient") as client_cls:
            client_cls.return_value.auth_test = AsyncMock(side_effect=SlackApiError("invalid_auth", response={}))
            assert await manager._fetch_bot_user_id("xoxb-1") is None


class TestGenerateWebhookUrl:
    def test_app_base_url_env_takes_priority(self, manager, monkeypatch):
        monkeypatch.setenv("APP_BASE_URL", "https://app.example.com/")
        bot_id = uuid4()

        assert manager._generate_webhook_url(bot_id) == f"https://app.example.com/api/webhooks/slack/{bot_id}/events"

    def test_settings_webhook_base_url_is_used_without_env(self, manager, monkeypatch):
        monkeypatch.delenv("APP_BASE_URL", raising=False)
        monkeypatch.setattr("src.config.settings", SimpleNamespace(webhook_base_url="https://hooks.example.com"))
        bot_id = uuid4()

        assert manager._generate_webhook_url(bot_id) == f"https://hooks.example.com/api/webhooks/slack/{bot_id}/events"

    @pytest.mark.parametrize(("is_production", "protocol"), [(True, "https"), (False, "http")])
    def test_falls_back_to_host_and_port(self, manager, monkeypatch, is_production, protocol):
        monkeypatch.delenv("APP_BASE_URL", raising=False)
        monkeypatch.setattr(
            "src.config.settings",
            SimpleNamespace(
                webhook_base_url=None, api_base_url="", api_host="api.local", api_port=8080, is_production=is_production
            ),
        )
        bot_id = uuid4()

        assert (
            manager._generate_webhook_url(bot_id) == f"{protocol}://api.local:8080/api/webhooks/slack/{bot_id}/events"
        )


class TestUpdateBot:
    async def test_missing_bot_raises_and_rolls_back(self, manager, db):
        db.get.return_value = None

        with pytest.raises(ValueError, match="not found"):
            await manager.update_bot(uuid4(), bot_name="x")

        db.rollback.assert_awaited_once()

    async def test_token_rotation_stops_then_restarts_running_socket_bot(self, manager, db, deployment, no_sleep):
        bot = _bot()
        db.get.return_value = bot
        manager._fetch_bot_user_id = AsyncMock(return_value="U0ROTATED")
        manager.start_bot = AsyncMock(return_value=True)

        with patch.object(sbm, "encrypt_value", side_effect=lambda v: f"enc:{v}"):
            result = await manager.update_bot(
                bot.id,
                bot_name="Renamed",
                slack_bot_token="xoxb-new",
                slack_app_token="xapp-new",
                signing_secret="sec-new",
                allow_external_shared_channels=True,
            )

        assert result is bot
        assert bot.bot_name == "Renamed"
        assert bot.slack_bot_token == "enc:xoxb-new"
        assert bot.slack_app_token == "enc:xapp-new"
        assert bot.signing_secret == "enc:sec-new"
        assert bot.slack_bot_user_id == "U0ROTATED"
        assert bot.allow_external_shared_channels is True
        deployment.deactivate_slack_bot.assert_awaited_once_with(bot.id)
        manager.start_bot.assert_awaited_once_with(bot.id)
        assert no_sleep.await_count == 2
        db.commit.assert_awaited_once()

    async def test_deactivating_connected_socket_bot_stops_it_without_restart(self, manager, db, deployment):
        bot = _bot()
        db.get.return_value = bot
        manager.start_bot = AsyncMock()

        await manager.update_bot(bot.id, is_active=False)

        assert bot.is_active is False
        deployment.deactivate_slack_bot.assert_awaited_once_with(bot.id)
        manager.start_bot.assert_not_awaited()

    async def test_event_mode_token_update_never_touches_worker_pool(self, manager, db, deployment):
        bot = _bot(mode="event")
        db.get.return_value = bot
        manager.start_bot = AsyncMock()

        with patch.object(sbm, "encrypt_value", return_value="enc"):
            await manager.update_bot(bot.id, signing_secret="new")

        assert bot.signing_secret == "enc"
        deployment.deactivate_slack_bot.assert_not_awaited()
        manager.start_bot.assert_not_awaited()


class TestDeleteAndGet:
    async def test_delete_missing_bot_returns_false(self, manager, db, deployment):
        db.get.return_value = None

        assert await manager.delete_bot(uuid4()) is False
        deployment.deactivate_slack_bot.assert_not_awaited()

    async def test_delete_soft_deletes_after_stopping(self, manager, db, deployment):
        bot = _bot()
        db.get.return_value = bot

        assert await manager.delete_bot(bot.id) is True

        deployment.deactivate_slack_bot.assert_awaited_once_with(bot.id)
        assert bot.deleted_at is not None
        assert bot.is_active is False
        assert bot.connection_status == "disconnected"
        db.commit.assert_awaited_once()

    async def test_delete_failure_rolls_back_and_returns_false(self, manager, db, deployment):
        db.get.return_value = _bot()
        deployment.deactivate_slack_bot.side_effect = RuntimeError("worker pool down")

        assert await manager.delete_bot(uuid4()) is False

        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()

    async def test_get_bot_reads_from_session(self, manager, db):
        bot = _bot()
        db.get.return_value = bot

        assert await manager.get_bot(bot.id) is bot
        assert db.get.call_args.args[1] == bot.id


class TestListBots:
    async def test_filters_are_applied_to_query(self, manager, db):
        bots = [_bot(), _bot()]
        db.execute.return_value = MagicMock(**{"scalars.return_value.all.return_value": bots})
        tenant_id, agent_id = uuid4(), uuid4()

        result = await manager.list_bots(tenant_id=tenant_id, agent_id=agent_id, is_active=False)

        assert result == bots
        where = str(db.execute.call_args.args[0]).split("WHERE")[1]
        assert "deleted_at IS NULL" in where
        assert "tenant_id" in where
        assert "agent_id" in where
        assert "is_active" in where

    async def test_no_filters_only_excludes_deleted(self, manager, db):
        db.execute.return_value = MagicMock(**{"scalars.return_value.all.return_value": []})

        assert await manager.list_bots() == []

        where = str(db.execute.call_args.args[0]).split("WHERE")[1]
        assert "tenant_id" not in where
        assert "is_active" not in where


class TestStartStopRestart:
    async def test_start_event_mode_marks_connected_and_backfills(self, manager, db, deployment):
        bot = _bot(mode="event", status="disconnected", active=False, slack_bot_user_id=None)
        db.get.return_value = bot
        manager._generate_webhook_url = MagicMock(return_value="https://hook")
        manager._fetch_bot_user_id = AsyncMock(return_value="U0BACKFILL")

        with patch.object(sbm, "decrypt_value", return_value="xoxb-plain") as dec:
            assert await manager.start_bot(bot.id) is True

        assert bot.is_active is True
        assert bot.connection_status == "connected"
        assert bot.last_connected_at is not None
        assert bot.webhook_url == "https://hook"
        assert bot.slack_bot_user_id == "U0BACKFILL"
        dec.assert_called_once_with("enc-bot")
        manager._fetch_bot_user_id.assert_awaited_once_with("xoxb-plain")
        deployment.activate_slack_bot.assert_not_awaited()
        db.commit.assert_awaited_once()

    async def test_start_event_mode_keeps_existing_webhook_and_user_id(self, manager, db):
        bot = _bot(mode="event", webhook_url="https://existing")
        db.get.return_value = bot
        manager._fetch_bot_user_id = AsyncMock()

        assert await manager.start_bot(bot.id) is True

        assert bot.webhook_url == "https://existing"
        manager._fetch_bot_user_id.assert_not_awaited()

    async def test_start_socket_mode_activation_failure(self, manager, db, deployment):
        db.get.return_value = _bot()
        deployment.activate_slack_bot.return_value = {"success": False, "error": "no workers"}

        assert await manager.start_bot(uuid4()) is False

    async def test_start_missing_bot_returns_false(self, manager, db):
        db.get.return_value = None

        assert await manager.start_bot(uuid4()) is False

    async def test_stop_event_mode_marks_disconnected(self, manager, db, deployment):
        bot = _bot(mode="event")
        db.get.return_value = bot

        assert await manager.stop_bot(bot.id) is True

        assert bot.connection_status == "disconnected"
        db.commit.assert_awaited_once()
        deployment.deactivate_slack_bot.assert_not_awaited()

    async def test_stop_socket_mode_reports_worker_result(self, manager, db, deployment):
        db.get.return_value = _bot()
        deployment.deactivate_slack_bot.return_value = {}

        assert await manager.stop_bot(uuid4()) is False

    async def test_stop_missing_bot_returns_false(self, manager, db):
        db.get.return_value = None

        assert await manager.stop_bot(uuid4()) is False

    async def test_restart_event_mode_refreshes_status(self, manager, db, deployment):
        bot = _bot(mode="event", status="disconnected", slack_bot_user_id=None)
        db.get.return_value = bot
        manager._fetch_bot_user_id = AsyncMock(return_value="U0BACKFILL")

        with patch.object(sbm, "decrypt_value", return_value="xoxb-plain"):
            assert await manager.restart_bot(bot.id) is True

        assert bot.connection_status == "connected"
        assert bot.last_connected_at is not None
        assert bot.slack_bot_user_id == "U0BACKFILL"
        deployment.restart_bot.assert_not_called()

    async def test_restart_socket_mode_uses_worker_pool(self, manager, db, deployment):
        from src.bot_worker.redis_state import BotType

        bot = _bot()
        db.get.return_value = bot

        assert await manager.restart_bot(bot.id) is True

        deployment.restart_bot.assert_called_once_with(str(bot.id), BotType.SLACK)

    async def test_restart_missing_bot_returns_false(self, manager, db):
        db.get.return_value = None

        assert await manager.restart_bot(uuid4()) is False


class TestGetBotStatus:
    async def test_missing_bot(self, manager, db):
        db.get.return_value = None

        assert await manager.get_bot_status(uuid4()) == {"error": "Bot not found"}

    async def test_event_mode_status_ignores_worker_pool(self, manager, db, deployment):
        bot = _bot(mode="event", status="disconnected", webhook_url="https://hook")
        bot.last_connected_at = datetime(2026, 2, 2, tzinfo=UTC)
        db.get.side_effect = [bot, None]

        status = await manager.get_bot_status(bot.id)

        deployment.get_bot_status.assert_not_called()
        assert status["connection_status"] == "connected"
        assert status["is_running"] is True
        assert status["webhook_url"] == "https://hook"
        assert status["agent_name"] is None
        assert status["assigned_worker"] is None
        assert status["worker_healthy"] is None
        assert status["last_connected_at"] == "2026-02-02T00:00:00+00:00"

    async def test_inactive_event_mode_bot_is_disconnected(self, manager, db):
        bot = _bot(mode="event", active=False)
        db.get.side_effect = [bot, MagicMock(agent_name="Helper")]

        status = await manager.get_bot_status(bot.id)

        assert status["connection_status"] == "disconnected"
        assert status["is_running"] is False
        assert status["agent_name"] == "Helper"

    async def test_socket_mode_status_comes_from_worker_pool(self, manager, db, deployment):
        bot = _bot(status="connecting", webhook_url="https://ignored")
        db.get.side_effect = [bot, MagicMock(agent_name="Helper")]

        status = await manager.get_bot_status(bot.id)

        deployment.get_bot_status.assert_called_once_with(str(bot.id))
        assert status["is_running"] is True
        assert status["connection_status"] == "connecting"
        assert status["assigned_worker"] == "w1"
        assert status["worker_healthy"] is True
        assert status["webhook_url"] is None
        assert status["last_connected_at"] is None
        assert status["bot_id"] == str(bot.id)


class TestStartAllActiveBots:
    async def test_counts_started_failed_and_already_running(self, manager):
        running = _bot(status="connected")
        ok = _bot(status="disconnected")
        bad = _bot(status="error")
        manager.list_bots = AsyncMock(return_value=[running, ok, bad])
        manager.start_bot = AsyncMock(side_effect=lambda bot_id: bot_id == ok.id)
        tenant_id = uuid4()

        stats = await manager.start_all_active_bots(tenant_id=tenant_id)

        assert stats == {"total": 3, "started": 1, "failed": 1, "already_running": 1}
        manager.list_bots.assert_awaited_once_with(tenant_id=tenant_id, is_active=True)
        assert [c.args[0] for c in manager.start_bot.call_args_list] == [ok.id, bad.id]
