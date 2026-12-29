"""Issue to code: where an issue lives in the code, the tests around it, and an order to read it.

Given a GitHub issue (fetched from its link) or its text, Glowfin finds the definitions the
issue is about from what the issue itself says, with no LLM:

- stack trace frames (Python, Java and Kotlin, Go, Rust, JS and TS, Ruby), mapped to this
  checkout's files and to the definition at that line, or of that function's name when the line
  has moved since;
- names written as code (`Flask.make_response`, `parse_args()`, `max_retries`) that name a
  definition here, and the calls in its code blocks;
- the files it mentions;
- a search with its title and opening text, with error messages looked for as exact text.

Each candidate adds up its signals; the best become the stops, read in call order (callers
first). The tests that call them and the test files named after their files come with them, so
a contributor knows what to run. Every stop says why it was chosen.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import subprocess
from collections import defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from glowfin.explore.diagrams import NON_CODE_KINDS
from glowfin.explore.tours import Stop, choose_stops, reading_order
from glowfin.retrieval.glossary import is_abbreviation
from glowfin.retrieval.router import identifiers_in, is_test_path, plan_query
from glowfin.storage.chunks import ChunkStore
from glowfin.storage.symbols import BUILTIN_MEMBERS, DefRow, SymbolTable, first_overloads
from glowfin.utils.logger import get_logger
from glowfin.utils.markdown import code, inert

if TYPE_CHECKING:
    from glowfin.api.engine import AppState
    from glowfin.ingestion.chunker import IndexChunk
    from glowfin.storage.metadata import RepoRecord

logger = get_logger("issues")

DEFAULT_STEPS = 6
MAX_STEPS = 12
MAX_TESTS = 6
MAX_ISSUE_CHARS = 60_000  # more than any issue a person writes; bounds what is scanned

# How much each signal counts toward a definition.
W_FRAME = 4.0
W_FRAME_INNERMOST = 1.5
W_NAME = 3.0  # a name written as code in the title or text
W_NAME_IN_BLOCK = 1.0  # a call in one of its code blocks
W_PHRASE = 1.0  # a project term in plain words ("management cluster") for a name
W_FILE = 1.0  # in a file the issue names
W_FILE_NAMED = 3.0  # the best place in a file the issue names
W_LINK = 4.0  # at a line the issue links to (a permalink to this repository's code)
W_SEARCH = 3.0  # the best search result; less further down
W_AGREE = 0.75  # each other kind of signal pointing at the same file
MAX_NAME_DEFS = 3  # a name defined in more places than this says too little
# A name specific enough to look up as text: snake_case, CONSTANT_CASE or camelCase.
_SPECIFIC_RE = re.compile(r"^(?=.{5,})(?:[A-Za-z][a-z0-9]*_\w+|[a-z]+[A-Z]\w*|[A-Z]+_[A-Z0-9_]+)$")
_CALLABLE_KINDS = frozenset({"function", "method", "constructor"})
_MAX_TEXT_HITS = 5000  # chunks scanned for where the issue's names appear

_ISSUE_URL_RE = re.compile(
    r"^https?://(?P<host>[^/\s]+)/(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)/(?:issues|pull)/"
    r"(?P<number>\d+)(?:[/#?]\S*)?$"
)
_GITHUB = "github.com"
# Tokens as the GitHub CLI reads them: two for github.com, two for an Enterprise server.
_TOKEN_VARS = ("GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
_FENCE_RE = re.compile(r"^(```|~~~)[^\n]*\n(.*?)(?:^\1[ \t]*$|\Z)", re.M | re.S)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_CALL_RE = re.compile(r"(?<![\w.$])([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\s*\(")

# Stack frames, as each language prints them.
_PY_FRAME_RE = re.compile(
    r'File "(?P<path>[^"\n]+)", line (?P<line>\d+)(?:, in (?P<func>[\w<>.]+))?'
)
_JVM_FRAME_RE = re.compile(
    r"\bat (?P<func>[\w$.<>]+)\((?P<file>[\w$-]+\.(?:java|kt|scala|groovy)):(?P<line>\d+)\)"
)
_JS_FRAME_RE = re.compile(
    r"\bat (?:(?:async )?(?P<func>[^\s(]+) \()?(?:file://)?(?P<path>[^\s()'\"]+?\."
    r"(?:[cm]?[jt]sx?|vue|svelte)):(?P<line>\d+)(?::\d+)?\)?"
)
_RUBY_FRAME_RE = re.compile(
    r"(?P<path>[\w./@-]+\.rb):(?P<line>\d+):in [`'](?:[\w:]+[#.])?(?P<func>[^'`]+)'"
)
_PATH_LINE_RE = re.compile(
    r"(?<![\w/.@-])(?P<path>(?:[A-Za-z]:)?/?(?:[\w.@+-]+/)*[\w.@+-]+\."
    r"(?:go|rs|py|rb|c|h|cc|cpp|hpp|java|kt|ts|tsx|js|jsx|mjs|cjs|php|cs|swift|scala|"
    r"dart|m|ml|mli|sol)):"
    r"(?P<line>\d+)"
)
_GO_FUNC_RE = re.compile(r"^\s*(?:[\w.-]+/)*[\w.-]+\.(?:\(\*?(?P<type>\w+)\)\.)?(?P<func>\w+)\(")
_PATH_RE = re.compile(
    r"(?<![\w/.@-])(?P<path>(?:[\w.@+-]+/)+[\w.@+-]+\.[A-Za-z0-9]{1,5}|[\w.-]+\."
    r"(?:go|rs|py|rb|java|kt|ts|tsx|js|jsx|mjs|vue|svelte|c|h|cc|cpp|hpp|php|cs|swift|toml|"
    r"yaml|yml|dart|m|ml|mli|sol))(?![\w/])"
)
# The message of an exception or error line, as the code that raises it would have it.
_ERROR_LINE_RE = re.compile(
    r"^\s*(?:[\w.]*(?:Error|Exception|Warning)|panic|error|fatal|Error|ERROR|FATAL)"
    r"(?:\[[\w-]+\])?:\s+(?P<message>.+)$",
    re.M,
)
_LITERAL_WORDS_RE = re.compile(r"[A-Za-z][A-Za-z ,;'-]*[A-Za-z]")
# A link to a file (and lines) in a repository: github.com/o/r/blob/<ref>/path#L10-L20.
_BLOB_RE = re.compile(
    r"https?://[^/\s]+/(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)/(?:blob|tree)/[^/\s]+/"
    r"(?P<path>[^\s#?)\]>'\"]+)(?:#L(?P<line>\d+))?"
)
_DOMAIN_RE = re.compile(r"^[\w-]+(?:\.[\w-]+)*\.(?:com|org|net|io|dev|ai|app|co|edu|gov|sh|so)$")
_URL_RE = re.compile(r"https?://\S+|\bwww\.\S+")
_MENTION_RE = re.compile(r"(?<![\w.`])@[\w-]+")
# Frames from installed packages and the standard library, not this checkout.
_FOREIGN_RE = re.compile(
    r"(?:^|/)(?:site-packages|dist-packages|node_modules|\.cargo/registry|rustc/[0-9a-f]+|"
    r"go/pkg/mod|lib/python\d|usr/lib|usr/local/lib|internal/|<frozen|\.pyenv|\.rbenv|gems/)"
)
_KEYWORDS = frozenset(
    "True False None null nil undefined self this super true false and not with print len "
    "str int dict list set map new return import from".split()
)


class IssueFetchError(RuntimeError):
    """The issue couldn't be fetched; the message says what to do instead."""


