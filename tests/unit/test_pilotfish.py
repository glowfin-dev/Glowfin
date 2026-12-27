"""Pilotfish, the repository bot (.github/pilotfish), against a fake GitHub and real git repos."""

from __future__ import annotations

import copy
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".github" / "pilotfish"))

from pilotfish import daily, follow, issues, pace, pulls, releases, review  # noqa: E402
from pilotfish.__main__ import on_comment  # noqa: E402
from pilotfish.config import Config, load  # noqa: E402
from pilotfish.core import Context, parse_commands  # noqa: E402
from pilotfish.github import GitHubError  # noqa: E402
from pilotfish.releases import Version  # noqa: E402

BASE = "/repos/o/r"
BOT = "pilotfish-bot[bot]"
NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _private_job_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the pull request check's summary out of the real CI job summary."""
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")  # and git off the network
    monkeypatch.setattr(follow, "_MERGEABLE_SECONDS", 0)


class FakeGitHub:
    """Canned answers by (method, path); every request is recorded."""

    def __init__(self) -> None:
        self.repo = "o/r"
        self.base = BASE
        self.routes: dict[tuple[str, str], Any] = {}
        self.calls: list[tuple[str, str, Any, Any]] = []

    def on(self, method: str, path: str, response: Any) -> None:
        self.routes[(method, path)] = response

    def request(self, method: str, path: str, body: Any = None, params: Any = None) -> Any:
        self.calls.append((method, path, body, params))
        if (method, path) in self.routes:
            response = self.routes[(method, path)]
            if callable(response):
                response = response(body, params)
            if isinstance(response, GitHubError):
                raise response
            return copy.deepcopy(response)
        if method == "GET":
            raise GitHubError(404, f"no route for {path}")
        return {}

    def get(self, path: str, **params: Any) -> Any:
        return self.request("GET", path, params=params or None)

    def post(self, path: str, body: Any = None) -> Any:
        return self.request("POST", path, body)

    def patch(self, path: str, body: Any) -> Any:
        return self.request("PATCH", path, body)

    def put(self, path: str, body: Any = None) -> Any:
        return self.request("PUT", path, body)

    def delete(self, path: str, body: Any = None) -> Any:
        return self.request("DELETE", path, body)

    def paginate(
        self, path: str, limit: int = 3000, key: str = "items", **params: Any
    ) -> list[Any]:
        if ("GET", path) not in self.routes:
            return []
        data = self.request("GET", path, params=params or None) or []
        return list(data.get(key, []) if isinstance(data, dict) else data)

    def sent(self, method: str, path: str) -> list[Any]:
        return [body for m, p, body, _ in self.calls if m == method and p == path]


def make_ctx(
    gh: FakeGitHub, root: Path | None = None, config: Config | None = None, kind: str = "app"
) -> Context:
    return Context(
        gh=gh,  # type: ignore[arg-type]
        config=config or Config(),
        bot_login=BOT,
        token_kind=kind,
        root=root or Path("."),
        now=NOW,
    )


def roles(gh: FakeGitHub, **people: str) -> None:
    for login, role in people.items():
        gh.on("GET", f"{BASE}/collaborators/{login}/permission", {"role_name": role})


def search(counts: dict[str, int]) -> Callable[[Any, Any], dict[str, Any]]:
    """A /search/issues route: the count for the first key the query contains, else 0."""

    def answer(body: Any, params: Any) -> dict[str, Any]:
        query = params["q"]
        for key, count in counts.items():
            if key in query:
                return {"total_count": count, "items": [{"number": n} for n in range(1, count + 1)]}
        return {"total_count": 0, "items": []}

    return answer


def issue(number: int = 7, **extra: Any) -> dict[str, Any]:
    return {
        "number": number,
        "state": "open",
        "title": "Support Lua",
        "user": {"login": "reporter"},
        "labels": [],
        "assignees": [],
        **extra,
    }


# --- commands and settings ---------------------------------------------------------------------


def test_commands_are_lines_of_their_own_outside_code_and_quotes() -> None:
    body = (
        "Thanks!\n/assign\n> /close\n```\n/label bug\n```\n/glowfin where\n"
        "/claim\n  /label good first issue, area/cli\nsee /help inline"
    )
    found = parse_commands(body)
    assert [(c.name, c.args) for c in found] == [
        ("assign", ""),
        ("assign", ""),
        ("label", "good first issue, area/cli"),
    ]


def test_settings_file_overrides_defaults_and_rejects_typos(tmp_path: Path) -> None:
    path = tmp_path / "pilotfish.toml"
    path.write_text('triagers = ["ana"]\n[assign]\nmax_open = 3\n', encoding="utf-8")
    config = load(path)
    assert config.triagers == ["ana"] and config.assign.max_open == 3
    assert config.assign.remind_after_days == 7
    path.write_text("[assign]\nmax_opne = 3\n", encoding="utf-8")
    with pytest.raises(ValueError, match="max_opne"):
        load(path)
    assert load(tmp_path / "missing.toml").pulls.require_issue


def test_repository_settings_file_loads() -> None:
    config = load(ROOT / ".github" / "pilotfish.toml")
    assert config.pulls.areas and "good first issue" in config.assign.first_timer_labels


# --- claiming issues ------------------------------------------------------------------------------


def test_a_contributor_claims_a_free_issue() -> None:
    gh = FakeGitHub()
    gh.on("GET", "/search/issues", search({}))
    gh.on("POST", f"{BASE}/issues/7/assignees", {"assignees": [{"login": "ana"}]})
    outcome = issues.assign(make_ctx(gh), issue(), "ana", "")
    assert outcome.ok and "@ana, this issue is yours" in outcome.message
    assert "in your own words" in outcome.message and "Fixes #7" in outcome.message
    assert gh.sent("POST", f"{BASE}/issues/7/assignees") == [{"assignees": ["ana"]}]


def test_a_claimed_issue_stays_with_its_holder() -> None:
    gh = FakeGitHub()
    outcome = issues.assign(make_ctx(gh), issue(assignees=[{"login": "bo"}]), "ana", "")
    assert not outcome.ok and "`bo`" in outcome.message and "@bo" not in outcome.message
    assert not gh.sent("POST", f"{BASE}/issues/7/assignees")


def test_claims_are_limited_per_person() -> None:
    gh = FakeGitHub()
    gh.on("GET", "/search/issues", search({"is:issue is:open assignee:ana": 2}))
    outcome = issues.assign(make_ctx(gh), issue(), "ana", "")
    assert not outcome.ok and "limit is 2" in outcome.message and "#1, #2" in outcome.message


def test_good_first_issues_are_claimed_one_at_a_time() -> None:
    gh = FakeGitHub()
    gh.on("GET", "/search/issues", search({"is:pr is:merged author:ana": 1}))
    gh.on("POST", f"{BASE}/issues/7/assignees", {"assignees": [{"login": "ana"}]})
    labelled = issue(labels=[{"name": "good first issue"}])
    outcome = issues.assign(make_ctx(gh), labelled, "ana", "")
    assert outcome.ok and "this issue is yours" in outcome.message  # merged PRs don't matter

    gh.on("GET", "/search/issues", search({'label:"good first issue"': 1}))
    outcome = issues.assign(make_ctx(gh), labelled, "ana", "")
    assert not outcome.ok and "already hold" in outcome.message


def test_issues_awaiting_a_decision_cannot_be_claimed() -> None:
    gh = FakeGitHub()
    gh.on("GET", "/search/issues", search({}))
    outcome = issues.assign(make_ctx(gh), issue(labels=[{"name": "needs-decision"}]), "ana", "")
    assert not outcome.ok and "needs-decision" in outcome.message


def test_only_maintainers_assign_others_and_they_skip_the_limits() -> None:
    gh = FakeGitHub()
    outcome = issues.assign(make_ctx(gh), issue(), "ana", "@bo")
    assert not outcome.ok and "Only maintainers" in outcome.message

    roles(gh, maint="admin")
    gh.on("GET", "/search/issues", search({"assignee": 9}))
    gh.on("POST", f"{BASE}/issues/7/assignees", {"assignees": [{"login": "bo"}]})
    outcome = issues.assign(make_ctx(gh), issue(assignees=[{"login": "cy"}]), "maint", "@bo")
    assert outcome.ok and "@bo, this issue is yours" in outcome.message


def test_a_refused_assignee_is_asked_to_claim_it_themselves() -> None:
    gh = FakeGitHub()
    roles(gh, maint="admin")
    gh.on("POST", f"{BASE}/issues/7/assignees", {"assignees": []})
    outcome = issues.assign(make_ctx(gh), issue(), "maint", "@Bo")
    assert not outcome.ok
    assert "GitHub won't assign @Bo yet" in outcome.message
    assert "@Bo, comment `/assign` here" in outcome.message


def test_maintainers_taking_an_issue_get_no_speech() -> None:
    gh = FakeGitHub()
    roles(gh, maint="write")
    gh.on("POST", f"{BASE}/issues/7/assignees", {"assignees": [{"login": "maint"}]})
    assert issues.assign(make_ctx(gh), issue(), "maint", "").message == ""


def test_an_assignment_github_refuses_is_reported() -> None:
    gh = FakeGitHub()
    gh.on("GET", "/search/issues", search({}))
    gh.on("POST", f"{BASE}/issues/7/assignees", {"assignees": []})
    outcome = issues.assign(make_ctx(gh), issue(), "ana", "")
    assert not outcome.ok and "didn't accept" in outcome.message
    gh.on("POST", f"{BASE}/issues/7/assignees", GitHubError(422, "Validation Failed"))
    outcome = issues.assign(make_ctx(gh), issue(), "ana", "")
    assert not outcome.ok and "didn't accept" in outcome.message


def test_pull_requests_and_closed_issues_are_not_claimable() -> None:
    gh = FakeGitHub()
    assert not issues.assign(make_ctx(gh), issue(pull_request={}), "ana", "").ok
    assert not issues.assign(make_ctx(gh), issue(state="closed"), "ana", "").ok


def test_unassign_yourself_or_as_a_maintainer() -> None:
    gh = FakeGitHub()
    held = issue(assignees=[{"login": "ana"}, {"login": "bo"}])
    outcome = issues.unassign(make_ctx(gh), held, "ana", "")
    assert outcome.ok and "free for others" in outcome.message
    assert gh.sent("DELETE", f"{BASE}/issues/7/assignees") == [{"assignees": ["ana"]}]
    assert not issues.unassign(make_ctx(gh), held, "ana", "@bo").ok
    assert not issues.unassign(make_ctx(gh), held, "cy", "").ok


