"""Coverage tests for the aiohttp-based OAuth providers (Google Calendar, Google Drive, Zoom)."""

from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from src.services.oauth.google_calendar_oauth import GoogleCalendarOAuth
from src.services.oauth.google_drive_oauth import GoogleDriveOAuth
from src.services.oauth.zoom_oauth import ZoomOAuth

REDIRECT = "https://app.example.com/cb"


class _Ctx:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *exc):
        return False


def _resp(status=200, json_data=None, text=""):
    response = MagicMock()
    response.status = status
    response.json = AsyncMock(return_value={} if json_data is None else json_data)
    response.text = AsyncMock(return_value=text)
    return response


def _session(monkeypatch, module_name, response=None, error=None):
    session = MagicMock()
    for method in ("get", "post"):
        mock = MagicMock(side_effect=error) if error else MagicMock(return_value=_Ctx(response))
        setattr(session, method, mock)
    monkeypatch.setattr(f"src.services.oauth.{module_name}.get_aiohttp_session", AsyncMock(return_value=session))
    return session


GOOGLE_PROVIDERS = [
    (GoogleCalendarOAuth, "google_calendar_oauth", "Google Calendar"),
    (GoogleDriveOAuth, "google_drive_oauth", "Google Drive"),
]


@pytest.mark.parametrize(("cls", "module_name", "label"), GOOGLE_PROVIDERS)
class TestGoogleAiohttpProviders:
    def test_init_and_authorization_url(self, cls, module_name, label):
        svc = cls("cid", "secret", REDIRECT)
        assert svc.scopes == cls.SCOPES
        url = svc.get_authorization_url(state="st")
        assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        assert "client_id=cid" in url
        assert f"scope={' '.join(cls.SCOPES)}" in url
        assert "access_type=offline" in url
        assert url.endswith("state=st")
        assert "state=" not in svc.get_authorization_url()

    async def test_get_access_token_success(self, monkeypatch, cls, module_name, label):
        session = _session(monkeypatch, module_name, _resp(json_data={"access_token": "a"}))
        assert await cls("cid", "secret", REDIRECT).get_access_token("code1") == {"access_token": "a"}
        args, kwargs = session.post.call_args
        assert args[0] == "https://oauth2.googleapis.com/token"
        assert kwargs["data"]["code"] == "code1"
        assert kwargs["data"]["grant_type"] == "authorization_code"

    async def test_get_access_token_json_error(self, monkeypatch, cls, module_name, label):
        _session(monkeypatch, module_name, _resp(400, text='{"error": "invalid_grant", "error_description": "Bad"}'))
        with pytest.raises(ValueError, match=f"{label} OAuth error: Bad"):
            await cls("cid", "secret", REDIRECT).get_access_token("c")

    async def test_get_access_token_plain_text_error(self, monkeypatch, cls, module_name, label):
        _session(monkeypatch, module_name, _resp(500, text="upstream exploded"))
        with pytest.raises(ValueError, match=f"{label} OAuth error: upstream exploded"):
            await cls("cid", "secret", REDIRECT).get_access_token("c")

    async def test_refresh_token_keeps_original_refresh_token(self, monkeypatch, cls, module_name, label):
        _session(monkeypatch, module_name, _resp(json_data={"access_token": "n"}))
        result = await cls("cid", "secret", REDIRECT).refresh_token("r1")
        assert result == {"access_token": "n", "refresh_token": "r1"}

    async def test_refresh_token_uses_rotated_refresh_token(self, monkeypatch, cls, module_name, label):
        _session(monkeypatch, module_name, _resp(json_data={"access_token": "n", "refresh_token": "r2"}))
        assert (await cls("cid", "secret", REDIRECT).refresh_token("r1"))["refresh_token"] == "r2"

    async def test_refresh_token_failure(self, monkeypatch, cls, module_name, label):
        _session(monkeypatch, module_name, _resp(401, text="denied"))
        with pytest.raises(ValueError, match="Failed to refresh token: 401"):
            await cls("cid", "secret", REDIRECT).refresh_token("r1")

    async def test_revoke_token(self, monkeypatch, cls, module_name, label):
        svc = cls("cid", "secret", REDIRECT)
        session = _session(monkeypatch, module_name, _resp(200))
        assert await svc.revoke_token("tok") is True
        assert session.post.call_args.args[0] == "https://oauth2.googleapis.com/revoke"
        assert session.post.call_args.kwargs["data"] == {"token": "tok"}
        _session(monkeypatch, module_name, _resp(400, text="invalid"))
        assert await svc.revoke_token("tok") is False
        _session(monkeypatch, module_name, error=RuntimeError("net"))
        assert await svc.revoke_token("tok") is False

    async def test_get_user_info(self, monkeypatch, cls, module_name, label):
        svc = cls("cid", "secret", REDIRECT)
        session = _session(monkeypatch, module_name, _resp(json_data={"email": "e@x.io"}))
        assert await svc.get_user_info("tok") == {"email": "e@x.io"}
        assert session.get.call_args.kwargs["headers"] == {"Authorization": "Bearer tok"}
        _session(monkeypatch, module_name, _resp(403, text="forbidden"))
        with pytest.raises(ValueError, match="Failed to get user info: 403"):
            await svc.get_user_info("tok")


def test_google_calendar_custom_scopes():
    url = GoogleCalendarOAuth("cid", "secret", REDIRECT).get_authorization_url(scopes=["openid", "x"])
    assert "scope=openid x" in url


class TestZoom:
    def _svc(self):
        return ZoomOAuth("cid", "secret", REDIRECT)

    def test_authorization_url(self):
        assert self._svc().get_authorization_url("st") == (
            f"https://zoom.us/oauth/authorize?response_type=code&client_id=cid&redirect_uri={REDIRECT}&state=st"
        )

    async def test_exchange_code(self, monkeypatch):
        session = _session(monkeypatch, "zoom_oauth", _resp(json_data={"access_token": "a"}))
        assert await self._svc().exchange_code("c1") == {"access_token": "a"}
        args, kwargs = session.post.call_args
        assert args[0] == ZoomOAuth.TOKEN_URL
        assert kwargs["data"] == {"grant_type": "authorization_code", "code": "c1", "redirect_uri": REDIRECT}
        assert kwargs["auth"] == aiohttp.BasicAuth("cid", "secret")

    async def test_exchange_code_failure(self, monkeypatch):
        _session(monkeypatch, "zoom_oauth", _resp(400, text="bad"))
        with pytest.raises(Exception, match="Failed to exchange code for token: 400"):
            await self._svc().exchange_code("c1")

    async def test_get_user_info(self, monkeypatch):
        session = _session(monkeypatch, "zoom_oauth", _resp(json_data={"id": "z1"}))
        assert await self._svc().get_user_info("tok") == {"id": "z1"}
        assert session.get.call_args.kwargs["headers"] == {"Authorization": "Bearer tok"}
        _session(monkeypatch, "zoom_oauth", _resp(401, text="bad"))
        with pytest.raises(Exception, match="Failed to get user info: 401"):
            await self._svc().get_user_info("tok")

    async def test_refresh_access_token(self, monkeypatch):
        session = _session(monkeypatch, "zoom_oauth", _resp(json_data={"access_token": "n"}))
        assert await self._svc().refresh_access_token("r1") == {"access_token": "n"}
        assert session.post.call_args.kwargs["data"] == {"grant_type": "refresh_token", "refresh_token": "r1"}
        _session(monkeypatch, "zoom_oauth", _resp(500, text="bad"))
        with pytest.raises(Exception, match="Failed to refresh token: 500"):
            await self._svc().refresh_access_token("r1")
