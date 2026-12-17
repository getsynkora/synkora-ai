"""Additional unit tests for PlanRestrictionService: validity checks, per-resource limits and enforcement."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.models.tenant_subscription import SubscriptionStatus
from src.services.billing.plan_restriction_service import (
    ConversationLimitExceededError,
    MessageLimitExceededError,
    PlanRestrictionError,
    PlanRestrictionService,
    SubscriptionCancelledError,
    SubscriptionExpiredError,
    SubscriptionSuspendedError,
)

TENANT = uuid4()


def _scalar_result(value):
    result = MagicMock()
    result.scalar.return_value = value
    result.scalar_one_or_none.return_value = value
    return result


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock()
    return session


@pytest.fixture
def service(db):
    return PlanRestrictionService(db)


def _plan(**overrides):
    values = {
        "max_agents": 5,
        "max_team_members": 3,
        "max_knowledge_bases": 2,
        "max_mcp_servers": 2,
        "max_custom_tools": 2,
        "max_database_connections": 2,
        "max_data_sources": 2,
        "max_scheduled_tasks": 2,
        "max_widgets": 2,
        "max_slack_bots": 2,
        "max_api_keys": 2,
        "features": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


# (check method, plan limit attribute)
LIMIT_CASES = [
    ("check_team_member_limit", "max_team_members"),
    ("check_mcp_server_limit", "max_mcp_servers"),
    ("check_custom_tool_limit", "max_custom_tools"),
    ("check_database_connection_limit", "max_database_connections"),
    ("check_data_source_limit", "max_data_sources"),
    ("check_scheduled_task_limit", "max_scheduled_tasks"),
    ("check_widget_limit", "max_widgets"),
    ("check_slack_bot_limit", "max_slack_bots"),
    ("check_api_key_limit", "max_api_keys"),
]

# (enforce method, check method, plan limit attribute, message fragment)
ENFORCE_CASES = [
    ("enforce_team_member_limit", "check_team_member_limit", "max_team_members", "Team member limit reached"),
    ("enforce_knowledge_base_limit", "check_knowledge_base_limit", "max_knowledge_bases", "Knowledge base limit"),
    ("enforce_mcp_server_limit", "check_mcp_server_limit", "max_mcp_servers", "MCP server limit reached"),
    ("enforce_custom_tool_limit", "check_custom_tool_limit", "max_custom_tools", "Custom tool limit reached"),
    (
        "enforce_database_connection_limit",
        "check_database_connection_limit",
        "max_database_connections",
        "Database connection limit reached",
    ),
    ("enforce_data_source_limit", "check_data_source_limit", "max_data_sources", "Data source limit reached"),
    ("enforce_scheduled_task_limit", "check_scheduled_task_limit", "max_scheduled_tasks", "Scheduled task limit"),
    ("enforce_widget_limit", "check_widget_limit", "max_widgets", "Widget limit reached"),
    ("enforce_slack_bot_limit", "check_slack_bot_limit", "max_slack_bots", "Slack bot limit reached"),
    ("enforce_api_key_limit", "check_api_key_limit", "max_api_keys", "API key limit reached"),
]


class TestSubscriptionValidity:
    async def test_get_tenant_subscription_returns_row(self, service, db):
        sub = SimpleNamespace(status=SubscriptionStatus.ACTIVE)
        db.execute.return_value = _scalar_result(sub)
        assert await service.get_tenant_subscription(TENANT) is sub

    async def test_no_subscription_is_valid(self, service):
        service.get_tenant_subscription = AsyncMock(return_value=None)
        assert await service.check_subscription_validity(TENANT) is None

    @pytest.mark.parametrize(
        ("status", "error"),
        [
            (SubscriptionStatus.EXPIRED, SubscriptionExpiredError),
            (SubscriptionStatus.CANCELLED, SubscriptionCancelledError),
            (SubscriptionStatus.SUSPENDED, SubscriptionSuspendedError),
        ],
    )
    async def test_bad_status_raises(self, service, status, error):
        sub = SimpleNamespace(status=status, current_period_end=None)
        service.get_tenant_subscription = AsyncMock(return_value=sub)
        with pytest.raises(error):
            await service.check_subscription_validity(TENANT)

    async def test_active_without_period_end_is_valid(self, service):
        sub = SimpleNamespace(status=SubscriptionStatus.ACTIVE, current_period_end=None)
        service.get_tenant_subscription = AsyncMock(return_value=sub)
        assert await service.check_subscription_validity(TENANT) is None

    async def test_active_with_future_period_end_is_valid(self, service):
        sub = SimpleNamespace(
            status=SubscriptionStatus.ACTIVE, current_period_end=datetime.now(UTC) + timedelta(days=3)
        )
        service.get_tenant_subscription = AsyncMock(return_value=sub)
        assert await service.check_subscription_validity(TENANT) is None

    async def test_past_aware_period_end_raises_expired(self, service):
        sub = SimpleNamespace(
            status=SubscriptionStatus.ACTIVE, current_period_end=datetime.now(UTC) - timedelta(days=1)
        )
        service.get_tenant_subscription = AsyncMock(return_value=sub)
        with pytest.raises(SubscriptionExpiredError, match="period has ended"):
            await service.check_subscription_validity(TENANT)

    async def test_past_naive_period_end_is_treated_as_utc(self, service):
        naive_past = (datetime.now(UTC) - timedelta(days=1)).replace(tzinfo=None)
        sub = SimpleNamespace(status=SubscriptionStatus.ACTIVE, current_period_end=naive_past)
        service.get_tenant_subscription = AsyncMock(return_value=sub)
        with pytest.raises(SubscriptionExpiredError):
            await service.check_subscription_validity(TENANT)


@pytest.mark.parametrize(("method", "attr"), LIMIT_CASES)
class TestResourceLimits:
    async def test_no_plan_is_unlimited(self, service, db, method, attr):
        service.get_tenant_plan = AsyncMock(return_value=None)
        assert await getattr(service, method)(TENANT) is True
        db.execute.assert_not_awaited()

    async def test_none_limit_is_unlimited(self, service, db, method, attr):
        service.get_tenant_plan = AsyncMock(return_value=_plan(**{attr: None}))
        assert await getattr(service, method)(TENANT) is True
        db.execute.assert_not_awaited()

    async def test_under_limit(self, service, db, method, attr):
        service.get_tenant_plan = AsyncMock(return_value=_plan(**{attr: 2}))
        db.execute.return_value = _scalar_result(1)
        assert await getattr(service, method)(TENANT) is True

    async def test_at_limit(self, service, db, method, attr):
        service.get_tenant_plan = AsyncMock(return_value=_plan(**{attr: 2}))
        db.execute.return_value = _scalar_result(2)
        assert await getattr(service, method)(TENANT) is False


@pytest.mark.parametrize(("enforce", "check", "attr", "fragment"), ENFORCE_CASES)
class TestEnforceLimits:
    async def test_passes_when_under_limit(self, service, enforce, check, attr, fragment):
        setattr(service, check, AsyncMock(return_value=True))
        service.get_tenant_plan = AsyncMock()
        assert await getattr(service, enforce)(TENANT) is None
        service.get_tenant_plan.assert_not_awaited()

    async def test_raises_with_plan_limit_in_message(self, service, enforce, check, attr, fragment):
        setattr(service, check, AsyncMock(return_value=False))
        service.get_tenant_plan = AsyncMock(return_value=_plan(**{attr: 7}))
        with pytest.raises(PlanRestrictionError) as exc:
            await getattr(service, enforce)(TENANT)
        assert fragment in str(exc.value)
        assert "allows 7 " in str(exc.value)


class TestFeatureAccess:
    async def test_enforce_passes_when_feature_enabled(self, service):
        service.check_feature_access = AsyncMock(return_value=True)
        assert await service.enforce_feature_access(TENANT, "sso") is None

    async def test_enforce_uses_custom_label(self, service):
        service.check_feature_access = AsyncMock(return_value=False)
        with pytest.raises(PlanRestrictionError, match="^Single Sign-On is not available"):
            await service.enforce_feature_access(TENANT, "sso", feature_label="Single Sign-On")

    async def test_enforce_derives_label_from_feature_name(self, service):
        service.check_feature_access = AsyncMock(return_value=False)
        with pytest.raises(PlanRestrictionError, match="^Audit Logs is not available"):
            await service.enforce_feature_access(TENANT, "audit_logs")


class TestConversationAndMessageLimits:
    async def test_conversation_limit_defaults_without_plan(self, service):
        service.get_tenant_plan = AsyncMock(return_value=None)
        assert await service.get_conversation_limit(TENANT) == 50

    async def test_conversation_limit_default_when_feature_missing(self, service):
        service.get_tenant_plan = AsyncMock(return_value=_plan(features=None))
        assert await service.get_conversation_limit(TENANT) == 50

    async def test_conversation_limit_from_features(self, service):
        service.get_tenant_plan = AsyncMock(return_value=_plan(features={"max_conversations": 12}))
        assert await service.get_conversation_limit(TENANT) == 12

    async def test_conversation_limit_minus_one_is_unlimited(self, service):
        service.get_tenant_plan = AsyncMock(return_value=_plan(features={"max_conversations": -1}))
        assert await service.get_conversation_limit(TENANT) is None

    async def test_message_limit_defaults_without_plan(self, service):
        service.get_tenant_plan = AsyncMock(return_value=None)
        assert await service.get_message_limit(TENANT) == 100

    async def test_message_limit_default_when_feature_missing(self, service):
        service.get_tenant_plan = AsyncMock(return_value=_plan(features=None))
        assert await service.get_message_limit(TENANT) == 100

    async def test_message_limit_from_features(self, service):
        service.get_tenant_plan = AsyncMock(return_value=_plan(features={"max_messages_per_conversation": 30}))
        assert await service.get_message_limit(TENANT) == 30

    async def test_message_limit_from_features_already_read_skips_the_plan_lookup(self, service):
        service.get_tenant_plan = AsyncMock()
        assert await service.get_message_limit(TENANT, {"max_messages_per_conversation": 30}) == 30
        assert await service.get_message_limit(TENANT, {}) == 100
        assert await service.get_message_limit(TENANT, {"max_messages_per_conversation": -1}) is None
        service.get_tenant_plan.assert_not_awaited()

    async def test_message_limit_minus_one_is_unlimited(self, service):
        service.get_tenant_plan = AsyncMock(return_value=_plan(features={"max_messages_per_conversation": -1}))
        assert await service.get_message_limit(TENANT) is None

    async def test_check_conversation_limit_unlimited_skips_count(self, service, db):
        service.get_conversation_limit = AsyncMock(return_value=None)
        assert await service.check_conversation_limit(TENANT, uuid4()) is True
        db.execute.assert_not_awaited()

    @pytest.mark.parametrize(("count", "expected"), [(None, True), (4, True), (5, False)])
    async def test_check_conversation_limit_counts(self, service, db, count, expected):
        service.get_conversation_limit = AsyncMock(return_value=5)
        db.execute.return_value = _scalar_result(count)
        assert await service.check_conversation_limit(TENANT, uuid4()) is expected

    async def test_check_message_limit_unlimited_skips_count(self, service, db):
        service.get_message_limit = AsyncMock(return_value=None)
        assert await service.check_message_limit(TENANT, uuid4()) is True
        db.execute.assert_not_awaited()

    @pytest.mark.parametrize(("count", "expected"), [(None, True), (9, True), (10, False)])
    async def test_check_message_limit_counts(self, service, db, count, expected):
        service.get_message_limit = AsyncMock(return_value=10)
        db.execute.return_value = _scalar_result(count)
        assert await service.check_message_limit(TENANT, uuid4()) is expected

    async def test_enforce_conversation_limit_passes(self, service):
        service.check_conversation_limit = AsyncMock(return_value=True)
        assert await service.enforce_conversation_limit(TENANT, uuid4()) is None

    async def test_enforce_conversation_limit_raises(self, service):
        service.check_conversation_limit = AsyncMock(return_value=False)
        service.get_conversation_limit = AsyncMock(return_value=50)
        with pytest.raises(ConversationLimitExceededError, match="allows 50 conversations"):
            await service.enforce_conversation_limit(TENANT, uuid4())

    async def test_enforce_message_limit_passes(self, service):
        service.check_message_limit = AsyncMock(return_value=True)
        assert await service.enforce_message_limit(TENANT, uuid4()) is None

    async def test_enforce_message_limit_raises(self, service):
        service.check_message_limit = AsyncMock(return_value=False)
        service.get_message_limit = AsyncMock(return_value=100)
        with pytest.raises(MessageLimitExceededError, match="allows 100 messages per conversation"):
            await service.enforce_message_limit(TENANT, uuid4())


class TestTenantWithTwoSubscriptionRows:
    """A second subscription row must not take the tenant's chat down."""

    async def test_the_lookup_asks_for_one_row_newest_active_first(self):
        from sqlalchemy.dialects import postgresql

        from src.services.billing.plan_restriction_service import PlanRestrictionService

        db = MagicMock()
        db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value="row")))

        assert await PlanRestrictionService(db).get_tenant_subscription(uuid.uuid4()) == "row"

        sql = str(db.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
        order = sql[sql.index("ORDER BY") :]
        assert "LIMIT" in order
        assert order.index("status") < order.index("created_at")
