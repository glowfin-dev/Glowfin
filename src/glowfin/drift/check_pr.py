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

from tree_sitter import Parser

from glowfin.drift.changes import ChangedFile, ChangeError, merge_base, pr_changes, repo_root
from glowfin.drift.docset import is_doc_path
from glowfin.drift.history import History
from glowfin.drift.mentions import Mention, mentions
from glowfin.drift.project import Project
from glowfin.drift.statements import read_statements
from glowfin.ingestion.parser import TreeSitterParser, load_language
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


_COUNT_MOD = (
    r"(?:one|two|three|four|five|six|seven|eight|nine|ten|several|few|some|multiple|many|"
    r"various|relevant|missing|new|more|additional|unit|integration|regression|end-to-end|"
    r"e2e|automated|existing|API|user|project|\d+)"
)
_TARGET = (
    r"(?P<target>test suite|"
    r"tests?(?!\s+(?:runner|framework|tool|command|environment|dependenc\w*|requirements?)\b)|"
    r"docs?|documentation|README(?:\.md)?)"
)
_CLAIM = re.compile(
    rf"\b(?P<verb>add(?:s|ed|ing)?|updat(?:e[sd]?|ing)|chang(?:e[sd]?|ing)|"
    rf"writ(?:e[sn]?|ing)|wrote|improv(?:e[sd]?|ing))\s+"
    rf"(?:(?:the|a|an|of|{_COUNT_MOD})\s+)*"
    rf"{_TARGET}\b",
    re.I,
)
_SUBORDINATE_CLAUSE = re.compile(
    r"\b(?:while|when|after|before|during|since|although|though)\s+(?:\w+\s+)?$",
    re.I,
)
_TARGET_FIRST_CLAIM = re.compile(
    rf"(?:^|[.!?;]\s+|\b(?:and|also)\s+)"
    rf"(?:(?:the|{_COUNT_MOD})\s+)*"
    rf"{_TARGET}\s+(?:(?:were|was|have\s+been|has\s+been|are|is)\s+)?"
    rf"(?:added|updated|changed|written|improved)\b",
    re.I,
)
_NEGATED = re.compile(
    r"\b(?:no|not|never|without|\w+n['\u2019]t|will|should|could|"
    r"plan to|need to|happy to|can)\b|\btodo\s*:",
    re.I,
)
_NEGATIVE_ANSWER = re.compile(
    r"^\s*(?:\?|:\s*(?:no|n/a|none|nope|not\s+(?:yet|needed|applicable))\b)", re.I
)
_UNTICKED_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\[ \]")
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_REMOVAL = re.compile(
    r"\b(?:remov(?:e[sd]?|ing)|delet(?:e[sd]?|ing)|drop(?:s|ped)?|renam(?:e[sd]?|ing)|"
    r"merg(?:e[sd]?|ing)|replac(?:e[sd]?|ing))\b",
    re.I,
)
_PR_TEST_PATH_RE = re.compile(r"(?:^|/)tests\.py$|(?:^|/)[\w.-]+Tests\.cs$|\.feature$", re.I)
_PR_DOC_PATH_RE = re.compile(r"(?:^|/)docs/|(?:^|/)README$", re.I)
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
_VERB_WORDS = (
    r"add(?:s|ed|ing)?|updat(?:e[sd]?|ing)|chang(?:e[sd]?|ing)|fix(?:e[sd]|ing)?|"
    r"remov(?:e[sd]?|ing)|delet(?:e[sd]?|ing)|drop(?:s|ped|ping)?|renam(?:e[sd]?|ing)|"
    r"merg(?:e[sd]?|ing)|replac(?:e[sd]?|ing)|refactor(?:s|ed|ing)?|simplif(?:y|ies|ied|ying)|"
    r"mov(?:e[sd]?|ing)|introduc(?:e[sd]?|ing)|implement(?:s|ed|ing)?|document(?:s|ed|ing)?|"
    r"extract(?:s|ed|ing)?|inlin(?:e[sd]?|ing)|rework(?:s|ed|ing)?|rewrit(?:e[sn]?|ing)|wrote|"
    r"revert(?:s|ed|ing)?|bump(?:s|ed|ing)?|convert(?:s|ed|ing)?|"
    r"migrat(?:e[sd]?|ing)|adjust(?:s|ed|ing)?|align(?:s|ed|ing)?|correct(?:s|ed|ing)?|"
    r"extend(?:s|ed|ing)?|improv(?:e[sd]?|ing)|optimi[sz](?:e[sd]?|ing)|"
    r"restor(?:e[sd]?|ing)|split(?:s|ting)?|switch(?:e[sd]|ing)?|wrap(?:s|ped|ping)?|"
    r"writ(?:e[sn]?|ing)|clean(?:s|ed|ing)?\s+up|enabl(?:e[sd]?|ing)|disabl(?:e[sd]?|ing)|"
    r"expos(?:e[sd]?|ing)|prevent(?:s|ed|ing)?|call(?:s|ed|ing)?"
)
_START_CLAIM = re.compile(
    rf"^\s*(?:(?:[-*+]|\d+[.)])\s*)?(?:\[[xX]\]\s*)?"
    rf"(?:(?:this\s+(?:pr|pull\s+request|commit|change)|also|now|we|i've|i\s+have|i|it|here\s+we)\s+)*"
    rf"(?P<verb>{_VERB_WORDS})\b",
    re.I,
)
# Reject attribution, subordination and prose clause boundaries between a verb and its object.
_CLAUSE_BREAK = re.compile(
    r"[;(—–]|\b(?:without|not|never|instead\s+of|for\s+example|such\s+as|because|since|"
    r"when|while|matching|unlike|than|so\s+that|which|where|if|before|after|unless|"
    r"by|via)\b",
    re.I,
)
_BACKTICKED_SPAN = re.compile(r"`[^`]+`")
_LIST_LINK = re.compile(r"\s*(?:,\s*(?:(?:and|or)\s+)?|(?:and|or|to|with)\s+)", re.I)
_FOLLOWED_BY_TEST = re.compile(r"\s+tests?\b", re.I)
_HIDDEN_MARKUP_RE = re.compile(
    r"(?P<fence>^[ \t]*(?P<tick>`{3,}|~{3,})(?!`|~).*?(?:^[ \t]*(?P=tick)[ \t]*$|\Z))"
    r"|(?P<code>(?<!`)(?P<ctick>`+)(?!`)"
    r"(?:(?!\n[ \t]*\n|(?<!`)(?P=ctick)(?!`)).)+?"
    r"(?<!`)(?P=ctick)(?!`))"
    r"|<!--.*?(?:-->|\Z)"
    r"|<(?P<tag>details|blockquote)\b[^>]*>.*?</(?P=tag)>",
    re.I | re.S | re.M,
)
_EXTERNAL_PR_REF = re.compile(r"\bin\s+https?://github\.com/[\w.-]+/[\w.-]+/pull/\d+", re.I)
_UNCHANGED_CLAIM = re.compile(
    r"\b(?:still\s+(?:both\s+)?exists?|remains?\s+unchanged|is\s+unchanged|are\s+unchanged)\b",
    re.I,
)
_WORD_TOKEN_RE = re.compile(r"[A-Za-z_][\w]*")
_RUST_CFG_TEST_RE = re.compile(r"#\[\s*cfg\s*\(\s*test\s*\)\s*\]")
_RUST_TEST_ATTR_RE = re.compile(r"#\[\s*(?:[\w:]+::)?test\b")