@dataclass
class Issue:
    """What an issue says: its title, text and (when fetched) its first comments."""

    title: str
    body: str = ""
    comments: list[str] = field(default_factory=list)
    url: str | None = None
    number: int | None = None

    @property
    def text(self) -> str:
        return "\n\n".join([self.title, self.body, *self.comments])[:MAX_ISSUE_CHARS]


def is_issue_url(text: str) -> bool:
    return bool(_ISSUE_URL_RE.match(text.strip()))


def issue_from_text(text: str) -> Issue:
    """Pasted issue text: its first line is the title."""
    lines = text.strip().splitlines()
    title = lines[0].lstrip("#").strip() if lines else ""
    return Issue(title=title[:300], body="\n".join(lines[1:]).strip()[:MAX_ISSUE_CHARS])


def fetch_issue(url: str, *, comments: int = 10, timeout: float = 20) -> Issue:
    """The GitHub issue or pull request at ``url``, with up to ``comments`` comments.

    Uses the GitHub CLI when it is installed (it has your sign-in, for private repositories and
    GitHub Enterprise), else the API with ``GITHUB_TOKEN`` or ``GH_TOKEN`` when set. Tokens from
    the environment only ever go to github.com and to the server ``GH_HOST`` names: a link can
    come from anywhere.
    """
    match = _ISSUE_URL_RE.match(url.strip())
    if match is None:
        raise IssueFetchError(
            "Only GitHub issue and pull request links can be fetched; paste the issue's text "
            "instead."
        )
    host, owner, repo, number = match["host"], match["owner"], match["repo"], match["number"]
    path = f"/repos/{owner}/{repo}/issues/{number}"
    issue = _github(host, path, timeout)
    notes: list[dict[str, Any]] = []
    if comments and issue.get("comments"):
        try:
            notes = _github(host, f"{path}/comments?per_page={comments}", timeout)
        except IssueFetchError as exc:
            logger.info("Couldn't read the comments of %s: %s", url, exc)
    return Issue(
        title=str(issue.get("title") or ""),
        body=str(issue.get("body") or ""),
        comments=[str(c.get("body") or "") for c in notes if isinstance(c, dict)][:comments],
        url=str(issue.get("html_url") or url),
        number=int(number),
    )


def _enterprise_host() -> str:
    """The GitHub Enterprise server the user named, as the GitHub CLI reads it."""
    return os.environ.get("GH_HOST", "").strip().lower()


