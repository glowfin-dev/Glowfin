"""Compare a pull request description with its committed diff, without a model or index."""

from __future__ import annotations

import builtins
import keyword
import re
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from glowfin.drift.changes import ChangedFile, ChangeError, merge_base, pr_changes
from glowfin.drift.docset import is_doc_path
from glowfin.drift.history import History
from glowfin.drift.mentions import Mention, mentions
from glowfin.drift.project import Project
from glowfin.drift.statements import read_statements
from glowfin.ingestion.parser import TreeSitterParser
from glowfin.ingestion.walker import detect_language
from glowfin.retrieval.router import is_test_path

WarningKind = Literal["missing", "untouched", "no_tests", "no_docs"]


@dataclass(frozen=True)
class PRWarning:
    kind: WarningKind
    subject: str
    statement: str


@dataclass(frozen=True)
class PRReport:
    warnings: tuple[PRWarning, ...]
    unmentioned_files: tuple[str, ...]


_CLAIM = re.compile(
    r"\b(?:add(?:s|ed|ing)?|updat(?:e[sd]?|ing)|chang(?:e[sd]?|ing)|"
    r"writ(?:e[sn]?|ing)|wrote|improv(?:e[sd]?|ing))\s+"
    r"(?:(?:the|a|an|new|more|additional|unit|integration|regression|end-to-end|"
    r"e2e|automated|existing|API|user|project)\s+)*"
    r"(?P<target>test suite|tests|test(?!\s+(?:runner|framework|tool|command|environment)\b)|"
    r"docs?|documentation|README(?:\.md)?)\b",
    re.I,
)
_NEGATED = re.compile(
    r"\b(?:no|not|never|without|\w+n't|will|should|could|plan to|need to)\b", re.I
)
_REMOVAL = re.compile(
    r"\b(?:remov(?:e[sd]?|ing)|delet(?:e[sd]?|ing)|drop(?:s|ped)?|renam(?:e[sd]?|ing)|"
    r"merg(?:e[sd]?|ing)|replac(?:e[sd]?|ing))\b",
    re.I,
)
_DOC_CLAIM = re.compile(
    r"\b(?:document(?:s|ed|ing)?|docs?|documentation|readme|guide|faq|changelog)\b",
    re.I,
)
_PYTHON_BUILTINS = frozenset(dir(builtins)) | frozenset(keyword.kwlist)
_STDLIB_MODULES = sys.stdlib_module_names
_DEV_TOOLS_AND_BRANCHES = frozenset(
    {
        "main",
        "master",
        "develop",
        "stable",
        "HEAD",
        "ruff",
        "mypy",
        "grep",
        "pytest",
        "tox",
        "flake8",
        "black",
        "isort",
        "clippy",
        "cargo",
        "npm",
        "pnpm",
        "yarn",
        "uv",
        "pip",
        "git",
        "changelog",
    }
)
_COMMIT_SHA = re.compile(r"(?=.*\d)(?=.*[a-f])[0-9a-f]{7,40}")
_CHANGE_VERB = re.compile(
    r"\b(?:add(?:s|ed|ing)?|updat(?:e[sd]?|ing)|chang(?:e[sd]?|ing)|fix(?:e[sd]|ing)?|"
    r"remov(?:e[sd]?|ing)|delet(?:e[sd]?|ing)|drop(?:s|ped|ping)?|renam(?:e[sd]?|ing)|"
    r"merg(?:e[sd]?|ing)|replac(?:e[sd]?|ing)|refactor(?:s|ed|ing)?|simplif(?:y|ies|ied|ying)|"
    r"mov(?:e[sd]?|ing)|introduc(?:e[sd]?|ing)|implement(?:s|ed|ing)?|document(?:s|ed|ing)?|"
    r"extract(?:s|ed|ing)?|inlin(?:e[sd]?|ing)|rework(?:s|ed|ing)?|rewrit(?:e[sn]?|ing)|wrote|"
    r"revert(?:s|ed|ing)?|bump(?:s|ed|ing)?|convert(?:s|ed|ing)?|"
    r"migrat(?:e[sd]?|ing)|adjust(?:s|ed|ing)?|align(?:s|ed|ing)?|correct(?:s|ed|ing)?|"
    r"extend(?:s|ed|ing)?|improv(?:e[sd]?|ing)|optimi[sz](?:e[sd]?|ing)|"
    r"restor(?:e[sd]?|ing)|split(?:s|ting)?|switch(?:e[sd]|ing)?|wrap(?:s|ped|ping)?|"
    r"writ(?:e[sn]?|ing)|clean(?:s|ed|ing)?\s+up|enabl(?:e[sd]?|ing)|disabl(?:e[sd]?|ing)|"
    r"expos(?:e[sd]?|ing)|prevent(?:s|ed|ing)?)\b",
    re.I,
)
_QUOTED_HTML_BLOCK = re.compile(r"<(details|blockquote)\b[^>]*>.*?(?:</\1>|$)", re.I | re.S)
_EXTERNAL_PR_REF = re.compile(r"\bin\s+https?://github\.com/[\w.-]+/[\w.-]+/pull/\d+", re.I)
_UNCHANGED_CLAIM = re.compile(
    r"\b(?:still\s+(?:both\s+)?exists?|remains?\s+unchanged|is\s+unchanged|are\s+unchanged)\b",
    re.I,
)
_EXAMPLE_PREFIX = re.compile(r"\b(?:for\s+example|such\s+as)\b", re.I)
_PREVIOUS_CODE = re.compile(
    r"^\s*(?:the\s+)?(?:previous|old)\s+(?:code|behavior|behaviour|implementation)\b", re.I
)
_HYPOTHETICAL = re.compile(r"^\s*(?:if\s+you\b|therefore,?\s+.*?\bwould\s+only\b)", re.I)
_WORD_TOKEN_RE = re.compile(r"[A-Za-z_][\w]*")


