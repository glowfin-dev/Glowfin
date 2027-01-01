"""Zero-token drift check 1: names and files the docs mention that the code removed.

Documentation goes stale most often by naming something the code renamed or removed: a
function, a flag, a subcommand, an environment variable, a Make target, a package script, a
file. This check reads the mentions in code formatting (:mod:`glowfin.drift.mentions`) and
reports one only with evidence (:mod:`glowfin.drift.history`):

1. **absent now**: not a word in any tracked file that isn't documentation (so a name kept in a
   Makefile, a CI file, a YAML manifest or a struct tag still counts as existing);
2. **removed**: a word in the project's own files at an earlier commit on ``HEAD``'s
   first-parent history; the commit that removed it is found and shown;
3. **owned** (for high confidence): just before the removal, the project *defined* it (a
   ``def``/``func``/``class``, a struct field or JSON tag, a flag definition, an environment
   read, a Make target, a ``package.json`` script). A name the project only *used* (a call into
   someone else's library) is reported at low confidence, since the docs may well be about that
   library.

Names that never existed here (placeholders, other tools' flags, other projects' APIs) have no
history and are never reported.

A command or a prefixed environment variable of the project's own can also go stale while its
word stays (in help texts, in a Dockerfile that still sets it): those are reported, at medium
confidence, when an earlier commit definitely defined it and nothing today possibly does (see
"definitions gone while the word stays" below).
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from glowfin.drift.docset import CURRENT_ROLES, DocRole, is_doc_path
from glowfin.drift.mentions import Mention, mentions
from glowfin.languages import CODE_SUFFIXES, any_suffix

if TYPE_CHECKING:
    from glowfin.drift.docset import Tree
    from glowfin.drift.history import History, Removal
    from glowfin.drift.project import Project
    from glowfin.drift.statements import Statement

Confidence = Literal["high", "medium", "low"]
CONFIDENCE_ORDER: dict[str, int] = {"low": 0, "medium": 1, "high": 2}

_ENV_READ_RE = re.compile(
    r"getenv|LookupEnv|environ|env::var|env!|process\.env|ENV\[|ENV\.fetch|System\.getenv|"
    r"envvar|env_var|EnvVar|envVar|os\.Getenv|envconfig|\benv\b|Env\(|getEnv|import\.meta\.env|"
    r"AliasChoices|validation_alias",
    re.IGNORECASE,
)
_DEF_KEYWORDS = (
    r"def|class|func|fn|function|sub|type|struct|enum|interface|trait|module|macro_rules!|const|"
    r"let|var|val|static|record|object|typedef|union|namespace|package|alias"
)
_MAKEFILE_RE = re.compile(r"(^|/)(Makefile|makefile|GNUmakefile|[^/]+\.mk)$")


@dataclass(frozen=True)
class Evidence:
    """Why a reference is reported: the commit that removed it and where it was before."""

    commit: str | None = None  # full sha; None for uncommitted changes
    date: str | None = None
    subject: str | None = None
    before: tuple[tuple[str, int, str], ...] = ()  # (file, line, text) just before the removal
    defined: bool = False  # the project defined it (vs only used it)
    read_from_env: bool = False  # an environment variable, not a constant or a setting
    published: bool = False  # the commit is on the remote's branch (a forge link to it works)

    def to_dict(self) -> dict[str, object]:
        return {
            "commit": self.commit,
            "date": self.date,
            "subject": self.subject,
            "before": [list(b) for b in self.before],
            "defined": self.defined,
            "read_from_env": self.read_from_env,
            "published": self.published,
        }


@dataclass(frozen=True)
class StaleReference:
    statement: Statement
    kind: str
    name: str  # as the docs write it
    suggestion: str | None
    confidence: Confidence = "high"
    evidence: Evidence = field(default_factory=Evidence)
    program: str | None = None

    @property
    def reason(self) -> str:
        what = {
            "identifier": f"`{self.name}` is no longer in the code",
            "flag": f"`{self.program or 'the program'}` no longer has the flag `{self.name}`",
            "subcommand": f"`{self.program or 'the program'}` no longer has the command "
            f"`{self.name.split()[-1]}`",
            "env": f"The code no longer reads `{self.name}`"
            if self.evidence.read_from_env
            else f"`{self.name}` is no longer in the code",
            "make": f"The Makefile no longer has the target `{self.name.split()[-1]}`",
            "script": f"`package.json` no longer has the script `{self.name.split()[-1]}`",
            "path": f"`{self.name}` no longer exists",
        }.get(self.kind, f"`{self.name}` is gone")
        e = self.evidence
        if e.commit:
            when = f"; it was removed in {e.commit[:9]} ({e.date}, “{_short(e.subject or '')}”)"
        else:
            when = "; it was removed in uncommitted changes"
        hint = f" It is now `{self.suggestion}`." if self.suggestion else ""
        if self.kind == "path" and self.suggestion:
            hint = f" It moved to `{self.suggestion}`."
        return f"{what}{when}.{hint}"


def _short(text: str, limit: int = 72) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def check_references(
    statements: list[Statement],
    project: Project,
    history: History,
    tree: Tree,
    roles: dict[str, DocRole] | None = None,
) -> list[StaleReference]:
    """Every mention in ``statements`` of something the code removed (see the module docstring)."""
    roles = roles or {}
    own = _doc_definitions(statements)
    found = [
        m
        for s in statements
        for m in mentions(s, project)
        if not (m.kind == "path" and _readers_file(m, roles.get(s.doc_file), tree))
    ]
    words = {v for m in found if m.kind != "path" for v in _variants(m)}
    present = history.present_now(words)

    absent: list[Mention] = []
    path_candidates: dict[Mention, list[str]] = {}
    for m in found:
        if m.kind == "path":
            options = _path_options(m, tree)
            if not options:
                continue
            if not _path_exists(options, tree):
                absent.append(m)
                path_candidates[m] = options
    # Paths the ignore files cover are build outputs or local files (``./configure``,
    # ``target/release/rg``, ``.env``): not being in git is how they are meant to be.
    ignored = history.ignored(p for ps in path_candidates.values() for p in ps)
    for m, options in list(path_candidates.items()):
        if any(o in ignored for o in options):
            absent.remove(m)
            del path_candidates[m]
    # A flag whose spelling is gone while a variable of the same words remains
    # (``--resource-name`` renamed, ``resourceName`` kept): stale if the flag was a literal.
    respelled: set[Mention] = set()
    env_sources: tuple[set[str], set[str]] | None = None
    for m in found:
        if m.kind == "path":
            continue
        if m.kind == "make" and project.make_target_exists(m.lookup):
            continue
        elif m.kind == "script" and m.lookup in project.scripts:
            continue
        elif not any(v in present for v in _variants(m)):
            if m.kind == "env":
                if env_sources is None:
                    env_sources = _env_prefixes(history)
                if _derived_env(m, history, *env_sources, declared=True):
                    continue
            absent.append(m)
        elif m.kind == "flag" and "-" in m.lookup and m.lookup not in present:
            absent.append(m)
            respelled.add(m)

    lingering = _lingering(found, set(absent), project, history)
    kinds: dict[str, set[str]] = {}
    for m in lingering:
        kinds.setdefault(m.lookup, set()).add(m.kind)
    gone = {m.lookup for m in absent if m.kind != "path"}
    history.expect(gone | set(kinds))  # one pass over history's files for both searches
    removed = history.removals(gone)
    removed_paths = history.path_removals({p for ps in path_candidates.values() for p in ps})
    undefined = history.definition_removals(kinds, _defines(kinds))

    out: list[StaleReference] = []
    seen: set[tuple[str, int, str]] = set()
    for m in absent + lingering:
        removal: Removal | None
        suggestion: str | None
        if m in lingering:
            # The word stays (help texts, a Dockerfile that still sets the variable), but
            # nothing defines it since this commit.
            removal = undefined.get(m.lookup)
            if removal is None:
                continue
            defined, suggestion = True, _suggestion(m, removal.renamed_to)
        elif m.kind == "path":
            removal = next(
                (removed_paths[p] for p in path_candidates[m] if p in removed_paths), None
            )
            suggestion = removal.renamed_to if removal else None
            defined = removal is not None
        else:
            removal = removed.get(m.lookup)
            if removal is None:
                continue
            if m.kind == "identifier" and m.lookup.lower() in own.get(m.statement.doc_file, ()):
                # The doc's own example defines it ("simple_page = Blueprint(...)"): only drift
                # if the project's source, not just an example app, had it.
                if not any(_in_source(path) for path, _, _ in removal.before):
                    continue
            defined = _defined(m, removal.before)
            if m.kind == "flag" and not m.attributed and not defined:
                continue  # no program named and never defined here: another tool's flag
            if m in respelled and (
                not _literal_flag(m, removal.before) or _derived_flag(m, history)
            ):
                continue  # the flag comes from the variable's name (clap, typer): still there
            suggestion = _suggestion(m, removal.renamed_to)
        if removal is None:
            continue
        doc = m.statement.doc_file
        key = (doc, m.statement.line, m.lookup)
        if key in seen:
            continue
        seen.add(key)
        env_only = m.kind == "env" and not _owned(m, removal.before)
        confidence = _confidence(m, defined, roles.get(doc, DocRole.CURRENT), project, env_only)
        if m in respelled and removal.renamed_to is None and confidence == "high":
            # The literal went away without a visible rename: perhaps now derived from the
            # variable (``#[arg(long)] resource_name``), so a person should look.
            confidence = "medium"
        if m in lingering and confidence == "high":
            confidence = "medium"  # the word is still there: a person should look
        commit = removal.commit
        out.append(
            StaleReference(
                m.statement,
                m.kind,
                m.shown,
                suggestion,
                confidence,
                Evidence(
                    commit.sha if commit else None,
                    commit.date if commit else None,
                    commit.subject if commit else None,
                    tuple(_shown_lines(m, removal.before, m in lingering)),
                    defined,
                    m.kind == "env" and _env_read(m, removal.before),
                    bool(commit and history.published(commit.sha)),
                ),
                m.program,
            )
        )
    return out


# Names an example in the doc itself defines: "simple_page = Blueprint(...)", "def show():".
_DOC_DEF_RE = re.compile(
    r"\b(?:def|class|func|fn|function|type|struct|enum|interface|trait|const|let|var|val|"
    r"module|macro|sub)\s+\*?([A-Za-z_]\w*)|^\s*([A-Za-z_]\w*)\s*(?::[^=]+)?:?=(?!=)"
)


def _doc_definitions(statements: list[Statement]) -> dict[str, set[str]]:
    """Per doc file, the names its own code examples define: those are the example's, not the
    project's, so their absence from the code is not drift."""
    out: dict[str, set[str]] = {}
    for s in statements:
        if s.block is None:
            continue
        for match in _DOC_DEF_RE.finditer(s.text):
            out.setdefault(s.doc_file, set()).add((match.group(1) or match.group(2)).lower())
    return out


