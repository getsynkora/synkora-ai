"""Tests for WhatsApp bots controller."""

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, status
from fastapi.testclient import TestClient

from src.controllers.whatsapp_bots import whatsapp_router as router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.auth_service import AuthService


@pytest.fixture(autouse=True)
def admin_role(monkeypatch):
    """Management routes are ADMIN-gated; callers here are tenant admins unless a test says otherwise."""
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(AuthService, "check_permission", check)
    return check


@pytest.fixture
def mock_db_session():
    return AsyncMock()


@pytest.fixture
def client(mock_db_session):
    app = FastAPI()
    app.include_router(router)

    tenant_id = uuid.uuid4()

    async def mock_db():
        yield mock_db_session

    mock_account = MagicMock()
    mock_account.id = uuid.uuid4()
    mock_account.email = "test@example.com"

    app.dependency_overrides[get_async_db] = mock_db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: mock_account

    yield TestClient(app), tenant_id, mock_db_session


def _create_mock_agent(tenant_id):
    """Helper to create a mock agent."""
    agent = MagicMock()
    agent.id = uuid.uuid4()
    agent.tenant_id = tenant_id
    agent.agent_name = "Test Agent"
    return agent


def _create_mock_whatsapp_bot(tenant_id, agent):
    """Helper to create a mock WhatsApp bot."""
    bot = MagicMock()
    bot.id = uuid.uuid4()
    bot.agent_id = agent.id
    bot.agent = agent
    bot.tenant_id = tenant_id
    bot.bot_name = "Test WhatsApp Bot"
    bot.phone_number_id = "123456789"
    bot.business_account_id = "987654321"
    bot.webhook_url = "https://example.com/webhook"
    bot.verify_token = "test_verify_token"
    bot.is_active = True
    bot.last_message_at = None
    bot.created_at = datetime.now(UTC)
    bot.updated_at = datetime.now(UTC)
    return bot


