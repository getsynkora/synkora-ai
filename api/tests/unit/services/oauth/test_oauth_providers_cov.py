"""Coverage tests for the httpx-based OAuth provider handlers."""

import base64
import hashlib
import urllib.parse
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from src.services.oauth.clickup_oauth import ClickUpOAuth
from src.services.oauth.gitlab_oauth import GitLabOAuth
from src.services.oauth.gmail_oauth import GmailOAuth
from src.services.oauth.google_oauth import GoogleOAuth
from src.services.oauth.hubspot_oauth import HubSpotOAuth
from src.services.oauth.intercom_oauth import IntercomOAuth
from src.services.oauth.jira_oauth import JiraOAuth
from src.services.oauth.linkedin_oauth import LinkedInOAuth
from src.services.oauth.microsoft_oauth import MicrosoftOAuth
from src.services.oauth.salesforce_oauth import SalesforceOAuth
from src.services.oauth.slack_oauth import SlackOAuth
from src.services.oauth.telegram_auth import TelegramAuth
from src.services.oauth.twitter_oauth import TwitterOAuth
from src.services.oauth.zendesk_oauth import ZendeskOAuth
from src.services.oauth.zoho_crm_oauth import ZohoCRMOAuth

REDIRECT = "https://app.example.com/cb"


def _resp(status=200, json_data=None, text="", content=b"{}"):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = {} if json_data is None else json_data
    response.text = text
    response.content = content
    if status >= 400:
        response.raise_for_status.side_effect = httpx.HTTPStatusError("boom", request=MagicMock(), response=response)
    return response


def _client(monkeypatch, module_name):
    """Patch get_httpx_client in the given oauth module and return the mock client."""
    client = MagicMock()
    for method in ("get", "post", "delete", "request"):
        setattr(client, method, AsyncMock(return_value=_resp()))
    monkeypatch.setattr(f"src.services.oauth.{module_name}.get_httpx_client", AsyncMock(return_value=client))
    return client


def _query(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))


# --------------------------------------------------------------------------- ClickUp


class TestClickUp:
    def _svc(self):
        return ClickUpOAuth("cid", "secret", REDIRECT)

    def test_authorization_url(self):
        svc = self._svc()
        assert _query(svc.get_authorization_url()) == {"client_id": "cid", "redirect_uri": REDIRECT}
        assert _query(svc.get_authorization_url(state="s1"))["state"] == "s1"

    async def test_get_access_token_success(self, monkeypatch):
        client = _client(monkeypatch, "clickup_oauth")
        client.post.return_value = _resp(json_data={"access_token": "tok"})
        result = await self._svc().get_access_token("code1")
        assert result == {"access_token": "tok", "token_type": "Bearer"}
        assert client.post.await_args.kwargs["params"] == {
            "client_id": "cid",
            "client_secret": "secret",
            "code": "code1",
        }

    async def test_get_access_token_error_status(self, monkeypatch):
        client = _client(monkeypatch, "clickup_oauth")
        client.post.return_value = _resp(400, {"err": "bad code"})
        with pytest.raises(ValueError, match="bad code"):
            await self._svc().get_access_token("code1")

    async def test_get_access_token_missing_token(self, monkeypatch):
        client = _client(monkeypatch, "clickup_oauth")
        client.post.return_value = _resp(json_data={})
        with pytest.raises(ValueError, match="No access token"):
            await self._svc().get_access_token("code1")

    async def test_get_user_info_with_teams(self, monkeypatch):
        client = _client(monkeypatch, "clickup_oauth")
        client.get.side_effect = [
            _resp(json_data={"user": {"id": 7}}),
            _resp(json_data={"teams": [{"id": "t1"}]}),
        ]
        result = await self._svc().get_user_info("tok")
        assert result == {"id": 7, "teams": [{"id": "t1"}]}
        assert client.get.await_args_list[0].kwargs["headers"] == {"Authorization": "tok"}

    async def test_get_user_info_teams_failure(self, monkeypatch):
        client = _client(monkeypatch, "clickup_oauth")
        client.get.side_effect = [_resp(json_data={"user": {"id": 7}}), RuntimeError("down")]
        assert await self._svc().get_user_info("tok") == {"id": 7, "teams": []}

    async def test_get_user_info_teams_non_200(self, monkeypatch):
        client = _client(monkeypatch, "clickup_oauth")
        client.get.side_effect = [_resp(json_data={"user": {"id": 7}}), _resp(500)]
        assert await self._svc().get_user_info("tok") == {"id": 7}

    async def test_refresh_and_revoke_are_noops(self):
        svc = self._svc()
        assert await svc.refresh_token("r") == {"access_token": "r"}
        assert await svc.revoke_token("t") is True


# --------------------------------------------------------------------------- HubSpot


