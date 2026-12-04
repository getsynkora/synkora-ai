"""Extra coverage for the scheduled tasks controller: validation, error mapping, list enrichment, cancel."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.scheduled_tasks import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.scheduled_task import TaskStatus
from src.services.auth_service import AuthService

TENANT_ID = uuid.uuid4()
ACCOUNT_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
def admin_role(monkeypatch):
    monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))


@pytest.fixture
def service():
    with patch("src.controllers.scheduled_tasks.SchedulerService") as cls:
        instance = AsyncMock()
        instance.execute_task_async = MagicMock()
        instance.validate_cron = MagicMock()
        cls.return_value = instance
        yield instance


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def client(service, db):
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=ACCOUNT_ID)
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    return TestClient(app)


def _task(**overrides):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    fields = {
        "id": uuid.uuid4(),
        "tenant_id": TENANT_ID,
        "name": "Task",
        "description": None,
        "task_type": "agent_task",
        "schedule_type": "interval",
        "cron_expression": None,
        "interval_seconds": 60,
        "database_connection_id": None,
        "query": None,
        "config": {},
        "is_active": True,
        "last_run_at": None,
        "next_run_at": None,
        "last_run_status": None,
        "created_at": now,
        "updated_at": now,
        "created_by": ACCOUNT_ID,
        "executions": [],
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


class TestCreate:
    def test_database_query_requires_connection_id(self, client, service):
        resp = client.post(
            "/scheduled-tasks", json={"name": "t", "task_type": "database_query", "interval_seconds": 60, "query": "x"}
        )
        assert resp.status_code == 400
        assert "database_connection_id is required" in resp.json()["detail"]
        service.create_agent_task.assert_not_called()

    def test_chart_generation_requires_query(self, client, service):
        resp = client.post(
            "/scheduled-tasks",
            json={"name": "t", "task_type": "chart_generation", "interval_seconds": 60, "database_connection_id": 3},
        )
        assert resp.status_code == 400
        assert "query is required" in resp.json()["detail"]
        service.create_agent_task.assert_not_called()

    @pytest.mark.parametrize("task_type", ["agent_task", "followup_reminder"])
    def test_agent_tasks_require_agent_id(self, client, service, task_type):
        resp = client.post("/scheduled-tasks", json={"name": "t", "task_type": task_type, "interval_seconds": 60})
        assert resp.status_code == 400
        assert "agent_id is required" in resp.json()["detail"]
        service.create_agent_task.assert_not_called()

    def test_chart_config_connection_and_query_are_merged_into_config(self, client, service):
        service.create_agent_task.return_value = _task(task_type="chart_generation")
        resp = client.post(
            "/scheduled-tasks",
            json={
                "name": "chart",
                "task_type": "chart_generation",
                "interval_seconds": 120,
                "database_connection_id": 7,
                "query": "SELECT 1",
                "chart_config": {"type": "bar"},
                "config": {"k": "v"},
                "is_active": False,
            },
        )
        assert resp.status_code == 201
        kwargs = service.create_agent_task.call_args.kwargs
        assert kwargs["config"] == {
            "k": "v",
            "chart_config": {"type": "bar"},
            "database_connection_id": 7,
            "query": "SELECT 1",
        }
        assert kwargs["tenant_id"] == TENANT_ID
        assert kwargs["created_by"] == ACCOUNT_ID
        assert kwargs["interval_seconds"] == 120
        assert kwargs["is_active"] is False

    def test_service_value_error_is_400(self, client, service):
        service.create_agent_task.side_effect = ValueError("interval too small")
        resp = client.post(
            "/scheduled-tasks",
            json={"name": "t", "task_type": "agent_task", "interval_seconds": 1, "config": {"agent_id": "a"}},
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == "interval too small"

    def test_unexpected_error_is_500_without_leaking_details(self, client, service):
        service.create_agent_task.side_effect = RuntimeError("db password=hunter2")
        resp = client.post(
            "/scheduled-tasks",
            json={"name": "t", "task_type": "agent_task", "interval_seconds": 60, "config": {"agent_id": "a"}},
        )
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to create scheduled task"


class TestList:
    def test_followup_task_takes_status_from_the_followup_item(self, client, service, db):
        task = _task(task_type="followup_reminder", config={"followup_item_id": 5, "agent_id": "agent-1"})
        service.list_tasks.return_value = [task]
        db.execute.return_value = _result(SimpleNamespace(status="completed"))

        resp = client.get("/scheduled-tasks?skip=2&limit=3")

        assert resp.status_code == 200
        body = resp.json()
        assert body[0]["last_run_status"] == "completed"
        assert body[0]["id"] == str(task.id)
        service.list_tasks.assert_awaited_once_with(tenant_id=TENANT_ID, skip=2, limit=3)

    def test_followup_task_without_item_keeps_status_none(self, client, service, db):
        service.list_tasks.return_value = [_task(task_type="followup_reminder", config={"followup_item_id": 5})]
        db.execute.return_value = _result(None)

        resp = client.get("/scheduled-tasks")

        assert resp.status_code == 200
        assert resp.json()[0]["last_run_status"] is None

    def test_followup_lookup_failure_does_not_break_the_list(self, client, service, db):
        service.list_tasks.return_value = [_task(task_type="followup_reminder", config={"followup_item_id": 5})]
        db.execute.side_effect = RuntimeError("boom")

        resp = client.get("/scheduled-tasks")

        assert resp.status_code == 200
        assert resp.json()[0]["last_run_status"] is None

    def test_other_tasks_use_the_latest_execution(self, client, service):
        executions = [
            SimpleNamespace(started_at=datetime(2026, 1, 1, tzinfo=UTC), status="failed"),
            SimpleNamespace(started_at=datetime(2026, 1, 3, tzinfo=UTC), status="success"),
            SimpleNamespace(started_at=datetime(2026, 1, 2, tzinfo=UTC), status="running"),
        ]
        ran = datetime(2026, 1, 3, tzinfo=UTC)
        service.list_tasks.return_value = [
            _task(executions=executions, last_run_at=ran, next_run_at=ran, config={"query": "q"})
        ]

        resp = client.get("/scheduled-tasks")

        assert resp.status_code == 200
        item = resp.json()[0]
        assert item["last_run_status"] == "success"
        assert item["last_run_at"] == ran.isoformat()
        assert item["next_run_at"] == ran.isoformat()
        assert item["query"] == "q"

    def test_service_failure_is_500(self, client, service):
        service.list_tasks.side_effect = RuntimeError("down")
        resp = client.get("/scheduled-tasks")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list scheduled tasks"


class TestNotFoundAndErrors:
    """Every task route returns 404 for a task outside the tenant and 500 for an unexpected failure."""

    ROUTES = [
        ("get", "/scheduled-tasks/{id}", None, "Failed to get scheduled task"),
        ("put", "/scheduled-tasks/{id}", {"name": "n"}, "Failed to update scheduled task"),
        ("delete", "/scheduled-tasks/{id}", None, "Failed to delete scheduled task"),
        ("post", "/scheduled-tasks/{id}/execute", None, "Failed to execute scheduled task"),
        ("post", "/scheduled-tasks/{id}/toggle", None, "Failed to toggle scheduled task"),
        ("get", "/scheduled-tasks/{id}/executions", None, "Failed to get task executions"),
    ]

    def _call(self, client, method, path, body):
        url = path.format(id=uuid.uuid4())
        if body is not None:
            return client.request(method, url, json=body)
        return client.request(method, url)

    @pytest.mark.parametrize("method,path,body,_detail", ROUTES)
    def test_missing_task_is_404(self, client, service, method, path, body, _detail):
        service.get_task.return_value = None
        resp = self._call(client, method, path, body)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Scheduled task not found"
        assert service.get_task.await_args.kwargs["tenant_id"] == TENANT_ID
        service.update_task.assert_not_called()
        service.delete_task.assert_not_called()
        service.execute_task_async.assert_not_called()
        service.toggle_task.assert_not_called()

    @pytest.mark.parametrize("method,path,body,detail", ROUTES)
    def test_unexpected_error_is_500(self, client, service, method, path, body, detail):
        service.get_task.side_effect = RuntimeError("down")
        resp = self._call(client, method, path, body)
        assert resp.status_code == 500
        assert resp.json()["detail"] == detail

    def test_update_value_error_is_400(self, client, service):
        service.get_task.return_value = _task()
        service.update_task.side_effect = ValueError("bad interval")
        resp = client.put(f"/scheduled-tasks/{uuid.uuid4()}", json={"interval_seconds": 5})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "bad interval"

    def test_executions_are_returned(self, client, service):
        task_id = uuid.uuid4()
        service.get_task.return_value = _task(id=task_id)
        execution = SimpleNamespace(
            id=uuid.uuid4(),
            task_id=task_id,
            status="success",
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
            completed_at=None,
            result={"rows": 1},
            error_message=None,
            execution_time_seconds=1.5,
        )
        service.get_task_executions.return_value = [execution]

        resp = client.get(f"/scheduled-tasks/{task_id}/executions?skip=1&limit=2")

        assert resp.status_code == 200
        assert resp.json()[0]["id"] == str(execution.id)
        assert resp.json()[0]["result"] == {"rows": 1}
        service.get_task_executions.assert_awaited_once_with(task_id=task_id, skip=1, limit=2)

    def test_validate_cron_failure_is_500(self, client, service):
        service.validate_cron.side_effect = RuntimeError("bad parser")
        resp = client.post("/scheduled-tasks/validate-cron", json={"cron_expression": "* * * * *"})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to validate cron expression"


class TestCancelExecution:
    def _execution(self, status=TaskStatus.RUNNING, celery_task_id="celery-1"):
        return SimpleNamespace(
            id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            status=status,
            celery_task_id=celery_task_id,
            completed_at=None,
            error_message=None,
        )

    def test_unknown_execution_is_404(self, client, db):
        db.execute.return_value = _result(None)
        resp = client.post(f"/scheduled-tasks/executions/{uuid.uuid4()}/cancel")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Execution not found"

    @pytest.mark.parametrize("parent", [None, SimpleNamespace(tenant_id=uuid.uuid4())])
    def test_execution_of_another_tenant_is_404(self, client, db, parent):
        execution = self._execution()
        db.execute.side_effect = [_result(execution), _result(parent)]
        resp = client.post(f"/scheduled-tasks/executions/{execution.id}/cancel")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Scheduled task not found"
        assert execution.status == TaskStatus.RUNNING
        db.commit.assert_not_called()

    def test_finished_execution_cannot_be_cancelled(self, client, db):
        execution = self._execution(status=TaskStatus.SUCCESS)
        db.execute.side_effect = [_result(execution), _result(SimpleNamespace(tenant_id=TENANT_ID))]
        resp = client.post(f"/scheduled-tasks/executions/{execution.id}/cancel")
        assert resp.status_code == 400
        assert "Cannot cancel execution" in resp.json()["detail"]
        db.commit.assert_not_called()

    def test_running_execution_is_revoked_and_marked_cancelled(self, client, db):
        execution = self._execution()
        db.execute.side_effect = [_result(execution), _result(SimpleNamespace(tenant_id=TENANT_ID))]
        with patch("src.celery_app.celery_app.control") as control:
            resp = client.post(f"/scheduled-tasks/executions/{execution.id}/cancel")
        assert resp.status_code == 200
        assert resp.json() == {"execution_id": str(execution.id), "status": "cancelled"}
        control.revoke.assert_called_once_with("celery-1", terminate=True, signal="SIGTERM")
        assert execution.status == TaskStatus.CANCELLED
        assert execution.error_message == "Cancelled by user"
        assert execution.completed_at is not None
        db.commit.assert_awaited_once()

    def test_pending_execution_without_celery_id_is_cancelled_without_revoke(self, client, db):
        execution = self._execution(status=TaskStatus.PENDING, celery_task_id=None)
        db.execute.side_effect = [_result(execution), _result(SimpleNamespace(tenant_id=TENANT_ID))]
        with patch("src.celery_app.celery_app.control") as control:
            resp = client.post(f"/scheduled-tasks/executions/{execution.id}/cancel")
        assert resp.status_code == 200
        control.revoke.assert_not_called()
        assert execution.status == TaskStatus.CANCELLED
