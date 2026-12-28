"""Telling "Update branch" from new code.

Bringing a pull request's branch up to date with its base changes the head commit, but not what
the pull request does. Git can tell: such a commit merges the base into the earlier head, and
holds exactly what git makes of that merge by itself. A merge somebody edited, conflicts solved
by hand included, holds something else and counts as new code.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .core import Context

_MOST_UPDATES = 20


def _git(folder: Path, *args: str, no: int = 0) -> str | None:
    """What git prints, or None when it exits with ``no``, its way of saying no to a question.
    Anything else is an error. It never asks for a password, in the terminal or in a window."""
    done = subprocess.run(
        ["git", *args],
        cwd=folder,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true"},
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    if done.returncode and done.returncode != no:
        raise subprocess.CalledProcessError(done.returncode, f"git {args[0]}", stderr=done.stderr)
    return None if done.returncode else done.stdout.strip()


def _merged_base(folder: Path, commit: str) -> str:
    """The first parent of ``commit``, if ``commit`` only merges the base into it, else ""."""
    parents = (_git(folder, "rev-list", "--parents", "-n", "1", commit) or "").split()[1:]
    if len(parents) != 2:
        return ""
    if _git(folder, "merge-base", "--is-ancestor", parents[1], "base", no=1) is None:
        return ""
    if _git(folder, "merge-base", *parents, no=1) is None:  # nothing in common: git won't merge
        return ""
    clean = _git(folder, "merge-tree", "--write-tree", *parents, no=1)  # no: conflicts
    return parents[0] if clean == _git(folder, "rev-parse", f"{commit}^{{tree}}") else ""


def earlier_heads(ctx: Context, pr: dict[str, Any], url: str = "") -> list[str] | None:
    """The earlier head commits of the pull request that did the same as its latest one, newest
    first: since then its branch was only brought up to date with the base. None when git
    couldn't tell this time, like after a failed download."""
    number, head = int(pr["number"]), str(pr["head"]["sha"])
    commits = ctx.gh.paginate(f"{ctx.gh.base}/pulls/{number}/commits")
    if not commits or len(commits[-1].get("parents") or []) != 2:
        return []
    found: list[str] = []
    try:
        with TemporaryDirectory() as name:
            folder = Path(name)
            _git(folder, "init", "--quiet", "--bare")
            _git(
                folder, "fetch", "--quiet", "--no-tags", url or f"{ctx.repo_url}.git",
                f"+refs/heads/{pr['base']['ref']}:refs/heads/base",
                f"+refs/pull/{number}/head:refs/heads/change",
            )  # fmt: skip
            commit = head
            while len(found) < _MOST_UPDATES:
                commit = _merged_base(folder, commit)
                if not commit:
                    break
                found.append(commit)
    except (OSError, subprocess.SubprocessError) as exc:
        why = str(getattr(exc, "stderr", None) or "").strip()[:300]
        print(f"::warning::Couldn't compare the commits of #{number}: {exc} {why}")
        return None
    return found
