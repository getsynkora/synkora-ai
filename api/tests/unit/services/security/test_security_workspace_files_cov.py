"""Unit tests for bounded, symlink-free workspace file reads (real files under tmp_path)."""

import os

import pytest

from src.services.security import workspace_files
from src.services.security.workspace_files import read_workspace_file, relative_workspace_path


def test_relative_path_passthrough_and_absolute_stripping():
    assert relative_workspace_path("a/b.txt", "/ws") == "a/b.txt"
    assert relative_workspace_path("/ws/a/b.txt", "/ws") == "a/b.txt"


@pytest.mark.parametrize(
    ("path", "root"),
    [("a.txt", "relative-root"), ("", "/ws"), ("../etc/passwd", "/ws"), ("a/../b", "/ws"), ("a\x00b", "/ws")],
)
def test_invalid_paths(path, root):
    with pytest.raises(ValueError, match="Invalid workspace path"):
        relative_workspace_path(path, root)


def test_absolute_path_outside_root_is_rejected():
    with pytest.raises(ValueError):
        relative_workspace_path("/other/a.txt", "/ws")


def test_root_itself_is_not_a_file():
    with pytest.raises(ValueError, match="A workspace file is required"):
        relative_workspace_path("/ws", "/ws")


def test_reads_nested_file(tmp_path):
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    (nested / "data.bin").write_bytes(b"payload")
    assert read_workspace_file(str(tmp_path), "a/b/data.bin") == b"payload"
    assert read_workspace_file(str(tmp_path), f"{tmp_path.resolve()}/a/b/data.bin") == b"payload"


def test_refuses_symlinked_file(tmp_path):
    (tmp_path / "real.txt").write_bytes(b"secret")
    os.symlink(tmp_path / "real.txt", tmp_path / "link.txt")
    with pytest.raises(OSError):
        read_workspace_file(str(tmp_path), "link.txt")


def test_refuses_symlinked_directory(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "f.txt").write_bytes(b"secret")
    os.symlink(tmp_path / "real", tmp_path / "link")
    with pytest.raises(OSError):
        read_workspace_file(str(tmp_path), "link/f.txt")


def test_refuses_non_regular_file(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(ValueError, match="Upload must be a regular file"):
        read_workspace_file(str(tmp_path), "pipe")


def test_refuses_oversized_file(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_files, "MAX_UPLOAD_BYTES", 4)
    (tmp_path / "ok.bin").write_bytes(b"1234")
    (tmp_path / "big.bin").write_bytes(b"12345")
    assert read_workspace_file(str(tmp_path), "ok.bin") == b"1234"
    with pytest.raises(ValueError, match="Upload exceeds"):
        read_workspace_file(str(tmp_path), "big.bin")
