"""SAML sign-in: settings are built with the library's real API, and the ACS only accepts a
correctly signed answer to a sign-in that the same browser started.

Nothing here talks to an identity provider. The tests play the IdP themselves: they create a
key and certificate, publish them as IdP metadata, read the AuthnRequest out of the redirect
the service produces, and sign responses to it with python3-saml's own signing utility.
Signing and verifying need the real xmlsec binding; where it is not installed those tests are
skipped and say so, and the checks that need no cryptography still run.
"""

import base64
import importlib
import sys
import uuid
import zlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from lxml import etree

from src.services import saml_service as mod
from src.services.saml_service import SAMLService

pytestmark = pytest.mark.unit

IDP_ENTITY = "https://idp.example.com/metadata"
IDP_SSO_URL = "https://idp.example.com/sso"
SP_ENTITY = "https://sp.example.com/saml/metadata"
REDIS = "src.config.redis.get_redis_async"
FETCH = "src.services.security.public_http.fetch_public_url"
SAMLP = "urn:oasis:names:tc:SAML:2.0:protocol"


# ---------------------------------------------------------------------------
# Test identity provider
# ---------------------------------------------------------------------------


def _key_and_cert(common_name: str) -> tuple[str, str]:
    """A fresh RSA key and self-signed certificate, both PEM."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return key_pem, cert.public_bytes(serialization.Encoding.PEM).decode()


def _cert_body(cert_pem: str) -> str:
    return "".join(line for line in cert_pem.splitlines() if "CERTIFICATE" not in line)


def _idp_metadata(cert_pem: str | None, *, sso_binding: str = "HTTP-Redirect") -> str:
    key_descriptor = (
        '<md:KeyDescriptor use="signing"><ds:KeyInfo xmlns:ds="http://www.w3.org/2000/09/xmldsig#">'
        f"<ds:X509Data><ds:X509Certificate>{_cert_body(cert_pem)}</ds:X509Certificate></ds:X509Data>"
        "</ds:KeyInfo></md:KeyDescriptor>"
        if cert_pem
        else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" entityID="{IDP_ENTITY}">'
        '<md:IDPSSODescriptor protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">'
        f"{key_descriptor}"
        "<md:NameIDFormat>urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress</md:NameIDFormat>"
        f'<md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:{sso_binding}" '
        f'Location="{IDP_SSO_URL}"/>'
        "</md:IDPSSODescriptor></md:EntityDescriptor>"
    )


@pytest.fixture(scope="module")
def idp():
    key, cert = _key_and_cert("idp.example.com")
    return SimpleNamespace(key=key, cert=cert, metadata=_idp_metadata(cert))


@pytest.fixture(scope="module")
def other_idp():
    """Somebody else's key: a response signed with it must not be accepted."""
    key, cert = _key_and_cert("evil.example.com")
    return SimpleNamespace(key=key, cert=cert)