# --- labels, closing, duplicates, help ---------------------------------------------------------


def test_maintainers_add_existing_labels_and_hear_about_missing_ones() -> None:
    gh = FakeGitHub()
    roles(gh, maint="maintain")
    gh.on("GET", f"{BASE}/labels/good%20first%20issue", {"name": "good first issue"})
    outcome = issues.label(make_ctx(gh), issue(), "maint", "good first issue, nope")
    assert not outcome.ok and "`nope`" in outcome.message
    assert gh.sent("POST", f"{BASE}/issues/7/labels") == [{"labels": ["good first issue"]}]


def test_contributors_may_only_touch_open_labels() -> None:
    gh = FakeGitHub()
    gh.on("GET", f"{BASE}/labels/question", {"name": "question"})
    assert not issues.label(make_ctx(gh), issue(), "ana", "question").ok
    config = Config(open_labels=["question"])
    assert issues.label(make_ctx(gh, config=config), issue(), "ana", "question").ok


def test_authors_close_and_reopen_their_own_issues() -> None:
    gh = FakeGitHub()
    assert issues.close(make_ctx(gh), issue(), "reporter", "not planned").ok
    assert gh.sent("PATCH", f"{BASE}/issues/7") == [
        {"state": "closed", "state_reason": "not_planned"}
    ]
    assert not issues.reopen(make_ctx(gh), issue(), "stranger", "").ok
    duplicate = issue(state="closed", labels=[{"name": "duplicate"}])
    assert issues.reopen(make_ctx(gh), duplicate, "reporter", "").ok
    assert [c[:2] for c in gh.calls[-2:]] == [
        ("PATCH", f"{BASE}/issues/7"),
        ("DELETE", f"{BASE}/issues/7/labels/duplicate"),
    ]


def test_duplicates_are_closed_with_a_pointer() -> None:
    gh = FakeGitHub()
    roles(gh, maint="admin")
    gh.on("GET", f"{BASE}/issues/3", issue(3))
    assert issues.duplicate(make_ctx(gh), issue(), "maint", "#3").ok
    assert {"body": "Duplicate of #3"} in gh.sent("POST", f"{BASE}/issues/7/comments")
    assert gh.sent("PATCH", f"{BASE}/issues/7")[0]["state"] == "closed"
    assert not issues.duplicate(make_ctx(gh), issue(), "maint", "#7").ok
    assert not issues.duplicate(make_ctx(gh), issue(), "ana", "#3").ok


def test_help_shows_maintainer_commands_only_to_maintainers() -> None:
    gh = FakeGitHub()
    roles(gh, maint="admin")
    assert "/backport" not in issues.help_text(make_ctx(gh), "ana")
    assert "/backport" in issues.help_text(make_ctx(gh), "maint")


def comment_event(body: str, login: str = "ana", **thread: Any) -> dict[str, Any]:
    return {
        "action": "created",
        "comment": {"id": 99, "body": body, "user": {"login": login, "type": "User"}},
        "issue": issue(**thread),
    }


def test_a_comment_runs_its_commands_and_replies_once() -> None:
    gh = FakeGitHub()
    gh.on("GET", "/search/issues", search({}))
    gh.on("POST", f"{BASE}/issues/7/assignees", {"assignees": [{"login": "ana"}]})
    on_comment(make_ctx(gh), comment_event("/assign\n/label bug"))
    replies = gh.sent("POST", f"{BASE}/issues/7/comments")
    assert len(replies) == 1
    assert "`/assign`: @ana" in replies[0]["body"] and "`/label`: Only" in replies[0]["body"]
    assert gh.sent("POST", f"{BASE}/issues/comments/99/reactions") == [{"content": "confused"}]


def test_bots_and_plain_comments_are_ignored_and_authors_clear_needs_info() -> None:
    gh = FakeGitHub()
    on_comment(make_ctx(gh), comment_event("/assign", login="dependabot[bot]"))
    assert gh.calls == []
    labels = [{"name": "needs-info"}]
    on_comment(make_ctx(gh), comment_event("Here are the logs", login="reporter", labels=labels))
    assert [c[:2] for c in gh.calls] == [("DELETE", f"{BASE}/issues/7/labels/needs-info")]
    gh = FakeGitHub()  # closed for want of an answer: the answer reopens it
    event = comment_event("Logs attached", login="reporter", labels=labels, state="closed")
    on_comment(make_ctx(gh), event)
    assert gh.sent("PATCH", f"{BASE}/issues/7") == [{"state": "open"}]


# --- the pull request check ------------------------------------------------------------------------

TEMPLATE = (ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
FILLED = TEMPLATE.replace("- [ ] I did not use AI tools", "- [x] I did not use AI tools").replace(
    "- [ ] I have read and understood every line", "- [x] I have read and understood every line"
)


def pull(title: str = "fix(drift): skip vendored folders", body: str = "", **extra: Any) -> dict:
    return {
        "number": 40,
        "title": title,
        "body": body or "Fixes #7\n\n" + FILLED,
        "user": {"login": "ana", "type": "User"},
        "labels": [],
        "head": {"ref": "fix-drift", "sha": "abc1234def", "repo": {"full_name": "ana/r"}},
        "base": {"ref": "main"},
        "author_association": "CONTRIBUTOR",
        **extra,
    }


def pr_routes(gh: FakeGitHub, files: list[dict[str, Any]], assignees: list[str]) -> None:
    gh.on("GET", f"{BASE}/pulls/40/files", files)
    gh.on("GET", f"{BASE}/pulls/40/commits", [{"sha": "abc", "commit": {"message": "fix"}}])
    gh.on("GET", f"{BASE}/issues/7", issue(assignees=[{"login": a} for a in assignees]))


def test_pull_request_titles_must_be_conventional_commits() -> None:
    types = Config().pulls.title_types
    assert pulls.title_problem("fix(drift)!: drop the old flag", types) == ""
    assert pulls.title_problem("feat: tours", types) == ""
    assert pulls.title_problem("Fix the drift thing", types)
    assert pulls.title_problem("fix:no space", types)


def test_linked_issues_are_read_from_the_description() -> None:
    body = "Fixes #7, closes https://github.com/o/r/issues/9\n<!-- Fixes #1 -->\nsee #3"
    assert pulls.linked_issues(body, "o/r") == [7, 9]


def test_sizes_and_areas_come_from_the_files() -> None:
    files = [
        {"filename": "src/glowfin/drift/x.py", "additions": 30, "deletions": 5},
        {"filename": "uv.lock", "additions": 900, "deletions": 900},
    ]
    assert pulls.size_label(files, Config().pulls.sizes, ["uv.lock"]) == "size/S"
    areas = {"area/drift": ["src/glowfin/drift/"], "area/website": ["website/"]}
    assert pulls.area_labels(files, areas) == ["area/drift"]


def test_a_complete_pull_request_passes() -> None:
    gh = FakeGitHub()
    files = [{"filename": "changelog.d/7.fixed.md", "status": "added", "additions": 1}]
    pr_routes(gh, files, ["ana"])
    report = pulls.review(make_ctx(gh), pull())
    assert report.problems == [] and report.size == "size/XS"


def test_problems_are_listed_for_a_contributor() -> None:
    gh = FakeGitHub()
    pr_routes(gh, [{"filename": "changelog.d/notes.md", "status": "added"}], ["bo"])
    report = pulls.review(make_ctx(gh), pull(body="Fixes #7"))
    text = "\n".join(report.problems)
    assert "#7 is assigned to `bo`" in text
    assert "`changelog.d/notes.md` isn't a changelog entry name" in text
    assert "AI use" in text


def test_a_fix_needs_a_changelog_entry_unless_skipped() -> None:
    gh = FakeGitHub()
    pr_routes(gh, [{"filename": "src/a.py", "status": "modified"}], ["ana"])
    assert any("Add a changelog entry" in p for p in pulls.review(make_ctx(gh), pull()).problems)
    skipped = pull(labels=[{"name": "skip-changelog"}])
    assert pulls.review(make_ctx(gh), skipped).problems == []
    docs = pull(title="docs: fix a typo")
    assert pulls.review(make_ctx(gh), docs).problems == []


def test_contributors_must_link_an_issue_but_maintainers_need_not() -> None:
    gh = FakeGitHub()
    pr_routes(gh, [{"filename": "changelog.d/+typo.fixed.md", "status": "added"}], [])
    unlinked = pull(body=FILLED)
    assert any("Fixes #12" in p for p in pulls.review(make_ctx(gh), unlinked).problems)
    roles(gh, ana="write")
    assert pulls.review(make_ctx(gh), unlinked).problems == []


def test_the_check_labels_comments_and_fails_until_fixed() -> None:
    gh = FakeGitHub()
    pr_routes(gh, [{"filename": "src/glowfin/drift/a.py", "status": "modified"}], ["ana"])
    event = {"action": "opened", "pull_request": pull(author_association="FIRST_TIME_CONTRIBUTOR")}
    assert pulls.run_check(make_ctx(gh), event) == 1
    [comment] = [b["body"] for b in gh.sent("POST", f"{BASE}/issues/40/comments")]
    assert pulls.PR_MARKER in comment and "changelog entry" in comment
    assert "Welcome to Glowfin, @ana" in comment and "AI_POLICY.md" in comment
    assert {"labels": ["size/XS"]} in gh.sent("POST", f"{BASE}/issues/40/labels")


def test_a_passing_check_still_says_to_claim_an_unassigned_issue() -> None:
    gh = FakeGitHub()
    files = [{"filename": "src/a.py", "status": "modified"}, {"filename": "changelog.d/7.fixed.md"}]
    pr_routes(gh, files, assignees=[])
    gh.on("GET", f"{BASE}/pulls/40", pull(state="open"))  # the merge is looked at, and waits
    assert pulls.run_check(make_ctx(gh), {"action": "opened", "pull_request": pull()}) == 0
    [body] = [b["body"] for b in gh.sent("POST", f"{BASE}/issues/40/comments")]
    assert "in order" in body and "Note: #7 has no assignee" in body


def checked(action: str = "opened", said: Any = (), given: Any = (), **extra: Any) -> list[str]:
    """What the check posts on a pull request with nothing to fix, after these comments and
    reviews (logins)."""
    author = extra.get("user", {"login": "ana"})["login"]
    gh = FakeGitHub()
    pr_routes(gh, [{"filename": "changelog.d/7.fixed.md", "status": "added"}], [author])
    roles(gh, maint="write", passerby="read")
    gh.on("GET", f"{BASE}/pulls/40", pull(state="closed"))  # leaves the merge out of it
    gh.on("GET", f"{BASE}/issues/40/comments", [{"user": {"login": who}} for who in said])
    gh.on("GET", f"{BASE}/pulls/40/reviews", [{"user": {"login": who}} for who in given])
    config = Config()
    config.review.reviewers = ["mentor"]
    event = {"action": action, "pull_request": pull(**extra)}
    assert pulls.run_check(make_ctx(gh, config=config), event) == 0
    return [b["body"] for b in gh.sent("POST", f"{BASE}/issues/40/comments")]


def test_a_new_pull_request_hears_that_all_is_in_order_and_what_comes_next() -> None:
    [comment] = checked()
    assert "description and files are all in order" in comment and "start the tests" in comment
    assert "Welcome" not in comment
    # The labels added to a new pull request cancel the "opened" run: a later one says it all.
    [comment] = checked("labeled", author_association="FIRST_TIME_CONTRIBUTOR")
    assert "Welcome to Glowfin, @ana" in comment and "start the tests" in comment
    assert "CONTRIBUTING.md" in comment and "`/help`" in comment


def test_that_comment_is_only_posted_until_someone_has_looked() -> None:
    assert checked(said=[BOT, "ana", "passerby"], given=["ana"])
    assert not checked(said=["maint"]) and not checked(given=["mentor"])
    assert not checked(user={"login": "maint", "type": "User"})  # maintainers know
    assert not checked(state="closed")


def test_bot_pull_requests_are_not_checked() -> None:
    gh = FakeGitHub()
    bot_pr = pull(user={"login": BOT, "type": "Bot"})
    assert pulls.run_check(make_ctx(gh), {"action": "opened", "pull_request": bot_pr}) == 0
    assert gh.calls == []


# --- how fast one person may go --------------------------------------------------------------------


def ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).isoformat()


