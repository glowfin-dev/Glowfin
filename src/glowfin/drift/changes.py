"""Drift a change caused, for pull requests: ``glowfin drift --changed-since <ref>``.

A pull request should be held to the drift it introduces, not to everything already stale in the
repository. Detection still runs on all the documentation (verdicts are cached, so unchanged
statements cost nothing), and the report keeps the findings the change is responsible for:

* in a documentation file the change edited;
* pointing at code the change edited;
* a stale reference or broken link whose name, file or heading one of its commits removed. A merge
  that only brings in the base branch isn't one of them: what it removed, the base branch removed;
* a broken link whose target (a file, or the page whose heading went) the change touched.

``previous-release`` stands for the newest tag before ``HEAD`` (the release before the one at
``HEAD``, or the last one when ``HEAD`` isn't tagged): the drift a release brings.
"""

from __future__ import annotations

import posixpath
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from glowfin.drift.docset import is_doc_path
from glowfin.drift.history import (
    _MANIFEST_RE,
    _MAX_BLOB,
    History,
    _is_drift_report,
    key,
    words_of,
)

if TYPE_CHECKING:
    from glowfin.drift.findings import DriftFinding


PREVIOUS_RELEASE = "previous-release"
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class ChangeError(ValueError):
    """The ref can't be compared against (message is user-facing)."""


@dataclass(frozen=True)
class Change:
    files: frozenset[str]
    # Full shas on the first-parent history from the base (not included) to HEAD, which is where
    # drift.history looks for the commit that removed a name. Merges of the base are left out.
    commits: frozenset[str]
    # Words present in the code at the ref we compare with (non-doc files, vendor included).
    base_words: frozenset[bytes] = field(default_factory=frozenset)
    # File paths (and their parent folders) present at that ref.
    base_paths: frozenset[str] = field(default_factory=frozenset)
    # Words present at the merge base, so a name main removed and brought back isn't blamed.
    merge_base_words: frozenset[bytes] = field(default_factory=frozenset)
    # File paths (and their parent folders) present at the merge base, so a file main deleted
    # and brought back isn't blamed.
    merge_base_paths: frozenset[str] = field(default_factory=frozenset)
    # Words present in the working tree's code now (same rule), for telling lingering names.
    now_words: frozenset[bytes] = field(default_factory=frozenset)
    # Lazy-loading state: the tree is read only when a finding actually needs it.
    _root: Path | None = field(default=None, repr=False, compare=False)
    _ref_commit: str | None = field(default=None, repr=False, compare=False)
    _base_commit: str | None = field(default=None, repr=False, compare=False)
    _loaded: bool = field(default=False, repr=False, compare=False)

    def _load(self) -> None:
        if self._loaded:
            return
        object.__setattr__(self, "_loaded", True)
        if self._root is None or self._ref_commit is None:
            return
        if self._ref_commit == self._base_commit or self._base_commit is None:
            bw, bp = _words_and_paths_at_ref(self._root, self._ref_commit)
            object.__setattr__(self, "base_words", bw)
            object.__setattr__(self, "base_paths", bp)
            object.__setattr__(self, "merge_base_words", bw)
            object.__setattr__(self, "merge_base_paths", bp)
        else:
            bw, bp = _words_and_paths_at_ref(self._root, self._ref_commit)
            mbw, mbp = _words_and_paths_at_ref(self._root, self._base_commit)
            object.__setattr__(self, "base_words", bw)
            object.__setattr__(self, "base_paths", bp)
            object.__setattr__(self, "merge_base_words", mbw)
            object.__setattr__(self, "merge_base_paths", mbp)
        try:
            now = (
                frozenset(History(self._root).words_now())
                if History(self._root).is_git
                else frozenset()
            )
        except Exception:  # noqa: BLE001
            now = frozenset()
        object.__setattr__(self, "now_words", now)

    def caused(self, finding: DriftFinding) -> bool:
        if finding.doc_file in self.files:
            return True
        if finding.code_file and finding.code_file in self.files:
            return True
        target = (finding.evidence or {}).get("target")
        if target and target in self.files:
            return True
        if finding.kind != "reference" or not finding.subject:
            return False
        evidence = finding.evidence or {}
        # Commit-based check (links, headings, lingering names).
        commit_check = self._removed(finding)
        mention = evidence.get("mention")
        # Bare name (strip docs-style decoration and qualification) for presence checks.
        subject = finding.subject
        bare = subject.strip()
        if bare.startswith("--"):
            bare = bare[2:]
        while bare.endswith("()"):
            bare = bare[:-2]
        for _sep in ("::", "#", "."):
            if _sep in bare:
                bare = bare.rsplit(_sep, 1)[-1]
        if bare.startswith("--"):
            bare = bare[2:]
        while bare.endswith("()"):
            bare = bare[:-2]
        try:
            subject_key = key(subject)
        except Exception:  # noqa: BLE001
            subject_key = None
        try:
            bare_key = key(bare) if bare else None
        except Exception:  # noqa: BLE001
            bare_key = None
        # Links and anchors: commit check only.
        if mention in ("link", "anchor"):
            return commit_check
        # Globs: target in changed files (handled above) or commit check.
        target = (finding.evidence or {}).get("target")
        if mention == "glob":
            if target and target in self.files:
                return True
            return commit_check
        self._load()
        # Anything with a space (e.g. "make fmt", headings) keeps the commit check.
        keep_commit = " " in subject or (finding.evidence or {}).get("heading") is not None
        # File paths: presence only (no commit check).
        if mention == "path":
            s = subject.strip()
            # Drop a trailing line number or range (tools/x.py:12, tools/x.py:12-20).
            head, sep, tail = s.rpartition(":")
            if sep and re.match(r"^\d+(?:-\d+)?$", tail):
                s = head
            # Build candidate paths: as written, and (if relative) from the page's own folder.
            candidates: list[str] = []
            norm0 = posixpath.normpath(s).removeprefix("./").strip("/")
            if norm0 == ".":
                norm0 = ""
            candidates.append(norm0)
            if not s.startswith("/"):
                doc_dir = posixpath.dirname(finding.doc_file)
                if doc_dir not in ("", "."):
                    norm1 = posixpath.normpath(doc_dir + "/" + s).removeprefix("./").strip("/")
                    if norm1 == ".":
                        norm1 = ""
                    if norm1 not in candidates:
                        candidates.append(norm1)
            presence = False
            for normalised in candidates:
                base_has = False
                merge_has = True
                if self.base_paths:
                    base_has = normalised in self.base_paths or any(
                        p == normalised or p.endswith("/" + normalised) for p in self.base_paths
                    )
                    if self.merge_base_paths:
                        merge_has = normalised in self.merge_base_paths or any(
                            p == normalised or p.endswith("/" + normalised)
                            for p in self.merge_base_paths
                        )
                if base_has and merge_has:
                    presence = True
                    break
            return presence
        # Names: present at the base ref and absent now means this change removed them.
        presence = False
        gone_now = False
        if self.base_paths and (subject_key is not None or bare_key is not None):
            keys = {k for k in (subject_key, bare_key) if k is not None}
            if not (keys & self.now_words):
                gone_now = True
                if (keys & self.base_words) and (keys & self.merge_base_words):
                    presence = True
            else:
                presence = False
        if gone_now and not keep_commit:
            return presence
        return commit_check or presence

    def _removed(self, finding: DriftFinding) -> bool:
        """Whether the change removed the name, file or heading that a finding is about."""
        evidence = finding.evidence or {}
        if "commit" not in evidence:  # a glob: only its target counts
            return False
        commit = evidence["commit"]  # None: removed in uncommitted changes
        return commit is None or commit in self.commits