# Files every project may have. Named on their own in user-facing docs ("add this to your
# `.pre-commit-config.yaml`"), they mean the reader's project, not this repository.
_COMMON_FILES = frozenset(
    {
        ".travis.yml", ".gitlab-ci.yml", ".circleci", "appveyor.yml", "azure-pipelines.yml",
        "jenkinsfile", ".drone.yml", ".pre-commit-config.yaml", ".pre-commit-hooks.yaml",
        ".golangci.yml", ".golangci.yaml", ".eslintrc", ".eslintrc.js", ".eslintrc.json",
        ".eslintrc.cjs", "eslint.config.js", "eslint.config.mjs", ".prettierrc",
        ".prettierrc.json", "prettier.config.js", "tsconfig.json", "jsconfig.json",
        ".editorconfig", ".gitignore", ".gitattributes", ".dockerignore", ".npmrc", ".nvmrc",
        ".python-version", ".tool-versions", "renovate.json", ".flake8", "setup.cfg", "tox.ini",
        "mypy.ini", "pytest.ini", "ruff.toml", ".ruff.toml", ".rubocop.yml", "rustfmt.toml",
        "clippy.toml", "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
        "pnpm-workspace.yaml", "pyproject.toml", "setup.py", "requirements.txt",
        "requirements-dev.txt", "pipfile", "pipfile.lock", "poetry.lock", "uv.lock",
        "cargo.toml", "cargo.lock", "go.mod", "go.sum", "gemfile", "gemfile.lock", "pom.xml",
        "build.gradle", "build.gradle.kts", "settings.gradle", "makefile", "cmakelists.txt",
        "dockerfile", "docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml",
        "_config.yml", "mkdocs.yml", "book.toml", "hugo.toml", "netlify.toml", "vercel.json",
        "vite.config.js", "vite.config.ts", "webpack.config.js", "babel.config.js", ".babelrc",
        ".env", ".envrc", ".env.example", "readme.md", "license", "changelog.md",
        "codeowners", "dependabot.yml",
    }
)  # fmt: skip
_CONTRIBUTOR_DIRS = frozenset(
    "developer developers development dev devel contributing contributors contributor "
    "internals hacking maintainers maintainer".split()
)
_CONTRIBUTOR_STEMS = frozenset(
    "contributing development developing hacking agents claude maintainers building build "
    "install releasing release".split()
)


