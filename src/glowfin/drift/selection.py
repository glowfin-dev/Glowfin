"""Which documentation statements are worth an LLM check.

A large project's docs hold thousands of checkable-looking sentences, and a run asks the LLM about
a few dozen (``max_llm_statements``). Picking them by "has a number" spent most of those checks on
sentences this repository's code can't settle: another project's behaviour (a web server's
``--host``, a framework's 404 for a trailing slash), narration ("Here is an example..."), advice
("Use ``x`` instead") and version history ("Flask 0.8 introduces..."), which the LLM then reports
as "not found".

:func:`priority` scores a statement by what makes it checkable here, with no LLM and no search:

* it names this repository's code (+3): a code span whose name is defined here and, when qualified,
  reached through this repository's modules or types (``~flask.Flask.run``, ``.current_app``), not
  another project's (``werkzeug.datastructures.MultiDict.get``); names of this repository's code in
  the headings above it, the list item it belongs to or the sentence it leans on count less (+2);
* it names only other projects' code (-1);
* it states a value (+1: a number other than a version or a year) or a behaviour (+1: default,
  returns, raises, required, only, at most, ...);
* it narrates (-3: "Here is", "In the example above", a sentence ending in ":"), gives advice or
  describes the reader's situation (-2: "Use", "Debug your code", "you can", "possibly", "If you
  are using", "You have registered") or tells history (-1: "As of 2.0", "New in").

:func:`choose` keeps statements scoring at least :data:`MIN_PRIORITY`, best first, spread over the
documentation files (each file's best, then each file's second best, ...), up to the run's limit.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

from glowfin.drift.evidence import NON_CODE_KINDS
from glowfin.drift.statements import Statement, code_spans, span_target
from glowfin.languages import CODE_SUFFIXES, any_suffix

if TYPE_CHECKING:
    from glowfin.storage.symbols import SymbolTable

MIN_PRIORITY = 2

_GENERIC_FOLDERS = frozenset(
    "src lib libs docs doc test tests testdata util utils internal pkg common core main scripts "
    "examples example tools build dist vendor third_party crates packages modules assets static "
    "public website site bin include source sources java kotlin scala python resources".split()
)
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]+")
_VERSION_RE = re.compile(r"\b(?:v?\d+\.\d+(?:\.\d+)*|(?:19|20)\d\d)\b")
_NUMBER_RE = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.])")
_BEHAVIOUR_RE = re.compile(
    r"\b(?:default(?:s|ed)?|returns?|returned|raises?|raised|throws?|thrown|required|requires|"
    r"must|only|always|never|at (?:most|least)|limit(?:s|ed)?|maximum|minimum|timeout|cannot|"
    r"can't|won't|will not|instead|ignored|disabled|enabled|is (?:set|called|used)|"
    r"are (?:set|called|used))\b",
    re.IGNORECASE,
)
_NARRATION_RE = re.compile(
    r"^(?:here (?:is|are)|consider|in (?:the|this) (?:above |following )?example|for example|"
    r"for instance|let's|lets|now |next,|first,|then,|finally,|this (?:section|chapter|guide|page|"
    r"tutorial|document)|the following|see |note(?::|\s+(?:the|that|how))|tip:|e\.g\.|"
    r"further down|as (?:discussed|mentioned|shown|described)|remember)|"
    r"\b(?:we will|we'll|you'll|you will|below|above|earlier)\b",
    re.IGNORECASE,
)
_ADVICE_RE = re.compile(
    # "Always include ...", "Never use ...": a rule for the reader ("Always returns" is not).
    r"^(?:always|never)\s+[a-z]+(?<!s)\b|"
    r"^(?:use|keep|make sure|ensure|try|don't|do not|avoid|be (?:sure|careful|aware)|prefer|"
    r"install|run|add|set|call|import|create|write|define|register|pass|put|change|replace|open|"
    r"go to|click|check|read|look|debug|verify|configure|specify|refer to|consult|follow)\b|"
    r"\byou (?:can|may|might|could|should|want|need|probably|likely)\b|"
    r"\b(?:most likely|recommended|we recommend|possibly|perhaps|maybe)\b|"
    # The reader's situation ("You have registered...", "If you are using..."): a symptom or a
    # condition to check, not something the code does.
    r"^(?:if |when )?(?:you|your)\b",
    re.IGNORECASE,
)
_HISTORY_RE = re.compile(
    r"\b(?:traditionally|previously|historically|originally|in the past|used to)\b|"
    r"\b(?:as of|starting (?:with|from|in)|since (?:version|v?\d)|introduced in|added in|new in|"
    r"changed in|deprecated (?:in|since)|removed in|prior to|before (?:version|v?\d)|"
    r"versionadded|versionchanged)\b",
    re.IGNORECASE,
)
# A paragraph that opens on how things were ("Traditionally, a Workload is ...") describes the
# past in every sentence, usually to set up what changed.
_PAST_OPENING_RE = re.compile(
    r"^\W*(?:traditionally|previously|historically|originally|formerly|in the past)\b", re.I
)
# A label before the sentence: "**Solution:** Use ...", "Note: ...".
_LABEL_RE = re.compile(r"^\W*(?:\*\*|__)?[A-Z]\w*(?: \w+){0,2}:(?:\*\*|__)?\s+")
_NAME_RE = re.compile(r"^[~.!]?[A-Za-z_]\w*(?:(?:\.|::|#)[A-Za-z_]\w*)*(?:\(\))?$")
_PARTS_RE = re.compile(r"\.|::|#")
_FILE_RE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w-]+\.[A-Za-z]{1,5})(?![\w/-])")
# Endings that make a dotted name a file (`uv.lock`, `pyproject.toml`), not code (`mutex.lock()`
# has its parentheses, `Path.lock` a capital).
_FILE_ENDING_RE = re.compile(
    r"^[a-z0-9_-]+(?:\.[a-z0-9_-]+)*\.(?:toml|lock|txt|json|ya?ml|cfg|ini|conf|md|rst|ps1|cmd|bat|"
    rf"exe|html|css|xml|csv|env|whl|zip|gz|tar|{any_suffix(CODE_SUFFIXES)})$"
)


class CodeNames:
    """The names this repository's code defines, for telling its names from other projects'."""

    def __init__(self, table: SymbolTable | None, files: Iterable[str] = ()) -> None:
        from glowfin.retrieval.router import is_test_path

        defs = [] if table is None else table.defs
        self.names = {
            d.name for d in defs if d.kind not in NON_CODE_KINDS and not is_test_path(d.file)
        }
        self._folded = {name.lower() for name in self.names}
        self.packages: frozenset[str] = frozenset(getattr(table, "_package_names", ()) or ())
        self.files = set(files) | ({d.file for d in defs} if defs else set())
        self._file_names = {f.rsplit("/", 1)[-1] for f in self.files}
        # Folders holding code (`pcre2`, `scrape`, `tsdb`), as words prose may name them by.
        self.components = {
            folder.lower()
            for f in self.files
            if not is_test_path(f)
            for folder in f.split("/")[:-1]
            if len(folder) >= 4 and folder.lower() not in _GENERIC_FOLDERS
        }
        self.distinctive: set[str] = set(self.components)  # narrowed by :func:`choose`

    def defined(self, name: str) -> bool:
        """``name`` is defined here: exactly, or (for a name only code would use, with an
        underscore or an inner capital) whatever its case."""
        if name in self.names:
            return True
        code_like = "_" in name.strip("_") or any(c.isupper() for c in name[1:])
        return code_like and name.lower() in self._folded

    def ours(self, span: str) -> bool:
        """Whether a code span names this repository's code (see the module docstring)."""
        parts = _span_parts(span)
        if not parts or len(parts[-1]) < 3 or not self.defined(parts[-1]):
            return False
        if len(parts) == 1 or span.strip().lstrip("~").startswith("."):
            return True
        return parts[0] in self.packages or self.defined(parts[-2])

    def names_file(self, text: str) -> bool:
        """Whether ``text`` (a heading) names one of this repository's files."""
        return any(
            m.group(1).lstrip("./") in self.files
            or m.group(1).rsplit("/", 1)[-1] in self._file_names
            for m in _FILE_RE.finditer(text)
        )


