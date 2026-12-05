"""Extra unit tests for the integration provider factories (payment dispatch)."""

import pytest

from src.services.integrations.providers import factory
from src.services.integrations.providers.brevo_provider import BrevoProvider


class _FakeStripe:
    def __init__(self, config):
        self.config = config


@pytest.fixture
def payment_available(monkeypatch):
    monkeypatch.setattr(factory, "BaseIntegrationProvider", object)
    monkeypatch.setattr(factory, "StripeProvider", _FakeStripe)


def test_payment_factory_unavailable_raises(monkeypatch):
    monkeypatch.setattr(factory, "BaseIntegrationProvider", None)
    monkeypatch.setattr(factory, "StripeProvider", None)
    with pytest.raises(ValueError, match="require BaseIntegrationProvider"):
        factory.PaymentProviderFactory.create("stripe", {})


def test_payment_factory_creates_stripe_case_insensitively(payment_available):
    provider = factory.PaymentProviderFactory.create("Stripe", {"a": 1})
    assert isinstance(provider, _FakeStripe)
    assert provider.config == {"a": 1}


def test_payment_factory_rejects_unknown_provider(payment_available):
    with pytest.raises(ValueError, match="Unsupported payment provider: paypal. Supported providers: stripe"):
        factory.PaymentProviderFactory.create("paypal", {})


def test_integration_factory_routes_payment_and_email(payment_available):
    assert isinstance(factory.IntegrationProviderFactory.create("PAYMENT", "stripe", {}), _FakeStripe)
    assert isinstance(factory.IntegrationProviderFactory.create("email", "brevo", {"api_key": "k"}), BrevoProvider)


def test_supported_lists():
    assert factory.PaymentProviderFactory.get_supported_providers() == ["stripe"]
    assert factory.EmailProviderFactory.get_supported_providers() == ["smtp", "sendgrid", "mailgun", "brevo"]
    assert factory.IntegrationProviderFactory.get_supported_types() == ["email", "payment"]
    assert factory.IntegrationProviderFactory.get_supported_providers("sms") == []
