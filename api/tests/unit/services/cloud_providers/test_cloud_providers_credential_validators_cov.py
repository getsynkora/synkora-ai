"""Additional credential validator tests: GCP service-account token exchange."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import src.services.cloud_providers.credential_validators as mod

SERVICE_ACCOUNT = {"client_email": "sa@p.iam.gserviceaccount.com", "private_key": "PEM"}


def _client(response):
    client = MagicMock()
    client.post = AsyncMock(return_value=response)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


def _resp(ok, json_data=None):
    resp = MagicMock(spec=httpx.Response)
    resp.is_success = ok
    resp.json.return_value = json_data or {}
    return resp


async def test_gcp_token_exchange_signs_service_account_jwt():
    client = _client(_resp(True, {"access_token": "ya29.token"}))
    with (
        patch.object(mod.pyjwt, "encode", return_value="signed.jwt") as encode,
        patch.object(mod.httpx, "AsyncClient", return_value=client),
        patch.object(mod.time, "time", return_value=1000.9),
    ):
        token = await mod._get_gcp_access_token(SERVICE_ACCOUNT, "scope-x")

    assert token == "ya29.token"
    claims, key = encode.call_args.args
    assert claims == {
        "iss": "sa@p.iam.gserviceaccount.com",
        "scope": "scope-x",
        "aud": "https://oauth2.googleapis.com/token",
        "iat": 1000,
        "exp": 4600,
    }
    assert key == "PEM"
    assert encode.call_args.kwargs == {"algorithm": "RS256"}
    client.post.assert_awaited_once_with(
        "https://oauth2.googleapis.com/token",
        data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": "signed.jwt"},
    )


async def test_gcp_token_exchange_rejected():
    client = _client(_resp(False))
    with (
        patch.object(mod.pyjwt, "encode", return_value="signed.jwt"),
        patch.object(mod.httpx, "AsyncClient", return_value=client),
        pytest.raises(ValueError, match="GCP credentials are invalid or expired"),
    ):
        await mod._get_gcp_access_token(SERVICE_ACCOUNT, "scope-x")