def _readers_file(m: Mention, role: DocRole | None, tree: Tree) -> bool:
    """A well-known project file named on its own in a doc written for the project's users."""
    path = m.lookup.removeprefix("./").strip("/")
    if "/" in path or path.lower() not in _COMMON_FILES:
        return False
    doc = m.statement.doc_file
    parts = doc.lower().split("/")
    stem = posixpath.splitext(parts[-1])[0]
    if role in {DocRole.PROCESS, DocRole.AGENT} or stem in _CONTRIBUTOR_STEMS:
        return False
    if any(p in _CONTRIBUTOR_DIRS for p in parts[:-1]):
        return False
    folder = posixpath.dirname(doc)
    if folder and not re.search(r"(^|/)(docs?|documentation|site|website|guides?)(/|$)", folder):
        # A README next to the code it describes (web/ui/README.md): about this repository.
        if any(f"{folder}/{marker}" in tree.files for marker in _PROJECT_MARKERS):
            return False
    return True


def _variants(m: Mention) -> list[str]:
    """Spellings of a name that count as the same in the code (``dry-run``, ``dry_run``,
    ``dryRun``)."""
    name = m.lookup
    out = [name]
    if m.kind in {"flag", "subcommand", "script", "make"}:
        parts = re.split(r"[-_]", name)
        out += ["_".join(parts), "-".join(parts), parts[0] + "".join(p.title() for p in parts[1:])]
    if m.kind == "identifier" and re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+){2,}", name):
        # Metric-style names are assembled: namespace + subsystem + name, and client libraries
        # add _total, _count, _sum, _bucket. Any tail of two or more parts counts.
        bare = re.sub(r"_(total|count|sum|bucket|created|info|seconds_total)$", "", name)
        parts = bare.split("_")
        out += ["_".join(parts[i:]) for i in range(len(parts) - 1)]
    return list(dict.fromkeys(v for v in out if v))


def _path_options(m: Mention, tree: Tree) -> list[str]:
    """Where a path in a doc may point: from the repository root, from the doc's folder, and
    from the root of the sub-project the doc is in."""
    path = m.lookup.strip("/")
    doc_dir = posixpath.dirname(m.statement.doc_file)
    options = [path]
    if doc_dir:
        options.append(posixpath.normpath(posixpath.join(doc_dir, path)))
        if not path.startswith(".."):
            parts = doc_dir.split("/")
            parts = doc_dir.split("/")
            for i in range(len(parts), 0, -1):
                base = "/".join(parts[:i])
                if any(f"{base}/{marker}" in tree.files for marker in _PROJECT_MARKERS):
                    options.append(f"{base}/{path}")
                    break
    normalized = [posixpath.normpath(o) for o in options]
    return [o for o in dict.fromkeys(normalized) if o != ".." and not o.startswith("../")]


_PROJECT_MARKERS = ("go.mod", "package.json", "pyproject.toml", "Cargo.toml", "setup.py", "pom.xml")


def _path_exists(options: list[str], tree: Tree) -> bool:
    for option in options:
        if option in tree.files or option in tree.dirs:
            return True
    tail = "/" + options[0]
    return any(f.endswith(tail) for f in tree.files) or any(d.endswith(tail) for d in tree.dirs)


def _perl_env_pattern(name: str) -> re.Pattern[str]:
    """An unquoted key in Perl's %ENV hash."""
    return re.compile(rf"\$ENV\{{\s*{re.escape(name)}\s*\}}")


