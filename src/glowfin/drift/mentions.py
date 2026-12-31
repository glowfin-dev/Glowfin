"""The names documentation mentions, typed and attributed.

Only text in code formatting is read (backtick spans and lines of shell examples): prose names
are too ambiguous. Each mention gets a kind and what to look up in the code:

* ``identifier``: ``snake_case``, ``camelCase``, ``module.attr``, ``call()`` (the last part is
  looked up);
* ``flag``: ``--dry-run`` of one of the project's own programs, from a command line
  (``kueuectl list --all``) or a span in a sentence that names the program;
* ``subcommand``: ``glowfin serve``, for the project's own programs;
* ``env``: ``UPPER_SNAKE`` names, in spans or ``VAR=value`` before a command;
* ``make``: ``make <target>`` where the project has a Makefile;
* ``script``: ``npm run <script>`` (also yarn, pnpm, bun) where it has a ``package.json``;
* ``path``: repository paths (``src/app.py``, ``./hack/run.sh``).

Mentions are left out when they can't be about this project's code as it is now:

* placeholders (``foo``, ``my-cluster``, ``<name>``, ``your_key``, ``--flag``);
* spans linking to another site (another project's API);
* sentences that talk about the past on purpose ("deprecated", "renamed to", "no longer",
  "before v1.2"), or under headings like "Migration" or "Deprecated".
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from glowfin.languages import CODE_SUFFIXES, any_suffix

if TYPE_CHECKING:
    from glowfin.drift.project import Project
    from glowfin.drift.statements import Statement

Kind = Literal["identifier", "flag", "subcommand", "env", "make", "script", "path"]

_SHELL_BLOCKS = frozenset(
    {
        "bash",
        "sh",
        "shell",
        "console",
        "zsh",
        "",
        "terminal",
        "shell-session",
        "shellsession",
        "powershell",
        "ps1",
        "pwsh",
        "cmd",
        "bat",
        "fish",
        "sh-session",
    }
)
_PROMPT_RE = re.compile(r"^\s*(?:\(\w[\w.-]*\)\s*)?(?:[\w.@-]+[:@][^\s$#>]*)?([$#>%]|PS>|>>>)\s+")
_ENV_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
# Variables that build tools, compilers and runtimes read themselves: documenting them is
# about the tool, so the project's code never needs to mention them.
_TOOL_ENV_RE = re.compile(
    r"^(?:CMAKE|PKG_CONFIG|CTEST|CPACK|GO|CGO|PYTHON|PIP|UV|NODE|NPM|YARN|PNPM|CARGO|RUSTUP|"
    r"RUSTC|RUSTDOC|DOCKER|BUILDKIT|COMPOSE|GITHUB|RUNNER|ACTIONS|GIT|SSH|GPG|HTTP|HTTPS|"
    r"SSL|LD|DYLD|XDG|LC|JAVA|GRADLE|MAVEN|ANDROID|HOMEBREW|MSYS|MINGW|VCPKG|CONAN|AWS|AZURE|"
    r"GOOGLE|GCLOUD)_"
    r"|^(?:CC|CXX|CPP|AR|LD|AS|NM|RANLIB|STRIP|OBJCOPY|CFLAGS|CXXFLAGS|CPPFLAGS|LDFLAGS|LIBS|"
    r"MAKEFLAGS|DESTDIR|PREFIX|PATH|HOME|USER|SHELL|TERM|LANG|TMPDIR|TEMP|EDITOR|PAGER|CI|"
    r"GOPATH|GOROOT|GOOS|GOARCH|GOFLAGS|GOPROXY|GOBIN|GOCACHE|GOPRIVATE|PYTHONPATH|RUSTFLAGS|"
    r"KUBECONFIG|DOCKER_HOST|NODE_ENV|NODE_OPTIONS|JAVA_HOME|DISPLAY|TZ|NO_PROXY|NO_COLOR|"
    r"ALL_PROXY|FORCE_COLOR)$"
    # CMake find-module hints: ZLIB_ROOT, OPENSSL_ROOT_DIR, ZLIB_INCLUDE_DIR, ZLIB_LIBRARY
    r"|^[A-Z][A-Z0-9]*_(?:ROOT|ROOT_DIR|DIR|INCLUDE_DIRS?|LIBRARY|LIBRARIES|LIBRARY_DIRS?|"
    r"USE_STATIC_LIBS|FOUND)$"
)
_ENV_ASSIGN_RE = re.compile(r"^([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)=")
_FLAG_RE = re.compile(r"^--[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)*$")
_IDENT_RE = re.compile(r"^[A-Za-z_][\w]*(?:(?:\.|::|#)[A-Za-z_][\w]*)*(?:\(\))?$")
_PATH_EXT_RE = re.compile(
    r"\.(md|rst|toml|ya?ml|json|jsonc|cfg|ini|conf|proto|tf|lock|example|env|tmpl|tpl|j2|"
    rf"html|css|scss|vue|svelte|xml|gradle|mk|dockerfile|{any_suffix(CODE_SUFFIXES)})$",
    re.IGNORECASE,
)
_LINKED_SPAN_RE = re.compile(r"\[[^\]]*?`([^`]+)`[^\]]*\]\((https?://[^)\s]+)")
_HISTORICAL_RE = re.compile(
    r"\b(deprecat\w*|removed|renamed|rename|formerly|previously|no longer|used to|legacy|"
    r"obsolete|replaced (?:by|with)|supersed\w+|instead of|prior to|"
    r"(?:before|until|up to|older than|earlier than|below)\s+(?:v(?:ersion)?\s*)?\d+(?:\.\d+)+|"
    r"(?:in|since)\s+(?:v(?:ersion)?\s*)?\d+(?:\.\d+)+\s+(?:and|or)\s+(?:earlier|older|before|below)|"
    r"older (?:versions?|releases?)|earlier (?:versions?|releases?)|previous (?:versions?|releases?)|"
    r"was (?:called|named)|old name|backwards?[- ]compat\w*|migrat\w+|upgrad\w+ from|"
    r"will be (?:removed|deleted|dropped)|is going away|planned|proposal|proposed|not yet "
    r"(?:implemented|supported|available)|future|roadmap|todo)\b",
    re.IGNORECASE,
)
_HISTORICAL_HEADING_RE = re.compile(
    r"\b(deprecat\w*|removed|migrat\w+|upgrad\w+|changelog|history|legacy|breaking changes?|"
    r"release notes?|what'?s new|old|previous|obsolete|alternatives?|comparison|faq)\b",
    re.IGNORECASE,
)
_PLACEHOLDER_PARTS = frozenset(
    "foo bar baz qux quux corge grault garply waldo fred plugh xyzzy thud example examples "
    "sample samples dummy placeholder xxx xxxx yyy zzz todo fixme hoge fuga piyo lorem ipsum "
    "acme mycompany myorg myproject myapp mycluster myservice changeme".split()
)
_PLACEHOLDER_PREFIXES = ("my", "your", "some", "the", "another", "custom", "new", "test")
# Flags every program has, or that only stand for "some flag" in prose.
_GENERIC_FLAGS = frozenset("help version flag flags option options opt arg args name value".split())
_WRAPPERS = frozenset({"sudo", "time", "env", "exec", "nohup", "command", "builtin", "watch"})
_RUNNERS: dict[str, int] = {  # "uv run glowfin ..." -> skip the runner's words
    "npx": 1,
    "bunx": 1,
    "pnpx": 1,
    "uvx": 1,
    "pipx": 2,
    "poetry": 2,
    "pdm": 2,
    "hatch": 2,
    "rye": 2,
    "pipenv": 2,
    "bundle": 2,
    "uv": 2,
    "go": 2,
    "cargo": 2,
}
_PACKAGE_MANAGERS = frozenset({"npm", "yarn", "pnpm", "bun"})
_YARN_BUILTINS = frozenset(
    "add install remove upgrade init create dlx exec workspace workspaces why info list "
    "link unlink pack publish config cache global import outdated audit set up up version run "
    "test start build".split()
)


@dataclass(frozen=True)
class Mention:
    statement: Statement
    kind: Kind
    shown: str  # as the docs write it (``--dry-run``)
    lookup: str  # the word or path to look for in the code (``dry-run``)
    program: str | None = None  # the project's program a flag or subcommand belongs to
    attributed: bool = True  # tied to that program by the docs, not guessed


def is_placeholder(name: str, *, for_pr: bool = False) -> bool:
    """``foo``, ``my_cluster``, ``<name>``, ``your-key``, ``path/to/file``, ``XXX``..."""
    if any(c in name for c in "<>{}[]$*?…") or "..." in name or "path/to" in name.lower():
        return True
    parts = [p for p in re.split(r"[-_./:#\s]+|(?<=[a-z0-9])(?=[A-Z])", name) if p]
    lowered = [p.lower() for p in parts]
    if any(p in _PLACEHOLDER_PARTS for p in lowered):
        return True
    # PRs often name the new function or the test they just added.
    if for_pr and lowered and lowered[0] in ("new", "test"):
        return False
    if lowered and lowered[0] in _PLACEHOLDER_PREFIXES and len(lowered) > 1:
        return True
    return bool(re.fullmatch(r"[A-Z]+|[a-z]|x+|n|\d+", name))


def historical(statement: Statement) -> bool:
    """Whether a statement talks about the past (or future) on purpose."""
    if _HISTORICAL_RE.search(statement.text):
        return True
    return bool(
        statement.context and _HISTORICAL_HEADING_RE.search(statement.context.split("|")[0])
    )


def _replaced(statement: Statement) -> set[str] | None:
    """For "use `new` instead of `old`": the spans after "instead of", which name the old thing
    on purpose (the others are still claims about the code). ``None`` when the statement is
    about the past as a whole."""
    if statement.context and _HISTORICAL_HEADING_RE.search(statement.context.split("|")[0]):
        return None
    triggers = [m.group(0).lower() for m in _HISTORICAL_RE.finditer(statement.text)]
    if not triggers or any(t != "instead of" for t in triggers):
        return None
    after = statement.text[statement.text.lower().index("instead of") :]
    return {span.strip() for span in re.findall(r"`([^`]+)`", after)}


def about_the_past(statement: Statement) -> bool:
    """Whether a statement is about the past as a whole. "`x` defaults to 5 instead of 3" names
    the old value on purpose, but still says what the code does now."""
    return historical(statement) and _replaced(statement) is None


def mentions(statement: Statement, project: Project, *, for_pr: bool = False) -> list[Mention]:
    """The checkable mentions in one statement (see the module docstring)."""
    replaced: set[str] = set()
    # A PR can claim a removal or rename in this very diff. The checker can
    # verify those names against the old side, unlike a documentation check.
    if historical(statement) and not for_pr:
        exempt = _replaced(statement)
        if exempt is None:
            return []
        replaced = exempt
    found: list[Mention] = []
    if statement.block is not None:
        if statement.block in _SHELL_BLOCKS:
            found += _command(statement, statement.text, project, in_block=True)
        return _unique(found)
    external = {m.group(1).strip() for m in _LINKED_SPAN_RE.finditer(statement.text)}
    named = _programs_named(statement.text, project)
    for span in statement.code_spans:
        span = span.strip()
        if not span or span in external or span in replaced:
            continue
        if " " in span:
            found += _command(statement, span, project, in_block=False)
        else:
            found += _single(statement, span, project, named, for_pr=for_pr)
    return _unique(found)


def _unique(found: list[Mention]) -> list[Mention]:
    seen: set[tuple[str, str]] = set()
    out = []
    for m in found:
        if (m.kind, m.lookup) not in seen:
            seen.add((m.kind, m.lookup))
            out.append(m)
    return out


def _programs_named(text: str, project: Project) -> list[str]:
    plain = re.sub(r"`", " ", text)
    return [p for p in project.programs if re.search(rf"(?<![\w-]){re.escape(p)}(?![\w-])", plain)]


def _single(
    statement: Statement, span: str, project: Project, named: list[str], *, for_pr: bool
) -> list[Mention]:
    text = span.strip().rstrip(".,;:")
    if text.startswith(("http://", "https://", "ftp://", "mailto:", "/", "~", "$")):
        return []
    if is_placeholder(text, for_pr=for_pr):
        return []
    if _ENV_RE.match(text):
        return [] if _tool_env(text, project) else [Mention(statement, "env", text, text)]
    flag = text.split("=", 1)[0]
    if _FLAG_RE.match(flag):
        bare = flag.lstrip("-")
        if bare.lower() in _GENERIC_FLAGS or len(bare) < 3:
            return []
        if len(named) == 1:
            return [Mention(statement, "flag", flag, bare, named[0], attributed=True)]
        if not named and len(_cli_programs(project)) == 1 and not _other_tool_named(statement.text):
            program = next(iter(_cli_programs(project)))
            return [Mention(statement, "flag", flag, bare, program, attributed=False)]
        return []
    path = re.sub(r":\d+(?:-\d+)?$", "", text).removeprefix("./")
    if "/" in path or _PATH_EXT_RE.search(path):
        if (
            "://" in path
            or path.startswith("@")
            or re.match(r"^[\w.-]+\.(com|org|io|dev|net)\b", path)
        ):
            return []
        if _PATH_EXT_RE.search(path) or path.endswith("/"):
            return [Mention(statement, "path", text, path.rstrip("/"))]
        if "/" in path and not re.search(r"[A-Z].*\.", path) and path.count("/") >= 1:
            # a directory: only when it looks like one of this repository's (no dots, no caps)
            if re.fullmatch(r"[a-z0-9_-]+(?:/[a-z0-9_.-]+)+", path):
                return [Mention(statement, "path", text, path)]
        return []
    if _IDENT_RE.match(text) and (_looks_like_code(text) or for_pr):
        name = re.sub(r"::|#", ".", text.removesuffix("()"))
        last = name.rsplit(".", 1)[-1]
        if len(last) > 2 and not is_placeholder(last, for_pr=for_pr):
            # Keep both Client.connect and Server.connect in the same PR description.
            return [Mention(statement, "identifier", text, name if for_pr else last)]
    return []


def _tool_env(name: str, project: Project) -> bool:
    """A variable a build tool or runtime reads (``CMAKE_BUILD_TYPE``, ``GOFLAGS``,
    ``ZLIB_ROOT``), unless it carries the project's own prefix (``CURL_CA_BUNDLE``)."""
    if name.split("_", 1)[0] in project.prefixes:
        return False
    return bool(_TOOL_ENV_RE.match(name))


