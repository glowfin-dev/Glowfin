"""Snapshots of a repository at a git ref, for asking about another version.

``glowfin index <path> --ref v0.1.2`` indexes the code as it was at that tag (or branch, or
commit) rather than the working tree. The ref is checked out into a *shared clone* under the
data directory: it borrows the original repository's objects instead of copying them, so it
costs only the checked-out files, and it leaves the user's repository untouched. The snapshot is
then indexed like any other repository, so answers cite its files and the citation validator
checks them against exactly that version.

The snapshot's location is derived from the repository and the resolved commit, so indexing the
same version again reuses it (and its index).
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path

from git import GitCommandError, InvalidGitRepositoryError, NoSuchPathError, Repo

from glowfin.storage.paths import data_root
from glowfin.utils.files import remove_tree

_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ORIGIN_KEY = "glowfin.origin"
_CRED_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*://)[^/?#]*@")


def strip_credentials(url: str) -> str:
    """Remove ``user[:password]@`` from URLs with a scheme, leaving other strings unchanged."""
    return _CRED_RE.sub(r"\1", url)


def _git_config(repo_path: str | Path, key: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_path), "config", "--get", key],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None if result.returncode == 0 else None


def repo_origin(repo_path: str | Path) -> str:
    """The repository's address: its ``origin`` remote URL (without credentials), or its resolved folder."""
    root = Path(repo_path).expanduser().resolve()
    remote = _git_config(root, "remote.origin.url")
    return strip_credentials(remote) if remote else str(root)


def snapshot_origins(snapshot_path: str | Path) -> list[str]:
    """Recorded repository addresses on a snapshot (``glowfin.origin`` and ``remote.origin.url``)."""
    origins: list[str] = []
    for key in (_ORIGIN_KEY, "remote.origin.url"):
        value = _git_config(snapshot_path, key)
        if value and value not in origins:
            origins.append(value)
    return origins


def snapshot_origin(snapshot_path: str | Path) -> str | None:
    """The repository address recorded on a snapshot, falling back to its ``origin`` remote."""
    origins = snapshot_origins(snapshot_path)
    return origins[0] if origins else None


def _set_origin(snapshot: Repo, origin: str) -> None:
    try:
        snapshot.git.config(_ORIGIN_KEY, origin)
    except (GitCommandError, OSError):
        pass


class SnapshotError(ValueError):
    """The ref can't be resolved or checked out (message is user-facing)."""


def snapshots_dir(data_dir: str | Path) -> Path:
    return data_root(data_dir) / "snapshots"


def checkout_ref(repo_path: str | Path, ref: str, data_dir: str | Path) -> tuple[Path, str]:
    """Check ``ref`` of the repository at ``repo_path`` out under the data directory.

    Returns the snapshot's path and the full commit sha it is at.
    """
    root = Path(repo_path).expanduser().resolve()
    try:
        repo = Repo(root)
    except (InvalidGitRepositoryError, NoSuchPathError) as exc:
        raise SnapshotError(f"{root} is not a git repository, so it has no versions") from exc
    with repo:  # closed at once, so Windows can delete the folders later
        try:
            sha = repo.commit(ref).hexsha
        except Exception as exc:  # BadName, BadObject, ValueError: an unknown or ambiguous ref
            raise SnapshotError(f"{ref!r} is not a commit, tag or branch of {root}") from exc

    origin = repo_origin(root)
    key = hashlib.sha256(f"{root}\n{sha}".encode()).hexdigest()[:12]
    target = (
        snapshots_dir(data_dir) / f"{_SLUG_RE.sub('-', root.name)}-{_SLUG_RE.sub('-', ref)}-{key}"
    )
    if (target / ".git").exists():
        if _git_config(target, _ORIGIN_KEY) != origin:
            try:
                with Repo(target) as snapshot:
                    _set_origin(snapshot, origin)
            except (GitCommandError, InvalidGitRepositoryError, NoSuchPathError, OSError):
                pass
        return target, sha
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with Repo.clone_from(
            str(root), str(target), shared=True, no_checkout=True, quiet=True
        ) as snapshot:
            snapshot.git.checkout(sha, detach=True, quiet=True)
            _set_origin(snapshot, origin)
    except GitCommandError as exc:
        remove_tree(target)
        raise SnapshotError(f"Could not check out {ref!r}: {exc.stderr.strip() or exc}") from exc
    return target, sha


def is_snapshot(path: str | Path, data_dir: str | Path) -> bool:
    """Whether ``path`` is a snapshot Glowfin created (and may delete with its repo)."""
    try:
        return Path(path).resolve().is_relative_to(snapshots_dir(data_dir).resolve())
    except OSError:
        return False