def _config(idp, **overrides):
    tenant_id = overrides.pop("tenant_id", None) or uuid.uuid4()
    values = {
        "tenant_id": tenant_id,
        "sp_entity_id": SP_ENTITY,
        "acs_url": f"https://sp.example.com/console/api/auth/saml/{tenant_id}/acs",
        "idp_metadata_xml": idp.metadata,
        "idp_metadata_url": None,
        "email_attribute": "email",
        "name_attribute": "displayName",
        "jit_provisioning": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _stamp(delta_minutes: int = 0) -> str:
    return (datetime.now(UTC) + timedelta(minutes=delta_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _assertion(
    config,
    *,
    request_id: str | None,
    assertion_id: str,
    email: str = "member@corp.com",
    audience: str | None = SP_ENTITY,
    recipient: str | None = None,
) -> str:
    in_response_to = f' InResponseTo="{request_id}"' if request_id else ""
    audience_xml = (
        f"<saml:AudienceRestriction><saml:Audience>{audience}</saml:Audience></saml:AudienceRestriction>"
        if audience
        else ""
    )
    return (
        f'<saml:Assertion xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="{assertion_id}" Version="2.0" '
        f'IssueInstant="{_stamp()}"><saml:Issuer>{IDP_ENTITY}</saml:Issuer>'
        '<saml:Subject><saml:NameID Format="urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress">'
        f"{email}</saml:NameID>"
        '<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
        f'<saml:SubjectConfirmationData NotOnOrAfter="{_stamp(5)}" Recipient="{recipient or config.acs_url}"'
        f"{in_response_to}/></saml:SubjectConfirmation></saml:Subject>"
        f'<saml:Conditions NotBefore="{_stamp(-5)}" NotOnOrAfter="{_stamp(5)}">{audience_xml}</saml:Conditions>'
        f'<saml:AuthnStatement AuthnInstant="{_stamp()}" SessionIndex="_s1"><saml:AuthnContext>'
        "<saml:AuthnContextClassRef>urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport"
        "</saml:AuthnContextClassRef></saml:AuthnContext></saml:AuthnStatement>"
        '<saml:AttributeStatement><saml:Attribute Name="email">'
        f"<saml:AttributeValue>{email}</saml:AttributeValue></saml:Attribute>"
        '<saml:Attribute Name="displayName"><saml:AttributeValue>Mem Ber</saml:AttributeValue></saml:Attribute>'
        "</saml:AttributeStatement></saml:Assertion>"
    )


def _sign(xml: str, signer) -> str:
    """Sign the root element of *xml* (enveloped signature) with python3-saml's utility."""
    from onelogin.saml2.utils import OneLogin_Saml2_Utils

    signed = OneLogin_Saml2_Utils.add_sign(xml, signer.key, signer.cert)
    return signed.decode() if isinstance(signed, bytes) else signed


def _response(
    config,
    *,
    request_id: str | None,
    signer=None,
    sign_message: bool = False,
    response_request_id: str | None = "same",
    destination: str | None = None,
    after_signing=lambda assertion: assertion,
    **assertion_kwargs,
) -> str:
    """Base64 SAMLResponse as the IdP would POST it. *signer* None leaves it unsigned."""
    assertion_kwargs.setdefault("assertion_id", f"_a{uuid.uuid4().hex}")
    assertion = _assertion(config, request_id=request_id, **assertion_kwargs)
    if signer is not None:
        assertion = _sign(assertion, signer)
    assertion = after_signing(assertion)

    outer_request_id = request_id if response_request_id == "same" else response_request_id
    in_response_to = f' InResponseTo="{outer_request_id}"' if outer_request_id else ""
    xml = (
        f'<samlp:Response xmlns:samlp="{SAMLP}" xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" '
        f'ID="_r{uuid.uuid4().hex}" Version="2.0" IssueInstant="{_stamp()}" '
        f'Destination="{destination or config.acs_url}"{in_response_to}>'
        f"<saml:Issuer>{IDP_ENTITY}</saml:Issuer>"
        '<samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>'
        f"{assertion}</samlp:Response>"
    )
    if signer is not None and sign_message:
        xml = _sign(xml, signer)
    return base64.b64encode(xml.encode()).decode()


def _authn_request_id(sso_url: str) -> str:
    """What the IdP reads: the ID of the AuthnRequest carried in the redirect."""
    query = parse_qs(urlparse(sso_url).query)
    xml = zlib.decompress(base64.b64decode(query["SAMLRequest"][0]), -15)
    root = etree.fromstring(xml)
    assert root.tag == f"{{{SAMLP}}}AuthnRequest"
    return root.get("ID")


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------


class FakeRedis:
    """Just enough of the async Redis client for single-use state and the replay cache."""

    def __init__(self):
        self.data: dict[str, object] = {}
        self.ttl: dict[str, int] = {}

    async def setex(self, key, seconds, value):
        self.data[key] = value
        self.ttl[key] = seconds

    async def getdel(self, key):
        return self.data.pop(key, None)

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key] = value
        self.ttl[key] = ex
        return True


@pytest.fixture(autouse=True)
def real_saml_library():
    """Other test packages replace python3-saml with mocks for the whole run; everything here
    must run against the real library, so load it for the duration of a test."""
    stubbed = {name: module for name, module in sys.modules.items() if name.split(".")[0] == "onelogin"}
    replaced = any(isinstance(module, MagicMock) for module in stubbed.values())
    if replaced:
        for name in stubbed:
            del sys.modules[name]
    try:
        auth_cls = importlib.import_module("onelogin.saml2.auth").OneLogin_Saml2_Auth
        settings_cls = importlib.import_module("onelogin.saml2.settings").OneLogin_Saml2_Settings
        with (
            patch.object(mod, "OneLogin_Saml2_Auth", auth_cls, create=True),
            patch.object(mod, "OneLogin_Saml2_Settings", settings_cls, create=True),
            patch.object(mod, "_SAML_AVAILABLE", True),
        ):
            yield
    finally:
        if replaced:
            for name in [n for n in sys.modules if n.split(".")[0] == "onelogin"]:
                del sys.modules[name]
            sys.modules.update(stubbed)


@pytest.fixture
def xmlsec_signing(idp):
    """Skip a test that needs real XML signatures when the xmlsec binding cannot make one."""
    try:
        _sign(_assertion(_config(idp), request_id="_probe", assertion_id="_probe"), idp)
    except Exception as exc:
        pytest.skip(f"xmlsec cannot sign in this environment ({type(exc).__name__}: {exc})")


@pytest.fixture
def redis():
    fake = FakeRedis()
    with patch(REDIS, return_value=fake):
        yield fake


def _db(config):
    result = MagicMock()
    result.scalar_one_or_none.return_value = config
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()
    return db


async def _start_login(config) -> tuple[str, str]:
    """The browser hits the login endpoint: returns (AuthnRequest ID the IdP sees, cookie value)."""
    sso_url, nonce = await SAMLService.initiate_sso(_db(config), config.tenant_id, relay_state="/dashboard")
    assert sso_url.startswith(IDP_SSO_URL + "?")
    return _authn_request_id(sso_url), nonce


async def _post_to_acs(config, saml_response: str, nonce: str | None):
    """The browser posts the IdP's response: returns the user info or the HTTPException."""
    try:
        return await SAMLService.process_response(_db(config), config.tenant_id, saml_response, login_nonce=nonce)
    except HTTPException as exc:
        return exc


def _refused(outcome, status_code: int) -> bool:
    return isinstance(outcome, HTTPException) and outcome.status_code == status_code


# ---------------------------------------------------------------------------
# Settings: both configuration modes produce settings the library accepts
# ---------------------------------------------------------------------------


def test_pasted_metadata_xml_builds_settings_the_library_accepts(idp):
    from onelogin.saml2.settings import OneLogin_Saml2_Settings

    config = _config(idp)
    settings = SAMLService.get_settings(config)

    assert settings["idp"]["entityId"] == IDP_ENTITY
    assert settings["idp"]["singleSignOnService"]["url"] == IDP_SSO_URL
    assert settings["idp"]["x509cert"] == _cert_body(idp.cert)
    # Strict validation stays on: signature required, strict mode checks audience/destination
    assert settings["strict"] is True
    assert settings["security"]["wantAssertionsSigned"] is True
    assert "remote" not in settings

    loaded = OneLogin_Saml2_Settings(settings)  # raises on settings the library rejects
    assert loaded.is_strict()
    assert loaded.get_idp_data()["entityId"] == IDP_ENTITY


async def test_metadata_url_is_fetched_through_the_guarded_helper_and_cached(idp, redis):
    from onelogin.saml2.settings import OneLogin_Saml2_Settings

    config = _config(idp, idp_metadata_xml=None, idp_metadata_url="https://idp.example.com/metadata.xml")
    fetched = httpx.Response(200, content=idp.metadata.encode())

    with (
        patch(FETCH, AsyncMock(return_value=fetched)) as fetch,
        patch("onelogin.saml2.idp_metadata_parser.OneLogin_Saml2_IdPMetadataParser.parse_remote") as parse_remote,
        patch("onelogin.saml2.idp_metadata_parser.OneLogin_Saml2_IdPMetadataParser.get_metadata") as get_metadata,
    ):
        settings = await SAMLService.load_settings(config)
        again = await SAMLService.load_settings(config)

    assert settings["idp"]["x509cert"] == _cert_body(idp.cert)
    assert again["idp"] == settings["idp"]
    assert OneLogin_Saml2_Settings(settings).get_idp_data()["entityId"] == IDP_ENTITY  # accepted by the library
    # One guarded, HTTPS-only, size-bounded download; the second call is served from the cache
    fetch.assert_awaited_once()
    assert fetch.await_args.args == (config.idp_metadata_url,)
    assert fetch.await_args.kwargs["https_only"] is True
    assert fetch.await_args.kwargs["max_bytes"] <= 1024 * 1024
    # The library's own downloader (no address checks) is never used
    parse_remote.assert_not_called()
    get_metadata.assert_not_called()


@pytest.mark.parametrize(
    "url",
    ["https://127.0.0.1/metadata", "https://169.254.169.254/latest/meta-data", "http://idp.example.com/metadata"],
    ids=["loopback", "cloud-metadata", "plain-http"],
)
async def test_metadata_url_cannot_point_the_server_at_internal_addresses(idp, redis, url):
    config = _config(idp, idp_metadata_xml=None, idp_metadata_url=url)

    with pytest.raises(HTTPException) as exc:  # the real helper refuses before connecting
        await SAMLService.load_settings(config)
    assert exc.value.status_code == 502
    assert not redis.data


async def test_metadata_url_that_does_not_serve_idp_metadata_is_refused_and_not_cached(idp, redis):
    config = _config(idp, idp_metadata_xml=None, idp_metadata_url="https://idp.example.com/metadata.xml")

    for response in (httpx.Response(404, content=b"nope"), httpx.Response(200, content=b"<html>login</html>")):
        with patch(FETCH, AsyncMock(return_value=response)), pytest.raises(HTTPException) as exc:
            await SAMLService.load_settings(config)
        assert exc.value.status_code == 502
    assert not redis.data


@pytest.mark.parametrize(
    "metadata",
    ["not xml at all", "<html/>", _idp_metadata(None), _idp_metadata("-----X-----\nMIIB\n", sso_binding="HTTP-POST")],
    ids=["garbage", "not-metadata", "no-signing-certificate", "no-redirect-sso"],
)
async def test_unusable_metadata_is_refused_when_the_config_is_saved(idp, metadata):
    config = _config(idp, idp_metadata_xml=metadata)

    with pytest.raises(HTTPException) as exc:
        SAMLService.get_settings(config)
    assert exc.value.status_code == 500

    with pytest.raises(HTTPException) as exc:
        await SAMLService.check_config(config)
    assert exc.value.status_code == 422


async def test_usable_config_passes_the_save_check(idp):
    await SAMLService.check_config(_config(idp))


# ---------------------------------------------------------------------------
# The sign-in request is remembered for the browser that started it
# ---------------------------------------------------------------------------


async def test_login_stores_the_authn_request_id_under_a_browser_nonce(idp, redis):
    config = _config(idp)

    request_id, nonce = await _start_login(config)

    assert request_id and len(nonce) >= 32
    assert len(redis.data) == 1
    key, stored = next(iter(redis.data.items()))
    assert nonce not in key  # only a hash of the cookie value is kept server-side
    assert request_id in stored and str(config.tenant_id) in stored
    assert 0 < redis.ttl[key] <= 600


async def test_login_fails_closed_without_redis(idp):
    config = _config(idp)
    with patch(REDIS, return_value=None), pytest.raises(HTTPException) as exc:
        await SAMLService.initiate_sso(_db(config), config.tenant_id)
    assert exc.value.status_code == 503


# ---------------------------------------------------------------------------
# ACS: refusals that need no cryptography
# ---------------------------------------------------------------------------


async def test_response_in_a_browser_without_the_login_cookie_is_refused(idp, redis):
    """Login CSRF: the attacker's response arrives in a browser that never started a sign-in."""
    config = _config(idp)
    request_id, _attacker_nonce = await _start_login(config)
    response = _response(config, request_id=request_id)

    with patch.object(mod, "OneLogin_Saml2_Auth") as auth_cls:
        for cookie in (None, "", "guessed-value"):
            assert _refused(await _post_to_acs(config, response, cookie), 400)
    auth_cls.assert_not_called()  # refused before the response is even parsed
    assert len(redis.data) == 1  # and the real browser's pending sign-in is untouched


async def test_login_cookie_of_another_tenant_is_refused_and_spent(idp, redis):
    config, other = _config(idp), _config(idp)
    request_id, nonce = await _start_login(other)

    assert _refused(await _post_to_acs(config, _response(config, request_id=request_id), nonce), 400)
    assert not redis.data


async def test_acs_fails_closed_without_redis(idp):
    config = _config(idp)
    with patch(REDIS, return_value=None):
        assert _refused(await _post_to_acs(config, _response(config, request_id="_x"), "nonce"), 503)


async def test_unsigned_response_is_refused(idp, redis):
    config = _config(idp)
    request_id, nonce = await _start_login(config)

    outcome = await _post_to_acs(config, _response(config, request_id=request_id), nonce)

    assert _refused(outcome, 401)
    assert not redis.data  # the pending sign-in is spent either way


# ---------------------------------------------------------------------------
# ACS: real signatures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sign_message", [False, True], ids=["assertion-signed", "assertion-and-response-signed"])
async def test_signed_response_to_this_browsers_request_is_accepted(idp, redis, xmlsec_signing, sign_message):
    config = _config(idp)
    request_id, nonce = await _start_login(config)
    response = _response(config, request_id=request_id, signer=idp, sign_message=sign_message, email="Member@Corp.com")

    outcome = await _post_to_acs(config, response, nonce)

    assert not isinstance(outcome, HTTPException), getattr(outcome, "detail", None)
    assert outcome["email"] == "member@corp.com"
    assert outcome["name"] == "Mem Ber"


async def test_signed_response_is_accepted_with_metadata_from_a_url(idp, redis, xmlsec_signing):
    config = _config(idp, idp_metadata_xml=None, idp_metadata_url="https://idp.example.com/metadata.xml")
    with patch(FETCH, AsyncMock(return_value=httpx.Response(200, content=idp.metadata.encode()))):
        request_id, nonce = await _start_login(config)
        outcome = await _post_to_acs(config, _response(config, request_id=request_id, signer=idp), nonce)

    assert not isinstance(outcome, HTTPException), getattr(outcome, "detail", None)
    assert outcome["email"] == "member@corp.com"


async def test_response_signed_by_another_key_is_refused(idp, other_idp, redis, xmlsec_signing):
    config = _config(idp)
    request_id, nonce = await _start_login(config)

    outcome = await _post_to_acs(config, _response(config, request_id=request_id, signer=other_idp), nonce)

    assert _refused(outcome, 401)


async def test_assertion_changed_after_signing_is_refused(idp, redis, xmlsec_signing):
    config = _config(idp)
    request_id, nonce = await _start_login(config)
    response = _response(
        config,
        request_id=request_id,
        signer=idp,
        after_signing=lambda assertion: assertion.replace("member@corp.com", "owner@corp.com"),
    )

    assert _refused(await _post_to_acs(config, response, nonce), 401)


@pytest.mark.parametrize("audience", ["https://other-sp.example.com/metadata", None], ids=["wrong", "absent"])
async def test_wrong_or_missing_audience_is_refused(idp, redis, xmlsec_signing, audience):
    config = _config(idp)
    request_id, nonce = await _start_login(config)

    outcome = await _post_to_acs(config, _response(config, request_id=request_id, signer=idp, audience=audience), nonce)

    assert _refused(outcome, 401)


@pytest.mark.parametrize(
    "overrides",
    [
        {"destination": "https://other-sp.example.com/acs"},
        {"recipient": "https://other-sp.example.com/acs"},
    ],
    ids=["destination", "recipient"],
)
async def test_response_addressed_to_another_endpoint_is_refused(idp, redis, xmlsec_signing, overrides):
    config = _config(idp)
    request_id, nonce = await _start_login(config)

    outcome = await _post_to_acs(config, _response(config, request_id=request_id, signer=idp, **overrides), nonce)

    assert _refused(outcome, 401)


async def test_response_to_someone_elses_request_is_refused(idp, redis, xmlsec_signing):
    """Login CSRF with a cookie present: the victim's browser has its own pending sign-in, and
    the attacker submits a response that the IdP issued for the attacker's request."""
    config = _config(idp)
    attacker_request, _attacker_nonce = await _start_login(config)
    victim_request, victim_nonce = await _start_login(config)
    assert attacker_request != victim_request

    outcome = await _post_to_acs(config, _response(config, request_id=attacker_request, signer=idp), victim_nonce)
    assert _refused(outcome, 401)

    # Rewriting the unsigned outer Response to name the victim's request does not help: the
    # signed assertion still says which request it answers.
    victim_request, victim_nonce = await _start_login(config)
    forged = _response(config, request_id=attacker_request, signer=idp, response_request_id=victim_request)
    assert _refused(await _post_to_acs(config, forged, victim_nonce), 401)


async def test_response_that_names_no_request_is_refused(idp, redis, xmlsec_signing):
    """IdP-initiated sign-in: a valid assertion that answers no request."""
    config = _config(idp)

    _request_id, nonce = await _start_login(config)
    assert _refused(await _post_to_acs(config, _response(config, request_id=None, signer=idp), nonce), 401)

    # Named on the outer Response only, where it is not covered by the assertion's signature
    request_id, nonce = await _start_login(config)
    half_bound = _response(config, request_id=None, signer=idp, response_request_id=request_id)
    assert _refused(await _post_to_acs(config, half_bound, nonce), 401)


async def test_accepted_response_cannot_be_used_again(idp, redis, xmlsec_signing):
    config = _config(idp)
    request_id, nonce = await _start_login(config)
    response = _response(config, request_id=request_id, signer=idp)
    pending = dict(redis.data)

    assert not isinstance(await _post_to_acs(config, response, nonce), HTTPException)

    # Same browser, same cookie: the pending sign-in was consumed
    assert _refused(await _post_to_acs(config, response, nonce), 400)

    # Even if the pending sign-in were still there, the assertion itself is remembered
    redis.data.update(pending)
    outcome = await _post_to_acs(config, response, nonce)
    assert _refused(outcome, 401) and "already been used" in outcome.detail


# ---------------------------------------------------------------------------
# Endpoints: the cookie the browser gets, and the whole round trip over HTTP
# ---------------------------------------------------------------------------


def _client(config) -> TestClient:
    from src.controllers.console import saml_sso
    from src.core.database import get_async_db

    app = FastAPI()
    app.include_router(saml_sso.saml_router)
    app.dependency_overrides[get_async_db] = lambda: _db(config)
    return TestClient(app, base_url="https://sp.example.com", follow_redirects=False)


def test_login_sets_a_cookie_that_survives_the_idps_cross_site_post(idp, redis):
    config = _config(idp)

    response = _client(config).get(f"/console/api/auth/saml/{config.tenant_id}/login")

    assert response.status_code == 302 and response.headers["location"].startswith(IDP_SSO_URL)
    cookie = response.headers["set-cookie"]
    attributes = {part.strip().lower() for part in cookie.split(";")}
    assert cookie.startswith("saml_login_nonce=")
    # SameSite=Lax/Strict cookies are not sent with the IdP's POST; None requires Secure
    assert {"samesite=none", "secure", "httponly"} <= attributes
    assert f"path=/console/api/auth/saml/{config.tenant_id}/acs" in attributes
    assert "max-age=600" in attributes
    # The request ID itself never reaches the browser's cookie jar
    assert _authn_request_id(response.headers["location"]) not in cookie


def test_acs_endpoint_refuses_a_post_from_a_browser_that_did_not_start_the_sign_in(idp, redis):
    from src.controllers.console import saml_sso

    config = _config(idp)
    acs = f"/console/api/auth/saml/{config.tenant_id}/acs"
    started = _client(config).get(f"/console/api/auth/saml/{config.tenant_id}/login")
    request_id = _authn_request_id(started.headers["location"])

    with patch.object(saml_sso.SessionService, "create_session", AsyncMock()) as create_session:
        victim = _client(config)  # a different browser: no cookie
        response = victim.post(acs, data={"SAMLResponse": _response(config, request_id=request_id)})

    assert response.status_code == 400
    assert "set-cookie" not in response.headers
    create_session.assert_not_awaited()


def test_full_sign_in_over_http_opens_a_session_only_in_the_browser_that_started_it(idp, redis, xmlsec_signing):
    from src.controllers.console import saml_sso

    config = _config(idp)
    login = f"/console/api/auth/saml/{config.tenant_id}/login"
    acs = f"/console/api/auth/saml/{config.tenant_id}/acs"
    account = SimpleNamespace(id=uuid.uuid4())
    session = {"access_token": "ACCESS.JWT", "refresh_token": "REFRESH.JWT"}

    with (
        patch.object(saml_sso.SAMLService, "get_or_create_account", AsyncMock(return_value=account)) as resolve,
        patch("src.services.auth_service.enforce_login_policies", AsyncMock()),
        patch.object(saml_sso.SessionService, "create_session", AsyncMock(return_value=session)) as create_session,
    ):
        browser = _client(config)
        started = browser.get(login)
        saml_response = _response(config, request_id=_authn_request_id(started.headers["location"]), signer=idp)

        # The same response submitted by another browser first: refused, no session
        refused = _client(config).post(acs, data={"SAMLResponse": saml_response, "RelayState": "/agents"})
        assert refused.status_code == 400
        create_session.assert_not_awaited()

        # The browser that started the sign-in sends its cookie along with the IdP's POST
        accepted = browser.post(acs, data={"SAMLResponse": saml_response, "RelayState": "/agents"})

    assert accepted.status_code == 302, accepted.text
    assert accepted.headers["location"].endswith("/agents")
    assert "ACCESS.JWT" not in accepted.headers["location"]
    assert resolve.await_args.kwargs["email"] == "member@corp.com"
    assert create_session.await_args.kwargs["sso_tenant_id"] == config.tenant_id
    cookies = accepted.headers.get_list("set-cookie")
    assert any(c.startswith("refresh_token=REFRESH.JWT") and "HttpOnly" in c for c in cookies)
    # the login cookie is cleared once used
    assert any(c.startswith('saml_login_nonce="";') and "Max-Age=0" in c for c in cookies)


async def test_config_with_another_acs_address_is_not_saved(idp):
    from src.controllers.console import saml_sso

    tenant_id = uuid.uuid4()
    db = _db(None)
    for acs_url in (
        "https://sp.example.com/acs",
        f"https://sp.example.com/console/api/auth/saml/{uuid.uuid4()}/acs",
        f"javascript://sp.example.com/console/api/auth/saml/{tenant_id}/acs",
    ):
        data = saml_sso.SAMLConfigCreateRequest(idp_metadata_xml=idp.metadata, sp_entity_id=SP_ENTITY, acs_url=acs_url)
        with pytest.raises(HTTPException) as exc:
            await saml_sso.upsert_saml_config(data, current_account=None, tenant_id=tenant_id, _=None, db=db)
        assert exc.value.status_code == 422
    db.commit.assert_not_awaited()


async def test_config_with_unusable_metadata_is_not_saved_and_a_usable_one_is(idp):
    from src.controllers.console import saml_sso

    tenant_id = uuid.uuid4()
    acs_url = f"https://sp.example.com/console/api/auth/saml/{tenant_id}/acs"
    db = _db(None)
    db.add = MagicMock()
    db.refresh = AsyncMock()

    bad = saml_sso.SAMLConfigCreateRequest(idp_metadata_xml="<html/>", sp_entity_id=SP_ENTITY, acs_url=acs_url)
    with pytest.raises(HTTPException) as exc:
        await saml_sso.upsert_saml_config(bad, current_account=None, tenant_id=tenant_id, _=None, db=db)
    assert exc.value.status_code == 422
    db.commit.assert_not_awaited()

    good = saml_sso.SAMLConfigCreateRequest(idp_metadata_xml=idp.metadata, sp_entity_id=SP_ENTITY, acs_url=acs_url)
    with patch.object(saml_sso, "_serialize_config", lambda config: {"acs_url": config.acs_url}):
        saved = await saml_sso.upsert_saml_config(good, current_account=None, tenant_id=tenant_id, _=None, db=db)
    assert saved == {"acs_url": acs_url}
    db.commit.assert_awaited_once()
