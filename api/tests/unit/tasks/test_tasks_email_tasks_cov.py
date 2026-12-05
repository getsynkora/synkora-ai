"""Coverage tests for src/tasks/email_tasks.py (all I/O mocked)."""

import base64
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.tasks import email_tasks

TENANT = str(uuid.uuid4())
ACCOUNT = str(uuid.uuid4())


def _result(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock()
    session.rollback = AsyncMock()
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=ctx)
    with patch("src.core.database.create_celery_async_session", return_value=factory):
        yield session


@pytest.fixture
def email_service():
    with patch("src.services.integrations.email_service.EmailService") as cls:
        svc = cls.return_value
        svc.send_email = AsyncMock(return_value={"success": True})
        svc.send_welcome_email = AsyncMock(return_value={"success": True})
        svc.send_password_reset_email = AsyncMock(return_value={"success": True})
        svc.send_team_invitation_email = AsyncMock(return_value={"success": True})
        yield svc


class TestSendEmailTask:
    def test_applies_branding_and_decodes_attachments(self, db, email_service):
        raw = b"file-bytes"
        attachments = [
            {"filename": "a.txt", "content": base64.b64encode(raw).decode()},
            {"filename": "b.bin", "content": b"already-bytes"},
        ]
        with patch("src.services.email.EmailTemplateService") as tmpl_cls:
            tmpl_cls.return_value.wrap_content = AsyncMock(return_value="<wrapped/>")
            result = email_tasks.send_email_task(
                TENANT, "to@example.com", "Subj", html_body="<p>x</p>", text_body="x", attachments=attachments
            )

        assert result == {"success": True}
        tmpl_cls.return_value.wrap_content.assert_awaited_once_with(
            content="<p>x</p>", subject="Subj", tenant_id=uuid.UUID(TENANT)
        )
        kwargs = email_service.send_email.await_args.kwargs
        assert kwargs["html_content"] == "<wrapped/>"
        assert kwargs["tenant_id"] == uuid.UUID(TENANT)
        assert kwargs["attachments"] == [
            {"filename": "a.txt", "content": raw},
            {"filename": "b.bin", "content": b"already-bytes"},
        ]

    def test_no_branding_and_failure_result_returned(self, db, email_service):
        email_service.send_email.return_value = {"success": False, "error": "smtp down"}
        with patch("src.services.email.EmailTemplateService") as tmpl_cls:
            result = email_tasks.send_email_task(
                "", "to@example.com", "Subj", html_body="<p>x</p>", apply_branding=False
            )

        assert result == {"success": False, "error": "smtp down"}
        tmpl_cls.assert_not_called()
        kwargs = email_service.send_email.await_args.kwargs
        assert kwargs["html_content"] == "<p>x</p>"
        assert kwargs["tenant_id"] is None
        assert kwargs["attachments"] is None

    def test_error_rolls_back_and_retries(self, db, email_service):
        email_service.send_email.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError, match="boom"):
            email_tasks.send_email_task(TENANT, "to@example.com", "Subj", text_body="x")
        db.rollback.assert_awaited_once()


class TestSendVerificationEmailTask:
    @pytest.mark.parametrize("payload", [{"success": True}, {"success": False, "error": "nope"}])
    def test_returns_service_result(self, db, payload):
        with patch("src.services.auth_service.AuthService") as auth:
            auth.send_verification_email = AsyncMock(return_value=payload)
            result = email_tasks.send_verification_email_task(ACCOUNT, base_url="https://app.test")

        assert result == payload
        auth.send_verification_email.assert_awaited_once_with(
            db=db, account_id=uuid.UUID(ACCOUNT), base_url="https://app.test"
        )

    def test_error_rolls_back_and_retries(self, db):
        with patch("src.services.auth_service.AuthService") as auth:
            auth.send_verification_email = AsyncMock(side_effect=ValueError("bad"))
            with pytest.raises(ValueError, match="bad"):
                email_tasks.send_verification_email_task(ACCOUNT)
        db.rollback.assert_awaited_once()


class TestSendWelcomeEmailTask:
    def test_account_not_found(self, db, email_service):
        db.execute.return_value = _result(None)
        result = email_tasks.send_welcome_email_task(ACCOUNT)
        assert result == {"success": False, "error": "Account not found"}
        email_service.send_welcome_email.assert_not_awaited()

    def test_sends_with_membership_tenant(self, db, email_service):
        account = MagicMock(id=uuid.UUID(ACCOUNT), email="u@example.com")
        account.name = "User"
        membership = MagicMock(tenant_id=uuid.UUID(TENANT))
        db.execute.side_effect = [_result(account), _result(membership)]

        result = email_tasks.send_welcome_email_task(ACCOUNT, base_url="https://app.test")

        assert result == {"success": True}
        email_service.send_welcome_email.assert_awaited_once_with(
            to_email="u@example.com", user_name="User", tenant_id=uuid.UUID(TENANT), base_url="https://app.test"
        )

    def test_no_membership_and_failed_send(self, db, email_service):
        account = MagicMock(id=uuid.UUID(ACCOUNT), email="u@example.com")
        db.execute.side_effect = [_result(account), _result(None)]
        email_service.send_welcome_email.return_value = {"success": False, "error": "x"}

        result = email_tasks.send_welcome_email_task(ACCOUNT)

        assert result == {"success": False, "error": "x"}
        assert email_service.send_welcome_email.await_args.kwargs["tenant_id"] is None

    def test_error_rolls_back_and_retries(self, db, email_service):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(RuntimeError, match="db down"):
            email_tasks.send_welcome_email_task(ACCOUNT)
        db.rollback.assert_awaited_once()