def _looks_like_code(text: str) -> bool:
    bare = text.removesuffix("()")
    return (
        text.endswith("()")
        or ("_" in bare.strip("_") and any(c.isalpha() for c in bare))
        or bool(re.search(r"[a-z0-9][A-Z]", bare))
        or (("." in bare or "::" in bare) and not _PATH_EXT_RE.search(bare))
    )


def _cli_programs(project: Project) -> set[str]:
    """The project's main programs (not helpers like ``xtask`` or doc generators)."""
    return {
        p
        for p in project.programs
        if not re.search(r"(xtask|helper|gen|docs|test|bench|fuzz|example|dev|tool)", p)
    }


_OTHER_TOOLS = re.compile(
    r"\b(kubectl|docker|podman|helm|git|npm|yarn|pnpm|pip|pip3|python3?|node|go|cargo|rustup|"
    r"curl|wget|ssh|gcloud|aws|az|terraform|make|bash|gh|brew|apt|apt-get|yum|dnf|kind|"
    r"minikube|openssl|java|mvn|gradle|ruby|gem|bundle|rake|php|composer|dotnet|conda|tox|nox|"
    r"pytest|uvicorn|gunicorn|nginx|systemctl|journalctl|jq|sed|awk|grep|find|tar)\b"
)


def _other_tool_named(text: str) -> bool:
    return bool(_OTHER_TOOLS.search(text.replace("`", " ")))


