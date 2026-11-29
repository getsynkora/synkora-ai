"""Photos sent to a WhatsApp bot, made available to the agent's tools as a short-lived link.

Meta only hands a photo to whoever holds the bot's access token, so an MCP tool (for example one that checks a
photo of a delivery, a receipt or a damaged item) cannot fetch it itself. The bot downloads the photo, stores it
in the tenant's file storage and gives the agent a presigned link that stops working after LINK_SECONDS. The agent
passes that link to a tool; the model never needs the image itself.
"""

import asyncio
import logging
import mimetypes
import uuid

import httpx

from ..agents.security import decrypt_value

logger = logging.getLogger(__name__)

LINK_SECONDS = 15 * 60
MAX_PHOTO_BYTES = 10 * 1024 * 1024
# Meta serves media from its own CDN; never follow a media URL anywhere else.
_MEDIA_HOST_SUFFIXES = (".fbsbx.com", ".facebook.com", ".fbcdn.net", ".whatsapp.net")


def _meta_host(url: str) -> bool:
    try:
        parsed = httpx.URL(url)
    except Exception:  # noqa: BLE001
        return False
    host = (parsed.host or "").lower()
    return parsed.scheme == "https" and any(host.endswith(s) or host == s.lstrip(".") for s in _MEDIA_HOST_SUFFIXES)


async def _download(bot, media_id: str, api_url: str) -> tuple[bytes, str] | None:
    headers = {"Authorization": f"Bearer {decrypt_value(bot.access_token)}"}
    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0), follow_redirects=False) as client:
        info = await client.get(f"{api_url}/{media_id}", headers=headers)
        if info.status_code != 200:
            logger.warning("WhatsApp bot %s: media %s lookup answered HTTP %s", bot.id, media_id, info.status_code)
            return None
        data = info.json()
        url, mime, size = data.get("url"), (data.get("mime_type") or "").split(";")[0].strip(), data.get("file_size")
        if not url or not _meta_host(url) or not mime.startswith("image/"):
            logger.warning("WhatsApp bot %s: media %s is not a photo Meta serves", bot.id, media_id)
            return None
        if isinstance(size, int) and size > MAX_PHOTO_BYTES:
            logger.warning("WhatsApp bot %s: photo %s is too large (%s bytes)", bot.id, media_id, size)
            return None
        body = await client.get(url, headers=headers)
        if body.status_code != 200 or len(body.content) > MAX_PHOTO_BYTES:
            logger.warning("WhatsApp bot %s: photo %s download failed or too large", bot.id, media_id)
            return None
        return body.content, mime


async def photo_link(bot, media_id: str, api_url: str) -> str | None:
    """A presigned link to the sender's photo, valid for LINK_SECONDS, or None when it cannot be made."""
    if not media_id:
        return None
    try:
        downloaded = await _download(bot, media_id, api_url)
        if downloaded is None:
            return None
        content, mime = downloaded
        from ..storage.s3_storage import get_s3_storage

        storage = get_s3_storage()
        extension = mimetypes.guess_extension(mime) or ".jpg"
        key = f"whatsapp-media/{bot.tenant_id}/{bot.id}/{uuid.uuid4().hex}{extension}"
        await asyncio.to_thread(storage.upload_file, content, key, mime, {"source": "whatsapp"})
        return await asyncio.to_thread(storage.generate_presigned_url, key, LINK_SECONDS)
    except Exception as e:  # noqa: BLE001 - a photo that cannot be stored must never stop the reply
        logger.warning("WhatsApp bot %s: photo %s could not be stored: %s", bot.id, media_id, type(e).__name__)
        return None


def photo_text(caption: str, link: str | None) -> str:
    """What the agent reads for a photo: its caption, and the link to pass to tools when there is one."""
    if link:
        note = (
            "[Photo received. To give it to a tool that needs the photo, pass this link "
            f"(valid for {LINK_SECONDS // 60} minutes): {link}]"
        )
    else:
        note = "[Photo received. The image itself is not available to you.]"
    caption = (caption or "").strip()
    return f"{caption}\n{note}" if caption else note