class TestSendPasswordResetEmailTask:
    def test_account_not_found(self, db, email_service):
        db.execute.return_value = _result(None)
        result = email_tasks.send_password_reset_email_task("u@example.com", "tok")
        assert result == {"success": False, "error": "Account not found"}
        email_service.send_password_reset_email.assert_not_awaited()

    @pytest.mark.parametrize("payload", [{"success": True}, {"success": False, "error": "nope"}])
    def test_sends_reset_email(self, db, email_service, payload):
        db.execute.return_value = _result(MagicMock())
        email_service.send_password_reset_email.return_value = payload

        result = email_tasks.send_password_reset_email_task("u@example.com", "tok", base_url="https://app.test")

        assert result == payload
        email_service.send_password_reset_email.assert_awaited_once_with(
            to_email="u@example.com", reset_token="tok", base_url="https://app.test"
        )

    def test_error_rolls_back_and_retries(self, db, email_service):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(RuntimeError, match="db down"):
            email_tasks.send_password_reset_email_task("u@example.com", "tok")
        db.rollback.assert_awaited_once()


class TestSendBulkEmailsTask:
    def test_personalizes_and_counts_failures(self):
        recipients = [
            {"email": "a@example.com", "name": "Ann"},
            {"email": "b@example.com"},
            {"email": "c@example.com", "name": "Cy"},
        ]
        with patch.object(email_tasks.send_email_task, "delay") as delay:
            delay.side_effect = [None, None, RuntimeError("queue full")]
            result = email_tasks.send_bulk_emails_task(
                TENANT, recipients, "Hi {name}", html_body="<b>{name}</b>", text_body="yo {name}", from_name="Bot"
            )

        assert result == {
            "total": 3,
            "sent": 2,
            "failed": 1,
            "errors": [{"email": "c@example.com", "error": "queue full"}],
        }
        first = delay.call_args_list[0].kwargs
        assert first["subject"] == "Hi Ann"
        assert first["html_body"] == "<b>Ann</b>"
        assert first["text_body"] == "yo Ann"
        assert first["to_email"] == "a@example.com"
        assert first["from_name"] == "Bot"
        assert delay.call_args_list[1].kwargs["subject"] == "Hi "

    def test_none_bodies_passed_through(self):
        with patch.object(email_tasks.send_email_task, "delay") as delay:
            result = email_tasks.send_bulk_emails_task(TENANT, [{"email": "a@example.com"}], "S")
        assert result["sent"] == 1
        assert delay.call_args.kwargs["html_body"] is None
        assert delay.call_args.kwargs["text_body"] is None


class TestSendTeamInvitationEmailTask:
    def test_uses_tenant_name(self, db, email_service):
        tenant = MagicMock()
        tenant.name = "Acme"
        db.execute.return_value = _result(tenant)

        result = email_tasks.send_team_invitation_email_task(TENANT, "new@example.com", "Bob", "tok")

        assert result == {"success": True}
        email_service.send_team_invitation_email.assert_awaited_once_with(
            to_email="new@example.com",
            invitation_token="tok",
            inviter_name="Bob",
            team_name="Acme",
            role="member",
            tenant_id=uuid.UUID(TENANT),
            base_url="https://synkora.ai",
        )

    def test_missing_tenant_uses_default_name_and_failure(self, db, email_service):
        db.execute.return_value = _result(None)
        email_service.send_team_invitation_email.return_value = {"success": False, "message": "x"}

        result = email_tasks.send_team_invitation_email_task(TENANT, "new@example.com", "Bob", "tok")

        assert result == {"success": False, "message": "x"}
        assert email_service.send_team_invitation_email.await_args.kwargs["team_name"] == "the team"

    def test_error_rolls_back_and_retries(self, db, email_service):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(RuntimeError, match="db down"):
            email_tasks.send_team_invitation_email_task(TENANT, "new@example.com", "Bob", "tok")
        db.rollback.assert_awaited_once()


class TestSendNewLoginNotification:
    def test_returns_sent(self):
        result = email_tasks.send_new_login_notification(ACCOUNT, "1.2.3.4", "UA", "2026-01-01T00:00:00Z")
        assert result == {"sent": True, "account_id": ACCOUNT}

    def test_logging_failure_triggers_retry(self):
        with (
            patch.object(email_tasks.logger, "info", side_effect=RuntimeError("log broke")),
            pytest.raises(RuntimeError, match="log broke"),
        ):
            email_tasks.send_new_login_notification(ACCOUNT, "1.2.3.4", "UA", "ts")
