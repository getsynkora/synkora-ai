"""Coverage tests for the agent webhooks controller."""

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents import webhooks as wh
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.agent_webhook import AgentWebhook

TENANT_ID = uuid.uuid4()
NOW = datetime(2025, 1, 1, tzinfo=UTC)


def _res(scalar=None, scalars=None, rows=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = scalars or []
    result.all.return_value = rows or []
    return result


def _agent():
    return SimpleNamespace(id=uuid.uuid4(), slug="bot")


def _webhook(agent):
    return SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=agent.id,
        name="hook",
        provider="github",
        webhook_url="/api/webhooks/tok",
        is_active=True,
        event_types=["push"],
        config={"verify_signature": True},
        success_count=4,
        failure_count=1,
        last_triggered_at=None,
        created_at=NOW,
        updated_at=NOW,
    )


def _event(webhook_id):
    return SimpleNamespace(
        id=uuid.uuid4(),
        webhook_id=webhook_id,
        event_id="evt-1",
        event_type="push",
        status="success",
        parsed_data={"a": 1},
        error_message=None,
        retry_count=0,
        agent_execution_id=None,
        created_at=NOW,
    )


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(wh.router)
    app.include_router(wh.public_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4())
    with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)):
        yield TestClient(app)


class TestWebhookRateLimiter:
    async def test_incr_sets_ttl_on_first_hit_only(self):
        limiter = wh.WebhookRateLimiter()
        redis = AsyncMock()
        redis.incr.return_value = 1
        assert await limiter._incr_with_ttl(redis, "k", 60) == 1
        redis.expire.assert_awaited_once_with("k", 60)

        redis.expire.reset_mock()
        redis.incr.return_value = 2
        assert await limiter._incr_with_ttl(redis, "k", 60) == 2
        redis.expire.assert_not_awaited()

    async def test_not_limited(self):
        redis = AsyncMock()
        redis.get.side_effect = [b"1", None]
        with patch.object(wh, "get_redis_async", return_value=redis):
            assert await wh.WebhookRateLimiter().is_rate_limited("t") == (False, "")

    async def test_minute_limit(self):
        redis = AsyncMock()
        redis.get.return_value = b"2"
        with patch.object(wh, "get_redis_async", return_value=redis):
            limited, reason = await wh.WebhookRateLimiter(requests_per_minute=2).is_rate_limited("t")
        assert limited is True
        assert reason == "Rate limit exceeded: 2 requests per minute"

    async def test_hour_limit(self):
        redis = AsyncMock()
        redis.get.side_effect = [b"0", b"5"]
        with patch.object(wh, "get_redis_async", return_value=redis):
            limited, reason = await wh.WebhookRateLimiter(requests_per_hour=5).is_rate_limited("t")
        assert limited is True
        assert reason == "Rate limit exceeded: 5 requests per hour"

    async def test_fails_open_when_redis_down(self):
        with patch.object(wh, "get_redis_async", side_effect=ConnectionError("down")):
            assert await wh.WebhookRateLimiter().is_rate_limited("t") == (False, "")

    async def test_record_request_increments_both_windows(self):
        redis = AsyncMock()
        redis.incr.return_value = 1
        with patch.object(wh, "get_redis_async", return_value=redis):
            await wh.WebhookRateLimiter().record_request("t")
        assert [c.args[0] for c in redis.incr.await_args_list] == ["wh_rl_min:t", "wh_rl_hr:t"]
        assert [c.args for c in redis.expire.await_args_list] == [("wh_rl_min:t", 60), ("wh_rl_hr:t", 3600)]

    async def test_record_request_swallows_redis_errors(self):
        redis = AsyncMock()
        redis.incr.side_effect = ConnectionError("down")
        with patch.object(wh, "get_redis_async", return_value=redis):
            await wh.WebhookRateLimiter().record_request("t")
        redis.expire.assert_not_awaited()


class TestCreateWebhook:
    def _setup_refresh(self, db):
        async def _refresh(obj):
            obj.id = uuid.uuid4()
            obj.is_active = True
            obj.success_count = 0
            obj.failure_count = 0
            obj.created_at = NOW
            obj.updated_at = NOW

        db.refresh.side_effect = _refresh

    def test_agent_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        resp = client.post("/bot/webhooks", json={"name": "n", "provider": "github"})
        assert resp.status_code == 404

    def test_signature_provider_defaults_verification_on(self, client, db):
        agent = _agent()
        db.execute.side_effect = [_res(scalar=agent)]
        self._setup_refresh(db)
        with patch.object(wh, "encrypt_value", return_value="enc") as mock_encrypt:
            resp = client.post("/bot/webhooks", json={"name": "n", "provider": "github"})

        assert resp.status_code == 200
        body = resp.json()
        created = db.add.call_args.args[0]
        assert isinstance(created, AgentWebhook)
        assert created.secret == "enc"
        assert created.agent_id == agent.id
        assert created.retry_config == {"max_retries": 3, "retry_delay": 60}
        assert body["config"]["verify_signature"] is True
        assert body["config"]["secret"] == mock_encrypt.call_args.args[0]
        assert body["webhook_url"].startswith("/api/webhooks/")

    def test_custom_provider_defaults_verification_off(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent())]
        self._setup_refresh(db)
        with patch.object(wh, "encrypt_value", return_value="enc"):
            resp = client.post(
                "/bot/webhooks", json={"name": "n", "provider": "custom", "retry_config": {"max_retries": 1}}
            )
        assert resp.json()["config"]["verify_signature"] is False
        assert db.add.call_args.args[0].retry_config == {"max_retries": 1}

    def test_explicit_verify_flag_respected(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent())]
        self._setup_refresh(db)
        with patch.object(wh, "encrypt_value", return_value="enc"):
            resp = client.post(
                "/bot/webhooks", json={"name": "n", "provider": "github", "config": {"verify_signature": False}}
            )
        assert resp.json()["config"]["verify_signature"] is False