def _github(host: str, path: str, timeout: float) -> Any:
    host = host.lower()
    trusted = host in (_GITHUB, _enterprise_host())
    if shutil.which("gh"):
        # gh sends a token from the environment to whatever server it is told to use. For one the
        # user didn't name, leave it only the sign-ins it has stored, each for its own server.
        env = {k: v for k, v in os.environ.items() if trusted or k not in _TOKEN_VARS}
        try:
            done = subprocess.run(
                ["gh", "api", "--hostname", host, path],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise IssueFetchError(f"Couldn't run the GitHub CLI: {exc}") from None
        if done.returncode == 0:
            return json.loads(done.stdout)
        problem = (done.stderr or done.stdout).strip().splitlines()
        raise IssueFetchError(
            f"GitHub said: {problem[-1] if problem else 'error'}. Check the link, or paste the "
            "issue's text instead."
        )
    import httpx

    if not trusted:
        raise IssueFetchError(
            f"Glowfin doesn't know {host}. If it is your GitHub Enterprise server, sign in with "
            f"`gh auth login --hostname {host}` or set GH_HOST; or paste the issue's text instead."
        )
    api = "https://api.github.com" if host == _GITHUB else f"https://{host}/api/v3"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "glowfin"}
    names = _TOKEN_VARS[:2] if host == _GITHUB else _TOKEN_VARS[2:]
    token = next((os.environ[name] for name in names if os.environ.get(name)), None)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = httpx.get(api + path, headers=headers, timeout=timeout, follow_redirects=True)
    except httpx.HTTPError as exc:
        raise IssueFetchError(
            f"Couldn't reach GitHub: {exc}. Paste the issue's text instead."
        ) from None
    if response.status_code == 200:
        return response.json()
    if response.status_code in (401, 404):
        hint = "" if token else f" If the repository is private, set {names[0]}."
        raise IssueFetchError(f"GitHub has no issue at that link that Glowfin can see.{hint}")
    if response.status_code in (403, 429):
        raise IssueFetchError(
            "GitHub's rate limit for anonymous requests is used up; set GITHUB_TOKEN or paste "
            "the issue's text instead."
        )
    raise IssueFetchError(
        f"GitHub answered {response.status_code}. Paste the issue's text instead."
    )


# --- what the issue says -------------------------------------------------------------------------


@dataclass(frozen=True)
class Frame:
    """One line of a stack trace: a file (as the trace wrote it), a line, maybe a function."""

    path: str
    line: int
    function: str = ""
    depth: int = 0  # 0 for its trace's innermost frame, counting outward
    trace: int = 0  # which trace it belongs to

    @property
    def innermost(self) -> bool:
        return self.depth == 0


@dataclass
class Signals:
    frames: list[Frame] = field(default_factory=list)
    names: list[tuple[str, float]] = field(default_factory=list)  # name, how much it counts
    paths: list[str] = field(default_factory=list)
    literals: list[str] = field(default_factory=list)  # error messages, as exact text
    # Lines the issue links to: (owner/repo, path, line).
    links: list[tuple[str, str, int]] = field(default_factory=list)


def extract_signals(issue: Issue) -> Signals:
    """The stack frames, code names, paths and error messages in an issue."""
    text = _HTML_COMMENT_RE.sub("", issue.text)
    blocks = [m.group(2) for m in _FENCE_RE.finditer(text)]
    prose = _FENCE_RE.sub("\n", text)
    signals = Signals(frames=_frames(text))
    weights: dict[str, float] = {}

    def add(name: str, weight: float) -> None:
        name = name.strip().strip("`'\"").removesuffix("()").lstrip("@")  # `@app.route`
        if len(name) < 3 or name in _KEYWORDS or name.startswith(("-", "$", "/")):
            return
        if _PATH_RE.fullmatch(name) or _DOMAIN_RE.match(name):
            return  # a file, which the paths cover, or a website
        weights[name] = max(weights.get(name, 0.0), weight)

    for name in identifiers_in(issue.title):
        add(name, W_NAME * 1.25)
    # The frames of a trace pasted outside a code block count as frames, not as names; links
    # and @mentions aren't code (`github.com`, a user name).
    untraced = "\n".join(line for line in prose.splitlines() if not _looks_like_trace(line))
    untraced = _MENTION_RE.sub(" ", _URL_RE.sub(" ", untraced))
    for name in identifiers_in(untraced):
        add(name, W_NAME)
    for block in blocks:
        if _looks_like_trace(block):
            continue
        for match in _CALL_RE.finditer(block):
            add(match.group(1), W_NAME_IN_BLOCK)
    signals.names = sorted(weights.items(), key=lambda kv: -kv[1])
    seen_paths: set[str] = set()
    for match in _BLOB_RE.finditer(prose):
        slug = f"{match['owner']}/{match['repo']}".lower()
        path = match["path"].rstrip(".,;:")
        if match["line"]:
            link = (slug, path, int(match["line"]))
            if link not in signals.links:
                signals.links.append(link)
        elif path not in seen_paths and _PATH_RE.fullmatch(path.rsplit("/", 1)[-1]):
            seen_paths.add(path)
            signals.paths.append(path)
    for match in _PATH_RE.finditer(prose):
        path = match.group("path").strip(".")
        if path not in seen_paths and not path.startswith(("http", "www.")):
            seen_paths.add(path)
            signals.paths.append(path)
    for match in _ERROR_LINE_RE.finditer(text):
        words = _LITERAL_WORDS_RE.match(match.group("message").strip())
        literal = words.group(0).strip(" ,;'-") if words else ""
        if len(literal.split()) >= 2 and literal not in signals.literals:
            signals.literals.append(literal[:80])
        if len(signals.literals) >= 2:
            break
    return signals


