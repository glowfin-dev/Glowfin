"""Zero-token drift check 2: documented defaults that differ from the code.

"``max_retries`` defaults to 2" is the most common claim in docs and the easiest to let go stale.
Comparing it with the code is only worth doing when both sides are unambiguous, so this module is
strict on purpose: silence is better than a false alarm.

**What counts as a documented default.** Only explicit statements:

* a table row in a table with a *Default* column, one name in the first column and a literal in
  the default column (a *Value* column is not enough: it often holds an example);
* prose that ties a default to a name in backticks: "``key`` defaults to 30", "``key`` (default:
  ``30``)", "``key``, default 30", "the default ``key`` is 30", "``key`` is ``30`` by default";
* a definition list item ("- ``KEY``: what it is (default: ``30``)"), where the default belongs
  to the term being defined, not to other names in the line;
* in a TOML, INI or YAML example, a ``key = value`` line whose comment says it is the default;
* a local URL next to one of the project's commands ("``tool serve`` ... http://localhost:8000")
  with no port given: that command's ``--port`` default (:func:`served_port_claims`).

**What counts as the code's default.** Only bindings that can't be an unrelated assignment:

* a field of a class or struct (Python class attributes, ``Field(default=...)``,
  ``field(default=...)``; Go ``+kubebuilder:default`` markers and ``default:"..."`` tags; Rust
  ``impl Default`` struct literals);
* a command-line flag (argparse, click, typer, Go ``flag``/``pflag``/cobra, kingpin chains and
  urfave/cli flag structs, clap, commander);
* an environment variable read with a fallback (``os.getenv("X", "v")``, ``${X:-v}``,
  ``X ?= v`` in a Makefile, ``ARG``/``ENV`` in a Dockerfile, ``process.env.X ?? "v"``,
  ``ENV.fetch("X", "v")``, a Go helper such as ``envOr("X", "v")``);
* a ``DEFAULT_X`` / ``DefaultX`` constant;
* a public function's keyword default (``def connect(timeout=30)``);
* a key in a Helm chart's ``values.yaml``, for docs inside that chart.

A Go default that names a constant (``defaultWorkers``, ``tlsutil.DefaultMaxVersion``) is
resolved to the constant's value in the same package, or in a package named like the qualifier;
a constant defined differently in several places is left unresolved.

Names match across spellings (``max_retries``, ``maxRetries``, ``--max-retries``). Bindings are
narrowed to the docs' own sub-project (the nearest folder with a ``go.mod``, ``package.json``,
``pyproject.toml``...) and, when the docs' headings name a class (``[generation]`` ->
``GenerationConfig``), to that class. A value that matches any binding is supported. It is
contradicted only when every remaining binding agrees on one other value under every reading of
units (``30s`` = ``30`` = ``30.0``, ``1m`` = ``60``), the code's value isn't an "unset" sentinel
(``None``, ``""``, ``0``: the real default is then computed elsewhere), and a one-word name
(``timeout``) is pinned down by a heading or a dotted path.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal

from glowfin.languages import EXTENSION_LANGUAGES
from glowfin.utils.files import repo_file
from glowfin.utils.lines import split_lines
from glowfin.utils.logger import get_logger

if TYPE_CHECKING:
    from glowfin.drift.docset import Tree
    from glowfin.drift.project import Project
    from glowfin.drift.statements import Statement

logger = get_logger("drift.values")

BindingKind = Literal["field", "flag", "env", "const", "param", "values"]

_DEFAULT_COLUMNS = frozenset({"default", "defaults", "default value", "default setting"})
_GENERIC_KEYS = frozenset(
    "default defaults value values name type id key it this true false none null".split()
)
_SCOPE_STOPWORDS = frozenset(
    "configuration config configs default defaults option options setting settings value values "
    "key keys the and for with table column columns reference parameter parameters param params "
    "flag flags variable variables environment env usage example examples overview introduction "
    "api cli command commands field fields spec type types name names general common basic "
    "advanced other more how use using set setup".split()
)
_STOP_GAP = (
    r"(?!(?:when|if|which|that|and|or|but|unless|while|because|is|are|was|"
    r"no|not|never)\b)"
)
_KEY = r"`(?P<key>-{0,2}[A-Za-z_][\w.-]*)`"
_SECONDS = {
    "ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "millisecond": 1e-3, "milliseconds": 1e-3,
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "week": 604800, "weeks": 604800,
}  # fmt: skip
_BYTES = {
    "b": (1,), "byte": (1,), "bytes": (1,),
    "k": (1000, 1024), "kb": (1000, 1024), "kilobyte": (1000, 1024), "kilobytes": (1000, 1024),
    "ki": (1024,), "kib": (1024,),
    "m": (1000**2, 1024**2), "mb": (1000**2, 1024**2),
    "megabyte": (1000**2, 1024**2), "megabytes": (1000**2, 1024**2),
    "mi": (1024**2,), "mib": (1024**2,),
    "g": (1000**3, 1024**3), "gb": (1000**3, 1024**3),
    "gigabyte": (1000**3, 1024**3), "gigabytes": (1000**3, 1024**3),
    "gi": (1024**3,), "gib": (1024**3,),
    "t": (1000**4, 1024**4), "tb": (1000**4, 1024**4),
    "terabyte": (1000**4, 1024**4), "terabytes": (1000**4, 1024**4),
    "ti": (1024**4,), "tib": (1024**4,),
}  # fmt: skip
_UNIT_WORDS = r"(?:" + "|".join(sorted({*_SECONDS, *_BYTES}, key=len, reverse=True)) + r")"
# A bare number may group its thousands: "(default 3,000)" is 3000, not 3, and may carry a unit word.
_BARE_NUMBER = r"-?\d{1,3}(?:,\d{3})+(?:\.\d+)?(?!,?\d)|-?\d[\w.]*%?"
_VALUE = (
    rf"(?:`(?P<code>[^`]+)`"
    rf"|(?P<bare>(?:{_BARE_NUMBER})(?:\s+{_UNIT_WORDS}\b)?|true|false|none|null|nil)\b)"
)
_GAP = rf"(?:\s+{_STOP_GAP}[\w-]+){{0,2}}"
_PROSE = [
    re.compile(_KEY + _GAP + r"\s+defaults?\s+to\s+" + _VALUE, re.I),
    re.compile(
        _KEY + _GAP + r"\s*\(\s*defaults?(?:\s+(?:is|to|value))?\s*[:=]?\s*" + _VALUE + r"\s*[),;]",
        re.I,
    ),
    re.compile(_KEY + r"\s*[,;]\s*defaults?(?:\s+(?:is|to))?\s*[:=]?\s*" + _VALUE, re.I),
    re.compile(r"\bthe\s+default(?:\s+value)?\s+(?:of|for)\s+" + _KEY + r"\s+is\s+" + _VALUE, re.I),
    re.compile(r"\bdefault\s+" + _KEY + r"\s+is\s+" + _VALUE, re.I),
    re.compile(_KEY + r"'s\s+default(?:\s+value)?\s+is\s+" + _VALUE, re.I),
    re.compile(_KEY + r"\s+(?:is|=)\s+(?:set\s+to\s+)?" + _VALUE + r"\s+by\s+default", re.I),
    re.compile(r"\bby\s+default,?\s+" + _KEY + r"\s+is\s+(?:set\s+to\s+)?" + _VALUE, re.I),
]
_CONFIG_BLOCKS = frozenset({"toml", "ini", "cfg", "yaml", "yml", "conf", "properties"})
_CONFIG_LINE_RE = re.compile(
    r"^\s*(?P<key>[A-Za-z_][\w.-]*)\s*[=:]\s*(?P<val>[^#]+?)\s*#\s*(?P<comment>.*)$"
)
# The default a comment gives itself: "default: 3", "the default is `small`", "(default 3)". An
# unquoted word counts only when nothing follows it: "default: see the list" gives no value.
_COMMENT_DEFAULT_RE = re.compile(
    r"\bdefaults?\b(?:\s+value)?\s*(?P<says>[:=]|\b(?:is|to)\b)?\s*"
    r"(?:[\"'`](?P<quoted>[^\"'`]+)[\"'`]"
    rf"|(?P<literal>-?\d(?:[^\s;()]*[^\s;(),.])?(?:\s+{_UNIT_WORDS}\b)?|(?:true|false|none|null|nil)\b)"
    r"|(?P<word>[\w./~-]*[\w/~-])(?=[,;)]|\.?\s*$))?",
    re.I,
)
_BARE_LITERAL_RE = re.compile(r"^(?:-?\d[\w.]*%?|true|false|none|null|nil)$", re.I)
_KEY_RE = re.compile(r"^-{0,2}[A-Za-z_][\w.-]*$")

_EMPTY = frozenset({"", "none", "null", "nil", "undefined", "[]", "{}", "empty", "unset"})
_TRUE = frozenset({"true", "yes", "on", "enabled", "enable"})
_FALSE = frozenset({"false", "no", "off", "disabled", "disable"})

_SKIP_CODE_RE = re.compile(
    r"(^|/)(node_modules|vendor|third_party|testdata|fixtures?|tests?|__tests__|examples?|"
    r"samples?|docs?|site|website|e2e)/"
)
_TEST_FILE_RE = re.compile(
    r"(_test\.go|_test\.py|(^|/)test_[^/]*\.py|(^|/)conftest\.py|\.(test|spec)\.[cm]?[jt]sx?)$"
)
_PROJECT_MARKERS = frozenset(
    {"go.mod", "package.json", "pyproject.toml", "setup.py", "Cargo.toml", "Chart.yaml",
     "pom.xml", "build.gradle", "build.gradle.kts"}
)  # fmt: skip
_MAX_BYTES = 1_000_000


# --- data -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ValueClaim:
    statement: Statement
    key: str  # as written, without leading dashes ("max_retries", "image.tag", "PORT")
    value: str  # as written, unquoted
    form: str  # "table" | "prose" | "config" | "url"
    flag: bool = False  # written as --flag
    command: str = ""  # for "url": the subcommand that serves it ("serve")

    @property
    def name(self) -> str:
        """What the code binds: a flag is its whole name (``web.search.max-limit``), a key path
        its last part (``image.tag`` is ``tag`` under ``image``)."""
        return self.key if self.flag else self.key.rsplit(".", 1)[-1]

    @property
    def kind(self) -> str:
        if self.flag:
            return "flag"
        if re.fullmatch(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+", self.key):
            return "env"
        return "path" if "." in self.key else "name"


@dataclass(frozen=True)
class Binding:
    name: str  # the code's spelling ("max_retries", "max-retries", "Timeout", "PORT")
    file: str
    line: int
    text: str
    value: str  # unquoted literal as the code writes it ("30s" for 30 * time.Second)
    kind: BindingKind
    owner: str = ""  # class / struct / function / chart that holds it
    path: tuple[str, ...] = ()  # full key path, for values.yaml


@dataclass(frozen=True)
class ValueVerdict:
    claim: ValueClaim
    supported: bool
    evidence: Binding
    confidence: str = "high"
    sites: int = 1


# --- the documentation side -------------------------------------------------------------------


def value_claims(statements: list[Statement]) -> list[ValueClaim]:
    """Every explicit ``(name, default)`` pair the documentation states."""
    from glowfin.drift.mentions import about_the_past

    claims: list[ValueClaim] = []
    for statement in statements:
        if statement.columns:
            claims += _table_claims(statement)
        elif statement.block is None:
            if not about_the_past(statement):
                claims += _prose_claims(statement)
        elif statement.block in _CONFIG_BLOCKS:
            claims += _config_claims(statement)
    return [c for c in claims if _usable(c)]


# "Run `tool serve`, then open http://localhost:8000": the port the command listens on unless
# told otherwise, i.e. its --port flag's default.
_LOCAL_URL_RE = re.compile(r"\b(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]):(\d{2,5})\b")
_PORT_GIVEN_RE = re.compile(
    r"--port\b|(?<![\w-])-p\s*\d|--(?:bind|addr|address|listen|http-port|web\.listen-address)\b|"
    r"\bPORT\s*=|\b\d{2,5}:\d{2,5}\b",
    re.IGNORECASE,
)


def served_port_claims(statements: list[Statement], project: Project) -> list[ValueClaim]:
    """``tool serve`` with a local URL in the same line or sentence and no port given: a
    claim that ``serve``'s ``--port`` defaults to the URL's port."""
    from glowfin.drift.mentions import mentions

    claims: list[ValueClaim] = []
    for statement in statements:
        ports = set(_LOCAL_URL_RE.findall(statement.text))
        if len(ports) != 1 or _PORT_GIVEN_RE.search(statement.text):
            continue
        commands = {
            m.lookup
            for m in mentions(statement, project)
            if m.kind == "subcommand" and m.program and project.owns(m.program.split()[0])
        }
        if len(commands) == 1:
            claims.append(ValueClaim(statement, "port", ports.pop(), "url", True, commands.pop()))
    return claims


def _usable(claim: ValueClaim) -> bool:
    name = claim.name
    if len(name) < 2 or name.lower() in _GENERIC_KEYS and "." not in claim.key:
        return False
    value = claim.value
    if not value or len(value) > 120 or re.search(r"[<>{}$]|\.\.\.", value.strip()):
        return False
    if re.search(r"\s", value.strip()) and _unit_readings(value) is None:
        return False
    return (
        "," not in value
        or value.startswith(("[", "("))
        or bool(
            re.fullmatch(
                rf"-?\d{{1,3}}(?:,\d{{3}})+(?:\.\d+)?(?:\s*{_UNIT_WORDS})?",
                value.strip(),
                re.I,
            )
        )  # 3,000 or 10,000 ms
    )


def _table_claims(statement: Statement) -> list[ValueClaim]:
    context = statement.context
    header = context.rsplit("columns:", 1)[-1].split(",") if "columns:" in context else []
    names = [h.strip().lower() for h in header]
    index = next((i for i, n in enumerate(names) if n in _DEFAULT_COLUMNS), None)
    if index is None or index == 0 or index >= len(statement.columns):
        return []
    col0 = statement.columns[0].strip()
    spans = re.findall(r"`([^`]+)`", col0)
    if len(spans) > 1 and all(s.startswith("-") for s in spans):
        spans = [max(spans, key=len)]  # `-n`, `--namespace`
    if not spans and names[0] in {"key", "parameter"} and _KEY_RE.match(col0):
        spans = [col0]
    if len(spans) != 1 or not _KEY_RE.match(spans[0].strip()):
        return []
    key = spans[0].strip()
    cell = statement.columns[index].strip()
    inner = re.fullmatch(r"`([^`]+)`", cell)
    if inner:
        raw = inner.group(1)
    elif _BARE_LITERAL_RE.match(cell):
        raw = cell
    else:
        return []  # prose such as "provider default" or "see values.yaml" is not a literal
    return [ValueClaim(statement, key.lstrip("-"), _unquote(raw), "table", key.startswith("-"))]


# A definition bullet: "- `NAME`: what it is (default: `v`)". The default is the term's, not
# that of another name the description mentions.
_TERM_RE = re.compile(
    r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?`(?P<term>-{0,2}[A-Za-z_][\w.-]*)`\s*(?::|-|\u2013)\s"
)
_TERM_DEFAULT_RE = re.compile(
    r"(?:\(\s*|[.;]\s+|^)defaults?(?:\s+(?:is|to|value))?\s*[:=]?\s*" + _VALUE + r"\s*(?:[),;.]|$)",
    re.I,
)


def _prose_claims(statement: Statement) -> list[ValueClaim]:
    term = _TERM_RE.match(statement.text)
    if term:
        key = term.group("term")
        rest = statement.text[term.end() :]
        found = list(_TERM_DEFAULT_RE.finditer(rest))
        if len(found) != 1:  # none, or several defaults in one description: not one claim
            return []
        match = found[0]
        raw = match.group("code") or (match.group("bare") or "").rstrip(".,;:")
        return [ValueClaim(statement, key.lstrip("-"), _unquote(raw), "prose", key.startswith("-"))]
    claims: list[ValueClaim] = []
    seen: set[str] = set()
    for pattern in _PROSE:
        for match in pattern.finditer(statement.text):
            key = match.group("key")
            if key in seen:
                continue
            seen.add(key)
            raw = match.group("code") or match.group("bare") or ""
            raw = raw.rstrip(".,;:") if match.group("bare") else raw
            claims.append(
                ValueClaim(statement, key.lstrip("-"), _unquote(raw), "prose", key.startswith("-"))
            )
    return claims


def _config_claims(statement: Statement) -> list[ValueClaim]:
    match = _CONFIG_LINE_RE.match(statement.text)
    default = _COMMENT_DEFAULT_RE.search(match.group("comment")) if match else None
    if not match or not default:
        return []
    quoted, literal, word = default.group("quoted", "literal", "word")
    otherwise = word or "" if default.group("says") else match.group("val")
    raw = quoted or literal or otherwise
    return [ValueClaim(statement, match.group("key"), _unquote(raw), "config")]


# --- reading values ---------------------------------------------------------------------------


def _unquote(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'`":
        return text[1:-1]
    return text


def _fmt(number: float) -> str:
    return str(int(number)) if number == int(number) else f"{number:.6g}"


def _number(text: str) -> float | None:
    cleaned = text.replace("_", "")
    if re.fullmatch(r"-?\d{1,3}(,\d{3})+(\.\d+)?", cleaned):
        cleaned = cleaned.replace(",", "")
    if not re.fullmatch(r"-?(\d+\.?\d*|\.\d+)(e-?\d+)?", cleaned):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def readings(raw: str) -> set[str]:
    """Every comparable reading of a literal: ``"30s"`` reads as 30 seconds, 30 and 30000 ms."""
    text = _unquote(raw).strip()
    low = text.lower().rstrip("/") if len(text) > 1 else text.lower()
    if low in _EMPTY:
        return {"<empty>"}
    if low in _TRUE:
        return {"true"}
    if low in _FALSE:
        return {"false"}
    out = {low}
    number = _number(low)
    if number is not None:
        out.add(_fmt(number))
        return out
    if low.endswith("%") and _number(low[:-1]) is not None:
        value = _number(low[:-1]) or 0.0
        return out | {_fmt(value), _fmt(value / 100)}
    compact = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", low)
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([a-zµ]+)", compact)
    if parts and "".join(f"{n}{u}" for n, u in parts) == compact.replace(" ", ""):
        if all(u in _SECONDS for _, u in parts):
            seconds = sum(float(n) * _SECONDS[u] for n, u in parts)
            out |= {_fmt(seconds), _fmt(seconds * 1000), f"{_fmt(seconds)}s"}
        if len(parts) == 1:
            n, unit = parts[0]
            out.add(_fmt(float(n)))  # the unit is in the name: timeout_seconds = 30
            out |= {_fmt(float(n) * f) for f in _BYTES.get(unit, ())}
    return out


def _unit_readings(raw: str) -> set[str] | None:
    """Return canonical unit-converted readings if ``raw`` carries known units, else ``None``."""
    text = _unquote(raw).strip()
    low = text.lower().rstrip("/") if len(text) > 1 else text.lower()
    compact = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", low)
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([a-zµ]+)", compact)
    if not parts or "".join(f"{n}{u}" for n, u in parts) != compact.replace(" ", ""):
        return None
    converted: set[str] = set()
    if all(u in _SECONDS for _, u in parts):
        seconds = sum(float(n) * _SECONDS[u] for n, u in parts)
        converted.add(f"{_fmt(seconds)}s")
    if len(parts) == 1:
        n, unit = parts[0]
        converted |= {f"{_fmt(float(n) * f)}b" for f in _BYTES.get(unit, ())}
    return converted or None


def _name_unit(name: str) -> str | None:
    """Infer a unit from a setting name suffix like ``ttl_minutes`` or ``maxSizeMB``."""
    snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name.lstrip("-"))
    suffix = re.split(r"[-_]", snake)[-1].lower()
    if len(suffix) >= 2 and (suffix in _SECONDS or suffix in _BYTES):
        return suffix
    return None


def agree(documented: str, code: str) -> bool:
    doc_units = _unit_readings(documented)
    code_units = _unit_readings(code)
    if doc_units is not None and code_units is not None:
        return bool(doc_units & code_units)
    return bool(readings(documented) & readings(code))


def is_unset(code: str) -> bool:
    """``None``, ``""``, ``0`` and empty collections: the real default is decided elsewhere."""
    return bool(readings(code) & {"<empty>", "0"})


# --- the code side ----------------------------------------------------------------------------


def norm(name: str) -> str:
    return re.sub(r"[-_]", "", name.lstrip("-").lower())


def _spellings(name: str) -> set[str]:
    snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name.lstrip("-")).lower()
    return {snake, snake.replace("_", "-"), snake.replace("_", ""), name.lstrip("-").lower()}


def _words(text: str) -> set[str]:
    split = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    return {w for w in re.findall(r"[a-z]{3,}", split.lower()) if w not in _SCOPE_STOPWORDS}


@dataclass
class ValueIndex:
    """Default bindings in the code, for the names the claims mention."""

    by_name: dict[str, list[Binding]] = field(default_factory=dict)
    charts: dict[str, list[Binding]] = field(default_factory=dict)  # chart dir -> values.yaml
    projects: set[str] = field(default_factory=set)  # sub-project folders
    chart_commented: dict[str, set[tuple[str, ...]]] = field(default_factory=dict)
    chart_template_keys: dict[str, set[tuple[str, ...]]] = field(default_factory=dict)
    chart_deps: dict[str, set[str]] = field(default_factory=dict)

    @classmethod
    def build(cls, root: Path, tree: Tree, claims: list[ValueClaim]) -> ValueIndex:
        index = cls()
        index.projects = {
            str(PurePosixPath(f).parent)
            for f in tree.files
            if PurePosixPath(f).name in _PROJECT_MARKERS
            and "/" in f
            and not _SKIP_CODE_RE.search("/" + f)
        }
        if not claims:
            return index
        wanted = {norm(c.name) for c in claims}
        spellings = {s for c in claims for s in _spellings(c.name) if len(s) > 1}
        finder = re.compile(
            "|".join(re.escape(s) for s in sorted(spellings, key=len, reverse=True))
        )
        for rel, text in code_texts(root, tree):
            scanner = _scanner(rel)
            if scanner is None or not finder.search(text.lower()):
                continue
            try:
                for binding in scanner(rel, text):
                    if norm(binding.name) in wanted:
                        index.by_name.setdefault(norm(binding.name), []).append(binding)
            except (RecursionError, ValueError, SyntaxError) as exc:  # a pathological file: skip it
                logger.debug("Couldn't scan %s: %s", rel, exc)
        index._resolve(root, tree)
        chart_dirs = {
            str(PurePosixPath(f).parent)
            for f in tree.files
            if PurePosixPath(f).name == "Chart.yaml"
        }
        wanted_charts = [
            chart
            for chart in sorted(chart_dirs)
            if any(c.statement.doc_file.startswith(f"{chart}/") for c in claims)
            and f"{chart}/values.yaml" in tree.files
        ]
        if wanted_charts:
            rewritten = _rewritten_paths(root, tree)
            for chart in wanted_charts:
                values_rel = f"{chart}/values.yaml"
                index.charts[chart] = [
                    b
                    for b in _helm_values(root, f"{chart}/values.yaml", chart)
                    if not _release_managed(b.path, rewritten)
                ]
                index.chart_commented[chart] = _helm_commented_keys(root, values_rel)
                index.chart_template_keys[chart] = _helm_template_keys(root, tree, chart)
                index.chart_deps[chart] = _helm_dependencies(root, f"{chart}/Chart.yaml")
        return index

    def project_of(self, doc_file: str) -> str:
        best = ""
        for project in self.projects:
            if doc_file.startswith(f"{project}/") and len(project) > len(best):
                best = project
        return best

    def _resolve(self, root: Path, tree: Tree) -> None:
        """Replace defaults that name a Go constant with the constant's literal, looked up in
        the binding's own package (or, for ``pkg.Name``, in packages called ``pkg``); defaults
        that can't be resolved to a single literal are dropped."""
        refs = {
            (b.file, b.value.removeprefix(_REF))
            for bindings in self.by_name.values()
            for b in bindings
            if b.value.startswith(_REF)
        }
        if not refs:
            return
        go_files: dict[str, list[str]] = {}
        for rel in tree.files:
            if rel.endswith(".go") and not _TEST_FILE_RE.search(rel):
                if not _SKIP_CODE_RE.search("/" + rel):
                    go_files.setdefault(str(PurePosixPath(rel).parent), []).append(rel)
        constants: dict[str, dict[str, set[str]]] = {}

        def package(folder: str) -> dict[str, set[str]]:
            if folder not in constants:
                found: dict[str, set[str]] = {}
                for rel in go_files.get(folder, []):
                    try:
                        text = repo_file(root, rel).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    for name, value in _go_constants(text).items():
                        found.setdefault(name, set()).add(value)
                constants[folder] = found
            return constants[folder]

        resolved: dict[tuple[str, str], str] = {}
        for file, ident in refs:
            qualifier, _, name = ident.rpartition(".")
            if qualifier:
                folders = [f for f in go_files if PurePosixPath(f).name == qualifier]
            else:
                folders = [str(PurePosixPath(file).parent)]
            values = {v for folder in folders[:5] for v in package(folder).get(name, ())}
            if len(values) == 1:
                resolved[(file, ident)] = values.pop()
        for key, bindings in list(self.by_name.items()):
            kept = []
            for b in bindings:
                if b.value.startswith(_REF):
                    value = resolved.get((b.file, b.value.removeprefix(_REF)))
                    if value is None:
                        continue
                    b = replace(b, value=value)
                kept.append(b)
            if kept:
                self.by_name[key] = kept
            else:
                del self.by_name[key]

    def candidates(self, claim: ValueClaim) -> tuple[list[Binding], bool, bool]:
        """The bindings a claim is compared with, whether a heading or path pinned them down,
        and whether they lie outside the docs' own sub-project."""
        doc = claim.statement.doc_file
        kind = claim.kind
        kinds: set[str] = {
            "flag": {"flag"},
            "env": {"env", "const"},
        }.get(kind, {"field", "flag", "const", "param"})
        pool = [b for b in self.by_name.get(norm(claim.name), []) if b.kind in kinds]
        for chart, bindings in self.charts.items():
            if doc.startswith(f"{chart}/") and kind in {"path", "name"}:
                parts = tuple(claim.key.split("."))
                hits = [b for b in bindings if b.path[-len(parts) :] == parts]
                if hits:
                    return hits, True, False
        foreign = False
        project = self.project_of(doc)
        if project:
            near = [b for b in pool if b.file.startswith(f"{project}/")]
            foreign = bool(pool) and not near
            pool = near or pool
        if claim.form == "url":
            # Only the serving command's own --port, or the project's one and only --port.
            owned = [b for b in pool if b.owner and _words(claim.command) & _words(b.owner)]
            if owned:
                return owned, True, foreign
            return (pool if len(pool) == 1 else []), False, foreign
        heading = claim.statement.context.split("columns:", 1)[0]
        words = _words(heading)
        if kind == "path":
            words |= _words(" ".join(claim.key.split(".")[:-1]))
        owned = [b for b in pool if b.owner and words & _words(b.owner)]
        if owned:
            return owned, True, foreign
        return pool, False, foreign

    def missing_helm_key(self, claim: ValueClaim) -> Binding | None:
        """A Helm README table key that doesn't exist in that chart's values.yaml."""
        if claim.form != "table" or claim.kind not in {"path", "name"}:
            return None
        doc = claim.statement.doc_file
        chart = max(
            (c for c in self.charts if doc.startswith(f"{c}/")),
            key=len,
            default="",
        )
        if not chart:
            return None
        bindings = self.charts[chart]
        if not bindings:
            return None
        parts = tuple(claim.key.split("."))
        if _release_managed(parts, set()):
            return None
        if any(b.path[-len(parts) :] == parts for b in bindings):
            return None
        # 1. Parent of other keys in values.yaml (e.g. ports.web.transport) or under an empty {} / None
        if any(
            (len(b.path) > len(parts) and b.path[: len(parts)] == parts)
            or (
                len(b.path) < len(parts)
                and b.path == parts[: len(b.path)]
                and b.value in {"{}", "None"}
            )
            for b in bindings
        ):
            return None
        # 2. Dependency key declared in Chart.yaml or requirements.yaml
        if parts[0] in self.chart_deps.get(chart, set()):
            return None
        # 3. Commented out in values.yaml (including nested commented-out blocks)
        if parts in self.chart_commented.get(chart, set()):
            return None
        # 4. Only read by templates/ (.Values.<key> or a parent prefix)
        tmpl_keys = self.chart_template_keys.get(chart, set())
        if any(parts[:i] in tmpl_keys for i in range(1, len(parts) + 1)):
            return None
        return Binding(
            claim.name,
            f"{chart}/values.yaml",
            1,
            "",
            "<missing>",
            "values",
            PurePosixPath(chart).name,
            parts,
        )


