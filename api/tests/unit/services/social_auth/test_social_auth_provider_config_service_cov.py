"""Unit tests for SocialAuthProviderConfigService (all DB I/O mocked)."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.social_auth_provider import SocialAuthProvider
from src.services.social_auth.provider_config_service import SocialAuthProviderConfigService

MODULE = "src.services.social_auth.provider_config_service"
TENANT_ID = uuid.uuid4()
CREATED = datetime(2025, 1, 2, 3, 4, 5, tzinfo=UTC)


def _provider(**overrides):
    values = {
        "id": uuid.uuid4(),
        "provider_name": "google",
        "client_id": "client-id",
        "client_secret": "encrypted-secret",
        "redirect_uri": "https://app.example.com/cb",
        "config": {"hd": "example.com"},
        "enabled": "true",
        "created_at": CREATED,
        "updated_at": CREATED,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _result(one=None, many=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = one
    result.scalars.return_value.all.return_value = many or []
    return result


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock(return_value=_result())
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.rollback = AsyncMock()
    session.delete = AsyncMock()
    return session


@pytest.fixture
def service(db):
    return SocialAuthProviderConfigService(db)


class TestMaskSecret:
    def test_empty_secret_masks_to_empty_string(self):
        assert SocialAuthProviderConfigService._mask_secret("") == ""
        assert SocialAuthProviderConfigService._mask_secret(None) == ""

    def test_short_secret_fully_masked(self):
        assert SocialAuthProviderConfigService._mask_secret("abcd") == "****"

    def test_long_secret_keeps_last_characters(self):
        assert SocialAuthProviderConfigService._mask_secret("abcdefgh") == "****efgh"
        assert SocialAuthProviderConfigService._mask_secret("abcdefgh", visible_chars=2) == "******gh"


class TestListProviders:
    async def test_returns_masked_provider_dicts(self, service, db):
        with_dates = _provider()
        without_dates = _provider(provider_name="microsoft", created_at=None, updated_at=None, client_secret=None)
        db.execute.return_value = _result(many=[with_dates, without_dates])

        providers = await service.list_providers(TENANT_ID)

        assert providers[0] == {
            "id": str(with_dates.id),
            "provider_name": "google",
            "client_id": "client-id",
            "client_secret": "************cret",
            "redirect_uri": "https://app.example.com/cb",
            "config": {"hd": "example.com"},
            "enabled": "true",
            "created_at": CREATED.isoformat(),
            "updated_at": CREATED.isoformat(),
        }
        assert providers[1]["provider_name"] == "microsoft"
        assert providers[1]["client_secret"] == ""
        assert providers[1]["created_at"] is None
        assert providers[1]["updated_at"] is None

    async def test_db_error_is_reraised(self, service, db):
        db.execute.side_effect = RuntimeError("db down")

        with pytest.raises(RuntimeError, match="db down"):
            await service.list_providers(TENANT_ID)


class TestGetProvider:
    async def test_missing_provider_returns_none(self, service):
        assert await service.get_provider(TENANT_ID, "google") is None

    async def test_secret_masked_by_default(self, service, db):
        provider = _provider()
        db.execute.return_value = _result(one=provider)

        with patch(f"{MODULE}.decrypt_value") as decrypt:
            found = await service.get_provider(TENANT_ID, "google")

        decrypt.assert_not_called()
        assert found["client_secret"] == "************cret"
        assert found["id"] == str(provider.id)
        assert found["created_at"] == CREATED.isoformat()

    async def test_secret_decrypted_on_request(self, service, db):
        db.execute.return_value = _result(one=_provider(created_at=None, updated_at=None))

        with patch(f"{MODULE}.decrypt_value", return_value="plain-secret") as decrypt:
            found = await service.get_provider(TENANT_ID, "google", decrypt_secret=True)

        decrypt.assert_called_once_with("encrypted-secret")
        assert found["client_secret"] == "plain-secret"
        assert found["created_at"] is None
        assert found["updated_at"] is None

    async def test_decrypt_failure_yields_no_secret(self, service, db):
        db.execute.return_value = _result(one=_provider())

        with patch(f"{MODULE}.decrypt_value", side_effect=ValueError("bad token")):
            found = await service.get_provider(TENANT_ID, "google", decrypt_secret=True)

        assert found["client_secret"] is None

    async def test_decrypt_requested_without_stored_secret(self, service, db):
        db.execute.return_value = _result(one=_provider(client_secret=None))

        with patch(f"{MODULE}.decrypt_value") as decrypt:
            found = await service.get_provider(TENANT_ID, "google", decrypt_secret=True)

        decrypt.assert_not_called()
        assert found["client_secret"] == ""

    async def test_db_error_is_reraised(self, service, db):
        db.execute.side_effect = RuntimeError("db down")

        with pytest.raises(RuntimeError, match="db down"):
            await service.get_provider(TENANT_ID, "google")


class TestCreateProvider:
    async def test_unsupported_provider_rejected_before_db(self, service, db):
        with pytest.raises(ValueError, match="Unsupported provider: github"):
            await service.create_provider(TENANT_ID, "github", "cid", "secret", "https://x/cb")

        db.execute.assert_not_awaited()

    async def test_duplicate_provider_rejected_without_rollback(self, service, db):
        db.execute.return_value = _result(one=_provider())

        with pytest.raises(ValueError, match="already exists"):
            await service.create_provider(TENANT_ID, "google", "cid", "secret", "https://x/cb")

        db.add.assert_not_called()
        db.rollback.assert_not_awaited()

    async def test_creates_provider_with_encrypted_secret(self, service, db):
        with patch(f"{MODULE}.encrypt_value", return_value="ENCRYPTEDVALUE") as encrypt:
            created = await service.create_provider(
                TENANT_ID, "google", "cid", "secret", "https://x/cb", config={"a": 1}, enabled="false"
            )

        encrypt.assert_called_once_with("secret")
        stored = db.add.call_args.args[0]
        assert isinstance(stored, SocialAuthProvider)
        assert stored.tenant_id == TENANT_ID
        assert stored.client_secret == "ENCRYPTEDVALUE"
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(stored)
        assert created["provider_name"] == "google"
        assert created["client_id"] == "cid"
        assert created["client_secret"] == "**********ALUE"
        assert created["redirect_uri"] == "https://x/cb"
        assert created["config"] == {"a": 1}
        assert created["enabled"] == "false"

    async def test_commit_failure_rolls_back(self, service, db):
        db.commit.side_effect = RuntimeError("commit failed")

        with patch(f"{MODULE}.encrypt_value", return_value="enc"), pytest.raises(RuntimeError, match="commit failed"):
            await service.create_provider(TENANT_ID, "apple", "cid", "secret", "https://x/cb")

        db.rollback.assert_awaited_once()


class TestUpdateProvider:
    async def test_missing_provider_raises(self, service, db):
        with pytest.raises(ValueError, match="Provider google not found"):
            await service.update_provider(TENANT_ID, "google", client_id="new")

        db.commit.assert_not_awaited()
        db.rollback.assert_not_awaited()

    async def test_updates_all_given_fields(self, service, db):
        provider = _provider()
        db.execute.return_value = _result(one=provider)

        with patch(f"{MODULE}.encrypt_value", return_value="NEWENCRYPTED") as encrypt:
            updated = await service.update_provider(
                TENANT_ID,
                "google",
                client_id="new-id",
                client_secret="new-secret",
                redirect_uri="https://new/cb",
                config={"b": 2},
                enabled="false",
            )

        encrypt.assert_called_once_with("new-secret")
        assert provider.client_id == "new-id"
        assert provider.client_secret == "NEWENCRYPTED"
        assert provider.redirect_uri == "https://new/cb"
        assert provider.config == {"b": 2}
        assert provider.enabled == "false"
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(provider)
        assert updated["client_id"] == "new-id"
        assert updated["client_secret"] == "********PTED"
        assert updated["updated_at"] == CREATED.isoformat()

    async def test_omitted_fields_are_left_untouched(self, service, db):
        provider = _provider(created_at=None, updated_at=None)
        db.execute.return_value = _result(one=provider)

        with patch(f"{MODULE}.encrypt_value") as encrypt:
            updated = await service.update_provider(TENANT_ID, "google")

        encrypt.assert_not_called()
        assert provider.client_id == "client-id"
        assert provider.client_secret == "encrypted-secret"
        assert updated["enabled"] == "true"
        assert updated["created_at"] is None
        assert updated["updated_at"] is None

    async def test_commit_failure_rolls_back(self, service, db):
        db.execute.return_value = _result(one=_provider())
        db.commit.side_effect = RuntimeError("commit failed")

        with pytest.raises(RuntimeError, match="commit failed"):
            await service.update_provider(TENANT_ID, "google", enabled="false")

        db.rollback.assert_awaited_once()


class TestDeleteProvider:
    async def test_missing_provider_returns_false(self, service, db):
        assert await service.delete_provider(TENANT_ID, "google") is False
        db.delete.assert_not_awaited()

    async def test_deletes_and_commits(self, service, db):
        provider = _provider()
        db.execute.return_value = _result(one=provider)

        assert await service.delete_provider(TENANT_ID, "google") is True

        db.delete.assert_awaited_once_with(provider)
        db.commit.assert_awaited_once()

    async def test_delete_failure_rolls_back(self, service, db):
        db.execute.return_value = _result(one=_provider())
        db.delete.side_effect = RuntimeError("fk violation")

        with pytest.raises(RuntimeError, match="fk violation"):
            await service.delete_provider(TENANT_ID, "google")

        db.rollback.assert_awaited_once()


class TestTestProvider:
    @staticmethod
    def _config(**overrides):
        config = {"enabled": "true", "client_id": "cid", "client_secret": "secret", "redirect_uri": "https://x/cb"}
        config.update(overrides)
        return config

    async def test_missing_provider(self, service):
        service.get_provider = AsyncMock(return_value=None)

        result = await service.test_provider(TENANT_ID, "google")

        assert result == {"success": False, "message": "Provider google not found"}
        service.get_provider.assert_awaited_once_with(TENANT_ID, "google", decrypt_secret=True)

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"enabled": "false"}, "Provider google is disabled"),
            ({"client_id": ""}, "Client ID is missing"),
            ({"client_secret": None}, "Client Secret is missing"),
            ({"redirect_uri": ""}, "Redirect URI is missing"),
        ],
    )
    async def test_incomplete_configuration(self, service, overrides, message):
        service.get_provider = AsyncMock(return_value=self._config(**overrides))

        assert await service.test_provider(TENANT_ID, "google") == {"success": False, "message": message}

    async def test_valid_configuration(self, service):
        service.get_provider = AsyncMock(return_value=self._config())

        result = await service.test_provider(TENANT_ID, "google")

        assert result == {"success": True, "message": "Provider google configuration is valid"}

    async def test_lookup_error_reported_as_failure(self, service):
        service.get_provider = AsyncMock(side_effect=RuntimeError("db down"))

        result = await service.test_provider(TENANT_ID, "google")

        assert result == {"success": False, "message": "Error testing provider: db down"}