def _looks_like_trace(block: str) -> bool:
    return bool(
        _PY_FRAME_RE.search(block)
        or _JVM_FRAME_RE.search(block)
        or _JS_FRAME_RE.search(block)
        or "goroutine " in block
        or "panicked at" in block
    )


def _frames(text: str) -> list[Frame]:
    """Every stack frame in ``text``, the innermost of each trace marked."""
    frames: list[Frame] = []
    # Python prints the innermost frame last; the others print it first.
    python = [
        Frame(m["path"], int(m["line"]), m["func"] or "") for m in _PY_FRAME_RE.finditer(text)
    ]
    frames += _ordered(python, 0, innermost_last=True)
    jvm = []
    for m in _JVM_FRAME_RE.finditer(text):
        func = m["func"]
        cls = re.sub(r"\$.*", "", func.rsplit(".", 1)[0]) if "." in func else ""
        package = cls.rsplit(".", 1)[0].replace(".", "/") if "." in cls else ""
        path = f"{package}/{m['file']}" if package else m["file"]
        jvm.append(Frame(path, int(m["line"]), func.rsplit(".", 1)[-1]))
    frames += _ordered(jvm, 1)
    js = [
        Frame(m["path"], int(m["line"]), (m["func"] or "").rsplit(".", 1)[-1])
        for m in _JS_FRAME_RE.finditer(text)
    ]
    frames += _ordered(js, 2)
    ruby = [
        Frame(m["path"], int(m["line"]), m["func"].strip()) for m in _RUBY_FRAME_RE.finditer(text)
    ]
    frames += _ordered(ruby, 3)
    known = {(f.path, f.line) for f in frames}
    other: list[Frame] = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        for m in _PATH_LINE_RE.finditer(line):
            if (m["path"], int(m["line"])) in known or any(
                f.path.endswith(m["path"]) and f.line == int(m["line"]) for f in frames
            ):
                continue
            function = ""
            if m["path"].endswith(".go") and i > 0:  # a Go trace names the function a line up
                go = _GO_FUNC_RE.match(lines[i - 1])
                function = go["func"] if go else ""
            other.append(Frame(m["path"], int(m["line"]), function))
    frames += _ordered(other, 4)
    return frames


def _ordered(found: list[Frame], trace: int, *, innermost_last: bool = False) -> list[Frame]:
    last = len(found) - 1
    return [
        replace(f, depth=last - i if innermost_last else i, trace=trace)
        for i, f in enumerate(found)
    ]


# --- finding the code ----------------------------------------------------------------------------


@dataclass
class Place:
    """A definition the issue points at, and why."""

    stop: Stop
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)
    kinds: set[str] = field(default_factory=set)  # frame, name, file, search

    def add(self, kind: str, weight: float, reason: str) -> None:
        self.score += weight
        self.kinds.add(kind)
        if reason not in self.reasons:
            self.reasons.append(reason)


@dataclass
class IssueTest:
    """A test that exercises one or more of the places."""

    file: str
    line: int
    name: str
    covers: list[str]


@dataclass
class IssueMap:
    issue: Issue
    repo: str
    commit: str | None
    places: list[Place]  # in reading order
    start: Place | None  # the best place to start
    tests: list[IssueTest]
    test_files: list[str]
    missing: list[str]  # files and frames the issue names that this checkout doesn't have
    searched: str = ""


class FileIndex:
    """The repository's files, to map a path as an issue writes it (absolute, from another
    machine, inside an installed package) to the file here."""

    def __init__(self, files: list[str]) -> None:
        self.files = set(files)
        self.by_name: dict[str, list[str]] = defaultdict(list)
        for f in files:
            self.by_name[PurePosixPath(f).name].append(f)

    def find(self, path: str) -> str | None:
        path = path.replace("\\", "/").strip()
        path = re.sub(r"^(?:[A-Za-z]:)?/+|^\./|^[ab]/", "", path)
        if path in self.files:
            return path
        parts = [p for p in path.split("/") if p and p != "."]
        if not parts:
            return None
        named = self.by_name.get(parts[-1], [])
        # A bare file name may be any file of that name; a path must match the file's folder
        # too when it has one (`/home/me/app.py` is someone's script, not this repository's
        # `src/flask/app.py`, but `/srv/checkout/router.py` is its top-level `router.py`).
        for size in range(len(parts), 0, -1):
            suffix = "/".join(parts[-size:])
            hits = [
                f
                for f in named
                if (f == suffix or f.endswith("/" + suffix))
                and (len(parts) == 1 or size >= min(2, f.count("/") + 1))
            ]
            if hits:
                return hits[0] if len(hits) == 1 else None  # `utils.py` in several folders
        return None


