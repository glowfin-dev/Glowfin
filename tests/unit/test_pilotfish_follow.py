"""Pilotfish between reviews: clean branch updates, whose turn it is, and what authors hear."""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_pilotfish import (
    BASE,
    BOT,
    PR_THREAD,
    ROOT,
    FakeGitHub,
    ReviewHub,
    ago,
    comment_event,
    git,
    held,
    make_ctx,
    pr_routes,
    pull,
    roles,
    search,
)

# isort: split
from pilotfish import branch, daily, disclosure, follow, pulls, review
from pilotfish.__main__ import on_comment, run
from pilotfish.config import Config, load
from pilotfish.core import Context, parse_time
from pilotfish.github import GitHubError

RUNS = f"{BASE}/actions/runs"
ASKED = f"{BASE}/pulls/40/requested_reviewers"
PUSHES = "/repos/ana/r/activity"
COMMENTS = f"{BASE}/issues/40/comments"
LABELS = f"{BASE}/issues/40/labels"


@pytest.fixture(autouse=True)
def _no_waiting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setattr(follow, "_RUNS_SECONDS", 0)
    monkeypatch.setattr(follow, "_MERGEABLE_SECONDS", 0)


def ctx_for(gh: FakeGitHub, lgtms: int = 2) -> Context:
    config = Config()
    config.review.reviewers = ["mentor"]
    config.review.ask = ["maint", "other", "mentor"]
    config.review.workflows = ["CI"]
    config.review.lgtms = lgtms
    return make_ctx(gh, config=config)


# --- telling "Update branch" from new code ------------------------------------------------------


