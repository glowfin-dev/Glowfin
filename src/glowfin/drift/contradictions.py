"""Documentation pages that contradict each other (no LLM).

The value checks compare the docs with the code. A value the code can't settle, such as the limit
of a hosted service, is wrong on at least one page when two pages state it differently, and a
reader can't tell which. Two pages are compared only when they plainly mean the same setting,
since a wrong report costs more than a missed one:

* a name the code sets a value for is left to :mod:`glowfin.drift.values`, and so is an environment
  variable that fills a settings field;
* flags are left out, since two subcommands may share one, and so are one-word names (`timeout`,
  `PORT`) and dotted paths, which many parts of a project have;
* a name the code defines more than once may stand for several settings;
* a name no code file defines, unless it is an environment variable of three words or more, is
  compared only when the pages that give it lie in one line of folders: `docs/router/` and
  `docs/worker/` may each have their own;
* a value given for one case ("10 on the free plan") isn't the value everywhere;
* pages of one release (`v2/`, `v1.21-docs/`) are left out;
* a page that gives several values for a name, or a third value on another page, says that the
  name stands for several things.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path, PurePosixPath

from glowfin.drift.docset import Tree
from glowfin.drift.values import (
    ValueClaim,
    ValueIndex,
    agree,
    code_texts,
    is_specific,
    is_unset,
    norm,
    with_name_unit,
)

_WORD = r"[A-Za-z_][\w-]*"
# A line that defines a name: `name:`, `name =`, `private static final int name =`, `int name;`,
# Go's `Name string`.
_DEFINED_RE = re.compile(
    rf"""^[ \t]*(?:[\w.<>\[\],?]+[ \t]+){{0,5}}(?P<bound>{_WORD})\??[ \t]*(?::|=(?!=))"""
    rf"""|^[ \t]*(?:[\w.<>\[\],?]+[ \t]+){{2,5}}(?P<declared>{_WORD})[ \t]*[;{{]"""
    rf"""|^[ \t]+(?P<field>[A-Z]\w*)[ \t]+[\w.*\[\]]+[ \t]*(?:`|$)""",
    re.M,
)
_QUOTED_RE = re.compile(rf"""["'`:]({_WORD})["'`,]""")  # read by name: getenv("NAME")
_RELEASE_RE = re.compile(r"(^|/)(?:(?:v|version-?|release-?)\d|\d+\.[\dx])", re.I)
_CASE = r"(?:on|for|in|with|when|if|unless|under|during|while)\b"
_CASE_BEFORE_RE = re.compile(rf"^\W*{_CASE}", re.I)
_CASE_AFTER_RE = re.compile(rf"\b{_CASE}", re.I)
_PLAN_RE = re.compile(
    r"\b(?:(?:plan|tier|edition)s?|free|paid|enterprise|production|staging|development)\b", re.I
)


@dataclass(frozen=True)
class Contradiction:
    claim: ValueClaim  # on the page that fewer pages agree with
    other: ValueClaim


def find_contradictions(
    claims: list[ValueClaim], index: ValueIndex, root: Path, tree: Tree
) -> list[Contradiction]:
    """The settings two pages give different values for, when the code sets none."""
    groups: dict[tuple[str, str], list[ValueClaim]] = defaultdict(list)
    settled: set[str] = set()
    for claim in claims:
        if _set_by_code(claim, index):
            settled.add(norm(claim.name))
        elif _one_setting(claim) and not _RELEASE_RE.search(claim.statement.doc_file):
            project = index.project_of(claim.statement.doc_file)
            groups[(project, claim.key.lower())].append(claim)
    found = [
        (pair, group)
        for group in groups.values()
        if norm(group[0].name) not in settled and (pair := _two_sides(group))
    ]
    if not found:
        return []
    definitions = _definitions({pair.claim.name for pair, _ in found}, root, tree)
    return [
        pair
        for pair, group in found
        if (count := definitions[pair.claim.name]) == 1
        or (not count and (_long_env(pair.claim) or _in_one_line(group)))
    ]


def _set_by_code(claim: ValueClaim, index: ValueIndex) -> bool:
    bindings = index.by_name.get(norm(claim.name), []) + index.candidates(claim)[0]
    return any(not is_unset(b.value) for b in bindings)


def _one_setting(claim: ValueClaim) -> bool:
    """Whether the name alone is likely to stand for one setting in the whole project."""
    if claim.form == "url" or claim.kind in {"flag", "path"}:
        return False
    return "_" in claim.name if claim.kind == "env" else is_specific(claim)


def _long_env(claim: ValueClaim) -> bool:
    """``OAUTH_MAX_SESSIONS``, not ``LOG_LEVEL``, which each service has."""
    return claim.kind == "env" and claim.name.strip("_").count("_") >= 2


def _two_sides(claims: list[ValueClaim]) -> Contradiction | None:
    """The two claims to show when the pages split into exactly two camps."""
    pages: dict[str, list[ValueClaim]] = defaultdict(list)
    for claim in claims:
        if is_unset(claim.value) or _for_one_case(claim):
            return None
        pages[claim.statement.doc_file].append(claim)
    camps: list[list[ValueClaim]] = []
    for first, *rest in pages.values():
        if not all(_same_value(first, c) for c in rest):
            return None
        camp = next((c for c in camps if _same_value(c[0], first)), None)
        if camp is None:
            camps.append([first])
        else:
            camp.append(first)
    if len(camps) != 2:
        return None
    one, two = camps
    return Contradiction(one[0], two[0]) if len(one) < len(two) else Contradiction(two[0], one[0])


def _same_value(one: ValueClaim, two: ValueClaim) -> bool:
    return agree(with_name_unit(one.name, one.value), with_name_unit(two.name, two.value))


def _for_one_case(claim: ValueClaim) -> bool:
    """Whether the value holds in one case only: "50 on the paid plan", "In production, ..."."""
    s = claim.statement
    if any(_PLAN_RE.search(text) for text in (s.text, s.context, s.parent, s.lead)):
        return True
    _, _, after_name = s.text.partition(claim.key)
    after_value = after_name.partition(claim.value)[2].partition("|")[0]
    return bool(_CASE_BEFORE_RE.match(s.text) or _CASE_AFTER_RE.search(after_value))


def _definitions(names: set[str], root: Path, tree: Tree) -> dict[str, int]:
    """How many times the code defines each name. A file that only reads it by name counts once,
    and one that has the settings field of an environment variable counts as several."""
    count = dict.fromkeys(names, 0)
    for _, text in code_texts(root, tree):
        defined = [m[m.lastgroup or 0] for m in _DEFINED_RE.finditer(text)]
        times = Counter(norm(name) for name in defined)
        quoted = {norm(name) for name in _QUOTED_RE.findall(text)}
        fields = {name.lower() for name in defined if not name.isupper()}
        for name in names:
            if name.isupper() and any(_fills(name, field) for field in fields):
                count[name] += 2
            count[name] += times[norm(name)] or norm(name) in quoted
    return count


def _fills(env: str, field: str) -> bool:
    """Whether ``env`` may be the settings field ``field`` with a prefix: ``APP_MAX_ITEMS``."""
    prefix = env.lower().removesuffix(field)
    if prefix == env.lower() or (prefix and not prefix.endswith("_")):
        return False
    # One word ends many names: `user` isn't the field of `OAUTH_MAX_SESSIONS_PER_USER`.
    return "_" in field or "_" not in prefix.strip("_")


def _in_one_line(claims: list[ValueClaim]) -> bool:
    """Whether each page's folder holds, or is inside, every other page's folder."""
    folders = {PurePosixPath(c.statement.doc_file).parent for c in claims}
    ordered = sorted(folders, key=lambda folder: len(folder.parts))
    return all(b.is_relative_to(a) for a, b in pairwise(ordered))
