""".glowfinignore parsing.

:class:`IgnoreFilter` applies gitignore-style rules to decide which files the ingestion
walker is allowed to touch. These patterns are evaluated
*before any file is parsed*, so ``vendor/``, ``node_modules/``, generated protobufs, etc.
never reach tree-sitter.

Matching semantics (anchoring, ``**`` globs, trailing-slash directory rules, ``!`` negation)
are delegated to :mod:`pathspec`'s ``gitwildmatch`` implementation so behaviour matches
real ``.gitignore`` files.
"""

from __future__ import annotations

from pathlib import Path

import pathspec

IGNORE_FILE = ".glowfinignore"
LEGACY_IGNORE_FILE = ".repolensignore"  # name used before the project was renamed

# Patterns always excluded, even without a .glowfinignore file. These mirror the shipped
# .glowfinignore defaults and protect against indexing junk in bare repos. Keep in sync with
# the repo-root .glowfinignore. The virtualenv/site-packages entries are essential: indexing
# a Python project with a local venv would otherwise sweep in tens of thousands of dependency
# files, so they are pruned here at the walker, before any file is parsed.
DEFAULT_PATTERNS: tuple[str, ...] = (
    # Version control & IDE
    ".git/",
    ".idea/",
    ".vscode/",
    # Dependencies / vendored code / virtualenvs
    "node_modules/",
    "bower_components/",
    "Pods/",
    "vendor/",
    "third_party/",
    ".venv/",
    "venv/",
    "env/",
    "ENV/",
    "site-packages/",
    ".tox/",
    ".nox/",
    # Build & distribution output
    "dist/",
    "build/",
    "target/",
    "out/",
    ".next/",
    ".nuxt/",
    ".svelte-kit/",
    "DerivedData/",
    ".gradle/",
    ".dart_tool/",
    ".bloop/",
    ".metals/",
    ".bsp/",
    ".stack-work/",
    "dist-newstyle/",
    "zig-cache/",
    ".zig-cache/",
    "zig-out/",
    "blib/",
    "_build/",
    "_opam/",
    "*.egg-info/",
    # Caches
    "__pycache__/",
    ".mypy_cache/",
    ".ruff_cache/",
    ".pytest_cache/",
    ".parcel-cache/",
    ".turbo/",
    ".terraform/",
    # Generated code
    "*.generated.*",
    "*.gen.go",
    "*.pb.go",
    "*.pb.cc",
    "*.pb.h",
    "*_pb2.py",
    "*_pb2_grpc.py",
    "*.g.dart",
    "*.freezed.dart",
    "*.pb.dart",
    "*.mocks.dart",
    # Minified / bundled assets
    "*.min.js",
    "*.min.css",
    "*.map",
    # Dependency lock files: long, generated, and never the answer to a question
    "*.lock",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "go.sum",
)


class IgnoreFilter:
    """Decides whether a repo-relative path is ignored.

    Args:
        patterns: gitignore-style pattern lines.
        use_defaults: Prepend :data:`DEFAULT_PATTERNS` (later user patterns can re-include
            via ``!`` negation).
    """

    def __init__(self, patterns: list[str] | None = None, *, use_defaults: bool = True) -> None:
        lines: list[str] = list(DEFAULT_PATTERNS) if use_defaults else []
        if patterns:
            lines.extend(patterns)
        self._patterns: list[str] = [p for p in lines if _is_active(p)]
        self._spec = pathspec.PathSpec.from_lines("gitignore", self._patterns)

    @classmethod
    def from_file(cls, ignore_path: str | Path, *, use_defaults: bool = True) -> IgnoreFilter:
        """Build a filter from a ``.glowfinignore`` file (missing file → defaults only)."""
        path = Path(ignore_path)
        patterns: list[str] = []
        if path.is_file():
            patterns = path.read_text(encoding="utf-8").splitlines()
        return cls(patterns, use_defaults=use_defaults)

    @classmethod
    def for_repo(
        cls, repo_root: str | Path, ignore_file: str = IGNORE_FILE, *, use_defaults: bool = True
    ) -> IgnoreFilter:
        """Load the ignore file located at ``<repo_root>/<ignore_file>``.

        With the default name, a repo that still only has the pre-rename ``.repolensignore``
        gets that file instead, so its exclusions keep applying after the upgrade.
        """
        path = Path(repo_root) / ignore_file
        if ignore_file == IGNORE_FILE and not path.is_file():
            legacy = Path(repo_root) / LEGACY_IGNORE_FILE
            if legacy.is_file():
                path = legacy
        return cls.from_file(path, use_defaults=use_defaults)

    def is_ignored(self, path: str | Path) -> bool:
        """Return ``True`` if ``path`` (relative to the repo root) should be skipped."""
        rel = self._normalise(path)
        if rel == "":
            return False
        return self._spec.match_file(rel)

    def filter(self, paths: list[str | Path]) -> list[str]:
        """Return only the paths that are **not** ignored, as POSIX strings."""
        kept: list[str] = []
        for path in paths:
            rel = self._normalise(path)
            if rel and not self._spec.match_file(rel):
                kept.append(rel)
        return kept

    @staticmethod
    def _normalise(path: str | Path) -> str:
        """Coerce to a forward-slash, repo-relative string without a leading ``./``.

        A trailing slash is kept: it marks a folder, which folder-only rules (``dist/``) match.
        """
        folder = isinstance(path, str) and path.endswith("/")
        rel = Path(path).as_posix().lstrip("/")
        if rel.startswith("./"):
            rel = rel[2:]
        if rel in ("", "."):
            return ""
        return rel + "/" if folder else rel

    @property
    def patterns(self) -> list[str]:
        return list(self._patterns)


def _is_active(line: str) -> bool:
    """A pattern line counts if it is not blank and not a comment."""
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")
