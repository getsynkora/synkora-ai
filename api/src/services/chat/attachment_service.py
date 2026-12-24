"""Chat attachment service for handling file uploads in chat."""

import asyncio
import io
import logging
import zipfile
from datetime import UTC, datetime
from typing import BinaryIO
from uuid import UUID, uuid4

import docx
import pypdf

from src.services.security.document_limits import check_office_archive, pdf_text_pypdf, xlsx_text
from src.services.storage.s3_storage import S3StorageService

logger = logging.getLogger(__name__)

# What a chat attachment may be: documents and pictures, nothing that runs. A file is accepted only when its name
# ends in one of these AND its content is that kind of file (``attachment_type``). The name alone is whatever the
# sender typed; the content alone cannot tell a script from a note, since both are plain text.
DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

SUPPORTED_IMAGE_TYPES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/gif",
    "image/webp",
}
TEXT_TYPES = {"text/plain", "text/markdown", "text/csv"}
SUPPORTED_DOCUMENT_TYPES = {"application/pdf", DOCX_TYPE, XLSX_TYPE} | TEXT_TYPES

# File name ending -> the type recorded for it
ATTACHMENT_KINDS = {
    "pdf": "application/pdf",
    "docx": DOCX_TYPE,
    "xlsx": XLSX_TYPE,
    "csv": "text/csv",
    "md": "text/markdown",
    "markdown": "text/markdown",
    "txt": "text/plain",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
}
SUPPORTED_FILES = "PDF, Word (.docx), Excel (.xlsx), CSV, Markdown (.md), text (.txt) and images (JPEG, PNG, GIF, WebP)"

# What the content detector may report for a text file. Plain text has no signature, so it guesses from the first
# lines; these are all still text.
_TEXT_DETECTED = ("application/csv", "application/json")
# What it may report for a Word or Excel file, which is a zip. The parts inside are checked as well.
_OFFICE_DETECTED = ("application/zip", "application/octet-stream")
_OFFICE_MAIN_PART = {DOCX_TYPE: "word/document.xml", XLSX_TYPE: "xl/workbook.xml"}

# File size limits
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
# What a chat attachment may unpack to and produce. A small file can unpack into something huge, and the text goes
# into the prompt, so these are deliberately tighter than the knowledge-base limits.
MAX_ATTACHMENT_UNPACKED_BYTES = 15 * 1024 * 1024
MAX_ATTACHMENT_PDF_PAGES = 300
MAX_ATTACHMENT_TEXT_CHARS = 200_000
MAX_FILES_PER_MESSAGE = 5


def _text_of(content: bytes) -> str:
    """The text of a text file. UTF-8 first; a file from a spreadsheet program is often UTF-16 or Windows-1252."""
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        return content.decode("utf-16", errors="replace")
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return content.decode("cp1252", errors="replace")


def attachment_type(filename: str, content: bytes) -> str:
    """The type of an uploaded chat attachment, or ValueError when it is not accepted (see ``_checked``)."""
    return _checked(filename, content)[0]


def _checked(filename: str, content: bytes) -> tuple[str, str]:
    """
    (the type of an uploaded chat attachment, what the content detector reported), or ValueError (with a message
    for the sender) when the file is not accepted.

    SECURITY: the type the client sends is never used. The file's name must end in an accepted kind and the content
    must be that kind: a renamed program is refused by its content, a script is refused by its name, and a Word or
    Excel file that carries macros or ActiveX controls is refused whatever it is called.
    """
    import magic

    unsupported = ValueError(f"This file type is not supported. Supported files: {SUPPORTED_FILES}.")
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    expected = ATTACHMENT_KINDS.get(extension)
    if expected is None:
        raise unsupported
    if not content:
        raise ValueError("The file is empty.")
    detected = magic.from_buffer(content, mime=True)
    mismatch = ValueError(f"The file's content is not a .{extension} file.")

    if expected in TEXT_TYPES:
        if not (detected.startswith("text/") or detected in _TEXT_DETECTED):
            raise mismatch
        if "\x00" in _text_of(content):
            raise mismatch
        return expected, detected

    if expected in _OFFICE_MAIN_PART:
        if detected != expected and detected not in _OFFICE_DETECTED:
            raise mismatch
        # refuses a damaged file, and one that would unpack to too much data, before anything opens it
        check_office_archive(content, MAX_ATTACHMENT_UNPACKED_BYTES)
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            parts = [name.lower() for name in archive.namelist()]
        if _OFFICE_MAIN_PART[expected] not in parts:
            raise mismatch
        if any(part.endswith("vbaproject.bin") or "/activex/" in f"/{part}" for part in parts):
            raise ValueError("Files with macros or ActiveX controls are not accepted.")
        return expected, expected

    if detected != expected:
        raise mismatch
    return expected, detected


