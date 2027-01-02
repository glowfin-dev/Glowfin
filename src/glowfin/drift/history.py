"""What a repository's code contains now, and when a name or file left it.

A name the documentation mentions is only reported as gone when two things hold:

* **it is absent now**: not a word in any tracked file that isn't documentation (code,
  configuration, build files, scripts, CI, vendored and generated files all count), and
* **it was removed**: it was a word in the project's own files (vendored code excluded) at some
  earlier commit on the first-parent history of ``HEAD``.

Absence alone proves nothing (a placeholder in an example, another tool's flag, a name from
someone else's API were never here). Removal is evidence, and it comes with the commit that
removed the name, the lines it was on just before, and what replaced it when the same commit
added something similar (a rename).

Revisions are read as words: ``git ls-tree`` lists a revision's files and ``git cat-file
--batch`` streams their contents, split into words in Python. Contents are cached by blob id, so
the files that two revisions share are read once. History is sampled at exponentially spaced
first-parent commits (``HEAD``, ``HEAD~16``, ``HEAD~32``, ...), then the commit that removed a
name is found by binary search between the last sample that had it and the next one that
didn't.

Case: ``UPPER_CASE`` names match exactly (an environment variable is not the attribute that
shares its letters); ``CamelCase`` names match words that have capitals inside them too,
ignoring case (the docs' ``maxRetries`` is the Go field ``MaxRetries``, ``serverUrl`` is
``serverURL``, but the class ``TypeAdapters`` is not the package ``typeadapters``), and any word
of a dependency manifest (``MarkupSafe`` is ``markupsafe>=2.1`` in ``pyproject.toml``); all
other names ignore case, which errs on the side of "still exists".
"""

from __future__ import annotations

import difflib
import functools
import json
import re
import subprocess
import threading
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from glowfin.drift.docset import is_doc_path
from glowfin.utils.lines import split_lines
from glowfin.utils.logger import get_logger
from glowfin.utils.shell import shell_quote

logger = get_logger("drift.history")

_WORD_RE = re.compile(rb"[a-z_][a-z0-9_]*(?:-[a-z0-9_]+)*")
_MAX_BLOB = 2_000_000
_VENDORED = ("vendor/", "third_party/", "third-party/", "node_modules/", "bower_components/")
_EMPTY: frozenset[bytes] = frozenset()


_CONSTANT_RE = re.compile(rb"(?<![A-Za-z0-9_])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?![A-Za-z0-9_])")
_CONSTANT_NAME_RE = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
# Any word as written, to find those with capitals inside them (maxRetries, TypeAdapters).
_CASED_RE = re.compile(rb"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*(?![A-Za-z0-9_])")
_CASED = b"^"  # marks the key of a CamelCase name: ^ + the name in lower case
# Dependency manifests and lock files: package names there are case-insensitive.
_MANIFEST_RE = re.compile(
    r"(^|/)(requirements[^/]*\.(txt|in)|constraints[^/]*\.txt|pyproject\.toml|setup\.(cfg|py)|"
    r"Pipfile(\.lock)?|[^/]+\.lock|package(-lock)?\.json|pnpm-lock\.yaml|Cargo\.toml|go\.(mod|sum)|"
    r"Gemfile|[^/]+\.gemspec|pom\.xml|build\.gradle(\.kts)?|environment[^/]*\.ya?ml)$"
)


def _camel_name(name: str) -> bool:
    """A capital after the first letter, and not all capitals: maxRetries, HTTPClient."""
    rest = name[1:]
    return rest != rest.lower() and name != name.upper()


def _cased(word: bytes) -> bool:
    rest = word[1:]
    return rest != rest.lower()


def words_of(data: bytes, manifest: bool = False) -> set[bytes]:
    """Every word in ``data`` (lowercased), each part of a dashed word (``dry-run`` gives
    ``dry-run``, ``dry`` and ``run``), ``UPPER_CASE`` names as written (an environment variable
    or a constant is its own name, not the ``max_form_parts`` attribute that shares its
    letters) and the words with capitals inside them, marked (see :func:`key`). In a
    ``manifest``, every word counts as one with capitals (package names ignore case)."""
    found = set(_WORD_RE.findall(data.lower()))
    for word in [w for w in found if b"-" in w]:
        found.update(word.split(b"-"))
    found.update(_CONSTANT_RE.findall(data))
    if manifest:
        found.update(_CASED + w for w in list(found) if w == w.lower())
    else:
        found.update(_CASED + w.lower() for w in _CASED_RE.findall(data) if _cased(w))
    return found


def key(name: str) -> bytes:
    """How a name is compared with the words of the code: ``UPPER_CASE`` names exactly,
    ``CamelCase`` names with words that have capitals inside them too, ignoring case
    (``maxRetries`` in the docs is ``MaxRetries`` in a Go struct; ``TypeAdapters`` is not the
    ``typeadapters`` package), all others ignoring case."""
    if _CONSTANT_NAME_RE.fullmatch(name):
        return name.encode("utf-8", "ignore")
    if _camel_name(name):
        return _CASED + name.lower().encode("utf-8", "ignore")
    return name.lower().encode("utf-8", "ignore")