async def locate(
    state: AppState, repo: RepoRecord, issue: Issue, *, steps: int = DEFAULT_STEPS
) -> IssueMap:
    """The places in ``repo`` that ``issue`` is about, in reading order, and their tests."""
    from glowfin.api.engine import retrieve_context

    steps = max(1, min(steps, MAX_STEPS))
    table = await asyncio.to_thread(state.symbol_table, repo.id)
    files = FileIndex([f.path for f in state.metadata.list_files(repo.id)])
    signals = extract_signals(issue)
    places: dict[tuple[str, int], Place] = {}
    missing: list[str] = []

    def place(stop: Stop) -> Place:
        key = (stop.file, stop.start)
        if key not in places:
            places[key] = Place(stop)
        return places[key]

    store = _store(state, repo)
    issue_slug = _slug(issue.url)
    if table is not None:
        for slug, path, line in signals.links:
            file = files.find(path)
            if file is None:
                if issue_slug == slug:
                    missing.append(f"{path}:{line}")
                continue
            if issue_slug not in (None, slug) or is_test_path(file):
                continue  # another repository's code, or a test
            unit = _frame_definition(table, Frame(path, line), file)
            if unit is not None:
                where = f"{PurePosixPath(file).name}:{line}"
                place(_stop(unit, file)).add("link", W_LINK, f"linked in the issue ({where})")
        mapped: list[tuple[Frame, str, DefRow]] = []
        for frame in signals.frames:
            file = files.find(frame.path)
            if file is None:
                # A relative path is the project's own (a Rust panic, a test run); an absolute
                # one that isn't here is most likely the reporter's own code.
                relative = not re.match(r"^(?:[A-Za-z]:)?[/\\]", frame.path)
                if relative and "/" in frame.path and not _FOREIGN_RE.search(frame.path):
                    missing.append(f"{frame.path}:{frame.line}")
                continue
            if is_test_path(file):
                continue
            unit = _frame_definition(table, frame, file)
            if unit is not None:
                mapped.append((frame, file, unit))
        # The innermost frame in this repository (a trace often ends in a library) counts most.
        closest: dict[int, int] = {}
        for frame, _, _ in mapped:
            closest[frame.trace] = min(closest.get(frame.trace, frame.depth), frame.depth)
        for frame, file, unit in mapped:
            weight = W_FRAME + (W_FRAME_INNERMOST if frame.depth == closest[frame.trace] else 0.0)
            where = f"{frame.path.rsplit('/', 1)[-1]}:{frame.line}"
            place(_stop(unit, file)).add("frame", weight, f"in the stack trace ({where})")
        # The project's own terms ("KCP") count as the names they stand for. A term in plain
        # words ("management cluster") counts less: it is how people describe the domain,
        # where an abbreviation is shorthand for one of the project's kinds.
        weights = dict(signals.names)
        said: dict[str, str] = {}
        glossary = await asyncio.to_thread(state.glossary, repo.id)
        if glossary is not None:
            for text, boost in ((issue.title, 1.25), (_prose(issue), 1.0)):
                for term in await asyncio.to_thread(glossary.find, text):
                    weight = (W_NAME if is_abbreviation(term.term) else W_PHRASE) * boost
                    for name in term.names:
                        said.setdefault(name, term.term)
                        weights[name] = max(weights.get(name, 0.0), weight)
        resolved = [(name, weight, *_resolve_name(table, name)) for name, weight in weights.items()]
        named = [
            (name, weight, units, qualified)
            for name, weight, units, qualified in resolved
            if units or (weight >= W_NAME and _SPECIFIC_RE.match(_bare(name)))
        ]
        # Where each name's text appears: a name the code uses in many files tells the area,
        # not the place, and a constant or setting is found where the code declares it.
        texts = sorted({_bare(name) for name, _, _, qualified in named if not qualified})
        hits = (
            await asyncio.to_thread(store.search_literals, texts, _MAX_TEXT_HITS) if texts else []
        )
        for name, weight, units, qualified in named:
            if name in said:
                reason = f"the issue says {said[name]} (`{name}`)"
            elif not units:
                reason = f"declares `{name}`"
            else:
                reason = f"the issue names `{name}`" if weight >= W_NAME else f"called as `{name}`"
            weight *= 1.0 if qualified else _specificity(hits, _bare(name))
            stops = [_stop(u, u.file) for u in units] or _declarations(table, hits, _bare(name))
            for stop in stops:
                place(stop).add("name", weight / len(stops), reason)
    named_files = []
    for path in signals.paths:
        file = files.find(path)
        if file is not None:
            named_files.append(file)
        elif "/" in path and not _FOREIGN_RE.search(path):
            missing.append(path)

    query = search_query(issue, signals)
    context = await retrieve_context(state, repo.id, query, deep=True)
    ranked = choose_stops(context.chunks, table, steps * 3, issue.title)
    for rank, stop in enumerate(ranked):
        place(stop).add("search", W_SEARCH / (1 + 0.5 * rank), "matches the issue's text")
    tokens = list(plan_query(query).tokens)
    for file in named_files:
        reason = f"in {PurePosixPath(file).name}, which the issue names"
        in_file = sorted(
            (p for p in places.values() if p.stop.file == file), key=lambda p: -p.score
        )
        if not in_file:
            best = await asyncio.to_thread(_best_in_file, store, table, file, tokens, issue.title)
            if best is None:
                continue
            in_file = [place(best)]
        in_file[0].add("file", W_FILE_NAMED, reason)
        for p in in_file[1:]:
            p.add("file", W_FILE, reason)
    by_file: dict[str, set[str]] = defaultdict(set)
    for p in places.values():
        by_file[p.stop.file] |= p.kinds
    for p in places.values():
        others = by_file[p.stop.file] - p.kinds
        p.score += W_AGREE * len(others)

    chosen: list[Place] = []
    for p in sorted(places.values(), key=lambda p: (-p.score, p.stop.file, p.stop.start)):
        if is_test_path(p.stop.file) or any(_overlap(p.stop, c.stop) for c in chosen):
            continue
        chosen.append(p)
        if len(chosen) >= steps:
            break
    start = chosen[0] if chosen else None
    if len(chosen) > 1:
        order = await asyncio.to_thread(reading_order, [p.stop for p in chosen], table)
        position = {(s.file, s.start): i for i, s in enumerate(order)}
        chosen.sort(key=lambda p: position[(p.stop.file, p.stop.start)])
    tests: list[IssueTest] = []
    test_files: list[str] = []
    if table is not None and chosen:
        tests, test_files = await asyncio.to_thread(
            related_tests, table, chosen, sorted(files.files)
        )
    return IssueMap(
        issue=issue,
        repo=repo.name,
        commit=repo.head_sha,
        places=chosen,
        start=start,
        tests=tests,
        test_files=test_files,
        missing=list(dict.fromkeys(missing))[:8],
        searched=query,
    )


