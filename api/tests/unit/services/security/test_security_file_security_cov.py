"""Unit tests for FileSecurityService fallbacks and failure paths (python-magic and ClamAV are mocked)."""

import hashlib
import sys
from unittest.mock import MagicMock, patch

import pytest

from src.services.security import file_security
from src.services.security.file_security import FileSecurityService, ScannerUnavailableError

PNG = b"\x89\x50\x4e\x47\x0d\x0a\x1a\x0a" + b"\x00" * 16


@pytest.fixture
def service():
    svc = FileSecurityService()
    svc.mime = MagicMock()
    svc.file_type = MagicMock()
    svc.mime.from_buffer.return_value = "text/plain"
    svc.file_type.from_buffer.return_value = "ASCII text"
    return svc


class TestMimeDetection:
    def test_magic_initialisation_failure_disables_detection(self):
        with patch.object(file_security.magic, "Magic", side_effect=RuntimeError("libmagic missing")):
            svc = FileSecurityService()
        assert svc.mime is None
        assert svc.file_type is None

    def test_fallback_detection_uses_filename(self, service):
        service.mime = None
        result = service.validate_file(b"hello world", "notes.txt")
        assert result["is_valid"] is True
        assert result["mime_type"] == "text/plain"
        assert result["warnings"] == ["Using fallback MIME detection"]
        assert result["file_hash"] == hashlib.sha256(b"hello world").hexdigest()

    def test_detection_error_becomes_warning(self, service):
        service.mime.from_buffer.side_effect = RuntimeError("bad buffer")
        result = service.validate_file(b"hello world", "notes.txt")
        assert result["is_valid"] is True
        assert result["mime_type"] is None
        assert result["warnings"] == ["MIME detection failed: bad buffer"]

    def test_signature_mismatch_is_rejected(self, service):
        service.mime.from_buffer.return_value = "image/png"
        result = service.validate_file(b"definitely not a png", "picture.png")
        assert result["is_valid"] is False
        assert result["errors"] == ["File signature doesn't match MIME type: image/png"]
        assert result["file_hash"] is None

    def test_unexpected_error_is_reported_as_invalid(self, service):
        result = service.validate_file(b"hello", None)
        assert result["is_valid"] is False
        assert len(result["errors"]) == 1
        assert result["errors"][0].startswith("Validation error: ")

    def test_unusual_document_type_only_warns(self, service):
        service.mime.from_buffer.return_value = "image/png"
        result = service.validate_file(PNG, "scan.png", category="document")
        assert result["is_valid"] is True
        assert result["warnings"] == ["Document type image/png may not be supported"]

    def test_avatar_must_be_image(self, service):
        result = service.validate_file(b"hello world", "avatar.txt", category="avatar")
        assert result["is_valid"] is False
        assert result["errors"] == ["Avatar must be an image file"]


class TestFileSignature:
    @pytest.mark.parametrize(
        ("content", "mime", "expected"),
        [
            (b"print('x')", "text/x-script.python", True),
            (b"print('x')", "application/x-python", True),
            (b"anything", "application/x-msdownload", False),
            (b'{"a": 1}', "application/json", True),
            (b"%PDF-1.7 ...", "application/pdf", True),
            (b"not a pdf", "application/pdf", False),
            (b"GIF89a....", "image/gif", True),
        ],
    )
    def test_validate_file_signature(self, service, content, mime, expected):
        assert service._validate_file_signature(content, mime) is expected


class TestSanitizeFilename:
    def test_empty_and_dot_only_names(self, service):
        assert service.sanitize_filename("") == "unnamed_file"
        assert service.sanitize_filename("...") == "unnamed_file"

    def test_strips_paths_and_unsafe_characters(self, service):
        assert service.sanitize_filename("../../etc/pass wd?.txt") == "pass_wd_.txt"
        assert service.sanitize_filename(".hidden") == "hidden"

    def test_truncates_long_names_keeping_extension(self, service):
        name = service.sanitize_filename("a" * 300 + ".pdf")
        assert len(name) == 255
        assert name.endswith(".pdf")


class TestVirusScan:
    def _install(self, monkeypatch, scan_result=None, error=None):
        scanner = MagicMock()
        scanner.scan_file.return_value = scan_result
        scanner.scan_file.side_effect = error
        fake = MagicMock()
        fake.ClamdUnixSocket.return_value = scanner
        monkeypatch.setitem(sys.modules, "pyclamd", fake)
        return scanner

    def test_clean_file(self, service, monkeypatch):
        scanner = self._install(monkeypatch)
        assert service.scan_for_viruses("/tmp/upload.bin") == {"is_clean": True, "scanner": "clamav"}
        scanner.scan_file.assert_called_once_with("/tmp/upload.bin")

    def test_infected_file(self, service, monkeypatch):
        finding = {"/tmp/upload.bin": ("FOUND", "Eicar-Test-Signature")}
        self._install(monkeypatch, scan_result=finding)
        result = service.scan_for_viruses("/tmp/upload.bin")
        assert result["is_clean"] is False
        assert result["scanner"] == "clamav"
        assert "Eicar-Test-Signature" in result["threat"]

    def test_scanner_not_installed(self, service, monkeypatch):
        monkeypatch.setitem(sys.modules, "pyclamd", None)
        with pytest.raises(ScannerUnavailableError, match="not installed"):
            service.scan_for_viruses("/tmp/upload.bin")

    def test_scanner_unreachable(self, service, monkeypatch):
        self._install(monkeypatch, error=ConnectionRefusedError("no clamd"))
        with pytest.raises(ScannerUnavailableError, match="ConnectionRefusedError") as raised:
            service.scan_for_viruses("/tmp/upload.bin")
        assert isinstance(raised.value.__cause__, ConnectionRefusedError)


class TestQuarantine:
    def test_failure_returns_empty_id(self, service):
        directory = MagicMock()
        directory.mkdir.side_effect = PermissionError("read-only")
        with patch.object(file_security, "Path", return_value=directory) as path:
            assert service.quarantine_file(b"payload", "malware") == ""
        path.assert_called_once_with("/tmp/synkora_quarantine")

    def test_writes_payload_and_metadata(self, service, tmp_path):
        with (
            patch.object(file_security, "Path", return_value=tmp_path),
            patch.object(file_security.os.path, "getctime", return_value=123.0),
        ):
            quarantine_id = service.quarantine_file(b"payload", "malware")
        digest = hashlib.sha256(b"payload").hexdigest()
        assert quarantine_id == digest[:16]
        assert (tmp_path / f"{quarantine_id}.quarantined").read_bytes() == b"payload"
        metadata = (tmp_path / f"{quarantine_id}.metadata").read_text()
        assert "Quarantine Reason: malware" in metadata
        assert "Size: 7 bytes" in metadata
        assert f"Hash: {digest}" in metadata