def _word(k: bytes) -> bytes:
    """The name a key stands for, without its mark."""
    return k[1:] if k.startswith(_CASED) else k


def _norm(token: bytes, k: bytes) -> bytes:
    """A word of the code as it compares with ``k``."""
    if k.startswith(_CASED):
        return _CASED + token.lower() if _cased(token) else token.lower()
    if k == k.upper():
        return token
    return token.lower()


def _contains(data: bytes, k: bytes) -> bool:
    """Whether ``k`` may occur in ``data`` (a quick substring test, in ``k``'s way of
    comparing)."""
    if k.startswith(_CASED) or k == k.lower():
        return _word(k) in data.lower()
    return k in data


def _matcher(k: bytes) -> Callable[[bytes], bool]:
    """Whether a line has ``k`` as a word on its own ("--verbose" and "-v" count,
    "foo-verbose" doesn't), in ``k``'s way of comparing."""
    word = _word(k)
    exact = k == k.upper() and not k.startswith(_CASED) and k != k.lower()
    pattern = re.compile(
        rb"(?<![A-Za-z0-9_])(?<![A-Za-z0-9_]-)"
        + re.escape(word)
        + rb"(?![A-Za-z0-9_]|-[A-Za-z0-9_])",
        0 if exact else re.IGNORECASE,
    )
    if not k.startswith(_CASED):
        return lambda line: pattern.search(line) is not None
    return lambda line: any(_cased(m.group(0)) for m in pattern.finditer(line))


@dataclass(frozen=True)
class Commit:
    sha: str
    date: str  # ISO date
    subject: str

    @property
    def short(self) -> str:
        return self.sha[:9]


@dataclass
class Removal:
    """Evidence that ``name`` (a word, or a file path) was removed."""

    name: str
    commit: Commit | None  # None: removed in uncommitted changes
    before: list[tuple[str, int, str]] = field(default_factory=list)  # (file, line, text)
    renamed_to: str | None = None


# Whether a file (path, decoded lines) defines a name: see History.definition_removals.
Defines = Callable[[str, str, list[str]], bool]

# How much of the code before a removal is read to tell a definition from a use.
_EVIDENCE_FILES = 150
_EVIDENCE_LINES = 300


def _vendored(path: str) -> bool:
    return path.startswith(_VENDORED) or any(f"/{v}" in path for v in _VENDORED)


# Website sources, documentation examples and translation catalogues: a name that only ever
# appeared there was never part of the code, so its disappearance is not evidence of drift.
_SITE_RE = re.compile(
    r"(^|/)(site|website|docs?|documentation|docs_src|i18n|l10n|locales?|translations?)/"
)


# Spell-checker word lists hold every word the docs use, not names the code defines.
_WORDLIST_RE = re.compile(
    r"(^|/)(\.github/actions/spelling/|\.?cspell[^/]*\.(json|ya?ml)$|\.?codespell[^/]*$|"
    r"_?typos\.toml$|\.?(spelling_)?word[-_]?list[^/]*\.txt$|[^/]*\.dic$|"
    r"\.?spelling[^/]*\.txt$|\.?words\.txt$)"
)


@functools.lru_cache(maxsize=262_144)  # asked for every file of every revision read
def _evidence(path: str) -> bool:
    """Whether ``path`` can show that a name was part of the code."""
    return (
        not is_doc_path(path)
        and not _vendored(path)
        and not _SITE_RE.search(path)
        and not _WORDLIST_RE.search(path)
    )


def _is_drift_report(data: bytes) -> bool:
    """Whether ``data`` is a JSON or SARIF drift report written by Glowfin."""
    if not data.lstrip()[:1] == b"{":
        return False
    if b'"findings"' not in data and b'"Glowfin"' not in data:
        return False
    try:
        parsed = json.loads(data)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return False
    if not isinstance(parsed, dict):
        return False
    findings = parsed.get("findings")
    counts = parsed.get("counts")
    if (
        isinstance(findings, list)
        and isinstance(counts, dict)
        and isinstance(parsed.get("has_contradictions"), bool)
        and isinstance(parsed.get("min_confidence"), str)
        and all(isinstance(v, int) and not isinstance(v, bool) for v in counts.values())
        and all(isinstance(f, dict) for f in findings)
    ):
        return True
    runs = parsed.get("runs")
    if isinstance(runs, list) and isinstance(parsed.get("version"), str):
        for run in runs:
            if not isinstance(run, dict):
                continue
            tool = run.get("tool")
            driver = tool.get("driver") if isinstance(tool, dict) else None
            if isinstance(driver, dict) and driver.get("name") == "Glowfin":
                return True
    return False


