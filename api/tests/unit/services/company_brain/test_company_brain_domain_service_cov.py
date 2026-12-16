"""Unit tests for the Company Brain domain service (CRUD, permissions, Redis cache)."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.brain_domain import BrainDomain
from src.models.permission import Permission
from src.services.company_brain import domain_service as ds

TENANT = uuid.uuid4()
REDIS_PATH = "src.config.redis.get_redis_async"


def _result(*, scalars=None, scalar=None, rows=None):
    result = MagicMock()
    result.scalars.return_value.all.return_value = scalars or []
    result.scalar_one_or_none.return_value = scalar
    result.all.return_value = rows or []
    return result


def _db(*results):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=list(results))
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.delete = AsyncMock()
    return db


@pytest.fixture
def redis():
    client = MagicMock()
    client.get = AsyncMock(return_value=None)
    client.setex = AsyncMock()
    client.delete = AsyncMock()
    with patch(REDIS_PATH, return_value=client):
        yield client


def _domain(**overrides):
    values = {
        "id": uuid.uuid4(),
        "tenant_id": TENANT,
        "slug": "eng",
        "name": "Engineering",
        "description": None,
        "rerank_weight": 1.5,
        "is_active": True,
        "knowledge_base_id": 7,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class TestLookups:
    async def test_list_domains_returns_list(self):
        rows = [_domain(), _domain(slug="ops")]
        db = _db(_result(scalars=rows))
        assert await ds.list_domains(TENANT, db) == rows
        sql = str(db.execute.await_args.args[0])
        assert "brain_domains" in sql
        assert "ORDER BY" in sql

    async def test_get_domain(self):
        domain = _domain()
        db = _db(_result(scalar=domain))
        assert await ds.get_domain(domain.id, TENANT, db) is domain

    async def test_get_domain_by_slug_missing(self):
        db = _db(_result(scalar=None))
        assert await ds.get_domain_by_slug("nope", TENANT, db) is None
        assert "slug" in str(db.execute.await_args.args[0])


class TestCreateDomain:
    async def test_creates_domain_and_both_permissions(self, redis):
        db = _db(_result(scalar=None), _result(scalar=None))

        domain = await ds.create_domain(TENANT, "Engineering", "eng", "desc", 2.0, True, db, knowledge_base_id=3)

        assert isinstance(domain, BrainDomain)
        assert (domain.slug, domain.name, domain.rerank_weight, domain.knowledge_base_id) == (
            "eng",
            "Engineering",
            2.0,
            3,
        )
        added = [c.args[0] for c in db.add.call_args_list]
        assert added[0] is domain
        perms = [a for a in added if isinstance(a, Permission)]
        assert [p.name for p in perms] == ["brain.eng.query", "brain.eng.admin"]
        assert [p.action for p in perms] == ["eng.query", "eng.admin"]
        assert all(p.resource == "brain" and p.is_system is False for p in perms)
        db.flush.assert_awaited_once()
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(domain)
        redis.delete.assert_awaited_once_with(f"brain:domains:{TENANT}")

    async def test_existing_permissions_are_not_duplicated(self, redis):
        db = _db(_result(scalar=object()), _result(scalar=object()))
        domain = await ds.create_domain(TENANT, "Ops", "ops", None, 1.0, False, db)
        assert [c.args[0] for c in db.add.call_args_list] == [domain]


class TestUpdateDelete:
    async def test_update_sets_only_known_attributes(self, redis):
        domain = _domain()
        db = _db()
        out = await ds.update_domain(domain, {"name": "Eng 2", "not_a_field": 1}, db)
        assert out is domain
        assert domain.name == "Eng 2"
        assert not hasattr(domain, "not_a_field")
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(domain)
        redis.delete.assert_awaited_once_with(f"brain:domains:{TENANT}")

    async def test_delete(self, redis):
        domain = _domain()
        db = _db()
        await ds.delete_domain(domain, db)
        db.delete.assert_awaited_once_with(domain)
        db.commit.assert_awaited_once()
        redis.delete.assert_awaited_once_with(f"brain:domains:{TENANT}")

    async def test_cache_invalidation_failure_is_swallowed(self):
        domain = _domain()
        db = _db()
        with patch(REDIS_PATH, side_effect=RuntimeError("redis down")):
            await ds.delete_domain(domain, db)
        db.commit.assert_awaited_once()


class TestAssignDataSource:
    async def test_not_found(self, redis):
        db = _db(_result(scalar=None))
        assert await ds.assign_data_source(1, uuid.uuid4(), TENANT, db) is False
        db.commit.assert_not_awaited()
        redis.delete.assert_not_awaited()

    async def test_assign_and_unassign(self, redis):
        source = SimpleNamespace(brain_domain_id=None)
        domain_id = uuid.uuid4()
        # lookups: the source, then the domain (which must be the caller's), then the source again for the unassign
        db = _db(_result(scalar=source), _result(scalar=SimpleNamespace(id=domain_id)), _result(scalar=source))

        assert await ds.assign_data_source(1, domain_id, TENANT, db) is True
        assert source.brain_domain_id == domain_id
        assert await ds.assign_data_source(1, None, TENANT, db) is True
        assert source.brain_domain_id is None
        assert db.commit.await_count == 2
        assert redis.delete.await_count == 2


class TestGetDomainsCached:
    async def test_cache_hit_skips_db(self, redis):
        cached = [{"slug": "eng"}]
        redis.get.return_value = json.dumps(cached)
        db = _db()
        assert await ds.get_domains_cached(str(TENANT), db) == cached
        db.execute.assert_not_awaited()
        redis.get.assert_awaited_once_with(f"brain:domains:{TENANT}")

    async def test_cache_miss_loads_active_domains_and_writes_cache(self, redis):
        active = _domain()
        inactive = _domain(slug="old", is_active=False)
        db = _db(_result(scalars=[active, inactive]))

        out = await ds.get_domains_cached(str(TENANT), db)

        assert out == [
            {
                "id": str(active.id),
                "slug": "eng",
                "name": "Engineering",
                "description": "",
                "rerank_weight": 1.5,
                "is_active": True,
                "knowledge_base_id": 7,
            }
        ]
        key, ttl, payload = redis.setex.await_args.args
        assert (key, ttl) == (f"brain:domains:{TENANT}", 300)
        assert json.loads(payload) == out

    async def test_redis_failures_fall_back_to_db(self):
        db = _db(_result(scalars=[_domain(description="d")]))
        with patch(REDIS_PATH, side_effect=RuntimeError("redis down")):
            out = await ds.get_domains_cached(str(TENANT), db)
        assert [d["description"] for d in out] == ["d"]


class TestGetDomainSourceTypes:
    async def test_unknown_domain(self):
        db = _db(_result(scalar=None))
        assert await ds.get_domain_source_types(str(uuid.uuid4()), str(TENANT), db) == []
        assert db.execute.await_count == 1

    async def test_kb_backed_domain_filters_by_knowledge_base(self):
        db = _db(_result(scalar=_domain(knowledge_base_id=7)), _result(rows=[("SLACK",), ("slack",), ("GitHub",)]))
        out = await ds.get_domain_source_types(str(uuid.uuid4()), str(TENANT), db)
        assert sorted(out) == ["github", "slack"]
        where = str(db.execute.await_args_list[1].args[0]).split("WHERE")[1]
        assert "knowledge_base_id" in where
        assert "brain_domain_id" not in where

    async def test_legacy_domain_filters_by_brain_domain_id(self):
        db = _db(_result(scalar=_domain(knowledge_base_id=None)), _result(rows=[("jira",)]))
        out = await ds.get_domain_source_types(str(uuid.uuid4()), str(TENANT), db)
        assert out == ["jira"]
        where = str(db.execute.await_args_list[1].args[0]).split("WHERE")[1]
        assert "brain_domain_id" in where
        assert "knowledge_base_id" not in where
