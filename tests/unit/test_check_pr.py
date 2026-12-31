"""The PR checker reads committed snapshots, even with a dirty checkout."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from glowfin.cli import app
from glowfin.drift.check_pr import PRReport, PRWarning, check_pr


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(root), *args],
        check=True,
        capture_output=True,
    )


def _commit(root: Path) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "change")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/config.py").write_text(
        "def load_config():\n    return 1\n\ndef save_config():\n    return 2\n"
    )
    (tmp_path / "client.py").write_text("def connect():\n    return 3\n")
    _git(tmp_path, "init", "-q")
    _commit(tmp_path)
    _git(tmp_path, "tag", "base")
    (tmp_path / "src/config.py").write_text(
        "def load_config():\n    return 10\n\ndef save_config():\n    return 2\n"
    )
    _commit(tmp_path)
    return tmp_path


def test_check_pr_command(repo: Path) -> None:
    runner = CliRunner()
    args = ["check-pr", "base", "--path", str(repo), "--description-file", "-"]
    result = runner.invoke(app, args, input="Adds tests.")
    assert result.exit_code == 0
    assert "No test file changed" in result.output
    assert runner.invoke(app, [*args, "--fail-on-warning"], input="Adds tests.").exit_code == 1
    description = repo / "description.md"
    description.write_text("Fixes `load_config`.", encoding="utf-8")
    result = runner.invoke(app, [*args[:-1], str(description), "--fail-on-warning"])
    assert result.exit_code == 0
    assert "Unmentioned file: src/config.py" in result.output


def test_checks_function_bodies_and_ignores_local_edits(repo: Path) -> None:
    (repo / "src/config.py").write_text("def missing_config():\n    pass\n")
    (repo / "test_config.py").write_text("pass\n")
    _git(repo, "add", "test_config.py")
    text = "Fixes `load_config`, `save_config()`, `connect` and `missing_config`."
    assert check_pr(repo, "base", text + " Adds tests.") == PRReport(
        (
            PRWarning("untouched", "save_config()", text),
            PRWarning("untouched", "connect", text),
            PRWarning("missing", "missing_config", text),
            PRWarning("no_tests", "tests", "Adds tests."),
        ),
        ("src/config.py",),
    )


def test_reviewed_false_positives_and_real_claims(repo: Path) -> None:
    manifest = repo / "pyproject.toml"
    manifest.write_text('[build-system]\nrequires = ["build_tool<4"]\n')
    _commit(repo)
    manifest.write_text('[build-system]\nrequires = ["build_tool<5"]\n')
    _commit(repo)
    text = (
        "Update the upper bound of `build_tool`. This PR targets `stable`.\n\n"
        "- [x] Run `pytest` and `tox`.\n"
        "<!--\nAdd tests that demonstrate the change.\n-->\n\n"
        "Fixes `missing_config`. Adds tests."
    )
    assert [(w.kind, w.subject) for w in check_pr(repo, "HEAD^", text).warnings] == [
        ("missing", "missing_config"),
        ("no_tests", "tests"),
    ]


def test_old_side_catches_deletions_inside_a_function(repo: Path) -> None:
    (repo / "client.py").write_text("def connect():\n    log()\n    return 3\n")
    _commit(repo)
    (repo / "client.py").write_text("def connect():\n    return 3\n")
    _commit(repo)
    assert check_pr(repo, "HEAD^", "Simplify `connect()` in client.py") == PRReport((), ())


def test_removal_and_rename_must_be_supported_by_the_diff(repo: Path) -> None:
    (repo / "client.py").unlink()
    (repo / "src/config.py").write_text("def new_config():\n    return 10\n")
    _commit(repo)
    text = "Removed `connect`. Renamed `load_config` to `new_config`. Removed `unknown_fn`."
    assert check_pr(repo, "base", text).warnings == (
        PRWarning("missing", "unknown_fn", "Removed `unknown_fn`."),
    )
    assert check_pr(repo, "base", "Fixes `connect`").warnings[0].kind == "missing"
    assert (
        check_pr(repo, "base", "Renamed `load_config` to `new_parser`").warnings[0].kind
        == "missing"
    )


def test_distinguishes_methods_with_the_same_name(repo: Path) -> None:
    source = repo / "client.py"
    code = (
        "class Client:\n    def connect(self):\n        return 1\n\n"
        "class Server:\n    def connect(self):\n        return 2\n"
    )
    source.write_text(code)
    _commit(repo)
    source.write_text(code.replace("return 1", "return 3"))
    _commit(repo)
    text = "Updates `Client.connect()` and `Server.connect()`."
    assert check_pr(repo, "HEAD^", text).warnings == (
        PRWarning("untouched", "Server.connect()", text),
    )


def test_changed_call_site_counts_as_touching_a_name(repo: Path) -> None:
    (repo / "client.py").write_text("def connect():\n    return load_config()\n")
    _commit(repo)
    assert check_pr(repo, "HEAD^", "Call `load_config` in client.py") == PRReport((), ())


@pytest.mark.parametrize(
    "text", ["Adds unit tests and updates the docs.", "Updated the README. Added regression tests."]
)
def test_explicit_claims_need_matching_files(repo: Path, text: str) -> None:
    assert {w.kind for w in check_pr(repo, "base", text).warnings} == {"no_tests", "no_docs"}
    (repo / "config.test.ts").write_text("test('config', () => {})\n")
    (repo / "README.md").write_text("Config\n")
    _commit(repo)
    assert check_pr(repo, "base", text).warnings == ()


@pytest.mark.parametrize(
    "text",
    [
        "Tests passed. No docs changed.",
        "I did not add tests. We will update the docs later.",
        "Run tests locally. See the documentation.",
        "Adds a test runner.",
        "- [ ] Add tests\n- [ ] Update documentation",
        "<!-- Add tests -->\n\n```sh\nupdate docs\n```",
        "See `foo` and [`external_api`](https://example.org).",
    ],
)
def test_ignores_non_claims(repo: Path, text: str) -> None:
    assert check_pr(repo, "base", text).warnings == ()


def test_unmentioned_files_are_informational(repo: Path) -> None:
    (repo / "config.py").write_text("pass\n")
    _git(repo, "mv", "client.py", "network.py")
    _commit(repo)
    assert check_pr(repo, "base", "Move client.py and edit config.py") == PRReport(
        (), ("config.py", "src/config.py")
    )
    assert check_pr(repo, "base", "Edit src/config.py and `./config.py`.") == PRReport(
        (), ("network.py",)
    )
    assert check_pr(repo, "base", "") == PRReport((), ("config.py", "network.py", "src/config.py"))


def test_documentation_claim_requires_matching_changed_line(repo: Path) -> None:
    docs = repo / "docs"
    docs.mkdir()
    testing = docs / "testing.md"
    testing.write_text("# Testing\n\nExisting notes.\n")
    _commit(repo)
    _git(repo, "tag", "docs-base")

    testing.write_text(
        "# Testing\n\nExisting notes.\n\nUse `CliRunner(catch_exceptions=False)` to see tracebacks.\n"
    )
    _commit(repo)
    supported = "This PR documents how to activate `catch_exceptions` to see the traceback."
    assert check_pr(repo, "docs-base", supported).warnings == ()
    unsupported = "This PR documents how to activate `unknown_option` to see the traceback."
    assert [(w.kind, w.subject) for w in check_pr(repo, "docs-base", unsupported).warnings] == [
        ("missing", "unknown_option")
    ]
    untouched = "This PR documents `save_config`."
    assert [(w.kind, w.subject) for w in check_pr(repo, "docs-base", untouched).warnings] == [
        ("untouched", "save_config")
    ]


def test_docstring_claim_requires_matching_changed_line(repo: Path) -> None:
    src = repo / "src/config.py"
    src.write_text(
        'def load_config():\n    """Load config.\n\n    .. versionchanged:: 2.0\n    """\n    return 10\n'
    )
    _commit(repo)
    assert (
        check_pr(repo, "HEAD^", "Update the docstrings with a `versionchanged` marker.").warnings
        == ()
    )
    assert [
        (w.kind, w.subject)
        for w in check_pr(
            repo, "HEAD^", "Update the docstrings with a `deprecated` marker."
        ).warnings
    ] == [("missing", "deprecated")]


@pytest.mark.parametrize(
    "text",
    [
        "Raises `ExceptionGroup` and avoids `ResourceWarning` using `hasattr` in a `with` block.",
        "Changed type annotation from `str` to `str | None`.",
        "The `Host` header cannot contain non-ASCII.",
        "Added `client.query` method in https://github.com/pallets/werkzeug/pull/3219.",
        "For example, `save_config` and `connect` still both exist.",
        "The previous code called `connect` directly.",
        "If you want to customise it, use `connect`.",
        "Fixes `load_config`, for example in `other_lib.helper`.",
        "All eleven cases fail on `b252dc21` and pass with the patch.",
        "Sets, `Decimal` and user-defined classes keep their own semantics.",
        "Inside it, there is a C FFI call to OpenSSL's `SSL_CTX_load_verify_locations()`.",
        "Uses `ssl`, `difflib.ndiff`, and `json.loads`; `ruff` and `mypy` pass on `main`.",
        "<blockquote><ul><li>docs: update README.md</li></ul></blockquote>",
        "<details><summary>Changelog</summary>Adds documentation</details>",
    ],
)
def test_ignores_builtins_headers_external_prs_and_non_change_context(
    repo: Path, text: str
) -> None:
    assert check_pr(repo, "base", text).warnings == ()


def test_merge_wording_recognises_removed_symbol(repo: Path) -> None:
    (repo / "client.py").unlink()
    _commit(repo)
    assert check_pr(repo, "HEAD^", "Merges the `connect` function into config.").warnings == ()
    assert [
        (w.kind, w.subject)
        for w in check_pr(repo, "HEAD^", "Merges the `missing_fn` function into config.").warnings
    ] == [("missing", "missing_fn")]