def _prose(issue: Issue) -> str:
    """The issue's text without its code blocks, comments and links."""
    return _URL_RE.sub(" ", _FENCE_RE.sub("\n", _HTML_COMMENT_RE.sub("", issue.body)))


def search_query(issue: Issue, signals: Signals) -> str:
    """The title and the issue's error messages, quoted so the search looks for them as exact
    text. The rest of the text reaches the places through its names, traces and paths: as
    search words it mostly adds the reporter's own setup (on 88 issues, searching the opening
    prose too found no more of the files the fixes changed, and took a second longer)."""
    quoted = " ".join(f'"{literal}"' for literal in signals.literals)
    return " ".join(part for part in (issue.title, quoted) if part)


def _stop(unit: DefRow, file: str) -> Stop:
    from glowfin.ingestion.walker import detect_language

    return Stop(
        file,
        unit.start,
        unit.end,
        unit.qualified_name,
        unit.kind,
        detect_language(Path(file)) or "",
        unit.signature,
    )


def _file_place(table: SymbolTable | None, file: str) -> Stop | None:
    """A file the issue names, as a stop: its first top-level definition."""
    if table is None:
        return None
    defs = [d for d in table.defs_in(file) if d.kind not in NON_CODE_KINDS and not d.parent]
    return _stop(defs[0], file) if defs else None


def _store(state: AppState, repo: RepoRecord) -> ChunkStore:
    return ChunkStore(repo.id, state.data_dir)


def _best_in_file(
    store: ChunkStore, table: SymbolTable | None, file: str, tokens: list[str], title: str
) -> Stop | None:
    """The definition in ``file`` that matches the issue's words best, else its first one."""
    where = f"file_path = '{file.replace(chr(39), chr(39) * 2)}'"
    chunks = store.search_keywords(tokens, 5, where=where) if tokens else []
    stops = choose_stops(chunks, table, 1, title)
    return stops[0] if stops else _file_place(table, file)


def _bare(name: str) -> str:
    return name.replace("::", ".").rsplit(".", 1)[-1]


def _specificity(hits: list[IndexChunk], text: str) -> float:
    """How much a name points at a place, from the number of files its text appears in: 1 up
    to 3 files, then less (0.5 at 12, 0.17 at 100). On 217 names from 88 issues, a name found
    in at most 2 files was in a file the fix changed 85% of the time, in 12 to 24 files 24%,
    in 100 or more 12%."""
    word = re.compile(rf"(?<![\w$]){re.escape(text)}(?![\w$])")
    spread = len({c.file_path for c in hits if text in c.body and word.search(c.body)})
    return min(1.0, math.sqrt(3 / spread)) if spread else 1.0


