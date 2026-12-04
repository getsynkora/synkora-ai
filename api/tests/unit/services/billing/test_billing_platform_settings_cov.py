"""Additional unit tests for PlatformSettingsService: process-local cache and Stripe key accessors."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.billing import platform_settings_service as mod
from src.services.billing.platform_settings_service import PlatformSettingsService


@pytest.fixture(autouse=True)
def clean_cache():
    mod.invalidate_platform_settings_cache()
    yield
    mod.invalidate_platform_settings_cache()


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    return session


def _settings(**overrides):
    values = {"stripe_secret_key": None, "stripe_publishable_key": None, "stripe_webhook_secret": None}
    values.update(overrides)
    return SimpleNamespace(**values)


class TestSettingsCache:
    async def test_second_read_is_served_from_cache(self, db):
        settings = _settings()
        db.execute.return_value.scalar_one_or_none.return_value = settings
        service = PlatformSettingsService(db)

        assert await service.get_settings() is settings
        assert await service.get_settings() is settings
        db.execute.assert_awaited_once()

    async def test_invalidation_forces_a_fresh_read(self, db):
        db.execute.return_value.scalar_one_or_none.return_value = _settings()
        service = PlatformSettingsService(db)

        await service.get_settings()
        mod.invalidate_platform_settings_cache()
        await service.get_settings()

        assert db.execute.await_count == 2


class TestStripeKeys:
    async def test_unset_keys_are_none(self, db):
        service = PlatformSettingsService(db)
        service.get_settings = AsyncMock(return_value=_settings())

        with patch.object(mod, "decrypt_value") as decrypt:
            assert await service.get_stripe_secret_key() is None
            assert await service.get_stripe_publishable_key() is None
            assert await service.get_stripe_webhook_secret() is None
        decrypt.assert_not_called()

    async def test_stored_keys_are_decrypted(self, db):
        service = PlatformSettingsService(db)
        service.get_settings = AsyncMock(
            return_value=_settings(
                stripe_secret_key="enc-sk", stripe_publishable_key="pk_live", stripe_webhook_secret="enc-wh"
            )
        )

        with patch.object(mod, "decrypt_value", side_effect=lambda value: value.removeprefix("enc-")):
            assert await service.get_stripe_secret_key() == "sk"
            assert await service.get_stripe_webhook_secret() == "wh"
        assert await service.get_stripe_publishable_key() == "pk_live"

    async def test_connection_test_reports_stripe_failure(self, db):
        service = PlatformSettingsService(db)
        service.is_stripe_configured = AsyncMock(return_value=True)
        service.get_stripe_secret_key = AsyncMock(return_value="sk_test")

        with (
            patch("stripe.api_key", None),
            patch("asyncio.to_thread", AsyncMock(side_effect=RuntimeError("invalid api key"))),
        ):
            result = await service.test_stripe_connection()

        assert result == {"success": False, "error": "invalid api key"}
