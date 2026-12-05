"""Unit tests for HumanEscalationService (DB session and notification channels mocked)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.models import EscalationStatus, HumanEscalation
from src.services.roles.human_escalation_service import HumanEscalationService

EMAIL_SERVICE = "src.services.integrations.email_service.EmailService"
WHATSAPP_SERVICE = "src.services.whatsapp.whatsapp_webhook_service.WhatsAppWebhookService"


def _result(scalar=None, items=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = items or []
    return result


def _db(*results, scalars=()):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=list(results))
    db.scalar = AsyncMock(side_effect=list(scalars))
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return db


def _where(db, call_index=0):
    return str(db.execute.await_args_list[call_index].args[0]).split("WHERE")[1]


def _human(**overrides):
    values = {
        "tenant_id": uuid4(),
        "email": "ann@example.com",
        "slack_user_id": "U1",
        "slack_workspace_id": "T1",
        "whatsapp_number": "+15550001",
        "preferred_channel": "email",
        "has_slack": True,
        "has_whatsapp": True,
        "has_email": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _escalation(human=None, **overrides):
    values = {
        "id": uuid4(),
        "tenant_id": uuid4(),
        "to_human": human if human is not None else _human(),
        "project": SimpleNamespace(name="Apollo"),
        "from_agent": SimpleNamespace(agent_name="PM Bot"),
        "subject": "Need approval",
        "message": "line one\nline two",
        "context_summary": None,
        "priority": "high",
        "reason": "approval_needed",
        "status": EscalationStatus.PENDING.value,
        "notification_channels": {"slack": True, "email": True, "whatsapp": True},
        "notification_sent_at": None,
        "notification_metadata": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def tenant_id():
    return uuid4()


class TestCreateEscalation:
    async def test_inactive_or_missing_human_rejected(self, tenant_id):
        db = _db(_result(None))

        with pytest.raises(ValueError, match="Human contact not found or inactive"):
            await HumanEscalationService(db).create_escalation(
                tenant_id, uuid4(), uuid4(), uuid4(), "blocker", "subj", "msg"
            )
        db.add.assert_not_called()

    async def test_creates_pending_escalation_without_notifying(self, tenant_id):
        human = _human(has_whatsapp=False)
        conversation_id = uuid4()
        db = _db(_result(human), scalars=[uuid4(), uuid4(), conversation_id])
        service = HumanEscalationService(db)
        service.notify_human = AsyncMock()
        before = datetime.now(UTC)

        escalation = await service.create_escalation(
            tenant_id,
            uuid4(),
            uuid4(),
            uuid4(),
            "blocker",
            "subj",
            "msg",
            conversation_id=conversation_id,
            expires_in_hours=2,
            auto_notify=False,
        )

        assert isinstance(escalation, HumanEscalation)
        assert escalation.status == EscalationStatus.PENDING.value
        assert escalation.notification_channels == {"slack": True, "whatsapp": False, "email": True}
        assert before + timedelta(hours=2) <= escalation.expires_at <= datetime.now(UTC) + timedelta(hours=2)
        assert escalation.conversation_id == conversation_id
        db.add.assert_called_once_with(escalation)
        db.commit.assert_awaited_once()
        service.notify_human.assert_not_awaited()

    async def test_auto_notify_and_no_expiry(self, tenant_id):
        db = _db(_result(_human()), scalars=[uuid4(), uuid4()])
        service = HumanEscalationService(db)
        service.notify_human = AsyncMock(return_value={"success": True})

        escalation = await service.create_escalation(
            tenant_id, uuid4(), uuid4(), uuid4(), "blocker", "subj", "msg", expires_in_hours=None
        )

        assert escalation.expires_at is None
        service.notify_human.assert_awaited_once_with(escalation.id, tenant_id)

    @pytest.mark.parametrize(
        ("scalars", "conversation", "message"),
        [
            ([None], False, "Project not found"),
            (["p", None], False, "Agent not found"),
            (["p", "a", None], True, "Conversation not found"),
        ],
    )
    async def test_cross_tenant_references_rejected(self, tenant_id, scalars, conversation, message):
        db = _db(scalars=scalars)

        with pytest.raises(ValueError, match=message):
            await HumanEscalationService(db)._validate_tenant_references(
                tenant_id, uuid4(), uuid4(), uuid4() if conversation else None
            )

    async def test_valid_references_without_conversation(self, tenant_id):
        db = _db(scalars=["p", "a"])

        assert await HumanEscalationService(db)._validate_tenant_references(tenant_id, uuid4(), uuid4(), None) is None
        assert db.scalar.await_count == 2


class TestNotifyHuman:
    async def test_escalation_not_found(self, tenant_id):
        db = _db(_result(None))

        result = await HumanEscalationService(db).notify_human(uuid4(), tenant_id)

        assert result == {"success": False, "error": "Escalation not found"}

    async def test_human_missing(self, tenant_id):
        escalation = _escalation()
        escalation.to_human = None
        db = _db(_result(escalation))

        result = await HumanEscalationService(db).notify_human(uuid4(), tenant_id)

        assert result == {"success": False, "error": "Human contact not found"}

    async def test_all_channels_succeed_and_status_updated(self, tenant_id):
        escalation = _escalation()
        db = _db(_result(escalation))
        service = HumanEscalationService(db)
        service._send_slack_notification = AsyncMock(return_value={"success": True, "ts": "123.4"})
        service._send_email_notification = AsyncMock(return_value={"success": True})
        service._send_whatsapp_notification = AsyncMock(return_value={"success": True})

        result = await service.notify_human(escalation.id, tenant_id)

        assert result["success"] is True
        assert list(result["channels"]) == ["email", "slack", "whatsapp"]
        assert escalation.status == EscalationStatus.NOTIFIED.value
        assert escalation.notification_metadata == {"slack_ts": "123.4"}
        assert escalation.notification_sent_at is not None
        email_kwargs = service._send_email_notification.await_args.kwargs
        assert email_kwargs["subject"] == "[HIGH] Need approval"
        assert email_kwargs["project_name"] == "Apollo"
        assert email_kwargs["agent_name"] == "PM Bot"
        whatsapp_message = service._send_whatsapp_notification.await_args.kwargs["message"]
        assert "Need approval" in whatsapp_message and "line one" in whatsapp_message
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(escalation)

    async def test_failures_and_exceptions_leave_status_pending(self, tenant_id):
        escalation = _escalation(project=None, from_agent=None)
        db = _db(_result(escalation))
        service = HumanEscalationService(db)
        service._send_slack_notification = AsyncMock(side_effect=RuntimeError("slack down"))
        service._send_email_notification = AsyncMock(return_value={"success": False, "error": "smtp"})
        service._send_whatsapp_notification = AsyncMock(return_value={"success": False})

        result = await service.notify_human(escalation.id, tenant_id)

        assert result["success"] is False
        assert result["channels"]["slack"] == {"success": False, "error": "slack down"}
        assert result["channels"]["email"] == {"success": False, "error": "smtp"}
        assert escalation.status == EscalationStatus.PENDING.value
        assert service._send_email_notification.await_args.kwargs["project_name"] == "Unknown Project"
        assert service._send_email_notification.await_args.kwargs["agent_name"] == "AI Agent"
        db.commit.assert_not_awaited()

    async def test_disabled_channels_are_skipped(self, tenant_id):
        human = _human(preferred_channel="slack", has_whatsapp=False)
        escalation = _escalation(human=human, notification_channels={"slack": True, "email": False, "whatsapp": True})
        db = _db(_result(escalation))
        service = HumanEscalationService(db)
        service._send_slack_notification = AsyncMock(return_value={"success": True, "ts": "1"})
        service._send_email_notification = AsyncMock()
        service._send_whatsapp_notification = AsyncMock()

        result = await service.notify_human(escalation.id, tenant_id)

        assert result == {"success": True, "channels": {"slack": {"success": True, "ts": "1"}}}
        service._send_email_notification.assert_not_awaited()
        service._send_whatsapp_notification.assert_not_awaited()


class TestFormatNotificationMessage:
    def test_known_reason_and_context_summary(self):
        escalation = _escalation(priority="urgent", reason="security_concern", context_summary="ctx here")

        message = HumanEscalationService(MagicMock())._format_notification_message(escalation, "Apollo", "PM Bot")

        assert "Escalation from PM Bot" in message
        assert "**Project:** Apollo" in message
        assert "**Reason:** Security concern" in message
        assert "**Priority:** URGENT" in message
        assert "**Context Summary:**\nctx here" in message

    def test_unknown_reason_passthrough_without_context(self):
        escalation = _escalation(priority="weird", reason="something_else")

        message = HumanEscalationService(MagicMock())._format_notification_message(escalation, "Apollo", "PM Bot")

        assert "**Reason:** something_else" in message
        assert "Context Summary" not in message


class TestEmailNotification:
    async def test_sends_html_email(self):
        db = _db()
        escalation = _escalation(context_summary="the context")
        human = _human()
        with patch(EMAIL_SERVICE) as email_cls:
            email_cls.return_value.send_email.return_value = {"success": True}
            result = await HumanEscalationService(db)._send_email_notification(
                human, "[HIGH] Need approval", "plain text", "Apollo", "PM Bot", escalation
            )

        assert result == {"success": True}
        email_cls.assert_called_once_with(db)
        kwargs = email_cls.return_value.send_email.call_args.kwargs
        assert kwargs["to_email"] == "ann@example.com"
        assert kwargs["subject"] == "[HIGH] Need approval"
        assert kwargs["text_content"] == "plain text"
        assert kwargs["tenant_id"] == escalation.tenant_id
        html = kwargs["html_content"]
        assert "line one<br>line two" in html
        assert "Approval Needed" in html
        assert "the context" in html
        assert str(escalation.id) in html

    async def test_error_is_reported(self):
        with patch(EMAIL_SERVICE) as email_cls:
            email_cls.return_value.send_email.side_effect = RuntimeError("smtp down")
            result = await HumanEscalationService(_db())._send_email_notification(
                _human(), "s", "m", "Apollo", "PM Bot", _escalation()
            )

        assert result == {"success": False, "error": "smtp down"}


class TestWhatsAppNotification:
    async def test_no_active_bot(self):
        db = _db(_result(None))

        result = await HumanEscalationService(db)._send_whatsapp_notification(_human(), "hi")

        assert result == {"success": False, "error": "No active WhatsApp bot configured"}

    async def test_sends_message(self):
        bot = SimpleNamespace()
        db = _db(_result(bot))
        with patch(WHATSAPP_SERVICE) as service_cls:
            service_cls.return_value._send_message = AsyncMock()
            result = await HumanEscalationService(db)._send_whatsapp_notification(_human(), "hi")

        assert result == {"success": True}
        service_cls.assert_called_once_with(db)
        service_cls.return_value._send_message.assert_awaited_once_with(bot=bot, to_number="+15550001", text="hi")

    async def test_error_is_reported(self):
        db = _db(_result(SimpleNamespace()))
        with patch(WHATSAPP_SERVICE) as service_cls:
            service_cls.return_value._send_message = AsyncMock(side_effect=RuntimeError("meta api"))
            result = await HumanEscalationService(db)._send_whatsapp_notification(_human(), "hi")

        assert result == {"success": False, "error": "meta api"}


class TestResolveAndStatus:
    async def test_resolve_not_found(self, tenant_id):
        db = _db(_result(None))

        assert await HumanEscalationService(db).resolve_escalation(uuid4(), tenant_id, "ok") is None
        db.commit.assert_not_awaited()

    async def test_resolve_records_response(self, tenant_id):
        escalation = _escalation()
        db = _db(_result(escalation))

        resolved = await HumanEscalationService(db).resolve_escalation(uuid4(), tenant_id, "approved", "notes")

        assert resolved is escalation
        assert escalation.status == EscalationStatus.RESOLVED.value
        assert escalation.human_response == "approved"
        assert escalation.resolution_notes == "notes"
        assert escalation.resolved_at.tzinfo is UTC
        db.commit.assert_awaited_once()

    async def test_get_escalation(self):
        escalation = _escalation()
        db = _db(_result(escalation))

        assert await HumanEscalationService(db).get_escalation(escalation.id) is escalation

    async def test_mark_in_progress_not_found(self, tenant_id):
        db = _db(_result(None))

        assert await HumanEscalationService(db).mark_in_progress(uuid4(), tenant_id) is None
        db.commit.assert_not_awaited()

    async def test_mark_in_progress(self, tenant_id):
        escalation = _escalation()
        db = _db(_result(escalation))

        assert await HumanEscalationService(db).mark_in_progress(uuid4(), tenant_id) is escalation
        assert escalation.status == EscalationStatus.IN_PROGRESS.value
        db.commit.assert_awaited_once()


class TestListing:
    async def test_list_with_all_filters_excludes_expired(self, tenant_id):
        items = [_escalation()]
        db = _db(_result(items=items))

        result = await HumanEscalationService(db).list_escalations(
            tenant_id, status="pending", project_id=uuid4(), human_id=uuid4(), agent_id=uuid4()
        )

        assert result == items
        where = _where(db)
        for column in ("status", "project_id", "to_human_id", "from_agent_id", "expires_at IS NULL"):
            assert column in where

    async def test_list_including_expired_has_only_tenant_filter(self, tenant_id):
        db = _db(_result(items=[]))

        assert await HumanEscalationService(db).list_escalations(tenant_id, include_expired=True) == []
        where = _where(db)
        assert "tenant_id" in where
        for column in ("status", "project_id", "to_human_id", "from_agent_id", "expires_at"):
            assert column not in where.split("ORDER BY")[0]

    async def test_get_pending_escalations(self):
        items = [_escalation(), _escalation()]
        db = _db(_result(items=items))

        assert await HumanEscalationService(db).get_pending_escalations(uuid4()) == items
        where = _where(db)
        assert "to_human_id" in where and "status IN" in where
        assert "priority DESC" in where


class TestExpireOldEscalations:
    async def test_marks_expired_and_commits(self, tenant_id):
        items = [_escalation(), _escalation(status=EscalationStatus.NOTIFIED.value)]
        db = _db(_result(items=items))

        assert await HumanEscalationService(db).expire_old_escalations(tenant_id) == 2
        assert all(e.status == EscalationStatus.EXPIRED.value for e in items)
        assert "tenant_id" in _where(db)
        db.commit.assert_awaited_once()

    async def test_nothing_to_expire_skips_commit(self):
        db = _db(_result(items=[]))

        assert await HumanEscalationService(db).expire_old_escalations() == 0
        assert "tenant_id" not in _where(db)
        db.commit.assert_not_awaited()
