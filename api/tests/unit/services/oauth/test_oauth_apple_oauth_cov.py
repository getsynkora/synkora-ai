"""Coverage tests for src/services/oauth/apple_oauth.py."""

import json
import time
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from src.services.oauth.apple_oauth import AppleOAuth

REDIRECT = "https://app.example.com/cb"
CLIENT_ID = "com.example.app"
ISSUER = "https://appleid.apple.com"


@pytest.fixture(scope="module")
def ec_private_pem():
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def other_rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def svc(ec_private_pem):
    return AppleOAuth(CLIENT_ID, "", REDIRECT, team_id="TEAM1", key_id="KEY1", private_key=ec_private_pem)


def _resp(status=200, json_data=None):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = {} if json_data is None else json_data
    return response


@pytest.fixture
def client(monkeypatch):
    mock = MagicMock()
    mock.get = AsyncMock(return_value=_resp())
    mock.post = AsyncMock(return_value=_resp())
    monkeypatch.setattr("src.services.oauth.apple_oauth.get_httpx_client", AsyncMock(return_value=mock))
    return mock


def _jwks(key, kid="kid1"):
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk["kid"] = kid
    return {"keys": [{"kid": "unrelated"}, jwk]}


def _id_token(key, kid="kid1", **overrides):
    claims = {
        "sub": "apple-user",
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "exp": int(time.time()) + 600,
        "email": "u@example.com",
        "email_verified": True,
    }
    claims.update(overrides)
    headers = {"kid": kid} if kid else None
    return jwt.encode(claims, key, algorithm="RS256", headers=headers)


class TestConstruction:
    def test_init(self, svc):
        assert (svc.client_id, svc.team_id, svc.key_id) == (CLIENT_ID, "TEAM1", "KEY1")

    async def test_from_database(self, monkeypatch):
        tenant_id = uuid4()
        get_provider = AsyncMock(return_value={"enabled": "true", "client_id": CLIENT_ID, "client_secret": "TEAM9"})
        monkeypatch.setattr("src.services.oauth.apple_oauth.SocialAuthProviderConfigService.get_provider", get_provider)
        monkeypatch.setenv("APPLE_OAUTH_REDIRECT_URI", "https://env/cb")
        db = MagicMock()
        svc = await AppleOAuth.from_database(db, str(tenant_id))
        assert (svc.client_id, svc.client_secret, svc.redirect_uri, svc.team_id) == (
            CLIENT_ID,
            "",
            "https://env/cb",
            "TEAM9",
        )
        get_provider.assert_awaited_once_with(db, tenant_id, "apple", decrypt_secret=True)

    @pytest.mark.parametrize(
        ("config", "message"),
        [
            (None, "is not configured"),
            ({"enabled": "false", "client_id": "c"}, "is not enabled"),
            ({"enabled": "true"}, "configuration is incomplete"),
        ],
    )
    async def test_from_database_invalid(self, monkeypatch, config, message):
        monkeypatch.setattr(
            "src.services.oauth.apple_oauth.SocialAuthProviderConfigService.get_provider",
            AsyncMock(return_value=config),
        )
        with pytest.raises(ValueError, match=f"Apple OAuth {message}"):
            await AppleOAuth.from_database(MagicMock(), uuid4())

    def test_from_env(self, monkeypatch):
        monkeypatch.setenv("APPLE_OAUTH_CLIENT_ID", CLIENT_ID)
        monkeypatch.setenv("APPLE_OAUTH_TEAM_ID", "T")
        monkeypatch.setenv("APPLE_OAUTH_KEY_ID", "K")
        monkeypatch.setenv("APPLE_OAUTH_PRIVATE_KEY", "PEM")
        monkeypatch.setenv("APPLE_OAUTH_REDIRECT_URI", REDIRECT)
        svc = AppleOAuth.from_env()
        assert (svc.client_id, svc.team_id, svc.key_id, svc.private_key, svc.redirect_uri) == (
            CLIENT_ID,
            "T",
            "K",
            "PEM",
            REDIRECT,
        )
        monkeypatch.delenv("APPLE_OAUTH_KEY_ID")
        with pytest.raises(ValueError, match="environment variables not configured"):
            AppleOAuth.from_env()


class TestClientSecretAndUrl:
    def test_generate_client_secret(self, svc):
        secret = svc._generate_client_secret()
        assert jwt.get_unverified_header(secret) == {"kid": "KEY1", "alg": "ES256", "typ": "JWT"}
        claims = jwt.decode(secret, options={"verify_signature": False})
        assert claims["iss"] == "TEAM1"
        assert claims["sub"] == CLIENT_ID
        assert claims["aud"] == ISSUER
        assert claims["exp"] - claims["iat"] == 86400 * 180

    def test_generate_client_secret_requires_key_material(self):
        with pytest.raises(ValueError, match="team_id, key_id, and private_key are required"):
            AppleOAuth(CLIENT_ID, "", REDIRECT)._generate_client_secret()

    def test_authorization_url(self, svc):
        url = svc.get_authorization_url(state="s")
        assert url.startswith("https://appleid.apple.com/auth/authorize?")
        assert "scope=name+email" in url
        assert "response_mode=form_post" in url
        assert "state=s" in url
        custom = svc.get_authorization_url(scopes=["email"])
        assert "scope=email" in custom
        assert "state=" not in custom


