"""Sections of non-code files: docs, configuration, build files and notebooks.

Questions like "how do I run the tests?" or "which port does it use?" are answered by READMEs,
CONTRIBUTING guides, ``pyproject.toml``, Dockerfiles, Makefiles and CI workflows rather than by
code. These splitters cut such files into named sections (a Markdown heading, a TOML table, a YAML
key, a Makefile target, a Dockerfile stage) returned as :class:`~glowfin.ingestion.parser.Definition`
objects, so the chunker treats them exactly like code definitions and every chunk keeps a real
line span that citations can point at.

Retrieval prefers code over these sections for questions about behaviour, since docs can be out of
date (finding where they are is what ``glowfin drift`` is for).
"""

from __future__ import annotations

import json
import re

from glowfin.ingestion.parser import Definition, ParsedFile
from glowfin.utils.lines import split_lines

# Languages handled here rather than by tree-sitter, by category.
DOC_LANGUAGES = frozenset({"markdown", "rst", "text"})
CONFIG_LANGUAGES = frozenset({"toml", "yaml", "json", "ini", "dockerfile", "make", "dotenv"})
TEXT_LANGUAGES = DOC_LANGUAGES | CONFIG_LANGUAGES | {"sql", "notebook"}

_FENCE_RE = re.compile(r"^\s{0,3}(```|~~~)")
_ATX_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_RST_UNDERLINE_RE = re.compile(r"^([=\-~^\"'`#*+:.<>_])\1{2,}\s*$")
_TABLE_RE = re.compile(r"^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(#.*)?$")
_YAML_KEY_RE = re.compile(r"^(\s*)(?:- )?([\"']?[\w.\-/ ]+[\"']?)\s*:(\s|$)")
_JSON_KEY_RE = re.compile(r'^(\s*)"([^"]+)"\s*:')
_MAKE_TARGET_RE = re.compile(r"^([^\s#:=][^:=]*?)\s*::?(?!=)")
_DOCKER_FROM_RE = re.compile(r"^\s*FROM\s+(\S+)(?:\s+AS\s+(\S+))?", re.IGNORECASE)
_SQL_OBJECT_RE = re.compile(
    r"^\s*(?:CREATE|ALTER)\s+(?:OR\s+REPLACE\s+)?(?:UNIQUE\s+)?"
    r"(TABLE|VIEW|MATERIALIZED\s+VIEW|FUNCTION|PROCEDURE|INDEX|TRIGGER|TYPE|SCHEMA|SEQUENCE)\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?([\w.\"`\[\]]+)",
    re.IGNORECASE,
)


def category(language: str) -> str:
    """``"docs"``, ``"config"`` or ``"code"``: how retrieval weighs a chunk of this language."""
    if language in DOC_LANGUAGES:
        return "docs"
    if language in CONFIG_LANGUAGES:
        return "config"
    return "code"


def parse_document(path: str, content: str, language: str) -> ParsedFile:
    """Split a non-code file into sections. Unknown languages come back as plain text blocks."""
    lines = split_lines(content)
    splitter = _SPLITTERS.get(language, _blocks)
    parsed = ParsedFile(path, language, lines, definitions=splitter(lines))
    if language == "yaml" and path.rsplit("/", 1)[-1] == "pubspec.yaml":
        # The symbol store retains signatures, but not the source of a config section.
        import yaml

        try:
            manifest = yaml.safe_load(content)
        except yaml.YAMLError:
            manifest = None
        name = manifest.get("name") if isinstance(manifest, dict) else None
        if isinstance(name, str) and re.fullmatch(r"[a-zA-Z_]\w*", name):
            for section in parsed.definitions:
                if section.name == "name":
                    section.signature = f"name: {name}"
    if language == "notebook":
        parsed.definitions = _notebook_cells(content, lines)
        parsed.index_gaps = False  # outputs and metadata between cells are not indexed
    return parsed


def _section(name: str, kind: str, start: int, end: int, lines: list[str]) -> Definition:
    while end > start and not lines[end - 1].strip():
        end -= 1
    return Definition(name=name, kind=kind, start_line=start, end_line=end, signature=name)


