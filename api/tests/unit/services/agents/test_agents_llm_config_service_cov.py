"""Unit tests for src/services/agents/llm_config_service.py."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.agents import llm_config_service as mod
from src.services.agents.llm_config_service import LLMConfigService


def _scalar_result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _list_result(values):
    result = MagicMock()
    result.scalars.return_value.all.return_value = values
    return result


def _session(*results):
    session = MagicMock()
    session.execute = AsyncMock(side_effect=list(results))
    session.flush = AsyncMock()
    session.delete = AsyncMock()
    session.add = MagicMock()
    return session


def _cfg(**kwargs):
    defaults = {
        "id": uuid4(),
        "agent_id": uuid4(),
        "is_default": False,
        "display_order": 0,
        "enabled": False,
        "api_key": "",
        "provider": "openai",
        "api_base": None,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


@pytest.fixture(autouse=True)
def _crypto():
    with (
        patch.object(mod, "encrypt_value", side_effect=lambda v: f"enc:{v}") as enc,
        patch.object(mod, "decrypt_value", side_effect=lambda v: v.removeprefix("enc:")) as dec,
    ):
        yield enc, dec


class TestCreateConfig:
    async def test_creates_encrypted_config(self):
        session = _session()
        agent_id, tenant_id = uuid4(), uuid4()
        config = await LLMConfigService.create_config(
            session, agent_id, tenant_id, name="Main", provider="openai", model_name="gpt-4o", api_key="sk-1"
        )
        assert config.agent_id == agent_id
        assert config.tenant_id == tenant_id
        assert config.api_key == "enc:sk-1"
        assert config.additional_params == {}
        assert config.temperature == 0.7
        assert config.is_default is False
        session.add.assert_called_once_with(config)
        session.flush.assert_awaited_once()
        session.execute.assert_not_awaited()

    async def test_default_config_unsets_existing_defaults(self):
        old_default = _cfg(is_default=True)
        session = _session(_list_result([old_default]))
        config = await LLMConfigService.create_config(
            session,
            uuid4(),
            uuid4(),
            name="New",
            provider="anthropic",
            model_name="claude",
            api_key="k",
            is_default=True,
            additional_params={"a": 1},
            routing_rules={"mode": "x"},
            routing_weight=0.5,
        )
        assert old_default.is_default is False
        assert config.is_default is True
        assert config.additional_params == {"a": 1}
        assert config.routing_rules == {"mode": "x"}
        assert config.routing_weight == 0.5


class TestGetters:
    async def test_get_config(self):
        cfg = _cfg()
        session = _session(_scalar_result(cfg))
        assert await LLMConfigService.get_config(session, cfg.id, uuid4()) is cfg
        session.execute.assert_awaited_once()

    async def test_get_agent_configs_all(self):
        configs = [_cfg(), _cfg()]
        session = _session(_list_result(configs))
        assert await LLMConfigService.get_agent_configs(session, uuid4(), uuid4()) == configs
        sql = str(session.execute.call_args.args[0])
        assert "ORDER BY agent_llm_configs.display_order, agent_llm_configs.created_at" in sql
        assert "agent_llm_configs.enabled" not in sql.split("WHERE")[1].split("ORDER BY")[0]

    async def test_get_agent_configs_enabled_only_adds_filter(self):
        session = _session(_list_result([]))
        assert await LLMConfigService.get_agent_configs(session, uuid4(), uuid4(), enabled_only=True) == []
        where = str(session.execute.call_args.args[0]).split("WHERE")[1].split("ORDER BY")[0]
        assert "agent_llm_configs.enabled" in where

    async def test_get_default_config(self):
        cfg = _cfg(is_default=True)
        session = _session(_scalar_result(cfg))
        assert await LLMConfigService.get_default_config(session, cfg.agent_id, uuid4()) is cfg
        where = str(session.execute.call_args.args[0]).split("WHERE")[1]
        assert "agent_llm_configs.is_default" in where
        assert "agent_llm_configs.enabled" in where

    def test_get_decrypted_api_key(self):
        assert LLMConfigService.get_decrypted_api_key(_cfg(api_key="enc:secret")) == "secret"


class TestUpdateConfig:
    async def test_missing_config_returns_none(self):
        session = _session(_scalar_result(None))
        assert await LLMConfigService.update_config(session, uuid4(), uuid4(), name="x") is None
        session.flush.assert_not_awaited()

    async def test_api_key_is_encrypted_and_config_auto_enabled(self):
        cfg = _cfg(api_key="enc:old", name="old", enabled=False)
        session = _session(_scalar_result(cfg))
        result = await LLMConfigService.update_config(
            session, cfg.id, uuid4(), api_key="new", name="renamed", unknown_field="ignored"
        )
        assert result is cfg
        assert cfg.api_key == "enc:new"
        assert cfg.enabled is True
        assert cfg.name == "renamed"
        assert not hasattr(cfg, "unknown_field")
        session.flush.assert_awaited_once()

    async def test_explicit_enabled_flag_is_respected(self):
        cfg = _cfg(api_key="enc:old", enabled=True)
        session = _session(_scalar_result(cfg))
        await LLMConfigService.update_config(session, cfg.id, uuid4(), api_key="new", enabled=False)
        assert cfg.enabled is False
        assert cfg.api_key == "enc:new"

    async def test_empty_api_key_is_not_encrypted(self, _crypto):
        enc, _ = _crypto
        cfg = _cfg(api_key="enc:old", enabled=False)
        session = _session(_scalar_result(cfg))
        await LLMConfigService.update_config(session, cfg.id, uuid4(), api_key="")
        enc.assert_not_called()
        assert cfg.enabled is False

    async def test_setting_default_unsets_other_defaults(self):
        cfg = _cfg(is_default=False)
        other = _cfg(is_default=True)
        session = _session(_scalar_result(cfg), _list_result([other]))
        await LLMConfigService.update_config(session, cfg.id, uuid4(), is_default=True)
        assert other.is_default is False
        assert cfg.is_default is True


class TestDeleteConfig:
    async def test_missing_config_returns_false(self):
        session = _session(_scalar_result(None))
        assert await LLMConfigService.delete_config(session, uuid4(), uuid4()) is False
        session.delete.assert_not_awaited()

    async def test_non_default_config_is_deleted(self):
        cfg = _cfg(is_default=False)
        session = _session(_scalar_result(cfg))
        assert await LLMConfigService.delete_config(session, cfg.id, uuid4()) is True
        session.delete.assert_awaited_once_with(cfg)
        session.flush.assert_awaited_once()

    async def test_only_config_cannot_be_deleted(self):
        cfg = _cfg(is_default=True)
        session = _session(_scalar_result(cfg), _list_result([cfg]))
        with pytest.raises(ValueError, match="Cannot delete the only LLM configuration"):
            await LLMConfigService.delete_config(session, cfg.id, uuid4())
        session.delete.assert_not_awaited()

    async def test_deleting_default_promotes_another_config(self):
        cfg = _cfg(is_default=True)
        second, third = _cfg(), _cfg()
        session = _session(_scalar_result(cfg), _list_result([cfg, second, third]))
        assert await LLMConfigService.delete_config(session, cfg.id, uuid4()) is True
        assert second.is_default is True
        assert third.is_default is False
        session.delete.assert_awaited_once_with(cfg)


class TestSetDefaultAndReorder:
    async def test_set_default_missing_config(self):
        session = _session(_scalar_result(None))
        assert await LLMConfigService.set_default_config(session, uuid4(), uuid4()) is None

    async def test_set_default_switches_default(self):
        cfg = _cfg(is_default=False)
        old = _cfg(is_default=True)
        session = _session(_scalar_result(cfg), _list_result([old]))
        assert await LLMConfigService.set_default_config(session, cfg.id, uuid4()) is cfg
        assert cfg.is_default is True
        assert old.is_default is False
        session.flush.assert_awaited_once()

    async def test_reorder_configs_updates_known_ids_only(self):
        first, second = _cfg(display_order=0), _cfg(display_order=1)
        session = _session(_list_result([first, second]), _list_result([second, first]))
        result = await LLMConfigService.reorder_configs(
            session,
            uuid4(),
            uuid4(),
            [
                {"id": first.id, "display_order": 5},
                {"id": str(second.id), "display_order": 2},
                {"id": uuid4(), "display_order": 9},
            ],
        )
        assert first.display_order == 5
        assert second.display_order == 2
        assert result == [second, first]
        session.flush.assert_awaited_once()
