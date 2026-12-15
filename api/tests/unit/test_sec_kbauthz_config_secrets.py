"""Security: data source credentials are encrypted at rest and masked in responses."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.data_sources import _require_admin, build_data_source_response, router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.data_source import DataSourceStatus, DataSourceType
from src.services.agents.security import decrypt_value, encrypt_value
from src.services.data_sources.config_secrets import (
    SECRET_MASK,
    config_secret,
    encrypt_config_secrets,
    mask_config,
    merge_config_update,
)


@pytest.mark.unit
class TestConfigSecrets:
    def test_encrypts_secret_fields_only(self):
        cfg = encrypt_config_secrets({"signing_secret": "s3cr3t", "bot_token": "xoxb", "channels": ["a"]})
        assert cfg["channels"] == ["a"]
        assert cfg["signing_secret"] != "s3cr3t" and decrypt_value(cfg["signing_secret"]) == "s3cr3t"
        assert decrypt_value(cfg["bot_token"]) == "xoxb"

    def test_client_supplied_ciphertext_is_not_trusted(self):
        # A client value that looks like Fernet ciphertext is encrypted like any other value, so it can
        # never be decrypted into another secret's plaintext (decryption oracle).
        enc = encrypt_value("x")
        stored = encrypt_config_secrets({"api_key": enc})["api_key"]
        assert stored != enc and decrypt_value(stored) == enc

    def test_reveal_handles_encrypted_and_legacy_plaintext(self):
        assert config_secret({"bot_token": encrypt_value("tok")}, "bot_token") == "tok"
        assert config_secret({"bot_token": "legacy-plain"}, "bot_token") == "legacy-plain"
        assert config_secret(None, "bot_token") is None

    def test_mask(self):
        masked = mask_config(
            {"signing_secret": "x", "internal_token_encrypted": "gAAAAAx", "workspace": "w", "pat": ""}
        )
        assert masked == {
            "signing_secret": SECRET_MASK,
            "internal_token_encrypted": SECRET_MASK,
            "workspace": "w",
            "pat": "",
        }

    def test_merge_keeps_masked_and_encrypts_new(self):
        existing = {
            "signing_secret": encrypt_value("old"),
            "internal_token_encrypted": "gAAAAAold",
            "connected_by_account_id": "acct-1",
        }
        merged = merge_config_update(
            existing,
            {
                "signing_secret": SECRET_MASK,
                "internal_token_encrypted": "attacker-ciphertext",
                "connected_by_account_id": "acct-2",
                "bot_token": "new",
                "workspace": "w2",
            },
        )
        assert merged["signing_secret"] == existing["signing_secret"]
        assert merged["internal_token_encrypted"] == "gAAAAAold"
        assert merged["connected_by_account_id"] == "acct-1"
        assert decrypt_value(merged["bot_token"]) == "new"
        assert merged["workspace"] == "w2"

    def test_merge_replaces_secret_with_new_value(self):
        merged = merge_config_update({"signing_secret": encrypt_value("old")}, {"signing_secret": "new"})
        assert decrypt_value(merged["signing_secret"]) == "new"


def _ds(tenant_id, config):
    ds = MagicMock()
    ds.id = 1
    ds.name = "Slack"
    ds.type = DataSourceType.SLACK
    ds.knowledge_base_id = 5
    ds.tenant_id = tenant_id
    ds.config = config
    ds.status = DataSourceStatus.ACTIVE
    ds.sync_enabled = True
    ds.last_sync_at = None
    ds.last_error = None
    ds.total_documents = 0
    ds.created_at = datetime.now(UTC)
    ds.updated_at = datetime.now(UTC)
    ds.oauth_app = None
    return ds


@pytest.mark.unit
def test_response_masks_secrets():
    resp = build_data_source_response(_ds(uuid.uuid4(), {"signing_secret": "plain", "channel": "c"}))
    assert resp.config == {"signing_secret": SECRET_MASK, "channel": "c"}


@pytest.fixture
def client():
    db = AsyncMock()
    db.add = MagicMock()
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db

    tenant_id = uuid.uuid4()
    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    app.dependency_overrides[_require_admin] = lambda: None  # caller is a workspace admin
    return TestClient(app), tenant_id, db


@pytest.mark.unit
def test_update_keeps_masked_secret_and_encrypts_new(client):
    test_client, tenant_id, db = client
    stored = encrypt_value("old-secret")
    ds = _ds(tenant_id, {"signing_secret": stored})
    result = MagicMock()
    result.scalar_one_or_none.return_value = ds
    result.scalar_one.return_value = ds
    db.execute.return_value = result

    resp = test_client.put("/data-sources/1", json={"config": {"signing_secret": SECRET_MASK, "app_token": "t"}})
    assert resp.status_code == 200
    assert ds.config["signing_secret"] == stored
    assert resp.json()["config"]["signing_secret"] == SECRET_MASK

    resp = test_client.put("/data-sources/1", json={"config": {"signing_secret": "new-secret"}})
    assert resp.status_code == 200
    assert decrypt_value(ds.config["signing_secret"]) == "new-secret"


@pytest.mark.unit
def test_update_direct_auth_token_goes_to_encrypted_field(client):
    test_client, tenant_id, db = client
    ds = _ds(tenant_id, {"internal_token_encrypted": encrypt_value("old")})
    ds.type = DataSourceType.NOTION
    result = MagicMock()
    result.scalar_one_or_none.return_value = ds
    result.scalar_one.return_value = ds
    db.execute.return_value = result

    resp = test_client.put("/data-sources/1", json={"config": {"internal_token": "new"}})
    assert resp.status_code == 200
    assert "internal_token" not in ds.config
    assert decrypt_value(ds.config["internal_token_encrypted"]) == "new"


@pytest.mark.unit
def test_create_encrypts_slack_signing_secret(client):
    test_client, tenant_id, db = client
    kb = MagicMock(id=5, tenant_id=tenant_id)
    kb_result = MagicMock()
    kb_result.scalar_one_or_none.return_value = kb
    dup_result = MagicMock()
    dup_result.scalars.return_value.all.return_value = []
    captured = {}

    def _add(obj):
        captured["ds"] = obj

    db.add = MagicMock(side_effect=_add)

    def _refetch():
        stored = captured["ds"]
        return _ds(tenant_id, stored.config)

    refetch_result = MagicMock()
    refetch_result.scalar_one.side_effect = _refetch
    db.execute.side_effect = [kb_result, dup_result, refetch_result]

    resp = test_client.post(
        "/data-sources",
        json={"name": "s", "type": "SLACK", "knowledge_base_id": 5, "config": {"signing_secret": "abc"}},
    )
    assert resp.status_code == 201
    assert decrypt_value(captured["ds"].config["signing_secret"]) == "abc"
    assert resp.json()["config"]["signing_secret"] == SECRET_MASK
