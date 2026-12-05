"""Coverage tests for google_drive_tools.py: token resolution plus success/error paths of Drive, Docs and Sheets."""

import base64
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.agents.internal_tools import google_drive_tools as gd

MOD = "src.services.agents.internal_tools.google_drive_tools"

FILE_ID = "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgVE2upms"
FOLDER_ID = "1C3B5A7Z9X2W4V6U8T0S1R3Q5P7O9N2M4L6K8J0I1H3G"
PERM_ID = "abcdefghijklmnopqrstuvwxyz"
CTX = SimpleNamespace(agent_id="agent-1")


class FakeResponse:
    def __init__(self, status=200, payload=None, text="", body=b""):
        self.status = status
        self._payload = payload if payload is not None else {}
        self._text = text
        self._body = body

    async def json(self):
        return self._payload

    async def text(self):
        return self._text

    async def read(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Records every request and replays queued responses in order."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def _request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self._responses.pop(0)

    def get(self, url, **kwargs):
        return self._request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._request("POST", url, **kwargs)

    def patch(self, url, **kwargs):
        return self._request("PATCH", url, **kwargs)

    def put(self, url, **kwargs):
        return self._request("PUT", url, **kwargs)

    def delete(self, url, **kwargs):
        return self._request("DELETE", url, **kwargs)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def drive(monkeypatch):
    """Returns a function installing a FakeSession with the given responses; auth is stubbed to 'tok'."""
    token = AsyncMock(return_value="tok")
    monkeypatch.setattr(gd, "_get_google_drive_access_token", token)

    def install(*responses):
        session = FakeSession(responses)
        monkeypatch.setattr(gd.aiohttp, "ClientSession", lambda: session)
        session.token_mock = token
        return session

    return install


# ---------------------------------------------------------------------------
# _get_google_drive_access_token
# ---------------------------------------------------------------------------


def _result(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


@pytest.fixture
def token_env(monkeypatch):
    db = MagicMock()
    db.execute = AsyncMock()
    ctx = SimpleNamespace(db_session=db, agent_id=uuid.uuid4(), tenant_id=uuid.uuid4())
    personal = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "src.services.agents.credential_resolver.CredentialResolver.get_personal_token_record", personal
    )
    monkeypatch.setattr("src.services.agents.security.decrypt_value", lambda v: v.removeprefix("enc:"))

    def setup(agent_tool, oauth_app=None, user_token=None):
        db.execute.side_effect = [_result(agent_tool), _result(oauth_app)]
        personal.return_value = user_token

    return SimpleNamespace(ctx=ctx, setup=setup, personal=personal, db=db)


TOOL = SimpleNamespace(oauth_app_id=3)


class TestGetAccessToken:
    async def test_no_agent_tool(self, token_env):
        token_env.setup(None)
        with pytest.raises(ValueError, match="No OAuth app configured for tool my_tool"):
            await gd._get_google_drive_access_token(token_env.ctx, "my_tool")

    async def test_no_oauth_app(self, token_env):
        token_env.setup(TOOL, None)
        with pytest.raises(ValueError, match="No active Google Drive OAuth app"):
            await gd._get_google_drive_access_token(token_env.ctx, "my_tool")

    async def test_user_token_preferred(self, token_env):
        app = SimpleNamespace(id=3, app_name="Drive", access_token="enc:app")
        token_env.setup(TOOL, app, SimpleNamespace(access_token="enc:user"))
        assert await gd._get_google_drive_access_token(token_env.ctx, "my_tool") == "user"
        token_env.personal.assert_awaited_once_with(3, db=token_env.db)

    async def test_falls_back_to_app_token(self, token_env):
        token_env.setup(TOOL, SimpleNamespace(id=3, app_name="Drive", access_token="enc:app"))
        assert await gd._get_google_drive_access_token(token_env.ctx, "my_tool") == "app"

    async def test_no_token(self, token_env):
        token_env.setup(TOOL, SimpleNamespace(id=3, app_name="Drive", access_token=None))
        with pytest.raises(ValueError, match="No Google Drive access token"):
            await gd._get_google_drive_access_token(token_env.ctx, "my_tool")


class TestSanitize:
    def test_rejects_file_name(self):
        with pytest.raises(ValueError, match="does not look like a valid Google Drive file ID"):
            gd._sanitize_file_id("My Budget.xlsx")


# ---------------------------------------------------------------------------
# Missing runtime context
# ---------------------------------------------------------------------------

NO_CTX_CALLS = [
    (gd.internal_google_drive_get_file, {"file_id": FILE_ID}),
    (gd.internal_google_drive_download_file, {"file_id": FILE_ID}),
    (gd.internal_google_drive_upload_file, {"name": "n", "content": "c"}),
    (gd.internal_google_drive_update_file, {"file_id": FILE_ID}),
    (gd.internal_google_drive_delete_file, {"file_id": FILE_ID}),
    (gd.internal_google_drive_search_files, {"query": "q"}),
    (gd.internal_google_drive_create_folder, {"name": "n"}),
    (gd.internal_google_drive_move_file, {"file_id": FILE_ID, "new_parent_folder_id": FOLDER_ID}),
    (gd.internal_google_drive_share_file, {"file_id": FILE_ID, "email": "a@b.c"}),
    (gd.internal_google_drive_get_permissions, {"file_id": FILE_ID}),
    (gd.internal_google_drive_remove_permission, {"file_id": FILE_ID, "permission_id": PERM_ID}),
    (gd.internal_google_docs_create_document, {"title": "t"}),
    (gd.internal_google_docs_get_content, {"document_id": FILE_ID}),
    (gd.internal_google_docs_append_content, {"document_id": FILE_ID, "content": "c"}),
    (gd.internal_google_sheets_create_spreadsheet, {"title": "t"}),
    (gd.internal_google_sheets_read_range, {"spreadsheet_id": FILE_ID}),
    (gd.internal_google_sheets_write_range, {"spreadsheet_id": FILE_ID, "range_name": "A1", "values": [[1]]}),
]


@pytest.mark.parametrize(("fn", "kwargs"), NO_CTX_CALLS, ids=[fn.__name__ for fn, _ in NO_CTX_CALLS])
async def test_requires_runtime_context(fn, kwargs):
    result = await fn(**kwargs)
    assert result == {"success": False, "error": "Runtime context not available for Google Drive authentication"}


# ---------------------------------------------------------------------------
# API failures: every tool surfaces the API error text
# ---------------------------------------------------------------------------

FAILURES = [
    (gd.internal_google_drive_list_files, {}, [(500, "boom")], "Failed to list files: boom"),
    (gd.internal_google_drive_get_file, {"file_id": FILE_ID}, [(404, "nope")], "Failed to get file: nope"),
    (
        gd.internal_google_drive_download_file,
        {"file_id": FILE_ID},
        [(403, "denied")],
        "Failed to get file metadata: denied",
    ),
    (
        gd.internal_google_drive_download_file,
        {"file_id": FILE_ID},
        [(200, ""), (500, "dl")],
        "Failed to download file: dl",
    ),
    (
        gd.internal_google_drive_upload_file,
        {"name": "n", "content": "c"},
        [(400, "bad")],
        "Failed to upload file: bad",
    ),
    (
        gd.internal_google_drive_update_file,
        {"file_id": FILE_ID, "name": "new"},
        [(400, "meta")],
        "Failed to update file metadata: meta",
    ),
    (
        gd.internal_google_drive_update_file,
        {"file_id": FILE_ID, "content": "data"},
        [(400, "content")],
        "Failed to update file content: content",
    ),
    (
        gd.internal_google_drive_update_file,
        {"file_id": FILE_ID},
        [(500, "final")],
        "Failed to get updated file: final",
    ),
    (gd.internal_google_drive_delete_file, {"file_id": FILE_ID}, [(403, "no")], "Failed to delete file: no"),
    (gd.internal_google_drive_create_folder, {"name": "n"}, [(500, "x")], "Failed to create folder: x"),
    (
        gd.internal_google_drive_move_file,
        {"file_id": FILE_ID, "new_parent_folder_id": FOLDER_ID},
        [(404, "p")],
        "Failed to get file parents: p",
    ),
    (
        gd.internal_google_drive_move_file,
        {"file_id": FILE_ID, "new_parent_folder_id": FOLDER_ID},
        [(200, ""), (403, "mv")],
        "Failed to move file: mv",
    ),
    (
        gd.internal_google_drive_share_file,
        {"file_id": FILE_ID, "email": "a@b.c"},
        [(400, "sh")],
        "Failed to share file: sh",
    ),
    (
        gd.internal_google_drive_get_permissions,
        {"file_id": FILE_ID},
        [(403, "perm")],
        "Failed to get permissions: perm",
    ),
    (
        gd.internal_google_drive_remove_permission,
        {"file_id": FILE_ID, "permission_id": PERM_ID},
        [(404, "rm")],
        "Failed to remove permission: rm",
    ),
    (gd.internal_google_docs_create_document, {"title": "t"}, [(500, "doc")], "Failed to create document: doc"),
    (
        gd.internal_google_docs_get_content,
        {"document_id": FILE_ID},
        [(404, "")],
        f"Document '{FILE_ID}' not found",
    ),
    (
        gd.internal_google_docs_get_content,
        {"document_id": FILE_ID},
        [(500, " <html>err</html>")],
        "Failed to get document: HTTP 500",
    ),
    (
        gd.internal_google_docs_get_content,
        {"document_id": FILE_ID},
        [(403, "forbidden")],
        "Failed to get document: forbidden",
    ),
    (
        gd.internal_google_docs_append_content,
        {"document_id": FILE_ID, "content": "c"},
        [(404, "")],
        f"Document '{FILE_ID}' not found",
    ),
    (
        gd.internal_google_docs_append_content,
        {"document_id": FILE_ID, "content": "c"},
        [(502, "<html>")],
        "Failed to get document: HTTP 502",
    ),
    (
        gd.internal_google_sheets_create_spreadsheet,
        {"title": "t"},
        [(500, "sheet")],
        "Failed to create spreadsheet: sheet",
    ),
    (
        gd.internal_google_sheets_read_range,
        {"spreadsheet_id": FILE_ID},
        [(400, "range")],
        "Failed to read range: range",
    ),
    (
        gd.internal_google_sheets_write_range,
        {"spreadsheet_id": FILE_ID, "range_name": "A1", "values": [[1]]},
        [(400, "write")],
        "Failed to write range: write",
    ),
]


@pytest.mark.parametrize(
    ("fn", "kwargs", "responses", "message"),
    FAILURES,
    ids=[f"{fn.__name__}-{msg.split(':')[0]}" for fn, _, _, msg in FAILURES],
)
async def test_api_failure_raises(drive, fn, kwargs, responses, message):
    drive(*[FakeResponse(status=s, text=t) for s, t in responses])
    with pytest.raises(Exception) as exc_info:
        await fn(runtime_context=CTX, **kwargs)
    assert message in str(exc_info.value)


async def test_append_failure_on_batch_update(drive):
    drive(
        FakeResponse(payload={"body": {"content": [{"endIndex": 10}]}}),
        FakeResponse(status=400, text="bad request"),
    )
    with pytest.raises(Exception, match="Failed to append content: bad request"):
        await gd.internal_google_docs_append_content(FILE_ID, "more", runtime_context=CTX)


# ---------------------------------------------------------------------------
# File operations
# ---------------------------------------------------------------------------


class TestFiles:
    async def test_list_files_with_paging_and_query(self, drive):
        session = drive(FakeResponse(payload={"files": [{"id": "f1"}], "nextPageToken": "n2"}))

        result = await gd.internal_google_drive_list_files(
            page_size=5000,
            page_token="p1",
            query="name contains 'x'",
            runtime_context=CTX,
            config={"_tool_name": "custom_tool"},
        )

        method, url, kwargs = session.calls[0]
        assert (method, url) == ("GET", f"{gd.DRIVE_API_BASE}/files")
        assert kwargs["params"]["pageSize"] == 1000
        assert kwargs["params"]["pageToken"] == "p1"
        assert kwargs["params"]["q"] == "name contains 'x'"
        assert kwargs["headers"]["Authorization"] == "Bearer tok"
        session.token_mock.assert_awaited_once_with(CTX, "custom_tool")
        assert result == {"files": [{"id": "f1"}], "next_page_token": "n2", "total_returned": 1}

    async def test_search_delegates_to_list(self, drive):
        session = drive(FakeResponse(payload={"files": []}))
        result = await gd.internal_google_drive_search_files("fullText contains 'a'", page_size=7, runtime_context=CTX)
        assert session.calls[0][2]["params"]["q"] == "fullText contains 'a'"
        assert session.calls[0][2]["params"]["pageSize"] == 7
        assert result["total_returned"] == 0

    async def test_get_file(self, drive):
        session = drive(FakeResponse(payload={"id": FILE_ID, "name": "a.pdf"}))
        result = await gd.internal_google_drive_get_file(FILE_ID + ".", runtime_context=CTX)
        assert session.calls[0][1] == f"{gd.DRIVE_API_BASE}/files/{FILE_ID}"
        assert result == {"id": FILE_ID, "name": "a.pdf"}

    async def test_download_file(self, drive):
        session = drive(
            FakeResponse(payload={"name": "a.bin", "mimeType": "application/octet-stream", "size": "3"}),
            FakeResponse(body=b"\x00\x01\x02"),
        )

        result = await gd.internal_google_drive_download_file(FILE_ID, runtime_context=CTX)

        assert session.calls[1][2]["params"] == {"alt": "media"}
        assert result == {
            "file_id": FILE_ID,
            "name": "a.bin",
            "mime_type": "application/octet-stream",
            "size": "3",
            "content": base64.b64encode(b"\x00\x01\x02").decode(),
            "encoding": "base64",
        }

    async def test_upload_file_base64_with_parent_and_description(self, drive):
        session = drive(FakeResponse(status=201, payload={"id": "new"}))
        content = base64.b64encode(b"hello world").decode()

        result = await gd.internal_google_drive_upload_file(
            "notes.txt", content, parent_folder_id=FOLDER_ID, description="desc", runtime_context=CTX
        )

        method, url, kwargs = session.calls[0]
        assert method == "POST"
        assert "uploadType=multipart" in url
        assert kwargs["headers"]["Content-Type"].startswith("multipart/related; boundary=")
        body = kwargs["data"]
        assert "hello world" in body
        metadata = json.loads(body.split("\r\n")[3])
        assert metadata == {
            "name": "notes.txt",
            "mimeType": "text/plain",
            "parents": [FOLDER_ID],
            "description": "desc",
        }
        assert result == {"id": "new"}

    async def test_upload_file_plain_text_fallback(self, drive):
        session = drive(FakeResponse(payload={"id": "new"}))
        # Not valid base64 (bad padding) -> uploaded verbatim.
        await gd.internal_google_drive_upload_file("a.txt", "plain", runtime_context=CTX)
        assert "\r\nplain\r\n" in session.calls[0][2]["data"]

    async def test_update_metadata_and_content(self, drive):
        session = drive(FakeResponse(), FakeResponse(), FakeResponse(payload={"id": FILE_ID, "name": "renamed"}))
        content = base64.b64encode(b"new bytes").decode()

        result = await gd.internal_google_drive_update_file(
            FILE_ID, name="renamed", content=content, description="", runtime_context=CTX
        )

        assert [c[0] for c in session.calls] == ["PATCH", "PATCH", "GET"]
        assert session.calls[0][2]["json"] == {"name": "renamed", "description": ""}
        assert session.calls[1][1].endswith("?uploadType=media")
        assert session.calls[1][2]["data"] == b"new bytes"
        assert session.calls[1][2]["headers"]["Content-Type"] == "application/octet-stream"
        assert result == {"id": FILE_ID, "name": "renamed"}

    async def test_update_content_plain_text_fallback(self, drive):
        session = drive(FakeResponse(), FakeResponse(payload={"id": FILE_ID}))
        await gd.internal_google_drive_update_file(FILE_ID, content="plain", runtime_context=CTX)
        assert session.calls[0][2]["data"] == b"plain"

    async def test_update_nothing_just_fetches(self, drive):
        session = drive(FakeResponse(payload={"id": FILE_ID}))
        result = await gd.internal_google_drive_update_file(FILE_ID, runtime_context=CTX)
        assert [c[0] for c in session.calls] == ["GET"]
        assert result == {"id": FILE_ID}

    async def test_delete_file(self, drive):
        session = drive(FakeResponse(status=204))
        result = await gd.internal_google_drive_delete_file(FILE_ID, runtime_context=CTX)
        assert session.calls[0][:2] == ("DELETE", f"{gd.DRIVE_API_BASE}/files/{FILE_ID}")
        assert result == {"success": True, "file_id": FILE_ID, "message": "File deleted successfully"}


class TestFoldersAndSharing:
    async def test_create_folder_in_parent(self, drive):
        session = drive(FakeResponse(payload={"id": "folder"}))
        result = await gd.internal_google_drive_create_folder(
            "Reports", parent_folder_id=FOLDER_ID, runtime_context=CTX
        )
        assert session.calls[0][2]["json"] == {
            "name": "Reports",
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [FOLDER_ID],
        }
        assert result == {"id": "folder"}

    async def test_create_folder_in_root(self, drive):
        session = drive(FakeResponse(status=201, payload={"id": "folder"}))
        await gd.internal_google_drive_create_folder("Reports", runtime_context=CTX)
        assert "parents" not in session.calls[0][2]["json"]

    async def test_move_file(self, drive):
        session = drive(
            FakeResponse(payload={"parents": ["old1", "old2"]}),
            FakeResponse(payload={"id": FILE_ID, "parents": [FOLDER_ID]}),
        )

        result = await gd.internal_google_drive_move_file(FILE_ID, FOLDER_ID + ",", runtime_context=CTX)

        params = session.calls[1][2]["params"]
        assert session.calls[1][0] == "PATCH"
        assert params["addParents"] == FOLDER_ID
        assert params["removeParents"] == "old1,old2"
        assert result["parents"] == [FOLDER_ID]

    async def test_share_file(self, drive):
        session = drive(FakeResponse(payload={"id": "perm1", "role": "writer"}))

        result = await gd.internal_google_drive_share_file(
            FILE_ID, "a@b.c", role="writer", send_notification=False, runtime_context=CTX
        )

        method, url, kwargs = session.calls[0]
        assert (method, url) == ("POST", f"{gd.DRIVE_API_BASE}/files/{FILE_ID}/permissions")
        assert kwargs["json"] == {"type": "user", "role": "writer", "emailAddress": "a@b.c"}
        assert kwargs["params"] == {"sendNotificationEmail": "false"}
        assert result == {"id": "perm1", "role": "writer"}

    async def test_get_permissions(self, drive):
        session = drive(FakeResponse(payload={"permissions": [{"id": "p"}]}))
        result = await gd.internal_google_drive_get_permissions(FILE_ID, runtime_context=CTX)
        assert session.calls[0][1].endswith(f"/files/{FILE_ID}/permissions")
        assert result == {"permissions": [{"id": "p"}]}

    async def test_remove_permission(self, drive):
        session = drive(FakeResponse(status=204))
        result = await gd.internal_google_drive_remove_permission(FILE_ID, PERM_ID, runtime_context=CTX)
        assert session.calls[0][:2] == ("DELETE", f"{gd.DRIVE_API_BASE}/files/{FILE_ID}/permissions/{PERM_ID}")
        assert result == {"success": True, "message": "Permission removed successfully"}


# ---------------------------------------------------------------------------
# Docs & Sheets
# ---------------------------------------------------------------------------


class TestDocs:
    async def test_create_document_with_content(self, drive):
        session = drive(FakeResponse(payload={"id": "doc1"}), FakeResponse())

        result = await gd.internal_google_docs_create_document(
            "Spec", content="Hello", parent_folder_id=FOLDER_ID, runtime_context=CTX
        )

        assert session.calls[0][2]["json"] == {
            "name": "Spec",
            "mimeType": "application/vnd.google-apps.document",
            "parents": [FOLDER_ID],
        }
        assert session.calls[1][1] == f"{gd.DOCS_API_BASE}/documents/doc1:batchUpdate"
        assert session.calls[1][2]["json"]["requests"][0]["insertText"]["text"] == "Hello"
        assert result == {
            "document_id": "doc1",
            "title": "Spec",
            "url": "https://docs.google.com/document/d/doc1/edit",
        }

    async def test_create_document_content_failure_is_non_fatal(self, drive):
        session = drive(FakeResponse(status=201, payload={"id": "doc2"}), FakeResponse(status=500, text="nope"))
        result = await gd.internal_google_docs_create_document("Spec", content="Hello", runtime_context=CTX)
        assert len(session.calls) == 2
        assert result["document_id"] == "doc2"

    async def test_create_empty_document(self, drive):
        session = drive(FakeResponse(payload={"id": "doc3"}))
        result = await gd.internal_google_docs_create_document("Empty", runtime_context=CTX)
        assert len(session.calls) == 1
        assert "parents" not in session.calls[0][2]["json"]
        assert result["title"] == "Empty"

    async def test_get_content_joins_text_runs(self, drive):
        drive(
            FakeResponse(
                payload={
                    "title": "Doc",
                    "revisionId": "rev1",
                    "body": {
                        "content": [
                            {"sectionBreak": {}},
                            {
                                "paragraph": {
                                    "elements": [
                                        {"textRun": {"content": "Hello "}},
                                        {"inlineObjectElement": {}},
                                        {"textRun": {"content": "world\n"}},
                                    ]
                                }
                            },
                            {"paragraph": {}},
                        ]
                    },
                }
            )
        )

        result = await gd.internal_google_docs_get_content(FILE_ID, runtime_context=CTX)

        assert result == {"document_id": FILE_ID, "title": "Doc", "content": "Hello world\n", "revision_id": "rev1"}

    async def test_get_content_without_body(self, drive):
        drive(FakeResponse(payload={"title": "Blank"}))
        result = await gd.internal_google_docs_get_content(FILE_ID, runtime_context=CTX)
        assert result["content"] == ""

    async def test_append_content(self, drive):
        session = drive(
            FakeResponse(payload={"body": {"content": [{"endIndex": 5}, {"endIndex": 42}]}}),
            FakeResponse(),
        )

        result = await gd.internal_google_docs_append_content(FILE_ID, "tail", runtime_context=CTX)

        insert = session.calls[1][2]["json"]["requests"][0]["insertText"]
        assert insert == {"location": {"index": 41}, "text": "tail"}
        assert result == {"success": True, "document_id": FILE_ID, "message": "Content appended successfully"}


class TestSheets:
    async def test_create_spreadsheet_in_folder(self, drive):
        session = drive(FakeResponse(payload={"spreadsheetId": "s1"}), FakeResponse())

        result = await gd.internal_google_sheets_create_spreadsheet(
            "Budget", parent_folder_id=FOLDER_ID, runtime_context=CTX
        )

        assert session.calls[0][2]["json"] == {"properties": {"title": "Budget"}}
        assert session.calls[1][:2] == ("PATCH", f"{gd.DRIVE_API_BASE}/files/s1")
        assert session.calls[1][2]["params"] == {"addParents": FOLDER_ID}
        assert result == {
            "spreadsheet_id": "s1",
            "title": "Budget",
            "url": "https://docs.google.com/spreadsheets/d/s1/edit",
        }

    async def test_create_spreadsheet_move_failure_is_non_fatal(self, drive):
        drive(FakeResponse(status=201, payload={"spreadsheetId": "s2"}), FakeResponse(status=403, text="no"))
        result = await gd.internal_google_sheets_create_spreadsheet(
            "Budget", parent_folder_id=FOLDER_ID, runtime_context=CTX
        )
        assert result["spreadsheet_id"] == "s2"

    async def test_create_spreadsheet_without_folder(self, drive):
        session = drive(FakeResponse(payload={"spreadsheetId": "s3"}))
        await gd.internal_google_sheets_create_spreadsheet("Budget", runtime_context=CTX)
        assert len(session.calls) == 1

    async def test_read_range(self, drive):
        session = drive(FakeResponse(payload={"range": "Sheet1!A1:B2", "values": [[1, 2], [3, 4]]}))
        result = await gd.internal_google_sheets_read_range(FILE_ID, "Sheet1!A1:B2", runtime_context=CTX)
        assert session.calls[0][1] == f"{gd.SHEETS_API_BASE}/spreadsheets/{FILE_ID}/values/Sheet1!A1:B2"
        assert result == {
            "spreadsheet_id": FILE_ID,
            "range": "Sheet1!A1:B2",
            "values": [[1, 2], [3, 4]],
            "row_count": 2,
        }

    async def test_write_range(self, drive):
        session = drive(
            FakeResponse(
                payload={"updatedRange": "Sheet1!A1:B1", "updatedRows": 1, "updatedColumns": 2, "updatedCells": 2}
            )
        )

        result = await gd.internal_google_sheets_write_range(FILE_ID, "Sheet1!A1", [["a", "b"]], runtime_context=CTX)

        method, _url, kwargs = session.calls[0]
        assert method == "PUT"
        assert kwargs["json"] == {"values": [["a", "b"]]}
        assert kwargs["params"] == {"valueInputOption": "USER_ENTERED"}
        assert result == {
            "spreadsheet_id": FILE_ID,
            "updated_range": "Sheet1!A1:B1",
            "updated_rows": 1,
            "updated_columns": 2,
            "updated_cells": 2,
        }