def _is_pr_doc_path(path: str) -> bool:
    """Docs for PR checks: shared doc paths, plain ``README`` and anything under ``docs/``."""
    return is_doc_path(path) or bool(_PR_DOC_PATH_RE.search(path))


def _is_pr_test_path(path: str) -> bool:
    """Tests for PR checks: shared test paths plus ``tests.py``, ``*Tests.cs`` and ``.feature``."""
    return (is_test_path(path) or bool(_PR_TEST_PATH_RE.search(path))) and not _is_pr_doc_path(path)


def _strip_hidden_markup(description: str) -> str:
    """Remove comments, matched details/blockquote blocks, ``>`` quotes and unticked items.

    Inline code spans and fenced code blocks are left intact so literal tags such as
    ``<details>`` inside backticks never hide the rest of the description.
    """

    def _replace(match: re.Match[str]) -> str:
        if match.group("fence") is not None or match.group("code") is not None:
            return match.group(0)
        return " "

    cleaned = _HIDDEN_MARKUP_RE.sub(_replace, description)
    out: list[str] = []
    fence_marker: str | None = None
    in_unticked = False
    for line in cleaned.split("\n"):
        fence = _FENCE.match(line)
        if fence:
            marker = fence.group(1)
            if fence_marker is None:
                fence_marker = marker[0] * len(marker)
            elif marker.startswith(fence_marker):
                fence_marker = None
            in_unticked = False
            out.append(line)
            continue
        if fence_marker is not None:
            out.append(line)
            continue
        if line.lstrip().startswith(">"):
            in_unticked = False
            continue
        if _UNTICKED_ITEM.match(line):
            in_unticked = True
            continue
        if in_unticked:
            if not line.strip() or line.lstrip().startswith("#") or _LIST_ITEM.match(line):
                in_unticked = False
            else:
                continue
        out.append(line)
    return "\n".join(out)