def _normalize_exclude(root: Path, exclude: Iterable[str | Path]) -> frozenset[str]:
    """Turn ``exclude`` entries into repo-relative POSIX paths, ignoring ones outside ``root``."""
    out: set[str] = set()
    for item in exclude:
        path = Path(item)
        resolved = path.resolve() if path.is_absolute() else (root / path).resolve()
        try:
            out.add(resolved.relative_to(root).as_posix())
        except ValueError:
            continue
    return frozenset(out)


class History:
    """A git checkout's words and files, now and at earlier commits (see the module docstring).

    Without git (a plain folder) only :meth:`present_now` works; every name is then treated as
    having no history, so no name is reported as removed."""

    def __init__(self, root: str | Path, *, exclude: Iterable[str | Path] = ()) -> None:
        self.root = Path(root).expanduser().resolve()
        has_git = (self.root / ".git").exists()
        self.is_git = has_git and self._git_ok("rev-parse", "HEAD")
        # Why git won't read this repository, and the fix (None: it can, or there's no .git).
        self.untrusted = self._untrusted() if has_git and not self.is_git else None
        self.shallow = self.is_git and self._git("rev-parse", "--is-shallow-repository") == "true"
        self._exclude = _normalize_exclude(self.root, exclude)
        self._report_cache: dict[str, bool] = {}  # rel -> whether it's a Glowfin report now
        self._report_blobs: dict[str, bool] = {}  # blob sha -> whether it's a Glowfin report
        self._first_parent: list[str] | None = None
        self._blob_words: dict[str, frozenset[bytes]] = {}
        self._wanted: frozenset[bytes] = _EMPTY
        self._trees: dict[str, dict[str, str]] = {}  # rev -> {path: blob}
        self._now: set[bytes] | None = None  # every word of the working tree's non-doc files
        self._upstreams: list[str] | None = None
        self._published: dict[str, bool] = {}

    def _is_excluded_now(self, rel: str) -> bool:
        if rel in self._exclude:
            return True
        cached = self._report_cache.get(rel)
        if cached is not None:
            return cached
        path = self.root / rel
        try:
            if path.is_symlink() or path.stat().st_size > _MAX_BLOB:
                is_report = False
            else:
                is_report = _is_drift_report(path.read_bytes())
        except OSError:
            is_report = False
        self._report_cache[rel] = is_report
        return is_report

    def _is_report_blob(self, sha: str, data: bytes) -> bool:
        cached = self._report_blobs.get(sha)
        if cached is not None:
            return cached
        is_report = _is_drift_report(data)
        self._report_blobs[sha] = is_report
        return is_report

    # --- git plumbing ----------------------------------------------------------------------

    def _run(self, *args: str, input: bytes | None = None, timeout: float = 120) -> bytes:
        try:
            done = subprocess.run(
                ["git", "-C", str(self.root), *args],
                input=input,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("git %s failed: %s", args[0], exc)
            return b""
        if done.returncode != 0:
            logger.debug("git %s: %s", " ".join(args[:3]), done.stderr.decode(errors="replace"))
            return b""
        return done.stdout

    def _git(self, *args: str) -> str:
        return self._run(*args).decode("utf-8", "replace").strip()

    def _git_ok(self, *args: str) -> bool:
        try:
            return (
                subprocess.run(
                    ["git", "-C", str(self.root), *args], capture_output=True, check=False
                ).returncode
                == 0
            )
        except OSError:
            return False

    def _untrusted(self) -> str | None:
        """What to tell the user if git refuses the folder because another user owns it."""
        try:
            done = subprocess.run(
                ["git", "-C", str(self.root), "rev-parse", "HEAD"], capture_output=True, check=False
            )
        except OSError:
            return None
        if b"safe.directory" not in done.stderr:  # the setting's name is never translated
            return None
        return (
            "Git doesn't trust this folder because another user owns it, so its history wasn't "
            "checked. If you trust it, run: "
            f"`git config --global --add safe.directory {shell_quote(self.root.as_posix())}`"
        )

    def _cat_blobs(self, shas: list[str]) -> Iterator[tuple[str, bytes]]:
        """Stream the contents of ``shas`` (a writer thread feeds git so neither side blocks)."""
        if not shas:
            return
        proc = subprocess.Popen(
            ["git", "-C", str(self.root), "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdin is not None and proc.stdout is not None
        stdin = proc.stdin

        def feed() -> None:
            try:
                stdin.write(("\n".join(shas) + "\n").encode())
                stdin.close()
            except OSError:
                pass

        threading.Thread(target=feed, daemon=True).start()
        out = proc.stdout
        try:
            for sha in shas:
                header = out.readline().split()
                if len(header) < 3 or header[1] == b"missing":
                    continue
                size = int(header[2])
                data = out.read(size)
                out.read(1)
                yield sha, data
        finally:
            out.close()
            proc.wait()

    # --- now ---------------------------------------------------------------------------------

    def files_now(self) -> list[str]:
        """Tracked and untracked (not ignored) files of the working tree."""
        if self.is_git:
            listed = self._run("ls-files", "-z", "--cached", "--others", "--exclude-standard")
            return sorted({p for p in listed.decode("utf-8", "replace").split("\0") if p})
        from glowfin.ingestion.walker import git_files

        # A checkout git won't read, or a folder inside one: ignored files stay out there too.
        unignored = git_files(self.root)
        if unignored is not None:
            return unignored
        return sorted(
            p.relative_to(self.root).as_posix()
            for p in self.root.rglob("*")
            if p.is_file() and ".git" not in p.parts
        )

    def words_now(self) -> set[bytes]:
        """Every word of the working tree's non-documentation files (read once)."""
        if self._now is None:
            words: set[bytes] = set()
            for rel in self.files_now():
                if is_doc_path(rel) or rel in self._exclude:
                    continue
                path = self.root / rel
                try:
                    if path.is_symlink() or path.stat().st_size > _MAX_BLOB:
                        continue
                    data = path.read_bytes()
                except OSError:
                    continue
                is_report = _is_drift_report(data)
                self._report_cache[rel] = is_report
                if is_report:
                    continue
                if b"\0" not in data[:8000]:
                    words |= words_of(data, manifest=bool(_MANIFEST_RE.search(rel)))
            self._now = words
        return self._now

    def lines_now(
        self, names: Iterable[str], context: int = 8, limit: int = 200
    ) -> list[tuple[str, int, str, list[str]]]:
        """Lines of the working tree's non-documentation files that have any of ``names`` as a
        word, each with up to ``context`` lines before it (attributes, decorators)."""
        keys = {key(n) for n in names if n}
        if not keys or not self.is_git:
            return []
        args = [a for k in sorted(keys) for a in ("-e", _word(k).decode("utf-8", "replace"))]
        # git finds the candidate lines (path NUL number NUL text); the exact match is ours.
        listed = self._run("grep", "-n", "-z", "-I", "-i", "-w", "-F", "--untracked", *args)
        matchers = [_matcher(k) for k in keys]
        hits: dict[str, list[tuple[int, bytes]]] = {}
        count = 0
        for record in listed.split(b"\n"):
            parts = record.split(b"\0", 2)
            if len(parts) != 3 or not parts[1].isdigit():
                continue
            rel = parts[0].decode("utf-8", "replace")
            if (
                is_doc_path(rel)
                or self._is_excluded_now(rel)
                or not any(match(parts[2]) for match in matchers)
            ):
                continue
            hits.setdefault(rel, []).append((int(parts[1]), parts[2]))
            count += 1
            if count >= limit:
                break
        out: list[tuple[str, int, str, list[str]]] = []
        for rel, found in hits.items():
            lines: list[str] = []
            if context:
                try:
                    lines = (self.root / rel).read_bytes().decode("utf-8", "replace").split("\n")
                except OSError:
                    continue
            for number, raw in found:
                text = raw.decode("utf-8", "replace").rstrip("\r")
                before = [b.rstrip("\r") for b in lines[max(0, number - 1 - context) : number - 1]]
                out.append((rel, number, text, before))
        return out

    def expect(self, names: Iterable[str]) -> None:
        """Get ready to look for all of ``names`` in history, so that the searches for any of
        them (:meth:`removals`, :meth:`definition_removals`) read each file once."""
        wanted = frozenset(key(n) for n in names if n)
        if not wanted <= self._wanted:
            self._blob_words.clear()
            self._wanted = wanted | self._wanted

    def published(self, sha: str) -> bool:
        """Whether a commit is on the remote's branch (so a link to it on the forge works),
        not only in this checkout."""
        if not self.is_git or not sha:
            return False
        if sha not in self._published:
            if self._upstreams is None:
                refs = ("@{upstream}", "refs/remotes/origin/HEAD")
                self._upstreams = [
                    r for r in refs if self._git_ok("rev-parse", "--verify", "-q", r)
                ]
            if self._upstreams:
                found = any(
                    self._git_ok("merge-base", "--is-ancestor", sha, ref) for ref in self._upstreams
                )
            else:
                found = bool(self._git("branch", "-r", "--contains", sha))
            self._published[sha] = found
        return self._published[sha]

    def ignored(self, paths: Iterable[str]) -> set[str]:
        """Which of ``paths`` the repository's ignore files cover: build outputs (``configure``,
        ``target/release/rg``) and local files, whose absence from git says nothing."""
        wanted = [p.strip("/") for p in dict.fromkeys(paths) if p.strip("/")]
        if not self.is_git or not wanted:
            return set()
        data = "".join(f"{p}\0" for p in wanted).encode()
        out = self._run("check-ignore", "--stdin", "-z", "--no-index", input=data)
        return {p.decode("utf-8", "replace") for p in out.split(b"\0") if p}

    def present_now(self, names: Iterable[str]) -> set[str]:
        """Which of ``names`` are words in the working tree's non-documentation files."""
        now = self.words_now()
        return {n for n in names if key(n) in now}

    # --- history -----------------------------------------------------------------------------

    def first_parent(self) -> list[str]:
        """``HEAD`` and its first-parent ancestors, newest first."""
        if self._first_parent is None:
            out = self._git("rev-list", "--first-parent", "HEAD") if self.is_git else ""
            self._first_parent = out.split()
        return self._first_parent

    def samples(self) -> list[int]:
        """Offsets into :meth:`first_parent` to read: 0, 16, 32, 64, ... and the oldest."""
        count = len(self.first_parent())
        if count == 0:
            return []
        offsets = [0]
        step = 16
        while step < count:
            offsets.append(step)
            step *= 2
        if count - 1 not in offsets:
            offsets.append(count - 1)
        return offsets

    def tree(self, rev: str) -> dict[str, str]:
        """``{path: blob}`` of a revision's files."""
        if rev not in self._trees:
            out = self._run(
                "ls-tree",
                "-r",
                "-z",
                "--format=%(objecttype) %(objectname) %(objectsize) %(path)",
                rev,
            )
            files: dict[str, str] = {}
            for record in out.decode("utf-8", "replace").split("\0"):
                parts = record.split(" ", 3)
                if len(parts) != 4 or parts[0] != "blob":
                    continue
                kind, sha, size, path = parts
                if size == "-" or int(size) > _MAX_BLOB:
                    files[path] = ""  # listed (it exists) but too big to read
                else:
                    files[path] = sha
            self._trees[rev] = files
        return self._trees[rev]

    def _words_at(self, rev: str, wanted: frozenset[bytes]) -> set[bytes]:
        """Which of ``wanted`` are words in the project's own non-documentation files at ``rev``."""
        if not wanted <= self._wanted:  # words cached for another search: read again
            self._blob_words.clear()
            self._wanted = wanted
        files = [
            (path, sha)
            for path, sha in self.tree(rev).items()
            if sha and _evidence(path) and path not in self._exclude
        ]
        blobs = [sha for _, sha in files]
        manifests = {sha for path, sha in files if _MANIFEST_RE.search(path)}
        todo = [sha for sha in dict.fromkeys(blobs) if sha not in self._blob_words]
        for sha, data in self._cat_blobs(todo):
            if b"\0" in data[:8000] or self._is_report_blob(sha, data):
                self._blob_words[sha] = _EMPTY
                continue
            hits = words_of(data, manifest=sha in manifests) & self._wanted
            self._blob_words[sha] = frozenset(hits) if hits else _EMPTY
        found: set[bytes] = set()
        for sha in blobs:
            found |= self._blob_words.get(sha, _EMPTY)
        return found & wanted

    def _paths_at(self, rev: str) -> set[str]:
        files = self.tree(rev)
        dirs = {"/".join(p.split("/")[: i + 1]) for p in files for i in range(p.count("/"))}
        return set(files) | dirs

    def removals(self, names: Iterable[str]) -> dict[str, Removal]:
        """For each of ``names`` (absent now) that the project's code once had: when it went."""
        unique = list(dict.fromkeys(names))
        existing = self.present_now(unique)
        names = [n for n in unique if n not in existing]
        if not self.is_git or not names:
            return {}
        by_key: dict[bytes, list[str]] = {}
        for n in names:
            by_key.setdefault(key(n), []).append(n)
        wanted = frozenset(by_key)
        lineage = self.first_parent()
        offsets = self.samples()
        # The newest sample that has each name.
        last_seen: dict[bytes, int] = {}
        newer_absent: dict[bytes, int] = {}
        remaining = set(wanted)
        previous = -1  # the working tree
        for offset in offsets:
            if not remaining:
                break
            present = self._words_at(lineage[offset], wanted) & remaining
            for k in present:
                last_seen[k] = offset
                newer_absent[k] = previous
            remaining -= present
            previous = offset
        # Binary search between "absent" and "present" for the commit that removed each name.
        boundary: dict[bytes, int] = {}

        def search(group: set[bytes], absent: int, present: int) -> None:
            if not group:
                return
            if present - absent <= 1:
                for k in group:
                    boundary[k] = present
                return
            mid = (absent + present) // 2
            here = self._words_at(lineage[mid], wanted) & group
            search(here, absent, mid)
            search(group - here, mid, present)

        groups: dict[tuple[int, int], set[bytes]] = {}
        for k, offset in last_seen.items():
            groups.setdefault((newer_absent[k], offset), set()).add(k)
        for (gone_at, seen_at), group in groups.items():
            if gone_at < 0:
                for k in group:
                    boundary[k] = 0  # present at HEAD: removed in the working tree
            else:
                search(group, gone_at, seen_at)

        commits = self._commits({lineage[b - 1] for b in boundary.values() if b > 0})
        out: dict[str, Removal] = {}
        for k, b in boundary.items():
            first = by_key[k][0]
            commit = commits.get(lineage[b - 1]) if b > 0 else None
            before = self._lines_with(lineage[b], first, limit=_EVIDENCE_LINES)
            renamed = self._rename(lineage[b], lineage[b - 1], first) if b > 0 else None
            for name in by_key[k]:
                out[name] = Removal(name, commit, before, renamed)
        return out

    def definition_removals(self, names: Iterable[str], defines: Defines) -> dict[str, Removal]:
        """For each of ``names`` that nothing in the working tree defines any more, though the
        word may remain: the commit after which nothing did.

        ``defines(name, path, lines)`` says whether one of the project's own files (its decoded
        lines) defines ``name``; it is only asked about files that have the word. This is
        :meth:`removals` with definitions in place of words, for a command whose function was
        renamed while its name stays in help texts, or an environment variable the code
        stopped reading while a Dockerfile still sets it. Names defined now, or never, are
        left out."""
        unique = list(dict.fromkeys(names))
        if not self.is_git or not unique:
            return {}
        unique = [n for n in unique if n not in self._defined_now(unique, defines)]
        if not unique:
            return {}
        keys = {n: key(n) for n in unique}
        wanted = frozenset(keys.values())
        verdicts: dict[tuple[str, str, str], bool] = {}  # (name, path, blob) -> defines

        def defined_at(rev: str, group: set[str]) -> set[str]:
            self._words_at(rev, wanted)
            asks: dict[str, list[tuple[str, str]]] = {}  # blob -> [(name, path)]
            found: set[str] = set()
            for path, sha in self.tree(rev).items():
                words = (
                    self._blob_words.get(sha, _EMPTY)
                    if sha and _evidence(path) and path not in self._exclude
                    else _EMPTY
                )
                for name in group:
                    if keys[name] not in words:
                        continue
                    verdict = verdicts.get((name, path, sha))
                    if verdict is None:
                        asks.setdefault(sha, []).append((name, path))
                    elif verdict:
                        found.add(name)
            for sha, data in self._cat_blobs(list(asks)):
                lines = split_lines(data.decode("utf-8", "replace"))
                for name, path in asks[sha]:
                    verdicts[(name, path, sha)] = verdict = defines(name, path, lines)
                    if verdict:
                        found.add(name)
            return found

        lineage = self.first_parent()
        last_seen: dict[str, int] = {}
        newer_absent: dict[str, int] = {}
        remaining = set(unique)
        previous = -1
        for offset in self.samples():
            if not remaining:
                break
            present = defined_at(lineage[offset], remaining)
            for n in present:
                last_seen[n], newer_absent[n] = offset, previous
            remaining -= present
            previous = offset
        boundary: dict[str, int] = {}

        def search(group: set[str], absent: int, present: int) -> None:
            if not group:
                return
            if present - absent <= 1:
                for n in group:
                    boundary[n] = present
                return
            mid = (absent + present) // 2
            here = defined_at(lineage[mid], group)
            search(here, absent, mid)
            search(group - here, mid, present)

        groups: dict[tuple[int, int], set[str]] = {}
        for n, offset in last_seen.items():
            groups.setdefault((newer_absent[n], offset), set()).add(n)
        for (gone_at, seen_at), group in groups.items():
            if gone_at < 0:
                for n in group:
                    boundary[n] = 0
            else:
                search(group, gone_at, seen_at)

        commits = self._commits({lineage[b - 1] for b in boundary.values() if b > 0})
        out: dict[str, Removal] = {}
        for n, b in boundary.items():
            self._words_at(lineage[b], wanted)  # the evidence below reads the cached words
            out[n] = Removal(
                n,
                commits.get(lineage[b - 1]) if b > 0 else None,
                self._lines_with(lineage[b], n, limit=_EVIDENCE_LINES),
                self._rename(lineage[b], lineage[b - 1], n) if b > 0 else None,
            )
        return out

    def _defined_now(self, names: list[str], defines: Defines) -> set[str]:
        """Which of ``names`` the working tree's own files define."""
        out: set[str] = set()
        for name in names:
            k = key(name)
            listed = self._git(
                "grep", "-l", "-I", "-i", "-w", "-F", "--untracked", "-e", _word(k).decode()
            )
            for rel in listed.splitlines():
                if not rel or not _evidence(rel) or rel in self._exclude:
                    continue
                try:
                    data = (self.root / rel).read_bytes()
                except OSError:
                    continue
                is_report = _is_drift_report(data)
                self._report_cache[rel] = is_report
                if is_report:
                    continue
                if defines(name, rel, split_lines(data.decode("utf-8", "replace"))):
                    out.add(name)
                    break
        return out

    def path_removals(self, paths: Iterable[str]) -> dict[str, Removal]:
        """For each of ``paths`` (absent now) that once existed: when it was deleted or moved."""
        paths = list(dict.fromkeys(p.strip("/") for p in paths))
        if not self.is_git or not paths:
            return {}
        lineage = self.first_parent()
        last_seen: dict[str, int] = {}
        newer_absent: dict[str, int] = {}
        remaining = set(paths)
        previous = -1
        for offset in self.samples():
            if not remaining:
                break
            present = self._paths_at(lineage[offset]) & remaining
            for p in present:
                last_seen[p], newer_absent[p] = offset, previous
            remaining -= present
            previous = offset
        boundary: dict[str, int] = {}

        def search(group: set[str], absent: int, present: int) -> None:
            if not group:
                return
            if present - absent <= 1:
                for p in group:
                    boundary[p] = present
                return
            mid = (absent + present) // 2
            here = self._paths_at(lineage[mid]) & group
            search(here, absent, mid)
            search(group - here, mid, present)

        for p, offset in last_seen.items():
            if newer_absent[p] < 0:
                boundary[p] = 0
            else:
                search({p}, newer_absent[p], offset)
        commits = self._commits({lineage[b - 1] for b in boundary.values() if b > 0})
        out: dict[str, Removal] = {}
        for p, b in boundary.items():
            removal = Removal(p, commits.get(lineage[b - 1]) if b > 0 else None)
            if b > 0:
                removal.renamed_to = self._path_rename(lineage[b], lineage[b - 1], p)
            out[p] = removal
        return out

    def versions(self, path: str, limit: int = 300) -> list[tuple[str, str]]:
        """``(commit, blob)`` for the first-parent commits that changed ``path``, newest first
        (at most ``limit``); the blob is ``""`` where the commit deleted the file."""
        if not self.is_git:
            return []
        out = self._git(
            "log",
            "--first-parent",
            "--diff-merges=first-parent",
            "--no-renames",
            "--raw",
            "--no-abbrev",
            f"-n{limit}",
            "--format=%x00%H",
            "--",
            path,
        )
        found: list[tuple[str, str]] = []
        for record in out.split("\0"):
            lines = record.strip().splitlines()
            if not lines:
                continue
            blob = ""
            for line in lines[1:]:
                # :100644 100644 <old> <new> M\t<path>
                meta, _, changed = line.partition("\t")
                parts = meta.split()
                if changed == path and len(parts) >= 5:
                    blob = "" if parts[4].startswith("D") else parts[3]
            found.append((lines[0].strip(), blob))
        return found

    def iter_blobs(self, shas: Iterable[str]) -> Iterator[tuple[str, bytes]]:
        """Read each requested blob once without holding all the contents in memory."""
        return self._cat_blobs([s for s in dict.fromkeys(shas) if s])

    def blobs(self, shas: Iterable[str]) -> dict[str, bytes]:
        """The contents of ``shas`` (blob ids)."""
        return dict(self.iter_blobs(shas))

    def commit(self, sha: str) -> Commit | None:
        return self._commits({sha}).get(sha)

    # --- details of a removal ----------------------------------------------------------------

    def _commits(self, shas: set[str]) -> dict[str, Commit]:
        if not shas:
            return {}
        out = self._git("log", "--no-walk=unsorted", "--format=%H%x09%as%x09%s", *sorted(shas))
        commits = {}
        for line in out.splitlines():
            parts = line.split("\t", 2)
            if len(parts) == 3:
                commits[parts[0]] = Commit(*parts)
        return commits

    def _lines_with(self, rev: str, name: str, limit: int) -> list[tuple[str, int, str]]:
        """Lines of the project's own files at ``rev`` that contain ``name`` as a word."""
        k = key(name)
        match = _matcher(k)
        candidates = sorted(
            (
                (path, sha)
                for path, sha in self.tree(rev).items()
                if sha
                and _evidence(path)
                and path not in self._exclude
                and k in self._blob_words.get(sha, _EMPTY)
            ),
            key=lambda item: _is_test(item[0]),  # the project's own files first
        )[:_EVIDENCE_FILES]
        lines: list[tuple[str, int, str]] = []
        by_sha = dict(self._cat_blobs([sha for _, sha in candidates]))
        for path, sha in candidates:
            data = by_sha.get(sha)
            if data is None:
                continue
            in_file = 0
            for number, line in enumerate(data.splitlines(), start=1):
                if match(line):
                    # Indentation kept: "^name = 1" (module level) and "    name=1," (a
                    # keyword argument) mean different things.
                    lines.append((path, number, line.decode("utf-8", "replace").rstrip()[:240]))
                    in_file += 1
                    if in_file >= 25:
                        break
            if len(lines) >= limit:
                break
        lines.sort(key=lambda item: (_is_test(item[0]), item[0], item[1]))
        return lines[:limit]

    def _changed(self, old: str, new: str) -> list[tuple[str, str, str]]:
        """``(path, old blob, new blob)`` for the non-documentation files a commit changed."""
        before, after = self.tree(old), self.tree(new)
        return [
            (path, before.get(path, ""), after.get(path, ""))
            for path in set(before) | set(after)
            if before.get(path) != after.get(path) and _evidence(path) and path not in self._exclude
        ]

    def _rename(self, old: str, new: str, name: str) -> str | None:
        """What the removing commit put in the name's place.

        First choice: the word that replaced it *in place* on lines the commit edited
        (``def old_helper():`` -> ``def new_helper():``, ``"--verbose"`` -> ``"--loud"``), most
        often across the edited lines, preferring the project's own code to its tests. Failing
        that, the most similar word (>= 0.8) the commit added. Either way the word must still
        exist, and only names, not values or keywords, are suggested."""
        changed = self._changed(old, new)
        if not changed or len(changed) > 400:
            return None
        olds = {
            sha: data
            for sha, data in self._cat_blobs([o for _, o, _ in changed if o])
            if not self._is_report_blob(sha, data)
        }
        news = {
            sha: data
            for sha, data in self._cat_blobs([n for _, _, n in changed if n])
            if not self._is_report_blob(sha, data)
        }
        target = key(name)
        now = self.words_now()
        votes: dict[bytes, float] = {}
        originals: dict[bytes, str] = {}
        for path, o, n in changed:
            before_data, after_data = olds.get(o), news.get(n)
            if before_data is None or after_data is None or not _contains(before_data, target):
                continue
            weight = 1.0 if _is_test(path) else 2.0
            for word, raw in _replacements(before_data, after_data, target):
                if word != target and (word in now or word.lower() in now) and _name_like(word):
                    votes[word] = votes.get(word, 0.0) + weight
                    originals.setdefault(word, raw)
        if votes:
            best = max(votes, key=lambda w: (votes[w], _similarity(target, w)))
            return originals[best]
        before: set[bytes] = set()
        after: set[bytes] = set()
        for _, o, n in changed:
            if o in olds:
                before |= words_of(olds[o])
            if n in news:
                text = news[n]
                after |= words_of(text)
                for raw_word in _TOKEN_RE.findall(text):
                    originals.setdefault(raw_word.lower(), raw_word.decode("utf-8", "replace"))
        added = [w for w in after - before if len(w) > 2 and w in now]
        best_word, best_score = None, 0.0
        for word in added:
            score = _similarity(target, word)
            if score > best_score:
                best_word, best_score = word, score
        if best_word is None or best_score < 0.8:
            return None
        plain = _word(best_word)
        return originals.get(plain, plain.decode("utf-8", "replace"))

    def _path_rename(self, old: str, new: str, path: str) -> str | None:
        """Where the commit moved ``path``: a file's new name, or a folder's when every file
        it moved out of the folder went to the same new folder (not a folder split in two)."""
        out = self._git("diff", "-M", "--name-status", "--diff-filter=R", old, new)
        folders: set[str] = set()
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            if parts[1] == path:
                return parts[2]
            if parts[1].startswith(path + "/"):
                inside = parts[1][len(path) :]
                if not parts[2].endswith(inside):
                    return None  # renamed inside the folder too: no one new place
                folders.add(parts[2][: len(parts[2]) - len(inside)])
        return folders.pop() if len(folders) == 1 else None


_TOKEN_RE = re.compile(rb"[A-Za-z_][A-Za-z0-9_]*(?:-[A-Za-z0-9_]+)*")
_NOT_NAMES = frozenset(
    b"none null nil true false self this cls return if else for while in is not and or new "
    b"let var const def func fn".split()
)


def _name_like(word: bytes) -> bool:
    return len(word) > 1 and word not in _NOT_NAMES


def _replacements(before: bytes, after: bytes, target: bytes) -> Iterator[tuple[bytes, str]]:
    """Single words that took ``target``'s place on lines a change edited."""
    old_lines, new_lines = before.splitlines(), after.splitlines()
    lines = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in lines.get_opcodes():
        if tag != "replace":
            continue
        for old_line, new_line in zip(old_lines[i1:i2], new_lines[j1:j2], strict=False):
            if not _contains(old_line, target) or len(old_line) > 400:
                continue
            if difflib.SequenceMatcher(None, old_line, new_line).ratio() < 0.5:
                continue  # rewritten, not edited
            old_tokens = _TOKEN_RE.findall(old_line)
            new_tokens = _TOKEN_RE.findall(new_line)
            tokens = difflib.SequenceMatcher(
                None, [_norm(t, target) for t in old_tokens], [_norm(t, target) for t in new_tokens]
            )
            for op, a1, a2, b1, b2 in tokens.get_opcodes():
                if op == "replace" and a2 - a1 == 1 and b2 - b1 == 1:
                    if _norm(old_tokens[a1], target) == target:
                        new = new_tokens[b1]
                        yield _norm(new, target), new.decode("utf-8", "replace")


def _similarity(a: bytes, b: bytes) -> float:
    """How alike two names are, ignoring case and separators (``max_retries`` ~ ``maxRetries``)."""
    plain_a = re.sub(rb"[-_]", b"", _word(a).lower())
    plain_b = re.sub(rb"[-_]", b"", _word(b).lower())
    if plain_a == plain_b:
        return 1.0
    return difflib.SequenceMatcher(None, plain_a, plain_b).ratio()


def _is_test(path: str) -> bool:
    lower = path.lower()
    return any(t in lower for t in ("test", "spec", "fixture", "e2e", "example"))