def code_texts(root: Path, tree: Tree) -> Iterator[tuple[str, str]]:
    """The path and text of each file of the project's own code: no tests, examples or docs."""
    for rel in sorted(tree.files):
        if _scanner(rel) is None and PurePosixPath(rel).suffix not in EXTENSION_LANGUAGES:
            continue
        if _SKIP_CODE_RE.search("/" + rel) or _TEST_FILE_RE.search(rel):
            continue
        try:
            path = repo_file(root, rel)
            if path.stat().st_size <= _MAX_BYTES:
                yield rel, path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue


Scanner = Callable[[str, str], Iterator["Binding"]]


def _scanner(rel: str) -> Scanner | None:
    name = PurePosixPath(rel).name
    suffix = PurePosixPath(rel).suffix
    if suffix == ".py":
        return _python
    if suffix == ".go":
        return _go
    if suffix == ".rs":
        return _rust
    if suffix == ".rb":
        return _ruby
    if suffix in {".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx"}:
        return _javascript
    if suffix in {".sh", ".bash", ".zsh"} or name in {"Makefile", "GNUmakefile", "makefile"}:
        return _shell
    if (
        suffix == ".mk"
        or name.startswith(("Dockerfile", "Containerfile"))
        or suffix == ".dockerfile"
    ):
        return _shell
    return None