def _definition_patterns(m: Mention) -> list[re.Pattern[str]]:
    name = re.escape(m.lookup)
    snake = re.escape(re.sub(r"[-]", "_", m.lookup))
    flags = re.IGNORECASE
    if m.kind == "identifier":
        return [
            # declarations: def, class, func (and Go methods), type, const, ...
            re.compile(rf"\b(?:{_DEF_KEYWORDS})\s+(?:\([^)]*\)\s*)?\*?{name}\b", flags),
            re.compile(rf"^\s*{name}\s+[\*\[\]\w.]+\s*`", flags),  # Go struct field with a tag
            re.compile(
                rf"^\s*[A-Z]\w*\s+[\*\[\]\w.]+\s*`[^`]*\b(?:json|yaml):\"{name}[,\"]", flags
            ),
            re.compile(rf"(?:json|yaml|toml|xml|protobuf|mapstructure):\"{name}[,\"]", flags),
            re.compile(rf"#define\s+{name}\b", flags),
            re.compile(rf"^{name}\s*(?::[^=]+)?=(?!=)", flags),  # module-level constant
            re.compile(rf"^\s+{name}\s*:\s*[\w\[\]|., ]+=", flags),  # annotated class field
            re.compile(rf"^\s*(?:export\s+)?(?:const|let|var)\s+{name}\b", flags),
            re.compile(rf"\battr_\w+\s.*:{name}\b", flags),
            re.compile(rf"\bName:\s*\"{name}\"", flags),  # Prometheus metrics, cobra commands
            # C, C++, Java, C#: "static int name(", "CURL_EXTERN void *name(" (not calls)
            re.compile(
                r"^\s*(?!(?:return|else|case|throw|new|await|yield|delete|goto|sizeof|if|while|"
                r"for|switch|do)\b)(?:[A-Za-z_][\w:<>,\[\]]*[\s*&]+)+\**" + name + r"\s*\(",
                flags,
            ),
            re.compile(rf"\{{\{{-?\s*define\s+\"{name}\"", flags),  # Go templates
        ]
    if m.kind == "flag":
        return [
            re.compile(rf"[\"'`](?:--?)?{name}(?:[=\"'`])", flags),
            re.compile(rf"\blong\s*=\s*[\"']{name}[\"']", flags),
            re.compile(rf"\b{snake}\b.*\b(?:Option|option|arg|Arg|flag|Flag|argument)\b", flags),
        ]
    if m.kind == "subcommand":
        return [
            re.compile(rf"[\"'`]{name}[\"'`]", flags),
            re.compile(rf"\b(?:def|func|fn|function)\s+{snake}\b", flags),
            re.compile(rf"\bUse:\s*[\"']{name}\b", flags),
        ]
    if m.kind == "env":
        return [
            _perl_env_pattern(m.lookup),
            re.compile(rf"[\"'`]{name}[\"'`]", flags),
            re.compile(rf"\$\{{?{name}\b", flags),
            re.compile(rf"^\s*(?:export\s+)?{name}\s*[?:+]?=", flags),
            re.compile(rf"\bENV\s+{name}\b", flags),
        ]
    return []


def _defined(m: Mention, before: list[tuple[str, int, str]]) -> bool:
    """Whether the lines that had a name just before its removal define it (vs use it)."""
    if m.kind == "make":
        return any(
            _MAKEFILE_RE.search(path)
            and re.match(rf"^\s*(?:\.PHONY\s*:.*\b)?{re.escape(m.lookup)}\b\s*:?", text)
            for path, _, text in before
        )
    if m.kind == "script":
        return any(
            path.endswith("package.json")
            and re.search(rf"[\"']{re.escape(m.lookup)}[\"']\s*:", text)
            for path, _, text in before
        )
    return _env_read(m, before) or _owned(m, before)


def _literal_flag(m: Mention, before: list[tuple[str, int, str]]) -> bool:
    """Whether the project's source spelled the flag out (``"resource-name"``,
    ``long = "resource-name"``) rather than deriving it from a variable's name."""
    literal = _definition_patterns(m)[:2]
    return any(
        not _is_test_path(path) and any(p.search(text) for p in literal) for path, _, text in before
    )


# Declarations a command-line parser turns into a flag named after them: a clap, structopt,
# argh or bpaf struct field (``#[arg(long)] no_sources: bool``), a typer parameter, a kong
# struct field (``NoSources bool `help:"..."` ``).
_RUST_FLAG_ATTR_RE = re.compile(r"#\[(?:arg|clap|structopt|argh|bpaf|option)\s*\(")
_RUST_FIELD_END_RE = re.compile(r"[,{};]\s*(?://.*)?$")
_KONG_TAG_RE = re.compile(r"`[^`]*\b(?:help|short|default|env|enum|placeholder|negatable):\"")


def _derived_flag(m: Mention, history: History) -> bool:
    """Whether today's code still declares a flag spelled ``m`` by deriving it from a name
    (so the flag exists although its spelling appears nowhere)."""
    variants = [v for v in _variants(m) if v != m.lookup]
    for path, _, text, before in history.lines_now(variants):
        if _is_test_path(path):
            continue
        for v in variants:
            name = re.escape(v)
            if path.endswith(".rs"):
                field_re = rf"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:r#)?{name}\s*:"
                if re.match(field_re, text) and _rust_long_flag(before):
                    return True
            elif path.endswith(".py"):
                param = rf"^\s*{name}\s*:"
                if re.match(param, text) and re.search(r"typer|Option\(|Argument\(", text):
                    return True
            elif path.endswith(".go"):
                kong = rf"^\s*{name}\s+[\w\[\]*.]+\s+`"
                tagged = _KONG_TAG_RE.search(text) and "name:" not in text
                if re.match(kong, text, re.IGNORECASE) and tagged:
                    return True
    return False


