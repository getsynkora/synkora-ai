"""Unit tests for DNSService (DNS verification and record helpers)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import dns.exception
import dns.resolver
import pytest

from src.services.domains.dns_service import DNSService

MODULE = "src.services.domains.dns_service"


@pytest.fixture
def service():
    with (
        patch(f"{MODULE}.dns.resolver.Resolver", return_value=MagicMock()),
        patch(f"{MODULE}.settings", SimpleNamespace(platform_domain="synkora.ai")),
    ):
        svc = DNSService(AsyncMock())
        svc.domain_service = MagicMock()
        svc.domain_service.get_domain = AsyncMock()
        yield svc


def _domain(**overrides):
    values = {
        "is_custom_domain": True,
        "domain": "example.com",
        "subdomain": "bot",
        "verification_token": "tok-123",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class TestInit:
    def test_resolver_timeouts_are_configured(self, service):
        assert service.resolver.timeout == 5
        assert service.resolver.lifetime == 10


class TestVerifyCustomDomain:
    async def test_domain_not_found(self, service):
        service.domain_service.get_domain.return_value = None
        assert await service.verify_custom_domain(uuid4(), uuid4()) == (False, "Domain not found")

    async def test_not_a_custom_domain(self, service):
        service.domain_service.get_domain.return_value = _domain(is_custom_domain=False)
        assert await service.verify_custom_domain(uuid4(), uuid4()) == (False, "Not a custom domain")

    async def test_custom_flag_without_domain_value(self, service):
        service.domain_service.get_domain.return_value = _domain(domain=None)
        assert await service.verify_custom_domain(uuid4(), uuid4()) == (False, "Not a custom domain")

    async def test_txt_failure_is_reported(self, service):
        service.domain_service.get_domain.return_value = _domain()
        service._verify_dns_txt_record = MagicMock(return_value=(False, "nope"))
        service._verify_cname_record = MagicMock()

        ok, error = await service.verify_custom_domain(uuid4(), uuid4())

        assert ok is False
        assert error == "TXT verification failed: nope"
        service._verify_dns_txt_record.assert_called_once_with("example.com", "tok-123")
        service._verify_cname_record.assert_not_called()

    async def test_cname_failure_is_reported(self, service):
        service.domain_service.get_domain.return_value = _domain()
        service._verify_dns_txt_record = MagicMock(return_value=(True, None))
        service._verify_cname_record = MagicMock(return_value=(False, "bad target"))

        ok, error = await service.verify_custom_domain(uuid4(), uuid4())

        assert ok is False
        assert error == "CNAME verification failed: bad target"
        service._verify_cname_record.assert_called_once_with("example.com", "bot.synkora.ai")

    async def test_success_without_subdomain_targets_platform_domain(self, service):
        service.domain_service.get_domain.return_value = _domain(subdomain=None)
        service._verify_dns_txt_record = MagicMock(return_value=(True, None))
        service._verify_cname_record = MagicMock(return_value=(True, None))

        assert await service.verify_custom_domain(uuid4(), uuid4()) == (True, None)
        service._verify_cname_record.assert_called_once_with("example.com", "synkora.ai")


class TestGetDnsRecords:
    def test_collects_records_and_ignores_errors(self, service):
        def resolve(_domain, record_type):
            if record_type == "A":
                return ["1.2.3.4", "5.6.7.8"]
            if record_type == "AAAA":
                raise dns.resolver.NXDOMAIN()
            if record_type == "CNAME":
                raise dns.resolver.NoAnswer()
            if record_type == "TXT":
                raise RuntimeError("boom")
            raise dns.exception.Timeout()

        service.resolver.resolve.side_effect = resolve

        records = service.get_dns_records("example.com")

        assert records == {"A": ["1.2.3.4", "5.6.7.8"], "AAAA": [], "CNAME": [], "TXT": [], "MX": []}
        assert service.resolver.resolve.call_count == 5


class TestGetRequiredDnsRecords:
    def test_defaults_to_settings_platform_domain(self, service):
        records = service.get_required_dns_records("example.com", "bot", "tok")

        assert [r["type"] for r in records] == ["TXT", "CNAME"]
        assert records[0]["name"] == "_synkora-verification.example.com"
        assert records[0]["value"] == "tok"
        assert records[1]["name"] == "example.com"
        assert records[1]["value"] == "bot.synkora.ai"

    def test_explicit_platform_domain_without_subdomain(self, service):
        records = service.get_required_dns_records("example.com", None, "tok", platform_domain="host.io")
        assert records[1]["value"] == "host.io"


class TestCheckDnsPropagation:
    def test_match_found(self, service):
        service.resolver.resolve.return_value = ["other.", "target.synkora.ai."]
        assert service.check_dns_propagation("example.com", "CNAME", "target.synkora.ai") == (
            True,
            "target.synkora.ai.",
        )

    def test_no_match_returns_current_values(self, service):
        service.resolver.resolve.return_value = ["aaa", "bbb"]
        assert service.check_dns_propagation("example.com", "A", "zzz") == (False, "aaa, bbb")

    @pytest.mark.parametrize(
        ("exc", "message"),
        [
            (dns.resolver.NXDOMAIN(), "Domain does not exist"),
            (dns.resolver.NoAnswer(), "No TXT records found"),
            (dns.exception.Timeout(), "DNS query timed out"),
            (RuntimeError("kaput"), "DNS error: kaput"),
        ],
    )
    def test_errors(self, service, exc, message):
        service.resolver.resolve.side_effect = exc
        assert service.check_dns_propagation("example.com", "TXT", "x") == (False, message)


class TestVerifyTxtRecord:
    def test_token_matches_after_stripping_quotes(self, service):
        service.resolver.resolve.return_value = ['"other"', '"tok-123"']
        assert service._verify_dns_txt_record("example.com", "tok-123") == (True, None)
        service.resolver.resolve.assert_called_once_with("_synkora-verification.example.com", "TXT")

    def test_token_mismatch(self, service):
        service.resolver.resolve.return_value = ['"other"']
        ok, error = service._verify_dns_txt_record("example.com", "tok-123")
        assert ok is False
        assert "token mismatch" in error
        assert "tok-123" in error

    @pytest.mark.parametrize(
        ("exc", "message"),
        [
            (dns.resolver.NXDOMAIN(), "TXT record not found at _synkora-verification.example.com"),
            (dns.resolver.NoAnswer(), "No TXT records found at _synkora-verification.example.com"),
            (dns.exception.Timeout(), "DNS query timed out. Please try again."),
            (RuntimeError("kaput"), "DNS verification error: kaput"),
        ],
    )
    def test_errors(self, service, exc, message):
        service.resolver.resolve.side_effect = exc
        assert service._verify_dns_txt_record("example.com", "tok") == (False, message)


class TestVerifyCnameRecord:
    def test_exact_match_ignores_trailing_dot(self, service):
        service.resolver.resolve.return_value = ["bot.synkora.ai."]
        assert service._verify_cname_record("example.com", "bot.synkora.ai") == (True, None)

    def test_suffix_match(self, service):
        service.resolver.resolve.return_value = ["edge.bot.synkora.ai."]
        assert service._verify_cname_record("example.com", "bot.synkora.ai.") == (True, None)

    def test_mismatch(self, service):
        service.resolver.resolve.return_value = ["elsewhere.net."]
        ok, error = service._verify_cname_record("example.com", "bot.synkora.ai")
        assert ok is False
        assert error == "CNAME record found but target mismatch. Expected: bot.synkora.ai"

    @pytest.mark.parametrize(
        ("exc", "message"),
        [
            (dns.resolver.NXDOMAIN(), "CNAME record not found for example.com"),
            (dns.resolver.NoAnswer(), "No CNAME records found for example.com"),
            (dns.exception.Timeout(), "DNS query timed out. Please try again."),
        ],
    )
    def test_errors(self, service, exc, message):
        service.resolver.resolve.side_effect = exc
        assert service._verify_cname_record("example.com", "t") == (False, message)

    def test_unexpected_error_returns_failure(self, service):
        service.resolver.resolve.side_effect = RuntimeError("kaput")
        ok, error = service._verify_cname_record("example.com", "t")
        assert ok is False
        assert error
