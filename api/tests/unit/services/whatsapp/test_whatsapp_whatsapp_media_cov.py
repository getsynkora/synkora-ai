"""Photos sent to a WhatsApp bot: the lookups and downloads that must fail safely."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from src.services.whatsapp import whatsapp_media as media

API = "https://graph.facebook.com/v21.0"
CDN = "https://lookaside.fbsbx.com/photo.jpg"


class FakeClient:
    def __init__(self, responses):
        self.responses, self.calls = responses, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None):
        self.calls.append((url, headers))
        return self.responses[url]


@pytest.fixture
def bot():
    return SimpleNamespace(id="bot-1", tenant_id="tenant-1", access_token="enc")


def _use(monkeypatch, responses):
    client = FakeClient(responses)
    monkeypatch.setattr(
        media, "httpx", SimpleNamespace(AsyncClient=lambda **_kw: client, Timeout=httpx.Timeout, URL=httpx.URL)
    )
    monkeypatch.setattr(media, "decrypt_value", lambda value: f"plain:{value}")
    return client


def _info(status=200, **data):
    return SimpleNamespace(status_code=status, json=lambda: data)


def test_meta_host_rejects_what_is_not_a_url():
    assert media._meta_host(None) is False
    assert media._meta_host("http://lookaside.fbsbx.com/x") is False
    assert media._meta_host(CDN) is True


async def test_download_returns_none_when_media_lookup_fails(monkeypatch, bot):
    client = _use(monkeypatch, {f"{API}/m1": _info(status=404)})
    assert await media._download(bot, "m1", API) is None
    assert client.calls == [(f"{API}/m1", {"Authorization": "Bearer plain:enc"})]


@pytest.mark.parametrize(
    "body",
    [
        SimpleNamespace(status_code=403, content=b""),
        SimpleNamespace(status_code=200, content=b"x" * (media.MAX_PHOTO_BYTES + 1)),
    ],
    ids=["refused", "too-large"],
)
async def test_download_returns_none_when_photo_download_fails(monkeypatch, bot, body):
    client = _use(monkeypatch, {f"{API}/m1": _info(url=CDN, mime_type="image/jpeg; x=1", file_size=10), CDN: body})
    assert await media._download(bot, "m1", API) is None
    assert [url for url, _ in client.calls] == [f"{API}/m1", CDN]


async def test_download_returns_photo_bytes_and_mime(monkeypatch, bot):
    body = SimpleNamespace(status_code=200, content=b"jpeg-bytes")
    _use(monkeypatch, {f"{API}/m1": _info(url=CDN, mime_type="image/jpeg", file_size=10), CDN: body})
    assert await media._download(bot, "m1", API) == (b"jpeg-bytes", "image/jpeg")


async def test_photo_link_without_media_id_does_no_work(monkeypatch, bot):
    download = MagicMock()
    monkeypatch.setattr(media, "_download", download)
    assert await media.photo_link(bot, "", API) is None
    download.assert_not_called()
