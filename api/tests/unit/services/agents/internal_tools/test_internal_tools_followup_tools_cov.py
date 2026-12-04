"""Additional coverage tests for followup_tools with a mocked async DB session."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.followup import FollowupHistory, FollowupItem, FollowupStatus
from src.models.scheduled_task import ScheduledTask
from src.services.agents.internal_tools import followup_tools as fu

MOD = "src.services.agents.internal_tools.followup_tools"

AGENT_ID = uuid.uuid4()
TENANT_ID = uuid.uuid4()
CTX = {"agent_id": str(AGENT_ID), "tenant_id": str(TENANT_ID)}
OBJ_CTX = SimpleNamespace(agent_id=AGENT_ID, tenant_id=TENANT_ID)


def _result(one=None, many=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = one
    res.scalars.return_value.all.return_value = many or []
    return res


@pytest.fixture
def db():
    session = MagicMock()
    session.added = []
    session.add = MagicMock(side_effect=session.added.append)
    session.commit = AsyncMock()
    session.execute = AsyncMock(return_value=_result())

    async def refresh(obj):
        if obj.id is None:
            obj.id = uuid.uuid4()

    session.refresh = AsyncMock(side_effect=refresh)

    async def fake_get_async_db():
        yield session

    with patch(f"{MOD}.get_async_db", fake_get_async_db):
        yield session


def _item(**overrides):
    fields = {
        "id": uuid.uuid4(),
        "tenant_id": TENANT_ID,
        "agent_id": AGENT_ID,
        "title": "Ship report",
        "initial_message": "please ship",
        "source_type": "slack_message",
        "source_id": "1700000000.000100",
        "channel_id": "C123",
        "status": FollowupStatus.PENDING.value,
        "priority": "medium",
        "followup_frequency_hours": 24,
        "max_followup_attempts": 3,
        "current_attempt_count": 0,
        "escalated": False,
    }
    fields.update(overrides)
    return FollowupItem(**fields)


def _create_kwargs(**overrides):
    kwargs = {
        "title": "Ship report",
        "initial_message": "please ship",
        "source_type": "slack_message",
        "source_id": "1700000000.000100",
        "runtime_context": CTX,
    }
    kwargs.update(overrides)
    return kwargs


class TestEnsureUserIdFormat:
    def test_formats_bare_ids_and_collapses_double_at(self):
        assert fu._ensure_user_id_format("U07V0LB1CDD for visibility") == "@U07V0LB1CDD for visibility"
        assert fu._ensure_user_id_format("ping @@U07V0LB1CDD") == "ping @U07V0LB1CDD"
        assert fu._ensure_user_id_format("") == ""


class TestCreateFollowupItem:
    async def test_invalid_numeric_arguments(self):
        result = await fu.internal_create_followup_item(**_create_kwargs(followup_frequency_hours="soon"))
        assert result == {"success": False, "error": "Invalid followup_frequency_hours: 'soon'. Must be a number."}
        result = await fu.internal_create_followup_item(**_create_kwargs(max_followup_attempts="lots"))
        assert result == {"success": False, "error": "Invalid max_followup_attempts: 'lots'. Must be an integer."}

    async def test_creates_item_and_scheduled_task(self, db):
        result = await fu.internal_create_followup_item(
            **_create_kwargs(
                followup_frequency_hours="12h",
                max_followup_attempts="5.0",
                description="loop in user U07V0LB1CDD",
                priority="high",
                channel_id="C123",
                assignee="U07V0LB1CDD",
            )
        )
        assert result["success"] is True
        assert result["message"] == "Followup item created successfully: Ship report"

        item, task = db.added
        assert isinstance(item, FollowupItem)
        assert item.tenant_id == TENANT_ID
        assert item.agent_id == AGENT_ID
        assert item.description == "loop in @U07V0LB1CDD"
        assert item.status == FollowupStatus.PENDING.value
        assert item.followup_frequency_hours == 12.0
        assert item.max_followup_attempts == 5
        assert item.current_attempt_count == 0
        assert item.next_followup_at > datetime.now(UTC)

        assert isinstance(task, ScheduledTask)
        assert task.task_type == "followup_reminder"
        assert task.interval_seconds == 12 * 3600
        assert task.is_active is True
        assert task.next_run_at == item.next_followup_at
        assert task.config == {
            "followup_item_id": str(item.id),
            "agent_id": str(AGENT_ID),
            "action": "send_reminder",
        }
        assert result["scheduled_task_id"] == str(task.id)
        assert result["followup_item"]["id"] == str(item.id)
        assert result["followup_item"]["priority"] == "high"
        assert db.commit.await_count == 2

    async def test_accepts_runtime_context_object(self, db):
        result = await fu.internal_create_followup_item(**_create_kwargs(runtime_context=OBJ_CTX))
        assert result["success"] is True
        assert db.added[0].agent_id == AGENT_ID

    async def test_db_error(self, db):
        db.commit.side_effect = RuntimeError("db down")
        result = await fu.internal_create_followup_item(**_create_kwargs())
        assert result == {"success": False, "error": "db down"}


class TestListPendingFollowups:
    async def test_default_filters(self, db):
        items = [_item(), _item(title="Second")]
        db.execute.return_value = _result(many=items)
        result = await fu.internal_list_pending_followups(runtime_context=OBJ_CTX)
        assert result["success"] is True
        assert result["total"] == 2
        assert [i["title"] for i in result["followup_items"]] == ["Ship report", "Second"]
        sql = str(db.execute.await_args.args[0])
        assert "followup_items.status IN" in sql
        assert "LIMIT" in sql

    async def test_all_filters(self, db):
        result = await fu.internal_list_pending_followups(
            status="completed", priority="high", assignee="U1", due_soon=True, limit=5, runtime_context=CTX
        )
        assert result == {"success": True, "followup_items": [], "total": 0}
        sql = str(db.execute.await_args.args[0])
        assert "followup_items.status =" in sql
        assert "followup_items.priority =" in sql
        assert "followup_items.assignee =" in sql
        assert "followup_items.next_followup_at <=" in sql

    async def test_db_error(self, db):
        db.execute.side_effect = RuntimeError("db down")
        assert await fu.internal_list_pending_followups(runtime_context=CTX) == {"success": False, "error": "db down"}


class TestSendFollowupMessage:
    async def test_not_found(self, db):
        result = await fu.internal_send_followup_message(str(uuid.uuid4()), "hi", runtime_context=CTX)
        assert result == {"success": False, "error": "Followup item not found"}

    async def test_missing_channel(self, db):
        db.execute.return_value = _result(one=_item(channel_id=None))
        result = await fu.internal_send_followup_message(str(uuid.uuid4()), "hi", runtime_context=CTX)
        assert result == {"success": False, "error": "No channel ID for Slack message"}

    async def test_slack_channel_send_updates_item(self, db):
        item = _item()
        db.execute.return_value = _result(one=item)
        send = AsyncMock(return_value={"success": True, "message_ts": "1.2"})
        with patch(f"{MOD}.internal_slack_send_message", send):
            result = await fu.internal_send_followup_message(
                str(item.id), "any update?", message_channel="slack_channel", ai_reasoning="due", runtime_context=CTX
            )
        send.assert_awaited_once_with(
            channel_id="C123", text="any update?", thread_ts="1700000000.000100", runtime_context=CTX
        )
        assert result["success"] is True
        assert result["send_result"] == {"success": True, "message_ts": "1.2"}
        assert result["message"] == "Followup message sent (attempt 1/3)"
        assert item.current_attempt_count == 1
        assert item.status == FollowupStatus.IN_PROGRESS.value
        assert item.next_followup_at is not None
        (history,) = db.added
        assert isinstance(history, FollowupHistory)
        assert history.attempt_number == 1
        assert history.message_sent == "any update?"
        assert history.message_channel == "slack_channel"
        assert history.ai_reasoning == "due"
        db.commit.assert_awaited_once()

    async def test_dm_does_not_thread_and_escalates_at_max_attempts(self, db):
        item = _item(current_attempt_count=2)
        db.execute.return_value = _result(one=item)
        send = AsyncMock(return_value={"success": False})
        with patch(f"{MOD}.internal_slack_send_message", send):
            result = await fu.internal_send_followup_message(str(item.id), "last call", runtime_context=OBJ_CTX)
        assert send.await_args.kwargs["thread_ts"] is None
        assert result["success"] is True
        assert item.status == FollowupStatus.ESCALATED.value
        assert item.escalated is True
        assert item.escalated_at is not None
        assert item.next_followup_at is None

    async def test_email_channel_skips_slack(self, db):
        item = _item(channel_id=None)
        db.execute.return_value = _result(one=item)
        with patch(f"{MOD}.internal_slack_send_message", AsyncMock()) as send:
            result = await fu.internal_send_followup_message(
                str(item.id), "hi", message_channel="email", runtime_context=CTX
            )
        send.assert_not_awaited()
        assert result["send_result"] is None
        assert result["history"]["message_channel"] == "email"

    async def test_invalid_uuid(self, db):
        result = await fu.internal_send_followup_message("not-a-uuid", "hi", runtime_context=CTX)
        assert result["success"] is False
        assert "badly formed" in result["error"]


class TestMarkComplete:
    async def test_not_found(self, db):
        result = await fu.internal_mark_followup_complete(str(uuid.uuid4()), runtime_context=CTX)
        assert result == {"success": False, "error": "Followup item not found"}

    async def test_completes_and_deactivates_task(self, db):
        item = _item()
        task = SimpleNamespace(id=uuid.uuid4(), is_active=True)
        db.execute.side_effect = [_result(one=item), _result(one=task)]
        result = await fu.internal_mark_followup_complete(str(item.id), response_text="done!", runtime_context=OBJ_CTX)
        assert result["success"] is True
        assert "Ship report" in result["message"]
        assert item.status == FollowupStatus.COMPLETED.value
        assert item.response_text == "done!"
        assert item.completed_at is not None
        assert item.next_followup_at is None
        assert task.is_active is False
        db.commit.assert_awaited_once()

    async def test_completes_without_scheduled_task(self, db):
        item = _item()
        db.execute.side_effect = [_result(one=item), _result(one=None)]
        result = await fu.internal_mark_followup_complete(str(item.id), runtime_context=CTX)
        assert result["followup_item"]["status"] == "completed"

    async def test_db_error(self, db):
        db.execute.side_effect = RuntimeError("db down")
        result = await fu.internal_mark_followup_complete(str(uuid.uuid4()), runtime_context=CTX)
        assert result == {"success": False, "error": "db down"}


class TestGetHistory:
    async def test_not_found(self, db):
        result = await fu.internal_get_followup_history(str(uuid.uuid4()), runtime_context=CTX)
        assert result == {"success": False, "error": "Followup item not found"}

    async def test_returns_history(self, db):
        item = _item()
        history = FollowupHistory(
            id=uuid.uuid4(),
            followup_item_id=item.id,
            attempt_number=1,
            sent_at=datetime(2026, 1, 1, tzinfo=UTC),
            message_sent="ping",
            message_channel="slack_dm",
        )
        db.execute.side_effect = [_result(one=item), _result(many=[history])]
        result = await fu.internal_get_followup_history(str(item.id), runtime_context=OBJ_CTX)
        assert result["success"] is True
        assert result["total_attempts"] == 1
        assert result["history"][0]["message_sent"] == "ping"
        assert result["history"][0]["sent_at"] == "2026-01-01T00:00:00+00:00"
        assert result["followup_item"]["id"] == str(item.id)

    async def test_db_error(self, db):
        db.execute.side_effect = RuntimeError("db down")
        result = await fu.internal_get_followup_history(str(uuid.uuid4()), runtime_context=CTX)
        assert result == {"success": False, "error": "db down"}


class TestSearchSlackMentions:
    async def test_builds_query(self):
        search = AsyncMock(return_value={"success": True, "messages": []})
        with patch(f"{MOD}.internal_slack_search_messages", search):
            result = await fu.internal_search_slack_mentions(
                keywords=["deadline", "@john"], channels=["general", "eng"], runtime_context=CTX
            )
        assert result == {"success": True, "messages": []}
        search.assert_awaited_once_with(query="deadline @john in:general in:eng", count=100, runtime_context=CTX)

    async def test_search_error(self):
        with patch(f"{MOD}.internal_slack_search_messages", AsyncMock(side_effect=RuntimeError("slack down"))):
            result = await fu.internal_search_slack_mentions(runtime_context=CTX)
        assert result == {"success": False, "error": "slack down"}


class TestUpdatePriority:
    async def test_not_found(self, db):
        result = await fu.internal_update_followup_priority(str(uuid.uuid4()), "high", runtime_context=CTX)
        assert result == {"success": False, "error": "Followup item not found"}

    async def test_updates(self, db):
        item = _item()
        db.execute.return_value = _result(one=item)
        result = await fu.internal_update_followup_priority(str(item.id), "urgent", runtime_context=OBJ_CTX)
        assert result["success"] is True
        assert result["message"] == "Priority updated to urgent"
        assert item.priority == "urgent"
        assert result["followup_item"]["priority"] == "urgent"
        db.commit.assert_awaited_once()

    async def test_db_error(self, db):
        db.execute.side_effect = RuntimeError("db down")
        result = await fu.internal_update_followup_priority(str(uuid.uuid4()), "high", runtime_context=CTX)
        assert result == {"success": False, "error": "db down"}


class TestEscalate:
    async def test_missing_agent(self):
        result = await fu.internal_escalate_followup(str(uuid.uuid4()), ["U1"], runtime_context=SimpleNamespace())
        assert result == {"success": False, "error": "Missing agent_id in runtime context"}

    async def test_not_found(self, db):
        result = await fu.internal_escalate_followup(str(uuid.uuid4()), ["U1"], runtime_context=CTX)
        assert result == {"success": False, "error": "Followup item not found"}

    async def test_escalates_and_records_history(self, db):
        item = _item(current_attempt_count=3)
        db.execute.return_value = _result(one=item)
        result = await fu.internal_escalate_followup(str(item.id), ["U1", "boss@example.com"], runtime_context=OBJ_CTX)
        assert result["success"] is True
        assert result["escalation_targets"] == ["U1", "boss@example.com"]
        assert result["message"] == "Followup escalated to 2 target(s)"
        assert item.status == FollowupStatus.ESCALATED.value
        assert item.escalated is True
        assert item.escalated_at is not None
        (history,) = db.added
        assert history.attempt_number == 4
        assert history.message_channel == "escalation"
        assert history.message_sent == (
            "Escalated to: U1, boss@example.com. Reason: No response after maximum attempts"
        )
        assert db.commit.await_count == 2

    async def test_custom_reason(self, db):
        item = _item()
        db.execute.return_value = _result(one=item)
        await fu.internal_escalate_followup(str(item.id), ["U1"], escalation_reason="blocked", runtime_context=CTX)
        assert db.added[0].ai_reasoning == "blocked"
        assert db.added[0].message_sent == "Escalated to: U1. Reason: blocked"

    async def test_db_error(self, db):
        db.execute.side_effect = RuntimeError("db down")
        result = await fu.internal_escalate_followup(str(uuid.uuid4()), ["U1"], runtime_context=CTX)
        assert result == {"success": False, "error": "db down"}
