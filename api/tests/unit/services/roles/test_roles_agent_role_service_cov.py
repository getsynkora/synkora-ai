"""Unit tests for AgentRoleService (DB session fully mocked)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.models import AgentRole, AgentRoleType
from src.services.roles.agent_role_service import DEFAULT_ROLE_TEMPLATES, AgentRoleService


def _result(scalar=None, items=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = items or []
    return result


def _db(*results):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=list(results))
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.delete = AsyncMock()
    return db


def _sql(db, call_index=0):
    return str(db.execute.await_args_list[call_index].args[0])


@pytest.fixture
def tenant_id():
    return uuid4()


class TestCreateAndGet:
    async def test_create_role_persists_with_defaults(self, tenant_id):
        db = _db()
        role = await AgentRoleService(db).create_role(
            tenant_id=tenant_id,
            role_type="custom",
            role_name="Helper",
            description=None,
            system_prompt_template="You are {name}",
        )

        assert isinstance(role, AgentRole)
        assert role.tenant_id == tenant_id
        assert role.suggested_tools == []
        assert role.default_capabilities == {}
        assert role.is_system_template is False
        db.add.assert_called_once_with(role)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(role)

    async def test_get_role_scoped_to_tenant_allows_system_templates(self, tenant_id):
        found = SimpleNamespace(id=uuid4())
        db = _db(_result(found))

        assert await AgentRoleService(db).get_role(found.id, tenant_id=tenant_id) is found
        sql = _sql(db)
        assert "tenant_id" in sql and "is_system_template" in sql

    async def test_get_role_unscoped_filters_on_id_only(self):
        db = _db(_result(None))

        assert await AgentRoleService(db).get_role(uuid4()) is None
        assert "tenant_id =" not in _sql(db).split("WHERE")[1]

    async def test_get_role_by_type_prefers_tenant_role(self, tenant_id):
        tenant_role = SimpleNamespace()
        db = _db(_result(tenant_role))

        assert await AgentRoleService(db).get_role_by_type(tenant_id, "qa_engineer") is tenant_role
        assert db.execute.await_count == 1

    async def test_get_role_by_type_falls_back_to_system_template(self, tenant_id):
        template = SimpleNamespace()
        db = _db(_result(None), _result(template))

        assert await AgentRoleService(db).get_role_by_type(tenant_id, "qa_engineer") is template
        assert db.execute.await_count == 2
        assert "is_system_template" in _sql(db, 1).split("WHERE")[1]


class TestListRoles:
    async def test_includes_system_templates_and_type_filter(self, tenant_id):
        roles = [SimpleNamespace(), SimpleNamespace()]
        db = _db(_result(items=roles))

        assert await AgentRoleService(db).list_roles(tenant_id, role_type="custom") == roles
        where = _sql(db).split("WHERE")[1]
        assert " OR " in where
        assert "role_type" in where
        assert "ORDER BY agent_roles.role_name" in where

    async def test_excludes_system_templates(self, tenant_id):
        db = _db(_result(items=[]))

        assert await AgentRoleService(db).list_roles(tenant_id, include_system=False) == []
        where = _sql(db).split("WHERE")[1]
        assert " OR " not in where
        assert "role_type" not in where


class TestUpdateRole:
    async def test_not_found_returns_none(self, tenant_id):
        db = _db(_result(None))

        assert await AgentRoleService(db).update_role(uuid4(), tenant_id, role_name="x") is None
        db.commit.assert_not_awaited()

    async def test_system_template_is_immutable(self, tenant_id):
        role = SimpleNamespace(is_system_template=True, role_name="orig")
        db = _db(_result(role))

        assert await AgentRoleService(db).update_role(uuid4(), tenant_id, role_name="x") is None
        assert role.role_name == "orig"
        db.commit.assert_not_awaited()

    async def test_updates_only_allowed_non_none_fields(self, tenant_id):
        role = SimpleNamespace(is_system_template=False, role_name="orig", description="d", role_type="custom")
        db = _db(_result(role))

        updated = await AgentRoleService(db).update_role(
            uuid4(), tenant_id, role_name="new", description=None, role_type="tech_lead", is_system_template=True
        )

        assert updated is role
        assert role.role_name == "new"
        assert role.description == "d"
        assert role.role_type == "custom"
        assert role.is_system_template is False
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(role)


class TestDeleteRole:
    async def test_not_found(self, tenant_id):
        db = _db(_result(None))

        assert await AgentRoleService(db).delete_role(uuid4(), tenant_id) is False
        db.delete.assert_not_awaited()

    async def test_system_template_not_deleted(self, tenant_id):
        db = _db(_result(SimpleNamespace(is_system_template=True)))

        assert await AgentRoleService(db).delete_role(uuid4(), tenant_id) is False
        db.delete.assert_not_awaited()

    async def test_deletes_tenant_role(self, tenant_id):
        role = SimpleNamespace(is_system_template=False)
        db = _db(_result(role))

        assert await AgentRoleService(db).delete_role(uuid4(), tenant_id) is True
        db.delete.assert_awaited_once_with(role)
        db.commit.assert_awaited_once()


class TestSeedSystemRoles:
    async def test_creates_missing_and_keeps_existing(self, tenant_id):
        existing = SimpleNamespace(role_name="existing")
        results = [_result(existing)] + [_result(None) for _ in DEFAULT_ROLE_TEMPLATES[1:]]
        db = _db(*results)

        roles = await AgentRoleService(db).seed_system_roles(tenant_id)

        assert len(roles) == len(DEFAULT_ROLE_TEMPLATES)
        assert roles[0] is existing
        created = roles[1:]
        assert all(isinstance(r, AgentRole) and r.is_system_template and r.tenant_id == tenant_id for r in created)
        assert [r.role_type for r in created] == [t["role_type"] for t in DEFAULT_ROLE_TEMPLATES[1:]]
        assert db.add.call_count == len(created)
        db.commit.assert_awaited_once()
        assert db.refresh.await_count == len(roles)


class TestCloneRole:
    async def test_source_missing(self, tenant_id):
        db = _db(_result(None))

        assert await AgentRoleService(db).clone_role(uuid4(), tenant_id, "copy") is None
        db.add.assert_not_called()

    async def test_refuses_other_tenants_non_template_role(self, tenant_id):
        source = SimpleNamespace(tenant_id=uuid4(), is_system_template=False)
        db = _db(_result(source))

        assert await AgentRoleService(db).clone_role(uuid4(), tenant_id, "copy") is None
        db.add.assert_not_called()

    async def test_clones_system_template_as_custom_role(self, tenant_id):
        source = SimpleNamespace(
            tenant_id=uuid4(),
            is_system_template=True,
            description="desc",
            system_prompt_template="prompt",
            suggested_tools=["a"],
            default_capabilities={"k": 1},
        )
        db = _db(_result(source))

        clone = await AgentRoleService(db).clone_role(uuid4(), tenant_id, "copy")

        assert clone.role_name == "copy"
        assert clone.role_type == AgentRoleType.CUSTOM.value
        assert clone.tenant_id == tenant_id
        assert clone.is_system_template is False
        assert clone.suggested_tools == ["a"] and clone.suggested_tools is not source.suggested_tools
        assert clone.default_capabilities == {"k": 1}

    async def test_clone_handles_empty_tools_and_capabilities(self, tenant_id):
        source = SimpleNamespace(
            tenant_id=tenant_id,
            is_system_template=False,
            description=None,
            system_prompt_template="p",
            suggested_tools=None,
            default_capabilities=None,
        )
        db = _db(_result(source))

        clone = await AgentRoleService(db).clone_role(uuid4(), tenant_id, "copy")

        assert clone.suggested_tools == []
        assert clone.default_capabilities == {}
