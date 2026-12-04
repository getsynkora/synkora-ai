"""Extra unit tests for IntegrationConfigService (DB mocked, real Fernet encryption)."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet

from src.services.integrations.integration_config_service import (
    MASK_PREFIX,
    IntegrationConfigService,
    mask_config_data,
)

MODULE = "src.services.integrations.integration_config_service"


def _result(one=None, items=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = one
    result.scalars.return_value.all.return_value = items or []
    return result


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.delete = AsyncMock()
    return session


@pytest.fixture
def service(db):
    with patch(f"{MODULE}.get_encryption_key", return_value=Fernet.generate_key()):
        return IntegrationConfigService(db)


def _config(service, data=None, **overrides):
    values = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "integration_type": "email",
        "provider": "smtp",
        "config_data": service._encrypt_config(data or {"api_key": "super-secret-value", "host": "h"}),
        "is_active": True,
        "is_default": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_mask_config_data_leaves_non_string_secrets_untouched():
    masked = mask_config_data({"api_key": 12345, "token": "", "password": "short", "items": [{"secret": None}]})
    assert masked == {"api_key": 12345, "token": "", "password": MASK_PREFIX, "items": [{"secret": None}]}


async def test_create_config_unsets_previous_defaults(service, db):
    previous = SimpleNamespace(is_default=True)
    db.execute.return_value = _result(items=[previous])

    created = await service.create_config(
        tenant_id=uuid.uuid4(), integration_type="email", provider="smtp", config_data={"a": 1}, is_default=True
    )

    assert previous.is_default is False
    assert created.is_default is True
    assert created.is_platform_config is False
    assert service._decrypt_config(created.config_data) == {"a": 1}
    db.add.assert_called_once_with(created)


async def test_get_config_data_decrypts_and_adds_provider(service, db):
    config = _config(service, {"host": "smtp.x"}, provider="sendgrid")
    db.execute.return_value = _result(one=config)
    assert await service.get_config_data(config.id) == {"host": "smtp.x", "provider": "sendgrid"}

    db.execute.return_value = _result(one=None)
    assert await service.get_config_data(uuid.uuid4()) is None


async def test_get_active_config_falls_back_to_non_default_platform_config(service, db):
    platform = _config(service, tenant_id=None)
    db.execute.side_effect = [_result(), _result(), _result(), _result(one=platform)]

    assert await service.get_active_config(uuid.uuid4(), "email", provider="smtp") is platform
    assert db.execute.await_count == 4


async def test_get_active_config_data(service, db):
    config = _config(service, {"k": "v"}, provider="mailgun")
    db.execute.side_effect = [_result(one=config)]
    assert await service.get_active_config_data(None, "email") == {"k": "v", "provider": "mailgun"}

    db.execute.side_effect = [_result(), _result()]
    assert await service.get_active_config_data(None, "email") is None


async def test_list_configs_applies_all_filters(service, db):
    configs = [_config(service), _config(service)]
    db.execute.return_value = _result(items=configs)
    tenant_id = uuid.uuid4()

    result = await service.list_configs(tenant_id=tenant_id, integration_type="email", provider="smtp", is_active=True)

    assert result == configs
    sql = str(db.execute.await_args.args[0])
    assert "integration_configs.tenant_id IS NULL" in sql
    assert "integration_configs.integration_type =" in sql
    assert "integration_configs.provider =" in sql
    assert "integration_configs.is_active =" in sql
    assert "ORDER BY integration_configs.created_at DESC" in sql


async def test_list_configs_without_filters(service, db):
    db.execute.return_value = _result(items=[])
    assert await service.list_configs() == []
    assert "WHERE" not in str(db.execute.await_args.args[0])


async def test_update_config_not_found(service, db):
    db.execute.return_value = _result(one=None)
    assert await service.update_config(uuid.uuid4(), is_active=False) is None
    db.commit.assert_not_awaited()


async def test_update_config_sets_default_merges_masked_secret_and_flags(service, db):
    config = _config(service)
    other = SimpleNamespace(is_default=True)
    db.execute.side_effect = [_result(one=config), _result(items=[other])]

    updated = await service.update_config(
        config.id, config_data={"api_key": MASK_PREFIX + "alue", "host": "new-host"}, is_active=False, is_default=True
    )

    assert updated is config
    assert other.is_default is False
    assert config.is_default is True
    assert config.is_active is False
    # the masked placeholder kept the stored secret; the plain value was replaced
    assert service._decrypt_config(config.config_data) == {"api_key": "super-secret-value", "host": "new-host"}
    db.commit.assert_awaited_once()
    db.refresh.assert_awaited_once_with(config)


async def test_delete_config(service, db):
    db.execute.return_value = _result(one=None)
    assert await service.delete_config(uuid.uuid4()) is False
    db.delete.assert_not_awaited()

    config = _config(service)
    db.execute.return_value = _result(one=config)
    assert await service.delete_config(config.id) is True
    db.delete.assert_awaited_once_with(config)
    db.commit.assert_awaited_once()


def test_test_config_success_and_failure(service):
    assert service.test_config("email", "smtp", {"host": "h"}) == {
        "success": True,
        "message": "Configuration is valid and can be encrypted/decrypted",
        "provider": "smtp",
        "integration_type": "email",
    }

    result = service.test_config("email", "smtp", {"bad": object()})
    assert result["success"] is False
    assert result["message"].startswith("Configuration test failed:")
    assert (result["provider"], result["integration_type"]) == ("smtp", "email")
