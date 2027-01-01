"""Zero-token drift check for the instruction files of coding agents.

Coding agents read files such as ``AGENTS.md`` and ``.cursor/rules/*.mdc`` and follow them
closely, so one that names something the code no longer has misleads every agent working on the
project. Their words are checked like any documentation (:mod:`glowfin.drift.references`,
:mod:`glowfin.drift.values`). This module adds what only these files have.

A Cursor rule (``.mdc``) or a Windsurf rule (``.windsurf/rules/*.md``) starts with front matter
whose ``globs`` say which files the rule is about::

    ---
    description: Style of the API handlers
    globs: src/api/**/*.py, tests/api/**
    alwaysApply: false
    ---

Copilot's ``.github/instructions/**/*.instructions.md`` files do the same with ``applyTo``. A glob
that matches no file in the repository is stale. A Windsurf rule applies by its globs only with
``trigger: glob``, so they are checked only then. The front matter is read line by line and not as
YAML, because Cursor writes ``globs: *.ts``, which is not valid YAML (``*`` starts an alias).
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from glowfin.drift.docset import (
    DocRole,
    Tree,
    glob_matches,
    is_copilot_instructions,
    is_windsurf_rule,
)
from glowfin.drift.findings import DriftFinding
from glowfin.utils.lines import split_lines

_MAX_FRONT_MATTER = 200  # lines; front matter is a few
_DASH_RE = re.compile(r"^\s*-\s*")  # YAML needs no indent before the dash of a list item
_GLOB_TRIGGER_RE = re.compile(r"""^trigger\s*:\s*(["']?)glob\1(?:\s+#.*)?\s*$""")
_COMMENT_RE = re.compile(r"(?:^|\s+)#.*$")
_EMPTY = frozenset({"", "null", "~", ">", ">-", ">+", "|", "|-", "|+"})  # ``>-``: text below


def _front_matter(text: str) -> list[str]:
    """The lines from the opening ``---`` up to the closing one; ``[]`` without both."""
    lines = split_lines(text.removeprefix("\ufeff"))
    if not lines or lines[0].strip() != "---":
        return []
    end = next(
        (i for i in range(1, min(len(lines), _MAX_FRONT_MATTER)) if lines[i].strip() == "---"),
        None,
    )
    return [] if end is None else lines[:end]


def front_matter_globs(text: str, key: str = "globs") -> list[tuple[int, str]]:
    """The globs in a rule file's front matter, each with its 1-based line.

    Reads ``globs: a, b``, ``globs: ["a", "b"]`` and a block list (``globs:`` followed by
    ``- a`` lines), where ``globs`` is ``key``. A comma inside braces (``*.{ts,tsx}``) does not
    separate two globs."""
    lines = _front_matter(text)
    end = len(lines)
    key_re = re.compile(rf"^{key}\s*:\s*(?P<value>.*)$")
    found: list[tuple[int, str]] = []
    i = 1
    while i < end:
        match = key_re.match(lines[i])
        i += 1
        if not match:
            continue
        value = match.group("value")
        open_list = value.startswith("[") and value.count("[") > value.count("]")
        if open_list:
            value = value[1:]
        while True:  # the value may go on over later lines, up to the next key
            value = _COMMENT_RE.sub("", value).strip()
            if open_list:
                value = value.removesuffix("]")
            found += [(i, glob) for glob in _split(value)]
            if i >= end or (lines[i] and lines[i][0] not in " \t-#]"):
                break
            value = _DASH_RE.sub("", lines[i])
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
    patterns = expand_braces(glob.removeprefix("/"))  # a leading `/` is the repository root
    for path in tree.files:
        candidates = [path]
        if base and path.startswith(base):
            candidates.append(path[len(base) :])
        if any(glob_matches(c, pattern) for pattern in patterns for c in candidates):
            return True
    return False


def _glob_key(path: str, text: str) -> str:
    """The front matter key whose globs decide when a rule file applies, ``""`` without one."""
    if path.endswith(".mdc"):
        return "globs"
    if is_windsurf_rule(path) and any(map(_GLOB_TRIGGER_RE.match, _front_matter(text))):
        return "globs"
    return "applyTo" if is_copilot_instructions(path) else ""


def _rule_base(path: str) -> str:
    """The folder that holds the ``.cursor``, ``.windsurf`` or ``.github`` folder of a rule file:
    ``""`` at the root."""
    for rules in (".cursor/rules/", ".windsurf/rules/", ".github/instructions/"):
        head, found, _ = path.partition(rules)
        if found:
            return head
    return ""


def _names_a_folder(glob: str) -> bool:
    """Whether ``glob`` names a folder (``docs/**``), not just a kind of file (``**/*.c``)."""
    return "/" in glob.lstrip("./").replace("**/", "")


def agent_glob_findings(
    docs: list[tuple[str, str]], tree: Tree, roles: Mapping[str, DocRole]
) -> list[DriftFinding]:
    """The globs in the rule files of ``docs`` (path, text) that match no file of ``tree``. While
    another glob of the rule matches, only those that name a folder: a list of file types
    (``**/*.py, **/*.c``) may hold some that the project doesn't use.

    Medium confidence: a glob may be about files that no commit holds (a build folder that is
    ignored), so it is for a person to look at, and ``--ci`` doesn't fail on it by default."""
    if not tree.files:
        return []
    findings: list[DriftFinding] = []
    for path, text in docs:
        key = _glob_key(path, text)
        if roles.get(path) != DocRole.AGENT or not key:
            continue
        base = _rule_base(path)
        globs = [(line, g) for line, g in front_matter_globs(text, key) if not g.startswith("!")]
        dead = [(line, g) for line, g in globs if not glob_matches_any(g, tree, base)]
        applies = len(dead) < len(globs)
        for line, glob in dead:
            if applies and not _names_a_folder(glob):
                continue
            findings.append(
                DriftFinding(
                    claim=f"{key}: {glob}",
                    doc_file=path,
                    doc_line=line,
                    status="stale",
                    score=1.0,
                    reason=f"The glob `{glob}` matches no file in the repository"
                    + ("." if applies else ", so the rule never applies."),
                    kind="reference",
                    subject=glob,
                    confidence="medium",
                    evidence={"mention": "glob", "target": glob},
                    doc_role=DocRole.AGENT.value,
                )
            )
    return findings