def _span_parts(span: str) -> list[str]:
    span = span_target(span).strip().strip("<>")
    if not _NAME_RE.match(span) or _FILE_ENDING_RE.match(span):
        return []  # `key: value`, `timedelta(days=31)`, a command, a file: not a name
    return [p for p in _PARTS_RE.split(span.lstrip("~!.").removesuffix("()")) if p]


def _api_like(span: str) -> bool:
    """A name only code would use: qualified, snake_case or camelCase."""
    name = span.strip().lstrip("~!.").removesuffix("()")
    return (
        "." in name
        or "::" in name
        or "_" in name.strip("_")
        or bool(re.search(r"[a-z][A-Z]", name))
    )


def priority(statement: Statement, names: CodeNames) -> int:
    """How worth an LLM check ``statement`` is (see the module docstring); higher is better."""
    text = _LABEL_RE.sub("", statement.text)
    spans = [s for s in statement.code_spans if _span_parts(s)]
    ours = [s for s in spans if names.ours(s)]
    score = 0
    if ours:
        score += 3
    else:
        around = f"{statement.context} {statement.parent} {statement.lead}"
        if any(names.ours(s) for s in code_spans(around)) or names.names_file(statement.context):
            score += 2
        if any(_api_like(s) for s in spans):
            score -= 1  # names other projects' code only
        words = {w.lower() for w in _WORD_RE.findall(text)}
        if words & names.distinctive:
            score += 1  # names a part of this repository in words: "PCRE2's Unicode support"
    plain = _VERSION_RE.sub(" ", text)
    values = [s.strip("'\"") for s in statement.code_spans]
    if _NUMBER_RE.search(plain) or any(_NUMBER_RE.fullmatch(v) for v in values):
        score += 1
    if _BEHAVIOUR_RE.search(text):
        score += 1
    if _NARRATION_RE.search(text) or text.rstrip().endswith(":"):
        score -= 3
    if _ADVICE_RE.search(text):
        score -= 2
    if _HISTORY_RE.search(text) or _PAST_OPENING_RE.match(statement.paragraph):
        score -= 1
    return score