class Repo:
    """A repository with ``main`` and pull request #40's branch, which edits ``b.txt``."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        git(path, "init", "--quiet", "-b", "main")
        git(path, "config", "user.name", "T")
        git(path, "config", "user.email", "t@example.com")
        self.commit("a.txt", "one\n" * 9)
        self.commit("b.txt", "one\n" * 9)
        git(path, "switch", "--quiet", "-c", "change")
        self.first = self.commit("b.txt", "one\n" * 8 + "changed\n")

    def commit(self, name: str, text: str) -> str:
        (self.path / name).write_text(text, encoding="utf-8")
        git(self.path, "add", "-A")
        git(self.path, "commit", "--quiet", "-m", f"edit {name}")
        return git(self.path, "rev-parse", "HEAD")

    def on_main(self, name: str, text: str) -> None:
        git(self.path, "switch", "--quiet", "main")
        self.commit(name, text)
        git(self.path, "switch", "--quiet", "change")

    def update(self, *options: str) -> str:
        git(self.path, "merge", "--quiet", "--no-edit", *options, "main")
        return git(self.path, "rev-parse", "HEAD")

    def earlier(self, parents: int = 2, head: str = "") -> list[str] | None:
        latest = git(self.path, "rev-parse", "HEAD")
        git(self.path, "update-ref", "refs/pull/40/head", latest)
        head = head or latest
        gh = FakeGitHub()
        gh.on("GET", f"{BASE}/pulls/40/commits", [{"sha": head, "parents": [{}] * parents}])
        pr = pull()
        pr["head"]["sha"] = head
        return branch.earlier_heads(make_ctx(gh), pr, url=str(self.path))


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo")


def test_updates_from_the_base_alone_leave_the_change_as_it_was(repo: Repo) -> None:
    repo.on_main("a.txt", "two\n")
    second = repo.update()
    assert repo.earlier() == [repo.first]
    repo.on_main("b.txt", "zero\n" + "one\n" * 9)  # the same file, somewhere else
    repo.update()
    assert repo.earlier() == [second, repo.first]


def test_a_commit_or_an_edited_merge_is_new_code(repo: Repo) -> None:
    assert repo.earlier(parents=1) == []
    repo.on_main("a.txt", "two\n")
    repo.update("--no-commit", "--no-ff")
    edited = repo.commit("b.txt", "something else\n")
    assert len(git(repo.path, "rev-list", "--parents", "-n", "1", edited).split()) == 3
    assert repo.earlier() == []
    repo.on_main("a.txt", "three\n")
    repo.update()
    assert repo.earlier() == [edited]  # that far, and no further


def test_a_merge_that_drops_the_bases_changes_is_new_code(repo: Repo) -> None:
    repo.on_main("a.txt", "two\n")
    repo.update("-s", "ours")
    assert repo.earlier() == []


def test_solved_conflicts_and_other_branches_are_new_code(repo: Repo) -> None:
    repo.on_main("b.txt", "one\n" * 8 + "two\n")
    with pytest.raises(Exception, match="merge"):
        repo.update()
    repo.commit("b.txt", "one\n" * 8 + "changed\n")
    assert repo.earlier() == []
    git(repo.path, "switch", "--quiet", "-c", "elsewhere", "main")
    repo.commit("c.txt", "not on main\n")
    git(repo.path, "switch", "--quiet", "change")
    git(repo.path, "merge", "--quiet", "--no-edit", "elsewhere")
    assert repo.earlier() == []
    git(repo.path, "switch", "--quiet", "--orphan", "unrelated")
    repo.commit("d.txt", "a copy without its history\n")
    repo.update("--allow-unrelated-histories")
    assert repo.earlier() == []


def test_git_is_only_used_after_a_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    used: list[Any] = []
    monkeypatch.setattr(branch, "_git", lambda *args: used.append(args))
    gh = FakeGitHub()
    gh.on("GET", f"{BASE}/pulls/40/commits", [{"sha": "abc1234def", "parents": [{}]}])
    assert branch.earlier_heads(make_ctx(gh), pull()) == [] == used


def test_when_git_cannot_tell_it_says_so(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGitHub()
    gh.on("GET", f"{BASE}/pulls/40/commits", [{"sha": "x", "parents": [{}, {}]}])
    assert branch.earlier_heads(make_ctx(gh), pull(), url=str(repo.path / "nowhere")) is None
    repo.on_main("a.txt", "two\n")
    repo.update()
    assert repo.earlier(head="1" * 40) is None  # pushed again meanwhile

    def slow(*args: Any, **options: Any) -> Any:
        raise subprocess.TimeoutExpired("git", 120)

    monkeypatch.setattr(branch.subprocess, "run", slow)
    gh.on("GET", f"{BASE}/pulls/40/commits", [{"sha": "x", "parents": [{}, {}]}])
    assert branch.earlier_heads(make_ctx(gh), pull()) is None


def test_lgtms_wait_while_git_cannot_tell(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = ReviewHub()
    pr_routes(gh, [{"filename": "changelog.d/7.fixed.md", "status": "added"}], ["ana"])
    for person in ("other", "mentor"):
        review.lgtm(ctx_for(gh), PR_THREAD, person, "")
    gh.calls.clear()
    gh.pr["head"]["sha"] = "head2"
    gh.pr["labels"] = [{"name": "needs-review"}]
    monkeypatch.setattr(pulls, "earlier_heads", lambda ctx, pr: None)
    event = {"action": "synchronize", "pull_request": gh.pr}
    assert pulls.run_check(ctx_for(gh), event) == 0
    assert len(review.load(ctx_for(gh), 40).lgtms) == 2
    assert "0 of 2" in gh.status()["description"]  # they don't count meanwhile
    assert not gh.sent("POST", ASKED)
    # A look that puts it back on asks whoever has to look again.
    assert [c[1] for c in gh.calls if c[0] == "DELETE"] == [f"{LABELS}/needs-review"]
    monkeypatch.setattr(follow, "earlier_heads", lambda ctx, pr: None)
    follow.look(ctx_for(gh), gh.pr)
    assert review.load(ctx_for(gh), 40).reviewed("head2") == []
    monkeypatch.setattr(follow, "earlier_heads", lambda ctx, pr: ["head1"])
    done = gh.runs
    gh.runs = [{"id": 3, "name": "pull request", "status": "in_progress"}]
    gh.calls.clear()
    follow.look(ctx_for(gh), gh.pr)
    assert {c[0] for c in gh.calls} == {"GET"}  # the check does it all when it's done
    gh.runs = done
    follow.look(ctx_for(gh), gh.pr)
    assert len(review.load(ctx_for(gh), 40).reviewed("head2")) == 2


def test_a_review_covers_the_branch_it_was_given_for() -> None:
    gh = ReviewHub()
    for person in ("other", "mentor"):
        review.lgtm(ctx_for(gh), PR_THREAD, person, "")
    review.approve(ctx_for(gh), PR_THREAD, "maint", "")
    review.hold(ctx_for(gh), PR_THREAD, "other", "")
    gh.calls.clear()
    gh.pr["base"] = {"ref": "unfinished"}
    review.merge_ready(ctx_for(gh), [40])
    assert "`/lgtm` from 2 reviewers" in review.try_merge(ctx_for(gh), 40)
    review.on_push(ctx_for(gh), gh.pr, ["head1"])  # even when git sees only an update
    state = review.load(ctx_for(gh), 40)
    assert (state.lgtms, state.approved, state.base) == ([], None, "unfinished")
    assert state.hold == review.Mark("other")
    assert "goes into `unfinished` now, not `main`" in gh.thread[0]["body"]
    assert gh.sent("POST", ASKED) == [{"reviewers": ["other"]}, {"reviewers": ["mentor"]}]
    gh.pr["base"] = {"ref": "main"}
    assert review.current(ctx_for(gh), gh.pr).lgtms == [] and not gh.merged()


def test_later_looks_notice_another_base_too() -> None:
    gh = ReviewHub(author="dependabot[bot]")  # its pull requests aren't checked on every change
    ctx = ctx_for(gh)
    review.lgtm(ctx, PR_THREAD, "other", "")
    state = review.State([review.Mark("other", "head1")], review.Mark("maint"))
    body = json.dumps(asdict(state)).replace(', "base": ""', "")  # as it was kept before
    gh.thread[0]["body"] = f"{review.REVIEW_MARKER}\n<!-- pilotfish:review-state {body} -->"
    follow.look(ctx, gh.pr)
    assert review.load(ctx, 40) == review.State(state.lgtms, state.approved, base="main")
    gh.calls.clear()
    follow.look(ctx, gh.pr)
    assert {c[0] for c in gh.calls} == {"GET"}
    gh.pr["base"] = {"ref": "release/0.3"}
    follow.look(ctx, gh.pr)
    assert review.load(ctx, 40) == review.State(base="release/0.3")
    assert gh.status()["state"] == "pending"
    gh.calls.clear()
    gh.pr["state"] = "closed"
    follow.look(ctx, gh.pr)
    assert gh.calls == []


def test_a_later_look_starts_the_tests_too(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = ReviewHub()
    runs = {"old": {**held("CI", 5), "conclusion": "success"}, "head1": held("CI", 6)}
    gh.on("GET", RUNS, lambda body, params: {"workflow_runs": [runs[params["head_sha"]]]})
    for same, started in ((None, []), ([], []), (["old"], [f"{RUNS}/6/approve"])):
        monkeypatch.setattr(follow, "earlier_heads", lambda ctx, pr, same=same: same)
        follow.look(ctx_for(gh), gh.pr)
        assert [c[1] for c in gh.calls if c[1].endswith("/approve")] == started


def test_an_update_from_the_base_keeps_every_lgtm() -> None:
    gh = ReviewHub()
    review.lgtm(ctx_for(gh), PR_THREAD, "other", "")
    review.lgtm(ctx_for(gh), PR_THREAD, "mentor", "")
    gh.calls.clear()
    gh.pr["head"]["sha"] = "head2"
    review.on_push(ctx_for(gh), gh.pr, ["head1", "head0"])
    assert not gh.sent("POST", ASKED)
    state = review.load(ctx_for(gh), 40)
    assert [(m.by, m.sha) for m in state.lgtms] == [("other", "head2"), ("mentor", "head2")]
    assert "so it still counts" in gh.thread[0]["body"]
    assert gh.status()["description"] == "Waiting for /approve"
    gh.pr["head"]["sha"] = "head3"
    review.on_push(ctx_for(gh), gh.pr, [])
    assert review.load(ctx_for(gh), 40).lgtms == []
    assert "needs a new one" in gh.thread[0]["body"]
    assert gh.sent("POST", ASKED) == [{"reviewers": ["other"]}, {"reviewers": ["mentor"]}]
    order = [c[1] for c in gh.calls if c[0] in ("POST", "PATCH", "DELETE")]
    last_ask = max(i for i, path in enumerate(order) if path == ASKED)
    assert "comments" in order[last_ask + 1]  # saved after asking: that may cancel this run


def test_an_lgtm_right_after_an_update_leaves_the_earlier_ones() -> None:
    gh = ReviewHub()
    review.lgtm(ctx_for(gh), PR_THREAD, "other", "")
    gh.pr["head"]["sha"] = "head2"  # and before the pull request check has run on it:
    review.lgtm(ctx_for(gh), PR_THREAD, "mentor", "")
    state = review.load(ctx_for(gh), 40)
    assert [m.by for m in state.reviewed("head2")] == ["mentor"]
    assert "1 of 2" in gh.status()["description"]
    review.on_push(ctx_for(gh), gh.pr, ["head1"])
    state = review.load(ctx_for(gh), 40)
    assert {m.by for m in state.reviewed("head2")} == {"other", "mentor"}


@pytest.mark.parametrize(
    ("before", "started"),
    [
        ({"conclusion": "success"}, True),
        ({"conclusion": "failure"}, True),
        ({"conclusion": None, "status": "in_progress"}, True),
        ({"conclusion": "cancelled"}, False),  # it may never have been let through
        ({"conclusion": "action_required"}, False),
        ({"conclusion": "success", "name": "Other"}, False),
        ({"conclusion": "success", "event": "pull_request_target"}, False),
    ],
)
def test_an_update_starts_the_tests_if_they_ran_before(
    before: dict[str, Any], started: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = FakeGitHub()
    pr_routes(gh, [{"filename": "changelog.d/7.fixed.md", "status": "added"}], ["ana"])
    gh.on("GET", f"{BASE}/pulls/40", pull(state="closed"))
    asked: list[str] = []

    def runs(body: Any, params: Any) -> Any:
        asked.append(params["head_sha"])
        if params["head_sha"] == "old":
            return {"workflow_runs": [{**held("CI", 5), "status": "completed", **before}]}
        # GitHub shows the new runs a moment later
        return {"workflow_runs": [held("CI", 6)] if asked.count("abc1234def") > 1 else []}

    gh.on("GET", RUNS, runs)
    monkeypatch.setattr(pulls, "earlier_heads", lambda ctx, pr: ["old"])
    event = {"action": "synchronize", "pull_request": pull()}
    assert pulls.run_check(ctx_for(gh), event) == 0
    assert (f"{RUNS}/6/approve" in [c[1] for c in gh.calls if c[0] == "POST"]) == started
    gh.on("POST", f"{RUNS}/6/approve", GitHubError(403, "Forbidden"))
    assert pulls.run_check(ctx_for(gh), event) == 0  # /test still works


def test_new_code_never_starts_the_tests() -> None:
    gh = FakeGitHub()
    pr_routes(gh, [{"filename": "changelog.d/7.fixed.md", "status": "added"}], ["ana"])
    gh.on("GET", f"{BASE}/pulls/40", pull(state="closed"))
    gh.on("GET", RUNS, {"workflow_runs": [held("CI", 6)]})
    assert pulls.run_check(ctx_for(gh), {"action": "synchronize", "pull_request": pull()}) == 0
    assert not [c for c in gh.calls if c[1].endswith("/approve")]


# --- what a comment may start -------------------------------------------------------------------


def test_reviewers_leave_their_own_pull_request_to_someone_else() -> None:
    gh = FakeGitHub()
    gh.on("GET", f"{BASE}/pulls/40", pull(state="open", user={"login": "mentor", "type": "User"}))
    gh.on("GET", RUNS, {"workflow_runs": [held("CI", 5)]})
    roles(gh, maint="write")
    outcome = pulls.test(ctx_for(gh), PR_THREAD, "Mentor", "")
    assert not outcome.ok and "Someone else looks" in outcome.message
    assert not [c for c in gh.calls if c[0] == "POST"]
    assert pulls.test(ctx_for(gh), PR_THREAD, "maint", "").ok


@pytest.mark.parametrize("command", ["/test", "/lgtm", "/merge"])
def test_a_command_does_not_count_for_commits_pushed_after_it(command: str) -> None:
    gh = ReviewHub()
    gh.on("GET", RUNS, {"workflow_runs": [{**held("CI", 5), "created_at": ago(9)}]})

    def after(hours: float, *pushes: tuple[str, float]) -> str:
        """The answer to a comment from ``hours`` ago; the newest push comes first."""
        history = [{"after": sha, "timestamp": ago(when)} for sha, when in pushes]
        gh.on("GET", PUSHES, history)
        event = comment_event(command, login="maint", pull_request={})
        event["issue"]["number"] = 40
        event["comment"]["created_at"] = ago(hours)
        on_comment(ctx_for(gh), event)
        return str(gh.thread[-1]["body"])

    # Pushed before, taken away and pushed again: what counts is the last time.
    assert "arrived just after your comment" in after(2, ("head1", 1), ("head0", 3), ("head1", 9))
    assert "Please comment again soon" in after(2, ("head0", 3), ("head1", 9))
    asked = [c for c in gh.calls if c[:2] == ("GET", PUSHES)][0][3]
    assert asked == {"ref": "refs/heads/fix-drift", "per_page": 1}
    assert not [c for c in gh.calls if c[1].endswith("/approve")]
    assert review.load(ctx_for(gh), 40) == review.State()
    said = after(2, ("head1", 3))  # runs that a reopened pull request started later don't matter
    assert "arrived just after" not in said and "again soon" not in said


def test_a_command_does_not_count_for_a_base_changed_after_it() -> None:
    gh = ReviewHub()
    gh.on("GET", PUSHES, [{"after": "head1", "timestamp": ago(9)}])
    changed = {"event": "base_ref_changed", "created_at": ago(1)}
    gh.on("GET", f"{BASE}/issues/40/timeline", [{"event": "committed"}, changed])
    ctx = ctx_for(gh)
    for command in (review.lgtm, review.approve, review.merge):
        ctx.said_at = parse_time(ago(2))
        assert "goes into `main` now" in command(ctx, PR_THREAD, "maint", "").message
        assert review.load(ctx, 40) == review.State()
    for command in (review.lgtm, review.approve):
        ctx.said_at = parse_time(ago(0.5))
        assert "goes into" not in command(ctx, PR_THREAD, "maint", "").message
    assert review.load(ctx, 40).approved == review.Mark("maint")


def test_without_a_push_history_the_tests_tell_when_a_commit_arrived() -> None:
    gh = ReviewHub()
    runs = [{**held("CI", 5), "created_at": ago(1)}, {**held("CI", 4), "created_at": ago(9)}]
    runs.append({**held("Pilotfish", 6), "event": "pull_request_target", "created_at": ago(0)})
    gh.on("GET", RUNS, {"workflow_runs": runs})
    assert review.arrived(ctx_for(gh), gh.pr) == parse_time(ago(1))  # GitHub said 404
    gh.pr["head"]["repo"] = None  # the fork is gone
    assert review.arrived(ctx_for(gh), gh.pr) == parse_time(ago(1))
    gh.pr["head"]["repo"] = {"full_name": "ana/r"}
    gh.on("GET", PUSHES, [])
    assert review.arrived(ctx_for(gh), gh.pr) == parse_time(ago(1))
    gh.on("GET", RUNS, {"workflow_runs": []})
    assert review.arrived(ctx_for(gh), gh.pr) is None


def test_the_first_lgtm_asks_for_the_next() -> None:
    gh = ReviewHub()
    gh.pr["requested_reviewers"] = [{"login": "Other"}]
    asked = f"{BASE}/pulls/40/requested_reviewers"
    gh.on("POST", asked, GitHubError(422, "Reviews may only be requested from collaborators"))
    said = review.lgtm(ctx_for(gh), PR_THREAD, "maint", "").message
    assert said == "This needs 1 more `/lgtm`. @other, @mentor, could one of you review it?"
    assert gh.sent("POST", asked) == [{"reviewers": ["mentor"]}]  # other is asked already
    assert review.lgtm(ctx_for(gh), PR_THREAD, "maint", "").message == ""  # only once
    review.hold(ctx_for(gh), PR_THREAD, "ana", "")
    review.lgtm(ctx_for(gh), PR_THREAD, "maint", "cancel")
    assert review.lgtm(ctx_for(gh), PR_THREAD, "maint", "").message == ""  # not while on hold

    gh = ReviewHub()
    said = review.merge(ctx_for(gh), PR_THREAD, "maint", "").message
    assert "from 1 more, besides `maint`" in said and "@other, @mentor, could" in said
    gh = ReviewHub()
    gh.pr["draft"] = True
    assert "@" not in review.lgtm(ctx_for(gh), PR_THREAD, "maint", "").message
    gh = ReviewHub(author="mentor")
    assert "@other, could you review" in review.lgtm(ctx_for(gh), PR_THREAD, "maint", "").message


def test_a_review_that_cannot_be_taken_back_says_what_to_do() -> None:
    gh = ReviewHub()
    gh.review("maint", "CHANGES_REQUESTED")
    gh.on("PUT", f"{BASE}/pulls/40/reviews/1/dismissals", GitHubError(403, "Not allowed"))
    for command in (review.lgtm, review.merge):
        said = command(ctx_for(gh), PR_THREAD, "maint", "").message
        assert "(Not allowed). Please dismiss it yourself, or approve on GitHub." in said

    def lost(body: Any, params: Any) -> Any:
        raise TimeoutError("timed out")

    gh = ReviewHub()
    gh.review("maint", "CHANGES_REQUESTED")
    gh.on("PUT", f"{BASE}/pulls/40/reviews/1/dismissals", lost)
    gh.on("POST", ASKED, lost)
    assert "(timed out). Please" in review.lgtm(ctx_for(gh), PR_THREAD, "maint", "").message
    assert [m.by for m in review.load(ctx_for(gh), 40).lgtms] == ["maint"]


# --- whose turn it is ---------------------------------------------------------------------------


class TurnHub(ReviewHub):
    """Reviews are made on commit c2; ``head`` is what the author has pushed since."""

    def __init__(self, head: str = "c2") -> None:
        super().__init__(head=head)
        self.runs = []

    def given(
        self, login: str, state: str, hours: float = 5, sha: str = "c2", body: str = ""
    ) -> None:
        self.review(login, state)
        self.reviews[-1].update(submitted_at=ago(hours), commit_id=sha, body=body)

    def say(self, login: str, hours: float, body: str = "Done, thanks!") -> None:
        user = {"login": login, "type": "User"}
        self.thread.append({"id": 9, "user": user, "body": body, "created_at": ago(hours)})

    def turn(self, *same: str, **options: Any) -> tuple[str, list[str]]:
        return follow.whose_turn(ctx_for(self), self.pr, list(same), **options)


def test_a_new_pull_request_waits_for_a_reviewer() -> None:
    gh = TurnHub()
    assert gh.turn() == ("reviewer", [])
    gh.given("passerby", "CHANGES_REQUESTED")
    gh.given("ana", "COMMENTED")
    assert gh.turn() == ("reviewer", [])  # only maintainers' and reviewers' reviews count
    gh = TurnHub()
    gh.pr["user"]["login"] = "mentor"  # a reviewer's own pull request
    gh.given("mentor", "COMMENTED")
    assert gh.turn() == ("reviewer", [])


@pytest.mark.parametrize("state", ["CHANGES_REQUESTED", "COMMENTED"])
def test_after_a_review_the_author_is_next_until_they_push(state: str) -> None:
    gh = TurnHub()
    gh.given("mentor", state)
    assert gh.turn() == ("author", [])
    gh = TurnHub("m3")
    gh.given("mentor", state)
    assert gh.turn("c2") == ("author", [])  # an update from main isn't an answer
    assert gh.turn() == ("reviewer", ["mentor"])  # but new code is, solved conflicts too
    gh.given("maint", state, sha="m3")  # someone else has looked at the new code already
    assert gh.turn() == ("author", [])


def test_an_approval_of_earlier_code_is_asked_for_again() -> None:
    gh = TurnHub("c3")
    gh.given("mentor", "APPROVED")
    gh.given("other", "DISMISSED")
    assert gh.turn() == ("reviewer", ["mentor"])
    assert gh.turn("c2") == ("reviewer", [])


def test_an_answer_without_a_push_leaves_it_open() -> None:
    gh = TurnHub()
    gh.given("maint", "CHANGES_REQUESTED", hours=5)
    gh.say("ana", 6)  # before the review
    gh.say("ana", 4, "/retest")
    gh.say(BOT, 3)
    assert gh.turn() == ("author", [])
    gh.say("ana", 2, "Do you mean the first loop?")
    gh.say(BOT, 1.5)
    assert gh.turn() == ("", [])
    gh.say("passerby", 1.2, "I need this too!")
    assert gh.turn() == ("", [])  # still
    gh.say("maint", 1, "Yes, that one.")
    assert gh.turn() == ("author", [])
    gh.given("ana", "COMMENTED", hours=0.5)  # a reply on a line of the change
    assert gh.turn() == ("", [])


def test_a_satisfied_reviewer_waits_for_nothing() -> None:
    gh = TurnHub()
    gh.given("mentor", "COMMENTED")
    review.lgtm(ctx_for(gh), PR_THREAD, "mentor", "")
    assert gh.turn() == ("reviewer", [])  # the second one
    gh.given("other", "COMMENTED")
    gh.given("other", "APPROVED")
    assert gh.turn() == ("reviewer", [])
    review.lgtm(ctx_for(gh), PR_THREAD, "other", "")
    assert gh.turn() == ("", [])


def test_what_the_author_has_to_fix_comes_first() -> None:
    gh = TurnHub()
    assert gh.turn(broken=True) == ("author", [])
    gh.pr["mergeable"] = False
    assert gh.turn() == ("author", [])
    gh.pr.update(mergeable=True, labels=[{"name": "needs-info"}])
    assert gh.turn() == ("author", [])
    gh.pr["labels"] = []
    failed = {"status": "completed", "conclusion": "failure"}
    gh.runs = [{"id": 1, "name": "pull request", **failed}]
    assert gh.turn() == ("reviewer", [])  # it crashed: there's nothing to fix
    said = {"id": 1, "user": {"login": BOT}, "body": f"{follow.PR_MARKER}\n{follow.SORT_OUT}"}
    gh.thread.append(said)
    assert gh.turn() == ("author", [])
    assert gh.turn(broken=False) == ("reviewer", [])  # the run that is about to pass
    gh.runs = [{"id": 2, "name": "pull request", "status": "completed", "conclusion": "success"}]
    assert gh.turn() == ("reviewer", [])
    gh.runs = [{"id": 1, "name": "pull request", **failed}]
    said["body"] = f"{follow.PR_MARKER}\nAll in order."
    assert gh.turn() == ("reviewer", [])
    gh.runs = [{"id": 1, "name": "Vulnerable dependencies", **failed}]
    assert gh.turn() == ("reviewer", [])  # nobody told the author, and it may not be theirs
    for conclusion, turn in (
        ("failure", "author"),
        ("cancelled", "reviewer"),
        ("timed_out", "reviewer"),
    ):
        gh.on("GET", RUNS, {"workflow_runs": [{**held("CI", 5), "conclusion": conclusion}]})
        assert gh.turn() == (turn, [])
    again = {**held("CI", 6), "conclusion": "success"}
    gh.on("GET", RUNS, {"workflow_runs": [again, {**held("CI", 5), **failed}]})
    assert gh.turn() == ("reviewer", [])
    gh.on("GET", RUNS, {"workflow_runs": [{**held("Dependencies", 5), **failed}]})
    assert gh.turn() == ("reviewer", [])
    gh.pr["draft"] = True
    assert gh.turn(broken=True) == ("", [])


def test_the_label_follows_the_turn_and_reviewers_are_asked_again() -> None:
    gh = TurnHub("c3")
    gh.given("mentor", "CHANGES_REQUESTED")
    gh.pr["labels"] = [{"name": "waiting-for-author"}, {"name": "size/S"}]
    follow.follow(ctx_for(gh), gh.pr, [])  # any look that puts the label on asks
    assert gh.sent("POST", LABELS) == [{"labels": ["needs-review"]}]
    assert [c[1] for c in gh.calls if c[0] == "DELETE"] == [f"{LABELS}/waiting-for-author"]
    assert gh.sent("POST", ASKED) == [{"reviewers": ["mentor"]}]
    gh.pr["labels"] = [{"name": "needs-review"}]
    follow.follow(ctx_for(gh), gh.pr, [], ask=True)  # and so does the check of a push
    assert len(gh.sent("POST", ASKED)) == 2

    gh.calls.clear()  # nothing to do the next time
    gh.pr["requested_reviewers"] = [{"login": "mentor"}]
    follow.follow(ctx_for(gh), gh.pr, [], ask=True)
    assert {c[0] for c in gh.calls} == {"GET"}
    gh.pr["requested_reviewers"] = []
    follow.follow(ctx_for(gh), gh.pr, [])
    assert {c[0] for c in gh.calls} == {"GET"}  # someone who left the request stays off it


def test_labels_wait_until_github_knows_about_conflicts() -> None:
    gh = TurnHub("c3")
    gh.given("mentor", "CHANGES_REQUESTED")
    pushed = {**gh.pr, "mergeable": None, "labels": [{"name": "waiting-for-author"}]}
    gh.pr.update(mergeable=None, labels=pushed["labels"])
    follow.follow(ctx_for(gh), pushed, [], ask=True)
    assert {c[0] for c in gh.calls} == {"GET"}
    gh.pr["mergeable"] = False  # a moment later
    follow.follow(ctx_for(gh), pushed, [], ask=True)
    assert {c[0] for c in gh.calls} == {"GET"}  # still the author's turn, and nobody is asked
    gh.pr.update(mergeable=True, state="closed")
    follow.follow(ctx_for(gh), pushed, [], ask=True)
    assert {c[0] for c in gh.calls} == {"GET"}
    gh.pr["state"] = "open"
    follow.follow(ctx_for(gh), pushed, [], ask=True)
    assert gh.sent("POST", LABELS) == [{"labels": ["needs-review"]}]

    gh.pr.update(mergeable=None, labels=[{"name": "needs-review"}])
    gh.calls.clear()
    follow.follow(ctx_for(gh), gh.pr, [])
    assert {c[0] for c in gh.calls} == {"GET"}
    follow.follow(ctx_for(gh), gh.pr, [], ask=True)  # nobody was asked, so a later look does
    assert [c[1] for c in gh.calls if c[0] == "DELETE"] == [f"{LABELS}/needs-review"]
    gh.pr.update(mergeable=True, labels=[])
    follow.follow(ctx_for(gh), gh.pr, [])
    assert gh.sent("POST", ASKED) == [{"reviewers": ["mentor"]}]


@pytest.mark.parametrize("who", [{"login": "maint", "type": "User"}, {"login": BOT, "type": "Bot"}])
def test_maintainers_and_bots_are_not_followed(who: dict[str, Any]) -> None:
    gh = TurnHub()
    gh.pr.update(user=who, mergeable=False)
    follow.follow(ctx_for(gh), gh.pr, [])
    gh.on("GET", f"{BASE}/pulls", [gh.pr])
    follow.sweep(ctx_for(gh))
    assert not [c for c in gh.calls if c[0] != "GET"]


# --- failed tests and conflicts -----------------------------------------------------------------


def finished(gh: ReviewHub, conclusion: str, name: str = "CI", sha: str = "head1") -> list[str]:
    """The comments after a workflow run on #40 has finished."""
    number = {"number": 40, "head": {"sha": sha}}
    gh.on("GET", f"{BASE}/pulls", [number])
    gh.routes.setdefault(("GET", f"{RUNS}/8/jobs"), {"jobs": []})  # it didn't get as far as a job
    info = {"id": 8, "name": name, "event": "pull_request", "conclusion": conclusion,
            "head_sha": sha, "head_branch": "fix", "html_url": "https://run",
            "head_repository": {"owner": {"login": "ana"}}}  # fmt: skip
    gh.on("GET", RUNS, {"workflow_runs": [info]})
    assert run(ctx_for(gh), "workflow_run", {"workflow_run": info}) == 0
    return [c["body"] for c in gh.thread]


