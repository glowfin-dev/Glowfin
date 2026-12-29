"""Repository file walker.

:class:`GitWalker` traverses a checked-out repository and yields the files that are eligible for
indexing: source code in the configured languages and, unless turned off, the docs, configuration
and build files that answer "how do I run / configure / deploy this" (READMEs, ``docs/``,
``pyproject.toml``, Dockerfiles, Makefiles, CI workflows, notebooks). The
:class:`~glowfin.utils.ignore.IgnoreFilter` is applied *before* any file is read.

In a git checkout, candidate files come from ``git ls-files`` (tracked plus untracked files that
aren't ignored), so ``.gitignore`` rules, nested ignore files and ``.git/info/exclude`` are all
honoured: build output and local scratch files never reach the index. The same rules apply when
git refuses to read the checkout, for example because another user owns it. Outside git, the
walker falls back to a filesystem walk. Minified or generated files (very long lines) are skipped.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from git import Git, GitError

from glowfin.utils.ignore import IGNORE_FILE, IgnoreFilter
from glowfin.utils.logger import get_logger

logger = get_logger("ingestion.walker")

# File extension -> language. Extensions not listed are skipped.
EXTENSION_LANGUAGES: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".go": "go",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".rs": "rust",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".hxx": "cpp",
    ".java": "java",
    ".rb": "ruby",
    ".rake": "ruby",
    ".php": "php",
    ".cs": "csharp",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".swift": "swift",
    ".m": "objc",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".ml": "ocaml",
    ".mli": "ocaml",
    ".sql": "sql",
    ".dart": "dart",
    ".lua": "lua",
    ".sol": "solidity",
}

# Docs, configuration and build files (indexed when ``[index] include_docs`` is on).
DOC_EXTENSIONS: dict[str, str] = {
    ".md": "markdown",
    ".mdx": "markdown",
    ".markdown": "markdown",
    ".rst": "rst",
    ".toml": "toml",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".ini": "ini",
    ".cfg": "ini",
    ".mk": "make",
    ".ipynb": "notebook",
}
DOC_FILENAMES: dict[str, str] = {
    "dockerfile": "dockerfile",
    "containerfile": "dockerfile",
    "makefile": "make",
    "gnumakefile": "make",
    "justfile": "make",
    ".env.example": "dotenv",
    ".env.sample": "dotenv",
    ".env.template": "dotenv",
    "gemfile": "ruby",
    "rakefile": "ruby",
    "go.mod": "text",
    "cmakelists.txt": "text",
    "procfile": "text",
}
# Plain-text files worth indexing, by name prefix (other .txt files are usually data).
_TEXT_PREFIXES = (
    "readme",
    "contributing",
    "install",
    "changelog",
    "changes",
    "history",
    "news",
    "requirements",
    "constraints",
    "usage",
    "hacking",
    "development",
)
# Docs/config files bigger than this are generated or data (API dumps, fixtures, schemas).
MAX_DOC_BYTES = 256_000
# Configuration JSON (package.json, tsconfig.json) is small; bigger JSON is data.
MAX_JSON_BYTES = 32_000

# Files larger than this are assumed to be generated/data blobs and skipped.
MAX_FILE_BYTES = 1_000_000
MAX_NOTEBOOK_BYTES = 5_000_000  # outputs make notebooks big; only the cell sources are indexed
# A line this long only appears in minified bundles or generated data, never in source.
MAX_LINE_CHARS = 2_000

CODE_LANGUAGES = frozenset(EXTENSION_LANGUAGES.values())


@dataclass(frozen=True)
class WalkedFile:
    """A single eligible file produced by the walker."""

    path: str  # repo-relative, POSIX
    language: str
    content: str


def detect_language(path: str | Path, *, include_docs: bool = True) -> str | None:
    """The language of ``path`` (code, docs or config), or ``None`` if it isn't indexed."""
    p = Path(path)
    language = EXTENSION_LANGUAGES.get(p.suffix.lower())
    if language is not None or not include_docs:
        return language
    name = p.name.lower()
    if name in DOC_FILENAMES:
        return DOC_FILENAMES[name]
    if name.startswith(("dockerfile.", "containerfile.")) or name.endswith(".dockerfile"):
        return "dockerfile"
    if p.suffix.lower() == ".txt":
        return "text" if name.startswith(_TEXT_PREFIXES) else None
    if not p.suffix and name.startswith(("readme", "contributing", "install")):
        return "text"
    return DOC_EXTENSIONS.get(p.suffix.lower())


