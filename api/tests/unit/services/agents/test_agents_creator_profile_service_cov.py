"""Unit tests for CreatorProfileService with a mocked AsyncSession."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.models.creator_profile import CreatorProfile
from src.services.agents.creator_profile_service import CreatorProfileService

pytestmark = pytest.mark.unit


def _scalar_result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _scalars_result(values):
    result = MagicMock()
    result.scalars.return_value.all.return_value = values
    return result


def _db(*results):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=list(results))
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return db


class TestToUsername:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("  John Doe!  ", "john_doe"),
            ("a--b__c", "a_b_c"),
            ("___", "creator"),
            ("", "creator"),
            ("Valid_name1", "valid_name1"),
        ],
    )
    def test_normalises(self, text, expected):
        assert CreatorProfileService._to_username(text) == expected

    def test_truncates_to_45_chars(self):
        assert CreatorProfileService._to_username("a" * 80) == "a" * 45


class TestGenerateUsername:
    async def test_returns_base_when_free(self):
        db = _db(_scalar_result(None))

        assert await CreatorProfileService.generate_username("My Name", db) == "my_name"
        assert db.execute.await_count == 1

    async def test_appends_counter_until_unique(self):
        db = _db(_scalar_result(object()), _scalar_result(object()), _scalar_result(None))

        result = await CreatorProfileService.generate_username("My Name", db, exclude_id=uuid4())

        assert result == "my_name_3"
        assert db.execute.await_count == 3


class TestLookups:
    async def test_get_by_username(self):
        profile = SimpleNamespace(username="bob")
        db = _db(_scalar_result(profile))

        assert await CreatorProfileService.get_by_username("bob", db) is profile

    async def test_get_by_tenant_id(self):
        db = _db(_scalar_result(None))

        assert await CreatorProfileService.get_by_tenant_id(uuid4(), db) is None
        db.execute.assert_awaited_once()


class TestUpsertProfile:
    async def test_creates_profile_with_generated_username(self):
        tenant_id = uuid4()
        db = _db(_scalar_result(None), _scalar_result(None))

        profile = await CreatorProfileService.upsert_profile(
            tenant_id, {"display_name": "Jane Roe", "bio": "hi", "is_public": True, "ignored": "x"}, db
        )

        assert isinstance(profile, CreatorProfile)
        assert profile.tenant_id == tenant_id
        assert profile.username == "jane_roe"
        assert profile.display_name == "Jane Roe"
        assert profile.bio == "hi"
        assert profile.is_public is True
        assert not hasattr(profile, "ignored")
        db.add.assert_called_once_with(profile)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(profile)

    async def test_creates_profile_falling_back_to_tenant_id_prefix(self):
        tenant_id = uuid4()
        db = _db(_scalar_result(None), _scalar_result(None))

        profile = await CreatorProfileService.upsert_profile(tenant_id, {}, db)

        assert profile.username == CreatorProfileService._to_username(str(tenant_id)[:8])

    async def test_updates_existing_profile_fields_and_username(self):
        existing = SimpleNamespace(id=uuid4(), username="old", display_name="Old", website_url=None)
        db = _db(_scalar_result(existing), _scalar_result(None))

        profile = await CreatorProfileService.upsert_profile(
            uuid4(), {"username": "New Name", "website_url": "https://x.test"}, db
        )

        assert profile is existing
        assert existing.username == "new_name"
        assert existing.website_url == "https://x.test"
        assert existing.display_name == "Old"
        db.add.assert_not_called()

    async def test_username_owned_by_same_profile_is_allowed(self):
        existing = SimpleNamespace(id=uuid4(), username="old")
        db = _db(_scalar_result(existing), _scalar_result(existing))

        profile = await CreatorProfileService.upsert_profile(uuid4(), {"username": "Other"}, db)

        assert profile.username == "other"

    async def test_username_taken_by_other_profile_raises(self):
        existing = SimpleNamespace(id=uuid4(), username="old")
        other = SimpleNamespace(id=uuid4(), username="taken")
        db = _db(_scalar_result(existing), _scalar_result(other))

        with pytest.raises(ValueError, match="Username 'taken' is already taken"):
            await CreatorProfileService.upsert_profile(uuid4(), {"username": "Taken"}, db)

        db.commit.assert_not_awaited()
        assert existing.username == "old"

    async def test_unchanged_username_skips_uniqueness_lookup(self):
        existing = SimpleNamespace(id=uuid4(), username="same", bio=None)
        db = _db(_scalar_result(existing))

        await CreatorProfileService.upsert_profile(uuid4(), {"username": "same", "bio": "b"}, db)

        assert db.execute.await_count == 1
        assert existing.bio == "b"


class TestGetPublicCreatorData:
    async def test_none_when_creator_missing(self):
        db = _db(_scalar_result(None))

        assert await CreatorProfileService.get_public_creator_data("ghost", db) is None

    async def test_none_when_creator_private(self):
        db = _db(_scalar_result(SimpleNamespace(is_public=False, tenant_id=uuid4())))

        assert await CreatorProfileService.get_public_creator_data("hidden", db) is None
        assert db.execute.await_count == 1

    async def test_returns_profiles_and_agents(self):
        creator = SimpleNamespace(is_public=True, tenant_id=uuid4())
        agent_a, agent_b = SimpleNamespace(id=uuid4()), SimpleNamespace(id=uuid4())
        profiles = [SimpleNamespace(agent_id=agent_a.id), SimpleNamespace(agent_id=agent_b.id)]
        db = _db(_scalar_result(creator), _scalars_result(profiles), _scalars_result([agent_a, agent_b]))

        data = await CreatorProfileService.get_public_creator_data("pub", db)

        assert data["creator"] is creator
        assert data["published_profiles"] == profiles
        assert data["agents"] == {agent_a.id: agent_a, agent_b.id: agent_b}

    async def test_no_published_profiles_skips_agent_query(self):
        creator = SimpleNamespace(is_public=True, tenant_id=uuid4())
        db = _db(_scalar_result(creator), _scalars_result([]))

        data = await CreatorProfileService.get_public_creator_data("pub", db)

        assert data == {"creator": creator, "published_profiles": [], "agents": {}}
        assert db.execute.await_count == 2


class TestStripeOnboarding:
    async def test_initiate_requires_profile(self):
        db = _db(_scalar_result(None))

        with pytest.raises(ValueError, match="Creator profile not found"):
            await CreatorProfileService.initiate_stripe_onboarding(uuid4(), db)

    async def test_initiate_creates_account_when_missing(self):
        profile = SimpleNamespace(stripe_account_id=None)
        db = _db(_scalar_result(profile))

        with (
            patch("stripe.Account.create", return_value={"id": "acct_1"}) as create_account,
            patch("stripe.AccountLink.create", return_value={"url": "https://stripe.test/onboard"}) as create_link,
        ):
            url = await CreatorProfileService.initiate_stripe_onboarding(uuid4(), db)

        assert url == "https://stripe.test/onboard"
        assert profile.stripe_account_id == "acct_1"
        create_account.assert_called_once_with(type="express")
        create_link.assert_called_once_with(account="acct_1", refresh_url="", return_url="", type="account_onboarding")
        db.commit.assert_awaited_once()

    async def test_initiate_reuses_existing_account(self):
        profile = SimpleNamespace(stripe_account_id="acct_existing")
        db = _db(_scalar_result(profile))

        with (
            patch("stripe.Account.create") as create_account,
            patch("stripe.AccountLink.create", return_value={"url": "https://stripe.test/again"}) as create_link,
        ):
            url = await CreatorProfileService.initiate_stripe_onboarding(uuid4(), db)

        assert url == "https://stripe.test/again"
        create_account.assert_not_called()
        assert create_link.call_args.kwargs["account"] == "acct_existing"
        db.commit.assert_not_awaited()

    async def test_complete_requires_profile(self):
        db = _db(_scalar_result(None))

        with pytest.raises(ValueError, match="Creator profile not found"):
            await CreatorProfileService.complete_stripe_onboarding(uuid4(), "acct_1", db)

    async def test_complete_marks_onboarding_done(self):
        profile = SimpleNamespace(stripe_account_id=None, stripe_onboarding_complete=False)
        db = _db(_scalar_result(profile))

        result = await CreatorProfileService.complete_stripe_onboarding(uuid4(), "acct_9", db)

        assert result is profile
        assert profile.stripe_account_id == "acct_9"
        assert profile.stripe_onboarding_complete is True
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(profile)
