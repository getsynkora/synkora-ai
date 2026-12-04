"""Unit tests for src/middleware/agent_api_auth.py."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from src.middleware import agent_api_auth as mod
from src.middleware.agent_api_auth import (
    AgentApiAuthMiddleware,
    HandoffAccess,
    get_api_key_from_request,
    require_handoff_read,
    require_handoff_write,
    require_permission,
)

API_KEY = "sk_live_" + "a" * 40


def _db_with_candidates(candidates):
    db = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = candidates
    db.execute.return_value = result
    return db


def _record(stored=API_KEY, expires_at=None, **kw):
    return SimpleNamespace(id=uuid.uuid4(), api_key=f"enc::{stored}", expires_at=expires_at, last_used_at=None, **kw)


def _fake_decrypt(value):
    if not value.startswith("enc::"):
        raise ValueError("bad ciphertext")
    return value[5:]


def _request(headers=None, client_host="1.2.3.4", path="/api/v1/agent/chat", method="POST", state=None):
    return SimpleNamespace(
        headers=headers or {},
        client=SimpleNamespace(host=client_host) if client_host is not None else None,
        url=SimpleNamespace(path=path),
        method=method,
        state=state if state is not None else SimpleNamespace(),
        path_params={},
    )


def _db_gen(db):
    async def gen():
        yield db

    return gen


class TestExtractBearerToken:
    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            (None, None),
            ("", None),
            ("Bearer", None),
            ("Basic abc", None),
            ("Bearer a b", None),
            ("Bearer tok", "tok"),
            ("bearer tok", "tok"),
        ],
    )
    def test_extract(self, header, expected):
        assert AgentApiAuthMiddleware.extract_bearer_token(header) == expected


class TestValidateApiKey:
    async def test_rejects_bad_format_without_db_lookup(self):
        db = AsyncMock()
        assert await AgentApiAuthMiddleware.validate_api_key("", db) is None
        assert await AgentApiAuthMiddleware.validate_api_key("pk_nope", db) is None
        db.execute.assert_not_awaited()

    async def test_matches_record_and_updates_last_used(self):
        other = _record(stored="sk_live_other")
        broken = SimpleNamespace(id=uuid.uuid4(), api_key="garbage", expires_at=None)
        match = _record()
        db = _db_with_candidates([other, broken, match])
        with patch.object(mod, "decrypt_value", side_effect=_fake_decrypt):
            result = await AgentApiAuthMiddleware.validate_api_key(API_KEY, db)
        assert result is match
        assert match.last_used_at is not None
        db.commit.assert_awaited_once()
        assert other.last_used_at is None

    async def test_short_key_uses_whole_key_as_prefix(self):
        match = _record(stored="sk_short")
        db = _db_with_candidates([match])
        with patch.object(mod, "decrypt_value", side_effect=_fake_decrypt):
            assert await AgentApiAuthMiddleware.validate_api_key("sk_short", db) is match
        compiled = db.execute.await_args.args[0].compile()
        assert "sk_short" in compiled.params.values()

    async def test_no_match_returns_none(self):
        db = _db_with_candidates([_record(stored="sk_live_other")])
        with patch.object(mod, "decrypt_value", side_effect=_fake_decrypt):
            assert await AgentApiAuthMiddleware.validate_api_key(API_KEY, db) is None
        db.commit.assert_not_awaited()

    async def test_expired_key_rejected(self):
        expired = _record(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        db = _db_with_candidates([expired])
        with patch.object(mod, "decrypt_value", side_effect=_fake_decrypt):
            assert await AgentApiAuthMiddleware.validate_api_key(API_KEY, db) is None
        assert expired.last_used_at is None
        db.commit.assert_not_awaited()

    async def test_unexpired_key_accepted(self):
        record = _record(expires_at=datetime.now(UTC) + timedelta(days=1))
        db = _db_with_candidates([record])
        with patch.object(mod, "decrypt_value", side_effect=_fake_decrypt):
            assert await AgentApiAuthMiddleware.validate_api_key(API_KEY, db) is record


class TestEnforceRequestControls:
    async def test_ip_not_allowed(self):
        key = MagicMock()
        with patch.object(mod.AgentApiKeyService, "validate_ip_address", return_value=False) as ip:
            with pytest.raises(HTTPException) as exc:
                await AgentApiAuthMiddleware.enforce_request_controls(_request(client_host=None), key)
        assert exc.value.status_code == 403
        assert "IP address" in exc.value.detail
        ip.assert_called_once_with(key, "")

    async def test_origin_not_allowed(self):
        key = MagicMock()
        with (
            patch.object(mod.AgentApiKeyService, "validate_ip_address", return_value=True),
            patch.object(mod.AgentApiKeyService, "validate_origin", return_value=False) as origin,
        ):
            with pytest.raises(HTTPException) as exc:
                await AgentApiAuthMiddleware.enforce_request_controls(_request({"Origin": "https://evil"}), key)
        assert exc.value.status_code == 403
        assert "Origin" in exc.value.detail
        origin.assert_called_once_with(key, "https://evil")

    async def test_rate_limit_service_unavailable(self):
        with (
            patch.object(mod.AgentApiKeyService, "validate_ip_address", return_value=True),
            patch.object(mod.AgentApiKeyService, "validate_origin", return_value=True),
            patch.object(mod.AgentApiKeyService, "check_rate_limit", side_effect=RuntimeError("redis down")),
        ):
            with pytest.raises(HTTPException) as exc:
                await AgentApiAuthMiddleware.enforce_request_controls(_request(), MagicMock())
        assert exc.value.status_code == 503

    @pytest.mark.parametrize(
        ("error", "detail"), [("Too many per minute", "Too many per minute"), (None, "Rate limit exceeded")]
    )
    async def test_rate_limited(self, error, detail):
        with (
            patch.object(mod.AgentApiKeyService, "validate_ip_address", return_value=True),
            patch.object(mod.AgentApiKeyService, "validate_origin", return_value=True),
            patch.object(mod.AgentApiKeyService, "check_rate_limit", return_value=(False, error)),
        ):
            with pytest.raises(HTTPException) as exc:
                await AgentApiAuthMiddleware.enforce_request_controls(_request(), MagicMock())
        assert exc.value.status_code == 429
        assert exc.value.detail == detail
        assert exc.value.headers == {"Retry-After": "60"}

    async def test_allowed(self):
        key = MagicMock()
        with (
            patch.object(mod.AgentApiKeyService, "validate_ip_address", return_value=True),
            patch.object(mod.AgentApiKeyService, "validate_origin", return_value=True),
            patch.object(mod.AgentApiKeyService, "check_rate_limit", return_value=(True, None)) as rl,
        ):
            assert await AgentApiAuthMiddleware.enforce_request_controls(_request(), key) is None
        rl.assert_called_once_with(key)


class TestAuthenticateRequest:
    async def test_missing_header(self):
        with pytest.raises(HTTPException) as exc:
            await AgentApiAuthMiddleware.authenticate_request(_request())
        assert exc.value.status_code == 401
        assert exc.value.detail == "Authorization header is required"
        assert exc.value.headers == {"WWW-Authenticate": "Bearer"}

    async def test_malformed_header(self):
        with pytest.raises(HTTPException) as exc:
            await AgentApiAuthMiddleware.authenticate_request(_request({"Authorization": "Token abc"}))
        assert exc.value.status_code == 401
        assert "Invalid authorization format" in exc.value.detail

    async def test_invalid_key_closes_session(self):
        db = AsyncMock()
        with (
            patch.object(mod, "get_async_db", _db_gen(db)),
            patch.object(AgentApiAuthMiddleware, "validate_api_key", AsyncMock(return_value=None)),
        ):
            with pytest.raises(HTTPException) as exc:
                await AgentApiAuthMiddleware.authenticate_request(_request({"Authorization": f"Bearer {API_KEY}"}))
        assert exc.value.status_code == 401
        assert exc.value.detail == "Invalid or expired API key"
        db.close.assert_awaited_once()

    async def test_permission_denied(self):
        db = AsyncMock()
        record = SimpleNamespace(id=uuid.uuid4())
        with (
            patch.object(mod, "get_async_db", _db_gen(db)),
            patch.object(AgentApiAuthMiddleware, "validate_api_key", AsyncMock(return_value=record)),
            patch.object(AgentApiAuthMiddleware, "enforce_request_controls", AsyncMock()),
            patch.object(mod.AgentApiKeyService, "check_permission", return_value=False) as perm,
        ):
            with pytest.raises(HTTPException) as exc:
                await AgentApiAuthMiddleware.authenticate_request(
                    _request({"Authorization": f"Bearer {API_KEY}"}), "agent:execute"
                )
        assert exc.value.status_code == 403
        assert "agent:execute" in exc.value.detail
        perm.assert_called_once_with(record, "agent:execute")
        db.close.assert_awaited_once()

    async def test_success_stores_key_on_request_state(self):
        db = AsyncMock()
        record = SimpleNamespace(id=uuid.uuid4())
        request = _request({"Authorization": f"Bearer {API_KEY}"})
        enforce = AsyncMock()
        with (
            patch.object(mod, "get_async_db", _db_gen(db)),
            patch.object(AgentApiAuthMiddleware, "validate_api_key", AsyncMock(return_value=record)) as validate,
            patch.object(AgentApiAuthMiddleware, "enforce_request_controls", enforce),
            patch.object(mod.AgentApiKeyService, "check_permission", return_value=True),
        ):
            result = await AgentApiAuthMiddleware.authenticate_request(request, "chat")
        assert result is record
        assert request.state.api_key is record
        assert isinstance(request.state.start_time, float)
        validate.assert_awaited_once_with(API_KEY, db)
        enforce.assert_awaited_once_with(request, record)
        db.close.assert_awaited_once()

    async def test_require_permission_dependency_delegates(self):
        record = SimpleNamespace(id=uuid.uuid4())
        request = _request()
        dependency = require_permission("agent:execute")
        with patch.object(AgentApiAuthMiddleware, "authenticate_request", AsyncMock(return_value=record)) as auth:
            assert await dependency(request) is record
        auth.assert_awaited_once_with(request, "agent:execute")


class TestTrackRequestUsage:
    async def test_noop_without_authenticated_key(self):
        called = []

        async def gen():
            called.append(True)
            yield AsyncMock()

        with patch.object(mod, "get_async_db", gen):
            await AgentApiAuthMiddleware.track_request_usage(_request(), 200)
        assert called == []

    async def test_tracks_usage(self):
        db = AsyncMock()
        key = SimpleNamespace(id=uuid.uuid4())
        request = _request(state=SimpleNamespace(api_key=key, start_time=0.0))
        track = AsyncMock()
        with (
            patch.object(mod, "get_async_db", _db_gen(db)),
            patch.object(mod.AgentApiKeyService, "track_usage", track),
        ):
            await AgentApiAuthMiddleware.track_request_usage(request, 201, tokens_used=42, error_message=None)
        kwargs = track.await_args.kwargs
        assert kwargs["db"] is db
        assert kwargs["api_key_id"] == key.id
        assert kwargs["endpoint"] == "/api/v1/agent/chat"
        assert kwargs["method"] == "POST"
        assert kwargs["status_code"] == 201
        assert kwargs["tokens_used"] == 42
        assert kwargs["response_time_ms"] > 0
        db.close.assert_awaited_once()

    async def test_tracking_failure_is_swallowed_and_session_closed(self):
        db = AsyncMock()
        request = _request(state=SimpleNamespace(api_key=SimpleNamespace(id=uuid.uuid4())))
        with (
            patch.object(mod, "get_async_db", _db_gen(db)),
            patch.object(mod.AgentApiKeyService, "track_usage", AsyncMock(side_effect=RuntimeError("db"))),
        ):
            await AgentApiAuthMiddleware.track_request_usage(request, 500, error_message="boom")
        db.close.assert_awaited_once()


class TestDependencies:
    def test_get_api_key_from_request(self):
        key = object()
        assert get_api_key_from_request(_request(state=SimpleNamespace(api_key=key))) is key

    def test_get_api_key_from_request_missing(self):
        with pytest.raises(HTTPException) as exc:
            get_api_key_from_request(_request())
        assert exc.value.status_code == 401
        assert exc.value.headers == {"WWW-Authenticate": "Bearer"}

    async def test_handoff_read_and_write_for_account(self):
        access = HandoffAccess(uuid.uuid4())
        assert await require_handoff_read(access) is access
        assert await require_handoff_write(access) is access

    async def test_handoff_scoped_permissions(self):
        access = HandoffAccess(uuid.uuid4(), uuid.uuid4(), frozenset({"handoff:read", "*"}))
        assert await require_handoff_read(access) is access
        with pytest.raises(HTTPException) as exc:
            await require_handoff_write(access)
        assert exc.value.status_code == 403
        assert "handoff:write" in exc.value.detail
