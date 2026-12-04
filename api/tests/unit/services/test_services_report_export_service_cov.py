"""Unit tests for src/services/report_export_service.py."""

import io
import json
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pandas as pd
import pytest

from src.services import report_export_service as mod
from src.services.report_export_service import ReportExportService, _sanitize_row

TENANT_ID = uuid4()


@pytest.fixture
def storage(monkeypatch):
    backend = MagicMock()
    monkeypatch.setattr(mod, "get_storage_service", lambda: backend)
    return backend


@pytest.fixture
def service(storage):
    svc = ReportExportService(AsyncMock(), TENANT_ID)
    svc._store_report = AsyncMock(side_effect=lambda filename, content: f"reports/{filename}")
    return svc


def _stored(service):
    return service._store_report.await_args.args


def test_sanitize_row_neutralises_formula_prefixes():
    row = {"a": "=SUM(A1)", "b": "+1", "c": "-2", "d": "@cmd", "e": "plain", "f": -5, "g": None}
    assert _sanitize_row(row) == {
        "a": "'=SUM(A1)",
        "b": "'+1",
        "c": "'-2",
        "d": "'@cmd",
        "e": "plain",
        "f": -5,
        "g": None,
    }


@pytest.mark.parametrize("filename", ["", ".", "..", "a/b.csv", "a\\b.csv", "a%2f.csv", "a?.csv", "a#.csv", "a\n.csv"])
async def test_store_report_rejects_unsafe_filenames(storage, filename):
    svc = ReportExportService(AsyncMock(), TENANT_ID)
    with pytest.raises(ValueError, match="Invalid report filename"):
        await svc._store_report(filename, b"x")
    storage.save_file.assert_not_called()


async def test_store_report_saves_under_tenant_prefix(storage, monkeypatch, tmp_path):
    monkeypatch.setattr(mod.storage_config, "STORAGE_TYPE", "local")
    monkeypatch.setattr(mod.storage_config, "STORAGE_LOCAL_PATH", str(tmp_path))
    svc = ReportExportService(AsyncMock(), TENANT_ID)

    key = await svc._store_report("r.csv", b"data")

    assert key.startswith(f"reports/{TENANT_ID}/")
    assert key.endswith("_r.csv")
    storage.save_file.assert_called_once_with(key, b"data")


async def test_export_to_csv_sanitises_and_names_file(service):
    result = await service.export_to_csv([{"name": "=HYPERLINK(1)", "n": 1}, {"name": "ok", "n": 2}], "sales")

    assert result == {
        "success": True,
        "format": "csv",
        "file_path": "reports/sales.csv",
        "file_name": "sales.csv",
        "file_size": result["file_size"],
        "rows": 2,
        "columns": 2,
    }
    filename, content = _stored(service)
    assert filename == "sales.csv"
    assert content.decode().splitlines() == ["name,n", "'=HYPERLINK(1),1", "ok,2"]
    assert result["file_size"] == len(content.decode())


async def test_export_to_csv_default_name_empty_data_and_failure(service):
    assert await service.export_to_csv([]) == {"success": False, "message": "No data to export"}

    result = await service.export_to_csv([{"a": 1}])
    assert result["file_name"].startswith("report_")
    assert result["file_name"].endswith(".csv")

    assert (await service.export_to_csv([{"a": 1}], "keep.csv"))["file_name"] == "keep.csv"

    service._store_report.side_effect = RuntimeError("disk full")
    failed = await service.export_to_csv([{"a": 1}])
    assert failed == {"success": False, "message": "CSV export failed: disk full", "error": "disk full"}


async def test_export_to_excel_single_sheet(service):
    result = await service.export_to_excel([{"v": "=1+1"}, {"v": "x"}], "book", sheet_name="Data")

    assert result["success"] is True
    assert result["format"] == "excel"
    assert result["file_name"] == "book.xlsx"
    filename, content = _stored(service)
    assert filename == "book.xlsx"
    assert result["file_size"] == len(content)
    sheets = pd.read_excel(io.BytesIO(content), sheet_name=None)
    assert list(sheets) == ["Data"]
    assert sheets["Data"]["v"].tolist() == ["'=1+1", "x"]


