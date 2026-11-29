"""Photos sent to a WhatsApp bot: downloaded from Meta, stored, and offered to tools as a short-lived link."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from src.services.whatsapp import whatsapp_media as media

API = "https://graph.facebook.com/v21.0"
BOT = SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4(), access_token="token")


def _meta(lookup=None, photo=b"\xff\xd8jpeg-bytes", photo_status=200):
    lookup = lookup or {
        "url": "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1",
        "mime_type": "image/jpeg",
        "file_size": 12,
    }
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("Authorization")))
        if str(request.url).startswith(API):
            return httpx.Response(200, json=lookup)
        return httpx.Response(photo_status, content=photo)

    real = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    return patch.object(media.httpx, "AsyncClient", side_effect=client), seen


@pytest.fixture
def storage():
    s = MagicMock()
    s.generate_presigned_url.return_value = "https://files.example.com/whatsapp-media/x.jpg?sig=abc"
    with (
        patch("src.services.storage.s3_storage.get_s3_storage", return_value=s),
        patch.object(media, "decrypt_value", side_effect=lambda v: v),
    ):
        yield s


async def test_photo_is_stored_and_a_15_minute_link_returned(storage):
    client, seen = _meta()
    with client:
        link = await media.photo_link(BOT, "MEDIA1", API)

    assert link == "https://files.example.com/whatsapp-media/x.jpg?sig=abc"
    assert seen[0] == (f"{API}/MEDIA1", "Bearer token")
    assert seen[1][1] == "Bearer token"  # Meta's CDN needs the bot token too
    content, key, mime, _ = storage.upload_file.call_args.args
    assert content == b"\xff\xd8jpeg-bytes" and mime == "image/jpeg"
    assert key.startswith(f"whatsapp-media/{BOT.tenant_id}/{BOT.id}/") and key.endswith((".jpg", ".jpeg"))
    assert storage.generate_presigned_url.call_args.args[1] == media.LINK_SECONDS == 900


@pytest.mark.parametrize(
    "lookup",
    [
        {"url": "https://evil.example.com/x", "mime_type": "image/jpeg"},  # not Meta's CDN
        {"url": "http://lookaside.fbsbx.com/x", "mime_type": "image/jpeg"},  # not https
        {"url": "https://lookaside.fbsbx.com/x", "mime_type": "application/pdf"},  # not a photo
        {"url": "https://lookaside.fbsbx.com/x", "mime_type": "image/jpeg", "file_size": 50 * 1024 * 1024},
    ],
)
async def test_media_that_is_not_a_photo_from_meta_is_not_stored(storage, lookup):
    client, _ = _meta(lookup=lookup)
    with client:
        assert await media.photo_link(BOT, "MEDIA1", API) is None
    storage.upload_file.assert_not_called()


async def test_storage_failure_gives_no_link_but_no_error(storage):
    storage.upload_file.side_effect = RuntimeError("bucket gone")
    client, _ = _meta()
    with client:
        assert await media.photo_link(BOT, "MEDIA1", API) is None


def test_what_the_agent_reads():
    assert media.photo_text("my damaged parcel", "https://f/x").startswith(
        "my damaged parcel\n[Photo received. To give it"
    )
    assert "https://f/x" in media.photo_text("", "https://f/x")
    assert media.photo_text("", None) == "[Photo received. The image itself is not available to you.]"