def _close(heads: list[tuple[int, str, str]], lines: list[str], kind: str) -> list[Definition]:
    """Turn ``(start_line, name, kind)`` section heads into consecutive sections."""
    out: list[Definition] = []
    for i, (start, name, head_kind) in enumerate(heads):
        end = heads[i + 1][0] - 1 if i + 1 < len(heads) else len(lines)
        if end >= start:
            out.append(_section(name, head_kind or kind, start, end, lines))
    return out


def _markdown(lines: list[str]) -> list[Definition]:
    heads: list[tuple[int, str, str]] = []
    trail: list[tuple[int, str]] = []  # (level, title) of the enclosing headings
    in_fence = False
    for number, line in enumerate(lines, start=1):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _ATX_RE.match(line)
        if match is None:
            continue
        level, title = len(match.group(1)), match.group(2).strip()
        trail = [t for t in trail if t[0] < level] + [(level, title)]
        heads.append((number, " > ".join(t for _, t in trail), "section"))
    if not heads or heads[0][0] > 1:
        heads.insert(0, (1, "", "section"))
    return _close(heads, lines, "section")


def _rst(lines: list[str]) -> list[Definition]:
    heads: list[tuple[int, str, str]] = [(1, "", "section")]
    for i in range(1, len(lines)):
        title = lines[i - 1].strip()
        if title and _RST_UNDERLINE_RE.match(lines[i]) and len(lines[i].strip()) >= len(title):
            start = i  # 1-based line of the title
            if start >= 2 and _RST_UNDERLINE_RE.match(lines[start - 2]):
                start -= 1  # overline
            # A heading that starts on line 1 replaces the leading placeholder.
            if heads and heads[-1][0] == start and heads[-1][1] == "":
                heads.pop()
            if heads and heads[-1][0] == start:
                continue
            heads.append((start, title, "section"))
    return [d for d in _close(heads, lines, "section") if d.end_line >= d.start_line]


def _tables(lines: list[str]) -> list[Definition]:
    """TOML and INI: one section per ``[table]``, plus whatever precedes the first."""
    heads: list[tuple[int, str, str]] = [(1, "", "config")]
    for number, line in enumerate(lines, start=1):
        match = _TABLE_RE.match(line)
        if match and not line.lstrip().startswith(("#", ";")):
            heads.append((number, match.group(1), "config"))
    if len(heads) > 1 and heads[1][0] == 1:
        heads.pop(0)
    return _close(heads, lines, "config")


def _indented_keys(lines: list[str], key_re: re.Pattern[str]) -> list[Definition]:
    """YAML and JSON: one section per top-level key, each holding its second-level keys."""
    keyed = []
    for number, line in enumerate(lines, start=1):
        match = key_re.match(line)
        if match and not line.lstrip().startswith("#"):
            keyed.append((number, len(match.group(1)), match.group(2).strip("\"' ")))
    if not keyed:
        return _blocks(lines)
    top = min(indent for _, indent, _ in keyed)
    heads = [(n, name, "config") for n, indent, name in keyed if indent == top]
    if heads[0][0] > 1:
        heads.insert(0, (1, "", "config"))
    sections = _close(heads, lines, "config")
    for section in sections:
        inner = [
            (n, indent, name)
            for n, indent, name in keyed
            if section.start_line < n <= section.end_line and indent > top
        ]
        if not inner:
            continue
        second = min(indent for _, indent, _ in inner)
        child_heads = [
            (n, f"{section.name}.{name}", "config") for n, i, name in inner if i == second
        ]
        children = _close(child_heads, lines[: section.end_line], "config")
        for child in children:
            child.parent = section.name
            child.name = child.name.rsplit(".", 1)[-1]
        section.children = children
    return sections


def _yaml(lines: list[str]) -> list[Definition]:
    return _indented_keys(lines, _YAML_KEY_RE)


def _json(lines: list[str]) -> list[Definition]:
    return _indented_keys(lines, _JSON_KEY_RE)