def _claims(text: str) -> set[str]:
    """Only explicit changes count. Running tests or planning to add them isn't a change."""
    claims: set[str] = set()
    text = text.replace("`", "")
    if _UNTICKED_ITEM.match(text) or text.lstrip().startswith(">"):
        return claims
    for match in _CLAIM.finditer(text):
        before = text[: match.start()]
        if _NEGATED.search(re.split(r"[,;]|\bbut\b", before, flags=re.I)[-1]):
            continue
        if _NEGATIVE_ANSWER.match(text[match.end() :]):
            continue
        if match["verb"].lower().endswith("ing") and _SUBORDINATE_CLAUSE.search(before):
            continue
        claims.add("tests" if match["target"].lower().startswith("test") else "docs")
    for match in _TARGET_FIRST_CLAIM.finditer(text):
        if _NEGATED.search(re.split(r"[,;]|\bbut\b", text[: match.start()], flags=re.I)[-1]):
            continue
        if _NEGATIVE_ANSWER.match(text[match.end() :]):
            continue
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
            targets = {f"./{path}"}
            if "/" in path or counts[name] == 1:
                targets.add(path)
            if counts[name] == 1:
                targets.add(name)
            if any(re.search(rf"(?<![\w./-]){re.escape(t)}(?![\w/-]|\.\w)", text) for t in targets):
                break
        else:
            missing.append(paths[0])
    return tuple(sorted(missing))


def _names_at(
    history: History,
    rev: str,
    ranges: dict[str, tuple[range, ...]],
    wanted: set[str],
    renamed_paths: frozenset[str] = frozenset(),
) -> tuple[set[str], set[str], set[str], set[str]]:
    """Find names in the tree, touched names, callable/class definitions and non-Python names."""
    present: set[str] = set()
    touched: set[str] = set()
    defined_symbols: set[str] = set()
    non_python_defs: set[str] = set()
    if not wanted:
        return present, touched, defined_symbols, non_python_defs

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
                defined_symbols.update(matches)
                if matches and language != "python":
                    non_python_defs.update(matches)
                if matches and (
                    path in renamed_paths
                    or any(
                        lines.start <= definition.end_line and definition.start_line < lines.stop
                        for lines in spans
                        if lines
                    )
                ):
                    touched.update(matches)
            sites = [(ref.line, ref.name) for ref in parsed.references]
            sites.extend(
                (ref.line, f"{ref.qualifier}.{ref.name}")
                for ref in parsed.references
                if ref.qualifier
            )
            for lineno, name in sites:
                if name in wanted:
                    present.add(name)
                    if any(lineno in lines for lines in spans):
                        touched.add(name)
            for lineno, name in parsed.module_names:
                if name in wanted:
                    present.add(name)
                    if path in renamed_paths or any(lineno in lines for lines in spans):
                        touched.add(name)
            if language != "python":
                non_python_defs.update(
                    name for _lineno, name in parsed.module_names if name in wanted
                )
    return present, touched, defined_symbols, non_python_defs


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


def _words_in_tree(history: History, rev: str, wanted: set[str]) -> set[str]:
    """Return names from ``wanted`` that appear as a token in any text file at ``rev``."""
    found: set[str] = set()
    if not wanted:
        return found

    files: dict[str, list[str]] = {}
    for path, sha in history.tree(rev).items():
        if sha:
            files.setdefault(sha, []).append(path)
    if not files:
        return found

    remaining = set(wanted)
    dotted = {
        name: re.compile(rf"(?<![\w.]){re.escape(name)}(?![\w])") for name in wanted if "." in name
    }
    for sha, data in history.iter_blobs(files):
        if not remaining:
            break
        if b"\0" in data:
            continue
        needles = {name.rsplit(".", 1)[-1].encode() for name in remaining}
        if not any(needle in data for needle in needles):
            continue
        text = data.decode("utf-8", "replace")
        words = set(_WORD_TOKEN_RE.findall(text))
        matched = {
            name
            for name in remaining
            if (dotted[name].search(text) if name in dotted else name in words)
        }
        found.update(matched)
        remaining -= matched
    return found