class PaceHub(FakeGitHub):
    """Ana's pull requests by number: hours since each was opened; #40 is the newest."""

    def __init__(self, **opened: float) -> None:
        super().__init__()
        self.threads = {
            int(n.lstrip("n")): {
                "number": int(n.lstrip("n")),
                "state": "open",
                "user": {"login": "ana", "type": "User"},
                "labels": [],
                "created_at": ago(hours),
                "pull_request": {},
            }
            for n, hours in opened.items()
        }
        self.on("GET", f"{BASE}/issues", lambda body, params: list(self.threads.values()))

    def let_in(self, number: int, hours: float) -> None:
        event = {"event": "unlabeled", "label": {"name": "rate-limited"}, "created_at": ago(hours)}
        self.on("GET", f"{BASE}/issues/{number}/events", [event])

    def event(self, action: str = "opened", **extra: Any) -> dict[str, Any]:
        thread = {**self.threads[40], **extra}
        return {"action": action, "pull_request": thread, "sender": {"login": "ana"}}

    @property
    def closed(self) -> bool:
        return self.sent("PATCH", f"{BASE}/issues/40") == [{"state": "closed"}]


HELD = [{"name": "rate-limited"}]


def test_a_third_pull_request_within_four_hours_is_closed_for_now() -> None:
    gh = PaceHub(n38=3, n39=1.5, n40=0)
    assert pulls.run_check(make_ctx(gh), gh.event()) == 1
    [comment] = [b["body"] for b in gh.sent("POST", f"{BASE}/issues/40/comments")]
    assert "explain your change in your own words" in comment and "CONTRIBUTING.md" in comment
    assert "`/reopen` in about 1 hour (after 13:00 UTC on 13 December)" in comment
    assert gh.sent("POST", f"{BASE}/issues/40/labels") == [{"labels": ["rate-limited"]}]
    assert gh.closed


def test_a_fourth_pull_request_in_a_day_is_closed_however_spread_out() -> None:
    gh = PaceHub(n37=20, n38=12, n39=5, n40=0)
    assert pace.hold_back(make_ctx(gh), gh.event()) and gh.closed
    [comment] = [b["body"] for b in gh.sent("POST", f"{BASE}/issues/40/comments")]
    assert "in about 4 hours (after 16:00 UTC" in comment


@pytest.mark.parametrize(
    "opened",
    [{"n39": 1}, {"n38": 4, "n39": 1}, {"n37": 24, "n38": 12, "n39": 5}],
    ids=["two in a row", "four hours have passed", "a day has passed"],
)
def test_pull_requests_within_the_limits_are_left_alone(opened: dict[str, float]) -> None:
    gh = PaceHub(**opened, n40=0)
    assert not pace.hold_back(make_ctx(gh), gh.event())
    assert all(method == "GET" for method, *_ in gh.calls)


def test_what_counts_towards_the_limit() -> None:
    gh = PaceHub(n38=3, n39=1, n40=0, n41=0)
    gh.threads[38]["state"] = "closed"  # merged or closed: still opened by them
    assert pace.hold_back(make_ctx(gh), gh.event())
    del gh.threads[38]["pull_request"]  # an issue they opened
    assert not pace.hold_back(make_ctx(gh), gh.event())
    gh.threads[38].update(pull_request={}, labels=HELD)  # held back itself
    assert not pace.hold_back(make_ctx(gh), gh.event())
    gh.threads[38].update(labels=[], created_at=ago(30))  # held back, and let in an hour ago
    gh.let_in(38, hours=1)
    assert pace.hold_back(make_ctx(gh), gh.event())


def test_opened_in_the_same_second_the_first_ones_stay() -> None:
    gh = PaceHub(n39=0, n40=0, n41=0, n42=0)
    assert not pace.hold_back(make_ctx(gh), gh.event())
    gh.threads[38] = {**gh.threads[39], "number": 38}
    assert pace.hold_back(make_ctx(gh), gh.event())


def test_maintainers_and_switched_off_limits_hold_nothing_back() -> None:
    gh = PaceHub(n38=1, n39=1, n40=0)
    config = Config()
    config.pace.burst_pulls = config.pace.pulls_per_day = 0
    assert not pace.hold_back(make_ctx(gh, config=config), gh.event())
    config.pace.pulls_per_day = 3
    assert not pace.hold_back(make_ctx(gh, config=config), gh.event())
    roles(gh, ana="write")
    assert not pace.hold_back(make_ctx(gh), gh.event())


def test_a_check_cancelled_halfway_is_finished_by_the_next_one() -> None:
    gh = PaceHub(n38=1, n39=1, n40=0.1)
    assert pace.hold_back(make_ctx(gh), gh.event("edited")) and gh.closed  # before the label
    gh = PaceHub(n38=1, n39=1, n40=0.1)
    assert pace.hold_back(make_ctx(gh), gh.event("labeled", labels=HELD)) and gh.closed
    gh = PaceHub(n38=1, n39=1, n40=0.1)
    assert pace.hold_back(make_ctx(gh), gh.event("edited", labels=HELD, state="closed"))
    assert not gh.sent("PATCH", f"{BASE}/issues/40")


def test_reopen_waits_until_there_is_room() -> None:
    gh = PaceHub(n38=3, n39=1.5, n40=1)
    thread = {**gh.threads[40], "state": "closed", "labels": HELD}
    outcome = issues.reopen(make_ctx(gh), thread, "ana", "")
    assert not outcome.ok and "Not just yet" in outcome.message
    assert "in about 1 hour (after 13:00 UTC" in outcome.message
    assert not gh.sent("PATCH", f"{BASE}/issues/40")

    gh.threads[38]["created_at"] = ago(4)
    assert issues.reopen(make_ctx(gh), thread, "ana", "").ok
    assert [c[:2] for c in gh.calls[-2:]] == [
        ("PATCH", f"{BASE}/issues/40"),
        ("DELETE", f"{BASE}/issues/40/labels/rate-limited"),
    ]


def test_a_maintainer_lets_a_pull_request_in_early() -> None:
    gh = PaceHub(n38=1, n39=1, n40=0.5)
    roles(gh, mia="maintain")
    thread = {**gh.threads[40], "state": "closed", "labels": HELD}
    assert issues.reopen(make_ctx(gh), thread, "mia", "").ok
    gh.let_in(40, hours=0)
    assert not pace.hold_back(make_ctx(gh), gh.event("synchronize"))  # and it stays in


def test_the_reopen_button_works_for_maintainers_only() -> None:
    gh = PaceHub(n38=1, n39=1, n40=0.5)
    roles(gh, mia="maintain")
    event = gh.event("reopened", labels=HELD)
    assert not pace.hold_back(make_ctx(gh), {**event, "sender": {"login": "mia"}})
    assert gh.sent("DELETE", f"{BASE}/issues/40/labels/rate-limited") == [None]
    assert not gh.closed
    assert pace.hold_back(make_ctx(gh), event) and gh.closed  # its author pressed it


def test_a_held_pull_request_github_cannot_reopen_is_explained() -> None:
    gh = PaceHub(n40=5)
    gh.on("PATCH", f"{BASE}/issues/40", GitHubError(422, "state cannot be changed"))
    thread = {**gh.threads[40], "state": "closed", "labels": HELD}
    outcome = issues.reopen(make_ctx(gh), thread, "ana", "")
    assert not outcome.ok and "force-pushed or deleted" in outcome.message
    assert not gh.sent("DELETE", f"{BASE}/issues/40/labels/rate-limited")


def test_claims_are_limited_per_day_finished_ones_included() -> None:
    gh = FakeGitHub()
    gh.on("GET", "/search/issues", search({}))
    gh.on("POST", f"{BASE}/issues/7/assignees", {"assignees": [{"login": "ana"}]})
    gh.on("GET", f"{BASE}/issues", [issue(n, state="closed") for n in (1, 2, 3)])
    for number, hours in ((1, 20), (2, 3), (3, 2)):
        taken = {"event": "assigned", "assignee": {"login": "Ana"}, "created_at": ago(hours)}
        gh.on("GET", f"{BASE}/issues/{number}/events", [taken])
    outcome = issues.assign(make_ctx(gh), issue(), "ana", "")
    assert not outcome.ok and "let's give others a turn" in outcome.message
    assert "in about 4 hours (after 16:00 UTC" in outcome.message
    assert not gh.sent("POST", f"{BASE}/issues/7/assignees")

    roles(gh, mia="maintain")  # a maintainer can still give them one
    gh.on("GET", f"{BASE}/issues", [])
    assert issues.assign(make_ctx(gh), issue(), "ana", "").ok


