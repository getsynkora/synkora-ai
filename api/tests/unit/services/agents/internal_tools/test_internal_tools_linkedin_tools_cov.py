"""Coverage tests for linkedin_tools.py: credential resolution, HTTP wrapper and posting/reading tools."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.agents.internal_tools import linkedin_tools as lt

CTX = SimpleNamespace(agent_id="agent-1")
PAST = datetime(2020, 1, 1)
FUTURE = datetime.now(UTC) + timedelta(days=1)


# ---------------------------------------------------------------------------
# _get_linkedin_credentials
# ---------------------------------------------------------------------------


def _result(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _app(**kw):
    base = {
        "id": 5,
        "app_name": "LI",
        "client_id": "cid",
        "client_secret": "enc:secret",
        "redirect_uri": "https://cb",
        "access_token": None,
        "refresh_token": None,
        "token_expires_at": None,
        "api_token": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _tool(config=None):
    return SimpleNamespace(oauth_app_id=5, config=config)


@pytest.fixture
def cred_env(monkeypatch):
    db = MagicMock()
    db.execute = AsyncMock()
    db.commit = AsyncMock()
    ctx = SimpleNamespace(db_session=db, agent_id=uuid.uuid4(), tenant_id=uuid.uuid4())
    personal = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "src.services.agents.credential_resolver.CredentialResolver.get_personal_token_record", personal
    )
    monkeypatch.setattr("src.services.agents.security.decrypt_value", lambda v: v.removeprefix("enc:"))
    monkeypatch.setattr("src.services.agents.security.encrypt_value", lambda v: f"enc:{v}")

    oauth = MagicMock()
    oauth.refresh_access_token = AsyncMock(return_value={})
    oauth_cls = MagicMock(return_value=oauth)
    monkeypatch.setattr("src.services.oauth.linkedin_oauth.LinkedInOAuth", oauth_cls)

    def setup(agent_tool, oauth_app=None, user_token=None):
        db.execute.side_effect = [_result(agent_tool), _result(oauth_app)]
        personal.return_value = user_token

    return SimpleNamespace(ctx=ctx, db=db, setup=setup, oauth=oauth, oauth_cls=oauth_cls)


class TestGetCredentials:
    async def test_no_agent_tool(self, cred_env):
        cred_env.setup(None)
        with pytest.raises(ValueError, match="No OAuth app configured for tool t1"):
            await lt._get_linkedin_credentials(cred_env.ctx, "t1")

    async def test_no_oauth_app(self, cred_env):
        cred_env.setup(_tool(), None)
        with pytest.raises(ValueError, match="No active LinkedIn OAuth app"):
            await lt._get_linkedin_credentials(cred_env.ctx)

    async def test_no_token(self, cred_env):
        cred_env.setup(_tool(), _app())
        with pytest.raises(ValueError, match="No LinkedIn access token available"):
            await lt._get_linkedin_credentials(cred_env.ctx)

    async def test_valid_user_token_with_company_config(self, cred_env):
        user = SimpleNamespace(access_token="enc:user", refresh_token=None, token_expires_at=FUTURE)
        cred_env.setup(_tool({"post_to_company_page": 1, "company_page_id": "999"}), _app(), user)

        creds = await lt._get_linkedin_credentials(cred_env.ctx)

        assert creds == {"access_token": "user", "post_to_company_page": True, "company_page_id": "999"}
        cred_env.oauth.refresh_access_token.assert_not_awaited()

    async def test_expired_user_token_refreshed(self, cred_env):
        user = SimpleNamespace(access_token="enc:old", refresh_token="enc:ur", token_expires_at=PAST)
        cred_env.setup(_tool({}), _app(), user)
        cred_env.oauth.refresh_access_token.return_value = {
            "access_token": "fresh",
            "refresh_token": "newr",
            "expires_in": "3600",
        }

        creds = await lt._get_linkedin_credentials(cred_env.ctx)

        cred_env.oauth_cls.assert_called_once_with(client_id="cid", client_secret="secret", redirect_uri="https://cb")
        cred_env.oauth.refresh_access_token.assert_awaited_once_with("ur")
        assert user.access_token == "enc:fresh"
        assert user.refresh_token == "enc:newr"
        assert user.token_expires_at > datetime.now(UTC)
        cred_env.db.commit.assert_awaited_once()
        assert creds == {"access_token": "fresh", "post_to_company_page": False, "company_page_id": ""}

    async def test_expired_user_token_refresh_error_uses_stored(self, cred_env):
        user = SimpleNamespace(access_token="enc:old", refresh_token="enc:ur", token_expires_at=PAST)
        cred_env.setup(_tool(), _app(), user)
        cred_env.oauth.refresh_access_token.side_effect = RuntimeError("revoked")

        creds = await lt._get_linkedin_credentials(cred_env.ctx)

        assert creds["access_token"] == "old"
        cred_env.db.commit.assert_not_awaited()

    async def test_valid_app_token(self, cred_env):
        cred_env.setup(_tool(), _app(access_token="enc:app", token_expires_at=FUTURE))
        creds = await lt._get_linkedin_credentials(cred_env.ctx)
        assert creds["access_token"] == "app"
        assert creds["post_to_company_page"] is False

    async def test_expired_app_token_refreshed(self, cred_env):
        app = _app(access_token="enc:old", refresh_token="enc:ar", token_expires_at=PAST)
        cred_env.setup(_tool({"company_page_id": None}), app)
        cred_env.oauth.refresh_access_token.return_value = {
            "access_token": "fresh",
            "refresh_token": "newr",
            "expires_in": 60,
        }

        creds = await lt._get_linkedin_credentials(cred_env.ctx)

        cred_env.oauth.refresh_access_token.assert_awaited_once_with("ar")
        assert app.access_token == "enc:fresh"
        assert app.refresh_token == "enc:newr"
        assert app.token_expires_at > datetime.now(UTC)
        cred_env.db.commit.assert_awaited_once()
        assert creds == {"access_token": "fresh", "post_to_company_page": False, "company_page_id": ""}

    async def test_expired_app_token_refresh_error_uses_stored(self, cred_env):
        app = _app(access_token="enc:old", refresh_token="enc:ar", token_expires_at=PAST)
        cred_env.setup(_tool(), app)
        cred_env.oauth.refresh_access_token.side_effect = RuntimeError("revoked")

        creds = await lt._get_linkedin_credentials(cred_env.ctx)

        assert creds["access_token"] == "old"
        assert app.access_token == "enc:old"

    async def test_api_token_fallback(self, cred_env):
        cred_env.setup(_tool(), _app(api_token="enc:api"))
        creds = await lt._get_linkedin_credentials(cred_env.ctx)
        assert creds["access_token"] == "api"


# ---------------------------------------------------------------------------
# _make_linkedin_request
# ---------------------------------------------------------------------------


def _http_response(status=200, payload=None, headers=None, content=b"{}", text=""):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = payload if payload is not None else {}
    resp.headers = headers or {}
    resp.content = content
    resp.text = text
    return resp


@pytest.fixture
def http(monkeypatch):
    client = MagicMock()
    for verb in ("get", "post", "put"):
        setattr(client, verb, AsyncMock(return_value=_http_response()))
    ctx_mgr = MagicMock()
    ctx_mgr.__aenter__ = AsyncMock(return_value=client)
    ctx_mgr.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(httpx, "AsyncClient", MagicMock(return_value=ctx_mgr))
    return client


CREDS = {"access_token": "tok"}


class TestMakeRequest:
    async def test_get_returns_json_and_merges_headers(self, http):
        http.get.return_value = _http_response(payload={"sub": "u1"})

        result = await lt._make_linkedin_request(
            "/userinfo", credentials=CREDS, params={"a": 1}, headers={"X-Extra": "1"}
        )

        call = http.get.await_args
        assert call.args[0] == f"{lt.LINKEDIN_API_BASE}/userinfo"
        assert call.kwargs["headers"]["Authorization"] == "Bearer tok"
        assert call.kwargs["headers"]["X-Extra"] == "1"
        assert call.kwargs["params"] == {"a": 1}
        assert result == {"sub": "u1"}

    async def test_post_created_extracts_id_and_location(self, http):
        http.post.return_value = _http_response(
            status=201, headers={"x-restli-id": "urn:li:share:1", "location": "/posts/1"}
        )

        result = await lt._make_linkedin_request("/posts", method="POST", credentials=CREDS, json_data={"a": 1})

        assert http.post.await_args.kwargs["json"] == {"a": 1}
        assert result == {"success": True, "id": "urn:li:share:1", "location": "/posts/1"}

    async def test_empty_body_without_headers(self, http):
        http.get.return_value = _http_response(status=200, content=b"")
        assert await lt._make_linkedin_request("/x", credentials=CREDS) == {"success": True}

    async def test_unsupported_method(self, http):
        with pytest.raises(ValueError, match="Unsupported HTTP method: DELETE"):
            await lt._make_linkedin_request("/x", method="DELETE", credentials=CREDS)

    @pytest.mark.parametrize(
        ("status", "message"),
        [(401, "authentication failed"), (403, "access forbidden"), (429, "rate limit exceeded")],
    )
    async def test_error_statuses(self, http, status, message):
        http.get.return_value = _http_response(status=status)
        with pytest.raises(ValueError, match=message):
            await lt._make_linkedin_request("/x", credentials=CREDS)


# ---------------------------------------------------------------------------
# Tools (credentials + request wrapper stubbed)
# ---------------------------------------------------------------------------


@pytest.fixture
def li():
    """Stub credentials and the request wrapper. `li.request` is the AsyncMock for _make_linkedin_request."""
    creds = {"access_token": "tok", "post_to_company_page": False, "company_page_id": ""}
    with (
        patch.object(lt, "_get_linkedin_credentials", new_callable=AsyncMock, return_value=creds) as get_creds,
        patch.object(lt, "_make_linkedin_request", new_callable=AsyncMock) as request,
    ):
        yield SimpleNamespace(creds=creds, get_creds=get_creds, request=request)


PROFILE = {"sub": "u1", "name": "Jane"}


class TestProfileErrors:
    async def test_profile_failure(self, li):
        li.request.side_effect = ValueError("LinkedIn authentication failed.")
        result = await lt.internal_linkedin_get_profile(runtime_context=CTX)
        assert result == {"success": False, "error": "LinkedIn authentication failed."}


# Tools that first resolve the author's profile.
PROFILE_DEPENDENT = [
    (lt.internal_linkedin_post_text, {"text": "hello"}),
    (lt.internal_linkedin_share_url, {"url": "https://example.com"}),
    (lt.internal_linkedin_get_posts, {}),
    (lt.internal_linkedin_post_with_image, {"text": "hello", "image_url": "https://example.com/a.png"}),
    (lt.internal_linkedin_get_managed_pages, {}),
]
PROFILE_IDS = [fn.__name__ for fn, _ in PROFILE_DEPENDENT]


class TestProfileDependentGuards:
    @pytest.mark.parametrize(("fn", "kwargs"), PROFILE_DEPENDENT, ids=PROFILE_IDS)
    async def test_profile_lookup_failure_is_returned(self, li, fn, kwargs):
        li.request.side_effect = ValueError("profile down")
        result = await fn(runtime_context=CTX, **kwargs)
        assert result == {"success": False, "error": "profile down"}
        assert li.request.await_count == 1

    @pytest.mark.parametrize(("fn", "kwargs"), PROFILE_DEPENDENT, ids=PROFILE_IDS)
    async def test_profile_without_id(self, li, fn, kwargs):
        li.request.return_value = {"name": "No Sub"}
        result = await fn(runtime_context=CTX, **kwargs)
        assert result == {"success": False, "error": "Failed to get user ID"}

    @pytest.mark.parametrize(
        ("fn", "kwargs"),
        [
            *PROFILE_DEPENDENT,
            (lt.internal_linkedin_get_company_info, {"company_id": "1"}),
            (lt.internal_linkedin_post_to_page, {"organization_id": "1", "text": "hello"}),
        ],
    )
    async def test_credential_failure(self, li, fn, kwargs):
        li.get_creds.side_effect = ValueError("No LinkedIn access token available.")
        result = await fn(runtime_context=CTX, **kwargs)
        assert result == {"success": False, "error": "No LinkedIn access token available."}
        li.request.assert_not_awaited()


class TestPostText:
    async def test_posts_as_company_page(self, li):
        li.creds.update(post_to_company_page=True, company_page_id="42")
        li.request.side_effect = [PROFILE, {"id": "urn:li:share:9"}]

        result = await lt.internal_linkedin_post_text("hello", visibility="CONNECTIONS", runtime_context=CTX)

        post_call = li.request.await_args_list[1]
        assert post_call.args[0] == "/posts"
        assert post_call.kwargs["method"] == "POST"
        assert post_call.kwargs["json_data"]["author"] == "urn:li:organization:42"
        assert post_call.kwargs["json_data"]["commentary"] == "hello"
        assert result["success"] is True
        assert result["post"] == {
            "id": "urn:li:share:9",
            "text": "hello",
            "visibility": "CONNECTIONS",
            "author": "urn:li:organization:42",
        }

    async def test_post_request_failure(self, li):
        li.request.side_effect = [PROFILE, ValueError("rate limit")]
        result = await lt.internal_linkedin_post_text("hello", runtime_context=CTX)
        assert result == {"success": False, "error": "rate limit"}


class TestShareUrl:
    async def test_shares_as_company_page_and_drops_none_fields(self, li):
        li.creds.update(post_to_company_page=True, company_page_id="42")
        li.request.side_effect = [PROFILE, {"x-restli-id": "share-1"}]

        result = await lt.internal_linkedin_share_url("https://example.com", title="T", runtime_context=CTX)

        body = li.request.await_args_list[1].kwargs["json_data"]
        assert body["author"] == "urn:li:organization:42"
        assert body["commentary"] == ""
        assert body["content"]["article"] == {"source": "https://example.com", "title": "T"}
        assert result["share"]["id"] == "share-1"
        assert result["message"] == "URL shared successfully"

    async def test_share_request_failure(self, li):
        li.request.side_effect = [PROFILE, RuntimeError("down")]
        result = await lt.internal_linkedin_share_url("https://example.com", runtime_context=CTX)
        assert result == {"success": False, "error": "down"}


class TestCompanyInfo:
    async def test_request_failure(self, li):
        li.request.side_effect = RuntimeError("404")
        result = await lt.internal_linkedin_get_company_info("123", runtime_context=CTX)
        assert result == {"success": False, "error": "404"}


class TestGetPosts:
    async def test_requires_context(self):
        result = await lt.internal_linkedin_get_posts(runtime_context=None)
        assert result == {"success": False, "error": "Runtime context is required"}

    async def test_returns_posts_with_content(self, li):
        li.request.side_effect = [
            PROFILE,
            {
                "elements": [
                    {
                        "id": "p1",
                        "commentary": "text",
                        "visibility": "PUBLIC",
                        "createdAt": 1,
                        "lastModifiedAt": 2,
                        "lifecycleState": "PUBLISHED",
                        "content": {"article": {"source": "https://a", "title": "T", "description": "D"}},
                    },
                    {"id": "p2", "content": {"media": {"id": "urn:li:image:1"}}},
                    {"id": "p3", "content": {"poll": {}}},
                    {"id": "p4"},
                ]
            },
        ]

        result = await lt.internal_linkedin_get_posts(count=500, runtime_context=CTX)

        params = li.request.await_args_list[1].kwargs["params"]
        assert params == {"author": "urn:li:person:u1", "q": "author", "count": 100}
        assert result["success"] is True
        assert result["count"] == 4
        assert result["profile_id"] == "u1"
        assert result["posts"][0]["article"] == {"url": "https://a", "title": "T", "description": "D"}
        assert result["posts"][0]["created_at"] == 1
        assert result["posts"][1]["media"] == {"id": "urn:li:image:1"}
        assert "article" not in result["posts"][2]
        assert "media" not in result["posts"][2]

    async def test_count_floor(self, li):
        li.request.side_effect = [PROFILE, {}]
        result = await lt.internal_linkedin_get_posts(count=-5, runtime_context=CTX)
        assert li.request.await_args_list[1].kwargs["params"]["count"] == 1
        assert result["posts"] == []

    async def test_forbidden_gets_scope_hint(self, li):
        li.request.side_effect = [PROFILE, ValueError("LinkedIn API access forbidden. Check your app permissions.")]
        result = await lt.internal_linkedin_get_posts(runtime_context=CTX)
        assert result["success"] is False
        assert "r_member_social" in result["error"]

    async def test_other_value_error(self, li):
        li.request.side_effect = [PROFILE, ValueError("rate limit exceeded")]
        result = await lt.internal_linkedin_get_posts(runtime_context=CTX)
        assert result == {"success": False, "error": "rate limit exceeded"}

    async def test_unexpected_error(self, li):
        li.request.side_effect = [PROFILE, RuntimeError("socket closed")]
        result = await lt.internal_linkedin_get_posts(runtime_context=CTX)
        assert result == {"success": False, "error": "socket closed"}


class TestPostWithImage:
    @pytest.fixture
    def fetch(self, monkeypatch):
        mock = AsyncMock(
            return_value=SimpleNamespace(
                status_code=200, content=b"IMG", headers={"content-type": "image/png; charset=binary"}
            )
        )
        monkeypatch.setattr(lt, "fetch_public_url", mock)
        return mock

    @staticmethod
    def _init(urn="urn:li:image:1"):
        return _http_response(payload={"value": {"uploadUrl": "https://upload", "image": urn}})

    async def test_validation(self):
        assert (await lt.internal_linkedin_post_with_image("t", runtime_context=None))["error"] == (
            "Runtime context is required"
        )
        assert (await lt.internal_linkedin_post_with_image("", image_url="u", runtime_context=CTX))["error"] == (
            "Post text is required"
        )
        assert (await lt.internal_linkedin_post_with_image("t", runtime_context=CTX))["error"] == (
            "At least one image URL is required"
        )
        too_many = [f"https://example.com/{i}.png" for i in range(10)]
        assert (await lt.internal_linkedin_post_with_image("t", image_urls=too_many, runtime_context=CTX))["error"] == (
            "LinkedIn supports a maximum of 9 images per post"
        )

    async def test_single_image(self, li, http, fetch):
        li.request.side_effect = [PROFILE, {"id": "post-1"}]
        http.post.return_value = self._init()
        http.put.return_value = _http_response(status=201)

        result = await lt.internal_linkedin_post_with_image(
            "caption", image_url="https://example.com/a.png", runtime_context=CTX
        )

        fetch.assert_awaited_once_with("https://example.com/a.png", timeout=30, max_bytes=lt._MAX_IMAGE_BYTES)
        assert http.post.await_args.kwargs["json"] == {"initializeUploadRequest": {"owner": "urn:li:person:u1"}}
        assert http.post.await_args.kwargs["headers"]["Authorization"] == "Bearer tok"
        http.put.assert_awaited_once_with("https://upload", content=b"IMG", headers={"Content-Type": "image/png"})
        assert li.request.await_args_list[1].kwargs["json_data"]["content"] == {"media": {"id": "urn:li:image:1"}}
        assert result["success"] is True
        assert result["post"]["image_count"] == 1
        assert result["post"]["id"] == "post-1"
        assert result["message"] == "Post with 1 image(s) published successfully"

    async def test_multi_image_as_company(self, li, http, fetch):
        li.creds.update(post_to_company_page=True, company_page_id="42")
        li.request.side_effect = [PROFILE, {"x-restli-id": "post-2"}]
        http.post.side_effect = [self._init("urn:1"), self._init("urn:2")]
        http.put.return_value = _http_response(status=204)

        result = await lt.internal_linkedin_post_with_image(
            "caption",
            image_url="https://example.com/b.png",
            image_urls=["https://example.com/a.png", "https://example.com/b.png"],
            runtime_context=CTX,
        )

        assert fetch.await_count == 2
        body = li.request.await_args_list[1].kwargs["json_data"]
        assert body["author"] == "urn:li:organization:42"
        assert body["content"] == {
            "multiImage": {"images": [{"id": "urn:1", "altText": ""}, {"id": "urn:2", "altText": ""}]}
        }
        assert result["post"]["image_urns"] == ["urn:1", "urn:2"]
        assert result["post"]["id"] == "post-2"

    async def test_download_blocked(self, li, http, fetch):
        li.request.return_value = PROFILE
        fetch.side_effect = ValueError("private address")
        result = await lt.internal_linkedin_post_with_image("c", image_url="http://10.0.0.1/a", runtime_context=CTX)
        assert result == {"success": False, "error": "Failed to download image 1: URL is not allowed"}
        http.post.assert_not_awaited()

    async def test_download_bad_status(self, li, http, fetch):
        li.request.return_value = PROFILE
        fetch.return_value = SimpleNamespace(status_code=404, content=b"", headers={})
        result = await lt.internal_linkedin_post_with_image("c", image_url="https://e.com/a", runtime_context=CTX)
        assert result == {"success": False, "error": "Failed to download image 1 from URL (HTTP 404)"}

    async def test_init_upload_rejected(self, li, http, fetch):
        li.request.return_value = PROFILE
        http.post.return_value = _http_response(status=403, text="no scope")
        result = await lt.internal_linkedin_post_with_image("c", image_url="https://e.com/a", runtime_context=CTX)
        assert result == {"success": False, "error": "Failed to initialize LinkedIn image upload: no scope"}
        http.put.assert_not_awaited()

    async def test_init_upload_missing_urn(self, li, http, fetch):
        li.request.return_value = PROFILE
        http.post.return_value = _http_response(payload={"value": {"uploadUrl": "https://upload"}})
        result = await lt.internal_linkedin_post_with_image("c", image_url="https://e.com/a", runtime_context=CTX)
        assert result == {"success": False, "error": "LinkedIn did not return upload URL or image URN"}

    async def test_binary_upload_failed(self, li, http, fetch):
        li.request.return_value = PROFILE
        http.post.return_value = self._init()
        http.put.return_value = _http_response(status=500, text="err")
        result = await lt.internal_linkedin_post_with_image("c", image_url="https://e.com/a", runtime_context=CTX)
        assert result == {"success": False, "error": "Failed to upload image 1 to LinkedIn (HTTP 500)"}
        assert li.request.await_count == 1

    async def test_final_post_failure(self, li, http, fetch):
        li.request.side_effect = [PROFILE, ValueError("rate limit")]
        http.post.return_value = self._init()
        result = await lt.internal_linkedin_post_with_image("c", image_url="https://e.com/a", runtime_context=CTX)
        assert result == {"success": False, "error": "rate limit"}


class TestManagedPages:
    async def test_requires_context(self):
        result = await lt.internal_linkedin_get_managed_pages(runtime_context=None)
        assert result == {"success": False, "error": "Runtime context is required"}

    async def test_lists_pages(self, li):
        li.request.side_effect = [
            PROFILE,
            {
                "elements": [
                    {"organization~": {"id": 123, "localizedName": "Acme"}},
                    {"organization~": {}},
                    {},
                ]
            },
        ]

        result = await lt.internal_linkedin_get_managed_pages(runtime_context=CTX)

        acl_call = li.request.await_args_list[1]
        assert acl_call.args[0] == "/organizationAcls"
        assert acl_call.kwargs["params"]["role"] == "ADMINISTRATOR"
        assert result == {
            "success": True,
            "pages": [{"id": "123", "name": "Acme", "urn": "urn:li:organization:123"}],
            "count": 1,
        }

    async def test_acl_failure(self, li):
        li.request.side_effect = [PROFILE, ValueError("forbidden")]
        result = await lt.internal_linkedin_get_managed_pages(runtime_context=CTX)
        assert result == {"success": False, "error": "forbidden"}


class TestPostToPage:
    @pytest.mark.parametrize(
        ("kwargs", "error"),
        [
            ({"organization_id": "1", "text": "t", "runtime_context": None}, "Runtime context is required"),
            ({"organization_id": "", "text": "t", "runtime_context": CTX}, "Organization ID is required"),
            ({"organization_id": "1", "text": "", "runtime_context": CTX}, "Post text is required"),
            (
                {"organization_id": "1", "text": "x" * 3001, "runtime_context": CTX},
                "Post exceeds 3000 characters (3001 chars)",
            ),
        ],
    )
    async def test_validation(self, kwargs, error):
        assert await lt.internal_linkedin_post_to_page(**kwargs) == {"success": False, "error": error}

    async def test_posts_with_article(self, li):
        li.request.return_value = {"id": "page-post"}

        result = await lt.internal_linkedin_post_to_page(
            "777", "news", visibility="LOGGED_IN", url="https://example.com", runtime_context=CTX
        )

        body = li.request.await_args.kwargs["json_data"]
        assert body["author"] == "urn:li:organization:777"
        assert body["content"] == {"article": {"source": "https://example.com"}}
        assert result == {
            "success": True,
            "post": {
                "id": "page-post",
                "text": "news",
                "organization_id": "777",
                "author_urn": "urn:li:organization:777",
                "visibility": "LOGGED_IN",
            },
            "message": "Post published to LinkedIn Page (777) successfully",
        }

    async def test_posts_text_only(self, li):
        li.request.return_value = {"x-restli-id": "hdr-id"}
        result = await lt.internal_linkedin_post_to_page("777", "news", runtime_context=CTX)
        assert "content" not in li.request.await_args.kwargs["json_data"]
        assert result["post"]["id"] == "hdr-id"

    async def test_request_failure(self, li):
        li.request.side_effect = ValueError("forbidden")
        result = await lt.internal_linkedin_post_to_page("777", "news", runtime_context=CTX)
        assert result == {"success": False, "error": "forbidden"}
