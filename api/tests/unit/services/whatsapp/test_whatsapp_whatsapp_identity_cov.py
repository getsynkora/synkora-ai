"""WhatsApp sender identity: when it may be used, the Redis cache, and answers from the business's endpoint."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from src.services.whatsapp import whatsapp_identity as ident
from src.services.whatsapp import whatsapp_webhook_service as webhook_service


def _bot(**over):
    values = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "identity_widget_id": uuid.uuid4(),
        "identity_token_url": "https://shop.example/identity",
        "identity_token_headers": None,
        "app_secret": None,
    }
    values.update(over)
    return SimpleNamespace(**values)


@pytest.fixture(autouse=True)
def plain_secrets(monkeypatch):
    monkeypatch.setattr(ident, "decrypt_value", lambda value: value)
    monkeypatch.setattr(ident, "encrypt_value", lambda value: value)


def test_identity_usable_needs_configuration_and_a_secret(monkeypatch):
    monkeypatch.setattr(webhook_service, "platform_app_secret", lambda: None)
    assert ident.identity_usable(_bot(identity_token_url=None, app_secret="s")) is False
    assert ident.identity_usable(_bot(app_secret="s")) is True
    assert ident.identity_usable(_bot()) is False
    monkeypatch.setattr(webhook_service, "platform_app_secret", lambda: "platform-secret")
    assert ident.identity_usable(_bot()) is True


async def test_load_widget_returns_the_query_result():
    widget = object()
    result = MagicMock()
    result.scalar_one_or_none.return_value = widget
    db = AsyncMock()
    db.execute.return_value = result

    assert await ident._load_widget(_bot(), db) is widget
    db.execute.assert_awaited_once()


async def test_cache_helpers_do_nothing_without_redis():
    assert await ident._cache_get(None, "k") is None
    assert await ident._cache_set(None, "k", {"a": 1}, 60) is None
    assert await ident._cache_delete(None, "k") is None


async def test_cache_round_trip_with_str_and_bytes_values():
    redis = AsyncMock()
    await ident._cache_set(redis, "k", {"registered": False}, 60)
    redis.set.assert_awaited_once_with("k", json.dumps({"registered": False}), ex=60)

    redis.get.return_value = json.dumps({"registered": True})
    assert await ident._cache_get(redis, "k") == {"registered": True}
    redis.get.return_value = json.dumps({"registered": True}).encode()
    assert await ident._cache_get(redis, "k") == {"registered": True}
    redis.get.return_value = None
    assert await ident._cache_get(redis, "k") is None

    await ident._cache_delete(redis, "k")
    redis.delete.assert_awaited_once_with("k")


async def test_cache_set_skips_an_identity_that_is_about_to_expire():
    redis = AsyncMock()
    await ident._cache_set(redis, "k", {"a": 1}, 0)
    redis.set.assert_not_awaited()


async def test_cache_errors_never_stop_the_reply():
    redis = AsyncMock()
    redis.get.side_effect = ConnectionError("down")
    redis.set.side_effect = ConnectionError("down")
    redis.delete.side_effect = ConnectionError("down")

    assert await ident._cache_get(redis, "k") is None
    assert await ident._cache_set(redis, "k", {"a": 1}, 60) is None
    assert await ident._cache_delete(redis, "k") is None
    redis.set.assert_awaited_once()
    redis.delete.assert_awaited_once()


def _endpoint(monkeypatch, response=None, error=None):
    client = MagicMock()
    client.post = AsyncMock(return_value=response, side_effect=error)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=client)
    monkeypatch.setattr(ident, "mcp_http_client_factory", MagicMock(return_value=factory))
    return client, factory


async def test_request_identity_with_unreadable_headers_is_not_sent(monkeypatch):
    client, _factory = _endpoint(monkeypatch)
    assert await ident._request_identity(_bot(identity_token_headers="{not json"), "1555") is None
    client.post.assert_not_awaited()


async def test_request_identity_sends_extra_headers_and_returns_the_answer(monkeypatch):
    response = SimpleNamespace(status_code=200, json=lambda: {"registered": True, "user_id": "u1"})
    client, factory = _endpoint(monkeypatch, response)
    bot = _bot(identity_token_headers=json.dumps({"X-Api-Key": 42}))

    assert await ident._request_identity(bot, "1555") == {"registered": True, "user_id": "u1"}
    assert factory.call_args.kwargs["headers"] == {"Content-Type": "application/json", "X-Api-Key": "42"}
    client.post.assert_awaited_once_with("https://shop.example/identity", json={"phone": "1555"})


async def test_request_identity_answers_that_are_not_identities(monkeypatch):
    def not_json():
        raise ValueError("not json")

    _endpoint(monkeypatch, SimpleNamespace(status_code=200, json=not_json))
    assert await ident._request_identity(_bot(), "1555") is None

    _endpoint(monkeypatch, SimpleNamespace(status_code=200, json=lambda: ["a", "list"]))
    assert await ident._request_identity(_bot(), "1555") is None

    _endpoint(monkeypatch, SimpleNamespace(status_code=500, json=dict))
    assert await ident._request_identity(_bot(), "1555") is None

    _endpoint(monkeypatch, error=ConnectionError("unreachable"))
    assert await ident._request_identity(_bot(), "1555") is None


def test_verified_needs_a_user_id_and_a_string_token(monkeypatch):
    verify = MagicMock()
    monkeypatch.setattr(ident, "verify_user", verify)
    assert ident._verified(object(), {"identity_token": "t"}) is None
    assert ident._verified(object(), {"user_id": "u1", "identity_token": 5}) is None
    verify.assert_not_called()


def test_verified_rejects_a_token_that_fails_verification(monkeypatch):
    monkeypatch.setattr(ident, "verify_user", MagicMock(side_effect=HTTPException(status_code=401)))
    assert ident._verified(object(), {"user_id": "u1", "identity_token": "t"}) is None


def test_verified_returns_user_org_and_remaining_validity(monkeypatch):
    monkeypatch.setattr(ident.time, "time", lambda: 1000)
    verify = MagicMock(return_value={"organization_id": "org-1", "exp": 1600})
    monkeypatch.setattr(ident, "verify_user", verify)
    widget = object()

    assert ident._verified(widget, {"user_id": "u1", "identity_token": "t"}) == ("u1", "org-1", 600)
    verify.assert_called_once_with(widget, "u1", identity_token="t")


async def test_resolve_sender_never_looks_up_an_unsigned_sender():
    db = AsyncMock()
    identity = await ident.resolve_sender(_bot(app_secret="s"), "1555", db, signature_verified=False)
    assert identity == ident.SenderIdentity(configured=True)
    db.execute.assert_not_awaited()