def _rust_test_lines(source: bytes) -> set[int]:
    """Lines belonging to an item marked for testing, including its attributes."""
    grammar = load_language("rust")
    if grammar is None:
        return set()
    pending = [Parser(grammar).parse(source).root_node]
    lines: set[int] = set()
    while pending:
        node = pending.pop()
        if node.type != "attribute_item":
            pending.extend(node.named_children)
            continue
        attribute = source[node.start_byte : node.end_byte].decode("utf-8", "replace")
        if not (_RUST_CFG_TEST_RE.match(attribute) or _RUST_TEST_ATTR_RE.match(attribute)):
            continue
        item = node.next_named_sibling
        while item and item.type in {"attribute_item", "line_comment", "block_comment"}:
            item = item.next_named_sibling
        if item:
            lines.update(range(node.start_point.row + 1, item.end_point.row + 2))
    return lines


def _has_rust_tests(history: History, rev: str, ranges: dict[str, tuple[range, ...]]) -> bool:
    """Return True if any changed line in a Rust source file belongs to inline tests."""
    files: dict[str, list[str]] = {}
    for path, sha in history.tree(rev).items():
        if sha and path in ranges and path.endswith(".rs"):
            files.setdefault(sha, []).append(path)
    if not files:
        return False
    for sha, data in history.iter_blobs(files):
        if b"\0" in data or (b"test" not in data):
            continue
        test_lines = _rust_test_lines(data)
        if not test_lines:
            continue
        for path in files[sha]:
            for span in ranges[path]:
                if any(lineno in test_lines for lineno in span):
                    return True
    return False


def _is_python_builtin_or_stdlib(name: str) -> bool:
    """Whether ``name`` is a Python builtin, keyword or stdlib top-level module."""
    return ("." not in name and name in _PYTHON_BUILTINS) or name.split(".", 1)[
        0
    ] in _STDLIB_MODULES


def _is_non_claim_mention(mention: Mention) -> bool:
    """Exclude backticked names that are not the direct object of a leading change verb."""
    text = mention.statement.text
    shown = mention.shown
    if _UNTICKED_ITEM.match(text) or text.lstrip().startswith(">"):
        return True
    if re.match(r"^(?:[-*+]\s*)?\[[ xX]\]\s*(?:run|execute)\b", text, re.I):
        return True
    if re.search(rf"\b(?:PR|pull request)\s+targets?\s+`{re.escape(shown)}`", text, re.I):
        return True
    if _COMMIT_SHA.fullmatch(mention.lookup):
        return True
    if mention.lookup in _DEV_TOOLS_AND_BRANCHES:
        return True
    if re.search(
        rf"`{re.escape(shown)}`\s+(?:headers?|director(?:y|ies)|categor(?:y|ies))\b", text, re.I
    ):
        return True
    if _EXTERNAL_PR_REF.search(text) or _UNCHANGED_CLAIM.search(text):
        return True
    verb = _START_CLAIM.match(text)
    if not verb:
        return True
    idx = text.find(f"`{shown}`", verb.end())
    if idx < 0:
        return True
    if _FOLLOWED_BY_TEST.match(text[idx + len(f"`{shown}`") :]):
        return True
    spans = list(_BACKTICKED_SPAN.finditer(text, verb.end()))
    pos = next((i for i, span in enumerate(spans) if span.start() == idx), -1)
    if pos < 0:
        return True
    if pos == 0:
        between = text[verb.end() : idx]
        return bool(_CLAUSE_BREAK.search(between))
    prev_end = spans[pos - 1].end()
    return _LIST_LINK.fullmatch(text[prev_end:idx]) is None