@pytest.mark.parametrize(
    ("wait", "text"),
    [
        (timedelta(seconds=20), "in 1 minute (after 12:01 UTC on 13 December)"),
        (timedelta(minutes=45), "in 45 minutes (after 12:45 UTC on 13 December)"),
        (timedelta(hours=2, seconds=1), "in about 2 hours (after 14:01 UTC on 13 December)"),
        (timedelta(hours=17), "in about 17 hours (after 05:00 UTC on 14 December)"),
    ],
)
def test_waits_are_written_for_people(wait: timedelta, text: str) -> None:
    assert pace.wait_text(NOW, NOW + wait) == text


OWN_WORDS = (
    "Vendored folders were read like the project's own code, so the check was slow and named "
    "files nobody here can change. I skip them while listing the files now, and I tried it on "
    "two projects that have one."
)


class ExplainHub(PaceHub):
    """Ana's #40 changes ``lines`` lines; #39 was opened ``before`` hours earlier than now."""

    def __init__(self, lines: int = 300, before: float = 20, ai: bool = True) -> None:
        super().__init__(n39=before, n40=1)
        self.pr = {**pull(state="open"), "created_at": ago(1)}
        self.pr["labels"] = [{"name": "ai-assisted"}, {"name": "size/L"}] if ai else []
        self.said: list[dict[str, Any]] = []
        self.on("GET", f"{BASE}/pulls/40/files", [
            {"filename": "changelog.d/7.fixed.md", "status": "added", "additions": lines}
        ])  # fmt: skip
        self.on("GET", f"{BASE}/pulls/40/commits", [])
        self.on("GET", f"{BASE}/issues/7", issue(assignees=[{"login": "ana"}]))
        self.on("GET", f"{BASE}/issues/40/comments", lambda body, params: self.said)
        self.on("GET", f"{BASE}/pulls/40", lambda body, params: self.pr)

    def say(self, body: str, login: str = "ana") -> None:
        self.said.append({"id": len(self.said) + 1, "user": {"login": login}, "body": body})

    def check(self, action: str = "opened", label: str = "") -> bool:
        """Whether the check asks for an explanation."""
        self.calls.clear()
        event = {"action": action, "pull_request": self.pr, "label": {"name": label}}
        failed = pulls.run_check(make_ctx(self), event) == 1
        asked = "in your own words" in "".join(
            b["body"] for b in self.sent("POST", f"{BASE}/issues/40/comments")
        )
        assert failed == asked
        return failed

    def labelled(self) -> bool:
        return {"labels": ["needs-info"]} in self.sent("POST", f"{BASE}/issues/40/labels")


def test_big_ai_assisted_pull_requests_in_a_row_are_explained_in_a_comment() -> None:
    gh = ExplainHub()
    assert gh.check() and gh.labelled()
    [question] = [b["body"] for b in gh.sent("POST", f"{BASE}/issues/40/comments")]
    assert "This is a big change" in question and "in your next comment" in question
    assert "without AI" in question
    gh.say(question, login=BOT)
    gh.pr["labels"].append({"name": "needs-info"})

    gh.calls.clear()  # their answer takes the label off, which runs the check again
    answer = comment_event(OWN_WORDS, pull_request={}, labels=[{"name": "needs-info"}])
    answer["issue"].update(number=40, user={"login": "ana"})
    on_comment(make_ctx(gh), answer)
    assert [c[:2] for c in gh.calls] == [("DELETE", f"{BASE}/issues/40/labels/needs-info")]
    gh.say(OWN_WORDS)
    gh.pr["labels"].pop()
    assert not gh.check("unlabeled", "needs-info") and not gh.labelled()


def test_a_short_answer_is_asked_for_more() -> None:
    gh = ExplainHub()
    gh.say("It fixes the bug, please review")
    assert gh.check("unlabeled", "needs-info") and gh.labelled()
    replies = [b["body"] for b in gh.sent("POST", f"{BASE}/issues/40/comments")]
    assert any(r.startswith("Thanks, @ana! Can you tell us a little more?") for r in replies)
    assert gh.check("synchronize")  # another push: the question stays, without a new reply
    replies = [b["body"] for b in gh.sent("POST", f"{BASE}/issues/40/comments")]
    assert not any("a little more" in r for r in replies)


@pytest.mark.parametrize(
    "comment",
    [
        "\n".join(f"> {line}" for line in [OWN_WORDS] * 2) + "\nOk!",
        f"```\n{OWN_WORDS}\n```\nDone",
        f"<!-- {OWN_WORDS} -->",
        "/assign " + OWN_WORDS,
        "https://example.com/" + "a-b-" * 40,
    ],
    ids=["a quote", "code", "hidden", "a command", "a link"],
)
def test_what_is_not_an_explanation(comment: str) -> None:
    gh = ExplainHub()
    gh.say(comment)
    gh.say(OWN_WORDS, login="bo")
    assert gh.check()


def test_who_is_not_asked_to_explain() -> None:
    assert not ExplainHub(before=25.5).check()  # the only one that day
    assert not ExplainHub(before=0.5).check()  # the first of two
    assert not ExplainHub(lines=199).check()
    assert not ExplainHub(ai=False).check()
    gh = ExplainHub()
    del gh.threads[39]["pull_request"]  # an issue
    assert not gh.check()
    gh = ExplainHub()
    roles(gh, ana="write")
    assert not gh.check()


def test_a_review_does_away_with_the_question() -> None:
    gh = ExplainHub()
    roles(gh, mia="maintain")
    gh.on("GET", f"{BASE}/pulls/40/reviews", [{"user": {"login": "ana"}}, {"user": None}])
    assert gh.check()  # the author's own replies count as reviews on GitHub
    gh.on("GET", f"{BASE}/pulls/40/reviews", [{"user": {"login": "mia"}}])
    gh.pr["labels"].append({"name": "needs-info"})
    label = f"{BASE}/issues/40/labels/needs-info"
    assert not gh.check("synchronize") and not gh.sent("DELETE", label)  # someone else's label
    gh.say(pulls._EXPLAIN, login=BOT)
    assert not gh.check("synchronize") and gh.sent("DELETE", label) == [None]


def test_retest_reruns_the_latest_failed_run_of_each_workflow() -> None:
    gh = FakeGitHub()
    gh.on("GET", f"{BASE}/pulls/40", pull())
    gh.on(
        "GET",
        f"{BASE}/actions/runs",
        {
            "workflow_runs": [
                {"id": 3, "workflow_id": 1, "name": "CI", "conclusion": "failure"},
                {"id": 2, "workflow_id": 1, "name": "CI", "conclusion": "success"},
                {"id": 1, "workflow_id": 2, "name": "Docs", "conclusion": "success"},
            ]
        },
    )
    outcome = pulls.retest(make_ctx(gh), issue(40, pull_request={}), "ana", "")
    assert outcome.ok and "`CI`" in outcome.message
    assert [c[1] for c in gh.calls if c[0] == "POST"] == [
        f"{BASE}/actions/runs/3/rerun-failed-jobs"
    ]
    assert not pulls.retest(make_ctx(gh), issue(40, pull_request={}), "stranger", "").ok
    config = Config()
    config.review.reviewers = ["mentor"]
    assert pulls.retest(make_ctx(gh, config=config), issue(40, pull_request={}), "mentor", "").ok


def test_test_runs_ci_held_for_an_outside_contributor() -> None:
    gh = FakeGitHub()
    gh.on("GET", f"{BASE}/pulls/40", pull(state="open"))
    roles(gh, maint="write", ana="read")
    runs = [
        {"id": 5, "name": "CI", "event": "pull_request", "status": "completed",
         "conclusion": "action_required"},
        {"id": 4, "name": "Pilotfish", "event": "pull_request_target", "status": "completed",
         "conclusion": "success"},
    ]  # fmt: skip
    gh.on("GET", f"{BASE}/actions/runs", {"workflow_runs": runs})
    thread = issue(40, pull_request={})
    assert not pulls.test(make_ctx(gh), thread, "ana", "").ok  # not the author's call
    outcome = pulls.test(make_ctx(gh), thread, "maint", "")
    assert outcome.ok and "`CI`" in outcome.message and "another `/test`" in outcome.message
    assert [c[1] for c in gh.calls if c[0] == "POST"] == [f"{BASE}/actions/runs/5/approve"]
    runs[0]["conclusion"], runs[0]["status"] = None, "in_progress"
    assert "started already" in pulls.test(make_ctx(gh), thread, "maint", "").message
    gh.on("GET", f"{BASE}/actions/runs", {"workflow_runs": runs[1:]})
    assert not pulls.test(make_ctx(gh), thread, "maint", "").ok  # nothing there yet
    assert parse_commands("/ok-to-test")[0].name == "test"


def held(name: str, number: int) -> dict[str, Any]:
    return {"id": number, "name": name, "event": "pull_request", "status": "completed",
            "conclusion": "action_required"}  # fmt: skip


def test_reviewers_start_the_tests_too() -> None:
    gh = FakeGitHub()
    gh.on("GET", f"{BASE}/pulls/40", pull(state="open"))
    roles(gh, mentor="triage", labeller="triage")
    gh.on("GET", f"{BASE}/actions/runs", {"workflow_runs": [held("CI", 5)]})
    config = Config()
    config.review.reviewers = ["mentor"]
    ctx, thread = make_ctx(gh, config=config), issue(40, pull_request={})
    assert not pulls.test(ctx, thread, "labeller", "").ok  # triage is for issues, not code
    assert pulls.test(ctx, thread, "mentor", "").ok
    assert [c[1] for c in gh.calls if c[0] == "POST"] == [f"{BASE}/actions/runs/5/approve"]


def test_test_says_when_github_shows_no_run_of_a_workflow() -> None:
    gh = FakeGitHub()
    gh.on("GET", f"{BASE}/pulls/40", pull(state="open"))
    roles(gh, maint="write")
    config = Config()
    config.review.workflows = ["CI"]
    ctx, thread = make_ctx(gh, config=config), issue(40, pull_request={})
    gh.on("GET", f"{BASE}/actions/runs", {"workflow_runs": [held("Dependencies", 6)]})
    outcome = pulls.test(ctx, thread, "maint", "")
    assert not outcome.ok and "doesn't show a run of `CI`" in outcome.message
    assert "close and reopen" in outcome.message
    assert [c[1] for c in gh.calls if c[0] == "POST"] == [f"{BASE}/actions/runs/6/approve"]
    runs = [held("Dependencies", 6), held("CI", 5)]
    gh.on("GET", f"{BASE}/actions/runs", {"workflow_runs": runs})
    assert "Running `CI`, `Dependencies`" in pulls.test(ctx, thread, "maint", "").message
    gh.on("GET", f"{BASE}/actions/runs", {"workflow_runs": []})
    assert "try again in a minute" in pulls.test(ctx, thread, "maint", "").message
    gh.on("GET", f"{BASE}/pulls/40", pull(state="open", mergeable=False))
    outcome = pulls.test(ctx, thread, "maint", "")
    assert not outcome.ok and "conflicts with `main`" in outcome.message


