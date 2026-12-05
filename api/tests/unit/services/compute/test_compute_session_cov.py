"""Unit tests for LocalComputeSession (scoped local file access, no command execution)."""

import pytest

from src.services.compute.session import LocalComputeSession


@pytest.fixture
def ws(tmp_path):
    return tmp_path / "ws"


@pytest.fixture
def session(ws):
    ws.mkdir()
    return LocalComputeSession(str(ws))


class TestBasics:
    async def test_properties_and_close(self, session, ws):
        assert session.base_path == str(ws)
        assert session.is_remote is False
        assert await session.close() is None

    async def test_exec_command_is_forbidden(self, session):
        result = await session.exec_command(["ls"])
        assert result == {
            "success": False,
            "output": "",
            "return_code": -1,
            "error": "Isolated compute is required for command execution",
        }


class TestReadFile:
    async def test_reads_line_window(self, session, ws):
        (ws / "f.txt").write_text("a\nb\nc\nd\n")
        result = await session.read_file(str(ws / "f.txt"), start_line=2, max_lines=2)
        assert result == {"success": True, "content": "b\nc\n", "total_lines": 4, "error": ""}

    async def test_rejects_path_outside_workspace(self, session, tmp_path):
        outside = tmp_path / "secret.txt"
        outside.write_text("s")
        result = await session.read_file(str(outside))
        assert result == {"success": False, "content": "", "total_lines": 0, "error": "Path escapes workspace"}

    async def test_missing_file(self, session, ws):
        path = str(ws / "nope.txt")
        result = await session.read_file(path)
        assert result["success"] is False
        assert result["error"] == f"File not found: {path}"

    async def test_other_error(self, session, ws):
        result = await session.read_file(str(ws))
        assert result["success"] is False
        assert result["content"] == ""
        assert result["error"]

    async def test_no_workspace_skips_boundary_check(self, tmp_path):
        target = tmp_path / "f.txt"
        target.write_text("x\n")
        result = await LocalComputeSession(None).read_file(str(target))
        assert result["success"] is True
        assert result["content"] == "x\n"


class TestWriteFile:
    async def test_writes_and_creates_parents(self, session, ws):
        target = ws / "a" / "b" / "f.txt"
        assert await session.write_file(str(target), "data") == {"success": True, "error": ""}
        assert target.read_text() == "data"

    async def test_rejects_path_outside_workspace(self, session, tmp_path):
        outside = tmp_path / "evil.txt"
        assert await session.write_file(str(outside), "x") == {"success": False, "error": "Path escapes workspace"}
        assert not outside.exists()

    async def test_error(self, session, ws):
        (ws / "d").mkdir()
        result = await session.write_file(str(ws / "d"), "x")
        assert result["success"] is False
        assert result["error"]

    async def test_bare_filename_without_workspace(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert await LocalComputeSession(None).write_file("bare.txt", "x") == {"success": True, "error": ""}
        assert (tmp_path / "bare.txt").read_text() == "x"


class TestDirs:
    async def test_list_dir(self, session, ws):
        (ws / "sub").mkdir()
        (ws / "f.txt").write_text("abc")
        result = await session.list_dir(str(ws))
        assert result["success"] is True
        assert sorted(result["entries"], key=lambda e: e["name"]) == [
            {"name": "f.txt", "is_dir": False, "size": 3},
            {"name": "sub", "is_dir": True, "size": 0},
        ]

    async def test_list_dir_error(self, session, ws):
        result = await session.list_dir(str(ws / "missing"))
        assert result["success"] is False
        assert result["entries"] == []
        assert result["error"]

    async def test_create_dir(self, session, ws):
        target = ws / "x" / "y"
        assert await session.create_dir(str(target)) == {"success": True, "error": ""}
        assert target.is_dir()

    async def test_create_dir_error(self, session, ws):
        (ws / "file").write_text("x")
        result = await session.create_dir(str(ws / "file" / "child"))
        assert result["success"] is False
        assert result["error"]

    async def test_file_exists(self, session, ws):
        (ws / "f").write_text("x")
        assert await session.file_exists(str(ws / "f")) is True
        assert await session.file_exists(str(ws / "g")) is False
