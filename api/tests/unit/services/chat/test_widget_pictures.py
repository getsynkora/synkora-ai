"""Pictures sent with a widget message: what is accepted, and what is stored in their place."""

import base64
import io
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from src.services.chat import widget_pictures
from src.services.chat.widget_pictures import (
    MAX_PICTURE_BYTES,
    MAX_PICTURES,
    PictureError,
    clean_picture,
    picture_links,
    picture_settings,
    pictures_of,
    store_pictures,
)

pytestmark = pytest.mark.unit


def _encoded(image: Image.Image, fmt: str, **options) -> str:
    out = io.BytesIO()
    image.save(out, format=fmt, **options)
    return base64.b64encode(out.getvalue()).decode()


def _photo(size=(64, 48), color=(200, 30, 30)) -> Image.Image:
    return Image.new("RGB", size, color)


def _opened(cleaned: bytes) -> Image.Image:
    return Image.open(io.BytesIO(cleaned))


class TestCleanPicture:
    @pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
    def test_a_picture_comes_back_as_a_new_jpeg(self, fmt):
        cleaned = clean_picture(_encoded(_photo(), fmt))

        picture = _opened(cleaned)
        assert (picture.format, picture.mode, picture.size) == ("JPEG", "RGB", (64, 48))

    def test_location_and_device_metadata_do_not_survive(self):
        exif = Image.Exif()
        exif[0x010F] = "PhoneMaker"  # Make
        exif[0x8825] = {1: "N", 2: (52.0, 31.0, 12.0)}  # GPS
        sent = _encoded(_photo(), "JPEG", exif=exif)
        assert b"PhoneMaker" in base64.b64decode(sent)

        cleaned = clean_picture(sent)

        assert b"PhoneMaker" not in cleaned
        assert len(_opened(cleaned).getexif()) == 0

    def test_a_picture_turned_by_its_metadata_is_stored_upright(self):
        exif = Image.Exif()
        exif[0x0112] = 6  # shown rotated by 90 degrees
        cleaned = clean_picture(_encoded(_photo(size=(64, 48)), "JPEG", exif=exif))

        assert _opened(cleaned).size == (48, 64)

    def test_a_large_picture_is_made_smaller(self):
        cleaned = clean_picture(_encoded(_photo(size=(3200, 1200)), "JPEG"))

        assert _opened(cleaned).size == (1600, 600)

    def test_see_through_parts_become_white(self):
        clear = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
        cleaned = clean_picture(_encoded(clear, "PNG"))

        assert _opened(cleaned).getpixel((5, 5)) == (255, 255, 255)

    def test_what_was_added_after_the_picture_is_not_stored(self):
        out = io.BytesIO()
        _photo().save(out, format="JPEG")
        sent = base64.b64encode(out.getvalue() + b"<script>alert(1)</script>PK\x03\x04").decode()

        cleaned = clean_picture(sent)

        assert b"<script>" not in cleaned and b"PK\x03\x04" not in cleaned
        assert _opened(cleaned).format == "JPEG"

    @pytest.mark.parametrize(
        "content",
        [
            b"%PDF-1.7 not a picture",
            b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
            b"<html><body>hello</body></html>",
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 64,  # says PNG, is not one
            b"MZ\x90\x00" + b"\x00" * 64,
        ],
    )
    def test_what_is_not_a_picture_is_refused(self, content):
        with pytest.raises(PictureError, match="could not be read"):
            clean_picture(base64.b64encode(content).decode())

    def test_a_kind_of_picture_that_is_not_accepted_is_refused(self):
        for fmt in ("GIF", "BMP", "TIFF"):
            with pytest.raises(PictureError, match="could not be read"):
                clean_picture(_encoded(_photo(), fmt))

    @pytest.mark.parametrize("data", ["", "not base64 !!", "AAAA====", "a"])
    def test_what_is_not_base64_is_refused(self, data):
        with pytest.raises(PictureError):
            clean_picture(data)

    def test_a_picture_over_the_size_limit_is_refused_before_it_is_decoded(self):
        with patch.object(widget_pictures.base64, "b64decode") as decode:
            with pytest.raises(PictureError, match="too large"):
                clean_picture("A" * (widget_pictures.MAX_PICTURE_BASE64_CHARS + 4))
        decode.assert_not_called()

        with pytest.raises(PictureError, match="too large"):
            clean_picture(
                base64.b64encode(b"\xff" * (MAX_PICTURE_BYTES + 1)).decode()[: widget_pictures.MAX_PICTURE_BASE64_CHARS]
            )

    def test_a_small_file_that_unpacks_to_a_huge_bitmap_is_refused(self):
        # 50 million pixels in a few kilobytes
        bomb = _encoded(Image.new("1", (10000, 5000)), "PNG")
        assert len(bomb) < 100_000

        with pytest.raises(PictureError, match="too large"):
            clean_picture(bomb)


