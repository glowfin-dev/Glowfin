"""Tests for the GitHub Actions in this repository: they run in repositories we don't control."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from glowfin.drift.changes import changes_since

ROOT = Path(__file__).parents[2]


@pytest.mark.parametrize("action", ["action.yml", "bot/action.yml"])
def test_python_never_imports_from_the_checked_out_repository(action: str) -> None:
    text = (ROOT / action).read_text(encoding="utf-8")
    calls = re.findall(r'(?:\"\$GLOWFIN_PYTHON\"|\bpython3?) -.*', text)
    assert calls
    assert [c for c in calls if not c.startswith('\"$GLOWFIN_PYTHON\" -P ')] == []


def test_action_auto_base_ref_handles_merge_commits_and_fallbacks() -> None:
    """Case 7: --changed-since auto picks the right base for a PR checkout."""
    text = (ROOT / "action.yml").read_text(encoding="utf-8")
    assert 'git -C "$INPUT_PATH" rev-parse --verify --quiet "HEAD^2"' in text
    assert 'since="$PR_BASE_SHA"' in text
    assert 'GITHUB_BASE_REF' in text
    assert 'origin/$GITHUB_BASE_REF' in text


@pytest.mark.parametrize(
    "args", [["-m", "glowfin.drift.github", "--help"], ["-c", "import json"], ["-"]]
)
def test_the_flag_keeps_the_repositorys_files_out(tmp_path: Path, args: list[str]) -> None:
    (tmp_path / "json.py").write_text("raise SystemExit('repository code ran')\n")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONSAFEPATH")}

    def run(*flags: str) -> str:
        command = [sys.executable, *flags, *args]
        done = subprocess.run(
            command, cwd=tmp_path, env=env, input="import json\n", capture_output=True, text=True
        )
        return done.stderr

    assert "repository code ran" in run()
    assert "repository code ran" not in run("-P")


# --- what a pull request is compared with (changed-since: auto) ---------------------------------


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def _commit(root: Path, name: str) -> str:
    (root / name).write_text("X = 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", name)
    return _git(root, "rev-parse", "HEAD")


def _since(root: Path, base: str, head: str, changed_since: str = "auto") -> str:
    """The ref that action.yml's own script picks."""
    text = (ROOT / "action.yml").read_text(encoding="utf-8")
    found = re.search(
        r'^ +since="\$CHANGED_SINCE"\n.*?(?=^ +if \[ -n "\$since")', text, re.M | re.S
    )
    assert found
    env = {
        **os.environ,
        "INPUT_PATH": str(root),
        "CHANGED_SINCE": changed_since,
        "PR_BASE_SHA": base,
        "PR_HEAD_SHA": head,
    }
    script = textwrap.dedent(found.group()) + 'echo "$since"\n'
    # The flags GitHub Actions runs "shell: bash" with.
    command = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script]
    return subprocess.run(
        command, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def pull_request(tmp_path: Path) -> tuple[Path, str, str]:
    """A repository, and the base and head commits in the event of a pull request. ``main`` has
    moved on since the event's base commit."""
    _git(tmp_path, "init", "-q", ".")
    _git(tmp_path, "checkout", "-q", "-b", "main")
    base = _commit(tmp_path, "one.py")
    _git(tmp_path, "checkout", "-q", "-b", "pr")
    head = _commit(tmp_path, "pr.py")
    _git(tmp_path, "checkout", "-q", "main")
    _commit(tmp_path, "main.py")
    return tmp_path, base, head


needs_bash = pytest.mark.skipif(sys.platform == "win32", reason="the action's script needs bash")


def _run_check_pr_step(
    root: Path, base: str, head: str, body: str
) -> tuple[subprocess.CompletedProcess[str], str]:
    bash = "bash"
    if sys.platform == "win32":
        bash = str(Path(os.environ["ProgramFiles"]) / "Git/bin/bash.exe")
        if not Path(bash).exists():
            pytest.skip("the action's script needs Git Bash")
    action = (ROOT / "action.yml").read_text(encoding="utf-8")
    step = action.split("    - name: Check pull request description\n")[1].split("    - name:")[0]
    assert "inputs.check-pr == 'true' && github.event_name == 'pull_request'" in step
    script = textwrap.dedent(step.split("      run: |\n")[1])
    event = root / "event.json"
    summary = root / "summary.md"
    if summary.exists():
        summary.unlink()
    event.write_text(json.dumps({"pull_request": {"body": body}}))
    env = {
        **os.environ,
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        "GLOWFIN_PYTHON": sys.executable,
        "REPO": str(root),
        "BASE_SHA": base,
        "HEAD_SHA": head,
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    proc = subprocess.run(
        [bash, "-eo", "pipefail", "-c", script],
        cwd=root,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    report = summary.read_text(encoding="utf-8") if summary.exists() else ""
    return proc, report


def test_pr_description_summary_uses_event_head(pull_request: tuple[Path, str, str]) -> None:
    root, base, head = pull_request
    _, report = _run_check_pr_step(root, base, head, "Adds tests. $(touch unexpected)")
    assert "No test file changed" in report
    assert "Unmentioned file: pr.py" in report
    assert "main.py" not in report
    assert not (root / "unexpected").exists()


def test_pr_description_synthetic_merge_uses_head_first_parent(
    pull_request: tuple[Path, str, str],
) -> None:
    root, base, head = pull_request
    _git(root, "checkout", "-q", "--detach", "main")
    _git(root, "merge", "-q", "--no-ff", "--no-edit", "pr")
    _, report = _run_check_pr_step(root, base, head, "Adds tests.")
    assert "No test file changed" in report
    assert "Unmentioned file: pr.py" in report
    assert "main.py" not in report


def test_pr_description_skips_shallow_checkout_with_notice(
    pull_request: tuple[Path, str, str], tmp_path: Path
) -> None:
    root, base, head = pull_request
    shallow = tmp_path / "shallow"
    _git(root, "clone", "-q", "--depth", "1", f"file://{root.as_posix()}", str(shallow))
    proc, report = _run_check_pr_step(shallow, base, head, "Adds tests.")
    assert "::notice::" in proc.stdout
    assert "fetch-depth 0" in proc.stdout
    assert report == ""


def test_pr_description_failure_emits_notice_and_continues(
    pull_request: tuple[Path, str, str], tmp_path: Path
) -> None:
    root, base, head = pull_request
    bash = "bash"
    if sys.platform == "win32":
        bash = str(Path(os.environ["ProgramFiles"]) / "Git/bin/bash.exe")
        if not Path(bash).exists():
            pytest.skip("the action's script needs Git Bash")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    stub = fake_bin / "glowfin"
    stub.write_text("#!/usr/bin/env bash\nexit 2\n", encoding="utf-8")
    stub.chmod(0o755)
    action = (ROOT / "action.yml").read_text(encoding="utf-8")
    step = action.split("    - name: Check pull request description\n")[1].split("    - name:")[0]
    script = textwrap.dedent(step.split("      run: |\n")[1])
    event = root / "event.json"
    summary = root / "summary.md"
    if summary.exists():
        summary.unlink()
    event.write_text(json.dumps({"pull_request": {"body": "Adds tests."}}))
    env = {
        **os.environ,
        "PATH": str(fake_bin)
        + os.pathsep
        + str(Path(sys.executable).parent)
        + os.pathsep
        + os.environ["PATH"],
        "GLOWFIN_PYTHON": sys.executable,
        "REPO": str(root),
        "BASE_SHA": base,
        "HEAD_SHA": head,
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    proc = subprocess.run(
        [bash, "-eo", "pipefail", "-c", script],
        cwd=root,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "::notice::PR description check failed (exit 2); continuing." in proc.stdout
    assert not summary.exists()


@needs_bash
def test_githubs_merge_commit_is_compared_with_the_main_it_merged_into(
    pull_request: tuple[Path, str, str],
) -> None:
    root, base, head = pull_request
    _git(root, "checkout", "-q", "--detach", "main")
    _git(root, "merge", "-q", "--no-ff", "--no-edit", "pr")
    assert changes_since(root, base).files == {"main.py", "pr.py"}  # blames it for main's work
    since = _since(root, base, head)
    assert since == "HEAD^1"
    assert changes_since(root, since).files == {"pr.py"}


@needs_bash
def test_other_checkouts_are_compared_with_the_events_base_commit(
    pull_request: tuple[Path, str, str],
) -> None:
    root, base, head = pull_request
    _git(root, "checkout", "-q", "pr")
    assert _since(root, base, head) == base
    # The pull request's branch, whose last commit is a merge too: its HEAD^1 is its own work.
    _git(root, "merge", "-q", "--no-edit", "main")
    assert _since(root, base, _git(root, "rev-parse", "HEAD")) == base


@needs_bash
def test_a_forks_own_main_is_not_taken_for_the_branch_to_compare_with(
    pull_request: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, base, head = pull_request
    monkeypatch.setenv("GITHUB_BASE_REF", "main")
    _git(root, "checkout", "-q", "pr")
    _git(root, "update-ref", "refs/remotes/origin/main", "main")
    assert _since(root, base, head) == "origin/main"
    # A clone of a fork whose own main is the pull request.
    _git(root, "update-ref", "refs/remotes/origin/main", head)
    assert _since(root, base, head) == base


@needs_bash
def test_only_auto_on_a_pull_request_picks_the_ref(pull_request: tuple[Path, str, str]) -> None:
    root, base, head = pull_request
    _git(root, "merge", "-q", "--no-ff", "--no-edit", "pr")
    assert _since(root, "", "") == ""  # a push: everything is checked
    assert _since(root, base, head, "previous-release") == "previous-release"
    assert _since(root, base, head, "") == ""
