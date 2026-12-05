"""Unit tests for src/middleware/widget_auth.py."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from src.middleware import widget_auth as mod
from src.middleware.widget_auth import WidgetAuthMiddleware, get_widget_from_request

API_KEY = "swk_" + "k" * 40
PREFIX = API_KEY[:20]


def _widget(stored=API_KEY, **kw):
    defaults = {
        "id": uuid.uuid4(),
        "agent_id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "api_key": f"enc::{stored}",
        "key_prefix": PREFIX,
        "widget_name": "w",
        "allowed_domains": [],
        "theme_config": {"c": 1},
        "rate_limit": 100,
        "is_active": True,
        "identity_verification_required": False,
        "mobile_allowed": True,
        "enable_agent_routing": False,
        "identity_secret": None,
        "fcm_server_key": None,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _fake_decrypt(value):
    if not value.startswith("enc::"):
        raise ValueError("bad ciphertext")
    return value[5:]


def _db_with(widgets):
    db = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = widgets
    db.execute.return_value = result
    return db


def _db_gen(db):
    async def gen():
        yield db

    return gen


@pytest.fixture
def redis_async():
    redis = AsyncMock()
    redis.get.return_value = None
    with patch("src.config.redis.get_redis_async", return_value=redis):
        yield redis


class TestCacheHelpers:
    async def test_get_cached_widget_miss(self, redis_async):
        assert await mod._get_cached_widget(PREFIX) is None
        redis_async.get.assert_awaited_once_with(f"widget:auth:pfx:{PREFIX}")

    async def test_get_cached_widget_no_redis(self):
        with patch("src.config.redis.get_redis_async", return_value=None):
            assert await mod._get_cached_widget(PREFIX) is None

    async def test_get_cached_widget_restores_uuid_fields(self, redis_async):
        wid, aid, tid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        redis_async.get.return_value = json.dumps(
            {"id": str(wid), "agent_id": str(aid), "tenant_id": str(tid), "api_key": "enc", "rate_limit": 5}
        )
        cached = await mod._get_cached_widget(PREFIX)
        assert (cached.id, cached.agent_id, cached.tenant_id) == (wid, aid, tid)
        assert cached.rate_limit == 5

    async def test_get_cached_widget_corrupt_entry_is_a_miss(self, redis_async):
        redis_async.get.return_value = "{not json"
        assert await mod._get_cached_widget(PREFIX) is None

    async def test_cache_widget_writes_encrypted_payload_with_ttl(self, redis_async):
        widget = _widget()
        await mod._cache_widget(widget)
        key, ttl, payload = redis_async.setex.await_args.args
        assert key == f"widget:auth:pfx:{PREFIX}"
        assert ttl == mod._WIDGET_KEY_CACHE_TTL
        data = json.loads(payload)
        assert data["id"] == str(widget.id)
        assert data["api_key"] == widget.api_key  # stays encrypted
        assert data["mobile_allowed"] is True

    async def test_cache_widget_without_redis_or_on_error(self, redis_async):
        with patch("src.config.redis.get_redis_async", return_value=None):
            assert await mod._cache_widget(_widget()) is None
        redis_async.setex.assert_not_awaited()
        redis_async.setex.side_effect = RuntimeError("redis down")
        assert await mod._cache_widget(_widget()) is None

    async def test_invalidate_widget_cache(self, redis_async):
        await mod.invalidate_widget_cache(PREFIX)
        redis_async.delete.assert_awaited_once_with(f"widget:auth:pfx:{PREFIX}")
        redis_async.delete.side_effect = RuntimeError("down")
        assert await mod.invalidate_widget_cache(PREFIX) is None


class TestRedisLimiterAccessors:
    def test_sync_returns_client(self):
        client = MagicMock()
        with patch("src.config.redis.get_redis", return_value=client):
            assert mod._get_redis_rate_limiter() is client

    def test_sync_raises_when_unavailable(self):
        with patch("src.config.redis.get_redis", return_value=None):
            with pytest.raises(RuntimeError, match="temporarily unavailable"):
                mod._get_redis_rate_limiter()

    async def test_async_returns_client(self, redis_async):
        assert await mod._get_async_redis_rate_limiter() is redis_async

    async def test_async_raises_when_redis_is_none(self):
        with patch("src.config.redis.get_redis_async", return_value=None):
            with pytest.raises(RuntimeError, match="temporarily unavailable"):
                await mod._get_async_redis_rate_limiter()

    async def test_async_raises_when_unavailable(self):
        with patch("src.config.redis.get_redis_async", side_effect=ConnectionError("x")):
            with pytest.raises(RuntimeError, match="temporarily unavailable"):
                await mod._get_async_redis_rate_limiter()


class TestValidateApiKey:
    async def test_rejects_empty_or_wrong_prefix(self):
        db = AsyncMock()
        assert await WidgetAuthMiddleware.validate_api_key("", db) is None
        assert await WidgetAuthMiddleware.validate_api_key("sk_live_x", db) is None
        db.execute.assert_not_awaited()

    async def test_cache_hit_skips_db(self):
        cached = _widget()
        db = AsyncMock()
        with (
            patch.object(mod, "_get_cached_widget", AsyncMock(return_value=cached)) as get_cached,
            patch.object(mod, "decrypt_value", side_effect=_fake_decrypt),
        ):
            assert await WidgetAuthMiddleware.validate_api_key(API_KEY, db) is cached
        get_cached.assert_awaited_once_with(PREFIX)
        db.execute.assert_not_awaited()

    async def test_stale_cache_falls_through_to_db(self):
        stale = _widget(stored="swk_old_key")
        fresh = _widget()
        db = _db_with([fresh])
        cache = AsyncMock()
        with (
            patch.object(mod, "_get_cached_widget", AsyncMock(return_value=stale)),
            patch.object(mod, "_cache_widget", cache),
            patch.object(mod, "decrypt_value", side_effect=_fake_decrypt),
        ):
            assert await WidgetAuthMiddleware.validate_api_key(API_KEY, db) is fresh
        cache.assert_awaited_once_with(fresh)

    async def test_undecryptable_cache_entry_falls_through(self):
        broken = _widget(api_key="garbage")
        db = _db_with([])
        with (
            patch.object(mod, "_get_cached_widget", AsyncMock(return_value=broken)),
            patch.object(mod, "_cache_widget", AsyncMock()) as cache,
            patch.object(mod, "decrypt_value", side_effect=_fake_decrypt),
        ):
            assert await WidgetAuthMiddleware.validate_api_key(API_KEY, db) is None
        db.execute.assert_awaited_once()
        cache.assert_not_awaited()

    async def test_db_lookup_handles_legacy_plaintext_and_bad_rows(self):
        wrong = _widget(stored="swk_other")
        unusable = _widget(api_key=None)  # decrypt fails and plaintext comparison fails too
        legacy_mismatch = _widget(api_key="swk_plain_other")
        legacy = _widget(api_key=API_KEY)  # stored unencrypted
        db = _db_with([wrong, unusable, legacy_mismatch, legacy])
        with (
            patch.object(mod, "_get_cached_widget", AsyncMock(return_value=None)),
            patch.object(mod, "_cache_widget", AsyncMock()) as cache,
            patch.object(mod, "decrypt_value", side_effect=_fake_decrypt),
        ):
            assert await WidgetAuthMiddleware.validate_api_key(API_KEY, db) is legacy
        cache.assert_awaited_once_with(legacy)

    async def test_short_key_is_its_own_prefix(self):
        db = _db_with([])
        with patch.object(mod, "_get_cached_widget", AsyncMock(return_value=None)) as get_cached:
            assert await WidgetAuthMiddleware.validate_api_key("widget_abc", db) is None
        get_cached.assert_awaited_once_with("widget_abc")


class TestValidateDomain:
    def test_no_restrictions_allows_everything(self):
        assert WidgetAuthMiddleware.validate_domain(_widget(allowed_domains=[]), None) is True

    def test_missing_origin_rejected_when_restricted(self):
        assert WidgetAuthMiddleware.validate_domain(_widget(allowed_domains=["a.com"]), None) is False

    @pytest.mark.parametrize(
        "origin",
        ["ftp://a.com", "https://", "https://user:pw@a.com", "https://a.com:notaport", "a.com"],
    )
    def test_malformed_origins_rejected(self, origin):
        assert WidgetAuthMiddleware.validate_domain(_widget(allowed_domains=["a.com"]), origin) is False

    def test_exact_wildcard_and_star_matching(self):
        widget = _widget(allowed_domains=["Example.com.", "*.shop.io"])
        assert WidgetAuthMiddleware.validate_domain(widget, "https://example.com/page") is True
        assert WidgetAuthMiddleware.validate_domain(widget, "http://EXAMPLE.COM.:8080") is True
        assert WidgetAuthMiddleware.validate_domain(widget, "https://a.shop.io") is True
        assert WidgetAuthMiddleware.validate_domain(widget, "https://shop.io") is False
        assert WidgetAuthMiddleware.validate_domain(widget, "https://evilexample.com") is False
        assert WidgetAuthMiddleware.validate_domain(_widget(allowed_domains=["*"]), "https://anything.dev") is True

    def test_invalid_allowed_domain_entries_are_skipped(self):
        widget = _widget(allowed_domains=["a" * 80 + ".com", "ok.com"])
        assert WidgetAuthMiddleware.validate_domain(widget, "https://ok.com") is True

    def test_unencodable_origin_host_rejected(self):
        widget = _widget(allowed_domains=["ok.com"])
        assert WidgetAuthMiddleware.validate_domain(widget, "https://" + "a" * 80 + ".com") is False


class TestRateLimit:
    def test_sync_rate_limit(self):
        widget = _widget(rate_limit=7)
        client = MagicMock()
        client.eval.side_effect = [1, 0]
        with patch.object(mod, "_get_redis_rate_limiter", return_value=client):
            assert WidgetAuthMiddleware.check_rate_limit(widget) is True
            assert WidgetAuthMiddleware.check_rate_limit(widget) is False
        script, numkeys, key, limit, request_id = client.eval.call_args.args
        assert script == mod.WIDGET_RATE_LIMIT_SCRIPT
        assert (numkeys, key, limit) == (1, f"widget:rate_limit:{widget.id}", 7)
        assert len(request_id) == 32

    async def test_async_rate_limit(self):
        widget = _widget()
        client = AsyncMock()
        client.eval.side_effect = [1, 0]
        with patch.object(mod, "_get_async_redis_rate_limiter", AsyncMock(return_value=client)):
            assert await WidgetAuthMiddleware.check_rate_limit_async(widget) is True
            assert await WidgetAuthMiddleware.check_rate_limit_async(widget) is False
        assert client.eval.await_args.args[2] == f"widget:rate_limit:{widget.id}"


class TestAuthenticateWidgetRequest:
    def _request(self, headers):
        return SimpleNamespace(headers=headers, state=SimpleNamespace())

    async def test_missing_key(self):
        with pytest.raises(HTTPException) as exc:
            await WidgetAuthMiddleware.authenticate_widget_request(self._request({}))
        assert exc.value.status_code == 401
        assert exc.value.detail == "Widget API key is required"

    async def test_invalid_key(self):
        db = AsyncMock()
        with (
            patch.object(mod, "get_async_db", _db_gen(db)),
            patch.object(WidgetAuthMiddleware, "validate_api_key", AsyncMock(return_value=None)),
        ):
            with pytest.raises(HTTPException) as exc:
                await WidgetAuthMiddleware.authenticate_widget_request(self._request({"X-Widget-API-Key": API_KEY}))
        assert exc.value.status_code == 401
        db.close.assert_awaited_once()

    async def test_domain_not_allowed_uses_referer_fallback(self):
        db = AsyncMock()
        widget = _widget(allowed_domains=["ok.com"])
        request = self._request({"X-Widget-API-Key": API_KEY, "Referer": "https://evil.com/page"})
        with (
            patch.object(mod, "get_async_db", _db_gen(db)),
            patch.object(WidgetAuthMiddleware, "validate_api_key", AsyncMock(return_value=widget)),
        ):
            with pytest.raises(HTTPException) as exc:
                await WidgetAuthMiddleware.authenticate_widget_request(request)
        assert exc.value.status_code == 403
        db.close.assert_awaited_once()

    async def test_rate_limited(self):
        db = AsyncMock()
        widget = _widget()
        with (
            patch.object(mod, "get_async_db", _db_gen(db)),
            patch.object(WidgetAuthMiddleware, "validate_api_key", AsyncMock(return_value=widget)),
            patch.object(WidgetAuthMiddleware, "check_rate_limit_async", AsyncMock(return_value=False)),
        ):
            with pytest.raises(HTTPException) as exc:
                await WidgetAuthMiddleware.authenticate_widget_request(self._request({"X-Widget-API-Key": API_KEY}))
        assert exc.value.status_code == 429
        db.close.assert_awaited_once()

    async def test_success(self):
        db = AsyncMock()
        widget = _widget(allowed_domains=["ok.com"])
        request = self._request({"X-Widget-API-Key": API_KEY, "Origin": "https://ok.com"})
        with (
            patch.object(mod, "get_async_db", _db_gen(db)),
            patch.object(WidgetAuthMiddleware, "validate_api_key", AsyncMock(return_value=widget)) as validate,
            patch.object(WidgetAuthMiddleware, "check_rate_limit_async", AsyncMock(return_value=True)) as limit,
        ):
            assert await WidgetAuthMiddleware.authenticate_widget_request(request) is widget
        validate.assert_awaited_once_with(API_KEY, db)
        limit.assert_awaited_once_with(widget)
        db.close.assert_awaited_once()


class TestGetWidgetFromRequest:
    def test_returns_widget_from_state(self):
        widget = _widget()
        assert get_widget_from_request(SimpleNamespace(state=SimpleNamespace(widget=widget))) is widget

    def test_raises_when_unauthenticated(self):
        with pytest.raises(HTTPException) as exc:
            get_widget_from_request(SimpleNamespace(state=SimpleNamespace()))
        assert exc.value.status_code == 401