def check_pr(root: str | Path, base: str, description: str) -> PRReport:
    """Check explicit claims against the common ancestor of base and HEAD, then HEAD."""
    description = description.replace("\r\n", "\n").replace("\r", "\n")
    root = repo_root(root)
    changes = pr_changes(root, base)
    history = History(root)
    head = history.tree("HEAD")
    if not head and changes and any(change.new_path for change in changes):
        raise ChangeError("Could not read the files at HEAD.")
    paths = {p for change in changes for p in (change.old_path, change.new_path) if p}
    files = set(head) | paths
    old = {c.old_path: tuple(h[0] for h in c.hunks) for c in changes if c.old_path}
    new = {c.new_path: tuple(h[1] for h in c.hunks) for c in changes if c.new_path}
    base_sha = merge_base(root, base) if old else ""
    touches_python = any(detect_language(path, include_docs=False) == "python" for path in paths)
    has_tests = (
        any(_is_pr_test_path(path) for path in paths)
        or _has_rust_tests(history, "HEAD", new)
        or (bool(old) and _has_rust_tests(history, base_sha, old))
    )
    has_docs = any(_is_pr_doc_path(path) for path in paths)

    project = Project()
    visible = _strip_hidden_markup(description)
    statements = [s for s in read_statements("pr.md", visible) if not s.in_code_block]
    names = [
        m
        for s in statements
        for m in mentions(s, project, for_pr=True)
        if m.kind == "identifier" and not _is_non_claim_mention(m)
    ]
    wanted = {m.lookup for m in names}
    renamed_paths = frozenset(
        c.new_path for c in changes if c.old_path and c.new_path and c.old_path != c.new_path
    )
    present, touched, defined_symbols, non_python_defs = _names_at(
        history, "HEAD", new, wanted, renamed_paths
    )
    removed: set[str] = set()
    if old and wanted:
        _, removed, _, old_non_python_defs = _names_at(history, base_sha, old, wanted)
        non_python_defs.update(old_non_python_defs)

    # Recognise filenames and file stems from Git's own path sets (no hardcoded list).
    for path in files:
        pure = PurePosixPath(path)
        basename = pure.name
        if basename in wanted:
            if path in head:
                present.add(basename)
                if "." not in basename:
                    defined_symbols.add(basename)
            if path in new:
                touched.add(basename)
            if path in old:
                removed.add(basename)
        stem = pure.stem
        if stem != basename and stem in wanted:
            if path in head:
                present.add(stem)
            if path in new:
                touched.add(stem)
            if path in old:
                removed.add(stem)

    # Only filter Python builtins/stdlib when the PR touches Python and the name is not defined
    # in a non-Python file.
    if touches_python:
        ignored_python = {
            name
            for name in wanted
            if name not in non_python_defs and _is_python_builtin_or_stdlib(name)
        }
        names = [m for m in names if m.lookup not in ignored_python]
        wanted -= ignored_python

    changed_line_touched = _tokens_on_changed_lines(history, "HEAD", new, wanted, lambda _: True)
    old_line_touched: set[str] = set()
    if old and wanted:
        old_line_touched = _tokens_on_changed_lines(history, base_sha, old, wanted, lambda _: True)

    # For "missing", also accept the last segment (e.g. load_config in config.load_config)
    # when it appears anywhere at HEAD or was removed on the old side of this PR.
    last_parts = {name.rsplit(".", 1)[-1] for name in wanted}
    missing_words = (wanted | last_parts) - present - removed
    head_words = _words_in_tree(history, "HEAD", missing_words) if missing_words else set()
    present.update(head_words)
    head_basenames = {PurePosixPath(path).name for path in head}
    old_removed_words = (
        _tokens_on_changed_lines(history, base_sha, old, last_parts, lambda _: True)
        if old and last_parts
        else set()
    )

    warnings: list[PRWarning] = []
    for mention in names:
        name = mention.lookup
        last = name.rsplit(".", 1)[-1]
        if name in changed_line_touched:
            continue
        if name in old_line_touched and _removed(mention):
            continue
        is_present = name in present or last in present or last in head_basenames
        was_removed = name in removed or last in removed or last in old_removed_words
        if not is_present:
            if not was_removed:
                warnings.append(PRWarning("missing", mention.shown, mention.statement.text))
        elif name in defined_symbols and name not in touched and name not in removed:
            warnings.append(PRWarning("untouched", mention.shown, mention.statement.text))
    for statement in statements:
        claims = _claims(statement.text)
        if "tests" in claims and not has_tests:
            warnings.append(PRWarning("no_tests", "tests", statement.text))
        if "docs" in claims and not has_docs:
            warnings.append(PRWarning("no_docs", "docs", statement.text))

    return PRReport(tuple(dict.fromkeys(warnings)), _unmentioned(changes, description, files))