def _command(statement: Statement, line: str, project: Project, *, in_block: bool) -> list[Mention]:
    """Mentions in one command line: the project's program with its subcommand and flags,
    ``make`` targets, package scripts, a script path, and ``VAR=value`` prefixes."""
    text = line.strip()
    prompt = _PROMPT_RE.match(text)
    if prompt:
        text = text[prompt.end() :]
    elif in_block and statement.block in {"console", "shell-session", "shellsession", "sh-session"}:
        return []  # output, not a command
    continued = text.endswith("\\")  # "A=1 \\" goes on with the command on the next line
    text = text.split(" #", 1)[0].rstrip("\\").strip()
    if not text or text.startswith("#"):
        return []
    try:
        tokens = shlex.split(text, comments=False, posix=True)
    except ValueError:
        tokens = text.split()
    # ``X=1 tool run`` and ``export X=1`` set what the project reads; a bare ``X=$(curl ...)``
    # is the doc's own shell variable, and ``X=1 kubectl ...`` is input for another tool.
    assignments: list[Mention] = []
    exported = False
    while tokens and (
        tokens[0] in _WRAPPERS or _ENV_ASSIGN_RE.match(tokens[0]) or tokens[0] == "export"
    ):
        exported = exported or tokens[0] == "export"
        assignment = _ENV_ASSIGN_RE.match(tokens[0])
        if assignment and not is_placeholder(assignment.group(1)):
            name = assignment.group(1)
            if not _tool_env(name, project):
                assignments.append(Mention(statement, "env", name, name))
        tokens = tokens[1:]
    if not tokens:
        return assignments if exported or continued else []
    found: list[Mention] = list(assignments)
    first = tokens[0]
    rest = tokens[1:]
    # Runners that start another program: "uv run glowfin", "npx vite", "go run ./cmd/x".
    if first in _RUNNERS and rest:
        skip = _RUNNERS[first]
        if first in {"go", "cargo"} and rest[0] == "run":
            return found
        if first == "uv" and rest[0] != "run":
            pass
        elif skip == 2 and rest[0] in {"run", "exec"}:
            tokens = rest[1:]
            first, rest = (tokens[0], tokens[1:]) if tokens else ("", [])
        elif skip == 1:
            first, rest = rest[0], rest[1:]
    if first in {"python", "python3", "py"} and len(rest) >= 2 and rest[0] == "-m":
        if rest[1] in project.modules:
            first, rest = rest[1], rest[2:]
        else:
            return []
    program = first.rsplit("/", 1)[-1]
    if first.startswith("./") or ("/" in first and _PATH_EXT_RE.search(first)):
        path = first.removeprefix("./")
        if not is_placeholder(path):
            found.append(Mention(statement, "path", first, path))
        return found
    if program == "make" and project.has_makefile:
        args = [t for t in rest if not t.startswith("-") and "=" not in t]
        if "-C" in rest or "-f" in rest:
            return []  # another directory's Makefile
        found += [Mention(statement, "make", f"make {t}", t) for t in args if not is_placeholder(t)]
        return found
    if program in _PACKAGE_MANAGERS and project.has_package_json and rest:
        if rest[0] == "run" and len(rest) > 1:
            script = rest[1]
        elif program != "npm" and rest[0] not in _YARN_BUILTINS and not rest[0].startswith("-"):
            script = rest[0]
        else:
            script = ""
        if script and not is_placeholder(script):
            found.append(Mention(statement, "script", f"{program} run {script}", script))
        return found
    owner = None
    if rest and f"{program} {rest[0]}" in project.programs:
        owner, rest = f"{program} {rest[0]}", rest[1:]  # kubectl plugins: "kubectl kueue"
    elif project.owns(program):
        owner = program
    if owner is None:
        return []
    if rest and re.fullmatch(r"[a-z][a-z0-9-]*", rest[0]) and not is_placeholder(rest[0]):
        found.append(Mention(statement, "subcommand", f"{owner} {rest[0]}", rest[0], owner))
    for token in rest:
        flag = token.split("=", 1)[0]
        if _FLAG_RE.match(flag):
            bare = flag.lstrip("-")
            if bare.lower() not in _GENERIC_FLAGS and len(bare) >= 3 and not is_placeholder(bare):
                found.append(Mention(statement, "flag", flag, bare, owner))
    return found