class TestHubSpot:
    def _svc(self):
        return HubSpotOAuth("cid", "secret", REDIRECT)

    def test_authorization_url(self):
        svc = self._svc()
        default = _query(svc.get_authorization_url())
        assert "crm.objects.tickets.read" in default["scope"]
        assert "state" not in default
        custom = _query(svc.get_authorization_url(state="st", scopes=["a", "b"]))
        assert custom["scope"] == "a b"
        assert custom["state"] == "st"

    async def test_get_access_token(self, monkeypatch):
        client = _client(monkeypatch, "hubspot_oauth")
        client.post.return_value = _resp(json_data={"access_token": "a", "refresh_token": "r"})
        assert await self._svc().get_access_token("c") == {"access_token": "a", "refresh_token": "r"}
        assert client.post.await_args.kwargs["data"]["grant_type"] == "authorization_code"

    async def test_get_access_token_error(self, monkeypatch):
        client = _client(monkeypatch, "hubspot_oauth")
        client.post.return_value = _resp(400, {"message": "expired code"})
        with pytest.raises(ValueError, match="expired code"):
            await self._svc().get_access_token("c")

    async def test_get_user_info(self, monkeypatch):
        client = _client(monkeypatch, "hubspot_oauth")
        client.get.return_value = _resp(json_data={"hub_id": 42, "user": "u@x.io", "hub_domain": "x.io"})
        assert await self._svc().get_user_info("tok") == {
            "id": "42",
            "email": "u@x.io",
            "name": "u@x.io",
            "hub_id": 42,
            "hub_domain": "x.io",
        }
        assert client.get.await_args.args[0].endswith("/access-tokens/tok")

    async def test_refresh_token(self, monkeypatch):
        client = _client(monkeypatch, "hubspot_oauth")
        client.post.return_value = _resp(json_data={"access_token": "new"})
        assert await self._svc().refresh_token("r") == {"access_token": "new"}
        client.post.return_value = _resp(400, {"message": "nope"})
        with pytest.raises(ValueError, match="nope"):
            await self._svc().refresh_token("r")

    async def test_revoke_token(self, monkeypatch):
        client = _client(monkeypatch, "hubspot_oauth")
        client.delete.return_value = _resp(204)
        assert await self._svc().revoke_token("t") is True
        client.delete.return_value = _resp(404)
        assert await self._svc().revoke_token("t") is False
        client.delete.side_effect = RuntimeError("net")
        assert await self._svc().revoke_token("t") is False


# --------------------------------------------------------------------------- Intercom


class TestIntercom:
    def _svc(self):
        return IntercomOAuth("cid", "secret", REDIRECT)

    def test_authorization_url(self):
        assert _query(self._svc().get_authorization_url(state="s")) == {
            "client_id": "cid",
            "redirect_uri": REDIRECT,
            "state": "s",
        }
        assert "state" not in _query(self._svc().get_authorization_url())

    async def test_get_access_token_normalises_token(self, monkeypatch):
        client = _client(monkeypatch, "intercom_oauth")
        client.post.return_value = _resp(json_data={"token": "abc"})
        result = await self._svc().get_access_token("c")
        assert result["access_token"] == "abc"
        assert client.post.await_args.kwargs["json"]["code"] == "c"

    async def test_get_access_token_error(self, monkeypatch):
        client = _client(monkeypatch, "intercom_oauth")
        client.post.return_value = _resp(401, {"error": "unauthorized"})
        with pytest.raises(ValueError, match="unauthorized"):
            await self._svc().get_access_token("c")

    async def test_get_user_info(self, monkeypatch):
        client = _client(monkeypatch, "intercom_oauth")
        client.get.return_value = _resp(json_data={"id": 5, "email": "a@b.c", "name": "A", "app": {"id_code": "xy"}})
        assert await self._svc().get_user_info("t") == {"id": "5", "email": "a@b.c", "name": "A", "app_id": "xy"}
        client.get.return_value = _resp(json_data={"id": 5, "app": None})
        assert (await self._svc().get_user_info("t"))["app_id"] == ""

    async def test_refresh_and_revoke(self):
        assert await self._svc().refresh_token("r") == {}
        assert await self._svc().revoke_token("t") is True


# --------------------------------------------------------------------------- Salesforce


class TestSalesforce:
    def test_authorization_url_production_and_sandbox(self):
        prod = SalesforceOAuth("cid", "secret", REDIRECT)
        url = prod.get_authorization_url(state="s")
        assert url.startswith("https://login.salesforce.com/services/oauth2/authorize?")
        assert _query(url)["scope"] == "api refresh_token offline_access"
        assert _query(url)["state"] == "s"
        sandbox = SalesforceOAuth("cid", "secret", REDIRECT, is_sandbox=True)
        url = sandbox.get_authorization_url(scopes=["api"])
        assert url.startswith("https://test.salesforce.com/")
        assert "state" not in _query(url)

    async def test_get_access_token(self, monkeypatch):
        client = _client(monkeypatch, "salesforce_oauth")
        client.post.return_value = _resp(json_data={"access_token": "a", "instance_url": "https://i"})
        svc = SalesforceOAuth("cid", "secret", REDIRECT)
        assert (await svc.get_access_token("c"))["instance_url"] == "https://i"
        client.post.return_value = _resp(400, {"error_description": "bad grant"})
        with pytest.raises(ValueError, match="bad grant"):
            await svc.get_access_token("c")

    async def test_get_user_info(self, monkeypatch):
        client = _client(monkeypatch, "salesforce_oauth")
        client.get.return_value = _resp(
            json_data={"user_id": "u1", "email": "e@x", "name": "N", "organization_id": "o1"}
        )
        svc = SalesforceOAuth("cid", "secret", REDIRECT)
        result = await svc.get_user_info("t", instance_url="https://inst.example.com/")
        assert result == {
            "id": "u1",
            "email": "e@x",
            "name": "N",
            "instance_url": "https://inst.example.com/",
            "organization_id": "o1",
        }
        assert client.get.await_args.args[0] == "https://inst.example.com/services/oauth2/userinfo"
        client.get.return_value = _resp(json_data={"sub": "s1", "display_name": "D"})
        fallback = await svc.get_user_info("t")
        assert (fallback["id"], fallback["name"], fallback["instance_url"]) == ("s1", "D", "")

    async def test_refresh_token(self, monkeypatch):
        client = _client(monkeypatch, "salesforce_oauth")
        svc = SalesforceOAuth("cid", "secret", REDIRECT)
        client.post.return_value = _resp(json_data={"access_token": "n"})
        assert await svc.refresh_token("r") == {"access_token": "n"}
        client.post.return_value = _resp(400, {})
        with pytest.raises(ValueError, match="Unknown error"):
            await svc.refresh_token("r")

    async def test_revoke_token(self, monkeypatch):
        client = _client(monkeypatch, "salesforce_oauth")
        svc = SalesforceOAuth("cid", "secret", REDIRECT)
        client.post.return_value = _resp(200)
        assert await svc.revoke_token("t") is True
        client.post.side_effect = RuntimeError("x")
        assert await svc.revoke_token("t") is False


