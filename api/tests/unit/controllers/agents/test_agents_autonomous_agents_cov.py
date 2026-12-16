"""Unit tests for the autonomous agents controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents import autonomous_agents as mod
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _res(scalar=None, items=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = items or []
    return result


def _agent(created_by=None):
    return SimpleNamespace(id=uuid.uuid4(), agent_name="Bot", autonomous_enabled=True, created_by=created_by)


def _task(**kw):
    base = {
        "id": uuid.uuid4(),
        "config": {"goal": "Do the daily thing", "max_steps": 7},
        "cron_expression": None,
        "interval_seconds": 300,
        "schedule_type": "interval",
        "is_active": True,
        "last_run_at": None,
        "next_run_at": None,
        "description": "d",
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _execution(result=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        status="completed",
        started_at=NOW,
        completed_at=NOW,
        execution_time_seconds=1.5,
        error_message=None,
        result=result,
    )


@pytest.fixture(autouse=True)
def plan_allows_creation():
    """A new autonomous schedule is checked against the plan's scheduled-task limit; here the plan allows it."""
    with patch.object(mod, "_enforce_scheduled_task_limit", new=AsyncMock()) as enforce:
        yield enforce


@pytest.fixture
def ctx():
    db = AsyncMock()
    db.add = MagicMock()
    account = SimpleNamespace(id=uuid.uuid4())
    tenant_id = uuid.uuid4()

    app = FastAPI()
    app.include_router(mod.router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: account

    with patch("src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=True)) as perm:
        yield SimpleNamespace(client=TestClient(app), db=db, account=account, tenant_id=tenant_id, perm=perm)


class TestHelpers:
    def test_task_to_status_without_task(self):
        out = mod._task_to_status(None, _agent(), [])
        assert out.enabled is True
        assert out.task_id is None

    @pytest.mark.parametrize(
        ("cron", "interval", "expected"),
        [("0 9 * * *", None, "0 9 * * *"), (None, 900, "15min"), (None, 42, "42s"), (None, None, None)],
    )
    def test_task_to_status_schedule_display(self, cron, interval, expected):
        task = _task(cron_expression=cron, interval_seconds=interval, config=None)
        out = mod._task_to_status(task, _agent(), [])
        assert out.schedule == expected
        assert out.max_steps == 20
        assert out.approval_mode == "smart"

    def test_execution_to_schema_preview(self):
        assert mod._execution_to_schema(_execution({"response_preview": "x" * 400})).output_preview == "x" * 300
        assert mod._execution_to_schema(_execution({"output": "hello"})).output_preview == "hello"
        assert mod._execution_to_schema(_execution({})).output_preview is None
        assert mod._execution_to_schema(_execution("not a dict")).output_preview is None


class TestGetConfig:
    def test_agent_not_found(self, ctx):
        ctx.db.execute.side_effect = [_res(None)]
        resp = ctx.client.get("/bot/autonomous")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Agent not found"

    def test_no_task(self, ctx):
        ctx.db.execute.side_effect = [_res(_agent()), _res(None)]
        resp = ctx.client.get("/bot/autonomous")
        assert resp.status_code == 200
        assert resp.json()["enabled"] is True
        assert resp.json()["recent_runs"] == []

    def test_with_task_and_runs(self, ctx):
        task = _task()
        ctx.db.execute.side_effect = [_res(_agent()), _res(task), _res(items=[_execution({"output": "done"})])]
        resp = ctx.client.get("/bot/autonomous")
        assert resp.status_code == 200
        data = resp.json()
        assert data["task_id"] == str(task.id)
        assert data["schedule"] == "5min"
        assert data["max_steps"] == 7
        assert data["recent_runs"][0]["output_preview"] == "done"


class TestCreateConfig:
    BODY = {"goal": "Summarise the inbox daily", "schedule": "hourly", "max_steps": 5}

    def test_conflict(self, ctx):
        ctx.db.execute.side_effect = [_res(_agent()), _res(_task())]
        resp = ctx.client.post("/bot/autonomous", json=self.BODY)
        assert resp.status_code == 409

    def test_created(self, ctx):
        agent = _agent()
        agent.autonomous_enabled = False
        ctx.db.execute.side_effect = [_res(agent), _res(None)]
        resp = ctx.client.post("/bot/autonomous", json=self.BODY)
        assert resp.status_code == 201
        data = resp.json()
        assert data["enabled"] is True
        assert data["schedule"] == "hourly"
        assert data["goal"] == self.BODY["goal"]
        assert data["max_steps"] == 5
        created = ctx.db.add.call_args.args[0]
        assert created.task_type == "autonomous_agent"
        assert created.created_by == ctx.account.id
        assert created.config["agent_id"] == str(agent.id)
        ctx.db.commit.assert_awaited_once()

    def test_forbidden_for_non_admin(self, ctx):
        ctx.perm.return_value = False
        resp = ctx.client.post("/bot/autonomous", json=self.BODY)
        assert resp.status_code == 403
        ctx.db.add.assert_not_called()

    def test_invalid_schedule_rejected(self, ctx):
        resp = ctx.client.post("/bot/autonomous", json={**self.BODY, "schedule": "whenever"})
        assert resp.status_code == 422


class TestUpdateConfig:
    def test_not_found(self, ctx):
        ctx.db.execute.side_effect = [_res(_agent()), _res(None)]
        resp = ctx.client.patch("/bot/autonomous", json={"max_steps": 3})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Autonomous config not found"

    def test_updates_everything(self, ctx):
        agent = _agent()
        task = _task()
        ctx.db.execute.side_effect = [_res(agent), _res(task), _res(items=[_execution()])]
        body = {
            "goal": "A brand new goal for the agent",
            "schedule": "daily",
            "max_steps": 9,
            "is_active": False,
            "require_approval": True,
            "approval_mode": "explicit",
            "require_approval_tools": ["send_email"],
            "approval_channel": "slack",
            "approval_channel_config": {"channel_id": "C1"},
            "approval_timeout_minutes": 30,
        }
        resp = ctx.client.patch("/bot/autonomous", json=body)
        assert resp.status_code == 200
        data = resp.json()
        assert data["goal"] == body["goal"]
        assert data["schedule"] == "0 9 * * *"
        assert data["schedule_type"] == "cron"
        assert data["is_active"] is False
        assert data["enabled"] is False
        assert data["require_approval_tools"] == ["send_email"]
        assert data["approval_timeout_minutes"] == 30
        assert len(data["recent_runs"]) == 1
        assert task.description == body["goal"]
        assert task.interval_seconds is None
        assert task.config["approval_channel_config"] == {"channel_id": "C1"}
        ctx.db.commit.assert_awaited_once()

    def test_empty_patch_keeps_config(self, ctx):
        task = _task()
        ctx.db.execute.side_effect = [_res(_agent()), _res(task), _res(items=[])]
        resp = ctx.client.patch("/bot/autonomous", json={})
        assert resp.status_code == 200
        assert task.config == {"goal": "Do the daily thing", "max_steps": 7}
        assert task.interval_seconds == 300


class TestDeleteConfig:
    def test_delete_with_task(self, ctx):
        agent, task = _agent(), _task()
        ctx.db.execute.side_effect = [_res(agent), _res(task)]
        resp = ctx.client.delete("/bot/autonomous")
        assert resp.status_code == 204
        ctx.db.delete.assert_awaited_once_with(task)
        assert agent.autonomous_enabled is False

    def test_delete_without_task(self, ctx):
        agent = _agent()
        ctx.db.execute.side_effect = [_res(agent), _res(None)]
        resp = ctx.client.delete("/bot/autonomous")
        assert resp.status_code == 204
        ctx.db.delete.assert_not_awaited()
        assert agent.autonomous_enabled is False
        ctx.db.commit.assert_awaited_once()


class TestTrigger:
    def test_creator_triggers(self, ctx):
        task = _task()
        ctx.db.execute.side_effect = [_res(_agent(created_by=ctx.account.id)), _res(task)]
        with patch("src.tasks.scheduled_tasks.execute_scheduled_task") as celery_task:
            resp = ctx.client.post("/bot/autonomous/trigger")
        assert resp.status_code == 202
        assert resp.json() == {"queued": True, "task_id": str(task.id)}
        celery_task.delay.assert_called_once_with(str(task.id))
        ctx.perm.assert_not_awaited()

    def test_non_creator_non_admin_forbidden(self, ctx):
        ctx.perm.return_value = False
        ctx.db.execute.side_effect = [_res(_agent(created_by=uuid.uuid4()))]
        resp = ctx.client.post("/bot/autonomous/trigger")
        assert resp.status_code == 403

    def test_admin_without_config(self, ctx):
        ctx.db.execute.side_effect = [_res(_agent(created_by=uuid.uuid4())), _res(None)]
        resp = ctx.client.post("/bot/autonomous/trigger")
        assert resp.status_code == 404


class TestMemory:
    def test_get_memory_no_task(self, ctx):
        ctx.db.execute.side_effect = [_res(_agent()), _res(None)]
        resp = ctx.client.get("/bot/autonomous/memory")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_get_memory_no_conversation(self, ctx):
        ctx.db.execute.side_effect = [_res(_agent()), _res(_task(config=None))]
        assert ctx.client.get("/bot/autonomous/memory").json() == []

    def test_get_memory_returns_oldest_first(self, ctx):
        task = _task(config={"autonomous_conversation_id": str(uuid.uuid4())})
        newer = SimpleNamespace(id=uuid.uuid4(), role="assistant", content="second", created_at=NOW)
        older = SimpleNamespace(id=uuid.uuid4(), role="user", content="first", created_at=NOW)
        conv = SimpleNamespace(id=uuid.uuid4())
        ctx.db.execute.side_effect = [_res(_agent()), _res(task), _res(conv), _res(items=[newer, older])]
        resp = ctx.client.get("/bot/autonomous/memory")
        assert resp.status_code == 200
        assert [m["content"] for m in resp.json()] == ["first", "second"]

    def test_clear_memory_no_task(self, ctx):
        ctx.db.execute.side_effect = [_res(_agent()), _res(None)]
        resp = ctx.client.delete("/bot/autonomous/memory")
        assert resp.status_code == 204
        ctx.db.commit.assert_not_awaited()

    def test_clear_memory_no_conversation(self, ctx):
        ctx.db.execute.side_effect = [_res(_agent()), _res(_task(config={}))]
        resp = ctx.client.delete("/bot/autonomous/memory")
        assert resp.status_code == 204
        ctx.db.commit.assert_not_awaited()

    def test_clear_memory_resets_conversation(self, ctx):
        task = _task(config={"autonomous_conversation_id": str(uuid.uuid4())})
        conv = SimpleNamespace(
            id=uuid.uuid4(),
            context_summary="s",
            summary_updated_at=NOW,
            summary_message_count=4,
            total_tokens_estimated=99,
            message_count=4,
        )
        ctx.db.execute.side_effect = [_res(_agent()), _res(task), _res(conv), _res()]
        resp = ctx.client.delete("/bot/autonomous/memory")
        assert resp.status_code == 204
        assert ctx.db.execute.await_count == 4
        assert conv.context_summary is None
        assert conv.summary_updated_at is None
        assert (conv.summary_message_count, conv.total_tokens_estimated, conv.message_count) == (0, 0, 0)
        ctx.db.commit.assert_awaited_once()

    def test_clear_memory_conversation_missing(self, ctx):
        task = _task(config={"autonomous_conversation_id": str(uuid.uuid4())})
        ctx.db.execute.side_effect = [_res(_agent()), _res(task), _res(None)]
        resp = ctx.client.delete("/bot/autonomous/memory")
        assert resp.status_code == 204
        assert ctx.db.execute.await_count == 3
        ctx.db.commit.assert_not_awaited()


class TestApprovals:
    def test_list_pending(self, ctx):
        approval = SimpleNamespace(
            id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            agent_name="Bot",
            tool_name="send_email",
            tool_args={"to": "a@b.c"},
            status="pending",
            notification_channel="slack",
            expires_at=NOW,
            created_at=NOW,
        )
        ctx.db.execute.side_effect = [_res(_agent()), _res(items=[approval])]
        resp = ctx.client.get("/bot/autonomous/approvals")
        assert resp.status_code == 200
        assert resp.json()[0]["tool_name"] == "send_email"
        assert resp.json()[0]["id"] == str(approval.id)

    def test_respond_not_found(self, ctx):
        ctx.db.execute.side_effect = [_res(_agent(created_by=ctx.account.id)), _res(None)]
        resp = ctx.client.post(f"/bot/autonomous/approvals/{uuid.uuid4()}/respond", json={"decision": "approved"})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Approval request not found"

    def test_respond_success(self, ctx):
        approval_id = uuid.uuid4()
        ctx.db.execute.side_effect = [_res(_agent(created_by=ctx.account.id)), _res(SimpleNamespace(id=approval_id))]
        with patch("src.services.human_approval_service.HumanApprovalService") as svc_cls:
            svc_cls.return_value.respond_to_approval = AsyncMock(return_value={"status": "approved"})
            resp = ctx.client.post(
                f"/bot/autonomous/approvals/{approval_id}/respond",
                json={"decision": "approved", "feedback_text": "ok"},
            )
        assert resp.status_code == 200
        assert resp.json() == {"status": "approved"}
        kwargs = svc_cls.return_value.respond_to_approval.await_args.kwargs
        assert kwargs["approval_id"] == approval_id
        assert kwargs["decision"] == "approved"
        assert kwargs["feedback_text"] == "ok"
        assert kwargs["tenant_id"] == ctx.tenant_id
