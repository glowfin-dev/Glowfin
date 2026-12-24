"""Behaviour that differs between Linux, macOS and Windows."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from glowfin.utils.files import remove_tree
from glowfin.utils.shell import shell_quote


def test_remove_tree_deletes_read_only_files(tmp_path: Path) -> None:
    # git marks its object files read-only, and Windows won't delete a read-only file as is.
    clone = tmp_path / "clone"
    (clone / ".git" / "objects" / "ab").mkdir(parents=True)
    packed = clone / ".git" / "objects" / "ab" / "cdef"
    packed.write_bytes(b"blob")
    packed.chmod(stat.S_IREAD)
    assert remove_tree(clone)
    assert not clone.exists()


def test_remove_tree_accepts_a_missing_folder(tmp_path: Path) -> None:
    assert remove_tree(tmp_path / "never-made")


@pytest.mark.skipif(sys.platform == "win32", reason="folder permissions are POSIX-only")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root deletes anyway")
def test_remove_tree_reports_what_it_could_not_delete(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    locked = tmp_path / "index" / "locked"
    locked.mkdir(parents=True)
    (locked / "data").write_bytes(b"x")
    locked.chmod(stat.S_IREAD | stat.S_IEXEC)  # nothing inside can be deleted
    try:
        with caplog.at_level(logging.WARNING):
            assert not remove_tree(tmp_path / "index")
        assert "Could not delete" in caplog.text
        assert (locked / "data").exists()
    finally:
        locked.chmod(stat.S_IRWXU)


def test_suggested_commands_quote_for_posix_shells(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert shell_quote("requests") == "requests"
    assert shell_quote("/home/me/my repo") == "'/home/me/my repo'"


def test_suggested_commands_quote_for_windows_shells(monkeypatch: pytest.MonkeyPatch) -> None:
    # Command Prompt doesn't read single quotes; it and PowerShell both read double quotes.
    monkeypatch.setattr(sys, "platform", "win32")
    assert shell_quote(r"C:\Users\me\code\app") == r"C:\Users\me\code\app"
    assert shell_quote(r"C:\Users\Me Too\app") == r'"C:\Users\Me Too\app"'
    assert shell_quote("a&b") == '"a&b"'


def test_remove_tree_waits_for_windows_to_let_go_of_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows a file a closing process still holds can't be deleted for a moment."""
    from glowfin.utils import files

    folder = tmp_path / "snapshot"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "held.txt").write_text("x")
    real_rmtree = shutil.rmtree
    calls: list[int] = []

    def busy_twice(path: Path, **handler: Any) -> None:
        calls.append(1)
        if len(calls) < 3:
            return  # Windows refused: everything is still there
        real_rmtree(path, **handler)

    monkeypatch.setattr(files.sys, "platform", "win32")
    monkeypatch.setattr(files.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(files.shutil, "rmtree", busy_twice)
    assert files.remove_tree(folder) and not folder.exists() and len(calls) == 3