# Python --------------------------------------------------------------------------------------


def _py_literal(node: ast.AST | None) -> str | None:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and not isinstance(node.value, bytes):
        value = node.value
        if value is None:
            return "None"
        if isinstance(value, bool):
            return "true" if value else "false"
        if value is Ellipsis:
            return None
        return str(value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = _py_literal(node.operand)
        return f"-{inner}" if inner is not None and _number(inner) is not None else None
    if isinstance(node, ast.Call) and _call_name(node) in {"Path", "PurePath", "PurePosixPath"}:
        return _py_literal(node.args[0]) if len(node.args) == 1 else None
    if isinstance(node, ast.Call) and _call_name(node) == "timedelta" and not node.args:
        total = 0.0
        for kw in node.keywords:
            raw = _py_literal(kw.value)
            unit = {"seconds": 1, "minutes": 60, "hours": 3600, "days": 86400}.get(kw.arg or "")
            if raw is None or unit is None or _number(raw) is None:
                return None
            total += (_number(raw) or 0.0) * unit
        return f"{_fmt(total)}s"
    return None


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _call_path(node: ast.Call) -> str:
    parts: list[str] = []
    func: ast.AST = node.func
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if isinstance(func, ast.Name):
        parts.append(func.id)
    return ".".join(reversed(parts))


def _kw(node: ast.Call, name: str) -> ast.AST | None:
    return next((k.value for k in node.keywords if k.arg == name), None)


def _py_field_default(value: ast.AST) -> str | None:
    if isinstance(value, ast.Call) and _call_name(value) in {"Field", "field", "ib", "attrib"}:
        if _kw(value, "default_factory") is not None or _kw(value, "factory") is not None:
            return None
        default = _kw(value, "default")
        if default is None and _call_name(value) == "Field" and value.args:
            default = value.args[0]
        return _py_literal(default)
    return _py_literal(value)


def _option_names(call: ast.Call) -> list[str]:
    return [
        a.value
        for a in call.args
        if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.startswith("-")
    ]


def _python(rel: str, text: str) -> Iterator[Binding]:
    text = text.removeprefix("\ufeff")
    module = ast.parse(text)
    lines = split_lines(text)

    def at(node: ast.AST) -> tuple[int, str]:
        line = getattr(node, "lineno", 1)
        return line, lines[line - 1].strip() if 0 < line <= len(lines) else ""

    for stmt in module.body:  # module constants: DEFAULT_TIMEOUT = 30, MAX_RETRIES = 3
        target, value = _assignment(stmt)
        if target and value is not None and re.fullmatch(r"_?[A-Z][A-Z0-9_]*", target):
            literal = _py_literal(value)
            if literal is not None:
                line, src = at(stmt)
                stripped = re.sub(r"^_?DEFAULT_|_DEFAULT$", "", target)
                for name in {target.lstrip("_"), stripped}:
                    yield Binding(name, rel, line, src, literal, "const")
    for node in ast.walk(module):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                target, value = _assignment(item)
                if not target or value is None or target.startswith("_"):
                    continue
                literal = _py_field_default(value)
                if literal is not None:
                    line, src = at(item)
                    yield Binding(target, rel, line, src, literal, "field", node.name)
        elif isinstance(node, ast.Call):
            yield from _py_call(rel, node, at)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from _py_params(rel, node, at)


def _assignment(node: ast.AST) -> tuple[str, ast.AST | None]:
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id, node.value
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
        if isinstance(target, ast.Name):
            return target.id, node.value
    return "", None


def _py_call(
    rel: str, node: ast.Call, at: Callable[[ast.AST], tuple[int, str]]
) -> Iterator[Binding]:
    name = _call_name(node)
    path = _call_path(node)
    if name in {"add_argument", "option", "add_option"}:  # argparse, click, optparse
        names = _option_names(node)
        flags = [f for f in names if f.startswith("--")] or names
        literal = _py_literal(_kw(node, "default"))
        if literal is not None:
            line, src = at(node)
            for flag in flags:
                yield Binding(flag.lstrip("-"), rel, line, src, literal, "flag")
    elif path.endswith(("getenv", "environ.get", "environ.setdefault")) and len(node.args) >= 2:
        key = node.args[0]
        literal = _py_literal(node.args[1])
        if isinstance(key, ast.Constant) and isinstance(key.value, str) and literal is not None:
            line, src = at(node)
            yield Binding(key.value, rel, line, src, literal, "env")


def _py_params(
    rel: str, node: ast.FunctionDef | ast.AsyncFunctionDef, at: Callable[[ast.AST], tuple[int, str]]
) -> Iterator[Binding]:
    locate = at
    args = node.args
    positional = args.posonlyargs + args.args
    pairs = list(
        zip(positional[len(positional) - len(args.defaults) :], args.defaults, strict=True)
    )
    pairs += [(a, d) for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d]
    public = not node.name.startswith("_") or node.name == "__init__"
    for arg, default in pairs:
        option = _typer_option(arg, default)
        if option is not None:
            names, literal = option
            if literal is not None:
                line, src = locate(arg)
                for flag in names or [arg.arg.replace("_", "-")]:
                    yield Binding(flag.lstrip("-"), rel, line, src, literal, "flag", node.name)
            continue
        literal = _py_literal(default)
        if public and literal is not None and arg.arg not in {"self", "cls"}:
            line, src = locate(arg)
            yield Binding(arg.arg, rel, line, src, literal, "param", node.name)


def _typer_option(arg: ast.arg, default: ast.AST) -> tuple[list[str], str | None] | None:
    """``x: int = typer.Option(30, "--x")`` or ``x: Annotated[int, typer.Option()] = 30``."""
    if isinstance(default, ast.Call) and _call_name(default) in {"Option", "Argument"}:
        names = [n for n in _option_names(default) if n.startswith("--")]
        first: ast.AST | None = default.args[0] if default.args else None
        if first is None or (isinstance(first, ast.Constant) and str(first.value).startswith("-")):
            first = _kw(default, "default")
        return names, _py_literal(first)
    annotation = arg.annotation
    if (
        isinstance(annotation, ast.Subscript)
        and getattr(annotation.value, "id", getattr(annotation.value, "attr", "")) == "Annotated"
        and isinstance(annotation.slice, ast.Tuple)
    ):
        for meta in annotation.slice.elts[1:]:
            if isinstance(meta, ast.Call) and _call_name(meta) in {"Option", "Argument"}:
                names = [n for n in _option_names(meta) if n.startswith("--")]
                return names, _py_literal(default)
    return None


# Go ------------------------------------------------------------------------------------------

_GO_FLAG_RE = re.compile(
    r"\.(?:Bool|String|Int|Int8|Int16|Int32|Int64|Uint|Uint8|Uint16|Uint32|Uint64|Float32|"
    r"Float64|Duration|StringSlice|StringArray|IntSlice)(?P<var>Var)?(?P<p>P)?\("
)
_GO_STRUCT_RE = re.compile(r"^\s*type\s+(\w+)\s+struct\b")
_GO_FIELD_RE = re.compile(r"^\s*(\w+)\s+[^`/]*`([^`]*)`")
_GO_MARKER_RE = re.compile(r"^\s*//\s*\+(?:kubebuilder:)?default(?::value)?=(.+?)\s*$")
_GO_TAG_RE = re.compile(r'\b(json|yaml|toml|mapstructure|env|envconfig|long|koanf):"([\w.-]+)')
_GO_DEFAULT_TAG_RE = re.compile(r'\bdefault:"([^"]*)"')
_GO_CONST_RE = re.compile(
    r"^\s*(?:const\s+)?((?:Default|default)[A-Z]\w*)\s*(?:[\w.]+\s*)?=\s*(.+?)\s*(?://.*)?$"
)
_GO_ENV_RE = re.compile(
    r"\b(?!(?:Set|set|Unset|unset)[Ee]nv)(?:\w+\.)?\w*[Ee]nv\w*\(\s*\"([A-Z][A-Z0-9_]*)\"\s*,\s*"
    r"([^,()]+?)\s*\)"
)
_GO_DURATION_RE = re.compile(
    r"^(?:(\d+(?:\.\d+)?)\s*\*\s*)?time\.(Nanosecond|Microsecond|Millisecond|Second|Minute|Hour)$"
)
_GO_UNITS = {
    "Nanosecond": "ns", "Microsecond": "us", "Millisecond": "ms", "Second": "s", "Minute": "m",
    "Hour": "h",
}  # fmt: skip


def _go_literal(raw: str) -> str | None:
    text = raw.strip()
    duration = _GO_DURATION_RE.match(text)
    if duration:
        return f"{duration.group(1) or 1}{_GO_UNITS[duration.group(2)]}"
    if re.fullmatch(r'"(?:[^"\\]|\\.)*"|`[^`]*`', text):
        return text[1:-1]
    if text in {"true", "false", "nil"} or _number(text) is not None:
        return text
    return None


# A default the code names rather than writes (``DefaultTLSMaxVersion``): resolved to the
# literal of the constant it names, in the same Go package (see ``ValueIndex.build``).
_REF = "\0ref:"
_GO_IDENT_RE = re.compile(r"(?:[a-z]\w*\.)?[A-Za-z_]\w*")
_GO_ENV_CALL_RE = re.compile(r"(?:\w+\.)?\w*[Ee]nv\w*\(\s*\"[A-Z][A-Z0-9_]*\"\s*,")
_GO_CHAIN_RE = re.compile(
    r"\b(?:Flag|\w+Flag)\(\s*(?:\w+\s*,\s*)?\"(?P<name>[\w.-]+)\"\s*,[^\n]*?\)\s*"
    r"(?:\.\s*[A-Z]\w*\([^()\n]*\)\s*)*\.\s*Default\(\s*\"(?P<value>(?:[^\"\\\\]|\\\\.)*)\"\s*\)"
)
_GO_FLAG_STRUCT_RE = re.compile(r"&?\w+\.\w*Flag\{([^{}]{0,1500})\}")


def _go_default(raw: str) -> str | None:
    """A Go default argument as a literal, a reference to a constant, or None (an
    expression). An environment helper's own default counts: ``env.StringFromEnv("X", "v")``."""
    text = raw.strip()
    literal = _go_literal(text)
    if literal is not None:
        return literal
    call = _GO_ENV_CALL_RE.match(text)
    if call and text.endswith(")"):
        args = _split_args(text, text.index("(") + 1)
        if args and len(args) >= 2:
            return _go_default(args[1])
        return None
    if _GO_IDENT_RE.fullmatch(text) and text not in {"true", "false", "nil", "iota"}:
        return _REF + text
    return None


def _go_constants(text: str) -> dict[str, str]:
    """A Go file's constants and variables with literal values (in blocks too)."""
    out: dict[str, str] = {}
    for match in _GO_ASSIGN_RE.finditer(text):
        literal = _go_literal(match.group(2))
        if literal is not None:
            out.setdefault(match.group(1), literal)
    return out


_GO_ASSIGN_RE = re.compile(
    r"^\s*(?:const\s+|var\s+)?([A-Za-z_]\w*)\s*(?:[\w.\[\]*]+\s*)?=\s*(.+?)\s*(?://.*)?$",
    re.MULTILINE,
)


def _split_args(text: str, start: int) -> list[str] | None:
    """The top-level, comma-separated arguments of the call whose ``(`` ends at ``start``."""
    depth, quote, current, args = 1, "", [], []
    for i in range(start, min(len(text), start + 2000)):
        ch = text[i]
        if quote:
            current.append(ch)
            if ch == quote and text[i - 1] != "\\":
                quote = ""
            continue
        if ch in "\"'`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                args.append("".join(current).strip())
                return [a for a in args if a]
        elif ch == "," and depth == 1:
            args.append("".join(current).strip())
            current = []
            continue
        current.append(ch)
    return None


def _go(rel: str, text: str) -> Iterator[Binding]:
    lines = split_lines(text)
    starts = [0]
    for text_line in lines:
        starts.append(starts[-1] + len(text_line) + 1)

    def line_of(offset: int) -> int:
        lo, hi = 0, len(starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1

    for match in _GO_FLAG_RE.finditer(text):
        args = _split_args(text, match.end())
        if not args:
            continue
        if match.group("var"):
            args = args[1:]
        if len(args) < 3 or not re.fullmatch(r'"[\w.-]+"', args[0]):
            continue
        rest = args[2:] if match.group("p") else args[1:]
        value = _go_default(rest[0]) if len(rest) >= 2 else None
        if value is not None:
            at = line_of(match.start())
            yield Binding(args[0].strip('"'), rel, at, lines[at - 1].strip(), value, "flag")
    # kingpin and kong-style chains: a.Flag("config.file", "...").Default("prometheus.yml")
    for match in _GO_CHAIN_RE.finditer(text):
        at = line_of(match.start())
        value = match.group("value").replace('\\"', '"')
        yield Binding(match.group("name"), rel, at, lines[at - 1].strip(), value, "flag")
    # urfave/cli: &cli.IntFlag{Name: "port", Value: 8080, ...}
    for match in _GO_FLAG_STRUCT_RE.finditer(text):
        body = match.group(1)
        flag_name = re.search(r'\bName:\s*"([\w.-]+)"', body)
        value_match = re.search(r"\bValue:\s*([^,\n}]+)", body)
        if flag_name and value_match:
            value = _go_default(value_match.group(1))
            if value is not None:
                at = line_of(match.start() + body.find("Value:") + 1)
                yield Binding(flag_name.group(1), rel, at, lines[at - 1].strip(), value, "flag")
    owner = ""
    pending: tuple[str, int] | None = None
    for number, line in enumerate(lines, start=1):
        struct = _GO_STRUCT_RE.match(line)
        if struct:
            owner, pending = struct.group(1), None
            continue
        marker = _GO_MARKER_RE.match(line)
        if marker:
            pending = (marker.group(1), number)
            continue
        if line.strip().startswith("//"):
            continue
        field_match = _GO_FIELD_RE.match(line)
        if field_match:
            tags = dict(_GO_TAG_RE.findall(field_match.group(2)))
            names = {field_match.group(1), *tags.values()}
            tag_default = _GO_DEFAULT_TAG_RE.search(field_match.group(2))
            raw = pending[0] if pending else tag_default.group(1) if tag_default else None
            if raw is not None and not raw.startswith(("{", "[")):
                value = _unquote(raw)
                for name in names:
                    yield Binding(name, rel, number, line.strip(), value, "field", owner)
                for key in ("env", "envconfig"):
                    if key in tags:
                        yield Binding(tags[key], rel, number, line.strip(), value, "env", owner)
        pending = None
        const = _GO_CONST_RE.match(line)
        if const:
            literal = _go_literal(const.group(2))
            if literal is not None:
                name = re.sub(r"^[Dd]efault", "", const.group(1))
                yield Binding(name, rel, number, line.strip(), literal, "const")
        for env in _GO_ENV_RE.finditer(line):
            value = _go_default(env.group(2))
            if value is not None:
                yield Binding(env.group(1), rel, number, line.strip(), value, "env")


# Rust ----------------------------------------------------------------------------------------

_RUST_ATTR_RE = re.compile(r"#\[(?:arg|clap|structopt)\((.*)\)\]")
_RUST_FIELD_RE = re.compile(r"^\s*(?:pub(?:\([\w ]+\))?\s+)?(\w+)\s*:")


def _rust(rel: str, text: str) -> Iterator[Binding]:
    lines = split_lines(text)
    pending: dict[str, str] = {}
    pending_line = 0
    for number, line in enumerate(lines, start=1):
        attr = _RUST_ATTR_RE.search(line)
        if attr:
            body = attr.group(1)
            default = re.search(r'default_value(?:_t)?\s*=\s*("(?:[^"\\]|\\.)*"|[\w.-]+)', body)
            if default:
                pending["default"] = default.group(1)
                pending_line = number
            for key in ("long", "env"):
                found = re.search(rf'\b{key}\s*=\s*"([\w.-]+)"', body)
                if found:
                    pending[key] = found.group(1)
            continue
        if line.strip().startswith(("#[", "///", "//")):
            continue
        field_match = _RUST_FIELD_RE.match(line)
        if field_match and "default" in pending:
            value = _unquote(pending["default"])
            name = pending.get("long") or field_match.group(1).replace("_", "-")
            src = lines[pending_line - 1].strip()
            yield Binding(name, rel, pending_line, src, value, "flag")
            if "env" in pending:
                yield Binding(pending["env"], rel, pending_line, src, value, "env")
        pending = {}

    yield from _rust_defaults(rel, text, lines)


_RUST_IMPL_DEFAULT_RE = re.compile(r"^\s*impl(?:<[^>]*>)?\s+Default\s+for\s+(\w+)")
_RUST_INIT_RE = re.compile(r"^\s*(\w+)\s*:\s*(.+?),?\s*(?://.*)?$")
_RUST_WRAP_RE = re.compile(
    r"^(?:String::from|PathBuf::from|Some)\((.+)\)$|^(.+?)\.(?:into|to_string|to_owned)\(\)$"
)


def _rust_literal(raw: str) -> str | None:
    text = raw.strip().rstrip(",").strip()
    for _ in range(3):
        wrapped = _RUST_WRAP_RE.match(text)
        if not wrapped:
            break
        text = (wrapped.group(1) or wrapped.group(2)).strip()
    if re.fullmatch(r'"(?:[^"\\]|\\.)*"', text):
        return text[1:-1]
    if text in {"true", "false", "None"}:
        return text
    number = re.sub(r"_(?=\d)|(?<=\d)(?:u8|u16|u32|u64|usize|i32|i64|f32|f64)$", "", text)
    return number if _number(number) is not None else None


def _rust_defaults(rel: str, text: str, lines: list[str]) -> Iterator[Binding]:
    """``impl Default for Config { fn default() -> Self { Self { port: 8080, ... } } }``: the
    fields of the struct literal, three braces deep (nested literals are left out)."""
    i = 0
    while i < len(lines):
        impl = _RUST_IMPL_DEFAULT_RE.match(lines[i])
        if not impl:
            i += 1
            continue
        owner, depth, opened = impl.group(1), 0, False
        j = i
        while j < len(lines):
            code = lines[j].split("//", 1)[0]
            if depth == 3:
                init = _RUST_INIT_RE.match(code)
                value = _rust_literal(init.group(2)) if init else None
                if init and value is not None:
                    yield Binding(
                        init.group(1), rel, j + 1, lines[j].strip(), value, "field", owner
                    )
            depth += code.count("{") - code.count("}")
            opened = opened or "{" in code
            if opened and depth <= 0:
                break
            j += 1
        i = j + 1


# Ruby ----------------------------------------------------------------------------------------

_RUBY_ENV_RE = re.compile(
    r"ENV(?:\[\s*['\"]([A-Z][A-Z0-9_]*)['\"]\s*\]\s*\|\||\.fetch\(\s*['\"]([A-Z][A-Z0-9_]*)['\"]\s*,)"
    r"\s*('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|-?\d[\d_.]*|true|false)"
)


def _ruby(rel: str, text: str) -> Iterator[Binding]:
    for number, line in enumerate(split_lines(text), start=1):
        for match in _RUBY_ENV_RE.finditer(line):
            name = match.group(1) or match.group(2)
            yield Binding(name, rel, number, line.strip(), _unquote(match.group(3)), "env")


# JavaScript / TypeScript ---------------------------------------------------------------------

_JS_OPTION_RE = re.compile(
    r"\.option\(\s*(['\"`])([^'\"`]+)\1\s*,\s*(['\"`])(?:[^'\"`\\]|\\.)*\3\s*,\s*"
    r"([^,()]+?)\s*\)"
)
_JS_ENV_RE = re.compile(
    r"process\.env(?:\.([A-Z][A-Z0-9_]*)|\[\s*['\"]([A-Z][A-Z0-9_]*)['\"]\s*\])\s*(?:\?\?|\|\|)\s*"
    r"('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|-?\d[\d_.]*|true|false)"
)


def _javascript(rel: str, text: str) -> Iterator[Binding]:
    for number, line in enumerate(split_lines(text), start=1):
        for match in _JS_OPTION_RE.finditer(line):
            long = re.search(r"--([\w-]+)", match.group(2))
            raw = match.group(4).strip()
            if long and (re.fullmatch(r"(['\"`]).*\1", raw) or _number(raw) is not None
                         or raw in {"true", "false"}):  # fmt: skip
                yield Binding(long.group(1), rel, number, line.strip(), _unquote(raw), "flag")
        for match in _JS_ENV_RE.finditer(line):
            name = match.group(1) or match.group(2)
            yield Binding(name, rel, number, line.strip(), _unquote(match.group(3)), "env")


# Shell, Make, Docker -------------------------------------------------------------------------

_SH_DEFAULT_RE = re.compile(r"\$\{([A-Z][A-Z0-9_]*):?[-=]([^}]*)\}")
_MAKE_DEFAULT_RE = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*\?=\s*(.*?)\s*(?:#.*)?$")
_DOCKER_RE = re.compile(r"^\s*(?:ARG|ENV)\s+([A-Z][A-Z0-9_]*)[= ]\s*(\S+)\s*$")


def _shell(rel: str, text: str) -> Iterator[Binding]:
    for number, line in enumerate(split_lines(text), start=1):
        if line.lstrip().startswith("#"):
            continue
        for match in _SH_DEFAULT_RE.finditer(line):
            raw = _unquote(match.group(2))
            if "$" not in raw and "`" not in raw:
                yield Binding(match.group(1), rel, number, line.strip(), raw, "env")
        for regex in (_MAKE_DEFAULT_RE, _DOCKER_RE):
            assigned = regex.match(line)
            if assigned and "$" not in assigned.group(2):
                yield Binding(
                    assigned.group(1), rel, number, line.strip(), _unquote(assigned.group(2)), "env"
                )


# Helm values.yaml ----------------------------------------------------------------------------

_RELEASE_KEYS = frozenset(
    {"image", "images", "tag", "digest", "repository", "registry", "pullpolicy", "appversion",
     "version"}
)  # fmt: skip
_YQ_PATH_RE = re.compile(r"\.([A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*)+)\s*=")


def _rewritten_paths(root: Path, tree: Tree) -> set[str]:
    """Dotted paths that build scripts set with ``yq`` (``.chart.image.tag = "..."``): values the
    release process rewrites, so the docs describe the released value, not the one in git."""
    found: set[str] = set()
    for rel in tree.files:
        name = PurePosixPath(rel).name
        if not (
            name in {"Makefile", "GNUmakefile", "makefile"}
            or name.endswith((".mk", ".sh", ".bash"))
            or rel.startswith(".github/workflows/")
        ):
            continue
        try:
            text = repo_file(root, rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "yq" in text:
            found.update(_YQ_PATH_RE.findall(text))
    return found


def _release_managed(path: tuple[str, ...], rewritten: set[str]) -> bool:
    if any(part.lower() in _RELEASE_KEYS for part in path):
        return True  # image references and versions are stamped by the release pipeline
    dotted = ".".join(path)
    return any(dotted.endswith(r) or r.endswith(dotted) for r in rewritten)


def _helm_values(root: Path, rel: str, chart: str) -> Iterator[Binding]:
    import yaml  # PyYAML: only needed for charts

    try:
        node = yaml.compose(repo_file(root, rel).read_text(encoding="utf-8", errors="replace"))
    except (yaml.YAMLError, OSError) as exc:
        logger.debug("Couldn't read %s: %s", rel, exc)
        return
    lines = split_lines(repo_file(root, rel).read_text(encoding="utf-8", errors="replace"))
    owner = PurePosixPath(chart).name

    def walk(current: yaml.Node | None, path: tuple[str, ...]) -> Iterator[Binding]:
        if isinstance(current, yaml.MappingNode):
            if not current.value and path:
                line = current.start_mark.line + 1
                src = lines[line - 1].strip() if 0 < line <= len(lines) else ""
                yield Binding(path[-1], rel, line, src, "{}", "values", owner, path)
            for key_node, value_node in current.value:
                if isinstance(key_node, yaml.ScalarNode):
                    yield from walk(value_node, (*path, str(key_node.value)))
        elif isinstance(current, yaml.SequenceNode) and path:
            value = "[]" if not current.value else "[...]"
            line = current.start_mark.line + 1
            src = lines[line - 1].strip() if 0 < line <= len(lines) else ""
            yield Binding(path[-1], rel, line, src, value, "values", owner, path)
        elif isinstance(current, yaml.ScalarNode) and path:
            tag = current.tag.rsplit(":", 1)[-1]
            value = {"null": "None", "bool": str(current.value).lower()}.get(tag, current.value)
            line = current.start_mark.line + 1
            src = lines[line - 1].strip() if 0 < line <= len(lines) else ""
            yield Binding(path[-1], rel, line, src, str(value), "values", owner, path)

    yield from walk(node, ())


_COMMENTED_KEY_RE = re.compile(r"^(\s*)# ?(\s*)([A-Za-z_][\w-]*)\s*:")
_ACTIVE_KEY_RE = re.compile(r"^(\s*)([A-Za-z_][\w-]*)\s*:")
_TEMPLATE_VALUE_RE = re.compile(r"\.Values\.([A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*)*)")


def _helm_commented_keys(root: Path, rel: str) -> set[tuple[str, ...]]:
    """Keys commented out in values.yaml (e.g. ``# foo:`` or ``#   bar: baz``)."""
    try:
        lines = repo_file(root, rel).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return set()
    found: set[tuple[str, ...]] = set()
    stack: list[tuple[int, str]] = []
    for line in lines:
        active = _ACTIVE_KEY_RE.match(line)
        commented = _COMMENTED_KEY_RE.match(line)
        match = active or commented
        if not match:
            continue
        indent, key = sum(map(len, match.groups()[:-1])), match.groups()[-1]
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, key))
        if commented:
            found.add(tuple(k for _, k in stack))
    return found


def _helm_template_keys(root: Path, tree: Tree, chart: str) -> set[tuple[str, ...]]:
    """Key paths referenced as ``.Values.<path>`` under ``{chart}/templates/``."""
    prefix = f"{chart}/templates/"
    found: set[tuple[str, ...]] = set()
    for rel in tree.files:
        if not rel.startswith(prefix):
            continue
        try:
            text = repo_file(root, rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in _TEMPLATE_VALUE_RE.finditer(text):
            found.add(tuple(match.group(1).split(".")))
    return found


def _helm_dependencies(root: Path, chart_yaml: str) -> set[str]:
    """Dependency names and aliases declared in ``Chart.yaml`` or ``requirements.yaml``."""
    import yaml

    deps: set[str] = set()
    req_yaml = str(PurePosixPath(chart_yaml).with_name("requirements.yaml"))
    for rel in (chart_yaml, req_yaml):
        try:
            data = yaml.safe_load(
                repo_file(root, rel).read_text(encoding="utf-8", errors="replace")
            )
        except (yaml.YAMLError, ValueError, OSError):
            continue
        if not isinstance(data, dict):
            continue
        for entry in data.get("dependencies") or ():
            if isinstance(entry, dict):
                name = entry.get("alias") or entry.get("name")
                if isinstance(name, str) and name:
                    deps.add(name)
    return deps


# --- verdicts ---------------------------------------------------------------------------------


def is_specific(claim: ValueClaim) -> bool:
    """A name precise enough to point at one binding without a heading: ``max_retries``,
    ``maxRetries``, ``--flag``, ``ENV_VAR``, ``a.b``; not ``timeout`` or ``port``."""
    name = claim.name
    return (
        claim.kind in {"flag", "env"}
        or bool(re.search(r"[_-]|[a-z][A-Z]", name))
        or len(name) >= 12
    )


def with_name_unit(name: str, value: str) -> str:
    """``value`` with the unit ``name`` implies when it is a bare number: ``ttl_hours``, 24."""
    if _unit_readings(value) is None and _number(value.strip().lower()) is not None:
        unit = _name_unit(name)
        if unit is not None:
            return f"{value}{unit}"
    return value


def check_values(claims: list[ValueClaim], index: ValueIndex) -> list[ValueVerdict]:
    """A verdict for each claim the code binds a default to (see the module docstring)."""
    verdicts: list[ValueVerdict] = []
    for claim in claims:
        pool, pinned, foreign = index.candidates(claim)
        if not pool:
            missing = index.missing_helm_key(claim)
            if missing is not None:
                verdicts.append(ValueVerdict(claim, False, missing, "high", 0))
            continue
        match = next(
            (
                b
                for b in pool
                if agree(claim.value, b.value)
                or agree(claim.value, with_name_unit(b.name, b.value))
            ),
            None,
        )
        if match is not None:
            verdicts.append(ValueVerdict(claim, True, match, "high", len(pool)))
            continue
        first = pool[0]
        if foreign or any(is_unset(b.value) or b.value == "[...]" for b in pool):
            continue
        if not all(agree(first.value, b.value) for b in pool[1:]):
            continue  # the code itself has several defaults for this name
        if not pinned and (not is_specific(claim) or claim.kind == "path"):
            continue
        kinds = {b.kind for b in pool}
        files = {b.file for b in pool}
        # A plain name the docs don't write as a flag, matched only by a flag: weaker.
        loose = claim.kind == "name" and kinds == {"flag"} and not pinned
        strong = "param" not in kinds and (pinned or len(files) == 1) and not loose
        if claim.form == "url" and not pinned:
            strong = False  # the URL may be another service's; only the command's own is sure
        verdicts.append(
            ValueVerdict(claim, False, first, "high" if strong else "medium", len(pool))
        )
    return verdicts