def _rust_long_flag(before: list[str]) -> bool:
    """Whether the attributes right above a struct field make it a long flag named after the
    field: ``#[arg(long)]`` or ``#[arg(\n    long,\n    env = ...\n)]``, not ``long = "x"``."""
    attributes: list[str] = []
    for line in reversed(before):
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        if not attributes and _RUST_FIELD_END_RE.search(stripped) and not stripped.endswith(")]"):
            break  # the previous field: this one has no attributes
        attributes.append(stripped)
        if stripped.startswith("#["):
            if _RUST_FLAG_ATTR_RE.match(stripped):
                text = " ".join(reversed(attributes))
                return bool(re.search(r"\blong\b(?!\s*=)", text))
            attributes = []  # another attribute (#[serde], #[doc]): keep looking above it
            continue
    return False


def _owned(m: Mention, before: list[tuple[str, int, str]]) -> bool:
    patterns = _definition_patterns(m)
    if m.kind == "env":
        # An UPPER_CASE name is also a constant or a setting: "MAX_FORM_PARTS = 1000",
        # "#define CURL_MAX_WRITE_SIZE", or a key of a defaults table ("MAX_FORM_PARTS": 1000).
        name = re.escape(m.lookup)
        patterns = [
            *_definition_patterns(Mention(m.statement, "identifier", m.shown, m.lookup)),
            re.compile(rf"^\s*[\"']{name}[\"']\s*[:=]"),
        ]
    for path, _, text in before:
        if _is_test_path(path):
            continue  # tests use names; they don't define the project's API
        if any(p.search(text) for p in patterns) or _schema_key(m, path, text):
            return True
    return False


def _env_read(m: Mention, before: list[tuple[str, int, str]]) -> bool:
    """Whether the code read ``m`` from the environment (or a build file set it)."""
    if m.kind != "env":
        return False
    patterns = _definition_patterns(m)
    return any(
        not _is_test_path(path)
        and any(p.search(text) for p in patterns)
        and (
            _ENV_READ_RE.search(text)
            or re.search(r"\$\{?|^\s*(export\s+)?\w+\s*[?:+]?=|ENV\s", text)
        )
        for path, _, text in before
    )


# --- definitions gone while the word stays ---------------------------------------------------
#
# A command whose function was renamed keeps its name in help texts and docstrings; an
# environment variable the code stopped reading is still set by the Dockerfile, the compose file
# and CI. The word check above can't see either. Here the evidence is asymmetric on purpose:
# the history must show a *definite* definition (a command registration, an environment read
# in the project's source), and today's code must show *nothing that could be one*, read
# generously (any string literal, any declaration named after it, any read form at all).

# SQL files don't define commands or read environment variables.
_CODE_FILE_SUFFIXES = (CODE_SUFFIXES - {"sql"}) | {"ex", "exs", "pl", "ps1"}
_CODE_FILE_RE = re.compile(rf"\.{any_suffix(_CODE_FILE_SUFFIXES)}$")
_SHELL_FILE_RE = re.compile(r"\.(sh|bash|zsh)$")
_COMMENT_RE = re.compile(
    r"^\s*(?:#(?!\s*(?:if|ifdef|ifndef|elif|define|undef)\b)|//|/\*|\*|--|;|\(\*+(?:\s|$))"
)
_COMMAND_DIRS = frozenset({"cmd", "cmds", "command", "commands", "cli", "subcommands", "bin"})
# The most lines of today's code read for one name; a word used more than this is too common
# to tell, and counts as still defined.
_LINGER_LINES = 2000


def _lingering(
    found: list[Mention], absent: set[Mention], project: Project, history: History
) -> list[Mention]:
    """Commands of the project's programs and its own (prefixed) environment variables that
    are still words in the code, yet that nothing today could be defining."""
    candidates = [
        m
        for m in found
        if m not in absent
        and (
            (m.kind == "subcommand" and m.program and project.owns(m.program.split()[0]))
            or (m.kind == "env" and m.lookup.split("_", 1)[0] in project.prefixes)
        )
    ]
    if not candidates:
        return []
    stems: set[str] | None = None
    env_sources: tuple[set[str], set[str]] | None = None
    decided: dict[tuple[str, str, str | None], bool] = {}  # a name is often mentioned often
    out = []
    for m in candidates:
        seen = (m.kind, m.lookup, m.program)
        if seen not in decided:
            lines = history.lines_now(_variants(m), context=3, limit=_LINGER_LINES)
            if len(lines) >= _LINGER_LINES:
                decided[seen] = False
            elif m.kind == "subcommand":
                if stems is None:
                    stems = _command_file_stems(history.files_now())
                decided[seen] = not _command_maybe_defined(m, lines, stems)
            else:
                if env_sources is None:
                    env_sources = _env_prefixes(history)
                decided[seen] = not (
                    _env_maybe_read(m, lines) or _derived_env(m, history, *env_sources)
                )
        if decided[seen]:
            out.append(m)
    return out


