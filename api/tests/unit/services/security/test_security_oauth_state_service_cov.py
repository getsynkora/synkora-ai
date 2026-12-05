"""Unit tests for the Redis-backed OAuth state service (Redis is mocked)."""

import json
from unittest.mock import MagicMock, patch

import pytest

from src.services.security import oauth_state_service as oss
from src.services.security.oauth_state_service import (
    OAUTH_STATE_TTL_SECONDS,
    OAuthStateService,
    create_oauth_state,
    get_oauth_state,
    update_oauth_state,
)


@pytest.fixture
def redis():
    client = MagicMock()
    with patch.object(oss, "get_redis", return_value=client):
        yield client


@pytest.fixture
def no_redis():
    with patch.object(oss, "get_redis", side_effect=ConnectionError("redis down")):
        yield


class TestStoreState:
    def test_generate_state_is_random_urlsafe(self):
        first, second = OAuthStateService.generate_state(), OAuthStateService.generate_state()
        assert first != second
        assert len(first) >= 43

    def test_store_state_sets_ttl_and_timestamp(self, redis):
        data = {"provider": "github"}
        assert OAuthStateService.store_state("state-token", data) is True
        key, ttl, payload = redis.setex.call_args.args
        assert key == "oauth:state:state-token"
        assert ttl == OAUTH_STATE_TTL_SECONDS
        stored = json.loads(payload)
        assert stored["provider"] == "github"
        assert "_created_at" in stored

    def test_store_state_returns_false_on_error(self, no_redis):
        assert OAuthStateService.store_state("state-token", {}) is False


class TestRetrieveState:
    def test_retrieve_consumes_by_default(self, redis):
        redis.getdel.return_value = json.dumps({"a": 1})
        assert OAuthStateService.retrieve_state("state-token") == {"a": 1}
        redis.getdel.assert_called_once_with("oauth:state:state-token")
        redis.get.assert_not_called()

    def test_retrieve_without_delete_peeks(self, redis):
        redis.get.return_value = b'{"a": 2}'
        assert get_oauth_state("state-token", delete=False) == {"a": 2}
        redis.getdel.assert_not_called()

    def test_retrieve_missing_returns_none(self, redis):
        redis.getdel.return_value = None
        assert get_oauth_state("state-token") is None

    def test_retrieve_bad_json_returns_none(self, redis):
        redis.getdel.return_value = "not json"
        assert OAuthStateService.retrieve_state("state-token") is None

    def test_retrieve_error_returns_none(self, no_redis):
        assert OAuthStateService.retrieve_state("state-token") is None


class TestValidateAndDelete:
    def test_validate_state(self, redis):
        redis.exists.return_value = 1
        assert OAuthStateService.validate_state("s") is True
        redis.exists.return_value = 0
        assert OAuthStateService.validate_state("s") is False
        redis.exists.assert_called_with("oauth:state:s")

    def test_validate_state_error(self, no_redis):
        assert OAuthStateService.validate_state("s") is False

    def test_delete_state(self, redis):
        redis.delete.return_value = 1
        assert OAuthStateService.delete_state("s") is True
        redis.delete.return_value = 0
        assert OAuthStateService.delete_state("s") is False
        redis.delete.assert_called_with("oauth:state:s")

    def test_delete_state_error(self, no_redis):
        assert OAuthStateService.delete_state("s") is False


class TestCreateAndUpdate:
    def test_create_returns_generated_token(self, redis):
        state = create_oauth_state({"k": "v"})
        assert state
        assert redis.setex.call_args.args[0] == f"oauth:state:{state}"

    def test_create_returns_none_when_storage_fails(self, no_redis):
        assert create_oauth_state({"k": "v"}) is None

    def test_update_merges_and_writes_atomically(self, redis):
        redis.get.return_value = json.dumps({"a": 1, "b": 2})
        redis.eval.return_value = b"old"
        assert update_oauth_state("state-token", {"b": 3, "code_verifier": "cv"}) is True
        script, numkeys, key, merged = redis.eval.call_args.args
        assert "SETEX" in script
        assert numkeys == 1
        assert key == "oauth:state:state-token"
        assert json.loads(merged) == {"a": 1, "b": 3, "code_verifier": "cv"}

    def test_update_missing_state(self, redis):
        redis.get.return_value = None
        assert update_oauth_state("state-token", {"x": 1}) is False
        redis.eval.assert_not_called()

    def test_update_expired_during_write(self, redis):
        redis.get.return_value = "{}"
        redis.eval.return_value = None
        assert update_oauth_state("state-token", {"x": 1}) is False

    def test_update_error(self, no_redis):
        assert update_oauth_state("state-token", {"x": 1}) is False