# --------------------------------------------------------------------------- Zendesk


class TestZendesk:
    def _svc(self, subdomain=" acme/"):
        return ZendeskOAuth("cid", "secret", REDIRECT, subdomain)

    def test_authorization_url(self):
        url = self._svc().get_authorization_url(state="s")
        assert url.startswith("https://acme.zendesk.com/oauth/authorizations/new?")
        assert _query(url)["scope"] == "read write"
        assert _query(url)["state"] == "s"
        assert _query(self._svc().get_authorization_url(scopes=["read"]))["scope"] == "read"

    def test_authorization_url_requires_subdomain(self):
        with pytest.raises(ValueError, match="subdomain is required"):
            self._svc("").get_authorization_url()

    async def test_get_access_token(self, monkeypatch):
        client = _client(monkeypatch, "zendesk_oauth")
        client.post.return_value = _resp(json_data={"access_token": "a"})
        assert await self._svc().get_access_token("c") == {"access_token": "a"}
        assert client.post.await_args.args[0] == "https://acme.zendesk.com/oauth/tokens"
        client.post.return_value = _resp(400, {"error": "invalid_grant"})
        with pytest.raises(ValueError, match="invalid_grant"):
            await self._svc().get_access_token("c")

    async def test_get_user_info(self, monkeypatch):
        client = _client(monkeypatch, "zendesk_oauth")
        client.get.return_value = _resp(json_data={"user": {"id": 9, "email": "e", "name": "n"}})
        assert await self._svc().get_user_info("t") == {"id": "9", "email": "e", "name": "n", "subdomain": "acme"}

    async def test_refresh_and_revoke(self):
        assert await self._svc().refresh_token("r") == {}
        assert await self._svc().revoke_token("t") is True


# --------------------------------------------------------------------------- Zoho CRM


class TestZohoCRM:
    def test_data_center_validation(self):
        assert ZohoCRMOAuth("c", "s", REDIRECT, "eu").data_center == "eu"
        assert ZohoCRMOAuth("c", "s", REDIRECT, "evil.example").data_center == "com"

    def test_authorization_url(self):
        svc = ZohoCRMOAuth("c", "s", REDIRECT, "in")
        url = svc.get_authorization_url(state="st")
        assert url.startswith("https://accounts.zoho.in/oauth/v2/auth?")
        params = _query(url)
        assert params["scope"].startswith("ZohoCRM.modules.ALL,")
        assert params["state"] == "st"
        assert _query(svc.get_authorization_url(scopes=["a", "b"]))["scope"] == "a,b"

    async def test_get_access_token(self, monkeypatch):
        client = _client(monkeypatch, "zoho_crm_oauth")
        svc = ZohoCRMOAuth("c", "s", REDIRECT)
        client.post.return_value = _resp(json_data={"access_token": "a"})
        assert await svc.get_access_token("code") == {"access_token": "a"}
        # Zoho reports errors with HTTP 200
        client.post.return_value = _resp(json_data={"error": "invalid_code"})
        with pytest.raises(ValueError, match="invalid_code"):
            await svc.get_access_token("code")

    async def test_get_user_info(self, monkeypatch):
        client = _client(monkeypatch, "zoho_crm_oauth")
        client.get.return_value = _resp(json_data={"ZUID": "z1", "Email": "e", "First_Name": "A", "Last_Name": "B"})
        result = await ZohoCRMOAuth("c", "s", REDIRECT).get_user_info("t")
        assert result == {"id": "z1", "email": "e", "name": "A B", "data_center": "com"}
        assert client.get.await_args.kwargs["headers"]["Authorization"] == "Zoho-oauthtoken t"

    async def test_refresh_token(self, monkeypatch):
        client = _client(monkeypatch, "zoho_crm_oauth")
        svc = ZohoCRMOAuth("c", "s", REDIRECT)
        client.post.return_value = _resp(json_data={"access_token": "n"})
        assert await svc.refresh_token("r") == {"access_token": "n"}
        client.post.return_value = _resp(500, {})
        with pytest.raises(ValueError, match="Unknown error"):
            await svc.refresh_token("r")

    async def test_revoke_token(self, monkeypatch):
        client = _client(monkeypatch, "zoho_crm_oauth")
        svc = ZohoCRMOAuth("c", "s", REDIRECT)
        assert await svc.revoke_token("t") is True
        client.post.side_effect = RuntimeError("x")
        assert await svc.revoke_token("t") is False


# --------------------------------------------------------------------------- Jira


