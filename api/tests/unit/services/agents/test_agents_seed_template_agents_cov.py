"""Unit tests for agent template seeding (DB session is mocked)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.agent_template import AgentTemplate
from src.services.agents.seed_template_agents import TEMPLATE_AGENTS, seed_template_agents


def _count_result(count):
    result = MagicMock()
    result.scalar.return_value = count
    return result


def _lookup_result(template):
    result = MagicMock()
    result.scalar_one_or_none.return_value = template
    return result


def _db(count, lookups):
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.side_effect = [_count_result(count), *[_lookup_result(t) for t in lookups]]
    return db


@pytest.mark.unit
class TestTemplateCatalogue:
    def test_templates_have_unique_slugs_and_required_fields(self):
        slugs = [t["slug"] for t in TEMPLATE_AGENTS]
        assert len(slugs) == len(set(slugs)) > 0
        for template in TEMPLATE_AGENTS:
            assert template["name"]
            assert template["slug"]


@pytest.mark.unit
class TestSeedTemplateAgents:
    async def test_skips_when_templates_exist_and_update_not_requested(self):
        db = _db(5, [])

        await seed_template_agents(db)

        assert db.execute.await_count == 1
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_creates_every_template_on_empty_database(self):
        db = _db(None, [None] * len(TEMPLATE_AGENTS))

        await seed_template_agents(db)

        assert db.execute.await_count == 1 + len(TEMPLATE_AGENTS)
        created = [call.args[0] for call in db.add.call_args_list]
        assert all(isinstance(t, AgentTemplate) for t in created)
        assert [t.slug for t in created] == [t["slug"] for t in TEMPLATE_AGENTS]
        assert [t.name for t in created] == [t["name"] for t in TEMPLATE_AGENTS]
        db.commit.assert_awaited_once()

    async def test_update_refreshes_existing_and_creates_missing(self):
        existing = SimpleNamespace(slug=TEMPLATE_AGENTS[0]["slug"], name="Stale name")
        db = _db(3, [existing] + [None] * (len(TEMPLATE_AGENTS) - 1))

        await seed_template_agents(db, update=True)

        for key, value in TEMPLATE_AGENTS[0].items():
            assert getattr(existing, key) == value
        created = [call.args[0] for call in db.add.call_args_list]
        assert existing not in created
        assert [t.slug for t in created] == [t["slug"] for t in TEMPLATE_AGENTS[1:]]
        db.commit.assert_awaited_once()

    async def test_existing_template_left_untouched_without_update(self):
        existing = SimpleNamespace(slug=TEMPLATE_AGENTS[0]["slug"], name="Keep me")
        db = _db(0, [existing] * len(TEMPLATE_AGENTS))

        await seed_template_agents(db, update=False)

        assert existing.name == "Keep me"
        db.add.assert_not_called()
        db.commit.assert_awaited_once()
