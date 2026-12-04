"""Unit tests for the remaining branches of src/services/webhooks/webhook_processor.py."""

import logging
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from src.models.agent_webhook import AgentWebhookEvent
from src.services.webhooks.webhook_processor import WebhookProcessor


def _webhook(provider="github", **overrides):
    webhook = MagicMock()
    webhook.id = uuid.uuid4()
    webhook.provider = provider
    webhook.secret = None
    webhook.is_active = True
    webhook.event_types = None
    webhook.config = {}
    webhook.success_count = 0
    webhook.failure_count = 0
    webhook.last_triggered_at = None
    for key, value in overrides.items():
        setattr(webhook, key, value)
    return webhook


def _scalars_result(rows):
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    return result


def _scalar_result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    return session


@pytest.fixture
def processor(db):
    return WebhookProcessor(db)


class TestShouldProcessEvent:
    @pytest.mark.parametrize("action", ["closed", "labeled", "review_requested", "converted_to_draft"])
    def test_non_actionable_pull_request_actions_ignored(self, processor, action):
        webhook = _webhook(event_types=["pull_request"])
        assert processor.should_process_event(webhook, {"event_type": f"pull_request.{action}"}) is False

    @pytest.mark.parametrize("action", ["opened", "synchronize", "reopened"])
    def test_actionable_pull_request_actions_processed(self, processor, action):
        assert processor.should_process_event(_webhook(), {"event_type": f"pull_request.{action}"}) is True

    def test_ignored_action_names_only_apply_to_pull_requests(self, processor):
        assert processor.should_process_event(_webhook(), {"event_type": "issues.closed"}) is True


class TestIsDuplicatePrEvent:
    async def test_non_pr_event_is_never_duplicate(self, processor, db):
        assert await processor.is_duplicate_pr_event(_webhook(), {"event_type": "issues.opened"}) is False
        db.execute.assert_not_awaited()

    async def test_missing_pr_number_is_not_duplicate(self, processor, db):
        parsed = {"event_type": "pull_request.opened", "data": {}}
        assert await processor.is_duplicate_pr_event(_webhook(), parsed) is False
        db.execute.assert_not_awaited()

    async def test_recent_event_for_same_pr_is_duplicate(self, processor, db):
        other = MagicMock(parsed_data={"data": {"number": 8}}, status="completed")
        same = MagicMock(parsed_data={"data": {"pr_number": "7"}}, status="pending")
        db.execute.return_value = _scalars_result([other, same])
        parsed = {"event_type": "pull_request.synchronize", "data": {"number": 7}}

        assert await processor.is_duplicate_pr_event(_webhook(), parsed) is True
        db.execute.assert_awaited_once()

    async def test_pr_number_key_is_preferred(self, processor, db):
        db.execute.return_value = _scalars_result([MagicMock(parsed_data={"data": {"number": 12}})])
        parsed = {"event_type": "pull_request.opened", "data": {"pr_number": 12, "number": 99}}

        assert await processor.is_duplicate_pr_event(_webhook(), parsed) is True

    async def test_other_prs_and_empty_events_are_not_duplicates(self, processor, db):
        rows = [
            MagicMock(parsed_data={"data": {"number": 8}}),
            MagicMock(parsed_data=None),
            MagicMock(parsed_data={"data": {}}),
        ]
        db.execute.return_value = _scalars_result(rows)
        parsed = {"event_type": "pull_request.opened", "data": {"number": 7}}

        assert await processor.is_duplicate_pr_event(_webhook(), parsed) is False

    async def test_no_recent_events(self, processor, db):
        db.execute.return_value = _scalars_result([])
        parsed = {"event_type": "pull_request.opened", "data": {"number": 7}}

        assert await processor.is_duplicate_pr_event(_webhook(), parsed) is False