class TestJira:
    def _svc(self):
        return JiraOAuth("cid", "secret", REDIRECT)

    def test_authorization_url(self):
        params = _query(self._svc().get_authorization_url(state="s"))
        assert params["audience"] == "api.atlassian.com"
        assert "offline_access" in params["scope"]
        assert params["state"] == "s"
        assert _query(self._svc().get_authorization_url(scopes=["read:me"]))["scope"] == "read:me"

    async def test_get_access_token(self, monkeypatch):
        client = _client(monkeypatch, "jira_oauth")
        client.post.return_value = _resp(json_data={"access_token": "a"})
        assert await self._svc().get_access_token("c") == {"access_token": "a"}
        assert client.post.await_args.kwargs["json"]["grant_type"] == "authorization_code"
        client.post.return_value = _resp(400, {"error_description": "bad"})
        with pytest.raises(ValueError, match="Failed to get access token: bad"):
            await self._svc().get_access_token("c")

    async def test_get_user_info_with_resources(self, monkeypatch):
        client = _client(monkeypatch, "jira_oauth")
        resources = [{"id": "cloud1", "url": "https://x.atlassian.net", "name": "X"}]
        client.get.side_effect = [_resp(json_data={"account_id": "a1"}), _resp(json_data=resources)]
        result = await self._svc().get_user_info("t")
        assert result == {
            "account_id": "a1",
            "cloud_id": "cloud1",
            "cloud_url": "https://x.atlassian.net",
            "site_name": "X",
            "accessible_resources": resources,
        }

    async def test_get_user_info_without_resources(self, monkeypatch):
        client = _client(monkeypatch, "jira_oauth")
        client.get.side_effect = [_resp(json_data={"account_id": "a1"}), _resp(json_data=[])]
        assert await self._svc().get_user_info("t") == {"account_id": "a1"}

    async def test_refresh_token(self, monkeypatch):
        client = _client(monkeypatch, "jira_oauth")
        client.post.return_value = _resp(json_data={"access_token": "n"})
        assert await self._svc().refresh_token("r") == {"access_token": "n"}
        client.post.return_value = _resp(403, {"error": "denied"})
        with pytest.raises(ValueError, match="Failed to refresh token: denied"):
            await self._svc().refresh_token("r")

    async def test_revoke(self):
        assert await self._svc().revoke_token("t") is True


# --------------------------------------------------------------------------- Slack


class TestSlack:
    def test_init_from_env(self, monkeypatch):
        monkeypatch.setenv("SLACK_CLIENT_ID", "env-id")
        monkeypatch.setenv("SLACK_CLIENT_SECRET", "env-secret")
        monkeypatch.delenv("SLACK_REDIRECT_URI", raising=False)
        svc = SlackOAuth()
        assert (svc.client_id, svc.client_secret) == ("env-id", "env-secret")
        assert svc.redirect_uri == "https://synkora.ai/oauth/slack/callback"

    def test_init_unconfigured(self, monkeypatch):
        monkeypatch.delenv("SLACK_CLIENT_ID", raising=False)
        monkeypatch.delenv("SLACK_CLIENT_SECRET", raising=False)
        svc = SlackOAuth()
        assert svc.client_id is None
        assert svc.client_secret is None

    def test_authorization_url(self):
        svc = SlackOAuth("cid", "secret", REDIRECT)
        params = _query(svc.get_authorization_url(state="s"))
        assert "channels:history" in params["scope"]
        assert params["user_scope"] == "identity.basic,identity.email"
        assert params["state"] == "s"
        custom = _query(svc.get_authorization_url(scopes=["a"], user_scopes=["b"]))
        assert (custom["scope"], custom["user_scope"]) == ("a", "b")
        assert "state" not in custom

    async def test_exchange_code(self, monkeypatch):
        client = _client(monkeypatch, "slack_oauth")
        svc = SlackOAuth("cid", "secret", REDIRECT)
        client.post.return_value = _resp(
            json_data={"ok": True, "access_token": "xoxb", "team": {"id": "T"}, "bot_user_id": "B", "scope": "a"}
        )
        result = await svc.exchange_code("c")
        assert result["access_token"] == "xoxb"
        assert result["team"] == {"id": "T"}
        assert result["bot_user_id"] == "B"
        assert result["token_type"] is None
        client.post.return_value = _resp(json_data={"ok": False, "error": "invalid_code"})
        with pytest.raises(ValueError, match="invalid_code"):
            await svc.exchange_code("c")

    async def test_get_user_info(self, monkeypatch):
        client = _client(monkeypatch, "slack_oauth")
        svc = SlackOAuth("cid", "secret", REDIRECT)
        client.get.return_value = _resp(json_data={"ok": True, "user": {"id": "U1"}})
        assert await svc.get_user_info("t") == {"id": "U1"}
        client.get.return_value = _resp(json_data={"ok": False, "error": "not_authed"})
        with pytest.raises(ValueError, match="not_authed"):
            await svc.get_user_info("t")

    async def test_revoke_token(self, monkeypatch):
        client = _client(monkeypatch, "slack_oauth")
        svc = SlackOAuth("cid", "secret", REDIRECT)
        client.post.return_value = _resp(json_data={"ok": True})
        assert await svc.revoke_token("t") is True
        client.post.side_effect = RuntimeError("x")
        assert await svc.revoke_token("t") is False

    async def test_test_token(self, monkeypatch):
        client = _client(monkeypatch, "slack_oauth")
        svc = SlackOAuth("cid", "secret", REDIRECT)
        client.post.return_value = _resp(json_data={"ok": True, "team": "T"})
        assert await svc.test_token("t") == {"ok": True, "team": "T"}
        client.post.side_effect = RuntimeError("offline")
        assert await svc.test_token("t") == {"ok": False, "error": "offline"}


