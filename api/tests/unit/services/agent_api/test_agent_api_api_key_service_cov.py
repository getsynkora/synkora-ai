"""Additional unit tests for src/services/agent_api/api_key_service.py (Redis mocked)."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.services.agent_api import api_key_service as mod
from src.services.agent_api.api_key_service import AgentApiKeyService


def _key(**kw):
    defaults = {
        "id": "key-1",
        "allowed_origins": None,
        "permissions": None,
        "rate_limit_per_minute": 10,
        "rate_limit_per_hour": 100,
        "rate_limit_per_day": 1000,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


class TestRedisClient:
    def test_returns_shared_client(self):
        redis = MagicMock()
        with patch("src.config.redis.get_redis", return_value=redis):
            assert mod._get_redis_client() is redis

    def test_missing_redis_fails_closed(self):
        with patch("src.config.redis.get_redis", return_value=None):
            with pytest.raises(RuntimeError, match="temporarily unavailable"):
                mod._get_redis_client()

    def test_redis_errors_fail_closed(self):
        with patch("src.config.redis.get_redis", side_effect=ConnectionError("refused")):
            with pytest.raises(RuntimeError, match="temporarily unavailable"):
                mod._get_redis_client()


class TestValidateOrigin:
    @pytest.mark.parametrize("origin", ["ftp://app.example.com", "https://bad_host.example.com"])
    def test_malformed_request_origins_are_rejected(self, origin):
        assert AgentApiKeyService.validate_origin(_key(allowed_origins=["app.example.com"]), origin) is False

    def test_malformed_allowlist_entries_are_skipped(self):
        key = _key(allowed_origins=["ftp://app.example.com", "bad_host.example.com", "https://app.example.com"])
        assert AgentApiKeyService.validate_origin(key, "https://app.example.com") is True
        only_bad = _key(allowed_origins=["ftp://app.example.com", "bad_host.example.com"])
        assert AgentApiKeyService.validate_origin(only_bad, "https://app.example.com") is False


class TestPermissionsAndRateLimit:
    def test_key_without_permissions_is_denied(self):
        assert AgentApiKeyService.check_permission(_key(permissions=None), "chat") is False
        assert AgentApiKeyService.check_permission(_key(permissions=[]), "chat") is False

    def test_invalid_quota_response_fails_closed(self):
        redis = MagicMock()
        redis.eval.return_value = 9
        with pytest.raises(RuntimeError, match="Invalid quota response"):
            AgentApiKeyService._check_rate_limit_redis(redis, "key-1", 1000.0, _key())

    def test_rate_limit_uses_redis_client(self):
        redis = MagicMock()
        redis.eval.return_value = 2
        with patch.object(mod, "_get_redis_client", return_value=redis):
            allowed, message = AgentApiKeyService.check_rate_limit(_key())
        assert allowed is False
        assert message == "Rate limit exceeded: 100 requests per hour"
        args = redis.eval.call_args.args
        assert args[2:5] == ("api_rate:key-1:minute", "api_rate:key-1:hour", "api_rate:key-1:day")
