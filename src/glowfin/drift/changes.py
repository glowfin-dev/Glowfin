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

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from glowfin.drift.findings import DriftFinding


PREVIOUS_RELEASE = "previous-release"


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


def changes_since(root: str | Path, ref: str) -> Change:
    """What changed between ``ref`` and the working tree (committed, staged, unstaged, new)."""

    def git(*args: str) -> str:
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

    if ref == PREVIOUS_RELEASE:
        try:
            ref = git("describe", "--tags", "--abbrev=0", "HEAD^").strip()
        except ChangeError:
            raise ChangeError(
                "No earlier release tag to compare with (fetch the tags: in GitHub Actions, "
                "actions/checkout with fetch-depth 0)."
            ) from None
    base = git("merge-base", ref, "HEAD").strip() or ref
    # Without rename detection a moved file is listed under both names, so a link to its old
    # name counts as touched.
    files = set(git("diff", "--name-only", "--no-renames", "-z", base).split("\0"))
    files |= set(git("ls-files", "--others", "--exclude-standard", "-z").split("\0"))
    new = set(git("rev-list", f"{base}..HEAD").split())
    commits = set()
    for line in git("rev-list", "--first-parent", "--parents", f"{base}..HEAD").splitlines():
        commit, *parents = line.split()
        merged = parents[1:]
        if not merged or new.intersection(merged):  # else it only merges what the base has
            commits.add(commit)
    return Change(frozenset(files - {""}), frozenset(commits))