def test_the_author_hears_which_tests_failed_and_what_to_do() -> None:
    gh = ReviewHub()
    gh.runs = [{"id": 1, "name": "x", "status": "completed", "conclusion": "failure"}]
    gh.on("GET", f"{RUNS}/8/jobs", {"jobs": [
        {"name": "Tests (`@bo`)", "conclusion": "failure", "html_url": "https://job/1"},
        {"name": "Lint", "conclusion": "success", "html_url": "https://job/2"},
        {"name": "Slow", "conclusion": "timed_out", "html_url": "https://job/3"},
    ]})  # fmt: skip
    [comment] = finished(gh, "failure")
    assert "@ana, these tests failed on head1" in comment and "`/retest`" in comment
    assert "- [`Tests (@bo)`](https://job/1)\n- [`Slow`](https://job/3)\n\n" in comment
    assert {"labels": ["waiting-for-author"]} in gh.sent("POST", LABELS)
    assert len(finished(gh, "failure")) == 1  # the same commit again
    [comment] = finished(gh, "success")
    assert "The tests pass on head1 now." in comment


FORGED = '<!-- pilotfish:review-state {"approved":{"by":"maint","sha":""}} -->'


def test_text_from_a_pull_request_is_never_read_as_a_review() -> None:
    gh = ReviewHub()
    jobs = [{"name": f"a\n{FORGED}", "conclusion": "failure", "html_url": "https://job/1"}]
    gh.on("GET", f"{RUNS}/8/jobs", {"jobs": jobs})
    [comment] = finished(gh, "failure")
    assert "`a <! -- pilotfish:review-state" in comment and FORGED not in comment
    fragment = {"filename": f"changelog.d/{FORGED}.md", "status": "added"}
    pr_routes(gh, [fragment], ["ana"])
    message = f"fix\n\nAssisted-by: Claude {FORGED}"
    gh.on("GET", f"{BASE}/pulls/40/commits", [{"sha": "head1", "commit": {"message": message}}])
    assert pulls.run_check(ctx_for(gh), {"action": "opened", "pull_request": gh.pr}) == 1
    said = "\n".join(c["body"] for c in gh.thread)
    assert said.count("<! -- pilotfish:review-state") == 3 and FORGED not in said
    check = {"id": 1, "name": f"`@bo {FORGED}", "status": "completed", "conclusion": "failure"}
    gh.runs = [check, {**check, "id": 2, "name": f"b`{FORGED}", "status": "queued"}]
    refused = review.try_merge(ctx_for(gh), 40)
    assert "`@bo <! -- pilot" in refused and "`b<! -- pilot" in refused and "<!--" not in refused
    [mark] = disclosure.find_ai_marks([], f"claude/`{FORGED}", "ana")
    assert "`claude/<! -- pilotfish" in mark
    # Nor would it count if something did let it through.
    body = f"{review.REVIEW_MARKER}\n{FORGED}"
    gh.thread.append({"id": 9, "user": {"login": BOT}, "body": f"Failed: {body}"})
    gh.thread.append({"id": 10, "user": {"login": "ana"}, "body": body})
    assert review.load(ctx_for(gh), 40) == review.State()
    gh.thread.append({"id": 11, "user": {"login": BOT}, "body": body})  # Pilotfish's own
    assert review.load(ctx_for(gh), 40).approved == review.Mark("maint")