def _claims(text: str) -> set[str]:
    """Only explicit changes count. Running tests or planning to add them isn't a change."""
    claims: set[str] = set()
    text = text.replace("`", "")
    if re.match(r"^\s*(?:[-*+]\s*)?\[ \]", text):
        return claims
    for match in _CLAIM.finditer(text):
        if not _NEGATED.search(text[: match.start()]):
            claims.add("tests" if match["target"].lower().startswith("test") else "docs")
    return claims


def _unmentioned(changes: list[ChangedFile], text: str, files: set[str]) -> tuple[str, ...]:
    """A rename is one change. Either path can identify it, but a shared basename can't."""
    counts = Counter(PurePosixPath(path).name for path in files)
    missing = []
    for change in changes:
        paths = [p for p in (change.new_path, change.old_path) if p]
        for path in paths:
            name = PurePosixPath(path).name
            # A bare root filename is ambiguous too, unless prefixed with ./.
            target = path if counts[name] > 1 else name
            if target == name and counts[name] > 1:
                target = f"./{path}"
            if re.search(rf"(?<![\w./-])(?:\./)?{re.escape(target)}(?![\w./-])", text):
                break
        else:
            missing.append(paths[0])
    return tuple(sorted(missing))


def _names_at(
    history: History, rev: str, ranges: dict[str, tuple[range, ...]], wanted: set[str]
) -> tuple[set[str], set[str]]:
    """Find names in the committed tree and those touched on this side of the diff."""
    present: set[str] = set()
    touched: set[str] = set()
    if not wanted:
        return present, touched

    files: dict[str, list[str]] = {}
    for path, sha in history.tree(rev).items():
        if (
            sha
            and (rev == "HEAD" or path in ranges)
            and (
                detect_language(path, include_docs=False)
                or path in ranges
                and path.endswith(".toml")
            )
        ):
            files.setdefault(sha, []).append(path)

    parser = TreeSitterParser()
    needles = tuple(name.rsplit(".", 1)[-1].encode() for name in wanted)
    for sha, data in history.iter_blobs(files):
        if b"\0" in data or not any(needle in data for needle in needles):
            continue
        for path in files[sha]:
            language = detect_language(path, include_docs=False)
            if language is None:
                # A dependency constraint or setting can be the subject of a PR.
                # Require the exact token on a changed line of the manifest.
                lines = data.decode("utf-8", "replace").split("\n")
                for span in ranges[path]:
                    for line in lines[max(span.start - 1, 0) : max(span.stop - 1, 0)]:
                        matches = wanted.intersection(re.findall(r"[\w.-]+", line.strip()))
                        present.update(matches)
                        touched.update(matches)
                continue
            parsed = parser.parse_file(path, data.decode("utf-8", "replace"), language)
            spans = ranges.get(path, ())
            for definition in parsed.walk():
                matches = wanted.intersection((definition.name, definition.qualified_name))
                present.update(matches)
                if matches and any(
                    lines.start <= definition.end_line and definition.start_line < lines.stop
                    for lines in spans
                    if lines
                ):
                    touched.update(matches)
            sites = [(ref.line, ref.name) for ref in parsed.references]
            sites.extend(
                (ref.line, f"{ref.qualifier}.{ref.name}")
                for ref in parsed.references
                if ref.qualifier
            )
            for lineno, name in sites + parsed.module_names:
                if name in wanted:
                    present.add(name)
                    if any(lineno in lines for lines in spans):
                        touched.add(name)
    return present, touched


def _removed(mention: Mention) -> bool:
    before = mention.statement.text.partition(mention.shown)[0]
    return bool(_REMOVAL.search(before))


def _tokens_on_changed_lines(
    history: History,
    rev: str,
    ranges: dict[str, tuple[range, ...]],
    wanted: set[str],
    predicate: Callable[[str], bool],
) -> set[str]:
    """Return names from ``wanted`` that appear on changed lines of matching files at ``rev``."""
    found: set[str] = set()
    if not wanted or not ranges:
        return found

    files: dict[str, list[str]] = {}
    for path, sha in history.tree(rev).items():
        if sha and path in ranges and predicate(path):
            files.setdefault(sha, []).append(path)
    if not files:
        return found

    needles = tuple({name.rsplit(".", 1)[-1].encode() for name in wanted})
    dotted = {
        name: re.compile(rf"(?<![\w.]){re.escape(name)}(?![\w])") for name in wanted if "." in name
    }
    for sha, data in history.iter_blobs(files):
        if b"\0" in data or not any(needle in data for needle in needles):
            continue
        lines = data.decode("utf-8", "replace").split("\n")
        for path in files[sha]:
            for span in ranges[path]:
                for line in lines[max(span.start - 1, 0) : max(span.stop - 1, 0)]:
                    words = set(_WORD_TOKEN_RE.findall(line))
                    for name in wanted:
                        if name in dotted:
                            if dotted[name].search(line):
                                found.add(name)
                        elif name in words:
                            found.add(name)
    return found


