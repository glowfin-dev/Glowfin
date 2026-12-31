"""Question routing: decide what kind of evidence a question needs before searching.

Rules, not a model call, so routing costs no tokens and no time:

* **lookup**: the question names code (``select_context``, ``CaseInsensitiveDict``,
  ``NonError.wrap``); exact symbol matches get extra weight.
* **setup**: how to install, run, test, configure, deploy or contribute; docs, configuration and
  build files count as much as code.
* **overview**: how the project is organised, where to start; the most central files (from the
  repo map) and the README join the candidates.
* **code**: everything else. Code is preferred over docs, which may be out of date.

Tests count less than the code they test unless the question is about testing: they use the same
words as the implementation, but a question about behaviour is answered by the implementation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from glowfin.ingestion.keywords import query_tokens

if TYPE_CHECKING:
    from glowfin.ingestion.chunker import IndexChunk

# How much each kind of chunk counts, per question kind (in fusion, and as a prior after
# reranking).
_CATEGORY_WEIGHTS = {
    "code": {"code": 1.0, "config": 0.6, "docs": 0.4},
    "lookup": {"code": 1.0, "config": 0.6, "docs": 0.4},
    "setup": {"code": 0.8, "config": 1.0, "docs": 1.0},
    "overview": {"code": 1.0, "config": 0.6, "docs": 1.0},
}

# Test files count this much unless the question is about tests.
TEST_WEIGHT = 0.5
# Test code: a test directory, also as part of a name (test-utils/, integration-tests/, the
# test-jpms/ module of a multi-module build), and test files by their naming conventions.
_TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|testing|spec|specs|__tests__|testdata|fixtures?|e2e)([-_][\w.-]*)?/|"
    r"(^|/)[\w.-]*[-_](tests?|testing|e2e)/|(^|/)test_[^/]*$|"
    r"_test\.\w+$|\.(test|spec)\.\w+$|(^|/)conftest\.py$|"
    r"(^|/)(t|xt)/.*\.(pl|pm)$"  # Perl keeps its tests in `t/` and `xt/`
)
_TEST_MODULES = frozenset({"test", "tests"})
# "fixture" alone is not enough: in a test framework (pytest) fixtures are the product itself.
_ABOUT_TESTS_RE = re.compile(
    r"\b(tests?|testing|test suite|specs?|test fixtures?|mock\w*)\b", re.IGNORECASE
)
_BACKTICK_RE = re.compile(r"`([^`\s]{2,80})`")
_WORD_RE = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$#][\w$]*)*(?:\(\))?")
_CAMEL_INNER_RE = re.compile(r"[a-z0-9][A-Z]|[A-Z]{2,}[a-z]")
# Setup questions: phrases that only ever ask how to install, build, run, test or contribute...
_SETUP_RE = re.compile(
    r"\b(docker\w*|run (?:the |all )?(?:unit )?tests?|"
    r"run (?:it|this) locally|run (?:the )?linters?|ci\b|continuous integration|makefile|"
    r"pull requests?|from source|which command|what command|"
    r"(?:which|what) (?:environment variables?|env vars?)|"
    r"(?:python|node(?:\.js)?|go|java|rust|ruby|php) versions?|supported versions?|"
    r"minimum \w+ versions?|release process|publish(?:ed|ing)? to \w+)\b",
    re.IGNORECASE,
)
# ...and words that are setup only when someone asks how to do it ("how do I configure it",
# "add Gson as a dependency to my build"). In a question about the code they name its parts:
# "the dependency chain", "the configuration classes", "string formatting", "build the graph",
# "the hook installation"; "how would you refactor the configuration..." asks about design.
_SETUP_WORDS_RE = re.compile(
    r"\b(install\w*|shell (?:tab )?completion|configur\w*|set ?up|setting up|"
    r"environment variables?|env vars?|deploy\w*|"
    r"contribut\w*|test suite|lint\w*|format(?:ting|ter)?|build (?:the|it|this)|workflows?|"
    r"releases?|releasing|publish\w*|dependenc\w+|requirements?|installed|"
    r"command[- ]line flags?)\b",
    re.IGNORECASE,
)
_ASKS_HOW_TO_RE = re.compile(r"\b(i|i'm|i'd|my|we|our|how (?:do|can) you|how to)\b", re.IGNORECASE)
_OVERVIEW_RE = re.compile(
    r"\b((?:overall|general) architecture(?! of)|architecture of (?:this|the) (?:project|repo\w*|"
    r"codebase|library|package|tool|app\w*)|(?:project|repo\w*|codebase)(?:'s)? architecture|"
    r"overview|high[- ]level|big picture|(?:project|code|repo\w*|codebase) "
    r"(?:is )?(?:structured|organi[sz]ed|layout)|structure of (?:this|the) (?:project|repo\w*|"
    r"codebase|code)\b|main (?:parts|components|modules|"
    r"pieces)|(?:the|main|its) entry ?points?(?= *(?:[?.,;]|$| (?:of|to|into|for) "
    r"(?:this|the) (?:project|repo\w*|codebase|code|library|package|tool|app\w*)))|"
    r"where (?:do|should) i start|what does (?:this|the) (?:project|repo\w*|"
    r"codebase|library|package|tool) do|how does (?:this|the) (?:project|repo\w*|codebase|"
    r"library|tool) work)\b",
    re.IGNORECASE,
)


# Exact text a question quotes: "a message", 'a message', a URL path such as /federate or
# /api/v1/query, a long flag such as --max-count, and backticked text that isn't a plain name
# (`.rgignore`, `X-Request-Id`). Words do the rest; these find the one line that holds the text.
_QUOTED_RE = re.compile(r"\"([^\"\n]{3,100})\"|“([^”\n]{3,100})”|(?<!\w)'([^'\n]{3,100})'(?!\w)")
_URL_PATH_RE = re.compile(r"(?<![\w/.:-])(/[\w.~{}:-]+(?:/[\w.~{}:-]+)*/?)")
_FLAG_RE = re.compile(r"(?<![\w-])--([A-Za-z][\w.-]*\w)")
_PLAIN_NAME_RE = re.compile(r"[\w.]+(?:\(\))?")
_MAX_LITERALS = 4


@dataclass(frozen=True)
class QueryPlan:
    """What retrieval should do for one question."""

    kind: str  # "code" | "lookup" | "setup" | "overview"
    identifiers: tuple[str, ...]
    tokens: tuple[str, ...]  # keyword-search tokens
    about_tests: bool = False
    literals: tuple[str, ...] = ()  # exact text to find in the code (see literals_in)

    def category_weight(self, category: str) -> float:
        return _CATEGORY_WEIGHTS[self.kind].get(category, 1.0)

    def weight(self, chunk: IndexChunk) -> float:
        """How much ``chunk`` counts for this question: by its category, less if it is a test."""
        weight = self.category_weight(chunk.category)
        if not self.about_tests and is_test_path(chunk.file_path):
            weight *= TEST_WEIGHT
        return weight


def is_test_path(path: str) -> bool:
    """Whether ``path`` holds tests, fixtures or test data rather than the code itself."""
    return bool(_TEST_PATH_RE.search(path))


def in_test_module(qualified_name: str) -> bool:
    """Whether a definition sits in a test module inside a code file: Rust's `mod tests`
    (`tests.panic_in_parallel`)."""
    return any(part in _TEST_MODULES for part in qualified_name.split(".")[:-1])


def identifiers_in(question: str) -> list[str]:
    """Code names in a question: backticked text, dotted names, snake_case and camelCase words."""
    found = [m.group(1).strip("()") for m in _BACKTICK_RE.finditer(question)]
    for match in _WORD_RE.finditer(question):
        word = match.group(0)
        bare = word.removesuffix("()")
        looks_like_code = (
            word.endswith("()")
            or ("_" in bare.strip("_") and any(c.isalpha() for c in bare))
            or bool(_CAMEL_INNER_RE.search(bare))
            or ("." in bare and not bare.endswith(".") and len(bare.split(".")[-1]) > 1)
        )
        if looks_like_code and bare not in found:
            found.append(bare)
    return found


def literals_in(question: str) -> list[str]:
    """Exact text a question quotes, as it would appear in the code.

    A flag is looked for both as written (``--max-count``, as argparse declares it) and as the
    quoted name most flag libraries declare (``"max-count"``).
    """
    found: list[str] = []

    def add(text: str) -> None:
        text = text.strip()
        if len(text) >= 3 and text not in found:
            found.append(text)

    for match in _BACKTICK_RE.finditer(question):
        text = match.group(1)
        if not _PLAIN_NAME_RE.fullmatch(text) or text.startswith("."):
            add(text)
    for match in _QUOTED_RE.finditer(question):
        text = next(g for g in match.groups() if g)
        if not text.isidentifier():  # a single word is left to the keyword search
            add(text)
    for match in _URL_PATH_RE.finditer(question):
        path = match.group(1).rstrip(".,;:?!")
        if any(c.isalpha() for c in path):
            add(path)
    for match in _FLAG_RE.finditer(question):
        add(f"--{match.group(1)}")
        add(f'"{match.group(1)}"')
    return found[:_MAX_LITERALS]


def plan_query(question: str) -> QueryPlan:
    identifiers = tuple(identifiers_in(question))
    if _OVERVIEW_RE.search(question):
        kind = "overview"
    elif _SETUP_RE.search(question) or (
        _SETUP_WORDS_RE.search(question) and _ASKS_HOW_TO_RE.search(question)
    ):
        kind = "setup"
    elif identifiers:
        kind = "lookup"
    else:
        kind = "code"
    return QueryPlan(
        kind=kind,
        identifiers=identifiers,
        tokens=tuple(query_tokens(question)),
        about_tests=bool(_ABOUT_TESTS_RE.search(question)),
        literals=tuple(literals_in(question)),
    )
