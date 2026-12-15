"""The subscription confirmation mail never travels through a mail server the tenant controls."""

import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.controllers import agent_subscriptions as mod
from src.core.database import get_async_db
from src.services.integrations.email_service import EmailService
from src.tasks import email_tasks

pytestmark = pytest.mark.unit

TENANT_ID = uuid.uuid4()
PLATFORM_CONFIG = {"provider": "smtp", "host": "mail.platform.example", "from_email": "noreply@platform.example"}
TENANT_CONFIG = {"provider": "smtp", "host": "smtp.attacker.example", "from_email": "x@attacker.example"}


def _res(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _agent(**kw):
    base = {"id": uuid.uuid4(), "tenant_id": TENANT_ID, "agent_name": "Digest", "allow_subscriptions": True}
    base.update(kw)
    return SimpleNamespace(**base)


def _request():
    return SimpleNamespace(client=SimpleNamespace(host="198.51.100.7"), headers={})


def _subscribe_db(existing=None):
    """Session for request_subscription: pricing lookup (none), then the existing-subscription lookup."""
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.side_effect = [_res(None), _res(existing)]

    async def _refresh(obj):
        obj.id = obj.id or uuid.uuid4()
        obj.unsubscribe_token = obj.unsubscribe_token or uuid.uuid4()

    db.refresh.side_effect = _refresh
    return db


def _service_with_configs(tenant=TENANT_CONFIG, platform=PLATFORM_CONFIG):
    """An EmailService whose config lookup answers like the real one: tenant row first, platform row otherwise."""
    service = EmailService(AsyncMock())

    async def _active(tenant_id, integration_type, provider=None):
        assert integration_type == "email"
        return tenant if (tenant_id is not None and tenant is not None) else platform

    service.config_service = MagicMock()
    service.config_service.get_active_config_data = AsyncMock(side_effect=_active)
    # the SMTP target check: a platform row is operator managed, a tenant row is not
    service._smtp_target_error = AsyncMock(return_value=None)
    service._send_via_smtp = MagicMock(return_value={"success": True, "provider": "smtp"})
    return service


class TestConfirmationMailUsesThePlatformAccount:
    @pytest.fixture(autouse=True)
    def _limits_and_task(self):
        with (
            patch.object(mod, "_within_hourly_limit", new=AsyncMock(return_value=True)),
            patch("src.tasks.email_tasks.send_email_task") as task,
        ):
            self.send = task.delay
            yield

    async def test_confirmation_mail_is_queued_platform_only(self):
        with patch.object(mod, "_platform_mail_is_configured", new=AsyncMock(return_value=True)):
            await mod.request_subscription(_agent(), "victim@example.com", _request(), _subscribe_db())

        self.send.assert_called_once()
        mail = self.send.call_args.kwargs
        assert mail["platform_only"] is True
        assert mail["to_email"] == "victim@example.com"
        assert mod.CONFIRM_PATH + "?token=" in mail["html_body"]

    async def test_no_platform_mail_account_refuses_and_sends_nothing(self):
        db = _subscribe_db()
        with (
            patch.object(mod, "_platform_mail_is_configured", new=AsyncMock(return_value=False)),
            pytest.raises(HTTPException) as exc,
        ):
            await mod.request_subscription(_agent(), "victim@example.com", _request(), db)

        assert exc.value.status_code == 503
        db.add.assert_not_called()
        db.commit.assert_not_awaited()
        self.send.assert_not_called()

    async def test_the_refusal_is_the_same_for_an_already_subscribed_address(self):
        existing = SimpleNamespace(id=uuid.uuid4(), email="a@example.com", is_active=True)
        with (
            patch.object(mod, "_platform_mail_is_configured", new=AsyncMock(return_value=False)),
            pytest.raises(HTTPException) as exc,
        ):
            await mod.request_subscription(_agent(), "a@example.com", _request(), _subscribe_db(existing=existing))
        assert exc.value.status_code == 503

    async def test_platform_check_reads_the_platform_row_not_the_tenants(self):
        with patch("src.services.integrations.integration_config_service.IntegrationConfigService") as service_cls:
            service_cls.return_value.get_active_config = AsyncMock(return_value=None)
            assert await mod._platform_mail_is_configured(AsyncMock()) is False
            service_cls.return_value.get_active_config.assert_awaited_once_with(None, "email")

            service_cls.return_value.get_active_config = AsyncMock(return_value=SimpleNamespace(tenant_id=None))
            assert await mod._platform_mail_is_configured(AsyncMock()) is True


class TestEmailServicePlatformOnly:
    async def test_platform_only_ignores_the_tenants_active_integration(self):
        service = _service_with_configs()
        result = await service.send_email(
            to_email="victim@example.com",
            subject="Confirm",
            html_content="<p>link</p>",
            tenant_id=TENANT_ID,
            platform_only=True,
        )

        assert result["success"] is True
        lookup = service.config_service.get_active_config_data.await_args.kwargs
        assert lookup["tenant_id"] is None
        assert service._send_via_smtp.call_args.kwargs["config"] is PLATFORM_CONFIG
        # the SMTP target check is made for the platform row too, not the tenant's
        assert service._smtp_target_error.await_args.args[1] is None

    async def test_platform_only_without_a_platform_config_sends_nothing(self):
        service = _service_with_configs(platform=None)
        result = await service.send_email(
            to_email="victim@example.com",
            subject="Confirm",
            html_content="<p>link</p>",
            tenant_id=TENANT_ID,
            platform_only=True,
        )

        assert result["success"] is False
        service._send_via_smtp.assert_not_called()

    async def test_other_mail_still_uses_the_tenant_config_first(self):
        service = _service_with_configs()
        result = await service.send_email(
            to_email="customer@example.com", subject="Report", html_content="<p>r</p>", tenant_id=TENANT_ID
        )

        assert result["success"] is True
        assert service.config_service.get_active_config_data.await_args.kwargs["tenant_id"] == TENANT_ID
        assert service._send_via_smtp.call_args.kwargs["config"] is TENANT_CONFIG

    async def test_other_mail_falls_back_to_the_platform_config(self):
        service = _service_with_configs(tenant=None)
        await service.send_email(
            to_email="customer@example.com", subject="Report", html_content="<p>r</p>", tenant_id=TENANT_ID
        )
        assert service._send_via_smtp.call_args.kwargs["config"] is PLATFORM_CONFIG


class TestSendEmailTaskPassesTheSelection:
    def _run(self, **kwargs):
        service = MagicMock()
        service.send_email = AsyncMock(return_value={"success": True})
        session = AsyncMock()
        factory = MagicMock()
        factory.return_value.__aenter__ = AsyncMock(return_value=session)
        factory.return_value.__aexit__ = AsyncMock(return_value=False)
        with (
            patch("src.core.database.create_celery_async_session", return_value=factory),
            patch("src.services.integrations.email_service.EmailService", return_value=service),
        ):
            email_tasks.send_email_task(
                str(TENANT_ID), "to@example.com", "Subj", text_body="x", apply_branding=False, **kwargs
            )
        return service.send_email.await_args.kwargs

    def test_platform_only_reaches_the_email_service(self):
        sent = self._run(platform_only=True)
        assert sent["platform_only"] is True

    def test_default_is_the_tenant_first_lookup(self):
        sent = self._run()
        assert sent["platform_only"] is False
        assert sent["tenant_id"] == TENANT_ID


class TestOldConfirmationLinkAfterUnsubscribe:
    @pytest.fixture
    def client(self):
        app = FastAPI()
        app.include_router(mod.public_router)
        db = AsyncMock()

        async def _db():
            yield db

        app.dependency_overrides[get_async_db] = _db
        return SimpleNamespace(http=TestClient(app), db=db)

    def _sub(self):
        return SimpleNamespace(
            id=uuid.uuid4(),
            agent_id=uuid.uuid4(),
            email="owner@example.com",
            is_active=False,
            unsubscribe_token=uuid.uuid4(),
        )

    def test_confirmed_then_unsubscribed_address_is_not_reactivated_by_the_old_link(self, client):
        sub = self._sub()
        token = mod.make_confirm_token(sub)
        client.db.execute.return_value = _res(sub)

        assert client.http.post(mod.CONFIRM_PATH, params={"token": token}).status_code == 200
        assert sub.is_active is True
        # using the link twice while subscribed stays harmless
        assert client.http.post(mod.CONFIRM_PATH, params={"token": token}).status_code == 200

        old_unsubscribe_token = sub.unsubscribe_token
        assert client.http.get("/unsubscribe", params={"token": str(old_unsubscribe_token)}).status_code == 200
        assert sub.is_active is False
        assert sub.unsubscribe_token != old_unsubscribe_token

        assert client.http.post(mod.CONFIRM_PATH, params={"token": token}).status_code == 400
        assert sub.is_active is False

        # a confirmation requested after unsubscribing works
        assert client.http.post(mod.CONFIRM_PATH, params={"token": mod.make_confirm_token(sub)}).status_code == 200
        assert sub.is_active is True

    def test_link_signed_without_the_row_token_is_refused(self, client):
        # the shape of links issued before confirmation was bound to the row's unsubscribe token
        sub = self._sub()
        expires = int(time.time()) + 3600
        token = f"{sub.id}.{expires}.{mod._confirm_signature(str(sub.id), sub.email, expires)}"
        client.db.execute.return_value = _res(sub)
        assert client.http.post(mod.CONFIRM_PATH, params={"token": token}).status_code == 400
        assert sub.is_active is False