def _parts(identifier: str) -> list[str]:
    """``newServeCmd`` -> new, serve, cmd; ``run_server`` -> run, server."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", identifier)
    return [p for p in re.split(r"[_\-]+", spaced.lower()) if p]


# Words around a command's name in what defines it: newServeCmd, cmd_serve, ServeOptions.
_COMMAND_AFFIXES = frozenset(
    "new cmd command commands sub subcommand run do exec execute handle handler main action "
    "opts options args arguments flags config impl fn func cli app".split()
)


def _named_for_command(identifier: str, wanted: list[str]) -> bool:
    """``newServeCmd``, ``serve``, ``ServeOptions`` for ``serve``; not ``serve_static``."""
    parts = _parts(identifier)
    for i in range(len(parts) - len(wanted) + 1):
        if parts[i : i + len(wanted)] == wanted:
            rest = parts[:i] + parts[i + len(wanted) :]
            if all(p in _COMMAND_AFFIXES for p in rest):
                return True
    return False


def _command_file_stems(files: list[str]) -> set[str]:
    """Command names that files in a commands folder stand for (``cmd/serve.go``,
    ``commands/run_server.py``, ``cmd/serve/main.go``)."""
    out = set()
    for path in files:
        if not _CODE_FILE_RE.search(path) or _is_test_path(path):
            continue
        parts = path.lower().split("/")
        for i, folder in enumerate(parts[:-1]):
            if folder in _COMMAND_DIRS:
                name = parts[i + 1].rsplit(".", 1)[0] if i + 2 == len(parts) else parts[i + 1]
                name = re.sub(r"^(?:cmd|command)[_-]|[_-](?:cmd|command)$", "", name)
                out.add("_".join(_parts(name)))
    return out


def _command_maybe_defined(
    m: Mention, lines: list[tuple[str, int, str, list[str]]], stems: set[str]
) -> bool:
    """Whether anything in today's code could define the command: a string literal of its name
    (outside a command line that runs it), a declaration named after it (``def serve``,
    ``newServeCmd``, a ``Serve`` enum variant), a shell ``case`` label, or a file in a commands
    folder."""
    wanted = _parts(m.lookup)
    if "_".join(wanted) in stems:
        return True
    pascal = "".join(p.title() for p in wanted)
    program = (m.program or "").split()[-1]
    # "serve", or a usage line ("serve [flags]"); not prose ("""Serve the built SPA).
    literal = re.compile(
        r"(?<![\"'\w])[\"'](?:"
        + "|".join(re.escape(v) for v in _variants(m))
        + r")(?:[\"']|\s+[\[<])"
    )
    declared = re.compile(rf"\b(?:{_DEF_KEYWORDS})\s+(?:\([^)]*\)\s*)?\*?([A-Za-z_]\w*)")
    for path, _, text, _ in lines:
        if _is_test_path(path) or _COMMENT_RE.match(text):
            continue
        if program and re.search(rf"(?<![\w-]){re.escape(program)}(?![\w-])", text):
            continue  # a command line that runs it ("glowfin serve" in a script)
        if literal.search(text):
            return True
        if any(_named_for_command(d, wanted) for d in declared.findall(text)):
            return True
        if re.match(rf"^\s*{pascal}\s*(?:[,({{]|\s+\w+\s+`|$)", text):
            return True  # an enum variant (clap, argh) or a kong command field
        if _SHELL_FILE_RE.search(path) and re.match(
            rf"^\s*[\"']?{re.escape(m.lookup)}[\"']?(?:\s*\|[^)]*)?\)", text
        ):
            return True
    return False


# How a file *sets* a variable for something else to read: .env files, Dockerfiles, compose,
# CI and Kubernetes manifests, Makefiles, shell exports. None of them is the project reading it.
def _env_setting(name: str) -> re.Pattern[str]:
    n = re.escape(name)
    return re.compile(
        rf"^\s*(?:export\s+|ENV\s+|ARG\s+|-\s+|set\s+|setenv\s+|readonly\s+|declare\s+-x\s+)?"
        rf"[\"']?{n}[\"']?\s*(?:[:?+]?=|:(?![:\w])|\s+\S)|\bENV\s+{n}\b|"
        rf"(?:^|\s)(?:-e|--env|--build-arg)[\s=][\"']?{n}=|^\s*-?\s*name:\s*[\"']?{n}[\"']?\s*$"
    )


def _env_maybe_read(m: Mention, lines: list[tuple[str, int, str, list[str]]]) -> bool:
    """Whether anything in today's code could read the variable: any line with its name that
    isn't a comment, a setting (``ENV NAME=``, ``NAME: value``, ``export NAME=``) or prose in a
    string (a help text: ``"port to listen on. Env: NAME"``), and in tests only an actual read.

    A constant named like the variable that holds another name now (``const NAME = "NAME_V2"``)
    means the code reads that other name wherever it uses the constant."""
    name = m.lookup
    setting = _env_setting(name)
    rebound = re.compile(
        rf"(?<![\w.]){re.escape(name)}\s*(?::[^=\n]+)?=\s*[\"']([A-Z][A-Z0-9_]*)[\"']"
    )
    renamed = any(
        (hit := rebound.search(text)) is not None and hit.group(1) != name
        for _, _, text, _ in lines
    )
    for path, _, text, _ in lines:
        if _COMMENT_RE.match(text):
            continue
        if _is_test_path(path):
            if _ENV_READ_RE.search(text):
                return True
            continue
        if setting.search(text) or (renamed and rebound.search(text)):
            continue
        if not _prose_or_constant(name, text, renamed):
            return True
    return False


def _prose_or_constant(name: str, text: str, renamed: bool) -> bool:
    """Whether every use of ``name`` on the line is inside a longer string (prose, not the
    name a program reads) or, when ``renamed``, the constant that holds another name now."""
    if re.search(rf"[$%][{{(]?{re.escape(name)}\b", text):
        return False  # $NAME, ${NAME}, $(NAME), %NAME%: expanded, so read
    spans = _strings(text)
    for hit in re.finditer(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text):
        inside = next((s for s in spans if s[0] <= hit.start() and hit.end() <= s[1]), None)
        if inside is None:
            if not renamed:
                return False  # an identifier: perhaps a constant holding the name
            continue
        literal = text[inside[0] : inside[1]]
        if literal.strip() == name or not re.search(r"\s", literal):
            return False  # "NAME" itself, or a key such as "NAME=" or "prefix.NAME"
    return True


