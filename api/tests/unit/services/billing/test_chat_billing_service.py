"""
Unit tests for Chat Billing Service.

Tests billing validation for chat and conversation operations.
"""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.services.billing.chat_billing_service import (
    BillingErrorCode,
    BillingValidationError,
    BillingValidationResult,
    ChatBillingService,
)
from src.services.billing.credit_hold_service import HoldDecision
from src.services.billing.quota_service import TenantPlans


class TestBillingErrorCode:
    """Test BillingErrorCode enum."""

    def test_error_codes_exist(self):
        """Test that all expected error codes exist."""
        assert BillingErrorCode.SUBSCRIPTION_EXPIRED == "SUBSCRIPTION_EXPIRED"
        assert BillingErrorCode.SUBSCRIPTION_CANCELLED == "SUBSCRIPTION_CANCELLED"
        assert BillingErrorCode.SUBSCRIPTION_SUSPENDED == "SUBSCRIPTION_SUSPENDED"
        assert BillingErrorCode.INSUFFICIENT_CREDITS == "INSUFFICIENT_CREDITS"
        assert BillingErrorCode.NO_LLM_CONFIG == "NO_LLM_CONFIG"
        assert BillingErrorCode.CONVERSATION_LIMIT_EXCEEDED == "CONVERSATION_LIMIT_EXCEEDED"
        assert BillingErrorCode.MESSAGE_LIMIT_EXCEEDED == "MESSAGE_LIMIT_EXCEEDED"


class TestBillingValidationError:
    """Test BillingValidationError dataclass."""

    def test_create_error(self):
        """Test creating a validation error."""
        error = BillingValidationError(
            error_code=BillingErrorCode.INSUFFICIENT_CREDITS,
            message="Not enough credits",
            details={"available": 5, "required": 10},
        )

        assert error.error_code == BillingErrorCode.INSUFFICIENT_CREDITS
        assert error.message == "Not enough credits"
        assert error.details["available"] == 5
        assert error.details["required"] == 10

    def test_create_error_without_details(self):
        """Test creating error without details."""
        error = BillingValidationError(
            error_code=BillingErrorCode.SUBSCRIPTION_EXPIRED,
            message="Subscription expired",
        )

        assert error.details is None


class TestBillingValidationResult:
    """Test BillingValidationResult dataclass."""

    def test_valid_result(self):
        """Test creating a valid result."""
        result = BillingValidationResult(is_valid=True)

        assert result.is_valid is True
        assert result.error is None

    def test_invalid_result_with_error(self):
        """Test creating an invalid result with error."""
        error = BillingValidationError(
            error_code=BillingErrorCode.INSUFFICIENT_CREDITS,
            message="Not enough credits",
        )
        result = BillingValidationResult(is_valid=False, error=error)

        assert result.is_valid is False
        assert result.error == error


class TestChatBillingServiceInit:
    """Test ChatBillingService initialization."""

    @patch("src.services.billing.chat_billing_service.PlanRestrictionService")
    @patch("src.services.billing.chat_billing_service.CreditService")
    def test_init(self, mock_credit_service, mock_restriction_service):
        """Test service initialization."""
        mock_db = AsyncMock(spec=AsyncSession)

        service = ChatBillingService(mock_db)

        assert service.db == mock_db
        mock_restriction_service.assert_called_once_with(mock_db)
        mock_credit_service.assert_called_once_with(mock_db)


