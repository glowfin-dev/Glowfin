"""Zero-token drift check for the instruction files of coding agents.

Coding agents read files such as ``AGENTS.md`` and ``.cursor/rules/*.mdc`` and follow them
closely, so one that names something the code no longer has misleads every agent working on the
project. Their words are checked like any documentation (:mod:`glowfin.drift.references`,
:mod:`glowfin.drift.values`). This module adds what only these files have.

A Cursor rule (``.mdc``) starts with front matter whose ``globs`` say which files the rule is
about::

    ---
    description: Style of the API handlers
    globs: src/api/**/*.py, tests/api/**
    alwaysApply: false
    ---

A glob that matches no file in the repository is stale: the rule never applies. The front matter
is read line by line and not as YAML, because Cursor writes ``globs: *.ts``, which is not valid
YAML (``*`` starts an alias).
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from glowfin.drift.docset import DocRole, Tree, glob_matches
from glowfin.drift.findings import DriftFinding

_MAX_FRONT_MATTER = 200  # lines; front matter is a few
_KEY_RE = re.compile(r"^globs\s*:\s*(?P<value>.*)$")
_ITEM_RE = re.compile(r"^\s+-\s*(?P<value>.*)$")
_COMMENT_RE = re.compile(r"\s+#.*$")
_EMPTY = frozenset({"", "null", "~"})


def front_matter_globs(text: str) -> list[tuple[int, str]]:
    """The globs in a rule file's front matter, each with its 1-based line.

    Reads ``globs: a, b``, ``globs: ["a", "b"]`` and a block list (``globs:`` followed by
    ``- a`` lines). A comma inside braces (``*.{ts,tsx}``) does not separate two globs."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return []
    end = next(
        (i for i in range(1, min(len(lines), _MAX_FRONT_MATTER)) if lines[i].strip() == "---"),
        None,
    )
    if end is None:
        return []
    found: list[tuple[int, str]] = []
    i = 1
    while i < end:
        key = _KEY_RE.match(lines[i])
        i += 1
        if not key:
            continue
        value = _COMMENT_RE.sub("", key.group("value")).strip()
        if value:
            found += [(i, glob) for glob in _split(value)]
            continue
        while i < end and (item := _ITEM_RE.match(lines[i])):
            found += [
                (i + 1, glob) for glob in _split(_COMMENT_RE.sub("", item.group("value")).strip())
            ]
            i += 1
    return found


def _split(value: str) -> list[str]:
    """``a, b`` or ``["a", "b"]`` as globs; commas inside braces stay."""
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    parts: list[str] = []
    depth, start = 0, 0
    for i, char in enumerate(value):
        if char == "{":
            depth += 1
        elif char == "}":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            parts.append(value[start:i])
            start = i + 1
    parts.append(value[start:])
    globs = [part.strip().strip("\"'").strip() for part in parts]
    return [g for g in globs if g.lower() not in _EMPTY]


def expand_braces(glob: str) -> list[str]:
    """``*.{ts,tsx}`` as ``["*.ts", "*.tsx"]`` (``fnmatch`` has no braces)."""
    found = re.search(r"\{([^{}]*)\}", glob)
    if not found:
        return [glob]
    head, tail = glob[: found.start()], glob[found.end() :]
    return [
        expanded
        for option in found.group(1).split(",")
        for expanded in expand_braces(head + option + tail)
    ]


def glob_matches_any(glob: str, tree: Tree, base: str = "") -> bool:
    """Whether some file of the repository matches ``glob``.

    ``base`` is the folder a nested rule belongs to (``packages/web/`` for
    ``packages/web/.cursor/rules/x.mdc``). Cursor's own pages disagree on whether such a rule's
    globs are relative to that folder or to the repository root, so a glob that matches either
    way is not stale."""
    patterns = expand_braces(glob)
    for path in tree.files:
        candidates = [path]
        if base and path.startswith(base):
            candidates.append(path[len(base) :])
        if any(glob_matches(c, pattern) for pattern in patterns for c in candidates):
            return True
    return False


def _rule_base(path: str) -> str:
    """The folder that holds the ``.cursor`` folder of a rule file: ``""`` at the root."""
    head, found, _ = path.partition(".cursor/rules/")
    return head if found else ""


def agent_glob_findings(
    docs: list[tuple[str, str]], tree: Tree, roles: Mapping[str, DocRole]
) -> list[DriftFinding]:
    """The globs in the rule files of ``docs`` (path, text) that match no file of ``tree``.

    Medium confidence: a glob may be about files that no commit holds (a build folder that is
    ignored), so it is for a person to look at, and ``--ci`` doesn't fail on it by default."""
    if not tree.files:
        return []
    findings: list[DriftFinding] = []
    for path, text in docs:
        if roles.get(path) != DocRole.AGENT or not path.endswith(".mdc"):
            continue
        base = _rule_base(path)
        for line, glob in front_matter_globs(text):
            if glob.startswith("!") or glob_matches_any(glob, tree, base):
                continue
            findings.append(
                DriftFinding(
                    claim=f"globs: {glob}",
                    doc_file=path,
                    doc_line=line,
                    status="stale",
                    score=1.0,
                    reason=f"The glob `{glob}` matches no file in the repository, so the rule "
                    "never applies.",
                    kind="reference",
                    subject=glob,
                    confidence="medium",
                    evidence={"mention": "glob", "target": glob},
                    doc_role=DocRole.AGENT.value,
                )
            )
    return findings