class TestListAndGet:
    def test_list_agent_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        assert client.get("/bot/webhooks").status_code == 404

    def test_list(self, client, db):
        agent = _agent()
        hook = _webhook(agent)
        db.execute.side_effect = [_res(scalar=agent), _res(scalars=[hook])]
        resp = client.get("/bot/webhooks")
        assert resp.status_code == 200
        assert [w["id"] for w in resp.json()] == [str(hook.id)]

    def test_get_agent_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        resp = client.get(f"/bot/webhooks/{uuid.uuid4()}")
        assert resp.json()["detail"] == "Agent not found"

    def test_get_webhook_not_found(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent()), _res()]
        resp = client.get(f"/bot/webhooks/{uuid.uuid4()}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Webhook not found"

    def test_get(self, client, db):
        agent = _agent()
        hook = _webhook(agent)
        db.execute.side_effect = [_res(scalar=agent), _res(scalar=hook)]
        resp = client.get(f"/bot/webhooks/{hook.id}")
        assert resp.status_code == 200
        assert resp.json()["success_count"] == 4


class TestUpdateDelete:
    def test_update_agent_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        assert client.patch(f"/bot/webhooks/{uuid.uuid4()}", json={}).status_code == 404

    def test_update_webhook_not_found(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent()), _res()]
        resp = client.patch(f"/bot/webhooks/{uuid.uuid4()}", json={"name": "x"})
        assert resp.json()["detail"] == "Webhook not found"

    def test_update_only_sets_provided_fields(self, client, db):
        agent = _agent()
        hook = _webhook(agent)
        db.execute.side_effect = [_res(scalar=agent), _res(scalar=hook)]
        resp = client.patch(f"/bot/webhooks/{hook.id}", json={"name": "renamed", "is_active": False})
        assert resp.status_code == 200
        assert hook.name == "renamed"
        assert hook.is_active is False
        assert hook.event_types == ["push"]
        assert resp.json()["name"] == "renamed"
        db.commit.assert_awaited_once()

    def test_delete_agent_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        assert client.delete(f"/bot/webhooks/{uuid.uuid4()}").status_code == 404

    def test_delete_webhook_not_found(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent()), _res()]
        assert client.delete(f"/bot/webhooks/{uuid.uuid4()}").status_code == 404
        db.delete.assert_not_awaited()

    def test_delete(self, client, db):
        agent = _agent()
        hook = _webhook(agent)
        db.execute.side_effect = [_res(scalar=agent), _res(scalar=hook)]
        resp = client.delete(f"/bot/webhooks/{hook.id}")
        assert resp.json() == {"message": "Webhook deleted"}
        db.delete.assert_awaited_once_with(hook)


