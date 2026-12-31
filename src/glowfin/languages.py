"""The programming languages Glowfin supports, by file extension.

The index, the drift check, the issue finder and the symbol table all recognise source files by
this one table. A few add endings of their own, such as ``.md`` or ``.ex``. It imports nothing
heavy, because the offline drift check loads it.
"""

from __future__ import annotations

from collections.abc import Iterable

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
    ".scala": "scala",
    ".sc": "scala",
    ".swift": "swift",
    ".m": "objc",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".ml": "ocaml",
    ".mli": "ocaml",
    ".sql": "sql",
    ".dart": "dart",
    ".pl": "perl",
    ".pm": "perl",
    ".jl": "julia",
    ".lua": "lua",
    ".sol": "solidity",
    ".ex": "elixir",
    ".exs": "elixir",
    ".zig": "zig",
}

# The same extensions without their dot: "py", "go".
CODE_SUFFIXES = frozenset(extension[1:] for extension in EXTENSION_LANGUAGES)


def any_suffix(suffixes: Iterable[str]) -> str:
    """The part of a regular expression that matches one of ``suffixes``: ``(?:go|py)``."""
    return f"(?:{'|'.join(sorted(suffixes))})"
