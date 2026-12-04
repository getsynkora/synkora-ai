"""Base class for agent execution backends."""

from abc import ABC, abstractmethod
from datetime import UTC, datetime

# Signed invocations are only valid for this long (replay window); small future skew is tolerated.
INVOCATION_MAX_AGE_SECONDS = 300
INVOCATION_MAX_FUTURE_SKEW_SECONDS = 60


def invocation_timestamp_is_fresh(timestamp: object, now: datetime | None = None) -> bool:
    """True when the signed ISO-8601 dispatch *timestamp* is within the replay window. Fails closed."""
    if not isinstance(timestamp, str) or not timestamp:
        return False
    try:
        issued = datetime.fromisoformat(timestamp)
    except ValueError:
        return False
    if issued.tzinfo is None:
        return False
    age = ((now or datetime.now(UTC)) - issued).total_seconds()
    return -INVOCATION_MAX_FUTURE_SKEW_SECONDS <= age <= INVOCATION_MAX_AGE_SECONDS


class BaseExecutionBackend(ABC):
    """Abstract base for agent task execution backends."""

    @abstractmethod
    async def dispatch(self, task_id: str, task_type: str, agent_id: str, tenant_id: str) -> str:
        """
        Dispatch a task for execution.

        Args:
            task_id: UUID of the ScheduledTask
            task_type: e.g. agent_task, autonomous_agent, database_query
            agent_id: UUID of the Agent
            tenant_id: UUID of the Tenant

        Returns:
            External job / invocation ID (empty string for no-op backends)
        """

    @abstractmethod
    def is_supported_task_type(self, task_type: str) -> bool:
        """Return True if this backend supports the given task type."""