class GitWalker:
    """Yields eligible files from a repository.

    Args:
        repo_path: Path to the repository root.
        ignore_filter: Filter applied to repo-relative paths before reading. If ``None``, the
            repo's ``ignore_file`` (default ``.glowfinignore``) plus built-in defaults is loaded.
        languages: Optional whitelist of code languages. ``None`` means all supported.
        include_docs: Also yield docs, configuration and build files.
        ignore_file: Name of the ignore file at the repository root.
    """

    def __init__(
        self,
        repo_path: str | Path,
        ignore_filter: IgnoreFilter | None = None,
        languages: set[str] | None = None,
        *,
        include_docs: bool = True,
        ignore_file: str = IGNORE_FILE,
    ) -> None:
        self.repo_path = Path(repo_path).expanduser().resolve()
        if not self.repo_path.is_dir():
            raise NotADirectoryError(f"Not a directory: {self.repo_path}")
        self.ignore = ignore_filter or IgnoreFilter.for_repo(self.repo_path, ignore_file)
        self.languages = languages
        self.include_docs = include_docs

    def walk(self) -> Iterator[WalkedFile]:
        """Yield every eligible :class:`WalkedFile` under the repository root."""
        for abs_path in self._iter_candidate_paths():
            rel = abs_path.relative_to(self.repo_path).as_posix()
            if self.ignore.is_ignored(rel):
                continue
            language = detect_language(abs_path, include_docs=self.include_docs)
            if language is None:
                continue
            is_code = language in CODE_LANGUAGES and abs_path.suffix.lower() in EXTENSION_LANGUAGES
            if is_code and self.languages and language not in self.languages:
                continue
            content = self._read(abs_path, language, is_code)
            if content is None:
                continue
            yield WalkedFile(path=rel, language=language, content=content)

    def _iter_candidate_paths(self) -> Iterator[Path]:
        """Yield candidate files: from git when possible, else by walking the filesystem."""
        yield from iter_repo_files(self.repo_path, self.ignore)

    def _read(self, abs_path: Path, language: str, is_code: bool) -> str | None:
        """Read a UTF-8 text file, skipping oversized, binary or minified files."""
        if language == "notebook":
            limit = MAX_NOTEBOOK_BYTES
        elif language == "json":
            limit = MAX_JSON_BYTES
        else:
            limit = MAX_FILE_BYTES if is_code else MAX_DOC_BYTES
        try:
            if abs_path.stat().st_size > limit:
                logger.debug("Skipping oversized file: %s", abs_path)
                return None
            data = abs_path.read_bytes()
        except OSError as exc:  # pragma: no cover - race/permission edge case
            logger.warning("Cannot read %s: %s", abs_path, exc)
            return None
        if b"\x00" in data:
            logger.debug("Skipping binary file: %s", abs_path)
            return None
        text = data.decode("utf-8", errors="replace")
        if language != "notebook" and any(len(line) > MAX_LINE_CHARS for line in text.splitlines()):
            logger.debug("Skipping minified/generated file: %s", abs_path)
            return None
        return text


