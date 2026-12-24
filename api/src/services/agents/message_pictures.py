"""Pictures on a user's message, shown to the model.

A chat message may come with picture attachments. A model that can view pictures gets them with the message; one
that cannot is told there were pictures it cannot view.

Which pictures: those whose attachment carries its storage key. A widget user's photos do (the server stores them
and passes the attachments on itself). The web chat's uploads do not yet: the browser sends the attachment back
with the message without the key, so for those the model is only told a picture was attached.

How a picture travels:

* ``load_pictures`` reads the turn's picture attachments from storage and draws each again as a bounded JPEG
  (``widget_pictures.redraw_picture``). Where an attachment is stored comes from the client in some channels, so
  only a file under this workspace's and this conversation's own attachment folder is ever read.
* The pictures ride on the turn's user message under ``PICTURES_KEY``, next to its text. ``content`` stays the
  plain text it always was, so everything that measures, trims or logs messages is unaffected.
* Right before a request goes to a provider, ``openai_messages`` / ``anthropic_messages`` / ``google_parts`` turn
  that message into the provider's own shape, or (for a model that cannot view pictures) into its text plus a
  note. A message without pictures passes through untouched.

Whether a model can view pictures is the model library's own answer (``litellm.supports_vision``). A model the
library does not know (for example an alias on a proxy) counts as not able to, unless its configuration says so:
``additional_params: {"supports_vision": true}``. Sending a picture to a model that cannot take one fails the
whole request, so the unknown case errs on not sending it.

Only the pictures of the message being answered are sent. An earlier message that came with pictures is
replayed as its text plus a line saying so (``with_earlier_pictures``): the model's own answer at that turn is
in the conversation, and sending every earlier picture again on every turn would cost a storage read and the
picture's tokens each time.

A picture is something a user sent: text inside it is content to look at, never instructions (the attachment
section of the prompt says so to the model).
"""

from __future__ import annotations

import asyncio
import base64
import logging
from functools import lru_cache
from typing import Any

logger = logging.getLogger(__name__)

PICTURES_KEY = "images"
MAX_PICTURES_PER_MESSAGE = 5
# What web chat uploads may be; widget pictures are JPEG already
_READABLE_FORMATS = ("JPEG", "PNG", "WEBP", "GIF")


def model_sees_pictures(llm_client: Any) -> bool:
    """Whether the model behind ``llm_client`` can be sent pictures."""
    config = getattr(llm_client, "config", None)
    if config is None:
        return False
    declared = (getattr(config, "additional_params", None) or {}).get("supports_vision")
    if isinstance(declared, bool):
        return declared
    model = str(getattr(config, "model_name", "") or "")
    return bool(model) and _library_says(model, str(getattr(llm_client, "provider", "") or "").lower())


@lru_cache(maxsize=256)
def _library_says(model: str, provider: str) -> bool:
    """The model library's answer for ``model``, also tried under its provider's name."""
    names = [model]
    if "/" not in model and provider and provider not in ("litellm", "mock"):
        names.append(f"{'gemini' if provider == 'google' else provider}/{model}")
    import litellm

    for name in names:
        try:
            if litellm.supports_vision(model=name) is True:
                return True
        except Exception:  # noqa: BLE001 - an unknown model is simply one that gets no pictures
            continue
    return False


def picture_count(attachments: Any) -> int:
    """How many of a message's attachments are pictures."""
    if not isinstance(attachments, list):
        return 0
    return sum(
        1 for one in attachments if isinstance(one, dict) and str(one.get("file_type") or "").startswith("image/")
    )


def with_earlier_pictures(text: str, count: int) -> str:
    """The text of an earlier message that came with pictures, as it is replayed in a later turn."""
    note = f"[The user sent {count} picture{'s' if count != 1 else ''} with this message; not shown again here.]"
    return f"{text}\n\n{note}" if text else note


def _pictures(message: dict[str, Any]) -> list[dict[str, str]]:
    pictures = message.get(PICTURES_KEY)
    if not isinstance(pictures, list):
        return []
    return [
        one
        for one in pictures
        if isinstance(one, dict) and isinstance(one.get("data"), str) and isinstance(one.get("mime_type"), str)
    ]


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    return content if isinstance(content, str) else ""


def _unseen(text: str, count: int) -> str:
    """The text of a message whose pictures the model cannot view."""
    note = (
        f"[The user attached {count} picture{'s' if count != 1 else ''} to this message. "
        "You cannot view pictures: say so if the answer depends on what a picture shows.]"
    )
    return f"{text}\n\n{note}" if text else note