# --------------------------------------------------------------------------- Gmail


class TestGmail:
    def _svc(self):
        return GmailOAuth("cid", "secret", REDIRECT)

    def test_init_from_env_and_unconfigured(self, monkeypatch):
        monkeypatch.setenv("GMAIL_CLIENT_ID", "env-id")
        monkeypatch.setenv("GMAIL_CLIENT_SECRET", "env-secret")
        monkeypatch.delenv("GMAIL_REDIRECT_URI", raising=False)
        svc = GmailOAuth()
        assert (svc.client_id, svc.client_secret) == ("env-id", "env-secret")
        assert svc.redirect_uri == "https://synkora.ai/oauth/gmail/callback"
        monkeypatch.delenv("GMAIL_CLIENT_ID")
        assert GmailOAuth().client_id is None

    def test_authorization_url(self):
        params = _query(self._svc().get_authorization_url(state="s"))
        assert params["access_type"] == "offline"
        assert params["prompt"] == "consent"
        assert params["scope"] == " ".join(GmailOAuth.SCOPES)
        assert params["state"] == "s"
        assert _query(self._svc().get_authorization_url(scopes=["x"]))["scope"] == "x"

    async def test_exchange_code(self, monkeypatch):
        client = _client(monkeypatch, "gmail_oauth")
        client.post.return_value = _resp(json_data={"access_token": "a"})
        assert await self._svc().exchange_code("c") == {"access_token": "a"}
        client.post.return_value = _resp(400, {"error": "invalid_grant"})
        with pytest.raises(ValueError, match="Failed to exchange code: invalid_grant"):
            await self._svc().exchange_code("c")

    async def test_refresh_access_token(self, monkeypatch):
        client = _client(monkeypatch, "gmail_oauth")
        client.post.return_value = _resp(json_data={"access_token": "n"})
        assert await self._svc().refresh_access_token("r") == {"access_token": "n"}
        assert client.post.await_args.kwargs["data"]["grant_type"] == "refresh_token"
        client.post.return_value = _resp(400, {"error_description": "revoked"})
        with pytest.raises(ValueError, match="Failed to refresh token: revoked"):
            await self._svc().refresh_access_token("r")

    async def test_get_user_info(self, monkeypatch):
        client = _client(monkeypatch, "gmail_oauth")
        client.get.return_value = _resp(json_data={"email": "e@x"})
        assert await self._svc().get_user_info("t") == {"email": "e@x"}
        client.get.return_value = _resp(401, text="unauthorized")
        with pytest.raises(ValueError, match="unauthorized"):
            await self._svc().get_user_info("t")

    async def test_revoke_token(self, monkeypatch):
        client = _client(monkeypatch, "gmail_oauth")
        assert await self._svc().revoke_token("t") is True
        client.post.return_value = _resp(400)
        assert await self._svc().revoke_token("t") is False
        client.post.side_effect = RuntimeError("x")
        assert await self._svc().revoke_token("t") is False

    def test_create_credentials(self):
        creds = self._svc().create_credentials("acc", "ref")
        assert creds.token == "acc"
        assert creds.refresh_token == "ref"
        assert creds.client_id == "cid"
        assert creds.client_secret == "secret"
        assert creds.token_uri == GmailOAuth._TOKEN_URL

    async def test_test_token(self, monkeypatch):
        client = _client(monkeypatch, "gmail_oauth")
        client.get.return_value = _resp(json_data={"email": "e@x", "name": "N"})
        assert await self._svc().test_token("t") == {"valid": True, "email": "e@x", "name": "N"}
        client.get.return_value = _resp(401, text="bad")
        result = await self._svc().test_token("t")
        assert result["valid"] is False
        assert "bad" in result["error"]


# --------------------------------------------------------------------------- LinkedIn


class TestLinkedIn:
    def _svc(self):
        return LinkedInOAuth("cid", "secret", REDIRECT)

    def test_authorization_url(self):
        params = _query(self._svc().get_authorization_url(state="s"))
        assert params["response_type"] == "code"
        assert "w_member_social" in params["scope"]
        assert params["state"] == "s"
        assert _query(self._svc().get_authorization_url(scopes=["openid"]))["scope"] == "openid"

    async def test_get_access_token(self, monkeypatch):
        client = _client(monkeypatch, "linkedin_oauth")
        client.post.return_value = _resp(json_data={"access_token": "a", "expires_in": 60})
        result = await self._svc().get_access_token("c")
        assert result["access_token"] == "a"
        assert result["expires_in"] == 60
        assert result["token_type"] == "Bearer"
        client.post.return_value = _resp(400, {"error": "invalid_request"})
        with pytest.raises(ValueError, match="invalid_request"):
            await self._svc().get_access_token("c")

    async def test_get_access_token_error_empty_body(self, monkeypatch):
        client = _client(monkeypatch, "linkedin_oauth")
        client.post.return_value = _resp(500, content=b"")
        with pytest.raises(ValueError, match="Unknown error"):
            await self._svc().get_access_token("c")

    async def test_refresh_access_token(self, monkeypatch):
        client = _client(monkeypatch, "linkedin_oauth")
        client.post.return_value = _resp(json_data={"access_token": "n", "token_type": "bearer"})
        result = await self._svc().refresh_access_token("r")
        assert (result["access_token"], result["token_type"]) == ("n", "bearer")
        client.post.return_value = _resp(400, {"error_description": "expired"})
        with pytest.raises(ValueError, match="Failed to refresh token: expired"):
            await self._svc().refresh_access_token("r")

    async def test_get_user_info(self, monkeypatch):
        client = _client(monkeypatch, "linkedin_oauth")
        client.get.return_value = _resp(json_data={"sub": "s1", "name": "N", "email": "e@x", "email_verified": True})
        result = await self._svc().get_user_info("t")
        assert (result["id"], result["name"], result["email"], result["email_verified"]) == ("s1", "N", "e@x", True)
        client.get.return_value = _resp(401, {"message": "token expired"})
        with pytest.raises(ValueError, match="token expired"):
            await self._svc().get_user_info("t")

    async def test_revoke_token(self, monkeypatch):
        client = _client(monkeypatch, "linkedin_oauth")
        assert await self._svc().revoke_token("t") is True
        assert client.post.await_args.kwargs["data"]["token"] == "t"
        client.post.return_value = _resp(400)
        assert await self._svc().revoke_token("t") is False