def _declarations(table: SymbolTable | None, hits: list[IndexChunk], text: str) -> list[Stop]:
    """Where the code declares a name that isn't a definition (a constant, a field, a
    setting): ``NAME =``, ``NAME: type =``, ``const NAME``, ``#define NAME``. None when it is
    declared in more than a few places."""
    bare = re.escape(text)
    declaration = re.compile(
        rf"(?<![\w.$]){bare}(?:\s*:[^=\n]+)?\s*:?=(?![=>])|#\s*define\s+{bare}\b"
        rf"|\b(?:const|let|var|val|static|final)\s+(?:[\w<>\[\],.?]+\s+)*{bare}\b"
    )
    stops: dict[tuple[str, int], Stop] = {}
    for chunk in hits:
        if chunk.category != "code" or is_test_path(chunk.file_path) or text not in chunk.body:
            continue
        for offset, line in enumerate(chunk.body.splitlines()):
            if declaration.search(line):
                stop = _declaration_stop(table, chunk, chunk.start_line + offset, text)
                stops.setdefault((stop.file, stop.start), stop)
                break
    return list(stops.values()) if len(stops) <= MAX_NAME_DEFS else []


def _declaration_stop(table: SymbolTable | None, chunk: IndexChunk, line: int, name: str) -> Stop:
    """The function a declaration is in, or the declaration itself (its statement's lines)."""
    unit = table.enclosing(chunk.file_path, line) if table is not None else None
    if unit is not None and unit.kind in _CALLABLE_KINDS and unit.end - unit.start <= 150:
        return _stop(unit, chunk.file_path)
    lines = chunk.body.splitlines()[line - chunk.start_line :]
    depth, end = 0, line
    for offset, text in enumerate(lines[:30]):
        depth += sum(text.count(c) for c in "([{") - sum(text.count(c) for c in ")]}")
        end = line + offset
        if depth <= 0:
            break
    language = chunk.language if chunk.language else ""
    return Stop(chunk.file_path, line, end, name, "constant", language, lines[0].strip()[:200])


def _slug(url: str | None) -> str | None:
    match = _ISSUE_URL_RE.match(url or "")
    return f"{match['owner']}/{match['repo']}".lower() if match else None


def _frame_definition(table: SymbolTable, frame: Frame, file: str) -> DefRow | None:
    """The definition a frame is in: the one of the frame's function name in that file, else
    the innermost one holding the line."""
    defs = [d for d in table.defs_in(file) if d.kind not in NON_CODE_KINDS]
    function = re.sub(r"[^\w].*$", "", frame.function.split(".")[-1]) if frame.function else ""
    if function and function not in ("<module>", "<anonymous>", "<lambda>"):
        named = [d for d in defs if d.name == function]
        if len(named) == 1:
            return named[0]
        holding = [d for d in named if d.start <= frame.line <= d.end]
        if holding:
            return holding[0]
        if named:
            return min(named, key=lambda d: abs(d.start - frame.line))
    around = [d for d in defs if d.start <= frame.line <= d.end]
    return min(around, key=lambda d: d.end - d.start) if around else None


def _named(table: SymbolTable, name: str) -> list[DefRow]:
    """The code definitions ``name`` means, when it narrows them down to a few."""
    return _resolve_name(table, name)[0]


def _resolve_name(table: SymbolTable, name: str) -> tuple[list[DefRow], bool]:
    """The definitions ``name`` means (when it narrows them down to a few), and whether its
    class or module said which (`Flask.run`, `helpers.make_response`), which makes it
    specific however common the bare name is."""
    bare = name.rsplit(".", 1)[-1].rsplit("::", 1)[-1]
    if len(bare) < 3 or (bare in BUILTIN_MEMBERS and "." not in name):
        return [], False
    found = [
        d
        for d in first_overloads(table.lookup(name.replace("::", ".")))
        if d.kind not in NON_CODE_KINDS and not is_test_path(d.file)
    ]
    exact = [d for d in found if d.name == bare]
    found = exact or found
    container = name.replace("::", ".").rpartition(".")[0].rsplit(".", 1)[-1].lower()
    in_class = [d for d in found if d.parent.rsplit(".", 1)[-1].lower() == container]
    specific = bool(container and in_class)
    if container and not in_class:
        # `helpers.make_response`: a module (file or folder) rather than a class.
        in_module = [
            d
            for d in found
            if PurePosixPath(d.file).stem.lower() == container
            or container in (part.lower() for part in PurePosixPath(d.file).parent.parts)
        ]
        specific = bool(in_module)
        found = in_module or found
    return (found, specific) if 0 < len(found) <= MAX_NAME_DEFS else ([], False)


def _overlap(a: Stop, b: Stop) -> bool:
    return a.file == b.file and a.start <= b.end and b.start <= a.end


# --- tests ---------------------------------------------------------------------------------------

_TEST_AFFIXES_RE = re.compile(r"^(?:test_|tests?_)|(?:_test|_tests|_spec|Tests?|Spec|IT)$", re.I)