def git_files(root: Path) -> list[str] | None:
    """Tracked + untracked-but-not-ignored files under ``root``, or ``None`` outside git.

    ``root`` may be a folder inside a checkout: git then lists that folder's files, relative to
    it, with every ``.gitignore`` above it applied.

    Git refuses to read some checkouts: another user owns the folder, or its ``.git`` is damaged.
    :func:`_unignored_files` lists those, so ignored files stay out there too. If that fails as
    well, the error is raised: walking the folder instead would read what ``.gitignore`` hides.
    """
    top = next((folder for folder in (root, *root.parents) if (folder / ".git").exists()), None)
    if top is None:
        return None
    try:
        # -C rather than Git(root), which expands $NAME in the path.
        out = Git()(C=str(root)).ls_files("--cached", "--others", "--exclude-standard", "-z")
    except GitError as exc:
        logger.debug("git ls-files failed in %s (%s); applying the ignore files only", root, exc)
        out = _unignored_files(root, top)
    return sorted({p for p in out.split("\0") if p})


def _unignored_files(root: Path, top: Path) -> str:
    """The files under ``root`` that the ignore files of the checkout ``top`` don't hide.

    Git runs on an empty repository of our own, with ``top`` as its working tree. It applies the
    ignore files but never reads the checkout's configuration, which can name programs for git to
    run: the reason git refuses another user's checkout. Tracked files that match an ignore rule
    are left out, since only the checkout's own index tells them apart.
    """
    with tempfile.TemporaryDirectory(prefix="glowfin-") as tmp:
        git_dir = Path(tmp, "empty.git")
        env = {
            "GIT_DIR": str(git_dir),
            "GIT_WORK_TREE": str(top),
            "GIT_INDEX_FILE": str(git_dir / "index"),
        }
        Git().init("--quiet", "--template=", env=env)
        exclude = top / ".git" / "info" / "exclude"
        try:
            if exclude.is_file():
                (git_dir / "info").mkdir(exist_ok=True)
                shutil.copyfile(exclude, git_dir / "info" / "exclude")
        except OSError as exc:
            logger.warning("Cannot read %s, so its rules don't apply: %s", exclude, exc)
        return str(Git()(C=str(root)).ls_files("--others", "--exclude-standard", "-z", env=env))


def is_hidden(root: Path, rel: str, ignore_file: str = IGNORE_FILE) -> bool:
    """Whether the repository keeps the file ``rel`` out: git ignores it, or ``ignore_file``
    names it. That is where local secrets usually are.

    Vendored and generated files, which the walker skips by default, aren't hidden: they are part
    of the repository, just not worth indexing.
    """
    listed = git_files(root)
    if listed is not None and rel not in (files := set(listed)):
        # Git lists a submodule or a nested checkout as one entry; it has ignore files of its own.
        nested = next((p for p in _parents(rel) if p in files or f"{p}/" in files), None)
        if nested is None or is_hidden(root / nested, rel[len(nested) + 1 :], ignore_file):
            return True
    return IgnoreFilter.for_repo(root, ignore_file, use_defaults=False).is_ignored(rel)


def iter_repo_files(root: Path, ignore: IgnoreFilter) -> Iterator[Path]:
    """Yield the repository's candidate files, skipping ignored paths and symlinks.

    Uses ``git ls-files`` in a git checkout (so ``.gitignore`` applies), otherwise walks the
    filesystem and prunes ignored directories early.
    """
    root = root.expanduser().resolve()
    listed = git_files(root)
    if listed is not None:
        for rel in listed:
            path = root / rel
            if path.is_symlink() or not path.is_file():
                continue
            if any(ignore.is_ignored(parent + "/") for parent in _parents(rel)):
                continue
            yield path
        return

    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir())
        except OSError as exc:  # pragma: no cover - permission/race edge case
            logger.warning("Cannot list %s: %s", current, exc)
            continue
        for entry in entries:
            rel = entry.relative_to(root).as_posix()
            if entry.is_symlink():
                continue
            if entry.is_dir():
                # Match directories with a trailing slash so dir-only rules apply.
                if not ignore.is_ignored(rel + "/"):
                    stack.append(entry)
            elif entry.is_file():
                yield entry


def _parents(rel: str) -> list[str]:
    """``"a/b/c.py"`` -> ``["a", "a/b"]``."""
    parts = rel.split("/")[:-1]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]