# --------------------------------------------------------------------------- Twitter


class TestTwitter:
    def _svc(self):
        return TwitterOAuth("cid", "secret", REDIRECT)

    def test_pkce_helpers(self):
        svc = self._svc()
        verifier = svc._generate_code_verifier()
        assert len(verifier) >= 43
        expected = base64.urlsafe_b64encode(hashlib.sha256(b"abc").digest()).rstrip(b"=").decode()
        assert svc._generate_code_challenge("abc") == expected

    def test_authorization_url_generates_verifier_and_state(self):
        svc = self._svc()
        url, verifier = svc.get_authorization_url()
        params = _query(url)
        assert params["code_challenge"] == svc._generate_code_challenge(verifier)
        assert params["code_challenge_method"] == "S256"
        assert params["state"]
        assert "offline.access" in params["scope"]

    def test_authorization_url_explicit_values(self):
        url, verifier = self._svc().get_authorization_url(state="s", scopes=["tweet.read"], code_verifier="v")
        assert verifier == "v"
        assert _query(url)["state"] == "s"
        assert _query(url)["scope"] == "tweet.read"

    async def test_get_access_token(self, monkeypatch):
        client = _client(monkeypatch, "twitter_oauth")
        client.post.return_value = _resp(json_data={"access_token": "a", "refresh_token": "r", "expires_in": 7200})
        result = await self._svc().get_access_token("c", "v")
        assert result == {
            "access_token": "a",
            "refresh_token": "r",
            "token_type": "Bearer",
            "expires_in": 7200,
            "scope": None,
        }
        kwargs = client.post.await_args.kwargs
        assert kwargs["data"]["code_verifier"] == "v"
        assert kwargs["headers"]["Authorization"] == "Basic " + base64.b64encode(b"cid:secret").decode()
        client.post.return_value = _resp(400, {"error": "invalid_grant"})
        with pytest.raises(ValueError, match="invalid_grant"):
            await self._svc().get_access_token("c", "v")

    async def test_refresh_access_token(self, monkeypatch):
        client = _client(monkeypatch, "twitter_oauth")
        client.post.return_value = _resp(json_data={"access_token": "n"})
        assert (await self._svc().refresh_access_token("r"))["access_token"] == "n"
        client.post.return_value = _resp(400, content=b"")
        with pytest.raises(ValueError, match="Failed to refresh token: Unknown error"):
            await self._svc().refresh_access_token("r")

    async def test_get_user_info(self, monkeypatch):
        client = _client(monkeypatch, "twitter_oauth")
        client.get.return_value = _resp(json_data={"data": {"id": "1", "username": "u"}})
        assert await self._svc().get_user_info("t") == {"id": "1", "username": "u"}
        client.get.return_value = _resp(403, {"detail": "forbidden"})
        with pytest.raises(ValueError, match="forbidden"):
            await self._svc().get_user_info("t")

    async def test_revoke_token(self, monkeypatch):
        client = _client(monkeypatch, "twitter_oauth")
        assert await self._svc().revoke_token("t", token_type="refresh_token") is True
        assert client.post.await_args.kwargs["data"]["token_type_hint"] == "refresh_token"
        client.post.return_value = _resp(400)
        assert await self._svc().revoke_token("t") is False


# --------------------------------------------------------------------------- Telegram