class TestRecordFailedEvent:
    async def test_records_failed_event(self, processor, db):
        webhook = _webhook()

        await processor._record_failed_event(webhook, {"a": 1}, "boom")

        event = db.add.call_args.args[0]
        assert isinstance(event, AgentWebhookEvent)
        assert event.webhook_id == webhook.id
        assert event.status == "failed"
        assert event.event_type == "unknown"
        assert event.payload == {"a": 1}
        assert event.error_message == "boom"
        assert event.processing_completed_at is not None
        db.commit.assert_awaited_once()

    async def test_commit_failure_is_logged_not_raised(self, processor, db, caplog):
        db.commit.side_effect = RuntimeError("db down")
        webhook = _webhook()

        with caplog.at_level(logging.WARNING, logger="src.services.webhooks.webhook_processor"):
            result = await processor._record_failed_event(webhook, {}, "boom")

        assert result is None
        assert f"Failed to record failed event for webhook {webhook.id}" in caplog.text


class TestProcessWebhook:
    @pytest.fixture
    def patched(self, processor):
        """Stub out the gate, event creation and Celery dispatch."""
        event = MagicMock()
        event.id = uuid.uuid4()
        with (
            patch.object(processor, "evaluate_jev_gate", AsyncMock(return_value=None)) as gate,
            patch.object(processor, "create_webhook_event", AsyncMock(return_value=event)) as create,
            patch.object(processor, "trigger_agent_execution", AsyncMock(return_value="task-1")) as trigger,
        ):
            yield {"gate": gate, "create": create, "trigger": trigger, "event": event}

    async def test_duplicate_pr_event_is_skipped(self, processor, db, patched):
        webhook = _webhook("github")
        db.execute.return_value = _scalars_result([MagicMock(parsed_data={"data": {"number": 7}}, status="pending")])
        payload = {"action": "synchronize", "pull_request": {"number": 7}}

        result = await processor.process_webhook(webhook, b"{}", payload, {"x-github-event": "pull_request"})

        assert result == {"status": "skipped", "message": "Duplicate PR event suppressed"}
        patched["create"].assert_not_awaited()
        patched["trigger"].assert_not_awaited()
        assert webhook.success_count == 0

    async def test_slack_uses_payload_event_id_and_succeeds(self, processor, db, patched):
        webhook = _webhook("slack")
        db.execute.return_value = _scalar_result(None)
        payload = {"type": "event_callback", "event_id": "Ev123", "event": {"type": "app_mention", "text": "hi"}}

        result = await processor.process_webhook(webhook, b"{}", payload, {})

        assert result == {"status": "success", "event_id": patched["event"].id, "execution_id": "task-1"}
        create_kwargs = patched["create"].await_args.kwargs
        assert create_kwargs["event_id"] == "Ev123"
        assert create_kwargs["payload"] is payload
        assert create_kwargs["parsed_data"]["event_type"] == "app_mention"
        assert webhook.success_count == 1
        assert webhook.last_triggered_at is not None
        db.commit.assert_awaited_once()

    async def test_sentry_replay_is_rejected(self, processor, db, patched):
        webhook = _webhook("sentry")
        db.execute.return_value = _scalar_result(MagicMock())
        payload = {"action": "created", "data": {"issue": {"id": "1"}}}

        result = await processor.process_webhook(webhook, b"{}", payload, {"sentry-hook-id": "hook-1"})

        assert result == {"status": "skipped", "message": "Duplicate delivery ID — replay rejected"}
        patched["gate"].assert_not_awaited()
        patched["create"].assert_not_awaited()
        assert webhook.success_count == 0

    async def test_sentry_without_hook_id_skips_replay_lookup(self, processor, db, patched):
        webhook = _webhook("sentry")
        payload = {"action": "created", "data": {"issue": {"id": "1"}}}

        result = await processor.process_webhook(webhook, b"{}", payload, {})

        assert result["status"] == "success"
        db.execute.assert_not_awaited()
        assert patched["create"].await_args.kwargs["event_id"] is None

    async def test_unexpected_error_recorded_and_raised_as_500(self, processor, db, patched):
        webhook = _webhook("custom")
        patched["create"].side_effect = RuntimeError("insert failed")

        with patch.object(processor, "_record_failed_event", AsyncMock()) as record:
            with pytest.raises(HTTPException) as exc_info:
                await processor.process_webhook(webhook, b"{}", {"x": 1}, {})

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "insert failed"
        assert webhook.failure_count == 1
        assert webhook.success_count == 0
        db.commit.assert_awaited_once()
        record.assert_awaited_once_with(webhook, {"x": 1}, "insert failed")
        patched["trigger"].assert_not_awaited()
