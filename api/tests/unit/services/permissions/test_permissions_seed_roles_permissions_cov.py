"""Unit tests for src/services/permissions/seed_roles_permissions.py."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.permission import Permission
from src.models.role import Role
from src.models.role_permission import RolePermission
from src.services.permissions import seed_roles_permissions as seed
from src.services.permissions.seed_roles_permissions import (
    ACTIONS,
    RESOURCES,
    ROLE_CONFIGS,
    create_permissions,
    create_roles,
    seed_roles_and_permissions,
)

EXPECTED_ROLE_PERMISSIONS = sum(
    len(actions) for cfg in ROLE_CONFIGS.values() for actions in cfg["permissions"].values()
)


def _db(existing=None, count=0):
    result = MagicMock()
    result.scalar_one_or_none.return_value = existing
    result.scalar.return_value = count
    db = AsyncMock()
    db.execute.return_value = result
    db.add = MagicMock()
    return db


def _added(db, cls):
    return [call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], cls)]


def test_role_configs_encode_expected_access_levels():
    assert set(ROLE_CONFIGS["platform_owner"]["permissions"]) == set(RESOURCES)
    assert "platform" not in ROLE_CONFIGS["owner"]["permissions"]
    assert "manage" not in ROLE_CONFIGS["admin"]["permissions"]["billing"]
    assert ROLE_CONFIGS["admin"]["permissions"]["agents"] == ACTIONS
    assert ROLE_CONFIGS["editor"]["permissions"]["billing"] == ["read"]
    assert ROLE_CONFIGS["editor"]["permissions"]["agents"] == ["create", "read", "update"]
    assert "billing" not in ROLE_CONFIGS["viewer"]["permissions"]
    assert [key for key, cfg in ROLE_CONFIGS.items() if cfg["is_default"]] == ["editor"]


async def test_create_permissions_creates_every_resource_action_pair():
    db = _db(existing=None)
    permissions = await create_permissions(db)

    assert len(permissions) == len(RESOURCES) * len(ACTIONS)
    created = _added(db, Permission)
    assert len(created) == len(permissions)
    agent_read = permissions["agents:read"]
    assert (agent_read.name, agent_read.resource, agent_read.action) == ("agents.read", "agents", "read")
    assert permissions["knowledge_bases:delete"].description == "Delete knowledge bases"
    db.commit.assert_awaited_once()


async def test_create_permissions_reuses_existing_rows():
    existing = SimpleNamespace(id="existing")
    db = _db(existing=existing)
    permissions = await create_permissions(db)

    assert len(permissions) == len(RESOURCES) * len(ACTIONS)
    assert all(p is existing for p in permissions.values())
    db.add.assert_not_called()
    db.commit.assert_awaited_once()


async def test_create_roles_creates_roles_and_assignments():
    permissions = {f"{r}:{a}": SimpleNamespace(id=f"{r}:{a}") for r in RESOURCES for a in ACTIONS}
    db = _db(existing=None)

    roles = await create_roles(db, permissions)

    assert set(roles) == set(ROLE_CONFIGS)
    created_roles = _added(db, Role)
    assert [role.name for role in created_roles] == [cfg["name"] for cfg in ROLE_CONFIGS.values()]
    assert all(role.tenant_id is None and role.is_system for role in created_roles)
    assert roles["editor"].is_default is True
    assert db.flush.await_count == len(ROLE_CONFIGS)

    assignments = _added(db, RolePermission)
    assert len(assignments) == EXPECTED_ROLE_PERMISSIONS
    viewer_perms = {rp.permission_id for rp in assignments if rp.role_id == roles["viewer"].id}
    assert "agents:read" in viewer_perms
    assert not any(pid.endswith(":delete") or pid.startswith("billing:") for pid in viewer_perms)
    db.commit.assert_awaited_once()


async def test_create_roles_is_idempotent_and_skips_unknown_permissions():
    existing = SimpleNamespace(id="role-1", name="Existing")
    db = _db(existing=existing)

    # only one known permission: every other role/permission pair is skipped
    roles = await create_roles(db, {"agents:read": SimpleNamespace(id="p1")})

    assert all(role is existing for role in roles.values())
    db.add.assert_not_called()
    db.flush.assert_not_awaited()


async def test_seed_roles_and_permissions_runs_both_steps():
    db = _db(existing=None, count=7)
    assert await seed_roles_and_permissions(db) is True
    assert len(_added(db, Permission)) == len(RESOURCES) * len(ACTIONS)
    assert len(_added(db, Role)) == len(ROLE_CONFIGS)
    assert len(_added(db, RolePermission)) == EXPECTED_ROLE_PERMISSIONS
    assert db.commit.await_count == 2
    db.rollback.assert_not_awaited()


async def test_seed_roles_and_permissions_rolls_back_on_error(monkeypatch):
    db = _db()
    monkeypatch.setattr(seed, "create_permissions", AsyncMock(side_effect=RuntimeError("db down")))
    with pytest.raises(RuntimeError, match="db down"):
        await seed_roles_and_permissions(db)
    db.rollback.assert_awaited_once()
