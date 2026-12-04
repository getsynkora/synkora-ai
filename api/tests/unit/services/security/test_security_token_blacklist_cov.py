"""Unit tests for the Redis-backed token blacklist service (Redis is mocked)."""

import hashlib
import json
import uuid
from unittest.mock import MagicMock, patch

import pytest

from src.config import settings
from src.services.security import token_blacklist as tb
from src.services.security.token_blacklist import TokenBlacklistService


@pytest.fixture
def redis():
    return MagicMock()


@pytest.fixture
def service(redis):
    svc = TokenBlacklistService()
    svc._redis = redis
    return svc


@pytest.fixture
def broken():
    svc = TokenBlacklistService()
    svc._redis = MagicMock()
    for name in ("setex", "exists", "incr", "expire", "get", "delete", "set"):
        getattr(svc._redis, name).side_effect = ConnectionError("redis down")
    return svc


ACCOUNT = uuid.UUID("11111111-1111-1111-1111-111111111111")


class TestRedisProperty:
    def test_lazy_loads_connection_once(self):
        svc = TokenBlacklistService()
        client = MagicMock()
        with patch("src.config.redis.get_redis", return_value=client) as get_redis:
            assert svc.redis is client
            assert svc.redis is client
        get_redis.assert_called_once_with()

    def test_singleton_accessor(self):
        assert tb.get_token_blacklist_service() is tb._token_blacklist_service
        assert isinstance(tb.get_token_blacklist_service(), TokenBlacklistService)


class TestBlacklistToken:
    def test_hash_token_is_sha256(self):
        assert TokenBlacklistService._hash_token("abc") == hashlib.sha256(b"abc").hexdigest()

    def test_blacklist_with_explicit_expiry(self, service, redis):
        assert service.blacklist_token("tok", 120) is True
        key = f"token:blacklist:{hashlib.sha256(b'tok').hexdigest()}"
        redis.setex.assert_called_once_with(key, 120, "1")

    def test_blacklist_defaults_to_access_expiry_plus_buffer(self, service, redis):
        assert service.blacklist_token("tok") is True
        assert redis.setex.call_args.args[1] == settings.jwt_access_token_expires + 60

    def test_blacklist_returns_false_on_redis_error(self, broken):
        assert broken.blacklist_token("tok") is False

    def test_is_blacklisted_true_and_false(self, service, redis):
        redis.exists.return_value = 1
        assert service.is_blacklisted("tok") is True
        redis.exists.return_value = 0
        assert service.is_blacklisted("tok") is False
        redis.exists.assert_called_with(f"token:blacklist:{hashlib.sha256(b'tok').hexdigest()}")

    def test_is_blacklisted_fails_closed(self, broken):
        assert broken.is_blacklisted("tok") is True


class TestAccountTokenVersion:
    def test_blacklist_all_increments_version(self, service, redis):
        assert service.blacklist_all_account_tokens(ACCOUNT) is True
        key = f"account:tokens:{ACCOUNT}:version"
        redis.incr.assert_called_once_with(key)
        redis.expire.assert_called_once_with(key, settings.jwt_refresh_token_expires + 3600)

    def test_blacklist_all_returns_false_on_error(self, broken):
        assert broken.blacklist_all_account_tokens(ACCOUNT) is False

    def test_get_version_parses_value(self, service, redis):
        redis.get.return_value = b"7"
        assert service.get_account_token_version(ACCOUNT) == 7
        redis.get.assert_called_once_with(f"account:tokens:{ACCOUNT}:version")

    def test_get_version_defaults_to_zero(self, service, redis):
        redis.get.return_value = None
        assert service.get_account_token_version(ACCOUNT) == 0

    def test_get_version_fails_closed(self, broken):
        assert broken.get_account_token_version(ACCOUNT) == -1


class TestRefreshTokenFamily:
    def test_store_family(self, service, redis):
        assert service.store_refresh_token_family(ACCOUNT, "fam", "hash") is True
        redis.setex.assert_called_once_with(f"refresh:family:{ACCOUNT}:fam", settings.jwt_refresh_token_expires, "hash")

    def test_store_family_error(self, broken):
        assert broken.store_refresh_token_family(ACCOUNT, "fam", "hash") is False

    def test_validate_family_missing(self, service, redis):
        redis.get.return_value = None
        assert service.validate_refresh_token_family(ACCOUNT, "fam", "hash") is False

    def test_validate_family_bytes_match(self, service, redis):
        redis.get.return_value = b"hash"
        assert service.validate_refresh_token_family(ACCOUNT, "fam", "hash") is True
        redis.get.assert_called_once_with(f"refresh:family:{ACCOUNT}:fam")

    def test_validate_family_str_mismatch(self, service, redis):
        redis.get.return_value = "other"
        assert service.validate_refresh_token_family(ACCOUNT, "fam", "hash") is False

    def test_validate_family_error(self, broken):
        assert broken.validate_refresh_token_family(ACCOUNT, "fam", "hash") is False

    def test_invalidate_family_deletes_family_and_timestamp(self, service, redis):
        assert service.invalidate_refresh_token_family(ACCOUNT, "fam") is True
        deleted = [c.args[0] for c in redis.delete.call_args_list]
        assert deleted == [f"refresh:family:{ACCOUNT}:fam", f"session:created:{ACCOUNT}:fam"]

    def test_invalidate_family_error(self, broken):
        assert broken.invalidate_refresh_token_family(ACCOUNT, "fam") is False


class TestSessionState:
    def test_store_created_at(self, service, redis):
        assert service.store_session_created_at(ACCOUNT, "fam", 123.5) is True
        redis.set.assert_called_once_with(
            f"session:created:{ACCOUNT}:fam", "123.5", ex=settings.jwt_refresh_token_expires, nx=True
        )

    def test_store_created_at_error(self, broken):
        assert broken.store_session_created_at(ACCOUNT, "fam", 1.0) is False

    def test_get_created_at(self, service, redis):
        redis.get.return_value = b"123.5"
        assert service.get_session_created_at(ACCOUNT, "fam") == 123.5
        redis.get.return_value = None
        assert service.get_session_created_at(ACCOUNT, "fam") is None

    def test_get_created_at_error(self, broken):
        assert broken.get_session_created_at(ACCOUNT, "fam") is None

    def test_store_and_get_metadata(self, service, redis):
        assert service.store_session_metadata(ACCOUNT, "fam", ip_address="1.2.3.4", user_agent="UA") is True
        key, payload = redis.set.call_args.args
        assert key == f"session:meta:{ACCOUNT}:fam"
        assert json.loads(payload) == {"ip_address": "1.2.3.4", "user_agent": "UA"}
        assert redis.set.call_args.kwargs == {"ex": settings.jwt_refresh_token_expires, "nx": True}

        redis.get.return_value = payload.encode()
        assert service.get_session_metadata(ACCOUNT, "fam") == {"ip_address": "1.2.3.4", "user_agent": "UA"}
        redis.get.return_value = payload
        assert service.get_session_metadata(ACCOUNT, "fam")["user_agent"] == "UA"
        redis.get.return_value = None
        assert service.get_session_metadata(ACCOUNT, "fam") == {}

    def test_metadata_errors(self, broken):
        assert broken.store_session_metadata(ACCOUNT, "fam", ip_address="x") is False
        assert broken.get_session_metadata(ACCOUNT, "fam") == {}
