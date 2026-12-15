"""Unit tests for the scheduled-task executor (DB session and connectors mocked)."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.database_connection import DatabaseConnectionType
from src.models.scheduled_task import TaskExecution, TaskStatus
from src.services.scheduler import task_executor as module
from src.services.scheduler.task_executor import TaskExecutor, _run_query_sync


def _result(one=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = one
    return result


def _connector(rows=None, error=None):
    connector = MagicMock()
    connector.connect = AsyncMock()
    connector.disconnect = AsyncMock()
    connector.execute_query = AsyncMock(return_value=rows, side_effect=error)
    return connector


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock(return_value=_result())
    session.commit = AsyncMock()
    return session


@pytest.fixture
def executor(db):
    with patch.object(module, "ChartService") as chart_service_cls:
        instance = TaskExecutor(db)
    chart_service_cls.assert_called_once_with(db)
    return instance


TARGET_CHECK = "src.services.security.url_validator.check_database_target"


class TestRunQuerySync:
    def test_postgresql_query_returns_rows(self):
        connection = SimpleNamespace(database_type=DatabaseConnectionType.POSTGRESQL, host="db.example.com", port=5432)
        connector = _connector(rows=[{"n": 1}, {"n": 2}])

        with (
            patch.object(module, "PostgreSQLConnector", return_value=connector) as connector_cls,
            patch(TARGET_CHECK, return_value=None),
        ):
            result = _run_query_sync(connection, "SELECT 1", "task-1")

        connector_cls.assert_called_once_with(connection, read_only=True)
        connector.connect.assert_awaited_once()
        connector.execute_query.assert_awaited_once_with("SELECT 1")
        connector.disconnect.assert_awaited_once()
        assert result == {"success": True, "data": [{"n": 1}, {"n": 2}], "row_count": 2}

    def test_elasticsearch_non_list_result_has_zero_row_count(self):
        connection = SimpleNamespace(
            database_type=DatabaseConnectionType.ELASTICSEARCH, host="es.example.com", port=9200
        )
        connector = _connector(rows={"hits": []})

        with (
            patch.object(module, "ElasticsearchConnector", return_value=connector) as connector_cls,
            patch(TARGET_CHECK, return_value=None),
        ):
            result = _run_query_sync(connection, "{}", "task-1")

        connector_cls.assert_called_once_with(connection)
        assert result == {"success": True, "data": {"hits": []}, "row_count": 0}

    def test_query_error_is_reported_and_connection_closed(self):
        connection = SimpleNamespace(database_type=DatabaseConnectionType.POSTGRESQL, host="db.example.com", port=5432)
        connector = _connector(error=RuntimeError("syntax error"))

        with (
            patch.object(module, "PostgreSQLConnector", return_value=connector),
            patch(TARGET_CHECK, return_value=None),
        ):
            result = _run_query_sync(connection, "SELECT missing_column", "task-1")

        assert result == {"success": False, "error": "syntax error", "data": None, "row_count": 0}
        connector.disconnect.assert_awaited_once()

    def test_unsupported_database_type_raises(self):
        connection = SimpleNamespace(database_type="oracle")

        with pytest.raises(ValueError, match="Unsupported database type: oracle"):
            _run_query_sync(connection, "SELECT 1", "task-1")


class TestExecuteTask:
    async def test_missing_task_raises(self, executor, db):
        task_id = uuid.uuid4()

        with pytest.raises(ValueError, match=f"Task {task_id} not found"):
            await executor.execute_task(task_id)

        db.add.assert_not_called()

    async def test_inactive_task_is_skipped(self, executor, db):
        db.execute.return_value = _result(one=SimpleNamespace(is_active=False))

        result = await executor.execute_task(uuid.uuid4())

        assert result == {"status": "skipped", "reason": "Task is not active"}
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_unknown_task_type_marks_execution_failed(self, executor, db):
        task = SimpleNamespace(
            id=uuid.uuid4(),
            is_active=True,
            task_type="report",
            notifications=[SimpleNamespace(notification_type="email")],
            last_run_at=None,
            last_run_status=None,
        )
        db.execute.return_value = _result(one=task)

        with (
            patch.object(module, "send_task_notification") as notify,
            pytest.raises(ValueError, match="Unknown task type: report"),
        ):
            await executor.execute_task(task.id)

        execution = db.add.call_args.args[0]
        assert isinstance(execution, TaskExecution)
        assert execution.task_id == task.id
        assert execution.status == TaskStatus.FAILED
        assert execution.error_message == "Unknown task type: report"
        assert execution.started_at is not None and execution.completed_at is not None
        assert task.last_run_status == TaskStatus.FAILED
        assert task.last_run_at is not None
        assert db.commit.await_count == 2
        notify.delay.assert_called_once_with(execution.id)

    async def test_failed_query_task_without_notifications_does_not_notify(self, executor, db):
        task = SimpleNamespace(
            id=uuid.uuid4(),
            is_active=True,
            task_type="database_query",
            notifications=[],
            last_run_at=None,
            last_run_status=None,
        )
        db.execute.return_value = _result(one=task)
        executor._execute_database_query = AsyncMock(side_effect=ValueError("Database connection x not found"))

        with (
            patch.object(module, "send_task_notification") as notify,
            pytest.raises(ValueError, match="Database connection x not found"),
        ):
            await executor.execute_task(task.id)

        execution = db.add.call_args.args[0]
        executor._execute_database_query.assert_awaited_once_with(task, execution)
        assert execution.status == TaskStatus.FAILED
        notify.delay.assert_not_called()

    async def test_failed_chart_task_is_routed_to_chart_generation(self, executor, db):
        task = SimpleNamespace(
            id=uuid.uuid4(),
            is_active=True,
            task_type="chart_generation",
            notifications=None,
            last_run_at=None,
            last_run_status=None,
        )
        db.execute.return_value = _result(one=task)
        executor._execute_chart_generation = AsyncMock(side_effect=ValueError("Query execution failed"))

        with pytest.raises(ValueError, match="Query execution failed"):
            await executor.execute_task(task.id)

        executor._execute_chart_generation.assert_awaited_once()
        assert task.last_run_status == TaskStatus.FAILED


class TestExecuteDatabaseQuery:
    async def test_missing_connection_raises(self, executor):
        connection_id = uuid.uuid4()
        task = SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4(), database_connection_id=connection_id, query="")

        with pytest.raises(ValueError, match=f"Database connection {connection_id} not found"):
            await executor._execute_database_query(task, MagicMock())

    async def test_runs_query_in_executor(self, executor, db):
        connection = SimpleNamespace(database_type=DatabaseConnectionType.POSTGRESQL)
        db.execute.return_value = _result(one=connection)
        task = SimpleNamespace(
            id=uuid.uuid4(), tenant_id=uuid.uuid4(), database_connection_id=uuid.uuid4(), query="SELECT 1"
        )
        expected = {"success": True, "data": [{"n": 1}], "row_count": 1}

        with patch.object(module, "_run_query_sync", return_value=expected) as run_query:
            result = await executor._execute_database_query(task, MagicMock())

        assert result == expected
        run_query.assert_called_once_with(connection, "SELECT 1", task.id)


class TestExecuteChartGeneration:
    async def test_failed_query_aborts_chart_generation(self, executor):
        executor._execute_database_query = AsyncMock(return_value={"success": False, "error": "boom"})
        executor.chart_service = MagicMock()

        with pytest.raises(ValueError, match="Query execution failed"):
            await executor._execute_chart_generation(MagicMock(), MagicMock())

        assert executor.chart_service.mock_calls == []
