"""Coverage tests for twitter_tools.py: credential resolution, token refresh, HTTP error mapping."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.agents.internal_tools import twitter_tools as tw

MOD = "src.services.agents.internal_tools.twitter_tools"
RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"
PAST = datetime.now(UTC) - timedelta(hours=1)
FUTURE = datetime.now(UTC) + timedelta(hours=1)
CTX = {"agent_id": "agent"}


def _scalar(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _oauth_app(**overrides):
    app = MagicMock()
    app.id = uuid4()
    app.app_name = "tw"
    app.client_id = "cid"
    app.client_secret = "enc-secret"
    app.redirect_uri = "https://cb"
    app.access_token = None
    app.refresh_token = None
    app.token_expires_at = None
    app.api_token = None
    for key, value in overrides.items():
        setattr(app, key, value)
    return app


class _Harness:
    """Runs _get_twitter_credentials with the DB, resolver, crypto and OAuth client mocked."""

    def __init__(self, oauth_app, user_token=None, agent_tool="default", refresh=None):
        self.db = MagicMock()
        tool = MagicMock(oauth_app_id=uuid4()) if agent_tool == "default" else agent_tool
        self.db.execute = AsyncMock(side_effect=[_scalar(tool), _scalar(oauth_app)])
        self.db.commit = AsyncMock()
        self.user_token = user_token
        self.refresh = refresh or AsyncMock(return_value={"access_token": "new-access"})
        self.oauth_cls = None

    async def run(self):
        runtime_context = MagicMock(db_session=self.db, agent_id=uuid4())
        with (
            patch(RESOLVER) as resolver_cls,
            patch("src.services.agents.security.decrypt_value", side_effect=lambda v: f"dec({v})"),
            patch("src.services.agents.security.encrypt_value", side_effect=lambda v: f"enc({v})"),
            patch("src.services.oauth.twitter_oauth.TwitterOAuth") as oauth_cls,
        ):
            resolver_cls.return_value.get_personal_token_record = AsyncMock(return_value=self.user_token)
            oauth_cls.return_value.refresh_access_token = self.refresh
            self.oauth_cls = oauth_cls
            return await tw._get_twitter_credentials(runtime_context, "internal_twitter_post_tweet")


class TestTokenHelpers:
    def test_is_token_expired(self):
        assert tw._is_token_expired(None) is False
        assert tw._is_token_expired(PAST) is True
        assert tw._is_token_expired(FUTURE) is False
        assert tw._is_token_expired(PAST.replace(tzinfo=None)) is True
        assert tw._is_token_expired(FUTURE.replace(tzinfo=None)) is False

    async def test_do_token_refresh(self):
        oauth = MagicMock()
        oauth.refresh_access_token = AsyncMock(return_value={"access_token": "a"})
        assert await tw._do_token_refresh(oauth, "refresh") == {"access_token": "a"}
        oauth.refresh_access_token.assert_awaited_once_with("refresh")
        oauth.refresh_access_token = AsyncMock(return_value={"error": "invalid_grant"})
        with pytest.raises(ValueError, match="returned no access_token"):
            await tw._do_token_refresh(oauth, "refresh")


class TestGetTwitterCredentials:
    async def test_no_agent_tool(self):
        harness = _Harness(_oauth_app(), agent_tool=None)
        with pytest.raises(ValueError, match="No OAuth app configured for tool internal_twitter_post_tweet"):
            await harness.run()

    async def test_no_oauth_app(self):
        with pytest.raises(ValueError, match="No active Twitter OAuth app found"):
            await _Harness(None).run()

    async def test_expired_user_token_is_refreshed_and_persisted(self):
        token = MagicMock(access_token="old", refresh_token="old-refresh", token_expires_at=PAST)
        refresh = AsyncMock(
            return_value={"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 60}
        )
        harness = _Harness(_oauth_app(), user_token=token, refresh=refresh)
        creds = await harness.run()
        assert creds["access_token"] == "new-access"
        assert creds["bearer_token"] == "new-access"
        assert creds["token_type"] == "user"
        refresh.assert_awaited_once_with("dec(old-refresh)")
        harness.oauth_cls.assert_called_once_with(
            client_id="cid", client_secret="dec(enc-secret)", redirect_uri="https://cb"
        )
        assert token.access_token == "enc(new-access)"
        assert token.refresh_token == "enc(new-refresh)"
        assert token.token_expires_at > datetime.now(UTC)
        harness.db.commit.assert_awaited_once()

    async def test_user_token_refresh_failure_falls_back_to_stored_token(self):
        token = MagicMock(access_token="old", refresh_token="old-refresh", token_expires_at=PAST)
        harness = _Harness(_oauth_app(), user_token=token, refresh=AsyncMock(side_effect=RuntimeError("revoked")))
        creds = await harness.run()
        assert creds["access_token"] == "dec(old)"
        assert token.access_token == "old"
        harness.db.commit.assert_not_awaited()

    async def test_expired_app_token_is_refreshed(self):
        app = _oauth_app(access_token="app-old", refresh_token="app-refresh", token_expires_at=PAST)
        refresh = AsyncMock(return_value={"access_token": "app-new", "refresh_token": "r2", "expires_in": "120"})
        harness = _Harness(app, refresh=refresh)
        creds = await harness.run()
        assert creds["bearer_token"] == "app-new"
        assert creds["token_type"] == "user"
        refresh.assert_awaited_once_with("dec(app-refresh)")
        assert app.access_token == "enc(app-new)"
        assert app.refresh_token == "enc(r2)"
        assert app.token_expires_at > datetime.now(UTC)
        harness.db.commit.assert_awaited_once()

    async def test_app_token_refresh_failure_falls_back(self):
        app = _oauth_app(access_token="app-old", refresh_token="app-refresh", token_expires_at=PAST)
        harness = _Harness(app, refresh=AsyncMock(return_value={}))
        creds = await harness.run()
        assert creds["access_token"] == "dec(app-old)"
        assert app.access_token == "app-old"

    async def test_valid_user_token_used_without_refresh(self):
        token = MagicMock(access_token="user-tok", refresh_token="r", token_expires_at=FUTURE)
        harness = _Harness(_oauth_app(access_token="app-tok"), user_token=token)
        creds = await harness.run()
        assert creds == {"access_token": "dec(user-tok)", "bearer_token": "dec(user-tok)", "token_type": "user"}
        harness.refresh.assert_not_awaited()

    async def test_valid_app_token_used_without_refresh(self):
        harness = _Harness(_oauth_app(access_token="app-tok", token_expires_at=FUTURE))
        creds = await harness.run()
        assert creds == {"access_token": "dec(app-tok)", "bearer_token": "dec(app-tok)", "token_type": "user"}
        harness.refresh.assert_not_awaited()

    async def test_no_tokens_at_all(self):
        with pytest.raises(ValueError, match="No Twitter access token available"):
            await _Harness(_oauth_app()).run()

    async def test_app_only_bearer_token(self):
        creds = await _Harness(_oauth_app(api_token="enc-bearer")).run()
        assert creds["bearer_token"] == "dec(enc-bearer)"
        assert creds["token_type"] == "app_only"
        assert "access_token" not in creds


class TestExecuteRequest:
    async def test_dispatches_by_method(self):
        client = MagicMock()
        client.get = AsyncMock(return_value="g")
        client.post = AsyncMock(return_value="p")
        client.delete = AsyncMock(return_value="d")
        headers = {"h": "1"}
        assert await tw._execute_request(client, "GET", "u", headers, {"q": 1}, None) == "g"
        client.get.assert_awaited_once_with("u", headers=headers, params={"q": 1}, timeout=30.0)
        assert await tw._execute_request(client, "POST", "u", headers, None, {"text": "t"}) == "p"
        client.post.assert_awaited_once_with("u", headers=headers, json={"text": "t"}, timeout=30.0)
        assert await tw._execute_request(client, "DELETE", "u", headers, None, None) == "d"
        client.delete.assert_awaited_once_with("u", headers=headers, timeout=30.0)
        with pytest.raises(ValueError, match="Unsupported HTTP method: PATCH"):
            await tw._execute_request(client, "PATCH", "u", headers, None, None)


class TestMakeTwitterRequest:
    async def _request(self, response, method="GET", credentials=None):
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=MagicMock())
        ctx.__aexit__ = AsyncMock(return_value=False)
        execute = AsyncMock(return_value=response)
        with patch(f"{MOD}.httpx.AsyncClient", return_value=ctx), patch(f"{MOD}._execute_request", execute):
            result = await tw._make_twitter_request(
                "/tweets", credentials=credentials or {"bearer_token": "b", "token_type": "user"}, method=method
            )
        return result, execute

    async def test_success(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {"data": {"id": "1"}}
        result, execute = await self._request(response)
        assert result == {"data": {"id": "1"}}
        args = execute.await_args.args
        assert args[1:3] == ("GET", "https://api.twitter.com/2/tweets")
        assert args[3]["Authorization"] == "Bearer b"
        response.raise_for_status.assert_called_once()

    async def test_401(self):
        with pytest.raises(ValueError, match="authentication failed"):
            await self._request(MagicMock(status_code=401))

    async def test_403_write_with_app_only_token(self):
        with pytest.raises(ValueError, match="Cannot post tweets with an app-only Bearer Token"):
            await self._request(
                MagicMock(status_code=403), method="POST", credentials={"bearer_token": "b", "token_type": "app_only"}
            )

    async def test_403_write_with_user_token(self):
        response = MagicMock(status_code=403, text="Forbidden")
        response.json.side_effect = ValueError("not json")
        with pytest.raises(ValueError, match="403 on a write operation"):
            await self._request(response, method="DELETE")

    async def test_403_read_permission_hint(self):
        response = MagicMock(status_code=403, text='{"errors":[{"code":453}]}')
        response.json.return_value = {"title": "Forbidden"}
        with pytest.raises(ValueError, match="needs 'Read and Write' permissions"):
            await self._request(response)

    async def test_403_read_generic_includes_detail(self):
        response = MagicMock(status_code=403, text="nope")
        response.json.return_value = {"detail": "Account suspended."}
        with pytest.raises(ValueError, match=r"forbidden \(403\)\. Account suspended\."):
            await self._request(response)

    async def test_429(self):
        with pytest.raises(ValueError, match="rate limit exceeded"):
            await self._request(MagicMock(status_code=429))


class TestToolFunctions:
    async def test_timeline_resolves_username(self):
        lookup = AsyncMock(return_value={"success": True, "user": {"id": "42"}})
        request = AsyncMock(return_value={"data": []})
        with (
            patch(f"{MOD}._get_twitter_credentials", AsyncMock(return_value={"bearer_token": "b"})),
            patch(f"{MOD}.internal_twitter_get_user_by_username", lookup),
            patch(f"{MOD}._make_twitter_request", request),
        ):
            result = await tw.internal_twitter_get_user_timeline(username="ada", runtime_context=CTX)
        assert result["success"] is True
        assert result["count"] == 0
        assert request.await_args.args[0] == "/users/42/tweets"
        assert lookup.await_args.kwargs["username"] == "ada"

    async def test_timeline_username_lookup_failure_propagates(self):
        failure = {"success": False, "error": "User not found"}
        with (
            patch(f"{MOD}._get_twitter_credentials", AsyncMock(return_value={"bearer_token": "b"})),
            patch(f"{MOD}.internal_twitter_get_user_by_username", AsyncMock(return_value=failure)),
        ):
            assert await tw.internal_twitter_get_user_timeline(username="ghost", runtime_context=CTX) == failure

    async def test_bookmarks_success(self):
        request = AsyncMock(
            side_effect=[
                {"data": {"id": "me"}},
                {
                    "data": [{"id": "t1", "text": "hi", "author_id": "u1"}, {"id": "t2", "author_id": "u9"}],
                    "includes": {"users": [{"id": "u1", "name": "Ada", "username": "ada"}]},
                },
            ]
        )
        with (
            patch(f"{MOD}._get_twitter_credentials", AsyncMock(return_value={"bearer_token": "b"})),
            patch(f"{MOD}._make_twitter_request", request),
        ):
            result = await tw.internal_twitter_get_bookmarks(max_results=500, runtime_context=CTX)
        assert result["success"] is True
        assert result["count"] == 2
        assert result["bookmarks"][0]["author"] == {"name": "Ada", "username": "ada"}
        assert result["bookmarks"][1]["author"] == {}
        assert request.await_args_list[1].args[0] == "/users/me/bookmarks"
        assert request.await_args_list[1].kwargs["params"]["max_results"] == 100

    async def test_bookmarks_without_authenticated_user(self):
        with (
            patch(f"{MOD}._get_twitter_credentials", AsyncMock(return_value={"bearer_token": "b"})),
            patch(f"{MOD}._make_twitter_request", AsyncMock(return_value={})),
        ):
            result = await tw.internal_twitter_get_bookmarks(runtime_context=CTX)
        assert result == {"success": False, "error": "Failed to get authenticated user"}

    async def test_post_tweet_rejects_app_only_token(self):
        request = AsyncMock()
        with (
            patch(f"{MOD}._get_twitter_credentials", AsyncMock(return_value={"token_type": "app_only"})),
            patch(f"{MOD}._make_twitter_request", request),
        ):
            result = await tw.internal_twitter_post_tweet(text="hi", runtime_context=CTX)
        assert result["success"] is False
        assert "tweet.write" in result["error"]
        request.assert_not_awaited()

    async def test_post_tweet_reply_and_quote(self):
        request = AsyncMock(return_value={"data": {"id": "9", "text": "hi"}})
        with (
            patch(f"{MOD}._get_twitter_credentials", AsyncMock(return_value={"token_type": "user"})),
            patch(f"{MOD}._make_twitter_request", request),
        ):
            result = await tw.internal_twitter_post_tweet(
                text="hi", reply_to_tweet_id="1", quote_tweet_id="2", runtime_context=CTX
            )
        assert result["success"] is True
        assert result["url"] == "https://twitter.com/i/web/status/9"
        assert request.await_args.kwargs["json_data"] == {
            "text": "hi",
            "reply": {"in_reply_to_tweet_id": "1"},
            "quote_tweet_id": "2",
        }

    async def test_delete_tweet_rejects_app_only_token(self):
        request = AsyncMock()
        with (
            patch(f"{MOD}._get_twitter_credentials", AsyncMock(return_value={"token_type": "app_only"})),
            patch(f"{MOD}._make_twitter_request", request),
        ):
            result = await tw.internal_twitter_delete_tweet(tweet_id="1", runtime_context=CTX)
        assert result["success"] is False
        assert "Deleting tweets requires OAuth 2.0" in result["error"]
        request.assert_not_awaited()

    @pytest.mark.parametrize(
        ("func", "kwargs"),
        [
            (tw.internal_twitter_get_user_timeline, {"user_id": "1"}),
            (tw.internal_twitter_get_bookmarks, {}),
            (tw.internal_twitter_post_tweet, {"text": "hi"}),
            (tw.internal_twitter_search_tweets, {"query": "q"}),
            (tw.internal_twitter_get_user_by_username, {"username": "ada"}),
            (tw.internal_twitter_get_my_profile, {}),
            (tw.internal_twitter_delete_tweet, {"tweet_id": "1"}),
        ],
    )
    async def test_credential_errors_are_reported(self, func, kwargs):
        with patch(f"{MOD}._get_twitter_credentials", AsyncMock(side_effect=ValueError("no creds"))):
            result = await func(runtime_context=CTX, **kwargs)
        assert result == {"success": False, "error": "no creds"}
