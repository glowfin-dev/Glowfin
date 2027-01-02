"""Documentation, read as checkable statements.

Drift checks need the documentation as small units with exact locations. :func:`read_statements`
turns a Markdown (or reStructuredText) file into :class:`Statement` objects without any LLM:

* each sentence of prose and each list item;
* each table row, with the table's column headers as context (so a ``Default`` column is known
  to hold default values);
* each line inside a fenced code block, tagged with the block's language (shell commands, TOML,
  YAML), since commands, flags and config keys in examples drift too.

Every statement keeps its 1-based line, the headings above it and its code spans (the text in
backticks), which is what the reference and value checks work from.

Site-generator syntax is not prose and is set aside first (line numbers are kept): front matter,
Liquid and Hugo tags on lines of their own (their ``highlight`` blocks become code blocks), MDX
``import``/``export`` lines and component tags, admonition markers (``:::note``), and include
directives (``{* ../docs_src/app.py *}``, ``--8<-- "file"``).

Lines can be excluded from checks with ``<!-- glowfin-ignore -->`` (that line, or the next one
when the marker stands alone) or a ``<!-- glowfin-ignore-start -->`` ...
``<!-- glowfin-ignore-end -->`` block; ``<!-- glowfin-ignore-file -->`` skips the whole file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from glowfin.utils.files import repo_file
from glowfin.utils.lines import split_lines

_FENCE_RE = re.compile(r"^\s{0,3}(```+|~~~+)\s*([\w+-]*)")
_ATX_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_CODE_SPAN_RE = re.compile(r"``(.+?)``|`([^`\n]+)`")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z`(\"])")
# The markers that keep lines out of the checks: an HTML comment (Markdown) or a comment line
# (reStructuredText). The marker's text in inline code or a code block, as docs about the
# markers write it, is not a marker.
_MARKER_RE = re.compile(
    r"<!--\s*glowfin-ignore(-file|-start|-end)?\s*-->"
    r"|^\s*\.\.\s+glowfin-ignore(-file|-start|-end)?\s*$"
)
_INLINE_CODE_RE = re.compile(r"(`+)(?:(?!\1).)+?\1")
_PARENT_CHARS = 200
# A sentence that leans on the one before it ("It is set to 1000 by default.", "Combined with
# the default ..., this means ...") means little alone; it carries that sentence with it.
_LEANS_RE = re.compile(
    r"^(?:it|its|this|that|these|those|they|their|them|such|so|thus|hence|therefore|"
    r"otherwise|both|combined with|together with|in (?:that|this|which|either) case|"
    r"as a result|in turn|the same)\b",
    re.IGNORECASE,
)
_LEAD_CHARS = 400
_GENERATED_MARK_RE = re.compile(
    r"<!--\s*(begin|start|end|stop)\b[^>]*\b(?:auto-?)?generated\b|"
    r"<!--\s*(?:auto-?)?generated\b[^>]*\b(begin|start|end|stop)\b",
    re.IGNORECASE,
)
# Fenced blocks that draw rather than state (diagrams, ASCII art, sample output).
_DIAGRAM_BLOCKS = frozenset({"mermaid", "text", "plain", "plaintext", "ascii", "dot", "output"})
# Notes about history, not the present: ".. versionchanged:: 2.0" (reStructuredText) and
# "```{deprecated} 1.4" (MyST), with everything indented under them.
_VERSION_NOTE_RE = re.compile(
    r"^(?P<indent>\s*)\.\.\s+(?:versionadded|versionchanged|versionremoved|deprecated)::"
)
_VERSION_FENCE_RE = re.compile(
    r"^\s{0,3}(```+|~~~+|:::+)\s*\{(?:versionadded|versionchanged|versionremoved|deprecated)\}"
)
_RST_CODE_RE = re.compile(
    r"^(?P<indent>\s*)\.\.\s+(?:code-block|code|sourcecode|highlight)::\s*(?P<lang>[\w+-]*)"
)
_SKIP_LINE_RE = re.compile(r"^\s*(!\[|\[[^\]]+\]:\s|<img\b|<p\b|</p>|<div\b|</div>|<br|<a\b)")


_FRONT_MATTER = ("---", "+++")
_TEMPLATE_HIGHLIGHT_RE = re.compile(
    r"^\s*(?:\{%-?\s*highlight\s+(?P<liquid>[\w+-]+)[^%]*-?%\}|"
    r"\{\{<\s*highlight\s+(?P<hugo>[\w+-]+)[^>]*>\}\})\s*$"
)
_TEMPLATE_END_RE = re.compile(
    r"^\s*(?:\{%-?\s*endhighlight\s*-?%\}|\{\{<\s*/highlight\s*>\}\})\s*$"
)
# A line that is nothing but template syntax, a component tag, an admonition marker or an include.
_MARKUP_LINE_RE = re.compile(
    r"^\s*(?:"
    r"(?:\{%.*?%\}|\{\{[<%].*?[%>]\}\}|\{\{.*?\}\}|\{#.*?#\})+"  # Liquid, Hugo, Jinja
    r"|\{\*.*\*\}"  # FastAPI's code includes
    r"|-{1,2}8<-{1,2}.*"  # pymdownx snippets
    r"|</?[A-Z][\w.]*(?:\s[^<>]*)?/?>"  # MDX / JSX components (HTML tags are lower case)
    r"|!!!\s+\w+.*|\?\?\?\+?\s+\w+.*"  # MkDocs admonitions
    r")\s*$"
)
_MDX_ESM_RE = re.compile(r"^(?:import|export)\s")
# Docusaurus and VitePress admonitions open with ":::note" and close with ":::"; MyST's
# ":::{note}" blocks are read by the parser itself, so their closing ":::" is kept.
_ADMONITION_OPEN_RE = re.compile(r"^\s*(:::+)\s*[A-Za-z][\w-]*(?:\s.*)?$")
_ADMONITION_CLOSE_RE = re.compile(r"^\s*(:::+)\s*$")


def _set_aside_markup(doc_file: str, lines: list[str]) -> list[str]:
    """``lines`` with site-generator syntax blanked out (see the module docstring)."""
    out = list(lines)
    if out and out[0].strip() in _FRONT_MATTER:
        marker = out[0].strip()
        end = next((i for i in range(1, min(len(out), 200)) if out[i].strip() == marker), None)
        if end is not None:
            for i in range(end + 1):
                out[i] = ""
    mdx = doc_file.endswith(".mdx")
    fence: str | None = None
    admonitions = 0
    for i, line in enumerate(out):
        match = _FENCE_RE.match(line)
        if fence is not None:
            if match and match.group(1).startswith(fence[0]) and not match.group(2):
                fence = None
            continue
        if match:
            fence = match.group(1)
            continue
        highlight = _TEMPLATE_HIGHLIGHT_RE.match(line)
        if highlight:
            out[i] = "```" + (highlight.group("liquid") or highlight.group("hugo") or "")
            fence = "```"
            for j in range(i + 1, len(out)):
                if _TEMPLATE_END_RE.match(out[j]):
                    out[j] = "```"
                    break
            continue
        if _ADMONITION_OPEN_RE.match(line):
            admonitions += 1
            out[i] = ""
        elif admonitions and _ADMONITION_CLOSE_RE.match(line):
            admonitions -= 1
            out[i] = ""
        elif _MARKUP_LINE_RE.match(line):
            out[i] = ""
        elif mdx and _MDX_ESM_RE.match(line):
            out[i] = ""
    return out


@dataclass(frozen=True)
class Statement:
    """One checkable unit of documentation."""

    doc_file: str
    line: int  # 1-based line where the statement starts
    text: str
    context: str = ""  # headings above it (and table columns for a table row)
    code_spans: tuple[str, ...] = ()
    block: str | None = None  # language of the fenced block it came from ("" if unnamed)
    columns: tuple[str, ...] = field(default=(), compare=False)  # table cells, for table rows
    # The list item a nested item belongs to: "high: >= 0.75" means little without the
    # "Returns {score, verdict}" above it.
    parent: str = field(default="", compare=False)
    # The sentences before it in its paragraph, when it leans on them ("It is set to 1000 by
    # default." after the sentence naming the option).
    lead: str = field(default="", compare=False)
    # The whole paragraph, when it has other sentences: a later one may limit this one ("With
    # this feature enabled, ... instead"). Shared by the paragraph's sentences.
    paragraph: str = field(default="", compare=False, repr=False)

    @property
    def in_code_block(self) -> bool:
        return self.block is not None


_TITLED_RE = re.compile(r"^(?:[^<>]*\S)\s+<([^<>\s]+)>$")


def span_target(span: str) -> str:
    """What a code span refers to: the target of a Sphinx reference written with a title
    (``Response.raise_for_status() <requests.Response.raise_for_status>``), else the span."""
    titled = _TITLED_RE.match(span.strip())
    return titled.group(1) if titled else span


def code_spans(text: str) -> tuple[str, ...]:
    return tuple((m.group(1) or m.group(2)).strip() for m in _CODE_SPAN_RE.finditer(text))


def ignore_markers(line: str) -> set[str]:
    """The ignore markers on a line outside inline code: ``""`` (this line, or the next one when
    the marker stands alone), ``"-file"``, ``"-start"`` and ``"-end"``."""
    return {
        m.group(1) or m.group(2) or "" for m in _MARKER_RE.finditer(_INLINE_CODE_RE.sub("", line))
    }


def marker_stands_alone(line: str) -> bool:
    """Whether the line holds nothing but ignore markers (so they cover the next line)."""
    return not _MARKER_RE.sub("", line).strip()


def ignores_whole_file(text: str) -> bool:
    """Whether the file carries a ``glowfin-ignore-file`` marker outside code."""
    fence: str | None = None
    for line in split_lines(text):
        match = _FENCE_RE.match(line)
        if fence is not None:
            if match and match.group(1).startswith(fence[0]) and not match.group(2):
                fence = None
            continue
        if match:
            fence = match.group(1)
        elif "-file" in ignore_markers(line):
            return True
    return False


def read_statements(doc_file: str, text: str) -> list[Statement]:
    """Split one documentation file into statements (see the module docstring)."""
    if ignores_whole_file(text):
        return []
    lines = _set_aside_markup(doc_file, split_lines(text))
    statements: list[Statement] = []
    headings: list[tuple[int, str]] = []
    fence: str | None = None
    fence_lang = ""
    ignoring_block = False
    ignoring_diagram = False
    ignore_next = False
    paragraph: list[tuple[int, str]] = []
    table_header: tuple[str, ...] = ()
    items: list[tuple[int, str]] = []  # the open list items: (indent, first line)
    parent = ""

    def context() -> str:
        return " > ".join(title for _, title in headings)

    def flush() -> None:
        nonlocal paragraph
        if paragraph:
            statements.extend(_sentences(doc_file, paragraph, context(), parent))
        paragraph = []

    rst_titles, rst_rules = _rst_headings(lines) if doc_file.endswith(".rst") else ({}, set())
    generated = False
    note_indent: int | None = None  # inside a version note indented deeper than this
    note_fence = ""
    rst = doc_file.endswith(".rst")
    code_indent: int | None = None  # inside an RST code block indented deeper than this
    code_lang = ""
    code_started = False
    for number, line in enumerate(lines, start=1):
        if code_indent is not None:
            indent = len(line) - len(line.lstrip())
            if not line.strip():
                continue
            if indent > code_indent:
                if not code_started and line.strip().startswith(":"):
                    continue  # directive options such as ":linenos:"
                code_started = True
                if not ignoring_block:
                    statements.append(
                        Statement(
                            doc_file,
                            number,
                            line.strip(),
                            context(),
                            code_spans(line),
                            block=code_lang,
                        )
                    )
                continue
            code_indent = None
        if note_fence:
            if line.strip().startswith(note_fence):
                note_fence = ""
            continue
        if note_indent is not None:
            if not line.strip() or len(line) - len(line.lstrip()) > note_indent:
                continue
            note_indent = None
        version_note = _VERSION_NOTE_RE.match(line)
        if version_note:
            flush()
            note_indent = len(version_note.group("indent"))
            continue
        if rst:
            directive = _RST_CODE_RE.match(line)
            if directive:
                flush()
                code_indent, code_lang, code_started = (
                    len(directive.group("indent")),
                    directive.group("lang").lower(),
                    False,
                )
                continue
            if line.rstrip().endswith("::") and not line.lstrip().startswith(".."):
                # "Run this::" starts a literal block; the sentence keeps one colon.
                paragraph.append((number, line.strip()[:-1]))
                flush()
                code_indent, code_lang, code_started = len(line) - len(line.lstrip()), "", False
                continue
        version_fence = _VERSION_FENCE_RE.match(line)
        if version_fence and fence is None:
            flush()
            note_fence = version_fence.group(1)
            continue
        marker = _GENERATED_MARK_RE.search(line)
        if marker:
            # <!-- BEGIN GENERATED ... --> ... <!-- END GENERATED ... -->: written by a tool,
            # fixed by running it again rather than by editing the docs.
            flush()
            word = (marker.group(1) or marker.group(2) or "").lower()
            generated = word in {"begin", "start"}
            continue
        if generated:
            continue
        markers = ignore_markers(line) if fence is None else set()
        if "-start" in markers or "-end" in markers:
            # A start and an end on the same line skip just that line.
            flush()
            ignoring_block = "-start" in markers and "-end" not in markers
            continue
        fence_match = _FENCE_RE.match(line)
        if fence is not None:
            if (
                fence_match
                and fence_match.group(1).startswith(fence[0])
                and not fence_match.group(2)
            ):
                fence = None
                ignoring_diagram = False
                continue
            if line.strip() and not ignoring_block and not ignoring_diagram:
                statements.append(
                    Statement(
                        doc_file,
                        number,
                        line.strip(),
                        context(),
                        code_spans(line),
                        block=fence_lang,
                    )
                )
            continue
        if fence_match:
            flush()
            fence, fence_lang = fence_match.group(1), fence_match.group(2).lower()
            if fence_lang in _DIAGRAM_BLOCKS:
                ignoring_diagram = True
            continue
        if ignoring_block:
            continue
        if "" in markers:
            if marker_stands_alone(line):
                ignore_next = True  # the marker stands alone: it covers the next line
            flush()
            continue
        if ignore_next and line.strip():
            ignore_next = False
            flush()
            continue
        if number in rst_rules:
            continue
        if number in rst_titles:
            flush()
            level, title = rst_titles[number]
            headings = [h for h in headings if h[0] < level] + [(level, _plain(title))]
            table_header, items, parent = (), [], ""
            continue
        heading = _ATX_RE.match(line)
        if heading:
            flush()
            level = len(heading.group(1))
            headings = [h for h in headings if h[0] < level] + [(level, _plain(heading.group(2)))]
            table_header, items, parent = (), [], ""
            continue
        stripped = line.strip()
        if stripped.startswith("|"):
            flush()
            cells = tuple(c.strip() for c in stripped.strip("|").split("|"))
            if _TABLE_SEPARATOR_RE.match(stripped):
                continue
            if not table_header:
                table_header = tuple(_plain(c) for c in cells)
                continue
            where = context()
            columns = f"columns: {', '.join(table_header)}"
            statements.append(
                Statement(
                    doc_file,
                    number,
                    stripped,
                    f"{where} | {columns}" if where else columns,
                    code_spans(stripped),
                    columns=cells,
                )
            )
            continue
        table_header = () if not stripped.startswith("|") else table_header
        if not stripped or _SKIP_LINE_RE.match(stripped) or stripped.startswith("<!--"):
            flush()
            continue
        indent = len(line) - len(line.lstrip())
        if _LIST_RE.match(line):
            flush()
            while items and items[-1][0] >= indent:
                items.pop()
            parent = items[-1][1][:_PARENT_CHARS] if items else ""
            item = _LIST_RE.sub("", line).strip()
            items.append((indent, item))
            paragraph = [(number, item)]
            continue
        if not paragraph:  # a paragraph starts: inside the last list item only if indented
            if indent and items:
                parent = items[-1][1][:_PARENT_CHARS]
            else:
                items, parent = [], ""
        paragraph.append((number, stripped))
    flush()
    return [s for s in statements if s.text.strip(" -*|")]


_RST_RULE_RE = re.compile(r"^([=\-~^*+#\"'`:.])\1{2,}\s*$")


def _rst_headings(lines: list[str]) -> tuple[dict[int, tuple[int, str]], set[int]]:
    """reStructuredText section titles (a line underlined, optionally overlined, with
    ``=====``): ``{line: (level, title)}`` and the rule lines to skip. Levels follow the order
    in which each underline style first appears, as in Sphinx."""
    styles: list[tuple[str, bool]] = []
    titles: dict[int, tuple[int, str]] = {}
    rules: set[int] = set()
    for i in range(len(lines) - 1):
        title, under = lines[i].strip(), lines[i + 1]
        rule = _RST_RULE_RE.match(under)
        if not rule or not title or _RST_RULE_RE.match(lines[i]) or lines[i].startswith(" "):
            continue
        if len(under.strip()) < len(title):
            continue
        over = i > 0 and lines[i - 1].strip() == under.strip()
        style = (rule.group(1), over)
        if style not in styles:
            styles.append(style)
        titles[i + 1] = (styles.index(style) + 1, title)
        rules.add(i + 2)
        if over:
            rules.add(i)
    return titles, rules


def _sentences(
    doc_file: str, paragraph: list[tuple[int, str]], where: str, parent: str = ""
) -> list[Statement]:
    """Split a paragraph into sentences, each starting on the line it begins on."""
    text = ""
    starts: list[tuple[int, int]] = []  # (character offset, line number)
    for number, line in paragraph:
        starts.append((len(text), number))
        if line.endswith("\\") and not line.endswith("\\\\"):
            line = line[:-1]  # a Markdown hard line break, not part of the sentence
        text += line + " "
    out: list[Statement] = []
    offset = 0
    pieces = _SENTENCE_END_RE.split(text.strip())
    whole = text.strip() if len(pieces) > 1 else ""
    for piece in pieces:
        sentence = piece.strip()
        if not sentence:
            continue
        begin = text.find(sentence, offset)
        first = next((n for off, n in reversed(starts) if off <= begin), paragraph[0][0])
        lead = ""
        if out and _LEANS_RE.match(sentence):
            before = out[-1]
            # The sentence before, with what that one leans on, up to _LEAD_CHARS.
            lead = f"{before.lead} {before.text}".strip() if before.lead else before.text
            if len(lead) > _LEAD_CHARS:
                lead = before.text
        out.append(
            Statement(
                doc_file,
                first,
                sentence,
                where,
                code_spans(piece),
                parent=parent,
                lead=lead,
                paragraph=whole,
            )
        )
        offset = begin + len(sentence)
    return out


def _plain(text: str) -> str:
    return re.sub(r"[`*_]", "", text).strip()


def read_doc_files(root: Path, paths: list[str]) -> dict[str, str]:
    """Read the given documentation files (repo-relative) as text."""
    return {p: repo_file(root, p).read_text(encoding="utf-8", errors="replace") for p in paths}