@dataclass(frozen=True)
class ChangedFile:
    """Paths on either side of a PR diff. A missing path means the file didn't exist there.

    Each hunk pairs the old and new line ranges, numbered from 1. An insertion has an
    empty old range and a deletion an empty new range.
    """

    old_path: str | None
    new_path: str | None
    hunks: tuple[tuple[range, range], ...]


def _git(root: str | Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise ChangeError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout


def repo_root(root: str | Path) -> Path:
    """The top-level directory of the Git repository containing ``root``."""
    return Path(_git(root, "rev-parse", "--show-toplevel").strip())


def merge_base(root: str | Path, ref: str) -> str:
    """The commit on the old side of a three-dot diff."""
    return _git(root, "merge-base", "--", ref, "HEAD").strip()


def _line_range(start: str, count: str | None) -> range:
    # Git omits the count for a single line. A zero count marks a gap after start.
    first = int(start)
    return range(first, first + int(count or "1"))


def pr_changes(root: str | Path, base: str) -> list[ChangedFile]:
    """Compare the merge base with HEAD, ignoring the index and working tree."""
    diff = _git(
        root,
        "diff",
        "--raw",
        "-z",
        "--patch",
        "-U0",
        "--find-renames",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--no-relative",
        "--end-of-options",
        f"{base}...HEAD",
        "--",
    )
    if not diff:
        return []

    # Git emits the NUL-separated raw records first, then patches in the same order.
    # A typechange (e.g. file -> symlink) emits one raw "T" record and two patch sections
    # (a delete of the old mode followed by an add of the new mode).
    raw, _, patches = diff.partition("\0\0")
    fields = iter(raw.split("\0"))
    records: list[tuple[str, str | None, str | None]] = []
    for header in fields:
        status = header.split()[-1][0]
        path = next(fields)
        old_path = None if status == "A" else path
        new_path = None if status == "D" else path
        if status == "R":
            new_path = next(fields)
        records.append((status, old_path, new_path))

    sections = patches.split("\ndiff --git ") if patches else []
    expected = sum(2 if status == "T" else 1 for status, _, _ in records)
    if len(sections) != expected:
        raise ChangeError("Could not match changed files to their diffs.")
    section_iter = iter(sections)
    changes = []
    for status, old_path, new_path in records:
        count = 2 if status == "T" else 1
        hunks = []
        for _ in range(count):
            patch = next(section_iter)
            for line in patch.split("\n"):
                match = HUNK_RE.match(line)
                if match:
                    old = _line_range(match[1], match[2])
                    new = _line_range(match[3], match[4])
                    hunks.append((old, new))
        changes.append(ChangedFile(old_path, new_path, tuple(hunks)))
    return changes


def _words_and_paths_at_ref(root: Path, ref: str) -> tuple[frozenset[bytes], frozenset[str]]:
    """Words and paths of the code at ``ref`` (non-doc files, vendor included)."""
    try:
        listing = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "ls-tree",
                "-r",
                "-z",
                "--format=%(objectsize) %(objectname) %(path)",
                ref,
            ],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        ).stdout
    except OSError:
        return frozenset(), frozenset()
    entries: list[tuple[int, str, str]] = []  # (size, sha, path)
    for record in listing.split("\0"):
        if not record.strip():
            continue
        parts = record.split(" ", 2)
        if len(parts) != 3:
            continue
        try:
            size = int(parts[0])
        except ValueError:
            continue
        entries.append((size, parts[1], parts[2]))
    paths: list[str] = [e[2] for e in entries]
    path_set: set[str] = set(paths)
    for p in paths:
        parts = p.split("/")
        for i in range(1, len(parts)):
            path_set.add("/".join(parts[:i]))
    words: set[bytes] = set()
    todo: dict[str, str] = {}
    for size, sha, rel in entries:
        if is_doc_path(rel):
            continue
        if size > _MAX_BLOB:
            continue
        todo.setdefault(sha, rel)
    blobs: dict[str, bytes] = {}
    if todo:
        try:
            blobs = dict(History(root)._cat_blobs(list(todo)))
        except (OSError, BrokenPipeError):
            blobs = {}
    drift_files: set[str] = set()
    for size, sha, rel in entries:
        if is_doc_path(rel):
            continue
        if size > _MAX_BLOB:
            continue
        blob = blobs.get(sha)
        if blob is None:
            continue
        if _is_drift_report(blob):
            drift_files.add(rel)
            continue
        if b"\0" in blob[:8000]:
            continue
        manifest = bool(_MANIFEST_RE.search(rel))
        words |= words_of(blob, manifest=manifest)
    return frozenset(words), frozenset(path_set)


