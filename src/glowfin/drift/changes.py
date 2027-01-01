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

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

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

    def caused(self, finding: DriftFinding) -> bool:
        if finding.doc_file in self.files:
            return True
        if finding.code_file and finding.code_file in self.files:
            return True
        target = (finding.evidence or {}).get("target")
        if target and target in self.files:
            return True
        return finding.kind == "reference" and self._removed(finding)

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


def changes_since(root: str | Path, ref: str) -> Change:
    """What changed between ``ref`` and the working tree (committed, staged, unstaged, new)."""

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
    return Change(frozenset(files - {""}), frozenset(commits))
