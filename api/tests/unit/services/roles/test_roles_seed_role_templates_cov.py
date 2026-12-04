"""Unit tests for the role template seed script."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.roles import seed_role_templates as mod

SERVICE = "src.services.roles.agent_role_service.AgentRoleService"


class TestSeedRoleTemplates:
    async def test_defaults_to_system_tenant(self):
        db = MagicMock()
        roles = [MagicMock(role_name="PM", role_type="project_manager")]
        with patch(SERVICE) as service_cls:
            service_cls.return_value.seed_system_roles = AsyncMock(return_value=roles)
            result = await mod.seed_role_templates(db)

        assert result == roles
        service_cls.assert_called_once_with(db)
        service_cls.return_value.seed_system_roles.assert_awaited_once_with(system_tenant_id=mod.SYSTEM_TENANT_ID)

    async def test_uses_given_tenant(self):
        tenant_id = uuid4()
        with patch(SERVICE) as service_cls:
            service_cls.return_value.seed_system_roles = AsyncMock(return_value=[])
            result = await mod.seed_role_templates(MagicMock(), tenant_id=tenant_id)

        assert result == []
        service_cls.return_value.seed_system_roles.assert_awaited_once_with(system_tenant_id=tenant_id)


def _session_factory(db):
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=MagicMock(return_value=ctx))


class TestAsyncMain:
    async def test_seeds_with_new_session(self):
        db = MagicMock()
        db.rollback = AsyncMock()
        with (
            patch("src.core.database.get_async_session_factory", _session_factory(db)),
            patch.object(mod.logging, "basicConfig") as basic_config,
            patch.object(mod, "seed_role_templates", AsyncMock(return_value=[])) as seed,
        ):
            await mod.async_main()

        basic_config.assert_called_once()
        seed.assert_awaited_once_with(db)
        db.rollback.assert_not_awaited()

    async def test_rolls_back_and_reraises_on_failure(self):
        db = MagicMock()
        db.rollback = AsyncMock()
        with (
            patch("src.core.database.get_async_session_factory", _session_factory(db)),
            patch.object(mod.logging, "basicConfig"),
            patch.object(mod, "seed_role_templates", AsyncMock(side_effect=RuntimeError("boom"))),
            pytest.raises(RuntimeError, match="boom"),
        ):
            await mod.async_main()

        db.rollback.assert_awaited_once()


def test_main_runs_async_main():
    sentinel = object()
    with (
        patch.object(mod, "async_main", MagicMock(return_value=sentinel)) as async_main,
        patch.object(mod.asyncio, "run") as run,
    ):
        mod.main()

    async_main.assert_called_once_with()
    run.assert_called_once_with(sentinel)