class TestValidateSubscription:
    """Test subscription validation."""

    @pytest.fixture
    def billing_service(self):
        """Create a billing service with mocked dependencies."""
        with patch("src.services.billing.chat_billing_service.PlanRestrictionService") as mock_restriction:
            with patch("src.services.billing.chat_billing_service.CreditService"):
                mock_db = AsyncMock(spec=AsyncSession)
                service = ChatBillingService(mock_db)
                service.restriction_service = mock_restriction.return_value
                service.tenant_plans = AsyncMock(return_value=TenantPlans())
                return service

    async def test_valid_subscription(self, billing_service):
        """Test validation with valid subscription."""
        tenant_id = uuid.uuid4()
        billing_service.restriction_service.check_subscription = MagicMock(return_value=None)

        result = await billing_service.validate_subscription(tenant_id)

        assert result.is_valid is True
        assert result.error is None

    async def test_expired_subscription(self, billing_service):
        """Test validation with expired subscription."""
        from src.services.billing.plan_restriction_service import SubscriptionExpiredError

        tenant_id = uuid.uuid4()
        billing_service.restriction_service.check_subscription = MagicMock(side_effect=SubscriptionExpiredError())

        result = await billing_service.validate_subscription(tenant_id)

        assert result.is_valid is False
        assert result.error.error_code == BillingErrorCode.SUBSCRIPTION_EXPIRED

    async def test_cancelled_subscription(self, billing_service):
        """Test validation with cancelled subscription."""
        from src.services.billing.plan_restriction_service import SubscriptionCancelledError

        tenant_id = uuid.uuid4()
        billing_service.restriction_service.check_subscription = MagicMock(side_effect=SubscriptionCancelledError())

        result = await billing_service.validate_subscription(tenant_id)

        assert result.is_valid is False
        assert result.error.error_code == BillingErrorCode.SUBSCRIPTION_CANCELLED

    async def test_suspended_subscription(self, billing_service):
        """Test validation with suspended subscription."""
        from src.services.billing.plan_restriction_service import SubscriptionSuspendedError

        tenant_id = uuid.uuid4()
        billing_service.restriction_service.check_subscription = MagicMock(side_effect=SubscriptionSuspendedError())

        result = await billing_service.validate_subscription(tenant_id)

        assert result.is_valid is False
        assert result.error.error_code == BillingErrorCode.SUBSCRIPTION_SUSPENDED


CHECK_OR_RESERVE = "src.services.billing.credit_hold_service.check_or_reserve"


class TestValidateCredits:
    """Test credit validation."""

    @pytest.fixture
    def billing_service(self):
        """Create a billing service with mocked dependencies."""
        with patch("src.services.billing.chat_billing_service.PlanRestrictionService"):
            with patch("src.services.billing.chat_billing_service.CreditService") as mock_credit:
                mock_db = AsyncMock(spec=AsyncSession)
                service = ChatBillingService(mock_db)
                service.credit_service = mock_credit.return_value
                return service

    @patch("src.services.billing.chat_billing_service.get_chat_action_type")
    async def test_sufficient_credits(self, mock_get_action_type, billing_service):
        """Test validation with sufficient credits."""
        tenant_id = uuid.uuid4()
        mock_get_action_type.return_value = "chat_gpt4"
        decision = HoldDecision(fits=True, available=100, held=0)

        with (
            patch("src.models.credit_transaction.ActionType.get_credit_cost", return_value=10),
            patch(CHECK_OR_RESERVE, AsyncMock(return_value=decision)) as check,
        ):
            result = await billing_service.validate_credits(tenant_id, "gpt-4")

        assert check.await_args.args[:2] == (tenant_id, 10)

        assert result.is_valid is True

    @patch("src.services.billing.chat_billing_service.get_chat_action_type")
    async def test_insufficient_credits(self, mock_get_action_type, billing_service):
        """Test validation with insufficient credits."""
        tenant_id = uuid.uuid4()
        mock_get_action_type.return_value = "chat_gpt4"
        decision = HoldDecision(fits=False, available=5, held=0)

        with (
            patch("src.models.credit_transaction.ActionType.get_credit_cost", return_value=10),
            patch(CHECK_OR_RESERVE, AsyncMock(return_value=decision)),
        ):
            result = await billing_service.validate_credits(tenant_id, "gpt-4")

        assert result.is_valid is False
        assert result.error.error_code == BillingErrorCode.INSUFFICIENT_CREDITS
        assert result.error.details["available_credits"] == 5
        assert result.error.details["required_credits"] == 10