def _is_non_claim_mention(mention: Mention) -> bool:
    """Exclude backticked names that are not claims of a repository change."""
    text = mention.statement.text
    shown = mention.shown
    if re.match(r"^(?:[-*+]\s*)?\[[ xX]\]\s*(?:run|execute)\b", text, re.I):
        return True
    if re.search(rf"\b(?:PR|pull request)\s+targets?\s+`{re.escape(shown)}`", text, re.I):
        return True
    if _COMMIT_SHA.fullmatch(mention.lookup):
        return True
    if "." not in mention.lookup and mention.lookup in _PYTHON_BUILTINS:
        return True
    if mention.lookup in _DEV_TOOLS_AND_BRANCHES:
        return True
    if mention.lookup.split(".", 1)[0] in _STDLIB_MODULES:
        return True
    if re.search(
        rf"`{re.escape(shown)}`\s+(?:headers?|director(?:y|ies)|categor(?:y|ies))\b", text, re.I
    ):
        return True
    if _EXTERNAL_PR_REF.search(text):
        return True
    if _UNCHANGED_CLAIM.search(text) or _PREVIOUS_CODE.search(text) or _HYPOTHETICAL.search(text):
        return True
    if not _CHANGE_VERB.search(text):
        return True
    before = text.partition(f"`{shown}`")[0]
    return bool(_EXAMPLE_PREFIX.search(before))


def check_pr(root: str | Path, base: str, description: str) -> PRReport:
    """Check explicit claims against the common ancestor of base and HEAD, then HEAD."""
    changes = pr_changes(root, base)
    history = History(root)
    head = history.tree("HEAD")
    if not head and changes and any(change.new_path for change in changes):
        raise ChangeError("Could not read the files at HEAD.")
    paths = {p for change in changes for p in (change.old_path, change.new_path) if p}
    files = set(head) | paths
    has_tests = any(is_test_path(path) and not is_doc_path(path) for path in paths)
    has_docs = any(is_doc_path(path) for path in paths)

    project = Project()
    visible = re.sub(r"<!--.*?(?:-->|$)", " ", description, flags=re.S)
    visible = _QUOTED_HTML_BLOCK.sub(" ", visible)
    statements = [s for s in read_statements("pr.md", visible) if not s.in_code_block]
    names = [
        m
        for s in statements
        for m in mentions(s, project, for_pr=True)
        if m.kind == "identifier" and not _is_non_claim_mention(m)
    ]
    wanted = {m.lookup for m in names}
    old = {c.old_path: tuple(h[0] for h in c.hunks) for c in changes if c.old_path}
    new = {c.new_path: tuple(h[1] for h in c.hunks) for c in changes if c.new_path}
    base_sha = merge_base(root, base) if old and wanted else ""
    present, touched = _names_at(history, "HEAD", new, wanted)
    removed: set[str] = set()
    if old and wanted:
        _, removed = _names_at(history, base_sha, old, wanted)

    docs_only = bool(paths) and all(is_doc_path(path) for path in paths)
    doc_mentions = {m for m in names if docs_only or _DOC_CLAIM.search(m.statement.text)}
    doc_touched = _tokens_on_changed_lines(
        history, "HEAD", new, {m.lookup for m in doc_mentions}, is_doc_path
    )

    def _is_code_path(path: str) -> bool:
        return bool(detect_language(path, include_docs=False))

    code_line_touched = _tokens_on_changed_lines(history, "HEAD", new, wanted, _is_code_path)
    old_line_touched: set[str] = set()
    if old and wanted:
        old_line_touched = _tokens_on_changed_lines(history, base_sha, old, wanted, _is_code_path)

    warnings: list[PRWarning] = []
    for mention in names:
        name = mention.lookup
        if mention in doc_mentions and name in doc_touched:
            continue
        if name in code_line_touched:
            continue
        if name in old_line_touched and _removed(mention):
            continue
        if name not in present:
            if name not in removed or not _removed(mention):
                warnings.append(PRWarning("missing", mention.shown, mention.statement.text))
        elif name not in touched and name not in removed:
            warnings.append(PRWarning("untouched", mention.shown, mention.statement.text))
    for statement in statements:
        claims = _claims(statement.text)
        if "tests" in claims and not has_tests:
            warnings.append(PRWarning("no_tests", "tests", statement.text))
        if "docs" in claims and not has_docs:
            warnings.append(PRWarning("no_docs", "docs", statement.text))

    return PRReport(tuple(dict.fromkeys(warnings)), _unmentioned(changes, description, files))
