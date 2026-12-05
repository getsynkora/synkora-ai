"""Unit tests for src/services/agents/agent_public_profile_service.py."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.agents.agent_public_profile_service import AgentPublicProfileService as Svc

AGENT_ID = uuid.uuid4()
TENANT_ID = uuid.uuid4()


def _res(value=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _db(*scalars):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_res(v) for v in scalars])
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return db


class TestSlugify:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("  My Cool Agent!  ", "my-cool-agent"),
            ("a__b--c  d", "a-b-c-d"),
            ("--edge--", "edge"),
            ("!!!", ""),
        ],
    )
    def test_slugify(self, text, expected):
        assert Svc._slugify(text) == expected

    def test_slug_is_truncated(self):
        assert len(Svc._slugify("x" * 200)) == 90


class TestGenerateSlug:
    async def test_first_candidate_free(self):
        db = _db(None)
        assert await Svc.generate_slug("Sales Bot", db) == "sales-bot"

    async def test_deduplicates_with_numeric_suffix(self):
        db = _db(object(), object(), None)
        assert await Svc.generate_slug("Sales Bot", db) == "sales-bot-3"
        assert db.execute.await_count == 3

    async def test_fallback_name_and_exclude_id(self):
        db = _db(None)
        exclude = uuid.uuid4()
        assert await Svc.generate_slug("???", db, exclude_id=exclude) == "agent"
        stmt = db.execute.await_args.args[0]
        assert exclude in stmt.compile().params.values()


class TestUpsertProfile:
    async def test_creates_profile_with_slug_from_agent_name(self):
        agent = SimpleNamespace(agent_name="Helper Bot")
        db = _db(None, agent, None)
        profile = await Svc.upsert_profile(AGENT_ID, TENANT_ID, {"tagline": "hi", "ignored": 1}, db)
        assert profile.slug == "helper-bot"
        assert profile.agent_id == AGENT_ID
        assert profile.tenant_id == TENANT_ID
        assert profile.tagline == "hi"
        assert not hasattr(profile, "ignored")
        db.add.assert_called_once_with(profile)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(profile)

    async def test_creates_profile_when_agent_missing_uses_agent_id(self):
        db = _db(None, None, None)
        profile = await Svc.upsert_profile(AGENT_ID, TENANT_ID, {}, db)
        assert profile.slug == str(AGENT_ID)

    async def test_updates_existing_profile_with_new_slug(self):
        existing = SimpleNamespace(id=uuid.uuid4(), slug="old", tagline="t", cta_label=None)
        db = _db(existing, None)
        profile = await Svc.upsert_profile(AGENT_ID, TENANT_ID, {"slug": "Brand New", "cta_label": "Go"}, db)
        assert profile is existing
        assert profile.slug == "brand-new"
        assert profile.cta_label == "Go"
        assert profile.tagline == "t"
        db.add.assert_not_called()

    async def test_slug_owned_by_same_profile_is_allowed(self):
        existing = SimpleNamespace(id=uuid.uuid4(), slug="old")
        db = _db(existing, existing)
        profile = await Svc.upsert_profile(AGENT_ID, TENANT_ID, {"slug": "Old Name"}, db)
        assert profile.slug == "old-name"

    async def test_slug_taken_by_another_profile_is_rejected(self):
        existing = SimpleNamespace(id=uuid.uuid4(), slug="old")
        other = SimpleNamespace(id=uuid.uuid4(), slug="taken")
        db = _db(existing, other)
        with pytest.raises(ValueError, match="'taken' is already taken"):
            await Svc.upsert_profile(AGENT_ID, TENANT_ID, {"slug": "Taken"}, db)
        db.commit.assert_not_awaited()

    async def test_unusable_custom_slug_is_ignored(self):
        existing = SimpleNamespace(id=uuid.uuid4(), slug="old")
        db = _db(existing)
        profile = await Svc.upsert_profile(AGENT_ID, TENANT_ID, {"slug": "!!!"}, db)
        assert profile.slug == "old"


class TestPublishProfile:
    async def test_agent_not_found(self):
        with pytest.raises(ValueError, match="Agent not found"):
            await Svc.publish_profile(AGENT_ID, TENANT_ID, _db(None))

    async def test_private_agent_cannot_be_published(self):
        with pytest.raises(ValueError, match="must be set to public"):
            await Svc.publish_profile(AGENT_ID, TENANT_ID, _db(SimpleNamespace(is_public=False)))

    async def test_profile_must_exist(self):
        with pytest.raises(ValueError, match="Public profile not found"):
            await Svc.publish_profile(AGENT_ID, TENANT_ID, _db(SimpleNamespace(is_public=True), None))

    async def test_publish(self):
        profile = SimpleNamespace(is_published=False)
        db = _db(SimpleNamespace(is_public=True), profile)
        assert await Svc.publish_profile(AGENT_ID, TENANT_ID, db) is profile
        assert profile.is_published is True
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(profile)


class TestReadPaths:
    async def test_get_by_slug(self):
        profile = object()
        assert await Svc.get_by_slug("s", _db(profile)) is profile

    async def test_full_profile_not_found(self):
        db = _db(None)
        assert await Svc.get_public_profile_full("missing", db) is None
        assert db.execute.await_count == 1

    async def test_full_profile(self):
        profile = SimpleNamespace(agent_id=AGENT_ID, tenant_id=TENANT_ID)
        agent, pricing, creator = object(), object(), object()
        db = _db(profile, agent, pricing, creator)
        assert await Svc.get_public_profile_full("s", db) == {
            "profile": profile,
            "agent": agent,
            "pricing": pricing,
            "creator": creator,
        }

    async def test_increment_view_count(self):
        db = _db(None)
        await Svc.increment_view_count("my-slug", db)
        stmt = db.execute.await_args.args[0]
        assert "UPDATE agent_public_profiles SET view_count=(agent_public_profiles.view_count +" in str(stmt)
        assert "my-slug" in stmt.compile().params.values()
        db.commit.assert_awaited_once()