def _strings(text: str) -> list[tuple[int, int]]:
    """The spans (inside the quotes) of the string literals on a line."""
    spans: list[tuple[int, int]] = []
    quote: str | None = None
    start = 0
    i = 0
    while i < len(text):
        c = text[i]
        if quote is not None:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                spans.append((start, i))
                quote = None
        elif c in "\"'`":
            quote, start = c, i + 1
        i += 1
    return spans


# Settings libraries that derive variable names from a prefix and a field or key: pydantic's
# BaseSettings (env_prefix), viper (SetEnvPrefix + AutomaticEnv), click (auto_envvar_prefix),
# envconfig, clap's #[arg(env)].
_ENV_PREFIX_WORDS = (
    "env_prefix",
    "SetEnvPrefix",
    "EnvPrefix",
    "envPrefix",
    "auto_envvar_prefix",
    "ENV_PREFIX",
    "envvar_prefix",
)


def _env_prefixes(history: History) -> tuple[set[str], set[str]]:
    """The variable prefixes the code declares (``""`` always) and the settings libraries that
    derive names without one."""
    prefixes = {""}
    for _, _, text, _ in history.lines_now(_ENV_PREFIX_WORDS, context=0):
        for literal in re.findall(r"[\"']([A-Za-z][A-Za-z0-9_]*)[\"']", text):
            if literal not in _ENV_PREFIX_WORDS:  # {'env_prefix': 'JOBS_'}: the value
                prefixes.add(literal.upper().rstrip("_") + "_")
    return prefixes, history.present_now(["BaseSettings", "AutomaticEnv", "envconfig"])


def _derived_env(
    m: Mention,
    history: History,
    prefixes: set[str],
    mechanisms: set[str],
    *,
    declared: bool = False,
) -> bool:
    """Whether the variable may be derived from a declared prefix and the name of a field or
    key that still exists (``GLOWFIN_`` + ``data_dir``), so it is read without being spelled."""
    if len(prefixes) == 1 and not mechanisms:
        return False
    for prefix in prefixes:
        if not m.lookup.startswith(prefix) or m.lookup == prefix:
            continue
        if prefix == "" and not mechanisms:
            continue
        if _field_exists(m.lookup[len(prefix) :].lower(), m.lookup, history, declared=declared):
            return True
    return False


def _field_exists(field_name: str, env: str, history: History, *, declared: bool = False) -> bool:
    """Look for a name such as ``data_dir``, ``data-dir``, ``data.dir`` or ``dataDir``
    apart from the variable's own name. With ``declared=True``, require a field annotation
    or quoted key and skip lines containing ``alias=``."""
    parts = [p for p in field_name.split("_") if p]
    camel = parts[0] + "".join(p.title() for p in parts[1:])
    name = f"(?:{'[_.-]'.join(map(re.escape, parts))}|{re.escape(camel)})"
    if declared:
        spelled = re.compile(rf"^\s*{name}\s*:(?!=)|[\"'`]{name}[\"'`,]")
    else:
        spelled = re.compile(rf"(?<![\w.-]){name}(?![\w-])")
    for path, _, text, _ in history.lines_now(["_".join(parts), camel], context=0):
        if is_doc_path(path) or _is_test_path(path) or env in text:
            continue
        if declared and "alias=" in text:
            continue
        if spelled.search(text):
            return True
    return False


def _defines(kinds: dict[str, set[str]]) -> Callable[[str, str, list[str]], bool]:
    """The strict test for :meth:`History.definition_removals`: whether a file of the project's
    source (not its tests) registers the command or reads the variable."""

    def defines(name: str, path: str, lines: list[str]) -> bool:
        if _is_test_path(path) or not _CODE_FILE_RE.search(path):
            return False
        for kind in kinds.get(name, ()):
            if kind == "subcommand" and _registers_command(name, path, lines):
                return True
            if kind == "env" and _reads_env(name, path, lines):
                return True
        return False

    return defines


_COMMAND_DECORATOR_RE = re.compile(r"^\s*@[\w.]*\b(?:command|group)\b", re.IGNORECASE)


def _registers_command(name: str, path: str, lines: list[str]) -> bool:
    """A command registration: ``add_parser("serve")``, ``.command("serve")`` (click, typer,
    commander, kingpin), ``Command::new("serve")`` (clap), ``Use: "serve"`` (cobra),
    ``Name: "serve"`` in a ``cli.Command`` (urfave), ``#[command(name = "serve")]``, a shell
    ``case`` label, or a function decorated as a command (``@app.command()`` ``def serve``)."""
    n = re.escape(name)
    q = r"[\"'`]"
    registration = re.compile(
        rf"\b(?:add_parser|add_command|AddCommand)\s*\(\s*{q}{n}{q}|"
        rf"[.@]\w*command\s*\(\s*(?:name\s*=\s*)?{q}{n}{q}|"
        rf"\b(?:Command|App|SubCommand)::(?:new|with_name)\s*\(\s*\"{n}\"|"
        rf"#\[(?:command|clap|structopt)\s*\([^\]]*\bname\s*=\s*\"{n}\"|"
        rf"\bUse:\s*{q}{n}(?:{q}|\s)|"
        rf"\bcommand\s*:\s*{q}{n}(?:{q}|\s)",
        re.IGNORECASE,
    )
    snake = re.escape(name.replace("-", "_"))
    function = re.compile(rf"^\s*(?:async\s+)?def\s+{snake}\s*\(")
    shell = _SHELL_FILE_RE.search(path)
    for i, line in enumerate(lines):
        if name.lower() not in line.lower():
            continue
        if registration.search(line):
            return True
        if re.search(rf"\bName:\s*{q}{n}{q}", line) and any(
            "Command{" in above for above in lines[max(0, i - 3) : i + 1]
        ):
            return True
        if function.match(line) and any(
            _COMMAND_DECORATOR_RE.match(above) for above in lines[max(0, i - 6) : i]
        ):
            return True
        if shell and re.match(rf"^\s*[\"']?{n}[\"']?(?:\s*\|[^)]*)?\)", line):
            return True
    return False