async def test_export_to_excel_multiple_sheets_skips_empty(service):
    result = await service.export_to_excel({"One": [{"a": "@x"}], "Empty": [], "Two": [{"b": 2}]})

    assert result["success"] is True
    assert result["file_name"].startswith("report_")
    assert result["file_name"].endswith(".xlsx")
    sheets = pd.read_excel(io.BytesIO(_stored(service)[1]), sheet_name=None)
    assert list(sheets) == ["One", "Two"]
    assert sheets["One"]["a"].tolist() == ["'@x"]
    assert sheets["Two"]["b"].tolist() == [2]


async def test_export_to_excel_empty_and_failure(service):
    assert await service.export_to_excel([]) == {"success": False, "message": "No data to export"}
    assert (await service.export_to_excel([{"a": 1}], "x.xlsx"))["file_name"] == "x.xlsx"

    service._store_report.side_effect = RuntimeError("boom")
    failed = await service.export_to_excel([{"a": 1}])
    assert failed == {"success": False, "message": "Excel export failed: boom", "error": "boom"}


async def test_export_to_json_pretty_and_compact(service):
    data = {"rows": [1, 2], "id": TENANT_ID}

    pretty = await service.export_to_json(data, "out")
    assert pretty["file_name"] == "out.json"
    assert pretty["format"] == "json"
    content = _stored(service)[1].decode()
    assert "\n  " in content
    assert json.loads(content) == {"rows": [1, 2], "id": str(TENANT_ID)}

    compact = await service.export_to_json(data, "out.json", pretty=False)
    assert compact["file_name"] == "out.json"
    assert "\n" not in _stored(service)[1].decode()

    auto = await service.export_to_json([1])
    assert auto["file_name"].startswith("report_")
    assert auto["file_name"].endswith(".json")


async def test_export_to_json_empty_and_failure(service):
    assert await service.export_to_json({}) == {"success": False, "message": "No data to export"}
    service._store_report.side_effect = RuntimeError("boom")
    failed = await service.export_to_json({"a": 1})
    assert failed == {"success": False, "message": "JSON export failed: boom", "error": "boom"}


async def test_export_to_html_escapes_title_and_cells(service):
    result = await service.export_to_html([{"c": "<script>x</script>"}], "page", title="<b>Q1</b>")

    assert result["success"] is True
    assert result["file_name"] == "page.html"
    assert result["rows"] == 1
    html_text = _stored(service)[1].decode()
    assert "<title>&lt;b&gt;Q1&lt;/b&gt;</title>" in html_text
    assert "<script>" not in html_text
    assert "&lt;script&gt;x&lt;/script&gt;" in html_text
    assert "Total rows: 1" in html_text
    assert result["file_size"] == len(html_text)


async def test_export_to_html_names_empty_and_failure(service):
    assert await service.export_to_html([]) == {"success": False, "message": "No data to export"}
    assert (await service.export_to_html([{"a": 1}], "x.html"))["file_name"] == "x.html"
    auto = await service.export_to_html([{"a": 1}])
    assert auto["file_name"].startswith("report_")
    assert auto["file_name"].endswith(".html")

    service._store_report.side_effect = RuntimeError("boom")
    failed = await service.export_to_html([{"a": 1}])
    assert failed == {"success": False, "message": "HTML export failed: boom", "error": "boom"}


async def test_export_to_pdf_reports_not_implemented(service):
    result = await service.export_to_pdf([{"a": 1}])
    assert result["success"] is False
    assert "not yet implemented" in result["error"]
    service._store_report.assert_not_awaited()


@pytest.mark.parametrize(
    ("fmt", "method", "kwargs"),
    [
        ("CSV", "export_to_csv", {}),
        ("excel", "export_to_excel", {"sheet_name": "S"}),
        ("xlsx", "export_to_excel", {}),
        ("json", "export_to_json", {"pretty": False}),
        ("html", "export_to_html", {"title": "T"}),
        ("pdf", "export_to_pdf", {"title": "T"}),
    ],
)
async def test_export_report_dispatches_by_format(service, monkeypatch, fmt, method, kwargs):
    handler = AsyncMock(return_value={"success": True, "via": method})
    monkeypatch.setattr(service, method, handler)
    data = [{"a": 1}]

    assert await service.export_report(data, format=fmt, filename="f", **kwargs) == {"success": True, "via": method}
    handler.assert_awaited_once_with(data, "f", **kwargs)


async def test_export_report_unsupported_format(service):
    result = await service.export_report([{"a": 1}], format="docx")
    assert result["success"] is False
    assert "Unsupported export format: docx" in result["message"]