def test_the_workflows_that_test_expects_exist() -> None:
    files = (ROOT / ".github" / "workflows").glob("*.yml")
    names = {
        path.read_text(encoding="utf-8").split("name: ", 1)[1].split("\n")[0] for path in files
    }
    expected = load(ROOT / ".github" / "pilotfish.toml").review.workflows
    assert expected and set(expected) <= names


def test_held_ci_blocks_the_merge_and_says_to_test() -> None:
    gh = ReviewHub()
    gh.runs.append({"id": 7, "name": "Python tests (ubuntu-latest, py3.12)",
                    "status": "completed", "conclusion": "action_required"})  # fmt: skip
    config = Config()
    config.review.lgtms = 1
    config.review.required_checks = ["Python tests (ubuntu-latest, py3.12)"]
    review.lgtm(make_ctx(gh, config=config), PR_THREAD, "other", "")
    outcome = review.approve(make_ctx(gh, config=config), PR_THREAD, "maint", "")
    assert "haven't run yet" in outcome.message and "`/test`" in outcome.message
    assert gh.merged() == []


# --- releases ----------------------------------------------------------------------------------------


def test_the_citation_file_follows_the_release(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('version = "0.2.1"\n', encoding="utf-8")
    citation = tmp_path / "CITATION.cff"
    citation.write_text(
        'cff-version: 1.2.0\nversion: "0.2.1"\ndate-released: "2026-12-11"\n', encoding="utf-8"
    )
    releases.set_version(tmp_path, "0.2.1", "0.3.0")
    releases.set_release_date(tmp_path, "2026-12-20")
    assert citation.read_text(encoding="utf-8") == (
        'cff-version: 1.2.0\nversion: "0.3.0"\ndate-released: "2026-12-20"\n'
    )


def test_versions_parse_and_order() -> None:
    assert Version.parse("0.3.0rc1") < Version.parse("0.3.0") < Version.parse("v0.10.0")
    assert str(Version.parse("1.2.3rc4")) == "1.2.3rc4"
    with pytest.raises(ValueError):
        Version.parse("0.3")


def fragments(tmp_path: Path, **files: str) -> list[releases.Fragment]:
    folder = tmp_path / "changelog.d"
    folder.mkdir(exist_ok=True)
    for name, text in files.items():
        (folder / name.replace("_", ".")).write_text(text, encoding="utf-8")
    (folder / "README.md").write_text("How to write entries.", encoding="utf-8")
    return releases.read_fragments(folder)


def test_entries_decide_the_next_version(tmp_path: Path) -> None:
    fixed = fragments(tmp_path, **{"12_fixed_md": "A fix."})
    assert str(releases.next_version(Version.parse("0.2.1"), fixed)) == "0.2.2"
    added = fragments(tmp_path, **{"13_added_md": "A feature."})
    assert str(releases.next_version(Version.parse("0.2.1"), added)) == "0.2.2"
    assert str(releases.next_version(Version.parse("1.2.1"), added)) == "1.3.0"
    removed = fragments(tmp_path, **{"15_removed_md": "An old option."})
    assert str(releases.next_version(Version.parse("0.2.1"), removed)) == "0.3.0"
    (tmp_path / "changelog.d" / "15.removed.md").unlink()
    breaking = fragments(tmp_path, **{"14_breaking_md": "Gone."})
    assert str(releases.next_version(Version.parse("0.2.1"), breaking)) == "0.3.0"
    assert str(releases.next_version(Version.parse("1.2.1"), breaking)) == "2.0.0"
    assert str(releases.next_version(Version.parse("0.3.0rc1"), fixed)) == "0.3.0"


def test_entries_render_as_keep_a_changelog_sections(tmp_path: Path) -> None:
    found = fragments(
        tmp_path,
        **{
            "20_fixed_md": "Second fix.",
            "3_fixed_md": "First fix,\nover two lines.",
            "+typo_added_md": "Something new.",
            "9_added_2_md": "Another new thing.",
            "notes_md": "ignored",
        },
    )
    text = releases.render_section(found, "https://x/issues")
    assert text == (
        "### Added\n\n- Another new thing. ([#9](https://x/issues/9))\n- Something new.\n\n"
        "### Fixed\n\n- First fix,\n  over two lines. ([#3](https://x/issues/3))\n"
        "- Second fix. ([#20](https://x/issues/20))"
    )


CHANGELOG = """# Changelog

Intro.

## [Unreleased]

Waiting entries are in changelog.d.

## [0.2.1]

### Fixed

- Old fix.

[Unreleased]: https://github.com/o/r/compare/v0.2.1...HEAD
[0.2.1]: https://github.com/o/r/compare/v0.2.0...v0.2.1
"""


def test_a_release_goes_after_unreleased_with_its_compare_link() -> None:
    text = releases.add_to_changelog(CHANGELOG, "0.2.1", "0.2.2", "### Fixed\n\n- New.", "U")
    assert (
        "Waiting entries are in changelog.d.\n\n## [0.2.2]\n\n### Fixed\n\n- New.\n\n## [0.2.1]"
        in text
    )
    assert (
        "[Unreleased]: U/compare/v0.2.2...HEAD\n[0.2.2]: U/compare/v0.2.1...v0.2.2\n[0.2.1]:"
        in text
    )
    assert releases.notes_for(text, "0.2.2") == "### Fixed\n\n- New."
    assert releases.notes_for(text, "0.2.1") == "### Fixed\n\n- Old fix."


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, capture_output=True, encoding="utf-8", check=True,
    ).stdout.strip()  # fmt: skip


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A clone of a bare 'origin' holding a tiny Glowfin at 0.2.1 with one fix waiting."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--quiet", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    git(tmp_path, "clone", "--quiet", str(origin), str(work))
    (work / "pyproject.toml").write_text(
        '[project]\nname = "glowfin"\nversion = "0.2.1"\n', encoding="utf-8", newline="\n"
    )
    (work / "src" / "glowfin").mkdir(parents=True)
    (work / "src" / "glowfin" / "__init__.py").write_text(
        '__version__ = "0.2.1"\n', encoding="utf-8", newline="\n"
    )
    (work / "CHANGELOG.md").write_text(CHANGELOG, encoding="utf-8", newline="\n")
    (work / "changelog.d").mkdir()
    (work / "changelog.d" / "README.md").write_text(
        "How to write entries.\n", encoding="utf-8", newline="\n"
    )
    (work / "changelog.d" / "12.fixed.md").write_text(
        "Fixed the thing.\n", encoding="utf-8", newline="\n"
    )
    git(work, "add", "-A")
    git(work, "commit", "--quiet", "-m", "first")
    git(work, "push", "--quiet", "origin", "HEAD:main")
    return work


def release_gh() -> FakeGitHub:
    gh = FakeGitHub()
    gh.on("GET", f"/users/{BOT.replace('[', '%5B').replace(']', '%5D')}", {"id": 5})
    gh.on("GET", f"{BASE}/pulls", [])
    gh.on("POST", f"{BASE}/pulls", {"number": 50})
    return gh


def test_the_release_pull_request_is_built_from_the_entries(checkout: Path) -> None:
    gh = release_gh()
    pr, said = releases.sync_release_pr(make_ctx(gh, root=checkout))
    assert pr == {"number": 50} and "0.2.2" in said
    opened = gh.sent("POST", f"{BASE}/pulls")[0]
    assert opened["title"] == "chore(release): 0.2.2" and opened["head"] == "pilotfish/release"
    assert "Fixed the thing. ([#12](https://github.com/o/r/issues/12))" in opened["body"]
    origin = checkout.parent / "origin.git"
    show = lambda path: git(origin, "show", f"pilotfish/release:{path}")  # noqa: E731
    assert 'version = "0.2.2"' in show("pyproject.toml")
    assert '__version__ = "0.2.2"' in show("src/glowfin/__init__.py")
    assert "## [0.2.2]\n\n### Fixed\n\n- Fixed the thing." in show("CHANGELOG.md")
    files = git(origin, "ls-tree", "--name-only", "pilotfish/release", "changelog.d/")
    assert files == "changelog.d/README.md"
    message = git(origin, "log", "-1", "--format=%an%n%B", "pilotfish/release")
    assert message.startswith(BOT) and releases.GENERATED in message


def test_a_hand_edited_release_pull_request_is_left_alone(checkout: Path) -> None:
    gh = release_gh()
    gh.on("GET", f"{BASE}/pulls", [{"number": 50, "head": {"sha": "f00"}}])
    gh.on("GET", f"{BASE}/commits/f00", {"commit": {"message": "Reword the notes"}})
    pr, said = releases.sync_release_pr(make_ctx(gh, root=checkout))
    assert "hand edits" in said and not gh.sent("PATCH", f"{BASE}/pulls/50")
    assert releases.HAND_EDITED_MARKER in gh.sent("POST", f"{BASE}/issues/50/comments")[0]["body"]


def test_with_nothing_to_release_the_pull_request_is_closed(checkout: Path) -> None:
    (checkout / "changelog.d" / "12.fixed.md").unlink()
    git(checkout, "commit", "--quiet", "-am", "drop")
    git(checkout, "push", "--quiet", "origin", "HEAD:main")
    gh = release_gh()
    gh.on("GET", f"{BASE}/pulls", [{"number": 50, "head": {"sha": "f00"}}])
    assert releases.sync_release_pr(make_ctx(gh, root=checkout))[0] is None
    assert gh.sent("PATCH", f"{BASE}/pulls/50") == [{"state": "closed"}]


def test_a_release_candidate_keeps_the_entries_for_the_final_release(checkout: Path) -> None:
    origin = checkout.parent / "origin.git"
    entries = lambda: git(origin, "ls-tree", "--name-only", "pilotfish/release", "changelog.d/")  # noqa: E731
    releases.sync_release_pr(
        make_ctx(release_gh(), root=checkout), version=Version.parse("0.3.0rc1")
    )
    assert "changelog.d/12.fixed.md" in entries()
    # The candidate is released, so main holds it; the final release comes next.
    git(checkout, "fetch", "--quiet", "origin")
    git(checkout, "checkout", "--quiet", "-B", "main", "origin/pilotfish/release")
    git(checkout, "push", "--quiet", "--force", "origin", "HEAD:main")
    pr, said = releases.sync_release_pr(make_ctx(release_gh(), root=checkout))
    assert said == "Opened release pull request #50 for 0.3.0."
    changelog = git(origin, "show", "pilotfish/release:CHANGELOG.md")
    assert "## [0.3.0]\n\n### Fixed\n\n- Fixed the thing." in changelog
    assert "## [0.3.0rc1]" in changelog
    assert entries() == "changelog.d/README.md"


