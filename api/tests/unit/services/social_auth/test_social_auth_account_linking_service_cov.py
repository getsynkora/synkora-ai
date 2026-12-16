"""Unit tests for AccountLinkingService (all DB I/O mocked)."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models import Account, AccountProvider, AccountRole, Tenant, TenantAccountJoin
from src.models.subscription_plan import PlanTier
from src.services.social_auth.account_linking_service import AccountLinkingService

MODULE = "src.services.social_auth.account_linking_service"


def _result(one=None, many=None, scalar=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = one
    result.scalar.return_value = scalar
    result.scalars.return_value.all.return_value = many or []
    result.scalars.return_value.first.return_value = (many or [None])[0]
    return result


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock(return_value=_result())
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.flush = AsyncMock()
    session.delete = AsyncMock()
    return session


class TestIsEmailVerified:
    @pytest.mark.parametrize(
        ("data", "expected"),
        [
            (None, False),
            ({}, False),
            ({"email_verified": True}, True),
            ({"email_verified": " TRUE "}, True),
            ({"email_verified": "false"}, False),
            ({"email_verified": 1}, False),
        ],
    )
    def test_only_explicit_true_counts(self, data, expected):
        assert AccountLinkingService._is_email_verified(data) is expected


class TestFinders:
    async def test_find_account_by_email(self, db):
        account = SimpleNamespace(id=uuid.uuid4())
        db.execute.return_value = _result(one=account)

        assert await AccountLinkingService.find_account_by_email(db, "a@example.com") is account
        db.execute.assert_awaited_once()

    async def test_find_account_by_provider_not_linked(self, db):
        assert await AccountLinkingService.find_account_by_provider(db, "google", "g-1") is None
        db.execute.assert_awaited_once()

    async def test_find_account_by_provider_returns_linked_account(self, db):
        account = SimpleNamespace(id=uuid.uuid4())
        db.execute.side_effect = [_result(one=SimpleNamespace(account_id=account.id)), _result(one=account)]

        assert await AccountLinkingService.find_account_by_provider(db, "google", "g-1") is account
        assert db.execute.await_count == 2

    async def test_get_linked_providers_returns_list(self, db):
        links = [SimpleNamespace(provider="google"), SimpleNamespace(provider="apple")]
        db.execute.return_value = _result(many=links)

        assert await AccountLinkingService.get_linked_providers(db, uuid.uuid4()) == links


class TestLinkProviderToAccount:
    async def test_rejects_provider_linked_to_another_account(self, db):
        db.execute.return_value = _result(one=SimpleNamespace(account_id=uuid.uuid4()))

        with pytest.raises(ValueError, match="Google account is already linked to another user"):
            await AccountLinkingService.link_provider_to_account(db, uuid.uuid4(), "google", "g-1", "a@x.com", {})

        db.commit.assert_not_awaited()

    async def test_refreshes_existing_link_for_same_account(self, db):
        account_id = uuid.uuid4()
        existing = SimpleNamespace(account_id=account_id, provider_email="old@x.com", provider_metadata={})
        db.execute.return_value = _result(one=existing)

        linked = await AccountLinkingService.link_provider_to_account(
            db, account_id, "google", "g-1", "new@x.com", {"sub": "g-1"}
        )

        assert linked is existing
        assert existing.provider_email == "new@x.com"
        assert existing.provider_metadata == {"sub": "g-1"}
        assert existing.last_used_at
        db.add.assert_not_called()
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(existing)

    async def test_creates_new_link(self, db):
        account_id = uuid.uuid4()

        linked = await AccountLinkingService.link_provider_to_account(
            db, account_id, "microsoft", "m-1", "a@x.com", {"tid": "t"}
        )

        assert isinstance(linked, AccountProvider)
        assert linked.account_id == account_id
        assert linked.provider == "microsoft"
        assert linked.provider_user_id == "m-1"
        assert linked.provider_email == "a@x.com"
        assert linked.provider_metadata == {"tid": "t"}
        assert linked.connected_at and linked.last_used_at
        db.add.assert_called_once_with(linked)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(linked)


class TestCreateAccountFromProvider:
    async def test_existing_email_rejected(self, db):
        db.execute.return_value = _result(one=SimpleNamespace(id=uuid.uuid4()))

        with pytest.raises(ValueError, match="Email already registered"):
            await AccountLinkingService.create_account_from_provider(
                db, "google", "g-1", "a@x.com", "Ann", {"email_verified": True}
            )

        db.add.assert_not_called()

    async def test_creates_account_tenant_membership_and_free_subscription(self, db):
        free_plan = SimpleNamespace(id=uuid.uuid4())
        with (
            patch(f"{MODULE}.SubscriptionService") as subscription_cls,
            patch("src.services.auth_service.AuthService.auto_assign_domain_tenant", new=AsyncMock()) as auto_assign,
        ):
            subscriptions = subscription_cls.return_value
            subscriptions.get_plan_by_tier = AsyncMock(return_value=free_plan)
            subscriptions.create_subscription = AsyncMock()

            account, tenant, social_auth = await AccountLinkingService.create_account_from_provider(
                db, "google", "g-1", "ann@x.com", "Ann", {"email_verified": True}
            )

        assert isinstance(account, Account)
        assert account.email == "ann@x.com"
        assert account.password_hash is None
        assert account.email_verified_at is not None
        assert isinstance(tenant, Tenant)
        assert tenant.name == "Ann's Workspace"
        assert isinstance(social_auth, AccountProvider)
        assert social_auth.provider_user_id == "g-1"
        added = [call.args[0] for call in db.add.call_args_list]
        membership = next(item for item in added if isinstance(item, TenantAccountJoin))
        assert membership.role == AccountRole.OWNER
        assert added[0] is account and added[1] is tenant
        db.commit.assert_awaited_once()
        assert db.refresh.await_count == 3
        subscriptions.get_plan_by_tier.assert_awaited_once_with(PlanTier.FREE)
        subscriptions.create_subscription.assert_awaited_once_with(tenant_id=tenant.id, plan_id=free_plan.id)
        auto_assign.assert_awaited_once_with(db, account)

    async def test_unverified_email_creates_no_account(self, db):
        from src.services.social_auth.account_linking_service import UnverifiedProviderEmailError

        with (
            patch("src.services.auth_service.AuthService.auto_assign_domain_tenant", new=AsyncMock()) as auto_assign,
            pytest.raises(UnverifiedProviderEmailError),
        ):
            await AccountLinkingService.create_account_from_provider(
                db, "apple", "a-1", "bob@x.com", "Bob", {"email_verified": "false"}, tenant_name="Bob Inc"
            )

        db.add.assert_not_called()
        db.commit.assert_not_awaited()
        auto_assign.assert_not_awaited()

    async def test_subscription_failure_does_not_fail_registration(self, db):
        with (
            patch(f"{MODULE}.SubscriptionService") as subscription_cls,
            patch("src.services.auth_service.AuthService.auto_assign_domain_tenant", new=AsyncMock()),
        ):
            subscription_cls.return_value.get_plan_by_tier = AsyncMock(side_effect=RuntimeError("billing down"))

            account, tenant, social_auth = await AccountLinkingService.create_account_from_provider(
                db, "google", "g-2", "cat@x.com", "Cat", {"email_verified": True}
            )

        assert account.email == "cat@x.com"
        assert tenant.name == "Cat's Workspace"
        assert social_auth.provider == "google"


class TestUpdateLastLogin:
    async def test_updates_timestamp_when_linked(self, db):
        link = SimpleNamespace(last_used_at=None)
        db.execute.return_value = _result(one=link)

        await AccountLinkingService.update_last_login(db, "google", "g-1")

        assert link.last_used_at is not None
        db.commit.assert_awaited_once()

    async def test_noop_when_not_linked(self, db):
        await AccountLinkingService.update_last_login(db, "google", "g-1")

        db.commit.assert_not_awaited()


class TestUnlinkProvider:
    async def test_unknown_account_returns_false(self, db):
        assert await AccountLinkingService.unlink_provider(db, uuid.uuid4(), "google") is False
        db.execute.assert_awaited_once()

    async def test_only_auth_method_cannot_be_unlinked(self, db):
        db.execute.side_effect = [_result(one=SimpleNamespace(password_hash=None)), _result(scalar=1)]

        with pytest.raises(ValueError, match="Cannot unlink the only authentication method"):
            await AccountLinkingService.unlink_provider(db, uuid.uuid4(), "google")

        db.delete.assert_not_awaited()

    async def test_provider_not_linked_returns_false(self, db):
        db.execute.side_effect = [
            _result(one=SimpleNamespace(password_hash="hash")),
            _result(scalar=None),
            _result(one=None),
        ]

        assert await AccountLinkingService.unlink_provider(db, uuid.uuid4(), "google") is False
        db.delete.assert_not_awaited()

    async def test_unlinks_when_password_exists(self, db):
        link = SimpleNamespace(provider="google")
        db.execute.side_effect = [
            _result(one=SimpleNamespace(password_hash="hash")),
            _result(scalar=1),
            _result(one=link),
        ]

        assert await AccountLinkingService.unlink_provider(db, uuid.uuid4(), "google") is True

        db.delete.assert_awaited_once_with(link)
        db.commit.assert_awaited_once()


class TestLinkOrCreateAccount:
    @staticmethod
    def _account(**overrides):
        values = {"id": uuid.uuid4(), "email": "ann@x.com", "email_verified_at": None, "password_hash": None}
        values.update(overrides)
        return SimpleNamespace(**values)

    async def test_already_linked_login_marks_email_verified(self, db):
        account = self._account()
        tenant = SimpleNamespace(id=uuid.uuid4())
        db.execute.return_value = _result(many=[SimpleNamespace(tenant=tenant)])
        with (
            patch.object(AccountLinkingService, "find_account_by_provider", new=AsyncMock(return_value=account)),
            patch.object(AccountLinkingService, "update_last_login", new=AsyncMock()) as update_last_login,
        ):
            result = await AccountLinkingService.link_or_create_account(
                db, "google", "g-1", " ANN@x.com ", "Ann", {"email_verified": True}
            )

        assert result == (account, tenant, False)
        update_last_login.assert_awaited_once_with(db, "google", "g-1", verified_email=" ANN@x.com ")
        assert account.email_verified_at is not None
        db.commit.assert_awaited_once()

    async def test_already_linked_login_with_different_email_stays_unverified(self, db):
        account = self._account()
        with (
            patch.object(AccountLinkingService, "find_account_by_provider", new=AsyncMock(return_value=account)),
            patch.object(AccountLinkingService, "update_last_login", new=AsyncMock()),
        ):
            result = await AccountLinkingService.link_or_create_account(
                db, "google", "g-1", "other@x.com", "Ann", {"email_verified": True}
            )

        assert result == (account, None, False)
        assert account.email_verified_at is None
        db.commit.assert_not_awaited()

    async def test_auto_links_verified_email_to_passwordless_account(self, db):
        existing = self._account()
        tenant = SimpleNamespace(id=uuid.uuid4())
        db.execute.side_effect = [
            _result(many=[SimpleNamespace(provider="microsoft")]),
            _result(many=[SimpleNamespace(tenant=tenant)]),
        ]
        data = {"email_verified": True}
        with (
            patch.object(AccountLinkingService, "find_account_by_provider", new=AsyncMock(return_value=None)),
            patch.object(AccountLinkingService, "find_account_by_email", new=AsyncMock(return_value=existing)),
            patch.object(AccountLinkingService, "link_provider_to_account", new=AsyncMock()) as link,
        ):
            result = await AccountLinkingService.link_or_create_account(db, "google", "g-1", "ann@x.com", "Ann", data)

        assert result == (existing, tenant, False)
        link.assert_awaited_once_with(db, existing.id, "google", "g-1", "ann@x.com", data)
        assert existing.email_verified_at is not None
        db.commit.assert_awaited_once()

    async def test_auto_link_keeps_existing_verification_timestamp(self, db):
        existing = self._account(email_verified_at="2024-01-01T00:00:00+00:00")
        db.execute.side_effect = [_result(many=[]), _result(many=[])]
        with (
            patch.object(AccountLinkingService, "find_account_by_provider", new=AsyncMock(return_value=None)),
            patch.object(AccountLinkingService, "find_account_by_email", new=AsyncMock(return_value=existing)),
            patch.object(AccountLinkingService, "link_provider_to_account", new=AsyncMock()),
        ):
            result = await AccountLinkingService.link_or_create_account(
                db, "google", "g-1", "ann@x.com", "Ann", {"email_verified": True}
            )

        assert result == (existing, None, False)
        assert existing.email_verified_at == "2024-01-01T00:00:00+00:00"
        db.commit.assert_not_awaited()

    @pytest.mark.parametrize(
        ("password_hash", "provider_data"),
        [("hash", {"email_verified": True}), (None, {"email_verified": False})],
    )
    async def test_rejects_auto_link_for_password_or_unverified(self, db, password_hash, provider_data):
        existing = self._account(password_hash=password_hash)
        with (
            patch.object(AccountLinkingService, "find_account_by_provider", new=AsyncMock(return_value=None)),
            patch.object(AccountLinkingService, "find_account_by_email", new=AsyncMock(return_value=existing)),
            patch.object(AccountLinkingService, "link_provider_to_account", new=AsyncMock()) as link,
            pytest.raises(ValueError, match="link your Google account"),
        ):
            await AccountLinkingService.link_or_create_account(db, "google", "g-1", "ann@x.com", "Ann", provider_data)

        link.assert_not_awaited()

    async def test_creates_new_account_when_email_unknown(self, db):
        account, tenant = self._account(), SimpleNamespace(id=uuid.uuid4())
        with (
            patch.object(AccountLinkingService, "find_account_by_provider", new=AsyncMock(return_value=None)),
            patch.object(AccountLinkingService, "find_account_by_email", new=AsyncMock(return_value=None)),
            patch.object(
                AccountLinkingService,
                "create_account_from_provider",
                new=AsyncMock(return_value=(account, tenant, object())),
            ) as create,
        ):
            result = await AccountLinkingService.link_or_create_account(db, "google", "g-1", "ann@x.com", "Ann", {})

        assert result == (account, tenant, True)
        create.assert_awaited_once_with(db, "google", "g-1", "ann@x.com", "Ann", {})
