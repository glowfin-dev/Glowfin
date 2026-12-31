"""Every check that recognises source files by their extension knows every supported language's."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from glowfin.drift.evidence import doc_folders
from glowfin.drift.mentions import _PATH_EXT_RE
from glowfin.drift.references import _CODE_FILE_RE
from glowfin.drift.runner import _FILE_NAME_RE
from glowfin.drift.selection import _span_parts
from glowfin.explore.issues import extract_signals, issue_from_text
from glowfin.languages import EXTENSION_LANGUAGES
from glowfin.storage.symbols import _language_family


def _is_code_among_docs(extension: str) -> bool:
    files = [f"site/{i}.md" for i in range(5)] + [f"site/{i}{extension}" for i in range(6)]
    return not doc_folders(files)


def _is_a_frame(extension: str) -> bool:
    path = f"src/Loader{extension}"
    frames = extract_signals(issue_from_text(f"It fails\n\n{path}:12: error")).frames
    return [(f.path, f.line) for f in frames] == [(path, 12)]


def _is_a_file_name(extension: str) -> bool:
    name = f"Loader{extension}"
    return extract_signals(issue_from_text(f"It fails\n\nSee {name} first")).paths == [name]


KNOWS: dict[str, Callable[[str], object]] = {
    "drift/evidence.py": _is_code_among_docs,
    "drift/mentions.py": lambda e: _PATH_EXT_RE.search(f"src/Loader{e}"),
    "drift/references.py": lambda e: _CODE_FILE_RE.search(f"src/Loader{e}"),
    "drift/runner.py": lambda e: _FILE_NAME_RE.findall(f"The Loader{e} file") == [f"Loader{e}"],
    "drift/selection.py": lambda e: not _span_parts(f"loader{e}"),
    "explore/issues.py: path and line": _is_a_frame,
    "explore/issues.py: file name": _is_a_file_name,
    "storage/symbols.py": lambda e: _language_family(f"src/Loader{e}"),
}
# SQL files don't define commands or read environment variables.
LEFT_OUT = {"drift/references.py": {".sql"}}


@pytest.mark.parametrize("where", KNOWS)
def test_every_supported_extension_is_known(where: str) -> None:
    unknown = {e for e in EXTENSION_LANGUAGES if not KNOWS[where](e)}
    assert unknown == LEFT_OUT.get(where, set())