class TestTelegram:
    async def test_validate_token_success(self, monkeypatch):
        client = _client(monkeypatch, "telegram_auth")
        client.get.return_value = _resp(
            json_data={"ok": True, "result": {"id": 1, "username": "bot", "first_name": "B", "can_join_groups": True}}
        )
        result = await TelegramAuth.validate_token("123:abc")
        assert result == {
            "success": True,
            "bot_id": 1,
            "bot_username": "bot",
            "bot_first_name": "B",
            "can_join_groups": True,
            "can_read_all_group_messages": False,
            "supports_inline_queries": False,
        }
        assert client.get.await_args.args[0] == "https://api.telegram.org/bot123:abc/getMe"

    async def test_validate_token_failures(self, monkeypatch):
        client = _client(monkeypatch, "telegram_auth")
        client.get.return_value = _resp(json_data={"ok": False, "description": "nope"})
        assert await TelegramAuth.validate_token("t") == {"success": False, "error": "nope"}
        client.get.return_value = _resp(401)
        assert "Invalid bot token" in (await TelegramAuth.validate_token("t"))["error"]
        client.get.return_value = _resp(502)
        assert (await TelegramAuth.validate_token("t"))["error"] == "Telegram API returned status 502"

    async def test_test_token(self, monkeypatch):
        client = _client(monkeypatch, "telegram_auth")
        client.get.return_value = _resp(json_data={"ok": True, "result": {"id": 1, "username": "bot"}})
        result = await TelegramAuth.test_token("t")
        assert result["success"] is True
        assert result["message"] == "Bot @bot is valid and ready to use"
        assert result["details"]["bot_id"] == 1
        client.get.return_value = _resp(401)
        failed = await TelegramAuth.test_token("t")
        assert failed["success"] is False
        assert failed["details"] == {}
        assert "Invalid bot token" in failed["message"]

    async def test_set_webhook(self, monkeypatch):
        client = _client(monkeypatch, "telegram_auth")
        client.post.return_value = _resp(json_data={"ok": True})
        result = await TelegramAuth.set_webhook("t", "https://h/wh", secret_token="sec", drop_pending_updates=True)
        assert result == {"success": True, "message": "Webhook configured successfully"}
        assert client.post.await_args.kwargs["json"] == {
            "url": "https://h/wh",
            "drop_pending_updates": True,
            "secret_token": "sec",
        }
        client.post.return_value = _resp(json_data={"ok": False, "description": "bad url"})
        assert await TelegramAuth.set_webhook("t", "http://h") == {"success": False, "error": "bad url"}
        client.post.side_effect = RuntimeError("net")
        assert await TelegramAuth.set_webhook("t", "https://h") == {
            "success": False,
            "error": "Failed to set webhook: net",
        }

    async def test_delete_webhook(self, monkeypatch):
        client = _client(monkeypatch, "telegram_auth")
        client.post.return_value = _resp(json_data={"ok": True})
        assert (await TelegramAuth.delete_webhook("t", drop_pending_updates=True))["success"] is True
        assert client.post.await_args.kwargs["json"] == {"drop_pending_updates": True}
        client.post.return_value = _resp(json_data={"ok": False})
        assert await TelegramAuth.delete_webhook("t") == {"success": False, "error": "Failed to delete webhook"}
        client.post.side_effect = RuntimeError("net")
        assert (await TelegramAuth.delete_webhook("t"))["error"] == "Failed to delete webhook: net"

    async def test_get_webhook_info(self, monkeypatch):
        client = _client(monkeypatch, "telegram_auth")
        client.get.return_value = _resp(
            json_data={"ok": True, "result": {"url": "https://h", "pending_update_count": 3}}
        )
        assert await TelegramAuth.get_webhook_info("t") == {
            "success": True,
            "url": "https://h",
            "has_custom_certificate": False,
            "pending_update_count": 3,
            "last_error_date": None,
            "last_error_message": None,
        }
        client.get.return_value = _resp(json_data={"ok": False, "description": "gone"})
        assert await TelegramAuth.get_webhook_info("t") == {"success": False, "error": "gone"}
        client.get.side_effect = RuntimeError("net")
        assert (await TelegramAuth.get_webhook_info("t"))["error"] == "Failed to get webhook info: net"


# --------------------------------------------------------------------------- Microsoft / Google (from_database)


def _provider_config(monkeypatch, module_name, config):
    get_provider = AsyncMock(return_value=config)
    monkeypatch.setattr(f"src.services.oauth.{module_name}.SocialAuthProviderConfigService.get_provider", get_provider)
    return get_provider


@pytest.mark.parametrize(
    ("cls", "module_name", "provider", "label", "env_var"),
    [
        (MicrosoftOAuth, "microsoft_oauth", "microsoft", "Microsoft", "MICROSOFT_OAUTH_REDIRECT_URI"),
        (GoogleOAuth, "google_oauth", "google", "Google", "GOOGLE_OAUTH_REDIRECT_URI"),
    ],
)
class TestFromDatabase:
    async def test_success_with_string_tenant(self, monkeypatch, cls, module_name, provider, label, env_var):
        tenant_id = uuid4()
        get_provider = _provider_config(
            monkeypatch,
            module_name,
            {"enabled": "true", "client_id": "cid", "client_secret": "sec", "redirect_uri": REDIRECT},
        )
        db = MagicMock()
        svc = await cls.from_database(db, str(tenant_id))
        assert (svc.client_id, svc.client_secret, svc.redirect_uri) == ("cid", "sec", REDIRECT)
        get_provider.assert_awaited_once_with(db, tenant_id, provider, decrypt_secret=True)

    async def test_redirect_uri_falls_back_to_env(self, monkeypatch, cls, module_name, provider, label, env_var):
        monkeypatch.setenv(env_var, "https://env/cb")
        _provider_config(monkeypatch, module_name, {"enabled": "true", "client_id": "cid", "client_secret": "sec"})
        svc = await cls.from_database(MagicMock(), uuid4())
        assert svc.redirect_uri == "https://env/cb"

    @pytest.mark.parametrize(
        ("config", "message"),
        [
            (None, "is not configured"),
            ({"enabled": "false", "client_id": "c", "client_secret": "s"}, "is not enabled"),
            ({"enabled": "true", "client_id": "c"}, "configuration is incomplete"),
        ],
    )
    async def test_invalid_config(self, monkeypatch, cls, module_name, provider, label, env_var, config, message):
        _provider_config(monkeypatch, module_name, config)
        with pytest.raises(ValueError, match=f"{label} OAuth {message}"):
            await cls.from_database(MagicMock(), uuid4())