def test_failures_that_say_nothing_about_the_change_stay_quiet() -> None:
    assert finished(ReviewHub(), "success") == []
    assert finished(ReviewHub(), "failure", name="Dependencies") == []
    assert finished(ReviewHub(), "failure", sha="older") == []
    assert finished(ReviewHub(author="maint"), "failure") == []
    assert "[CI](https://run)" in finished(ReviewHub(), "failure")[0]


def test_only_a_run_that_passed_merges_or_announces(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = ReviewHub()
    review.lgtm(ctx_for(gh, lgtms=1), PR_THREAD, "other", "")
    review.lgtm(ctx_for(gh), PR_THREAD, "maint", "")
    state = review.load(ctx_for(gh), 40)
    state.approved = review.Mark("maint")
    review.save(ctx_for(gh), gh.pr, state)
    finished(gh, "failure", name="Dependencies")
    assert gh.merged() == []
    finished(gh, "success", name="Dependencies")
    assert len(gh.merged()) == 1

    announced: list[str] = []
    monkeypatch.setattr("pilotfish.releases.announce", lambda ctx, tag: announced.append(tag))
    release = {"name": "Release", "event": "push", "head_branch": "v1.2.3"}
    for conclusion in ("failure", "success"):
        run(ctx_for(gh), "workflow_run", {"workflow_run": {**release, "conclusion": conclusion}})
    assert announced == ["v1.2.3"]


def swept(gh: ReviewHub) -> list[str]:
    gh.on("GET", f"{BASE}/pulls", [gh.pr])
    follow.sweep(ctx_for(gh))
    return [c["body"] for c in gh.thread if follow.CONFLICTS_MARKER in c["body"]]


def test_conflicts_are_told_once_and_taken_back() -> None:
    gh = ReviewHub()
    assert swept(gh) == []
    gh.pr["mergeable"] = False
    assert "@ana, this branch has conflicts with `main` now" in swept(gh)[0]
    assert len(swept(gh)) == 1
    gh.pr["mergeable"] = None  # GitHub doesn't know yet
    assert "has conflicts" in swept(gh)[0]
    gh.pr["mergeable"] = True
    assert "are fixed, thanks" in swept(gh)[0]
    gh.pr["mergeable"] = False
    assert [("has conflicts" in body) for body in swept(gh)] == [False, True]
    gh = ReviewHub()
    gh.pr.update(mergeable=False, draft=True)
    assert swept(gh) == []


def test_the_hourly_look_merges_what_an_approving_review_released() -> None:
    gh = ReviewHub()
    gh.review("other", "CHANGES_REQUESTED")
    ctx = ctx_for(gh, lgtms=1)
    review.merge(ctx, PR_THREAD, "maint", "")
    assert gh.merged() == []
    gh.review("other", "APPROVED")  # no event reaches Pilotfish
    gh.on("GET", f"{BASE}/pulls", [{"number": 39, "user": {"login": "ana"}}, gh.pr])  # 39: 404
    follow.sweep(ctx)
    assert len(gh.merged()) == 1


def test_a_lost_connection_only_stops_what_it_belongs_to(monkeypatch: pytest.MonkeyPatch) -> None:
    def lost(*args: Any, **options: Any) -> Any:
        raise TimeoutError("timed out")

    gh = ReviewHub()
    gh.on("GET", f"{BASE}/pulls", [{**gh.pr, "number": 39}, gh.pr])
    gh.on("GET", f"{BASE}/pulls/39", lost)
    gh.pr["mergeable"] = False
    assert follow.sweep(ctx_for(gh)) == ["looked at #40"]
    ctx = ctx_for(gh)
    ctx.config.pulls.first_merge_text = "Thanks!"
    monkeypatch.setattr(gh, "paginate", lost)
    assert follow.sweep(ctx) == follow.thank(ctx) == []

    ran: list[str] = []
    for name in ("check_claims", "close_needs_info", "update_dashboard"):
        monkeypatch.setattr(daily, name, lambda ctx, name=name: [ran.append(name) or ""])
    monkeypatch.setattr(daily, "remind_authors", lost)
    with pytest.raises(TimeoutError):
        daily.run(ctx)
    assert ran == ["check_claims", "close_needs_info", "update_dashboard"]


def test_a_refused_merge_is_told_once() -> None:
    gh = ReviewHub()
    gh.on("PUT", f"{BASE}/pulls/40/merge", GitHubError(405, "Not today"))
    ctx = ctx_for(gh, lgtms=1)
    review.lgtm(ctx, PR_THREAD, "other", "")
    review.approve(ctx, PR_THREAD, "maint", "")
    for _ in range(3):
        review.merge_ready(ctx, [40])
    assert len([c for c in gh.thread if "Not today" in c["body"]]) == 1


# --- after the merge, and reminders -------------------------------------------------------------


def thanked(said: list[dict[str, Any]], earlier: int = 0, **extra: Any) -> list[Any]:
    gh = FakeGitHub()
    merged = {"state": "closed", "merged_at": ago(2), **extra}
    gh.on("GET", f"{BASE}/pulls", [pull(**merged)])
    gh.on("GET", COMMENTS, said)
    gh.on("GET", "/search/issues", search({f"author:ana merged:<{ago(2)}": earlier}))
    roles(gh, maint="admin")
    ctx = ctx_for(gh)
    ctx.config.pulls.first_merge_text = "Thank you {author}!"
    follow.thank(ctx)
    return [body["body"] for body in gh.sent("POST", COMMENTS)]


def test_a_first_merged_pull_request_is_thanked_once() -> None:
    before = {"user": {"login": "maint"}, "body": "Nice", "created_at": ago(3)}
    [text] = thanked([before])
    assert text.endswith("Thank you @ana!")
    assert not thanked([{"user": {"login": BOT}, "body": text, "created_at": ago(1)}])
    assert not thanked([{**before, "created_at": ago(1)}])  # a maintainer has done it
    assert not thanked([], earlier=1)
    assert not thanked([], merged_at=None)
    assert not thanked([], merged_at=ago(30))
    assert not thanked([], user={"login": "maint", "type": "User"})


def test_thanks_never_stop_the_release_pull_request(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGitHub()
    gh.on("GET", f"{BASE}/pulls", [pull(state="closed", merged_at=ago(1))])
    gh.on("GET", "/search/issues", GitHubError(422, "no such user"))
    ctx = ctx_for(gh)
    assert follow.thank(ctx) == []  # no text, no thanks
    ctx.config.pulls.first_merge_text = "Thanks!"
    synced: list[str] = []
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    monkeypatch.setattr("pilotfish.releases.sync_release_pr", lambda c, b: (synced.append(b), ""))
    assert run(ctx, "push", {}) == 0
    assert synced == ["main"]


def reminded(label_days: float, said: Any = (), pushed: float = 30, **extra: Any) -> list[str]:
    gh = FakeGitHub()
    pr = pull(**{"state": "open", "labels": [{"name": "waiting-for-author"}], **extra})
    gh.on("GET", f"{BASE}/pulls", [pr])
    gh.on("GET", COMMENTS, list(said))
    gh.on("GET", PUSHES, [{"after": pr["head"]["sha"], "timestamp": ago(pushed * 24)}])
    roles(gh, maint="admin")
    when = ago(label_days * 24)
    labelled = {"event": "labeled", "label": {"name": "waiting-for-author"}, "created_at": when}
    gh.on("GET", f"{BASE}/issues/40/timeline", [labelled])
    daily.remind_authors(ctx_for(gh))
    return [body["body"] for body in gh.sent("POST", COMMENTS)]


def test_quiet_authors_are_reminded_once_when_it_is_their_turn() -> None:
    [text] = reminded(8)
    assert "@ana, how is this going?" in text and "quiet for 8 days" in text
    bot = {"user": {"login": BOT}, "body": text}
    assert not reminded(6)
    assert not reminded(9, [{**bot, "created_at": ago(24)}])
    assert reminded(8, [{**bot, "created_at": ago(24 * 20)}])  # that was another time
    assert not reminded(8, [{"user": {"login": "ana"}, "created_at": ago(24 * 2)}])
    assert "for 9 days" in reminded(20, [{"user": {"login": "ana"}, "created_at": ago(24 * 9)}])[0]
    assert not reminded(8, pushed=2)  # busy with it, only not done yet
    assert "for 7 days" in reminded(20, pushed=7)[0]
    assert not reminded(8, labels=[{"name": "needs-review"}])
    assert not reminded(8, user={"login": "maint", "type": "User"})


def test_the_schedule_and_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []
    monkeypatch.setattr(follow, "sweep", lambda ctx: [ran.append("sweep") or ""])
    monkeypatch.setattr(daily, "run", lambda ctx: [ran.append("daily") or ""])
    for task in ("sweep", "daily"):
        monkeypatch.setenv("PILOTFISH_DISPATCH", task)
        run(ctx_for(FakeGitHub()), "schedule", {})
    assert ran == ["sweep", "daily"]
    config = load(ROOT / ".github" / "pilotfish.toml")
    assert "{author}" in config.pulls.first_merge_text and "\n" not in config.pulls.first_merge_text
    assert set(config.review.reviewers) <= set(config.review.ask)
    workflow = (ROOT / ".github" / "workflows" / "pilotfish.yml").read_text(encoding="utf-8")
    assert workflow.count("'41 * * * *'") == 1 and '- cron: "41 * * * *"' in workflow