class TestReceiveWebhook:
    @pytest.fixture
    def limiter(self):
        limiter = MagicMock()
        limiter.is_rate_limited = AsyncMock(return_value=(False, ""))
        limiter.record_request = AsyncMock()
        with patch.object(wh, "webhook_rate_limiter", limiter):
            yield limiter

    def test_rate_limited(self, client, db, limiter):
        limiter.is_rate_limited.return_value = (True, "too many")
        resp = client.post("/api/webhooks/tok", json={})
        assert resp.status_code == 429
        assert resp.json()["detail"] == "too many"
        limiter.record_request.assert_not_awaited()

    def test_unknown_token(self, client, db, limiter):
        db.execute.side_effect = [_res()]
        resp = client.post("/api/webhooks/tok", json={"a": 1})
        assert resp.status_code == 404
        limiter.record_request.assert_awaited_once_with("tok")

    def test_empty_body(self, client, db, limiter):
        db.execute.side_effect = [_res(scalar=_webhook(_agent()))]
        resp = client.post("/api/webhooks/tok", content=b"")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Empty request body"

    def test_invalid_json(self, client, db, limiter):
        db.execute.side_effect = [_res(scalar=_webhook(_agent()))]
        resp = client.post("/api/webhooks/tok", content=b"{nope", headers={"content-type": "application/json"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid JSON payload"

    def test_form_without_payload_field(self, client, db, limiter):
        db.execute.side_effect = [_res(scalar=_webhook(_agent()))]
        resp = client.post(
            "/api/webhooks/tok", content=b"other=1", headers={"content-type": "application/x-www-form-urlencoded"}
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid JSON payload"

    def test_json_payload_processed(self, client, db, limiter):
        hook = _webhook(_agent())
        db.execute.side_effect = [_res(scalar=hook)]
        with patch.object(wh, "WebhookProcessor") as mock_proc:
            mock_proc.return_value.process_webhook = AsyncMock(return_value={"status": "ok"})
            resp = client.post("/api/webhooks/tok", json={"a": 1}, headers={"X-Custom": "V"})

        assert resp.json() == {"status": "ok"}
        mock_proc.assert_called_once_with(db)
        kwargs = mock_proc.return_value.process_webhook.await_args.kwargs
        assert kwargs["webhook"] is hook
        assert kwargs["payload_dict"] == {"a": 1}
        assert kwargs["headers"]["x-custom"] == "V"

    def test_form_encoded_payload_processed(self, client, db, limiter):
        db.execute.side_effect = [_res(scalar=_webhook(_agent()))]
        body = urlencode({"payload": json.dumps({"ref": "main"})}).encode()
        with patch.object(wh, "WebhookProcessor") as mock_proc:
            mock_proc.return_value.process_webhook = AsyncMock(return_value={"status": "ok"})
            resp = client.post(
                "/api/webhooks/tok", content=body, headers={"content-type": "application/x-www-form-urlencoded"}
            )
        assert resp.status_code == 200
        kwargs = mock_proc.return_value.process_webhook.await_args.kwargs
        assert kwargs["payload_dict"] == {"ref": "main"}
        assert kwargs["payload"] == body


class TestEvents:
    def test_list_agent_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        assert client.get(f"/bot/webhooks/{uuid.uuid4()}/events").status_code == 404

    def test_list_webhook_not_found(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent()), _res()]
        assert client.get(f"/bot/webhooks/{uuid.uuid4()}/events").status_code == 404

    def test_list_with_status_filter(self, client, db):
        agent = _agent()
        hook = _webhook(agent)
        event = _event(hook.id)
        db.execute.side_effect = [_res(scalar=agent), _res(scalar=hook), _res(scalars=[event])]
        resp = client.get(f"/bot/webhooks/{hook.id}/events", params={"status_filter": "success", "limit": 5})
        assert resp.status_code == 200
        assert resp.json()[0]["event_id"] == "evt-1"
        assert "agent_webhook_events.status =" in str(db.execute.call_args_list[2].args[0])

    def test_list_without_filter(self, client, db):
        agent = _agent()
        hook = _webhook(agent)
        db.execute.side_effect = [_res(scalar=agent), _res(scalar=hook), _res(scalars=[])]
        resp = client.get(f"/bot/webhooks/{hook.id}/events")
        assert resp.json() == []
        assert "agent_webhook_events.status =" not in str(db.execute.call_args_list[2].args[0])

    def test_delete_event_agent_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        resp = client.delete(f"/bot/webhooks/{uuid.uuid4()}/events/{uuid.uuid4()}")
        assert resp.json()["detail"] == "Agent not found"

    def test_delete_event_webhook_not_found(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent()), _res()]
        resp = client.delete(f"/bot/webhooks/{uuid.uuid4()}/events/{uuid.uuid4()}")
        assert resp.json()["detail"] == "Webhook not found"

    def test_delete_event_not_found(self, client, db):
        agent = _agent()
        db.execute.side_effect = [_res(scalar=agent), _res(scalar=_webhook(agent)), _res()]
        resp = client.delete(f"/bot/webhooks/{uuid.uuid4()}/events/{uuid.uuid4()}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Event not found"

    def test_delete_event(self, client, db):
        agent = _agent()
        hook = _webhook(agent)
        event = _event(hook.id)
        db.execute.side_effect = [_res(scalar=agent), _res(scalar=hook), _res(scalar=event)]
        resp = client.delete(f"/bot/webhooks/{hook.id}/events/{event.id}")
        assert resp.json() == {"message": "Event deleted"}
        db.delete.assert_awaited_once_with(event)
        db.commit.assert_awaited_once()


class TestStats:
    def test_agent_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        assert client.get(f"/bot/webhooks/{uuid.uuid4()}/stats").status_code == 404

    def test_webhook_not_found(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent()), _res()]
        assert client.get(f"/bot/webhooks/{uuid.uuid4()}/stats").status_code == 404

    def test_stats(self, client, db):
        agent = _agent()
        hook = _webhook(agent)
        db.execute.side_effect = [_res(scalar=agent), _res(scalar=hook), _res(rows=[("success", 4), ("failed", 1)])]
        resp = client.get(f"/bot/webhooks/{hook.id}/stats")
        assert resp.status_code == 200
        assert resp.json() == {
            "webhook_id": str(hook.id),
            "success_count": 4,
            "failure_count": 1,
            "last_triggered_at": None,
            "event_status_counts": {"success": 4, "failed": 1},
        }