class TestCreateWhatsAppBot:
    """Tests for creating WhatsApp bots."""

    def test_create_whatsapp_bot_success(self, client):
        """Test successfully creating a WhatsApp bot."""
        test_client, tenant_id, mock_db = client

        agent = _create_mock_agent(tenant_id)
        mock_bot = _create_mock_whatsapp_bot(tenant_id, agent)

        # Mock db.execute for select(Agent).filter(...) -> result.scalar_one_or_none()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = agent
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.commit = AsyncMock()
        mock_db.refresh = AsyncMock(side_effect=lambda x: setattr(x, "id", mock_bot.id))

        with (
            patch("src.controllers.whatsapp_bots.WhatsAppBot") as MockWhatsAppBot,
            patch("src.controllers.whatsapp_bots.encrypt_value") as mock_encrypt,
        ):
            MockWhatsAppBot.return_value = mock_bot
            mock_encrypt.return_value = "encrypted_token"

            response = test_client.post(
                "/whatsapp-bots",
                json={
                    "agent_id": str(agent.id),
                    "bot_name": "Test WhatsApp Bot",
                    "phone_number_id": "123456789",
                    "business_account_id": "987654321",
                    "access_token": "secret-token",
                    "verify_token": "test_verify_token",
                },
            )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["success"] is True
        assert data["data"]["bot_name"] == "Test WhatsApp Bot"

    def test_create_without_verify_token_generates_one(self, client):
        """A bot created without a verify token gets a random one, and the response names its own callback path."""
        test_client, tenant_id, mock_db = client
        agent = _create_mock_agent(tenant_id)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = agent
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.commit = AsyncMock()
        bot_id = uuid.uuid4()

        def refresh(bot):
            bot.id = bot_id
            bot.created_at = datetime.now(UTC)

        mock_db.refresh = AsyncMock(side_effect=refresh)
        mock_db.add = MagicMock()

        with patch("src.controllers.whatsapp_bots.encrypt_value", return_value="encrypted"):
            response = test_client.post(
                "/whatsapp-bots",
                json={
                    "agent_id": str(agent.id),
                    "bot_name": "Bot",
                    "phone_number_id": "1",
                    "business_account_id": "2",
                    "access_token": "secret",
                    "verify_token": "   ",
                },
            )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()["data"]
        assert len(data["verify_token"]) >= 32
        assert data["callback_path"] == f"/api/v1/whatsapp-bots/{bot_id}/webhook"

    def test_create_whatsapp_bot_agent_not_found(self, client):
        """Test creating bot with non-existent agent."""
        test_client, tenant_id, mock_db = client

        # Mock db.execute -> result.scalar_one_or_none() returns None
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute = AsyncMock(return_value=mock_result)

        response = test_client.post(
            "/whatsapp-bots",
            json={
                "agent_id": str(uuid.uuid4()),
                "bot_name": "Test Bot",
                "phone_number_id": "123456789",
                "business_account_id": "987654321",
                "access_token": "secret",
                "verify_token": "verify",
            },
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_create_whatsapp_bot_invalid_agent_id(self, client):
        """Test creating bot with invalid agent ID format."""
        test_client, tenant_id, mock_db = client

        response = test_client.post(
            "/whatsapp-bots",
            json={
                "agent_id": "invalid-uuid",
                "bot_name": "Test Bot",
                "phone_number_id": "123456789",
                "business_account_id": "987654321",
                "access_token": "secret",
                "verify_token": "verify",
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestListWhatsAppBots:
    """Tests for listing WhatsApp bots."""

    def test_list_whatsapp_bots_success(self, client):
        """Test successfully listing WhatsApp bots."""
        test_client, tenant_id, mock_db = client

        agent = _create_mock_agent(tenant_id)
        mock_bot = _create_mock_whatsapp_bot(tenant_id, agent)

        # Mock db.execute -> result.scalars().all()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_bot]
        mock_db.execute = AsyncMock(return_value=mock_result)

        response = test_client.get("/whatsapp-bots")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert len(data["data"]["bots"]) == 1

    def test_list_whatsapp_bots_with_agent_filter(self, client):
        """Test listing bots filtered by agent."""
        test_client, tenant_id, mock_db = client

        agent = _create_mock_agent(tenant_id)
        mock_bot = _create_mock_whatsapp_bot(tenant_id, agent)

        # Mock db.execute -> result.scalars().all()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_bot]
        mock_db.execute = AsyncMock(return_value=mock_result)

        response = test_client.get(f"/whatsapp-bots?agent_id={agent.id}")

        assert response.status_code == status.HTTP_200_OK

    def test_list_whatsapp_bots_empty(self, client):
        """Test listing bots when none exist."""
        test_client, tenant_id, mock_db = client

        # Mock db.execute -> result.scalars().all() returns empty
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute = AsyncMock(return_value=mock_result)

        response = test_client.get("/whatsapp-bots")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["data"]["bots"]) == 0

    def test_list_whatsapp_bots_invalid_agent_id(self, client):
        """Test listing bots with invalid agent ID."""
        test_client, tenant_id, mock_db = client

        response = test_client.get("/whatsapp-bots?agent_id=invalid-uuid")

        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestGetWhatsAppBot:
    """Tests for getting a WhatsApp bot."""

    def test_get_whatsapp_bot_success(self, client):
        """Test successfully getting a WhatsApp bot."""
        test_client, tenant_id, mock_db = client

        agent = _create_mock_agent(tenant_id)
        mock_bot = _create_mock_whatsapp_bot(tenant_id, agent)

        # Mock db.execute -> result.scalar_one_or_none()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_bot
        mock_db.execute = AsyncMock(return_value=mock_result)

        response = test_client.get(f"/whatsapp-bots/{mock_bot.id}")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True

    def test_get_whatsapp_bot_not_found(self, client):
        """Test getting non-existent bot."""
        test_client, tenant_id, mock_db = client

        # Mock db.execute -> result.scalar_one_or_none() returns None
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute = AsyncMock(return_value=mock_result)

        response = test_client.get(f"/whatsapp-bots/{uuid.uuid4()}")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_get_whatsapp_bot_invalid_id(self, client):
        """Test getting bot with invalid ID format."""
        test_client, tenant_id, mock_db = client

        response = test_client.get("/whatsapp-bots/invalid-uuid")

        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestUpdateWhatsAppBot:
    """Tests for updating WhatsApp bots."""

    def test_update_whatsapp_bot_success(self, client):
        """Test successfully updating a WhatsApp bot."""
        test_client, tenant_id, mock_db = client

        agent = _create_mock_agent(tenant_id)
        mock_bot = _create_mock_whatsapp_bot(tenant_id, agent)

        # Mock db.execute -> result.scalar_one_or_none()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_bot
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.commit = AsyncMock()
        mock_db.refresh = AsyncMock()

        with patch("src.controllers.whatsapp_bots.encrypt_value") as mock_encrypt:
            mock_encrypt.return_value = "encrypted"

            response = test_client.put(f"/whatsapp-bots/{mock_bot.id}", json={"bot_name": "Updated Bot Name"})

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True

    def test_update_whatsapp_bot_not_found(self, client):
        """Test updating non-existent bot."""
        test_client, tenant_id, mock_db = client

        # Mock db.execute -> result.scalar_one_or_none() returns None
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute = AsyncMock(return_value=mock_result)

        response = test_client.put(f"/whatsapp-bots/{uuid.uuid4()}", json={"bot_name": "Updated"})

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_update_whatsapp_bot_with_token(self, client):
        """Test updating bot with new access token."""
        test_client, tenant_id, mock_db = client

        agent = _create_mock_agent(tenant_id)
        mock_bot = _create_mock_whatsapp_bot(tenant_id, agent)

        # Mock db.execute -> result.scalar_one_or_none()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_bot
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.commit = AsyncMock()
        mock_db.refresh = AsyncMock()

        with patch("src.controllers.whatsapp_bots.encrypt_value") as mock_encrypt:
            mock_encrypt.return_value = "new_encrypted_token"

            response = test_client.put(f"/whatsapp-bots/{mock_bot.id}", json={"access_token": "new-access-token"})

        assert response.status_code == status.HTTP_200_OK
        mock_encrypt.assert_called_once_with("new-access-token")

    def test_update_with_blank_verify_token_keeps_saved_one(self, client):
        """Clearing the verify token never saves an empty one, which would let any caller pass verification."""
        test_client, tenant_id, mock_db = client
        agent = _create_mock_agent(tenant_id)
        mock_bot = _create_mock_whatsapp_bot(tenant_id, agent)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_bot
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.commit = AsyncMock()
        mock_db.refresh = AsyncMock()

        response = test_client.put(f"/whatsapp-bots/{mock_bot.id}", json={"verify_token": ""})

        assert response.status_code == status.HTTP_200_OK
        assert mock_bot.verify_token == "test_verify_token"


class TestDeleteWhatsAppBot:
    """Tests for deleting WhatsApp bots."""

    def test_delete_whatsapp_bot_success(self, client):
        """Test successfully deleting a WhatsApp bot."""
        test_client, tenant_id, mock_db = client

        agent = _create_mock_agent(tenant_id)
        mock_bot = _create_mock_whatsapp_bot(tenant_id, agent)

        # Mock db.execute -> result.scalar_one_or_none()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_bot
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.delete = AsyncMock()
        mock_db.commit = AsyncMock()

        response = test_client.delete(f"/whatsapp-bots/{mock_bot.id}")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert "deleted successfully" in data["message"]

    def test_delete_whatsapp_bot_not_found(self, client):
        """Test deleting non-existent bot."""
        test_client, tenant_id, mock_db = client

        # Mock db.execute -> result.scalar_one_or_none() returns None
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute = AsyncMock(return_value=mock_result)

        response = test_client.delete(f"/whatsapp-bots/{uuid.uuid4()}")

        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestVerifyWebhook:
    """Tests for WhatsApp webhook verification."""

    def test_verify_webhook_success(self, client):
        """Test successful webhook verification."""
        test_client, tenant_id, mock_db = client

        bot_id = uuid.uuid4()

        with patch("src.controllers.whatsapp_bots.WhatsAppWebhookService") as MockService:
            mock_instance = AsyncMock()
            mock_instance.verify_webhook = AsyncMock(return_value="123")
            MockService.return_value = mock_instance

            response = test_client.get(
                f"/whatsapp-bots/{bot_id}/webhook?hub.mode=subscribe&hub.verify_token=test_token&hub.challenge=123"
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == 123

    def test_verify_webhook_failed(self, client):
        """Test failed webhook verification returns error status."""
        test_client, tenant_id, mock_db = client

        bot_id = uuid.uuid4()

        with patch("src.controllers.whatsapp_bots.WhatsAppWebhookService") as MockService:
            mock_instance = AsyncMock()
            mock_instance.verify_webhook = AsyncMock(return_value=None)
            MockService.return_value = mock_instance

            response = test_client.get(
                f"/whatsapp-bots/{bot_id}/webhook?hub.mode=subscribe&hub.verify_token=wrong_token&hub.challenge=challenge"
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_verify_webhook_invalid_bot_id(self, client):
        """Test verification with invalid bot ID."""
        test_client, tenant_id, mock_db = client

        response = test_client.get("/whatsapp-bots/invalid-uuid/webhook?hub.mode=subscribe")

        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestHandleWebhook:
    """Tests for handling WhatsApp webhooks: answered at once, worked on in the background, signature-checked."""

    BODY = {"entry": [{"changes": [{"value": {"messages": [{"from": "1234567890", "text": {"body": "Hello"}}]}}]}]}

    @staticmethod
    def _bot(app_secret=None, is_active=True, identity=False):
        bot = MagicMock()
        bot.app_secret = app_secret
        bot.is_active = is_active
        bot.identity_widget_id = uuid.uuid4() if identity else None
        bot.identity_token_url = "https://api.example.com/whatsapp/identity" if identity else None
        return bot

    def _post(self, test_client, bot_id, body=None, headers=None):
        raw = json.dumps(body if body is not None else self.BODY).encode()
        with (
            patch("src.controllers.whatsapp_bots._process_webhook_background", new=MagicMock()) as background,
            patch("src.controllers.whatsapp_bots.asyncio.create_task") as create_task,
            patch("src.controllers.whatsapp_bots.decrypt_value", side_effect=lambda v: v),
        ):
            response = test_client.post(
                f"/whatsapp-bots/{bot_id}/webhook",
                content=raw,
                headers={"Content-Type": "application/json", **(headers or {})},
            )
        return response, background, create_task, raw

    def test_handle_webhook_success(self, client):
        """Messages are handed to the background and Meta gets its 200 straight away."""
        test_client, tenant_id, mock_db = client
        bot_id = uuid.uuid4()
        mock_db.get = AsyncMock(return_value=self._bot())

        response, background, create_task, _ = self._post(test_client, bot_id)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["status"] == "ok"
        create_task.assert_called_once()
        assert background.call_args.args == (bot_id, self.BODY)

    def test_handle_webhook_invalid_bot_id(self, client):
        """Test webhook with invalid bot ID."""
        test_client, tenant_id, mock_db = client

        response = test_client.post("/whatsapp-bots/invalid-uuid/webhook", json={"entry": []})

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_unknown_or_inactive_bot_is_acknowledged_but_not_processed(self, client):
        test_client, tenant_id, mock_db = client
        for bot in (None, self._bot(is_active=False)):
            mock_db.get = AsyncMock(return_value=bot)
            response, _, create_task, _ = self._post(test_client, uuid.uuid4())
            assert response.status_code == status.HTTP_200_OK
            create_task.assert_not_called()

    def test_signed_bot_refuses_a_call_without_a_valid_signature(self, client):
        test_client, tenant_id, mock_db = client
        mock_db.get = AsyncMock(return_value=self._bot(app_secret="meta-app-secret"))

        for headers in ({}, {"X-Hub-Signature-256": "sha256=" + "0" * 64}, {"X-Hub-Signature-256": "bogus"}):
            response, _, create_task, _ = self._post(test_client, uuid.uuid4(), headers=headers)
            assert response.status_code == status.HTTP_403_FORBIDDEN
            create_task.assert_not_called()

    def test_signed_bot_accepts_meta_signature_of_the_raw_body(self, client):
        test_client, tenant_id, mock_db = client
        mock_db.get = AsyncMock(return_value=self._bot(app_secret="meta-app-secret"))
        raw = json.dumps(self.BODY).encode()
        signature = "sha256=" + hmac.new(b"meta-app-secret", raw, hashlib.sha256).hexdigest()

        response, _, create_task, _ = self._post(test_client, uuid.uuid4(), headers={"X-Hub-Signature-256": signature})

        assert response.status_code == status.HTTP_200_OK
        create_task.assert_called_once()

    def test_body_that_is_not_json_is_refused(self, client):
        test_client, tenant_id, mock_db = client
        mock_db.get = AsyncMock(return_value=self._bot())
        response = test_client.post(
            f"/whatsapp-bots/{uuid.uuid4()}/webhook", content=b"not json", headers={"Content-Type": "application/json"}
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_bot_with_sender_sign_in_but_no_app_secret_refuses_every_call(self, client):
        """Unsigned calls could claim any sender number, so a bot that signs senders in never takes them."""
        test_client, tenant_id, mock_db = client
        mock_db.get = AsyncMock(return_value=self._bot(app_secret=None, identity=True))

        response, _, create_task, _ = self._post(test_client, uuid.uuid4())

        assert response.status_code == status.HTTP_403_FORBIDDEN
        create_task.assert_not_called()


class TestSecuritySettings:
    """The app secret and sender-identity settings."""

    @staticmethod
    def _bot(**values):
        from types import SimpleNamespace

        base = {
            "app_secret": None,
            "identity_widget_id": None,
            "identity_token_url": None,
            "identity_token_headers": None,
        }
        base.update(values)
        return SimpleNamespace(**base)

    @staticmethod
    def _request(**values):
        from src.controllers.whatsapp_bots import UpdateWhatsAppBotRequest

        return UpdateWhatsAppBotRequest(**values)

    @staticmethod
    def _db(widget_secret="enc-secret"):
        db = AsyncMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = MagicMock(identity_secret=widget_secret) if widget_secret else None
        db.execute = AsyncMock(return_value=result)
        return db

    async def _apply(self, bot, request, db=None):
        from src.controllers.whatsapp_bots import _apply_security_settings

        with (
            patch("src.controllers.whatsapp_bots.encrypt_value", side_effect=lambda v: f"enc({v})"),
        ):
            await _apply_security_settings(bot, request, uuid.uuid4(), db or self._db())

    async def test_sender_sign_in_cannot_be_turned_on_without_the_app_secret(self):
        from fastapi import HTTPException

        bot = self._bot()
        request = self._request(
            identity_widget_id=str(uuid.uuid4()), identity_token_url="https://api.example.com/whatsapp/identity"
        )
        with pytest.raises(HTTPException) as err:
            await self._apply(bot, request)
        assert err.value.status_code == 400
        assert "app secret" in err.value.detail

    async def test_sender_sign_in_with_the_app_secret_is_saved(self):
        bot = self._bot()
        widget_id = uuid.uuid4()
        request = self._request(
            app_secret="meta-secret",
            identity_widget_id=str(widget_id),
            identity_token_url="https://api.example.com/whatsapp/identity",
            identity_token_headers={"X-Api-Key": "k"},
        )
        await self._apply(bot, request)
        assert bot.app_secret == "enc(meta-secret)"
        assert bot.identity_widget_id == widget_id
        assert bot.identity_token_headers == 'enc({"X-Api-Key": "k"})'

    async def test_app_secret_cannot_be_removed_while_sender_sign_in_is_on(self):
        from fastapi import HTTPException

        bot = self._bot(
            app_secret="enc(old)", identity_widget_id=uuid.uuid4(), identity_token_url="https://api.example.com/id"
        )
        with pytest.raises(HTTPException):
            await self._apply(bot, self._request(app_secret=""))

    async def test_moving_the_endpoint_to_another_host_drops_the_saved_headers(self):
        for new_url in (
            "https://attacker.example.net/collect",
            "http://api.example.com/whatsapp/identity",  # other scheme
            "https://api.example.com:8443/whatsapp/identity",  # other port
        ):
            bot = self._bot(
                app_secret="enc(s)",
                identity_widget_id=uuid.uuid4(),
                identity_token_url="https://api.example.com/whatsapp/identity",
                identity_token_headers="enc(saved-key)",
            )
            await self._apply(bot, self._request(identity_token_url=new_url))
            assert bot.identity_token_headers is None, new_url
            assert bot.identity_token_url == new_url

    async def test_moving_the_endpoint_with_new_headers_keeps_the_new_ones(self):
        bot = self._bot(
            app_secret="enc(s)",
            identity_widget_id=uuid.uuid4(),
            identity_token_url="https://api.example.com/whatsapp/identity",
            identity_token_headers="enc(saved-key)",
        )
        request = self._request(identity_token_url="https://id.example.org/lookup", identity_token_headers={"K": "new"})
        await self._apply(bot, request)
        assert bot.identity_token_headers == 'enc({"K": "new"})'

    async def test_new_path_on_the_same_host_keeps_the_saved_headers(self):
        bot = self._bot(
            app_secret="enc(s)",
            identity_widget_id=uuid.uuid4(),
            identity_token_url="https://api.example.com/whatsapp/identity",
            identity_token_headers="enc(saved-key)",
        )
        await self._apply(bot, self._request(identity_token_url="https://API.example.com/v2/whatsapp/identity"))
        assert bot.identity_token_headers == "enc(saved-key)"

    async def test_clearing_the_endpoint_drops_the_saved_headers(self):
        bot = self._bot(
            app_secret="enc(s)",
            identity_token_url="https://api.example.com/whatsapp/identity",
            identity_token_headers="enc(saved-key)",
        )
        await self._apply(bot, self._request(identity_token_url=""))
        assert bot.identity_token_url is None
        assert bot.identity_token_headers is None

    async def test_identity_widget_must_have_an_identity_secret(self):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as err:
            await self._apply(
                self._bot(app_secret="enc(s)"), self._request(identity_widget_id=str(uuid.uuid4())), self._db("")
            )
        assert err.value.status_code in (400, 404)


def test_non_admin_member_gets_403_on_gated_route(admin_role):
    admin_role.return_value = False
    app = FastAPI()
    app.include_router(router)
    db = AsyncMock()
    app.dependency_overrides[get_async_db] = lambda: db
    app.dependency_overrides[get_current_tenant_id] = lambda: uuid.uuid4()
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())

    response = TestClient(app).delete(f"/whatsapp-bots/{uuid.uuid4()}")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    admin_role.assert_awaited_once()
    db.commit.assert_not_awaited()
