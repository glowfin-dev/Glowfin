"""Fixes for drift findings, where the fix is certain: exact edits to documentation lines.

A finding gets a fix only when the edit is unambiguous and checked against the code as it is:

* **a renamed name** (``reference`` findings with a suggestion): the suggestion comes from the
  commit that renamed it, and the new name must still be in the code now (a name renamed twice
  isn't fixed to its middle spelling). The old name is replaced where the docs write it as code:
  inside backticks in prose, anywhere on a line of an example block;
* **a moved file**: git's rename record gives the new path, which must exist now;
* **a broken link** to a moved file or a renamed heading: the link target is rewritten to the
  file's new place (which must exist now) or to the new heading's anchor;
* **a changed default** (``value`` findings): the documented value is replaced with the code's,
  but only when it appears once in the statement (in a table, once in the *Default* cell) and
  both values have the same form (two numbers, two booleans, two durations, two words), so a
  ``30s`` is never rewritten to a bare ``60`` whose unit the docs don't say.

Each fix is a list of :class:`LineEdit` (``line``, ``before``, ``after``) over the file as it
was read; :func:`apply_fixes` re-checks every ``before`` line, so a file edited since the run
is left alone rather than corrupted.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

from glowfin.drift.findings import DriftFinding, at_least
from glowfin.drift.statements import Statement, read_statements
from glowfin.utils.files import repo_file
from glowfin.utils.lines import split_lines
from glowfin.utils.logger import get_logger

logger = get_logger("drift.fixes")

_SPAN_RE = re.compile(r"(`+)(.+?)\1")
_NUMBER_RE = re.compile(r"^-?\d[\d_]*(?:\.\d+)?$")
_DURATION_RE = re.compile(r"^\d+(?:\.\d+)?\s*(?:ns|us|µs|ms|s|m|h|d|sec|secs|min|mins)$", re.I)
_WORD_RE = re.compile(r"^[A-Za-z][\w.-]*$")
_BOOLS = {"true", "false", "yes", "no", "on", "off"}


@dataclass(frozen=True)
class LineEdit:
    line: int  # 1-based
    before: str
    after: str


def _form(value: str) -> str | None:
    v = value.strip()
    if v.lower() in _BOOLS:
        return "bool"
    if _NUMBER_RE.match(v):
        return "number"
    if _DURATION_RE.match(v):
        return "duration"
    if _WORD_RE.match(v):
        return "word"
    return None


def _bounded(name: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w./-])" + re.escape(name) + r"(?![\w-]|/\w)")


def _replace_in_code(line: str, pattern: re.Pattern[str], new: str, whole_line: bool) -> str:
    if whole_line:
        return pattern.sub(new, line)
    return _SPAN_RE.sub(lambda m: m.group(1) + pattern.sub(new, m.group(2)) + m.group(1), line)


def _span(lines: list[str], statement: Statement) -> range:
    """The lines a statement covers: from its first line to the end of its sentence."""
    start = statement.line - 1
    if statement.in_code_block or statement.columns:
        return range(start, start + 1)
    tail = re.sub(r"\s+", " ", statement.text.strip())[-24:]
    seen = ""
    end = start
    for i in range(start, min(len(lines), start + 30)):
        if i > start and not lines[i].strip():
            break
        end = i
        seen = re.sub(r"\s+", " ", f"{seen} {lines[i].strip()}")
        if tail in seen:
            break
    return range(start, end + 1)


def _new_name(subject: str, suggestion: str) -> str:
    """``tool serv`` + ``serve`` -> ``tool serve``; otherwise the suggestion as written."""
    if " " in subject and " " not in suggestion:
        return subject.rsplit(" ", 1)[0] + " " + suggestion
    return suggestion


def _lookup(name: str) -> str:
    """The word to look for in the code: ``pkg.new()`` -> ``new``, ``--dry-run`` -> ``dry-run``."""
    word = name.split()[-1].removesuffix("()")
    word = re.split(r"\.|::|#", word)[-1] or word
    return word.lstrip("-$")


def _reference_fix(
    finding: DriftFinding,
    lines: list[str],
    statement: Statement,
    exists: Callable[[str, bool], bool],
) -> list[LineEdit]:
    subject, suggestion = finding.subject or "", finding.suggestion or ""
    if not subject or not suggestion or subject == suggestion:
        return []
    is_path = (finding.evidence or {}).get("mention") == "path"
    new = _new_name(subject, suggestion)
    if not exists(suggestion.strip("./") if is_path else _lookup(new), is_path):
        return []
    pattern = _bounded(subject)
    edits = []
    for i in _span(lines, statement):
        after = _replace_in_code(lines[i], pattern, new, statement.in_code_block)
        if after != lines[i]:
            edits.append(LineEdit(i + 1, lines[i], after))
    return edits


def _link_fix(
    finding: DriftFinding, lines: list[str], exists: Callable[[str, bool], bool]
) -> list[LineEdit]:
    evidence = finding.evidence or {}
    old, new = finding.subject or "", finding.suggestion or ""
    if not old or not new or old == new or not 0 < finding.doc_line <= len(lines):
        return []
    moved = evidence.get("moved_to")
    if evidence.get("mention") == "link" and not (moved and exists(str(moved), True)):
        return []
    # The target where link syntax holds it: "](old)", "]: old", href="old", src='old'.
    pattern = re.compile(
        r"(\]\(\s*<?|^\s{0,3}\[[^\]]+\]:\s*<?|\b(?:href|src)\s*=\s*[\"'])"
        + re.escape(old)
        + r"(?=[>)\s\"']|$)"
    )
    line = lines[finding.doc_line - 1]
    after = pattern.sub(lambda m: m.group(1) + new, line)
    return [LineEdit(finding.doc_line, line, after)] if after != line else []


def _value_fix(finding: DriftFinding, lines: list[str], statement: Statement) -> list[LineEdit]:
    documented = str((finding.evidence or {}).get("documented") or "")
    code = finding.suggestion or ""
    form = _form(documented)
    if not documented or not code or form is None or form != _form(code):
        return []
    if documented == code:
        return []
    pattern = re.compile(r"(?<![\w.-])" + re.escape(documented) + r"(?![\w.-]|\.\w)")
    region = list(_span(lines, statement))
    if statement.columns:
        cell = _default_cell(statement)
        if cell is None:
            return []
        line = lines[region[0]]
        cells = line.split("|")
        hits = [k for k, c in enumerate(cells) if c.strip() == cell.strip()]
        if len(hits) != 1 or len(pattern.findall(cells[hits[0]])) != 1:
            return []
        cells[hits[0]] = pattern.sub(code, cells[hits[0]])
        return [LineEdit(region[0] + 1, line, "|".join(cells))]
    found = [(i, len(pattern.findall(lines[i]))) for i in region]
    if sum(n for _, n in found) != 1:
        return []
    i = next(i for i, n in found if n)
    return [LineEdit(i + 1, lines[i], pattern.sub(code, lines[i]))]


def _default_cell(statement: Statement) -> str | None:
    header = statement.context.rsplit("columns: ", 1)
    if len(header) != 2:
        return None
    names = [h.strip().lower() for h in header[1].split(", ")]
    index = next((k for k, h in enumerate(names) if "default" in h), None)
    if index is None or index >= len(statement.columns):
        return None
    return statement.columns[index]


def attach_fixes(
    findings: Iterable[DriftFinding], root: Path, exists: Callable[[str, bool], bool]
) -> int:
    """Set ``finding.fix`` on the problems (medium confidence or above) a certain edit
    resolves; returns how many.

    ``exists(name, is_path)`` says whether a name (or a repository path) is in the code now."""
    by_doc: dict[str, list[DriftFinding]] = {}
    for f in findings:
        # A "low" finding may well be wrong; a ready-made edit would overstate it.
        if (
            f.status in ("stale", "contradicted")
            and f.kind in ("reference", "value")
            and (at_least(f, "medium"))
        ):
            by_doc.setdefault(f.doc_file, []).append(f)
    count = 0
    for doc, group in by_doc.items():
        try:
            text = repo_file(root, doc).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        lines = split_lines(text)
        statements = {(s.line, s.text): s for s in read_statements(doc, text)}
        for f in group:
            if (f.evidence or {}).get("mention") in ("link", "anchor"):
                edits = _link_fix(f, lines, exists)
                if edits:
                    f.fix = [asdict(e) for e in edits]
                    count += 1
                continue
            statement = statements.get((f.doc_line, f.claim))
            if statement is None:
                continue
            if f.kind == "reference":
                edits = _reference_fix(f, lines, statement, exists)
            else:
                edits = _value_fix(f, lines, statement)
            if edits:
                f.fix = [asdict(e) for e in edits]
                count += 1
    return count


def apply_fixes(
    root: Path, findings: Iterable[DriftFinding], level: str = "high"
) -> dict[str, list[LineEdit]]:
    """Write the fixes of unsuppressed problems at ``level`` confidence or above.

    Returns the edits made, by file. A file whose lines no longer read as they did in the run
    is skipped (with a warning), and edits to one line by two findings are applied in turn."""
    wanted: dict[str, list[LineEdit]] = {}
    for f in findings:
        if f.fix and not f.suppressed and at_least(f, level):
            wanted.setdefault(f.doc_file, []).extend(LineEdit(**e) for e in f.fix)
    done: dict[str, list[LineEdit]] = {}
    for doc, edits in sorted(wanted.items()):
        try:
            path = repo_file(root, doc)
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("Not fixing %s: %s", doc, exc)
            continue
        lines = split_lines(text, keepends=True)
        made: list[LineEdit] = []
        touched: set[int] = set()  # lines an earlier fix in this file already changed
        stale = False
        for edit in sorted(edits, key=lambda e: e.line):
            index = edit.line - 1
            if index >= len(lines):
                stale = True
                break
            current = lines[index].rstrip("\r\n")
            ending = lines[index][len(current) :]
            if current == edit.before:
                lines[index] = edit.after + ending
                made.append(edit)
                touched.add(index)
            elif index in touched and current != edit.after:
                # Another fix already changed this line: apply this one's change on top.
                merged = _merge(edit, current)
                if merged is None:
                    stale = True
                    break
                lines[index] = merged + ending
                made.append(LineEdit(edit.line, current, merged))
            elif current != edit.after:
                stale = True  # someone edited the line since the check ran
                break
        if stale:
            logger.warning("Not fixing %s: it changed since the check ran", doc)
            continue
        if made:
            path.write_text("".join(lines), encoding="utf-8")
            done[doc] = made
    return done


def _merge(edit: LineEdit, current: str) -> str | None:
    """Apply ``edit``'s change to a line another edit has already changed, if they don't overlap."""
    prefix = 0
    while prefix < min(len(edit.before), len(edit.after)) and (
        edit.before[prefix] == edit.after[prefix]
    ):
        prefix += 1
    suffix = 0
    while suffix < min(len(edit.before), len(edit.after)) - prefix and (
        edit.before[-1 - suffix] == edit.after[-1 - suffix]
    ):
        suffix += 1
    old = edit.before[prefix : len(edit.before) - suffix]
    new = edit.after[prefix : len(edit.after) - suffix]
    if not old or current.count(old) != 1:
        return None
    return current.replace(old, new, 1)
