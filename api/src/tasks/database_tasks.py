"""
Database-related Celery tasks for scheduled task execution.
"""

import asyncio
import logging
from typing import Any
from uuid import UUID

from sqlalchemy import select

from src.celery_app import celery_app
from src.core.database import get_db
from src.models.database_connection import DatabaseConnection, DatabaseConnectionType
from src.services.database import ElasticsearchConnector, PostgreSQLConnector

logger = logging.getLogger(__name__)


@celery_app.task(name="tasks.execute_database_query")
def execute_database_query(
    connection_id: str, query: str, task_id: str = None, tenant_id: str | None = None
) -> dict[str, Any]:
    """
    Execute a read-only database query for a scheduled task.

    Args:
        connection_id: UUID of the database connection
        query: SQL/query string to execute
        task_id: Optional task ID for logging
        tenant_id: Tenant that owns the connection (required)

    Returns:
        Dict containing query results or error information
    """
    # A connection id alone must never be enough: whoever queues this task names the tenant, and the
    # connection is only loaded inside it. Without a tenant nothing runs.
    if not tenant_id:
        logger.error(f"Refusing database query for task {task_id}: no tenant given")
        return {"success": False, "error": "tenant_id is required", "data": None, "row_count": 0}

    db = next(get_db())

    try:
        # Get database connection
        stmt = select(DatabaseConnection).where(
            DatabaseConnection.id == UUID(connection_id), DatabaseConnection.tenant_id == UUID(str(tenant_id))
        )
        result = db.execute(stmt)
        connection = result.scalar_one_or_none()

        if not connection:
            raise ValueError(f"Database connection {connection_id} not found")

        # Same read-only guard as the agent query tool: this task runs a stored query string unattended.
        from src.services.agents.internal_tools.database_tools import _write_guard_error

        if guard_error := _write_guard_error(str(connection.database_type), query):
            raise ValueError(guard_error)

        # Create appropriate connector
        if connection.database_type == DatabaseConnectionType.POSTGRESQL:
            connector = PostgreSQLConnector(connection, read_only=True)
        elif connection.database_type == DatabaseConnectionType.ELASTICSEARCH:
            connector = ElasticsearchConnector(connection)
        else:
            raise ValueError(f"Unsupported database type: {connection.database_type}")

        # All connectors are async — run in a fresh event loop (Celery workers are sync)
        async def _run():
            await connector.connect()
            try:
                results = await connector.execute_query(query)
                logger.info(f"Query executed successfully for task {task_id}")
                return {"success": True, "data": results, "row_count": len(results) if isinstance(results, list) else 0}
            finally:
                await connector.disconnect()

        return asyncio.run(_run())

    except Exception as e:
        logger.error(f"Error executing query for task {task_id}: {str(e)}", exc_info=True)
        return {"success": False, "error": str(e), "data": None, "row_count": 0}
    finally:
        db.close()
