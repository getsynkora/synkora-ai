"""Unit tests for the SAML half of OktaSSOService (python3-saml auth object mocked)."""

from unittest.mock import MagicMock, patch

import pytest

from src.services.sso.okta_sso import OktaSSOService


@pytest.fixture
def auth():
    saml_auth = MagicMock()
    saml_auth.get_errors.return_value = []
    saml_auth.is_authenticated.return_value = True
    return saml_auth


@pytest.fixture
def service(auth):
    svc = OktaSSOService(domain="mycompany.okta.com", saml_settings={"sp": {}, "idp": {}})
    with patch.object(svc, "get_saml_auth", return_value=auth) as get_saml_auth:
        svc.get_saml_auth_mock = get_saml_auth
        yield svc


REQUEST = {"https": "on", "http_host": "app.example.com", "post_data": {"SAMLResponse": "encoded"}}


class TestSamlLogin:
    def test_login_url_comes_from_saml_auth(self, service, auth):
        auth.login.return_value = "https://mycompany.okta.com/app/sso/saml?SAMLRequest=abc"

        assert service.get_saml_login_url(REQUEST) == "https://mycompany.okta.com/app/sso/saml?SAMLRequest=abc"
        service.get_saml_auth_mock.assert_called_once_with(REQUEST)

    def test_logout_url_passes_name_id(self, service, auth):
        auth.logout.return_value = "https://mycompany.okta.com/slo"

        assert service.get_saml_logout_url(REQUEST, name_id="user@example.com") == "https://mycompany.okta.com/slo"
        auth.logout.assert_called_once_with(name_id="user@example.com")


class TestProcessSamlResponse:
    def test_returns_user_from_attributes(self, service, auth):
        attributes = {"email": ["ann@example.com"], "name": ["Ann Example"], "groups": ["eng"]}
        auth.get_attributes.return_value = attributes
        auth.get_nameid.return_value = "00u123"

        user = service.process_saml_response(REQUEST)

        auth.process_response.assert_called_once_with()
        assert user == {"id": "00u123", "email": "ann@example.com", "name": "Ann Example", "attributes": attributes}

    def test_falls_back_to_name_id_without_email_or_name(self, service, auth):
        auth.get_attributes.return_value = {}
        auth.get_nameid.return_value = "ann@example.com"

        user = service.process_saml_response(REQUEST)

        assert user == {"id": "ann@example.com", "email": "ann@example.com", "name": "", "attributes": {}}

    def test_saml_errors_raise_with_reason(self, service, auth):
        auth.get_errors.return_value = ["invalid_response"]
        auth.get_last_error_reason.return_value = "Signature validation failed"

        with pytest.raises(ValueError, match="SAML authentication failed: Signature validation failed"):
            service.process_saml_response(REQUEST)

        auth.get_attributes.assert_not_called()

    def test_unauthenticated_response_raises(self, service, auth):
        auth.is_authenticated.return_value = False

        with pytest.raises(ValueError, match="User not authenticated"):
            service.process_saml_response(REQUEST)

        auth.get_attributes.assert_not_called()


class TestProcessSamlLogoutResponse:
    def test_successful_logout(self, service, auth):
        assert service.process_saml_logout_response(REQUEST) is True
        auth.process_slo.assert_called_once_with()

    def test_logout_errors_return_false(self, service, auth):
        auth.get_errors.return_value = ["invalid_logout_response"]
        auth.get_last_error_reason.return_value = "bad status"

        assert service.process_saml_logout_response(REQUEST) is False

    def test_unusable_saml_settings_return_false(self, service):
        service.get_saml_auth_mock.side_effect = ValueError("Invalid dict settings")

        assert service.process_saml_logout_response(REQUEST) is False


class TestDomainValidation:
    @pytest.mark.parametrize("domain", ["https://mycompany.okta.com", "mycompany.okta.com/path", "localhost", "a..b"])
    def test_non_hostname_domains_are_rejected(self, domain):
        with pytest.raises(ValueError, match="Okta domain must be a DNS hostname"):
            OktaSSOService(domain=domain)

    def test_domain_is_lowercased(self):
        assert OktaSSOService(domain="MyCompany.Okta.com").domain == "mycompany.okta.com"
