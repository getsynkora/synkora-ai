"""Unit tests for src/services/permissions/permission_service.py."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.models import RolePermission
from src.services.permissions.permission_service import PermissionService

ACCOUNT_ID = uuid4()
TENANT_ID = uuid4()
ROLE_ID = uuid4()


def _scalar(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _rows(*names):
    result = MagicMock()
    result.all.return_value = [(name,) for name in names]
    return result


def _membership(role_id=ROLE_ID, custom_permissions=None, role=None):
    return SimpleNamespace(role_id=role_id, custom_permissions=custom_permissions, role=role)


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def service(db):
    return PermissionService(db)


async def test_check_permission_without_membership_is_denied(service, db):
    db.execute.return_value = _scalar(None)
    assert await service.check_permission(ACCOUNT_ID, TENANT_ID, "agents", "create") is False
    assert db.execute.await_count == 1


@pytest.mark.parametrize("override", [True, False])
async def test_check_permission_custom_override_wins(service, db, override):
    db.execute.return_value = _scalar(_membership(custom_permissions={"agents.create": override}))
    assert await service.check_permission(ACCOUNT_ID, TENANT_ID, "agents", "create") is override
    # the role is never consulted when an explicit override exists
    assert db.execute.await_count == 1


@pytest.mark.parametrize(("permission", "expected"), [(object(), True), (None, False)])
async def test_check_permission_falls_back_to_role(service, db, permission, expected):
    membership = _membership(custom_permissions={"other.read": True})
    db.execute.side_effect = [_scalar(membership), _scalar(permission)]
    assert await service.check_permission(ACCOUNT_ID, TENANT_ID, "agents", "delete") is expected
    role_query = str(db.execute.await_args_list[1].args[0])
    assert "role_permissions.tenant_id IS NULL" in role_query


async def test_check_permission_without_role_is_denied(service, db):
    db.execute.return_value = _scalar(_membership(role_id=None))
    assert await service.check_permission(ACCOUNT_ID, TENANT_ID, "agents", "read") is False


async def test_get_user_permissions_without_membership(service, db):
    db.execute.return_value = _scalar(None)
    assert await service.get_user_permissions(ACCOUNT_ID, TENANT_ID) == []


async def test_get_user_permissions_applies_custom_grants_and_revocations(service, db):
    membership = _membership(
        custom_permissions={"agents.delete": False, "billing.read": True, "agents.read": True, "teams.manage": False}
    )
    db.execute.side_effect = [_scalar(membership), _rows("agents.read", "agents.delete")]
    assert await service.get_user_permissions(ACCOUNT_ID, TENANT_ID) == ["agents.read", "billing.read"]


async def test_get_user_permissions_without_role_uses_only_custom(service, db):
    db.execute.return_value = _scalar(_membership(role_id=None, role="owner", custom_permissions={"x.read": True}))
    assert await service.get_user_permissions(ACCOUNT_ID, TENANT_ID) == ["x.read"]
    assert db.execute.await_count == 1


async def test_get_user_permissions_role_only(service, db):
    db.execute.side_effect = [_scalar(_membership()), _rows("a.read")]
    assert await service.get_user_permissions(ACCOUNT_ID, TENANT_ID) == ["a.read"]


async def test_grant_permission(service, db):
    membership = _membership(custom_permissions=None)
    db.execute.return_value = _scalar(membership)
    assert await service.grant_permission(ACCOUNT_ID, TENANT_ID, "agents.create") is True
    assert membership.custom_permissions == {"agents.create": True}
    db.commit.assert_awaited_once()


async def test_revoke_permission(service, db):
    membership = _membership(custom_permissions={"agents.create": True, "a.read": True})
    db.execute.return_value = _scalar(membership)
    assert await service.revoke_permission(ACCOUNT_ID, TENANT_ID, "agents.create") is True
    assert membership.custom_permissions == {"agents.create": False, "a.read": True}
    db.commit.assert_awaited_once()


async def test_grant_and_revoke_without_membership(service, db):
    db.execute.return_value = _scalar(None)
    assert await service.grant_permission(ACCOUNT_ID, TENANT_ID, "a.b") is False
    assert await service.revoke_permission(ACCOUNT_ID, TENANT_ID, "a.b") is False
    db.commit.assert_not_awaited()


async def test_get_role_permissions(service, db):
    db.execute.return_value = _rows("a.read", "a.update")
    assert await service.get_role_permissions(TENANT_ID, ROLE_ID) == ["a.read", "a.update"]


async def test_assign_permission_to_role(service, db):
    permission_id = uuid4()
    mapping = await service.assign_permission_to_role(TENANT_ID, ROLE_ID, permission_id)
    assert isinstance(mapping, RolePermission)
    assert (mapping.tenant_id, mapping.role_id, mapping.permission_id) == (TENANT_ID, ROLE_ID, permission_id)
    db.add.assert_called_once_with(mapping)
    db.commit.assert_awaited_once()
    db.refresh.assert_awaited_once_with(mapping)


async def test_remove_permission_from_role(service, db):
    mapping = object()
    db.execute.return_value = _scalar(mapping)
    assert await service.remove_permission_from_role(TENANT_ID, ROLE_ID, uuid4()) is True
    db.delete.assert_awaited_once_with(mapping)
    db.commit.assert_awaited_once()


async def test_remove_permission_from_role_missing(service, db):
    db.execute.return_value = _scalar(None)
    assert await service.remove_permission_from_role(TENANT_ID, ROLE_ID, uuid4()) is False
    db.delete.assert_not_awaited()


async def test_get_all_permissions_optionally_filters_system_flag(service, db):
    permissions = [object(), object()]
    result = MagicMock()
    result.scalars.return_value.all.return_value = permissions
    db.execute.return_value = result

    assert await service.get_all_permissions() == permissions
    assert "WHERE" not in str(db.execute.await_args.args[0])

    assert await service.get_all_permissions(is_platform_permission=True) == permissions
    assert "permissions.is_system" in str(db.execute.await_args.args[0]).split("WHERE")[1]