def choose(
    statements: list[Statement],
    names: CodeNames,
    limit: int,
    score: Callable[[Statement, CodeNames], int] = priority,
) -> list[Statement]:
    """The statements to ask the LLM about: scoring at least :data:`MIN_PRIORITY`, best first,
    spread over the documentation files, each text once (a sentence repeated under several
    endpoints is asked about where it scores best), at most ``limit``."""
    # A part of the repository named in more than 1 in 20 statements ("flask" in Flask's docs)
    # says nothing about any one of them.
    mentions: Counter[str] = Counter()
    for s in statements:
        mentions.update({w.lower() for w in _WORD_RE.findall(s.text)} & names.components)
    ceiling = max(3, len(statements) // 20)
    names.distinctive = {w for w in names.components if mentions[w] <= ceiling}
    scored = [(score(s, names), i, s) for i, s in enumerate(statements)]
    kept = sorted((x for x in scored if x[0] >= MIN_PRIORITY), key=lambda x: (-x[0], x[1]))
    texts: set[str] = set()
    unique = []
    for value, i, s in kept:
        text = " ".join(s.text.lower().split())
        if text not in texts:
            texts.add(text)
            unique.append((value, i, s))
    seen: dict[str, int] = {}
    spread: list[tuple[int, int, int, Statement]] = []
    for value, i, s in unique:
        rank = seen.get(s.doc_file, 0)
        seen[s.doc_file] = rank + 1
        spread.append((-value, rank, i, s))
    spread.sort(key=lambda x: x[:3])
    return [s for *_, s in spread[:limit]]