class TestValidateConversationLimit:
    """Test conversation limit validation."""

    @pytest.fixture
    def billing_service(self):
        """Create a billing service with mocked dependencies."""
        with patch("src.services.billing.chat_billing_service.PlanRestrictionService") as mock_restriction:
            with patch("src.services.billing.chat_billing_service.CreditService"):
                mock_db = AsyncMock(spec=AsyncSession)
                service = ChatBillingService(mock_db)
                service.restriction_service = mock_restriction.return_value
                return service

    async def test_within_limit(self, billing_service):
        """Test validation when within conversation limit."""
        tenant_id = uuid.uuid4()
        account_id = uuid.uuid4()
        billing_service.restriction_service.enforce_conversation_limit = AsyncMock(return_value=None)

        result = await billing_service.validate_conversation_limit(tenant_id, account_id)

        assert result.is_valid is True

    async def test_limit_exceeded(self, billing_service):
        """Test validation when conversation limit exceeded."""
        from src.services.billing.plan_restriction_service import ConversationLimitExceededError

        tenant_id = uuid.uuid4()
        account_id = uuid.uuid4()
        billing_service.restriction_service.enforce_conversation_limit = AsyncMock(
            side_effect=ConversationLimitExceededError("Limit exceeded")
        )
        billing_service.restriction_service.get_conversation_limit = AsyncMock(return_value=10)

        result = await billing_service.validate_conversation_limit(tenant_id, account_id)

        assert result.is_valid is False
        assert result.error.error_code == BillingErrorCode.CONVERSATION_LIMIT_EXCEEDED
        assert result.error.details["limit"] == 10


class TestValidateMessageLimit:
    """Test message limit validation."""

    @pytest.fixture
    def billing_service(self):
        """Create a billing service with mocked dependencies."""
        with patch("src.services.billing.chat_billing_service.PlanRestrictionService") as mock_restriction:
            with patch("src.services.billing.chat_billing_service.CreditService"):
                mock_db = AsyncMock(spec=AsyncSession)
                service = ChatBillingService(mock_db)
                service.restriction_service = mock_restriction.return_value
                return service

    async def test_within_limit(self, billing_service):
        """Test validation when within message limit."""
        tenant_id = uuid.uuid4()
        conversation_id = uuid.uuid4()
        billing_service.restriction_service.enforce_message_limit = AsyncMock(return_value=None)

        result = await billing_service.validate_message_limit(tenant_id, conversation_id)

        assert result.is_valid is True

    async def test_limit_exceeded(self, billing_service):
        """Test validation when message limit exceeded."""
        from src.services.billing.plan_restriction_service import MessageLimitExceededError

        tenant_id = uuid.uuid4()
        conversation_id = uuid.uuid4()
        billing_service.restriction_service.enforce_message_limit = AsyncMock(
            side_effect=MessageLimitExceededError("Message limit exceeded")
        )
        billing_service.restriction_service.get_message_limit = AsyncMock(return_value=100)

        result = await billing_service.validate_message_limit(tenant_id, conversation_id)

        assert result.is_valid is False
        assert result.error.error_code == BillingErrorCode.MESSAGE_LIMIT_EXCEEDED
        assert result.error.details["limit"] == 100


