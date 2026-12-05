"""Coverage tests for role_tools.py (error paths, escalation flow, role lookups)."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.services.agents.internal_tools import role_tools as mod

TENANT = uuid4()
AGENT = uuid4()
PROJECT = str(uuid4())
CTX = {"tenant_id": str(TENANT), "agent_id": str(AGENT), "conversation_id": str(uuid4())}


def _scalar(value):
    r = MagicMock()
    r.scalar_one_or_none.return_value = value
    return r


@pytest.fixture
def db(monkeypatch):
    session = MagicMock()
    session.execute = AsyncMock()

    async def _get_async_db():
        yield session

    monkeypatch.setattr("src.core.database.get_async_db", _get_async_db)
    return session


@pytest.fixture
def broken_db(monkeypatch):
    def _get_async_db():
        raise RuntimeError("db unavailable")

    monkeypatch.setattr("src.core.database.get_async_db", _get_async_db)


@pytest.fixture
def project_service(monkeypatch, db):
    service = MagicMock()
    service.get_project = AsyncMock()
    service.get_context = AsyncMock()
    service.set_context_value = AsyncMock()
    service.get_project_agents = AsyncMock()
    monkeypatch.setattr("src.services.roles.project_service.ProjectService", MagicMock(return_value=service))
    monkeypatch.setattr(mod, "_authorized_project_tenant", AsyncMock(return_value=TENANT))
    return service


class TestProjectTools:
    async def test_get_project_info_error(self, broken_db):
        assert await mod.internal_get_project_info(PROJECT, runtime_context=CTX) == {"error": "db unavailable"}

    async def test_get_project_context_missing_project(self, project_service):
        project_service.get_context.return_value = None
        result = await mod.internal_get_project_context(PROJECT, runtime_context=CTX)
        assert result == {"error": f"Project not found: {PROJECT}"}

    async def test_get_project_context_error(self, project_service):
        project_service.get_context.side_effect = RuntimeError("ctx boom")
        assert await mod.internal_get_project_context(PROJECT, runtime_context=CTX) == {"error": "ctx boom"}

    async def test_update_context_failure(self, project_service):
        project_service.set_context_value.return_value = None
        result = await mod.internal_update_project_context(PROJECT, "k", "v", runtime_context=CTX)
        assert result == {"error": "Failed to update context"}
        assert project_service.set_context_value.await_args.kwargs["tenant_id"] == TENANT

    async def test_update_context_error(self, project_service):
        project_service.set_context_value.side_effect = RuntimeError("write failed")
        result = await mod.internal_update_project_context(PROJECT, "k", "v", runtime_context=CTX)
        assert result == {"error": "write failed"}

    async def test_get_project_agents_error(self, project_service):
        project_service.get_project_agents.side_effect = RuntimeError("agents boom")
        assert await mod.internal_get_project_agents(PROJECT, runtime_context=CTX) == {"error": "agents boom"}


class TestEscalateToHuman:
    @pytest.fixture
    def escalation_service(self, monkeypatch):
        service = MagicMock()
        service.create_escalation = AsyncMock()
        service.get_escalation = AsyncMock()
        monkeypatch.setattr(
            "src.services.roles.human_escalation_service.HumanEscalationService", MagicMock(return_value=service)
        )
        return service

    def _call(self, **kwargs):
        return mod.internal_escalate_to_human(
            reason="uncertainty", subject="S" * 150, message="please help", runtime_context=CTX, **kwargs
        )

    async def test_agent_not_found(self, db):
        db.execute.return_value = _scalar(None)
        assert await self._call() == {"error": "Agent not found"}

    async def test_no_human_contact(self, db):
        db.execute.return_value = _scalar(SimpleNamespace(human_contact_id=None))
        assert await self._call() == {"error": "No human contact linked to this agent. Cannot escalate."}

    async def test_not_assigned_to_project(self, db):
        db.execute.side_effect = [_scalar(SimpleNamespace(human_contact_id=uuid4())), _scalar(None)]
        assert await self._call() == {"error": "Agent is not assigned to any project. Cannot escalate."}

    async def test_success(self, db, escalation_service):
        human_id, project_id, esc_id = uuid4(), uuid4(), uuid4()
        agent = SimpleNamespace(human_contact_id=human_id, tenant_id=TENANT)
        db.execute.side_effect = [_scalar(agent), _scalar(SimpleNamespace(project_id=project_id))]
        escalation_service.create_escalation.return_value = SimpleNamespace(
            id=esc_id, status="notified", to_human=SimpleNamespace(name="Dana"), notification_channels=["email"]
        )
        result = await self._call(priority="urgent", context_summary="tried X")
        assert result == {
            "success": True,
            "escalation_id": str(esc_id),
            "status": "notified",
            "notified_human": "Dana",
            "notification_channels": ["email"],
            "message": "Escalation created and Dana has been notified.",
        }
        kwargs = escalation_service.create_escalation.await_args.kwargs
        assert kwargs["tenant_id"] == TENANT
        assert kwargs["project_id"] == project_id
        assert kwargs["to_human_id"] == human_id
        assert kwargs["subject"] == "S" * 100
        assert kwargs["priority"] == "urgent"
        assert kwargs["context_summary"] == "tried X"
        assert str(kwargs["conversation_id"]) == CTX["conversation_id"]
        assert kwargs["auto_notify"] is True

    async def test_success_without_human_object(self, db, escalation_service):
        agent = SimpleNamespace(human_contact_id=uuid4(), tenant_id=TENANT)
        db.execute.side_effect = [_scalar(agent), _scalar(SimpleNamespace(project_id=uuid4()))]
        escalation_service.create_escalation.return_value = SimpleNamespace(
            id=uuid4(), status="pending", to_human=None, notification_channels=[]
        )
        result = await mod.internal_escalate_to_human(
            reason="r", subject="s", message="m", runtime_context={"agent_id": str(AGENT)}
        )
        assert result["notified_human"] is None
        assert result["message"] == "Escalation created and human has been notified."
        assert escalation_service.create_escalation.await_args.kwargs["conversation_id"] is None

    async def test_value_error(self, db, escalation_service):
        agent = SimpleNamespace(human_contact_id=uuid4(), tenant_id=TENANT)
        db.execute.side_effect = [_scalar(agent), _scalar(SimpleNamespace(project_id=uuid4()))]
        escalation_service.create_escalation.side_effect = ValueError("invalid priority")
        assert await self._call() == {"error": "invalid priority"}

    async def test_unexpected_error(self, db):
        db.execute.side_effect = RuntimeError("db died")
        assert await self._call() == {"error": "db died"}


class TestGetMyHumanContact:
    @pytest.fixture
    def contact_service(self, monkeypatch, db):
        service = MagicMock()
        service.get_contact_for_agent = AsyncMock()
        monkeypatch.setattr(
            "src.services.roles.human_contact_service.HumanContactService", MagicMock(return_value=service)
        )
        return service

    async def test_missing_agent_id(self):
        result = await mod.internal_get_my_human_contact(runtime_context={"tenant_id": "t"})
        assert result == {"error": "Agent ID not found in runtime context"}

    async def test_no_contact(self, contact_service):
        contact_service.get_contact_for_agent.return_value = None
        result = await mod.internal_get_my_human_contact(runtime_context=CTX)
        assert result == {"success": False, "error": "No human contact linked to this agent"}
        contact_service.get_contact_for_agent.assert_awaited_once_with(AGENT)

    async def test_error(self, contact_service):
        contact_service.get_contact_for_agent.side_effect = RuntimeError("lookup failed")
        assert await mod.internal_get_my_human_contact(runtime_context=CTX) == {"error": "lookup failed"}


class TestCheckEscalationStatus:
    @pytest.fixture
    def escalation_service(self, monkeypatch, db):
        service = MagicMock()
        service.get_escalation = AsyncMock()
        monkeypatch.setattr(
            "src.services.roles.human_escalation_service.HumanEscalationService", MagicMock(return_value=service)
        )
        return service

    async def test_includes_human_response_and_notification_time(self, escalation_service):
        esc_id = uuid4()
        resolved = datetime(2025, 3, 1, 12, 0, tzinfo=UTC)
        notified = datetime(2025, 3, 1, 11, 0, tzinfo=UTC)
        escalation_service.get_escalation.return_value = SimpleNamespace(
            id=esc_id,
            tenant_id=TENANT,
            from_agent_id=AGENT,
            status="resolved",
            subject="Sub",
            reason="uncertainty",
            priority="high",
            created_at=None,
            is_resolved=True,
            is_pending=False,
            human_response="Go ahead",
            resolved_at=resolved,
            notification_sent_at=notified,
        )
        result = await mod.internal_check_escalation_status(str(esc_id), runtime_context=CTX)
        assert result["success"] is True
        assert result["human_response"] == "Go ahead"
        assert result["resolved_at"] == resolved.isoformat()
        assert result["notification_sent_at"] == notified.isoformat()
        assert result["is_resolved"] is True

    async def test_other_agents_escalation_is_hidden(self, escalation_service):
        esc_id = str(uuid4())
        escalation_service.get_escalation.return_value = SimpleNamespace(tenant_id=TENANT, from_agent_id=uuid4())
        result = await mod.internal_check_escalation_status(esc_id, runtime_context=CTX)
        assert result == {"error": f"Escalation not found: {esc_id}"}

    async def test_error(self, escalation_service):
        escalation_service.get_escalation.side_effect = RuntimeError("svc down")
        result = await mod.internal_check_escalation_status(str(uuid4()), runtime_context=CTX)
        assert result == {"error": "svc down"}


class TestGetMyRole:
    async def test_missing_agent_id(self):
        assert await mod.internal_get_my_role(runtime_context={"x": 1}) == {
            "error": "Agent ID not found in runtime context"
        }

    async def test_agent_not_found(self, db):
        db.execute.return_value = _scalar(None)
        assert await mod.internal_get_my_role(runtime_context=CTX) == {"error": "Agent not found"}

    async def test_no_role(self, db):
        db.execute.return_value = _scalar(SimpleNamespace(role=None))
        assert await mod.internal_get_my_role(runtime_context=CTX) == {
            "success": False,
            "error": "No role assigned to this agent",
        }

    async def test_error(self, db):
        db.execute.side_effect = RuntimeError("query failed")
        assert await mod.internal_get_my_role(runtime_context=CTX) == {"error": "query failed"}


class TestGetPendingEscalations:
    async def test_requires_context(self):
        assert await mod.internal_get_pending_escalations() == {"error": "Runtime context required"}

    async def test_missing_agent_id(self):
        result = await mod.internal_get_pending_escalations(runtime_context={"tenant_id": "t"})
        assert result == {"error": "Agent ID not found in runtime context"}

    async def test_lists_escalations(self, db):
        created = datetime(2025, 4, 1, 9, 0, tzinfo=UTC)
        first = SimpleNamespace(
            id=uuid4(),
            subject="Need approval",
            reason="approval_needed",
            priority="high",
            status="pending",
            created_at=created,
            to_human=SimpleNamespace(name="Dana"),
        )
        second = SimpleNamespace(
            id=uuid4(),
            subject="Blocked",
            reason="blocker",
            priority="low",
            status="notified",
            created_at=None,
            to_human=None,
        )
        result_obj = MagicMock()
        result_obj.scalars.return_value.all.return_value = [first, second]
        db.execute.return_value = result_obj
        result = await mod.internal_get_pending_escalations(runtime_context=CTX)
        assert result["success"] is True
        assert result["pending_count"] == 2
        assert result["escalations"][0] == {
            "id": str(first.id),
            "subject": "Need approval",
            "reason": "approval_needed",
            "priority": "high",
            "status": "pending",
            "created_at": created.isoformat(),
            "to_human": "Dana",
        }
        assert result["escalations"][1]["created_at"] is None
        assert result["escalations"][1]["to_human"] is None
        db.execute.assert_awaited_once()

    async def test_error(self, db):
        db.execute.side_effect = RuntimeError("timeout")
        assert await mod.internal_get_pending_escalations(runtime_context=CTX) == {"error": "timeout"}
