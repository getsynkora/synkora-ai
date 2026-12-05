"""Unit tests for src/services/phone/phone_config_service.py."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.models.phone_number import PhoneNumber
from src.models.phone_provider_credential import PhoneProviderCredential
from src.services.phone import phone_config_service as mod
from src.services.phone.phone_config_service import (
    PhoneConfigService,
    PhoneNumberAgentNotFoundError,
    PhoneNumberConflictError,
)

TENANT_ID = uuid4()
AGENT_ID = uuid4()


def _result(scalar=None, rows=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = rows or []
    result.scalars.return_value.first.return_value = rows[0] if rows else None
    return result


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def crypto(monkeypatch):
    monkeypatch.setattr(mod, "encrypt_value", lambda value: f"enc:{value}")
    monkeypatch.setattr(mod, "decrypt_value", lambda value: value.removeprefix("enc:"))


async def test_get_phone_config(db):
    db.execute.return_value = _result(SimpleNamespace(phone_config={"provider": "vapi"}))
    assert await PhoneConfigService.get_phone_config(AGENT_ID, TENANT_ID, db) == {"provider": "vapi"}
    db.execute.return_value = _result(None)
    assert await PhoneConfigService.get_phone_config(AGENT_ID, TENANT_ID, db) is None


async def test_save_phone_config(db):
    agent = SimpleNamespace(phone_config=None)
    db.execute.return_value = _result(agent)
    await PhoneConfigService.save_phone_config(AGENT_ID, TENANT_ID, {"enabled": True}, db)
    assert agent.phone_config == {"enabled": True}
    db.commit.assert_awaited_once()


async def test_save_phone_config_unknown_agent(db):
    db.execute.return_value = _result(None)
    with pytest.raises(ValueError, match="not found"):
        await PhoneConfigService.save_phone_config(AGENT_ID, TENANT_ID, {}, db)
    db.commit.assert_not_awaited()


async def test_save_vapi_credential_creates_encrypted_row(db, crypto):
    db.execute.return_value = _result(None)
    await PhoneConfigService.save_vapi_credential(TENANT_ID, "key-1", db)
    cred = db.add.call_args.args[0]
    assert isinstance(cred, PhoneProviderCredential)
    assert (cred.tenant_id, cred.provider, cred.is_active) == (TENANT_ID, "vapi", True)
    assert cred.credentials_encrypted == 'enc:{"api_key": "key-1"}'
    db.commit.assert_awaited_once()


async def test_save_vapi_credential_updates_existing_row(db, crypto):
    cred = SimpleNamespace(credentials_encrypted="old", is_active=False)
    db.execute.return_value = _result(cred)
    await PhoneConfigService.save_vapi_credential(TENANT_ID, "key-2", db)
    assert json.loads(cred.credentials_encrypted.removeprefix("enc:")) == {"api_key": "key-2"}
    assert cred.is_active is True
    db.add.assert_not_called()


async def test_get_vapi_api_key(db, crypto):
    db.execute.return_value = _result(SimpleNamespace(credentials_encrypted='enc:{"api_key": "abc"}'))
    assert await PhoneConfigService.get_vapi_api_key(TENANT_ID, db) == "abc"

    db.execute.return_value = _result(None)
    assert await PhoneConfigService.get_vapi_api_key(TENANT_ID, db) is None

    db.execute.return_value = _result(SimpleNamespace(credentials_encrypted="enc:not-json"))
    assert await PhoneConfigService.get_vapi_api_key(TENANT_ID, db) is None


async def test_has_credential(db):
    db.execute.return_value = _result(uuid4())
    assert await PhoneConfigService.has_credential(TENANT_ID, "vapi", db) is True
    db.execute.return_value = _result(None)
    assert await PhoneConfigService.has_credential(TENANT_ID, "vapi", db) is False


async def test_list_phone_numbers(db):
    numbers = [object(), object()]
    db.execute.return_value = _result(rows=numbers)
    assert await PhoneConfigService.list_phone_numbers(TENANT_ID, db) == numbers


async def test_add_phone_number(db):
    db.execute.side_effect = [_result(AGENT_ID), _result(rows=[])]
    pn = await PhoneConfigService.add_phone_number(TENANT_ID, AGENT_ID, "+15550001", "vapi", db)
    assert isinstance(pn, PhoneNumber)
    assert (pn.tenant_id, pn.agent_id, pn.phone_number, pn.provider) == (TENANT_ID, AGENT_ID, "+15550001", "vapi")
    assert pn.is_active is True
    assert pn.is_provisioned is False
    db.add.assert_called_once_with(pn)
    db.commit.assert_awaited_once()
    db.refresh.assert_awaited_once_with(pn)


async def test_add_phone_number_rejects_foreign_agent_and_taken_number(db):
    db.execute.side_effect = [_result(None)]
    with pytest.raises(PhoneNumberAgentNotFoundError):
        await PhoneConfigService.add_phone_number(TENANT_ID, AGENT_ID, "+1555", "vapi", db)

    db.execute.side_effect = [_result(AGENT_ID), _result(rows=[uuid4()])]
    with pytest.raises(PhoneNumberConflictError):
        await PhoneConfigService.add_phone_number(TENANT_ID, AGENT_ID, "+1555", "vapi", db)
    db.add.assert_not_called()


async def test_find_active_phone_number_single_and_empty(db):
    assert await PhoneConfigService.find_active_phone_number("", db) is None
    db.execute.assert_not_awaited()

    row = SimpleNamespace(agent_id=uuid4())
    db.execute.return_value = _result(rows=[row])
    assert await PhoneConfigService.find_active_phone_number("+1555", db) is row

    db.execute.return_value = _result(rows=[])
    assert await PhoneConfigService.find_active_phone_number("+1555", db) is None


async def test_find_active_phone_number_prefers_matching_assistant(db):
    first, second, third = (SimpleNamespace(agent_id=uuid4()) for _ in range(3))
    db.execute.return_value = _result(rows=[first, second, third])
    agents = {
        first.agent_id: None,
        second.agent_id: SimpleNamespace(phone_config=None),
        third.agent_id: SimpleNamespace(phone_config={"vapi_assistant_id": "asst-3"}),
    }
    db.get = AsyncMock(side_effect=lambda _model, agent_id: agents[agent_id])

    assert await PhoneConfigService.find_active_phone_number("+1555", db, assistant_id="asst-3") is third
    # no assistant match -> oldest row
    assert await PhoneConfigService.find_active_phone_number("+1555", db, assistant_id="other") is first
    assert await PhoneConfigService.find_active_phone_number("+1555", db) is first


async def test_remove_phone_number(db):
    pn = SimpleNamespace(is_active=True)
    db.execute.return_value = _result(pn)
    assert await PhoneConfigService.remove_phone_number(uuid4(), TENANT_ID, db) is True
    assert pn.is_active is False
    db.commit.assert_awaited_once()

    db.execute.return_value = _result(None)
    assert await PhoneConfigService.remove_phone_number(uuid4(), TENANT_ID, db) is False
    db.commit.assert_awaited_once()


def _patch_httpx(monkeypatch, response=None, error=None):
    client = MagicMock()
    client.post = AsyncMock(return_value=response, side_effect=error)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(mod.httpx, "AsyncClient", MagicMock(return_value=ctx))
    return client


async def test_register_webhook_with_vapi_success(monkeypatch):
    response = MagicMock(status_code=201)
    response.json.return_value = {"id": "asst-1"}
    client = _patch_httpx(monkeypatch, response=response)

    result = await PhoneConfigService.register_webhook_with_vapi("support", "vapi-key", "https://api.example.com")

    assert result == "asst-1"
    args, kwargs = client.post.await_args
    assert args == ("https://api.vapi.ai/assistant",)
    assert kwargs["headers"] == {"Authorization": "Bearer vapi-key"}
    assert kwargs["json"]["name"] == "synkora-support"
    assert kwargs["json"]["model"]["url"] == "https://api.example.com/api/v1/phone/webhook/vapi"


async def test_register_webhook_with_vapi_failures(monkeypatch):
    _patch_httpx(monkeypatch, response=MagicMock(status_code=401, text="unauthorized"))
    assert await PhoneConfigService.register_webhook_with_vapi("a", "k", "https://x") is None

    _patch_httpx(monkeypatch, error=ConnectionError("network"))
    assert await PhoneConfigService.register_webhook_with_vapi("a", "k", "https://x") is None