class TestValidateChatRequest:
    """Test full chat request validation."""

    @pytest.fixture
    def billing_service(self):
        """Create a billing service with mocked dependencies."""
        with patch("src.services.billing.chat_billing_service.PlanRestrictionService"):
            with patch("src.services.billing.chat_billing_service.CreditService"):
                mock_db = AsyncMock(spec=AsyncSession)
                service = ChatBillingService(mock_db)
                # Legacy case: the plan has no quota pools, so shared credits apply
                service.validate_quota = AsyncMock(return_value=None)
                return service

    async def test_quota_pool_replaces_credit_check(self, billing_service):
        """A metered pool with room left is enough; credits are not consulted."""
        billing_service.validate_quota = AsyncMock(return_value=BillingValidationResult(is_valid=True))
        credits = AsyncMock(return_value=BillingValidationResult(is_valid=True))
        with (
            patch.object(
                billing_service,
                "validate_subscription",
                AsyncMock(return_value=BillingValidationResult(is_valid=True)),
            ),
            patch.object(billing_service, "validate_credits", credits),
        ):
            result = await billing_service.validate_chat_request(uuid.uuid4(), "gpt-4", quota_pool="support")

        assert result.is_valid is True
        credits.assert_not_called()

    async def test_exhausted_quota_pool_blocks_chat(self, billing_service):
        """An exhausted pool stops the chat even if the tenant has credits."""
        error = BillingValidationError(error_code=BillingErrorCode.QUOTA_EXCEEDED, message="Used up")
        billing_service.validate_quota = AsyncMock(return_value=BillingValidationResult(is_valid=False, error=error))
        credits = AsyncMock(return_value=BillingValidationResult(is_valid=True))
        with (
            patch.object(
                billing_service,
                "validate_subscription",
                AsyncMock(return_value=BillingValidationResult(is_valid=True)),
            ),
            patch.object(billing_service, "validate_credits", credits),
        ):
            result = await billing_service.validate_chat_request(uuid.uuid4(), "gpt-4", quota_pool="support")

        assert result.is_valid is False
        assert result.error.error_code == BillingErrorCode.QUOTA_EXCEEDED
        credits.assert_not_called()

    async def test_all_validations_pass(self, billing_service):
        """Test when all validations pass."""
        tenant_id = uuid.uuid4()

        with (
            patch.object(
                billing_service,
                "validate_subscription",
                AsyncMock(return_value=BillingValidationResult(is_valid=True)),
            ),
            patch.object(
                billing_service,
                "validate_credits",
                AsyncMock(return_value=BillingValidationResult(is_valid=True)),
            ),
        ):
            result = await billing_service.validate_chat_request(tenant_id, "gpt-4")

        assert result.is_valid is True

    async def test_subscription_fails(self, billing_service):
        """Test when subscription validation fails."""
        tenant_id = uuid.uuid4()
        error = BillingValidationError(
            error_code=BillingErrorCode.SUBSCRIPTION_EXPIRED,
            message="Expired",
        )

        with patch.object(
            billing_service,
            "validate_subscription",
            AsyncMock(return_value=BillingValidationResult(is_valid=False, error=error)),
        ):
            result = await billing_service.validate_chat_request(tenant_id, "gpt-4")

        assert result.is_valid is False
        assert result.error.error_code == BillingErrorCode.SUBSCRIPTION_EXPIRED

    async def test_credits_fail(self, billing_service):
        """Test when credit validation fails."""
        tenant_id = uuid.uuid4()
        error = BillingValidationError(
            error_code=BillingErrorCode.INSUFFICIENT_CREDITS,
            message="Not enough",
        )

        with (
            patch.object(
                billing_service,
                "validate_subscription",
                AsyncMock(return_value=BillingValidationResult(is_valid=True)),
            ),
            patch.object(
                billing_service,
                "validate_credits",
                AsyncMock(return_value=BillingValidationResult(is_valid=False, error=error)),
            ),
        ):
            result = await billing_service.validate_chat_request(tenant_id, "gpt-4")

        assert result.is_valid is False
        assert result.error.error_code == BillingErrorCode.INSUFFICIENT_CREDITS

    async def test_message_limit_uses_the_plan_already_read_for_the_chat(self, billing_service):
        from src.models.tenant_subscription import SubscriptionStatus
        from src.services.billing.quota_service import PlanFacts, SubscriptionFacts

        tenant_id, conversation_id = uuid.uuid4(), uuid.uuid4()
        features = {"max_messages_per_conversation": 50}
        plans = TenantPlans(
            rows=((SubscriptionFacts(SubscriptionStatus.ACTIVE, None, None), PlanFacts(None, features)),)
        )
        billing_service.reuse_plans(tenant_id, plans)
        billing_service.restriction_service.enforce_message_limit = AsyncMock()

        result = await billing_service.validate_message_limit(tenant_id, conversation_id)

        assert result.is_valid is True
        billing_service.restriction_service.enforce_message_limit.assert_awaited_once_with(
            tenant_id, conversation_id, features
        )

    async def test_message_limit_looks_the_plan_up_when_no_active_plan_is_known(self, billing_service):
        tenant_id, conversation_id = uuid.uuid4(), uuid.uuid4()
        billing_service.restriction_service.enforce_message_limit = AsyncMock()
        await billing_service.validate_message_limit(tenant_id, conversation_id)
        billing_service.restriction_service.enforce_message_limit.assert_awaited_once_with(
            tenant_id, conversation_id, None
        )

    async def test_message_limit_checked_when_conversation_provided(self, billing_service):
        """Test that message limit is checked when conversation_id provided."""
        tenant_id = uuid.uuid4()
        conversation_id = uuid.uuid4()

        with (
            patch.object(
                billing_service,
                "validate_subscription",
                AsyncMock(return_value=BillingValidationResult(is_valid=True)),
            ),
            patch.object(
                billing_service,
                "validate_credits",
                AsyncMock(return_value=BillingValidationResult(is_valid=True)),
            ),
            patch.object(
                billing_service,
                "validate_message_limit",
                AsyncMock(return_value=BillingValidationResult(is_valid=True)),
            ) as mock_validate,
        ):
            await billing_service.validate_chat_request(tenant_id, "gpt-4", conversation_id=conversation_id)

        mock_validate.assert_called_once_with(tenant_id, conversation_id)


