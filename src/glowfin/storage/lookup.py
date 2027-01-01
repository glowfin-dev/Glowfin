"""Finding the indexed repository a name, id, folder, URL or ``owner/repo`` means.

Shared by the command line and the MCP server, so a repository is named the same way in both.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from glowfin.storage.metadata import RepoRecord


class AmbiguousRepoError(LookupError):
    def __init__(self, target: str, matches: list[RepoRecord]) -> None:
        super().__init__(f"{target!r} matches {len(matches)} repositories.")
        self.matches = matches


_OWNER_REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")


def is_url(text: str) -> bool:
    return "://" in text or bool(re.match(r"^[\w.-]+@[\w.-]+:", text))


def _key_from_web(web_url: str) -> str:
    """``https://github.com:443/psf/requests`` -> ``github.com/psf/requests``. Azure DevOps'
    ``project/_git/repo`` becomes ``project/repo``."""
    rest = web_url.split("://", 1)[1].lower().replace("/_git/", "/")
    host, sep, path = rest.partition("/")
    if host.startswith("["):  # IPv6 address: [::1]:3000
        end = host.find("]")
        if end != -1:
            host = host[: end + 1]
    else:
        host = host.split(":", 1)[0]
    return f"{host}/{path}" if sep else host


def _web_key(url: str) -> str | None:
    """``https://github.com/psf/requests.git`` or ``git@github.com:psf/requests`` ->
    ``github.com/psf/requests``. The port is left out, because an ssh remote has no web
    port: :func:`match_repo` compares ports only when both addresses give one."""
    from glowfin.utils.links import web_url_from_remote

    web = web_url_from_remote(url)
    return _key_from_web(web) if web else None


def _repo_web_key(repo: RepoRecord) -> str | None:
    from glowfin.utils.links import forge_for

    forge = forge_for(str(Path(repo.source).resolve()))
    return _key_from_web(forge.web_url) if forge else None


def _web_port(url: str) -> int | None:
    """The port an ``http(s)`` address gives. ``None`` when it gives none, and for an ssh
    remote, whose port isn't the web one."""
    from glowfin.utils.links import web_url_from_remote

    match = re.match(r"https?://[^/]*:(\d+)/", web_url_from_remote(url) or "")
    return int(match.group(1)) if match else None


def _repo_web_port(repo: RepoRecord) -> int | None:
    from glowfin.utils.links import forge_for

    forge = forge_for(str(Path(repo.source).resolve()))
    return _web_port(forge.web_url) if forge else None


def repo_at(repos: list[RepoRecord], path: Path) -> RepoRecord | None:
    """The indexed repository whose folder is ``path`` or contains it (the innermost one)."""
    best: tuple[int, str, RepoRecord] | None = None
    for repo in repos:
        try:
            source = Path(repo.source).resolve()
        except OSError:
            continue
        if path == source or source in path.parents:
            key = (len(source.parts), repo.updated_at, repo)
            if best is None or key[:2] > best[:2]:
                best = key
    return best[2] if best else None


def _one(target: str, matches: list[RepoRecord]) -> RepoRecord:
    if len(matches) == 1 or len({m.source for m in matches}) == 1:
        return max(matches, key=lambda r: r.updated_at)
    raise AmbiguousRepoError(target, matches)


def match_repo(
    repos: list[RepoRecord], target: str | None, cwd: Path, *, inside: bool = True
) -> RepoRecord | None:
    """The indexed repository ``target`` names, in this order: exact id, its folder, name, URL
    or ``owner/repo``, id prefix, and last a folder or file inside it (skipped when ``inside``
    is false). Without a target, the repository the current folder is in."""
    if not target:
        return repo_at(repos, cwd.resolve())
    for repo in repos:
        if repo.id == target:
            return repo
    path = Path(target).expanduser()
    found = repo_at(repos, path.resolve()) if path.exists() else None
    if found and Path(found.source).resolve() == path.resolve():
        return found
    named = [r for r in repos if r.name.lower() == target.lower()]
    if named:
        return _one(target, named)
    if is_url(target) or _OWNER_REPO_RE.match(target):
        wanted = _web_key(target) if is_url(target) else target.lower().removesuffix(".git")
        if wanted:
            port = _web_port(target) if is_url(target) else None
            hits = [
                r
                for r in repos
                if (key := _repo_web_key(r))
                and (key == wanted or key.endswith("/" + wanted))
                and (port is None or _repo_web_port(r) in (None, port))
            ]
            if hits:
                return _one(target, hits)
    if len(target) >= 4:
        prefixed = [r for r in repos if r.id.startswith(target.lower())]
        if prefixed:
            return _one(target, prefixed)
    return found if inside else None


def indexable(target: str | None, cwd: Path) -> str | None:
    """What could be indexed for a target that isn't indexed yet: a folder's git checkout (or
    the folder itself), or a clone URL. ``None`` when there is nothing sensible to offer."""
    from glowfin.storage.sources import git_root

    if not target:
        root = git_root(cwd.resolve())
        return str(root) if root else None
    path = Path(target).expanduser()
    if path.exists():
        folder = path.resolve() if path.is_dir() else path.resolve().parent
        return str(git_root(folder) or folder)
    if is_url(target):
        from glowfin.api.security import is_safe_clone_url

        return target if is_safe_clone_url(target) else None
    return None
