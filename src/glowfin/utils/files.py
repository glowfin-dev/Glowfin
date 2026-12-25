"""Files of a repository opened safely, and folders Glowfin made (clones, snapshots, indexes)
deleted on every platform."""

from __future__ import annotations

import os
import shutil
import stat
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from glowfin.utils.logger import get_logger

log = get_logger(__name__)

_DELETES = (os.unlink, os.remove, os.rmdir)
# Seconds to wait between tries on Windows, while another program lets go of a file.
_WINDOWS_WAITS = (0.1, 0.2, 0.4, 0.8, 1.5)


class OutsideRepoError(OSError):
    """A path in a repository that leads to a file outside it."""


def repo_file(root: str | Path, rel: str) -> Path:
    """The file at ``rel`` in the repository at ``root``, safe to read and to write.

    A repository can hold a symbolic link to any file on the computer. Following one would show,
    send to an LLM or change a file that has nothing to do with the repository, so a path that
    leads outside it, or into its ``.git`` folder, raises :class:`OutsideRepoError`.
    """
    base = Path(os.path.realpath(root))
    path = Path(os.path.realpath(base / rel))
    if not path.is_relative_to(base) or ".git" in path.relative_to(base).parts:
        raise OutsideRepoError("it leads to a file outside the repository")
    return path


def remove_tree(path: str | Path) -> bool:
    """Delete ``path`` and everything in it; a missing path is fine.

    Windows refuses to delete read-only files, and git marks its object files read-only, so
    those are made writable and deleted again. Windows also refuses while a program still has a
    file open (a git process that is just exiting, a virus scanner), so there the deletion is
    tried again for a few seconds. Whatever still can't be deleted is left and logged rather
    than raised. Returns whether the path is gone.
    """
    target = Path(path)
    if not os.path.lexists(target):
        return True
    failed: list[str] = []

    def retry_writable(func: Callable[..., Any], failed_path: str, _exc: object) -> None:
        if func in _DELETES:
            try:
                # Add write permission, keeping the rest (on Windows: clear the read-only flag).
                os.chmod(failed_path, os.lstat(failed_path).st_mode | stat.S_IWRITE)
                func(failed_path)
                return
            except OSError:
                pass
        failed.append(str(failed_path))

    def remove() -> None:
        failed.clear()
        if sys.version_info >= (3, 12):
            shutil.rmtree(target, onexc=retry_writable)
        else:
            shutil.rmtree(target, onerror=retry_writable)

    remove()
    if sys.platform == "win32":
        for wait in _WINDOWS_WAITS:
            if not os.path.lexists(target):
                break
            time.sleep(wait)
            remove()
    if failed:
        log.warning(
            "Could not delete %d item(s) in %s (first: %s); close programs using it and delete "
            "the folder by hand.",
            len(failed),
            target,
            failed[0],
        )
    return not os.path.lexists(target)
