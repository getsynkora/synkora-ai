"""Integration OAuth: browser-bound state and GitLab SSRF guard."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from starlette.responses import Response

from src.controllers.oauth import base


def _request(cookie=None):
    return SimpleNamespace(cookies={base.OAUTH_BINDING_COOKIE: cookie} if cookie else {})


def test_binding_roundtrip_and_cookie_attributes():
    nonce, binding = base.oauth_browser_binding(_request())
    response = Response()
    base.set_oauth_binding_cookie(response, nonce)
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "path=/api/v1/oauth" in cookie

    base._verify_oauth_browser_binding(_request(nonce), {"browser_binding": binding})
    # The same browser keeps its nonce so parallel flows keep working
    assert base.oauth_browser_binding(_request(nonce)) == (nonce, binding)


@pytest.mark.parametrize("cookie,state", [(None, "x"), ("a" * 43, None), ("a" * 43, "deadbeef")])
def test_binding_mismatch_rejected(cookie, state):
    with pytest.raises(HTTPException) as exc:
        base._verify_oauth_browser_binding(_request(cookie), {"browser_binding": state} if state else {})
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_callback_dependency_checks_stored_state(monkeypatch):
    nonce, binding = base.oauth_browser_binding(_request())
    monkeypatch.setattr(base, "get_oauth_state", lambda state, delete=True: {"browser_binding": binding})

    await base.require_oauth_browser_binding(_request(nonce), "s")
    with pytest.raises(HTTPException):
        await base.require_oauth_browser_binding(_request("b" * 43), "s")

    monkeypatch.setattr(base, "get_oauth_state", lambda state, delete=True: None)
    await base.require_oauth_browser_binding(_request(), "unknown")  # endpoint reports invalid state


def test_every_callback_route_requires_binding():
    import importlib

    providers = "clickup gitlab hubspot github jira google salesforce intercom zendesk linkedin twitter zoom slack zoho"
    callbacks = []
    for name in providers.split():
        module = importlib.import_module(f"src.controllers.oauth.{name}")
        callbacks += [r for r in module.router.routes if getattr(r, "path", "").endswith("/callback")]

    assert len(callbacks) >= 16
    for route in callbacks:
        deps = [d.call for d in route.dependant.dependencies]
        assert base.require_oauth_browser_binding in deps, route.path


@pytest.mark.asyncio
async def test_gitlab_self_hosted_private_url_rejected(monkeypatch):
    from src.services.oauth.gitlab_oauth import GitLabOAuth

    checked = AsyncMock()
    monkeypatch.setattr("src.services.security.public_http.request_checked_url", checked)
    oauth = GitLabOAuth("id", "secret", "https://app/cb", base_url="http://169.254.169.254")
    with pytest.raises(ValueError, match="not allowed"):
        await oauth.get_user_info("token")
    checked.assert_not_awaited()


@pytest.mark.asyncio
async def test_gitlab_self_hosted_uses_pinned_client(monkeypatch):
    from src.services.oauth import gitlab_oauth

    monkeypatch.setattr("src.services.security.url_validator.validate_url", lambda url, **k: (True, None))
    response = MagicMock(json=lambda: {"id": 1})
    checked = AsyncMock(return_value=response)
    monkeypatch.setattr("src.services.security.public_http.request_checked_url", checked)
    oauth = gitlab_oauth.GitLabOAuth("id", "secret", "https://app/cb", base_url="https://git.example.com/")
    assert await oauth.get_user_info("token") == {"id": 1}
    assert checked.await_args.args == ("GET", "https://git.example.com/api/v4/user")


@pytest.mark.asyncio
async def test_gitlab_saas_never_follows_redirects(monkeypatch):
    from src.services.oauth import gitlab_oauth

    client = MagicMock()
    client.request = AsyncMock(return_value=MagicMock(json=lambda: {"access_token": "t"}))
    monkeypatch.setattr(gitlab_oauth, "get_httpx_client", AsyncMock(return_value=client))
    await gitlab_oauth.GitLabOAuth("id", "secret", "https://app/cb").get_access_token("code")
    assert client.request.await_args.kwargs["follow_redirects"] is False


def test_initiate_endpoint_injects_request_and_response():
    import inspect

    params = inspect.signature(base.initiate_oauth).parameters
    assert params["request"].annotation is base.Request and params["response"].annotation is base.Response