class AttachmentService:
    """Service for handling chat file attachments."""

    def __init__(self):
        """Initialize attachment service."""
        self.s3_storage = S3StorageService()

    async def upload_attachment(
        self,
        file_content: bytes | BinaryIO,
        filename: str,
        content_type: str,
        tenant_id: UUID,
        conversation_id: UUID,
    ) -> dict:
        """
        Upload a file attachment for chat.

        Args:
            file_content: File content as bytes or file-like object
            filename: Original filename
            content_type: MIME type of the file
            tenant_id: Tenant UUID
            conversation_id: Conversation UUID

        Returns:
            dict: Attachment metadata

        Raises:
            ValueError: If file type not supported or file too large
        """
        if not isinstance(file_content, bytes):
            file_content.seek(0)
            file_content = file_content.read()

        if len(file_content) > MAX_FILE_SIZE:
            raise ValueError(
                f"File size ({len(file_content)} bytes) exceeds maximum allowed size ({MAX_FILE_SIZE} bytes)"
            )
        file_size = len(file_content)

        # SECURITY: the type comes from the file's name and content together, never from the client's header
        content_type, detected = _checked(filename, file_content)

        # Generate unique file ID
        file_id = str(uuid4())

        # Sanitize filename for S3 key and metadata (S3 metadata must be ASCII-only)
        safe_filename = filename.encode("ascii", "replace").decode("ascii").replace("?", "_")

        # Generate S3 key
        timestamp = datetime.now(UTC)
        date_path = timestamp.strftime("%Y/%m/%d")
        s3_key = f"tenants/{tenant_id}/chat-attachments/{conversation_id}/{date_path}/{file_id}_{safe_filename}"

        # The object is handed back as a presigned link. HTML (or anything else a browser would run) must
        # not open as a page on the storage origin, so it is stored as an opaque download; file_type in
        # the attachment keeps the real type for text extraction.
        from src.controllers.files import stored_content_type

        # by what the content looks like, not by its name: a .md that is really a web page is still not served as one
        storage_content_type, storage_disposition = stored_content_type(safe_filename, detected)

        # Upload to S3
        logger.info(f"Uploading chat attachment: {filename} ({content_type})")
        # Storage and parsing are blocking work: keep them off the event loop
        result = await asyncio.to_thread(
            self.s3_storage.upload_file,
            file_content=file_content,
            key=s3_key,
            content_type=storage_content_type,
            content_disposition=storage_disposition,
            metadata={
                "tenant_id": str(tenant_id),
                "conversation_id": str(conversation_id),
                "original_filename": safe_filename,
                "file_id": file_id,
            },
        )

        # Extract text from documents if applicable
        extracted_text = None
        if content_type in SUPPORTED_DOCUMENT_TYPES:
            try:
                extracted_text = await self._extract_text(
                    file_content=file_content,
                    content_type=content_type,
                    filename=filename,
                )
                logger.info(f"Extracted {len(extracted_text)} characters from {filename}")
            except Exception as e:
                logger.warning(f"Failed to extract text from {filename}: {e}")

        # Generate presigned URL for download (valid for 1 hour)
        file_url = self.s3_storage.generate_presigned_url(s3_key, expiration=3600)

        # Generate thumbnail URL for images
        thumbnail_url = None
        if content_type in SUPPORTED_IMAGE_TYPES:
            thumbnail_url = file_url  # For now, use same URL. Can add thumbnail generation later

        # Build attachment metadata
        attachment = {
            "file_id": file_id,
            "file_name": filename,
            "file_type": content_type,
            "file_size": file_size,
            "file_url": result["url"],  # S3 URL
            "download_url": file_url,  # Presigned URL
            "thumbnail_url": thumbnail_url,
            "extracted_text": extracted_text,
            "s3_key": s3_key,
            "uploaded_at": timestamp.isoformat(),
        }

        logger.info(f"Successfully uploaded attachment: {file_id}")
        return attachment

    async def _extract_text(
        self,
        file_content: bytes,
        content_type: str,
        filename: str,
    ) -> str | None:
        """
        Extract text from document.

        Args:
            file_content: File content as bytes
            content_type: MIME type
            filename: Original filename

        Returns:
            str: Extracted text or None
        """
        try:
            text = await asyncio.to_thread(self._extract_text_sync, file_content, content_type)
            if text is None:
                logger.info(f"Text extraction for {content_type} not supported")
            return text

        except Exception as e:
            logger.error(f"Error extracting text from {filename}: {e}")
            return None

    def _extract_text_sync(self, file_content: bytes, content_type: str) -> str | None:
        """Bounded text extraction; runs in a worker thread."""
        if content_type in TEXT_TYPES:
            return _text_of(file_content)[:MAX_ATTACHMENT_TEXT_CHARS]
        if content_type == "application/pdf":
            return pdf_text_pypdf(file_content, MAX_ATTACHMENT_PDF_PAGES, MAX_ATTACHMENT_TEXT_CHARS)
        if content_type == DOCX_TYPE:
            check_office_archive(file_content, MAX_ATTACHMENT_UNPACKED_BYTES)
            return self._extract_text_from_docx(file_content)[:MAX_ATTACHMENT_TEXT_CHARS]
        if content_type == XLSX_TYPE:
            return xlsx_text(file_content, MAX_ATTACHMENT_TEXT_CHARS, MAX_ATTACHMENT_UNPACKED_BYTES)
        return None

    def _extract_text_from_pdf(self, file_content: bytes) -> str:
        """Extract text from PDF file."""
        text_parts = []

        try:
            pdf_file = io.BytesIO(file_content)
            pdf_reader = pypdf.PdfReader(pdf_file)

            for page_num, page in enumerate(pdf_reader.pages):
                try:
                    text = page.extract_text()
                    if text and text.strip():
                        text_parts.append(f"--- Page {page_num + 1} ---\n{text}")
                except Exception as e:
                    logger.warning(f"Error extracting text from page {page_num + 1}: {e}")
                    continue

            return "\n\n".join(text_parts)

        except Exception as e:
            logger.error(f"Error reading PDF: {e}")
            raise

    def _extract_text_from_docx(self, file_content: bytes) -> str:
        """Extract text from DOCX file."""
        text_parts = []

        try:
            docx_file = io.BytesIO(file_content)
            doc = docx.Document(docx_file)

            for para in doc.paragraphs:
                if para.text.strip():
                    text_parts.append(para.text)

            # Extract text from tables
            for table in doc.tables:
                for row in table.rows:
                    row_text = " | ".join(cell.text.strip() for cell in row.cells)
                    if row_text.strip():
                        text_parts.append(row_text)

            return "\n\n".join(text_parts)

        except Exception as e:
            logger.error(f"Error reading DOCX: {e}")
            raise

    def validate_attachments(self, attachments: list[dict]) -> None:
        """
        Validate attachment list.

        Args:
            attachments: List of attachment metadata

        Raises:
            ValueError: If validation fails
        """
        if len(attachments) > MAX_FILES_PER_MESSAGE:
            raise ValueError(f"Too many attachments. Maximum {MAX_FILES_PER_MESSAGE} files per message.")

        total_size = sum(att.get("file_size", 0) for att in attachments)
        if total_size > MAX_FILE_SIZE * MAX_FILES_PER_MESSAGE:
            raise ValueError("Total attachment size exceeds maximum allowed size")

    def get_attachment_context(self, attachments: list[dict]) -> str:
        """
        Generate context string from attachments for LLM.

        Args:
            attachments: List of attachment metadata

        Returns:
            str: Context string
        """
        if not attachments:
            return ""

        context_parts = ["The user has attached the following files:"]

        for att in attachments:
            file_name = att.get("file_name", "unknown")
            file_type = att.get("file_type", "unknown")
            file_size = att.get("file_size", 0)

            context_parts.append(f"\n- {file_name} ({file_type}, {file_size} bytes)")

            # Include download URL so the agent can reference or re-upload the file
            download_url = att.get("download_url") or att.get("file_url")
            if download_url:
                context_parts.append(f"  Download URL: {download_url}")

            # Include extracted text if available
            extracted_text = att.get("extracted_text")
            if extracted_text:
                # Truncate if too long
                max_text_length = 5000
                if len(extracted_text) > max_text_length:
                    extracted_text = extracted_text[:max_text_length] + "... (truncated)"
                context_parts.append(f"  Content:\n  {extracted_text}")

        return "\n".join(context_parts)

    def is_image_attachment(self, attachment: dict) -> bool:
        """Check if attachment is an image."""
        return attachment.get("file_type") in SUPPORTED_IMAGE_TYPES

    def get_image_attachments(self, attachments: list[dict]) -> list[dict]:
        """Get only image attachments from list."""
        return [att for att in attachments if self.is_image_attachment(att)]