def _makefile(lines: list[str]) -> list[Definition]:
    heads: list[tuple[int, str, str]] = [(1, "", "config")]
    for number, line in enumerate(lines, start=1):
        match = _MAKE_TARGET_RE.match(line)
        if match and not line.startswith(("\t", ".PHONY")):
            heads.append((number, match.group(1).strip(), "target"))
    if len(heads) > 1 and heads[1][0] == 1:
        heads.pop(0)
    return _close(heads, lines, "config")


def _dockerfile(lines: list[str]) -> list[Definition]:
    heads: list[tuple[int, str, str]] = [(1, "", "config")]
    for number, line in enumerate(lines, start=1):
        match = _DOCKER_FROM_RE.match(line)
        if match:
            name = match.group(2) or match.group(1)
            heads.append((number, f"stage {name}", "stage"))
    if len(heads) > 1:
        # Comments and ARGs above the first FROM belong to the first stage.
        heads.pop(0)
        heads[0] = (1, heads[0][1], heads[0][2])
    return _close(heads, lines, "config")


def _sql(lines: list[str]) -> list[Definition]:
    """One section per statement that creates or alters a named object."""
    heads: list[tuple[int, str, str]] = [(1, "", "statement")]
    for number, line in enumerate(lines, start=1):
        match = _SQL_OBJECT_RE.match(line)
        if match:
            kind = match.group(1).split()[-1].lower()
            heads.append((number, match.group(2).strip('"`[]'), kind))
    if len(heads) > 1 and heads[1][0] == 1:
        heads.pop(0)
    return _close(heads, lines, "statement")


def _blocks(lines: list[str]) -> list[Definition]:
    """No structure to go by: let the chunker split the text into windows."""
    return []


def _notebook_cells(content: str, lines: list[str]) -> list[Definition]:
    """The source lines of each cell, located in the ``.ipynb`` JSON by their line numbers.

    nbformat writes each source line on its own line, so a cell's code keeps a real line span in
    the file and citations to it can be checked like any other.
    """
    try:
        notebook = json.loads(content)
    except ValueError:
        return []
    cells = notebook.get("cells") if isinstance(notebook, dict) else None
    if not isinstance(cells, list):
        return []
    out: list[Definition] = []
    cursor = 0
    for index, cell in enumerate(cells, start=1):
        has_source = isinstance(cell, dict) and "source" in cell
        source = cell.get("source") if isinstance(cell, dict) else None
        if not source:
            # An empty/missing source still occupies a `"source"` field in the file, so skip
            # past it; otherwise the next cell would bind to this one's (empty) field.
            if has_source:
                while cursor < len(lines) and '"source"' not in lines[cursor]:
                    cursor += 1
                if cursor >= len(lines):
                    break
                # Only advance past this source field when it is the only one on its line.
                # A notebook saved on a single line holds several `"source"` fields on one
                # line; advancing past it would skip every cell after an empty first one.
                if lines[cursor].count('"source"') == 1:
                    if lines[cursor].rstrip().endswith("["):
                        end = cursor + 1
                        while end < len(lines) and not lines[end].strip().startswith("]"):
                            end += 1
                        cursor = max(end + 1, cursor + 1)
                    else:
                        cursor += 1
            continue
        # Find the `"source": [` line for this cell, then its closing bracket.
        while cursor < len(lines) and '"source"' not in lines[cursor]:
            cursor += 1
        if cursor >= len(lines):
            break
        start = cursor + 1
        end = start
        if lines[cursor].rstrip().endswith("["):
            end = cursor + 1
            while end < len(lines) and not lines[end].strip().startswith("]"):
                end += 1
            start, end = cursor + 2, end  # 1-based span of the source lines
        else:
            end = start
        kind = "markdown cell" if cell.get("cell_type") == "markdown" else "cell"
        if end >= start:
            out.append(Definition(f"cell {index}", kind, start, end, signature=f"cell {index}"))
        cursor = max(end, cursor + 1)
    return out


_SPLITTERS = {
    "markdown": _markdown,
    "rst": _rst,
    "text": _blocks,
    "toml": _tables,
    "ini": _tables,
    "yaml": _yaml,
    "json": _json,
    "make": _makefile,
    "dockerfile": _dockerfile,
    "dotenv": _blocks,
    "sql": _sql,
    "notebook": _blocks,
}