class TestValidateConversationCreation:
    """Test conversation creation validation."""

    @pytest.fixture
    def billing_service(self):
        """Create a billing service with mocked dependencies."""
        with patch("src.services.billing.chat_billing_service.PlanRestrictionService"):
            with patch("src.services.billing.chat_billing_service.CreditService"):
                mock_db = AsyncMock(spec=AsyncSession)
                return ChatBillingService(mock_db)

    async def test_all_validations_pass(self, billing_service):
        """Test when all validations pass."""
        tenant_id = uuid.uuid4()
        account_id = uuid.uuid4()

        with (
            patch.object(
                billing_service,
                "validate_subscription",
                AsyncMock(return_value=BillingValidationResult(is_valid=True)),
            ),
            patch.object(
                billing_service,
                "validate_conversation_limit",
                AsyncMock(return_value=BillingValidationResult(is_valid=True)),
            ),
        ):
            result = await billing_service.validate_conversation_creation(tenant_id, account_id)

        assert result.is_valid is True

    async def test_subscription_fails(self, billing_service):
        """Test when subscription validation fails."""
        tenant_id = uuid.uuid4()
        account_id = uuid.uuid4()
        error = BillingValidationError(
            error_code=BillingErrorCode.SUBSCRIPTION_CANCELLED,
            message="Cancelled",
        )

        with patch.object(
            billing_service,
            "validate_subscription",
            AsyncMock(return_value=BillingValidationResult(is_valid=False, error=error)),
        ):
            result = await billing_service.validate_conversation_creation(tenant_id, account_id)

        assert result.is_valid is False
        assert result.error.error_code == BillingErrorCode.SUBSCRIPTION_CANCELLED

    async def test_conversation_limit_fails(self, billing_service):
        """Test when conversation limit validation fails."""
        tenant_id = uuid.uuid4()
        account_id = uuid.uuid4()
        error = BillingValidationError(
            error_code=BillingErrorCode.CONVERSATION_LIMIT_EXCEEDED,
            message="Limit exceeded",
        )

        with (
            patch.object(
                billing_service,
                "validate_subscription",
                AsyncMock(return_value=BillingValidationResult(is_valid=True)),
            ),
            patch.object(
                billing_service,
                "validate_conversation_limit",
                AsyncMock(return_value=BillingValidationResult(is_valid=False, error=error)),
            ),
        ):
            result = await billing_service.validate_conversation_creation(tenant_id, account_id)

        assert result.is_valid is False
        assert result.error.error_code == BillingErrorCode.CONVERSATION_LIMIT_EXCEEDED