def _reads_env(name: str, path: str, lines: list[str]) -> bool:
    """An environment read of exactly ``name`` in source code: the quoted name with a read on
    the line or just above (``os.environ.get(\\n    "NAME"``), ``$NAME`` in a shell script, or
    a constant that names the variable (``pub const NAME: &str = "NAME";``), which the code
    reads through."""
    n = re.escape(name)
    quoted = re.compile(rf"[\"'`]{n}[\"'`]")
    named = re.compile(rf"(?<![\w.]){n}\s*(?::[^=\n]+)?=\s*[\"']{n}[\"']")
    shell = _SHELL_FILE_RE.search(path)
    perl_env = _perl_env_pattern(name)
    for i, line in enumerate(lines):
        if name not in line or _COMMENT_RE.match(line):
            continue
        if shell and re.search(rf"\$\{{?{n}\b", line):
            return True
        if named.search(line) or perl_env.search(line):
            return True
        if quoted.search(line) and any(
            _ENV_READ_RE.search(above) for above in lines[max(0, i - 2) : i + 1]
        ):
            return True
    return False


_TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|testing|testdata|test-data|e2e|integration|fixtures?|spec|__tests__|mocks?)/|"
    r"(_test\.go|_test\.py|\.test\.[jt]sx?|\.spec\.[jt]sx?|_spec\.rb|Test\.java)$|(^|/)test_[^/]+\.py$|"
    r"(^|/)(t|xt)/.*\.(pl|pm|t)$"  # Perl keeps its tests in `t/` and `xt/`
)
_SCHEMA_PATH_RE = re.compile(r"(^|/)(crds?|schemas?|openapi|api|apis)(/|\.)|\.schema\.json$", re.I)


_EXAMPLE_PATH_RE = re.compile(
    r"(^|/)(examples?|samples?|demos?|tutorials?|docs?|docs_src|site|website)/", re.IGNORECASE
)


def _in_source(path: str) -> bool:
    """The project's own source, not its tests, examples or documentation site."""
    return not _is_test_path(path) and not _EXAMPLE_PATH_RE.search(path)


def _is_test_path(path: str) -> bool:
    return bool(_TEST_PATH_RE.search(path))


def _schema_key(m: Mention, path: str, text: str) -> bool:
    """A field declared in a schema (a CRD, an OpenAPI or JSON schema): ``  name:`` there."""
    if m.kind != "identifier" or not _SCHEMA_PATH_RE.search(path):
        return False
    if not path.endswith((".yaml", ".yml", ".json")):
        return False
    return bool(re.match(rf"^\s*[\"']?{re.escape(m.lookup)}[\"']?\s*:", text, re.IGNORECASE))


def _suggestion(m: Mention, renamed: str | None) -> str | None:
    if not renamed:
        return None
    if m.kind == "flag":
        return (
            "--" + renamed.lstrip("-").replace("_", "-")
            if "_" in renamed or "-" in renamed
            else f"--{renamed}"
        )
    if m.kind == "identifier" and m.shown != m.lookup:
        prefix = m.shown.removesuffix("()")[: -len(m.lookup)]
        return prefix + renamed + ("()" if m.shown.endswith("()") else "")
    return renamed


def _confidence(
    m: Mention, defined: bool, role: DocRole, project: Project, env_only: bool = False
) -> Confidence:
    if m.kind == "path":
        level: Confidence = "high"
    elif not defined:
        level = "low"  # the project only used it: likely someone else's name
    else:
        level = "high"
    if m.kind == "flag" and not m.attributed and level == "high":
        level = "medium"
    if env_only and level == "high" and m.lookup.split("_", 1)[0] not in project.prefixes:
        # Read from the environment, without the project's prefix: perhaps a variable of a tool
        # the docs describe rather than the project's own.
        level = "medium"
    if role not in CURRENT_ROLES and level == "high":
        level = "medium"
    return level


def _shown_lines(
    m: Mention, before: list[tuple[str, int, str]], lingering: bool = False
) -> list[tuple[str, int, str]]:
    """Up to three lines to show as "where it was", definitions first (for a name that is
    still a word, the source line that defined it before anything that only sets or runs it)."""
    if m.kind in {"path"}:
        return []
    patterns = _definition_patterns(m)
    snake = re.escape(m.lookup.replace("-", "_"))

    def rank(line: tuple[str, int, str]) -> int:
        path, _, text = line
        matched = any(p.search(text) for p in patterns)
        if lingering and _CODE_FILE_RE.search(path) and not _is_test_path(path):
            if _registers_command(m.lookup, path, [text]) or _reads_env(m.lookup, path, [text]):
                return 0
            if re.search(rf"\b(?:def|func|fn|function)\s+{snake}\b", text):
                return 0
            return 1 if matched else 2
        return 1 if matched else 2

    ranked = sorted(before, key=rank)
    return [(path, line, text.strip()[:200]) for path, line, text in ranked[:3]]
