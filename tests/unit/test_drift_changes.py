"""Tests for PR-scoped drift (``--changed-since``) and the LLM candidate filter."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from glowfin.cli import app
from glowfin.drift.changes import (
    PREVIOUS_RELEASE,
    Change,
    ChangedFile,
    ChangeError,
    changes_since,
    pr_changes,
)
from glowfin.drift.findings import DriftFinding
from glowfin.drift.runner import needs_llm
from glowfin.drift.statements import Statement


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(root), *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "src" / "x.py").write_text("def old_name():\n    return 1\n")
    (tmp_path / "src" / "y.py").write_text("Y = 1\n")
    (tmp_path / "docs" / "a.md").write_text("Call `old_name()`.\n")
    _git(tmp_path, "init", "-q", ".")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "tag", "base")
    (tmp_path / "src" / "x.py").write_text("def new_name():\n    return 1\n")
    (tmp_path / "docs" / "b.md").write_text("New page.\n")  # untracked
    return tmp_path


def _finding(**kwargs: object) -> DriftFinding:
    values: dict[str, object] = {
        "claim": "c",
        "doc_file": "docs/a.md",
        "doc_line": 1,
        "status": "stale",
        "score": 1.0,
    }
    values.update(kwargs)
    return DriftFinding(**values)  # type: ignore[arg-type]


def _head(root: Path) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def test_changes_include_edits_new_files_and_commits(repo: Path) -> None:
    change = changes_since(repo, "base")
    assert change.files == {"src/x.py", "docs/b.md"}
    assert change.commits == set()  # nothing committed yet
    _git(repo, "checkout", "-q", "-b", "topic")
    _git(repo, "commit", "-qam", "rename")
    assert changes_since(repo, "base").commits == {_head(repo)}
    _git(repo, "checkout", "-q", "--detach", "base")
    _git(repo, "merge", "-q", "--no-ff", "--no-edit", "topic")
    assert changes_since(repo, "base").commits == {_head(repo)}  # the first-parent history


def test_a_change_that_starts_a_history_of_its_own(repo: Path) -> None:
    _git(repo, "checkout", "-q", "--orphan", "import")
    _git(repo, "commit", "-qam", "a first commit, without a parent")
    first = _head(repo)
    _git(repo, "merge", "-q", "--no-edit", "--allow-unrelated-histories", "-s", "ours", "base")
    assert changes_since(repo, "base").commits == {first}  # the merge only brings in the base


def test_changes_include_files_with_spaces_in_their_name(repo: Path) -> None:
    (repo / "docs" / "new page.md").write_text("New.\n")  # untracked
    (repo / "src" / "my file.py").write_text("Z = 1\n")
    _git(repo, "add", "src")
    assert {"docs/new page.md", "src/my file.py"} <= changes_since(repo, "base").files


def test_pr_changes_only_reads_commits(repo: Path) -> None:
    _git(repo, "add", "src/x.py")
    assert pr_changes(repo, "base") == []

    _git(repo, "commit", "-qm", "rename function")
    (repo / "src" / "x.py").write_text("def new_name():\n    return 2\n")
    (repo / "src" / "y.py").write_text("Y = 2\n")
    _git(repo, "add", "src/y.py")
    assert pr_changes(repo, "base") == [
        ChangedFile("src/x.py", "src/x.py", ((range(1, 2), range(1, 2)),))
    ]
    assert changes_since(repo, "base").files == {"src/x.py", "src/y.py", "docs/b.md"}


def test_pr_changes_uses_common_ancestor_of_diverged_branches(repo: Path) -> None:
    _git(repo, "commit", "-qam", "branch change")
    _git(repo, "checkout", "-qb", "upstream", "base")
    _git(repo, "rm", "src/y.py")
    _git(repo, "commit", "-qm", "upstream change")
    _git(repo, "checkout", "-q", "-")
    assert pr_changes(repo, "upstream") == [
        ChangedFile("src/x.py", "src/x.py", ((range(1, 2), range(1, 2)),))
    ]


def test_pr_changes_tracks_both_paths_and_empty_sides(repo: Path) -> None:
    _git(repo, "mv", "src/y.py", "src/new name.py")
    _git(repo, "rm", "docs/a.md")
    (repo / "docs" / "b.md").write_text("First\nSecond\n")
    _git(repo, "add", "docs/b.md")
    _git(repo, "commit", "-qm", "move, delete and add")
    assert pr_changes(repo, "base") == [
        ChangedFile("docs/a.md", None, ((range(1, 2), range(0, 0)),)),
        ChangedFile(None, "docs/b.md", ((range(0, 0), range(1, 3)),)),
        ChangedFile("src/y.py", "src/new name.py", ()),
    ]


def test_pr_changes_pairs_hunks_in_edited_rename(repo: Path) -> None:
    source = repo / "src" / "x.py"
    source.write_text("one\ntwo\nthree\nfour\nfive\nsix\n")
    _git(repo, "commit", "-qam", "before move")
    _git(repo, "mv", "src/x.py", "src/z.py")
    (repo / "src" / "z.py").write_text("one\nadded\ntwo\nthree\nfive\nsix\n")
    _git(repo, "commit", "-qam", "move and edit")
    assert pr_changes(repo, "HEAD^") == [
        ChangedFile(
            "src/x.py",
            "src/z.py",
            ((range(1, 1), range(2, 3)), (range(4, 5), range(4, 4))),
        )
    ]


def test_pr_changes_rejects_unknown_base(repo: Path) -> None:
    with pytest.raises(ChangeError):
        pr_changes(repo, "no-such-ref")


def test_which_findings_the_change_caused(repo: Path) -> None:
    change = changes_since(repo, "base")
    assert change.caused(_finding(doc_file="docs/b.md"))
    assert change.caused(_finding(code_file="src/x.py", status="contradicted"))
    assert not change.caused(_finding(code_file="src/y.py", status="contradicted"))


def test_which_removed_names_the_change_caused() -> None:
    change = Change(files=frozenset({"src/x.py"}), commits=frozenset({"own"}))

    def caused(commit: str | None) -> bool:
        before = [["src/x.py", 1, "def old_name():"]]
        evidence = {"mention": "identifier", "commit": commit, "before": before}
        return change.caused(_finding(kind="reference", subject="old_name()", evidence=evidence))

    assert caused("own")
    assert caused(None)  # not committed yet
    assert not caused("earlier")  # before the change, which edits the file too


def test_a_link_is_judged_by_its_commit_or_target_and_a_glob_by_its_target() -> None:
    change = Change(files=frozenset({"src/x.py"}), commits=frozenset({"own"}))

    def caused(**evidence: str | None) -> bool:
        return change.caused(_finding(kind="reference", subject="x", evidence=evidence))

    assert caused(mention="link", target="docs/gone", commit="own")
    assert caused(mention="link", target="docs/gone", commit=None)  # not committed yet
    assert not caused(mention="link", target="docs/gone", commit="earlier")
    assert caused(mention="link", target="src/x.py", commit="earlier")
    assert not caused(mention="glob", target="lib/**")  # no commit is known for a glob
    assert caused(mention="glob", target="src/x.py")


def test_unknown_ref_is_a_clear_error(repo: Path) -> None:
    with pytest.raises(ChangeError):
        changes_since(repo, "no-such-ref")


def test_previous_release_is_the_tag_before_head(repo: Path) -> None:
    with pytest.raises(ChangeError, match="No earlier release tag"):
        changes_since(repo, PREVIOUS_RELEASE)  # only HEAD's own commit has a tag
    _git(repo, "commit", "-qam", "rename")
    _git(repo, "tag", "v1.0.0")
    # Released at HEAD: compared with the release before it (base), not with itself.
    change = changes_since(repo, PREVIOUS_RELEASE)
    assert "src/x.py" in change.files and change.commits == {_head(repo)}
    (repo / "src" / "y.py").write_text("Y = 2\n")
    _git(repo, "commit", "-qam", "after the release")
    # Not tagged yet: compared with the last release.
    assert changes_since(repo, PREVIOUS_RELEASE).files == {"src/y.py", "docs/b.md"}


# --- the whole check, on small repositories ---------------------------------------------------


def _commit(root: Path, message: str, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)


def _reported(root: Path, since: str | None) -> list[str]:
    """What ``glowfin drift --ci`` says the docs name that is gone (and its exit code agrees)."""
    args = ["drift", str(root), "--no-llm", "--ci", "--fail-on", "medium", "--format", "json"]
    result = CliRunner().invoke(app, args + (["--changed-since", since] if since else []))
    subjects = [f["subject"] for f in json.loads(result.stdout)["findings"]]
    assert result.exit_code == (1 if subjects else 0), result.output
    return subjects


SETTINGS = {"settings.py": "def load_settings(path):\n    return path\n"}
RENAMED = {"settings.py": "def read_settings(path):\n    return path\n"}
JOBS = {"pyproject.toml": '[project]\nname = "jobs"\n[project.scripts]\njobs = "jobs.cli:app"\n'}
CLI = 'import typer\n\napp = typer.Typer()\n\n\n@app.command("{0}")\ndef {0}() -> None:\n    pass\n'
GO = 'package main\n\nimport "flag"\n\nvar skip = flag.Bool("{}", false, "")\n'


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """An empty repository on the branch ``main``."""
    root = tmp_path / "project"
    root.mkdir()
    _git(root, "init", "-q", ".")
    _git(root, "checkout", "-q", "-b", "main")
    return root


@pytest.mark.parametrize(
    ("doc", "subject", "before", "after"),
    [
        ("Call `load_settings()` first.", "load_settings()", SETTINGS, RENAMED),
        ("Call `settings.load_settings()` first.", "settings.load_settings()", SETTINGS, RENAMED),
        (
            "```bash\njobs serve\n```",
            "jobs serve",
            JOBS | {"jobs/cli.py": CLI.format("serve")},
            {"jobs/cli.py": CLI.format("launch")},
        ),
        (
            "```bash\nmake fmtall\n```",
            "make fmtall",
            {"Makefile": "fmtall:\n\tgofmt -w .\n"},
            {"Makefile": "format:\n\tgofmt -w .\n"},
        ),
        (
            "```bash\nnpm run bundleall\n```",
            "npm run bundleall",
            {"package.json": '{"scripts": {"bundleall": "vite build"}}\n'},
            {"package.json": '{"scripts": {"package": "vite build"}}\n'},
        ),
        (
            "Run `jobs --skip-tests` to go faster.",
            "--skip-tests",
            {"cmd/jobs/main.go": GO.format("skip-tests")},
            {"cmd/jobs/main.go": GO.format("no-checks")},
        ),
    ],
    ids=["function", "qualified", "command", "make", "npm", "go-flag"],
)
def test_a_pull_request_that_removes_a_documented_name_is_reported(
    project: Path, doc: str, subject: str, before: dict[str, str], after: dict[str, str]
) -> None:
    _commit(project, "one", {"README.md": f"# Project\n\n{doc}\n", **before})
    _commit(project, "two", after)
    assert _reported(project, None) == [subject]
    assert _reported(project, "HEAD^") == [subject]


def test_a_name_removed_before_the_pull_request_is_not_reported(project: Path) -> None:
    _commit(project, "one", {"README.md": "Call `load_settings()` first.\n", **SETTINGS})
    _commit(project, "two", RENAMED)
    _commit(project, "three", {"settings.py": RENAMED["settings.py"] + "\n\nTIMEOUT = 30\n"})
    assert _reported(project, None) == ["load_settings()"]
    assert _reported(project, "HEAD^") == []


@pytest.fixture
def branches(project: Path) -> Path:
    """``main`` and ``pr``, which start from a commit with a function and a file the docs name."""
    doc = "Call `load_settings()` first. See `tools/old_script.py`.\n"
    old = {"tools/old_script.py": "print(1)\n", "tools/other.py": "print(2)\n"}
    _commit(project, "one", {"README.md": doc, **SETTINGS, **old})
    _git(project, "branch", "pr")
    return project


def _remove_both(root: Path) -> None:
    (root / "tools" / "old_script.py").unlink()
    _commit(root, "rename the function, delete the script", RENAMED)


def test_what_main_removed_is_not_blamed_on_a_pull_request_that_merged_main(
    branches: Path,
) -> None:
    _remove_both(branches)
    _git(branches, "checkout", "-q", "pr")
    _commit(branches, "the pull request's own work", {"other.py": "X = 1\n"})
    _git(branches, "merge", "-q", "--no-edit", "main")
    # Seen from the branch, the merge commit removed both.
    assert sorted(_reported(branches, None)) == ["load_settings()", "tools/old_script.py"]
    assert _reported(branches, "main") == []


def test_what_main_removed_is_not_blamed_on_a_pull_request_that_edits_the_same_file(
    project: Path,
) -> None:
    rest = "".join(f"X{i} = {i}\n" for i in range(20))  # keeps the two edits from conflicting
    old, new = SETTINGS["settings.py"] + rest, RENAMED["settings.py"] + rest
    _commit(project, "one", {"README.md": "Call `load_settings()` first.\n", "settings.py": old})
    _git(project, "checkout", "-q", "-b", "pr")
    _commit(project, "the pull request's own work", {"settings.py": old + "TIMEOUT = 30\n"})
    _git(project, "checkout", "-q", "main")
    _commit(project, "rename the function", {"settings.py": new})
    _git(project, "checkout", "-q", "pr")
    _git(project, "merge", "-q", "--no-edit", "main")
    assert _reported(project, None) == ["load_settings()"]
    assert _reported(project, "main") == []


def test_a_name_edited_and_then_removed_by_a_merge_is_reported(branches: Path) -> None:
    """Between releases, ``main`` changes a function, then merges a branch that renames it."""
    _git(branches, "tag", "v1.0.0")
    _commit(branches, "edit", {"settings.py": "def load_settings(path, env):\n    return path\n"})
    _git(branches, "checkout", "-q", "-b", "topic")
    _commit(branches, "rename", RENAMED)
    _git(branches, "checkout", "-q", "main")
    _git(branches, "merge", "-q", "--no-ff", "--no-edit", "topic")
    assert _reported(branches, "v1.0.0") == ["load_settings()"]


def test_what_a_pull_request_removed_is_reported_from_its_merge_commit(branches: Path) -> None:
    """GitHub Actions checks out a pull request as a merge commit into ``main``."""
    _commit(branches, "main moves on", {"other.py": "X = 1\n"})
    _git(branches, "checkout", "-q", "pr")
    _remove_both(branches)
    _git(branches, "checkout", "-q", "--detach", "main")
    _git(branches, "merge", "-q", "--no-ff", "--no-edit", "pr")
    assert sorted(_reported(branches, "main")) == ["load_settings()", "tools/old_script.py"]


def test_a_name_removed_while_resolving_a_conflict_is_reported_from_the_merge_commit(
    branches: Path,
) -> None:
    """The pull request merges ``main``, both edited the function, and the resolution renames it."""
    _commit(branches, "main", {"settings.py": "def load_settings(path, debug):\n    return path\n"})
    _git(branches, "checkout", "-q", "pr")
    _commit(branches, "pr", {"settings.py": "def load_settings(path, env):\n    return path\n"})
    with pytest.raises(subprocess.CalledProcessError):  # a conflict
        _git(branches, "merge", "-q", "--no-edit", "main")
    _commit(branches, "merge main, renaming the function", RENAMED)
    _git(branches, "checkout", "-q", "--detach", "main")
    _git(branches, "merge", "-q", "--no-ff", "--no-edit", "pr")
    assert _reported(branches, "main") == ["load_settings()"]


@pytest.fixture
def linked(project: Path) -> Path:
    """``main`` and ``pr``, whose docs link to a page without its extension, and to a folder."""
    files = {
        "docs/nav.yml": "- index\n- guides/setup\n",
        "docs/index.md": "Read [setup](guides/setup) first.\n",
        "docs/guides/setup.md": "# Setup\n",
        "README.md": "The scripts are in [tools](tools/).\n",
        "tools/build.py": "print(1)\n",
    }
    _commit(project, "one", files)
    _git(project, "branch", "pr")
    return project


def _delete_linked(root: Path) -> None:
    _git(root, "rm", "-q", "docs/guides/setup.md", "tools/build.py")
    _commit(root, "delete the page and the folder", {"docs/nav.yml": "- index\n"})


def test_links_to_a_page_and_a_folder_the_pull_request_deleted_are_reported(linked: Path) -> None:
    _git(linked, "checkout", "-q", "pr")
    _delete_linked(linked)
    assert sorted(_reported(linked, "main")) == ["guides/setup", "tools/"]


def test_links_that_main_broke_are_not_blamed_on_a_pull_request_that_merged_main(
    linked: Path,
) -> None:
    _delete_linked(linked)
    _git(linked, "checkout", "-q", "pr")
    _commit(linked, "the pull request's own work", {"other.py": "X = 1\n"})
    _git(linked, "merge", "-q", "--no-edit", "main")
    assert sorted(_reported(linked, None)) == ["guides/setup", "tools/"]
    assert _reported(linked, "main") == []


def test_a_name_whose_file_was_moved_and_then_deleted_is_reported(branches: Path) -> None:
    _git(branches, "checkout", "-q", "pr")
    _git(branches, "mv", "settings.py", "config.py")
    _git(branches, "commit", "-qm", "move the file")
    _git(branches, "rm", "-q", "config.py")
    _git(branches, "commit", "-qm", "delete it")
    assert _reported(branches, "main") == ["load_settings()"]


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        (Statement("README.md", 1, "Requests time out after 30 seconds."), True),
        (
            Statement("README.md", 1, "The `run()` function retries failed calls.", "", ("run()",)),
            True,
        ),
        (Statement("README.md", 1, 'The prefix is "app" in every case.'), True),
        (Statement("README.md", 1, "It is a friendly tool for everyone."), False),
        (Statement("README.md", 1, "Version 2."), False),
        (Statement("CONTRIBUTING.md", 1, "Reviews take 3 days on average."), False),
        (Statement("docs/coding_guidelines.md", 1, "The timeout is 30 seconds."), False),
        (
            Statement("site/community/contribution_guidelines/api.md", 1, "Timeouts are 30 s."),
            False,
        ),
        (Statement("docs/communityguide.md", 1, "The timeout is 30 seconds."), True),
        (Statement("README.md", 1, "tool serve --port 8000", block="bash"), False),
        (Statement("README.md", 1, "tool serve  # listens on port 8000", block="bash"), True),
        (Statement("README.md", 1, "[Docs](docs/index.md) · [API v2](docs/api.md)"), False),
        (Statement("README.md", 1, "See [the docs](docs/a.md): the timeout is 30 s."), True),
        (Statement("docs/a.md", 1, "## Contradicted claims (3)", block="markdown"), False),
    ],
)
def test_which_statements_go_to_the_llm(statement: Statement, expected: bool) -> None:
    assert needs_llm(statement) is expected


def test_case3_earlier_empty_message_removal_not_blamed(project: Path) -> None:
    _commit(project, "one", {"README.md": "Call `load_settings()` first.\n", **SETTINGS})
    (project / "settings.py").write_text("")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "--allow-empty-message", "-m", "")
    _git(project, "tag", "pr_base")
    _commit(project, "unrelated", {"other.py": "X = 1\n"})
    assert _reported(project, "pr_base") == []


def test_case6_squashed_pr_then_dependent_branch_not_blamed(project: Path) -> None:
    _commit(project, "one", {"README.md": "Call `load_settings()` first.\n", **SETTINGS})
    _git(project, "checkout", "-q", "-b", "pr1")
    _commit(project, "remove in pr1", {"settings.py": ""})
    _git(project, "checkout", "-q", "main")
    _git(project, "merge", "--squash", "pr1")
    _git(project, "commit", "-qm", "squash remove")
    _git(project, "checkout", "-q", "-b", "pr2", "pr1")
    _commit(project, "pr2 work", {"other.py": "X = 1\n"})
    assert _reported(project, "main") == []


def _commit_all(root: Path, message: str = "commit") -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)


def test_case1_removed_once_reverted_then_removed_again_reported(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_text("def load_settings():\n    pass\n")
    _git(tmp_path, "init", "-q", ".")
    _git(tmp_path, "branch", "-M", "main")
    _commit_all(tmp_path, "base")
    (tmp_path / "src" / "x.py").write_text("")
    _commit_all(tmp_path, "remove once")
    (tmp_path / "src" / "x.py").write_text("def load_settings():\n    pass\n")
    _commit_all(tmp_path, "revert removal")
    _git(tmp_path, "tag", "pr_base")
    (tmp_path / "src" / "x.py").write_text("")
    _commit_all(tmp_path, "pr removes again")
    change = changes_since(tmp_path, "pr_base")
    assert change.caused(_finding(kind="reference", subject="load_settings"))


def test_case2_pr_deletes_last_copy_in_vendor_reported(tmp_path: Path) -> None:
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor" / "lib.py").write_text("def load_settings():\n    pass\n")
    _git(tmp_path, "init", "-q", ".")
    _git(tmp_path, "branch", "-M", "main")
    _commit_all(tmp_path, "base")
    _git(tmp_path, "tag", "pr_base")
    (tmp_path / "vendor" / "lib.py").write_text("")
    _commit_all(tmp_path, "remove vendor copy")
    change = changes_since(tmp_path, "pr_base")
    assert change.caused(_finding(kind="reference", subject="load_settings"))


def test_case4_pr_removes_definition_main_removes_use_then_merge_reported(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_text("def load_settings():\n    pass\n")
    (tmp_path / "src" / "use.py").write_text("load_settings()\n")
    _git(tmp_path, "init", "-q", ".")
    _git(tmp_path, "branch", "-M", "main")
    _commit_all(tmp_path, "base")
    _git(tmp_path, "checkout", "-q", "-b", "feature")
    (tmp_path / "src" / "x.py").write_text("")
    _commit_all(tmp_path, "remove def")
    _git(tmp_path, "checkout", "-q", "main")
    (tmp_path / "src" / "use.py").write_text("")
    _commit_all(tmp_path, "remove use")
    _git(tmp_path, "tag", "pr_base")
    _git(tmp_path, "checkout", "-q", "feature")
    _git(tmp_path, "merge", "--no-edit", "main")
    change = changes_since(tmp_path, "pr_base")
    assert change.caused(_finding(kind="reference", subject="load_settings"))


def test_point1_is_drift_report_shared_from_history() -> None:
    from glowfin.drift import changes, history

    assert changes._is_drift_report is history._is_drift_report

    import json

    payload = json.dumps(
        {"findings": [], "counts": {}, "has_contradictions": False, "min_confidence": "low"}
    ).encode()
    assert history._is_drift_report(payload) is True
    assert history._is_drift_report(b"not a report") is False


def test_point2_path_tried_as_written_and_from_page_folder() -> None:
    # As written: base contains the top-level path.
    change = Change(
        files=frozenset(),
        commits=frozenset(),
        base_paths=frozenset({"tools/x.py"}),
        merge_base_paths=frozenset({"tools/x.py"}),
    )
    finding = _finding(
        kind="reference",
        subject="tools/x.py",
        doc_file="docs/guide.md",
        evidence={"mention": "path"},
    )
    assert change.caused(finding) is True

    # From the page's own folder: base contains docs/tools/x.py only.
    change2 = Change(
        files=frozenset(),
        commits=frozenset(),
        base_paths=frozenset({"docs/tools/x.py"}),
        merge_base_paths=frozenset({"docs/tools/x.py"}),
    )
    finding2 = _finding(
        kind="reference",
        subject="tools/x.py",
        doc_file="docs/guide.md",
        evidence={"mention": "path"},
    )
    assert change2.caused(finding2) is True

    # Neither form present: not reported.
    change3 = Change(
        files=frozenset(),
        commits=frozenset(),
        base_paths=frozenset({"other/y.py"}),
        merge_base_paths=frozenset({"other/y.py"}),
    )
    assert change3.caused(finding) is False


def test_path_with_line_range_is_handled() -> None:
    # A deleted-file reference written with a line range (tools/x.py:12-20) must be
    # treated as the file path, not as a missing file.
    change = Change(
        files=frozenset(),
        commits=frozenset(),
        base_paths=frozenset({"tools/x.py"}),
        merge_base_paths=frozenset({"tools/x.py"}),
    )
    finding = _finding(
        kind="reference",
        subject="tools/x.py:12-20",
        doc_file="docs/guide.md",
        evidence={"mention": "path"},
    )
    assert change.caused(finding) is True


def test_saved_drift_report_path_is_kept(tmp_path: Path) -> None:
    from glowfin.drift.changes import _words_and_paths_at_ref

    root = tmp_path / "repo"
    root.mkdir()
    (root / "report.json").write_text(
        '{"findings": [], "counts": {}, "has_contradictions": false, "min_confidence": "low"}',
        encoding="utf-8",
    )
    _git(root, "init", "-q", ".")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")

    _words, paths = _words_and_paths_at_ref(root, "HEAD")
    assert "report.json" in paths
