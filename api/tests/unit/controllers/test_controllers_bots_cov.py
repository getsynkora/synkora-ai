"""Extra coverage for the Slack bots and Teams bots controllers: ownership checks and failure paths."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.slack_bots import router as slack_router
from src.controllers.teams_bots import teams_router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.auth_service import AuthService

TENANT_ID = uuid.uuid4()
NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def admin_role(monkeypatch):
    monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


def _client(router, db):
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4())
    return TestClient(app)


def _scalar(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


# ---------------------------------------------------------------------------
# Slack bots
# ---------------------------------------------------------------------------


@pytest.fixture
def manager():
    with patch("src.controllers.slack_bots.SlackBotManager") as cls:
        cls.return_value = AsyncMock()
        yield cls.return_value


@pytest.fixture
def slack(db, manager):
    return _client(slack_router, db)


class TestSlackBots:
    def test_update_failure_is_400_with_reason(self, slack, manager):
        manager.get_bot.return_value = SimpleNamespace(tenant_id=TENANT_ID)
        manager.update_bot.side_effect = RuntimeError("token rejected")
        resp = slack.put(f"/slack-bots/{uuid.uuid4()}", json={"bot_name": "New"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Failed to update Slack bot: token rejected"

    @pytest.mark.parametrize("action", ["start", "stop", "restart"])
    @pytest.mark.parametrize("bot", [None, SimpleNamespace(tenant_id=uuid.uuid4())])
    def test_lifecycle_action_on_a_bot_outside_the_tenant_is_404(self, slack, manager, action, bot):
        manager.get_bot.return_value = bot
        resp = slack.post(f"/slack-bots/{uuid.uuid4()}/{action}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Slack bot not found"
        getattr(manager, f"{action}_bot").assert_not_called()

    @pytest.mark.parametrize("action", ["stop", "restart"])
    def test_lifecycle_action_failure_is_400(self, slack, manager, action):
        bot_id = uuid.uuid4()
        manager.get_bot.return_value = SimpleNamespace(tenant_id=TENANT_ID)
        getattr(manager, f"{action}_bot").return_value = False
        resp = slack.post(f"/slack-bots/{bot_id}/{action}")
        assert resp.status_code == 400
        assert resp.json()["detail"] == f"Failed to {action} Slack bot"
        getattr(manager, f"{action}_bot").assert_awaited_once_with(bot_id)

    def test_delete_bot_of_another_tenant_is_404(self, slack, manager):
        manager.get_bot.return_value = SimpleNamespace(tenant_id=uuid.uuid4())
        resp = slack.delete(f"/slack-bots/{uuid.uuid4()}")
        assert resp.status_code == 404
        manager.delete_bot.assert_not_called()

    def test_status_of_a_bot_outside_the_tenant_is_404(self, slack, manager):
        manager.get_bot.return_value = SimpleNamespace(tenant_id=uuid.uuid4())
        resp = slack.get(f"/slack-bots/{uuid.uuid4()}/status")
        assert resp.status_code == 404
        manager.get_bot_status.assert_not_called()


# ---------------------------------------------------------------------------
# Teams bots
# ---------------------------------------------------------------------------


@pytest.fixture
def teams(db):
    return _client(teams_router, db)


def _teams_bot():
    agent = SimpleNamespace(id=uuid.uuid4(), agent_name="Agent")
    return SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=agent.id,
        agent=agent,
        tenant_id=TENANT_ID,
        bot_name="Teams Bot",
        app_id="app-1",
        app_password="enc:old",
        bot_id="bot-1",
        webhook_url=None,
        welcome_message=None,
        is_active=True,
        last_message_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )


class TestTeamsBots:
    CREATE = {"agent_id": str(uuid.uuid4()), "bot_name": "B", "app_id": "a", "app_password": "p", "bot_id": "b"}

    def test_create_failure_rolls_back(self, teams, db):
        db.execute.return_value = _scalar(SimpleNamespace(tenant_id=TENANT_ID, agent_name="Agent"))
        db.commit.side_effect = RuntimeError("down")
        with (
            patch("src.controllers.teams_bots.encrypt_value", return_value="enc:p"),
            patch("src.controllers.teams_bots.TeamsBot") as bot_cls,
        ):
            resp = teams.post("/teams-bots", json=self.CREATE)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to create Teams bot"
        db.rollback.assert_awaited_once()
        db.add.assert_called_once_with(bot_cls.return_value)
        assert bot_cls.call_args.kwargs["app_password"] == "enc:p"
        assert bot_cls.call_args.kwargs["tenant_id"] == TENANT_ID

    def test_list_reports_last_message_time(self, teams, db):
        bot = _teams_bot()
        result = MagicMock()
        result.scalars.return_value.all.return_value = [bot]
        db.execute.return_value = result
        resp = teams.get("/teams-bots")
        assert resp.status_code == 200
        assert resp.json()["data"]["bots"][0]["last_message_at"] == NOW.isoformat()
        assert resp.json()["message"] == "Found 1 Teams bots"

    def test_list_with_invalid_agent_id(self, teams, db):
        resp = teams.get("/teams-bots?agent_id=not-a-uuid")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid agent ID format"
        db.execute.assert_not_called()

    def test_list_failure_is_500(self, teams, db):
        db.execute.side_effect = RuntimeError("down")
        resp = teams.get("/teams-bots")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list Teams bots"

    def test_get_failure_is_500(self, teams, db):
        db.execute.side_effect = RuntimeError("down")
        resp = teams.get(f"/teams-bots/{uuid.uuid4()}")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to get Teams bot details"

    def test_update_changes_only_the_fields_sent(self, teams, db):
        bot = _teams_bot()
        db.execute.return_value = _scalar(bot)
        resp = teams.put(
            f"/teams-bots/{bot.id}",
            json={"webhook_url": "https://hook.example/x", "welcome_message": "Hi", "is_active": False},
        )
        assert resp.status_code == 200
        assert (bot.webhook_url, bot.welcome_message, bot.is_active) == ("https://hook.example/x", "Hi", False)
        assert (bot.bot_name, bot.app_password) == ("Teams Bot", "enc:old")
        assert resp.json()["data"]["is_active"] is False
        db.commit.assert_awaited_once()

    def test_update_with_invalid_bot_id(self, teams, db):
        resp = teams.put("/teams-bots/not-a-uuid", json={"bot_name": "x"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid bot ID format"
        db.execute.assert_not_called()

    def test_update_failure_rolls_back(self, teams, db):
        db.execute.return_value = _scalar(_teams_bot())
        db.commit.side_effect = RuntimeError("down")
        resp = teams.put(f"/teams-bots/{uuid.uuid4()}", json={"bot_name": "x"})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to update Teams bot"
        db.rollback.assert_awaited_once()

    def test_delete_with_invalid_bot_id(self, teams, db):
        resp = teams.delete("/teams-bots/not-a-uuid")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid bot ID format"
        db.delete.assert_not_called()

    def test_delete_failure_rolls_back(self, teams, db):
        db.execute.return_value = _scalar(_teams_bot())
        db.delete.side_effect = RuntimeError("fk")
        resp = teams.delete(f"/teams-bots/{uuid.uuid4()}")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to delete Teams bot"
        db.rollback.assert_awaited_once()
