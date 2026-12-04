"""
KB real-time ingestion webhooks.

Slack sends workspace events here when a DataSource (with knowledge_base_id set)
has the Slack integration configured.  The endpoint:
  1. Validates Slack's HMAC-SHA256 signature
  2. Responds to URL verification challenges
  3. Enqueues message events to the KB Redis Stream for async processing

Route: POST /api/webhooks/kb/{kb_id}/slack

No auth middleware — Slack signs every request; we verify the signature.
"""

import hashlib
import hmac
import json
import logging
import time
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Path, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import select

from src.core.database import get_async_session_factory
from src.models.data_source import DataSource, DataSourceStatus, DataSourceType
from src.models.knowledge_base import KnowledgeBase
from src.services.company_brain.ingestion.stream_producer import StreamProducer
from src.services.data_sources.config_secrets import reveal_secret

logger = logging.getLogger(__name__)

public_router = APIRouter(prefix="/api/webhooks/kb", tags=["kb-webhooks"])

_producer = StreamProducer()

# Slack event types we ingest
_INGEST_EVENTS = {
    "message",
    "message.channels",
    "message.groups",
    "message.im",
    "message.mpim",
}


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------


@public_router.post("/{kb_id}/slack", status_code=200)
async def slack_events_webhook(
    kb_id: int = Path(..., description="KnowledgeBase ID"),
    request: Request = None,
    x_slack_signature: str = Header(None, alias="X-Slack-Signature"),
    x_slack_request_timestamp: str = Header(None, alias="X-Slack-Request-Timestamp"),
) -> Any:
    """
    Receive Slack Events API webhooks and enqueue them into the KB ingestion stream.

    The DataSource must have `knowledge_base_id = kb_id` and an active Slack type.
    """
    raw_body = await request.body()

    # 1. Verify timestamp (prevent replay: reject if > 5 min old)
    _verify_timestamp(x_slack_request_timestamp)

    # 2. Look up the same-tenant Slack data source whose signing secret signed this request
    ds = await _get_slack_data_source(kb_id, raw_body, x_slack_request_timestamp, x_slack_signature)
    signing_secret = _extract_signing_secret(ds)
    tenant_id = str(ds.tenant_id)

    # 3. Verify HMAC signature
    _verify_signature(raw_body, x_slack_request_timestamp, x_slack_signature, signing_secret)

    # 4. Parse body
    try:
        body: dict = json.loads(raw_body)
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON")

    # 5. URL verification challenge
    if body.get("type") == "url_verification":
        return JSONResponse({"challenge": body.get("challenge", "")})

    # 6. Event callback
    if body.get("type") == "event_callback":
        event = body.get("event", {})
        event_type = event.get("type", "")

        # Ignore bot messages
        if event.get("bot_id") or event.get("subtype") == "bot_message":
            return {"ok": True}

        if event_type in _INGEST_EVENTS or event_type == "message":
            doc = _slack_event_to_document(body, event, tenant_id)
            if doc:
                try:
                    await _producer.push(
                        kb_id=kb_id,
                        tenant_id=tenant_id,
                        source_type="slack",
                        documents=[doc],
                    )
                    logger.debug(
                        "Queued Slack event ts=%s channel=%s kb_id=%d",
                        event.get("ts"),
                        event.get("channel"),
                        kb_id,
                    )
                except Exception as exc:
                    logger.error("Failed to enqueue Slack event: %s", exc)
                    # Return 200 anyway — Slack retries on non-2xx causing noise

    return {"ok": True}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _verify_timestamp(timestamp: str | None) -> None:
    if not timestamp:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing X-Slack-Request-Timestamp")
    try:
        ts = int(timestamp)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid timestamp")
    if abs(time.time() - ts) > 300:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Request timestamp too old")


def _verify_signature(
    body: bytes,
    timestamp: str | None,
    signature: str | None,
    signing_secret: str,
) -> None:
    if not signature or not timestamp:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing Slack signature headers")

    sig_basestring = f"v0:{timestamp}:{body.decode('utf-8', errors='replace')}".encode()
    expected = "v0=" + hmac.new(signing_secret.encode(), sig_basestring, hashlib.sha256).hexdigest()  # type: ignore[attr-defined]

    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Slack signature")


async def _get_slack_data_source(kb_id: int, body: bytes, timestamp: str | None, signature: str | None) -> DataSource:
    """Return the active Slack DataSource of this KB whose signing secret signed the request.

    SECURITY: only data sources owned by the KB's tenant are candidates — a data source
    of another tenant pointing at this kb_id must never authenticate (with its own
    signing secret) events into this KB. When several same-tenant sources exist, the
    one whose secret verifies is chosen; if none does, the first is returned and the
    caller's signature check rejects the request.
    """
    factory = get_async_session_factory()
    async with factory() as session:
        result = await session.execute(
            select(DataSource)
            .join(KnowledgeBase, KnowledgeBase.id == DataSource.knowledge_base_id)
            .where(
                DataSource.knowledge_base_id == kb_id,
                DataSource.tenant_id == KnowledgeBase.tenant_id,
                DataSource.type == DataSourceType.SLACK,
                DataSource.status == DataSourceStatus.ACTIVE,
            )
            .order_by(DataSource.id)
        )
        candidates = list(result.scalars().all())

    if not candidates:
        logger.warning("No active Slack data source for kb_id=%d", kb_id)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Slack data source not found for this knowledge base"
        )

    for ds in candidates:
        try:
            _verify_signature(body, timestamp, signature, _extract_signing_secret(ds))
            return ds
        except HTTPException:
            continue
    return candidates[0]


def _extract_signing_secret(ds: DataSource) -> str:
    """Plaintext signing secret; handles encrypted values and legacy plaintext."""
    cfg = ds.config or {}
    secret_raw = cfg.get("signing_secret_encrypted") or cfg.get("signing_secret")
    if not secret_raw or not isinstance(secret_raw, str):
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Signing secret not configured")
    return reveal_secret(secret_raw)


def _slack_event_to_document(body: dict, event: dict, tenant_id: str) -> dict | None:
    """Convert a Slack event payload to an ingestion document."""
    text = event.get("text", "") or ""
    ts = event.get("ts", "") or ""
    channel = event.get("channel", "") or ""
    user = event.get("user", "") or ""
    thread_ts = event.get("thread_ts") or ts

    if not text.strip():
        return None

    doc_id = f"slack_{channel}_{thread_ts}"

    return {
        "id": doc_id,
        "external_id": f"{channel}_{ts}",
        "title": f"Slack #{channel}",
        "content": text,
        "content_type": "text",
        "external_url": "",
        "metadata": {
            "source": "slack",
            "type": "message",
            "channel": channel,
            "user": user,
            "ts": ts,
            "thread_ts": thread_ts,
            "team": body.get("team_id", ""),
            "tenant_id": tenant_id,
        },
        "source_created_at": None,
        "source_updated_at": None,
    }
