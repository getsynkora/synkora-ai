"""Additional coverage tests for file_tools (local tmp_path workspace + mocked remote compute session)."""

import base64
import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import file_tools as ft

MOD = "src.services.agents.internal_tools.file_tools"


@pytest.fixture
def ws(tmp_path):
    """A real workspace directory (realpath'd so symlinked tmp dirs compare equal)."""
    root = os.path.realpath(str(tmp_path))
    return root


@pytest.fixture
def cfg(ws):
    return {"workspace_path": ws, "_compute_session": None}


def _remote(**methods):
    cs = MagicMock()
    cs.is_remote = True
    cs.base_path = "/remote"
    for name in ("exec_command", "read_file", "write_file", "file_exists", "create_dir", "list_dir"):
        setattr(cs, name, AsyncMock())
    for name, value in methods.items():
        getattr(cs, name).return_value = value
    return cs


def _rcfg(cs):
    return {"_compute_session": cs}


def _write(ws, name, content="hello\n"):
    path = os.path.join(ws, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_git_metadata_invalid_inputs(self):
        assert ft._git_metadata_path_error("") == "Invalid path: must be a non-empty string"
        assert ft._git_metadata_path_error(None) == "Invalid path: must be a non-empty string"
        assert ft._git_metadata_path_error("a\x00b") == "Invalid path: must be a non-empty string"

    def test_git_metadata_detects_git_component(self):
        assert ft._git_metadata_path_error("/w/repo/.git/config") == ft.GIT_METADATA_ERROR
        assert ft._git_metadata_path_error("/w/repo/.GIT./hooks/x") == ft.GIT_METADATA_ERROR
        assert ft._git_metadata_path_error("/w/repo/src/a.py") is None

    def test_git_metadata_realpath_failure_is_tolerated(self):
        with patch(f"{MOD}.os.path.realpath", side_effect=OSError("boom")):
            assert ft._git_metadata_path_error("/w/a.py") is None
            assert ft._git_metadata_path_error("/w/.git/x") == ft.GIT_METADATA_ERROR

    def test_is_path_within_workspace_error(self):
        with patch(f"{MOD}.os.path.realpath", side_effect=ValueError("bad")):
            ok, err = ft._is_path_within_workspace("/a", "/w")
        assert ok is False
        assert err == "Error validating path: bad"

    def test_is_path_allowed_error(self):
        with patch(f"{MOD}.os.path.realpath", side_effect=ValueError("bad")):
            ok, err = ft._is_path_allowed("/a", "/w")
        assert ok is False
        assert err == "Error validating path: bad"

    def test_validate_file_path_outside_workspace(self, ws, cfg):
        ok, err = ft._validate_file_path("/somewhere/else.txt", config=cfg)
        assert ok is False
        assert "outside the workspace" in err

    def test_validate_file_path_not_readable(self, ws, cfg):
        path = _write(ws, "a.txt")
        with patch(f"{MOD}.os.access", return_value=False):
            ok, err = ft._validate_file_path(path, config=cfg)
        assert ok is False
        assert err == f"File is not readable: {path}"

    def test_validate_file_path_exception(self, cfg):
        with patch(f"{MOD}._get_workspace_path", side_effect=RuntimeError("x")):
            ok, err = ft._validate_file_path("/a", config=cfg)
        assert ok is False
        assert err == "Invalid file path: x"

    def test_validate_directory_path_variants(self, ws, cfg):
        ok, err = ft._validate_directory_path("/somewhere/else", config=cfg)
        assert ok is False
        assert "outside the workspace" in err

        path = _write(ws, "a.txt")
        ok, err = ft._validate_directory_path(path, config=cfg)
        assert (ok, err) == (False, f"Path is not a directory: {path}")

        with patch(f"{MOD}._get_workspace_path", side_effect=RuntimeError("x")):
            ok, err = ft._validate_directory_path(ws, config=cfg)
        assert (ok, err) == (False, "Invalid directory path: x")

    def test_validate_file_extension_exception(self):
        ok, err = ft._validate_file_extension(None, "text")
        assert ok is False
        assert err.startswith("Error validating file extension:")

    def test_check_file_size_variants(self, ws):
        path = _write(ws, "a.png", "x")
        assert ft._check_file_size(path, "media") == (True, None)
        assert ft._check_file_size(path, "weird") == (False, "Unknown file type: weird")
        ok, err = ft._check_file_size(os.path.join(ws, "missing.txt"))
        assert ok is False
        assert err.startswith("Error checking file size:")

    def test_count_tokens_fallback_on_error(self):
        fake = MagicMock()
        fake.get_encoding.side_effect = RuntimeError("no encoding")
        with patch.dict("sys.modules", {"tiktoken": fake}):
            assert ft._count_tokens("abcdefgh") == 2

    def test_glob_pattern_to_regex(self):
        rx = ft._glob_pattern_to_regex("**/*.py")
        assert rx.match("a.py")
        assert rx.match("x/y/a.py")
        assert not rx.match("a.txt")
        assert ft._glob_pattern_to_regex("src/**").match("src/a/b.ts")
        q = ft._glob_pattern_to_regex("a?.txt")
        assert q.match("ab.txt")
        assert not q.match("a/.txt")
        assert not ft._glob_pattern_to_regex("*.py").match("x/a.py")


# ---------------------------------------------------------------------------
# read_text_file / search_files / read_media_file
# ---------------------------------------------------------------------------


class TestReadTextSearchMedia:
    async def test_read_text_invalid_path(self, cfg):
        result = await ft.internal_read_text_file("/outside/a.txt", config=cfg)
        assert "outside the workspace" in result["error"]

    async def test_read_text_latin1_fallback(self, ws, cfg):
        path = os.path.join(ws, "l.txt")
        with open(path, "wb") as f:
            f.write(b"caf\xe9\n")
        result = await ft.internal_read_text_file(path, start_line=0, config=cfg)
        assert result["content"] == "caf\xe9\n"
        assert result["read_start_line"] == 1

    async def test_read_text_latin1_fallback_fails(self, ws, cfg):
        path = _write(ws, "l.txt")
        calls = {"n": 0}

        def fake_open(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise UnicodeDecodeError("utf-8", b"x", 0, 1, "bad")
            raise OSError("disk gone")

        with patch("builtins.open", side_effect=fake_open):
            result = await ft.internal_read_text_file(path, config=cfg)
        assert result == {"error": "Failed to read file with encoding: disk gone"}

    async def test_read_text_start_line_past_end(self, ws, cfg):
        path = _write(ws, "a.txt", "one\ntwo\n")
        result = await ft.internal_read_text_file(path, start_line=5, config=cfg)
        assert result == {"error": "start_line (5) exceeds total lines (2)"}

    async def test_read_text_token_truncation(self, ws, cfg):
        path = _write(ws, "a.txt", "aaaa\nbbbb\ncccc\n")
        with patch(f"{MOD}.MAX_TOKEN_LENGTH", 2), patch(f"{MOD}._count_tokens", side_effect=lambda t: len(t) // 5):
            result = await ft.internal_read_text_file(path, config=cfg)
        assert result["is_truncated"] is True
        assert result["lines_read"] == 2
        assert result["content"] == "aaaa\nbbbb\n"
        assert "MAX_TOKEN_LENGTH" in result["truncation_reason"]

    async def test_read_text_unexpected_error(self, cfg):
        with patch(f"{MOD}._validate_file_path", side_effect=RuntimeError("kaboom")):
            result = await ft.internal_read_text_file("/x", config=cfg)
        assert result == {"error": "Failed to read file: kaboom"}

    async def test_search_files_remote(self):
        cs = _remote(exec_command={"success": True, "output": "/r/a.py\n\n/r/sub/b.py\n/r/c.txt\n"})
        result = await ft.internal_search_files("/r", r".*\.py$", config=_rcfg(cs))
        assert result["total_matches"] == 2
        assert result["matches"][1] == {"path": "/r/sub/b.py", "name": "b.py", "directory": "/r/sub"}
        cs.exec_command.assert_awaited_once_with(["find", "/r", "-type", "f"])

    async def test_search_files_remote_errors(self):
        cs = _remote(exec_command={"success": False})
        assert (await ft.internal_search_files("/r", "(", config=_rcfg(cs)))["error"].startswith("Invalid regex")
        assert await ft.internal_search_files("/r", "a", config=_rcfg(cs)) == {"error": "Path not found: /r"}

    async def test_search_files_local(self, ws, cfg):
        _write(ws, "a.py")
        _write(ws, "sub/b.py")
        _write(ws, "c.txt")
        result = await ft.internal_search_files(ws, r".*\.py$", config=cfg)
        assert sorted(m["name"] for m in result["matches"]) == ["a.py", "b.py"]

        assert (await ft.internal_search_files(ws, "(", config=cfg))["error"].startswith("Invalid regex pattern")
        missing = os.path.join(ws, "nope")
        assert await ft.internal_search_files(missing, "a", config=cfg) == {"error": f"Directory not found: {missing}"}

    async def test_search_files_unexpected_error(self, ws, cfg):
        with patch(f"{MOD}.os.walk", side_effect=RuntimeError("walk")):
            result = await ft.internal_search_files(ws, "a", config=cfg)
        assert result == {"error": "Failed to search files: walk"}

    async def test_read_media_file_paths(self, ws, cfg):
        png = os.path.join(ws, "a.png")
        with open(png, "wb") as f:
            f.write(b"\x89PNG")
        result = await ft.internal_read_media_file(png, config=cfg)
        assert base64.b64decode(result["content"]) == b"\x89PNG"
        assert result["mime_type"] == "image/png"

        assert "outside the workspace" in (await ft.internal_read_media_file("/x/a.png", config=cfg))["error"]
        txt = _write(ws, "a.txt")
        assert "not allowed for media" in (await ft.internal_read_media_file(txt, config=cfg))["error"]
        with patch(f"{MOD}.MAX_MEDIA_FILE_SIZE", 1):
            assert "exceeds maximum" in (await ft.internal_read_media_file(png, config=cfg))["error"]
        with patch("builtins.open", side_effect=OSError("io")):
            assert await ft.internal_read_media_file(png, config=cfg) == {"error": "Failed to read media file: io"}


# ---------------------------------------------------------------------------
# internal_read_file
# ---------------------------------------------------------------------------


class TestReadFile:
    async def test_remote_delegates(self):
        cs = _remote(read_file={"success": True, "content": "x"})
        assert await ft.internal_read_file("/r/a.py", config=_rcfg(cs)) == {"success": True, "content": "x"}
        cs.read_file.assert_awaited_once_with("/r/a.py", start_line=1, max_lines=200)
        await ft.internal_read_file("/r/a.py", start_line=3, max_lines=7, config=_rcfg(cs))
        cs.read_file.assert_awaited_with("/r/a.py", start_line=3, max_lines=7)

    async def test_text_file_full(self, ws, cfg):
        path = _write(ws, "a.py", "one\ntwo\nthree\n")
        result = await ft.internal_read_file(path, start_line=0, config=cfg)
        assert result["file_type"] == "text"
        assert result["content"] == "one\ntwo\nthree\n"
        assert result["total_lines"] == 3
        assert result["read_start_line"] == 1
        assert result["is_truncated"] is False
        assert "truncation_reason" not in result

    async def test_text_file_pagination(self, ws, cfg):
        path = _write(ws, "a.py", "one\ntwo\nthree\n")
        result = await ft.internal_read_file(path, start_line=2, max_lines=1, config=cfg)
        assert result["content"] == "two\n"
        assert result["lines_read"] == 1

    async def test_validation_errors(self, ws, cfg):
        assert "outside the workspace" in (await ft.internal_read_file("/x/a.py", config=cfg))["error"]
        exe = _write(ws, "a.exe")
        assert "File extension '.exe' not allowed" in (await ft.internal_read_file(exe, config=cfg))["error"]
        path = _write(ws, "a.py", "one\n")
        assert await ft.internal_read_file(path, start_line=9, config=cfg) == {
            "error": "start_line (9) exceeds total lines (1)"
        }
        with patch(f"{MOD}.MAX_TEXT_FILE_SIZE", 1):
            assert "exceeds maximum allowed (1 bytes)" in (await ft.internal_read_file(path, config=cfg))["error"]

    async def test_latin1_fallback(self, ws, cfg):
        path = os.path.join(ws, "l.txt")
        with open(path, "wb") as f:
            f.write(b"caf\xe9\n")
        result = await ft.internal_read_file(path, config=cfg)
        assert result["content"] == "caf\xe9\n"

    async def test_latin1_fallback_fails(self, ws, cfg):
        path = _write(ws, "l.txt")
        calls = {"n": 0}

        def fake_open(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise UnicodeDecodeError("utf-8", b"x", 0, 1, "bad")
            raise OSError("disk gone")

        with patch("builtins.open", side_effect=fake_open):
            result = await ft.internal_read_file(path, config=cfg)
        assert result == {"error": "Failed to read file with encoding: disk gone"}

    async def test_token_truncation(self, ws, cfg):
        path = _write(ws, "a.txt", "aaaa\nbbbb\ncccc\n")
        with patch(f"{MOD}.MAX_TOKEN_LENGTH", 1), patch(f"{MOD}._count_tokens", side_effect=lambda t: len(t) // 5):
            result = await ft.internal_read_file(path, config=cfg)
        assert result["is_truncated"] is True
        assert result["content"] == "aaaa\n"
        assert result["lines_read"] == 1
        assert "MAX_TOKEN_LENGTH" in result["truncation_reason"]

    async def test_media_file(self, ws, cfg):
        png = os.path.join(ws, "a.png")
        with open(png, "wb") as f:
            f.write(b"\x89PNG")
        result = await ft.internal_read_file(png, config=cfg)
        assert result["file_type"] == "media"
        assert result["encoding"] == "base64"
        assert base64.b64decode(result["content"]) == b"\x89PNG"
        assert result["size"] == 4
        with patch(f"{MOD}.MAX_MEDIA_FILE_SIZE", 1):
            assert "exceeds maximum allowed (1 bytes)" in (await ft.internal_read_file(png, config=cfg))["error"]

    async def test_unexpected_error(self, cfg):
        with patch(f"{MOD}._validate_file_path", side_effect=RuntimeError("kaboom")):
            assert await ft.internal_read_file("/x", config=cfg) == {"error": "Failed to read file: kaboom"}


# ---------------------------------------------------------------------------
# write / edit / info / move / mkdir / list / tree
# ---------------------------------------------------------------------------


class TestWriteEdit:
    async def test_write_remote(self):
        cs = _remote(write_file={"success": True})
        assert await ft.internal_write_file("/r/a.py", "x", config=_rcfg(cs)) == {"success": True}
        cs.write_file.assert_awaited_once_with("/r/a.py", "x")

    async def test_write_local(self, ws, cfg):
        path = os.path.join(ws, "new", "a.py")
        result = await ft.internal_write_file(path, "print(1)\n", config=cfg)
        assert result == {"success": True, "path": path, "size": 9, "encoding": "utf-8"}
        with open(path, encoding="utf-8") as f:
            assert f.read() == "print(1)\n"

    async def test_write_errors(self, ws, cfg):
        assert await ft.internal_write_file(os.path.join(ws, ".git", "config"), "x", config=cfg) == {
            "error": ft.GIT_METADATA_ERROR
        }
        assert "outside the workspace" in (await ft.internal_write_file("/x/a.py", "x", config=cfg))["error"]
        assert (
            "not allowed for text"
            in (await ft.internal_write_file(os.path.join(ws, "a.exe"), "x", config=cfg))["error"]
        )
        with patch("builtins.open", side_effect=OSError("ro")):
            assert await ft.internal_write_file(os.path.join(ws, "a.py"), "x", config=cfg) == {
                "error": "Failed to write file: ro"
            }

    async def test_edit_remote_success(self):
        cs = _remote(read_file={"success": True, "content": "a b a"}, write_file={"success": True})
        result = await ft.internal_edit_file("/r/a.py", "a", "z", config=_rcfg(cs))
        assert result["success"] is True
        assert result["replacements_made"] == 2
        cs.write_file.assert_awaited_once_with("/r/a.py", "z b z")

    async def test_edit_remote_failures(self):
        cs = _remote(read_file={"success": False})
        assert await ft.internal_edit_file("/r/a.py", "a", "z", config=_rcfg(cs)) == {
            "error": "File not found: /r/a.py"
        }
        cs = _remote(read_file={"success": True, "content": "a"}, write_file={"success": False})
        assert await ft.internal_edit_file("/r/a.py", "a", "z", config=_rcfg(cs)) == {
            "error": "Failed to write /r/a.py"
        }

    async def test_edit_local(self, ws, cfg):
        path = _write(ws, "a.py", "x = 1\nx = 1\n")
        result = await ft.internal_edit_file(path, "x = 1", "y = 2", config=cfg)
        assert result["replacements_made"] == 2
        with open(path, encoding="utf-8") as f:
            assert f.read() == "y = 2\ny = 2\n"

    async def test_edit_errors(self, ws, cfg):
        assert await ft.internal_edit_file("/w/.git/config", "a", "b", config=cfg) == {"error": ft.GIT_METADATA_ERROR}
        assert (
            "File not found" in (await ft.internal_edit_file(os.path.join(ws, "no.py"), "a", "b", config=cfg))["error"]
        )
        exe = _write(ws, "a.exe")
        assert "not allowed for text" in (await ft.internal_edit_file(exe, "a", "b", config=cfg))["error"]
        path = _write(ws, "a.py")
        with patch("builtins.open", side_effect=OSError("io")):
            assert await ft.internal_edit_file(path, "a", "b", config=cfg) == {"error": "Failed to edit file: io"}


class TestFileInfoMove:
    async def test_info_remote_file(self):
        cs = _remote(file_exists=True, exec_command={"success": True, "output": "12|100|90|regular file\n"})
        result = await ft.internal_get_file_info("/r/a.py", config=_rcfg(cs))
        assert result == {
            "path": "/r/a.py",
            "name": "a.py",
            "size": 12,
            "last_modified": 100.0,
            "created": 90.0,
            "is_dir": False,
            "is_file": True,
            "extension": ".py",
            "mime_type": "text/x-python",
        }

    async def test_info_remote_directory(self):
        cs = _remote(file_exists=True, exec_command={"success": True, "output": "0|1|1|directory"})
        result = await ft.internal_get_file_info("/r/dir/", config=_rcfg(cs))
        assert result["is_dir"] is True
        assert result["name"] == "dir"
        assert "extension" not in result

    async def test_info_remote_errors(self):
        cs = _remote(file_exists=False)
        assert await ft.internal_get_file_info("/r/a", config=_rcfg(cs)) == {"error": "Path not found: /r/a"}
        cs = _remote(file_exists=True, exec_command={"success": False})
        assert await ft.internal_get_file_info("/r/a", config=_rcfg(cs)) == {"error": "Failed to stat /r/a"}
        cs = _remote(file_exists=True, exec_command={"success": True, "output": "garbage"})
        assert (await ft.internal_get_file_info("/r/a", config=_rcfg(cs)))["error"].startswith(
            "Failed to parse stat output for /r/a"
        )

    async def test_info_local(self, ws, cfg):
        path = _write(ws, "a.py", "abc")
        result = await ft.internal_get_file_info(path, config=cfg)
        assert result["size"] == 3
        assert result["is_file"] is True
        assert result["extension"] == ".py"

        assert "outside the workspace" in (await ft.internal_get_file_info("/x/a", config=cfg))["error"]
        missing = os.path.join(ws, "nope")
        assert await ft.internal_get_file_info(missing, config=cfg) == {"error": f"Path not found: {missing}"}
        with patch(f"{MOD}._get_workspace_path", side_effect=RuntimeError("x")):
            assert await ft.internal_get_file_info(path, config=cfg) == {"error": "Failed to get file info: x"}

    async def test_move_remote(self):
        cs = _remote(file_exists=True, exec_command={"success": True})
        result = await ft.internal_move_file("/r/a.py", "/r/d/b.py", config=_rcfg(cs))
        assert result == {"success": True, "source": "/r/a.py", "destination": "/r/d/b.py", "operation": "move"}
        cs.create_dir.assert_awaited_once_with("/r/d")
        cs.exec_command.assert_awaited_once_with(["mv", "--", "/r/a.py", "/r/d/b.py"])

    async def test_move_remote_errors(self):
        cs = _remote(file_exists=False)
        assert await ft.internal_move_file("/r/a.py", "b.py", config=_rcfg(cs)) == {
            "error": "Source path not found: /r/a.py"
        }
        cs = _remote(file_exists=True, exec_command={"success": False})
        assert await ft.internal_move_file("/r/a.py", "b.py", config=_rcfg(cs)) == {
            "error": "Failed to move /r/a.py to b.py"
        }
        cs.create_dir.assert_not_awaited()

    async def test_move_local(self, ws, cfg):
        src = _write(ws, "a.py", "x")
        dst = os.path.join(ws, "d", "b.py")
        result = await ft.internal_move_file(src, dst, config=cfg)
        assert result["success"] is True
        assert os.path.exists(dst)
        assert not os.path.exists(src)

    async def test_move_local_errors(self, ws, cfg):
        src = _write(ws, "a.py", "x")
        assert await ft.internal_move_file(src, os.path.join(ws, ".git", "x"), config=cfg) == {
            "error": ft.GIT_METADATA_ERROR
        }
        assert (await ft.internal_move_file("/x/a.py", src, config=cfg))["error"].startswith("Source path error:")
        assert (await ft.internal_move_file(src, "/x/b.py", config=cfg))["error"].startswith("Destination path error:")
        missing = os.path.join(ws, "nope.py")
        assert await ft.internal_move_file(missing, os.path.join(ws, "b.py"), config=cfg) == {
            "error": f"Source path not found: {missing}"
        }
        assert await ft.internal_move_file(src, os.path.join(ws, "b.exe"), config=cfg) == {
            "error": "Destination path error: File extension '.exe' not allowed"
        }
        with patch(f"{MOD}.shutil.move", side_effect=OSError("busy")):
            assert await ft.internal_move_file(src, os.path.join(ws, "b.py"), config=cfg) == {
                "error": "Failed to move file: busy"
            }


class TestDirectories:
    async def test_create_directory(self, ws, cfg):
        cs = _remote(create_dir={"success": True})
        assert await ft.internal_create_directory("/r/d", config=_rcfg(cs)) == {"success": True}
        cs.create_dir.assert_awaited_once_with("/r/d")

        target = os.path.join(ws, "x", "y")
        result = await ft.internal_create_directory(target, config=cfg)
        assert result["success"] is True
        assert os.path.isdir(target)

        assert await ft.internal_create_directory("/w/.git", config=cfg) == {"error": ft.GIT_METADATA_ERROR}
        assert "outside the workspace" in (await ft.internal_create_directory("/x/y", config=cfg))["error"]
        with patch(f"{MOD}.os.makedirs", side_effect=OSError("ro")):
            assert await ft.internal_create_directory(target, config=cfg) == {"error": "Failed to create directory: ro"}

    async def test_list_directory_remote(self):
        entries = [
            {"name": ".hidden", "is_dir": False, "size": 1},
            {"name": "src", "is_dir": True, "size": 0},
            {"name": "a.py", "is_dir": False, "size": 5},
        ]
        cs = _remote(list_dir={"success": True, "entries": entries})
        result = await ft.internal_list_directory("/r", config=_rcfg(cs))
        assert result == {
            "path": "/r",
            "items": [{"name": "src", "type": "directory", "size": 0}, {"name": "a.py", "type": "file", "size": 5}],
            "total_items": 2,
        }
        result = await ft.internal_list_directory("/r", include_hidden=True, config=_rcfg(cs))
        assert result["total_items"] == 3

        cs = _remote(list_dir={"success": False, "error": "nope"})
        assert await ft.internal_list_directory("/r", config=_rcfg(cs)) == {"error": "nope"}

    async def test_list_directory_local(self, ws, cfg):
        _write(ws, "b.txt", "12")
        _write(ws, ".hidden", "1")
        os.makedirs(os.path.join(ws, "zdir"))
        result = await ft.internal_list_directory(ws, config=cfg)
        assert [i["name"] for i in result["items"]] == ["zdir", "b.txt"]
        assert result["total_size"] == 2

        assert (
            "Directory not found" in (await ft.internal_list_directory(os.path.join(ws, "nope"), config=cfg))["error"]
        )

        real_stat = os.stat

        def flaky_stat(path, *args, **kwargs):
            if str(path).endswith("b.txt"):
                raise OSError("gone")
            return real_stat(path, *args, **kwargs)

        with patch(f"{MOD}.os.stat", side_effect=flaky_stat):
            result = await ft.internal_list_directory(ws, include_hidden=True, config=cfg)
        assert [i["name"] for i in result["items"]] == ["zdir", ".hidden"]

        with patch(f"{MOD}.os.listdir", side_effect=RuntimeError("x")):
            assert await ft.internal_list_directory(ws, config=cfg) == {"error": "Failed to list directory: x"}

    async def test_directory_tree_remote(self):
        cs = _remote(exec_command={"success": True, "output": ".\n└── a"})
        result = await ft.internal_directory_tree("/r", max_depth=2, show_hidden=True, config=_rcfg(cs))
        assert result == {"path": "/r", "tree": ".\n└── a", "max_depth": 2, "show_hidden": True}
        cs.exec_command.assert_awaited_once_with(["tree", "-L", "2", "-a", "/r"], timeout=30)

        cs = _remote(exec_command={"success": False})
        assert await ft.internal_directory_tree("/r", config=_rcfg(cs)) == {
            "path": "/r",
            "tree": "",
            "error": "tree command failed",
        }


# ---------------------------------------------------------------------------
# glob / grep
# ---------------------------------------------------------------------------


class TestGlob:
    async def test_remote(self):
        out = "/remote/a.py\n/remote/src/b.py\n/remote/node_modules/c.py\n/remote/d.txt\n"
        cs = _remote(exec_command={"success": True, "output": out})
        result = await ft.internal_glob("**/*.py", max_results=1, config=_rcfg(cs))
        assert result["directory"] == "/remote"
        assert result["matches"] == [{"path": "/remote/a.py", "name": "a.py"}]
        assert result["total_found"] == 2
        assert result["truncated"] is True

    async def test_remote_failure(self):
        cs = _remote(exec_command={"success": False, "error": "no such dir"})
        assert await ft.internal_glob("*", path="/p", config=_rcfg(cs)) == {"error": "no such dir"}

    async def test_local(self, ws, cfg):
        _write(ws, "a.py")
        _write(ws, "src/b.py")
        _write(ws, "node_modules/c.py")
        os.makedirs(os.path.join(ws, "pkg.py"))
        result = await ft.internal_glob("**/*.py", config=cfg)
        assert sorted(m["name"] for m in result["matches"]) == ["a.py", "b.py"]
        assert result["total_found"] == 2
        assert result["truncated"] is False

        limited = await ft.internal_glob("**/*.py", max_results=1, config=cfg)
        assert limited["total_matches"] == 1
        assert limited["truncated"] is True

    async def test_local_errors(self, ws, cfg):
        assert await ft.internal_glob("*", config={"_compute_session": None, "workspace_path": None}) == {
            "error": "No workspace path configured."
        }
        assert (
            "Directory not found" in (await ft.internal_glob("*", path=os.path.join(ws, "nope"), config=cfg))["error"]
        )
        with patch(f"{MOD}._get_workspace_path", side_effect=RuntimeError("x")):
            assert await ft.internal_glob("*", config=cfg) == {"error": "Failed to glob files: x"}


class TestGrep:
    async def test_invalid_regex(self, cfg):
        assert (await ft.internal_grep("(", config=cfg))["error"].startswith("Invalid regex pattern")

    async def test_remote(self):
        out = "/remote/a.py\n/remote/.git/x.py\n/remote/b.txt\n/remote/c.png\n/remote/bad.py\n/remote/none.py\n"
        cs = _remote(exec_command={"success": True, "output": out})

        async def read_file(path, **_kwargs):
            if path.endswith("bad.py"):
                return {"success": False}
            if path.endswith("none.py"):
                return {"success": True, "content": "nothing here\n"}
            return {"success": True, "content": "l1\nTODO one\nl3\ntodo two\n"}

        cs.read_file = AsyncMock(side_effect=read_file)
        result = await ft.internal_grep(
            "todo", include="*.py", case_insensitive=True, context_lines=1, config=_rcfg(cs)
        )
        assert result["files_searched"] == 2
        assert result["files_with_matches"] == 1
        assert [m["line"] for m in result["matches"]] == [2, 4]
        assert result["matches"][0]["context"] == "  1: l1\n> 2: TODO one\n  3: l3"
        assert result["truncated"] is False

        limited = await ft.internal_grep("todo", case_insensitive=True, max_results=1, config=_rcfg(cs))
        assert limited["total_matches"] == 1
        assert limited["truncated"] is True

    async def test_remote_find_failure(self):
        cs = _remote(exec_command={"success": False})
        assert await ft.internal_grep("x", config=_rcfg(cs)) == {"error": "Path not found: /remote"}

    async def test_local_directory(self, ws, cfg):
        _write(ws, "a.py", "alpha\nneedle here\nomega\n")
        _write(ws, "sub/b.py", "needle again\nneedle twice\n")
        _write(ws, "c.txt", "needle in txt\n")
        _write(ws, "img.png", "needle in png\n")
        _write(ws, "node_modules/d.py", "needle skipped\n")
        result = await ft.internal_grep("needle", include="*.py", config=cfg)
        assert result["files_searched"] == 2
        assert result["files_with_matches"] == 2
        assert result["total_matches"] == 3
        assert all(m["file"].endswith(".py") for m in result["matches"])

        all_files = await ft.internal_grep("needle", config=cfg)
        assert all_files["files_searched"] == 3

        limited = await ft.internal_grep("needle", max_results=1, config=cfg)
        assert limited["total_matches"] == 1
        assert limited["truncated"] is True

    async def test_local_single_file(self, ws, cfg):
        path = _write(ws, "a.py", "needle\nx\nneedle\n")
        result = await ft.internal_grep("needle", path=path, context_lines=0, config=cfg)
        assert result["files_searched"] == 1
        assert [m["line"] for m in result["matches"]] == [1, 3]
        assert result["matches"][0]["context"] == "> 1: needle"

        limited = await ft.internal_grep("needle", path=path, max_results=1, config=cfg)
        assert limited["total_matches"] == 1

        with patch("builtins.open", side_effect=OSError("io")):
            unreadable = await ft.internal_grep("needle", path=path, config=cfg)
        assert unreadable["total_matches"] == 0
        assert unreadable["files_searched"] == 1

    async def test_local_errors(self, ws, cfg, tmp_path_factory):
        assert await ft.internal_grep("x", config={"_compute_session": None, "workspace_path": None}) == {
            "error": "No workspace path configured."
        }
        missing = os.path.join(ws, "nope")
        assert await ft.internal_grep("x", path=missing, config=cfg) == {"error": f"Path not found: {missing}"}

        other = os.path.realpath(str(tmp_path_factory.mktemp("other")))
        outside_file = _write(other, "o.py", "x")
        assert "outside the workspace" in (await ft.internal_grep("x", path=outside_file, config=cfg))["error"]
        assert "outside the workspace" in (await ft.internal_grep("x", path=other, config=cfg))["error"]

        with patch(f"{MOD}._get_workspace_path", side_effect=RuntimeError("x")):
            assert await ft.internal_grep("x", config=cfg) == {"error": "Failed to grep files: x"}


# ---------------------------------------------------------------------------
# notebook edit
# ---------------------------------------------------------------------------


def _nb(*cells):
    return {"nbformat": 4, "nbformat_minor": 2, "metadata": {}, "cells": list(cells)}


def _cell(src, ctype="code"):
    return {"cell_type": ctype, "metadata": {}, "source": [src]}


def _write_nb(ws, nb, name="n.ipynb"):
    path = os.path.join(ws, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(nb, f)
    return path


def _load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


class TestNotebookEdit:
    async def test_basic_validation(self, ws, cfg):
        assert await ft.internal_notebook_edit("/w/.git/n.ipynb", 0, config=cfg) == {"error": ft.GIT_METADATA_ERROR}
        assert await ft.internal_notebook_edit(os.path.join(ws, "n.txt"), 0, config=cfg) == {
            "error": "File must have .ipynb extension"
        }
        result = await ft.internal_notebook_edit(os.path.join(ws, "n.ipynb"), 0, edit_mode="append", config=cfg)
        assert result["error"].startswith("Invalid edit_mode: append")
        missing = os.path.join(ws, "missing.ipynb")
        assert "File not found" in (await ft.internal_notebook_edit(missing, 0, config=cfg))["error"]
        result = await ft.internal_notebook_edit("/x/n.ipynb", 0, edit_mode="insert", config=cfg)
        assert "outside the workspace" in result["error"]
        path = _write_nb(ws, _nb(_cell("a")))
        result = await ft.internal_notebook_edit(path, 0, cell_type="raw", config=cfg)
        assert result["error"].startswith("Invalid cell_type: raw")

    async def test_insert_creates_new_notebook(self, ws, cfg):
        path = os.path.join(ws, "nb", "new.ipynb")
        result = await ft.internal_notebook_edit(path, 0, "print(1)\nprint(2)", edit_mode="insert", config=cfg)
        assert result == {"success": True, "path": path, "action": "inserted", "cell_number": 0, "total_cells": 1}
        nb = _load(path)
        assert nb["nbformat"] == 4
        assert nb["cells"][0] == {
            "cell_type": "code",
            "metadata": {},
            "source": ["print(1)\n", "print(2)"],
            "execution_count": None,
            "outputs": [],
        }

    async def test_insert_markdown_empty_source_and_range(self, ws, cfg):
        path = _write_nb(ws, _nb(_cell("a")))
        result = await ft.internal_notebook_edit(path, 1, "", cell_type="markdown", edit_mode="insert", config=cfg)
        assert result["total_cells"] == 2
        assert _load(path)["cells"][1] == {"cell_type": "markdown", "metadata": {}, "source": [""]}

        result = await ft.internal_notebook_edit(path, 9, "x", edit_mode="insert", config=cfg)
        assert result == {"error": "Cell number 9 out of range for insert. Valid range: 0 to 2."}

    async def test_replace(self, ws, cfg):
        path = _write_nb(ws, _nb(_cell("# title", "markdown"), _cell("x")))
        result = await ft.internal_notebook_edit(path, 0, "# new", config=cfg)
        assert result["action"] == "replaced"
        cells = _load(path)["cells"]
        assert cells[0]["cell_type"] == "markdown"
        assert cells[0]["source"] == ["# new"]

        assert await ft.internal_notebook_edit(path, 5, "x", config=cfg) == {
            "error": "Cell number 5 out of range. Valid range: 0 to 1."
        }
        empty = _write_nb(ws, _nb(), "empty.ipynb")
        assert (
            "Cannot replace cell in empty notebook" in (await ft.internal_notebook_edit(empty, 0, config=cfg))["error"]
        )

    async def test_delete(self, ws, cfg):
        path = _write_nb(ws, _nb(_cell("a"), _cell("b")))
        result = await ft.internal_notebook_edit(path, 0, edit_mode="delete", config=cfg)
        assert result["action"] == "deleted"
        assert result["total_cells"] == 1
        assert _load(path)["cells"][0]["source"] == ["b"]

        assert await ft.internal_notebook_edit(path, -1, edit_mode="delete", config=cfg) == {
            "error": "Cell number -1 out of range. Valid range: 0 to 0."
        }
        empty = _write_nb(ws, _nb(), "empty.ipynb")
        assert await ft.internal_notebook_edit(empty, 0, edit_mode="delete", config=cfg) == {
            "error": "Cannot delete cell from empty notebook."
        }

    async def test_bad_notebook_content(self, ws, cfg):
        bad = _write(ws, "bad.ipynb", "{not json")
        assert (await ft.internal_notebook_edit(bad, 0, config=cfg))["error"].startswith(
            "Failed to parse notebook JSON"
        )
        nocells = _write(ws, "nocells.ipynb", "{}")
        assert await ft.internal_notebook_edit(nocells, 0, config=cfg) == {
            "error": "Invalid notebook format: missing 'cells' key."
        }

    async def test_unexpected_error(self, ws, cfg):
        path = _write_nb(ws, _nb(_cell("a")))
        with patch(f"{MOD}.json.dump", side_effect=RuntimeError("x")):
            assert await ft.internal_notebook_edit(path, 0, "b", config=cfg) == {"error": "Failed to edit notebook: x"}

    async def test_remote_replace(self):
        cs = _remote(
            file_exists=True,
            read_file={"success": True, "content": json.dumps(_nb(_cell("a")))},
            write_file={"success": True},
        )
        result = await ft.internal_notebook_edit("/r/n.ipynb", 0, "b", config=_rcfg(cs))
        assert result["action"] == "replaced"
        written = json.loads(cs.write_file.await_args.args[1])
        assert written["cells"][0]["source"] == ["b"]

    async def test_remote_insert_new_file(self):
        cs = _remote(file_exists=False, write_file={"success": True})
        result = await ft.internal_notebook_edit("/r/n.ipynb", 0, "b", edit_mode="insert", config=_rcfg(cs))
        assert result["total_cells"] == 1
        cs.read_file.assert_not_awaited()

    async def test_remote_errors(self):
        cs = _remote(file_exists=False)
        assert await ft.internal_notebook_edit("/r/n.ipynb", 0, config=_rcfg(cs)) == {
            "error": "File not found: /r/n.ipynb"
        }
        cs = _remote(file_exists=True, read_file={"success": False})
        assert await ft.internal_notebook_edit("/r/n.ipynb", 0, config=_rcfg(cs)) == {
            "error": "Failed to read /r/n.ipynb"
        }
        cs = _remote(file_exists=True, read_file={"success": True, "content": "{bad"})
        assert (await ft.internal_notebook_edit("/r/n.ipynb", 0, config=_rcfg(cs)))["error"].startswith(
            "Failed to parse notebook JSON"
        )
        cs = _remote(
            file_exists=True,
            read_file={"success": True, "content": json.dumps(_nb(_cell("a")))},
            write_file={"success": False},
        )
        assert await ft.internal_notebook_edit("/r/n.ipynb", 0, "b", config=_rcfg(cs)) == {
            "error": "Failed to write /r/n.ipynb"
        }