def merged_release(version: str = "0.2.2") -> dict[str, Any]:
    return {
        "number": 50,
        "title": f"chore(release): {version}",
        "merged": True,
        "merge_commit_sha": "c0ffee0",
        "head": {"ref": "pilotfish/release", "repo": {"full_name": "o/r"}},
    }


def test_merging_the_release_pull_request_tags_it() -> None:
    import base64

    gh = FakeGitHub()
    content = base64.b64encode(b'[project]\nversion = "0.2.2"\n').decode()
    gh.on("GET", f"{BASE}/contents/pyproject.toml", {"content": content})
    assert releases.tag_release(make_ctx(gh), merged_release()) == "Tagged v0.2.2."
    assert gh.sent("POST", f"{BASE}/git/refs") == [{"ref": "refs/tags/v0.2.2", "sha": "c0ffee0"}]
    assert not gh.sent("POST", f"{BASE}/actions/workflows/release.yml/dispatches")

    gh = FakeGitHub()
    gh.on("GET", f"{BASE}/contents/pyproject.toml", {"content": content})
    releases.tag_release(make_ctx(gh, kind="actions"), merged_release())
    assert gh.sent("POST", f"{BASE}/actions/workflows/release.yml/dispatches") == [
        {"ref": "v0.2.2"}
    ]

    gh = FakeGitHub()
    gh.on("GET", f"{BASE}/contents/pyproject.toml", {"content": content})
    assert releases.tag_release(make_ctx(gh), merged_release("0.9.0")) == "Version mismatch."
    assert not gh.sent("POST", f"{BASE}/git/refs")


def test_other_pull_requests_are_never_tagged() -> None:
    gh = FakeGitHub()
    forked = merged_release()
    forked["head"] = {"ref": "pilotfish/release", "repo": {"full_name": "eve/r"}}
    assert releases.tag_release(make_ctx(gh), forked) == "Not a release pull request."
    assert gh.calls == []


def test_released_issues_hear_about_it_once() -> None:
    import base64

    gh = FakeGitHub()
    text = releases.add_to_changelog(
        CHANGELOG,
        "0.2.1",
        "0.2.2",
        "### Fixed\n\n- A. ([#12](https://github.com/o/r/issues/12))",
        "U",
    )
    gh.on(
        "GET",
        f"{BASE}/contents/CHANGELOG.md",
        {"content": base64.b64encode(text.encode()).decode()},
    )
    assert releases.announce(make_ctx(gh), "v0.2.2") == [12]
    gh.on("GET", f"{BASE}/issues/12/comments", [
        {"user": {"login": BOT}, "body": "<!-- pilotfish:released v0.2.2 -->\nReleased"}
    ])  # fmt: skip
    assert releases.announce(make_ctx(gh), "v0.2.2") == []


def test_pre_releases_say_how_to_install_them() -> None:
    import base64

    gh = FakeGitHub()
    text = releases.add_to_changelog(
        CHANGELOG,
        "0.2.1",
        "0.3.0rc1",
        "### Fixed\n\n- A. ([#12](https://github.com/o/r/issues/12))",
        "U",
    )
    gh.on(
        "GET",
        f"{BASE}/contents/CHANGELOG.md",
        {"content": base64.b64encode(text.encode()).decode()},
    )
    assert releases.announce(make_ctx(gh), "v0.3.0rc1") == [12]
    assert (
        "`pip install -U --pre glowfin`" in gh.sent("POST", f"{BASE}/issues/12/comments")[0]["body"]
    )


def test_backport_cherry_picks_onto_the_release_line(checkout: Path) -> None:
    git(checkout, "push", "--quiet", "origin", "HEAD:refs/heads/release/0.2")
    (checkout / "fix.txt").write_text("fixed\n", encoding="utf-8", newline="\n")
    git(checkout, "add", "fix.txt")
    git(checkout, "commit", "--quiet", "-m", "fix: the bug (#41)")
    git(checkout, "push", "--quiet", "origin", "HEAD:main")
    sha = git(checkout, "rev-parse", "HEAD")
    gh = release_gh()
    roles(gh, maint="admin")
    gh.on("GET", f"{BASE}/pulls/41", {
        "number": 41, "title": "fix: the bug", "merged": True, "merge_commit_sha": sha,
        "base": {"ref": "main"},
    })  # fmt: skip
    gh.on("GET", f"{BASE}/git/ref/heads/release/0.2", {"object": {"sha": "x"}})
    outcome = releases.backport(
        make_ctx(gh, root=checkout), issue(41, pull_request={}), "maint", "0.2"
    )
    assert outcome.ok and "#50" in outcome.message
    opened = gh.sent("POST", f"{BASE}/pulls")[0]
    assert opened["base"] == "release/0.2" and opened["title"] == "[0.2] fix: the bug"
    origin = checkout.parent / "origin.git"
    assert git(origin, "show", "pilotfish/backport-41-to-0.2:fix.txt") == "fixed"
    assert "cherry picked from commit" in git(
        origin, "log", "-1", "--format=%B", "pilotfish/backport-41-to-0.2"
    )


def test_backport_needs_a_maintainer_a_merge_and_a_line() -> None:
    gh = FakeGitHub()
    roles(gh, maint="admin")
    thread = issue(41, pull_request={})
    assert not releases.backport(make_ctx(gh), thread, "ana", "0.2").ok
    assert not releases.backport(make_ctx(gh), thread, "maint", "two").ok
    gh.on("GET", f"{BASE}/pulls/41", {"merged": False})
    assert (
        "Merge the pull request first"
        in releases.backport(make_ctx(gh), thread, "maint", "0.2").message
    )


# --- daily jobs ------------------------------------------------------------------------------------


