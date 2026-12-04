"""Additional coverage tests for the KB Slack webhook controller."""

import hashlib
import hmac
import json
import time
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.controllers.kb_webhooks import _get_slack_data_source, public_router

MOD = "src.controllers.kb_webhooks"
SECRET = "signing-secret"


def _sign(body: bytes, timestamp: str, secret: str = SECRET) -> str:
    base = f"v0:{timestamp}:{body.decode()}".encode()
    return "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()


def _ds(secret=SECRET):
    ds = MagicMock()
    ds.tenant_id = uuid.uuid4()
    ds.config = {"signing_secret": secret}
    return ds


def _session_factory(candidates):
    result = MagicMock()
    result.scalars.return_value.all.return_value = candidates
    session = AsyncMock()
    session.execute.return_value = result
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=cm)


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(public_router)
    return TestClient(app)


def _post(client, body: bytes):
    timestamp = str(int(time.time()))
    return client.post(
        "/api/webhooks/kb/9/slack",
        content=body,
        headers={"X-Slack-Signature": _sign(body, timestamp), "X-Slack-Request-Timestamp": timestamp},
    )


class TestWebhook:
    def test_invalid_json_body_is_400(self, client):
        with (
            patch(f"{MOD}._get_slack_data_source", new=AsyncMock(return_value=_ds())),
            patch(f"{MOD}.reveal_secret", side_effect=lambda s: s),
        ):
            response = _post(client, b"not json")

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid JSON"

    def test_enqueue_failure_still_returns_ok(self, client):
        body = json.dumps(
            {"type": "event_callback", "event": {"type": "message", "text": "hi", "channel": "C1", "ts": "1.0"}}
        ).encode()
        producer = MagicMock()
        producer.push = AsyncMock(side_effect=RuntimeError("redis down"))
        ds = _ds()

        with (
            patch(f"{MOD}._get_slack_data_source", new=AsyncMock(return_value=ds)),
            patch(f"{MOD}.reveal_secret", side_effect=lambda s: s),
            patch(f"{MOD}._producer", producer),
        ):
            response = _post(client, body)

        # Slack retries on non-2xx, so a queue failure must not surface as an error.
        assert response.status_code == 200
        assert response.json() == {"ok": True}
        producer.push.assert_awaited_once()
        kwargs = producer.push.await_args.kwargs
        assert kwargs["kb_id"] == 9
        assert kwargs["tenant_id"] == str(ds.tenant_id)
        assert kwargs["source_type"] == "slack"
        assert len(kwargs["documents"]) == 1


class TestGetSlackDataSource:
    async def test_no_candidates_is_404(self):
        with patch(f"{MOD}.get_async_session_factory", return_value=_session_factory([])):
            with pytest.raises(HTTPException) as exc:
                await _get_slack_data_source(9, b"{}", "1", "v0=x")

        assert exc.value.status_code == 404

    async def test_picks_source_whose_secret_verifies(self):
        body, timestamp = b'{"a":1}', str(int(time.time()))
        first, second = _ds("other-secret"), _ds(SECRET)

        with (
            patch(f"{MOD}.get_async_session_factory", return_value=_session_factory([first, second])),
            patch(f"{MOD}.reveal_secret", side_effect=lambda s: s),
        ):
            chosen = await _get_slack_data_source(9, body, timestamp, _sign(body, timestamp))

        assert chosen is second

    async def test_falls_back_to_first_when_none_verify(self):
        first, second = _ds("a"), _ds("b")

        with (
            patch(f"{MOD}.get_async_session_factory", return_value=_session_factory([first, second])),
            patch(f"{MOD}.reveal_secret", side_effect=lambda s: s),
        ):
            chosen = await _get_slack_data_source(9, b"{}", "1", "v0=bad")

        assert chosen is first
