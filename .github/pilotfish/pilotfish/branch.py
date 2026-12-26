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


def _git(folder: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run git without ever asking for a password, in the terminal or in a window."""
    return subprocess.run(
        ["git", *args],
        cwd=folder,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true"},
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )


def _merged_base(folder: Path, commit: str) -> str:
    """The first parent of ``commit``, if ``commit`` only merges the base into it, else ""."""
    parents = _git(folder, "rev-list", "--parents", "-n", "1", commit).stdout.split()[1:]
    if len(parents) != 2:
        return ""
    if _git(folder, "merge-base", "--is-ancestor", parents[1], "base").returncode != 0:
        return ""
    clean = _git(folder, "merge-tree", "--write-tree", *parents)
    tree = _git(folder, "rev-parse", f"{commit}^{{tree}}").stdout.strip()
    return parents[0] if clean.returncode == 0 and tree and clean.stdout.strip() == tree else ""


def earlier_heads(ctx: Context, pr: dict[str, Any], url: str = "") -> list[str]:
    """The earlier head commits of the pull request that did the same as its latest one, newest
    first: since then its branch was only brought up to date with the base."""
    number, head = int(pr["number"]), str(pr["head"]["sha"])
    commits = ctx.gh.paginate(f"{ctx.gh.base}/pulls/{number}/commits")
    if not commits or len(commits[-1].get("parents") or []) != 2:
        return []
    found: list[str] = []
    try:
        with TemporaryDirectory() as name:
            folder = Path(name)
            _git(folder, "init", "--quiet", "--bare")
            fetched = _git(
                folder, "fetch", "--quiet", "--no-tags", url or f"{ctx.repo_url}.git",
                f"+refs/heads/{pr['base']['ref']}:refs/heads/base",
                f"+refs/pull/{number}/head:refs/heads/change",
            )  # fmt: skip
            if fetched.returncode != 0:
                print(f"::warning::Couldn't fetch #{number}: {fetched.stderr.strip()[:300]}")
                return []
            commit = head
            while len(found) < _MOST_UPDATES:
                commit = _merged_base(folder, commit)
                if not commit:
                    break
                found.append(commit)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"::warning::Couldn't compare the commits of #{number}: {exc}")
        return []
    return found
