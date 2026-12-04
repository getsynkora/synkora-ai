"""Platform OAuth apps are shared by every tenant: only a platform administrator may read or change them."""

from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from src.controllers import platform_oauth_apps
from src.middleware.auth_middleware import require_platform_admin


def _dependencies(route):
    return [d.call for d in route.dependant.dependencies]


def test_every_route_requires_a_platform_admin():
    routes = [r for r in platform_oauth_apps.router.routes if hasattr(r, "dependant")]
    assert {m for r in routes for m in r.methods} == {"GET", "POST", "PUT", "DELETE", "PATCH"}
    for route in routes:
        assert require_platform_admin in _dependencies(route), (
            f"{route.methods} {route.path} is not platform-admin only"
        )


def test_no_route_relies_on_a_tenant_role():
    # A tenant ADMIN/OWNER role says nothing about the platform: every self-signup owns its own tenant.
    assert not hasattr(platform_oauth_apps, "require_role")
    for route in platform_oauth_apps.router.routes:
        for call in _dependencies(route):
            assert getattr(call, "__name__", "") != "check_role"


async def test_a_tenant_owner_who_is_not_a_platform_admin_is_refused():
    with pytest.raises(HTTPException) as err:
        await require_platform_admin(MagicMock(is_platform_admin="false"))
    assert err.value.status_code == 403
    await require_platform_admin(MagicMock(is_platform_admin="true"))
