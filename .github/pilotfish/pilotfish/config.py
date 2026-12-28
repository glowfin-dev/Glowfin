"""Pilotfish's settings, read from ``.github/pilotfish.toml`` on the default branch."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any


@dataclass
class Assign:
    max_open: int = 2  # open issues one contributor may hold at once
    first_timer_labels: list[str] = field(default_factory=lambda: ["good first issue"])
    first_timer_max_open: int = 1  # of those, held at once by one person
    unclaimable_labels: list[str] = field(default_factory=lambda: ["needs-decision"])
    remind_after_days: int = 7
    unassign_after_days: int = 10


@dataclass
class Pulls:
    require_issue: bool = True  # pull requests from contributors must say which issue they fix
    no_issue_label: str = "no-issue"
    skip_changelog_label: str = "skip-changelog"
    title_types: list[str] = field(
        default_factory=lambda: [
            "feat", "fix", "perf", "refactor", "docs", "test", "build", "ci", "chore", "style",
            "revert",
        ]
    )  # fmt: skip
    changelog_types: list[str] = field(default_factory=lambda: ["feat", "fix", "perf"])
    areas: dict[str, list[str]] = field(default_factory=dict)  # label -> path prefixes
    size_ignore: list[str] = field(default_factory=list)  # paths left out of the size count
    sizes: dict[str, int] = field(
        default_factory=lambda: {"XS": 10, "S": 50, "M": 200, "L": 500}
    )  # label suffix -> fewer than this many changed lines; anything larger is XL
    # From someone's explain_from-th pull request in 24 hours on, they explain those of these
    # sizes that used AI tools in a comment, in their own words; 0 never asks.
    explain_from: int = 2
    explain_sizes: list[str] = field(default_factory=lambda: ["L", "XL"])
    remind_after_days: int = 7  # that a pull request waits for its author; 0 never reminds
    first_merge_text: str = ""  # posted on someone's first merged pull request; "" posts nothing


@dataclass
class Pace:
    """How fast one contributor may go; 0 turns a limit off."""

    burst_pulls: int = 2  # pull requests in any burst_hours
    burst_hours: float = 4
    pulls_per_day: int = 3  # and in any 24 hours
    claims_per_day: int = 3  # issues claimed in any 24 hours
    label: str = "rate-limited"  # on a pull request closed for being over a limit


@dataclass
class Issues:
    needs_info_label: str = "needs-info"
    close_needs_info_after_days: int = 14


@dataclass
class Releases:
    fragments: str = "changelog.d"
    changelog: str = "CHANGELOG.md"
    branch: str = "pilotfish/release"  # release pull request branch for main
    workflow: str = "release.yml"  # publishes a tag; dispatched when tags can't trigger it


@dataclass
class Review:
    reviewers: list[str] = field(default_factory=list)  # may /lgtm and /test without write access
    ask: list[str] = field(default_factory=list)  # who to ask for the next /lgtm after one
    lgtms: int = 2  # how many different people must /lgtm a contributor's pull request
    lgtms_for_maintainers: int = 1  # and one by a maintainer, Dependabot or Pilotfish
    lgtm_label: str = "lgtm"
    approved_label: str = "approved"
    hold_label: str = "hold"
    needs_review_label: str = "needs-review"  # a maintainer or reviewer is next
    waiting_label: str = "waiting-for-author"
    status: str = "Pilotfish / review"  # commit status: success once reviewed and approved
    merge_method: str = "squash"
    # Checks that must have run (and passed) before a merge, so a pull request whose CI hasn't
    # started yet isn't merged. Every other check on the commit must pass too.
    required_checks: list[str] = field(default_factory=list)
    # Workflows that run on every pull request: /test says so when GitHub shows no run of one.
    workflows: list[str] = field(default_factory=list)


@dataclass
class Dashboard:
    title: str = "Maintainer dashboard"
    waiting_after_days: int = 2


@dataclass
class Config:
    triagers: list[str] = field(default_factory=list)  # may triage without write access
    open_labels: list[str] = field(default_factory=list)  # anyone may add or remove these
    assign: Assign = field(default_factory=Assign)
    pulls: Pulls = field(default_factory=Pulls)
    pace: Pace = field(default_factory=Pace)
    issues: Issues = field(default_factory=Issues)
    releases: Releases = field(default_factory=Releases)
    review: Review = field(default_factory=Review)
    dashboard: Dashboard = field(default_factory=Dashboard)


def _fill(target: Any, data: dict[str, Any], where: str) -> None:
    known = {f.name: f for f in fields(target)}
    for key, value in data.items():
        if key not in known:
            raise ValueError(f"{where}: unknown setting {key!r}")
        current = getattr(target, key)
        if is_dataclass(current):
            if not isinstance(value, dict):
                raise ValueError(f"{where}: [{key}] must be a table")
            _fill(current, value, f"{where} [{key}]")
        else:
            setattr(target, key, value)


def load(path: Path) -> Config:
    """The settings in ``path``, on top of the defaults; a missing file means the defaults."""
    config = Config()
    if path.exists():
        _fill(config, tomllib.loads(path.read_text(encoding="utf-8")), path.name)
    return config