class TestChatAllowance:
    """What an agent's chats draw on, as a number of chats, for showing to a user."""

    @pytest.fixture
    def service(self):
        from src.models.tenant_subscription import SubscriptionStatus
        from src.services.billing.quota_service import PlanFacts, SubscriptionFacts

        service = ChatBillingService(AsyncMock(spec=AsyncSession))
        self.tenant_id, self.agent_id = uuid.uuid4(), uuid.uuid4()
        self.period_end = datetime(2026, 5, 1, tzinfo=UTC)

        def plans(pools):
            subscription = SubscriptionFacts(
                SubscriptionStatus.ACTIVE, datetime(2026, 4, 1, tzinfo=UTC), self.period_end
            )
            service.reuse_plans(self.tenant_id, TenantPlans(rows=((subscription, PlanFacts(pools)),)))

        self.plans = plans
        return service

    def _credits(self, service, total, available, cost):
        service.db.scalar = AsyncMock(return_value="some-model")
        service.chat_credit_cost = AsyncMock(return_value=cost)
        service.credit_service.get_balance = AsyncMock(
            return_value=MagicMock(total_credits=total, available_credits=available)
        )

    async def test_counts_the_agents_message_pool(self, service):
        self.plans([{"key": "support", "label": "Support", "limit": 143}])
        service.db.scalar = AsyncMock(return_value=10)  # used this period

        allowance = await service.chat_allowance(self.tenant_id, self.agent_id, "support")

        assert (allowance.limit, allowance.used, allowance.remaining) == (143, 10, 133)
        assert allowance.renews_at == self.period_end

    async def test_a_pool_used_past_its_limit_has_nothing_left(self, service):
        self.plans([{"key": "default", "label": "Messages", "limit": 100}])
        service.db.scalar = AsyncMock(return_value=104)

        allowance = await service.chat_allowance(self.tenant_id, self.agent_id, None)

        assert (allowance.limit, allowance.used, allowance.remaining) == (100, 100, 0)

    async def test_nothing_to_show_without_an_active_plan(self, service):
        service.reuse_plans(self.tenant_id, TenantPlans())

        assert await service.chat_allowance(self.tenant_id, self.agent_id, "support") is None

    async def test_nothing_to_show_for_a_pool_the_plan_does_not_include(self, service):
        self.plans([{"key": "support", "label": "Support", "limit": 143}])

        assert await service.chat_allowance(self.tenant_id, self.agent_id, "sales") is None

    async def test_a_plan_without_pools_is_worked_out_from_credits_and_the_price_of_one_chat(self, service):
        self.plans(None)
        self._credits(service, total=1430, available=1335, cost=10)

        allowance = await service.chat_allowance(self.tenant_id, self.agent_id, None)

        assert (allowance.limit, allowance.used, allowance.remaining) == (143, 10, 133)
        assert allowance.renews_at is None
        service.chat_credit_cost.assert_awaited_once_with("some-model", self.agent_id)

    @pytest.mark.parametrize(("total", "cost"), [(1000, 0), (5, 10), (0, 10)])
    async def test_nothing_to_show_when_chats_cost_nothing_or_credits_never_covered_one(self, service, total, cost):
        self.plans(None)
        self._credits(service, total=total, available=total, cost=cost)

        assert await service.chat_allowance(self.tenant_id, self.agent_id, None) is None

    async def test_nothing_to_show_without_a_credit_balance(self, service):
        self.plans(None)
        self._credits(service, total=0, available=0, cost=10)
        service.credit_service.get_balance = AsyncMock(return_value=None)

        assert await service.chat_allowance(self.tenant_id, self.agent_id, None) is None
