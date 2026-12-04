"""Unit tests for ImageExtractor (PDF / DOCX / HTML image extraction)."""

import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from PIL import Image

from src.services.document.image_extractor import ImageExtractor

MODULE = "src.services.document.image_extractor"


def _png(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def s3():
    service = MagicMock()
    service.download_file_content = AsyncMock(return_value=b"raw-bytes")
    service.upload_file_content = AsyncMock(side_effect=lambda file_content, key, content_type: f"https://s3/{key}")
    return service


@pytest.fixture
def extractor(s3):
    return ImageExtractor(s3)


def _fake_pdf(pages: list[list[tuple]], images: dict[int, dict]):
    """Build a fake fitz document: pages is a list of per-page image tuples."""
    doc = MagicMock()
    doc.__len__.return_value = len(pages)
    page_mocks = []
    for image_list in pages:
        page = MagicMock()
        page.get_images.return_value = image_list
        page_mocks.append(page)
    doc.__getitem__.side_effect = lambda i: page_mocks[i]

    def _extract(xref):
        if xref not in images:
            raise RuntimeError("bad xref")
        return images[xref]

    doc.extract_image.side_effect = _extract
    return doc


class TestExtractFromPdf:
    async def test_local_pdf_uploads_large_images_and_skips_small_and_broken(self, extractor, s3):
        big = _png(200, 150)
        doc = _fake_pdf(
            pages=[[(1,), (2,)], [(3,), (4,)]],
            images={
                1: {"image": big, "ext": "png"},
                2: {"image": _png(10, 10), "ext": "png"},
                # xref 3 missing -> extract_image raises, extraction continues
                4: {"image": big, "ext": "png"},
            },
        )
        doc_id = uuid4()
        with patch(f"{MODULE}.fitz.open", return_value=doc) as mock_open:
            result = await extractor.extract_images_from_pdf("/tmp/file.pdf", doc_id, 7)

        mock_open.assert_called_once_with("/tmp/file.pdf")
        s3.download_file_content.assert_not_awaited()
        assert [(r["page"], r["index"]) for r in result] == [(1, 1), (2, 2)]
        first = result[0]
        assert first["filename"] == "image_1_1.png"
        assert first["s3_key"] == f"knowledge-bases/kb-7/documents/doc-{doc_id}/images/image_1_1.png"
        assert first["s3_url"] == f"https://s3/{first['s3_key']}"
        assert (first["width"], first["height"]) == (200, 150)
        assert first["format"] == "PNG"
        assert first["size_bytes"] == len(big)
        s3.upload_file_content.assert_any_await(file_content=big, key=first["s3_key"], content_type="image/png")
        assert s3.upload_file_content.await_count == 2
        doc.close.assert_called_once()

    async def test_remote_pdf_is_downloaded_first(self, extractor, s3):
        doc = _fake_pdf(pages=[[]], images={})
        with patch(f"{MODULE}.fitz.open", return_value=doc) as mock_open:
            result = await extractor.extract_images_from_pdf("s3://bucket/file.pdf", uuid4(), 1)

        assert result == []
        s3.download_file_content.assert_awaited_once_with("s3://bucket/file.pdf")
        mock_open.assert_called_once_with(stream=b"raw-bytes", filetype="pdf")

    async def test_min_dimensions_are_configurable(self, extractor):
        doc = _fake_pdf(pages=[[(1,)]], images={1: {"image": _png(20, 20), "ext": "png"}})
        with patch(f"{MODULE}.fitz.open", return_value=doc):
            result = await extractor.extract_images_from_pdf("a.pdf", uuid4(), 1, min_width=10, min_height=10)
        assert len(result) == 1

    async def test_open_failure_returns_empty_list(self, extractor):
        with patch(f"{MODULE}.fitz.open", side_effect=RuntimeError("corrupt")):
            assert await extractor.extract_images_from_pdf("a.pdf", uuid4(), 1) == []


def _fake_docx(rels: dict):
    return SimpleNamespace(part=SimpleNamespace(rels=rels))


def _rel(target_ref: str, blob: bytes | None):
    return SimpleNamespace(target_ref=target_ref, target_part=SimpleNamespace(blob=blob))


class TestExtractFromDocx:
    async def test_local_docx_extracts_only_valid_large_images(self, extractor, s3):
        big = _png(300, 120)
        doc = _fake_docx(
            {
                "r1": _rel("styles.xml", b"ignored"),
                "r2": _rel("media/image1.png", big),
                "r3": _rel("media/image2.png", _png(5, 5)),
                "r4": _rel("media/image3.png", b"not an image"),
                "r5": _rel("media/image4.png", big),
            }
        )
        doc_id = uuid4()
        with patch(f"{MODULE}.DocxDocument", return_value=doc) as mock_docx:
            result = await extractor.extract_images_from_docx("/tmp/a.docx", doc_id, 3)

        mock_docx.assert_called_once_with("/tmp/a.docx")
        assert [r["index"] for r in result] == [1, 2]
        assert [r["filename"] for r in result] == ["image_1.png", "image_2.png"]
        assert result[0]["s3_key"] == f"knowledge-bases/kb-3/documents/doc-{doc_id}/images/image_1.png"
        assert result[0]["format"] == "PNG"
        assert (result[0]["width"], result[0]["height"]) == (300, 120)
        assert result[0]["size_bytes"] == len(big)
        assert s3.upload_file_content.await_count == 2

    async def test_remote_docx_is_downloaded_into_memory(self, extractor, s3):
        with patch(f"{MODULE}.DocxDocument", return_value=_fake_docx({})) as mock_docx:
            result = await extractor.extract_images_from_docx("https://host/a.docx", uuid4(), 3)

        assert result == []
        s3.download_file_content.assert_awaited_once_with("https://host/a.docx")
        stream = mock_docx.call_args.args[0]
        assert isinstance(stream, io.BytesIO)
        assert stream.getvalue() == b"raw-bytes"

    async def test_open_failure_returns_empty_list(self, extractor):
        with patch(f"{MODULE}.DocxDocument", side_effect=ValueError("bad zip")):
            assert await extractor.extract_images_from_docx("a.docx", uuid4(), 3) == []


class TestExtractFromHtml:
    async def test_collects_image_references(self, extractor):
        html = """
        <img src="/a.png" alt="A" title="T" width="10" height="20">
        <img>
        <img src="data:image/png;base64,AAAA">
        <img src="https://cdn.example.com/b.jpg">
        """
        result = await extractor.extract_images_from_html(html, uuid4(), 1, base_url="https://example.com/docs/")

        assert result == [
            {
                "index": 1,
                "url": "https://example.com/a.png",
                "alt": "A",
                "title": "T",
                "width": "10",
                "height": "20",
            },
            {
                "index": 4,
                "url": "https://cdn.example.com/b.jpg",
                "alt": "",
                "title": "",
                "width": None,
                "height": None,
            },
        ]

    async def test_relative_url_kept_without_base_url(self, extractor):
        result = await extractor.extract_images_from_html('<img src="rel/c.gif">', uuid4(), 1)
        assert [r["url"] for r in result] == ["rel/c.gif"]

    async def test_bad_tag_is_skipped_and_parser_failure_returns_empty(self, extractor):
        good = MagicMock()
        good.get.side_effect = lambda key, default=None: {"src": "http://x/y.png"}.get(key, default)
        bad = MagicMock()
        bad.get.side_effect = RuntimeError("boom")
        soup = MagicMock()
        soup.find_all.return_value = [bad, good]
        with patch("bs4.BeautifulSoup", return_value=soup):
            result = await extractor.extract_images_from_html("<html/>", uuid4(), 1)
        assert [r["index"] for r in result] == [2]

        with patch("bs4.BeautifulSoup", side_effect=RuntimeError("parser down")):
            assert await extractor.extract_images_from_html("<html/>", uuid4(), 1) == []


class TestExtractImagesDispatch:
    async def test_dispatches_by_file_type(self, extractor):
        doc_id = uuid4()
        extractor.extract_images_from_pdf = AsyncMock(return_value=["pdf"])
        extractor.extract_images_from_docx = AsyncMock(return_value=["docx"])
        extractor.extract_images_from_html = AsyncMock(return_value=["html"])

        assert await extractor.extract_images("a.pdf", "PDF", doc_id, 1, min_width=5) == ["pdf"]
        extractor.extract_images_from_pdf.assert_awaited_once_with("a.pdf", doc_id, 1, min_width=5)

        assert await extractor.extract_images("a.doc", "doc", doc_id, 1) == ["docx"]
        extractor.extract_images_from_docx.assert_awaited_once_with("a.doc", doc_id, 1)

        assert await extractor.extract_images("a.htm", "htm", doc_id, 1, html_content="<p/>", base_url="http://b") == [
            "html"
        ]
        extractor.extract_images_from_html.assert_awaited_once_with("<p/>", doc_id, 1, "http://b")

    async def test_unsupported_type_returns_empty(self, extractor):
        assert await extractor.extract_images("a.txt", "txt", uuid4(), 1) == []