class TestTokens:
    async def test_get_access_token(self, svc, client):
        client.post.return_value = _resp(json_data={"access_token": "a", "id_token": "i"})
        assert await svc.get_access_token("code1") == {"access_token": "a", "id_token": "i"}
        data = client.post.await_args.kwargs["data"]
        assert data["code"] == "code1"
        assert data["grant_type"] == "authorization_code"
        assert jwt.get_unverified_header(data["client_secret"])["kid"] == "KEY1"

    async def test_get_access_token_error(self, svc, client):
        client.post.return_value = _resp(400, {"error": "invalid_grant"})
        with pytest.raises(ValueError, match="Failed to get access token: invalid_grant"):
            await svc.get_access_token("code1")

    async def test_refresh_token(self, svc, client):
        client.post.return_value = _resp(json_data={"access_token": "n"})
        assert await svc.refresh_token("r1") == {"access_token": "n"}
        assert client.post.await_args.kwargs["data"]["refresh_token"] == "r1"
        client.post.return_value = _resp(400, {"error": "invalid_grant", "error_description": "revoked"})
        with pytest.raises(ValueError, match="Failed to refresh token: revoked"):
            await svc.refresh_token("r1")

    async def test_revoke_token(self, svc, client):
        assert await svc.revoke_token("t") is True
        assert client.post.await_args.args[0] == AppleOAuth._REVOKE_URL
        client.post.return_value = _resp(400)
        assert await svc.revoke_token("t") is False

    async def test_revoke_token_without_key_material(self, client):
        assert await AppleOAuth(CLIENT_ID, "", REDIRECT).revoke_token("t") is False
        client.post.assert_not_awaited()


class TestGetUserInfo:
    async def test_public_keys_fetch_failure(self, svc, client):
        client.get.return_value = _resp(503)
        with pytest.raises(ValueError, match="Failed to fetch Apple public keys: HTTP 503"):
            await svc._get_apple_public_keys()

    async def test_success(self, svc, client, rsa_key):
        client.get.return_value = _resp(json_data=_jwks(rsa_key))
        assert await svc.get_user_info(_id_token(rsa_key)) == {
            "id": "apple-user",
            "email": "u@example.com",
            "email_verified": True,
            "name": None,
        }

    async def test_missing_kid(self, svc, client, rsa_key):
        client.get.return_value = _resp(json_data=_jwks(rsa_key))
        with pytest.raises(ValueError, match="Invalid ID token: Token missing 'kid' header"):
            await svc.get_user_info(_id_token(rsa_key, kid=None))

    async def test_unknown_kid(self, svc, client, rsa_key):
        client.get.return_value = _resp(json_data=_jwks(rsa_key))
        with pytest.raises(ValueError, match="Could not find public key with kid: other"):
            await svc.get_user_info(_id_token(rsa_key, kid="other"))

    async def test_expired(self, svc, client, rsa_key):
        client.get.return_value = _resp(json_data=_jwks(rsa_key))
        with pytest.raises(ValueError, match="ID token has expired"):
            await svc.get_user_info(_id_token(rsa_key, exp=int(time.time()) - 60))

    async def test_invalid_audience(self, svc, client, rsa_key):
        client.get.return_value = _resp(json_data=_jwks(rsa_key))
        with pytest.raises(ValueError, match="ID token has invalid audience"):
            await svc.get_user_info(_id_token(rsa_key, aud="someone-else"))

    async def test_invalid_issuer(self, svc, client, rsa_key):
        client.get.return_value = _resp(json_data=_jwks(rsa_key))
        with pytest.raises(ValueError, match="ID token has invalid issuer"):
            await svc.get_user_info(_id_token(rsa_key, iss="https://evil.example.com"))

    async def test_invalid_signature(self, svc, client, rsa_key, other_rsa_key):
        client.get.return_value = _resp(json_data=_jwks(rsa_key))
        with pytest.raises(ValueError, match="ID token signature verification failed"):
            await svc.get_user_info(_id_token(other_rsa_key))

    async def test_keys_endpoint_down(self, svc, client, rsa_key):
        client.get.return_value = _resp(500)
        with pytest.raises(ValueError, match="Invalid ID token: Failed to fetch Apple public keys"):
            await svc.get_user_info(_id_token(rsa_key))