class TestStorePictures:
    async def test_each_picture_is_stored_as_a_jpeg_of_the_conversation(self):
        tenant, conversation = uuid.uuid4(), uuid.uuid4()
        upload = AsyncMock(side_effect=lambda **kw: {"file_name": kw["filename"], "file_type": kw["content_type"]})
        with patch("src.services.chat.attachment_service.AttachmentService") as service:
            service.return_value.upload_attachment = upload
            stored = await store_pictures([_encoded(_photo(), "PNG"), _encoded(_photo(), "JPEG")], tenant, conversation)

        assert stored == [
            {"file_name": "picture-1.jpg", "file_type": "image/jpeg"},
            {"file_name": "picture-2.jpg", "file_type": "image/jpeg"},
        ]
        for call in upload.await_args_list:
            assert (call.kwargs["tenant_id"], call.kwargs["conversation_id"]) == (tenant, conversation)
            # what is stored is the picture drawn again, not what was sent
            assert _opened(call.kwargs["file_content"]).format == "JPEG"

    async def test_one_bad_picture_stores_nothing(self):
        with patch("src.services.chat.attachment_service.AttachmentService") as service:
            service.return_value.upload_attachment = AsyncMock()
            with pytest.raises(PictureError):
                await store_pictures(
                    [_encoded(_photo(), "PNG"), base64.b64encode(b"nope").decode()], uuid.uuid4(), uuid.uuid4()
                )

        service.return_value.upload_attachment.assert_not_awaited()

    async def test_more_pictures_than_the_limit_are_refused(self):
        with pytest.raises(PictureError, match=f"up to {MAX_PICTURES}"):
            await store_pictures([_encoded(_photo(), "PNG")] * (MAX_PICTURES + 1), uuid.uuid4(), uuid.uuid4())


class TestPictureSettings:
    @pytest.mark.parametrize(
        ("theme", "enabled"),
        [
            ({"layout": "assistant", "allow_pictures": True}, True),
            ({"layout": "assistant", "allow_pictures": "true"}, False),
            ({"layout": "assistant"}, False),
            ({"layout": "classic", "allow_pictures": True}, False),
            ({"allow_pictures": True}, False),
            ({}, False),
            (None, False),
        ],
    )
    def test_pictures_are_off_unless_turned_on(self, theme, enabled):
        assert picture_settings(theme) == {
            "enabled": enabled,
            "max_bytes": MAX_PICTURE_BYTES,
            "max_count": MAX_PICTURES,
        }

    def test_a_whole_message_of_pictures_fits_the_request_size_limit(self):
        from src.app import MAX_REQUEST_BODY_SIZE

        assert MAX_PICTURES * widget_pictures.MAX_PICTURE_BASE64_CHARS < MAX_REQUEST_BODY_SIZE - 1024 * 1024


class TestPictureLinks:
    STORED = {"file_name": "picture-1.jpg", "file_type": "image/jpeg", "s3_key": "tenants/t/chat-attachments/c/1.jpg"}

    def test_only_stored_pictures_count(self):
        document = {"file_name": "a.pdf", "file_type": "application/pdf", "s3_key": "tenants/t/a.pdf"}
        no_key = {"file_name": "x.jpg", "file_type": "image/jpeg"}

        assert pictures_of([self.STORED, document, no_key, "text", None]) == [self.STORED]
        assert pictures_of(None) == []
        assert pictures_of({"s3_key": "x"}) == []

    def test_a_picture_comes_back_as_a_short_lived_link_and_nothing_else(self):
        with patch("src.services.storage.s3_storage.S3StorageService") as storage:
            storage.return_value.generate_presigned_url = MagicMock(return_value="https://files.test/signed")
            links = picture_links([self.STORED])

        assert links == [{"name": "picture-1.jpg", "mime_type": "image/jpeg", "url": "https://files.test/signed"}]
        storage.return_value.generate_presigned_url.assert_called_once_with(
            self.STORED["s3_key"], expiration=widget_pictures.PICTURE_LINK_SECONDS
        )

    def test_a_link_that_cannot_be_made_leaves_the_picture_out(self):
        with patch("src.services.storage.s3_storage.S3StorageService") as storage:
            storage.return_value.generate_presigned_url = MagicMock(side_effect=RuntimeError("storage is down"))

            assert picture_links([self.STORED]) == []

    def test_a_message_without_pictures_asks_the_storage_nothing(self):
        with patch("src.services.storage.s3_storage.S3StorageService") as storage:
            assert picture_links([]) == []
        storage.assert_not_called()