class TestMicrosoft:
    def _svc(self):
        return MicrosoftOAuth("cid", "secret", REDIRECT)

    def test_from_env(self, monkeypatch):
        monkeypatch.setenv("MICROSOFT_OAUTH_CLIENT_ID", "e-id")
        monkeypatch.setenv("MICROSOFT_OAUTH_CLIENT_SECRET", "e-sec")
        monkeypatch.setenv("MICROSOFT_OAUTH_REDIRECT_URI", "https://env/cb")
        svc = MicrosoftOAuth.from_env()
        assert (svc.client_id, svc.client_secret, svc.redirect_uri) == ("e-id", "e-sec", "https://env/cb")
        monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET")
        with pytest.raises(ValueError, match="environment variables not configured"):
            MicrosoftOAuth.from_env()

    def test_authorization_url(self):
        params = _query(self._svc().get_authorization_url(state="s"))
        assert params["scope"] == "openid email profile User.Read"
        assert params["response_mode"] == "query"
        assert params["state"] == "s"
        assert _query(self._svc().get_authorization_url(scopes=["openid"]))["scope"] == "openid"

    async def test_get_access_token(self, monkeypatch):
        client = _client(monkeypatch, "microsoft_oauth")
        client.post.return_value = _resp(json_data={"access_token": "a"})
        assert await self._svc().get_access_token("c") == {"access_token": "a"}
        client.post.return_value = _resp(400, {"error": "invalid_grant", "error_description": "code expired"})
        with pytest.raises(ValueError, match="code expired"):
            await self._svc().get_access_token("c")

    async def test_get_user_info_with_picture(self, monkeypatch):
        client = _client(monkeypatch, "microsoft_oauth")
        client.get.side_effect = [
            _resp(json_data={"id": "m1", "userPrincipalName": "u@x.io", "displayName": "U"}),
            _resp(200),
        ]
        assert await self._svc().get_user_info("t") == {
            "id": "m1",
            "email": "u@x.io",
            "name": "U",
            "picture": "available",
        }

    async def test_get_user_info_photo_unavailable(self, monkeypatch):
        client = _client(monkeypatch, "microsoft_oauth")
        client.get.side_effect = [_resp(json_data={"id": "m1", "mail": "m@x.io", "displayName": "U"}), _resp(404)]
        assert await self._svc().get_user_info("t") == {"id": "m1", "email": "m@x.io", "name": "U"}
        client.get.side_effect = [_resp(json_data={"id": "m1", "mail": "m@x.io"}), RuntimeError("photo down")]
        assert await self._svc().get_user_info("t") == {"id": "m1", "email": "m@x.io", "name": None}

    async def test_refresh_token(self, monkeypatch):
        client = _client(monkeypatch, "microsoft_oauth")
        client.post.return_value = _resp(json_data={"access_token": "n"})
        assert await self._svc().refresh_token("r") == {"access_token": "n"}
        client.post.return_value = _resp(400, {"error": "invalid_grant"})
        with pytest.raises(ValueError, match="Failed to refresh token: invalid_grant"):
            await self._svc().refresh_token("r")

    async def test_revoke_token(self):
        assert await self._svc().revoke_token("t") is True


# --------------------------------------------------------------------------- GitLab


class TestGitLab:
    def _svc(self, base_url="https://gitlab.com"):
        return GitLabOAuth("cid", "secret", REDIRECT, base_url=base_url)

    def test_authorization_url(self):
        svc = self._svc("https://git.corp.example/")
        url = svc.get_authorization_url(state="s")
        assert url.startswith("https://git.corp.example/oauth/authorize?")
        params = _query(url)
        assert params["scope"] == "api read_user read_repository write_repository"
        assert params["state"] == "s"
        assert _query(svc.get_authorization_url(scopes=["api"]))["scope"] == "api"

    async def test_request_saas_uses_shared_client_without_redirects(self, monkeypatch):
        client = _client(monkeypatch, "gitlab_oauth")
        response = await self._svc()._request("GET", "https://gitlab.com/api/v4/user", headers={"a": "b"})
        assert response is client.request.return_value
        client.request.assert_awaited_once_with(
            "GET", "https://gitlab.com/api/v4/user", follow_redirects=False, headers={"a": "b"}
        )

    async def test_get_access_token_error(self):
        svc = self._svc()
        svc._request = AsyncMock(return_value=_resp(json_data={"error": "invalid_grant"}))
        with pytest.raises(ValueError, match="Failed to get access token: invalid_grant"):
            await svc.get_access_token("c")

    async def test_refresh_token(self):
        svc = self._svc()
        svc._request = AsyncMock(
            return_value=_resp(json_data={"access_token": "n", "refresh_token": "r2", "expires_in": 7200})
        )
        result = await svc.refresh_token("r1")
        assert result == {
            "access_token": "n",
            "refresh_token": "r2",
            "expires_in": 7200,
            "token_type": "Bearer",
            "created_at": None,
        }
        assert svc._request.await_args.kwargs["data"]["refresh_token"] == "r1"
        svc._request = AsyncMock(return_value=_resp(json_data={"error_description": "revoked"}))
        with pytest.raises(ValueError, match="Failed to refresh token: revoked"):
            await svc.refresh_token("r1")

    async def test_revoke_token(self):
        svc = self._svc()
        svc._request = AsyncMock(return_value=_resp(200))
        assert await svc.revoke_token("t") is True
        svc._request = AsyncMock(return_value=_resp(400))
        assert await svc.revoke_token("t") is False
        svc._request = AsyncMock(side_effect=RuntimeError("x"))
        assert await svc.revoke_token("t") is False

    def test_calculate_token_expiry(self):
        svc = self._svc()
        assert svc.calculate_token_expiry(None) is None
        before = datetime.now(UTC)
        expiry = svc.calculate_token_expiry(3600)
        assert 3599 <= (expiry - before).total_seconds() <= 3601