def related_tests(
    table: SymbolTable, places: list[Place], files: list[str], limit: int = MAX_TESTS
) -> tuple[list[IssueTest], list[str]]:
    """Tests that call the places (most places first), and test files named after the places'
    files (``test_app.py``, ``app_test.go``, ``app.spec.ts``, ``AppTest.java``)."""
    found: dict[tuple[str, int], IssueTest] = {}
    rank: dict[tuple[str, int], int] = {}
    for i, p in enumerate(places):
        unit = _definition(table, p.stop)
        if unit is None:
            continue
        for ref, caller in table.call_sites(unit):
            if not is_test_path(ref.file):
                continue
            key = (ref.file, caller.start if caller else ref.line)
            name = caller.qualified_name if caller else PurePosixPath(ref.file).name
            test = found.setdefault(key, IssueTest(ref.file, key[1], name, []))
            if p.stop.name not in test.covers:
                test.covers.append(p.stop.name)
            rank.setdefault(key, i)
    tests = sorted(found.values(), key=lambda t: (-len(t.covers), rank[(t.file, t.line)], t.file))
    named: list[str] = []
    stems = {_subject(p.stop.file): p.stop.file for p in places}
    for f in files:
        if not is_test_path(f):
            continue
        subject = _subject(f, test=True)
        if subject in stems and f not in named:
            named.append(f)
    named.sort(key=lambda f: (-_shared_dirs(f, stems[_subject(f, test=True)]), f))
    covered = {t.file for t in tests[:limit]}
    return tests[:limit], [f for f in named if f not in covered][:4]


def _definition(table: SymbolTable, stop: Stop) -> DefRow | None:
    for d in table.defs_in(stop.file):
        if d.start == stop.start and d.qualified_name == stop.name:
            return d
    return None


def _subject(path: str, *, test: bool = False) -> str:
    name = PurePosixPath(path).name
    stem = name.split(".", 1)[0] if test else PurePosixPath(path).stem
    if test:
        stem = _TEST_AFFIXES_RE.sub("", stem)
    return stem.lower().replace("_", "").replace("-", "")


def _shared_dirs(a: str, b: str) -> int:
    return len(set(PurePosixPath(a).parent.parts) & set(PurePosixPath(b).parent.parts))


# --- output --------------------------------------------------------------------------------------


def issue_payload(state: AppState, repo: RepoRecord, result: IssueMap) -> dict[str, Any]:
    """The issue map as JSON: places in reading order with why, tests and test files."""
    from glowfin.utils.links import forge_for, permalink

    forge = forge_for(repo.source) if repo.head_sha else None

    def link(file: str, start: int, end: int) -> str | None:
        return (
            permalink(forge, repo.head_sha, file, start, end) if forge and repo.head_sha else None
        )

    start = result.start
    return {
        "repo": result.repo,
        "commit": result.commit,
        "issue": {
            "title": result.issue.title,
            "url": result.issue.url,
            "number": result.issue.number,
        },
        "start": (
            {"file": start.stop.file, "start": start.stop.start, "symbol": start.stop.name}
            if start
            else None
        ),
        "places": [
            {
                "file": p.stop.file,
                "start": p.stop.start,
                "end": p.stop.end,
                "symbol": p.stop.name,
                "kind": p.stop.kind,
                "signature": p.stop.signature,
                "why": p.reasons,
                "score": round(p.score, 2),
                "permalink": link(p.stop.file, p.stop.start, p.stop.end),
            }
            for p in result.places
        ],
        "tests": [
            {
                "file": t.file,
                "line": t.line,
                "name": t.name,
                "covers": t.covers,
                "permalink": link(t.file, t.line, t.line),
            }
            for t in result.tests
        ],
        "test_files": result.test_files,
        "missing": result.missing,
    }


def issue_markdown(payload: dict[str, Any]) -> str:
    """The issue map as Markdown, with permalinks when the repository has a remote."""
    issue = payload["issue"]
    head = f"#{issue['number']}: {issue['title']}" if issue["number"] else issue["title"]
    if issue["url"]:
        head = f"[{head}]({issue['url']})"
    out = [f"# Where to look: {head}", ""]
    if not payload["places"]:
        out.append(f"Nothing in {payload['repo']} matches this issue.")
        return "\n".join(out) + "\n"
    start = payload["start"]
    first = f"{start['file']}:{start['start']}"
    out += [f"Start with {code(start['symbol'])} in {code(first)}.", ""]
    out += ["## Reading path", ""]
    for i, p in enumerate(payload["places"], 1):
        where = f"{p['file']}:{p['start']}-{p['end']}"
        where = f"[{where}]({p['permalink']})" if p["permalink"] else code(where)
        out.append(
            f"{i}. **{code(p['symbol'])}** ({p['kind']}), {where}: {inert('; '.join(p['why']))}."
        )
    if payload["tests"] or payload["test_files"]:
        out += ["", "## Tests", ""]
        for t in payload["tests"]:
            where = f"{t['file']}:{t['line']}"
            where = f"[{where}]({t['permalink']})" if t["permalink"] else code(where)
            covers = ", ".join(code(c) for c in t["covers"])
            out.append(f"- {code(t['name'])}, {where}: calls {covers}")
        for f in payload["test_files"]:
            out.append(f"- {code(f)}: tests the same file")
    if payload["missing"]:
        out += ["", "Named in the issue but not in this checkout: "]
        # Written by whoever opened the issue: a "file name" there can hold anything.
        out[-1] += ", ".join(code(m) for m in payload["missing"]) + "."
    return "\n".join(out) + "\n"