def stamp(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")


def claimed(gh: FakeGitHub, timeline: list[dict[str, Any]]) -> None:
    gh.on("GET", f"{BASE}/issues", [issue(assignees=[{"login": "ana"}], created_at=stamp(30))])
    gh.on("GET", f"{BASE}/issues/7/timeline", timeline)


def assigned(days: float) -> dict[str, Any]:
    return {"event": "assigned", "assignee": {"login": "ana"}, "created_at": stamp(days)}


def test_a_quiet_claim_gets_a_reminder_then_goes_back_to_the_pool() -> None:
    gh = FakeGitHub()
    claimed(gh, [assigned(8)])
    assert daily.check_claims(make_ctx(gh)) == ["reminded ana on #7"]
    reminder = gh.sent("POST", f"{BASE}/issues/7/comments")[0]["body"]
    assert "@ana, how is this going" in reminder

    gh = FakeGitHub()
    note = {"event": "commented", "actor": {"login": BOT}, "body": reminder, "created_at": stamp(4)}
    claimed(gh, [assigned(12), note])
    assert daily.check_claims(make_ctx(gh)) == ["unassigned ana from #7"]
    assert gh.sent("DELETE", f"{BASE}/issues/7/assignees") == [{"assignees": ["ana"]}]


def test_an_answer_or_an_open_pull_request_keeps_the_claim() -> None:
    gh = FakeGitHub()
    reminder = {"event": "commented", "actor": {"login": BOT}, "created_at": stamp(4),
                "body": "<!-- pilotfish:reminder ana -->"}  # fmt: skip
    answer = {"event": "commented", "actor": {"login": "ana"}, "created_at": stamp(3)}
    claimed(gh, [assigned(12), reminder, answer])
    assert daily.check_claims(make_ctx(gh)) == []

    gh = FakeGitHub()
    linked = {"event": "cross-referenced", "created_at": stamp(9), "source": {"issue": {
        "number": 40, "state": "open", "pull_request": {}, "user": {"login": "ana"}}}}  # fmt: skip
    claimed(gh, [assigned(20), linked])
    assert daily.check_claims(make_ctx(gh)) == []


def test_needs_info_issues_close_after_two_weeks_of_silence() -> None:
    gh = FakeGitHub()
    gh.on("GET", f"{BASE}/issues", [issue(labels=[{"name": "needs-info"}])])
    labelled = {"event": "labeled", "label": {"name": "needs-info"}, "created_at": stamp(15)}
    gh.on("GET", f"{BASE}/issues/7/timeline", [labelled])
    assert daily.close_needs_info(make_ctx(gh)) == ["closed #7"]
    assert gh.sent("PATCH", f"{BASE}/issues/7") == [
        {"state": "closed", "state_reason": "not_planned"}
    ]


def test_the_dashboard_lists_what_waits_on_maintainers(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('version = "0.2.1"\n', encoding="utf-8", newline="\n")
    gh = FakeGitHub()
    roles(gh, maint="admin")
    gh.on("GET", f"{BASE}/issues", [
        issue(7, title="Asked by a user", created_at=stamp(5)),
        issue(8, title="Answered", created_at=stamp(5)),
    ])  # fmt: skip
    gh.on("GET", f"{BASE}/issues/8/comments", [
        {"user": {"login": "maint"}, "created_at": stamp(4), "body": "On it"}
    ])  # fmt: skip
    gh.on("GET", f"{BASE}/pulls", [])
    gh.on("POST", f"{BASE}/issues", {"number": 60})
    assert daily.update_dashboard(make_ctx(gh, root=tmp_path)) == "Opened the dashboard, #60."
    body = gh.sent("POST", f"{BASE}/issues")[0]["body"]
    assert "| Issue #7 | Asked by a user | `reporter` opened it, 5 days ago |" in body
    assert "#8" not in body and "current version is 0.2.1" in body


def test_a_push_after_a_maintainer_comment_waits_on_a_maintainer() -> None:
    gh = FakeGitHub()
    roles(gh, maint="admin")
    pr = issue(40, title="Haskell", pull_request={}, created_at=stamp(6), user={"login": "ana"})
    gh.on("GET", f"{BASE}/issues/40/comments", [
        {"user": {"login": "maint"}, "created_at": stamp(4), "body": "Please add tests"}
    ])  # fmt: skip
    gh.on("GET", f"{BASE}/pulls/40/reviews", [
        {"user": {"login": "copilot[bot]", "type": "Bot"}, "submitted_at": stamp(1)}
    ])  # fmt: skip
    gh.on("GET", f"{BASE}/pulls/40/commits", [
        {"author": {"login": "ana"}, "commit": {"committer": {"date": stamp(3)}}}
    ])  # fmt: skip
    assert daily.last_word(make_ctx(gh), pr)[::2] == ("ana", "pushed")
    gh.on("GET", f"{BASE}/issues", [pr])
    assert "| PR #40 | Haskell | `ana` pushed, 3 days ago |" in "\n".join(
        daily._waiting(make_ctx(gh), None)
    )


def test_missing_rule_labels_are_created() -> None:
    gh = FakeGitHub()
    gh.on("GET", f"{BASE}/labels/needs-info", {"name": "needs-info"})
    daily.ensure_labels(make_ctx(gh))
    made = [body["name"] for body in gh.sent("POST", f"{BASE}/labels")]
    assert made == ["no-issue", "skip-changelog", "needs-decision"]


def test_dropped_connections_retry_reads_but_never_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import urllib.error
    import urllib.request

    from pilotfish import github

    calls: list[str] = []

    class Response(io.BytesIO):
        headers: dict[str, str] = {}

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *exc: object) -> None:
            pass

    def urlopen(request: urllib.request.Request, timeout: float) -> Response:
        calls.append(request.get_method())
        if len(calls) == 1:
            raise urllib.error.URLError("EOF occurred in violation of protocol")
        return Response(b'{"ok": true}')

    monkeypatch.setattr(github.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(github.time, "sleep", lambda seconds: None)
    client = github.GitHub("o/r", "token")
    assert client.get("/repos/o/r") == {"ok": True} and calls == ["GET", "GET"]
    calls.clear()
    with pytest.raises(urllib.error.URLError):
        client.post("/repos/o/r/issues/1/comments", {"body": "hi"})
    assert calls == ["POST"]


# --- reviews and merging -----------------------------------------------------------------------


class ReviewHub(FakeGitHub):
    """A fake GitHub that keeps a pull request's comments, so review state round-trips."""

    def __init__(self, author: str = "ana", head: str = "head1") -> None:
        super().__init__()
        self.thread: list[dict[str, Any]] = []
        self.pr = pull(user={"login": author, "type": "User"}, state="open", mergeable=True)
        self.pr["head"]["sha"] = head
        self.runs: list[dict[str, Any]] = [
            {"id": 1, "name": "pull request", "status": "completed", "conclusion": "success"},
            {"id": 2, "name": "Python lint (ruff + mypy)", "status": "completed",
             "conclusion": "success"},
        ]  # fmt: skip
        self.on("GET", f"{BASE}/pulls/40/commits", [])
        self.on("GET", f"{BASE}/actions/runs", {"workflow_runs": []})
        self.on("GET", f"{BASE}/issues/40/timeline", [])
        self.on("GET", f"{BASE}/pulls/40/reviews", lambda body, params: self.reviews)
        self.reviews: list[dict[str, Any]] = []
        roles(self, maint="admin", other="write", ana="read")

    def request(self, method: str, path: str, body: Any = None, params: Any = None) -> Any:
        comments = f"{BASE}/issues/40/comments"
        if (method, path) == ("GET", comments):
            self.calls.append((method, path, body, params))
            return copy.deepcopy(self.thread)
        if (method, path) == ("POST", comments):
            self.calls.append((method, path, body, params))
            self.thread.append({"id": len(self.thread) + 1, "user": {"login": BOT}, **body})
            return self.thread[-1]
        if method == "PATCH" and path.startswith(f"{BASE}/issues/comments/"):
            self.calls.append((method, path, body, params))
            number = int(path.rsplit("/", 1)[1])
            self.thread[number - 1]["body"] = body["body"]
            return {}
        if (method, path) == ("GET", f"{BASE}/pulls/40"):
            self.calls.append((method, path, body, params))
            return copy.deepcopy(self.pr)
        if method == "GET" and path.endswith("/check-runs"):
            self.calls.append((method, path, body, params))
            return {"check_runs": copy.deepcopy(self.runs)}
        if method == "GET" and path.endswith("/status"):
            return {"statuses": []}
        return super().request(method, path, body, params)

    def paginate(
        self, path: str, limit: int = 3000, key: str = "items", **params: Any
    ) -> list[Any]:
        data = self.request("GET", path, params=params or None) or []
        return list(data.get(key, []) if isinstance(data, dict) else data)

    def review(self, login: str, state: str) -> None:
        """A review in GitHub's own form, which can be dismissed."""
        given = {"id": len(self.reviews) + 1, "user": {"login": login}, "state": state}
        self.reviews.append(given)

        def dismiss(body: Any, params: Any) -> dict[str, Any]:
            given["state"] = "DISMISSED"
            return {}

        self.on("PUT", f"{BASE}/pulls/40/reviews/{given['id']}/dismissals", dismiss)

    def merged(self) -> list[Any]:
        return self.sent("PUT", f"{BASE}/pulls/40/merge")

    def status(self) -> dict[str, Any]:
        return self.sent("POST", f"{BASE}/statuses/{self.pr['head']['sha']}")[-1]


REVIEW_CONFIG = Config()
REVIEW_CONFIG.review.required_checks = ["pull request", "Python lint (ruff + mypy)"]
REVIEW_CONFIG.review.lgtms = 1  # the tests for two set it themselves
PR_THREAD = issue(40, pull_request={})


def rctx(gh: ReviewHub) -> Context:
    return make_ctx(gh, config=REVIEW_CONFIG)


def test_lgtm_and_approve_together_merge_the_reviewed_commit() -> None:
    gh = ReviewHub()
    assert review.lgtm(rctx(gh), PR_THREAD, "other", "").ok
    assert gh.status()["state"] == "pending" and "/approve" in gh.status()["description"]
    assert gh.merged() == []
    outcome = review.approve(rctx(gh), PR_THREAD, "maint", "")
    assert outcome.message == "Merged."
    assert gh.merged() == [
        {"merge_method": "squash", "sha": "head1", "commit_title": "fix(drift): skip vendored folders (#40)"}
    ]  # fmt: skip
    assert gh.status()["state"] == "success"


def test_a_merge_that_races_another_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review, "_MERGE_RETRY_SECONDS", 0)
    gh = ReviewHub()
    tries: list[Any] = []

    def merge(body: Any, params: Any) -> Any:
        tries.append(body)
        if len(tries) == 1:
            raise GitHubError(405, "Base branch was modified. Review and try the merge again.")
        return {"merged": True}

    gh.on("PUT", f"{BASE}/pulls/40/merge", merge)
    assert review.lgtm(rctx(gh), PR_THREAD, "other", "").ok
    assert review.approve(rctx(gh), PR_THREAD, "maint", "").message == "Merged."
    assert len(tries) == 2
    gh.on("PUT", f"{BASE}/pulls/40/merge", GitHubError(405, "Pull Request is not mergeable"))
    assert "not mergeable" in review.try_merge(rctx(gh), 40)


def test_a_branch_behind_workflow_changes_is_explained() -> None:
    gh = ReviewHub()
    refused = GitHubError(403, "Resource not accessible by integration")
    gh.on("PUT", f"{BASE}/pulls/40/merge", refused)
    compare = f"{BASE}/compare/head1...main"
    gh.on("GET", compare, {"files": [
        {"filename": "src/glowfin/cli.py"},
        {"filename": ".github/workflows/ci.yml"},
        {"filename": ".github/workflows/pages.yml", "previous_filename": ".github/workflows/site.yml"},
    ]})  # fmt: skip
    review.lgtm(rctx(gh), PR_THREAD, "other", "")
    said = review.approve(rctx(gh), PR_THREAD, "maint", "").message
    assert said.startswith("GitHub didn't let me merge it: this branch is behind `main`")
    assert "(`.github/workflows/ci.yml`, `.github/workflows/pages.yml`, " in said
    assert "`.github/workflows/site.yml`)" in said and "Update branch" in said
    # Refused for another reason (no workflow changes behind, or the comparison fails): as before.
    gh.on("GET", compare, {"files": [{"filename": "src/glowfin/cli.py"}]})
    assert review.try_merge(rctx(gh), 40) == f"GitHub didn't let me merge it: {refused.message}"
    del gh.routes[("GET", compare)]
    assert review.try_merge(rctx(gh), 40) == f"GitHub didn't let me merge it: {refused.message}"
    # Only a permission refusal leads to the comparison.
    compared = len([c for c in gh.calls if c[1] == compare])
    gh.on("PUT", f"{BASE}/pulls/40/merge", GitHubError(405, "Pull Request is not mergeable"))
    assert "not mergeable" in review.try_merge(rctx(gh), 40)
    assert compared == len([c for c in gh.calls if c[1] == compare]) == 3


def test_who_may_lgtm_and_approve() -> None:
    assert "Authors can't" in review.lgtm(rctx(ReviewHub("other")), PR_THREAD, "other", "").message
    gh = ReviewHub()
    assert not review.lgtm(rctx(gh), PR_THREAD, "stranger", "").ok
    roles(gh, labeller="triage")
    assert not review.lgtm(rctx(gh), PR_THREAD, "labeller", "").ok  # triage is for issues, not code
    assert not review.approve(rctx(gh), PR_THREAD, "stranger", "").ok
    config = Config()
    config.review.reviewers = ["mentor"]
    assert review.lgtm(make_ctx(gh, config=config), PR_THREAD, "mentor", "").ok
    assert not review.lgtm(rctx(gh), issue(41), "maint", "").ok  # not a pull request


def test_running_or_failing_checks_hold_the_merge_and_say_why() -> None:
    gh = ReviewHub()
    gh.runs.append({"id": 3, "name": "Python tests", "status": "in_progress", "conclusion": None})
    review.lgtm(rctx(gh), PR_THREAD, "other", "")
    outcome = review.approve(rctx(gh), PR_THREAD, "maint", "")
    assert "checks still running: `Python tests`" in outcome.message and gh.merged() == []
    gh.runs[-1] = {"id": 3, "name": "Python tests", "status": "completed", "conclusion": "failure"}
    assert "failing checks: `Python tests`" in review.try_merge(rctx(gh), 40)
    gh.runs.append(
        {"id": 4, "name": "Python tests", "status": "completed", "conclusion": "success"}
    )
    assert review.try_merge(rctx(gh), 40) == "Merged."  # the rerun counts, not the old failure


def test_a_required_check_that_never_ran_blocks_the_merge() -> None:
    gh = ReviewHub()
    gh.runs = gh.runs[:1]
    review.lgtm(rctx(gh), PR_THREAD, "other", "")
    outcome = review.approve(rctx(gh), PR_THREAD, "maint", "")
    assert "haven't run yet: `Python lint (ruff + mypy)`" in outcome.message


def test_an_lgtm_takes_back_your_own_request_for_changes() -> None:
    gh = ReviewHub()
    roles(gh, Other="write")
    gh.review("maint", "CHANGES_REQUESTED")
    gh.review("Other", "CHANGES_REQUESTED")
    gh.review("maint", "COMMENTED")  # a plain comment doesn't take it back
    review.approve(rctx(gh), PR_THREAD, "maint", "")
    said = review.lgtm(rctx(gh), PR_THREAD, "maint", "").message
    assert [given["state"] for given in gh.reviews] == [
        "DISMISSED", "CHANGES_REQUESTED", "COMMENTED"
    ]  # fmt: skip
    assert "changes requested by `Other` (their own `/lgtm`" in said and gh.merged() == []
    assert review.lgtm(rctx(gh), PR_THREAD, "other", "").message == "Merged."

    gh = ReviewHub()
    gh.review("maint", "CHANGES_REQUESTED")
    assert review.merge(rctx(gh), PR_THREAD, "maint", "").message == "Merged."


def test_only_a_maintainers_newest_review_blocks_the_merge() -> None:
    gh = ReviewHub()
    gh.review("other", "CHANGES_REQUESTED")
    gh.review("other", "APPROVED")
    gh.review("passerby", "CHANGES_REQUESTED")  # GitHub doesn't block on theirs either
    assert review.merge(rctx(gh), PR_THREAD, "maint", "").message == "Merged."
    assert [given["state"] for given in gh.reviews][0] == "CHANGES_REQUESTED"


def test_a_review_that_cannot_be_dismissed_is_still_listed() -> None:
    gh = ReviewHub()
    gh.review("maint", "CHANGES_REQUESTED")
    gh.on("PUT", f"{BASE}/pulls/40/reviews/1/dismissals", GitHubError(403, "Forbidden"))
    said = review.merge(rctx(gh), PR_THREAD, "maint", "").message
    assert "changes requested by `maint`" in said and gh.merged() == []


def test_new_commits_need_a_new_lgtm() -> None:
    gh = ReviewHub()
    review.lgtm(rctx(gh), PR_THREAD, "other", "")
    gh.pr["head"]["sha"] = "head2"
    review.on_push(rctx(gh), gh.pr)
    assert review.load(rctx(gh), 40).lgtms == []
    assert "needs a new one" in gh.thread[0]["body"]
    outcome = review.approve(rctx(gh), PR_THREAD, "maint", "")
    assert outcome.message == "" and gh.merged() == []
    assert "/lgtm" in gh.status()["description"]


def test_hold_blocks_until_unhold() -> None:
    gh = ReviewHub()
    assert review.hold(rctx(gh), PR_THREAD, "ana", "").ok  # authors may hold their own
    review.lgtm(rctx(gh), PR_THREAD, "other", "")
    review.approve(rctx(gh), PR_THREAD, "maint", "")
    assert gh.merged() == [] and "On hold" in gh.status()["description"]
    assert review.unhold(rctx(gh), PR_THREAD, "ana", "").message == "Merged."


def test_merge_is_lgtm_and_approve_in_one_except_for_the_author() -> None:
    gh = ReviewHub()
    assert review.merge(rctx(gh), PR_THREAD, "maint", "").message == "Merged."
    gh = ReviewHub(author="maint")
    outcome = review.merge(rctx(gh), PR_THREAD, "maint", "")
    assert "`/lgtm` from a reviewer other than the author" in outcome.message
    assert gh.merged() == []
    assert review.lgtm(rctx(gh), PR_THREAD, "other", "").message == "Merged."
    assert not review.merge(rctx(ReviewHub()), PR_THREAD, "ana", "").ok


def test_review_state_is_only_read_from_pilotfishs_own_comments() -> None:
    gh = ReviewHub()
    forged = '<!-- pilotfish:review-state {"lgtm":{"by":"x","sha":"head1"},"approved":{"by":"y","sha":""},"hold":null} -->'
    gh.thread.append({"id": 1, "user": {"login": "ana"}, "body": forged})
    assert review.load(rctx(gh), 40) == review.State()


def test_ci_finishing_merges_reviewed_pull_requests_from_forks() -> None:
    gh = ReviewHub()
    review.lgtm(rctx(gh), PR_THREAD, "other", "")
    gh.runs.append({"id": 3, "name": "Python tests", "status": "in_progress", "conclusion": None})
    review.approve(rctx(gh), PR_THREAD, "maint", "")
    assert gh.merged() == []
    gh.runs[-1]["status"], gh.runs[-1]["conclusion"] = "completed", "success"
    gh.on("GET", f"{BASE}/pulls", [{"number": 40, "head": {"sha": "head1"}}])
    run = {"pull_requests": [], "head_branch": "fix", "head_sha": "head1",
           "head_repository": {"owner": {"login": "ana"}}}  # fmt: skip
    numbers = review.pulls_for_run(rctx(gh), run)
    assert numbers == [40]
    review.merge_ready(rctx(gh), numbers)
    assert len(gh.merged()) == 1


def two(gh: ReviewHub) -> Context:
    config = copy.deepcopy(REVIEW_CONFIG)
    config.review.lgtms = 2
    config.review.reviewers = ["mentor"]
    return make_ctx(gh, config=config)


def test_the_repository_asks_for_two_lgtms() -> None:
    rules = load(ROOT / ".github" / "pilotfish.toml").review
    assert (rules.lgtms, rules.lgtms_for_maintainers) == (2, 1)


def test_a_contributors_pull_request_needs_lgtm_from_two_people() -> None:
    gh = ReviewHub()
    roles(gh, Other="write")
    review.approve(two(gh), PR_THREAD, "maint", "")
    assert gh.status()["description"] == "Waiting for /lgtm (0 of 2)"
    review.lgtm(two(gh), PR_THREAD, "other", "")
    assert review.lgtm(two(gh), PR_THREAD, "Other", "").message == ""  # the same person again
    assert gh.status()["description"] == "Waiting for /lgtm (1 of 2)"
    assert "| LGTM (1 of 2) | `Other` at head1 |" in gh.thread[0]["body"]
    assert "from 2 people other than the author" in gh.thread[0]["body"]
    assert {"labels": ["lgtm"]} not in gh.sent("POST", f"{BASE}/issues/40/labels")
    assert "`/lgtm` from 1 more, besides `Other`" in review.try_merge(two(gh), 40)
    assert gh.merged() == []
    assert review.lgtm(two(gh), PR_THREAD, "mentor", "").message == "Merged."
    assert {"labels": ["lgtm"]} in gh.sent("POST", f"{BASE}/issues/40/labels")


def test_merge_gives_one_of_the_two_lgtms() -> None:
    gh = ReviewHub()
    said = review.merge(two(gh), PR_THREAD, "maint", "").message
    assert "`/lgtm` from 1 more, besides `maint`" in said and gh.merged() == []
    assert review.merge(two(gh), PR_THREAD, "other", "").message == "Merged."


@pytest.mark.parametrize("author", ["maint", BOT, "dependabot[bot]"])
def test_maintainers_and_project_bots_need_one_lgtm(author: str) -> None:
    gh = ReviewHub(author=author)
    review.approve(two(gh), PR_THREAD, "maint", "")
    assert gh.status()["description"] == "Waiting for /lgtm"
    assert review.lgtm(two(gh), PR_THREAD, "other", "").message == "Merged."


def test_a_coding_agents_pull_request_needs_two() -> None:
    gh = ReviewHub(author="copilot-swe-agent[bot]")
    review.merge(two(gh), PR_THREAD, "maint", "")
    assert gh.status()["description"] == "Waiting for /lgtm (1 of 2)" and gh.merged() == []


def test_new_commits_clear_both_lgtms() -> None:
    gh = ReviewHub()
    review.lgtm(two(gh), PR_THREAD, "other", "")
    review.lgtm(two(gh), PR_THREAD, "mentor", "")
    gh.pr["head"]["sha"] = "head2"
    review.lgtm(two(gh), PR_THREAD, "mentor", "")  # before the check has seen the push
    assert [m.by for m in review.load(two(gh), 40).reviewed("head2")] == ["mentor"]
    assert "from 1 more, besides `mentor`" in review.try_merge(two(gh), 40)
    review.on_push(two(gh), gh.pr)
    assert [m.by for m in review.load(two(gh), 40).lgtms] == ["mentor"]
    assert gh.status()["description"] == "Waiting for /lgtm (1 of 2) and /approve"


def test_people_cancel_their_own_lgtm_and_maintainers_any() -> None:
    gh = ReviewHub()
    for person in ("other", "mentor"):
        review.lgtm(two(gh), PR_THREAD, person, "")
    refused = review.lgtm(two(gh), PR_THREAD, "ana", "cancel")
    assert not refused.ok and "`other`, `mentor`" in refused.message
    assert review.lgtm(two(gh), PR_THREAD, "mentor", "cancel").ok
    assert [m.by for m in review.load(two(gh), 40).lgtms] == ["other"]
    assert review.lgtm(two(gh), PR_THREAD, "maint", "cancel").ok
    assert not review.lgtm(two(gh), PR_THREAD, "maint", "cancel").ok  # none left


def test_a_review_recorded_before_two_were_needed_still_counts() -> None:
    gh = ReviewHub()
    old = '<!-- pilotfish:review-state {"lgtm":{"by":"other","sha":"head1"},"approved":{"by":"maint","sha":""},"hold":null} -->'
    gh.thread.append({"id": 1, "user": {"login": BOT}, "body": f"{review.REVIEW_MARKER}\n{old}"})
    assert "from 1 more, besides `other`" in review.try_merge(two(gh), 40)
    assert review.try_merge(rctx(gh), 40) == "Merged."


def test_ai_tools_are_left_out_of_the_merged_commit() -> None:
    gh = ReviewHub()
    message = "fix: skip vendored folders\n\nThey are huge.\n\nAssisted-by: Codex (GPT-5)"
    gh.on("GET", f"{BASE}/pulls/40/commits", [
        {"author": {"login": "ana"}, "commit": {"message": message, "author": {}}}
    ])  # fmt: skip
    review.lgtm(rctx(gh), PR_THREAD, "other", "")
    review.approve(rctx(gh), PR_THREAD, "maint", "")
    [merged] = gh.merged()
    assert merged["commit_message"] == "They are huge."