def changes_since(root: str | Path, ref: str) -> Change:
    """What changed between ``ref`` and the working tree (committed, staged, unstaged, new)."""
    root = Path(root)

    if ref == PREVIOUS_RELEASE:
        try:
            ref = _git(root, "describe", "--tags", "--abbrev=0", "HEAD^").strip()
        except ChangeError:
            raise ChangeError(
                "No earlier release tag to compare with (fetch the tags: in GitHub Actions, "
                "actions/checkout with fetch-depth 0)."
            ) from None
    base = merge_base(root, ref) or ref
    # Without rename detection a moved file is listed under both names, so a link to its old
    # name counts as touched.
    files = set(_git(root, "diff", "--name-only", "--no-renames", "-z", base).split("\0"))
    files |= set(_git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0"))
    new = set(_git(root, "rev-list", f"{base}..HEAD").split())
    commits = set()
    for line in _git(root, "rev-list", "--first-parent", "--parents", f"{base}..HEAD").splitlines():
        commit, *parents = line.split()
        merged = parents[1:]
        if not merged or new.intersection(merged):  # else it only merges what the base has
            commits.add(commit)
    # Resolve names to commit ids so base == ref is detected by id, not by string.
    ref_commit = _git(root, "rev-parse", ref).strip() or ref
    base_commit = _git(root, "rev-parse", base).strip() or base
    return Change(
        frozenset(files - {""}),
        frozenset(commits),
        _root=root,
        _ref_commit=ref_commit,
        _base_commit=base_commit,
    )
