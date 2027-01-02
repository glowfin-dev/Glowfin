"""Links to code: permalinks on the repository's forge and "open in editor" URLs.

A permalink points at the indexed commit, so it shows the exact lines an answer cites even
after the branch moves on. Editor links use each editor's URL scheme with the file's absolute
path on this machine.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from glowfin.config import configured_forge

_SCP_RE = re.compile(r"^(?:[\w.-]+@)?([\w.-]+):(?!//)(.+)$")  # git@github.com:owner/repo.git


@dataclass(frozen=True)
class Forge:
    """Where a repository is hosted: its web URL and the kind of forge (for link formats)."""

    web_url: str
    kind: str  # "github" | "gitlab" | "bitbucket" | "gitea" (also Forgejo) | "azure" | "other"
    # The indexed folder's place in the checkout ("services/api/"), when a subfolder was indexed:
    # paths in the index are relative to that folder, links need them from the checkout's root.
    prefix: str = ""


def web_url_from_remote(remote: str) -> str | None:
    """The browsable https URL for a git remote URL, or ``None`` if it isn't a web host."""
    remote = remote.strip()
    if not remote:
        return None
    scheme = "https"
    web_host = None
    if remote.startswith(("https://", "http://")):
        scheme, rest = remote.split("://", 1)
        host_port, _, path = rest.partition("/")
        web_host = host_port.rsplit("@", 1)[-1]  # drop user[:token]@
        host = web_host
    elif remote.startswith(("ssh://", "git://")):
        rest = remote.split("://", 1)[1]
        host_port, _, path = rest.partition("/")
        host_port = host_port.rsplit("@", 1)[-1]  # drop user[:token]@
        host = host_port.split(":", 1)[0]  # drop :port (ssh ports aren't the web port)
    else:
        match = _SCP_RE.match(remote)
        if not match:
            return None
        host, path = match.group(1), match.group(2)
    path = path.strip("/").removesuffix(".git")
    if not host or not path or host.startswith("["):
        return None
    if web_host is None and "." not in host:
        return None
    if host in {"ssh.dev.azure.com", "vs-ssh.visualstudio.com"}:  # SSH only, not web hosts
        match = re.fullmatch(r"v3/([^/]+)/([^/]+)/([^/]+)", path)
        return "https://dev.azure.com/{}/{}/_git/{}".format(*match.groups()) if match else None
    return f"{scheme}://{host}/{path}"


def forge_kind(web_url: str) -> str:
    host = web_url.split("://", 1)[-1].split("/", 1)[0].lower()
    if host == "github.com" or host.startswith("github."):
        return "github"
    if "gitlab" in host:
        return "gitlab"
    if "bitbucket" in host:
        return "bitbucket"
    if host == "codeberg.org" or "gitea" in host or "forgejo" in host:
        return "gitea"  # Forgejo is a fork of Gitea and Codeberg runs it: same links
    if host == "dev.azure.com" or host.endswith(".visualstudio.com"):
        return "azure"
    return "other"


def forge_for(source: str) -> Forge | None:
    """Cache Git metadata but pick up changes to the checkout's link settings."""
    checkout = _checkout(str(Path(source).resolve()))
    if checkout is None:
        return None
    web, root, prefix = checkout
    return Forge(web, configured_forge(root, forge_kind(web)), prefix)


@lru_cache(maxsize=256)
def _checkout(source: str) -> tuple[str, Path, str] | None:
    """Return the origin's web URL, checkout root and indexed folder's prefix."""
    try:
        result = subprocess.run(
            ["git", "-C", source, "config", "--get", "remote.origin.url"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    web = web_url_from_remote(result.stdout) if result.returncode == 0 else None
    if not web:
        return None
    try:
        prefix = subprocess.run(
            ["git", "-C", source, "rev-parse", "--show-prefix"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        prefix = ""
    root = Path(source)
    for _ in Path(prefix).parts:
        root = root.parent
    return web, root, prefix


def permalink(forge: Forge, commit: str, path: str, start: int, end: int | None = None) -> str:
    """A link to ``path`` lines ``start``-``end`` at ``commit``."""
    end = end or start
    file = quote(forge.prefix + path)
    if forge.kind == "gitlab":
        lines = f"L{start}" if end == start else f"L{start}-{end}"
        return f"{forge.web_url}/-/blob/{commit}/{file}#{lines}"
    if forge.kind == "bitbucket":
        lines = f"lines-{start}" if end == start else f"lines-{start}:{end}"
        return f"{forge.web_url}/src/{commit}/{file}#{lines}"
    if forge.kind == "azure":  # the selection stops before column 1 of `lineEnd`
        lines = f"line={start}&lineEnd={end + 1}&lineStartColumn=1&lineEndColumn=1"
        return f"{forge.web_url}?path=/{file}&version=GC{commit}&{lines}"
    lines = f"L{start}" if end == start else f"L{start}-L{end}"
    if forge.kind == "gitea":
        return f"{forge.web_url}/src/commit/{commit}/{file}#{lines}"
    return f"{forge.web_url}/blob/{commit}/{file}#{lines}"


_EDITOR_SCHEMES = {
    "vscode": "vscode://file{path}:{line}",
    "cursor": "cursor://file{path}:{line}",
    "windsurf": "windsurf://file{path}:{line}",
    "zed": "zed://file{path}:{line}",
    "idea": "idea://open?file={path}&line={line}",
    "pycharm": "pycharm://open?file={path}&line={line}",
    "sublime": "subl://open?url=file://{path}&line={line}",
}


def editor_url(editor: str, file: Path, line: int = 1) -> str | None:
    """A URL that opens ``file`` at ``line`` in ``editor``, or ``None`` for ``"none"``."""
    template = _EDITOR_SCHEMES.get(editor)
    if template is None:
        return None
    path = quote(file.resolve().as_posix(), safe="/:")
    if not path.startswith("/"):  # Windows drive paths: vscode://file/C:/...
        path = "/" + path
    return template.format(path=path, line=max(line, 1))
