"""Additional coverage tests for the files controller."""

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.files import files_router, sanitize_filename, stored_content_type
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_tenant_id
from src.services.security.file_security import ScannerUnavailableError

VALID = {"is_valid": True, "errors": [], "warnings": [], "mime_type": "image/png"}


class TestStoredContentType:
    def test_active_extension_without_known_mime_is_opaque_attachment(self):
        with patch("src.controllers.files.mimetypes.guess_type", return_value=(None, None)):
            assert stored_content_type("module.cjs", "text/plain") == ("application/octet-stream", "attachment")

    def test_svg_keeps_image_type_as_attachment(self):
        with patch("src.controllers.files.mimetypes.guess_type", return_value=("image/svg+xml", None)):
            assert stored_content_type("logo.svg", "text/xml") == ("image/svg+xml", "attachment")

    def test_html_content_is_never_served_inline(self):
        with patch("src.controllers.files.mimetypes.guess_type", return_value=("image/png", None)):
            assert stored_content_type("pic.png", "text/html; charset=utf-8") == (
                "application/octet-stream",
                "attachment",
            )

    def test_generic_text_trusts_extension(self):
        with patch("src.controllers.files.mimetypes.guess_type", return_value=("text/csv", None)):
            assert stored_content_type("data.csv", "text/plain") == ("text/csv", None)

    def test_unknown_everything_defaults_to_octet_stream(self):
        with patch("src.controllers.files.mimetypes.guess_type", return_value=(None, None)):
            assert stored_content_type("blob", None) == ("application/octet-stream", None)


class TestSanitizeFilename:
    def test_empty_name_gets_generated(self):
        name = sanitize_filename("")

        assert name.startswith("unnamed_")
        assert len(name) == len("unnamed_") + 8

    def test_path_components_removed(self):
        assert sanitize_filename("../../etc/passwd") == "passwd"

    def test_long_name_truncated_preserving_extension(self):
        name = sanitize_filename("a" * 300 + ".pdf", max_length=50)

        assert len(name) == 50
        assert name.endswith(".pdf")
        assert name == "a" * 46 + ".pdf"

    def test_long_name_without_extension_truncated(self):
        assert sanitize_filename("b" * 300, max_length=20) == "b" * 20

    def test_name_reduced_to_nothing_gets_generated(self):
        name = sanitize_filename("...")

        assert name.startswith("file_")
        assert len(name) == len("file_") + 8


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(files_router, prefix="/files")
    db = AsyncMock()
    tenant_id = uuid.uuid4()

    async def mock_db():
        yield db

    app.dependency_overrides[get_async_db] = mock_db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    with (
        patch("src.controllers.files.S3StorageService") as storage_cls,
        patch("src.controllers.files.file_security") as security,
    ):
        security.validate_file.return_value = dict(VALID)
        storage = storage_cls.return_value
        storage.generate_key.return_value = "tenant/uploads/key"
        storage.upload_file.return_value = {"url": "s3://bucket/tenant/uploads/key", "key": "tenant/uploads/key"}
        storage.generate_presigned_url.return_value = "https://signed.example/key"
        yield TestClient(app), tenant_id, storage, security


class TestUpload:
    def test_scanner_unavailable_is_503(self, ctx):
        client, _, storage, security = ctx
        security.validate_file.side_effect = ScannerUnavailableError("clamav down")

        response = client.post("/files/upload", files={"file": ("a.png", b"data", "image/png")})

        assert response.status_code == 503
        assert "scanning service unavailable" in response.json()["detail"]
        storage.upload_file.assert_not_called()

    def test_invalid_file_is_400(self, ctx):
        client, _, storage, security = ctx
        security.validate_file.return_value = {
            "is_valid": False,
            "errors": ["bad magic bytes", "too big"],
            "warnings": [],
        }

        response = client.post("/files/upload", files={"file": ("a.png", b"data", "image/png")})

        assert response.status_code == 400
        assert response.json()["detail"] == "File validation failed: bad magic bytes; too big"
        storage.upload_file.assert_not_called()

    def test_warnings_do_not_block_upload(self, ctx):
        client, tenant_id, storage, security = ctx
        security.validate_file.return_value = {**VALID, "warnings": ["unusual metadata"]}

        response = client.post("/files/upload", files={"file": ("my photo.png", b"data", "text/html")})

        assert response.status_code == 200
        assert response.json()["success"] is True
        storage.generate_key.assert_called_once_with(
            tenant_id=tenant_id, source_type="uploads", filename="my_photo.png"
        )
        # Content type is derived server-side, never taken from the client header.
        assert storage.upload_file.call_args.kwargs["content_type"] == "image/png"
        security.validate_file.assert_called_once_with(
            file_content=b"data", filename="my photo.png", category="default"
        )

    def test_oversized_avatar_rejected(self, ctx):
        client, _, storage, _ = ctx
        big = b"x" * (5 * 1024 * 1024 + 1)

        with patch("src.services.security.upload_limits.read_bounded_upload", new=AsyncMock(return_value=big)):
            response = client.post(
                "/files/upload",
                files={"file": ("a.png", b"small", "image/png")},
                data={"entity_type": "agent_avatar"},
            )

        assert response.status_code == 400
        assert response.json()["detail"] == "Avatar file size must be less than 5MB"
        storage.upload_file.assert_not_called()

    def test_avatar_without_agent_slug_uses_sanitized_filename(self, ctx):
        client, tenant_id, storage, security = ctx

        response = client.post(
            "/files/upload",
            files={"file": ("my avatar.png", b"data", "image/png")},
            data={"entity_type": "agent_avatar"},
        )

        assert response.status_code == 200
        storage.generate_key.assert_called_once_with(
            tenant_id=tenant_id, source_type="agent-avatars", filename="my_avatar.png"
        )
        assert security.validate_file.call_args.kwargs["category"] == "avatar"