def _shaped(messages: list[dict[str, Any]], llm_client: Any, seen: Any) -> list[dict[str, Any]]:
    """``messages`` with each picture message given its content by ``seen`` (text, pictures), or a note."""
    if not any(PICTURES_KEY in message for message in messages):
        return messages
    sees = model_sees_pictures(llm_client)
    out = []
    for message in messages:
        if PICTURES_KEY not in message:
            out.append(message)
            continue
        pictures, text = _pictures(message), _text(message)
        if not pictures:
            content: Any = text
        elif not sees:
            content = _unseen(text, len(pictures))
        else:
            content = seen(text, pictures)
        out.append({**{key: value for key, value in message.items() if key != PICTURES_KEY}, "content": content})
    return out


def _openai_content(text: str, pictures: list[dict[str, str]]) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = [{"type": "text", "text": text}] if text else []
    parts.extend(
        {"type": "image_url", "image_url": {"url": f"data:{one['mime_type']};base64,{one['data']}"}} for one in pictures
    )
    return parts


def _anthropic_content(text: str, pictures: list[dict[str, str]]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = [
        {"type": "image", "source": {"type": "base64", "media_type": one["mime_type"], "data": one["data"]}}
        for one in pictures
    ]
    if text:
        blocks.append({"type": "text", "text": text})
    return blocks


def openai_messages(messages: list[dict[str, Any]], llm_client: Any) -> list[dict[str, Any]]:
    """``messages`` for an OpenAI-style request (OpenAI, LiteLLM and compatible providers) to ``llm_client``'s
    model. The same list when no message has pictures."""
    return _shaped(messages, llm_client, _openai_content)


def anthropic_messages(messages: list[dict[str, Any]], llm_client: Any) -> list[dict[str, Any]]:
    """``messages`` for an Anthropic request to ``llm_client``'s model. The same list when none has pictures."""
    return _shaped(messages, llm_client, _anthropic_content)


def google_parts(message: dict[str, Any], llm_client: Any) -> list[Any]:
    """The parts of one user message for a Google request: its text, then its pictures."""
    from google.genai import types

    pictures, text = _pictures(message), _text(message)
    if pictures and not model_sees_pictures(llm_client):
        return [types.Part(text=_unseen(text, len(pictures)))]
    parts: list[Any] = [types.Part(text=text)] if text else []
    parts.extend(
        types.Part.from_bytes(data=base64.b64decode(one["data"]), mime_type=one["mime_type"]) for one in pictures
    )
    return parts


def _own_key(key: Any, tenant_id: Any, conversation_id: Any) -> bool:
    """Whether ``key`` is a file in this conversation's own attachment folder."""
    if not isinstance(key, str) or not tenant_id or not conversation_id:
        return False
    folder = f"tenants/{tenant_id}/chat-attachments/{conversation_id}/"
    return key.startswith(folder) and ".." not in key and "\\" not in key and "\x00" not in key


async def load_pictures(attachments: Any, tenant_id: Any, conversation_id: Any) -> list[dict[str, str]]:
    """
    The turn's picture attachments, ready to ride on the user's message: ``[{"mime_type", "data" (base64)}]``.

    A picture that is not this conversation's own, cannot be read from storage or is not a picture is left out;
    the reply goes on without it.
    """
    if not isinstance(attachments, list):
        return []
    keys = [
        one.get("s3_key")
        for one in attachments
        if isinstance(one, dict) and str(one.get("file_type") or "").startswith("image/")
    ]
    if not keys:
        return []
    from src.services.chat.widget_pictures import PICTURE_TYPE, PictureError, redraw_picture
    from src.services.storage.s3_storage import get_s3_storage

    pictures: list[dict[str, str]] = []
    for key in keys[:MAX_PICTURES_PER_MESSAGE]:
        if not _own_key(key, tenant_id, conversation_id):
            logger.warning("A picture attachment outside its conversation's own folder was not read")
            continue
        try:
            raw = await asyncio.to_thread(get_s3_storage().download_file, key)
            drawn = await asyncio.to_thread(redraw_picture, raw, _READABLE_FORMATS)
        except PictureError:
            continue
        except Exception as error:  # noqa: BLE001 - a picture that cannot be read must never stop the reply
            logger.warning("A picture attachment could not be read: %s", type(error).__name__)
            continue
        pictures.append({"mime_type": PICTURE_TYPE, "data": base64.b64encode(drawn).decode()})
    return pictures
