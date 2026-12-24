"""Pictures a widget user sends with a chat message.

A widget (the Flutter chat package) sends pictures inside the chat request itself, as base64. The endpoint is
reachable by anyone who has the widget key, so nothing about a picture is trusted:

* pictures are off unless the workspace turned them on for the widget;
* how many, and how large, is capped so a whole request stays under the API's request size limit;
* the bytes must decode as a JPEG, PNG or WebP of a sane pixel count (a small file can unpack to a huge bitmap);
* the picture is drawn again and saved as a new JPEG. What is stored is that new file, never the bytes that were
  sent, so anything else those bytes carried (location and device metadata, data appended after the image) is gone;
* the file name sent by the client is not used.

The stored picture is an ordinary chat attachment of the conversation (see ``AttachmentService``).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import logging
from typing import Any
from uuid import UUID

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

MAX_PICTURES = 3
# As sent. Three of them as base64 are 8 MiB, which leaves room under the 10 MiB request limit.
MAX_PICTURE_BYTES = 2 * 1024 * 1024
MAX_PICTURE_BASE64_CHARS = (MAX_PICTURE_BYTES + 2) // 3 * 4
MAX_PICTURE_PIXELS = 40_000_000
PICTURE_TYPE = "image/jpeg"
_FORMATS = ("JPEG", "PNG", "WEBP")
_LONGEST_SIDE = 1600
_JPEG_QUALITY = 85
# How long a link to a stored picture works when a conversation is read again
PICTURE_LINK_SECONDS = 3600


class PictureError(ValueError):
    """A picture that cannot be accepted; the message is safe to show to the person who sent it."""


def picture_settings(theme_config: dict[str, Any] | None) -> dict[str, Any]:
    """
    What a widget's clients are told about pictures. Off unless the workspace turned it on (``allow_pictures``,
    a setting of the assistant layout like ``show_steps``).
    """
    theme = theme_config or {}
    enabled = theme.get("layout") == "assistant" and theme.get("allow_pictures") is True
    return {"enabled": enabled, "max_bytes": MAX_PICTURE_BYTES, "max_count": MAX_PICTURES}


def redraw_picture(raw: bytes, formats: tuple[str, ...] = _FORMATS) -> bytes:
    """
    The picture in ``raw``, drawn again as a JPEG of a bounded size, without anything else the bytes carried.

    Raises PictureError when the bytes are not a picture of one of ``formats``, or one too large to decode safely.
    """
    try:
        with Image.open(io.BytesIO(raw), formats=formats) as picture:
            # the size comes from the header: checked before any pixel is decoded
            width, height = picture.size
            if width < 1 or height < 1 or width * height > MAX_PICTURE_PIXELS:
                raise PictureError("That picture is too large.")
            # the orientation was metadata; apply it, since the metadata does not survive
            upright = ImageOps.exif_transpose(picture)
            upright.thumbnail((_LONGEST_SIDE, _LONGEST_SIDE))
            if upright.mode in ("RGBA", "LA", "P"):
                # no transparency in a JPEG: put it on white
                layered = upright.convert("RGBA")
                flat = Image.new("RGB", layered.size, (255, 255, 255))
                flat.paste(layered, mask=layered.getchannel("A"))
            else:
                flat = upright.convert("RGB")
            out = io.BytesIO()
            flat.save(out, format="JPEG", quality=_JPEG_QUALITY, optimize=True)
            return out.getvalue()
    except PictureError:
        raise
    except Exception as error:  # Pillow raises many kinds of error on a damaged or hostile file
        logger.info("A picture was refused: %s", type(error).__name__)
        raise PictureError("That picture could not be read.") from None


def clean_picture(data: str) -> bytes:
    """The picture in ``data`` (base64), drawn again as a JPEG. Raises PictureError when it is not acceptable."""
    if len(data) > MAX_PICTURE_BASE64_CHARS:
        raise PictureError("That picture is too large.")
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise PictureError("That picture could not be read.") from None
    if not raw or len(raw) > MAX_PICTURE_BYTES:
        raise PictureError("That picture is too large." if raw else "That picture could not be read.")
    return redraw_picture(raw)


async def store_pictures(pictures: list[str], tenant_id: UUID, conversation_id: UUID) -> list[dict[str, Any]]:
    """
    Check each picture (base64) and store it as an attachment of the conversation.

    Every picture is checked before the first one is stored, so a message with one bad picture stores nothing.
    """
    if len(pictures) > MAX_PICTURES:
        raise PictureError(f"You can add up to {MAX_PICTURES} pictures to a message.")
    # decoding and encoding images is CPU work: off the event loop, one at a time to bound memory
    cleaned = [await asyncio.to_thread(clean_picture, data) for data in pictures]

    from src.services.chat.attachment_service import AttachmentService

    service = AttachmentService()
    stored = []
    for number, content in enumerate(cleaned, 1):
        stored.append(
            await service.upload_attachment(
                file_content=content,
                filename=f"picture-{number}.jpg",
                content_type=PICTURE_TYPE,
                tenant_id=tenant_id,
                conversation_id=conversation_id,
            )
        )
    return stored


def pictures_of(attachments: Any) -> list[dict[str, Any]]:
    """The stored pictures among a message's attachments."""
    if not isinstance(attachments, list):
        return []
    return [
        one
        for one in attachments
        if isinstance(one, dict)
        and isinstance(one.get("s3_key"), str)
        and one["s3_key"]
        and str(one.get("file_type") or "").startswith("image/")
    ]


def picture_links(attachments: Any) -> list[dict[str, str]]:
    """
    What a client needs to show a message's pictures again: a name, a type and a short-lived link.

    Signing a link is local work (no request to the storage), but it is not async: call this from a thread.
    """
    pictures = pictures_of(attachments)
    if not pictures:
        return []
    from src.services.storage.s3_storage import S3StorageService

    storage = S3StorageService()
    links = []
    for one in pictures:
        try:
            url = storage.generate_presigned_url(one["s3_key"], expiration=PICTURE_LINK_SECONDS)
        except Exception as error:
            logger.warning("A link to a stored picture could not be made: %s", type(error).__name__)
            continue
        links.append({"name": str(one.get("file_name") or "picture.jpg"), "mime_type": one["file_type"], "url": url})
    return links
