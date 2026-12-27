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
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from glowfin.drift.docset import is_doc_path
from glowfin.drift.history import (
    _MANIFEST_RE,
    _MAX_BLOB,
    History,
    key,
    words_of,
)

if TYPE_CHECKING:
    from glowfin.drift.findings import DriftFinding


PREVIOUS_RELEASE = "previous-release"


class ChangeError(ValueError):
    """The ref can't be compared against (message is user-facing)."""


@dataclass(frozen=True)
class Change:
    files: frozenset[str]
    removed: str  # the text of every line the change removed
    # Words present in the code at the ref we compare with (non-doc files, vendor included).
    base_words: frozenset[bytes] = field(default_factory=frozenset)
    # File paths (and their parent folders) present at that ref.
    base_paths: frozenset[str] = field(default_factory=frozenset)
    # Words present in the working tree's code now (same rule), for telling lingering names.
    now_words: frozenset[bytes] = field(default_factory=frozenset)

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
        subject = finding.subject
        evidence = finding.evidence or {}
        mention = evidence.get("mention")
        # Links and headings keep the commit-based check.
        if mention in ("link", "anchor"):
            return subject in self.removed
        # Names that are still a word in the code (definition gone, word stays) keep it too.
        try:
            subject_key = key(subject)
        except Exception:  # noqa: BLE001
            subject_key = None
        if subject_key is not None and subject_key in self.now_words:
            return subject in self.removed
        # File paths: present at the base ref means this change removed them.
        if mention == "path":
            normalised = subject.strip().removeprefix("./").strip("/")
            if not self.base_paths:
                return subject in self.removed
            if normalised in self.base_paths:
                return True
            return any(p == normalised or p.endswith("/" + normalised) for p in self.base_paths)
        # Names: present at the base ref means this change removed them.
        if subject_key is not None:
            if self.base_paths:
                return subject_key in self.base_words
        return subject in self.removed


def _words_and_paths_at_ref(root: Path, ref: str) -> tuple[frozenset[bytes], frozenset[str]]:
    """Words and paths of the code at ``ref`` (non-doc files, vendor included)."""
    try:
        listing = subprocess.run(
            ["git", "-C", str(root), "ls-tree", "-r", "-z", "--name-only", ref],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        ).stdout
    except OSError:
        return frozenset(), frozenset()
    paths: list[str] = [p for p in listing.split("\0") if p]
    path_set: set[str] = set(paths)
    for p in paths:
        parts = p.split("/")
        for i in range(1, len(parts)):
            path_set.add("/".join(parts[:i]))
    words: set[bytes] = set()
    for rel in paths:
        if is_doc_path(rel):
            continue
        try:
            done = subprocess.run(
                ["git", "-C", str(root), "show", f"{ref}:{rel}"],
                capture_output=True,
                check=False,
            )
        except OSError:
            continue
        if done.returncode != 0:
            continue
        data = done.stdout
        if len(data) > _MAX_BLOB:
            continue
        if b"\0" in data[:8000]:
            continue
        manifest = bool(_MANIFEST_RE.search(rel))
        words |= words_of(data, manifest=manifest)
    return frozenset(words), frozenset(path_set)


def changes_since(root: str | Path, ref: str) -> Change:
    """What changed between ``ref`` and the working tree (committed, staged, unstaged, new)."""
    root = Path(root)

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
    files = set(git("diff", "--name-only", "--no-renames", base).split())
    files |= set(git("ls-files", "--others", "--exclude-standard").split())
    removed = "\n".join(
        line[1:]
        for line in git("diff", "-U0", base).splitlines()
        if line.startswith("-") and not line.startswith("---")
    )
    base_words, base_paths = _words_and_paths_at_ref(root, ref)
    try:
        now_words = frozenset(History(root).words_now()) if History(root).is_git else frozenset()
    except Exception:  # noqa: BLE001
        now_words = frozenset()
    return Change(
        frozenset(files),
        removed,
        base_words=base_words,
        base_paths=base_paths,
        now_words=now_words,
    )
