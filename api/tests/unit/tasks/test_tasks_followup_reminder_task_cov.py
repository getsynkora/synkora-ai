"""Coverage tests for src/tasks/followup_reminder_task.py (all I/O mocked)."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.agent import Agent
from src.models.followup import FollowupItem, FollowupStatus
from src.models.scheduled_task import ScheduledTask
from src.tasks import followup_reminder_task as frt

TASK_ID = str(uuid.uuid4())
TENANT = uuid.uuid4()
AGENT = uuid.uuid4()
ITEM = uuid.uuid4()


def _make_db(by_model):
    """Build a session whose query(Model).filter(...).first()/all() pops queued results per model."""
    db = MagicMock()

    def query(model):
        q = MagicMock()
        q.filter.return_value.first.side_effect = lambda: by_model[model].pop(0)
        q.filter.return_value.all.side_effect = lambda: by_model[model].pop(0)
        return q

    db.query.side_effect = query
    return db


def _task():
    task = MagicMock()
    task.id = uuid.UUID(TASK_ID)
    task.tenant_id = TENANT
    task.is_active = True
    task.config = {"agent_id": str(AGENT), "followup_item_id": str(ITEM)}
    return task


def _item(**overrides):
    item = MagicMock()
    item.id = ITEM
    item.tenant_id = TENANT
    item.agent_id = AGENT
    item.title = "Deploy plan"
    item.description = "Need the rollout doc"
    item.status = FollowupStatus.PENDING.value
    item.current_attempt_count = 0
    item.max_followup_attempts = 3
    item.mentioned_users = []
    item.source_url = None
    item.next_followup_at = datetime(2026, 1, 2, tzinfo=UTC)
    for key, value in overrides.items():
        setattr(item, key, value)
    return item


def _run(db, send_result=None, config=None):
    send = AsyncMock(return_value=send_result or {"success": True})
    with (
        patch.object(frt, "get_db", return_value=iter([db])),
        patch.object(frt, "internal_send_followup_message", send),
        patch.object(frt, "RuntimeContext") as ctx_cls,
    ):
        result = frt.execute_followup_reminder(
            TASK_ID, str(TENANT), str(AGENT), config if config is not None else {"followup_item_id": str(ITEM)}
        )
    return result, send, ctx_cls


class TestExecuteFollowupReminder:
    def test_missing_followup_item_id(self):
        with patch.object(frt, "get_db") as get_db:
            result = frt.execute_followup_reminder(TASK_ID, str(TENANT), str(AGENT), {})
        assert result == {"success": False, "error": "Missing followup_item_id in task_config"}
        get_db.assert_not_called()

    def test_scheduled_task_unavailable(self):
        db = _make_db({ScheduledTask: [None]})
        result, send, _ = _run(db)
        assert result == {"success": False, "error": "Scheduled task unavailable"}
        send.assert_not_awaited()
        db.close.assert_called_once()

    def test_agent_unavailable(self):
        db = _make_db({ScheduledTask: [_task()], Agent: [None]})
        result, send, _ = _run(db)
        assert result == {"success": False, "error": "Agent unavailable in this tenant"}
        send.assert_not_awaited()

    def test_followup_item_not_found(self):
        db = _make_db({ScheduledTask: [_task()], Agent: [MagicMock()], FollowupItem: [None]})
        result, _, _ = _run(db)
        assert result == {"success": False, "error": "Followup item not found", "should_disable_task": True}

    def test_invalid_task_config_is_reported(self):
        task = _task()
        task.config = {"agent_id": "not-a-uuid"}
        db = _make_db({ScheduledTask: [task]})
        result, _, _ = _run(db)
        assert result["success"] is False
        assert "badly formed" in result["error"]
        db.close.assert_called_once()

    def test_inactive_followup_disables_task(self):
        task = _task()
        item = _item(status=FollowupStatus.COMPLETED.value)
        db = _make_db({ScheduledTask: [task, task], Agent: [MagicMock()], FollowupItem: [item]})

        result, send, _ = _run(db)

        assert result == {
            "success": True,
            "message": "Followup is completed, task disabled",
            "should_disable_task": True,
        }
        assert task.is_active is False
        db.commit.assert_called_once()
        send.assert_not_awaited()

    def test_inactive_followup_without_scheduled_task(self):
        item = _item(status=FollowupStatus.CANCELLED.value)
        db = _make_db({ScheduledTask: [_task(), None], Agent: [MagicMock()], FollowupItem: [item]})
        result, _, _ = _run(db)
        assert result["should_disable_task"] is True
        db.commit.assert_not_called()

    def test_max_attempts_escalates(self):
        task = _task()
        item = _item(current_attempt_count=3)
        db = _make_db({ScheduledTask: [task, task], Agent: [MagicMock()], FollowupItem: [item]})

        result, send, _ = _run(db)

        assert result == {
            "success": True,
            "message": "Max attempts reached, followup escalated",
            "should_disable_task": True,
        }
        assert item.status == FollowupStatus.ESCALATED.value
        assert item.escalated is True
        assert item.escalated_at is not None
        assert item.next_followup_at is None
        assert task.is_active is False
        assert db.commit.call_count == 2
        send.assert_not_awaited()

    def test_sends_reminder_and_reschedules(self):
        task = _task()
        item = _item()
        db = _make_db({ScheduledTask: [task, task], Agent: [MagicMock()], FollowupItem: [item]})

        result, send, ctx_cls = _run(db)

        assert result == {
            "success": True,
            "message": "Followup reminder sent (attempt 1)",
            "followup_item_id": str(ITEM),
            "next_run_at": item.next_followup_at.isoformat(),
        }
        ctx_cls.assert_called_once_with(tenant_id=TENANT, agent_id=AGENT, db_session=db)
        kwargs = send.await_args.kwargs
        assert kwargs["followup_item_id"] == str(ITEM)
        assert "Deploy plan" in kwargs["message"]
        assert kwargs["message_channel"] == "slack_channel"
        assert kwargs["ai_reasoning"] == "Automated followup reminder (attempt 1)"
        assert kwargs["runtime_context"] is ctx_cls.return_value
        assert task.next_run_at == item.next_followup_at
        assert task.last_run_at is not None
        db.commit.assert_called_once()
        db.close.assert_called_once()

    def test_no_next_followup_deactivates_task(self):
        task = _task()
        item = _item(next_followup_at=None)
        db = _make_db({ScheduledTask: [task, task], Agent: [MagicMock()], FollowupItem: [item]})

        result, _, _ = _run(db)

        assert result["success"] is True
        assert result["next_run_at"] is None
        assert task.is_active is False

    def test_dms_sent_to_mentioned_users(self):
        task = _task()
        item = _item(mentioned_users=["U1", "U2", "U3"], current_attempt_count=1)
        db = _make_db({ScheduledTask: [task, task], Agent: [MagicMock()], FollowupItem: [item]})
        dm = AsyncMock(side_effect=[{"success": True}, {}, RuntimeError("slack down")])

        with patch("src.services.agents.internal_tools.slack_tools.internal_slack_send_dm", dm):
            result, _, ctx_cls = _run(db)

        assert result["success"] is True
        assert result["message"] == "Followup reminder sent (attempt 2)"
        assert dm.await_count == 3
        first = dm.await_args_list[0].kwargs
        assert first["user_id"] == "U1"
        assert "This is a reminder about *Deploy plan*" in first["text"]
        assert first["runtime_context"] is ctx_cls.return_value

    def test_send_failure(self):
        item = _item(mentioned_users=["U1"])
        db = _make_db({ScheduledTask: [_task()], Agent: [MagicMock()], FollowupItem: [item]})
        dm = AsyncMock()

        with patch("src.services.agents.internal_tools.slack_tools.internal_slack_send_dm", dm):
            result, _, _ = _run(db, send_result={"success": False, "error": "channel gone"})

        assert result == {"success": False, "error": "Failed to send message: channel gone"}
        dm.assert_not_awaited()
        db.commit.assert_not_called()

    def test_get_db_failure(self):
        with patch.object(frt, "get_db", side_effect=RuntimeError("no db")):
            result = frt.execute_followup_reminder(TASK_ID, str(TENANT), str(AGENT), {"followup_item_id": str(ITEM)})
        assert result == {"success": False, "error": "no db"}


class TestGenerateFollowupMessage:
    def test_first_attempt_with_description_and_link(self):
        msg = frt._generate_followup_message(_item(source_url="https://slack/x"), 1)
        assert "Just following up on: *Deploy plan*" in msg
        assert "Need the rollout doc" in msg
        assert msg.endswith("[View original message](https://slack/x)")

    def test_first_attempt_without_description(self):
        msg = frt._generate_followup_message(_item(description=None), 1)
        assert msg == "👋 Hi! Just following up on: *Deploy plan*\n\nAny updates you can share?"

    def test_second_attempt_mentions_users(self):
        msg = frt._generate_followup_message(_item(mentioned_users=["U1", "U2"]), 2)
        assert "still waiting for an update" in msg
        assert "cc: <@U1> <@U2>" in msg
        assert msg.endswith("Could you please provide a status update?")

    def test_second_attempt_without_mentions(self):
        assert "cc:" not in frt._generate_followup_message(_item(), 2)

    def test_third_attempt_is_urgent(self):
        msg = frt._generate_followup_message(_item(mentioned_users=["U9"]), 4)
        assert msg.startswith("⚠️ *Urgent:*")
        assert "cc: <@U9>" in msg
        assert "This is followup attempt 4." in msg

    def test_third_attempt_without_mentions(self):
        assert "cc:" not in frt._generate_followup_message(_item(), 3)


class TestGenerateDmMessage:
    def test_first(self):
        msg = frt._generate_dm_message(_item(source_url="https://slack/x"), 1)
        assert msg.startswith("Hi! 👋\n\nI'm following up on *Deploy plan*")
        assert "Need the rollout doc" in msg
        assert "This is followup #1." in msg
        assert msg.endswith("[View original message](https://slack/x)")

    def test_second(self):
        msg = frt._generate_dm_message(_item(description=None), 2)
        assert msg == (
            "Hi there,\n\nThis is a reminder about *Deploy plan*"
            "\n\nCould you please provide an update? This is followup #2."
        )

    def test_urgent(self):
        msg = frt._generate_dm_message(_item(), 3)
        assert msg.startswith("⚠️ Urgent reminder:\n\n*Deploy plan*")
        assert "followup #3" in msg


class TestProcessDueFollowups:
    def test_processes_each_due_followup(self):
        f1, f2, f3 = _item(id=uuid.uuid4()), _item(id=uuid.uuid4()), _item(id=uuid.uuid4())
        sched = _task()
        db = _make_db({FollowupItem: [[f1, f2, f3]], ScheduledTask: [sched, None, sched]})

        with (
            patch.object(frt, "get_db", return_value=iter([db])),
            patch.object(frt, "execute_followup_reminder") as execute,
        ):
            execute.side_effect = [{"success": True}, RuntimeError("boom")]
            result = frt.process_due_followups()

        assert result == {
            "success": True,
            "processed": 2,
            "results": [
                {"followup_id": str(f1.id), "result": {"success": True}},
                {"followup_id": str(f3.id), "error": "boom"},
            ],
        }
        execute.assert_any_call(
            task_id=str(sched.id), tenant_id=str(TENANT), agent_id=str(AGENT), task_config=sched.config
        )
        db.close.assert_called_once()

    def test_nothing_due(self):
        db = _make_db({FollowupItem: [[]]})
        with patch.object(frt, "get_db", return_value=iter([db])):
            assert frt.process_due_followups() == {"success": True, "processed": 0, "results": []}

    def test_query_failure(self):
        db = MagicMock()
        db.query.side_effect = RuntimeError("db down")
        with patch.object(frt, "get_db", return_value=iter([db])):
            result = frt.process_due_followups()
        assert result == {"success": False, "error": "db down"}
        db.close.assert_called_once()

    @pytest.mark.parametrize("exc", [RuntimeError("pool exhausted")])
    def test_get_db_failure(self, exc):
        with patch.object(frt, "get_db", side_effect=exc):
            assert frt.process_due_followups() == {"success": False, "error": "pool exhausted"}
